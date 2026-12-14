"""Resolve authentic Spotify Canvas video loops (.cnvs.mp4) and Spotify artist portraits."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import html as html_lib
import json
import logging
import re
import threading
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import requests
from requests.adapters import HTTPAdapter

_LOGGER = logging.getLogger(__name__)

_HTTP = requests.Session()
_HTTP.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=32))
_HTTP.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
})

_LOCK = threading.RLock()
_CANVAS_BY_TRACK_KEY: "OrderedDict[Tuple[str, str], Tuple[float, Optional[str]]]" = OrderedDict()
_CANVAS_BY_SPOTIFY_TID: "OrderedDict[str, Tuple[float, Optional[str]]]" = OrderedDict()
_ARTIST_INFO: "OrderedDict[str, Tuple[float, Optional[Tuple[str, str, str]]]]" = OrderedDict()
_ARTIST_CANVASES: "OrderedDict[str, Tuple[float, List[Tuple[str, str]]]]" = OrderedDict()
_ARTIST_TRACK_CATALOG: "OrderedDict[str, Tuple[float, List[Tuple[str, str]]]]" = OrderedDict()
_OEMBED_TITLES: "OrderedDict[str, str]" = OrderedDict()
_CF_BLOCKED_UNTIL: float = 0.0

_CACHE_TTL_HIT = 6 * 3600
_CACHE_TTL_MISS = 900
_CACHE_TTL_ERROR = 30
_CF_BLOCK_COOLDOWN = 300
_MAX_CANVAS_CACHE = 800


def _bounded_set(cache: OrderedDict, key, value, max_size: int = _MAX_CANVAS_CACHE) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_size:
        cache.popitem(last=False)

_VARIANT_WORDS = {"remix", "slowed", "reverb", "sped", "lofi", "instrumental", "karaoke", "unplugged", "acoustic", "live"}

_STOP_WORDS = {
    "official", "video", "music", "audio", "lyric", "lyrics", "lyrical",
    "full", "song", "hd", "4k", "feat", "ft", "remix", "version", "from",
    "bonus", "track", "extended", "instrumental", "radio", "edit",
    "remaster", "remastered", "deluxe", "acoustic", "unplugged", "single",
}


def _norm_tokens(text: str) -> List[str]:
    raw = html_lib.unescape(text or "")
    # Strip parenthetical/bracketed tags and trailing metadata clauses ("- From ...", "| ...")
    raw = re.sub(r"\([^)]*\)|\[[^\]]*\]|\|.*$", " ", raw)
    raw = re.sub(r"\s+[-–—]\s+(?:from|bonus|feat\.?|ft\.?|extended|instrumental|remaster(?:ed)?|radio|acoustic|live|single)\b.*$", " ", raw, flags=re.IGNORECASE)
    words = re.findall(r"[a-z0-9]+", raw.lower())
    filtered = [w for w in words if w and w not in _STOP_WORDS]
    return filtered or words


def _titles_match(target_title: str, cand_title: str) -> bool:
    t1 = _norm_tokens(target_title)
    t2 = _norm_tokens(cand_title)
    if not t1 or not t2:
        return False
    s1 = "".join(t1)
    s2 = "".join(t2)
    if s1 == s2:
        return True
    if min(len(s1), len(s2)) >= 4 and (s1 in s2 or s2 in s1):
        return True
    set1, set2 = set(t1), set(t2)
    overlap = len(set1 & set2)
    min_len = min(len(set1), len(set2))
    return overlap >= min(2, min_len) and overlap / max(1, min_len) >= 0.72


def _lookup_artist_info(artist_name: str) -> Optional[Tuple[str, str, str]]:
    """Return (canvas_slug, spotify_artist_id, portrait_url) for an artist name."""
    global _CF_BLOCKED_UNTIL
    key = artist_name.strip().lower()
    if not key:
        return None
    now = time.time()
    with _LOCK:
        cached = _ARTIST_INFO.get(key)
        if cached and now < cached[0]:
            return cached[1]
        if now < _CF_BLOCKED_UNTIL:
            return None

    info: Optional[Tuple[str, str, str]] = None
    had_error = False
    try:
        resp = _HTTP.get(
            f"https://www.canvasdownloader.com/api/search?q={quote_plus(artist_name)}",
            headers={"Accept": "application/json"},
            timeout=4.5,
        )
        if resp.ok:
            data = resp.json()
            artists = data.get("artists") or []
            if artists:
                norm_target = re.sub(r"\W+", "", key)
                chosen = None
                for a in artists:
                    a_norm = re.sub(r"\W+", "", (a.get("name") or "").lower())
                    if a_norm == norm_target or norm_target in a_norm or a_norm in norm_target:
                        chosen = a
                        break
                chosen = chosen or artists[0]
                slug = str(chosen.get("slug") or "")
                uri = str(chosen.get("uri") or "")
                sp_aid = uri.split(":")[-1] if uri.startswith("spotify:artist:") else ""
                raw_img = str(chosen.get("img") or "")
                portrait = raw_img.replace("0000f178", "0000e5eb") if raw_img else ""
                if slug or sp_aid:
                    info = (slug, sp_aid, portrait)
        else:
            had_error = True
            _LOGGER.warning("CanvasDownloader artist search HTTP %s for %r", resp.status_code, artist_name)
            if resp.status_code == 403:
                with _LOCK:
                    _CF_BLOCKED_UNTIL = now + _CF_BLOCK_COOLDOWN
    except Exception as exc:
        had_error = True
        _LOGGER.warning("CanvasDownloader artist search failed for %r (%s)", artist_name, type(exc).__name__)
        info = None

    ttl = _CACHE_TTL_HIT if info else (_CACHE_TTL_ERROR if had_error else _CACHE_TTL_MISS)
    with _LOCK:
        _bounded_set(_ARTIST_INFO, key, (now + ttl, info))
    return info


def lookup_spotify_artist_portrait(artist_name: str) -> Optional[str]:
    """Return a high-res Spotify CDN portrait image for `artist_name` if known."""
    for cand in _split_artist_candidates(artist_name, ""):
        info = _lookup_artist_info(cand)
        if info and info[2]:
            return info[2]
    return None


def _fetch_embed_tracks(sp_artist_id: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    try:
        resp = _HTTP.get(f"https://open.spotify.com/embed/artist/{sp_artist_id}", timeout=4.5)
        if not resp.ok:
            _LOGGER.warning("Spotify embed artist HTTP %s for %s", resp.status_code, sp_artist_id)
            return out
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text)
        if not m:
            return out
        data = json.loads(m.group(1))
        track_list = (
            (((data.get("props") or {}).get("pageProps") or {}).get("state") or {}).get("data") or {}
        ).get("entity", {}).get("trackList") or []
        for item in track_list:
            uri = str(item.get("uri") or "")
            tname = str(item.get("title") or "").strip()
            if uri.startswith("spotify:track:") and tname:
                out.append((uri.split(":")[-1], tname))
    except Exception as exc:
        _LOGGER.warning("Spotify embed artist failed for %s (%s)", sp_artist_id, type(exc).__name__)
    return out


def _fetch_kworb_tracks(sp_artist_id: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    try:
        resp = _HTTP.get(f"https://kworb.net/spotify/artist/{sp_artist_id}_songs.html", timeout=4.5)
        if not resp.ok:
            if resp.status_code != 404:
                _LOGGER.warning("Kworb artist HTTP %s for %s", resp.status_code, sp_artist_id)
            return out
        for tid, raw_title in re.findall(
            r'href="https://open\.spotify\.com/track/([A-Za-z0-9]{22})"[^>]*>([^<]+)</a>',
            resp.text,
        ):
            tname = html_lib.unescape(raw_title).strip()
            if tid and tname:
                out.append((tid, tname))
    except Exception as exc:
        _LOGGER.warning("Kworb artist failed for %s (%s)", sp_artist_id, type(exc).__name__)
    return out


def _fetch_artist_spotify_catalog(sp_artist_id: str) -> List[Tuple[str, str]]:
    if not sp_artist_id:
        return []
    now = time.time()
    with _LOCK:
        cached = _ARTIST_TRACK_CATALOG.get(sp_artist_id)
        if cached and now - cached[0] < _CACHE_TTL_HIT:
            return list(cached[1])

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_embed = pool.submit(_fetch_embed_tracks, sp_artist_id)
        f_kworb = pool.submit(_fetch_kworb_tracks, sp_artist_id)
        embed_rows = f_embed.result()
        kworb_rows = f_kworb.result()

    seen = set()
    merged: List[Tuple[str, str]] = []
    for tid, tname in embed_rows + kworb_rows:
        if tid not in seen:
            seen.add(tid)
            merged.append((tid, tname))

    if merged:
        with _LOCK:
            _ARTIST_TRACK_CATALOG[sp_artist_id] = (now, merged)
    return merged


def _fetch_canvas_by_track_id(spotify_tid: str) -> Optional[str]:
    if not spotify_tid:
        return None
    now = time.time()
    with _LOCK:
        cached = _CANVAS_BY_SPOTIFY_TID.get(spotify_tid)
        if cached and now < cached[0]:
            return cached[1]

    mp4: Optional[str] = None
    had_error = False
    try:
        resp = _HTTP.get(
            "https://www.canvasdownloader.com/canvas",
            params={"link": f"https://open.spotify.com/track/{spotify_tid}"},
            timeout=5.5,
        )
        if resp.ok:
            m = re.search(r'<source[^>]+src="(https://canvaz\.scdn\.co/[^"]+\.mp4)', resp.text)
            if m:
                mp4 = m.group(1).split("#")[0]
        else:
            had_error = True
            _LOGGER.warning("CanvasDownloader track HTTP %s for %s", resp.status_code, spotify_tid)
    except Exception as exc:
        had_error = True
        _LOGGER.warning("CanvasDownloader track failed for %s (%s)", spotify_tid, type(exc).__name__)
        mp4 = None

    ttl = _CACHE_TTL_HIT if mp4 else (_CACHE_TTL_ERROR if had_error else _CACHE_TTL_MISS)
    with _LOCK:
        _bounded_set(_CANVAS_BY_SPOTIFY_TID, spotify_tid, (now + ttl, mp4))
    return mp4


def _rank_matching_track_ids(target_title: str, catalog: List[Tuple[str, str]]) -> List[str]:
    t_toks = _norm_tokens(target_title)
    if not t_toks:
        return []
    target_joined = "".join(t_toks)
    target_lower_words = set(re.findall(r"[a-z0-9]+", target_title.lower()))

    scored: List[Tuple[float, str]] = []
    for tid, cand_title in catalog:
        if not _titles_match(target_title, cand_title):
            continue
        c_toks = _norm_tokens(cand_title)
        cand_joined = "".join(c_toks)
        cand_words = set(re.findall(r"[a-z0-9]+", cand_title.lower()))
        score = 10.0 if cand_joined == target_joined else (6.0 if target_joined in cand_joined else 3.0)
        extra_variants = (cand_words & _VARIANT_WORDS) - target_lower_words
        score -= len(extra_variants) * 2.5
        scored.append((score, tid))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [tid for _, tid in scored]


def _fetch_artist_canvases(slug: str) -> List[Tuple[str, str]]:
    now = time.time()
    with _LOCK:
        cached = _ARTIST_CANVASES.get(slug)
        if cached and now - cached[0] < _CACHE_TTL_HIT:
            return list(cached[1])

    entries: List[Tuple[str, str]] = []
    try:
        resp = _HTTP.get(f"https://www.canvasdownloader.com/artists/{slug}", timeout=5.0)
        if resp.ok:
            html_body = resp.text
            blocks = html_body.split("artist-page__canvas-container")
            for blk in blocks[1:]:
                vid_m = re.search(r'<source[^>]+src="(https://canvaz\.scdn\.co/[^"]+\.mp4)', blk)
                tid_m = re.search(r'spotify:track:([A-Za-z0-9]+)', blk)
                if vid_m and tid_m:
                    clean_mp4 = vid_m.group(1).split("#")[0]
                    entries.append((tid_m.group(1), clean_mp4))
    except Exception:
        entries = []

    if entries:
        with _LOCK:
            _ARTIST_CANVASES[slug] = (now, entries)
    return entries


def _fetch_spotify_track_title(spotify_tid: str) -> str:
    with _LOCK:
        if spotify_tid in _OEMBED_TITLES:
            return _OEMBED_TITLES[spotify_tid]

    title = ""
    try:
        resp = _HTTP.get(
            f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{spotify_tid}",
            timeout=2.5,
        )
        if resp.ok:
            title = str((resp.json() or {}).get("title") or "").strip()
        elif resp.status_code != 404:
            _LOGGER.warning("Spotify oEmbed HTTP %s for %s", resp.status_code, spotify_tid)
    except Exception:
        title = ""

    if title:
        with _LOCK:
            _OEMBED_TITLES[spotify_tid] = title
    return title


def _split_artist_candidates(raw_artist: str, raw_title: str) -> List[str]:
    ignored = {
        "unknown artist", "soniq", "various artists", "topic",
        "t-series", "tseries", "sony music", "sony music india", "sony music south",
        "zee music", "zee music company", "saregama", "saregama music", "tips official",
        "yrf", "speed records", "eros now", "aditya music", "lahari music",
        "think music india", "anand audio", "junglee music", "times music",
    }
    parts = re.split(r"[,&/\u2022|]|\b(?:feat\.?|ft\.?|with|x)\b", raw_artist or "", flags=re.IGNORECASE)
    if " - " in (raw_title or ""):
        parts.extend((raw_title or "").split(" - ", 1))
    if " | " in (raw_title or ""):
        parts.extend((raw_title or "").split(" | ")[1:])
    seen = set()
    out: List[str] = []
    for p in parts:
        cleaned = re.sub(r"\s*-\s*topic$", "", p.strip(), flags=re.IGNORECASE)
        cleaned = re.sub(r"vevo$", "", cleaned, flags=re.IGNORECASE).strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in ignored or low in seen or len(cleaned) < 2:
            continue
        seen.add(low)
        out.append(cleaned)
        if len(out) >= 4:
            break
    return out


_CANVAS_URL_RE = re.compile(
    r"^https://canvaz\.scdn\.co/[A-Za-z0-9_./-]+\.(?:cnvs\.)?mp4(?:\?[^#\s]*)?$"
)


def get_canvas_lookup_candidates(track: dict) -> Tuple[str, List[str]]:
    """Return (title, artist_candidates) for Canvas resolution (both server and browser CORS fallback)."""
    if not isinstance(track, dict):
        return "", []
    title = str(track.get("title") or "").strip()
    primary = str(track.get("primaryArtist") or "").strip()
    full_artist = str(track.get("artist") or "").strip()
    combined_artist = f"{primary}, {full_artist}" if (primary and full_artist and primary.lower() != full_artist.lower()) else (primary or full_artist)
    return title, _split_artist_candidates(combined_artist, title)


def rank_spotify_tracks_for_artist(sp_artist_id: str, title: str, limit: int = 3) -> List[str]:
    """Return ranked Spotify track IDs for `sp_artist_id` matching `title`."""
    sp_aid = (sp_artist_id or "").strip()
    if not sp_aid or not (title or "").strip() or not re.match(r"^[A-Za-z0-9]{15,30}$", sp_aid):
        return []
    catalog = _fetch_artist_spotify_catalog(sp_aid)
    return _rank_matching_track_ids(title, catalog)[:limit]


def register_resolved_canvas(track: dict, canvas_url: str) -> bool:
    """Validate and cache a Canvas MP4 URL reported from the client browser."""
    clean_url = str(canvas_url or "").split("#")[0].strip()
    if not _CANVAS_URL_RE.match(clean_url):
        return False
    title, artists = get_canvas_lookup_candidates(track)
    title_norm = "".join(_norm_tokens(title))
    if not artists or not title_norm:
        return False
    now = time.time()
    with _LOCK:
        _CANVAS_BY_TRACK_KEY[(artists[0].lower(), title_norm)] = (now + _CACHE_TTL_HIT, clean_url)
    return True


def resolve_spotify_canvas_url(track: dict) -> Optional[str]:
    """Return an authentic Spotify Canvas MP4 URL for `track` if found on CanvasDownloader."""
    title, artists = get_canvas_lookup_candidates(track)
    if not title or not artists:
        return None

    title_norm = "".join(_norm_tokens(title))
    if not title_norm:
        return None
    cache_key = (artists[0].lower(), title_norm)

    now = time.time()
    with _LOCK:
        cached = _CANVAS_BY_TRACK_KEY.get(cache_key)
        if cached and now < cached[0]:
            return cached[1]
        cf_blocked = now < _CF_BLOCKED_UNTIL

    if cf_blocked:
        return None

    matched_url: Optional[str] = None
    seen_artists = set()
    checked_tids = set()
    deadline = time.monotonic() + 12.0
    for cand_artist in artists:
        if time.monotonic() >= deadline:
            break
        with _LOCK:
            if time.time() < _CF_BLOCKED_UNTIL:
                break
        info = _lookup_artist_info(cand_artist)
        if not info:
            continue
        slug, sp_aid, _ = info
        dedupe_key = sp_aid or slug
        if not dedupe_key or dedupe_key in seen_artists:
            continue
        seen_artists.add(dedupe_key)

        if sp_aid and time.monotonic() < deadline:
            catalog = _fetch_artist_spotify_catalog(sp_aid)
            candidate_tids = _rank_matching_track_ids(title, catalog)
            for tid in candidate_tids[:2]:
                if tid in checked_tids or time.monotonic() >= deadline:
                    continue
                checked_tids.add(tid)
                mp4_url = _fetch_canvas_by_track_id(tid)
                if mp4_url:
                    matched_url = mp4_url
                    break
            if matched_url:
                break

        if slug and time.monotonic() + 2.5 < deadline:
            entries = _fetch_artist_canvases(slug)[:24]
            if entries:
                with ThreadPoolExecutor(max_workers=10) as pool:
                    titles = list(pool.map(_fetch_spotify_track_title, [tid for tid, _ in entries]))
                for (_tid, mp4_url), sp_title in zip(entries, titles):
                    if sp_title and _titles_match(title, sp_title):
                        matched_url = mp4_url
                        break
                if matched_url:
                    break

    with _LOCK:
        if matched_url:
            _CANVAS_BY_TRACK_KEY[cache_key] = (now + _CACHE_TTL_HIT, matched_url)
        elif now >= _CF_BLOCKED_UNTIL:
            ttl = _CACHE_TTL_ERROR if time.monotonic() >= deadline else _CACHE_TTL_MISS
            _CANVAS_BY_TRACK_KEY[cache_key] = (now + ttl, None)
    return matched_url
