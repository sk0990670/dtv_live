"""TiviMate-compatible extended M3U playlist generator, variant selector, and validator."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from channel_fetcher import (
    Channel,
    CANONICAL_GENRES_ORDER,
    LANGUAGE_ORDER,
    clean_display_name,
)

ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
FORBIDDEN_RES_IN_NAME_RE = re.compile(r"\b(?:\d{3,4}[pi]|4k)\b", re.I)
FORBIDDEN_DUP_GROUP_RE = re.compile(r"\(\d+\)\s*$")


@dataclass(slots=True)
class VariantSelectionRecord:
    """Audit record when multiple resolution/mirror variants collapse to one logical channel."""

    logical_name: str
    language: str
    selected_tvg_id: str
    selected_resolution: str
    variants_considered: int
    dropped_variants: list[str]


def _sanitize_attr(value: str) -> str:
    return value.replace('"', "'").replace("\n", " ").replace("\r", " ").strip()


def _logical_channel_key(ch: Channel) -> tuple[str, str]:
    base = clean_display_name(ch.name, strip_hd_sd=True).lower()
    base_norm = re.sub(r"[^a-z0-9]", "", base)
    return (base_norm or ch.id.lower(), ch.language.strip().lower())


def select_highest_resolution_variants(
    channels: list[Channel],
) -> tuple[list[Channel], list[VariantSelectionRecord], int]:
    """Keep one highest-verified-resolution stream per logical channel & language.

    Preserves earliest TV Guide position and produces clean display names without
    resolution suffixes. Returns (selected_channels, audit_records, duplicates_removed).
    """
    groups: dict[tuple[str, str], list[Channel]] = {}
    for ch in channels:
        key = _logical_channel_key(ch)
        groups.setdefault(key, []).append(ch)

    selected: list[Channel] = []
    audit_records: list[VariantSelectionRecord] = []
    duplicates_removed = 0

    for _, variants in groups.items():
        if len(variants) == 1:
            ch = variants[0]
            ch.name = clean_display_name(ch.name, strip_hd_sd=False)
            selected.append(ch)
            continue

        # Sort candidates: highest verified resolution first, then valid logo, then earliest TV Guide pos
        ranked = sorted(
            variants,
            key=lambda c: (
                c.resolution_rank,
                1 if c.logo else 0,
                -(c.tv_guide_position if c.tv_guide_position is not None else 10**9),
                -c.source_index,
            ),
            reverse=True,
        )
        winner = ranked[0]
        earliest_pos_candidates = [v.tv_guide_position for v in variants if v.tv_guide_position is not None]
        if earliest_pos_candidates:
            winner.tv_guide_position = min(earliest_pos_candidates)
        winner.source_index = min(v.source_index for v in variants)
        if not winner.logo:
            for v in ranked[1:]:
                if v.logo:
                    winner.logo = v.logo
                    break

        # Clean merged channel name (remove HD/SD suffix when merging variants of same logical channel)
        raw_base_name = winner.tv_guide_name or winner.name
        winner.name = clean_display_name(raw_base_name, strip_hd_sd=True) or clean_display_name(raw_base_name)

        dropped = [
            f"{v.name} ({v.verified_resolution})"
            for v in ranked[1:]
        ]
        duplicates_removed += len(ranked) - 1
        audit_records.append(
            VariantSelectionRecord(
                logical_name=winner.name,
                language=winner.language,
                selected_tvg_id=winner.tvg_id,
                selected_resolution=winner.verified_resolution,
                variants_considered=len(variants),
                dropped_variants=dropped,
            )
        )
        selected.append(winner)

    return selected, audit_records, duplicates_removed


def order_channels_by_tv_guide(channels: list[Channel]) -> list[Channel]:
    """Order channels strictly by TV Guide position, then original source index.

    Never sorts alphabetically or by genre/language.
    """
    return sorted(
        channels,
        key=lambda c: (
            c.tv_guide_position if c.tv_guide_position is not None else 10**9,
            c.source_index,
        ),
    )


def generate_m3u(
    channels: list[Channel],
    epg_url: str | None = None,
    playlist_name: str = "DTV",
    preserve_order: bool = True,
) -> str:
    """Generate a TiviMate-compatible extended M3U playlist."""
    parts = ["#EXTM3U"]
    if epg_url:
        parts.append(f'x-tvg-url="{_sanitize_attr(epg_url)}"')
    if playlist_name:
        parts.append(f'playlist-name="{_sanitize_attr(playlist_name)}"')
    lines: list[str] = [" ".join(parts)]

    ordered = channels if preserve_order else order_channels_by_tv_guide(channels)

    for ch in ordered:
        tvg_id = _sanitize_attr(ch.tvg_id or ch.id)
        tvg_name = _sanitize_attr(clean_display_name(ch.name))
        tvg_logo = _sanitize_attr(ch.logo)
        tvg_lang = _sanitize_attr(ch.language)
        group_title = _sanitize_attr(ch.genre)

        ua_attr = f' http-user-agent="{_sanitize_attr(ch.http_user_agent)}"' if ch.http_user_agent else ""
        extinf = (
            f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{tvg_name}" '
            f'tvg-logo="{tvg_logo}" tvg-language="{tvg_lang}"'
            f'{ua_attr} group-title="{group_title}",{tvg_name}'
        )
        lines.append(extinf)
        lines.append(ch.stream_url.strip())

    return "\n".join(lines) + "\n"


def slugify_group(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or "other"


def generate_grouped_subplaylists(
    channels: list[Channel],
    epg_url: str | None = None,
) -> dict[str, str]:
    """Generate clean separate M3U playlists for HD, Genres, Languages, and multi-group test.

    Provides TiviMate users separate URLs without duplicating entries inside DTV.m3u.
    """
    outputs: dict[str, str] = {}

    hd_channels = [ch for ch in channels if ch.resolution_rank >= 4]
    if hd_channels:
        outputs["playlists/hd.m3u"] = generate_m3u(hd_channels, epg_url=epg_url, playlist_name="DTV HD")

    by_genre: dict[str, list[Channel]] = {}
    by_lang: dict[str, list[Channel]] = {}
    for ch in channels:
        by_genre.setdefault(ch.genre, []).append(ch)
        by_lang.setdefault(ch.language, []).append(ch)

    ordered_genres = [g for g in CANONICAL_GENRES_ORDER if g in by_genre] + sorted(
        g for g in by_genre if g not in CANONICAL_GENRES_ORDER
    )
    for genre in ordered_genres:
        outputs[f"playlists/genres/{slugify_group(genre)}.m3u"] = generate_m3u(
            by_genre[genre], epg_url=epg_url, playlist_name=f"DTV {genre}"
        )

    ordered_langs = [l for l in LANGUAGE_ORDER if l in by_lang] + sorted(
        l for l in by_lang if l not in LANGUAGE_ORDER
    )
    for lang in ordered_langs:
        outputs[f"playlists/languages/{slugify_group(lang)}.m3u"] = generate_m3u(
            by_lang[lang], epg_url=epg_url, playlist_name=f"DTV {lang}"
        )

    # Small compatibility test playlist for testing semicolon multi-group syntax in TiviMate
    sample = hd_channels[:2] or channels[:2]
    test_lines = ["#EXTM3U" + (f' x-tvg-url="{_sanitize_attr(epg_url)}"' if epg_url else "")]
    for ch in sample:
        clean_name = _sanitize_attr(clean_display_name(ch.name))
        test_lines.append(
            f'#EXTINF:-1 tvg-id="{_sanitize_attr(ch.tvg_id)}" tvg-name="{clean_name}" '
            f'tvg-logo="{_sanitize_attr(ch.logo)}" group-title="HD;{_sanitize_attr(ch.genre)};{_sanitize_attr(ch.language)}",{clean_name}'
        )
        test_lines.append(ch.stream_url.strip())
    outputs["test_multigroup.m3u"] = "\n".join(test_lines) + "\n"

    return outputs


def validate_m3u(content: str) -> tuple[bool, list[str]]:
    """Validate extended M3U syntax, required attributes, clean names/groups, and URL uniqueness."""
    errors: list[str] = []
    lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
    if not lines:
        return False, ["Playlist is empty."]
    if not lines[0].startswith("#EXTM3U"):
        errors.append("Missing #EXTM3U header on first line.")

    seen_urls: set[str] = set()
    channel_count = 0
    idx = 1
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("#EXTINF:"):
            attrs = dict(ATTR_RE.findall(line))
            for req in ("tvg-id", "tvg-name", "group-title"):
                if not attrs.get(req):
                    errors.append(f"Line {idx + 1}: missing required attribute '{req}'.")
            tvg_name = attrs.get("tvg-name", "")
            if FORBIDDEN_RES_IN_NAME_RE.search(tvg_name):
                errors.append(f"Line {idx + 1}: forbidden resolution suffix in tvg-name '{tvg_name}'.")
            if "like gecko" in tvg_name.lower() or "group-title=" in tvg_name.lower():
                errors.append(f"Line {idx + 1}: malformed attribute leaked into tvg-name '{tvg_name}'.")
            group_title = attrs.get("group-title", "")
            if FORBIDDEN_DUP_GROUP_RE.search(group_title):
                errors.append(f"Line {idx + 1}: duplicate numbered group '{group_title}'.")

            if idx + 1 >= len(lines):
                errors.append(f"Line {idx + 1}: #EXTINF missing trailing stream URL.")
                break
            url_line = lines[idx + 1]
            parsed = urlparse(url_line)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                errors.append(f"Line {idx + 2}: invalid stream URL '{url_line}'.")
            if url_line in seen_urls:
                errors.append(f"Line {idx + 2}: duplicate stream URL '{url_line}'.")
            seen_urls.add(url_line)
            channel_count += 1
            idx += 2
            continue
        if line.startswith("#"):
            idx += 1
            continue
        errors.append(f"Line {idx + 1}: unexpected standalone line '{line}'.")
        idx += 1

    if channel_count == 0:
        errors.append("Playlist contains zero channels.")

    return len(errors) == 0, errors
