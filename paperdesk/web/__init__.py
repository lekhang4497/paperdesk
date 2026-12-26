"""The web app: `create_app` puts the blueprints, the security layer and the error pages together.

    papers.py     Papers, one paper and its life cycle, Deadlines
    venues.py     Venues, one venue, watching, "Update venue data"
    imports.py    import from OpenReview, files and the browser
    settings.py   first-run setup, settings, sync, conflicts, export, demo
    common.py     what the views and templates share: ws(), cfg(), sync(), edit_paper(), filters
    security.py   trusted hosts, password, CSRF tokens, response headers

Rules for a new page:
  * every POST form contains `{{ csrf_field() }}`; a script sends the token as the header X-CSRF-Token;
  * no inline scripts and no on... attributes: the content security policy blocks them. Behaviour goes into app.js;
  * what takes more than a moment, such as a network request, gets data-busy="Connecting…" on its button;
  * after a POST redirect with `common.back("papers.index")`; there is no Referer header to rely on;
  * a problem the user can fix is an ActionError: `edit_paper` shows it as a toast, and one that escapes a view becomes a
    readable page.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from flask import Flask, Response, redirect, render_template, request, url_for
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge, SecurityError

from ..errors import ActionError, RecordError
from ..userconfig import UserConfig
from ..workspace import Workspace
from . import common, imports, papers, security, settings, venues

log = logging.getLogger(__name__)


def create_app(ws: Workspace | None, cfg: UserConfig, password: str | None = None, sync: Any = None, *,
               hosts: Iterable[str] = (), log_file: Path | None = None) -> Flask:
    """The Flask app for one data folder.

    `ws` None starts in setup mode: every page leads to /setup until a view calls `common.use_workspace(new_ws)`.
    `sync` is a gitsync.Sync or None; it hears about changes through ws.listeners, but its thread is started by the caller.
    `hosts` are extra names the app may be opened under (127.0.0.1, localhost and cfg.data["hosts"] always work).
    `log_file` is only used to tell the user where to look after an error.
    """
    app = Flask("paperdesk")
    app.extensions["paperdesk"] = {"ws": None, "cfg": cfg, "sync": sync, "log_file": log_file}
    security.init_app(app, cfg, password, hosts)
    common.init_app(app)
    if ws is not None:
        common.use_workspace(ws, app)

    @app.before_request
    def need_folder() -> Any:
        """Setup comes first. Later the folder can go away, with an unplugged or unmounted disk: then every page says so,
        because "No papers yet" would be a shock and a new paper would end up in a new, empty folder."""
        endpoint, found = request.endpoint or "", common.ws_or_none()
        if endpoint == "static" or endpoint.startswith("settings.setup"):
            return None
        if found is None:
            return redirect(url_for("settings.setup"))
        problem = found.problem()
        if problem:
            return common.plain_page("Your data folder cannot be used right now", f"{problem} Then reload this page.", 503,
                                     ("/setup", "Choose another folder"))
        return None

    for module in (papers, venues, imports, settings):
        app.register_blueprint(module.bp)
    _error_pages(app)
    return app


def _error_pages(app: Flask) -> None:
    @app.errorhandler(404)
    def not_found(_: HTTPException) -> tuple[str, int]:
        return render_template("missing.html"), 404

    @app.errorhandler(RecordError)
    def bad_record(exc: RecordError) -> tuple[str, int]:
        text = f"{exc.file}: {'; '.join(exc.problems)}. Open the file in a text editor to repair it; nothing in it was changed."
        return render_template("message.html", title="This paper's file cannot be read", text=text), 422

    @app.errorhandler(ActionError)
    def bad_action(exc: ActionError) -> tuple[str, int]:
        return render_template("message.html", title="That did not work", text=str(exc)), 400

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_: HTTPException) -> Response:
        return common.plain_page("This file is too large", "Paperdesk accepts files up to 32 MB. Go back and choose another one.",
                                 413)

    @app.errorhandler(SecurityError)
    def untrusted_host(_: HTTPException) -> Response:
        # The name comes from the request and is not repeated here: the page may be read by another site.
        return common.plain_page("Paperdesk does not answer to this address", "Open it at http://127.0.0.1 or http://localhost "
                                 "with its port. To use another name, start it with --allow-host NAME.", 400)

    @app.errorhandler(500)
    def failed(_: Exception) -> Response:
        # Built without templates or data: whatever broke must not break this page too.
        where = app.extensions["paperdesk"].get("log_file")
        place = f"The details are in {where}." if where else "The details are in the window where Paperdesk was started."
        return common.plain_page("Something went wrong",
                                 f"Your papers are safe: a change is saved completely or not at all. {place}", 500)
