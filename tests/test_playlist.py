"""Tests for M3U playlist generation, TV Guide ordering, variant selection, and validation."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from channel_fetcher import (  # noqa: E402
    Channel,
    canonicalize_genre,
    canonicalize_language,
    clean_display_name,
    deduplicate_channels,
    parse_m3u_content,
)
from playlist_generator import (  # noqa: E402
    generate_m3u,
    order_channels_by_tv_guide,
    select_highest_resolution_variants,
    validate_m3u,
)


def test_generate_m3u_preserves_tv_guide_order_and_playlist_name() -> None:
    # Intentionally NOT alphabetical: Zebra (#1) comes before Alpha (#2)
    ch1 = Channel(
        id="zebra",
        tvg_id="Zebra.in",
        name="Zebra TV",
        stream_url="https://example.com/zebra.m3u8",
        logo="https://example.com/zebra.png",
        genre="News",
        language="English",
        tv_guide_position=1,
    )
    ch2 = Channel(
        id="alpha",
        tvg_id="Alpha.in",
        name="Alpha Sports",
        stream_url="https://example.com/alpha.m3u8",
        logo="https://example.com/alpha.png",
        genre="Sports",
        language="Hindi",
        tv_guide_position=2,
    )
    ordered = order_channels_by_tv_guide([ch2, ch1])
    m3u = generate_m3u(ordered, epg_url="https://user.github.io/dtv_live/epg.xml", playlist_name="DTV")
    ok, errors = validate_m3u(m3u)
    assert ok, errors
    assert 'playlist-name="DTV"' in m3u
    assert m3u.index("Zebra TV") < m3u.index("Alpha Sports")


def test_canonicalize_genre_eliminates_duplicate_labels() -> None:
    assert canonicalize_genre(" entertainment ") == "Entertainment"
    assert canonicalize_genre("ENTERTAINMENT") == "Entertainment"
    assert canonicalize_genre("Entertainment (2)") == "Entertainment"
    assert canonicalize_genre("Kids (2)") == "Kids"
    assert canonicalize_genre("Business News") == "Business"
    assert canonicalize_language("\xa0Gujarati") == "Gujarati"
    assert canonicalize_language("Chattisgarhi") == "Chhattisgarhi"


def test_clean_display_name_strips_resolution_tags_only() -> None:
    assert clean_display_name("Star Plus HD (1080p) [Geo-blocked]") == "Star Plus HD"
    assert clean_display_name("Star Plus HD 1080p", strip_hd_sd=True) == "Star Plus"
    assert clean_display_name("Colors Gujarati (396p)") == "Colors Gujarati"
    assert clean_display_name("Colors Kannada HD (1080i)") == "Colors Kannada HD"
    assert clean_display_name("Sony SAB 720p") == "Sony SAB"
    assert clean_display_name("Zee TV 4K") == "Zee TV"
    assert clean_display_name("DY 365 (720p)") == "DY 365"
    assert clean_display_name("Sony Sports Ten 3 Hindi (1080p)") == "Sony Sports Ten 3 Hindi"


def test_select_highest_resolution_variants_keeps_best_verified_stream() -> None:
    sd = Channel(
        id="colors-sd",
        tvg_id="Colors.in@SD",
        name="Colors",
        stream_url="https://example.com/colors-sd.m3u8",
        genre="Entertainment",
        language="Hindi",
        tv_guide_position=11,
        verified_resolution="576p",
        resolution_rank=3,
    )
    hd = Channel(
        id="colors-hd",
        tvg_id="Colors.in@HD",
        name="Colors HD (1080p)",
        stream_url="https://example.com/colors-hd.m3u8",
        genre="Entertainment",
        language="Hindi",
        tv_guide_position=10,
        verified_resolution="1080p",
        resolution_rank=5,
    )
    regional = Channel(
        id="colors-marathi",
        tvg_id="ColorsMarathi.in@HD",
        name="Colors Marathi HD (1080p)",
        stream_url="https://example.com/colors-marathi.m3u8",
        genre="Entertainment",
        language="Marathi",
        tv_guide_position=100,
        verified_resolution="1080p",
        resolution_rank=5,
    )
    selected, audit, dups = select_highest_resolution_variants([sd, hd, regional])
    assert dups == 1
    assert len(selected) == 2
    assert len(audit) == 1
    by_lang = {c.language: c for c in selected}
    assert by_lang["Hindi"].stream_url == "https://example.com/colors-hd.m3u8"
    assert by_lang["Hindi"].name == "Colors"
    assert by_lang["Hindi"].tv_guide_position == 10
    assert by_lang["Marathi"].name == "Colors Marathi HD"


def test_deduplicate_channels_merges_and_drops_duplicates() -> None:
    ch1 = Channel(
        id="c1",
        tvg_id="Ch.One",
        name="Channel One",
        stream_url="https://example.com/live.m3u8",
        logo="",
        genre="Other",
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


def test_parse_m3u_handles_commas_inside_http_user_agent() -> None:
    raw = """#EXTM3U
#EXTINF:-1 tvg-id="DDNational.in@HD" tvg-logo="https://example.com/dd.png" http-user-agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36" group-title="General",DD National HD (1080p)
https://example.com/dd.m3u8
"""
    parsed = parse_m3u_content(raw, source_name="test")
    assert len(parsed) == 1
    assert parsed[0].name == "DD National HD"
    assert parsed[0].genre == "Entertainment"
    assert "Chrome/147" in parsed[0].http_user_agent


def test_validate_m3u_rejects_empty_res_suffix_and_dup_groups() -> None:
    ok_empty, _ = validate_m3u("#EXTM3U\n")
    assert not ok_empty

    bad_res = '#EXTM3U\n#EXTINF:-1 tvg-id="A" tvg-name="Star Plus 1080p" group-title="Entertainment (2)",Star Plus 1080p\nhttps://example.com/a.m3u8\n'
    ok_bad, errs = validate_m3u(bad_res)
    assert not ok_bad
    assert any("resolution suffix" in e for e in errs)
    assert any("duplicate numbered group" in e for e in errs)
