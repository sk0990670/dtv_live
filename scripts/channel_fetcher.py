"""Channel, TV Guide catalog, and EPG source adapters for authorized IPTV feeds."""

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
NUMBERED_DUP_SUFFIX_RE = re.compile(r"\s*\(\d+\)\s*$")
RES_PARENS_RE = re.compile(
    r"\s*\(\s*(?:\d{3,4}[pi]|4k|uhd|fhd|hd|sd)\s*\)",
    re.I,
)
BRACKET_TAG_RE = re.compile(r"\s*\[[^\]]+\]")
RES_TOKEN_END_RE = re.compile(r"(?:\s+(?:\d{3,4}[pi]|4k|uhd|fhd))+$", re.I)

CANONICAL_GENRES_ORDER: list[str] = [
    "Entertainment",
    "Movies",
    "Sports",
    "News",
    "Kids",
    "Infotainment",
    "Music",
    "Business",
    "Lifestyle",
    "Devotional",
    "Educational",
    "Comedy",
    "Other",
]

GENRE_ALIASES: dict[str, str] = {
    "entertainment": "Entertainment",
    "general entertainment": "Entertainment",
    "gec": "Entertainment",
    "general": "Entertainment",
    "movies": "Movies",
    "movie": "Movies",
    "cinema": "Movies",
    "sports": "Sports",
    "sport": "Sports",
    "news": "News",
    "legislative": "News",
    "weather": "News",
    "kids": "Kids",
    "animation": "Kids",
    "family": "Kids",
    "infotainment": "Infotainment",
    "documentary": "Infotainment",
    "science": "Infotainment",
    "culture": "Infotainment",
    "classic": "Infotainment",
    "auto": "Infotainment",
    "music": "Music",
    "business": "Business",
    "business news": "Business",
    "lifestyle": "Lifestyle",
    "cooking": "Lifestyle",
    "travel": "Lifestyle",
    "shopping": "Lifestyle",
    "shop": "Lifestyle",
    "devotional": "Devotional",
    "religious": "Devotional",
    "spiritual": "Devotional",
    "educational": "Educational",
    "education": "Educational",
    "comedy": "Comedy",
    "undefined": "Other",
    "other": "Other",
}

LANGUAGE_ORDER: list[str] = [
    "Hindi",
    "English",
    "Marathi",
    "Punjabi",
    "Gujarati",
    "Bengali",
    "Bhojpuri",
    "Tamil",
    "Telugu",
    "Kannada",
    "Malayalam",
    "Odia",
    "Assamese",
    "Urdu",
    "Haryanavi",
    "Chhattisgarhi",
    "Nepali",
    "French",
]

LANGUAGE_ALIASES: dict[str, str] = {
    "chattisgarhi": "Chhattisgarhi",
    "chhattisgarhi": "Chhattisgarhi",
    "haryanavi": "Haryanavi",
    "haryanvi": "Haryanavi",
    "oriya": "Odia",
    "odia": "Odia",
    "bangla": "Bengali",
    "bengali": "Bengali",
    "jpn": "Japanese",
}

ISO_LANG_MAP: dict[str, str] = {
    "asm": "Assamese",
    "ben": "Bengali",
    "bho": "Bhojpuri",
    "doi": "Dogri",
    "eng": "English",
    "fra": "French",
    "fre": "French",
    "gom": "Konkani",
    "guj": "Gujarati",
    "hin": "Hindi",
    "jpn": "Japanese",
    "kan": "Kannada",
    "kas": "Kashmiri",
    "kok": "Konkani",
    "lus": "Mizo",
    "mai": "Maithili",
    "mal": "Malayalam",
    "mar": "Marathi",
    "mni": "Manipuri",
    "nep": "Nepali",
    "ori": "Odia",
    "ory": "Odia",
    "pan": "Punjabi",
    "san": "Sanskrit",
    "snd": "Sindhi",
    "tam": "Tamil",
    "tel": "Telugu",
    "und": "Other",
    "urd": "Urdu",
}


@dataclass(slots=True)
class TvGuideEntry:
    """Reference channel record from the DTVWorld TV Guide / channels API."""

    position: int
    id: str
    name: str
    clean_name: str
    thumbnail: str
    genre: str
    raw_genres: list[str]
    language: str
    vendor: str
    channel_number: int | None = None


@dataclass(slots=True)
class Channel:
    """Normalized representation of an authorized IPTV channel."""

    id: str
    tvg_id: str
    name: str
    stream_url: str
    logo: str = ""
    fallback_logo: str = ""
    genre: str = "Other"
    raw_genre: str = ""
    language: str = "English"
    source: str = "local"
    is_drm: bool = False
    authorized: bool = True
    tv_guide_position: int | None = None
    tv_guide_id: str | None = None
    tv_guide_name: str | None = None
    vendor: str = ""
    source_index: int = 0
    verified_resolution: str = "unknown"
    resolution_rank: int = 0
    http_user_agent: str = ""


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
    """Aggregated output from all enabled sources and TV Guide catalog."""

    channels: list[Channel] = field(default_factory=list)
    programmes: list[Programme] = field(default_factory=list)
    tv_guide_catalog: list[TvGuideEntry] = field(default_factory=list)
    source_statuses: list[SourceStatus] = field(default_factory=list)
    duplicate_genre_groups_fixed: list[str] = field(default_factory=list)
    duplicate_urls_removed: int = 0

    @property
    def any_success(self) -> bool:
        return any(s.status == "success" for s in self.source_statuses)

    @property
    def any_failure(self) -> bool:
        return any(s.status == "failed" for s in self.source_statuses)


def clean_display_name(raw_name: str, strip_hd_sd: bool = False) -> str:
    """Remove technical resolution tags while preserving genuine channel identity."""
    text = re.sub(r"[\s\xa0\t]+", " ", raw_name).strip()
    text = BRACKET_TAG_RE.sub("", text)
    text = RES_PARENS_RE.sub("", text)
    text = RES_TOKEN_END_RE.sub("", text)
    if strip_hd_sd:
        text = re.sub(r"\s+(?:HD|SD)$", "", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip()


def canonicalize_genre(raw_genre: str, default_genre: str = "Other") -> str:
    """Normalize genre labels, eliminating whitespace, case, and '(2)' duplicates."""
    if not raw_genre:
        return default_genre
    primary = raw_genre.split(";")[0].split(",")[0]
    cleaned = re.sub(r"[\s\xa0\t]+", " ", primary).strip()
    cleaned = NUMBERED_DUP_SUFFIX_RE.sub("", cleaned).strip()
    if not cleaned:
        return default_genre
    mapped = GENRE_ALIASES.get(cleaned.lower())
    if mapped:
        return mapped
    return cleaned.title()


def canonicalize_language(raw_lang: str, default_lang: str = "English") -> str:
    """Normalize language names, fixing non-breaking spaces and spelling variants."""
    cleaned = re.sub(r"[\s\xa0\t]+", " ", raw_lang or "").strip()
    if not cleaned:
        return default_lang
    lower = cleaned.lower()
    if lower in ISO_LANG_MAP:
        return ISO_LANG_MAP[lower]
    if lower in LANGUAGE_ALIASES:
        return LANGUAGE_ALIASES[lower]
    return cleaned.title()


def normalize_epg_key(value: str) -> str:
    """Normalize channel/EPG IDs like '9XJalwa.in@SD' and '9X.Jalwa.in' to a shared key."""
    base = value.split("@", 1)[0].strip().lower()
    return re.sub(r"[^a-z0-9]", "", base)


def _strict_name_key(name: str) -> str:
    cleaned = clean_display_name(name, strip_hd_sd=False).lower()
    return re.sub(r"[^a-z0-9]", "", cleaned)


def _logical_base_key(name: str) -> str:
    cleaned = clean_display_name(name, strip_hd_sd=True).lower()
    return re.sub(r"[^a-z0-9]", "", cleaned)


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")
    return cleaned or "channel"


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


def _load_tv_guide_db(db_path: Path) -> dict[str, TvGuideEntry]:
    if not db_path.exists():
        return {}
    try:
        raw = json.loads(db_path.read_text(encoding="utf-8"))
        items = raw.get("channels", []) if isinstance(raw, dict) else []
        loaded: dict[str, TvGuideEntry] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip()
            pos = item.get("tv_guide_position")
            if not cid or not isinstance(pos, int):
                continue
            loaded[cid] = TvGuideEntry(
                position=pos,
                id=cid,
                name=str(item.get("name") or ""),
                clean_name=str(item.get("clean_name") or item.get("name") or ""),
                thumbnail=str(item.get("thumbnail") or ""),
                genre=canonicalize_genre(str(item.get("genre") or "Other")),
                raw_genres=[str(g) for g in (item.get("raw_genres") or [])],
                language=canonicalize_language(str(item.get("language") or "Hindi")),
                vendor=str(item.get("vendor") or ""),
                channel_number=item.get("channel_number") if isinstance(item.get("channel_number"), int) else None,
            )
        return loaded
    except Exception as exc:
        logger.warning("Failed to read TV Guide DB %s: %s", db_path, exc)
        return {}


def _save_tv_guide_db(db_path: Path, entries: list[TvGuideEntry]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "updated_at": datetime.now(IST).isoformat(timespec="seconds"),
        "total_channels": len(entries),
        "channels": [
            {
                "tv_guide_position": e.position,
                "id": e.id,
                "name": e.name,
                "clean_name": e.clean_name,
                "genre": e.genre,
                "raw_genres": e.raw_genres,
                "language": e.language,
                "thumbnail": e.thumbnail,
                "vendor": e.vendor,
                "channel_number": e.channel_number,
            }
            for e in entries
        ],
    }
    db_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fetch_tv_guide_catalog(
    catalog_cfg: dict[str, Any],
    settings: dict[str, Any],
    base_dir: Path | None = None,
) -> list[TvGuideEntry]:
    """Fetch complete paginated TV Guide channel catalog and persist stable positions.

    Collects only channel catalog metadata (order, ID, name, thumbnail, genre,
    language, vendor). Never extracts DRM keys, auth cookies, or restricted URLs.
    Existing channel IDs retain their stored tv_guide_position across daily updates.
    """
    if not catalog_cfg.get("enabled", False):
        return []

    db_rel = str(catalog_cfg.get("db_path") or "data/tv_guide_db.json")
    db_path = Path(db_rel)
    if not db_path.is_absolute() and base_dir is not None:
        db_path = base_dir / db_rel
    existing_db = _load_tv_guide_db(db_path)

    api_url = str(catalog_cfg.get("api_url") or "").strip()
    if not _is_valid_http_url(api_url):
        return sorted(existing_db.values(), key=lambda e: e.position)

    page_size = max(25, int(catalog_cfg.get("page_size", 100)))
    timeout = max(15.0, float(settings.get("request_timeout_seconds", 8)))
    max_retries = int(settings.get("max_retries", 3))
    backoff = float(settings.get("retry_backoff_seconds", 1.0))
    user_agent = str(settings.get("user_agent", "IPTV-Automation/1.0"))

    tv_guide_url = str(catalog_cfg.get("tv_guide_url") or "").strip()
    ssr_first_ids: list[str] = []
    if _is_valid_http_url(tv_guide_url):
        try:
            tg_html = _fetch_text_with_retry(tv_guide_url, timeout, 2, backoff, user_agent)
            ssr_first_ids = re.findall(r'\\"id\\":\\"(\d+)\\",\\"name\\":\\"[^"\\]+\\"', tg_html)
        except Exception as exc:
            logger.warning("TV Guide SSR check skipped (%s): %s", tv_guide_url, exc)

    raw_items: list[dict[str, Any]] = []
    offset = 0
    reported_total: int | None = None
    try:
        while True:
            sep = "&" if "?" in api_url else "?"
            page_url = f"{api_url}{sep}offset={offset}&limit={page_size}"
            payload = json.loads(
                _fetch_text_with_retry(page_url, timeout, max_retries, backoff, user_agent)
            )
            batch = payload.get("channels", []) if isinstance(payload, dict) else []
            if reported_total is None and isinstance(payload, dict) and payload.get("total") is not None:
                reported_total = int(payload["total"])
            if not batch:
                break
            raw_items.extend(batch)
            if not payload.get("hasMore"):
                break
            offset += len(batch)
    except Exception as exc:
        if existing_db:
            logger.warning("TV Guide API failed (%s); preserving stored positions from %s", exc, db_path)
            return sorted(existing_db.values(), key=lambda e: e.position)
        raise

    if ssr_first_ids:
        api_first_ids = [str(it.get("id") or "") for it in raw_items[: len(ssr_first_ids)]]
        if api_first_ids == ssr_first_ids:
            logger.info("TV Guide SSR sequence matches API order for first %d channels", len(ssr_first_ids))
        else:
            logger.warning("TV Guide SSR first IDs %s differ from API %s", ssr_first_ids, api_first_ids)

    if reported_total is not None and len(raw_items) != reported_total:
        logger.warning(
            "TV Guide catalog reconciliation mismatch: fetched %d vs reported total %d",
            len(raw_items),
            reported_total,
        )

    max_existing_pos = max((e.position for e in existing_db.values()), default=0)
    next_append_pos = max_existing_pos + 1
    entries_by_id: dict[str, TvGuideEntry] = dict(existing_db)

    for idx, item in enumerate(raw_items, start=1):
        cid = str(item.get("id") or "").strip()
        raw_name = re.sub(r"[\s\xa0\t]+", " ", str(item.get("name") or "")).strip()
        if not cid or not raw_name:
            continue
        raw_genres = [str(g) for g in (item.get("genres") or []) if g]
        genre = canonicalize_genre(raw_genres[0] if raw_genres else "Other", default_genre="Other")
        language = canonicalize_language(str(item.get("language") or "Hindi"), default_lang="Hindi")
        order_val = item.get("order")

        if cid in existing_db:
            # Preserve existing stored tv_guide_position across daily updates
            pos = existing_db[cid].position
        elif not existing_db:
            pos = int(order_val) if isinstance(order_val, int) else idx
        else:
            pos = next_append_pos
            next_append_pos += 1

        entries_by_id[cid] = TvGuideEntry(
            position=pos,
            id=cid,
            name=raw_name,
            clean_name=clean_display_name(raw_name, strip_hd_sd=False),
            thumbnail=str(item.get("thumbnail") or "").strip(),
            genre=genre,
            raw_genres=raw_genres,
            language=language,
            vendor=str(item.get("vendor") or "").strip(),
            channel_number=item.get("channelNumber") if isinstance(item.get("channelNumber"), int) else None,
        )

    entries = sorted(entries_by_id.values(), key=lambda e: e.position)
    if base_dir is not None or db_path.is_absolute():
        _save_tv_guide_db(db_path, entries)
    logger.info("Loaded %d unique channels from TV Guide reference catalog (DB persisted)", len(entries))
    return entries


def _normalize_channel(item: dict[str, Any], default_source: str, idx: int = 0) -> Channel | None:
    stream_url = str(item.get("stream_url") or item.get("url") or "").strip()
    raw_name = str(item.get("name") or item.get("title") or "").strip()
    if not raw_name or not _is_valid_http_url(stream_url):
        return None

    is_drm = bool(item.get("is_drm", False))
    authorized = bool(item.get("authorized", True))
    if is_drm or not authorized:
        logger.info("Skipping non-authorized or DRM channel: %s", raw_name)
        return None

    clean_name = clean_display_name(raw_name, strip_hd_sd=False)
    cid = str(item.get("id") or _slugify(clean_name)).strip()
    tvg_id = str(item.get("tvg_id") or cid).strip()
    raw_genre = str(item.get("genre") or "Other")
    genre = canonicalize_genre(raw_genre, default_genre="Other")
    language = canonicalize_language(str(item.get("language") or "English"), default_lang="English")
    logo = str(item.get("logo") or item.get("tvg_logo") or "").strip()
    source = str(item.get("source") or default_source).strip() or default_source

    return Channel(
        id=cid,
        tvg_id=tvg_id,
        name=clean_name,
        stream_url=stream_url,
        logo=logo,
        genre=genre,
        raw_genre=raw_genre,
        language=language,
        source=source,
        is_drm=False,
        authorized=True,
        source_index=idx,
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
        for idx, item in enumerate(raw_channels)
        if isinstance(item, dict)
        and (ch := _normalize_channel(item, source_name, idx=idx)) is not None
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
        for idx, item in enumerate(raw_channels)
        if isinstance(item, dict)
        and (ch := _normalize_channel(item, source_name, idx=idx)) is not None
    ]
    programmes = [
        prog
        for item in raw_programmes
        if isinstance(item, dict)
        and (prog := _normalize_programme(item)) is not None
    ]
    return channels, programmes


def _split_extinf_display_name(line: str) -> str:
    """Extract display name after the first comma outside quotes."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch in ('"', "'"):
            if in_quote == ch:
                in_quote = None
            elif in_quote is None:
                in_quote = ch
            continue
        if ch == "," and in_quote is None:
            return line[idx + 1 :].strip()
    return ""


def parse_m3u_content(
    content: str,
    source_name: str,
    default_genre: str = "Other",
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
            display_name = _split_extinf_display_name(line)
            raw_name = attrs.get("tvg-name") or display_name
            raw_genre = attrs.get("group-title") or ""
            pending_meta = {
                "raw_name": raw_name,
                "tvg_id": attrs.get("tvg-id") or "",
                "logo": attrs.get("tvg-logo") or "",
                "raw_genre": raw_genre,
                "genre": canonicalize_genre(raw_genre, default_genre),
                "language": canonicalize_language(attrs.get("tvg-language") or "", default_language),
                "http_user_agent": attrs.get("http-user-agent") or "",
            }
            continue
        if line.startswith("#"):
            continue

        if pending_meta is not None:
            if not skip_next_drm and _is_valid_http_url(line):
                clean_name = clean_display_name(pending_meta["raw_name"] or _slugify(line))
                cid = _slugify(pending_meta["tvg_id"] or clean_name)
                tvg_id = pending_meta["tvg_id"] or cid
                channels.append(
                    Channel(
                        id=cid,
                        tvg_id=tvg_id,
                        name=clean_name,
                        stream_url=line,
                        logo=pending_meta["logo"],
                        genre=pending_meta["genre"],
                        raw_genre=pending_meta["raw_genre"],
                        language=pending_meta["language"],
                        source=source_name,
                        source_index=len(channels),
                        http_user_agent=pending_meta["http_user_agent"],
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
        lang_name = canonicalize_language(lang_code, default_lang="Hindi")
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
        default_genre=str(source_cfg.get("default_genre") or "Other"),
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


def deduplicate_exact_urls(channels: list[Channel]) -> tuple[list[Channel], int]:
    """Remove duplicate stream URLs while preserving the first occurrence order."""
    seen_urls: dict[str, Channel] = {}
    removed = 0
    for ch in channels:
        url_key = ch.stream_url.strip()
        existing = seen_urls.get(url_key)
        if existing is None:
            seen_urls[url_key] = ch
            continue
        removed += 1
        if not existing.logo and ch.logo:
            existing.logo = ch.logo
        if existing.genre == "Other" and ch.genre != "Other":
            existing.genre = ch.genre
    return list(seen_urls.values()), removed


def deduplicate_channels(channels: list[Channel]) -> list[Channel]:
    """Remove duplicate stream URLs and duplicate (tvg_id, language) entries preserving order."""
    unique_urls, _ = deduplicate_exact_urls(channels)
    deduped: list[Channel] = []
    seen_identities: set[tuple[str, str]] = set()
    for ch in unique_urls:
        ident = (ch.tvg_id.lower(), ch.language.lower())
        if ident in seen_identities:
            continue
        seen_identities.add(ident)
        deduped.append(ch)
    return deduped


def reconcile_tv_guide_catalog(
    channels: list[Channel],
    tv_guide_catalog: list[TvGuideEntry],
) -> None:
    """Attach TV Guide position, genre, language, and logo to matching playable channels.

    Preserves TV Guide metadata without merging distinct regional feeds.
    """
    if not tv_guide_catalog or not channels:
        return

    by_id: dict[str, TvGuideEntry] = {}
    by_strict_name: dict[str, list[TvGuideEntry]] = {}
    by_base_name: dict[str, list[TvGuideEntry]] = {}

    for entry in tv_guide_catalog:
        by_id[entry.id] = entry
        sk = _strict_name_key(entry.clean_name)
        if sk:
            by_strict_name.setdefault(sk, []).append(entry)
        bk = _logical_base_key(entry.clean_name)
        if bk:
            by_base_name.setdefault(bk, []).append(entry)

    for ch in channels:
        matched: TvGuideEntry | None = by_id.get(ch.id) or by_id.get(ch.tvg_id)
        if matched is None:
            sk = _strict_name_key(ch.name)
            candidates = by_strict_name.get(sk, [])
            if len(candidates) == 1:
                matched = candidates[0]
            elif candidates:
                matched = next(
                    (e for e in candidates if e.language.lower() == ch.language.lower()),
                    candidates[0],
                )
        if matched is None:
            bk = _logical_base_key(ch.name)
            candidates = by_base_name.get(bk, [])
            if candidates:
                matched = next(
                    (e for e in candidates if e.language.lower() == ch.language.lower()),
                    candidates[0],
                )

        if matched is not None:
            ch.tv_guide_position = matched.position
            ch.tv_guide_id = matched.id
            ch.tv_guide_name = matched.clean_name
            ch.vendor = matched.vendor
            ch.genre = matched.genre
            ch.language = matched.language
            if matched.thumbnail:
                if ch.logo and ch.logo != matched.thumbnail:
                    ch.fallback_logo = ch.logo
                ch.logo = matched.thumbnail


def _collect_genre_normalizations(channels: list[Channel]) -> list[str]:
    fixed: set[str] = set()
    for ch in channels:
        raw = ch.raw_genre.strip()
        if raw and raw != ch.genre:
            fixed.add(f"{raw} -> {ch.genre}")
    return sorted(fixed)


def fetch_all_sources(config_path: Path, base_dir: Path) -> tuple[FetchResult, dict[str, Any]]:
    """Load sources.json, TV Guide catalog, and execute enabled source adapters."""
    config = json.loads(config_path.read_text(encoding="utf-8"))
    settings = config.get("settings", {})
    sources = config.get("sources", [])
    tv_guide_cfg = config.get("tv_guide_catalog", {})

    result = FetchResult()

    if isinstance(tv_guide_cfg, dict) and tv_guide_cfg.get("enabled", False):
        try:
            result.tv_guide_catalog = fetch_tv_guide_catalog(tv_guide_cfg, settings, base_dir=base_dir)
        except Exception as exc:
            logger.warning("TV Guide reference catalog fetch failed (non-fatal): %s", exc)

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

            base_offset = len(result.channels)
            for idx, ch in enumerate(channels):
                ch.source_index = base_offset + idx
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

    result.channels, result.duplicate_urls_removed = deduplicate_exact_urls(result.channels)
    reconcile_tv_guide_catalog(result.channels, result.tv_guide_catalog)
    result.duplicate_genre_groups_fixed = _collect_genre_normalizations(result.channels)
    return result, settings
