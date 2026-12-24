"""Which names a request may use for this server (its Host and Origin headers).

A web page can point its own name at this Mac and have a browser send requests here (DNS rebinding).
Such a request still carries the page's name, so it is refused before anything else looks at it. A
name without a dot cannot be a web site's: a container's relay may use any."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Receive, Scope, Send

ALWAYS = ("127.0.0.1", "localhost", "[::1]", "host.docker.internal")
_HOST = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9._-]+)(?::[0-9]{1,5})?")


def host_name(host: str) -> str | None:
    """The name in a Host header ("Localhost:8120" -> "localhost"); None if it is not exactly a name or
    an address with an optional port."""
    m = _HOST.fullmatch(host.strip().lower())
    return m.group(1) if m else None


def origin_name(origin: str) -> str | None:
    """The same for an Origin header; None for anything but http(s)://name[:port]."""
    try:
        parts = urlsplit(origin.strip().lower())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.path or parts.query or parts.fragment:
        return None
    return host_name(parts.netloc)


def check_names(names: object) -> list[str]:
    """[server] allowed_hosts as the check compares them, or an error that says what is wrong."""
    if not isinstance(names, list):
        raise ValueError('[server] allowed_hosts: must be a list of names, such as ["images.example.com"]')
    out = []
    for n in names:
        name = f"[{n}]" if isinstance(n, str) and n.count(":") > 1 and not n.startswith("[") else n
        if not isinstance(name, str) or host_name(name) != name.strip().lower():
            raise ValueError(f"[server] allowed_hosts: {n!r} must be a name or an address, without http:// or a port")
        out.append(name.strip().lower())
    return out


class HostCheck:
    """ASGI middleware, the outermost: every path, web sockets too. `error(status, message, code)` makes
    the answer. `names` are allowed on top of ALWAYS and of names without a dot."""

    def __init__(self, app: ASGIApp, names: Iterable[str], error: Callable[[int, str, str], ASGIApp],
                 log: logging.Logger):
        self.app, self.names, self.error, self.log = app, {*ALWAYS, *names}, error, log

    def allowed(self, name: str | None) -> bool:
        return name is not None and (name in self.names or ("." not in name and not name.startswith("[")))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        sent: dict[bytes, list[str]] = {b"host": [], b"origin": []}
        for k, v in scope.get("headers") or []:
            if k.lower() in sent:
                sent[k.lower()].append(v.decode("latin-1"))
        hosts, origins = sent[b"host"], sent[b"origin"]
        advice = "if it is yours, add its name to [server] allowed_hosts in config.local.toml and restart"
        if len(hosts) != 1 or not self.allowed(host_name(hosts[0])):
            status, header, value, code = 421, "Host", ", ".join(hosts), "misdirected_request"
        elif bad := [o for o in origins if not self.allowed(origin_name(o))]:
            status, header, value, code = 403, "Origin", bad[0], "forbidden_origin"
            if origin_name(bad[0]) is None:  # an app's or a file's page: no setting lets it in
                advice = "only pages of http:// and https:// sites can be allowed"
        else:
            return await self.app(scope, receive, send)
        # Never the path: it can be a one-time link.
        self.log.warning("%d refused: %s %r is not in [server] allowed_hosts", status, header, value[:200])
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008, "reason": f"{header} not allowed"})
        await self.error(status, f"requests with this {header} header are not accepted; {advice}", code)(scope, receive, send)
