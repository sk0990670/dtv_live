"""XMLTV EPG generator and validator (Asia/Kolkata timezone)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

from channel_fetcher import Channel, Programme, _parse_datetime_ist, normalize_epg_key

IST = ZoneInfo("Asia/Kolkata")


def format_xmltv_time(dt: datetime) -> str:
    """Format a datetime into XMLTV timestamp in Asia/Kolkata (+0530)."""
    return dt.astimezone(IST).strftime("%Y%m%d%H%M%S %z")


def _build_channel_lookup(channels: list[Channel]) -> tuple[dict[str, Channel], dict[str, str], dict[str, list[str]]]:
    active_by_id: dict[str, Channel] = {}
    exact_alias: dict[str, str] = {}
    norm_alias: dict[str, list[str]] = {}

    for ch in sorted(channels, key=lambda c: (c.genre.lower(), c.name.lower())):
        tvg_id = (ch.tvg_id or ch.id).strip()
        active_by_id[tvg_id] = ch
        exact_alias[tvg_id.lower()] = tvg_id
        exact_alias[ch.id.strip().lower()] = tvg_id

        for raw_key in (tvg_id, ch.id):
            nk = normalize_epg_key(raw_key)
            if nk and tvg_id not in norm_alias.setdefault(nk, []):
                norm_alias[nk].append(tvg_id)

        # Also index clean channel name + "in" for `.in` XMLTV feeds if tvg-id differs
        clean_name_key = normalize_epg_key(re.sub(r"\s*\([^)]*\)", "", ch.name))
        if clean_name_key:
            for candidate_key in (clean_name_key, f"{clean_name_key}in"):
                if tvg_id not in norm_alias.setdefault(candidate_key, []):
                    norm_alias[candidate_key].append(tvg_id)

    return active_by_id, exact_alias, norm_alias


def generate_epg(channels: list[Channel], programmes: list[Programme]) -> tuple[str, int]:
    """Generate XMLTV XML matched to active M3U tvg-id values.

    Never fabricates missing programmes: only emits programmes provided by
    authorized sources whose channel_id matches an active channel's tvg_id/id
    (exact or normalized ID match).
    Returns (xml_string, epg_channel_count_with_programmes).
    """
    tv = ET.Element(
        "tv",
        {
            "generator-info-name": "IPTV-Automation",
            "date": format_xmltv_time(datetime.now(IST)),
        },
    )

    active_by_id, exact_alias, norm_alias = _build_channel_lookup(channels)

    for tvg_id, ch in active_by_id.items():
        ch_el = ET.SubElement(tv, "channel", {"id": tvg_id})
        dn = ET.SubElement(ch_el, "display-name", {"lang": ch.language[:2].lower() or "en"})
        dn.text = ch.name
        if ch.logo:
            ET.SubElement(ch_el, "icon", {"src": ch.logo})

    matched_programmes: list[tuple[str, Programme]] = []
    seen_prog_keys: set[tuple[str, str, str]] = set()
    for prog in programmes:
        raw_cid = prog.channel_id.strip()
        exact_target = exact_alias.get(raw_cid.lower())
        if exact_target:
            targets = [exact_target]
        else:
            targets = norm_alias.get(normalize_epg_key(raw_cid), [])

        if not targets:
            continue

        start_str = format_xmltv_time(prog.start)
        for target_tvg_id in targets:
            dedup_key = (target_tvg_id, start_str, prog.title)
            if dedup_key in seen_prog_keys:
                continue
            seen_prog_keys.add(dedup_key)
            matched_programmes.append((target_tvg_id, prog))

    matched_programmes.sort(key=lambda item: (item[0].lower(), item[1].start))

    channels_with_epg: set[str] = set()
    for target_tvg_id, prog in matched_programmes:
        channels_with_epg.add(target_tvg_id)
        p_el = ET.SubElement(
            tv,
            "programme",
            {
                "start": format_xmltv_time(prog.start),
                "stop": format_xmltv_time(prog.stop),
                "channel": target_tvg_id,
            },
        )
        t_el = ET.SubElement(p_el, "title", {"lang": "en"})
        t_el.text = prog.title
        if prog.description:
            d_el = ET.SubElement(p_el, "desc", {"lang": "en"})
            d_el.text = prog.description
        if prog.category:
            c_el = ET.SubElement(p_el, "category", {"lang": "en"})
            c_el.text = prog.category
        if prog.icon:
            ET.SubElement(p_el, "icon", {"src": prog.icon})

    ET.indent(tv, space="  ")
    xml_body = ET.tostring(tv, encoding="unicode", xml_declaration=False)
    xml_full = '<?xml version="1.0" encoding="UTF-8"?>\n' + xml_body + "\n"
    return xml_full, len(channels_with_epg)


def validate_xmltv(
    xml_text: str, expected_tvg_ids: set[str] | None = None
) -> tuple[bool, list[str]]:
    """Validate XMLTV structure, timestamps, and channel ID alignment."""
    errors: list[str] = []
    if not xml_text.strip():
        return False, ["XMLTV document is empty."]

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        return False, [f"Invalid XML syntax: {exc}"]

    if root.tag != "tv":
        errors.append(f"Root element must be <tv>, got <{root.tag}>.")

    defined_ids: set[str] = set()
    for ch_el in root.findall("channel"):
        cid = (ch_el.attrib.get("id") or "").strip()
        if not cid:
            errors.append("<channel> element missing 'id' attribute.")
            continue
        if cid in defined_ids:
            errors.append(f"Duplicate <channel id='{cid}'>.")
        defined_ids.add(cid)
        dn = ch_el.find("display-name")
        if dn is None or not (dn.text or "").strip():
            errors.append(f"<channel id='{cid}'> missing <display-name>.")

    if expected_tvg_ids is not None:
        missing = expected_tvg_ids - defined_ids
        if missing:
            errors.append(f"XMLTV missing <channel> entries for M3U tvg-ids: {sorted(missing)}")

    for idx, prog_el in enumerate(root.findall("programme"), start=1):
        cid = (prog_el.attrib.get("channel") or "").strip()
        start_raw = prog_el.attrib.get("start") or ""
        stop_raw = prog_el.attrib.get("stop") or ""
        if not cid:
            errors.append(f"<programme> #{idx} missing 'channel' attribute.")
        elif cid not in defined_ids:
            errors.append(f"<programme> #{idx} references unknown channel '{cid}'.")

        start_dt = _parse_datetime_ist(start_raw)
        stop_dt = _parse_datetime_ist(stop_raw)
        if start_dt is None or stop_dt is None:
            errors.append(f"<programme> #{idx} has invalid start/stop timestamp.")
        elif stop_dt <= start_dt:
            errors.append(f"<programme> #{idx} stop time must be after start time.")

        title_el = prog_el.find("title")
        if title_el is None or not (title_el.text or "").strip():
            errors.append(f"<programme> #{idx} missing <title>.")

    return len(errors) == 0, errors
