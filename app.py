"""Main Flask application server for Spotify Pro."""

from __future__ import annotations

import gzip
import html
import os
import secrets
import struct
import zlib
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    g,
    jsonify,
    redirect,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix

from core.auth_routes import auth_bp, verification_status_for_user
from core.db import get_db, get_db_mode
from core.device_guard import is_desktop_request
from core.library_routes import library_bp
from core.player_routes import player_bp
from utils.music_catalog import FALLBACK_ART, get_memo_track

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

_MOBILE_GATE_COPY = {
    "login": {
        "PAGE_TITLE": "Log in on your phone",
        "HEADING": "Log in on your phone",
        "DESCRIPTION": "Scan with your phone\u2019s camera to log in securely.",
        "TARGET_PATH": "/login",
        "SWITCH_PROMPT": "Don\u2019t have an account?",
        "SWITCH_TEXT": "Sign up",
        "SWITCH_HREF": "/signup",
    },
    "signup": {
        "PAGE_TITLE": "Sign up on your phone",
        "HEADING": "Sign up on your phone",
        "DESCRIPTION": "Scan with your phone\u2019s camera to create your account.",
        "TARGET_PATH": "/signup",
        "SWITCH_PROMPT": "Already have an account?",
        "SWITCH_TEXT": "Log in",
        "SWITCH_HREF": "/login",
    },
}


def _is_production() -> bool:
    app_env = os.getenv("APP_ENV", "").strip().lower()
    debug_enabled = os.getenv("FLASK_DEBUG", "1").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    on_heroku = bool(os.getenv("DYNO", "").strip())
    return on_heroku or app_env in {"prod", "production"} or not debug_enabled


def _authenticated_user():
    if getattr(g, "auth_user_checked", False):
        return getattr(g, "auth_user", None)

    g.auth_user_checked = True
    user_id = session.get("user_id")
    if not isinstance(user_id, str) or not user_id or user_id == "guest":
        g.auth_user = None
        return None

    user = get_db()["users"].find_one({"id": user_id}, {"_id": 0})
    if not user or int(session.get("sv") or 1) != int(user.get("sessionVersion") or 1):
        session.clear()
        g.auth_user = None
        return None

    g.auth_user = user
    return user


def _serve_authenticated_dashboard():
    if not _authenticated_user():
        return redirect(url_for("serve_login"))

    response = send_from_directory(BASE_DIR / "user", "dashboard.html")
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _serve_mobile_only_gate(mode: str) -> Response:
    copy = _MOBILE_GATE_COPY["signup" if mode == "signup" else "login"]
    html_text = (BASE_DIR / "auth" / "mobile_only.html").read_text(encoding="utf-8")
    for key, value in copy.items():
        html_text = html_text.replace(f"{{{{{key}}}}}", html.escape(value))
    response = Response(html_text, mimetype="text/html")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "User-Agent, Sec-CH-UA-Mobile, Sec-CH-UA-Platform"
    return response


def _serve_dashboard_with_og(title: str, description: str, image: str) -> Response:
    html_text = (BASE_DIR / "user" / "dashboard.html").read_text(encoding="utf-8")
    og_tags = (
        f'<meta property="og:title" content="{html.escape(title)}" />\n'
        f'  <meta property="og:description" content="{html.escape(description)}" />\n'
        f'  <meta property="og:image" content="{html.escape(image or FALLBACK_ART)}" />\n'
        f'  <meta property="og:url" content="{html.escape(request.url)}" />\n'
        f'  <meta property="og:type" content="music.song" />\n'
        f'  <meta name="twitter:card" content="summary_large_image" />\n'
    )
    html_text = html_text.replace("</head>", f"  {og_tags}</head>", 1)
    response = Response(html_text, mimetype="text/html")
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _load_or_create_dev_secret() -> str:
    dev_key_path = BASE_DIR / "core" / ".dev_secret_key"
    try:
        if dev_key_path.exists():
            existing = dev_key_path.read_text(encoding="utf-8").strip()
            if len(existing) >= 32:
                return existing
        generated = secrets.token_urlsafe(48)
        dev_key_path.parent.mkdir(parents=True, exist_ok=True)
        dev_key_path.write_text(generated, encoding="utf-8")
        return generated
    except OSError:
        return secrets.token_urlsafe(48)


def create_app() -> Flask:
    app = Flask(__name__, static_folder=None)
    production = _is_production()
    secret_key = os.getenv("SECRET_KEY", "").strip()
    if len(secret_key) < 32 or secret_key == "change-this-secret-key-in-production":
        if production:
            raise RuntimeError(
                "Set SECRET_KEY to a random value of at least 32 characters before hosting."
            )
        secret_key = _load_or_create_dev_secret()

    secure_cookie = os.getenv(
        "SESSION_COOKIE_SECURE", "1" if production else "0"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
    }
    trust_proxy = os.getenv(
        "TRUST_PROXY", "1" if production else "0"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
    }

    app.secret_key = secret_key
    app.permanent_session_lifetime = timedelta(days=30)
    app.config.update(
        SESSION_COOKIE_NAME="spotify_pro_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=secure_cookie,
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=512 * 1024,
        DEBUG=not production,
    )

    if trust_proxy:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

    # Initialize DB indexes and clean legacy dummy entries
    get_db()

    # Register API blueprints
    app.register_blueprint(auth_bp)
    app.register_blueprint(library_bp)
    app.register_blueprint(player_bp)

    @app.before_request
    def protect_api_requests():
        if not request.path.startswith("/api/") or request.method == "OPTIONS":
            return None

        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            fetch_site = request.headers.get("Sec-Fetch-Site", "").lower()
            origin = request.headers.get("Origin")
            referer = request.headers.get("Referer")
            if fetch_site in {"cross-site", "same-site"}:
                return jsonify({"error": "Cross-origin requests are not allowed."}), 403
            if origin:
                parsed_origin = urlsplit(origin)
                if (
                    parsed_origin.scheme not in {"http", "https"}
                    or parsed_origin.netloc.casefold() != request.host.casefold()
                ):
                    return jsonify(
                        {"error": "Cross-origin requests are not allowed."}
                    ), 403
            elif referer:
                parsed_referer = urlsplit(referer)
                if (
                    parsed_referer.scheme not in {"http", "https"}
                    or parsed_referer.netloc.casefold() != request.host.casefold()
                ):
                    return jsonify(
                        {"error": "Cross-origin requests are not allowed."}
                    ), 403

        public_endpoints = {
            "auth.login",
            "auth.signup",
            "auth.logout",
            "auth.me",
            "auth.forgot_password",
            "auth.validate_reset_token",
            "auth.reset_password",
            "health",
        }
        if request.endpoint in public_endpoints:
            return None
        user = _authenticated_user()
        if not user:
            return jsonify({"error": "Authentication required."}), 401

        verification_endpoints = {
            "auth.verify_email",
            "auth.resend_verification",
            "auth.verify_2fa",
            "auth.resend_2fa",
        }
        if request.endpoint not in verification_endpoints:
            v_status = verification_status_for_user(user)
            if v_status["required"]:
                msg = (
                    "Email verification required."
                    if v_status["required"] == "email"
                    else "Two-factor authentication required."
                )
                return jsonify({
                    "error": msg,
                    "verificationRequired": v_status["required"],
                    "hasActiveChallenge": v_status["hasActiveChallenge"],
                    "resendAfter": v_status["resendAfter"],
                    "user": {
                        "id": user["id"],
                        "name": user.get("name", "Listener"),
                        "email": user.get("email", ""),
                        "emailVerified": v_status["emailVerified"],
                    },
                }), 403
        return None

    @app.after_request
    def set_security_headers(response: Response) -> Response:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin"
        )
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if response.mimetype == "text/html":
            response.headers.setdefault(
                "Accept-CH",
                "Sec-CH-UA-Mobile, Sec-CH-UA-Platform, Sec-CH-UA-Model",
            )
        if production and request.is_secure:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if request.path in {
            "/login",
            "/auth/login.html",
            "/signup",
            "/auth/signup.html",
            "/api/auth/login",
            "/api/auth/signup",
        }:
            response.headers["Vary"] = (
                "User-Agent, Sec-CH-UA-Mobile, Sec-CH-UA-Platform"
            )

        compressible = {
            "text/html",
            "application/json",
            "application/javascript",
            "text/javascript",
            "application/manifest+json",
        }
        if (
            response.status_code == 200
            and response.mimetype in compressible
            and "Content-Encoding" not in response.headers
            and "gzip" in request.headers.get("Accept-Encoding", "").lower()
        ):
            response.direct_passthrough = False
            raw_body = response.get_data()
            if len(raw_body) >= 1024:
                compressed = gzip.compress(raw_body, compresslevel=5)
                if len(compressed) < len(raw_body):
                    response.set_data(compressed)
                    response.headers["Content-Encoding"] = "gzip"
                    response.headers["Content-Length"] = str(len(compressed))
                    vary_existing = response.headers.get("Vary")
                    if vary_existing:
                        if "Accept-Encoding" not in vary_existing:
                            response.headers["Vary"] = (
                                f"{vary_existing}, Accept-Encoding"
                            )
                    else:
                        response.headers["Vary"] = "Accept-Encoding"
        return response

    # ------------------------------------------------------------------
    # Frontend Page, Share Deep-Link & PWA Routes
    # ------------------------------------------------------------------
    @app.get("/")
    @app.get("/home.html")
    def serve_home():
        resp = send_from_directory(BASE_DIR, "home.html")
        resp.headers["Cache-Control"] = "public, max-age=300"
        return resp

    @app.get("/offline-shell")
    def serve_offline_shell():
        response = send_from_directory(BASE_DIR / "user", "dashboard.html")
        response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
        return response

    @app.get("/login")
    @app.get("/auth/login.html")
    def serve_login():
        if _authenticated_user():
            return redirect(url_for("serve_dashboard"))
        if is_desktop_request(request):
            return _serve_mobile_only_gate("login")
        response = send_from_directory(BASE_DIR / "auth", "login.html")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/signup")
    @app.get("/auth/signup.html")
    def serve_signup():
        if _authenticated_user():
            return redirect(url_for("serve_dashboard"))
        if is_desktop_request(request):
            return _serve_mobile_only_gate("signup")
        response = send_from_directory(BASE_DIR / "auth", "signup.html")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/password-reset.html")
    @app.get("/user/password-reset.html")
    def serve_password_reset():
        response = send_from_directory(BASE_DIR / "user", "password-reset.html")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/dashboard")
    @app.get("/user/dashboard.html")
    def serve_dashboard():
        return _serve_authenticated_dashboard()

    @app.get("/track/<track_id>")
    def share_track_route(track_id: str):
        if not _authenticated_user():
            return redirect(url_for("serve_login"))
        db = get_db()
        track = get_memo_track(track_id) or db["tracks"].find_one(
            {"id": track_id}, {"_id": 0}
        )
        if track:
            return _serve_dashboard_with_og(
                f"{track.get('title', 'Track')} — {track.get('artist', 'Spotify Pro')}",
                f"Listen to {track.get('title', 'this track')} by {track.get('artist', '')} ad-free on Spotify Pro.",
                track.get("art") or FALLBACK_ART,
            )
        return _serve_authenticated_dashboard()

    @app.get("/playlist/<playlist_id>")
    def share_playlist_route(playlist_id: str):
        if not _authenticated_user():
            return redirect(url_for("serve_login"))
        db = get_db()
        pl = db["playlists"].find_one({"id": playlist_id}, {"_id": 0})
        if pl:
            return _serve_dashboard_with_og(
                f"{pl.get('title', 'Playlist')} · Spotify Pro",
                pl.get("description") or "Listen to this playlist on Spotify Pro.",
                pl.get("art") or FALLBACK_ART,
            )
        return _serve_authenticated_dashboard()

    @app.get("/artist/<artist_id>")
    def share_artist_route(artist_id: str):
        if not _authenticated_user():
            return redirect(url_for("serve_login"))
        db = get_db()
        artist = db["artists"].find_one({"id": artist_id}, {"_id": 0})
        if artist:
            return _serve_dashboard_with_og(
                f"{artist.get('name', 'Artist')} · Spotify Pro",
                f"Top tracks, albums & bio for {artist.get('name', 'Artist')} on Spotify Pro.",
                artist.get("img") or FALLBACK_ART,
            )
        return _serve_authenticated_dashboard()

    _ICON_PNG_CACHE: dict[int, bytes] = {}

    def _build_pwa_icon_png(size: int) -> bytes:
        cached = _ICON_PNG_CACHE.get(size)
        if cached is not None:
            return cached
        cx = size * 0.5
        cy = size * 0.5
        outer_r = size * 0.39
        arc_specs = (
            (cy - size * 0.10, size * 0.44, size * 0.044, 0.34),
            (cy - size * 0.01, size * 0.36, size * 0.039, 0.33),
            (cy + size * 0.08, size * 0.28, size * 0.034, 0.31),
        )
        rows = bytearray()
        for y in range(size):
            rows.append(0)
            dy = y - cy
            for x in range(size):
                dx = x - cx
                d_center = (dx * dx + dy * dy) ** 0.5
                if d_center <= outer_r:
                    on_wave = False
                    for arc_y, rad, half_t, span in arc_specs:
                        # Sound wave arcs gently tilted ~-8 deg
                        rx = dx * 0.99 + dy * 0.14
                        ry = y - (arc_y + rad * 0.85)
                        dist_arc = abs((rx * rx + ry * ry) ** 0.5 - rad)
                        if ry < 0 and dist_arc <= half_t and abs(rx) <= rad * span:
                            on_wave = True
                            break
                    if on_wave:
                        rows.extend((18, 18, 18, 255))
                    else:
                        rows.extend((30, 215, 96, 255))
                else:
                    rows.extend((18, 18, 18, 255))

        def _chunk(tag: bytes, data: bytes) -> bytes:
            return (
                struct.pack("!I", len(data))
                + tag
                + data
                + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)
            )

        ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
        idat = zlib.compress(bytes(rows), level=6)
        png = (
            b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", idat)
            + _chunk(b"IEND", b"")
        )
        _ICON_PNG_CACHE[size] = png
        return png

    @app.get("/icon-<int:size>.png")
    def serve_pwa_icon(size: int):
        if size not in (192, 512):
            return Response(status=404)
        return Response(
            _build_pwa_icon_png(size),
            mimetype="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/manifest.webmanifest")
    def serve_manifest():
        resp = send_from_directory(
            BASE_DIR,
            "manifest.webmanifest",
            mimetype="application/manifest+json",
        )
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp

    @app.get("/sw.js")
    def serve_sw():
        resp = send_from_directory(BASE_DIR, "sw.js", mimetype="application/javascript")
        resp.headers["Service-Worker-Allowed"] = "/"
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.get("/api/health")
    def health():
        mode = get_db_mode()
        if request.args.get("deep") == "1" and mode == "mongodb":
            try:
                get_db().client.admin.command("ping")
            except Exception:
                return jsonify({"ok": False, "dbMode": mode}), 503
        return jsonify({"ok": True, "dbMode": mode}), 200

    @app.errorhandler(Exception)
    def handle_unhandled_exception(exc):
        if request.path.startswith("/api/"):
            app.logger.exception("Unhandled API error on %s", request.path)
            return jsonify({"error": "Internal server error"}), 500
        raise exc

    return app


app = create_app()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "1") == "1" and not _is_production()
    print(f"Spotify Pro running on http://127.0.0.1:{port} | DB: {get_db_mode()}")
    app.run(host="0.0.0.0", port=port, debug=debug)
