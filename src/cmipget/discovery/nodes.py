from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import urljoin

import httpcore
import httpx

from cmipget.core.concurrency import gather_bounded as gather_bounded
from cmipget.core.security import (
    is_safe_http_url,
    resolve_public_ips,
    same_origin,
    url_origin,
)
from cmipget.models import USER_AGENT, SingleProject

NODES: dict[str, tuple[str, dict[SingleProject, str]]] = {
    "west": ("https://discovery.west.esgf.io", {"cmip7": "cmip7", "cmip6": "cmip6"}),
    "east": ("https://discovery.east.esgf.io", {"cmip7": "CMIP7", "cmip6": "CMIP6"}),
}
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


def _env_proxies() -> dict[str, str | None]:
    try:
        from httpx._utils import get_environment_proxies

        return dict(get_environment_proxies())
    except Exception:
        return {}


class _SafeNetworkBackend:
    """Wrap httpcore network backend to pin DNS to verified public IPs (prevents DNS-rebinding)."""

    def __init__(
        self, inner: Any, *, allowed_private_endpoints: frozenset[tuple[str, int]] = frozenset()
    ) -> None:
        self._inner = inner
        self._allowed = allowed_private_endpoints

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        norm = host.strip().lower().rstrip(".")
        if (norm, port) in self._allowed:
            return await self._inner.connect_tcp(
                host,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )
        deadline = (time.monotonic() + timeout) if timeout is not None else None

        def _remaining() -> float | None:
            if deadline is None:
                return None
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise httpcore.ConnectTimeout(f"Timed out connecting to {host}:{port}")
            return rem

        dns_rem = _remaining()
        try:
            ips = await asyncio.wait_for(
                asyncio.to_thread(resolve_public_ips, host, port), timeout=dns_rem
            )
        except asyncio.TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"Timed out resolving {host}:{port}") from exc
        v6 = [ip for ip in ips if ":" in ip]
        v4 = [ip for ip in ips if ":" not in ip]
        ordered = (
            [ip for pair in zip(v6, v4, strict=False) for ip in pair]
            + v6[len(v4) :]
            + v4[len(v6) :]
        )
        if len(ordered) == 1:
            return await self._inner.connect_tcp(
                ordered[0],
                port,
                timeout=_remaining(),
                local_address=local_address,
                socket_options=socket_options,
            )
        stagger = min(0.25, timeout / 4.0) if (timeout is not None and timeout > 0) else 0.25
        pending: set[asyncio.Task[Any]] = set()
        idx = 0
        last_exc: Exception | None = None

        def _launch(ip: str) -> None:
            rem = _remaining()
            pending.add(
                asyncio.create_task(
                    self._inner.connect_tcp(
                        ip,
                        port,
                        timeout=rem,
                        local_address=local_address,
                        socket_options=socket_options,
                    )
                )
            )

        async def _close_stream(obj: Any) -> None:
            if hasattr(obj, "aclose"):
                with suppress(Exception):
                    await obj.aclose()

        async def _cleanup(tasks: set[asyncio.Task[Any]], streams: list[Any]) -> None:
            for t in tasks:
                if not t.done():
                    t.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []
            for obj in (*streams, *results):
                await _close_stream(obj)

        winner: Any = None
        losers: list[Any] = []
        returned = False
        try:
            _launch(ordered[0])
            idx = 1
            while pending:
                rem = _remaining()
                wait_for = min(stagger, rem) if (idx < len(ordered) and rem is not None) else (
                    stagger if idx < len(ordered) else rem
                )
                done, pending = await asyncio.wait(
                    pending, timeout=wait_for, return_when=asyncio.FIRST_COMPLETED
                )
                for t in done:
                    try:
                        res = t.result()
                    except Exception as exc:
                        last_exc = exc
                    else:
                        if winner is None:
                            winner = res
                        else:
                            losers.append(res)
                if winner is not None:
                    break
                if idx < len(ordered):
                    _launch(ordered[idx])
                    idx += 1
            if winner is not None:
                if pending or losers:
                    to_clean, pending = pending, set()
                    to_close, losers = losers, []
                    await asyncio.shield(_cleanup(to_clean, to_close))
                returned = True
                return winner
        finally:
            to_clean, pending = pending, set()
            to_close, losers = losers, []
            if winner is not None and not returned:
                to_close.append(winner)
            if to_clean or to_close:
                with suppress(BaseException):
                    await asyncio.shield(_cleanup(to_clean, to_close))
        assert last_exc is not None
        raise last_exc

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _parse_origins(origins: Sequence[str]) -> frozenset[tuple[str, str, int]]:
    return frozenset(o for raw in origins if (o := url_origin(raw)) is not None)


def pin_transport(
    transport: httpx.AsyncHTTPTransport, *, allowed_private_origins: Sequence[str] = ()
) -> httpx.AsyncHTTPTransport:
    pool = getattr(transport, "_pool", None)
    if hasattr(pool, "_network_backend"):
        eps = frozenset((h, p) for _, h, p in _parse_origins(allowed_private_origins))
        pool._network_backend = _SafeNetworkBackend(
            pool._network_backend, allowed_private_endpoints=eps
        )
    return transport


def guard_event_hooks(
    allowed_private_origins: Sequence[str] = (), *, has_proxy: bool = False
) -> dict[str, list[Any]]:
    allowed = _parse_origins(allowed_private_origins)
    allowed_eps = frozenset((h, p) for _, h, p in allowed)

    async def _check_request(req: httpx.Request) -> None:
        if not has_proxy:
            return
        raw = str(req.url)
        if not is_safe_http_url(raw, allow_private=(url_origin(raw) in allowed)):
            raise ValueError(f"Refusing unsafe proxied request target: {raw!r}")

    async def _check_redirect(resp: httpx.Response) -> None:
        if not resp.is_redirect or "location" not in resp.headers:
            return
        cur = str(resp.request.url)
        nxt = urljoin(cur, resp.headers["location"])
        cur_o, nxt_o = url_origin(cur), url_origin(nxt)
        if nxt_o is None:
            raise ValueError(f"Refusing unsafe redirect target: {nxt!r}")
        nxt_ep = (nxt_o[1], nxt_o[2])
        if cur_o in allowed:
            same_host_tls = (
                cur_o[0] == "http" and nxt_o[0] == "https" and nxt_o[1] == cur_o[1]
            )
            if nxt_o != cur_o and not same_host_tls and (
                nxt_o in allowed or nxt_ep in allowed_eps or not is_safe_http_url(nxt)
            ):
                raise ValueError(f"Refusing cross-origin private redirect: {nxt!r}")
        elif nxt_o in allowed or nxt_ep in allowed_eps or not is_safe_http_url(nxt):
            raise ValueError(f"Refusing redirect to private/unsafe target: {nxt!r}")

    return {"request": [_check_request], "response": [_check_redirect]}


def build_pinned_client_kwargs(
    proxy: str | None = None,
    *,
    limits: httpx.Limits | None = None,
    allowed_private_origins: Sequence[str] = (),
) -> dict[str, Any]:
    """Build httpx.AsyncClient transport/mounts/hooks with DNS pinning and env-proxy support."""
    tkw: dict[str, Any] = {"limits": limits} if limits is not None else {}
    if proxy is not None:
        return {
            "transport": httpx.AsyncHTTPTransport(proxy=proxy, **tkw),
            "event_hooks": guard_event_hooks(allowed_private_origins, has_proxy=True),
        }
    transport = pin_transport(
        httpx.AsyncHTTPTransport(**tkw), allowed_private_origins=allowed_private_origins
    )
    env_map = _env_proxies()
    mounts: dict[str, httpx.AsyncHTTPTransport] = {}
    has_proxy = False
    for key, p_url in env_map.items():
        if p_url is None:
            mounts[key] = pin_transport(
                httpx.AsyncHTTPTransport(**tkw),
                allowed_private_origins=allowed_private_origins,
            )
        else:
            has_proxy = True
            mounts[key] = httpx.AsyncHTTPTransport(proxy=p_url, **tkw)
    out: dict[str, Any] = {
        "transport": transport,
        "event_hooks": guard_event_hooks(allowed_private_origins, has_proxy=has_proxy),
    }
    if mounts:
        out["mounts"] = mounts
    return out


def make_client(
    proxy: str | None = None,
    timeout: float = 20.0,
    *,
    allowed_private_origins: Sequence[str] = (),
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT},
        **build_pinned_client_kwargs(proxy, allowed_private_origins=allowed_private_origins),
    )

class _HttpClientOwner:
    def __init__(self, proxy: str | None, timeout: float, http_client: httpx.AsyncClient | None):
        self.proxy, self.timeout = proxy, timeout
        self._owns_client, self._client = http_client is None, http_client
    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = make_client(self.proxy, self.timeout)
        return self._client
    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
    async def __aenter__(self): return self
    async def __aexit__(self, *_: object) -> None: await self.aclose()

@asynccontextmanager
async def stream_same_origin(
    client: httpx.AsyncClient, method: str, url: str, *, json_body: Any = None,
    headers: dict[str, str] | None = None, params: Any = None,
    timeout: float | None = None, max_redirects: int = 4,
) -> AsyncIterator[httpx.Response]:
    m, u, b, p = method, url, json_body, params
    for _ in range(max_redirects):
        kw = {k: v for k, v in (("json", b), ("headers", headers), ("params", p),
                                ("timeout", timeout)) if v is not None}
        async with client.stream(m, u, follow_redirects=False, **kw) as resp:
            if resp.status_code not in _REDIRECTS:
                yield resp
                return
            loc = resp.headers.get("location")
            nxt = urljoin(u, loc) if loc else ""
            if not loc or not is_safe_http_url(nxt) or not same_origin(nxt, url):
                raise RuntimeError(f"Refusing cross-origin or unsafe redirect: {nxt or u}")
            if resp.status_code in (301, 302, 303) and m == "POST":
                m, b = "GET", None
            u, p = nxt, None
    raise RuntimeError(f"Too many redirects from {url}")

async def read_capped(
    resp: httpx.Response, max_bytes: int, *, raw: bool = False, chunk_size: int = 65536
) -> bytes:
    buf = bytearray()
    fn = resp.aiter_raw if raw and not resp.is_stream_consumed else resp.aiter_bytes
    async for chunk in fn(chunk_size=chunk_size):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(f"Response exceeded {max_bytes} bytes")
    return bytes(buf)

async def request_json(
    client: httpx.AsyncClient, method: str, url: str, max_bytes: int, **kwargs: Any
) -> Any:
    async with stream_same_origin(client, method, url, **kwargs) as resp:
        resp.raise_for_status()
        return json.loads(await read_capped(resp, max_bytes))
