"""Channel and EPG source adapters for authorized IPTV feeds."""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')

ISO_LANG_MAP: dict[str, str] = {
    "asm": "Assamese",
    "ben": "Bengali",
    "bho": "Bhojpuri",
    "doi": "Dogri",
    "eng": "English",
    "guj": "Gujarati",
    "hin": "Hindi",
    "kan": "Kannada",
    "kas": "Kashmiri",
    "kok": "Konkani",
    "mai": "Maithili",
    "mal": "Malayalam",
    "mar": "Marathi",
    "mni": "Manipuri",
    "nep": "Nepali",
    "ori": "Odia",
    "pan": "Punjabi",
    "san": "Sanskrit",
    "snd": "Sindhi",
    "tam": "Tamil",
    "tel": "Telugu",
    "urd": "Urdu",
}


@dataclass(slots=True)
class Channel:
    """Normalized representation of an authorized IPTV channel."""

    id: str
    tvg_id: str
    name: str
    stream_url: str
    logo: str = ""
    genre: str = "General"
    language: str = "English"
    source: str = "local"
    is_drm: bool = False
    authorized: bool = True


@dataclass(slots=True)
class Programme:
    """Normalized XMLTV EPG programme entry."""

    channel_id: str
    title: str
    start: datetime
    stop: datetime
    description: str = ""
    category: str = ""
    icon: str = ""


@dataclass(slots=True)
class SourceStatus:
    """Status summary for a single configured source."""

    source_id: str
    name: str
    source_type: str
    enabled: bool
    status: str  # "success" | "failed" | "skipped"
    channels_fetched: int = 0
    programmes_fetched: int = 0
    error: str | None = None


@dataclass(slots=True)
class FetchResult:
    """Aggregated output from all enabled sources."""

    channels: list[Channel] = field(default_factory=list)
    programmes: list[Programme] = field(default_factory=list)
    source_statuses: list[SourceStatus] = field(default_factory=list)

    @property
    def any_success(self) -> bool:
        return any(s.status == "success" for s in self.source_statuses)

    @property
    def any_failure(self) -> bool:
        return any(s.status == "failed" for s in self.source_statuses)


def normalize_epg_key(value: str) -> str:
    """Normalize channel/EPG IDs like '9XJalwa.in@SD' and '9X.Jalwa.in' to a shared key."""
    base = value.split("@", 1)[0].strip().lower()
    return re.sub(r"[^a-z0-9]", "", base)


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")
    return cleaned or "channel"


def _normalize_genre(raw_genre: str, default_genre: str = "General") -> str:
    primary = raw_genre.split(";")[0].split(",")[0].strip()
    return primary or default_genre


def _parse_datetime_ist(raw: str) -> datetime | None:
    """Parse ISO-8601 or XMLTV timestamps and convert to Asia/Kolkata."""
    text = raw.strip()
    if not text:
        return None

    xmltv_match = re.match(r"^(\d{14})(?:\s*([+-]\d{4}|Z))?$", text)
    if xmltv_match:
        dt = datetime.strptime(xmltv_match.group(1), "%Y%m%d%H%M%S")
        tz_part = xmltv_match.group(2)
        if tz_part == "Z":
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        elif tz_part:
            sign = 1 if tz_part[0] == "+" else -1
            hours = int(tz_part[1:3])
            mins = int(tz_part[3:5])
            offset = timedelta(hours=hours, minutes=mins) * sign
            from datetime import timezone

            dt = dt.replace(tzinfo=timezone(offset))
        else:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(IST)

    try:
        iso = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(IST)
    except ValueError:
        return None


def _is_valid_http_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _fetch_text_with_retry(
    url: str,
    timeout: float,
    max_retries: int,
    backoff: float,
    user_agent: str,
    headers: dict[str, str] | None = None,
) -> str:
    req_headers = {"User-Agent": user_agent}
    if headers:
        req_headers.update(headers)

    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                resp = client.get(url, headers=req_headers)
                resp.raise_for_status()
                raw = resp.content
                if url.lower().endswith(".gz") or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", errors="replace")
        except (httpx.HTTPError, OSError, ValueError) as exc:
            last_exc = exc
            logger.warning(
                "Attempt %d/%d failed for %s: %s",
                attempt,
                max_retries,
                url,
                exc,
            )
            if attempt < max_retries:
                time.sleep(backoff * attempt)

    raise RuntimeError(f"Failed to fetch {url} after {max_retries} attempts: {last_exc}")


def _normalize_channel(item: dict[str, Any], default_source: str) -> Channel | None:
    stream_url = str(item.get("stream_url") or item.get("url") or "").strip()
    name = str(item.get("name") or item.get("title") or "").strip()
    if not name or not _is_valid_http_url(stream_url):
        return None

    is_drm = bool(item.get("is_drm", False))
    authorized = bool(item.get("authorized", True))
    if is_drm or not authorized:
        logger.info("Skipping non-authorized or DRM channel: %s", name)
        return None

    cid = str(item.get("id") or _slugify(name)).strip()
    tvg_id = str(item.get("tvg_id") or cid).strip()
    genre = _normalize_genre(str(item.get("genre") or "General"))
    language = str(item.get("language") or "English").strip() or "English"
    logo = str(item.get("logo") or item.get("tvg_logo") or "").strip()
    source = str(item.get("source") or default_source).strip() or default_source

    return Channel(
        id=cid,
        tvg_id=tvg_id,
        name=name,
        stream_url=stream_url,
        logo=logo,
        genre=genre,
        language=language,
        source=source,
        is_drm=False,
        authorized=True,
    )


def _normalize_programme(item: dict[str, Any]) -> Programme | None:
    channel_id = str(item.get("channel_id") or item.get("tvg_id") or "").strip()
    title = str(item.get("title") or "").strip()
    start = _parse_datetime_ist(str(item.get("start") or ""))
    stop = _parse_datetime_ist(str(item.get("stop") or item.get("end") or ""))
    if not channel_id or not title or start is None or stop is None or stop <= start:
        return None

    return Programme(
        channel_id=channel_id,
        title=title,
        start=start,
        stop=stop,
        description=str(item.get("description") or "").strip(),
        category=str(item.get("category") or "").strip(),
        icon=str(item.get("icon") or "").strip(),
    )


def _resolve_source_url(source_cfg: dict[str, Any]) -> str:
    env_name = str(source_cfg.get("url_env") or "").strip()
    if env_name:
        env_val = os.getenv(env_name, "").strip()
        if env_val:
            return env_val
    return str(source_cfg.get("url") or "").strip()


def _resolve_source_headers(source_cfg: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    env_name = str(source_cfg.get("headers_env") or "").strip()
    if env_name:
        raw = os.getenv(env_name, "").strip()
        if raw:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                headers = {str(k): str(v) for k, v in parsed.items()}
    return headers


def _load_local_json(
    source_cfg: dict[str, Any], base_dir: Path
) -> tuple[list[Channel], list[Programme]]:
    rel_path = str(source_cfg.get("path") or "data/channels.json")
    path = Path(rel_path)
    if not path.is_absolute():
        path = base_dir / path
    if not path.exists():
        raise FileNotFoundError(f"Local source file not found: {path}")

    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_channels = payload.get("channels", []) if isinstance(payload, dict) else payload
    raw_programmes = payload.get("epg_programmes", []) if isinstance(payload, dict) else []

    source_name = str(source_cfg.get("name") or "local_json")
    channels = [
        ch
        for item in raw_channels
        if isinstance(item, dict)
        and (ch := _normalize_channel(item, source_name)) is not None
    ]
    programmes = [
        prog
        for item in raw_programmes
        if isinstance(item, dict)
        and (prog := _normalize_programme(item)) is not None
    ]
    return channels, programmes


def _load_remote_json(
    source_cfg: dict[str, Any], settings: dict[str, Any]
) -> tuple[list[Channel], list[Programme]]:
    url = _resolve_source_url(source_cfg)
    if not _is_valid_http_url(url):
        raise ValueError(f"Invalid or missing URL for remote_json source: {source_cfg.get('id')}")

    text = _fetch_text_with_retry(
        url=url,
        timeout=float(settings.get("request_timeout_seconds", 12)),
        max_retries=int(settings.get("max_retries", 3)),
        backoff=float(settings.get("retry_backoff_seconds", 1.5)),
        user_agent=str(settings.get("user_agent", "IPTV-Automation/1.0")),
        headers=_resolve_source_headers(source_cfg),
    )
    payload = json.loads(text)
    raw_channels = payload.get("channels", []) if isinstance(payload, dict) else payload
    raw_programmes = payload.get("epg_programmes", []) if isinstance(payload, dict) else []

    source_name = str(source_cfg.get("name") or "remote_json")
    channels = [
        ch
        for item in raw_channels
        if isinstance(item, dict)
        and (ch := _normalize_channel(item, source_name)) is not None
    ]
    programmes = [
        prog
        for item in raw_programmes
        if isinstance(item, dict)
        and (prog := _normalize_programme(item)) is not None
    ]
    return channels, programmes


def parse_m3u_content(
    content: str,
    source_name: str,
    default_genre: str = "General",
    default_language: str = "English",
) -> list[Channel]:
    """Parse extended M3U content into normalized Channel objects."""
    channels: list[Channel] = []
    pending_meta: dict[str, str] | None = None
    skip_next_drm = False

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#KODIPROP:"):
            lowered = line.lower()
            if "license_type" in lowered or "license_key" in lowered or "clearkey" in lowered or "widevine" in lowered:
                skip_next_drm = True
            continue
        if line.startswith("#EXTINF:"):
            attrs = dict(ATTR_RE.findall(line))
            display_name = line.split(",", 1)[1].strip() if "," in line else ""
            pending_meta = {
                "name": attrs.get("tvg-name") or display_name,
                "tvg_id": attrs.get("tvg-id") or "",
                "logo": attrs.get("tvg-logo") or "",
                "genre": _normalize_genre(attrs.get("group-title") or "", default_genre),
                "language": attrs.get("tvg-language") or default_language,
            }
            continue
        if line.startswith("#"):
            continue

        if pending_meta is not None:
            if not skip_next_drm and _is_valid_http_url(line):
                name = pending_meta["name"] or _slugify(line)
                cid = _slugify(pending_meta["tvg_id"] or name)
                tvg_id = pending_meta["tvg_id"] or cid
                channels.append(
                    Channel(
                        id=cid,
                        tvg_id=tvg_id,
                        name=name,
                        stream_url=line,
                        logo=pending_meta["logo"],
                        genre=pending_meta["genre"],
                        language=pending_meta["language"],
                        source=source_name,
                    )
                )
            pending_meta = None
            skip_next_drm = False

    return channels


def _enrich_languages_from_feeds(
    channels: list[Channel],
    feeds_url: str,
    settings: dict[str, Any],
) -> None:
    """Enrich channel languages from iptv-org feeds.json metadata (best-effort)."""
    if not _is_valid_http_url(feeds_url) or not channels:
        return

    try:
        raw = _fetch_text_with_retry(
            url=feeds_url,
            timeout=max(12.0, float(settings.get("request_timeout_seconds", 8))),
            max_retries=int(settings.get("max_retries", 2)),
            backoff=float(settings.get("retry_backoff_seconds", 1.0)),
            user_agent=str(settings.get("user_agent", "IPTV-Automation/1.0")),
        )
        feeds = json.loads(raw)
        if not isinstance(feeds, list):
            return
    except Exception as exc:
        logger.warning("Optional feeds language enrichment skipped (%s): %s", feeds_url, exc)
        return

    lang_by_feed: dict[str, str] = {}
    lang_by_channel: dict[str, str] = {}
    for entry in feeds:
        if not isinstance(entry, dict):
            continue
        ch_id = str(entry.get("channel") or "").strip()
        feed_id = str(entry.get("id") or "").strip()
        langs = entry.get("languages") or []
        if not ch_id or not isinstance(langs, list) or not langs:
            continue
        lang_code = str(langs[0]).strip().lower()
        lang_name = ISO_LANG_MAP.get(lang_code, lang_code.upper())
        if feed_id:
            lang_by_feed[f"{ch_id}@{feed_id}".lower()] = lang_name
        if entry.get("is_main") or ch_id.lower() not in lang_by_channel:
            lang_by_channel[ch_id.lower()] = lang_name

    for ch in channels:
        key_full = ch.tvg_id.strip().lower()
        key_base = ch.tvg_id.split("@", 1)[0].strip().lower()
        matched_lang = lang_by_feed.get(key_full) or lang_by_channel.get(key_base)
        if matched_lang:
            ch.language = matched_lang


def _load_remote_m3u(
    source_cfg: dict[str, Any], settings: dict[str, Any]
) -> tuple[list[Channel], list[Programme]]:
    url = _resolve_source_url(source_cfg)
    if not _is_valid_http_url(url):
        raise ValueError(f"Invalid or missing URL for remote_m3u source: {source_cfg.get('id')}")

    text = _fetch_text_with_retry(
        url=url,
        timeout=max(12.0, float(settings.get("request_timeout_seconds", 12))),
        max_retries=int(settings.get("max_retries", 3)),
        backoff=float(settings.get("retry_backoff_seconds", 1.5)),
        user_agent=str(settings.get("user_agent", "IPTV-Automation/1.0")),
        headers=_resolve_source_headers(source_cfg),
    )
    channels = parse_m3u_content(
        content=text,
        source_name=str(source_cfg.get("name") or "remote_m3u"),
        default_genre=str(source_cfg.get("default_genre") or "General"),
        default_language=str(source_cfg.get("default_language") or "English"),
    )
    feeds_url = str(source_cfg.get("feeds_url") or "").strip()
    if feeds_url:
        _enrich_languages_from_feeds(channels, feeds_url, settings)
    return channels, []


def parse_xmltv_programmes(
    xml_text: str, epg_days: int = 3, reference_now: datetime | None = None
) -> list[Programme]:
    """Parse XMLTV XML into Programme objects filtered to [today, today + epg_days)."""
    root = ET.fromstring(xml_text)
    now_ist = (reference_now or datetime.now(IST)).astimezone(IST)
    window_start = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
    window_end = window_start + timedelta(days=max(1, epg_days))

    programmes: list[Programme] = []
    for elem in root.findall("programme"):
        cid = (elem.attrib.get("channel") or "").strip()
        start = _parse_datetime_ist(elem.attrib.get("start") or "")
        stop = _parse_datetime_ist(elem.attrib.get("stop") or "")
        title_el = elem.find("title")
        title = (title_el.text or "").strip() if title_el is not None else ""
        if not cid or not title or start is None or stop is None or stop <= start:
            continue
        if stop <= window_start or start >= window_end:
            continue

        desc_el = elem.find("desc")
        cat_el = elem.find("category")
        icon_el = elem.find("icon")
        programmes.append(
            Programme(
                channel_id=cid,
                title=title,
                start=start,
                stop=stop,
                description=(desc_el.text or "").strip() if desc_el is not None else "",
                category=(cat_el.text or "").strip() if cat_el is not None else "",
                icon=(icon_el.attrib.get("src") or "").strip() if icon_el is not None else "",
            )
        )
    return programmes


def _load_remote_xmltv(
    source_cfg: dict[str, Any], settings: dict[str, Any]
) -> tuple[list[Channel], list[Programme]]:
    url = _resolve_source_url(source_cfg)
    if not _is_valid_http_url(url):
        raise ValueError(f"Invalid or missing URL for remote_xmltv source: {source_cfg.get('id')}")

    text = _fetch_text_with_retry(
        url=url,
        timeout=max(20.0, float(settings.get("request_timeout_seconds", 12))),
        max_retries=int(settings.get("max_retries", 3)),
        backoff=float(settings.get("retry_backoff_seconds", 1.5)),
        user_agent=str(settings.get("user_agent", "IPTV-Automation/1.0")),
        headers=_resolve_source_headers(source_cfg),
    )
    epg_days = int(settings.get("epg_days", 3))
    programmes = parse_xmltv_programmes(text, epg_days=epg_days)
    return [], programmes


def deduplicate_channels(channels: list[Channel]) -> list[Channel]:
    """Remove duplicate channels by stream URL and normalized channel identity."""
    by_url: dict[str, Channel] = {}
    for ch in channels:
        url_key = ch.stream_url.strip()
        existing = by_url.get(url_key)
        if existing is None:
            by_url[url_key] = ch
            continue
        if not existing.logo and ch.logo:
            existing.logo = ch.logo
        if existing.genre == "General" and ch.genre != "General":
            existing.genre = ch.genre

    deduped: list[Channel] = []
    seen_identities: set[tuple[str, str]] = set()
    for ch in by_url.values():
        ident = (ch.tvg_id.lower(), ch.language.lower())
        if ident in seen_identities:
            logger.info("Removing duplicate channel entry: %s (%s)", ch.name, ch.tvg_id)
            continue
        seen_identities.add(ident)
        deduped.append(ch)
    return deduped


def fetch_all_sources(config_path: Path, base_dir: Path) -> tuple[FetchResult, dict[str, Any]]:
    """Load sources.json and execute every enabled source adapter safely."""
    config = json.loads(config_path.read_text(encoding="utf-8"))
    settings = config.get("settings", {})
    sources = config.get("sources", [])

    result = FetchResult()

    for src in sources:
        src_id = str(src.get("id") or "unknown")
        src_name = str(src.get("name") or src_id)
        src_type = str(src.get("type") or "")
        enabled = bool(src.get("enabled", False))
        authorized = bool(src.get("authorized", False))

        if not enabled:
            result.source_statuses.append(
                SourceStatus(src_id, src_name, src_type, False, "skipped")
            )
            continue

        if not authorized:
            msg = f"Source {src_id} is not marked authorized=true; refusing to fetch."
            logger.error(msg)
            result.source_statuses.append(
                SourceStatus(src_id, src_name, src_type, True, "failed", error=msg)
            )
            continue

        try:
            if src_type == "local_json":
                channels, programmes = _load_local_json(src, base_dir)
            elif src_type == "remote_json":
                channels, programmes = _load_remote_json(src, settings)
            elif src_type == "remote_m3u":
                channels, programmes = _load_remote_m3u(src, settings)
            elif src_type == "remote_xmltv":
                channels, programmes = _load_remote_xmltv(src, settings)
            else:
                raise ValueError(f"Unsupported source adapter type: {src_type}")

            result.channels.extend(channels)
            result.programmes.extend(programmes)
            result.source_statuses.append(
                SourceStatus(
                    source_id=src_id,
                    name=src_name,
                    source_type=src_type,
                    enabled=True,
                    status="success",
                    channels_fetched=len(channels),
                    programmes_fetched=len(programmes),
                )
            )
            logger.info(
                "Source '%s' succeeded: %d channels, %d programmes",
                src_id,
                len(channels),
                len(programmes),
            )
        except Exception as exc:
            logger.exception("Source '%s' failed: %s", src_id, exc)
            result.source_statuses.append(
                SourceStatus(
                    source_id=src_id,
                    name=src_name,
                    source_type=src_type,
                    enabled=True,
                    status="failed",
                    error=str(exc),
                )
            )

    result.channels = deduplicate_channels(result.channels)
    return result, settings
