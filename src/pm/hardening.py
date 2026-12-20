"""Web hardening for a deployment behind a reverse proxy (draft review BUG-9, BUG-10, BUG-11).

One ASGI middleware does three things before any route runs:
  1. Same-origin check on every request that can change state (any method except GET, HEAD and OPTIONS).
  2. Proxy identity: an optional mode that refuses web actions that did not come through the trusted proxy.
  3. Actor: the name the proxy supplied (sanitised) becomes the actor of web actions, for attribution only.

Nothing here grants access. With the default settings only a demonstrably cross-site request is refused; requests that
carry no Origin and no Sec-Fetch-Site header (curl, scripts, the command line, test clients) pass, so CLI and API users are
unaffected. Settings are read from the environment on every request (a pure function of env and headers), so they can be
changed without code and are easy to test. A middleware is a callable that wraps the next application in the chain.
"""

import hmac
import os
import re
from contextvars import ContextVar
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from .errors import Actor, PMError

SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
MODES = ("off", "username", "strict")
DEFAULT_USER_HEADER = "x-authentik-username"
DEFAULT_GROUPS_HEADER = "x-authentik-groups"
DEFAULT_KEY_HEADER = "x-pm-proxy-key"
_NAME_OK = re.compile(r"[^A-Za-z0-9._@-]")
_ACTOR: ContextVar[Actor | None] = ContextVar("pm_web_actor", default=None)


def web_actor() -> Actor:
    """The actor for a web action: class human, via web, named by the proxy when it said who it was, else 'human'."""
    return _ACTOR.get() or Actor("human", "human", "web")


def sanitise_name(value: str | None) -> str | None:
    """Keep only [A-Za-z0-9._@-] and at most 40 characters; None when nothing is left. Header values are untrusted text."""
    cleaned = _NAME_OK.sub("", value or "")[:40]
    return cleaned or None


# ---------- same-origin check ----------
def _hostport(value: str) -> tuple[str, int | None] | None:
    """Lowercase host and port from 'host', 'host:port' or '[v6]:port'; default ports 80 and 443 are dropped because the
    scheme is not compared (TLS ends at the proxy), so https://h and http://h:80 name the same place."""
    try:
        u = urlsplit("//" + value.strip())
        host, port = u.hostname, u.port
    except ValueError:
        return None
    if not host:
        return None
    return host.lower(), (None if port in (80, 443) else port)


def origin_parts(origin: str) -> tuple[str, int | None] | None:
    """Host and port of an Origin header value, or None when it is not an http(s) origin ('null' and junk give None)."""
    try:
        u = urlsplit(origin.strip())
        host, port = u.hostname, u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not host:
        return None
    return host.lower(), (None if port in (80, 443) else port)


def accepted_origins(headers: Headers) -> set[tuple[str, int | None]]:
    """Places a same-site request may name: the Host header, the first X-Forwarded-Host value, and the full origins listed in
    PM_ALLOWED_ORIGINS (comma separated). Nothing needs to be configured for the proxy and loopback cases to work."""
    out: set[tuple[str, int | None]] = set()
    host = headers.get("host")
    if host and (hp := _hostport(host)):
        out.add(hp)
    fwd = (headers.get("x-forwarded-host") or "").split(",")[0]
    if fwd.strip() and (hp := _hostport(fwd)):
        out.add(hp)
    for o in os.environ.get("PM_ALLOWED_ORIGINS", "").split(","):
        if o.strip() and (hp := origin_parts(o)):
            out.add(hp)
    return out


def origin_refusal(method: str, headers: Headers) -> PMError | None:
    """Refuse a state-changing request that is demonstrably cross-site: an Origin that is not one of ours (or 'null'), or no
    Origin and Sec-Fetch-Site: cross-site. A request with neither header is allowed."""
    if method.upper() in SAFE_METHODS:
        return None
    origin = headers.get("origin")
    if origin is not None:
        if origin_parts(origin) in accepted_origins(headers):
            return None
        return PMError("FORBIDDEN", "This request did not come from this site, so it was refused.",
                       "Open the page from the app itself and try again. If the app is reached under a new address, add it to PM_ALLOWED_ORIGINS.")
    if (headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
        return PMError("FORBIDDEN", "This request came from another site, so it was refused.",
                       "Open the page from the app itself and try again.")
    return None


# ---------- proxy identity ----------
def identity_mode() -> str:
    """off (default), username or strict, from PM_PROXY_IDENTITY. Anything else is returned as 'invalid' and fails closed."""
    raw = (os.environ.get("PM_PROXY_IDENTITY") or "off").strip().lower()
    return raw if raw in MODES else "invalid"


def _header(env_name: str, default: str) -> str:
    return (os.environ.get(env_name) or default).strip().lower()


def proxy_user(headers: Headers) -> str | None:
    """The sanitised user name the proxy supplied, from PM_PROXY_USER_HEADER (default: the common forward-auth header)."""
    return sanitise_name(headers.get(_header("PM_PROXY_USER_HEADER", DEFAULT_USER_HEADER)))


def identity_refusal(method: str, path: str, headers: Headers) -> PMError | None:
    """Proxy-identity gate for web actions: a state-changing request outside /api/. Mode off does nothing. Mode username
    needs a user name header. Mode strict also needs the shared secret header (constant-time comparison) and, when
    PM_REQUIRED_GROUP is set, membership of that group in the groups header. Reads (GET) and the JSON API are not gated here:
    the API acts as an agent and cannot pass a human gate."""
    mode = identity_mode()
    if mode == "off" or method.upper() in SAFE_METHODS or path.startswith("/api/"):
        return None
    refuse = lambda msg, hint: PMError("FORBIDDEN", msg, hint)  # noqa: E731
    if mode == "invalid":
        return refuse("The proxy identity mode is not valid, so web actions are refused.", "Set PM_PROXY_IDENTITY to off, username or strict.")
    if not proxy_user(headers):
        return refuse("Web actions need a signed-in user from the proxy.", "Reach this page through the sign-in gate.")
    if mode == "strict":
        key = os.environ.get("PM_PROXY_KEY") or ""
        if not key:
            return refuse("Strict proxy identity is on but no shared secret is configured, so web actions are refused.",
                          "Set PM_PROXY_KEY, or set PM_PROXY_IDENTITY=off.")
        sent = headers.get(_header("PM_PROXY_KEY_HEADER", DEFAULT_KEY_HEADER)) or ""
        if not hmac.compare_digest(sent.encode(), key.encode()):
            return refuse("This request did not come through the trusted proxy, so it was refused.", "Reach this page through the sign-in gate.")
        group = (os.environ.get("PM_REQUIRED_GROUP") or "").strip()
        if group:
            have = {g.strip() for g in re.split(r"[|,]", headers.get(_header("PM_PROXY_GROUPS_HEADER", DEFAULT_GROUPS_HEADER)) or "")}
            if group not in have:
                return refuse("Your account is not in the group allowed to act here.", "Ask the owner to add you.")
    return None


class Hardening:
    """ASGI middleware: set the web actor, then refuse the request (through `refuse`, which renders the shared error page or
    the JSON envelope) or pass it on. Only http requests are touched."""

    def __init__(self, app: ASGIApp, refuse):
        self.app, self.refuse = app, refuse

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        h = Headers(scope=scope)
        bad = origin_refusal(scope["method"], h) or identity_refusal(scope["method"], scope["path"], h)
        if bad:
            await (await self.refuse(scope, receive, bad))(scope, receive, send)
            return
        token = _ACTOR.set(Actor(proxy_user(h) or "human", "human", "web"))
        try:
            await self.app(scope, receive, send)
        finally:
            _ACTOR.reset(token)
