"""Generate technical DRM compatibility and network availability reports."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path
from typing import Any

from channel_fetcher import Channel, TvGuideEntry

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
) -> str:
    """Build Reports/network_availability_report.csv summarizing availability by network."""
    audit_by_id = _load_arch_audit(audit_path)
    playable_ids = {c.tv_guide_id for c in final_channels if c.tv_guide_id}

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
            "total_in_tv_guide",
            "mpeg_dash_clearkey_drm",
            "hls_cookie_gated",
            "no_website_stream",
            "authorized_playable_in_dtv_m3u",
            "excluded_drm_or_unavailable",
            "official_external_api_available",
        ]
    )

    for net, entries in buckets.items():
        dash_drm = 0
        hls_gated = 0
        no_stream = 0
        playable = 0
        for e in entries:
            if e.id in playable_ids:
                playable += 1
            a = audit_by_id.get(e.id)
            if a:
                fmt = a.get("format")
                if fmt == "MPEG-DASH (.mpd)":
                    dash_drm += 1
                elif fmt == "HLS (.m3u8)":
                    hls_gated += 1
                else:
                    no_stream += 1
            elif net == "All Other TV Guide Channels":
                # Sampled non-target channels also use jiotvpllive.cdn.jio.com; mark audited only where inspected
                pass

        excluded = len(entries) - playable
        writer.writerow(
            [
                net,
                len(entries),
                dash_drm if net != "All Other TV Guide Channels" else "Not individually audited (sample: WDVLive/HLSPartner)",
                hls_gated if net != "All Other TV Guide Channels" else "Not individually audited",
                no_stream if net != "All Other TV Guide Channels" else "Not individually audited",
                playable,
                excluded,
                "No (closed proprietary OTT apps only)",
            ]
        )

    return buf.getvalue()


def write_reports(
    reports_dir: Path,
    audit_path: Path,
    tv_guide_catalog: list[TvGuideEntry],
    final_channels: list[Channel],
) -> None:
    """Write CSV architecture/availability reports into Reports/."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "drm_compatibility_report.csv").write_text(
        build_drm_compatibility_csv(tv_guide_catalog, final_channels, audit_path),
        encoding="utf-8",
    )
    (reports_dir / "network_availability_report.csv").write_text(
        build_network_availability_csv(tv_guide_catalog, final_channels, audit_path),
        encoding="utf-8",
    )
