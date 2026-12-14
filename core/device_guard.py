"""Server-side mobile-only device detection for authentication routes."""

from __future__ import annotations

import re
from typing import Mapping

_DESKTOP_PLATFORMS = frozenset({
    "windows",
    "macos",
    "mac os x",
    "linux",
    "chrome os",
    "chromeos",
    "cros",
})

_DESKTOP_UA_RE = re.compile(
    r"(windows\s*nt|win64|win32|wow64|x11;|cros\b|linux\s+x86_64|linux\s+i686|"
    r"ubuntu|fedora|debian|electron/|headlesschrome|puppeteer|playwright|"
    r"selenium|curl/|wget/|python-requests|python-urllib|httpx/|postmanruntime|insomnia/)",
    re.IGNORECASE,
)

_PHONE_UA_RE = re.compile(
    r"(iphone|ipod|windows\s+phone|iemobile|blackberry|\bbb10\b|opera\s+mini|opera\s+mobi|"
    r"android.*mobile|\bcrios\b|\bfxios\b|\bedgios\b)",
    re.IGNORECASE,
)


def is_desktop_or_non_phone_headers(headers: Mapping[str, str]) -> bool:
    """Return True if HTTP headers indicate a desktop/PC, tablet, or non-phone client."""
    sec_ch_mobile = (headers.get("Sec-CH-UA-Mobile") or "").strip()
    if sec_ch_mobile == "?0":
        return True

    sec_ch_platform = (headers.get("Sec-CH-UA-Platform") or "").strip().strip('"').strip("'").lower()
    if sec_ch_platform in _DESKTOP_PLATFORMS:
        return True

    ua = (headers.get("User-Agent") or "").strip()
    if not ua:
        return True

    if _DESKTOP_UA_RE.search(ua):
        return True

    ua_lower = ua.lower()
    if ("macintosh" in ua_lower or "mac os x" in ua_lower) and not any(
        token in ua_lower for token in ("iphone", "ipod")
    ):
        return True

    if "ipad" in ua_lower:
        return True

    if "android" in ua_lower and "mobile" not in ua_lower:
        return True

    if not _PHONE_UA_RE.search(ua):
        return True

    return False


def is_desktop_request(req) -> bool:
    """Return True if the Flask request originates from a desktop/PC or non-phone client."""
    return is_desktop_or_non_phone_headers(req.headers)
