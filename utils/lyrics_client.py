"""Synced & plain lyrics resolver using LRCLIB with in-memory TTL caching."""

from __future__ import annotations

from collections import OrderedDict
import html as html_lib
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

_HTTP = requests.Session()
_HTTP.mount("https://", HTTPAdapter(pool_connections=12, pool_maxsize=24))
_HTTP.headers.update({
    "User-Agent": "SoniQDesktop/1.0 (https://github.com/soniq-audio)",
    "Accept": "application/json",
})

_LOCK = threading.RLock()
_CACHE: "OrderedDict[str, Tuple[float, Dict[str, Any]]]" = OrderedDict()
_TRANS_CACHE: "OrderedDict[str, Tuple[float, List[str]]]" = OrderedDict()
_MAX_LYRICS_CACHE = 800
_TTL_HIT = 12 * 3600
_TTL_MISS = 900

_LRC_LINE_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]\s*(.*)")


def _clean_query_part(text: str) -> str:
    raw = html_lib.unescape(text or "")
    raw = re.sub(r"\([^)]*\)|\[[^\]]*\]|\|.*$", " ", raw)
    raw = re.sub(
        r"\s+[-–—]\s+(?:from|bonus|feat\.?|ft\.?|extended|instrumental|remaster(?:ed)?|radio|acoustic|live|single)\b.*$",
        " ",
        raw,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\s+", " ", raw).strip()


def _parse_synced_lrc(lrc_text: str) -> List[Dict[str, Any]]:
    lines: List[Dict[str, Any]] = []
    for raw_line in (lrc_text or "").splitlines():
        m = _LRC_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        mins = int(m.group(1))
        secs = int(m.group(2))
        frac_str = m.group(3) or "0"
        ms = int(frac_str.ljust(3, "0")[:3])
        ts = mins * 60.0 + secs + ms / 1000.0
        text = m.group(4).strip()
        if text:
            lines.append({"time": round(ts, 3), "text": text})
    lines.sort(key=lambda item: item["time"])
    return lines


def _parse_plain_lyrics(plain_text: str) -> List[Dict[str, Any]]:
    lines: List[Dict[str, Any]] = []
    for raw_line in (plain_text or "").splitlines():
        text = raw_line.strip()
        if text:
            lines.append({"time": None, "text": text})
    return lines


def fetch_track_lyrics(
    track_id: str,
    title: str,
    artist: str,
    album: str = "",
    duration: Optional[int] = None,
) -> Dict[str, Any]:
    """Fetch synced or plain lyrics for a track from LRCLIB with in-memory caching."""
    clean_title = _clean_query_part(title)
    clean_artist = re.split(r"[,&]|feat\.?|ft\.?", _clean_query_part(artist), flags=re.IGNORECASE)[0].strip()
    cache_key = f"{track_id}|{clean_title.lower()}|{clean_artist.lower()}"

    now = time.time()
    with _LOCK:
        cached = _CACHE.get(cache_key)
        if cached and cached[0] > now:
            return dict(cached[1])

    result: Dict[str, Any] = {
        "ok": False,
        "synced": False,
        "lines": [],
        "source": "none",
    }

    if not clean_title:
        return result

    try:
        params: Dict[str, Any] = {"track_name": clean_title}
        if clean_artist:
            params["artist_name"] = clean_artist
        if album:
            params["album_name"] = _clean_query_part(album)
        if duration and duration > 15:
            params["duration"] = int(duration)

        resp = _HTTP.get("https://lrclib.net/api/get", params=params, timeout=4.5)
        item = resp.json() if resp.ok else None

        if not item or (not item.get("syncedLyrics") and not item.get("plainLyrics")):
            q = f"{clean_title} {clean_artist}".strip()
            s_resp = _HTTP.get("https://lrclib.net/api/search", params={"q": q}, timeout=4.5)
            if s_resp.ok:
                candidates = s_resp.json() or []
                for cand in candidates:
                    if cand.get("syncedLyrics"):
                        item = cand
                        break
                if not item and candidates:
                    item = candidates[0]

        if isinstance(item, dict):
            synced_lines = _parse_synced_lrc(item.get("syncedLyrics") or "")
            if synced_lines:
                result = {
                    "ok": True,
                    "synced": True,
                    "lines": synced_lines,
                    "source": "lrclib",
                }
            else:
                plain_lines = _parse_plain_lyrics(item.get("plainLyrics") or "")
                if plain_lines:
                    result = {
                        "ok": True,
                        "synced": False,
                        "lines": plain_lines,
                        "source": "lrclib",
                    }
    except Exception:
        pass

    ttl = _TTL_HIT if result["ok"] else _TTL_MISS
    with _LOCK:
        _CACHE[cache_key] = (now + ttl, dict(result))
        _CACHE.move_to_end(cache_key)
        while len(_CACHE) > _MAX_LYRICS_CACHE:
            _CACHE.popitem(last=False)

    return result


def translate_lyric_lines(
    lines: List[str],
    target_lang: str = "en",
    cache_id: str = "",
) -> List[str]:
    """Translate lyric lines line-for-line into `target_lang` with in-memory caching."""
    clean_lines = [str(x or "").strip() for x in (lines or [])][:140]
    if not clean_lines:
        return []
    tl = re.sub(r"[^a-zA-Z-]", "", (target_lang or "en").strip()) or "en"
    digest = f"{cache_id}|{tl}|" + str(hash("\n".join(clean_lines)))
    now = time.time()
    with _LOCK:
        cached = _TRANS_CACHE.get(digest)
        if cached and cached[0] > now:
            return list(cached[1])

    translated: List[str] = []
    chunk_size = 24
    try:
        for idx in range(0, len(clean_lines), chunk_size):
            chunk = clean_lines[idx : idx + chunk_size]
            joined = "\n".join(chunk)
            resp = _HTTP.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "auto", "tl": tl, "dt": "t", "q": joined},
                timeout=6.0,
            )
            if not resp.ok:
                translated.extend(chunk)
                continue
            payload = resp.json()
            raw_text = "".join(
                str(part[0]) for part in (payload[0] or []) if isinstance(part, list) and part and part[0]
            )
            parts = [p.strip() for p in raw_text.splitlines()]
            if len(parts) == len(chunk):
                translated.extend(parts)
            else:
                # Pad/trim carefully if translator merged or split a line
                for j, orig in enumerate(chunk):
                    translated.append(parts[j] if j < len(parts) and parts[j] else orig)
    except Exception:
        while len(translated) < len(clean_lines):
            translated.append(clean_lines[len(translated)])

    result = translated[: len(clean_lines)]
    if result:
        with _LOCK:
            _TRANS_CACHE[digest] = (now + _TTL_HIT, list(result))
            _TRANS_CACHE.move_to_end(digest)
            while len(_TRANS_CACHE) > _MAX_LYRICS_CACHE:
                _TRANS_CACHE.popitem(last=False)
    return result
