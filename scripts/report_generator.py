"""Generate technical DRM compatibility, network availability, and unique-ID reconciliation reports."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Any

from channel_fetcher import Channel, TvGuideEntry
from stream_validator import StreamValidationResult

FAMILY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Star", re.compile(r"\bstar\b", re.I)),
    ("Sony", re.compile(r"\bsony\b", re.I)),
    ("Colors", re.compile(r"\bcolors\b", re.I)),
    ("Zee", re.compile(r"\bzee\b", re.I)),
]


def _classify_family(name: str) -> str:
    for family, pat in FAMILY_PATTERNS:
        if pat.search(name):
            return family
    return "Other"


def _load_arch_audit(audit_path: Path) -> dict[str, dict[str, Any]]:
    if not audit_path.exists():
        return {}
    try:
        payload = json.loads(audit_path.read_text(encoding="utf-8"))
        rows = payload.get("audited_channels", []) if isinstance(payload, dict) else []
        return {str(r["id"]): r for r in rows if isinstance(r, dict) and r.get("id")}
    except Exception:
        return {}


def build_drm_compatibility_csv(
    tv_guide_catalog: list[TvGuideEntry],
    final_channels: list[Channel],
    audit_path: Path,
) -> str:
    """Build Reports/drm_compatibility_report.csv for all Star, Sony, Colors, and Zee channels."""
    audit_by_id = _load_arch_audit(audit_path)
    playable_by_tvg_id = {c.tv_guide_id: c for c in final_channels if c.tv_guide_id}

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "tv_guide_position",
            "channel_name",
            "stable_channel_id",
            "channel_provider",
            "network_family",
            "website_playback_availability",
            "media_format",
            "drm_requirement",
            "official_external_playback_support",
            "tivimate_compatibility",
            "authorization_requirements",
            "authorized_fta_fallback_available",
            "final_implementation_status",
        ]
    )

    for entry in tv_guide_catalog:
        family = _classify_family(entry.name)
        if family == "Other":
            continue

        audit = audit_by_id.get(entry.id, {})
        fmt = str(audit.get("format") or "MPEG-DASH (.mpd)")
        has_clearkey = bool(audit.get("has_clearkey", fmt == "MPEG-DASH (.mpd)"))
        has_cookie = bool(audit.get("has_cookie", True))
        cdn_host = str(audit.get("cdn_host") or "jiotvpllive.cdn.jio.com")

        if fmt == "None":
            web_avail = "Unavailable on website (no stream URL)"
        elif has_clearkey:
            web_avail = f"Browser JWPlayer/Shaka via {cdn_host}"
        else:
            web_avail = f"Browser JWPlayer via {cdn_host}"

        if has_clearkey:
            drm_req = "CENC / ClearKey (org.w3.clearkey) + __hdnea__ 6h HMAC token"
        elif has_cookie:
            drm_req = "No EME DRM; gated by __hdnea__ 6h HMAC token (HTTP 403 without token)"
        else:
            drm_req = "None observed (no stream URL)"

        auth_req = (
            f"Proprietary OTT license ({entry.vendor or family}) + expiring Akamai __hdnea__ token; "
            "no public IPTV API"
        )
        fta_match = playable_by_tvg_id.get(entry.id)
        if fta_match is not None:
            fta_avail = f"Yes ({fta_match.verified_resolution} unencrypted HLS)"
            tivimate_compat = "Playable via authorized unencrypted FTA stream (not via website DRM feed)"
            final_status = f"PLAYABLE_AUTHORIZED_FTA (DTV.m3u as '{fta_match.name}')"
        else:
            fta_avail = "No"
            tivimate_compat = "Incompatible without bypassing DRM / rotating auth cookies"
            final_status = "EXCLUDED_DRM_OR_COOKIE_RESTRICTED"

        writer.writerow(
            [
                entry.position,
                entry.name,
                entry.id,
                entry.vendor or family,
                family,
                web_avail,
                fmt,
                drm_req,
                "No official public IPTV/M3U API",
                tivimate_compat,
                auth_req,
                fta_avail,
                final_status,
            ]
        )

    return buf.getvalue()


def build_network_availability_csv(
    tv_guide_catalog: list[TvGuideEntry],
    final_channels: list[Channel],
    audit_path: Path,
    unavailable_results: list[StreamValidationResult] | None = None,
) -> str:
    """Build Reports/network_availability_report.csv with strict unique-ID math."""
    audit_by_id = _load_arch_audit(audit_path)
    playable_tvg_ids = {c.tv_guide_id for c in final_channels if c.tv_guide_id}
    unavail_tvg_ids = {r.channel.tv_guide_id for r in (unavailable_results or []) if r.channel.tv_guide_id}

    buckets: dict[str, list[TvGuideEntry]] = {
        "Star": [],
        "Sony": [],
        "Colors": [],
        "Zee": [],
        "All Other TV Guide Channels": [],
    }
    for entry in tv_guide_catalog:
        fam = _classify_family(entry.name)
        if fam in buckets:
            buckets[fam].append(entry)
        else:
            buckets["All Other TV Guide Channels"].append(entry)

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "network_family",
            "tv_guide_unique_ids",
            "mpeg_dash_clearkey_drm",
            "hls_cookie_gated",
            "no_website_stream",
            "tv_guide_playable_in_dtv_m3u",
            "tv_guide_unavailable_fta",
            "tv_guide_drm_only_excluded",
            "non_tv_guide_fta_in_dtv_m3u",
            "total_in_dtv_m3u",
            "official_external_api_available",
        ]
    )

    for net, entries in buckets.items():
        dash_drm = 0
        hls_gated = 0
        no_stream = 0
        tvg_play = 0
        tvg_unavail = 0
        tvg_drm_only = 0

        for e in entries:
            if e.id in playable_tvg_ids:
                tvg_play += 1
            elif e.id in unavail_tvg_ids:
                tvg_unavail += 1
            else:
                tvg_drm_only += 1

            a = audit_by_id.get(e.id)
            if a:
                fmt = a.get("format")
                if fmt == "MPEG-DASH (.mpd)":
                    dash_drm += 1
                elif fmt == "HLS (.m3u8)":
                    hls_gated += 1
                else:
                    no_stream += 1

        if net == "All Other TV Guide Channels":
            non_tvg_play = sum(
                1
                for c in final_channels
                if not c.tv_guide_id and _classify_family(c.name) == "Other"
            )
        else:
            non_tvg_play = sum(
                1
                for c in final_channels
                if not c.tv_guide_id and _classify_family(c.name) == net
            )

        writer.writerow(
            [
                net,
                len(entries),
                dash_drm if net != "All Other TV Guide Channels" else "Not individually audited (sample: WDVLive/HLSPartner)",
                hls_gated if net != "All Other TV Guide Channels" else "Not individually audited",
                no_stream if net != "All Other TV Guide Channels" else "Not individually audited",
                tvg_play,
                tvg_unavail,
                tvg_drm_only,
                non_tvg_play,
                tvg_play + non_tvg_play,
                "No (closed proprietary OTT apps only)",
            ]
        )

    return buf.getvalue()


def build_final_unique_id_reconciliation_csv(
    tv_guide_catalog: list[TvGuideEntry],
    final_channels: list[Channel],
    unavailable_results: list[StreamValidationResult],
    audit_path: Path,
    channels_with_epg: set[str],
) -> str:
    """Build exact unique-ID reconciliation covering all TV Guide & non-TV-Guide IDs."""
    audit_by_id = _load_arch_audit(audit_path)
    playable_by_tvg_id = {c.tv_guide_id: c for c in final_channels if c.tv_guide_id}
    unavail_by_tvg_id = {r.channel.tv_guide_id: r for r in unavailable_results if r.channel.tv_guide_id}

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "source_channel_id",
            "source_channel_name",
            "tv_guide_position",
            "published_in_dtv",
            "playback_status",
            "drm_status",
            "epg_status",
            "exclusion_reason",
        ]
    )

    # 1. All unique TV Guide IDs (1..1006)
    for entry in tv_guide_catalog:
        audit = audit_by_id.get(entry.id, {})
        fmt = str(audit.get("format") or "")
        if audit:
            if fmt == "None":
                drm_status = "No website stream URL"
            elif audit.get("has_clearkey"):
                drm_status = "ClearKey DRM + 6h __hdnea__ token (website)"
            elif audit.get("has_cookie"):
                drm_status = "No EME DRM; 6h __hdnea__ token gated (website)"
            else:
                drm_status = "Unverified"
        else:
            drm_status = "JioTV+ CDN (DRM/cookie-gated on website)"

        if entry.id in playable_by_tvg_id:
            ch = playable_by_tvg_id[entry.id]
            epg_st = "matched" if ch.tvg_id in channels_with_epg else "missing"
            writer.writerow(
                [
                    entry.id,
                    entry.name,
                    entry.position,
                    "yes",
                    f"playable_authorized_fta ({ch.verified_resolution})",
                    drm_status,
                    epg_st,
                    "",
                ]
            )
        elif entry.id in unavail_by_tvg_id:
            bad = unavail_by_tvg_id[entry.id]
            writer.writerow(
                [
                    entry.id,
                    entry.name,
                    entry.position,
                    "no",
                    f"unavailable_fta ({bad.reason})",
                    drm_status,
                    "not_published",
                    f"Overlapping: website restricted + FTA stream probe failed ({bad.reason})",
                ]
            )
        else:
            writer.writerow(
                [
                    entry.id,
                    entry.name,
                    entry.position,
                    "no",
                    "not_available_unencrypted",
                    drm_status,
                    "not_published",
                    "Website uses DRM/expiring __hdnea__ token and no unencrypted FTA stream exists",
                ]
            )

    # 2. All unique non-TV-Guide FTA/local channels (published + unavailable)
    seen_non_tvg_ids: set[str] = set()
    for ch in final_channels:
        if ch.tv_guide_id or ch.tvg_id in seen_non_tvg_ids:
            continue
        seen_non_tvg_ids.add(ch.tvg_id)
        epg_st = "matched" if ch.tvg_id in channels_with_epg else "missing"
        writer.writerow(
            [
                ch.tvg_id,
                ch.name,
                "",
                "yes",
                f"playable_authorized_fta ({ch.verified_resolution})",
                "None (unencrypted public FTA)",
                epg_st,
                "",
            ]
        )

    for res in unavailable_results:
        ch = res.channel
        if ch.tv_guide_id or ch.tvg_id in seen_non_tvg_ids:
            continue
        seen_non_tvg_ids.add(ch.tvg_id)
        writer.writerow(
            [
                ch.tvg_id,
                ch.name,
                "",
                "no",
                f"unavailable_fta ({res.reason})",
                "None (unencrypted FTA candidate)",
                "not_published",
                f"FTA stream probe failed ({res.reason})",
            ]
        )

    return buf.getvalue()


def write_reports(
    reports_dir: Path,
    audit_path: Path,
    tv_guide_catalog: list[TvGuideEntry],
    final_channels: list[Channel],
    unavailable_results: list[StreamValidationResult] | None = None,
    channels_with_epg: set[str] | None = None,
    public_dir: Path | None = None,
) -> None:
    """Write CSV architecture, availability, and unique-ID reconciliation reports."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    unavail = unavailable_results or []
    epg_set = channels_with_epg or set()

    (reports_dir / "drm_compatibility_report.csv").write_text(
        build_drm_compatibility_csv(tv_guide_catalog, final_channels, audit_path),
        encoding="utf-8",
    )
    (reports_dir / "network_availability_report.csv").write_text(
        build_network_availability_csv(tv_guide_catalog, final_channels, audit_path, unavail),
        encoding="utf-8",
    )
    recon_csv = build_final_unique_id_reconciliation_csv(
        tv_guide_catalog, final_channels, unavail, audit_path, epg_set
    )
    (reports_dir / "final_unique_id_reconciliation.csv").write_text(recon_csv, encoding="utf-8")
    if public_dir is not None:
        public_dir.mkdir(parents=True, exist_ok=True)
        (public_dir / "final_unique_id_reconciliation.csv").write_text(recon_csv, encoding="utf-8")
