"""Playback state sync, listening history tracking, and pooled Range-enabled audio streaming."""

from __future__ import annotations

from collections import OrderedDict
import logging
import re
import threading
import time
from flask import Blueprint, Response, jsonify, redirect, request, stream_with_context

from core.auth_routes import current_user_id
from core.db import get_db
from utils.audio_resolver import (
    get_http_session,
    invalidate_stream_cache,
    prewarm_tracks,
    resolve_stream_url,
)
from utils.canvas_resolver import (
    get_canvas_lookup_candidates,
    rank_spotify_tracks_for_artist,
    register_resolved_canvas,
    resolve_spotify_canvas_url,
)
from utils.lyrics_client import fetch_track_lyrics, translate_lyric_lines
from utils.music_catalog import (
    get_memo_track,
    memoize_tracks,
    resolve_ganatube_track_by_id,
    resolve_saavn_track_by_id,
    upsert_discovered_catalog,
)
from utils.spotify_art import (
    extract_spotify_track_id,
    rank_strict_spotify_tracks_for_artist,
    register_resolved_spotify_art,
    resolve_batch_spotify_art,
    resolve_spotify_album_art,
    upgrade_spotify_art_url,
)

_LOGGER = logging.getLogger(__name__)

player_bp = Blueprint("player", __name__, url_prefix="/api")


@player_bp.get("/playback")
def get_playback():
    db = get_db()
    uid = current_user_id()
    state = db["playback"].find_one({"userId": uid}, {"_id": 0})
    return jsonify({"playback": state}), 200


@player_bp.put("/playback")
def save_playback():
    payload = request.get_json(silent=True) or {}
    db = get_db()
    uid = current_user_id()
    doc = {
        "userId": uid,
        "trackId": str(payload.get("trackId") or ""),
        "currentTime": float(payload.get("currentTime") or 0),
        "volume": int(payload.get("volume") if payload.get("volume") is not None else 80),
        "queue": list(payload.get("queue") or []),
        "originalQueue": list(payload.get("originalQueue") or []),
        "activePlaylistId": str(payload.get("activePlaylistId") or ""),
        "shuffle": bool(payload.get("shuffle", False)),
        "repeat": str(payload.get("repeat") or "off"),
    }
    db["playback"].update_one({"userId": uid}, {"$set": doc}, upsert=True)
    return jsonify({"ok": True}), 200


@player_bp.post("/history/play")
def record_play_history():
    """Record live track playback per user so Home and Artist affinities stay usage-driven."""
    payload = request.get_json(silent=True) or {}
    track_id = str(payload.get("trackId") or "").strip()
    if not track_id:
        return jsonify({"error": "trackId is required"}), 400

    db = get_db()
    uid = current_user_id()
    track = get_memo_track(track_id) or db["tracks"].find_one({"id": track_id}, {"_id": 0})

    # If client passed full track metadata from live session, persist it cleanly
    if not track and payload.get("title") and payload.get("artist"):
        track = {
            "id": track_id,
            "title": str(payload["title"]).strip(),
            "artist": str(payload["artist"]).strip(),
            "artistId": str(payload.get("artistId") or "").strip(),
            "primaryArtist": str(payload.get("primaryArtist") or "").strip(),
            "album": str(payload.get("album") or "Single").strip(),
            "duration": int(float(payload.get("duration") or 190)),
            "art": str(payload.get("art") or "").strip(),
            "tint": str(payload.get("tint") or "#252525").strip(),
        }
        upsert_discovered_catalog(db, [track], [])

    now_ts = time.time()
    db["history"].update_one(
        {"userId": uid, "trackId": track_id},
        {
            "$set": {
                "userId": uid,
                "trackId": track_id,
                "artistId": (track or {}).get("artistId") or str(payload.get("artistId") or ""),
                "artist": (track or {}).get("primaryArtist") or (track or {}).get("artist") or str(payload.get("artist") or ""),
                "title": (track or {}).get("title") or str(payload.get("title") or ""),
                "lastPlayedAt": now_ts,
            },
            "$inc": {"playCount": 1},
        },
        upsert=True,
    )
    return jsonify({"ok": True}), 200


@player_bp.get("/history")
def get_play_history():
    db = get_db()
    uid = current_user_id()
    rows = list(db["history"].find({"userId": uid}, {"_id": 0}).sort("lastPlayedAt", -1).limit(30))
    return jsonify({"history": rows}), 200


def _find_track_for_stream(track_id: str) -> dict | None:
    track = get_memo_track(track_id)
    if not track:
        db = get_db()
        track = db["tracks"].find_one({"id": track_id}, {"_id": 0})
    if not track and track_id.startswith("js_"):
        track = resolve_saavn_track_by_id(track_id, db=get_db())
    elif not track and track_id.startswith("gt_"):
        track = resolve_ganatube_track_by_id(track_id, db=get_db())
    return track


@player_bp.get("/stream/<track_id>/warmup")
def warmup_stream(track_id: str):
    """Pre-resolve the upstream JioSaavn stream URL so playback starts with zero delay."""
    track = _find_track_for_stream(track_id)
    if not track:
        return jsonify({"ok": False}), 404
    quality = "balanced" if request.args.get("quality") == "balanced" else "high"
    resolved = resolve_stream_url(track, quality=quality)
    return jsonify({
        "ok": bool(resolved),
        "trackId": track_id,
    }), 200


@player_bp.post("/prefetch")
def prefetch_streams():
    """Pre-resolve upcoming queue stream URLs in the background."""
    payload = request.get_json(silent=True) or {}
    ids = [str(tid).strip() for tid in (payload.get("trackIds") or []) if tid][:6]
    if not ids:
        return jsonify({"ok": True, "queued": 0}), 200
    tracks = []
    missing_ids = []
    for tid in ids:
        memo = get_memo_track(tid)
        if memo:
            tracks.append(memo)
        else:
            missing_ids.append(tid)
    if missing_ids:
        db = get_db()
        found = list(db["tracks"].find({"id": {"$in": missing_ids}}, {"_id": 0}))
        found_ids = {t.get("id") for t in found}
        tracks.extend(found)
        for tid in missing_ids:
            if tid not in found_ids and (tid.startswith("js_") or tid.startswith("gt_")):
                tracks.append({"id": tid})
    prewarm_tracks(tracks, max_count=len(tracks))
    return jsonify({"ok": True, "queued": len(tracks)}), 200


_GV_CHUNK_BYTES = 1024 * 1024  # googlevideo IOS URLs reject Range > ~1MB or unbounded with 403
_BYTE_RANGE_RE = re.compile(r"bytes=(\d+)-(\d*)", re.IGNORECASE)
_CONTENT_RANGE_TOTAL_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.IGNORECASE)


def _iter_upstream_chunks(upstream_resp):
    try:
        first = True
        for chunk in upstream_resp.iter_content(chunk_size=16 * 1024):
            if chunk:
                yield chunk
                if first:
                    first = False
                    break
        if not first:
            for chunk in upstream_resp.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
    finally:
        upstream_resp.close()


def _parse_content_range_total(upstream) -> int | None:
    cr = str(upstream.headers.get("Content-Range") or "")
    m = _CONTENT_RANGE_TOTAL_RE.search(cr)
    if m:
        return int(m.group(1))
    cl = upstream.headers.get("Content-Length")
    if upstream.status_code == 200 and cl and str(cl).isdigit():
        return int(cl)
    return None


def _stream_googlevideo_chunked(
    upstream_url: str,
    upstream_headers: dict,
    req_range: str | None,
    known_total: int | None,
):
    """Stream googlevideo URLs in <=1MB Range chunks so browsers & offline saves work without 403."""
    headers = {k: v for k, v in upstream_headers.items() if k.lower() in ("user-agent", "referer", "origin")}
    http_session = get_http_session()

    start = 0
    req_end: int | None = None
    has_client_range = False
    if req_range:
        m = _BYTE_RANGE_RE.search(req_range)
        if m:
            has_client_range = True
            start = int(m.group(1))
            req_end = int(m.group(2)) if m.group(2) else None

    first_chunk_end = start + _GV_CHUNK_BYTES - 1
    if req_end is not None:
        first_chunk_end = min(first_chunk_end, req_end)
    if known_total and known_total > 0:
        if start >= known_total:
            return Response(status=416, headers={"Content-Range": f"bytes */{known_total}"})
        first_chunk_end = min(first_chunk_end, known_total - 1)

    first_headers = {**headers, "Range": f"bytes={start}-{first_chunk_end}"}
    first_resp = http_session.get(upstream_url, headers=first_headers, stream=True, timeout=(5, 25))
    if first_resp.status_code not in (200, 206):
        return first_resp

    total = _parse_content_range_total(first_resp) or known_total
    if has_client_range and req_end is None:
        # Serve a single valid <=1MB 206 window; browsers issue subsequent Range requests as needed.
        target_end = first_chunk_end
        if total and total > 0:
            target_end = min(target_end, total - 1)
    elif total and total > 0:
        target_end = min(req_end, total - 1) if req_end is not None else (total - 1)
    else:
        target_end = first_chunk_end

    def _generate():
        cur_resp = first_resp
        cur_end = min(first_chunk_end, target_end)
        try:
            while True:
                try:
                    for chunk in cur_resp.iter_content(chunk_size=64 * 1024):
                        if chunk:
                            yield chunk
                finally:
                    cur_resp.close()

                next_start = cur_end + 1
                if next_start > target_end:
                    break
                next_end = min(target_end, next_start + _GV_CHUNK_BYTES - 1)
                cur_resp = http_session.get(
                    upstream_url,
                    headers={**headers, "Range": f"bytes={next_start}-{next_end}"},
                    stream=True,
                    timeout=(5, 25),
                )
                if cur_resp.status_code not in (200, 206):
                    cur_resp.close()
                    break
                cur_end = next_end
        finally:
            try:
                cur_resp.close()
            except Exception:
                pass

    content_type = first_resp.headers.get("Content-Type", "audio/mp4")
    total_len_for_resp = max(0, target_end - start + 1)
    multi_chunk = target_end > first_chunk_end
    resp_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=1800",
    }
    if has_client_range:
        status_code = 206
        if not multi_chunk:
            resp_headers["Content-Length"] = str(total_len_for_resp)
            if total and total > 0:
                resp_headers["Content-Range"] = f"bytes {start}-{target_end}/{total}"
            elif "Content-Range" in first_resp.headers:
                resp_headers["Content-Range"] = first_resp.headers["Content-Range"]
    else:
        status_code = 200
        if not multi_chunk and total_len_for_resp > 0:
            resp_headers["Content-Length"] = str(total_len_for_resp)

    return Response(
        stream_with_context(_generate()),
        status=status_code,
        content_type=content_type,
        headers=resp_headers,
    )


_DIRECT_VERIFIED_URLS: "OrderedDict[str, float]" = OrderedDict()
_DIRECT_VERIFIED_LOCK = threading.Lock()


def _is_verified_direct_cdn(url: str, http_session) -> bool:
    if not url or "saavncdn" not in url:
        return False
    now = time.time()
    with _DIRECT_VERIFIED_LOCK:
        exp = _DIRECT_VERIFIED_URLS.get(url)
        if exp and exp > now:
            _DIRECT_VERIFIED_URLS.move_to_end(url)
            return True
    try:
        probe = http_session.get(url, headers={"Range": "bytes=0-1"}, stream=True, timeout=(2.5, 3.5))
        ok = probe.status_code in (200, 206)
        probe.close()
        if ok:
            with _DIRECT_VERIFIED_LOCK:
                _DIRECT_VERIFIED_URLS[url] = now + 1800
                _DIRECT_VERIFIED_URLS.move_to_end(url)
                while len(_DIRECT_VERIFIED_URLS) > 500:
                    _DIRECT_VERIFIED_URLS.popitem(last=False)
        return ok
    except Exception:
        return False


def _saavn_candidate_urls(upstream_url: str, fallback_url: str = "") -> list[str]:
    candidates = [upstream_url]
    if fallback_url and fallback_url not in candidates:
        candidates.append(fallback_url)
    if "_320.mp4" in upstream_url:
        u160 = upstream_url.replace("_320.mp4", "_160.mp4")
        u96 = upstream_url.replace("_320.mp4", "_96.mp4")
        for u in (u160, u96):
            if u not in candidates:
                candidates.append(u)
    elif "_160.mp4" in upstream_url:
        u96 = upstream_url.replace("_160.mp4", "_96.mp4")
        if u96 not in candidates:
            candidates.append(u96)
    return candidates


def _open_upstream_stream(
    upstream_url: str,
    upstream_headers: dict,
    req_range: str | None,
    fallback_url: str = "",
):
    headers = {k: v for k, v in upstream_headers.items() if k.lower() in ("user-agent", "referer", "origin")}
    if req_range:
        headers["Range"] = req_range

    http_session = get_http_session()
    candidates = _saavn_candidate_urls(upstream_url, fallback_url)
    upstream = None
    for idx, cand_url in enumerate(candidates):
        if idx > 0 and "saavncdn" not in upstream_url and cand_url != fallback_url:
            break
        upstream = http_session.get(cand_url, headers=headers, stream=True, timeout=(4, 20))
        if upstream.status_code in (200, 206):
            return upstream
        upstream.close()
    return upstream


def _build_stream_response(upstream, mime: str):
    resp_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=1800",
    }
    content_type = mime if mime.startswith("audio/") else upstream.headers.get("Content-Type", mime)
    for h in ("Content-Length", "Content-Range"):
        if h in upstream.headers:
            resp_headers[h] = upstream.headers[h]
    return Response(
        stream_with_context(_iter_upstream_chunks(upstream)),
        status=upstream.status_code,
        content_type=content_type,
        headers=resp_headers,
    )


@player_bp.get("/stream/<track_id>")
def stream_track(track_id: str):
    track = _find_track_for_stream(track_id)
    if not track:
        return jsonify({"error": "Track not found"}), 404
    track = dict(track)
    for field in ("title", "artist", "primaryArtist"):
        arg_val = (request.args.get(field) or "").strip()
        if arg_val and (not track.get(field) or str(track.get(field)).lower() in ("unknown artist", "artist")):
            track[field] = arg_val
    dur_arg = request.args.get("duration")
    if dur_arg and (track.get("durationEstimated") or int(track.get("duration") or 0) in (0, 190)):
        try:
            d_int = int(float(dur_arg))
            if d_int > 30:
                track["duration"] = d_int
                track["durationEstimated"] = False
        except (TypeError, ValueError):
            pass

    quality = "balanced" if request.args.get("quality") == "balanced" else "high"
    want_direct = request.args.get("direct") == "1"
    req_range = request.headers.get("Range")
    fallback_url = (track.get("fallbackStreamUrl") or "").strip()

    broken_urls: set[str] = set()
    for attempt in range(2):
        resolved = resolve_stream_url(
            track, quality=quality, broken_urls=broken_urls or None
        )
        if not resolved:
            _LOGGER.warning("No audio stream resolved for track %s", track_id)
            break
        upstream_url, mime, upstream_headers, content_length = resolved
        try:
            if want_direct and "saavncdn" in upstream_url and not upstream_headers:
                http_session = get_http_session()
                for cand_url in _saavn_candidate_urls(upstream_url, fallback_url):
                    if cand_url not in broken_urls and _is_verified_direct_cdn(cand_url, http_session):
                        resp = redirect(cand_url, code=302)
                        resp.headers["Cache-Control"] = "private, max-age=900"
                        return resp
            if "googlevideo.com" in upstream_url:
                result = _stream_googlevideo_chunked(
                    upstream_url, upstream_headers, req_range, content_length
                )
                if isinstance(result, Response):
                    return result
                upstream = result
            else:
                upstream = _open_upstream_stream(
                    upstream_url, upstream_headers, req_range, fallback_url=fallback_url
                )
            if upstream and upstream.status_code in (200, 206):
                return _build_stream_response(upstream, mime)
            if upstream:
                upstream.close()
                _LOGGER.warning("Audio upstream returned HTTP %s for track %s", upstream.status_code, track_id)
            broken_urls.add(upstream_url)
            invalidate_stream_cache(track_id)
        except Exception as exc:
            _LOGGER.warning("Audio proxy failed for track %s (%s)", track_id, type(exc).__name__)
            broken_urls.add(upstream_url)
            invalidate_stream_cache(track_id)
        if attempt == 0 and quality == "high":
            quality = "balanced"

    return jsonify({"error": "Audio stream temporarily unavailable"}), 502


def _resolve_track_metadata(track_id: str) -> dict:
    track = get_memo_track(track_id)
    if not track:
        db = get_db()
        track = db["tracks"].find_one({"id": track_id}, {"_id": 0})
    merged = dict(track or {})
    merged.setdefault("id", track_id)
    for field, arg_name in (("title", "title"), ("artist", "artist"), ("primaryArtist", "primaryArtist"), ("album", "album")):
        val = (request.args.get(arg_name) or "").strip()
        if val and not merged.get(field):
            merged[field] = val
    dur_raw = request.args.get("duration")
    if dur_raw and not merged.get("duration"):
        try:
            merged["duration"] = int(float(dur_raw))
        except (TypeError, ValueError):
            pass
    if request.args.get("durationEstimated") in ("1", "true"):
        merged["durationEstimated"] = True
    sp_arg = extract_spotify_track_id(request.args.get("spotifyTrackId") or "")
    if sp_arg and not merged.get("spotifyTrackId"):
        merged["spotifyTrackId"] = sp_arg
    return merged


@player_bp.get("/art/match-artist")
def match_art_artist_tracks():
    """Return strictly matched Spotify track IDs for an artist ID matching `title`."""
    sp_aid = (request.args.get("spArtistId") or "").strip()
    title = (request.args.get("title") or "").strip()
    artists_raw = (request.args.get("artists") or "").strip()
    target_artists = [a.strip() for a in artists_raw.split("|") if a.strip()] if artists_raw else None
    try:
        target_dur = int(float(request.args.get("duration") or 0))
    except (TypeError, ValueError):
        target_dur = 0
    track_ids = (
        rank_strict_spotify_tracks_for_artist(
            sp_aid, title, target_artists=target_artists, target_duration=target_dur
        )
        if sp_aid and title
        else []
    )
    return jsonify({"ok": bool(track_ids), "trackIds": track_ids}), 200


@player_bp.post("/art/batch")
def batch_spotify_art():
    """Concurrently resolve 640x640 Spotify album art for visible tracks."""
    payload = request.get_json(silent=True) or {}
    raw_ids = [str(tid).strip() for tid in (payload.get("trackIds") or []) if tid][:24]
    if not raw_ids:
        return jsonify({"ok": True, "arts": {}}), 200

    db = get_db()
    tracks = []
    missing = []
    for tid in raw_ids:
        t = get_memo_track(tid)
        if t:
            tracks.append(t)
        else:
            missing.append(tid)
    if missing:
        tracks.extend(list(db["tracks"].find({"id": {"$in": missing}}, {"_id": 0})))

    arts = resolve_batch_spotify_art(tracks, db=db, max_count=24)
    for tid, info in arts.items():
        memo = get_memo_track(tid)
        if memo and info.get("artUrl"):
            memo["art"] = info["artUrl"]
            if info.get("spotifyTrackId"):
                memo["spotifyTrackId"] = info["spotifyTrackId"]
            memoize_tracks([memo])

    return jsonify({"ok": True, "arts": arts}), 200


@player_bp.get("/art/<track_id>")
def get_track_spotify_art(track_id: str):
    """Resolve 640x640 Spotify cover art (`i.scdn.co`) for a track if available."""
    track = _resolve_track_metadata(track_id)
    existing = upgrade_spotify_art_url(track.get("art") or "")
    if existing:
        return jsonify({
            "ok": True,
            "trackId": track_id,
            "artUrl": existing,
            "spotifyTrackId": str(track.get("spotifyTrackId") or ""),
        }), 200

    title, artists = get_canvas_lookup_candidates(track)
    art_url = ""
    sp_tid = ""
    if title and artists:
        try:
            res = resolve_spotify_album_art(track, db=get_db())
            if res:
                art_url, sp_tid = res
                memo = get_memo_track(track_id)
                if memo:
                    memo["art"] = art_url
                    if sp_tid:
                        memo["spotifyTrackId"] = sp_tid
                    memoize_tracks([memo])
        except Exception as exc:
            _LOGGER.warning("Spotify art lookup failed for track %s (%s)", track_id, type(exc).__name__)

    return jsonify({
        "ok": bool(art_url),
        "trackId": track_id,
        "artUrl": art_url,
        "spotifyTrackId": sp_tid,
        "title": title,
        "artists": artists if not art_url else [],
    }), 200


@player_bp.post("/art/<track_id>")
def save_track_spotify_art(track_id: str):
    """Validate and cache a 640x640 Spotify cover URL resolved by the client browser."""
    payload = request.get_json(silent=True) or {}
    art_url = str(payload.get("artUrl") or "").strip()
    sp_tid = str(payload.get("spotifyTrackId") or "").strip()
    track = _resolve_track_metadata(track_id)
    for field in ("title", "artist", "primaryArtist"):
        val = str(payload.get(field) or "").strip()
        if val and not track.get(field):
            track[field] = val
    stored = register_resolved_spotify_art(track, art_url, spotify_tid=sp_tid, db=get_db())
    if stored:
        memo = get_memo_track(track_id)
        if memo:
            memo["art"] = stored
            if sp_tid:
                memo["spotifyTrackId"] = sp_tid
            memoize_tracks([memo])
    return jsonify({"ok": bool(stored), "artUrl": stored or ""}), 200 if stored else 400


@player_bp.get("/canvas/match-artist")
def match_canvas_artist_tracks():
    """Rank Spotify track IDs for an artist ID matching `title` (used when CanvasDownloader blocks server IPs)."""
    sp_aid = (request.args.get("spArtistId") or "").strip()
    title = (request.args.get("title") or "").strip()
    artists_raw = (request.args.get("artists") or "").strip()
    target_artists = [a.strip() for a in artists_raw.split("|") if a.strip()] if artists_raw else None
    try:
        target_dur = int(float(request.args.get("duration") or 0))
    except (TypeError, ValueError):
        target_dur = 0
    track_ids = (
        rank_spotify_tracks_for_artist(
            sp_aid, title, target_artists=target_artists, target_duration=target_dur
        )
        if sp_aid and title
        else []
    )
    return jsonify({"ok": bool(track_ids), "trackIds": track_ids}), 200


@player_bp.get("/canvas/<track_id>")
def get_track_canvas(track_id: str):
    """Resolve an authentic Spotify Canvas loop MP4 for the given track if available."""
    track = _resolve_track_metadata(track_id)
    canvas_url = ""
    title, artists = get_canvas_lookup_candidates(track)
    sp_tid = extract_spotify_track_id(track.get("spotifyTrackId") or "")
    if title and artists:
        try:
            canvas_url = resolve_spotify_canvas_url(track) or ""
        except Exception as exc:
            _LOGGER.warning("Canvas lookup failed for track %s (%s)", track_id, type(exc).__name__)
    return jsonify({
        "ok": bool(canvas_url),
        "trackId": track_id,
        "canvasUrl": canvas_url,
        "spotifyTrackId": sp_tid,
        "title": title,
        "artists": artists if not canvas_url else [],
    }), 200


@player_bp.post("/canvas/<track_id>")
def save_track_canvas(track_id: str):
    """Cache a validated Canvas MP4 URL resolved by the client browser."""
    payload = request.get_json(silent=True) or {}
    canvas_url = str(payload.get("canvasUrl") or "").strip()
    sp_tid = extract_spotify_track_id(payload.get("spotifyTrackId") or "")
    track = _resolve_track_metadata(track_id)
    for field in ("title", "artist", "primaryArtist"):
        val = str(payload.get(field) or "").strip()
        if val and not track.get(field):
            track[field] = val
    stored = register_resolved_canvas(track, canvas_url)
    if stored and sp_tid:
        memo = get_memo_track(track_id)
        if memo and not memo.get("spotifyTrackId"):
            memo["spotifyTrackId"] = sp_tid
            memoize_tracks([memo])
    return jsonify({"ok": stored}), 200 if stored else 400


@player_bp.get("/lyrics/<track_id>")
def get_track_lyrics(track_id: str):
    """Fetch synced or plain matched lyrics for a track."""
    track = _resolve_track_metadata(track_id)
    title = str(track.get("title") or "").strip()
    artist = str(track.get("primaryArtist") or track.get("artist") or "").strip()
    album = str(track.get("album") or "").strip()
    dur_val = track.get("duration")
    try:
        duration = int(float(dur_val)) if dur_val is not None else None
    except (TypeError, ValueError):
        duration = None

    data = fetch_track_lyrics(track_id, title, artist, album=album, duration=duration)
    return jsonify(data), 200


@player_bp.post("/lyrics/translate")
def translate_track_lyrics():
    """Translate lyric lines line-for-line into the requested target language."""
    payload = request.get_json(silent=True) or {}
    track_id = str(payload.get("trackId") or "").strip()
    target = str(payload.get("target") or "en").strip() or "en"
    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list):
        return jsonify({"ok": False, "error": "lines must be a list"}), 400
    lines = [str(line or "") for line in raw_lines]
    translated = translate_lyric_lines(lines, target_lang=target, cache_id=track_id)
    return jsonify({
        "ok": True,
        "trackId": track_id,
        "target": target,
        "translatedLines": translated,
    }), 200
