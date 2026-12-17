"""Stream availability, unencrypted media, and logo validation."""

from __future__ import annotations

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote_plus, urljoin
from zoneinfo import ZoneInfo

import httpx

from channel_fetcher import Channel

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

HTML_MARKERS = ("<!doctype html", "<html", "<head", "<body")
MAX_MANIFEST_BYTES = 512 * 1024  # 512 KB cap for playlists
MAX_SEGMENT_BYTES = 4096         # 4 KB probe for media segments
MAX_LOGO_BYTES = 4096


@dataclass(slots=True)
class StreamValidationResult:
    """Health result for a single channel stream."""

    channel: Channel
    is_working: bool
    status_code: int | None
    content_type: str
    reason: str
    checked_at: str


def _looks_like_html(text: str, content_type: str) -> bool:
    if "text/html" in content_type.lower():
        return True
    sample = text.lstrip()[:120].lower()
    return any(sample.startswith(marker) for marker in HTML_MARKERS)


def _has_drm_encryption(playlist_lines: list[str]) -> bool:
    for line in playlist_lines:
        if line.startswith("#EXT-X-SESSION-KEY:"):
            return True
        if line.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in line.upper():
            return True
    return False


def _extract_first_media_target(playlist_lines: list[str]) -> str | None:
    for line in playlist_lines:
        if not line or line.startswith("#"):
            continue
        return line
    return None


def _bounded_get(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    max_bytes: int,
    max_seconds: float,
) -> tuple[int, str, str, bytes]:
    """Perform a GET request reading at most max_bytes so live streams never hang."""
    deadline = time.monotonic() + max_seconds
    chunks: list[bytes] = []
    total = 0
    with client.stream("GET", url, headers=headers) as resp:
        status = resp.status_code
        ct = resp.headers.get("Content-Type", "")
        final_url = str(resp.url)
        if status in (200, 206):
            for chunk in resp.iter_bytes():
                if not chunk:
                    continue
                remaining = max_bytes - total
                if remaining <= 0:
                    break
                chunks.append(chunk[:remaining])
                total += min(len(chunk), remaining)
                if total >= max_bytes or time.monotonic() > deadline:
                    break
    return status, ct, final_url, b"".join(chunks)


def _probe_segment(
    client: httpx.Client,
    segment_url: str,
    headers: dict[str, str],
    timeout: float,
) -> tuple[bool, int | None, str, str]:
    status, ct, _, data = _bounded_get(
        client,
        segment_url,
        {**headers, "Range": "bytes=0-4095"},
        max_bytes=MAX_SEGMENT_BYTES,
        max_seconds=timeout,
    )
    if status not in (200, 206):
        return False, status, ct, f"Segment HTTP {status}"
    if not data:
        return False, status, ct, "Empty media segment response"
    if "text/html" in ct.lower() or _looks_like_html(data.decode("utf-8", "ignore"), ct):
        return False, status, ct, "Segment returned HTML instead of media"
    return True, status, ct, "OK"


def validate_single_stream(
    channel: Channel,
    timeout: float = 8.0,
    max_retries: int = 2,
    backoff: float = 1.0,
    validate_media_segments: bool = True,
    user_agent: str = "IPTV-Automation/1.0",
) -> StreamValidationResult:
    """Verify a stream URL returns actual accessible, unencrypted media."""
    checked_at = datetime.now(IST).isoformat(timespec="seconds")
    if channel.is_drm or not channel.authorized:
        return StreamValidationResult(channel, False, None, "", "DRM or unauthorized stream", checked_at)

    headers = {"User-Agent": user_agent}
    hx_timeout = httpx.Timeout(connect=min(5.0, timeout), read=timeout, write=5.0, pool=5.0)
    last_reason = "Unknown error"
    last_status: int | None = None
    last_ct = ""

    for attempt in range(1, max_retries + 1):
        try:
            with httpx.Client(timeout=hx_timeout, follow_redirects=True) as client:
                status, last_ct, final_url, raw = _bounded_get(
                    client, channel.stream_url, headers, MAX_MANIFEST_BYTES, timeout
                )
                last_status = status

                if status != 200:
                    last_reason = f"Manifest HTTP {status}"
                else:
                    body = raw.decode("utf-8", errors="ignore")
                    if _looks_like_html(body, last_ct):
                        return StreamValidationResult(
                            channel, False, last_status, last_ct, "HTML response instead of stream", checked_at
                        )

                    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
                    if lines and lines[0].startswith("#EXTM3U"):
                        if _has_drm_encryption(lines):
                            return StreamValidationResult(
                                channel, False, last_status, last_ct, "Encrypted HLS (#EXT-X-KEY)", checked_at
                            )

                        if not validate_media_segments:
                            return StreamValidationResult(channel, True, last_status, last_ct, "Valid HLS manifest", checked_at)

                        next_target = _extract_first_media_target(lines)
                        if not next_target:
                            last_reason = "HLS playlist contains no media or variant entries"
                        else:
                            next_url = urljoin(final_url, next_target)
                            if any(ln.startswith("#EXT-X-STREAM-INF:") for ln in lines):
                                sub_st, sub_ct, sub_url, sub_raw = _bounded_get(
                                    client, next_url, headers, MAX_MANIFEST_BYTES, timeout
                                )
                                if sub_st != 200:
                                    last_reason = f"Variant playlist HTTP {sub_st}"
                                else:
                                    sub_body = sub_raw.decode("utf-8", errors="ignore")
                                    sub_lines = [ln.strip() for ln in sub_body.splitlines() if ln.strip()]
                                    if not sub_lines or not sub_lines[0].startswith("#EXTM3U"):
                                        last_reason = "Variant playlist missing #EXTM3U"
                                    elif _has_drm_encryption(sub_lines):
                                        return StreamValidationResult(
                                            channel, False, sub_st, sub_ct, "Encrypted variant HLS", checked_at
                                        )
                                    else:
                                        seg_rel = _extract_first_media_target(sub_lines)
                                        if not seg_rel:
                                            last_reason = "Variant playlist has no segments"
                                        else:
                                            ok, seg_st, seg_ct, seg_msg = _probe_segment(
                                                client, urljoin(sub_url, seg_rel), headers, timeout
                                            )
                                            if ok:
                                                return StreamValidationResult(
                                                    channel, True, seg_st, seg_ct, "Verified HLS variant & media segment", checked_at
                                                )
                                            last_reason = seg_msg
                            else:
                                ok, seg_st, seg_ct, seg_msg = _probe_segment(client, next_url, headers, timeout)
                                if ok:
                                    return StreamValidationResult(
                                        channel, True, seg_st, seg_ct, "Verified HLS media segment", checked_at
                                    )
                                last_reason = seg_msg
                    elif ".mpd" in channel.stream_url.lower() or "<MPD" in body[:500]:
                        if "cenc" in body.lower() or "contentprotection" in body.lower():
                            return StreamValidationResult(
                                channel, False, last_status, last_ct, "DRM-protected DASH manifest", checked_at
                            )
                        return StreamValidationResult(channel, True, last_status, last_ct, "Unencrypted DASH manifest", checked_at)
                    else:
                        if raw and ("video/" in last_ct.lower() or "octet-stream" in last_ct.lower()):
                            return StreamValidationResult(channel, True, last_status, last_ct, "Direct media stream", checked_at)
                        last_reason = f"Unsupported or empty response ({last_ct or 'unknown'})"
        except (httpx.HTTPError, OSError) as exc:
            last_reason = f"Network error: {exc}"

        if attempt < max_retries:
            logger.debug("Retrying stream %s (%d/%d): %s", channel.name, attempt, max_retries, last_reason)
            time.sleep(backoff * attempt)

    return StreamValidationResult(channel, False, last_status, last_ct, last_reason, checked_at)


def validate_streams(
    channels: list[Channel],
    timeout: float = 8.0,
    max_retries: int = 2,
    backoff: float = 1.0,
    validate_media_segments: bool = True,
    max_concurrency: int = 24,
    user_agent: str = "IPTV-Automation/1.0",
) -> list[StreamValidationResult]:
    """Validate all candidate channels concurrently, preserving input order."""
    if not channels:
        return []

    results_by_idx: dict[int, StreamValidationResult] = {}
    workers = max(1, min(max_concurrency, len(channels)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(
                validate_single_stream,
                ch,
                timeout,
                max_retries,
                backoff,
                validate_media_segments,
                user_agent,
            ): idx
            for idx, ch in enumerate(channels)
        }
        for fut in as_completed(future_map):
            idx = future_map[fut]
            results_by_idx[idx] = fut.result()

    return [results_by_idx[i] for i in range(len(channels))]


def build_fallback_logo_url(channel_name: str) -> str:
    """Create a reliable PNG badge URL when a channel logo is missing or broken."""
    clean = re.sub(r"\s*\([^)]*\)", "", channel_name).strip()[:18] or "TV"
    return f"https://dummyimage.com/256x256/0f172a/38bdf8.png&text={quote_plus(clean)}"


def _check_single_logo(url: str, timeout: float, user_agent: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    hx_timeout = httpx.Timeout(connect=min(4.0, timeout), read=timeout, write=4.0, pool=4.0)
    try:
        with httpx.Client(timeout=hx_timeout, follow_redirects=True) as client:
            status, ct, _, data = _bounded_get(
                client,
                url,
                {"User-Agent": user_agent, "Range": "bytes=0-1023"},
                max_bytes=MAX_LOGO_BYTES,
                max_seconds=timeout,
            )
            if status not in (200, 206):
                return False
            ct_lower = ct.lower()
            return ("image/" in ct_lower or "octet-stream" in ct_lower) and len(data) > 0
    except (httpx.HTTPError, OSError):
        return False


def ensure_valid_logos(
    results: list[StreamValidationResult],
    timeout: float = 5.0,
    max_concurrency: int = 24,
    user_agent: str = "TiviMate/4.7.0",
) -> int:
    """Verify logo URLs for working channels and replace broken ones with PNG badges."""
    working = [r.channel for r in results if r.is_working]
    if not working:
        return 0

    unique_urls = sorted({ch.logo for ch in working if ch.logo})
    url_ok: dict[str, bool] = {}
    if unique_urls:
        workers = max(1, min(max_concurrency, len(unique_urls)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fut_map = {
                pool.submit(_check_single_logo, u, timeout, user_agent): u
                for u in unique_urls
            }
            for fut in as_completed(fut_map):
                url_ok[fut_map[fut]] = fut.result()

    replaced = 0
    for ch in working:
        if not ch.logo or not url_ok.get(ch.logo, False):
            ch.logo = build_fallback_logo_url(ch.name)
            replaced += 1
    return replaced
