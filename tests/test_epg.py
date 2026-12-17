"""Tests for XMLTV EPG generation, timezone formatting, and channel matching."""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from channel_fetcher import Channel, Programme, parse_xmltv_programmes  # noqa: E402
from epg_generator import generate_epg, validate_xmltv  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def test_generate_epg_matches_tvg_ids_and_never_invents_programmes() -> None:
    channels = [
        Channel(
            id="ch-a",
            tvg_id="Channel.A",
            name="Channel A",
            stream_url="https://example.com/a.m3u8",
            logo="https://example.com/a.png",
            genre="News",
            language="English",
        ),
        Channel(
            id="ch-b",
            tvg_id="Channel.B",
            name="Channel B",
            stream_url="https://example.com/b.m3u8",
            genre="Entertainment",
            language="Hindi",
        ),
    ]
    programmes = [
        Programme(
            channel_id="Channel.A",
            title="Morning News",
            start=datetime(2026, 12, 17, 8, 0, tzinfo=IST),
            stop=datetime(2026, 12, 17, 9, 0, tzinfo=IST),
            description="Hourly headlines",
        ),
        Programme(
            channel_id="Unknown.Channel",
            title="Should Be Ignored",
            start=datetime(2026, 12, 17, 9, 0, tzinfo=IST),
            stop=datetime(2026, 12, 17, 10, 0, tzinfo=IST),
        ),
    ]

    xml_text, epg_ch_count = generate_epg(channels, programmes)
    assert epg_ch_count == 1  # Only Channel.A has authorized programmes

    ok, errors = validate_xmltv(xml_text, expected_tvg_ids={"Channel.A", "Channel.B"})
    assert ok, errors

    root = ET.fromstring(xml_text)
    progs = root.findall("programme")
    assert len(progs) == 1
    assert progs[0].attrib["channel"] == "Channel.A"
    assert progs[0].attrib["start"].endswith("+0530")
    assert progs[0].attrib["stop"].endswith("+0530")


def test_parse_xmltv_programmes_filters_to_3_day_window() -> None:
    ref_now = datetime(2026, 12, 17, 4, 0, tzinfo=IST)
    xml_input = """<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <programme start="20261217060000 +0530" stop="20261217070000 +0530" channel="Ch.1">
    <title>Today Show</title>
  </programme>
  <programme start="20261219120000 +0530" stop="20261219130000 +0530" channel="Ch.1">
    <title>Day After Show</title>
  </programme>
  <programme start="20261221080000 +0530" stop="20261221090000 +0530" channel="Ch.1">
    <title>Out Of Window Show</title>
  </programme>
</tv>
"""
    progs = parse_xmltv_programmes(xml_input, epg_days=3, reference_now=ref_now)
    titles = [p.title for p in progs]
    assert titles == ["Today Show", "Day After Show"]


def test_validate_xmltv_catches_missing_tvg_id() -> None:
    xml_text, _ = generate_epg(
        [Channel(id="a", tvg_id="A.1", name="A", stream_url="https://example.com/a.m3u8")],
        [],
    )
    ok, errors = validate_xmltv(xml_text, expected_tvg_ids={"A.1", "B.2"})
    assert not ok
    assert any("B.2" in e for e in errors)


def test_generate_epg_matches_normalized_sd_and_dotted_ids() -> None:
    channels = [
        Channel(
            id="9x-jalwa",
            tvg_id="9XJalwa.in@SD",
            name="9X Jalwa (1080p)",
            stream_url="https://example.com/9xjalwa.m3u8",
            genre="Music",
            language="Hindi",
        ),
    ]
    programmes = [
        Programme(
            channel_id="9X.Jalwa.in",
            title="Bollywood Hits",
            start=datetime(2026, 12, 17, 10, 0, tzinfo=IST),
            stop=datetime(2026, 12, 17, 11, 0, tzinfo=IST),
        )
    ]
    xml_text, count = generate_epg(channels, programmes)
    assert count == 1
    ok, errors = validate_xmltv(xml_text, expected_tvg_ids={"9XJalwa.in@SD"})
    assert ok, errors
    assert 'channel="9XJalwa.in@SD"' in xml_text
