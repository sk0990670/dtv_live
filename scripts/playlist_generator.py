"""TiviMate-compatible extended M3U playlist generator and validator."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from channel_fetcher import Channel

ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')


def _sanitize_attr(value: str) -> str:
    return value.replace('"', "'").replace("\n", " ").replace("\r", " ").strip()


def generate_m3u(channels: list[Channel], epg_url: str | None = None) -> str:
    """Generate an extended M3U playlist organized by genre and language."""
    header = "#EXTM3U"
    if epg_url:
        header = f'#EXTM3U x-tvg-url="{_sanitize_attr(epg_url)}"'

    lines: list[str] = [header]
    sorted_channels = sorted(
        channels,
        key=lambda c: (c.genre.lower(), c.language.lower(), c.name.lower(), c.tvg_id.lower()),
    )

    for ch in sorted_channels:
        tvg_id = _sanitize_attr(ch.tvg_id or ch.id)
        tvg_name = _sanitize_attr(ch.name)
        tvg_logo = _sanitize_attr(ch.logo)
        tvg_lang = _sanitize_attr(ch.language)
        group_title = _sanitize_attr(ch.genre)

        extinf = (
            f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{tvg_name}" '
            f'tvg-logo="{tvg_logo}" tvg-language="{tvg_lang}" '
            f'group-title="{group_title}",{tvg_name}'
        )
        lines.append(extinf)
        lines.append(ch.stream_url.strip())

    return "\n".join(lines) + "\n"


def validate_m3u(content: str) -> tuple[bool, list[str]]:
    """Validate extended M3U syntax, required attributes, and URL uniqueness."""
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
