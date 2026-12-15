"""Live music catalog, search, artist details, insights, and recommendations via JioSaavn."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import re
import threading
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

import requests
from pymongo import UpdateOne

from utils.canvas_resolver import lookup_spotify_artist_portrait
from utils.ganatube_client import (
    fetch_ganatube_track_by_id,
    is_unwanted_search_result,
    search_ganatube_songs,
)
from utils.saavn_client import (
    fetch_saavn_artist_details,
    fetch_saavn_song_by_id,
    fetch_saavn_song_recommendations,
    fetch_saavn_track_credits,
    search_jiosaavn_songs,
    search_saavn_artists,
)
from utils.spotify_art import get_cached_spotify_art, is_spotify_art_url

_TRACK_MEMO: "OrderedDict[str, dict]" = OrderedDict()
_MAX_TRACK_MEMO = 1000
_MEMO_LOCK = threading.Lock()
_UPSERT_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="catalog-upsert")
_SEARCH_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="live-search")


def memoize_tracks(tracks: List[dict]) -> None:
    with _MEMO_LOCK:
        for t in tracks or []:
            tid = t.get("id")
            if tid and t.get("title") and t.get("artist"):
                _TRACK_MEMO[tid] = dict(t)
                _TRACK_MEMO.move_to_end(tid)
                while len(_TRACK_MEMO) > _MAX_TRACK_MEMO:
                    _TRACK_MEMO.popitem(last=False)


def get_memo_track(track_id: str) -> Optional[dict]:
    with _MEMO_LOCK:
        t = _TRACK_MEMO.get(track_id)
        if t is not None:
            _TRACK_MEMO.move_to_end(track_id)
            return dict(t)
    return None


FALLBACK_ART = "https://wwwmarketing.scdn.co/static/rive/premium/assets/wrapped/india/mainCoverArt.jpg"

_TINTS = [
    "#3d1d2b",
    "#1f2b49",
    "#1a3a2a",
    "#492d19",
    "#332248",
    "#451624",
    "#1b3847",
    "#3d2c1e",
]

_ARTIST_COLORS = [
    "rgba(190, 40, 50, 0.38)",
    "rgba(30, 95, 160, 0.38)",
    "rgba(30, 215, 96, 0.30)",
    "rgba(180, 120, 48, 0.36)",
    "rgba(130, 65, 190, 0.36)",
]

_SEARCH_CACHE: Dict[str, Tuple[List[dict], List[dict], float]] = {}
_SEARCH_TTL_SECONDS = 60 * 15
_ARTIST_CACHE: Dict[str, Tuple[dict, float]] = {}
_ARTIST_TTL_SECONDS = 60 * 60
_VIBE_CACHE: Dict[str, Tuple[List[dict], float]] = {}
_VIBE_TTL_SECONDS = 60 * 15
_RADIO_CACHE: Dict[str, Tuple[List[dict], float]] = {}
_RADIO_TTL_SECONDS = 60 * 10
_HOME_MIX_CACHE: Dict[str, Tuple[List[dict], float]] = {}
_HOME_MIX_TTL_SECONDS = 60 * 30
_INSIGHTS_CACHE: Dict[str, Tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or "artist"


def _pick_tint(key: str) -> str:
    idx = sum(ord(c) for c in (key or "a")) % len(_TINTS)
    return _TINTS[idx]


def _pick_artist_color(key: str) -> str:
    idx = sum(ord(c) for c in (key or "a")) % len(_ARTIST_COLORS)
    return _ARTIST_COLORS[idx]


def _format_count(n: int, suffix: str = "followers") -> str:
    if n <= 0:
        return "Verified Artist"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M {suffix}"
    if n >= 1_000:
        return f"{n:,} {suffix}"
    return f"{n} {suffix}"


def _primary_artist_name(artist_str: str) -> str:
    parts = re.split(r"[,&]|feat\.?|ft\.?", artist_str or "", flags=re.IGNORECASE)
    return (parts[0] if parts else artist_str or "").strip()


def _base_title(title: str) -> str:
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title or "")
    s = re.sub(r"\s*[|•·—–]\s*.*$", "", s)
    s = re.sub(r"\s+-\s+.*$", "", s) if len(s.split(" - ")[0].strip()) >= 4 else s
    return re.sub(r"\s+", " ", s).strip()


_KEEP_VARIANT_TAGS = (
    "remix",
    "unplugged",
    "acoustic",
    "lofi",
    "lo-fi",
    "slowed",
    "reverb",
    "live",
    "instrumental",
)


_COMPILATION_ALBUM_RE = re.compile(
    r"\b(?:best\s+of|collection\s+of|top\s+hits|hot\s+hits|love\s+dose|valentine|"
    r"wedding\s+(?:love|songs|hits)|world\s+music\s+day|trending\s+(?:love|songs|hits)|"
    r"hits\s+of|bollywood\s+hits|essential|anthology|greatest\s+hits|ultimate|jukebox|"
    r"evergreen|superhit|non-?stop|rewind|dil\s+se\s+dance|soulful\s+hits|"
    r"all\s+time\s+hits|party\s+hits|chill\s+hits|mashup)\b",
    re.IGNORECASE,
)


def _is_compilation_album(album: str, title: str = "") -> bool:
    alb = (album or "").strip()
    if not alb or alb.lower() in {"single", "album", "recommended", "queue"}:
        return False
    t_low = (title or "").lower()
    m = _COMPILATION_ALBUM_RE.search(alb)
    if m and m.group(0).lower() not in t_low:
        return True
    return False


def _artist_token_set(artist_str: str) -> set:
    parts = [
        re.sub(r"\W+", "", p.strip().lower())
        for p in re.split(r"[,&;]|feat\.?|ft\.?", artist_str or "", flags=re.IGNORECASE)
        if p and p.strip()
    ]
    return {p for p in parts if len(p) >= 2}


def _tracks_are_duplicates(t1: dict, t2: dict) -> bool:
    k1, p1 = _dedup_key(t1.get("title") or "", t1.get("artist") or "")
    k2, p2 = _dedup_key(t2.get("title") or "", t2.get("artist") or "")
    if not k1 or k1 != k2:
        return False
    if p1 and p2 and (p1 == p2 or (len(p1) >= 4 and len(p2) >= 4 and (p1 in p2 or p2 in p1))):
        return True
    a1 = _artist_token_set(t1.get("artist") or "")
    a2 = _artist_token_set(t2.get("artist") or "")
    return bool(a1 & a2)


def _dedup_key(title: str, artist: str) -> Tuple[str, str]:
    base = re.sub(r"\W+", "", _base_title(title).lower())
    if not base:
        base = re.sub(r"\W+", "", (title or "").lower())
    t_low = (title or "").lower()
    variant_suffix = "".join(tag for tag in _KEEP_VARIANT_TAGS if re.search(rf"\b{re.escape(tag)}\b", t_low))
    prim = re.sub(r"\W+", "", _primary_artist_name(artist).lower())
    return base + variant_suffix, prim


def _query_tokens(text: str) -> set:
    return set(re.findall(r"[a-z0-9]+", (text or "").lower()))


def _score_search_track(track: dict, query: str, src_rank: int = 0) -> float:
    q_norm = re.sub(r"\s+", " ", _base_title(query).lower()).strip()
    raw_title = track.get("title") or ""
    t_norm = re.sub(r"\s+", " ", _base_title(raw_title).lower()).strip()
    full_t_norm = raw_title.lower().strip()
    a_norm = (track.get("artist") or "").lower().strip()
    album_norm = (track.get("album") or "").lower().strip()

    score = 0.0
    if t_norm == q_norm or full_t_norm == q_norm:
        score += 140.0
    elif t_norm.startswith(q_norm) or full_t_norm.startswith(q_norm):
        score += 85.0
    elif q_norm in t_norm or q_norm in full_t_norm:
        score += 50.0

    q_toks = _query_tokens(query)
    t_toks = _query_tokens(raw_title)
    a_toks = _query_tokens(a_norm)
    artist_is_title = bool(a_toks and t_toks and a_toks <= t_toks)
    if q_toks:
        score += (len(q_toks & t_toks) / len(q_toks)) * 60.0
        if not artist_is_title:
            score += (len(q_toks & a_toks) / len(q_toks)) * 35.0
        combined_toks = t_toks | a_toks
        if q_toks <= combined_toks:
            score += 25.0

    q_clean = query.lower().strip()
    if (a_norm == q_clean or _primary_artist_name(a_norm) == q_clean) and a_norm != t_norm and a_norm != full_t_norm:
        score += 35.0

    # Prefer original/non-compilation album versions and clean studio tracks
    is_comp = _is_compilation_album(album_norm, raw_title)
    if is_comp:
        score -= 22.0
    elif album_norm and album_norm != "single":
        score += 5.0

    if not str(track.get("id") or "").startswith("gt_"):
        score += 28.0

    # Extra unrequested tag penalty (e.g. reworked/live/deluxe if user searched bare title)
    if t_norm != full_t_norm and any(
        w in full_t_norm and w not in q_clean for w in ("reworked", "live", "remix", "instrumental", "unplugged", "acoustic")
    ):
        score -= 18.0

    # Preserve upstream popularity / relevance order strongly
    score += max(0.0, 26.0 - src_rank * 2.0)
    return score


def _normalize_saavn_song(item: dict) -> Tuple[dict, dict]:
    refs = item.get("artistRefs") or []
    first_ref = refs[0] if refs else {}
    primary_name = first_ref.get("name") or _primary_artist_name(item["artist"])
    saavn_aid = first_ref.get("saavnId") or ""
    artist_id = f"jsa_{saavn_aid}" if saavn_aid else f"jsa_{_slugify(primary_name)}"
    track_art = item.get("art") or FALLBACK_ART
    spotify_tid = ""
    cached_sp = get_cached_spotify_art(item["id"], item["title"], primary_name)
    if cached_sp:
        track_art = cached_sp[0]
        spotify_tid = cached_sp[1]
    artist_img = first_ref.get("img") or track_art

    t_doc = {
        "id": item["id"],
        "title": item["title"],
        "artist": item["artist"],
        "artistId": artist_id,
        "primaryArtist": primary_name,
        "saavnArtistId": saavn_aid,
        "album": item["album"],
        "duration": item["duration"],
        "art": track_art,
        "tint": _pick_tint(item["id"] + item["title"]),
        "directStreamUrl": item["directStreamUrl"],
        "fallbackStreamUrl": item.get("fallbackStreamUrl") or "",
        "language": item.get("language") or "",
        "genre": item.get("genre") or item.get("language") or "",
        "year": item.get("year") or "",
    }
    if spotify_tid:
        t_doc["spotifyTrackId"] = spotify_tid
    a_doc = {
        "id": artist_id,
        "saavnId": saavn_aid,
        "name": primary_name,
        "listeners": "Artist",
        "img": artist_img,
        "color": _pick_artist_color(primary_name),
        "trackIds": [t_doc["id"]],
    }
    return t_doc, a_doc


def _saavn_songs_to_tracks(saavn_items: List[dict]) -> List[dict]:
    out: List[dict] = []
    for item in saavn_items or []:
        t_doc, _ = _normalize_saavn_song(item)
        out.append(t_doc)
    return out


def resolve_saavn_track_by_id(track_id: str, db=None) -> Optional[dict]:
    """Fetch a single JioSaavn track by ID, normalize, memoize, and optionally persist."""
    tid = str(track_id or "").strip()
    if not tid:
        return None
    memo = get_memo_track(tid)
    if memo:
        return memo
    raw = fetch_saavn_song_by_id(tid)
    if not raw:
        return None
    t_doc, a_doc = _normalize_saavn_song(raw)
    memoize_tracks([t_doc])
    if db is not None:
        upsert_discovered_catalog_async(db, [t_doc], [a_doc])
    return t_doc


def _normalize_ganatube_song(item: dict) -> Tuple[dict, dict]:
    t_doc = dict(item)
    tid = t_doc["id"]
    primary_name = t_doc.get("primaryArtist") or _primary_artist_name(t_doc.get("artist") or "")
    track_art = t_doc.get("art") or ""
    spotify_tid = ""
    cached_sp = get_cached_spotify_art(tid, t_doc.get("title") or "", primary_name)
    if cached_sp:
        track_art = cached_sp[0]
        spotify_tid = cached_sp[1]
    t_doc["art"] = track_art or FALLBACK_ART
    t_doc["tint"] = _pick_tint(tid + (t_doc.get("title") or ""))
    if spotify_tid:
        t_doc["spotifyTrackId"] = spotify_tid

    aid = t_doc.get("artistId") or f"gta_{_slugify(primary_name)}"
    a_doc = {
        "id": aid,
        "name": primary_name,
        "listeners": "Artist",
        "img": t_doc["art"],
        "color": _pick_artist_color(primary_name),
        "trackIds": [tid],
    }
    return t_doc, a_doc


def resolve_ganatube_track_by_id(track_id: str, db=None) -> Optional[dict]:
    """Fetch a single GanaTube track by `gt_<videoId>`, normalize, memoize, and optionally persist."""
    tid = str(track_id or "").strip()
    if not tid:
        return None
    memo = get_memo_track(tid)
    if memo:
        return memo
    raw = fetch_ganatube_track_by_id(tid)
    if not raw:
        return None
    t_doc, a_doc = _normalize_ganatube_song(raw)
    memoize_tracks([t_doc])
    if db is not None:
        upsert_discovered_catalog_async(db, [t_doc], [a_doc])
    return t_doc


def search_live_music(query: str, limit: int = 30) -> Tuple[List[dict], List[dict]]:
    """Search clean studio songs & artists via JioSaavn, supplementing missing tracks via GanaTube."""
    q = " ".join((query or "").split()).strip()
    if not q:
        return [], []

    clean_limit = max(1, min(35, int(limit or 30)))
    cache_key = f"v4::{q.lower()}"
    now = time.time()
    with _CACHE_LOCK:
        cached = _SEARCH_CACHE.get(cache_key)
        if cached and cached[2] > now:
            return cached[0][:clean_limit], cached[1]

    saavn_lim = min(28, max(18, clean_limit))
    gt_lim = min(14, max(8, clean_limit // 2))
    f_saavn = _SEARCH_POOL.submit(search_jiosaavn_songs, q, saavn_lim, True, (2.5, 4.5))
    f_saavn_artists = _SEARCH_POOL.submit(search_saavn_artists, q, 6)
    f_ganatube = _SEARCH_POOL.submit(search_ganatube_songs, q, gt_lim)

    done, pending = wait({f_saavn, f_saavn_artists, f_ganatube}, timeout=3.2)
    saavn_items = []
    if f_saavn in done or f_saavn.done():
        try:
            saavn_items = f_saavn.result() or []
        except Exception:
            saavn_items = []
    elif pending and f_saavn in pending:
        try:
            saavn_items = f_saavn.result(timeout=1.6) or []
        except Exception:
            saavn_items = []

    if len(saavn_items) < 3:
        # Fallback retry without strict variant filtering or stripped punctuation so valid studio songs aren't hidden
        alt_q = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", q)
        alt_q = re.sub(r"[.\-_:,'\"`!?]+", " ", alt_q)
        alt_q = re.sub(r"\s+", " ", alt_q).strip() or q
        try:
            extra_items = search_jiosaavn_songs(alt_q, saavn_lim, False, (2.2, 3.8))
            seen_ids = {x.get("id") for x in saavn_items}
            for it in extra_items:
                if it.get("id") not in seen_ids:
                    seen_ids.add(it.get("id"))
                    saavn_items.append(it)
        except Exception:
            pass

    try:
        saavn_artists = f_saavn_artists.result(timeout=0.25) if f_saavn_artists.done() else []
    except Exception:
        saavn_artists = []
    try:
        gt_items = f_ganatube.result(timeout=0.6 if len(saavn_items) < 4 else 0.15)
    except Exception:
        gt_items = []

    tracks: List[dict] = []
    rank_by_id: Dict[str, int] = {}
    artists_map: Dict[str, dict] = {}

    for sa in saavn_artists:
        aid = f"jsa_{sa['saavnId']}"
        if aid not in artists_map:
            artists_map[aid] = {
                "id": aid,
                "saavnId": sa["saavnId"],
                "name": sa["name"],
                "listeners": "Artist",
                "img": sa["img"] or FALLBACK_ART,
                "color": _pick_artist_color(sa["name"]),
                "trackIds": [],
            }

    # 1. Add JioSaavn studio results first, preferring canonical non-compilation albums on duplicates
    for idx, item in enumerate(saavn_items):
        t_doc, a_doc = _normalize_saavn_song(item)
        dup_idx = next((i for i, existing in enumerate(tracks) if _tracks_are_duplicates(existing, t_doc)), None)
        if dup_idx is not None:
            existing = tracks[dup_idx]
            if _is_compilation_album(existing.get("album") or "", existing.get("title") or "") and not _is_compilation_album(
                t_doc.get("album") or "", t_doc.get("title") or ""
            ):
                tracks[dup_idx] = t_doc
                rank_by_id[t_doc["id"]] = min(idx, rank_by_id.get(existing["id"], idx))
            continue
        rank_by_id[t_doc["id"]] = idx
        tracks.append(t_doc)
        aid = a_doc["id"]
        if aid not in artists_map:
            artists_map[aid] = a_doc
        else:
            if a_doc["img"] and a_doc["img"] != FALLBACK_ART and artists_map[aid].get("img") == FALLBACK_ART:
                artists_map[aid]["img"] = a_doc["img"]
            if t_doc["id"] not in artists_map[aid]["trackIds"]:
                artists_map[aid]["trackIds"].append(t_doc["id"])

    # 2. Supplement ONLY missing tracks from GanaTube (cross-source deduplicated against JioSaavn)
    for idx, item in enumerate(gt_items):
        t_doc, a_doc = _normalize_ganatube_song(item)
        if any(_tracks_are_duplicates(existing, t_doc) for existing in tracks):
            continue
        rank_by_id[t_doc["id"]] = idx
        tracks.append(t_doc)
        aid = a_doc["id"]
        if aid not in artists_map:
            artists_map[aid] = a_doc
        elif t_doc["id"] not in artists_map[aid]["trackIds"]:
            artists_map[aid]["trackIds"].append(t_doc["id"])

    tracks.sort(
        key=lambda t: _score_search_track(t, q, rank_by_id.get(t["id"], 10)),
        reverse=True,
    )
    memoize_tracks(tracks)
    artist_list = list(artists_map.values())
    if tracks or artist_list:
        cache_ttl = _SEARCH_TTL_SECONDS if saavn_items else 45
        with _CACHE_LOCK:
            if len(_SEARCH_CACHE) > 200:
                _SEARCH_CACHE.clear()
            _SEARCH_CACHE[cache_key] = (tracks, artist_list, now + cache_ttl)
    return tracks[:clean_limit], artist_list


def fetch_artist_details(artist_id: str, artist_name: Optional[str] = None, db=None) -> Optional[dict]:
    """Fetch complete artist profile, top songs, albums, and similar artists from JioSaavn."""
    aid = (artist_id or "").strip()
    cache_key = f"{aid}::{(artist_name or '').strip().lower()}"
    now = time.time()

    with _CACHE_LOCK:
        cached = _ARTIST_CACHE.get(cache_key)
        if cached and cached[1] > now:
            return cached[0]

    stored_artist = None
    if db is not None and aid:
        stored_artist = db["artists"].find_one({"id": aid}, {"_id": 0})

    resolved_name = (artist_name or (stored_artist or {}).get("name") or "").strip()
    saavn_id = (stored_artist or {}).get("saavnId") or ""
    if aid.startswith("jsa_") and aid[4:].isdigit():
        saavn_id = aid[4:]
    elif not resolved_name and aid.startswith("jsa_"):
        resolved_name = aid[4:].replace("-", " ").title()

    if not saavn_id and resolved_name:
        matches = search_saavn_artists(resolved_name, limit=3)
        if not matches and _primary_artist_name(resolved_name) != resolved_name:
            resolved_name = _primary_artist_name(resolved_name)
            matches = search_saavn_artists(resolved_name, limit=3)
        if matches:
            exact = next((m for m in matches if m["name"].lower() == resolved_name.lower()), matches[0])
            saavn_id = exact["saavnId"]
            if not resolved_name:
                resolved_name = exact["name"]

    saavn_details = None
    sp_portrait = None
    if saavn_id or resolved_name:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_saavn = pool.submit(fetch_saavn_artist_details, saavn_id) if saavn_id else None
            f_sp_img = pool.submit(lookup_spotify_artist_portrait, resolved_name) if resolved_name else None
            saavn_details = f_saavn.result() if f_saavn else None
            sp_portrait = f_sp_img.result() if f_sp_img else None
    if saavn_details and saavn_details.get("name"):
        resolved_name = saavn_details["name"]

    if not resolved_name:
        return None

    top_tracks: List[dict] = []
    seen_titles = set()
    if saavn_details:
        for song in saavn_details.get("topSongs") or []:
            t_doc, _ = _normalize_saavn_song(song)
            t_key = re.sub(r"\W+", "", t_doc["title"].lower())
            if t_key not in seen_titles:
                seen_titles.add(t_key)
                top_tracks.append(t_doc)

    if len(top_tracks) < 6:
        live_tracks, _ = search_live_music(resolved_name, limit=15)
        target_l = resolved_name.lower()
        for t in live_tracks:
            if target_l not in (t.get("artist") or "").lower():
                continue
            t_key = re.sub(r"\W+", "", t["title"].lower())
            if t_key not in seen_titles:
                seen_titles.add(t_key)
                top_tracks.append(t)

    top_tracks = top_tracks[:15]
    memoize_tracks(top_tracks)

    stored_img = str((stored_artist or {}).get("img") or "")
    if stored_img and "saavncdn.com" not in stored_img and "scdn.co" not in stored_img:
        stored_img = ""

    img = (
        sp_portrait
        or (saavn_details or {}).get("img")
        or stored_img
        or (top_tracks[0]["art"] if top_tracks else FALLBACK_ART)
    )
    if not img or "artist-default" in img.lower():
        img = (saavn_details or {}).get("img") or (top_tracks[0]["art"] if top_tracks else FALLBACK_ART)

    fan_count = int((saavn_details or {}).get("followerCount") or 0)
    genres = list((saavn_details or {}).get("genres") or [])
    dom_type = str((saavn_details or {}).get("dominantType") or "").strip()
    if dom_type and dom_type.lower() not in {"artist", "singer"} and dom_type not in genres:
        genres.append(dom_type)
    listeners_label = (
        _format_count(fan_count, "fans")
        if fan_count > 0
        else (f"{genres[0]} Artist" if genres else "Verified Artist")
    )

    raw_saavn_bio = ((saavn_details or {}).get("bio") or "").strip()
    if len(raw_saavn_bio) < 12 or raw_saavn_bio in ("[]", "{}"):
        raw_saavn_bio = ""
    bio = raw_saavn_bio
    if len(bio) > 220:
        cut_bio = bio[:220].rsplit(".", 1)[0]
        bio = (cut_bio + ".") if len(cut_bio) > 70 else (bio[:215].rsplit(" ", 1)[0].rstrip(",;:") + "...")
    if not bio:
        top_names = [t.get("title") for t in top_tracks[:3] if t.get("title")]
        genre_label = f"{genres[0]} " if genres else ""
        if top_names:
            bio = f"{resolved_name} is a {genre_label}recording artist known for tracks including {', '.join(top_names)}."
        else:
            bio = f"{resolved_name} is a verified recording artist featured on Spotify Pro."

    albums = (saavn_details or {}).get("albums") or []
    similar_artists = []
    for sim in (saavn_details or {}).get("similarArtists") or []:
        sim_aid = f"jsa_{sim['saavnId']}"
        similar_artists.append({
            "id": sim_aid,
            "saavnId": sim["saavnId"],
            "name": sim["name"],
            "img": sim["img"] or FALLBACK_ART,
            "color": _pick_artist_color(sim["name"]),
        })

    canonical_id = f"jsa_{saavn_id}" if saavn_id else (aid or f"jsa_{_slugify(resolved_name)}")
    artist_doc = {
        "id": canonical_id,
        "saavnId": saavn_id,
        "name": resolved_name,
        "img": img,
        "color": _pick_artist_color(resolved_name),
        "listeners": listeners_label,
        "followerCount": fan_count,
        "isVerified": bool((saavn_details or {}).get("isVerified") or fan_count > 10000),
        "genres": genres[:4],
        "bio": bio,
        "trackIds": [t["id"] for t in top_tracks],
        "topTracks": top_tracks,
        "albums": albums[:8],
        "similarArtists": similar_artists[:8],
    }

    if db is not None:
        persist_artist = {
            "id": canonical_id,
            "saavnId": saavn_id,
            "name": resolved_name,
            "img": img,
            "color": artist_doc["color"],
            "listeners": listeners_label,
            "followerCount": fan_count,
            "bio": bio,
            "genres": genres[:4],
            "trackIds": artist_doc["trackIds"],
        }
        upsert_discovered_catalog_async(db, top_tracks, [persist_artist])

    with _CACHE_LOCK:
        if len(_ARTIST_CACHE) > 100:
            _ARTIST_CACHE.clear()
        _ARTIST_CACHE[cache_key] = (artist_doc, now + _ARTIST_TTL_SECONDS)

    return artist_doc


def _interleave_unique(
    batches: List[List[dict]],
    exclude_ids: Optional[set] = None,
    exclude_base_titles: Optional[set] = None,
    limit: int = 20,
    max_per_artist: int = 3,
) -> List[dict]:
    excluded = exclude_ids or set()
    excluded_titles = exclude_base_titles or set()
    seen_keys = set()
    seen_ids = set()
    artist_counts: Dict[str, int] = {}
    results: List[dict] = []

    max_len = max((len(b) for b in batches), default=0)
    for i in range(max_len):
        for batch in batches:
            if i >= len(batch):
                continue
            t = batch[i]
            tid = t.get("id")
            if not tid or tid in excluded or tid in seen_ids:
                continue
            base_t = re.sub(r"\W+", "", _base_title(t.get("title") or "").lower())
            if base_t and base_t in excluded_titles:
                continue
            key = _dedup_key(t.get("title") or "", t.get("artist") or "")
            if key in seen_keys:
                continue
            prim = re.sub(r"\W+", "", (t.get("primaryArtist") or _primary_artist_name(t.get("artist") or "")).lower())
            if prim and artist_counts.get(prim, 0) >= max_per_artist:
                continue
            seen_keys.add(key)
            seen_ids.add(tid)
            if prim:
                artist_counts[prim] = artist_counts.get(prim, 0) + 1
            results.append(t)
            if len(results) >= limit:
                return results
    return results


def fetch_vibe_recommendations(
    seed_artists: List[str],
    exclude_ids: Optional[set] = None,
    limit: int = 16,
    recent_track_id: Optional[str] = None,
    exclude_titles: Optional[set] = None,
) -> List[dict]:
    """Fetch fresh taste-matched tracks via JioSaavn song-radio + similar artists."""
    seeds = [s.strip() for s in dict.fromkeys(seed_artists) if s and s.strip()][:3]
    if not seeds:
        seeds = ["Arijit Singh", "Anirudh Ravichander", "The Weeknd"]

    excluded = set(exclude_ids or set())
    excluded_t = set(exclude_titles or set())
    rec_tid = (recent_track_id or "").strip()
    cache_key = f"{'|'.join(s.lower() for s in seeds)}::rec={rec_tid}"
    now = time.time()
    with _CACHE_LOCK:
        cached = _VIBE_CACHE.get(cache_key)
        if cached and cached[1] > now:
            return _interleave_unique(
                [cached[0]],
                exclude_ids=excluded,
                exclude_base_titles=excluded_t,
                limit=limit,
                max_per_artist=2,
            )

    expanded_queries: List[str] = list(seeds)
    try:
        with ThreadPoolExecutor(max_workers=min(2, len(seeds))) as pool:
            f_details = [pool.submit(fetch_artist_details, "", s, None) for s in seeds[:2]]
            for f in f_details:
                details = f.result()
                if details:
                    for sim in (details.get("similarArtists") or [])[:3]:
                        sname = (sim.get("name") or "").strip()
                        if sname and sname.lower() not in {q.lower() for q in expanded_queries}:
                            expanded_queries.append(sname)
    except Exception:
        pass

    expanded_queries = expanded_queries[:6]
    batches: List[List[dict]] = []
    with ThreadPoolExecutor(max_workers=len(expanded_queries) + (1 if rec_tid.startswith("js_") else 0)) as pool:
        f_song_reco = (
            pool.submit(fetch_saavn_song_recommendations, rec_tid, 12)
            if rec_tid.startswith("js_")
            else None
        )
        futures = [pool.submit(search_jiosaavn_songs, q, 8) for q in expanded_queries]

        if f_song_reco:
            try:
                sr = _saavn_songs_to_tracks(f_song_reco.result(timeout=2.5))
                if sr:
                    batches.append(sr)
            except Exception:
                pass
        for f in futures:
            try:
                batches.append(_saavn_songs_to_tracks(f.result(timeout=2.5)))
            except Exception:
                pass

    results = _interleave_unique(batches, exclude_ids=set(), limit=max(32, limit * 2), max_per_artist=2)
    if results:
        memoize_tracks(results)
        with _CACHE_LOCK:
            if len(_VIBE_CACHE) > 60:
                _VIBE_CACHE.clear()
            _VIBE_CACHE[cache_key] = (results, now + _VIBE_TTL_SECONDS)

    return _interleave_unique(
        [results],
        exclude_ids=excluded,
        exclude_base_titles=excluded_t,
        limit=limit,
        max_per_artist=2,
    )


_MOOD_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "romantic": (
        "love", "pyaar", "ishq", "dil", "mohabbat", "kadhal", "premam",
        "sneham", "pranayam", "ennavale", "heart", "kiss", "darling",
        "romantic", "valentine", "khwab", "zindagi", "humdum", "sathiya",
    ),
    "chill": (
        "lofi", "lo-fi", "acoustic", "unplugged", "slowed", "reverb", "chill",
        "breeze", "rain", "night", "sleep", "moon", "ambient", "calm", "soft",
        "coffee", "mellow", "dream",
    ),
    "melancholy": (
        "sad", "dard", "judai", "alone", "broken", "heartbreak", "tears",
        "bewafa", "cry", "farewell", "lonely", "empty", "miss", "viraham",
        "alvida", "tadap", "grief",
    ),
    "energetic": (
        "dance", "party", "kuthu", "mass", "club", "dj", "bass", "workout",
        "gym", "beast", "fire", "swag", "blast", "anthem", "remix", "fast",
        "vibe", "drop", "rock",
    ),
    "hiphop": (
        "rap", "hip hop", "hip-hop", "trap", "drill", "cypher", "freestyle",
        "flex", "street", "gang", "flow", "bars",
    ),
    "soulful": (
        "indie", "folk", "sufi", "ghazal", "coke studio", "plugged", "session",
        "ballad", "melody", "classical",
    ),
}

_MOOD_SEARCH_PHRASES: Dict[str, str] = {
    "romantic": "romantic love melody hits",
    "chill": "chill acoustic unplugged lofi",
    "melancholy": "sad heartbreak soulful songs",
    "energetic": "party dance high energy hits",
    "hiphop": "rap hip hop beats",
    "soulful": "indie soulful acoustic melody",
}


def _classify_track_vibe(track: Optional[dict]) -> dict:
    """Extract language, artists, mood tags, and release year for similarity ranking."""
    t = track or {}
    text = f"{t.get('title') or ''} {t.get('album') or ''} {t.get('genre') or ''}".lower()
    moods = set()
    for mood, words in _MOOD_KEYWORDS.items():
        if any(re.search(rf"\b{re.escape(w)}\b", text) for w in words):
            moods.add(mood)
    language = (t.get("language") or t.get("genre") or "").strip().lower()
    try:
        year = int(str(t.get("year") or "").strip()[:4] or 0)
    except (TypeError, ValueError):
        year = 0
    artists = [
        a.strip().lower()
        for a in re.split(r"[,&;]|feat\.?|ft\.?", str(t.get("artist") or ""), flags=re.IGNORECASE)
        if a and a.strip()
    ]
    primary = (t.get("primaryArtist") or (artists[0] if artists else "")).strip().lower()
    return {
        "moods": moods,
        "language": language,
        "year": year,
        "artists": set(artists),
        "primary": primary,
    }


def _score_radio_candidate(
    cand: dict,
    seed_prof: dict,
    session_moods: set,
    similar_artists_low: set,
    taste_artists_low: set,
    reco_rank: Optional[int] = None,
) -> float:
    """Score a candidate track on language, artist graph, mood continuity, era & radio rank."""
    cprof = _classify_track_vibe(cand)
    score = 0.0

    # Collaborative track-radio rank from JioSaavn
    if reco_rank is not None:
        score += max(8.0, 28.0 - reco_rank * 0.9)

    # Strong language match keeps playlists coherent
    s_lang = seed_prof["language"]
    c_lang = cprof["language"]
    if s_lang and c_lang:
        if s_lang == c_lang:
            score += 28.0
        elif "english" in (s_lang, c_lang) or "instrumental" in (s_lang, c_lang):
            score += 2.0
        else:
            score -= 22.0

    # Artist & collaborator graph affinity
    if seed_prof["primary"] and seed_prof["primary"] == cprof["primary"]:
        score += 18.0
    if seed_prof["artists"] & cprof["artists"]:
        score += 14.0
    if cprof["primary"] in similar_artists_low or (cprof["artists"] & similar_artists_low):
        score += 17.0
    if (cprof["primary"] in taste_artists_low or (cprof["artists"] & taste_artists_low)) and (
        not s_lang or not c_lang or s_lang == c_lang
    ):
        score += 9.0

    # Mood continuity with current song & recent listening session
    target_moods = seed_prof["moods"] | session_moods
    if target_moods and cprof["moods"]:
        shared = len(target_moods & cprof["moods"])
        if shared:
            score += min(22.0, shared * 12.0)
        elif ("energetic" in target_moods and "chill" in cprof["moods"]) or (
            "chill" in target_moods and "energetic" in cprof["moods"]
        ):
            score -= 9.0

    # Release era closeness
    sy = seed_prof["year"]
    cy = cprof["year"]
    if sy > 1950 and cy > 1950:
        diff = abs(sy - cy)
        if diff <= 3:
            score += 10.0
        elif diff <= 8:
            score += 6.0
        elif diff >= 18:
            score -= 6.0

    return score


def fetch_track_radio(
    seed_track: dict,
    user_seed_artists: Optional[List[str]] = None,
    exclude_ids: Optional[set] = None,
    limit: int = 22,
    session_tracks: Optional[List[dict]] = None,
) -> List[dict]:
    """Build a mood-, artist-, and era-matched Up Next queue of 15-22 tracks via JioSaavn."""
    if not seed_track or not seed_track.get("title"):
        return []

    tid = str(seed_track.get("id") or "")
    primary_artist = (
        seed_track.get("primaryArtist") or _primary_artist_name(seed_track.get("artist") or "")
    ).strip()
    artist_id = str(seed_track.get("artistId") or "").strip()
    raw_title = (seed_track.get("title") or "").strip()
    clean_title = re.sub(r"\s*[|•·—–-]\s*.*$", "", raw_title).strip() or raw_title
    clean_title = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", clean_title).strip() or clean_title
    seed_base_title = re.sub(r"\W+", "", _base_title(raw_title).lower())
    taste_artists = [
        a.strip()
        for a in (user_seed_artists or [])
        if a and a.strip() and a.strip().lower() != primary_artist.lower()
    ][:3]

    seed_prof = _classify_track_vibe(seed_track)
    session_moods = set()
    for st in (session_tracks or [])[:4]:
        session_moods.update(_classify_track_vibe(st)["moods"])

    excluded = set(exclude_ids or set())
    if tid:
        excluded.add(tid)
    excluded_titles = {seed_base_title} if seed_base_title else set()

    mood_key = "+".join(sorted(seed_prof["moods"] | session_moods))
    cache_key = (
        f"v2::{tid}::{primary_artist.lower()}::{seed_prof['language']}::{mood_key}"
        f"::{'|'.join(a.lower() for a in taste_artists[:2])}"
    )
    now = time.time()
    with _CACHE_LOCK:
        cached = _RADIO_CACHE.get(cache_key)
        if cached and cached[1] > now:
            return _interleave_unique(
                [cached[0]],
                exclude_ids=excluded,
                exclude_base_titles=excluded_titles,
                limit=limit,
                max_per_artist=2,
            )

    def _resolve_matched_saavn_recos() -> List[dict]:
        if tid.startswith("js_"):
            return _saavn_songs_to_tracks(fetch_saavn_song_recommendations(tid, 24))
        cands = search_jiosaavn_songs(f"{clean_title} {primary_artist}".strip(), limit=4)
        if not cands:
            cands = search_jiosaavn_songs(clean_title, limit=4)
        for c in cands:
            cid = str(c.get("id") or "")
            if cid.startswith("js_"):
                recs = fetch_saavn_song_recommendations(cid, 24)
                if recs:
                    return _saavn_songs_to_tracks(recs)
        return []

    reco_tracks: List[dict] = []
    artist_details: Optional[dict] = None
    mood_batches: List[List[dict]] = []
    taste_batches: List[List[dict]] = []

    active_moods = list(seed_prof["moods"] or session_moods)
    lang_label = (seed_track.get("language") or seed_track.get("genre") or "").strip()
    mood_queries: List[str] = []
    if active_moods:
        phrase = _MOOD_SEARCH_PHRASES.get(active_moods[0], "melody hits")
        mood_queries.append(f"{lang_label} {phrase}".strip())
    elif lang_label:
        era_hint = "90s 2000s classic" if (0 < seed_prof["year"] <= 2012) else "trending"
        mood_queries.append(f"{lang_label} {era_hint} songs".strip())

    co_artist = ""
    raw_artist_parts = [
        a.strip()
        for a in re.split(r"[,&;]|feat\.?|ft\.?", str(seed_track.get("artist") or ""), flags=re.IGNORECASE)
        if a and a.strip()
    ]
    if len(raw_artist_parts) > 1:
        co_artist = raw_artist_parts[1]

    with ThreadPoolExecutor(max_workers=6) as pool:
        f_reco = pool.submit(_resolve_matched_saavn_recos)
        f_art = (
            pool.submit(fetch_artist_details, artist_id, primary_artist, None)
            if (artist_id or primary_artist)
            else None
        )
        f_co = pool.submit(search_jiosaavn_songs, co_artist, 10) if co_artist else None
        f_moods = [pool.submit(search_jiosaavn_songs, mq, 14) for mq in mood_queries[:2]]
        f_taste = [pool.submit(search_jiosaavn_songs, a, 8) for a in taste_artists[:2]]

        try:
            reco_tracks = f_reco.result(timeout=2.8)
        except Exception:
            reco_tracks = []
        if f_art:
            try:
                artist_details = f_art.result(timeout=2.4)
            except Exception:
                artist_details = None
        if f_co:
            try:
                co_res = _saavn_songs_to_tracks(f_co.result(timeout=2.2))
                if co_res:
                    mood_batches.append(co_res)
            except Exception:
                pass
        for fm in f_moods:
            try:
                res = _saavn_songs_to_tracks(fm.result(timeout=2.4))
                if res:
                    mood_batches.append(res)
            except Exception:
                pass
        for ft in f_taste:
            try:
                res = _saavn_songs_to_tracks(ft.result(timeout=2.2))
                if res:
                    taste_batches.append(res)
            except Exception:
                pass

    similar_batches: List[List[dict]] = []
    sim_names = [
        (s.get("name") or "").strip()
        for s in ((artist_details or {}).get("similarArtists") or [])
        if (s.get("name") or "").strip()
    ][:4]
    similar_artists_low = {s.lower() for s in sim_names}
    taste_artists_low = {s.lower() for s in taste_artists}

    if sim_names:
        with ThreadPoolExecutor(max_workers=len(sim_names)) as pool:
            f_sims = [pool.submit(search_jiosaavn_songs, sname, 10) for sname in sim_names]
            for f in f_sims:
                try:
                    similar_batches.append(_saavn_songs_to_tracks(f.result(timeout=2.4)))
                except Exception:
                    pass

    artist_top = list((artist_details or {}).get("topTracks") or [])[:8]
    if not reco_tracks and not similar_batches and not mood_batches and primary_artist:
        fallback_tracks, _ = search_live_music(primary_artist, limit=18)
        if fallback_tracks:
            similar_batches.append(fallback_tracks)

    reco_rank_by_id: Dict[str, int] = {}
    all_candidates: List[dict] = []
    for idx, t in enumerate(reco_tracks):
        tid_c = t.get("id")
        if tid_c and tid_c not in reco_rank_by_id:
            reco_rank_by_id[tid_c] = idx
        all_candidates.append(t)
    for b in [*similar_batches, *mood_batches, artist_top, *taste_batches]:
        all_candidates.extend(b)

    scored_pairs: List[Tuple[float, dict]] = []
    seen_cand_ids = set()
    for t in all_candidates:
        cid = t.get("id")
        if not cid or cid in seen_cand_ids:
            continue
        seen_cand_ids.add(cid)
        sc = _score_radio_candidate(
            t,
            seed_prof=seed_prof,
            session_moods=session_moods,
            similar_artists_low=similar_artists_low,
            taste_artists_low=taste_artists_low,
            reco_rank=reco_rank_by_id.get(cid),
        )
        scored_pairs.append((sc, t))

    scored_pairs.sort(key=lambda pair: pair[0], reverse=True)
    ranked_tracks = [pair[1] for pair in scored_pairs]

    combined = _interleave_unique(
        [ranked_tracks],
        exclude_ids=excluded,
        exclude_base_titles=excluded_titles,
        limit=max(30, limit + 8),
        max_per_artist=2,
    )
    if combined:
        memoize_tracks(combined)
        with _CACHE_LOCK:
            if len(_RADIO_CACHE) > 80:
                _RADIO_CACHE.clear()
            _RADIO_CACHE[cache_key] = (combined, now + _RADIO_TTL_SECONDS)

    return combined[:limit]


_CURATED_HOME_SPECS = [
    ("trending-hits", "Top Tracks of 2026 India", "The most streamed hits across India & Global right now.", "Top trending songs", "#1db954", ["Trending songs 2026", "Top hits India", "Viral hits 2025 2026"]),
    ("bollywood-romance", "Bollywood Romance", "Soulful love songs & modern Hindi melodies.", "Bollywood romantic hits", "#e8115b", ["Bollywood romantic hits", "Arijit Singh love songs", "Hindi love melodies"]),
    ("tamil-vibe", "Tamil Hits", "Chartbusters, kuthu beats & fresh Tamil drops.", "Tamil trending hits", "#176d5b", ["Tamil hit songs", "Anirudh Ravichander hits", "Sai Abhyankkar Tamil songs"]),
    ("malayalam-mix", "Malayalam Indie & Vibe", "Malayalam indie, melodies & viral film hits.", "Malayalam trending hits", "#2d46b9", ["Malayalam hit songs", "Sushin Shyam hits", "Jakes Bejoy Malayalam hits"]),
    ("telugu-mix", "Telugu Mix", "Tollywood bangers & timeless melodies.", "Telugu trending hits", "#8c1932", ["Telugu hit songs", "Devi Sri Prasad Thaman hits", "Anirudh Telugu hits"]),
    ("punjabi-pulse", "Punjabi Pulse", "High-energy Punjabi chartbusters & anthems.", "Punjabi trending hits", "#8d67ab", ["Punjabi hit songs", "Diljit Dosanjh Karan Aujla", "AP Dhillon Shubh hits"]),
    ("pop-rising", "Pop Rising", "Global pop anthems & viral favorites.", "Global pop hits", "#148a08", ["The Weeknd Dua Lipa pop", "Pop hits 2025", "Dominic Fike Billie Eilish"]),
    ("hip-hop-central", "Hip-Hop Central", "Desi hip-hop, trap & global rap heaters.", "Hip-Hop Rap", "#bc5900", ["Desi hip hop Hanumankind", "Rap hits", "Divine Kr$na Seedhe Maut"]),
    ("chill-vibes", "Late Night Chill", "Mellow acoustic, indie & late-night unwind.", "Chill acoustic vibes", "#477d95", ["Chill lofi Hindi", "Prateek Kuhad Anuv Jain", "Midnight chill indie"]),
    ("decade-2020s", "2020s Mix", "Defining hits from the 2020s tailored for you.", "2020s Favorites", "#e06d94", ["2020s Bollywood hits", "2022 2024 Indian hits", "Modern Tamil Malayalam hits"]),
]


def _artist_summary_line(tracks: List[dict], fallback_desc: str = "") -> str:
    seen: List[str] = []
    seen_low = set()
    for t in tracks:
        name = _primary_artist_name(t.get("artist") or "").strip()
        low = name.lower()
        if name and low not in seen_low:
            seen_low.add(low)
            seen.append(name)
            if len(seen) >= 3:
                break
    if len(seen) >= 3:
        return f"{seen[0]}, {seen[1]} and {seen[2]}"
    if len(seen) == 2:
        return f"{seen[0]}, {seen[1]} and more"
    return fallback_desc or "Made for your listening vibe"


def build_home_mixes(
    seed_artists: Optional[List[str]] = None,
    preferred_languages: Optional[List[str]] = None,
    liked_ids: Optional[set] = None,
    db=None,
) -> List[dict]:
    """Build rich 30-48 song system playlists & personalized mixes for Home."""
    liked_set = set(liked_ids or set())
    seeds = [s.strip() for s in dict.fromkeys(seed_artists or []) if s and s.strip()][:4]
    pref_langs = [l.strip().lower() for l in (preferred_languages or []) if l and l.strip()]

    now = time.time()
    curated_key = "curated_v3_40plus"
    curated_mixes: Optional[List[dict]] = None
    with _CACHE_LOCK:
        cached = _HOME_MIX_CACHE.get(curated_key)
        if cached and cached[1] > now:
            curated_mixes = [dict(m) for m in cached[0]]

    if curated_mixes is None and db is not None:
        try:
            db_cached = db["system_cache"].find_one({"id": curated_key}, {"_id": 0})
            if db_cached and float(db_cached.get("expiresAt") or 0) > now and isinstance(db_cached.get("mixes"), list):
                curated_mixes = [dict(m) for m in db_cached["mixes"]]
                with _CACHE_LOCK:
                    _HOME_MIX_CACHE[curated_key] = (curated_mixes, float(db_cached["expiresAt"]))
        except Exception:
            curated_mixes = None

    if curated_mixes is None:
        def _build_spec(spec):
            mix_id, title, desc, subtitle, color, queries = spec
            with ThreadPoolExecutor(max_workers=min(2, max(1, len(queries)))) as sub_pool:
                batches = [
                    _saavn_songs_to_tracks(songs)
                    for songs in sub_pool.map(lambda q: search_jiosaavn_songs(q, 24), queries)
                ]
            tracks = _interleave_unique(batches, limit=42, max_per_artist=3)
            if len(tracks) < 12:
                return None
            return {
                "id": f"mix-{mix_id}",
                "type": "playlist",
                "title": title,
                "subtitle": subtitle,
                "description": _artist_summary_line(tracks, desc),
                "color": color,
                "art": tracks[0]["art"],
                "trackIds": [t["id"] for t in tracks],
                "tracks": tracks,
                "isGenreMix": True,
                "langKey": mix_id.split("-")[0],
            }

        built: List[dict] = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            for mix in pool.map(_build_spec, _CURATED_HOME_SPECS):
                if mix:
                    built.append(mix)
        curated_mixes = built
        if curated_mixes:
            exp_ts = now + max(_HOME_MIX_TTL_SECONDS, 6 * 3600)
            with _CACHE_LOCK:
                _HOME_MIX_CACHE[curated_key] = (curated_mixes, now + _HOME_MIX_TTL_SECONDS)
            if db is not None:
                try:
                    db["system_cache"].update_one(
                        {"id": curated_key},
                        {"$set": {"id": curated_key, "mixes": curated_mixes, "expiresAt": exp_ts}},
                        upsert=True,
                    )
                except Exception:
                    pass

    personal_mixes: List[dict] = []
    if seeds:
        used_ids = set()
        used_titles = set()
        # Rich pool of 80+ tracks across seed artists + similar artists + song radio
        with ThreadPoolExecutor(max_workers=min(4, max(1, len(seeds)))) as pool:
            f_vibe = pool.submit(fetch_vibe_recommendations, seeds[:3], limit=55)
            f_artist_pools = [pool.submit(search_jiosaavn_songs, s, 24) for s in seeds[:3]]
            vibe_pool = f_vibe.result()
            artist_pools = [_saavn_songs_to_tracks(f.result()) for f in f_artist_pools]

        # 1) Daily Mix 1 (36-44 songs)
        daily_tracks = _interleave_unique(
            [vibe_pool, *artist_pools],
            exclude_ids=set(),
            exclude_base_titles=set(),
            limit=42,
            max_per_artist=3,
        )
        if len(daily_tracks) >= 12:
            for t in daily_tracks[:24]:
                used_ids.add(t["id"])
                used_titles.add(re.sub(r"\W+", "", _base_title(t.get("title") or "").lower()))
            personal_mixes.append({
                "id": "mix-daily-1",
                "type": "playlist",
                "title": "Daily Mix 1",
                "subtitle": "Made for you",
                "description": _artist_summary_line(daily_tracks, f"{', '.join(seeds[:3])} and more."),
                "color": "#1ed760",
                "art": daily_tracks[0]["art"],
                "trackIds": [t["id"] for t in daily_tracks],
                "tracks": daily_tracks,
                "isGenreMix": True,
                "isMadeForYou": True,
            })

        # 2) Personalized Top Artist Mix (<Primary Seed Artist> Mix, 36-42 songs)
        top_artist = seeds[0]
        top_artist_slug = _slugify(top_artist)
        artist_mix_pool = artist_pools[0] if artist_pools else []
        art_mix_tracks = _interleave_unique(
            [artist_mix_pool, vibe_pool],
            exclude_ids=set(),
            exclude_base_titles=set(),
            limit=38,
            max_per_artist=4,
        )
        if len(art_mix_tracks) >= 12:
            personal_mixes.append({
                "id": f"mix-artist-{top_artist_slug}",
                "type": "playlist",
                "title": f"{top_artist} Mix",
                "subtitle": "Made for you",
                "description": _artist_summary_line(art_mix_tracks, f"{top_artist} & similar voices"),
                "color": "#d6b88e",
                "art": art_mix_tracks[0]["art"],
                "trackIds": [t["id"] for t in art_mix_tracks],
                "tracks": art_mix_tracks,
                "isGenreMix": True,
                "isMadeForYou": True,
                "isArtistMix": True,
            })

        # 3) Discover Weekly (34-40 songs, excluding exact liked tracks to stay fresh)
        seed_lows = {s.lower() for s in seeds}
        discover_candidates = [
            t for t in vibe_pool
            if _primary_artist_name(t.get("artist") or "").lower() not in seed_lows
        ]
        extra_disc = fetch_vibe_recommendations(seeds[::-1], exclude_ids=liked_set | used_ids, limit=40)
        discover_tracks = _interleave_unique(
            [discover_candidates, extra_disc, vibe_pool],
            exclude_ids=liked_set,
            exclude_base_titles=set(),
            limit=38,
            max_per_artist=2,
        )
        if len(discover_tracks) >= 10:
            personal_mixes.append({
                "id": "mix-discover-weekly",
                "type": "playlist",
                "title": "Discover Weekly",
                "subtitle": "Made for you",
                "description": _artist_summary_line(discover_tracks, "Fresh discoveries tuned to your taste."),
                "color": "#7b61ff",
                "art": discover_tracks[0]["art"],
                "trackIds": [t["id"] for t in discover_tracks],
                "tracks": discover_tracks,
                "isGenreMix": True,
                "isMadeForYou": True,
            })

        # 4) Daily Mix 2 (or 2nd Artist Mix if 2+ seeds, 36-42 songs)
        if len(seeds) >= 2:
            mix2_vibe = fetch_vibe_recommendations(seeds[1:] + seeds[:1], limit=42)
            mix2_tracks = _interleave_unique(
                [artist_pools[1] if len(artist_pools) > 1 else [], mix2_vibe, vibe_pool],
                exclude_ids=set(),
                exclude_base_titles=set(),
                limit=38,
                max_per_artist=3,
            )
            if len(mix2_tracks) >= 12:
                personal_mixes.append({
                    "id": "mix-daily-2",
                    "type": "playlist",
                    "title": f"{seeds[1]} Mix",
                    "subtitle": "Made for you",
                    "description": _artist_summary_line(mix2_tracks, f"{seeds[1]} and mood companions"),
                    "color": "#eb74a8",
                    "art": mix2_tracks[0]["art"],
                    "trackIds": [t["id"] for t in mix2_tracks],
                    "tracks": mix2_tracks,
                    "isGenreMix": True,
                    "isMadeForYou": True,
                    "isArtistMix": True,
                })

    def _mix_priority(m: dict) -> int:
        lang_key = (m.get("langKey") or "").lower()
        title_low = (m.get("title") or "").lower()
        for idx, lang in enumerate(pref_langs):
            if lang and (lang in lang_key or lang in title_low):
                return idx
        return 100

    ordered_curated = sorted(curated_mixes, key=_mix_priority)
    all_mixes = personal_mixes + ordered_curated

    all_tracks_to_persist: List[dict] = []
    final_mixes: List[dict] = []
    for mix in all_mixes:
        m_copy = dict(mix)
        tracks_copy = []
        for t in mix.get("tracks") or []:
            tc = dict(t)
            tc["liked"] = tc["id"] in liked_set
            tracks_copy.append(tc)
            all_tracks_to_persist.append(tc)
        m_copy["tracks"] = tracks_copy
        final_mixes.append(m_copy)

    if all_tracks_to_persist:
        memoize_tracks(all_tracks_to_persist)
        if db is not None:
            upsert_discovered_catalog_async(db, all_tracks_to_persist, [])

    return final_mixes


def _preserve_upgraded_spotify_art(db, tracks: List[dict]) -> List[dict]:
    """Ensure re-discovered JioSaavn docs do not overwrite already-upgraded Spotify art in DB/RAM."""
    if not tracks:
        return []
    out: List[dict] = []
    missing_sp_ids: List[str] = []
    for raw in tracks:
        t = dict(raw)
        tid = str(t.get("id") or "")
        if not is_spotify_art_url(t.get("art") or ""):
            memo = get_memo_track(tid)
            if memo and is_spotify_art_url(memo.get("art") or ""):
                t["art"] = memo["art"]
                if memo.get("spotifyTrackId"):
                    t["spotifyTrackId"] = memo["spotifyTrackId"]
            else:
                cached = get_cached_spotify_art(tid, t.get("title") or "", t.get("primaryArtist") or t.get("artist") or "")
                if cached:
                    t["art"] = cached[0]
                    if cached[1]:
                        t["spotifyTrackId"] = cached[1]
                elif tid:
                    missing_sp_ids.append(tid)
        out.append(t)

    if db is not None and missing_sp_ids:
        existing_sp: Dict[str, dict] = {}
        try:
            for doc in db["tracks"].find({"id": {"$in": missing_sp_ids}}, {"_id": 0, "id": 1, "art": 1, "spotifyTrackId": 1}):
                if is_spotify_art_url(doc.get("art") or ""):
                    existing_sp[doc["id"]] = doc
        except Exception:
            existing_sp = {}
        if existing_sp:
            for t in out:
                sp_doc = existing_sp.get(t["id"])
                if sp_doc:
                    t["art"] = sp_doc["art"]
                    if sp_doc.get("spotifyTrackId"):
                        t["spotifyTrackId"] = sp_doc["spotifyTrackId"]
    return out


def upsert_discovered_catalog(
    db, tracks: List[dict], artists: List[dict], playlists: Optional[List[dict]] = None
) -> None:
    """Persist discovered tracks and artists efficiently for MongoDB and local JSON."""
    valid_tracks = _preserve_upgraded_spotify_art(
        db,
        [t for t in (tracks or []) if t.get("id") and t.get("title") and t.get("artist")],
    )
    valid_artists = [a for a in (artists or []) if a.get("id") and a.get("name")]
    valid_playlists = [p for p in (playlists or []) if p.get("id") and p.get("title")]

    memoize_tracks(valid_tracks)
    is_local = type(db).__name__ == "_LocalDatabase"

    if is_local:
        db.begin_batch()
        try:
            for t in valid_tracks:
                db["tracks"].update_one({"id": t["id"]}, {"$set": t}, upsert=True)
            for a in valid_artists:
                existing = db["artists"].find_one({"id": a["id"]}, {"_id": 0})
                if not existing:
                    db["artists"].insert_one(a)
                else:
                    updates = {k: v for k, v in a.items() if k != "trackIds" and v}
                    if updates:
                        db["artists"].update_one({"id": a["id"]}, {"$set": updates})
                    new_ids = a.get("trackIds", [])
                    if new_ids:
                        db["artists"].update_one({"id": a["id"]}, {"$addToSet": {"trackIds": {"$each": new_ids}}})
            for p in valid_playlists:
                db["playlists"].update_one({"id": p["id"]}, {"$set": p}, upsert=True)
        finally:
            db.end_batch()
        return

    if valid_tracks:
        db["tracks"].bulk_write(
            [UpdateOne({"id": t["id"]}, {"$set": t}, upsert=True) for t in valid_tracks],
            ordered=False,
        )
    if valid_artists:
        artist_ops = []
        for a in valid_artists:
            base_fields = {k: v for k, v in a.items() if k != "trackIds"}
            update_doc: dict = {"$setOnInsert": base_fields}
            rich_set = {k: a[k] for k in ("img", "listeners", "followerCount", "bio", "genres", "saavnId") if a.get(k)}
            if rich_set:
                update_doc["$set"] = rich_set
            if a.get("trackIds"):
                update_doc["$addToSet"] = {"trackIds": {"$each": a["trackIds"]}}
            artist_ops.append(UpdateOne({"id": a["id"]}, update_doc, upsert=True))
        db["artists"].bulk_write(artist_ops, ordered=False)
    if valid_playlists:
        db["playlists"].bulk_write(
            [UpdateOne({"id": p["id"]}, {"$set": p}, upsert=True) for p in valid_playlists],
            ordered=False,
        )


def upsert_discovered_catalog_async(
    db, tracks: List[dict], artists: List[dict], playlists: Optional[List[dict]] = None
) -> None:
    """Memoize immediately in RAM and persist catalog to DB asynchronously."""
    memoize_tracks(tracks)
    try:
        _UPSERT_POOL.submit(upsert_discovered_catalog, db, list(tracks), list(artists), list(playlists or []))
    except RuntimeError:
        pass


def _clean_song_base_and_origin(raw_title: str, raw_album: str) -> Tuple[str, str]:
    origin = (raw_album or "").strip()
    m = re.search(r'(?:\(|-\s+)from\s+["\']?([^"\')\]]+)["\']?', raw_title or "", flags=re.IGNORECASE)
    if m and m.group(1).strip():
        origin = m.group(1).strip()
    base = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", raw_title or "")
    base = re.sub(r"\s+[-–—]\s+from\b.*$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\s*[|•·]\s*.*$", "", base).strip()
    if origin.lower() in {"single", "album", "recommended", "queue"}:
        origin = ""
    return base or raw_title, origin


_WIKI_HTTP = requests.Session()
_WIKI_HTTP.headers.update({
    "User-Agent": "SpotifyProWeb/1.0 (https://github.com/spotify-pro; contact@spotifypro.local)",
    "Accept": "application/json",
})


def _split_crisp_fact_chunks(text: str, max_chars: int = 235) -> List[str]:
    """Split encyclopedic text into 1-2 sentence bite-sized fact slides."""
    clean = re.sub(r"\s+", " ", re.sub(r"\([^)]*\)|\[[^\]]*\]", lambda m: m.group(0) if len(m.group(0)) < 28 else "", text or "")).strip()
    if not clean:
        return []
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if len(s.strip()) >= 14]
    if not sentences:
        return [clean[:max_chars].rstrip(" ,;:") + "."] if len(clean) > max_chars else [clean]
    chunks: List[str] = []
    cur = ""
    for sent in sentences:
        if len(sent) > max_chars:
            if cur:
                chunks.append(cur)
                cur = ""
            cut = sent[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:")
            if cut:
                chunks.append(cut + ".")
            continue
        candidate = f"{cur} {sent}".strip() if cur else sent
        if len(candidate) <= max_chars and (not cur or len(cur) < 130):
            cur = candidate
        else:
            if cur:
                chunks.append(cur)
            cur = sent
        if len(chunks) >= 2:
            break
    if cur and len(chunks) < 2:
        chunks.append(cur)
    return chunks


def _fetch_wikipedia_song_facts(
    base_title: str,
    origin: str,
    primary_artist: str,
    composers: Optional[List[str]] = None,
) -> List[dict]:
    """Fetch brief verified Wikipedia song or soundtrack/film facts strictly matched to track."""
    song_toks = _query_tokens(base_title)
    origin_toks = _query_tokens(origin) if origin else set()
    artist_toks = _query_tokens(primary_artist)
    for c in (composers or [])[:2]:
        artist_toks.update(_query_tokens(c))
    if not song_toks and not origin_toks:
        return []

    queries: List[Tuple[str, str]] = []
    if base_title:
        queries.append(("song", f"{base_title} {primary_artist} song".strip()))
    if origin and origin.lower() != base_title.lower():
        queries.append(("album", f"{origin} soundtrack film".strip()))

    def _search_and_summary(item_tuple: Tuple[str, str]) -> Optional[Tuple[int, str, str]]:
        kind, q = item_tuple
        try:
            r = _WIKI_HTTP.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": q,
                    "srlimit": "4",
                    "format": "json",
                },
                timeout=2.4,
            )
            if r.status_code != 200:
                return None
            hits = (r.json().get("query") or {}).get("search") or []
            for h in hits:
                ttl = str(h.get("title") or "").strip()
                if not ttl or any(bad in ttl.lower() for bad in ("discography", "filmography", "list of ")):
                    continue
                ttl_toks = _query_tokens(ttl)
                snip = re.sub(r"<[^>]+>", " ", str(h.get("snippet") or "")).lower()
                if not any(w in (ttl.lower() + " " + snip) for w in ("song", "single", "album", "soundtrack", "film", "music", "composed", "singer")):
                    continue
                if kind == "song":
                    match_title = bool(song_toks and len(song_toks & ttl_toks) >= max(1, (len(song_toks) + 1) // 2))
                else:
                    match_title = bool(origin_toks and len(origin_toks & ttl_toks) >= max(1, (len(origin_toks) + 1) // 2))
                if not match_title:
                    continue

                sr = _WIKI_HTTP.get(
                    f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(ttl.replace(' ', '_'))}",
                    timeout=2.4,
                )
                if sr.status_code != 200:
                    continue
                sd = sr.json() or {}
                extract = str(sd.get("extract") or "").strip()
                if not extract or sd.get("type") == "disambiguation":
                    continue
                ex_toks = _query_tokens(extract)
                # Confirm either artist/composer or song title matches inside extract
                if artist_toks and not (artist_toks & ex_toks) and not (song_toks & ex_toks):
                    continue
                if artist_toks and kind == "album" and not (artist_toks & ex_toks) and origin_toks and not (origin_toks & ex_toks):
                    continue
                priority = 2 if kind == "song" else 1
                return (priority, ttl, extract)
        except Exception:
            return None
        return None

    best_song: Optional[Tuple[int, str, str]] = None
    best_album: Optional[Tuple[int, str, str]] = None
    with ThreadPoolExecutor(max_workers=max(1, len(queries))) as pool:
        for res in pool.map(_search_and_summary, queries):
            if not res:
                continue
            if res[0] == 2 and not best_song:
                best_song = res
            elif res[0] == 1 and not best_album:
                best_album = res

    chosen = best_song or best_album
    if not chosen:
        return []
    chunks = _split_crisp_fact_chunks(chosen[2], max_chars=235)
    return [{"text": c, "source": f"Wikipedia · {chosen[1]}"} for c in chunks]


def _format_human_streams(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M+ streams"
    if count >= 100_000:
        return f"{count // 1_000}K+ streams"
    if count >= 10_000:
        return f"{count:,} plays"
    return ""


def fetch_track_insights(track: dict) -> dict:
    """Build concise, real factual About-the-song story slides and SongDNA metadata."""
    tid = str((track or {}).get("id") or "").strip()
    raw_title = str((track or {}).get("title") or "").strip()
    raw_artist = str((track or {}).get("artist") or "").strip()
    raw_album = str((track or {}).get("album") or "").strip()
    primary_artist = str(
        (track or {}).get("primaryArtist")
        or re.split(r"[,&]|\b(?:feat\.?|ft\.?)\b", raw_artist, flags=re.IGNORECASE)[0]
    ).strip()
    base_title, origin = _clean_song_base_and_origin(raw_title, raw_album)

    cache_key = f"v2::{tid}::{base_title.lower()}::{primary_artist.lower()}"
    now = time.time()
    with _CACHE_LOCK:
        cached = _INSIGHTS_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_saavn = pool.submit(fetch_saavn_track_credits, track)
        f_wiki = pool.submit(_fetch_wikipedia_song_facts, base_title, origin, primary_artist, None)
        saavn_meta = f_saavn.result()
        wiki_facts = f_wiki.result()

    credits_list = saavn_meta.get("credits") or []
    album_final = saavn_meta.get("album") or origin or raw_album
    if album_final.lower() in {"single", "queue", ""}:
        album_final = f"{base_title} (Single)"
    year_final = saavn_meta.get("year") or str((track or {}).get("year") or "").strip()
    release_date_final = saavn_meta.get("releaseDate") or ""
    lang_final = saavn_meta.get("language") or str((track or {}).get("language") or "").strip()
    genre_final = str((track or {}).get("genre") or "").strip() or lang_final
    label_final = saavn_meta.get("label") or ""
    starring = saavn_meta.get("starring") or []
    play_count = int(saavn_meta.get("playCount") or 0)

    composers = [c["name"] for c in credits_list if "Composer" in (c.get("roles") or [])]
    lyricists = [c["name"] for c in credits_list if "Lyricist" in (c.get("roles") or [])]
    vocalists = [c["name"] for c in credits_list if "Vocalist" in (c.get("roles") or []) or "Main Artist" in (c.get("roles") or [])]
    lead_makers = composers or ([primary_artist] if primary_artist else [])

    try:
        dur_sec = int(float((track or {}).get("duration") or 0))
    except (TypeError, ValueError):
        dur_sec = 0
    dur_str = f"{dur_sec // 60}:{dur_sec % 60:02d}" if dur_sec > 0 else ""

    stories: List[dict] = []
    seen_snippets = set()

    def _add_story(text: str, source: str) -> None:
        clean = re.sub(r"\s+", " ", (text or "").strip())
        if not clean:
            return
        norm = re.sub(r"\W+", "", clean.lower())[:48]
        if norm and norm not in seen_snippets:
            seen_snippets.add(norm)
            stories.append({"text": clean, "source": source})

    # Slide 1: Real Wikipedia song/soundtrack fact or JioSaavn editorial trivia
    if wiki_facts:
        _add_story(wiki_facts[0]["text"], wiki_facts[0]["source"])
    if saavn_meta.get("trivia"):
        for chunk in _split_crisp_fact_chunks(saavn_meta["trivia"], max_chars=230):
            _add_story(chunk, "JioSaavn Editorial")

    # Slide 2: Real musical craft, cast & release facts (brief, data-rich)
    craft_bits: List[str] = []
    when_where = " ".join(x for x in (year_final, lang_final) if x)
    if origin:
        craft_bits.append(f'"{base_title}" features in the {when_where} soundtrack "{origin}".'.replace("  ", " ").strip())
    elif album_final and album_final.lower() not in {base_title.lower(), f"{base_title.lower()} (single)"}:
        craft_bits.append(f'"{base_title}" appears on the {when_where} release "{album_final}".'.replace("  ", " ").strip())
    else:
        craft_bits.append(f'"{base_title}" is a {when_where or "featured"} track'.strip() + (f" ({dur_str})." if dur_str else "."))

    people_bits: List[str] = []
    if vocalists:
        people_bits.append(f"sung by {', '.join(vocalists[:3])}")
    if composers and set(c.lower() for c in composers[:2]) != set(v.lower() for v in vocalists[:2]):
        people_bits.append(f"composed by {', '.join(composers[:2])}")
    if lyricists:
        people_bits.append(f"lyrics by {', '.join(lyricists[:2])}")
    if people_bits:
        craft_bits.append("It is " + ", ".join(people_bits) + ".")
    if starring:
        craft_bits.append(f"Picturised on {', '.join(starring[:3])}.")
    _add_story(" ".join(craft_bits), "JioSaavn Credits")

    # Slide 3: Extra Wikipedia background slide OR streaming/release/label milestone fact
    if len(wiki_facts) > 1:
        _add_story(wiki_facts[1]["text"], wiki_facts[1]["source"])
    milestone_bits: List[str] = []
    stream_lbl = _format_human_streams(play_count)
    if stream_lbl:
        milestone_bits.append(f'"{base_title}" has earned {stream_lbl} on JioSaavn.')
    release_tag = release_date_final or year_final
    if release_tag and label_final:
        milestone_bits.append(f"Officially released on {release_tag} under {label_final}.")
    elif label_final:
        milestone_bits.append(f"Distributed by {label_final}.")
    elif dur_str:
        milestone_bits.append(f"Track runtime is {dur_str}.")
    if milestone_bits and len(stories) < 4:
        _add_story(" ".join(milestone_bits), "Catalog Facts")

    summary_bits = [x for x in (lang_final, genre_final if genre_final != lang_final else "", year_final) if x]
    tags = []
    if origin:
        tags.append("Soundtrack")
    if genre_final and genre_final not in tags:
        tags.append(genre_final)
    if lang_final and lang_final not in tags:
        tags.append(lang_final)
    if year_final:
        tags.append(f"{year_final} Release")
    if dur_str:
        tags.append(dur_str)

    dna_details = []
    if lead_makers:
        dna_details.append({"label": "Music & Direction", "value": ", ".join(lead_makers[:2])})
    if lyricists:
        dna_details.append({"label": "Lyricist", "value": ", ".join(lyricists[:2])})
    if album_final:
        dna_details.append({"label": "Album / Origin", "value": album_final})
    if label_final:
        dna_details.append({"label": "Label", "value": label_final})

    track_art = str((track or {}).get("art") or FALLBACK_ART)
    dna_contributors = []
    for i, c in enumerate(credits_list):
        c_img = c.get("img") or (track_art if i == 0 else "") or track_art
        dna_contributors.append({
            "name": c.get("name") or "",
            "roles": list(c.get("roles") or ["Artist"]),
            "img": c_img,
            "artistId": c.get("artistId") or "",
        })

    payload = {
        "stories": stories[:4],
        "songDna": {
            "title": base_title,
            "contributorCount": len(dna_contributors),
            "contributors": dna_contributors,
            "summary": " • ".join(summary_bits) or (f"By {primary_artist}" if primary_artist else "Track DNA"),
            "tags": tags[:5],
            "details": dna_details[:4],
        },
    }
    with _CACHE_LOCK:
        if len(_INSIGHTS_CACHE) > 200:
            _INSIGHTS_CACHE.clear()
        _INSIGHTS_CACHE[cache_key] = (now + _ARTIST_TTL_SECONDS, payload)
    return payload
