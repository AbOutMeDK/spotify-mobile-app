"""MongoDB connection and resilient JSON fallback store."""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.errors import PyMongoError

BASE_DIR = Path(__file__).resolve().parent.parent
LOCAL_STORE_PATH = BASE_DIR / "core" / "local_db.json"

_LEGACY_TRACK_IDS = [f"t{i}" for i in range(1, 13)]
_LEGACY_ARTIST_IDS = ["artist-weeknd", "artist-hanumankind", "artist-shilpa", "artist-karan"]
_LEGACY_PLAYLIST_IDS = ["daily-mix-1", "rap-91", "indie-india", "top-global", "late-night"]


# ---------------------------------------------------------------------------
# Lightweight Mongo-compatible local JSON fallback when mongod is stopped
# ---------------------------------------------------------------------------
class _LocalCursor:
    def __init__(self, docs: List[Dict[str, Any]]):
        self._docs = docs

    def sort(self, key: str, direction: int = 1) -> "_LocalCursor":
        self._docs.sort(key=lambda d: str(d.get(key, "")), reverse=(direction < 0))
        return self

    def limit(self, n: int) -> "_LocalCursor":
        self._docs = self._docs[:n]
        return self

    def __iter__(self):
        return iter(copy.deepcopy(self._docs))


def _match_filter(doc: Dict[str, Any], filt: Optional[Dict[str, Any]]) -> bool:
    if not filt:
        return True
    for key, cond in filt.items():
        if key == "$or":
            if not any(_match_filter(doc, sub) for sub in cond):
                return False
            continue
        val = doc.get(key)
        if isinstance(cond, dict):
            if "$regex" in cond:
                flags = re.IGNORECASE if "i" in cond.get("$options", "") else 0
                if not re.search(cond["$regex"], str(val or ""), flags):
                    return False
            elif "$in" in cond:
                if val not in cond["$in"]:
                    return False
        elif val != cond:
            return False
    return True


class _LocalCollection:
    def __init__(self, store: "_LocalDatabase", name: str):
        self._store = store
        self._name = name

    def create_index(self, *args, **kwargs):
        return None

    def count_documents(self, filt: Optional[Dict[str, Any]] = None) -> int:
        with self._store.lock:
            docs = self._store.data.setdefault(self._name, [])
            return sum(1 for d in docs if _match_filter(d, filt))

    def find(self, filt: Optional[Dict[str, Any]] = None, projection: Optional[Dict[str, int]] = None) -> _LocalCursor:
        with self._store.lock:
            docs = self._store.data.setdefault(self._name, [])
            matched = []
            for d in docs:
                if _match_filter(d, filt):
                    item = copy.deepcopy(d)
                    if projection and projection.get("_id") == 0:
                        item.pop("_id", None)
                    matched.append(item)
            return _LocalCursor(matched)

    def find_one(self, filt: Optional[Dict[str, Any]] = None, projection: Optional[Dict[str, int]] = None) -> Optional[Dict[str, Any]]:
        for doc in self.find(filt, projection):
            return doc
        return None

    def insert_one(self, doc: Dict[str, Any]):
        with self._store.lock:
            docs = self._store.data.setdefault(self._name, [])
            item = copy.deepcopy(doc)
            item.setdefault("_id", uuid.uuid4().hex)
            docs.append(item)
            self._store.save()
            return type("InsertRes", (), {"inserted_id": item["_id"]})()

    def insert_many(self, new_docs: List[Dict[str, Any]]):
        with self._store.lock:
            docs = self._store.data.setdefault(self._name, [])
            for doc in new_docs:
                item = copy.deepcopy(doc)
                item.setdefault("_id", uuid.uuid4().hex)
                docs.append(item)
            self._store.save()

    def update_one(self, filt: Dict[str, Any], update: Dict[str, Any], upsert: bool = False):
        with self._store.lock:
            docs = self._store.data.setdefault(self._name, [])
            target = None
            inserted = False
            for d in docs:
                if _match_filter(d, filt):
                    target = d
                    break
            if target is None and upsert:
                target = copy.deepcopy(filt)
                target.setdefault("_id", uuid.uuid4().hex)
                docs.append(target)
                inserted = True
            if target is not None:
                if inserted and "$setOnInsert" in update:
                    for k, v in update["$setOnInsert"].items():
                        target[k] = copy.deepcopy(v)
                if "$set" in update:
                    for k, v in update["$set"].items():
                        target[k] = copy.deepcopy(v)
                if "$addToSet" in update:
                    for k, v in update["$addToSet"].items():
                        arr = target.setdefault(k, [])
                        vals = v.get("$each", []) if isinstance(v, dict) and "$each" in v else [v]
                        for item in vals:
                            if item not in arr:
                                arr.append(item)
                if "$pull" in update:
                    for k, v in update["$pull"].items():
                        arr = target.setdefault(k, [])
                        target[k] = [x for x in arr if x != v]
                if "$inc" in update:
                    for k, v in update["$inc"].items():
                        target[k] = (target.get(k) or 0) + v
                self._store.save()
                return type("UpdateRes", (), {"matched_count": 0 if inserted else 1, "modified_count": 1})()
            return type("UpdateRes", (), {"matched_count": 0, "modified_count": 0})()

    def delete_one(self, filt: Dict[str, Any]):
        with self._store.lock:
            docs = self._store.data.setdefault(self._name, [])
            for idx, d in enumerate(docs):
                if _match_filter(d, filt):
                    docs.pop(idx)
                    self._store.save()
                    return type("DelRes", (), {"deleted_count": 1})()
            return type("DelRes", (), {"deleted_count": 0})()

    def delete_many(self, filt: Dict[str, Any]):
        with self._store.lock:
            docs = self._store.data.setdefault(self._name, [])
            kept = [d for d in docs if not _match_filter(d, filt)]
            deleted = len(docs) - len(kept)
            if deleted:
                self._store.data[self._name] = kept
                self._store.save()
            return type("DelRes", (), {"deleted_count": deleted})()


class _LocalDatabase:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self._defer_depth = 0
        self._dirty = False
        self.data: Dict[str, List[Dict[str, Any]]] = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                self.data = {}

    def begin_batch(self):
        with self.lock:
            self._defer_depth += 1

    def end_batch(self):
        with self.lock:
            if self._defer_depth > 0:
                self._defer_depth -= 1
            if self._defer_depth == 0 and self._dirty:
                self._write_disk()

    def _write_disk(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, separators=(",", ":")), encoding="utf-8")
        self._dirty = False

    def save(self):
        with self.lock:
            if self._defer_depth > 0:
                self._dirty = True
                return
            self._write_disk()

    def __getitem__(self, name: str) -> _LocalCollection:
        return _LocalCollection(self, name)

    def drop_collection(self, name: str) -> None:
        with self.lock:
            if name in self.data:
                del self.data[name]
                self.save()


# ---------------------------------------------------------------------------
# Singleton Database Handle
# ---------------------------------------------------------------------------
_db = None
_db_mode = "uninitialized"


def get_db():
    global _db, _db_mode
    if _db is not None:
        return _db

    app_env = os.getenv("APP_ENV", "").strip().lower()
    debug_enabled = os.getenv("FLASK_DEBUG", "1").strip().lower() in {"1", "true", "yes"}
    on_heroku = bool(os.getenv("DYNO", "").strip())
    production = on_heroku or app_env in {"prod", "production"} or not debug_enabled
    mongo_uri = os.getenv("MONGO_URI")
    if not mongo_uri:
        if production:
            raise RuntimeError("MONGO_URI must be configured before hosting.")
        mongo_uri = "mongodb://localhost:27017"
    db_name = os.getenv("MONGO_DB_NAME", "Spotify")

    try:
        client = MongoClient(
            mongo_uri,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=10000,
            maxPoolSize=20,
            retryWrites=True,
        )
        client.admin.command("ping")
        _db = client[db_name]
        _db_mode = "mongodb"
    except PyMongoError as exc:
        if production:
            raise RuntimeError("MongoDB is required in production; verify MONGO_URI and connectivity.") from exc
        _db = _LocalDatabase(LOCAL_STORE_PATH)
        _db_mode = f"local-fallback ({LOCAL_STORE_PATH})"

    _ensure_indexes_and_clean_legacy_data(_db)
    return _db


def get_db_mode() -> str:
    if _db is None:
        get_db()
    return _db_mode


def _ensure_indexes_and_clean_legacy_data(db) -> None:
    db["users"].create_index([("id", ASCENDING)], unique=True)
    db["users"].create_index([("email", ASCENDING)], unique=True)
    db["tracks"].create_index([("id", ASCENDING)], unique=True)
    db["tracks"].create_index([("genre", ASCENDING)])
    db["artists"].create_index([("id", ASCENDING)], unique=True)
    db["playlists"].create_index([("id", ASCENDING)], unique=True)
    db["playlists"].create_index([("ownerId", ASCENDING)])
    db["history"].create_index([("userId", ASCENDING), ("lastPlayedAt", DESCENDING)])
    db["history"].create_index([("userId", ASCENDING), ("trackId", ASCENDING)], unique=True)
    db["playback"].create_index([("userId", ASCENDING)], unique=True)
    # Only run legacy cleanup scans if any legacy entries actually exist
    if db["tracks"].find_one({"$or": [{"id": {"$in": _LEGACY_TRACK_IDS}}, {"id": {"$regex": "^(yt_|it_)"}}]}, {"_id": 1}):
        db["tracks"].delete_many({"id": {"$in": _LEGACY_TRACK_IDS}})
        db["tracks"].delete_many({"id": {"$regex": "^(yt_|it_)"}})
    if db["artists"].find_one({"$or": [{"id": {"$in": _LEGACY_ARTIST_IDS}}, {"id": {"$regex": "^art_"}}]}, {"_id": 1}):
        db["artists"].delete_many({"id": {"$in": _LEGACY_ARTIST_IDS}})
        db["artists"].delete_many({"id": {"$regex": "^art_"}})
    if db["playlists"].find_one({"id": {"$in": _LEGACY_PLAYLIST_IDS}}, {"_id": 1}):
        db["playlists"].delete_many({"id": {"$in": _LEGACY_PLAYLIST_IDS}})
    if db["history"].find_one({"trackId": {"$regex": "^(yt_|it_)"}}, {"_id": 1}):
        db["history"].delete_many({"trackId": {"$regex": "^(yt_|it_)"}})
