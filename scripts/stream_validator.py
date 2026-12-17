"""Stream availability and unencrypted media validation."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import httpx

from channel_fetcher import Channel

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

HTML_MARKERS = ("<!doctype html", "<html", "<head", "<body")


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


def _probe_segment(
    client: httpx.Client,
    segment_url: str,
    headers: dict[str, str],
) -> tuple[bool, int | None, str, str]:
    resp = client.get(segment_url, headers={**headers, "Range": "bytes=0-4095"})
    if resp.status_code not in (200, 206):
        return False, resp.status_code, resp.headers.get("Content-Type", ""), f"Segment HTTP {resp.status_code}"

    ct = resp.headers.get("Content-Type", "")
    data = resp.content
    if not data:
        return False, resp.status_code, ct, "Empty media segment response"
    if "text/html" in ct.lower():
        return False, resp.status_code, ct, "Segment returned HTML instead of media"
    return True, resp.status_code, ct, "OK"


def validate_single_stream(
    channel: Channel,
    timeout: float = 12.0,
    max_retries: int = 3,
    backoff: float = 1.5,
    validate_media_segments: bool = True,
    user_agent: str = "IPTV-Automation/1.0",
) -> StreamValidationResult:
    """Verify a stream URL returns actual accessible, unencrypted media."""
    checked_at = datetime.now(IST).isoformat(timespec="seconds")
    if channel.is_drm or not channel.authorized:
        return StreamValidationResult(channel, False, None, "", "DRM or unauthorized stream", checked_at)

    headers = {"User-Agent": user_agent}
    last_reason = "Unknown error"
    last_status: int | None = None
    last_ct = ""

    for attempt in range(1, max_retries + 1):
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                resp = client.get(channel.stream_url, headers=headers)
                last_status = resp.status_code
                last_ct = resp.headers.get("Content-Type", "")

                if resp.status_code != 200:
                    last_reason = f"Manifest HTTP {resp.status_code}"
                else:
                    body = resp.text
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
                            next_url = urljoin(str(resp.url), next_target)
                            # Follow one hop if this is a master playlist
                            if any(ln.startswith("#EXT-X-STREAM-INF:") for ln in lines):
                                sub = client.get(next_url, headers=headers)
                                if sub.status_code != 200:
                                    last_reason = f"Variant playlist HTTP {sub.status_code}"
                                else:
                                    sub_lines = [ln.strip() for ln in sub.text.splitlines() if ln.strip()]
                                    if not sub_lines or not sub_lines[0].startswith("#EXTM3U"):
                                        last_reason = "Variant playlist missing #EXTM3U"
                                    elif _has_drm_encryption(sub_lines):
                                        return StreamValidationResult(
                                            channel, False, sub.status_code, sub.headers.get("Content-Type", ""), "Encrypted variant HLS", checked_at
                                        )
                                    else:
                                        seg_rel = _extract_first_media_target(sub_lines)
                                        if not seg_rel:
                                            last_reason = "Variant playlist has no segments"
                                        else:
                                            ok, seg_st, seg_ct, seg_msg = _probe_segment(
                                                client, urljoin(str(sub.url), seg_rel), headers
                                            )
                                            if ok:
                                                return StreamValidationResult(
                                                    channel, True, seg_st, seg_ct, "Verified HLS variant & media segment", checked_at
                                                )
                                            last_reason = seg_msg
                            else:
                                ok, seg_st, seg_ct, seg_msg = _probe_segment(client, next_url, headers)
                                if ok:
                                    return StreamValidationResult(
                                        channel, True, seg_st, seg_ct, "Verified HLS media segment", checked_at
                                    )
                                last_reason = seg_msg
                    elif ".mpd" in channel.stream_url.lower() or "<MPD" in body[:500]:
                        # Refuse DRM DASH manifests
                        if "cenc" in body.lower() or "contentprotection" in body.lower():
                            return StreamValidationResult(
                                channel, False, last_status, last_ct, "DRM-protected DASH manifest", checked_at
                            )
                        return StreamValidationResult(channel, True, last_status, last_ct, "Unencrypted DASH manifest", checked_at)
                    else:
                        # Direct stream probe
                        if resp.content:
                            return StreamValidationResult(channel, True, last_status, last_ct, "Direct media response", checked_at)
                        last_reason = "Empty stream response"
        except httpx.HTTPError as exc:
            last_reason = f"Network error: {exc}"

        if attempt < max_retries:
            logger.debug("Retrying stream %s (%d/%d): %s", channel.name, attempt, max_retries, last_reason)
            time.sleep(backoff * attempt)

    return StreamValidationResult(channel, False, last_status, last_ct, last_reason, checked_at)


def validate_streams(
    channels: list[Channel],
    timeout: float = 12.0,
    max_retries: int = 3,
    backoff: float = 1.5,
    validate_media_segments: bool = True,
    max_concurrency: int = 6,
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
