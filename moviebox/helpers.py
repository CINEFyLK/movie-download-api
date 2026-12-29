import re

from .config import STREAM_CDN_HEADERS


_TS_RE = re.compile(r"^(\d{1,2}:\d{2}:\d{2}),(\d{3})\s*-->\s*(\d{1,2}:\d{2}:\d{2}),(\d{3})(.*)$")
_INDEX_RE = re.compile(r"^\d+$")


def normalize_banner_item(item: dict) -> dict | None:
    subject = item.get("subject") or {}
    title = item.get("title") or subject.get("title")
    if not title or "Communities" in title:
        return None
    return {
        "name": title,
        "poster_url": (item.get("image") or {}).get("url") or (subject.get("cover") or {}).get("url"),
        "slug": item.get("detailPath") or subject.get("detailPath"),
        "subject_id": subject.get("subjectId"),
        "badge": subject.get("corner"),
    }


def normalize_subject_item(sub: dict) -> dict | None:
    return {
        "name": sub.get("title"),
        "poster_url": (sub.get("cover") or {}).get("url"),
        "slug": sub.get("detailPath"),
        "subject_id": sub.get("subjectId"),
        "badge": sub.get("corner"),
        "rating": sub.get("imdbRatingValue"),
    }


def srt_to_vtt(srt: str) -> str:
    text = srt.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = ["WEBVTT", ""]
    for line in text.split("\n"):
        stripped = line.strip().lstrip("\ufeff")
        if _INDEX_RE.match(stripped):
            continue
        m = _TS_RE.match(stripped)
        if m:
            out.append(f"{m.group(1)}.{m.group(2)} --> {m.group(3)}.{m.group(4)}{m.group(5)}")
            continue
        if not stripped:
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(line)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out) + "\n"


def is_decoy_stream(item: dict) -> bool:
    """Detect the ~23s 'service update' notice video or tiny placeholder clips."""
    url = item.get("url") or ""
    if "macdn.aoneroom.com/other/" in url:
        return True
    try:
        duration = float(item.get("duration") or 0)
        size = int(float(item.get("size") or 0))
    except (TypeError, ValueError):
        return False
    return 0 < duration <= 30 and (size == 0 or size < 5_000_000)


def is_playable_stream(item: dict) -> bool:
    return bool(item.get("url")) and not is_decoy_stream(item)


def _resolution_int(item: dict) -> int:
    raw = str(item.get("resolutions") or "0").split(",")[0].strip().rstrip("p")
    try:
        return int(float(raw))
    except ValueError:
        return 0


def build_cdn_headers(source: dict | None = None) -> dict:
    """Headers required by the media CDN (*.hakunaymatata.com) for MP4/subtitle fetches."""
    headers = {
        **STREAM_CDN_HEADERS,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }
    if source:
        key = source.get("signHeaderKey")
        cookie = source.get("signCookie")
        if key and cookie and isinstance(key, str) and isinstance(cookie, str):
            headers[key] = cookie
    return headers


def pick_mp4_stream(streams: list, res: str) -> dict | None:
    playable = [s for s in (streams or []) if is_playable_stream(s)]
    if not playable:
        return None
    if res == "best" or not res:
        return max(playable, key=_resolution_int)
    target = res[:-1] if res.lower().endswith("p") else res
    for s in playable:
        if str(s.get("resolutions")) == target:
            return s
    return None


def build_stream_payload(stream: dict, subject_id: str, se: int, ep: int) -> dict:
    data = stream["data"]
    sources = [
        {
            "resolution": f"{s.get('resolutions')}p" if s.get("resolutions") else None,
            "format": s.get("format"),
            "url": s.get("url"),
            "size": s.get("size"),
            "duration": s.get("duration"),
            "codec": s.get("codecName"),
        }
        for s in data.get("streams", []) or []
        if is_playable_stream(s)
    ]
    hls = [h for h in (data.get("hls", []) or []) if not is_decoy_stream(h)]
    dash = [d for d in (data.get("dash", []) or []) if not is_decoy_stream(d)]
    has_resource = bool(data.get("hasResource", False)) and bool(sources or hls or dash)
    resolved_se = stream.get("resolved_se", se)
    resolved_ep = stream.get("resolved_ep", ep)
    return {
        "subject_id": subject_id,
        "se": resolved_se,
        "ep": resolved_ep,
        "requested_se": se,
        "requested_ep": ep,
        "fell_back_to_movie": (resolved_se != se) or (resolved_ep != ep),
        "has_resource": has_resource,
        "sources": sources,
        "hls": hls,
        "dash": dash,
        "free_episodes": data.get("freeNum"),
        "limited": data.get("limited", False),
        "note": None if has_resource else "No stream found for this episode.",
    }