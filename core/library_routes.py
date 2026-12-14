"""Usage-driven Bootstrap, Live Search, Real Artist Details, Liked Songs, Follow, and Playlist CRUD routes."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import re
from typing import List, Optional
import uuid
from flask import Blueprint, jsonify, request

from core.auth_routes import current_user_id
from core.db import get_db
from utils.audio_resolver import prewarm_tracks
from utils.saavn_client import fetch_saavn_track_credits
from utils.ganatube_client import is_unwanted_search_result
from utils.music_catalog import (
    FALLBACK_ART,
    _score_search_track,
    _tracks_are_duplicates,
    build_home_mixes,
    fetch_artist_details,
    fetch_track_insights,
    fetch_track_radio,
    fetch_vibe_recommendations,
    get_memo_track,
    memoize_tracks,
    resolve_ganatube_track_by_id,
    resolve_saavn_track_by_id,
    search_live_music,
    upsert_discovered_catalog_async,
)
from utils.spotify_art import enrich_tracks_spotify_art_async, get_cached_spotify_art, is_spotify_art_url

library_bp = Blueprint("library", __name__, url_prefix="/api")
_SEARCH_ROUTE_POOL = ThreadPoolExecutor(max_workers=10, thread_name_prefix="route-search")


def _sanitize_track(t: dict) -> Optional[dict]:
    if not t or not t.get("id") or not t.get("title") or not t.get("artist"):
        return None
    cleaned = dict(t)
    for legacy_key in ("hasVideo", "ytVideoId", "ytUrl", "ytVerified", "officialScore", "previewUrl", "streamQuery"):
        cleaned.pop(legacy_key, None)
    art_str = str(cleaned.get("art") or "").strip()
    if not is_spotify_art_url(art_str):
        cached_sp = get_cached_spotify_art(
            str(cleaned.get("id") or ""),
            str(cleaned.get("title") or ""),
            str(cleaned.get("primaryArtist") or cleaned.get("artist") or ""),
        )
        if cached_sp:
            cleaned["art"] = cached_sp[0]
            if cached_sp[1]:
                cleaned["spotifyTrackId"] = cached_sp[1]
            art_str = cached_sp[0]
    if not art_str or art_str.lower() in ("undefined", "null", "") or "ytimg.com" in art_str:
        cleaned["art"] = FALLBACK_ART
    try:
        cleaned["duration"] = max(1, int(float(cleaned.get("duration") or 180)))
    except (TypeError, ValueError):
        cleaned["duration"] = 180
    return cleaned


def _get_or_init_profile(db, uid: str) -> dict:
    if uid != "guest":
        user_doc = db["users"].find_one({"id": uid}, {"_id": 0})
        if user_doc:
            return user_doc

    guest_doc = db["users"].find_one({"id": "guest"}, {"_id": 0})
    if not guest_doc:
        guest_doc = {
            "id": "guest",
            "name": "Listener",
            "email": "",
            "likedTrackIds": [],
            "followedArtistIds": [],
        }
        db["users"].insert_one(guest_doc)
    return guest_doc


def _collect_seed_artists(
    history_rows: List[dict],
    tracks_by_id: dict,
    liked_ids: List[str],
    followed_artists: List[dict],
) -> List[str]:
    scores: Counter = Counter()
    for row in history_rows:
        artist_name = (row.get("artist") or "").strip()
        if not artist_name:
            t = tracks_by_id.get(row.get("trackId"))
            artist_name = (t or {}).get("primaryArtist") or (t or {}).get("artist") or ""
        primary = re.split(r"[,&]|feat\.?", artist_name, flags=re.IGNORECASE)[0].strip()
        if primary:
            scores[primary] += max(1, int(row.get("playCount") or 1)) * 2
    for tid in liked_ids:
        t = tracks_by_id.get(tid)
        if t:
            primary = (t.get("primaryArtist") or re.split(r"[,&]|feat\.?", t.get("artist") or "", flags=re.IGNORECASE)[0]).strip()
            if primary:
                scores[primary] += 3
    for a in followed_artists:
        name = (a.get("name") or "").strip()
        if name:
            scores[name] += 4
    return [name for name, _ in scores.most_common(4)]


@library_bp.get("/bootstrap")
def bootstrap():
    db = get_db()
    uid = current_user_id()
    profile = _get_or_init_profile(db, uid)

    liked_ids = list(profile.get("likedTrackIds") or [])
    followed_ids = list(profile.get("followedArtistIds") or [])

    history_rows = list(db["history"].find({"userId": uid}, {"_id": 0}).sort("lastPlayedAt", -1).limit(30))
    recently_played_ids = [r["trackId"] for r in history_rows if r.get("trackId")]

    user_playlists = list(db["playlists"].find({"ownerId": uid}, {"_id": 0}))
    playback = db["playback"].find_one({"userId": uid}, {"_id": 0}) or None

    needed_track_ids = set(liked_ids) | set(recently_played_ids)
    for pl in user_playlists:
        needed_track_ids.update(pl.get("trackIds") or [])
    if playback:
        if playback.get("trackId"):
            needed_track_ids.add(playback["trackId"])
        needed_track_ids.update(playback.get("queue") or [])

    tracks_by_id = {}
    if needed_track_ids:
        db_tracks = list(db["tracks"].find({"id": {"$in": list(needed_track_ids)}}, {"_id": 0}))
        for raw_t in db_tracks:
            cleaned = _sanitize_track(raw_t)
            if cleaned:
                tracks_by_id[cleaned["id"]] = cleaned
        for tid in needed_track_ids:
            if tid not in tracks_by_id:
                memo = get_memo_track(tid)
                cleaned = _sanitize_track(memo) if memo else None
                if cleaned:
                    tracks_by_id[cleaned["id"]] = cleaned

    # Keep the library artist list tied to followed, liked, and played artists.
    needed_artist_ids = set(followed_ids)
    artist_track_ids = set(liked_ids) | set(recently_played_ids)
    for track_id in artist_track_ids:
        t = tracks_by_id.get(track_id)
        if not t:
            continue
        if t.get("artistId"):
            needed_artist_ids.add(t["artistId"])

    artists = []
    followed_set = set(followed_ids)
    if needed_artist_ids:
        for a in db["artists"].find({"id": {"$in": list(needed_artist_ids)}}, {"_id": 0}):
            if not a.get("id") or not a.get("name"):
                continue
            a["img"] = a.get("img") or FALLBACK_ART
            a["following"] = a["id"] in followed_set
            artists.append(a)

    vibe_seeds = _collect_seed_artists(history_rows, tracks_by_id, liked_ids, artists)
    liked_set = set(liked_ids)
    all_tracks = []
    for t in tracks_by_id.values():
        t["liked"] = t["id"] in liked_set
        all_tracks.append(t)
    memoize_tracks(all_tracks)

    valid_track_ids = set(tracks_by_id.keys())
    playlists = []
    for p in user_playlists:
        p["trackIds"] = [tid for tid in (p.get("trackIds") or []) if tid in valid_track_ids]
        first_tid = p["trackIds"][0] if p["trackIds"] else None
        p["art"] = p.get("art") or (tracks_by_id[first_tid]["art"] if first_tid and first_tid in tracks_by_id else FALLBACK_ART)
        playlists.append(p)

    if playback and playback.get("trackId") not in valid_track_ids:
        playback["trackId"] = recently_played_ids[0] if recently_played_ids else ""
        playback["currentTime"] = 0

    return jsonify({
        "user": {
            "id": profile["id"],
            "name": profile.get("name", "Listener"),
            "email": profile.get("email", ""),
            "emailVerified": bool(profile.get("emailVerified", False)),
        },
        "tracks": all_tracks,
        "artists": artists,
        "playlists": playlists,
        "recentlyPlayed": [tid for tid in recently_played_ids if tid in valid_track_ids],
        "vibeTracks": [],
        "vibeSeeds": vibe_seeds,
        "likedTrackIds": [tid for tid in liked_ids if tid in valid_track_ids],
        "followedArtistIds": followed_ids,
        "playback": playback,
    }), 200


def _collect_preferred_languages(
    history_rows: List[dict],
    tracks_by_id: dict,
    liked_ids: List[str],
) -> List[str]:
    counts: Counter = Counter()
    for row in history_rows:
        t = tracks_by_id.get(row.get("trackId"))
        lang = ((t or {}).get("language") or (t or {}).get("genre") or "").strip()
        if lang:
            counts[lang] += max(1, int(row.get("playCount") or 1))
    for tid in liked_ids:
        t = tracks_by_id.get(tid)
        lang = ((t or {}).get("language") or (t or {}).get("genre") or "").strip()
        if lang:
            counts[lang] += 2
    return [lang for lang, _ in counts.most_common(4)]


@library_bp.get("/home/genre-mixes")
def get_home_genre_mixes():
    db = get_db()
    uid = current_user_id()
    profile = _get_or_init_profile(db, uid)
    liked_ids = list(profile.get("likedTrackIds") or [])
    followed_ids = list(profile.get("followedArtistIds") or [])

    history_rows = list(db["history"].find({"userId": uid}, {"_id": 0}).sort("lastPlayedAt", -1).limit(25))
    followed = list(db["artists"].find({"id": {"$in": followed_ids}}, {"_id": 0})) if followed_ids else []
    needed_ids = list({r["trackId"] for r in history_rows if r.get("trackId")} | set(liked_ids))
    tracks_by_id = {}
    if needed_ids:
        for raw_t in db["tracks"].find({"id": {"$in": needed_ids}}, {"_id": 0}):
            cleaned = _sanitize_track(raw_t)
            if cleaned:
                tracks_by_id[cleaned["id"]] = cleaned

    seeds = _collect_seed_artists(history_rows, tracks_by_id, liked_ids, followed)
    pref_langs = _collect_preferred_languages(history_rows, tracks_by_id, liked_ids)
    mixes = build_home_mixes(
        seed_artists=seeds,
        preferred_languages=pref_langs,
        liked_ids=set(liked_ids),
        db=db,
    )
    return jsonify({"mixes": mixes}), 200


@library_bp.route("/recommendations/next", methods=["GET", "POST"])
def get_next_recommendations():
    """Return taste-aware Song Radio / Autoplay recommendations for the active track."""
    db = get_db()
    uid = current_user_id()
    profile = _get_or_init_profile(db, uid)
    liked_ids = list(profile.get("likedTrackIds") or [])
    liked_set = set(liked_ids)
    followed_ids = list(profile.get("followedArtistIds") or [])

    payload = request.get_json(silent=True) or {}
    track_id = str(payload.get("trackId") or request.args.get("trackId") or "").strip()
    exclude_ids = {str(x).strip() for x in (payload.get("excludeIds") or []) if x}
    session_ids = [str(x).strip() for x in (payload.get("sessionTrackIds") or []) if x][:5]
    try:
        limit = max(12, min(30, int(payload.get("limit") or request.args.get("limit") or 22)))
    except (TypeError, ValueError):
        limit = 22

    seed_track = (get_memo_track(track_id) or db["tracks"].find_one({"id": track_id}, {"_id": 0})) if track_id else None
    if not seed_track and (payload.get("title") or request.args.get("title")):
        seed_track = {
            "id": track_id or "seed",
            "title": str(payload.get("title") or request.args.get("title") or "").strip(),
            "artist": str(payload.get("artist") or request.args.get("artist") or "").strip(),
            "artistId": str(payload.get("artistId") or request.args.get("artistId") or "").strip(),
            "primaryArtist": str(payload.get("primaryArtist") or request.args.get("primaryArtist") or "").strip(),
            "language": str(payload.get("language") or "").strip(),
            "genre": str(payload.get("genre") or "").strip(),
            "year": str(payload.get("year") or "").strip(),
        }

    history_rows = list(db["history"].find({"userId": uid}, {"_id": 0}).sort("lastPlayedAt", -1).limit(20))
    followed = list(db["artists"].find({"id": {"$in": followed_ids}}, {"_id": 0})) if followed_ids else []
    taste_seeds = _collect_seed_artists(history_rows, {}, liked_ids, followed)
    # Build recent session track objects for mood continuity
    session_tracks = []
    seen_session = {track_id}
    for sid in [*session_ids, *[r.get("trackId") for r in history_rows[:6]]]:
        if not sid or sid in seen_session:
            continue
        seen_session.add(sid)
        st = get_memo_track(sid) or db["tracks"].find_one({"id": sid}, {"_id": 0})
        if st:
            session_tracks.append(st)
        if len(session_tracks) >= 4:
            break

    # Exclude recently played tracks so Up Next radio stays fresh and avoids immediate repeats
    recent_excl = {r.get("trackId") for r in history_rows[:12] if r.get("trackId") and r.get("trackId") != track_id}
    combined_excl = exclude_ids | recent_excl

    if seed_track:
        raw_recos = fetch_track_radio(
            seed_track,
            user_seed_artists=taste_seeds,
            exclude_ids=combined_excl,
            limit=limit,
            session_tracks=session_tracks,
        )
    else:
        raw_recos = fetch_vibe_recommendations(
            taste_seeds,
            exclude_ids=combined_excl,
            limit=limit,
            recent_track_id=history_rows[0].get("trackId") if history_rows else None,
        )

    recos = []
    for raw_t in raw_recos:
        cleaned = _sanitize_track(raw_t)
        if cleaned:
            cleaned["liked"] = cleaned["id"] in liked_set
            recos.append(cleaned)

    if recos:
        upsert_discovered_catalog_async(db, recos, [])
        prewarm_tracks(recos, max_count=3, fetch_bytes=False)
        enrich_tracks_spotify_art_async(recos, db=db, max_count=4)

    return jsonify({"tracks": recos}), 200


@library_bp.get("/home/vibe")
def get_vibe_feed():
    """Fetch live personalized tracks from a mood/seed query or user's listening affinity."""
    db = get_db()
    uid = current_user_id()
    seed = (request.args.get("seed") or "").strip()
    profile = _get_or_init_profile(db, uid)
    liked_set = set(profile.get("likedTrackIds") or [])

    if seed:
        tracks, artists = search_live_music(seed, limit=20)
        if tracks or artists:
            upsert_discovered_catalog_async(db, tracks, artists)
        for t in tracks:
            t["liked"] = t["id"] in liked_set
        return jsonify({"tracks": tracks, "artists": artists, "seeds": [seed]}), 200

    history_rows = list(db["history"].find({"userId": uid}, {"_id": 0}).sort("lastPlayedAt", -1).limit(20))
    followed = list(db["artists"].find({"id": {"$in": list(profile.get("followedArtistIds") or [])}}, {"_id": 0}))
    seeds = _collect_seed_artists(history_rows, {}, list(liked_set), followed)
    recent_ids = [r.get("trackId") for r in history_rows if r.get("trackId")]
    vibe_tracks = fetch_vibe_recommendations(
        seeds,
        exclude_ids=set(recent_ids[:15]) | liked_set,
        limit=24,
        recent_track_id=recent_ids[0] if recent_ids else None,
    )
    if vibe_tracks:
        upsert_discovered_catalog_async(db, vibe_tracks, [])
        enrich_tracks_spotify_art_async(vibe_tracks, db=db, max_count=6)
        for t in vibe_tracks:
            t["liked"] = t["id"] in liked_set
    return jsonify({"tracks": vibe_tracks, "artists": [], "seeds": seeds}), 200


@library_bp.get("/tracks/<track_id>")
def get_single_track(track_id: str):
    db = get_db()
    track = get_memo_track(track_id) or db["tracks"].find_one({"id": track_id}, {"_id": 0})
    if not track and track_id.startswith("js_"):
        track = resolve_saavn_track_by_id(track_id, db=db)
    elif not track and track_id.startswith("gt_"):
        track = resolve_ganatube_track_by_id(track_id, db=db)
    if not track:
        return jsonify({"error": "Track not found"}), 404
    cleaned = _sanitize_track(track)
    if not cleaned:
        return jsonify({"error": "Track not found"}), 404
    uid = current_user_id()
    profile = _get_or_init_profile(db, uid)
    cleaned["liked"] = cleaned["id"] in set(profile.get("likedTrackIds") or [])
    return jsonify({"track": cleaned}), 200


@library_bp.get("/tracks/<track_id>/credits")
def get_track_credits(track_id: str):
    """Return contributor credits and label/copyright metadata for a track."""
    db = get_db()
    track = get_memo_track(track_id) or db["tracks"].find_one({"id": track_id}, {"_id": 0})
    merged = dict(track or {})
    merged.setdefault("id", track_id)
    for field in ("title", "artist"):
        arg_val = (request.args.get(field) or "").strip()
        if arg_val and not merged.get(field):
            merged[field] = arg_val
    data = fetch_saavn_track_credits(merged)
    return jsonify({"ok": True, "trackId": track_id, **data}), 200


@library_bp.get("/tracks/<track_id>/insights")
def get_track_insights(track_id: str):
    """Return About the song story slides and SongDNA metadata for a track."""
    db = get_db()
    track = get_memo_track(track_id) or db["tracks"].find_one({"id": track_id}, {"_id": 0})
    merged = dict(track or {})
    merged.setdefault("id", track_id)
    for field in ("title", "artist", "album"):
        arg_val = (request.args.get(field) or "").strip()
        if arg_val and not merged.get(field):
            merged[field] = arg_val
    dur_raw = request.args.get("duration")
    if dur_raw and not merged.get("duration"):
        try:
            merged["duration"] = int(float(dur_raw))
        except (TypeError, ValueError):
            pass
    data = fetch_track_insights(merged)
    return jsonify({"ok": True, "trackId": track_id, **data}), 200


@library_bp.get("/artists/<artist_id>")
def get_artist_details(artist_id: str):
    db = get_db()
    uid = current_user_id()
    profile = _get_or_init_profile(db, uid)
    artist_name = (request.args.get("name") or "").strip() or None

    details = fetch_artist_details(artist_id, artist_name=artist_name, db=db)
    if not details:
        return jsonify({"error": "Artist not found"}), 404

    liked_set = set(profile.get("likedTrackIds") or [])
    followed_set = set(profile.get("followedArtistIds") or [])

    details = dict(details)
    details["following"] = details["id"] in followed_set or artist_id in followed_set
    enriched_tracks = []
    for t in details.get("topTracks") or []:
        cleaned = _sanitize_track(t)
        if cleaned:
            cleaned["liked"] = cleaned["id"] in liked_set
            enriched_tracks.append(cleaned)
    details["topTracks"] = enriched_tracks
    if enriched_tracks:
        enrich_tracks_spotify_art_async(enriched_tracks, db=db, max_count=6)
    return jsonify({"artist": details}), 200


@library_bp.get("/playlists/<playlist_id>")
def get_single_playlist(playlist_id: str):
    db = get_db()
    pl = db["playlists"].find_one({"id": playlist_id}, {"_id": 0})
    if not pl:
        return jsonify({"error": "Playlist not found"}), 404
    uid = current_user_id()
    profile = _get_or_init_profile(db, uid)
    liked_set = set(profile.get("likedTrackIds") or [])

    tids = list(pl.get("trackIds") or [])
    tracks = []
    if tids:
        found = {t["id"]: t for t in db["tracks"].find({"id": {"$in": tids}}, {"_id": 0})}
        for tid in tids:
            raw_t = found.get(tid) or get_memo_track(tid)
            cleaned = _sanitize_track(raw_t) if raw_t else None
            if cleaned:
                cleaned["liked"] = cleaned["id"] in liked_set
                tracks.append(cleaned)
    pl["art"] = pl.get("art") or (tracks[0]["art"] if tracks else FALLBACK_ART)
    return jsonify({"playlist": pl, "tracks": tracks}), 200


@library_bp.get("/search")
def search():
    q = " ".join((request.args.get("q") or "").split()).strip()
    db = get_db()
    uid = current_user_id()

    if not q:
        return jsonify({"tracks": [], "playlists": [], "artists": [], "topResult": None}), 200

    try:
        req_limit = max(12, min(35, int(request.args.get("limit") or 30)))
    except (TypeError, ValueError):
        req_limit = 30
    pattern = re.escape(q)

    def _q_profile():
        return _get_or_init_profile(db, uid)

    def _q_tracks():
        return list(
            db["tracks"].find(
                {
                    "$or": [
                        {"title": {"$regex": pattern, "$options": "i"}},
                        {"artist": {"$regex": pattern, "$options": "i"}},
                        {"album": {"$regex": pattern, "$options": "i"}},
                    ]
                },
                {"_id": 0},
            ).limit(12)
        )

    def _q_playlists():
        return list(
            db["playlists"].find(
                {
                    "ownerId": uid,
                    "$or": [
                        {"title": {"$regex": pattern, "$options": "i"}},
                        {"description": {"$regex": pattern, "$options": "i"}},
                    ],
                },
                {"_id": 0},
            )
        )

    def _q_artists():
        return list(
            db["artists"].find(
                {"name": {"$regex": pattern, "$options": "i"}},
                {"_id": 0},
            ).limit(8)
        )

    f_prof = _SEARCH_ROUTE_POOL.submit(_q_profile)
    f_live = _SEARCH_ROUTE_POOL.submit(search_live_music, q, req_limit)
    f_ltrk = _SEARCH_ROUTE_POOL.submit(_q_tracks)
    f_pls = _SEARCH_ROUTE_POOL.submit(_q_playlists)
    f_lart = _SEARCH_ROUTE_POOL.submit(_q_artists)

    profile = f_prof.result()
    live_tracks, live_artists = f_live.result()
    try:
        local_tracks = f_ltrk.result(timeout=0.35 if len(live_tracks) >= 10 else 1.2)
    except Exception:
        local_tracks = []
    try:
        playlists = f_pls.result(timeout=0.6)
    except Exception:
        playlists = []
    try:
        local_artists = f_lart.result(timeout=0.45 if live_artists else 1.0)
    except Exception:
        local_artists = []

    liked_set = set(profile.get("likedTrackIds") or [])

    if live_tracks or live_artists:
        upsert_discovered_catalog_async(db, live_tracks, live_artists)

    merged_tracks = []
    for raw_t in live_tracks:
        t = _sanitize_track(raw_t)
        if not t:
            continue
        if is_unwanted_search_result(q, t.get("title") or "", t.get("artist") or "", t.get("album") or ""):
            continue
        if any(_tracks_are_duplicates(existing, t) for existing in merged_tracks):
            continue
        t["liked"] = t["id"] in liked_set
        merged_tracks.append(t)

    extra_local = []
    for idx, raw_t in enumerate(local_tracks):
        if str(raw_t.get("id") or "").startswith("gt_"):
            continue
        t = _sanitize_track(raw_t)
        if not t:
            continue
        if is_unwanted_search_result(q, t.get("title") or "", t.get("artist") or "", t.get("album") or ""):
            continue
        if any(_tracks_are_duplicates(existing, t) for existing in merged_tracks) or any(
            _tracks_are_duplicates(existing_t, t) for _, existing_t in extra_local
        ):
            continue
        t["liked"] = t["id"] in liked_set
        extra_local.append((_score_search_track(t, q, 20 + idx), t))

    extra_local.sort(key=lambda pair: pair[0], reverse=True)
    merged_tracks.extend(t for _, t in extra_local)

    if merged_tracks:
        prewarm_tracks(merged_tracks, max_count=1 if req_limit <= 20 else 2, fetch_bytes=False)
        enrich_tracks_spotify_art_async(merged_tracks, db=db, max_count=10 if req_limit <= 20 else 20)

    seen_artists = set()
    merged_artists = []
    for a in live_artists + local_artists:
        aid = a.get("id")
        if not aid or aid in seen_artists:
            continue
        seen_artists.add(aid)
        merged_artists.append(a)

    top_result = merged_tracks[0] if merged_tracks else None
    return jsonify({
        "tracks": merged_tracks[:req_limit],
        "playlists": playlists,
        "artists": merged_artists[:10],
        "topResult": top_result,
    }), 200


@library_bp.post("/tracks/<track_id>/like")
def toggle_like(track_id: str):
    db = get_db()
    existing_track = db["tracks"].find_one({"id": track_id}, {"_id": 0})
    if not existing_track:
        memo = get_memo_track(track_id)
        if memo:
            upsert_discovered_catalog_async(db, [memo], [])
        else:
            return jsonify({"error": "Track not found"}), 404

    uid = current_user_id()
    profile = _get_or_init_profile(db, uid)
    liked = list(profile.get("likedTrackIds") or [])

    if track_id in liked:
        db["users"].update_one({"id": profile["id"]}, {"$pull": {"likedTrackIds": track_id}})
        now_liked = False
    else:
        db["users"].update_one({"id": profile["id"]}, {"$addToSet": {"likedTrackIds": track_id}})
        now_liked = True

    updated = db["users"].find_one({"id": profile["id"]}, {"_id": 0}) or {}
    return jsonify({"trackId": track_id, "liked": now_liked, "likedTrackIds": updated.get("likedTrackIds", [])}), 200


@library_bp.post("/artists/<artist_id>/follow")
def toggle_follow(artist_id: str):
    db = get_db()
    payload = request.get_json(silent=True) or {}
    existing_artist = db["artists"].find_one({"id": artist_id}, {"_id": 0})
    if not existing_artist:
        name = (payload.get("name") or "").strip()
        if name:
            db["artists"].update_one(
                {"id": artist_id},
                {
                    "$setOnInsert": {
                        "id": artist_id,
                        "name": name,
                        "img": payload.get("img") or FALLBACK_ART,
                        "listeners": payload.get("listeners") or "Verified Artist",
                        "color": payload.get("color") or "rgba(30, 215, 96, 0.30)",
                        "trackIds": [],
                    }
                },
                upsert=True,
            )
        else:
            details = fetch_artist_details(artist_id, db=db)
            if not details:
                return jsonify({"error": "Artist not found"}), 404

    uid = current_user_id()
    profile = _get_or_init_profile(db, uid)
    followed = list(profile.get("followedArtistIds") or [])

    if artist_id in followed:
        db["users"].update_one({"id": profile["id"]}, {"$pull": {"followedArtistIds": artist_id}})
        following = False
    else:
        db["users"].update_one({"id": profile["id"]}, {"$addToSet": {"followedArtistIds": artist_id}})
        following = True

    return jsonify({"artistId": artist_id, "following": following}), 200


@library_bp.post("/playlists")
def create_playlist():
    payload = request.get_json(silent=True) or {}
    title = (payload.get("title") or "").strip()
    if not title:
        return jsonify({"error": "Playlist title is required"}), 400

    db = get_db()
    uid = current_user_id()
    profile = _get_or_init_profile(db, uid)
    track_ids = list(payload.get("trackIds") or [])
    cover_art = (payload.get("art") or "").strip()
    if not cover_art and track_ids:
        first_t = get_memo_track(track_ids[0]) or db["tracks"].find_one({"id": track_ids[0]}, {"_id": 0})
        cover_art = (first_t or {}).get("art") or ""

    pl_doc = {
        "id": "pl_" + uuid.uuid4().hex[:10],
        "type": "playlist",
        "title": title[:60],
        "subtitle": profile.get("name", "Listener"),
        "description": (payload.get("description") or "Custom playlist in Spotify Pro.").strip(),
        "color": "rgba(30, 215, 96, 0.30)",
        "offline": False,
        "art": cover_art or FALLBACK_ART,
        "trackIds": track_ids,
        "ownerId": uid,
    }
    db["playlists"].insert_one(pl_doc)
    pl_doc.pop("_id", None)
    return jsonify({"playlist": pl_doc}), 201


@library_bp.patch("/playlists/<playlist_id>")
def update_playlist(playlist_id: str):
    payload = request.get_json(silent=True) or {}
    db = get_db()
    uid = current_user_id()
    pl = db["playlists"].find_one({"id": playlist_id}, {"_id": 0})
    if not pl:
        return jsonify({"error": "Playlist not found"}), 404
    if pl.get("ownerId") != uid:
        return jsonify({"error": "Not authorized to edit this playlist"}), 403

    updates = {}
    if "title" in payload:
        new_title = (payload["title"] or "").strip()
        if not new_title:
            return jsonify({"error": "Title cannot be empty"}), 400
        updates["title"] = new_title[:60]

    if "offline" in payload:
        updates["offline"] = bool(payload["offline"])

    if updates:
        db["playlists"].update_one({"id": playlist_id}, {"$set": updates})

    updated = db["playlists"].find_one({"id": playlist_id}, {"_id": 0})
    return jsonify({"playlist": updated}), 200


@library_bp.delete("/playlists/<playlist_id>")
def delete_playlist(playlist_id: str):
    db = get_db()
    uid = current_user_id()
    pl = db["playlists"].find_one({"id": playlist_id}, {"_id": 0})
    if not pl:
        return jsonify({"error": "Playlist not found"}), 404
    if pl.get("ownerId") != uid:
        return jsonify({"error": "Not authorized to delete this playlist"}), 403

    db["playlists"].delete_one({"id": playlist_id})
    return jsonify({"deleted": playlist_id}), 200


@library_bp.post("/playlists/<playlist_id>/tracks")
def add_track_to_playlist(playlist_id: str):
    payload = request.get_json(silent=True) or {}
    track_id = payload.get("trackId")
    if not track_id:
        return jsonify({"error": "trackId is required"}), 400

    db = get_db()
    uid = current_user_id()
    pl = db["playlists"].find_one({"id": playlist_id}, {"_id": 0})
    if not pl:
        return jsonify({"error": "Playlist not found"}), 404
    if pl.get("ownerId") != uid:
        return jsonify({"error": "Not authorized"}), 403

    track_doc = db["tracks"].find_one({"id": track_id}, {"_id": 0})
    if not track_doc:
        memo = get_memo_track(track_id)
        if memo:
            track_doc = memo
            upsert_discovered_catalog_async(db, [memo], [])
        else:
            return jsonify({"error": "Track not found"}), 404

    db["playlists"].update_one({"id": playlist_id}, {"$addToSet": {"trackIds": track_id}})
    if (not pl.get("art") or pl.get("art") == FALLBACK_ART) and track_doc.get("art"):
        db["playlists"].update_one({"id": playlist_id}, {"$set": {"art": track_doc["art"]}})
    updated = db["playlists"].find_one({"id": playlist_id}, {"_id": 0})
    return jsonify({"playlist": updated}), 200


@library_bp.delete("/playlists/<playlist_id>/tracks/<track_id>")
def remove_track_from_playlist(playlist_id: str, track_id: str):
    db = get_db()
    uid = current_user_id()
    pl = db["playlists"].find_one({"id": playlist_id}, {"_id": 0})
    if not pl:
        return jsonify({"error": "Playlist not found"}), 404
    if pl.get("ownerId") != uid:
        return jsonify({"error": "Not authorized"}), 403

    db["playlists"].update_one({"id": playlist_id}, {"$pull": {"trackIds": track_id}})
    updated = db["playlists"].find_one({"id": playlist_id}, {"_id": 0})
    return jsonify({"playlist": updated}), 200
