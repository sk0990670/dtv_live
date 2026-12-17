"""Tests for M3U playlist generation, deduplication, and validation."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from channel_fetcher import Channel, deduplicate_channels, parse_m3u_content  # noqa: E402
from playlist_generator import generate_m3u, validate_m3u  # noqa: E402


def test_generate_and_validate_m3u() -> None:
    channels = [
        Channel(
            id="sports-1",
            tvg_id="Sports.One",
            name="Sports One",
            stream_url="https://example.com/sports.m3u8",
            logo="https://example.com/sports.png",
            genre="Sports",
            language="Hindi",
        ),
        Channel(
            id="news-1",
            tvg_id="News.One",
            name="News One",
            stream_url="https://example.com/news.m3u8",
            logo="https://example.com/news.png",
            genre="News",
            language="English",
        ),
    ]
    m3u = generate_m3u(channels, epg_url="https://user.github.io/repo/epg.xml")
    ok, errors = validate_m3u(m3u)
    assert ok, errors
    assert '#EXTM3U x-tvg-url="https://user.github.io/repo/epg.xml"' in m3u
    assert 'tvg-id="News.One"' in m3u
    assert 'group-title="Sports"' in m3u
    assert 'tvg-language="Hindi"' in m3u
    # News sorts alphabetically before Sports
    assert m3u.index("News One") < m3u.index("Sports One")


def test_deduplicate_channels_merges_and_drops_duplicates() -> None:
    ch1 = Channel(
        id="c1",
        tvg_id="Ch.One",
        name="Channel One",
        stream_url="https://example.com/live.m3u8",
        logo="",
        genre="General",
        language="English",
    )
    ch2 = Channel(
        id="c1-dup",
        tvg_id="Ch.One",
        name="Channel One HD",
        stream_url="https://example.com/live.m3u8",
        logo="https://example.com/logo.png",
        genre="News",
        language="English",
    )
    ch3 = Channel(
        id="c1-same-id",
        tvg_id="Ch.One",
        name="Channel One Mirror",
        stream_url="https://example.com/live-mirror.m3u8",
        logo="",
        genre="News",
        language="English",
    )
    result = deduplicate_channels([ch1, ch2, ch3])
    assert len(result) == 1
    assert result[0].logo == "https://example.com/logo.png"
    assert result[0].genre == "News"


def test_parse_m3u_skips_drm_kodiprop_entries() -> None:
    raw = """#EXTM3U
#EXTINF:-1 tvg-id="Free.TV" tvg-name="Free TV" group-title="News",Free TV
https://example.com/free.m3u8
#KODIPROP:inputstream.adaptive.license_type=clearkey
#EXTINF:-1 tvg-id="DRM.TV" tvg-name="DRM TV" group-title="Movies",DRM TV
https://example.com/drm.mpd
"""
    parsed = parse_m3u_content(raw, source_name="test")
    assert len(parsed) == 1
    assert parsed[0].tvg_id == "Free.TV"


def test_validate_m3u_rejects_empty_and_missing_attrs() -> None:
    ok_empty, _ = validate_m3u("#EXTM3U\n")
    assert not ok_empty

    bad = '#EXTM3U\n#EXTINF:-1 tvg-name="OnlyName",OnlyName\nhttps://example.com/a.m3u8\n'
    ok_bad, errs = validate_m3u(bad)
    assert not ok_bad
    assert any("tvg-id" in e for e in errs)
