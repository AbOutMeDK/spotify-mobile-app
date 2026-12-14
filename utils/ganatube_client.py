"""Search and audio stream resolution for tracks missing from JioSaavn via GanaTube."""

from __future__ import annotations

import hashlib
import html
import logging
import re
import time
from typing import Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

_LOGGER = logging.getLogger(__name__)

GANATUBE_SONGS_API = "https://ganatube.in/api/songs"
GANATUBE_RADIO_API = "https://ganatube.in/api/radio"
GANATUBE_EDGE_API = "https://edge.ganatube.in/cf-api"
_GANATUBE_EDGE_SECRET = "gt_edge_sec_99a8f27c"

_GANATUBE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://ganatube.in/",
}

_INNERTUBE_PLAYER_URL = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
_IOS_INNERTUBE_UA = "com.google.ios.youtube/20.10.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)"
_IOS_INNERTUBE_CTX = {
    "client": {
        "clientName": "IOS",
        "clientVersion": "20.10.4",
        "deviceMake": "Apple",
        "deviceModel": "iPhone16,2",
        "osName": "iPhone",
        "osVersion": "18.3.2",
        "hl": "en",
        "gl": "IN",
    }
}
_MWEB_INNERTUBE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3 Mobile/15E148 Safari/604.1"
)
_MWEB_INNERTUBE_CTX = {
    "client": {
        "clientName": "MWEB",
        "clientVersion": "2.20250101.01.00",
        "hl": "en",
        "gl": "IN",
    }
}

_GT_SESSION = requests.Session()
_GT_SESSION.mount("https://", HTTPAdapter(pool_connections=8, pool_maxsize=16))

_GENERIC_CHANNEL_RE = re.compile(
    r"^(?:t-?series|sony\s*music(?:\s*india|\s*south)?|zee\s*music(?:\s*company)?|"
    r"saregama(?:\s*music)?|tips(?:\s*official|\s*music)?|yrf|speed\s*records|"
    r"white\s*hill\s*music|eros\s*now|vyrloriginals|aditya\s*music|lahari\s*music|"
    r"think\s*music\s*india|anand\s*audio|junglee\s*music|times\s*music|"
    r"shemaroo|colors|star\s*plus|sun\s*tv|sony\s*sab|various\s*artists|"
    r"release\s*-\s*topic|auto-generated\s*by\s*youtube)$",
    re.IGNORECASE,
)

# Junk / low-value versions to exclude from search unless the user asked for them.
UNWANTED_SEARCH_PATTERNS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    (r"\bkaraoke\b", ("karaoke",)),
    (r"\btrending\s*(?:version|mix|edit|reels?|shorts?|beat)?\b", ("trending",)),
    (r"\bviral\s*(?:version|mix|202\d|hits?|reels?|shorts?)?\b", ("viral",)),
    (r"\bringtone\b", ("ringtone",)),
    (r"\b8d\b", ("8d",)),
    (r"\bsped\s*up\b", ("sped", "sped up")),
    (r"\bnightcore\b", ("nightcore",)),
    (r"\bslowed\b", ("slowed",)),
    (r"\breverb\b", ("reverb",)),
    (r"\blo-?fi\b", ("lofi", "lo-fi")),
    (r"\bmashup\b", ("mashup",)),
    (r"\bcover\b", ("cover",)),
    (r"\btribute\b", ("tribute",)),
    (r"\bin\s+the\s+style\s+of\b", ("karaoke", "tribute", "style")),
    (r"\bmade\s+famous\s+by\b", ("karaoke", "tribute", "famous")),
    (r"\bparody\b", ("parody",)),
    (r"\bbhojpuri\b", ("bhojpuri",)),
    (r"\bbass\s*boosted\b", ("bass", "boosted")),
    (r"\bwhatsapp\s*status\b|\bstatus\s*video\b", ("status",)),
    (r"\b(?:yt|youtube)\s*shorts?\b|\breels?\b", ("shorts", "reels")),
    (r"\binstrumental\b", ("instrumental",)),
    (r"\bunplugged\b", ("unplugged",)),
    (r"\bacoustic\b", ("acoustic",)),
    (r"\blive\b", ("live",)),
    (r"\bdance\s*mix\b", ("dance", "mix")),
    (r"\bremix\b", ("remix",)),
    (r"\bdj\b", ("dj", "remix")),
    (r"\bacapella\b", ("acapella",)),
    (r"\b8-?bit\b", ("8-bit", "8bit")),
)


def is_unwanted_search_result(query: str, title: str, artist: str = "", album: str = "") -> bool:
    """Return True if a result is a karaoke, trending, slowed, cover, or other junk variant not asked for."""
    q_low = (query or "").lower()
    combined = f"{title or ''} | {album or ''} | {artist or ''}".lower()
    for regex, allow_tokens in UNWANTED_SEARCH_PATTERNS:
        if re.search(regex, combined, flags=re.IGNORECASE):
            if not any(tok in q_low for tok in allow_tokens):
                return True
    return False


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or "artist"


def _clean_channel_artist(channel_title: str) -> str:
    clean = html.unescape(str(channel_title or "").strip())
    clean = re.sub(r"\s*-\s*topic$", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\b(?:official|vevo)\b", "", clean, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", clean).strip(" -|")


def _clean_gt_title_and_artist(raw_title: str, raw_channel: str) -> Tuple[str, str, str]:
    title = html.unescape(str(raw_title or "").strip())
    channel = _clean_channel_artist(raw_channel)

    album = "Single"
    from_m = re.search(r'(?:\(|-\s+)from\s+["\']?([^"\')\]]+)["\']?', title, flags=re.IGNORECASE)
    if from_m and from_m.group(1).strip():
        album = from_m.group(1).strip()

    # Strip video-only suffixes while preserving meaningful song tags like (Reworked ...)
    title_clean = re.sub(
        r"\s*[\(\[]\s*(?:official\s*(?:music\s*)?(?:video|audio|lyric(?:al)?(?:\s*video)?)|"
        r"full\s*(?:video|audio|song)|lyric(?:al)?\s*(?:video)?|4k|hd|visualizer|audio)\s*[\)\]]",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip()
    title_clean = re.sub(
        r"\s*\|\s*(?:official\s*(?:music\s*)?(?:video|audio)|full\s*(?:video|song)|lyrical).*$",
        "",
        title_clean,
        flags=re.IGNORECASE,
    ).strip()

    artist = channel
    if not artist or _GENERIC_CHANNEL_RE.match(artist):
        # Try extracting "Artist - Title" or "Title | Artist"
        if " | " in title_clean:
            parts = [p.strip() for p in title_clean.split(" | ") if p.strip()]
            if len(parts) >= 2:
                title_clean = parts[0]
                artist = parts[1]
        elif " - " in title_clean and not from_m:
            left, right = [p.strip() for p in title_clean.split(" - ", 1)]
            if left and right and len(left) <= 45:
                artist = left
                title_clean = right

    artist = re.sub(r"\s+", " ", artist or "Unknown Artist").strip()
    title_clean = re.sub(r"\s+", " ", title_clean or title).strip()
    return title_clean, artist, album


def _normalize_gt_thumbnail(thumb_high: str, thumb: str) -> str:
    for raw in (thumb_high, thumb):
        u = str(raw or "").strip()
        if not u:
            continue
        if "yt3.googleusercontent.com" in u or "lh3.googleusercontent.com" in u:
            # Upgrade YT Music square cover art resolution cleanly
            u = re.sub(r"=w\d+-h\d+[^&\s]*$", "=w600-h600-l90-rj", u)
            return u
    return ""


def _parse_ganatube_item(item: dict) -> Optional[dict]:
    if not isinstance(item, dict):
        return None
    vid = str(item.get("videoId") or "").strip()
    raw_title = str(item.get("title") or "").strip()
    if not vid or not raw_title or not re.match(r"^[A-Za-z0-9_-]{6,20}$", vid):
        return None

    title, artist, album = _clean_gt_title_and_artist(raw_title, str(item.get("channelTitle") or ""))
    if not title or not artist:
        return None

    try:
        dur = int(float(item.get("duration") or 0))
    except (TypeError, ValueError):
        dur = 0
    dur_estimated = bool(item.get("durationEstimated")) or dur <= 0
    if dur <= 0:
        dur = 190
    if dur < 35 or dur > 900:
        return None

    art = _normalize_gt_thumbnail(
        str(item.get("thumbnailHigh") or ""),
        str(item.get("thumbnail") or ""),
    )
    primary = re.split(r"[,&]|feat\.?|ft\.?", artist, flags=re.IGNORECASE)[0].strip() or artist

    doc = {
        "id": f"gt_{vid}",
        "videoId": vid,
        "source": "ganatube",
        "title": title,
        "artist": artist,
        "artistId": f"gta_{_slugify(primary)}",
        "primaryArtist": primary,
        "album": album,
        "duration": dur,
        "art": art,
        "directStreamUrl": "",
        "fallbackStreamUrl": "",
        "language": "",
        "genre": "",
        "year": "",
    }
    if dur_estimated:
        doc["durationEstimated"] = True
    return doc


def _to_base36(num: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if num <= 0:
        return "0"
    out = []
    n = num
    while n:
        n, rem = divmod(n, 36)
        out.append(digits[rem])
    return "".join(reversed(out))


def _ganatube_edge_token(seed: str) -> str:
    ts = int(time.time())
    digest = hashlib.sha256(f"{ts}:{(seed or '').strip()}:{_GANATUBE_EDGE_SECRET}".encode("utf-8")).hexdigest()[:32]
    return f"{_to_base36(ts)}.{digest}"


def _fetch_ganatube_json(path: str, params: dict, token_seed: str, timeout: object = 2.0) -> Optional[object]:
    """Query GanaTube primary API directly, falling back to its Cloudflare Edge API."""
    primary_url = f"https://ganatube.in/api/{path.lstrip('/')}"
    try:
        resp = _GT_SESSION.get(primary_url, params=params, headers=_GANATUBE_HEADERS, timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
    except Exception as exc:
        _LOGGER.debug("Primary GanaTube API %s failed (%s)", path, type(exc).__name__)

    edge_url = f"{GANATUBE_EDGE_API}/{path.lstrip('/')}"
    edge_headers = {**_GANATUBE_HEADERS, "X-GanaTube-Token": _ganatube_edge_token(token_seed)}
    try:
        resp = _GT_SESSION.get(edge_url, params=params, headers=edge_headers, timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
    except Exception as exc:
        _LOGGER.warning("GanaTube Edge API %s failed (%s)", path, type(exc).__name__)
    return None


def search_ganatube_songs(query: str, limit: int = 18) -> List[dict]:
    """Query GanaTube's public song catalog and return normalized, clean track dicts."""
    q = (query or "").strip()
    if not q:
        return []
    req_limit = max(1, min(int(limit), 25))
    payload = _fetch_ganatube_json(
        "songs",
        params={"q": q, "type": "song", "limit": str(req_limit)},
        token_seed=q,
        timeout=(1.8, 2.6),
    )
    if payload is None:
        return []
    raw_items = payload if isinstance(payload, list) else (payload.get("songs") or payload.get("results") or [])

    tracks: List[dict] = []
    seen_vids = set()
    for item in raw_items:
        parsed = _parse_ganatube_item(item)
        if not parsed or parsed["videoId"] in seen_vids:
            continue
        if is_unwanted_search_result(q, parsed["title"], parsed["artist"], parsed["album"]):
            continue
        seen_vids.add(parsed["videoId"])
        tracks.append(parsed)
        if len(tracks) >= limit:
            break
    return tracks


def fetch_ganatube_track_by_id(track_id: str) -> Optional[dict]:
    """Fetch metadata for a `gt_<videoId>` track directly from GanaTube."""
    vid = str(track_id or "").strip()
    if vid.startswith("gt_"):
        vid = vid[3:]
    if not vid or not re.match(r"^[A-Za-z0-9_-]{6,20}$", vid):
        return None

    for path, params in (
        ("songs", {"q": vid, "type": "song", "limit": "5"}),
        ("radio", {"videoId": vid}),
    ):
        payload = _fetch_ganatube_json(path, params=params, token_seed=vid, timeout=3.0)
        raw_items = payload if isinstance(payload, list) else (payload.get("songs") or payload.get("results") or []) if isinstance(payload, dict) else []
        for item in raw_items:
            if isinstance(item, dict) and str(item.get("videoId") or "").strip() == vid:
                parsed = _parse_ganatube_item(item)
                if parsed:
                    return parsed

    try:
        resp = _GT_SESSION.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/watch?v={vid}", "format": "json"},
            timeout=3.5,
        )
        if resp.status_code != 200:
            return None
        data = resp.json() or {}
        title = str(data.get("title") or "").strip()
        author = str(data.get("author_name") or "").strip()
        if not title:
            return None
        return _parse_ganatube_item({
            "videoId": vid,
            "title": title,
            "channelTitle": author or "Artist",
            "duration": 0,
            "durationEstimated": True,
            "thumbnail": str(data.get("thumbnail_url") or ""),
        })
    except Exception:
        return None


def _pick_direct_audio_format(
    formats: List[dict],
    quality: str,
    blocked: set[str],
) -> Optional[dict]:
    candidates = []
    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        mime = str(fmt.get("mimeType") or "").lower()
        url = str(fmt.get("url") or "").strip()
        if not mime.startswith("audio/") or not url or url in blocked:
            continue
        is_mp4 = "audio/mp4" in mime
        bitrate = int(fmt.get("bitrate") or 0)
        itag = int(fmt.get("itag") or 0)
        if quality == "balanced":
            score = (
                1 if is_mp4 else 0,
                1 if 40000 <= bitrate <= 165000 else 0,
                -abs(bitrate - 96000),
            )
        else:
            # Prefer standard 128kbps AAC in MP4 container (itag 140) for universal <audio> support
            score = (
                1 if is_mp4 else 0,
                1 if itag == 140 else 0,
                bitrate,
            )
        candidates.append((score, fmt))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def _resolve_via_innertube(
    vid: str,
    quality: str,
    blocked: set[str],
    client_ctx: dict,
    user_agent: str,
    client_label: str,
) -> Optional[Tuple[str, str, Dict[str, str], Optional[int]]]:
    try:
        resp = _GT_SESSION.post(
            _INNERTUBE_PLAYER_URL,
            json={
                "videoId": vid,
                "context": client_ctx,
                "contentCheckOk": True,
                "racyCheckOk": True,
            },
            headers={
                "Content-Type": "application/json",
                "User-Agent": user_agent,
            },
            timeout=(2.0, 3.8),
        )
        if resp.status_code != 200:
            return None
        data = resp.json() or {}
        status = str((data.get("playabilityStatus") or {}).get("status") or "").upper()
        if status and status != "OK":
            _LOGGER.debug("InnerTube %s status=%s for %s", client_label, status, vid)
            return None
        adaptive = (data.get("streamingData") or {}).get("adaptiveFormats") or []
        chosen = _pick_direct_audio_format(adaptive, quality=quality, blocked=blocked)
        if not chosen:
            return None
        stream_url = str(chosen.get("url") or "").strip()
        raw_mime = str(chosen.get("mimeType") or "audio/mp4").split(";")[0].strip().lower()
        mime = "audio/webm" if "webm" in raw_mime else "audio/mp4"
        clen = chosen.get("contentLength")
        headers = {"User-Agent": user_agent}
        return stream_url, mime, headers, int(clen) if clen else None
    except Exception as exc:
        _LOGGER.warning("InnerTube %s resolution failed for %s (%s)", client_label, vid, type(exc).__name__)
        return None


def resolve_ganatube_audio_stream(
    track_or_vid: dict | str,
    quality: str = "high",
    ignore_urls: Optional[set] = None,
) -> Optional[Tuple[str, str, Dict[str, str], Optional[int]]]:
    """Resolve a direct audio stream `(url, mime, headers, content_length)` via pure HTTP (no yt-dlp/pytubefix)."""
    if isinstance(track_or_vid, dict):
        vid = str(track_or_vid.get("videoId") or track_or_vid.get("id") or "").strip()
    else:
        vid = str(track_or_vid or "").strip()
    if vid.startswith("gt_"):
        vid = vid[3:]
    if not vid:
        return None

    blocked = {str(u).strip() for u in (ignore_urls or ()) if u}
    for client_label, ctx, ua in (
        ("IOS", _IOS_INNERTUBE_CTX, _IOS_INNERTUBE_UA),
        ("MWEB", _MWEB_INNERTUBE_CTX, _MWEB_INNERTUBE_UA),
    ):
        resolved = _resolve_via_innertube(
            vid, quality=quality, blocked=blocked, client_ctx=ctx, user_agent=ua, client_label=client_label
        )
        if resolved:
            return resolved

    return None
