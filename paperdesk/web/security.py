"""Who may talk to the app, and what a page may do in the browser.

The app usually runs without a password on 127.0.0.1, so the danger is another web page in the same browser:
  * trusted hosts    a foreign name that is made to point at 127.0.0.1 (DNS rebinding) gets 400 before anything runs;
  * CSRF token       every POST needs the token of the user's session, as the form field `_csrf` or the header X-CSRF-Token.
                     The one exception is the bookmarklet's route, which has its own key and only stores a preview;
  * password         optional (HTTP Basic, any user name), required by `paperdesk serve` for any address but this computer;
  * headers          a content security policy without inline scripts, no framing, no sniffing, no referrer.

IPv6 addresses cannot be trusted hosts (Werkzeug cuts a name at the first colon), so the app binds to 127.0.0.1.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterable
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from flask import Flask, Response, request, session
from markupsafe import Markup
from werkzeug.exceptions import SecurityError

from ..userconfig import UserConfig
from . import common

CSRF_FIELD = "_csrf"
CSRF_HEADER = "X-CSRF-Token"
CSRF_EXEMPT = frozenset({"imports.openreview"})         # nothing else, ever: see the module docstring
MAX_UPLOAD = 32 * 1024 * 1024
ANY_ADDRESS = frozenset({"", "*", "0.0.0.0", "::", "[::]"})     # places to listen on, not names to be opened under

CONTENT_SECURITY_POLICY = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; form-action 'self'; "
                           "frame-ancestors 'none'; base-uri 'none'")
# What the browser gets for the app's own files. Not taken from the system: on Windows any program can set the type of .js
# files to text/plain, and with "nosniff" the browser would then run no script at all.
STATIC_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".woff2": "font/woff2",
                ".svg": "image/svg+xml", ".png": "image/png"}
HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def is_local_address(host: str) -> bool:
    """True when only this computer can reach a server that listens on `host`."""
    return host == "localhost" or re.fullmatch(r"127(\.\d{1,3}){3}", host) is not None


def is_private_connection() -> bool:
    """Whether a password typed into this page reaches the app without anybody on the way who could read it: the browser is on
    this computer (or the end of an SSH tunnel), or it uses HTTPS. `serve` tells the app about HTTPS that a web server in
    front of it provides."""
    return request.is_secure or is_local_address(urlsplit(request.host_url).hostname or "")


def trust(app: Flask, name: str) -> None:
    """Let the app be opened under one more name, e.g. 'my-desktop.lan'. Works while it is running."""
    name = name.strip().lower()
    if name not in ANY_ADDRESS and ":" not in name and name not in app.config["TRUSTED_HOSTS"]:
        app.config["TRUSTED_HOSTS"] = [*app.config["TRUSTED_HOSTS"], name]


def csrf_token() -> str:
    """The token of this browser session, made on first use."""
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
        session.permanent = True                        # a tab that is restored tomorrow still works
    return session["csrf"]


def csrf_field() -> Markup:
    """The hidden input every POST form needs: `{{ csrf_field() }}`."""
    return Markup('<input type="hidden" name="{}" value="{}">').format(CSRF_FIELD, csrf_token())


def _same(given: str | None, expected: str) -> bool:
    """Compare bytes: compare_digest refuses text with accents, which would lock out everyone with such a password."""
    return given is not None and hmac.compare_digest(given.encode("utf-8", "replace"), expected.encode("utf-8", "replace"))


def _csrf_ok() -> bool:
    if request.headers.get("Sec-Fetch-Site", "none") not in ("same-origin", "none"):
        return False
    given = request.headers.get(CSRF_HEADER) or request.form.get(CSRF_FIELD)
    return bool(session.get("csrf")) and _same(given, session["csrf"])


def init_app(app: Flask, cfg: UserConfig, password: str | None, hosts: Iterable[str]) -> None:
    """Set up the checks. Called first by create_app, so that they run before every other before_request function."""
    app.secret_key = cfg.data["secret_key"]
    app.config.update(
        TRUSTED_HOSTS=["127.0.0.1", "localhost"],
        MAX_CONTENT_LENGTH=MAX_UPLOAD,
        MAX_FORM_MEMORY_SIZE=8 * 1024 * 1024,           # long review texts in the import preview
        # Cookies ignore the port. Two copies of Paperdesk with different keys must not log each other out.
        SESSION_COOKIE_NAME="paperdesk_" + hashlib.sha256(app.secret_key.encode()).hexdigest()[:8],
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    )
    for name in (*cfg.data.get("hosts", []), *hosts):
        trust(app, name)
    app.jinja_env.globals.update(csrf_token=csrf_token, csrf_field=csrf_field)

    @app.before_request
    def guard() -> Any:
        if isinstance(request.routing_exception, SecurityError):
            raise request.routing_exception
        if password:
            given = request.authorization.password if request.authorization else None
            if not _same(given, password):
                return Response("Paperdesk needs its password.", 401,
                                {"WWW-Authenticate": 'Basic realm="Paperdesk", charset="UTF-8"'}, mimetype="text/plain")
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.endpoint not in CSRF_EXEMPT and not _csrf_ok():
            return common.plain_page("This page is out of date",
                                     "The form was not sent, because the page was opened too long ago or comes from another "
                                     "site. Go back, reload the page and try again.", 400)
        return None

    @app.after_request
    def headers(response: Response) -> Response:
        kind = STATIC_TYPES.get(PurePosixPath(request.path).suffix) if request.endpoint == "static" else None
        if kind and response.status_code < 300:
            response.headers["Content-Type"] = kind
        for name, value in HEADERS.items():
            response.headers.setdefault(name, value)
        if response.mimetype == "text/html":            # pages show private data and must be fresh after "back"
            response.headers.setdefault("Cache-Control", "no-cache, private")
        return response
