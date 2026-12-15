"""Fast, strictly verified Spotify 640x640 album art resolution via https://downloadcover.art/."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import html as html_lib
import json
import logging
import re
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote_plus

import requests
from requests.adapters import HTTPAdapter

from utils.canvas_resolver import (
    _fetch_kworb_tracks,
    _norm_tokens,
    get_canvas_lookup_candidates,
    track_cache_title_key,
)

_LOGGER = logging.getLogger(__name__)

DOWNLOADCOVER_API_URL = "https://downloadcover.art/api/apee"

_HTTP = requests.Session()
_HTTP.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=32))
_HTTP.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
})

_LOCK = threading.RLock()
_COVER_BY_TID: "OrderedDict[str, Tuple[float, Optional[dict]]]" = OrderedDict()
_ART_BY_TRACK_ID: "OrderedDict[str, Tuple[float, Optional[str], str]]" = OrderedDict()
_ART_BY_TRACK_KEY: "OrderedDict[Tuple[str, str], Tuple[float, Optional[str], str]]" = OrderedDict()
_ARTIST_CANDS_CACHE: "OrderedDict[str, Tuple[float, List[Tuple[str, str]]]]" = OrderedDict()
_EMBED_TRACKS_CACHE: "OrderedDict[str, Tuple[float, List[dict]]]" = OrderedDict()
_CF_BLOCKED_UNTIL: float = 0.0
_DC_COOLDOWN_UNTIL: float = 0.0

_MAX_CACHE_ENTRIES = 1500
_TTL_HIT = 24 * 3600
_TTL_ARTIST = 6 * 3600
_TTL_MISS = 1800
_TTL_ERROR = 45

_ENRICH_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="sp-art-warm")
_ENRICH_INFLIGHT: set = set()

_COMPILATION_ALBUM_RE = re.compile(
    r"\b(?:best\s+of|collection\s+of|top\s+hits|hot\s+hits|love\s+dose|valentine|"
    r"wedding\s+(?:love|songs|hits)|world\s+music\s+day|trending\s+(?:love|songs|hits)|"
    r"hits\s+of|bollywood\s+hits|essential|anthology|greatest\s+hits|ultimate|jukebox|"
    r"evergreen|superhit|non-?stop|rewind|dil\s+se\s+dance|soulful\s+hits|"
    r"all\s+time\s+hits|party\s+hits|chill\s+hits|love\s+wali\s+feeling|mixtape|compilation)\b",
    re.IGNORECASE,
)

_SPOTIFY_URL_RE = re.compile(
    r"(?:https?://open\.spotify\.com/(?:intl-[a-z-]+/)?(track|album|artist|playlist|show|episode)/|spotify:(track|album|artist|playlist|show|episode):)([A-Za-z0-9]{22})",
    re.IGNORECASE,
)
_BARE_TID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
_SPOTIFY_ART_URL_RE = re.compile(
    r"^https://(?:i|mosaic)\.scdn\.co/image/[A-Za-z0-9_-]+(?:\?[^#\s]*)?$"
)
_SIZE_PREFIX_RE = re.compile(r"^(https://i\.scdn\.co/image/ab67616d0000)(?:1e02|4851|82c1)([a-f0-9]+)$")

_INPUT_TYPE_MAP = {
    "track": "tracks",
    "tracks": "tracks",
    "album": "albums",
    "albums": "albums",
    "artist": "artists",
    "artists": "artists",
    "playlist": "playlists",
    "playlists": "playlists",
    "show": "shows",
    "shows": "shows",
    "episode": "episodes",
    "episodes": "episodes",
}

_VARIANT_WORDS = {
    "remix", "lofi", "lo-fi", "slowed", "reverb", "sped", "instrumental",
    "karaoke", "unplugged", "acoustic", "live", "cover", "8d", "mashup", "nightcore",
}


def _lru_set(cache: OrderedDict, key, value, max_size: int = _MAX_CACHE_ENTRIES) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_size:
        cache.popitem(last=False)


def extract_spotify_resource(value: str, default_type: str = "tracks") -> Tuple[str, str]:
    """Extract `(input_type, spotify_id)` from a Spotify share URL, URI, or raw ID."""
    raw = str(value or "").strip()
    if not raw:
        return "", ""
    m = _SPOTIFY_URL_RE.search(raw)
    if m:
        kind = (m.group(1) or m.group(2) or "track").lower()
        return _INPUT_TYPE_MAP.get(kind, "tracks"), m.group(3)
    if _BARE_TID_RE.match(raw):
        return _INPUT_TYPE_MAP.get(default_type.lower(), "tracks"), raw
    return "", ""


def extract_spotify_track_id(value: str) -> str:
    """Extract a 22-char Spotify track ID from a share URL, URI, or raw ID."""
    input_type, sid = extract_spotify_resource(value, default_type="tracks")
    return sid if input_type == "tracks" else ""


def upgrade_spotify_art_url(url: str) -> str:
    """Validate and normalize a Spotify CDN image URL to 640x640 resolution."""
    clean = str(url or "").split("#")[0].strip()
    if not _SPOTIFY_ART_URL_RE.match(clean):
        return ""
    return _SIZE_PREFIX_RE.sub(r"\g<1>b273\g<2>", clean)


def is_spotify_art_url(url: str) -> bool:
    return bool(_SPOTIFY_ART_URL_RE.match(str(url or "").strip()))


def _all_title_words(text: str) -> set:
    raw = html_lib.unescape(text or "")
    return set(re.findall(r"[a-z0-9]+", raw.lower()))


def strict_titles_match(target_title: str, cand_title: str) -> bool:
    """Strictly match two track titles without loose substring false-positives."""
    t1 = _norm_tokens(target_title)
    t2 = _norm_tokens(cand_title)
    if not t1 or not t2:
        return False

    w1 = _all_title_words(target_title)
    w2 = _all_title_words(cand_title)
    for v in _VARIANT_WORDS:
        if (v in w1) != (v in w2):
            return False

    s1 = "".join(t1)
    s2 = "".join(t2)
    if s1 == s2:
        return True

    set1, set2 = set(t1), set(t2)
    inter = len(set1 & set2)
    if not inter:
        return False
    return (inter / len(set1)) >= 0.8 and (inter / len(set2)) >= 0.8


def _phonetic_words(text: str) -> List[str]:
    words = re.findall(r"[a-z0-9]+", html_lib.unescape(text or "").lower())
    out: List[str] = []
    for w in words:
        p = re.sub(r"([a-z])\1+", r"\1", w)
        p = (
            p.replace("mohammad", "mohamad")
            .replace("mohammed", "mohamad")
            .replace("muhammad", "mohamad")
            .replace("muhammed", "mohamad")
            .replace("ph", "f")
            .replace("bh", "b")
            .replace("dh", "d")
            .replace("aa", "a")
            .replace("ee", "i")
            .replace("oo", "u")
        )
        out.append(p)
    return out


def strict_artists_match(target_artists: List[str], cand_artists: List[str]) -> bool:
    """Verify that at least one target artist matches the Spotify track's artist credits."""
    if not target_artists or not cand_artists:
        return False
    cand_phon = set(_phonetic_words(" ".join(cand_artists)))
    if not cand_phon:
        return False
    for ta in target_artists:
        tp = [w for w in _phonetic_words(ta) if len(w) >= 2]
        if not tp:
            continue
        if all(w in cand_phon for w in tp):
            return True
        hits = sum(1 for w in tp if w in cand_phon)
        if hits >= 1 and (hits / len(tp)) >= 0.6:
            return True
    return False


def _artist_search_variants(name: str) -> List[str]:
    base = re.sub(r"\s+", " ", (name or "").strip())
    if not base:
        return []
    variants = [base]
    if re.search(r"\bmohammad\b", base, re.IGNORECASE):
        variants.append(re.sub(r"\bmohammad\b", "Mohammed", base, flags=re.IGNORECASE))
    elif re.search(r"\bmohammed\b", base, re.IGNORECASE):
        variants.append(re.sub(r"\bmohammed\b", "Mohammad", base, flags=re.IGNORECASE))
    if "." in base:
        no_dots = re.sub(r"\.", " ", base)
        variants.append(re.sub(r"\s+", " ", no_dots).strip())
        variants.append(base.replace(".", ""))
    seen = set()
    out: List[str] = []
    for v in variants:
        low = v.lower()
        if v and low not in seen:
            seen.add(low)
            out.append(v)
    return out[:2]


def _lookup_artist_candidates(artist_name: str) -> List[Tuple[str, str]]:
    """Return matching `(sp_artist_id, sp_artist_name)` candidates for `artist_name`."""
    global _CF_BLOCKED_UNTIL
    key = (artist_name or "").strip().lower()
    if not key:
        return []

    now = time.time()
    with _LOCK:
        cached = _ARTIST_CANDS_CACHE.get(key)
        if cached and now < cached[0]:
            return list(cached[1])
        if now < _CF_BLOCKED_UNTIL:
            return []

    cands: List[Tuple[str, str]] = []
    had_error = False
    for query in _artist_search_variants(artist_name):
        try:
            resp = _HTTP.get(
                f"https://www.canvasdownloader.com/api/search?q={quote_plus(query)}",
                timeout=3.5,
            )
            if resp.ok:
                artists = (resp.json() or {}).get("artists") or []
                norm_q = re.sub(r"\W+", "", query.lower())
                phon_q = "".join(_phonetic_words(query))
                exact: List[Tuple[str, str]] = []
                partial: List[Tuple[str, str]] = []
                for a in artists[:8]:
                    aname = str(a.get("name") or "").strip()
                    uri = str(a.get("uri") or "")
                    sp_aid = uri.split(":")[-1] if uri.startswith("spotify:artist:") else ""
                    if not aname or not sp_aid:
                        continue
                    a_norm = re.sub(r"\W+", "", aname.lower())
                    a_phon = "".join(_phonetic_words(aname))
                    if a_norm == norm_q or (phon_q and a_phon == phon_q):
                        exact.append((sp_aid, aname))
                    elif min(len(norm_q), len(a_norm)) >= 5 and (norm_q in a_norm or a_norm in norm_q):
                        partial.append((sp_aid, aname))
                cands = exact + partial
                if cands:
                    break
            else:
                had_error = True
                if resp.status_code == 403:
                    with _LOCK:
                        _CF_BLOCKED_UNTIL = now + 300
                    break
        except Exception:
            had_error = True

    deduped: List[Tuple[str, str]] = []
    seen = set()
    for sp_aid, aname in cands:
        if sp_aid not in seen:
            seen.add(sp_aid)
            deduped.append((sp_aid, aname))
        if len(deduped) >= 4:
            break

    ttl = _TTL_ARTIST if deduped else (_TTL_ERROR if had_error else _TTL_MISS)
    with _LOCK:
        _lru_set(_ARTIST_CANDS_CACHE, key, (now + ttl, deduped), max_size=500)
    return deduped


def _fetch_artist_embed_tracks_rich(sp_artist_id: str) -> List[dict]:
    """Fetch top-10 tracks with `id`, `title`, `subtitle`, and `durationSec` from Spotify embed."""
    if not sp_artist_id:
        return []
    now = time.time()
    with _LOCK:
        cached = _EMBED_TRACKS_CACHE.get(sp_artist_id)
        if cached and now < cached[0]:
            return list(cached[1])

    rows: List[dict] = []
    had_error = False
    try:
        resp = _HTTP.get(f"https://open.spotify.com/embed/artist/{sp_artist_id}", timeout=3.5)
        if resp.ok:
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text)
            if m:
                data = json.loads(m.group(1))
                track_list = (
                    (((data.get("props") or {}).get("pageProps") or {}).get("state") or {}).get("data") or {}
                ).get("entity", {}).get("trackList") or []
                for item in track_list:
                    uri = str(item.get("uri") or "")
                    tname = str(item.get("title") or "").strip()
                    if uri.startswith("spotify:track:") and tname:
                        dur_ms = int(item.get("duration") or 0)
                        rows.append({
                            "id": uri.split(":")[-1],
                            "title": tname,
                            "subtitle": str(item.get("subtitle") or "").strip(),
                            "durationSec": round(dur_ms / 1000) if dur_ms > 0 else 0,
                        })
        elif resp.status_code != 404:
            had_error = True
    except Exception:
        had_error = True

    ttl = _TTL_ARTIST if rows else (_TTL_ERROR if had_error else _TTL_MISS)
    with _LOCK:
        _lru_set(_EMBED_TRACKS_CACHE, sp_artist_id, (now + ttl, rows), max_size=500)
    return rows


def rank_strict_spotify_tracks_for_artist(
    sp_artist_id: str,
    title: str,
    target_artists: Optional[List[str]] = None,
    target_duration: int = 0,
    limit: int = 5,
) -> List[str]:
    """Return strictly matched Spotify track IDs for `sp_artist_id`."""
    sp_aid = (sp_artist_id or "").strip()
    if not sp_aid or not (title or "").strip() or not re.match(r"^[A-Za-z0-9]{15,30}$", sp_aid):
        return []

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_emb = pool.submit(_fetch_artist_embed_tracks_rich, sp_aid)
        f_kw = pool.submit(_fetch_kworb_tracks, sp_aid)
        embed_rows = f_emb.result()
        kworb_rows = f_kw.result()

    # Prefer artist- and duration-verified embed tracks alongside Kworb canonical tracks
    matched: List[str] = []
    seen = set()
    for row in embed_rows:
        if not strict_titles_match(title, row["title"]):
            continue
        if target_artists and row.get("subtitle") and not strict_artists_match(target_artists, [row["subtitle"]]):
            continue
        if target_duration > 30 and row.get("durationSec", 0) > 30:
            if abs(row["durationSec"] - target_duration) > max(25, int(target_duration * 0.25)):
                continue
        if row["id"] not in seen:
            seen.add(row["id"])
            matched.append(row["id"])
            if len(matched) >= limit:
                return matched[:limit]

    for tid, cand_title in kworb_rows:
        if tid not in seen and strict_titles_match(title, cand_title):
            seen.add(tid)
            matched.append(tid)
            if len(matched) >= limit:
                break
    return matched[:limit]


def _pick_best_image_from_payload(payload: dict, input_type: str) -> str:
    if not isinstance(payload, dict):
        return ""
    if input_type == "tracks":
        images = (payload.get("album") or {}).get("images") or payload.get("images") or []
    elif input_type == "episodes":
        images = payload.get("images") or (payload.get("show") or {}).get("images") or []
    else:
        images = payload.get("images") or []

    best_url = ""
    best_width = -1
    for img in images:
        if not isinstance(img, dict):
            continue
        cand = upgrade_spotify_art_url(img.get("url") or "")
        if not cand:
            continue
        width = int(img.get("width") or 0)
        if width > best_width:
            best_width = width
            best_url = cand
    return best_url


def _fetch_spotify_track_embed_meta(sid: str) -> Optional[dict]:
    """Fetch verified track metadata + 640x640 Spotify CDN art directly from Spotify track embed."""
    if not sid:
        return None
    try:
        resp = _HTTP.get(f"https://open.spotify.com/embed/track/{sid}", timeout=3.5)
        if not resp.ok:
            return None
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text)
        if not m:
            return None
        data = json.loads(m.group(1))
        ent = (
            (((data.get("props") or {}).get("pageProps") or {}).get("state") or {}).get("data") or {}
        ).get("entity") or {}
        if not isinstance(ent, dict):
            return None

        images = (ent.get("visualIdentity") or {}).get("image") or []
        best_url = ""
        best_w = -1
        for img in images:
            if not isinstance(img, dict):
                continue
            raw_u = str(img.get("url") or "").split("#")[0].strip()
            if not raw_u:
                continue
            # Normalize spotifycdn.com / scdn.co hash to canonical 640x640 i.scdn.co URL
            hash_part = raw_u.rsplit("/", 1)[-1].split("?")[0]
            if re.match(r"^[a-zA-Z0-9_-]{20,}$", hash_part):
                cand = upgrade_spotify_art_url(f"https://i.scdn.co/image/{hash_part}")
            else:
                cand = upgrade_spotify_art_url(raw_u)
            if not cand:
                continue
            w = int(img.get("maxWidth") or img.get("width") or 0)
            if w > best_w:
                best_w = w
                best_url = cand
        if not best_url:
            return None

        artist_names = [
            str(a.get("name") or "").strip()
            for a in (ent.get("artists") or [])
            if isinstance(a, dict) and a.get("name")
        ]
        dur_ms = int(ent.get("duration") or 0)
        return {
            "id": sid,
            "artUrl": best_url,
            "name": str(ent.get("name") or ent.get("title") or "").strip(),
            "artists": artist_names,
            "album": "",
            "durationSec": round(dur_ms / 1000) if dur_ms > 0 else 0,
        }
    except Exception:
        return None


def _fetch_downloadcover_meta(spotify_url_or_id: str, input_type: str = "tracks") -> Optional[dict]:
    """Fetch normalized metadata + 640x640 art URL via downloadcover.art with Spotify embed fallback."""
    global _DC_COOLDOWN_UNTIL
    resolved_type, sid = extract_spotify_resource(spotify_url_or_id, default_type=input_type)
    if not sid:
        return None
    cache_key = f"{resolved_type}:{sid}"

    now = time.time()
    with _LOCK:
        cached = _COVER_BY_TID.get(cache_key)
        if cached and now < cached[0]:
            _COVER_BY_TID.move_to_end(cache_key)
            return dict(cached[1]) if cached[1] else None
        dc_cooling = now < _DC_COOLDOWN_UNTIL

    meta: Optional[dict] = None
    had_error = False
    if not dc_cooling:
        try:
            resp = _HTTP.get(
                DOWNLOADCOVER_API_URL,
                params={"inputType": resolved_type, "id": sid},
                timeout=3.5,
            )
            if resp.status_code == 200:
                payload = resp.json() or {}
                art_url = _pick_best_image_from_payload(payload, resolved_type)
                if art_url:
                    raw_artists = payload.get("artists") or []
                    artist_names = [
                        str(a.get("name") if isinstance(a, dict) else a or "").strip()
                        for a in raw_artists
                        if a
                    ]
                    dur_ms = int(payload.get("duration_ms") or 0)
                    meta = {
                        "id": sid,
                        "artUrl": art_url,
                        "name": str(payload.get("name") or "").strip(),
                        "artists": [n for n in artist_names if n],
                        "album": str((payload.get("album") or {}).get("name") or "").strip(),
                        "durationSec": round(dur_ms / 1000) if dur_ms > 0 else 0,
                    }
            elif resp.status_code != 404:
                had_error = True
                if resp.status_code >= 500 or resp.status_code == 429:
                    with _LOCK:
                        _DC_COOLDOWN_UNTIL = now + 30
                _LOGGER.warning("downloadcover.art HTTP %s for %s/%s", resp.status_code, resolved_type, sid)
        except Exception as exc:
            had_error = True
            _LOGGER.warning("downloadcover.art request failed for %s/%s (%s)", resolved_type, sid, type(exc).__name__)

    if not meta and resolved_type == "tracks":
        meta = _fetch_spotify_track_embed_meta(sid)
        if meta:
            had_error = False

    ttl = _TTL_HIT if meta else (_TTL_ERROR if had_error else _TTL_MISS)
    with _LOCK:
        _lru_set(_COVER_BY_TID, cache_key, (now + ttl, meta))
    return dict(meta) if meta else None


def fetch_spotify_cover_via_downloadcover(
    spotify_url_or_id: str, input_type: str = "tracks"
) -> Optional[str]:
    """Fetch high-res Spotify cover art via https://downloadcover.art/api/apee."""
    meta = _fetch_downloadcover_meta(spotify_url_or_id, input_type=input_type)
    return meta["artUrl"] if meta else None


def fetch_spotify_cover_by_track_id(spotify_tid_or_url: str) -> Optional[str]:
    """Fetch 640x640 Spotify cover art URL (`i.scdn.co`) for a Spotify track ID or URL."""
    return fetch_spotify_cover_via_downloadcover(spotify_tid_or_url, input_type="tracks")


def _verify_downloadcover_match(
    meta: Optional[dict],
    target_title: str,
    target_artists: List[str],
    target_duration: int = 0,
) -> bool:
    if not meta or not meta.get("artUrl"):
        return False
    sp_name = meta.get("name") or ""
    sp_artists = meta.get("artists") or []
    if not sp_name or not strict_titles_match(target_title, sp_name):
        return False
    if target_artists and sp_artists and not strict_artists_match(target_artists, sp_artists):
        return False
    sp_dur = int(meta.get("durationSec") or 0)
    if target_duration > 30 and sp_dur > 30:
        if abs(sp_dur - target_duration) > max(25, int(target_duration * 0.25)):
            return False
    return True


def get_cached_spotify_art(track_id: str, title: str = "", artist: str = "") -> Optional[Tuple[str, str]]:
    """Fast RAM-only lookup for an already-resolved Spotify cover URL `(art_url, spotify_tid)`."""
    now = time.time()
    with _LOCK:
        if track_id:
            cached = _ART_BY_TRACK_ID.get(track_id)
            if cached and now < cached[0] and cached[1]:
                _ART_BY_TRACK_ID.move_to_end(track_id)
                return cached[1], cached[2]
        if title and artist:
            title_norm = track_cache_title_key(title)
            prim_norm = artist.strip().lower()
            if title_norm and prim_norm:
                cached_k = _ART_BY_TRACK_KEY.get((prim_norm, title_norm))
                if cached_k and now < cached_k[0] and cached_k[1]:
                    _ART_BY_TRACK_KEY.move_to_end((prim_norm, title_norm))
                    return cached_k[1], cached_k[2]
    return None


def _persist_track_art(db, track_id: str, art_url: str, spotify_tid: str = "") -> None:
    if db is None or not track_id or not art_url:
        return
    updates: Dict[str, str] = {"art": art_url}
    if spotify_tid:
        updates["spotifyTrackId"] = spotify_tid
    try:
        db["tracks"].update_one({"id": track_id}, {"$set": updates})
    except Exception:
        pass


def register_resolved_spotify_art(
    track: dict, art_url: str, spotify_tid: str = "", db=None
) -> Optional[str]:
    """Validate, normalize to 640x640, cache, and persist a Spotify cover URL for `track`."""
    upgraded = upgrade_spotify_art_url(art_url)
    if not upgraded:
        return None
    tid_str = str((track or {}).get("id") or "").strip()
    sp_tid = extract_spotify_track_id(spotify_tid)
    title, artists = get_canvas_lookup_candidates(track or {})
    title_norm = track_cache_title_key(title)
    now = time.time()

    with _LOCK:
        if tid_str:
            _lru_set(_ART_BY_TRACK_ID, tid_str, (now + _TTL_HIT, upgraded, sp_tid))
        if artists and title_norm:
            _lru_set(_ART_BY_TRACK_KEY, (artists[0].lower(), title_norm), (now + _TTL_HIT, upgraded, sp_tid))

    if db is not None and tid_str:
        _persist_track_art(db, tid_str, upgraded, sp_tid)
    return upgraded


def _extract_expected_origin(track_album: str, target_title: str) -> str:
    m = re.search(r'(?:\(|-\s+)from\s+["\']?([^"\')\]]+)["\']?', target_title or "", flags=re.IGNORECASE)
    if m and m.group(1).strip():
        return m.group(1).strip()
    alb = (track_album or "").strip()
    if alb and alb.lower() not in {"single", "album", "recommended", "queue"} and not _COMPILATION_ALBUM_RE.search(alb):
        return alb
    return ""


def _score_album_match(
    cand_album: str,
    target_title: str,
    expected_origin: str = "",
) -> float:
    """Rank verified cover candidates so original/soundtrack albums beat compilations."""
    alb = (cand_album or "").strip()
    alb_low = alb.lower()
    t_low = (target_title or "").lower()
    score = 0.0

    if alb and _COMPILATION_ALBUM_RE.search(alb):
        if not expected_origin or _COMPILATION_ALBUM_RE.search(expected_origin) is None:
            if not any(w in t_low for w in ("best of", "mashup", "trending")):
                score -= 80.0

    alb_toks = set(_norm_tokens(alb))
    if expected_origin:
        orig_toks = set(_norm_tokens(expected_origin))
        if orig_toks and alb_toks:
            overlap = len(orig_toks & alb_toks) / len(orig_toks)
            if overlap >= 0.75:
                score += 70.0
            elif overlap >= 0.4:
                score += 30.0

    title_toks = set(_norm_tokens(target_title))
    if title_toks and alb_toks and (title_toks <= alb_toks or alb_toks <= title_toks):
        score += 18.0

    for extra_tag in ("live", "deluxe", "reworked", "remix", "instrumental"):
        if extra_tag in alb_low and extra_tag not in t_low:
            score -= 15.0

    if alb:
        score += max(0.0, 5.0 - len(alb) * 0.05)
    return score


def _fetch_itunes_fallback_art(
    title: str,
    artists: List[str],
    target_dur: int = 0,
    expected_origin: str = "",
    allow_compilations: bool = True,
) -> Optional[str]:
    """Strictly matched official studio cover fallback when Spotify embed/Kworb has no entry."""
    clean_t = " ".join(_norm_tokens(title)) or title
    if not clean_t or not artists:
        return None
    q = f"{clean_t} {artists[0]}".strip()
    try:
        resp = _HTTP.get(
            "https://itunes.apple.com/search",
            params={"term": q, "entity": "song", "limit": "6"},
            timeout=3.5,
        )
        if not resp.ok:
            return None
        items = resp.json().get("results") or []
    except Exception:
        return None

    best_score = -999.0
    best_url: Optional[str] = None
    for item in items:
        if not isinstance(item, dict):
            continue
        t_name = str(item.get("trackName") or "").strip()
        a_name = str(item.get("artistName") or "").strip()
        c_name = str(item.get("collectionName") or "").strip()
        art100 = str(item.get("artworkUrl100") or "").strip()
        if not t_name or not a_name or not art100:
            continue
        if not strict_titles_match(title, t_name):
            continue
        if not strict_artists_match(artists, [a_name]):
            continue
        dur_sec = round(int(item.get("trackTimeMillis") or 0) / 1000)
        if target_dur > 30 and dur_sec > 30:
            if abs(dur_sec - target_dur) > max(25, int(target_dur * 0.25)):
                continue
        sc = _score_album_match(c_name, title, expected_origin)
        if not allow_compilations and sc <= -50.0:
            continue
        if sc > best_score:
            best_score = sc
            best_url = art100.replace("100x100bb", "600x600bb")
    return best_url


def resolve_spotify_album_art(track: dict, db=None) -> Optional[Tuple[str, str]]:
    """Resolve strictly matched 640x640 Spotify cover art via downloadcover.art."""
    if not isinstance(track, dict):
        return None

    tid = str(track.get("id") or "").strip()
    existing_art = upgrade_spotify_art_url(track.get("art") or "")
    explicit_sp_tid = extract_spotify_track_id(
        track.get("spotifyTrackId") or track.get("spotifyUrl") or ""
    )
    if existing_art:
        return existing_art, explicit_sp_tid

    if explicit_sp_tid:
        cover = fetch_spotify_cover_by_track_id(explicit_sp_tid)
        if cover:
            register_resolved_spotify_art(track, cover, explicit_sp_tid, db=db)
            return cover, explicit_sp_tid

    title, artists = get_canvas_lookup_candidates(track)
    if not title or not artists:
        return None
    title_norm = track_cache_title_key(title)
    if not title_norm:
        return None

    try:
        target_dur = 0 if track.get("durationEstimated") else int(float(track.get("duration") or 0))
    except (TypeError, ValueError):
        target_dur = 0
    expected_origin = _extract_expected_origin(str(track.get("album") or ""), title)
    raw_existing_art = str(track.get("art") or "").strip()
    has_original_cdn_art = bool(raw_existing_art and ("saavncdn" in raw_existing_art or "googleusercontent.com" in raw_existing_art))

    now = time.time()
    key = (artists[0].lower(), title_norm)
    with _LOCK:
        if tid:
            c_id = _ART_BY_TRACK_ID.get(tid)
            if c_id and now < c_id[0]:
                return (c_id[1], c_id[2]) if c_id[1] else None
        c_key = _ART_BY_TRACK_KEY.get(key)
        if c_key and now < c_key[0]:
            if c_key[1] and tid:
                _lru_set(_ART_BY_TRACK_ID, tid, c_key)
            return (c_key[1], c_key[2]) if c_key[1] else None

    # Step 1: Parallel artist search across top 3 track artists (handles lyricist-first metadata)
    sp_aids: List[str] = []
    seen_aids = set()
    search_artists = artists[:3]
    with ThreadPoolExecutor(max_workers=min(3, len(search_artists))) as pool:
        for cand_list in pool.map(_lookup_artist_candidates, search_artists):
            for sp_aid, _aname in cand_list:
                if sp_aid not in seen_aids:
                    seen_aids.add(sp_aid)
                    sp_aids.append(sp_aid)

    resolved_url: Optional[str] = None
    resolved_sp_tid = ""

    if sp_aids:
        # Step 2: Fetch Spotify embed AND Kworb catalogs in parallel so canonical albums beat compilations
        target_aids = sp_aids[:3]
        with ThreadPoolExecutor(max_workers=min(6, len(target_aids) * 2)) as pool:
            embed_futs = [pool.submit(_fetch_artist_embed_tracks_rich, aid) for aid in target_aids]
            kworb_futs = [pool.submit(_fetch_kworb_tracks, aid) for aid in target_aids]
            embed_lists = [f.result() for f in embed_futs]
            kworb_lists = [f.result() for f in kworb_futs]

        candidate_tids: List[str] = []
        seen_tids = set()
        # Collect Kworb canonical candidates first, then Embed candidates
        for kl in kworb_lists:
            for k_tid, k_title in kl:
                if k_tid not in seen_tids and strict_titles_match(title, k_title):
                    seen_tids.add(k_tid)
                    candidate_tids.append(k_tid)
                    if len(candidate_tids) >= 3:
                        break
            if len(candidate_tids) >= 3:
                break

        for rows in embed_lists:
            for row in rows:
                if not strict_titles_match(title, row["title"]):
                    continue
                if row.get("subtitle") and not strict_artists_match(artists, [row["subtitle"]]):
                    continue
                if target_dur > 30 and row.get("durationSec", 0) > 30:
                    if abs(row["durationSec"] - target_dur) > max(25, int(target_dur * 0.25)):
                        continue
                if row["id"] not in seen_tids:
                    seen_tids.add(row["id"])
                    candidate_tids.append(row["id"])

        # Step 3: Verify candidate Spotify track IDs in parallel and pick highest-scoring album match
        check_tids = candidate_tids[:6]
        best_score = -999.0
        if check_tids:
            with ThreadPoolExecutor(max_workers=min(6, len(check_tids))) as pool:
                metas = list(pool.map(lambda stid: _fetch_downloadcover_meta(stid, input_type="tracks"), check_tids))
            for idx, (sp_tid, meta) in enumerate(zip(check_tids, metas)):
                if not _verify_downloadcover_match(meta, title, artists, target_dur):
                    continue
                sc = _score_album_match((meta or {}).get("album") or "", title, expected_origin) - idx * 1.0
                if sc > best_score:
                    best_score = sc
                    resolved_url = meta["artUrl"]
                    resolved_sp_tid = sp_tid
        if resolved_url and best_score <= -50.0 and has_original_cdn_art and expected_origin:
            resolved_url = None
            resolved_sp_tid = ""

    # Step 4: Strictly matched studio album fallback when artist is absent from CanvasDownloader/Kworb
    if not resolved_url:
        itunes_url = _fetch_itunes_fallback_art(
            title,
            artists,
            target_dur=target_dur,
            expected_origin=expected_origin,
            allow_compilations=not (has_original_cdn_art and expected_origin),
        )
        if itunes_url:
            resolved_url = itunes_url
            resolved_sp_tid = ""

    ttl = _TTL_HIT if resolved_url else _TTL_MISS
    with _LOCK:
        if tid:
            _lru_set(_ART_BY_TRACK_ID, tid, (now + ttl, resolved_url, resolved_sp_tid))
        _lru_set(_ART_BY_TRACK_KEY, key, (now + ttl, resolved_url, resolved_sp_tid))

    if resolved_url and db is not None and tid:
        _persist_track_art(db, tid, resolved_url, resolved_sp_tid)

    return (resolved_url, resolved_sp_tid) if resolved_url else None


def resolve_batch_spotify_art(tracks: List[dict], db=None, max_count: int = 24) -> Dict[str, dict]:
    """Resolve Spotify cover art for a batch of tracks concurrently."""
    targets = [t for t in (tracks or []) if isinstance(t, dict) and t.get("id")][:max_count]
    if not targets:
        return {}

    results: Dict[str, dict] = {}
    pending: List[dict] = []
    for t in targets:
        tid = str(t["id"])
        existing = upgrade_spotify_art_url(t.get("art") or "")
        if existing:
            results[tid] = {"artUrl": existing, "spotifyTrackId": str(t.get("spotifyTrackId") or "")}
            continue
        cached = get_cached_spotify_art(tid, t.get("title") or "", t.get("primaryArtist") or t.get("artist") or "")
        if cached:
            results[tid] = {"artUrl": cached[0], "spotifyTrackId": cached[1]}
            continue
        pending.append(t)

    if pending:
        with ThreadPoolExecutor(max_workers=min(4, len(pending))) as pool:
            futs = {str(t["id"]): pool.submit(resolve_spotify_album_art, t, db) for t in pending}
            for tid, fut in futs.items():
                try:
                    res = fut.result(timeout=5.5)
                    if res:
                        results[tid] = {"artUrl": res[0], "spotifyTrackId": res[1]}
                except Exception:
                    pass
    return results


def _enrich_single_track(track: dict, db) -> None:
    tid = str((track or {}).get("id") or "").strip()
    try:
        res = resolve_spotify_album_art(track, db=db)
        if res and tid:
            from utils.music_catalog import get_memo_track, memoize_tracks

            memo = get_memo_track(tid)
            if memo:
                memo["art"] = res[0]
                if res[1]:
                    memo["spotifyTrackId"] = res[1]
                memoize_tracks([memo])
    except Exception:
        pass
    finally:
        if tid:
            with _LOCK:
                _ENRICH_INFLIGHT.discard(tid)


def enrich_tracks_spotify_art_async(
    tracks: Iterable[dict], db=None, max_count: int = 20
) -> None:
    """Upgrade top catalog tracks to 640x640 Spotify cover art in the background."""
    if getattr(_ENRICH_POOL, "_work_queue", None) and _ENRICH_POOL._work_queue.qsize() >= 12:
        return
    queued = 0
    for t in tracks or ():
        if queued >= max_count:
            break
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id") or "").strip()
        if not tid or is_spotify_art_url(t.get("art") or ""):
            continue
        cached = get_cached_spotify_art(tid, t.get("title") or "", t.get("primaryArtist") or t.get("artist") or "")
        if cached:
            continue
        with _LOCK:
            if tid in _ENRICH_INFLIGHT:
                continue
            if len(_ENRICH_INFLIGHT) > 500:
                _ENRICH_INFLIGHT.clear()
            _ENRICH_INFLIGHT.add(tid)
        try:
            _ENRICH_POOL.submit(_enrich_single_track, dict(t), db)
            queued += 1
        except RuntimeError:
            with _LOCK:
                _ENRICH_INFLIGHT.discard(tid)
            break
