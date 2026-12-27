from __future__ import annotations

import ipaddress
import os
import re
import socket
from collections.abc import Sequence
from functools import lru_cache
from urllib.parse import urlparse

_DUP_PROJECT_RE = re.compile(r"/(?:CMIP6/CMIP6|cmip6/cmip6|CMIP7/CMIP7|cmip7/cmip7)(?:/|$)")
_CTRL_RE, _BAD_URL_RE = re.compile(r"[\x00-\x1f\x7f]"), re.compile(r"[\x00-\x1f\x7f\s\\]")
_DIR_SUFFIXES = ("/", "/catalog.xml", "/catalog.html")


_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_TUN_FAKE_IP = ipaddress.IPv4Network("198.18.0.0/15")


def _allow_fake_ip() -> bool:
    return os.environ.get("CMIPGET_ALLOW_FAKE_IP", "").strip().lower() in ("1", "true", "yes")


def has_control_chars(s: str) -> bool:
    return _CTRL_RE.search(s) is not None


def _is_global_unicast(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        not addr.is_global
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
    ):
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if (mapped := addr.ipv4_mapped) is not None and not _is_global_unicast(mapped):
            return False
        if (s64 := addr.sixtofour) is not None and not _is_global_unicast(s64):
            return False
        if (teredo := addr.teredo) is not None and (
            not _is_global_unicast(teredo[0]) or not _is_global_unicast(teredo[1])
        ):
            return False
        if addr in _NAT64_WELL_KNOWN or addr in _NAT64_LOCAL:
            embedded = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
            if not _is_global_unicast(embedded):
                return False
    return True


def is_loopback_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_public_ips(hostname: str, port: int = 443) -> list[str]:
    """Resolve hostname and require every A/AAAA address to be globally routable (anti-SSRF)."""
    host = hostname.strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise ValueError(f"Refusing private or local host: {hostname!r}")
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise ValueError(f"No addresses resolved for host: {hostname!r}")
    ips: list[str] = []
    seen: set[str] = set()
    for *_rest, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        addr = ipaddress.ip_address(raw_ip)
        if not _is_global_unicast(addr):
            if (
                isinstance(addr, ipaddress.IPv4Address)
                and addr in _TUN_FAKE_IP
                and not _is_private_or_local_host(host)
            ):
                if _allow_fake_ip():
                    pass
                else:
                    raise ValueError(
                        f"Refusing non-global address {raw_ip} resolved for {hostname!r} "
                        "(RFC 2544 / TUN fake-IP range; pass --proxy or set "
                        "CMIPGET_ALLOW_FAKE_IP=1 if using a TUN proxy)"
                    )
            else:
                raise ValueError(
                    f"Refusing non-global address {raw_ip} resolved for {hostname!r}"
                )
        if raw_ip not in seen:
            seen.add(raw_ip)
            ips.append(raw_ip)
    assert ips
    return ips


def resolve_public_ip(hostname: str, port: int = 443) -> str:
    """Resolve hostname and return the first verified globally routable IP (anti-SSRF)."""
    return resolve_public_ips(hostname, port)[0]


@lru_cache(maxsize=2048)
def _is_private_or_local_host(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        return True
    if ":" not in host and not (host and host[0].isdigit()):
        return False
    try:
        return not _is_global_unicast(ipaddress.ip_address(host))
    except ValueError:
        if host.isascii() and not any(c.isspace() for c in host):
            try:
                return not _is_global_unicast(ipaddress.IPv4Address(socket.inet_aton(host)))
            except OSError:
                pass
        return False


@lru_cache(maxsize=4096)
def _classify_url(raw: str, is_nc: bool, allow_private: bool, upgrade_http: bool = True):
    if not raw.startswith(("http://", "https://")) or _BAD_URL_RE.search(raw):
        return None, None, "unsafe_url"
    try:
        p = urlparse(raw)
        port = p.port
    except ValueError:
        return None, None, "unsafe_url"
    host = p.hostname
    if (
        not host
        or not host.rstrip(".")
        or p.username is not None
        or p.password is not None
        or (not allow_private and _is_private_or_local_host(host))
    ):
        return None, None, "unsafe_url"
    path = p.path or ""
    if not path or path == "/":
        return None, None, "empty_path"
    if _DUP_PROJECT_RE.search(path):
        return None, None, "duplicate_project_path"
    if is_nc and path.lower().endswith(_DIR_SUFFIXES):
        return None, None, "directory_url"
    if (
        upgrade_http
        and p.scheme == "http"
        and port is None
        and not _is_private_or_local_host(host)
    ):
        return "https://" + raw[7:], raw, None
    return raw, None, None


def is_safe_http_url(url: object, *, allow_private: bool = False) -> bool:
    return isinstance(url, str) and _classify_url(url, False, allow_private)[2] != "unsafe_url"


def _sanitize_seq(urls: Sequence[object], is_nc: bool, allow_private: bool, upgrade_http: bool):
    pri, fb, drop = {}, {}, []
    for raw in urls:
        p, f, err = (
            _classify_url(raw, is_nc, allow_private, upgrade_http)
            if isinstance(raw, str)
            else (None, None, "unsafe_url")
        )
        if err:
            drop.append(err)
        else:
            pri[p] = None
            if f is not None:
                fb[f] = None
    pri.update(fb)
    return tuple(pri), tuple(drop)


@lru_cache(maxsize=2048)
def _sanitize_tuple(
    urls: tuple[object, ...], is_nc: bool, allow_private: bool, upgrade_http: bool
):
    return _sanitize_seq(urls, is_nc, allow_private, upgrade_http)


def sanitize_download_urls(
    urls: list[str],
    *,
    filename: str | None = None,
    allow_private: bool = False,
    upgrade_http: bool = True,
) -> tuple[list[str], list[str]]:
    is_nc = bool(filename and (filename.endswith(".nc") or filename.lower().endswith(".nc")))
    try:
        p, d = _sanitize_tuple(tuple(urls), is_nc, allow_private, upgrade_http)
    except TypeError:
        p, d = _sanitize_seq(urls, is_nc, allow_private, upgrade_http)
    return list(p), list(d)


def url_origin(url: str) -> tuple[str, str, int] | None:
    try:
        p = urlparse(url)
        port = p.port
    except ValueError:
        return None
    scheme = p.scheme.lower()
    if (
        scheme not in ("http", "https")
        or not p.hostname
        or p.username is not None
        or p.password is not None
    ):
        return None
    default_port = 443 if scheme == "https" else 80
    return scheme, p.hostname.lower().rstrip("."), default_port if port is None else port


def origin_str(url: str) -> str | None:
    o = url_origin(url)
    if o is None:
        return None
    host = f"[{o[1]}]" if ":" in o[1] else o[1]
    return f"{o[0]}://{host}:{o[2]}"


def same_origin(url_a: str, url_b: str) -> bool:
    oa, ob = url_origin(url_a), url_origin(url_b)
    return oa is not None and oa == ob
