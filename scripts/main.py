"""Main automation entrypoint for daily IPTV playlist and EPG generation."""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from channel_fetcher import (  # noqa: E402
    Channel,
    FetchResult,
    TvGuideEntry,
    fetch_all_sources,
)
from epg_generator import generate_epg, validate_xmltv  # noqa: E402
from playlist_generator import (  # noqa: E402
    VariantSelectionRecord,
    generate_grouped_subplaylists,
    generate_m3u,
    order_channels_by_tv_guide,
    select_highest_resolution_variants,
    validate_m3u,
)
from report_generator import write_reports  # noqa: E402
from stream_validator import StreamValidationResult, ensure_valid_logos, validate_streams  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger("iptv_automation")

NETWORK_PATTERNS: dict[str, re.Pattern[str]] = {
    "star": re.compile(r"\bstar\b", re.I),
    "sony": re.compile(r"\bsony\b", re.I),
    "colors": re.compile(r"\bcolors\b", re.I),
    "zee": re.compile(r"\bzee\b", re.I),
}


def _configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _channels_with_programmes_from_xml(epg_xml: str) -> set[str]:
    root = ET.fromstring(epg_xml)
    return {
        (p.attrib.get("channel") or "").strip()
        for p in root.findall("programme")
        if (p.attrib.get("channel") or "").strip()
    }


def _build_tv_guide_comparison(
    tv_guide_catalog: list[TvGuideEntry],
    final_channels: list[Channel],
    unavailable_results: list[StreamValidationResult],
) -> tuple[str, list[dict[str, Any]]]:
    """Build tv_guide_order_comparison.csv and structured reconciliation rows."""
    m3u_pos_by_tvg_id: dict[str, tuple[int, Channel]] = {}
    for pos, ch in enumerate(final_channels, start=1):
        if ch.tv_guide_id:
            m3u_pos_by_tvg_id[ch.tv_guide_id] = (pos, ch)

    unavailable_by_tvg_id: dict[str, StreamValidationResult] = {}
    for res in unavailable_results:
        if res.channel.tv_guide_id:
            unavailable_by_tvg_id[res.channel.tv_guide_id] = res

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "tv_guide_position",
            "channel_id",
            "tv_guide_channel_name",
            "m3u_position",
            "final_channel_name",
            "ordering_match_status",
            "playback_availability",
            "verified_resolution",
            "genre",
            "language",
            "vendor",
        ]
    )

    reconciliation_rows: list[dict[str, Any]] = []
    last_seen_m3u_pos = 0

    for entry in tv_guide_catalog:
        hit = m3u_pos_by_tvg_id.get(entry.id)
        if hit is not None:
            m3u_pos, ch = hit
            if m3u_pos > last_seen_m3u_pos:
                order_status = "matched_in_order"
                last_seen_m3u_pos = m3u_pos
            else:
                order_status = "out_of_order"
            playback = "authorized_playable"
            final_name = ch.name
            res_label = ch.verified_resolution
            m3u_pos_str = str(m3u_pos)
        elif entry.id in unavailable_by_tvg_id:
            bad = unavailable_by_tvg_id[entry.id]
            m3u_pos = None
            m3u_pos_str = ""
            final_name = ""
            order_status = "excluded_unavailable_stream"
            playback = f"stream_unavailable ({bad.reason})"
            res_label = "unavailable"
        else:
            m3u_pos = None
            m3u_pos_str = ""
            final_name = ""
            order_status = "excluded_drm_or_no_authorized_stream"
            playback = "drm_or_cookie_restricted"
            res_label = "restricted"

        writer.writerow(
            [
                entry.position,
                entry.id,
                entry.name,
                m3u_pos_str,
                final_name,
                order_status,
                playback,
                res_label,
                entry.genre,
                entry.language,
                entry.vendor,
            ]
        )
        reconciliation_rows.append(
            {
                "tv_guide_position": entry.position,
                "channel_id": entry.id,
                "tv_guide_channel_name": entry.name,
                "m3u_position": m3u_pos,
                "final_channel_name": final_name or None,
                "ordering_match_status": order_status,
                "playback_availability": playback,
                "verified_resolution": res_label,
                "genre": entry.genre,
                "language": entry.language,
                "vendor": entry.vendor,
            }
        )

    return buf.getvalue(), reconciliation_rows


def _build_network_family_report(
    tv_guide_catalog: list[TvGuideEntry],
    final_channels: list[Channel],
    unavailable_results: list[StreamValidationResult],
) -> dict[str, Any]:
    """Reconcile Star, Sony, Colors, and Zee strictly by unique channel IDs."""
    playable_by_tvg_id = {c.tv_guide_id: c for c in final_channels if c.tv_guide_id}
    unavail_by_tvg_id = {r.channel.tv_guide_id: r for r in unavailable_results if r.channel.tv_guide_id}

    report: dict[str, Any] = {}
    for family, pat in NETWORK_PATTERNS.items():
        tvg_items = [e for e in tv_guide_catalog if pat.search(e.name)]
        tvg_playable = [e for e in tvg_items if e.id in playable_by_tvg_id]
        tvg_unavail = [e for e in tvg_items if e.id not in playable_by_tvg_id and e.id in unavail_by_tvg_id]
        tvg_drm_only = [e for e in tvg_items if e.id not in playable_by_tvg_id and e.id not in unavail_by_tvg_id]

        non_tvg_playable = [c for c in final_channels if not c.tv_guide_id and pat.search(c.name)]
        total_in_dtv = [playable_by_tvg_id[e.id] for e in tvg_playable] + non_tvg_playable

        report[family] = {
            "tv_guide_unique_ids": len(tvg_items),
            "tv_guide_playable": len(tvg_playable),
            "tv_guide_unavailable_fta": len(tvg_unavail),
            "tv_guide_drm_only": len(tvg_drm_only),
            "non_tv_guide_fta_playable": len(non_tvg_playable),
            "total_in_dtv_m3u": len(total_in_dtv),
            "tv_guide_reconciliation_check": (
                len(tvg_playable) + len(tvg_unavail) + len(tvg_drm_only) == len(tvg_items)
            ),
            "playable_channel_names": [c.name for c in total_in_dtv],
            "overlapping_drm_and_unavailable_fta_ids": [
                {"id": e.id, "name": e.name, "reason": unavail_by_tvg_id[e.id].reason}
                for e in tvg_unavail
            ],
            "drm_only_channel_names": [e.name for e in tvg_drm_only],
        }
    return report


def _build_validation_report(
    now_ist: datetime,
    fetch_result: FetchResult,
    final_channels: list[Channel],
    unavailable_results: list[StreamValidationResult],
    variant_records: list[VariantSelectionRecord],
    variant_dups_removed: int,
    channels_with_epg: set[str],
    reconciliation_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    missing_logos = [c.name for c in final_channels if not c.logo]
    missing_epg = [c.name for c in final_channels if c.tvg_id not in channels_with_epg]

    tvg_matched_in_dtv = sum(1 for c in final_channels if c.tv_guide_position is not None)
    non_tvg_in_dtv = len(final_channels) - tvg_matched_in_dtv

    tvg_unavail_count = sum(
        1 for row in reconciliation_rows if row["ordering_match_status"] == "excluded_unavailable_stream"
    )
    tvg_drm_only_count = sum(
        1 for row in reconciliation_rows if row["ordering_match_status"] == "excluded_drm_or_no_authorized_stream"
    )
    non_tvg_unavail_count = sum(1 for r in unavailable_results if not r.channel.tv_guide_id)

    genres_present = sorted({c.genre for c in final_channels})
    languages_present = sorted({c.language for c in final_channels})

    return {
        "generated_at": now_ist.isoformat(timespec="seconds"),
        "timezone": "Asia/Kolkata",
        "playlist_filename": "DTV.m3u",
        "playlist_display_name": "DTV",
        "tv_guide_total_unique_ids": len(fetch_result.tv_guide_catalog),
        "tv_guide_playable_in_dtv_m3u": tvg_matched_in_dtv,
        "tv_guide_unavailable_fta": tvg_unavail_count,
        "tv_guide_drm_or_cookie_restricted": tvg_drm_only_count,
        "tv_guide_missing_from_dtv_m3u": tvg_unavail_count + tvg_drm_only_count,
        "non_tv_guide_fta_in_dtv_m3u": non_tvg_in_dtv,
        "non_tv_guide_unavailable_fta": non_tvg_unavail_count,
        "total_channels_extracted_from_fta_sources": len(fetch_result.channels) + fetch_result.duplicate_urls_removed,
        "total_channels_in_dtv_m3u": len(final_channels),
        "authorized_playable_streams": len(final_channels),
        "unavailable_streams_total": len(unavailable_results),
        "reconciliation_math_valid": (
            tvg_matched_in_dtv + tvg_unavail_count + tvg_drm_only_count == len(fetch_result.tv_guide_catalog)
            and tvg_matched_in_dtv + non_tvg_in_dtv == len(final_channels)
        ),
        "duplicate_urls_removed": fetch_result.duplicate_urls_removed,
        "duplicate_variant_records_removed": variant_dups_removed,
        "duplicate_genre_groups_fixed": fetch_result.duplicate_genre_groups_fixed,
        "canonical_genres_in_playlist": genres_present,
        "canonical_languages_in_playlist": languages_present,
        "highest_resolution_variants_selected": [
            {
                "logical_name": r.logical_name,
                "language": r.language,
                "selected_tvg_id": r.selected_tvg_id,
                "selected_resolution": r.selected_resolution,
                "variants_considered": r.variants_considered,
                "dropped_variants": r.dropped_variants,
            }
            for r in variant_records
        ],
        "channels_missing_logos_count": len(missing_logos),
        "channels_missing_logos": missing_logos,
        "channels_with_epg_count": len(channels_with_epg),
        "channels_missing_epg_count": len(missing_epg),
        "channels_missing_epg": missing_epg[:200],
        "network_families": _build_network_family_report(
            fetch_result.tv_guide_catalog,
            final_channels,
            unavailable_results,
        ),
        "tivimate_multigroup_note": (
            "TiviMate treats semicolon-separated group-title values (e.g. 'HD;Entertainment;Hindi') "
            "as a single literal group name rather than splitting into multiple folders. "
            "To preserve channel uniqueness without duplicating entries in DTV.m3u, separate "
            "HD, genre, and language playlists are published under public/playlists/."
        ),
        "channel_reconciliation": reconciliation_rows,
    }


def _build_status_payload(
    now_ist: datetime,
    total_candidates: int,
    final_channels: list[Channel],
    unavailable_results: list[StreamValidationResult],
    epg_channel_count: int,
    channels_with_epg: set[str],
    playlist_ok: bool,
    epg_ok: bool,
    source_statuses: list[dict[str, Any]],
    sync_status: str,
    tv_guide_total: int,
) -> dict[str, Any]:
    channels_summary = [
        {
            "id": ch.id,
            "tvg_id": ch.tvg_id,
            "name": ch.name,
            "tv_guide_position": ch.tv_guide_position,
            "genre": ch.genre,
            "language": ch.language,
            "logo": ch.logo,
            "source": ch.source,
            "verified_resolution": ch.verified_resolution,
            "has_epg": ch.tvg_id in channels_with_epg,
            "status": "working",
            "status_code": 200,
            "reason": f"Verified ({ch.verified_resolution})",
            "checked_at": now_ist.isoformat(timespec="seconds"),
        }
        for ch in final_channels
    ] + [
        {
            "id": r.channel.id,
            "tvg_id": r.channel.tvg_id,
            "name": r.channel.name,
            "tv_guide_position": r.channel.tv_guide_position,
            "genre": r.channel.genre,
            "language": r.channel.language,
            "logo": r.channel.logo,
            "source": r.channel.source,
            "verified_resolution": "unavailable",
            "has_epg": False,
            "status": "unavailable",
            "status_code": r.status_code,
            "reason": r.reason,
            "checked_at": r.checked_at,
        }
        for r in unavailable_results
    ]

    return {
        "last_successful_update": now_ist.isoformat(timespec="seconds"),
        "timezone": "Asia/Kolkata",
        "playlist_filename": "DTV.m3u",
        "playlist_display_name": "DTV",
        "tv_guide_total_channels": tv_guide_total,
        "total_channels": total_candidates,
        "working_authorized_streams": len(final_channels),
        "unavailable_streams": len(unavailable_results),
        "epg_channel_count": epg_channel_count,
        "playlist_generation_status": "success" if playlist_ok else "failed",
        "epg_generation_status": "success" if epg_ok else "failed",
        "source_synchronization_status": sync_status,
        "sources": source_statuses,
        "channels": channels_summary,
    }


def run_pipeline(
    config_path: Path,
    base_dir: Path,
    output_dir: Path,
    epg_url_header: str | None = None,
) -> int:
    """Execute fetch -> validate -> select highest res -> TV Guide order -> publish.

    Preserves existing public outputs if sources fail or zero working streams exist.
    """
    now_ist = datetime.now(IST)
    logger.info("Starting IPTV automation pipeline at %s", now_ist.isoformat(timespec="seconds"))

    fetch_result, settings = fetch_all_sources(config_path=config_path, base_dir=base_dir)
    source_statuses_dicts = [
        {
            "id": s.source_id,
            "name": s.name,
            "type": s.source_type,
            "enabled": s.enabled,
            "status": s.status,
            "channels_fetched": s.channels_fetched,
            "programmes_fetched": s.programmes_fetched,
            "error": s.error,
        }
        for s in fetch_result.source_statuses
    ]

    if not fetch_result.any_success or not fetch_result.channels:
        logger.error(
            "Synchronization aborted: no working sources or zero channels fetched. "
            "Preserving previous valid files in %s.",
            output_dir,
        )
        return 1

    validation_results = validate_streams(
        channels=fetch_result.channels,
        timeout=float(settings.get("request_timeout_seconds", 8)),
        max_retries=int(settings.get("stream_max_retries", settings.get("max_retries", 2))),
        backoff=float(settings.get("retry_backoff_seconds", 1.0)),
        validate_media_segments=bool(settings.get("validate_media_segments", True)),
        max_concurrency=int(settings.get("max_concurrency", 32)),
        user_agent=str(settings.get("user_agent", "IPTV-Automation/1.0")),
    )

    working_results = [r for r in validation_results if r.is_working]
    unavailable_results = [r for r in validation_results if not r.is_working]

    for bad in unavailable_results:
        logger.warning(
            "Excluded unavailable stream '%s' (%s): %s",
            bad.channel.name,
            bad.channel.stream_url,
            bad.reason,
        )

    if not working_results:
        logger.error(
            "Validation aborted: 0 working authorized streams out of %d candidates. "
            "Preserving previous valid files in %s.",
            len(fetch_result.channels),
            output_dir,
        )
        return 1

    if bool(settings.get("validate_logos", True)):
        missing_logos = ensure_valid_logos(
            working_results,
            timeout=min(5.0, float(settings.get("request_timeout_seconds", 6))),
            max_concurrency=int(settings.get("max_concurrency", 32)),
        )
        logger.info("Logo verification completed (%d working channels have no valid logo)", missing_logos)

    working_channels = [r.channel for r in working_results]
    if not bool(settings.get("include_non_tv_guide_channels", True)) and fetch_result.tv_guide_catalog:
        working_channels = [c for c in working_channels if c.tv_guide_position is not None]

    selected_channels, variant_records, variant_dups_removed = select_highest_resolution_variants(working_channels)
    final_channels = order_channels_by_tv_guide(selected_channels)

    playlist_name = str(settings.get("playlist_name") or "DTV")
    playlist_text = generate_m3u(
        final_channels,
        epg_url=epg_url_header,
        playlist_name=playlist_name,
        preserve_order=True,
    )
    playlist_ok, playlist_errors = validate_m3u(playlist_text)
    if not playlist_ok:
        logger.error("Generated M3U failed validation: %s. Preserving previous files.", playlist_errors)
        return 1

    epg_text, epg_channel_count = generate_epg(final_channels, fetch_result.programmes)
    expected_tvg_ids = {(ch.tvg_id or ch.id).strip() for ch in final_channels}
    epg_ok, epg_errors = validate_xmltv(epg_text, expected_tvg_ids=expected_tvg_ids)
    if not epg_ok:
        logger.error("Generated XMLTV failed validation: %s. Preserving previous files.", epg_errors)
        return 1

    channels_with_epg = _channels_with_programmes_from_xml(epg_text)
    csv_text, reconciliation_rows = _build_tv_guide_comparison(
        fetch_result.tv_guide_catalog,
        final_channels,
        unavailable_results,
    )
    validation_report = _build_validation_report(
        now_ist=now_ist,
        fetch_result=fetch_result,
        final_channels=final_channels,
        unavailable_results=unavailable_results,
        variant_records=variant_records,
        variant_dups_removed=variant_dups_removed,
        channels_with_epg=channels_with_epg,
        reconciliation_rows=reconciliation_rows,
    )

    sync_status = "partial_success" if fetch_result.any_failure else "success"
    status_payload = _build_status_payload(
        now_ist=now_ist,
        total_candidates=len(fetch_result.channels),
        final_channels=final_channels,
        unavailable_results=unavailable_results,
        epg_channel_count=epg_channel_count,
        channels_with_epg=channels_with_epg,
        playlist_ok=playlist_ok,
        epg_ok=epg_ok,
        source_statuses=source_statuses_dicts,
        sync_status=sync_status,
        tv_guide_total=len(fetch_result.tv_guide_catalog),
    )

    # Atomic writes after all validations succeed
    _atomic_write_text(output_dir / "DTV.m3u", playlist_text)
    _atomic_write_text(output_dir / "playlist.m3u", playlist_text)
    _atomic_write_text(output_dir / "epg.xml", epg_text)
    _atomic_write_text(output_dir / "tv_guide_order_comparison.csv", csv_text)
    _atomic_write_text(
        output_dir / "validation_report.json",
        json.dumps(validation_report, indent=2, ensure_ascii=False) + "\n",
    )
    _atomic_write_text(
        output_dir / "last-update.json",
        json.dumps(status_payload, indent=2, ensure_ascii=False) + "\n",
    )

    for rel_path, content in generate_grouped_subplaylists(final_channels, epg_url=epg_url_header).items():
        _atomic_write_text(output_dir / rel_path, content)

    reports_dir = base_dir / "Reports"
    audit_path = base_dir / "data" / "network_architecture_audit.json"
    if fetch_result.tv_guide_catalog:
        write_reports(
            reports_dir=reports_dir,
            audit_path=audit_path,
            tv_guide_catalog=fetch_result.tv_guide_catalog,
            final_channels=final_channels,
            unavailable_results=unavailable_results,
            channels_with_epg=channels_with_epg,
            public_dir=output_dir,
        )

    logger.info(
        "Published DTV.m3u & playlist.m3u (%d channels in TV Guide order) and epg.xml (%d channels with programmes) to %s",
        len(final_channels),
        epg_channel_count,
        output_dir,
    )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Automated IPTV Playlist and EPG Generator")
    parser.add_argument(
        "--config",
        type=Path,
        default=PROJECT_ROOT / "data" / "sources.json",
        help="Path to sources.json configuration",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=PROJECT_ROOT / "public",
        help="Directory for generated DTV.m3u, playlist.m3u, epg.xml, reports, and last-update.json",
    )
    parser.add_argument(
        "--epg-url",
        type=str,
        default=os.getenv("PUBLIC_EPG_URL", "").strip() or None,
        help="Optional permanent EPG URL to embed in #EXTM3U x-tvg-url header",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    _configure_logging(verbose=args.verbose)
    return run_pipeline(
        config_path=args.config,
        base_dir=PROJECT_ROOT,
        output_dir=args.output_dir,
        epg_url_header=args.epg_url,
    )


if __name__ == "__main__":
    raise SystemExit(main())
