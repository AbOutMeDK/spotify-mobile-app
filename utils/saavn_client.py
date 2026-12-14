"""Studio master audio search, artist details, & stream resolution via JioSaavn."""

from __future__ import annotations

import base64
import html
import re
from typing import Dict, List, Optional, Tuple
import requests
from requests.adapters import HTTPAdapter

from utils.ganatube_client import is_unwanted_search_result

_SAAVN_SESSION = requests.Session()
_SAAVN_SESSION.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=32))

SAAVN_API = "https://www.jiosaavn.com/api.php"
SAAVN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

# Standard DES-ECB tables for JioSaavn media URL decryption (key: b"38346591")
_IP = [58,50,42,34,26,18,10,2,60,52,44,36,28,20,12,4,62,54,46,38,30,22,14,6,64,56,48,40,32,24,16,8,
       57,49,41,33,25,17,9,1,59,51,43,35,27,19,11,3,61,53,45,37,29,21,13,5,63,55,47,39,31,23,15,7]
_FP = [40,8,48,16,56,24,64,32,39,7,47,15,55,23,63,31,38,6,46,14,54,22,62,30,37,5,45,13,53,21,61,29,
       36,4,44,12,52,20,60,28,35,3,43,11,51,19,59,27,34,2,42,10,50,18,58,26,33,1,41,9,49,17,57,25]
_PC1 = [57,49,41,33,25,17,9,1,58,50,42,34,26,18,10,2,59,51,43,35,27,19,11,3,60,52,44,36,
        63,55,47,39,31,23,15,7,62,54,46,38,30,22,14,6,61,53,45,37,29,21,13,5,28,20,12,4]
_PC2 = [14,17,11,24,1,5,3,28,15,6,21,10,23,19,12,4,26,8,16,7,27,20,13,2,
        41,52,31,37,47,55,30,40,51,45,33,48,44,49,39,56,34,53,46,42,50,36,29,32]
_SHIFTS = [1,1,2,2,2,2,2,2,1,2,2,2,2,2,2,1]
_E = [32,1,2,3,4,5,4,5,6,7,8,9,8,9,10,11,12,13,12,13,14,15,16,17,
      16,17,18,19,20,21,20,21,22,23,24,25,24,25,26,27,28,29,28,29,30,31,32,1]
_P = [16,7,20,21,29,12,28,17,1,15,23,26,5,18,31,10,2,8,24,14,32,27,3,9,19,13,30,6,22,11,4,25]
_SBOX = [
    [[14,4,13,1,2,15,11,8,3,10,6,12,5,9,0,7],[0,15,7,4,14,2,13,1,10,6,12,11,9,5,3,8],[4,1,14,8,13,6,2,11,15,12,9,7,3,10,5,0],[15,12,8,2,4,9,1,7,5,11,3,14,10,0,6,13]],
    [[15,1,8,14,6,11,3,4,9,7,2,13,12,0,5,10],[3,13,4,7,15,2,8,14,12,0,1,10,6,9,11,5],[0,14,7,11,10,4,13,1,5,8,12,6,9,3,2,15],[13,8,10,1,3,15,4,2,11,6,7,12,0,5,14,9]],
    [[10,0,9,14,6,3,15,5,1,13,12,7,11,4,2,8],[13,7,0,9,3,4,6,10,2,8,5,14,12,11,15,1],[13,6,4,9,8,15,3,0,11,1,2,12,5,10,14,7],[1,10,13,0,6,9,8,7,4,15,14,3,11,5,2,12]],
    [[7,13,14,3,0,6,9,10,1,2,8,5,11,12,4,15],[13,8,11,5,6,15,0,3,4,7,2,12,1,10,14,9],[10,6,9,0,12,11,7,13,15,1,3,14,5,2,8,4],[3,15,0,6,10,1,13,8,9,4,5,11,12,7,2,14]],
    [[2,12,4,1,7,10,11,6,8,5,3,15,13,0,14,9],[14,11,2,12,4,7,13,1,5,0,15,10,3,9,8,6],[4,2,1,11,10,13,7,8,15,9,12,5,6,3,0,14],[11,8,12,7,1,14,2,13,6,15,0,9,10,4,5,3]],
    [[12,1,10,15,9,2,6,8,0,13,3,4,14,7,5,11],[10,15,4,2,7,12,9,5,6,1,13,14,0,11,3,8],[9,14,15,5,2,8,12,3,7,0,4,10,1,13,11,6],[4,3,2,12,9,5,15,10,11,14,1,7,6,0,8,13]],
    [[4,11,2,14,15,0,8,13,3,12,9,7,5,10,6,1],[13,0,11,7,4,9,1,10,14,3,5,12,2,15,8,6],[1,4,11,13,12,3,7,14,10,15,6,8,0,5,9,2],[6,11,13,8,1,4,10,7,9,5,0,15,14,2,3,12]],
    [[13,2,8,4,6,15,11,1,10,9,3,14,5,0,12,7],[1,15,13,8,10,3,7,4,12,5,6,11,0,14,9,2],[7,11,4,1,9,12,14,2,0,6,10,13,15,3,5,8],[2,1,14,7,4,10,8,13,15,12,9,0,3,5,6,11]],
]


def _permute(bits: List[int], table: List[int]) -> List[int]:
    return [bits[i - 1] for i in table]


def _bytes_to_bits(b: bytes) -> List[int]:
    return [(byte >> (7 - i)) & 1 for byte in b for i in range(8)]


def _bits_to_bytes(bits: List[int]) -> bytes:
    out = bytearray()
    for i in range(0, len(bits), 8):
        v = 0
        for bit in bits[i : i + 8]:
            v = (v << 1) | bit
        out.append(v)
    return bytes(out)


def _des_decrypt_subkeys(key_bytes: bytes) -> List[List[int]]:
    k = _permute(_bytes_to_bits(key_bytes), _PC1)
    c, d = k[:28], k[28:]
    subkeys = []
    for sh in _SHIFTS:
        c = c[sh:] + c[:sh]
        d = d[sh:] + d[:sh]
        subkeys.append(_permute(c + d, _PC2))
    return list(reversed(subkeys))


_SAAVN_SUBKEYS = _des_decrypt_subkeys(b"38346591")


def decrypt_saavn_media_url(enc: str, bitrate: str = "320") -> str:
    """Decrypt JioSaavn encrypted_media_url locally in <0.1ms to direct CDN .mp4 audio."""
    if not enc:
        return ""
    try:
        raw = base64.b64decode(enc.strip())
        out = bytearray()
        for offset in range(0, len(raw), 8):
            block = raw[offset : offset + 8]
            if len(block) < 8:
                break
            bits = _permute(_bytes_to_bits(block), _IP)
            left, right = bits[:32], bits[32:]
            for sk in _SAAVN_SUBKEYS:
                expanded = _permute(right, _E)
                xored = [a ^ b for a, b in zip(expanded, sk)]
                s_out = []
                for idx in range(8):
                    chunk = xored[idx * 6 : (idx + 1) * 6]
                    row = (chunk[0] << 1) | chunk[5]
                    col = (chunk[1] << 3) | (chunk[2] << 2) | (chunk[3] << 1) | chunk[4]
                    val = _SBOX[idx][row][col]
                    s_out.extend([(val >> (3 - j)) & 1 for j in range(4)])
                f_res = _permute(s_out, _P)
                left, right = right, [a ^ b for a, b in zip(left, f_res)]
            out.extend(_bits_to_bytes(_permute(right + left, _FP)))
        pad = out[-1]
        if 1 <= pad <= 8:
            out = out[:-pad]
        url = out.decode("utf-8").replace("http://", "https://")
        return url.replace("_96.mp4", f"_{bitrate}.mp4")
    except Exception:
        return ""


def _clean_text(s) -> str:
    if s is None:
        return ""
    if isinstance(s, dict):
        s = s.get("text") or s.get("trivia") or s.get("title") or ""
    elif isinstance(s, list):
        s = " ".join(_clean_text(x) for x in s if x)
    return html.unescape(str(s).strip())


def _hi_res_saavn_img(url: str) -> str:
    if not url or not isinstance(url, str):
        return ""
    cleaned = url.replace("150x150", "500x500").replace("50x50", "500x500").replace("http://", "https://").strip()
    if "artist-default" in cleaned.lower():
        return ""
    return cleaned


def _strip_parens(title: str) -> str:
    s = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title or "")
    s = re.sub(r"\s*-\s*(Single|EP|Deluxe|Remastered.*)$", "", s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip()


def _tokens(s: str) -> set:
    return set(re.findall(r"[a-z0-9]+", (s or "").lower()))


_VARIANT_TERMS = (
    "remix",
    "lofi",
    "lo-fi",
    "slowed",
    "reverb",
    "cover",
    "karaoke",
    "instrumental",
    "ringtone",
    "8d",
    "mashup",
    "unplugged",
    "acoustic",
    "sped up",
    "nightcore",
    "live",
)


def _has_unwanted_variant(target_title: str, cand_title: str) -> bool:
    t_low = (target_title or "").lower()
    c_low = (cand_title or "").lower()
    for term in _VARIANT_TERMS:
        if re.search(rf"\b{re.escape(term)}\b", c_low) and not re.search(rf"\b{re.escape(term)}\b", t_low):
            return True
    return False


def _parse_saavn_song_item(item: dict) -> Optional[dict]:
    if not isinstance(item, dict):
        return None
    mi = item.get("more_info") or {}
    enc = mi.get("encrypted_media_url") or ""
    bitrate = "320" if str(mi.get("320kbps")).lower() == "true" else "160"
    stream_url = decrypt_saavn_media_url(enc, bitrate)
    if not stream_url:
        return None

    sid = str(item.get("id") or "").strip()
    title = _clean_text(item.get("title") or item.get("song") or "")
    if not sid or not title:
        return None

    artist_map = mi.get("artistMap") or {}
    raw_artists = artist_map.get("primary_artists") or artist_map.get("artists") or []
    artist_refs: List[Dict[str, str]] = []
    seen_names = set()
    for a in raw_artists:
        if not isinstance(a, dict):
            continue
        aname = _clean_text(a.get("name") or "")
        if not aname or aname.lower() in seen_names:
            continue
        seen_names.add(aname.lower())
        aid = str(a.get("id") or "").strip()
        aimg = _hi_res_saavn_img(a.get("image") or "")
        artist_refs.append({"saavnId": aid, "name": aname, "img": aimg})

    artist_names = [r["name"] for r in artist_refs]
    artist = ", ".join(artist_names) or _clean_text(mi.get("music") or "")
    if not artist:
        return None

    img = _hi_res_saavn_img(item.get("image") or "")
    album = _clean_text(mi.get("album") or item.get("subtitle") or "Single")
    try:
        dur = max(20, int(float(mi.get("duration") or 190)))
    except (TypeError, ValueError):
        dur = 190

    language = _clean_text(item.get("language") or mi.get("language") or "").title()

    return {
        "id": f"js_{sid}",
        "title": title,
        "artist": artist,
        "album": album,
        "duration": dur,
        "art": img,
        "directStreamUrl": stream_url,
        "fallbackStreamUrl": decrypt_saavn_media_url(enc, "160"),
        "artistRefs": artist_refs,
        "language": language,
        "genre": language,
        "year": str(mi.get("year") or item.get("year") or "").strip(),
    }


def search_jiosaavn_songs(
    query: str,
    limit: int = 30,
    filter_unwanted: bool = True,
    timeout: object = (2.5, 4.0),
) -> List[dict]:
    """Query JioSaavn search API v4 and return normalized clean studio song dicts."""
    q = (query or "").strip()
    if not q:
        return []
    per_page = max(1, min(int(limit), 30))
    songs: List[dict] = []
    seen_ids = set()
    pages = 2 if limit > 30 else 1

    for page in range(1, pages + 1):
        raw_results = None
        for attempt in range(2):
            try:
                resp = _SAAVN_SESSION.get(
                    SAAVN_API,
                    params={
                        "__call": "search.getResults",
                        "_format": "json",
                        "_marker": "0",
                        "api_version": "4",
                        "ctx": "web6dot0",
                        "n": str(per_page),
                        "p": str(page),
                        "q": q,
                    },
                    headers=SAAVN_HEADERS,
                    timeout=timeout,
                )
                if resp.status_code == 200:
                    raw_results = resp.json().get("results") or []
                    break
                if resp.status_code < 500:
                    break
            except requests.RequestException:
                if attempt == 0:
                    continue
            except Exception:
                break

        if not raw_results:
            break
        for item in raw_results:
            parsed = _parse_saavn_song_item(item)
            if parsed and parsed["id"] not in seen_ids:
                if filter_unwanted and is_unwanted_search_result(
                    q, parsed.get("title") or "", parsed.get("artist") or "", parsed.get("album") or ""
                ):
                    continue
                seen_ids.add(parsed["id"])
                songs.append(parsed)
        if len(raw_results) < per_page or len(songs) >= limit:
            break
    return songs[:limit]


def fetch_saavn_song_by_id(saavn_song_id: str) -> Optional[dict]:
    """Fetch and parse a single JioSaavn song directly by ID via song.getDetails."""
    sid = str(saavn_song_id or "").strip()
    if sid.startswith("js_"):
        sid = sid[3:]
    if not sid:
        return None
    for attempt in range(2):
        try:
            resp = _SAAVN_SESSION.get(
                SAAVN_API,
                params={
                    "__call": "song.getDetails",
                    "_format": "json",
                    "_marker": "0",
                    "api_version": "4",
                    "ctx": "web6dot0",
                    "pids": sid,
                },
                headers=SAAVN_HEADERS,
                timeout=4.5,
            )
            if resp.status_code != 200:
                if resp.status_code >= 500 and attempt == 0:
                    continue
                return None
            songs = (resp.json() or {}).get("songs") or []
            if songs and isinstance(songs[0], dict):
                return _parse_saavn_song_item(songs[0])
            return None
        except requests.RequestException:
            if attempt == 0:
                continue
            return None
        except Exception:
            return None
    return None


def fetch_saavn_song_recommendations(saavn_song_id: str, limit: int = 12) -> List[dict]:
    """Fetch JioSaavn track-level recommendations for a given JioSaavn song ID."""
    sid = str(saavn_song_id or "").strip()
    if sid.startswith("js_"):
        sid = sid[3:]
    if not sid:
        return []
    try:
        resp = _SAAVN_SESSION.get(
            SAAVN_API,
            params={
                "__call": "reco.getreco",
                "_format": "json",
                "_marker": "0",
                "api_version": "4",
                "ctx": "web6dot0",
                "pid": sid,
                "n": str(limit),
            },
            headers=SAAVN_HEADERS,
            timeout=3.5,
        )
        if resp.status_code != 200:
            return []
        payload = resp.json()
        raw_items = payload if isinstance(payload, list) else (payload.get("results") or payload.get("data") or [])
    except Exception:
        return []

    songs: List[dict] = []
    for item in raw_items:
        parsed = _parse_saavn_song_item(item)
        if parsed:
            songs.append(parsed)
    return songs[:limit]


def search_saavn_artists(query: str, limit: int = 5) -> List[dict]:
    """Search JioSaavn artist directory for real artist IDs and portrait images."""
    q = (query or "").strip()
    if not q:
        return []
    try:
        resp = _SAAVN_SESSION.get(
            SAAVN_API,
            params={
                "__call": "search.getArtistResults",
                "_format": "json",
                "_marker": "0",
                "api_version": "4",
                "ctx": "web6dot0",
                "n": str(limit),
                "p": "1",
                "q": q,
            },
            headers=SAAVN_HEADERS,
            timeout=2.5,
        )
        if resp.status_code != 200:
            return []
        raw_results = resp.json().get("results") or []
    except Exception:
        return []

    artists: List[dict] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("id") or "").strip()
        name = _clean_text(item.get("name") or item.get("title") or "")
        if not aid or not name:
            continue
        img = _hi_res_saavn_img(item.get("image") or "")
        artists.append({
            "saavnId": aid,
            "name": name,
            "img": img,
            "isRadioPresent": bool(item.get("isRadioPresent")),
        })
    return artists


def fetch_saavn_artist_details(saavn_artist_id: str) -> Optional[dict]:
    """Fetch full artist profile, top songs, albums, and similar artists from JioSaavn."""
    aid = str(saavn_artist_id or "").strip()
    if not aid:
        return None
    try:
        resp = _SAAVN_SESSION.get(
            SAAVN_API,
            params={
                "__call": "artist.getArtistPageDetails",
                "_format": "json",
                "_marker": "0",
                "api_version": "4",
                "ctx": "web6dot0",
                "artistId": aid,
                "n_song": "15",
                "n_album": "8",
                "sort_order": "desc",
                "category": "popularity",
            },
            headers=SAAVN_HEADERS,
            timeout=5.0,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
    except Exception:
        return None

    name = _clean_text(data.get("name") or "")
    if not name:
        return None

    fan_count = 0
    for key in ("follower_count", "fan_count"):
        raw = str(data.get(key) or "").replace(",", "").strip()
        if raw.isdigit():
            fan_count = max(fan_count, int(raw))

    raw_bio = data.get("bio")
    bio_text = ""
    if isinstance(raw_bio, str) and raw_bio.strip().startswith(("[", "{")):
        try:
            import json as _json
            raw_bio = _json.loads(raw_bio)
        except Exception:
            pass
    if isinstance(raw_bio, list):
        bio_text = " ".join(_clean_text(b.get("text") or "") for b in raw_bio if isinstance(b, dict)).strip()
    elif isinstance(raw_bio, dict):
        bio_text = _clean_text(raw_bio.get("text") or raw_bio.get("summary") or "")
    elif isinstance(raw_bio, str):
        cand_bio = _clean_text(raw_bio)
        if len(cand_bio) >= 12 and cand_bio not in ("[]", "{}"):
            bio_text = cand_bio

    top_songs = []
    genres: List[str] = []
    for item in data.get("topSongs") or []:
        parsed = _parse_saavn_song_item(item)
        if parsed:
            top_songs.append(parsed)
            lang = (parsed.get("language") or "").strip()
            if lang and lang not in genres:
                genres.append(lang)

    albums = []
    for alb in data.get("topAlbums") or []:
        if not isinstance(alb, dict):
            continue
        atitle = _clean_text(alb.get("title") or "")
        if not atitle:
            continue
        albums.append({
            "id": str(alb.get("id") or ""),
            "title": atitle,
            "year": str(alb.get("year") or "").strip(),
            "art": _hi_res_saavn_img(alb.get("image") or ""),
            "subtitle": _clean_text(alb.get("subtitle") or ""),
        })

    similar = []
    for sim in data.get("similarArtists") or []:
        if not isinstance(sim, dict):
            continue
        sname = _clean_text(sim.get("name") or "")
        sid = str(sim.get("id") or "").strip()
        if not sname or not sid:
            continue
        similar.append({
            "saavnId": sid,
            "name": sname,
            "img": _hi_res_saavn_img(sim.get("image") or ""),
        })

    artist_img = _hi_res_saavn_img(data.get("image") or "")
    if not artist_img and top_songs:
        artist_img = top_songs[0].get("art") or ""

    return {
        "saavnId": str(data.get("artistId") or aid),
        "name": name,
        "img": artist_img,
        "followerCount": fan_count,
        "isVerified": bool(data.get("isVerified")),
        "dominantType": _clean_text(data.get("dominantType") or data.get("subtitle") or ""),
        "genres": genres,
        "bio": bio_text,
        "topSongs": top_songs,
        "albums": albums,
        "similarArtists": similar,
    }


def _phonetic_tokens(text: str) -> set:
    toks = _tokens(text)
    out = set()
    for t in toks:
        p = re.sub(r"([a-z])\1+", r"\1", t)
        p = p.replace("ph", "f").replace("bh", "b").replace("kh", "k").replace("th", "t").replace("dh", "d")
        out.add(p)
    return out


def _is_saavn_url_reachable(url: str) -> bool:
    if not url:
        return False
    try:
        resp = _SAAVN_SESSION.get(url, headers={"Range": "bytes=0-1"}, stream=True, timeout=3.5)
        ok = resp.status_code in (200, 206)
        resp.close()
        return ok
    except Exception:
        return False


def find_best_saavn_streams(
    track: dict, max_dur_sec: Optional[int] = None, ignore_urls: Optional[set] = None
) -> Optional[Tuple[str, str]]:
    """Strictly match an arbitrary catalog track to its clean 320kbps/160kbps studio master."""
    blocked = {str(u).strip() for u in (ignore_urls or ()) if u}
    direct = (track.get("directStreamUrl") or "").strip()
    if direct and direct not in blocked:
        fallback = (track.get("fallbackStreamUrl") or "").strip() or direct.replace("_320.mp4", "_160.mp4")
        if fallback not in blocked:
            return direct, fallback

    raw_title = track.get("title") or ""
    clean_title = re.sub(
        r"\b(full\s*video(\s*song)?|video\s*song|official\s*(music\s*)?video|lyrical(\s*video)?|4k|hd)\b",
        " ",
        raw_title,
        flags=re.IGNORECASE,
    )
    clean_title = re.sub(
        r"\s*[|•·]\s*.*$|\s+[-–—]\s+(?:from|official|lyric|full|audio|video|single|remaster).*$",
        "",
        clean_title,
        flags=re.IGNORECASE,
    ).strip() or raw_title
    clean_title = _strip_parens(clean_title) or clean_title
    raw_artist = track.get("artist") or ""
    first_artist = re.split(r"[,&]|feat\.?|ft\.?", raw_artist, flags=re.IGNORECASE)[0].strip()
    generic_artist = raw_artist.strip().lower() in {"", "unknown artist", "various artists", "artist", "spotify pro"}

    queries = []
    if clean_title and first_artist and not generic_artist:
        queries.append(f"{clean_title} {first_artist}")
    if clean_title and clean_title not in queries and (generic_artist or len(clean_title.split()) >= 2):
        queries.append(clean_title)

    target_title_toks = _tokens(clean_title)
    target_phon_toks = _phonetic_tokens(clean_title)
    target_artist_toks = set() if generic_artist else _tokens(raw_artist)
    target_first_artist_toks = set() if generic_artist else _tokens(first_artist)
    raw_dur = int(track.get("duration") or 0)
    is_gt = str(track.get("id") or "").startswith("gt_") or track.get("source") == "ganatube"
    dur_estimated = bool(track.get("durationEstimated")) or (is_gt and raw_dur == 190)
    target_dur = 0 if dur_estimated else raw_dur
    if max_dur_sec is not None:
        max_dur_diff = int(max_dur_sec)
    else:
        max_dur_diff = max(12, int(target_dur * 0.08)) if target_dur > 30 else 15

    best_score = -1.0
    best_urls: Optional[Tuple[str, str]] = None

    for q in queries:
        candidates = search_jiosaavn_songs(q, limit=10, filter_unwanted=False, timeout=(2.5, 4.0))
        for cand in candidates:
            if _has_unwanted_variant(raw_title, cand["title"]):
                continue
            cand_clean_title = _strip_parens(cand["title"]) or cand["title"]
            c_title_toks = _tokens(cand_clean_title)
            c_phon_toks = _phonetic_tokens(cand_clean_title)
            if not target_title_toks or not c_title_toks:
                continue

            raw_overlap = len(target_title_toks & c_title_toks) / max(1, len(target_title_toks))
            phon_overlap = len(target_phon_toks & c_phon_toks) / max(1, len(target_phon_toks))
            title_overlap = max(raw_overlap, phon_overlap)
            exact_base_title = clean_title.lower() == cand_clean_title.lower()
            if not exact_base_title and title_overlap < 0.85:
                continue

            # Reject candidates with extra unrelated title words
            cand_precision = max(
                len(target_title_toks & c_title_toks) / max(1, len(c_title_toks)),
                len(target_phon_toks & c_phon_toks) / max(1, len(c_phon_toks)),
            )
            if not exact_base_title and cand_precision < 0.75:
                continue

            c_artist_toks = _tokens(cand["artist"])
            artist_overlap = (
                len(target_artist_toks & c_artist_toks) / max(1, len(target_artist_toks))
                if target_artist_toks
                else 0.0
            )
            phon_artist_match = bool(
                not generic_artist and (_phonetic_tokens(first_artist) & _phonetic_tokens(cand["artist"]))
            )
            first_artist_match = (
                bool(target_first_artist_toks and (target_first_artist_toks & c_artist_toks)) or phon_artist_match
            )
            dur_diff = abs(cand["duration"] - target_dur) if target_dur > 30 else 0

            if target_dur > 30 and dur_diff > max_dur_diff:
                continue
            # Require artist verification whenever a real artist is known so namesake songs never mismatch
            if target_artist_toks and not first_artist_match and artist_overlap < 0.35:
                continue
            if generic_artist and not exact_base_title:
                continue

            dur_bonus = (0.5 if dur_diff <= 4 else (0.2 if dur_diff <= 10 else 0.0)) if target_dur > 30 else 0.2
            exact_bonus = 0.6 if exact_base_title else 0.0
            score = (
                title_overlap * 2.0
                + artist_overlap * 1.4
                + (0.5 if first_artist_match else 0.0)
                + dur_bonus
                + exact_bonus
            )
            cand_320 = cand["directStreamUrl"]
            cand_160 = cand.get("fallbackStreamUrl") or cand_320.replace("_320.mp4", "_160.mp4")
            if blocked and (cand_320 in blocked or cand_160 in blocked or not _is_saavn_url_reachable(cand_320)):
                continue
            if score > best_score:
                best_score = score
                best_urls = (cand_320, cand_160)
        if best_score >= 3.2 and best_urls:
            return best_urls

    return best_urls if best_score >= 2.6 else None


def find_best_saavn_stream(track: dict) -> Optional[str]:
    """Match an arbitrary catalog track to its clean 320kbps studio master."""
    res = find_best_saavn_streams(track)
    return res[0] if res else None


_ROLE_LABELS = {
    "primary_artists": "Main Artist",
    "singer": "Vocalist",
    "singers": "Vocalist",
    "featured_artists": "Featured Artist",
    "music": "Composer",
    "composer": "Composer",
    "lyricist": "Lyricist",
    "producer": "Producer",
}


def fetch_saavn_track_credits(track: dict) -> dict:
    """Return structured Spotify-style contributor credits and label metadata for a track."""
    tid = str((track or {}).get("id") or "").strip()
    raw_title = str((track or {}).get("title") or "").strip()
    raw_artist = str((track or {}).get("artist") or "").strip()

    item: Optional[dict] = None
    try:
        if tid.startswith("js_") and len(tid) > 3:
            resp = _SAAVN_SESSION.get(
                SAAVN_API,
                params={
                    "__call": "song.getDetails",
                    "_format": "json",
                    "_marker": "0",
                    "api_version": "4",
                    "ctx": "web6dot0",
                    "pids": tid[3:],
                },
                headers=SAAVN_HEADERS,
                timeout=(1.2, 1.6),
            )
            if resp.status_code == 200:
                songs = (resp.json() or {}).get("songs") or []
                if songs and isinstance(songs[0], dict):
                    item = songs[0]
        if item is None and raw_title:
            clean_title = _strip_parens(re.sub(r"\s*[|•·—–-]\s*.*$", "", raw_title).strip()) or raw_title
            first_artist = re.split(r"[,&]|feat\.?|ft\.?", raw_artist, flags=re.IGNORECASE)[0].strip()
            q = f"{clean_title} {first_artist}".strip()
            resp = _SAAVN_SESSION.get(
                SAAVN_API,
                params={
                    "__call": "search.getResults",
                    "_format": "json",
                    "_marker": "0",
                    "api_version": "4",
                    "ctx": "web6dot0",
                    "n": "5",
                    "p": "1",
                    "q": q,
                },
                headers=SAAVN_HEADERS,
                timeout=(1.2, 1.6),
            )
            if resp.status_code == 200:
                c_toks = _tokens(clean_title)
                for cand in (resp.json() or {}).get("results") or []:
                    cand_title = _strip_parens(_clean_text(cand.get("title") or cand.get("song") or ""))
                    if c_toks and _tokens(cand_title) and (c_toks & _tokens(cand_title)):
                        item = cand
                        break
    except Exception:
        item = None

    credit_map: Dict[str, List[str]] = {}
    img_map: Dict[str, str] = {}
    aid_map: Dict[str, str] = {}
    order: List[str] = []

    def _add_credit(person_name: str, role_label: str, person_img: str = "", saavn_aid: str = "") -> None:
        name = _clean_text(person_name)
        if not name or name.lower() in {"unknown artist", "various artists", "soniq"}:
            return
        key = name.lower()
        if key not in credit_map:
            credit_map[key] = []
            order.append(name)
        if role_label and role_label not in credit_map[key]:
            credit_map[key].append(role_label)
        clean_img = _hi_res_saavn_img(person_img) if person_img else ""
        if clean_img and "default" not in clean_img.lower() and not img_map.get(key):
            img_map[key] = clean_img
        if saavn_aid and not aid_map.get(key):
            aid_map[key] = f"jsa_{saavn_aid}"

    # Seed main artists from the track display string first so order matches Spotify
    for part in re.split(r"[,&]|\b(?:feat\.?|ft\.?)\b", raw_artist, flags=re.IGNORECASE):
        part_clean = part.strip()
        if part_clean:
            _add_credit(part_clean, "Main Artist")

    label_text = ""
    copyright_text = ""
    album_text = _clean_text((track or {}).get("album") or "")
    year_text = str((track or {}).get("year") or "").strip()
    language_text = _clean_text((track or {}).get("language") or "")
    release_date_text = ""
    trivia_text = ""
    starring_list: List[str] = []
    play_count_val = 0
    if item:
        mi = item.get("more_info") or {}
        label_text = _clean_text(mi.get("label") or "")
        copyright_text = _clean_text(mi.get("copyright_text") or "")
        album_text = _clean_text(mi.get("album") or album_text)
        year_text = str(mi.get("year") or item.get("year") or year_text).strip()
        language_text = _clean_text(item.get("language") or mi.get("language") or language_text)
        release_date_text = str(mi.get("release_date") or "").strip()
        try:
            play_count_val = int(float(item.get("play_count") or mi.get("play_count") or 0))
        except (TypeError, ValueError):
            play_count_val = 0
        raw_trivia = mi.get("trivia")
        if isinstance(raw_trivia, dict):
            trivia_text = _clean_text(raw_trivia.get("text") or raw_trivia.get("trivia") or raw_trivia.get("title") or "")
        elif isinstance(raw_trivia, list):
            trivia_text = _clean_text(" ".join(_clean_text(x) for x in raw_trivia if x))
        else:
            trivia_text = _clean_text(raw_trivia or "")
        if trivia_text.lower() in {"", "null", "none", "[]"}:
            trivia_text = ""
        amap = mi.get("artistMap") or {}

        for pa in amap.get("primary_artists") or []:
            if isinstance(pa, dict):
                _add_credit(pa.get("name") or "", "Main Artist", pa.get("image") or "", str(pa.get("id") or "").strip())
        for fa in amap.get("featured_artists") or []:
            if isinstance(fa, dict):
                _add_credit(fa.get("name") or "", "Featured Artist", fa.get("image") or "", str(fa.get("id") or "").strip())
        for art_entry in amap.get("artists") or []:
            if not isinstance(art_entry, dict):
                continue
            raw_role = str(art_entry.get("role") or "").strip().lower()
            if raw_role in {"starring", "actor", "actress"}:
                aname = _clean_text(art_entry.get("name") or "")
                if aname and aname not in starring_list:
                    starring_list.append(aname)
                continue
            mapped = _ROLE_LABELS.get(raw_role)
            if mapped:
                _add_credit(art_entry.get("name") or "", mapped, art_entry.get("image") or "", str(art_entry.get("id") or "").strip())

        for field, role_lbl in (("singers", "Vocalist"), ("music", "Composer"), ("lyricist", "Lyricist")):
            raw_val = _clean_text(mi.get(field) or "")
            for piece in re.split(r"[,&]", raw_val):
                if piece.strip():
                    _add_credit(piece.strip(), role_lbl)

    credits_list = []
    for name in order:
        key = name.lower()
        roles = credit_map.get(key) or ["Artist"]
        credits_list.append({
            "name": name,
            "roles": roles,
            "img": img_map.get(key) or "",
            "artistId": aid_map.get(key) or "",
        })

    return {
        "credits": credits_list,
        "label": label_text,
        "copyright": copyright_text,
        "album": album_text,
        "year": year_text,
        "language": language_text.title() if language_text else "",
        "releaseDate": release_date_text,
        "trivia": trivia_text,
        "starring": starring_list[:4],
        "playCount": play_count_val,
    }
