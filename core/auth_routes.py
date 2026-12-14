"""Authentication endpoints backed by MongoDB, bcrypt, and rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone

import bcrypt
from flask import Blueprint, current_app, jsonify, make_response, request, session
from pymongo.errors import DuplicateKeyError

from core.db import get_db
from core.device_guard import is_desktop_request
from utils.email_utils import (
    send_login_2fa_email,
    send_password_reset_link_email,
    send_verification_email,
)

auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_CODE_RE = re.compile(r"^\d{6}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_signup_lock = threading.Lock()
_DUMMY_BCRYPT_HASH = bcrypt.hashpw(b"spotify-pro-timing-mitigation", bcrypt.gensalt())

_OTP_TTL_SEC = 600
_OTP_RESEND_COOLDOWN_SEC = 30
_OTP_MAX_ATTEMPTS = 5
_RESET_TOKEN_TTL_SEC = 900


class _SlidingWindowLimiter:
    """Thread-safe in-memory sliding-window rate limiter for auth endpoints."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def _evict_stale(self, now: float) -> None:
        if len(self._hits) <= 2000:
            return
        max_cutoff = now - 3600
        stale = [k for k, b in self._hits.items() if not b or b[-1] <= max_cutoff]
        for k in stale:
            self._hits.pop(k, None)

    def check_and_record(self, key: str, limit: int, window_sec: int) -> int:
        """Record an attempt; return 0 if allowed or remaining retry seconds."""
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            self._evict_stale(now)
            bucket = self._hits[key]
            self._prune(bucket, cutoff)
            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(bucket[0] + window_sec - now))
                return retry_after
            bucket.append(now)
            return 0

    def is_limited(self, key: str, limit: int, window_sec: int) -> int:
        """Return remaining retry seconds without recording an attempt."""
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            bucket = self._hits[key]
            self._prune(bucket, cutoff)
            if not bucket:
                self._hits.pop(key, None)
                return 0
            if len(bucket) >= limit:
                return max(1, math.ceil(bucket[0] + window_sec - now))
            return 0

    def record(self, key: str, window_sec: int) -> None:
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            bucket = self._hits[key]
            self._prune(bucket, cutoff)
            bucket.append(now)

    def clear(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


_limiter = _SlidingWindowLimiter()


def _client_ip() -> str:
    return (request.remote_addr or "unknown").strip() or "unknown"


def _rate_limit_response(retry_after: int, message: str):
    resp = make_response(jsonify({"error": message, "retryAfter": retry_after}), 429)
    resp.headers["Retry-After"] = str(retry_after)
    return resp


def _desktop_block_response(action: str):
    msg = (
        "Create your account on your phone. Desktop browsers cannot register accounts."
        if action == "signup"
        else "Log in on your phone. Desktop browsers cannot sign in here."
    )
    return jsonify({"error": msg, "desktopBlocked": True}), 403


def current_user_id() -> str:
    """Return the signed-in user id from session, or 'guest' for anonymous listening."""
    uid = session.get("user_id")
    if isinstance(uid, str) and uid and uid != "guest":
        return uid
    return "guest"


def _is_email_verified(user_doc: dict) -> bool:
    return bool((user_doc or {}).get("emailVerified", False))


def _public_user(user_doc: dict) -> dict:
    return {
        "id": user_doc["id"],
        "name": user_doc.get("name", "Listener"),
        "firstName": user_doc.get("firstName", ""),
        "lastName": user_doc.get("lastName", ""),
        "email": user_doc.get("email", ""),
        "emailVerified": _is_email_verified(user_doc),
    }


def _establish_session(user_doc: dict, remember_me: bool, tfa_verified: bool = False) -> None:
    session.clear()
    session["user_id"] = user_doc["id"]
    session["sv"] = int(user_doc.get("sessionVersion") or 1)
    session["issued_at"] = int(time.time())
    session["tfa_verified"] = bool(tfa_verified)
    session.permanent = bool(remember_me)


def _hash_secret(raw_value: str, scope: str) -> str:
    key = (current_app.secret_key or "spotify-pro-secret").encode("utf-8")
    return hmac.new(key, f"{scope}:{raw_value}".encode("utf-8"), hashlib.sha256).hexdigest()


def _generate_otp_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _active_challenge_meta(user_doc: dict, prefix: str) -> tuple[bool, int]:
    now = time.time()
    code_hash = str(user_doc.get(f"{prefix}CodeHash") or "")
    expires_at = float(user_doc.get(f"{prefix}ExpiresAt") or 0)
    sent_at = float(user_doc.get(f"{prefix}SentAt") or 0)
    has_active = bool(code_hash and expires_at > now)
    resend_after = max(0, math.ceil(_OTP_RESEND_COOLDOWN_SEC - (now - sent_at))) if has_active and sent_at else 0
    return has_active, resend_after


def verification_status_for_user(user_doc: dict) -> dict:
    """Return required security step ('email', '2fa', or None) and challenge metadata."""
    email_verified = _is_email_verified(user_doc)
    tfa_verified = session.get("tfa_verified") is True
    if not email_verified:
        has_active, resend_after = _active_challenge_meta(user_doc, "emailVerification")
        return {
            "required": "email",
            "emailVerified": False,
            "twoFactorVerified": False,
            "hasActiveChallenge": has_active,
            "resendAfter": resend_after,
        }
    if not tfa_verified:
        has_active, resend_after = _active_challenge_meta(user_doc, "twoFactor")
        return {
            "required": "2fa",
            "emailVerified": True,
            "twoFactorVerified": False,
            "hasActiveChallenge": has_active,
            "resendAfter": resend_after,
        }
    return {
        "required": None,
        "emailVerified": True,
        "twoFactorVerified": True,
        "hasActiveChallenge": False,
        "resendAfter": 0,
    }


def _issue_otp_challenge(db, user_doc: dict, prefix: str, sender_fn, enforce_cooldown: bool = True) -> tuple[bool, int, bool]:
    """Generate and email a 6-digit OTP code. Returns (sent, resend_after, rate_limited)."""
    has_active, resend_after = _active_challenge_meta(user_doc, prefix)
    if enforce_cooldown and has_active and resend_after > 0:
        return False, resend_after, True

    code = _generate_otp_code()
    now = time.time()
    uid = user_doc["id"]
    code_hash = _hash_secret(code, f"{prefix}:{uid}")
    db["users"].update_one(
        {"id": uid},
        {
            "$set": {
                f"{prefix}CodeHash": code_hash,
                f"{prefix}ExpiresAt": now + _OTP_TTL_SEC,
                f"{prefix}Attempts": 0,
                f"{prefix}SentAt": now,
            }
        },
    )
    user_doc[f"{prefix}CodeHash"] = code_hash
    user_doc[f"{prefix}ExpiresAt"] = now + _OTP_TTL_SEC
    user_doc[f"{prefix}Attempts"] = 0
    user_doc[f"{prefix}SentAt"] = now

    sent = bool(sender_fn(user_doc["email"], code))
    return sent, _OTP_RESEND_COOLDOWN_SEC, False


def _load_session_user(db) -> dict | None:
    uid = current_user_id()
    if uid == "guest":
        return None
    user_doc = db["users"].find_one({"id": uid}, {"_id": 0})
    if not user_doc or int(session.get("sv") or 1) != int(user_doc.get("sessionVersion") or 1):
        session.clear()
        return None
    return user_doc


@auth_bp.post("/signup")
def signup():
    if is_desktop_request(request):
        return _desktop_block_response("signup")

    ip = _client_ip()
    retry_after = _limiter.check_and_record(f"signup:ip:{ip}", limit=8, window_sec=3600)
    if retry_after:
        return _rate_limit_response(retry_after, "Too many sign-up attempts. Please try again later.")

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "A JSON request body is required."}), 400

    email_value = payload.get("email")
    first_name_value = payload.get("firstName")
    last_name_value = payload.get("lastName")
    password = payload.get("password")
    if not all(isinstance(value, str) for value in (email_value, first_name_value, last_name_value, password)):
        return jsonify({"error": "All account fields must be strings."}), 400

    email = email_value.strip().lower()
    first_name = first_name_value.strip()
    last_name = last_name_value.strip()
    if (
        _CONTROL_CHARS_RE.search(email)
        or _CONTROL_CHARS_RE.search(first_name)
        or _CONTROL_CHARS_RE.search(last_name)
        or "\x00" in password
    ):
        return jsonify({"error": "Invalid characters in account fields."}), 400

    password_bytes = password.encode("utf-8")

    if not _EMAIL_RE.fullmatch(email) or len(email) > 254:
        return jsonify({"error": "Valid email address is required."}), 400
    if not first_name or not last_name or len(first_name) > 80 or len(last_name) > 80:
        return jsonify({"error": "First name and last name are required."}), 400
    has_letter = re.search(r"[A-Za-z]", password) is not None
    has_number_or_special = any(character.isdigit() or not character.isalnum() for character in password)
    if len(password) < 8 or not has_letter or not has_number_or_special or len(password_bytes) > 72:
        return jsonify({"error": "Password must be 8–72 bytes and include a letter and a number or symbol."}), 400

    db = get_db()
    pw_hash = bcrypt.hashpw(password_bytes, bcrypt.gensalt(rounds=12)).decode("utf-8")
    user_id = "usr_" + uuid.uuid4().hex[:16]
    full_name = f"{first_name} {last_name}".strip()
    now_iso = datetime.now(timezone.utc).isoformat()

    user_doc = {
        "id": user_id,
        "email": email,
        "firstName": first_name,
        "lastName": last_name,
        "name": full_name,
        "passwordHash": pw_hash,
        "emailVerified": False,
        "sessionVersion": 1,
        "likedTrackIds": [],
        "followedArtistIds": [],
        "createdAt": now_iso,
        "lastLoginAt": now_iso,
    }
    with _signup_lock:
        existing = db["users"].find_one({"email": email}, {"_id": 0})
        if existing:
            return jsonify({"error": "An account with this email already exists."}), 409
        try:
            db["users"].insert_one(user_doc)
        except DuplicateKeyError:
            return jsonify({"error": "An account with this email already exists."}), 409

    _establish_session(user_doc, remember_me=True, tfa_verified=True)
    sent, resend_after, _ = _issue_otp_challenge(
        db, user_doc, "emailVerification", send_verification_email, enforce_cooldown=False
    )
    return jsonify({
        "user": _public_user(user_doc),
        "verificationRequired": "email",
        "emailSent": sent,
        "resendAfter": resend_after if sent else 0,
    }), 201


@auth_bp.post("/login")
def login():
    if is_desktop_request(request):
        return _desktop_block_response("login")

    ip = _client_ip()
    ip_retry = _limiter.check_and_record(f"login:ip:{ip}", limit=20, window_sec=900)
    if ip_retry:
        return _rate_limit_response(ip_retry, "Too many login attempts. Please wait a few minutes and try again.")

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "A JSON request body is required."}), 400

    email_value = payload.get("email")
    password = payload.get("password")
    if not isinstance(email_value, str) or not isinstance(password, str):
        return jsonify({"error": "Email and password are required."}), 400

    email = email_value.strip().lower()
    if not email or not password or len(email) > 254 or _CONTROL_CHARS_RE.search(email) or "\x00" in password:
        return jsonify({"error": "Email and password are required."}), 400

    fail_key = f"login:fail:{ip}:{email}"
    acct_retry = _limiter.is_limited(fail_key, limit=6, window_sec=900)
    if acct_retry:
        return _rate_limit_response(acct_retry, "Too many failed login attempts for this account. Please try again later.")

    db = get_db()
    user_doc = db["users"].find_one({"email": email}, {"_id": 0})
    password_bytes = password.encode("utf-8")

    if not user_doc or user_doc.get("id") == "guest":
        # Perform dummy bcrypt check so response timing does not leak account existence.
        bcrypt.checkpw(password_bytes[:72], _DUMMY_BCRYPT_HASH)
        _limiter.record(fail_key, window_sec=900)
        return jsonify({"error": "Invalid email or password."}), 401

    stored_hash = user_doc.get("passwordHash", "")
    try:
        password_matches = (
            isinstance(stored_hash, str)
            and bool(stored_hash)
            and len(password_bytes) <= 72
            and bcrypt.checkpw(password_bytes, stored_hash.encode("utf-8"))
        )
    except (ValueError, TypeError):
        password_matches = False

    if not password_matches:
        _limiter.record(fail_key, window_sec=900)
        return jsonify({"error": "Invalid email or password."}), 401

    _limiter.clear(fail_key)
    db["users"].update_one(
        {"id": user_doc["id"]},
        {"$set": {"lastLoginAt": datetime.now(timezone.utc).isoformat()}},
    )
    remember_raw = payload.get("rememberMe", True)
    remember_me = remember_raw is True
    _establish_session(user_doc, remember_me=remember_me, tfa_verified=False)

    if not _is_email_verified(user_doc):
        sent, resend_after, _ = _issue_otp_challenge(
            db, user_doc, "emailVerification", send_verification_email, enforce_cooldown=False
        )
        req_mode = "email"
    else:
        sent, resend_after, _ = _issue_otp_challenge(
            db, user_doc, "twoFactor", send_login_2fa_email, enforce_cooldown=False
        )
        req_mode = "2fa"

    return jsonify({
        "user": _public_user(user_doc),
        "verificationRequired": req_mode,
        "emailSent": sent,
        "resendAfter": resend_after if sent else 0,
    }), 200


@auth_bp.post("/logout")
def logout():
    session.clear()
    return jsonify({"ok": True}), 200


@auth_bp.get("/me")
def me():
    db = get_db()
    user_doc = _load_session_user(db)
    if not user_doc:
        return jsonify({"authenticated": False, "user": None}), 200
    status = verification_status_for_user(user_doc)
    return jsonify({
        "authenticated": True,
        "emailVerified": status["emailVerified"],
        "twoFactorVerified": status["twoFactorVerified"],
        "verificationRequired": status["required"],
        "hasActiveChallenge": status["hasActiveChallenge"],
        "resendAfter": status["resendAfter"],
        "user": _public_user(user_doc),
    }), 200


@auth_bp.post("/verify-email")
def verify_email():
    ip = _client_ip()
    ip_retry = _limiter.check_and_record(f"verify_email:ip:{ip}", limit=25, window_sec=900)
    if ip_retry:
        return _rate_limit_response(ip_retry, "Too many verification attempts. Please wait and try again.")

    db = get_db()
    user_doc = _load_session_user(db)
    if not user_doc:
        return jsonify({"error": "Authentication required."}), 401

    if _is_email_verified(user_doc):
        session["tfa_verified"] = True
        return jsonify({"ok": True, "user": _public_user(user_doc)}), 200

    payload = request.get_json(silent=True) or {}
    code = str(payload.get("code") or "").strip()
    if not _CODE_RE.fullmatch(code):
        return jsonify({"error": "Please enter the 6-digit verification code sent to your email."}), 400

    now = time.time()
    stored_hash = str(user_doc.get("emailVerificationCodeHash") or "")
    expires_at = float(user_doc.get("emailVerificationExpiresAt") or 0)
    if not stored_hash or expires_at < now:
        return jsonify({"error": "Your verification code has expired. Tap Resend code to receive a new one."}), 400

    expected_hash = _hash_secret(code, f"emailVerification:{user_doc['id']}")
    if not hmac.compare_digest(stored_hash, expected_hash):
        attempts = int(user_doc.get("emailVerificationAttempts") or 0) + 1
        if attempts >= _OTP_MAX_ATTEMPTS:
            db["users"].update_one(
                {"id": user_doc["id"]},
                {"$set": {"emailVerificationCodeHash": "", "emailVerificationExpiresAt": 0, "emailVerificationAttempts": 0}},
            )
            return jsonify({"error": "Too many incorrect attempts. Tap Resend code for a new code.", "codeCleared": True}), 400
        db["users"].update_one({"id": user_doc["id"]}, {"$set": {"emailVerificationAttempts": attempts}})
        remaining = _OTP_MAX_ATTEMPTS - attempts
        return jsonify({"error": f"Invalid verification code. {remaining} attempts remaining.", "attemptsRemaining": remaining}), 400

    now_iso = datetime.now(timezone.utc).isoformat()
    db["users"].update_one(
        {"id": user_doc["id"]},
        {
            "$set": {
                "emailVerified": True,
                "emailVerifiedAt": now_iso,
                "emailVerificationCodeHash": "",
                "emailVerificationExpiresAt": 0,
                "emailVerificationAttempts": 0,
            }
        },
    )
    user_doc["emailVerified"] = True
    session["tfa_verified"] = True
    return jsonify({"ok": True, "user": _public_user(user_doc)}), 200


@auth_bp.post("/resend-verification")
def resend_verification():
    ip = _client_ip()
    ip_retry = _limiter.check_and_record(f"resend_email:ip:{ip}", limit=15, window_sec=900)
    if ip_retry:
        return _rate_limit_response(ip_retry, "Too many code requests. Please wait a few minutes.")

    db = get_db()
    user_doc = _load_session_user(db)
    if not user_doc:
        return jsonify({"error": "Authentication required."}), 401

    if _is_email_verified(user_doc):
        return jsonify({"ok": True, "alreadyVerified": True, "user": _public_user(user_doc)}), 200

    sent, resend_after, limited = _issue_otp_challenge(
        db, user_doc, "emailVerification", send_verification_email, enforce_cooldown=True
    )
    if limited:
        return _rate_limit_response(resend_after, f"Please wait {resend_after}s before requesting another code.")
    if not sent:
        return jsonify({"error": "Unable to send verification email right now. Please try again shortly."}), 502
    return jsonify({"ok": True, "emailSent": True, "resendAfter": resend_after}), 200


@auth_bp.post("/verify-2fa")
def verify_2fa():
    ip = _client_ip()
    ip_retry = _limiter.check_and_record(f"verify_2fa:ip:{ip}", limit=25, window_sec=900)
    if ip_retry:
        return _rate_limit_response(ip_retry, "Too many 2FA attempts. Please wait and try again.")

    db = get_db()
    user_doc = _load_session_user(db)
    if not user_doc:
        return jsonify({"error": "Session expired. Please log in again.", "loggedOut": True}), 401

    if session.get("tfa_verified") is True:
        return jsonify({"ok": True, "user": _public_user(user_doc)}), 200

    payload = request.get_json(silent=True) or {}
    code = str(payload.get("code") or "").strip()
    if not _CODE_RE.fullmatch(code):
        return jsonify({"error": "Please enter the 6-digit authentication code sent to your email."}), 400

    now = time.time()
    stored_hash = str(user_doc.get("twoFactorCodeHash") or "")
    expires_at = float(user_doc.get("twoFactorExpiresAt") or 0)
    if not stored_hash or expires_at < now:
        return jsonify({"error": "Your 2FA code has expired. Tap Resend code to receive a new one."}), 400

    expected_hash = _hash_secret(code, f"twoFactor:{user_doc['id']}")
    if not hmac.compare_digest(stored_hash, expected_hash):
        attempts = int(user_doc.get("twoFactorAttempts") or 0) + 1
        if attempts >= _OTP_MAX_ATTEMPTS:
            db["users"].update_one(
                {"id": user_doc["id"]},
                {"$set": {"twoFactorCodeHash": "", "twoFactorExpiresAt": 0, "twoFactorAttempts": 0}},
            )
            session.clear()
            return jsonify({
                "error": "Too many invalid 2FA attempts. You have been logged out.",
                "loggedOut": True,
            }), 401
        db["users"].update_one({"id": user_doc["id"]}, {"$set": {"twoFactorAttempts": attempts}})
        remaining = _OTP_MAX_ATTEMPTS - attempts
        return jsonify({"error": f"Invalid 2FA code. {remaining} attempts remaining.", "attemptsRemaining": remaining}), 400

    db["users"].update_one(
        {"id": user_doc["id"]},
        {"$set": {"twoFactorCodeHash": "", "twoFactorExpiresAt": 0, "twoFactorAttempts": 0}},
    )
    session["tfa_verified"] = True
    return jsonify({"ok": True, "user": _public_user(user_doc)}), 200


@auth_bp.post("/resend-2fa")
def resend_2fa():
    ip = _client_ip()
    ip_retry = _limiter.check_and_record(f"resend_2fa:ip:{ip}", limit=15, window_sec=900)
    if ip_retry:
        return _rate_limit_response(ip_retry, "Too many 2FA code requests. Please wait a few minutes.")

    db = get_db()
    user_doc = _load_session_user(db)
    if not user_doc:
        return jsonify({"error": "Session expired. Please log in again.", "loggedOut": True}), 401

    if session.get("tfa_verified") is True:
        return jsonify({"ok": True, "alreadyVerified": True, "user": _public_user(user_doc)}), 200

    sent, resend_after, limited = _issue_otp_challenge(
        db, user_doc, "twoFactor", send_login_2fa_email, enforce_cooldown=True
    )
    if limited:
        return _rate_limit_response(resend_after, f"Please wait {resend_after}s before requesting another code.")
    if not sent:
        return jsonify({"error": "Unable to send 2FA code right now. Please try again shortly."}), 502
    return jsonify({"ok": True, "emailSent": True, "resendAfter": resend_after}), 200


@auth_bp.post("/forgot-password")
def forgot_password():
    ip = _client_ip()
    ip_retry = _limiter.check_and_record(f"forgot:ip:{ip}", limit=10, window_sec=3600)
    if ip_retry:
        return _rate_limit_response(ip_retry, "Too many password reset requests. Please try again later.")

    payload = request.get_json(silent=True) or {}
    email_value = payload.get("email")
    if not isinstance(email_value, str):
        return jsonify({"error": "A valid email address is required."}), 400
    email = email_value.strip().lower()
    if not _EMAIL_RE.fullmatch(email) or len(email) > 254 or _CONTROL_CHARS_RE.search(email):
        return jsonify({"error": "A valid email address is required."}), 400

    acct_retry = _limiter.check_and_record(f"forgot:acct:{ip}:{email}", limit=4, window_sec=900)
    if acct_retry:
        return _rate_limit_response(acct_retry, "Please wait a few minutes before requesting another reset link.")

    db = get_db()
    user_doc = db["users"].find_one({"email": email}, {"_id": 0})
    if user_doc and user_doc.get("id") != "guest":
        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_secret(raw_token, "reset")
        now = time.time()
        db["users"].update_one(
            {"id": user_doc["id"]},
            {
                "$set": {
                    "passwordResetTokenHash": token_hash,
                    "passwordResetExpiresAt": now + _RESET_TOKEN_TTL_SEC,
                    "passwordResetSentAt": now,
                }
            },
        )
        base_url = (os.getenv("APP_BASE_URL") or request.url_root).strip().rstrip("/")
        reset_url = f"{base_url}/password-reset.html?token={raw_token}"
        send_password_reset_link_email(
            user_doc["email"],
            reset_url,
            user_doc.get("firstName") or user_doc.get("name") or "",
        )

    return jsonify({
        "ok": True,
        "message": "If an account exists for that email address, we've sent a password reset link.",
    }), 200


@auth_bp.get("/reset-password/validate")
def validate_reset_token():
    token = (request.args.get("token") or "").strip()
    if not token or len(token) > 256:
        return jsonify({"valid": False, "error": "This password reset link is invalid or has expired."}), 400

    db = get_db()
    token_hash = _hash_secret(token, "reset")
    user_doc = db["users"].find_one({"passwordResetTokenHash": token_hash}, {"_id": 0})
    if not user_doc or float(user_doc.get("passwordResetExpiresAt") or 0) < time.time():
        return jsonify({"valid": False, "error": "This password reset link is invalid or has expired."}), 400

    return jsonify({
        "valid": True,
        "name": user_doc.get("firstName") or user_doc.get("name") or "Listener",
        "email": user_doc.get("email", ""),
    }), 200


@auth_bp.post("/reset-password")
def reset_password():
    ip = _client_ip()
    ip_retry = _limiter.check_and_record(f"reset_pw:ip:{ip}", limit=15, window_sec=900)
    if ip_retry:
        return _rate_limit_response(ip_retry, "Too many reset attempts. Please wait and try again.")

    payload = request.get_json(silent=True) or {}
    token = str(payload.get("token") or "").strip()
    password = payload.get("password")
    if not token or not isinstance(password, str) or "\x00" in password:
        return jsonify({"error": "Invalid password reset request."}), 400

    password_bytes = password.encode("utf-8")
    has_letter = re.search(r"[A-Za-z]", password) is not None
    has_number_or_special = any(character.isdigit() or not character.isalnum() for character in password)
    if len(password) < 8 or not has_letter or not has_number_or_special or len(password_bytes) > 72:
        return jsonify({"error": "Password must be 8–72 bytes and include a letter and a number or symbol."}), 400

    db = get_db()
    token_hash = _hash_secret(token, "reset")
    user_doc = db["users"].find_one({"passwordResetTokenHash": token_hash}, {"_id": 0})
    if not user_doc or user_doc.get("id") == "guest" or float(user_doc.get("passwordResetExpiresAt") or 0) < time.time():
        return jsonify({"error": "This password reset link is invalid or has expired."}), 400

    pw_hash = bcrypt.hashpw(password_bytes, bcrypt.gensalt(rounds=12)).decode("utf-8")
    now_iso = datetime.now(timezone.utc).isoformat()
    db["users"].update_one(
        {"id": user_doc["id"]},
        {
            "$set": {
                "passwordHash": pw_hash,
                "passwordResetTokenHash": "",
                "passwordResetExpiresAt": 0,
                "passwordUpdatedAt": now_iso,
            },
            "$inc": {"sessionVersion": 1},
        },
    )
    session.clear()
    return jsonify({
        "ok": True,
        "name": user_doc.get("firstName") or user_doc.get("name") or "Listener",
        "message": "Your password has been updated successfully.",
    }), 200
