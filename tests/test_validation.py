"""Tests for stream validation, empty-source handling, file preservation, and workflow YAML."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from channel_fetcher import Channel, TvGuideEntry, _load_tv_guide_db, _save_tv_guide_db  # noqa: E402
from main import run_pipeline  # noqa: E402
from report_generator import build_drm_compatibility_csv, build_network_availability_csv  # noqa: E402
from stream_validator import StreamValidationResult, ensure_valid_logos, validate_single_stream  # noqa: E402


def _patch_httpx_client(monkeypatch, handler) -> None:
    transport = httpx.MockTransport(handler)
    orig_client = httpx.Client

    def fake_client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", fake_client)


def test_stream_validator_rejects_html_200_and_encrypted_hls(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/html":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text="<html>Login</html>")
        if request.url.path == "/drm.m3u8":
            body = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="https://example.com/key"\nseg1.ts\n'
            return httpx.Response(200, headers={"Content-Type": "application/vnd.apple.mpegurl"}, text=body)
        if request.url.path == "/master.m3u8":
            body = (
                "#EXTM3U\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\nlow.m3u8\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=3200000,RESOLUTION=1920x1080\nhigh.m3u8\n"
            )
            return httpx.Response(200, headers={"Content-Type": "application/vnd.apple.mpegurl"}, text=body)
        if request.url.path == "/high.m3u8":
            return httpx.Response(200, headers={"Content-Type": "application/vnd.apple.mpegurl"}, text="#EXTM3U\n#EXTINF:6.0,\nseg1.ts\n")
        if request.url.path == "/seg1.ts":
            return httpx.Response(200, headers={"Content-Type": "video/MP2T"}, content=b"\x47\x40\x00\x10" * 16)
        return httpx.Response(404)

    _patch_httpx_client(monkeypatch, handler)

    html_ch = Channel(id="h", tvg_id="H", name="HTML", stream_url="https://mock.test/html")
    drm_ch = Channel(id="d", tvg_id="D", name="DRM", stream_url="https://mock.test/drm.m3u8")
    ok_ch = Channel(id="o", tvg_id="O", name="Open", stream_url="https://mock.test/master.m3u8")

    assert not validate_single_stream(html_ch, max_retries=1).is_working
    assert not validate_single_stream(drm_ch, max_retries=1).is_working
    res_ok = validate_single_stream(ok_ch, max_retries=1)
    assert res_ok.is_working, res_ok.reason
    assert res_ok.verified_resolution == "1080p"
    assert res_ok.resolution_rank == 5


def test_empty_source_preserves_existing_valid_files(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "public"
    data_dir.mkdir()
    out_dir.mkdir()

    (data_dir / "channels.json").write_text(json.dumps({"channels": []}), encoding="utf-8")
    (data_dir / "sources.json").write_text(
        json.dumps(
            {
                "settings": {"max_retries": 1},
                "sources": [
                    {
                        "id": "empty-local",
                        "name": "Empty Local",
                        "type": "local_json",
                        "enabled": True,
                        "authorized": True,
                        "path": str(data_dir / "channels.json"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    prev_m3u = '#EXTM3U\n#EXTINF:-1 tvg-id="Keep.1" tvg-name="Keep" group-title="News",Keep\nhttps://example.com/keep.m3u8\n'
    prev_epg = '<?xml version="1.0" encoding="UTF-8"?>\n<tv><channel id="Keep.1"><display-name>Keep</display-name></channel></tv>\n'
    prev_status = '{"last_successful_update": "2026-12-16T04:00:00+05:30"}\n'

    (out_dir / "playlist.m3u").write_text(prev_m3u, encoding="utf-8")
    (out_dir / "epg.xml").write_text(prev_epg, encoding="utf-8")
    (out_dir / "last-update.json").write_text(prev_status, encoding="utf-8")

    exit_code = run_pipeline(
        config_path=data_dir / "sources.json",
        base_dir=tmp_path,
        output_dir=out_dir,
    )
    assert exit_code == 1
    assert (out_dir / "playlist.m3u").read_text(encoding="utf-8") == prev_m3u
    assert (out_dir / "epg.xml").read_text(encoding="utf-8") == prev_epg
    assert (out_dir / "last-update.json").read_text(encoding="utf-8") == prev_status


def test_pipeline_publishes_valid_outputs_when_source_succeeds(tmp_path: Path, monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/live.m3u8":
            return httpx.Response(200, text="#EXTM3U\n#EXTINF:4.0,\nchunk.ts\n")
        if request.url.path == "/chunk.ts":
            return httpx.Response(200, headers={"Content-Type": "video/MP2T"}, content=b"TSDATA")
        return httpx.Response(404)

    _patch_httpx_client(monkeypatch, handler)

    data_dir = tmp_path / "data"
    out_dir = tmp_path / "public"
    data_dir.mkdir()
    out_dir.mkdir()

    (data_dir / "channels.json").write_text(
        json.dumps(
            {
                "channels": [
                    {
                        "id": "demo-1",
                        "tvg_id": "Demo.1",
                        "name": "Demo One",
                        "genre": "News",
                        "language": "English",
                        "stream_url": "https://mock.test/live.m3u8",
                        "authorized": True,
                        "is_drm": False,
                    }
                ],
                "epg_programmes": [
                    {
                        "channel_id": "Demo.1",
                        "title": "Daily Bulletin",
                        "start": "2026-12-17T08:00:00+05:30",
                        "stop": "2026-12-17T09:00:00+05:30",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "sources.json").write_text(
        json.dumps(
            {
                "settings": {"max_retries": 1, "validate_media_segments": True},
                "sources": [
                    {
                        "id": "local",
                        "name": "Local",
                        "type": "local_json",
                        "enabled": True,
                        "authorized": True,
                        "path": str(data_dir / "channels.json"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    exit_code = run_pipeline(
        config_path=data_dir / "sources.json",
        base_dir=tmp_path,
        output_dir=out_dir,
        epg_url_header="https://example.github.io/iptv/epg.xml",
    )
    assert exit_code == 0
    assert "Demo.1" in (out_dir / "DTV.m3u").read_text(encoding="utf-8")
    assert "Demo.1" in (out_dir / "playlist.m3u").read_text(encoding="utf-8")
    assert "Daily Bulletin" in (out_dir / "epg.xml").read_text(encoding="utf-8")
    assert (out_dir / "validation_report.json").exists()
    assert (out_dir / "tv_guide_order_comparison.csv").exists()
    status = json.loads((out_dir / "last-update.json").read_text(encoding="utf-8"))
    assert status["working_authorized_streams"] == 1
    assert status["epg_channel_count"] == 1
    assert status["timezone"] == "Asia/Kolkata"


def test_github_actions_workflow_yaml_is_valid() -> None:
    wf_path = ROOT / ".github" / "workflows" / "daily-update.yml"
    data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    # PyYAML parses bare `on` key as boolean True in YAML 1.1
    on_block = data.get("on") or data.get(True)
    assert on_block is not None
    assert "workflow_dispatch" in on_block
    sched = on_block["schedule"]
    assert sched[0]["cron"] == "0 4 * * *"
    assert sched[0]["timezone"] == "Asia/Kolkata"
    assert data["permissions"]["pages"] == "write"
    assert data["permissions"]["id-token"] == "write"


def test_ensure_valid_logos_clears_broken_logo(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/good.png":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"PNG")
        return httpx.Response(400, headers={"Content-Type": "text/plain"}, text="Bad size")

    _patch_httpx_client(monkeypatch, handler)
    ch_good = Channel(id="g", tvg_id="G", name="Good TV", stream_url="https://m.test/g.m3u8", logo="https://m.test/good.png")
    ch_bad = Channel(id="b", tvg_id="B", name="Bad TV", stream_url="https://m.test/b.m3u8", logo="https://m.test/bad.png")
    results = [
        StreamValidationResult(ch_good, True, 200, "video/MP2T", "OK", "2026-12-17T12:00:00+05:30"),
        StreamValidationResult(ch_bad, True, 200, "video/MP2T", "OK", "2026-12-17T12:00:00+05:30"),
    ]
    missing = ensure_valid_logos(results)
    assert missing == 1
    assert ch_good.logo == "https://m.test/good.png"
    assert ch_bad.logo == ""


def test_tv_guide_db_persistence_and_reports(tmp_path: Path) -> None:
    db_path = tmp_path / "tv_guide_db.json"
    entries = [
        TvGuideEntry(
            position=1,
            id="301998",
            name="Star Plus HD",
            clean_name="Star Plus HD",
            thumbnail="",
            genre="Entertainment",
            raw_genres=["Entertainment"],
            language="Hindi",
            vendor="JioStar",
        ),
        TvGuideEntry(
            position=5,
            id="300266",
            name="Sony Entertainment Television HD",
            clean_name="Sony Entertainment Television HD",
            thumbnail="",
            genre="Entertainment",
            raw_genres=["Entertainment"],
            language="Hindi",
            vendor="Sony",
        ),
    ]
    _save_tv_guide_db(db_path, entries)
    loaded = _load_tv_guide_db(db_path)
    assert loaded["301998"].position == 1
    assert loaded["300266"].position == 5

    playable = [
        Channel(
            id="sony-hd",
            tvg_id="300266",
            name="Sony Entertainment Television HD",
            stream_url="https://example.com/sony.m3u8",
            genre="Entertainment",
            language="Hindi",
            tv_guide_position=5,
            tv_guide_id="300266",
            verified_resolution="1080p",
            resolution_rank=5,
        )
    ]
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps({"audited_channels": []}), encoding="utf-8")

    drm_csv = build_drm_compatibility_csv(entries, playable, audit_path)
    net_csv = build_network_availability_csv(entries, playable, audit_path)
    assert "EXCLUDED_DRM_OR_COOKIE_RESTRICTED" in drm_csv
    assert "PLAYABLE_AUTHORIZED_FTA" in drm_csv
    assert "Star,1," in net_csv
    assert "Sony,1," in net_csv

    from report_generator import build_final_unique_id_reconciliation_csv

    recon_csv = build_final_unique_id_reconciliation_csv(entries, playable, [], audit_path, {"300266"})
    assert "301998,Star Plus HD,1,no,not_available_unencrypted" in recon_csv
    assert "300266,Sony Entertainment Television HD,5,yes,playable_authorized_fta (1080p)" in recon_csv
