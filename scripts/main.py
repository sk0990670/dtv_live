"""Main automation entrypoint for daily IPTV playlist and EPG generation."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from channel_fetcher import fetch_all_sources  # noqa: E402
from epg_generator import generate_epg, validate_xmltv  # noqa: E402
from playlist_generator import generate_m3u, validate_m3u  # noqa: E402
from stream_validator import StreamValidationResult, ensure_valid_logos, validate_streams  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger("iptv_automation")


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


def _build_status_payload(
    now_ist: datetime,
    total_channels: int,
    working_results: list[StreamValidationResult],
    unavailable_results: list[StreamValidationResult],
    epg_channel_count: int,
    playlist_ok: bool,
    epg_ok: bool,
    source_statuses: list[dict[str, Any]],
    sync_status: str,
) -> dict[str, Any]:
    channels_summary = [
        {
            "id": r.channel.id,
            "tvg_id": r.channel.tvg_id,
            "name": r.channel.name,
            "genre": r.channel.genre,
            "language": r.channel.language,
            "logo": r.channel.logo,
            "source": r.channel.source,
            "status": "working" if r.is_working else "unavailable",
            "status_code": r.status_code,
            "reason": r.reason,
            "checked_at": r.checked_at,
        }
        for r in (working_results + unavailable_results)
    ]

    return {
        "last_successful_update": now_ist.isoformat(timespec="seconds"),
        "timezone": "Asia/Kolkata",
        "total_channels": total_channels,
        "working_authorized_streams": len(working_results),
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
    """Execute fetch -> validate -> generate -> verify -> atomic publish.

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
    working_channels = [r.channel for r in working_results]

    for bad in unavailable_results:
        logger.warning(
            "Excluded unavailable stream '%s' (%s): %s",
            bad.channel.name,
            bad.channel.stream_url,
            bad.reason,
        )

    if not working_channels:
        logger.error(
            "Validation aborted: 0 working authorized streams out of %d candidates. "
            "Preserving previous valid files in %s.",
            len(fetch_result.channels),
            output_dir,
        )
        return 1

    if bool(settings.get("validate_logos", True)):
        replaced_logos = ensure_valid_logos(
            working_results,
            timeout=min(6.0, float(settings.get("request_timeout_seconds", 8))),
            max_concurrency=int(settings.get("max_concurrency", 24)),
        )
        if replaced_logos:
            logger.info("Replaced %d missing/broken channel logos with PNG fallback icons", replaced_logos)

    playlist_text = generate_m3u(working_channels, epg_url=epg_url_header)
    playlist_ok, playlist_errors = validate_m3u(playlist_text)
    if not playlist_ok:
        logger.error("Generated M3U failed validation: %s. Preserving previous files.", playlist_errors)
        return 1

    epg_text, epg_channel_count = generate_epg(working_channels, fetch_result.programmes)
    expected_tvg_ids = {(ch.tvg_id or ch.id).strip() for ch in working_channels}
    epg_ok, epg_errors = validate_xmltv(epg_text, expected_tvg_ids=expected_tvg_ids)
    if not epg_ok:
        logger.error("Generated XMLTV failed validation: %s. Preserving previous files.", epg_errors)
        return 1

    sync_status = "partial_success" if fetch_result.any_failure else "success"
    status_payload = _build_status_payload(
        now_ist=now_ist,
        total_channels=len(fetch_result.channels),
        working_results=working_results,
        unavailable_results=unavailable_results,
        epg_channel_count=epg_channel_count,
        playlist_ok=playlist_ok,
        epg_ok=epg_ok,
        source_statuses=source_statuses_dicts,
        sync_status=sync_status,
    )

    _atomic_write_text(output_dir / "playlist.m3u", playlist_text)
    _atomic_write_text(output_dir / "epg.xml", epg_text)
    _atomic_write_text(
        output_dir / "last-update.json",
        json.dumps(status_payload, indent=2, ensure_ascii=False) + "\n",
    )

    logger.info(
        "Published playlist.m3u (%d working / %d total) and epg.xml (%d channels with programmes) to %s",
        len(working_channels),
        len(fetch_result.channels),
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
        help="Directory for generated playlist.m3u, epg.xml, and last-update.json",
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
