from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlparse

_DUPLICATE_PROJECT_RE = re.compile(r"/(?:CMIP6/CMIP6|cmip6/cmip6|CMIP7/CMIP7|cmip7/cmip7)(?:/|$)")


def has_control_chars(s: str) -> bool:
    """Return True if s contains ASCII control characters or DEL."""
    return any(ord(c) < 32 or ord(c) == 127 for c in s)


def _is_private_or_local_host(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def is_safe_http_url(url: object, *, allow_private: bool = False) -> bool:
    """Return True if url is an http(s) string with valid host/port and SSRF guard."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    if has_control_chars(url) or any(c.isspace() for c in url) or "\\" in url:
        return False
    try:
        parsed = urlparse(url)
        _ = parsed.port
    except ValueError:
        return False
    if not parsed.hostname:
        return False
    if not allow_private:
        if parsed.username is not None or parsed.password is not None:
            return False
        if _is_private_or_local_host(parsed.hostname):
            return False
        # shortcut: host/IP check without DNS pre-resolution; add transport hook for DNS rebinding
    return True


def sanitize_download_urls(
    urls: list[str],
    *,
    filename: str | None = None,
    allow_private: bool = False,
) -> tuple[list[str], list[str]]:
    """Filter malformed URLs and prefer HTTPS ahead of public default-port HTTP."""
    primary: list[str] = []
    http_fallback: list[str] = []
    dropped: list[str] = []
    is_nc = bool(filename and filename.lower().endswith(".nc"))

    for raw in urls:
        if not is_safe_http_url(raw, allow_private=allow_private):
            dropped.append("unsafe_url")
            continue
        p = urlparse(raw)
        path = p.path or ""
        if not path or path == "/":
            dropped.append("empty_path")
        elif _DUPLICATE_PROJECT_RE.search(path):
            dropped.append("duplicate_project_path")
        elif is_nc and (
            path.endswith("/") or path.lower().endswith(("/catalog.xml", "/catalog.html"))
        ):
            dropped.append("directory_url")
        elif (
            p.scheme.lower() == "http"
            and p.port is None
            and p.hostname
            and not _is_private_or_local_host(p.hostname)
        ):
            https_u = "https://" + raw[7:]
            if https_u not in primary:
                primary.append(https_u)
            if raw not in http_fallback:
                http_fallback.append(raw)
        elif raw not in primary:
            primary.append(raw)

    return [*primary, *[u for u in http_fallback if u not in primary]], dropped


def same_origin(url_a: str, url_b: str) -> bool:
    """Return True if two URLs share scheme, host, and effective port without userinfo."""
    try:
        pa, pb = urlparse(url_a), urlparse(url_b)
        port_a, port_b = pa.port, pb.port
    except ValueError:
        return False
    if (
        pa.username is not None
        or pa.password is not None
        or pb.username is not None
        or pb.password is not None
        or not pa.hostname
        or not pb.hostname
    ):
        return False
    sa, sb = pa.scheme.lower(), pb.scheme.lower()
    if sa != sb or pa.hostname.lower().rstrip(".") != pb.hostname.lower().rstrip("."):
        return False
    eff_a = port_a if port_a is not None else (443 if sa == "https" else 80)
    eff_b = port_b if port_b is not None else (443 if sb == "https" else 80)
    return eff_a == eff_b
