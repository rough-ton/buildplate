"""The egress proxy for commands the design agent runs in its sandbox (issue #48).

Sandboxed commands may only open TCP connections to this proxy (sandbox.py enforces
that with Landlock), and get HTTP_PROXY / HTTPS_PROXY pointing at it, so pip, curl,
Python's urllib and requests all work through it. Each run has its own proxy
credentials, and the proxy applies that run's network policy (netpolicy.py) to every
connection: CONNECT tunnels for HTTPS, and plain-HTTP requests with an absolute URL.

It listens on loopback only. It never forwards to private or local addresses.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import secrets
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import netpolicy

log = logging.getLogger("buildplate.egress")
MAX_HEADER = 64 * 1024
CONNECT_TIMEOUT = 20
IDLE_TIMEOUT = 300


@dataclass
class _Grant:
    run_id: str
    policy: netpolicy.Policy
    blocked: int = 0
    opened: int = 0


_GRANTS: dict[str, _Grant] = {}
_server: asyncio.base_events.Server | None = None
_port: int | None = None
_loop: asyncio.AbstractEventLoop | None = None


async def start() -> int:
    """Start the proxy (once per event loop; the server has one) and return its port."""
    global _server, _port, _loop
    loop = asyncio.get_running_loop()
    if _server is None or _loop is not loop:
        if _server is not None:
            with contextlib.suppress(Exception):
                _server.close()
        _server = await asyncio.start_server(_handle, "127.0.0.1", 0, limit=MAX_HEADER)
        _port, _loop = _server.sockets[0].getsockname()[1], loop
    assert _port is not None
    return _port


def grant(run_id: str, policy: netpolicy.Policy) -> str:
    """Credentials for one run. Returns the secret to put in the proxy URL."""
    token = secrets.token_urlsafe(24)
    _GRANTS[token] = _Grant(run_id, policy)
    return token


def revoke(token: str | None) -> None:
    if token:
        _GRANTS.pop(token, None)


def proxy_url(token: str, port: int) -> str:
    return f"http://run:{token}@127.0.0.1:{port}"


def stats(token: str) -> dict[str, int]:
    g = _GRANTS.get(token)
    return {"opened": g.opened, "blocked": g.blocked} if g else {"opened": 0, "blocked": 0}


def _auth(headers: dict[str, str]) -> _Grant | None:
    value = headers.get("proxy-authorization", "")
    if not value.lower().startswith("basic "):
        return None
    try:
        user, _, secret = base64.b64decode(value[6:].strip()).decode().partition(":")
    except Exception:
        return None
    return _GRANTS.get(secret)


async def _reply(writer: asyncio.StreamWriter, status: str, message: str = "", extra: str = "") -> None:
    body = message.encode()
    writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n{extra}Connection: close\r\n\r\n".encode() + body)
    with contextlib.suppress(Exception):
        await writer.drain()


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await asyncio.wait_for(reader.read(65536), IDLE_TIMEOUT)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    upstream_writer = None
    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            return
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ", 2)
        except ValueError:
            await _reply(writer, "400 Bad Request")
            return
        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        g = _auth(headers)
        if g is None:
            await _reply(writer, "407 Proxy Authentication Required", "This proxy is only for Buildplate design runs.",
                         'Proxy-Authenticate: Basic realm="buildplate"\r\n')
            return
        if method.upper() == "CONNECT":
            host, _, port_s = target.rpartition(":")
            port = int(port_s) if port_s.isdigit() else 443
        else:
            u = urlsplit(target)
            if u.scheme != "http" or not u.hostname:
                await _reply(writer, "400 Bad Request", "Send an absolute http:// URL, or CONNECT for https.")
                return
            host, port = u.hostname, u.port or 80
        try:
            addr = await netpolicy.resolve(host, port, g.policy)
        except netpolicy.Blocked as exc:
            g.blocked += 1
            await _reply(writer, "403 Forbidden", str(exc) + "\n")
            return
        try:
            up_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(addr, port), CONNECT_TIMEOUT)
        except (OSError, asyncio.TimeoutError) as exc:
            await _reply(writer, "502 Bad Gateway", f"Couldn't connect to {host}: {exc}\n")
            return
        g.opened += 1
        if method.upper() == "CONNECT":
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
        else:
            # forward the request with an origin-form target and without the proxy's credentials;
            # one request per connection, so the client never reuses it for another host
            u = urlsplit(target)
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            kept = [ln for ln in lines[1:] if ln and not ln.lower().startswith(
                ("proxy-authorization:", "proxy-connection:", "connection:", "keep-alive:"))] + ["Connection: close"]
            upstream_writer.write(f"{method} {path} {version}\r\n".encode("latin-1") + "\r\n".join(kept).encode("latin-1") + b"\r\n\r\n")
            await upstream_writer.drain()
        await asyncio.gather(_pipe(reader, upstream_writer), _pipe(up_reader, writer))
    except Exception:  # never let one connection hurt the server
        log.debug("egress connection failed", exc_info=True)
    finally:
        for w in (writer, upstream_writer):
            if w is not None:
                with contextlib.suppress(Exception):
                    w.close()
