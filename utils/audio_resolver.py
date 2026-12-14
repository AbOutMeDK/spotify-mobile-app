"""Fast studio-master audio URL resolution via JioSaavn."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from typing import Iterable, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

from utils.ganatube_client import resolve_ganatube_audio_stream
from utils.saavn_client import fetch_saavn_song_by_id, find_best_saavn_streams

# Lightweight resolved URL cache only (audio bytes are cached directly in the browser).
_STREAM_CACHE: "OrderedDict[str, Tuple[str, str, dict, Optional[int], float]]" = OrderedDict()
_MAX_STREAM_CACHE_ENTRIES = 500

_CACHE_LOCK = threading.Lock()
_INFLIGHT_LOCKS: "OrderedDict[str, threading.RLock]" = OrderedDict()
_CACHE_TTL_SECONDS = 60 * 30
_PREWARM_POOL = ThreadPoolExecutor(max_workers=5, thread_name_prefix="audio-url-warm")
_PREWARMED_IDS: set = set()

_HTTP_SESSION = requests.Session()
_HTTP_SESSION.mount("https://", HTTPAdapter(pool_connections=24, pool_maxsize=48))
_HTTP_SESSION.mount("http://", HTTPAdapter(pool_connections=8, pool_maxsize=16))
_HTTP_SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
})


def get_http_session() -> requests.Session:
    """Return the shared connection-pooled HTTP session for audio streaming."""
    return _HTTP_SESSION


def _track_lock(track_id: str) -> threading.RLock:
    with _CACHE_LOCK:
        lock = _INFLIGHT_LOCKS.get(track_id)
        if lock is None:
            lock = threading.RLock()
            _INFLIGHT_LOCKS[track_id] = lock
        _INFLIGHT_LOCKS.move_to_end(track_id)
        while len(_INFLIGHT_LOCKS) > 512:
            _INFLIGHT_LOCKS.popitem(last=False)
        return lock


def _store_stream_cache(track_id: str, entry: Tuple[str, str, dict, Optional[int], float]) -> None:
    with _CACHE_LOCK:
        _STREAM_CACHE[track_id] = entry
        _STREAM_CACHE.move_to_end(track_id)
        while len(_STREAM_CACHE) > _MAX_STREAM_CACHE_ENTRIES:
            _STREAM_CACHE.popitem(last=False)


def _cache_saavn_pair(
    track_id: str,
    q_mode: str,
    url_320: str,
    url_160: str,
    now: float,
) -> Tuple[str, str, dict, Optional[int]]:
    chosen = url_160 if (q_mode == "balanced" and url_160) else url_320
    res = (chosen, "audio/mp4", {}, None)
    _store_stream_cache(f"{track_id}:high", (url_320, "audio/mp4", {}, None, now + _CACHE_TTL_SECONDS))
    if url_160:
        _store_stream_cache(f"{track_id}:balanced", (url_160, "audio/mp4", {}, None, now + _CACHE_TTL_SECONDS))
    return res


def _pick_saavn_variant(url_320: str, url_160: str, q_mode: str, broken: set[str]) -> Optional[str]:
    candidates = []
    if q_mode == "balanced":
        for cand in (url_160, url_320):
            if cand:
                candidates.append(cand)
    else:
        for cand in (url_320, url_160):
            if cand:
                candidates.append(cand)
    base_url = url_160 or url_320
    if base_url:
        for suf in ("_320.mp4", "_160.mp4"):
            if suf in base_url:
                candidates.append(base_url.replace(suf, "_96.mp4"))
                break
    for cand in candidates:
        if cand and cand not in broken:
            return cand
    return None


def resolve_stream_url(
    track: dict,
    timeout_sec: float = 8.0,
    quality: str = "high",
    broken_urls: Optional[Iterable[str]] = None,
) -> Optional[Tuple[str, str, dict, Optional[int]]]:
    """Resolve clean 320kbps/160kbps JioSaavn studio audio URL for a track."""
    track_id = str((track or {}).get("id") or "").strip()
    if not track_id:
        return None
    broken = {str(u).strip() for u in (broken_urls or ()) if u}
    q_mode = "balanced" if quality == "balanced" else "high"
    cache_key = f"{track_id}:{q_mode}"
    now = time.time()

    with _CACHE_LOCK:
        cached = _STREAM_CACHE.get(cache_key)
        if cached and cached[4] > now and cached[0] not in broken:
            return cached[0], cached[1], cached[2], cached[3]
        if q_mode == "balanced":
            high_cached = _STREAM_CACHE.get(f"{track_id}:high")
            if high_cached and high_cached[4] > now and "_320.mp4" in high_cached[0]:
                bal_url = high_cached[0].replace("_320.mp4", "_160.mp4")
                if bal_url not in broken:
                    return bal_url, high_cached[1], high_cached[2], None

    direct = str(track.get("directStreamUrl") or "").strip()
    fallback = str(track.get("fallbackStreamUrl") or "").strip()
    if direct and "saavncdn" in direct:
        u160 = fallback or (direct.replace("_320.mp4", "_160.mp4") if "_320.mp4" in direct else direct)
        chosen = _pick_saavn_variant(direct, u160, q_mode, broken)
        if chosen:
            res = (chosen, "audio/mp4", {}, None)
            _store_stream_cache(cache_key, (*res, now + _CACHE_TTL_SECONDS))
            return res

    with _track_lock(track_id):
        now = time.time()
        with _CACHE_LOCK:
            cached = _STREAM_CACHE.get(cache_key)
            if cached and cached[4] > now and cached[0] not in broken:
                return cached[0], cached[1], cached[2], cached[3]

        # For GanaTube (`gt_`) tracks, check strict JioSaavn studio match first,
        # then fall back to direct InnerTube HTTP resolution.
        if track_id.startswith("gt_") or track.get("source") == "ganatube":
            saavn_pair = find_best_saavn_streams(track, ignore_urls=broken)
            if saavn_pair:
                return _cache_saavn_pair(track_id, q_mode, saavn_pair[0], saavn_pair[1], now)
            gt_res = resolve_ganatube_audio_stream(track, quality=q_mode, ignore_urls=broken)
            if gt_res:
                _store_stream_cache(cache_key, (*gt_res, now + _CACHE_TTL_SECONDS))
                return gt_res
            return None

        # Direct song.getDetails lookup for JioSaavn track IDs (exact track ID only, never fuzzy-switch song)
        if track_id.startswith("js_"):
            fresh = fetch_saavn_song_by_id(track_id)
            if fresh and fresh.get("directStreamUrl"):
                u320 = str(fresh["directStreamUrl"]).strip()
                u160 = str(fresh.get("fallbackStreamUrl") or "").strip() or (
                    u320.replace("_320.mp4", "_160.mp4") if "_320.mp4" in u320 else u320
                )
                chosen = _pick_saavn_variant(u320, u160, q_mode, broken)
                if chosen:
                    if not broken:
                        return _cache_saavn_pair(track_id, q_mode, u320, u160, now)
                    res = (chosen, "audio/mp4", {}, None)
                    _store_stream_cache(cache_key, (*res, now + _CACHE_TTL_SECONDS))
                    return res
            return None

        saavn_pair = find_best_saavn_streams(track, ignore_urls=broken)
        if saavn_pair:
            return _cache_saavn_pair(track_id, q_mode, saavn_pair[0], saavn_pair[1], now)

        return None


def invalidate_stream_cache(track_id: str) -> None:
    with _CACHE_LOCK:
        _STREAM_CACHE.pop(track_id, None)
        _STREAM_CACHE.pop(f"{track_id}:high", None)
        _STREAM_CACHE.pop(f"{track_id}:balanced", None)


def _warm_single_track(track: dict) -> None:
    resolve_stream_url(track, quality="balanced")


def prewarm_tracks(tracks: Iterable[dict], max_count: int = 2, fetch_bytes: bool = False) -> None:
    """Asynchronously pre-resolve top audio stream URLs without saturating slow connections."""
    if getattr(_PREWARM_POOL, "_work_queue", None) and _PREWARM_POOL._work_queue.qsize() >= 3:
        return
    track_list = [dict(t) for t in tracks if t and t.get("id")]
    prioritized = []
    seen = set()
    with _CACHE_LOCK:
        for t in track_list[:max_count]:
            tid = t["id"]
            if tid in seen or tid in _PREWARMED_IDS:
                continue
            seen.add(tid)
            prioritized.append(t)
        if len(_PREWARMED_IDS) > 500:
            _PREWARMED_IDS.clear()
        for t in prioritized:
            _PREWARMED_IDS.add(t["id"])

    for t in prioritized:
        try:
            _PREWARM_POOL.submit(_warm_single_track, t)
        except RuntimeError:
            break
