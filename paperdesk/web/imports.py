"""Import from OpenReview: the three ways in, the preview, and the user's papers on OpenReview.

    start              GET  /import                          the three ways; ?paper=<slug> when the user came from a paper,
                                                             ?link=<page> to get the address for "Copy address"
    file               POST /import/file                     a printed page (PDF) or a JSON file -> preview
    openreview         POST /import/openreview               the bookmarklet -> preview
    preview            GET  /import/preview/<token>          what was found and what would change
    confirm            POST /import/preview/<token>          import it, or with do=refresh show the changes for another paper
    discard            POST /import/preview/<token>/discard
    connect            GET, POST /openreview/connect         sign in; the page also asks for the two-factor code
    code, email_code   POST /openreview/code, /openreview/email-code
    openreview_papers  GET, POST /openreview/papers          the user's papers; import the selected ones, or one by its link
    disconnect         POST /openreview/disconnect           `from=settings` leads back to the settings
    resync             POST /papers/<slug>/openreview        "Check OpenReview" on a paper -> preview when there is news

Other pages use `openreview_connected()` and `forum_id(url)`.

A preview is a JSON file in .local/imports/ with a random name. Nothing enters a paper before the user confirms it; the one
exception is the list of the user's own papers, where the selected ones are imported at once and followed by a summary.

`imports.openreview` is the only route without a CSRF token (security.CSRF_EXEMPT): the bookmarklet posts to it from
openreview.net, so it arrives without a cookie and with `Origin: null`. It proves itself with cfg().data["import_key"], and
all it can do is to add a preview.

The password and the codes are passed on to OpenReview and forgotten. They are never put into a message, a log or a file.
"""
from __future__ import annotations

import contextlib
import copy
import hmac
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from flask import Blueprint, Response, current_app, flash, redirect, render_template, request, session, url_for
from werkzeug.datastructures import MultiDict

from .. import config, importers, store
from ..errors import ActionError
from ..importers import notes
from ..importers import openreview as api
from ..workspace import write_text_atomic
from .common import cfg, get_paper, papers, plain_page, ws
from .security import is_local_address, is_private_connection

log = logging.getLogger(__name__)
bp = Blueprint("imports", __name__)
Answer = str | Response | tuple[str, int]

KEEP_PREVIEWS = 24 * 3600           # seconds
SIGN_IN_TIME = 15 * 60              # seconds between the password and the two-factor code
IMPORT_TIME = 120                   # seconds one "Import selected" may take; the rest is left for the next click
TOKEN = re.compile(r"[A-Za-z0-9_-]{16,64}")
NOTE_ID = re.compile(r"[A-Za-z0-9_-]{5,64}")
TEXTS = ("title", "venue", "edition", "number")             # what the preview lets the user correct, besides scores and date
CODE_KINDS = {"totp": "Authenticator app", "emailOtp": "E-mail", "recovery": "Recovery code"}
NEW_PAPER = "+"                     # "a new paper" in the menu of papers; no paper can have this id


# ---------------------------------------------------------------- for other pages
def openreview_connected() -> bool:
    """True when the user is signed in to OpenReview, so that "Check OpenReview" can work. Never raises."""
    return bool(_account()["connected"])


def _account() -> dict:
    """The connection to OpenReview as api.status gives it; "not connected" when that fails, because upload and the bookmark
    work without it."""
    try:
        return api.status(cfg())
    except Exception:  # noqa: BLE001  (a broken keyring must not take a page down that only wants to show a button)
        log.exception("The state of the OpenReview connection could not be read")
        return {"connected": False, "expired": False, "name": "", "profile": "", "expires": None, "where": ""}


def forum_id(url: str | None) -> str | None:
    """The id of a paper's page on OpenReview, from its address: '.../forum?id=AbC123xYz' gives 'AbC123xYz'."""
    try:
        parts = urlsplit(str(url or "").strip())
        host, query = parts.hostname or "", parse_qs(parts.query)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not (host == "openreview.net" or host.endswith(".openreview.net")):
        return None
    found = (query.get("id") or query.get("forum") or [""])[0]
    return found if NOTE_ID.fullmatch(found) else None


def _typed_forum(text: str) -> str | None:
    """Like `forum_id`, for what somebody types: the address also without https://, or only the id."""
    return forum_id(text) or forum_id(f"https://{text}") or (text if NOTE_ID.fullmatch(text) else None)


# ---------------------------------------------------------------- previews that wait for the user
class PreviewGone(Exception):
    """The preview was discarded, is older than a day, or never existed."""


@bp.errorhandler(PreviewGone)
def preview_gone(_: PreviewGone) -> Answer:
    return render_template("import/gone.html"), 404


def _draft_path(token: str) -> Path:
    if not TOKEN.fullmatch(token):
        raise PreviewGone
    return ws().imports_dir / f"{token}.json"


def _write_draft(token: str, draft: dict) -> None:
    with ws().lock():
        try:
            write_text_atomic(_draft_path(token), json.dumps(draft, ensure_ascii=False), mode=0o600)
        except OSError as exc:
            raise ActionError(f"The preview could not be saved in {ws().imports_dir}: {exc.strerror or exc}.") from exc


def _draft(token: str) -> dict:
    """{"imported": ..., "paper": slug, NEW_PAPER or None}; once it is imported {"done": slug}."""
    path = _draft_path(token)
    try:
        if time.time() - path.stat().st_mtime > KEEP_PREVIEWS:
            raise PreviewGone
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PreviewGone from exc


def _remove_old_drafts() -> None:
    """Previews hold confidential reviews, so forgotten ones do not stay."""
    with contextlib.suppress(OSError):
        for path in ws().imports_dir.iterdir():
            with contextlib.suppress(OSError):
                if time.time() - path.stat().st_mtime > KEEP_PREVIEWS:
                    path.unlink()


def _to_preview(imported: dict, paper: str | None = None) -> Response:
    """Keep an import until the user confirms it, and show it. `paper` is where the user wants it, if we know."""
    _remove_old_drafts()
    token = secrets.token_urlsafe(18)
    _write_draft(token, {"imported": imported, "paper": paper})
    return redirect(url_for("imports.preview", token=token), 303)       # 303: GET, also after the POST from openreview.net


# ---------------------------------------------------------------- the start page
def _port() -> int:
    """The port the browser used, which is not the server's own one behind an SSH tunnel."""
    return urlsplit(request.host_url).port or 80


def _is_local_page() -> bool:
    """Whether the browser runs on the same computer (or the end of a tunnel): only then 127.0.0.1 is Paperdesk for it."""
    return is_local_address(urlsplit(request.host_url).hostname or "")


def bookmarklet() -> str:
    """The address of the bookmark, made for the port the browser uses and for this installation's key.

    The code is templates/import/bookmarklet.js. It posts to 127.0.0.1 because OpenReview's page policy allows forms to go
    there, but not to localhost.
    """
    code = render_template("import/bookmarklet.js", key=cfg().data["import_key"],
                           target=f"http://127.0.0.1:{_port()}{url_for('imports.openreview')}")
    lines = [line.strip() for line in code.splitlines()]
    return "javascript:" + quote("\n".join(line for line in lines if line and not line.startswith("//")), safe="()*!.'~")


def notes_address(forum: str) -> str:
    """Where OpenReview shows everything on a paper's page as JSON. The user pastes it into a new tab: when it is opened as a
    link from here, the browser may leave out the cookie that proves the sign-in."""
    return f"{api.V2}/notes?{urlencode({'forum': forum, 'details': 'presentation', 'limit': 1000})}"


def _start_page(problem: str = "", status: int = 200) -> Answer:
    slug = request.values.get("paper", "")
    target = next((p for p in papers() if p["slug"] == slug), None)
    last = store.last_submission(target) if target else None
    link = request.args.get("link", "").strip() or (last["url"] if last and forum_id(last["url"]) else "")
    forum = _typed_forum(link)
    page = render_template(
        "import/start.html", target=target, problem=problem, link=link, link_problem=bool(link) and not forum,
        address=notes_address(forum) if forum else "", bookmark=bookmarklet() if _is_local_page() else "", port=_port(),
        account=_account())
    return page, status


@bp.get("/import")
def start() -> Answer:
    _remove_old_drafts()
    return _start_page()


@bp.post("/import/file")
def file() -> Answer:
    upload = request.files.get("file")
    data = upload.read() if upload else b""
    if not data:
        return _start_page("Choose a file first. An empty file cannot be imported.", 422)
    try:
        imported = importers.load_file(upload.filename or "", data)
    except ActionError as exc:
        return _start_page(str(exc), 422)
    paper = request.form.get("paper", "")
    return _to_preview(imported, paper if store.exists(ws(), paper) else None)


# ---------------------------------------------------------------- the bookmarklet
@bp.post("/import/openreview")
def openreview() -> Answer:
    form = request.form
    if not hmac.compare_digest(form.get("key", "").encode("utf-8", "replace"), cfg().data["import_key"].encode()):
        return plain_page("This bookmark belongs to another Paperdesk", "It was made by a different installation. Open Import in "
                          "Paperdesk and drag the button to your bookmarks again.", 403)
    try:
        found, venue = json.loads(form.get("notes", "")), json.loads(form.get("venue") or "null")
    except (ValueError, RecursionError):
        found, venue = None, None
    if not isinstance(found, list) or not found:
        return plain_page("Nothing arrived from OpenReview", "Go back to your paper's page on openreview.net, reload it and "
                          "click the bookmark again.", 422)
    try:
        imported = notes.from_notes(found, notes.settings_of(venue), 1 if form.get("api") == "1" else 2)
        imported["source"] = "openreview-json"
    except ActionError as exc:
        return plain_page("This page cannot be imported", str(exc), 422)
    return _to_preview(imported)


# ---------------------------------------------------------------- the preview
def _score_fields(imported: dict) -> list[dict]:
    """The score fields to show: the main ones of the review form, and any other one that has a value."""
    form, own = store.form_of(imported), bool(imported.get("form_fields"))
    scored = {key for review in imported["reviews"] for key in review["scores"]}
    return [f for f in form["fields"] if f["key"] in scored or f["key"] == form["primary"] or not (own or f.get("extra"))]


def _plan_mark(plan: dict) -> str:
    """What the user agrees to, in short: a new paper, a new submission of a paper, or an update of one."""
    if plan["new_paper"]:
        return "new paper"
    return f"{plan['slug']}: {'new submission' if plan['new_submission'] else plan['submission_id']}"


def _target(draft: dict) -> tuple[str | None, str | None]:
    """(slug to import into or None for a new paper, slug of the paper this submission already belongs to or None)."""
    matched = importers.match_paper(ws(), draft["imported"])
    chosen = draft.get("paper")
    if chosen == NEW_PAPER:
        return None, matched
    return (chosen if chosen and store.exists(ws(), chosen) else matched), matched


def _preview_page(token: str, draft: dict, typed: MultiDict | None = None, wrong: list[str] | None = None) -> Answer:
    """`typed` is what the user sent and `wrong` what cannot be used of it; the page then keeps the typed values."""
    imported = draft["imported"]
    slug, matched = _target(draft)
    plan, refused = None, ""
    try:
        plan = importers.plan(ws(), imported, slug)
    except ActionError as exc:
        refused = str(exc)
    form, short_name = store.form_of(imported), importers.short_name(imported["title"])
    page = render_template(
        "import/preview.html", token=token, imp=imported, fields=_score_fields(imported), form=form, slug=slug, matched=matched,
        main_field=next(f for f in form["fields"] if f["key"] == form["primary"]), names={p["slug"]: p["name"] for p in papers()},
        plan=plan, plan_mark=_plan_mark(plan) if plan else "", refused=refused, typed=typed or MultiDict(), wrong=wrong or [],
        short_name=short_name, namesake="" if matched else importers.namesake(ws(), imported["title"]), NEW_PAPER=NEW_PAPER)
    return page, 422 if wrong else 200


def _edited(imported: dict, form: MultiDict) -> tuple[dict, list[str]]:
    """(the import with the user's corrections, what is wrong with them). A field the form does not have stays as it was found."""
    out, wrong = copy.deepcopy(imported), []
    out.update({key: " ".join(store.clean_text(form[key]).split()) for key in TEXTS if key in form})
    if not out["venue"]:
        wrong.append("Name the venue")
    own_form = store.form_of(imported)
    fields = {field["key"]: field for field in own_form["fields"]}
    try:
        if "submitted" in form:
            out["submitted"] = store.clean_date(form["submitted"])
        if out.get("meta") and "meta_score" in form:
            score = _typed_score(fields[own_form["primary"]], form["meta_score"], "Meta-review")
            if score != out["meta"]["score"]:
                out["meta"].setdefault("found", {}).setdefault("score", out["meta"]["score"])
                out["meta"]["score"] = score
    except ActionError as exc:
        wrong.append(str(exc))
    for index, review in enumerate(out["reviews"]):
        for key in fields:
            name = f"score_{index}_{key}"
            if name in form:
                try:
                    _set_score(review, key, _typed_score(fields[key], form[name], review["reviewer"]))
                except ActionError as exc:
                    wrong.append(str(exc))
    return out, wrong


def _typed_score(field: dict, raw: str, whose: str) -> float | int | None:
    return store.clean_score({**field, "label": f"{whose}: {field['label']}"}, raw)


def _set_score(review: dict, key: str, value: float | int | None) -> None:
    """Correct one score. `found` keeps what OpenReview said, so that a later import can tell the correction from news."""
    if value == review["scores"].get(key):
        return
    review.setdefault("found", {}).setdefault(key, review["scores"].pop(key, None))
    review["scores"].pop(key, None)
    (review.get("score_text") or {}).pop(key, None)         # it quotes the old score
    if value is not None:
        review["scores"][key] = value


def _imported_already(slug: str) -> Response:
    if not store.exists(ws(), slug):
        raise PreviewGone
    return redirect(url_for("papers.page", slug=slug))


@bp.get("/import/preview/<token>")
def preview(token: str) -> Answer:
    draft = _draft(token)
    return _imported_already(draft["done"]) if "done" in draft else _preview_page(token, draft)


@bp.post("/import/preview/<token>")
def confirm(token: str) -> Answer:
    """Import what the page shows. The lock covers all of it, so that a double click cannot add the same paper twice: the
    second request finds the preview marked as done and only leads to the paper."""
    with ws().lock():
        draft = _draft(token)
        if "done" in draft:
            return _imported_already(draft["done"])
        form, chosen = request.form, request.form.get("paper", "")
        draft["paper"] = chosen if chosen == NEW_PAPER or store.exists(ws(), chosen) else None
        edited, wrong = _edited(draft["imported"], form)
        if wrong:
            return _preview_page(token, draft, form, wrong)
        draft["imported"] = edited
        slug, _ = _target(draft)
        try:
            plan = importers.plan(ws(), edited, slug) if form.get("do") != "refresh" else None
            if plan and form.get("plan") != _plan_mark(plan):
                plan = None
                flash("This import would do something else now. Look at the changes again, then import.", "error")
            if plan is None:
                _write_draft(token, draft)
                return redirect(url_for("imports.preview", token=token))
            slug = _apply(edited, slug, form)
        except ActionError as exc:
            return _preview_page(token, draft, form, [str(exc)])
        _write_draft(token, {"done": slug})
        name = store.load(ws(), slug)["name"]
        flash(f"Imported into {name}" if plan["changes"] else f"Nothing new, so {name} is as it was", "ok")
    return redirect(url_for("papers.page", slug=slug))


def _apply(imported: dict, slug: str | None, form: MultiDict) -> str:
    if slug is not None:
        return importers.apply(ws(), imported, slug)
    name = store.clean_text(form.get("name")) or importers.short_name(imported["title"])
    return importers.apply(ws(), imported, None, name=name, areas=[a for a in form.getlist("areas") if a in config.AREAS])


@bp.post("/import/preview/<token>/discard")
def discard(token: str) -> Answer:
    with contextlib.suppress(OSError):
        _draft_path(token).unlink()
    flash("Discarded. No paper was changed.", "ok")
    return redirect(url_for("imports.start"))


# ---------------------------------------------------------------- signing in to OpenReview
def _sign_ins() -> dict[str, dict]:
    """Sign-ins that wait for the two-factor code, by a random id in the session cookie. Only in memory: what OpenReview gives
    out between the two steps is a secret, and the cookie is signed but not encrypted."""
    waiting = current_app.extensions["paperdesk"].setdefault("openreview_sign_ins", {})
    for key, step in list(waiting.items()):
        if step["until"] < time.monotonic():
            waiting.pop(key, None)
    return waiting


def _step() -> dict | None:
    return _sign_ins().get(session.get("openreview_sign_in", ""))


def _forget_step() -> None:
    _sign_ins().pop(session.pop("openreview_sign_in", ""), None)


def _connect_page(problem: str = "", email: str = "") -> Answer:
    step = _step()
    methods = {key: label for key, label in CODE_KINDS.items() if step and key in step["methods"]}
    page = render_template("import/connect.html", step=step, methods=methods, problem=problem, email=email, account=_account(),
                           private=is_private_connection())
    return page, 422 if problem else 200


def _signed_in(client: api.Client) -> Response:
    api.connect(cfg(), client)
    _forget_step()
    flash("Connected to OpenReview", "ok")
    return redirect(url_for("imports.openreview_papers"))


@bp.route("/openreview/connect", methods=["GET", "POST"])
def connect() -> Answer:
    if request.method == "GET":
        return _connect_page((_step() or {}).pop("problem", ""))
    _forget_step()
    if request.form.get("do") == "restart":
        return redirect(url_for("imports.connect"))
    email, password = request.form.get("email", "").strip(), request.form.get("password", "")
    if not email or not password:
        return _connect_page("Fill in your e-mail address and your password.", email)
    client = api.Client()
    try:
        client.login(email, password, days=1 if request.form.get("days") == "1" else 7)
        return _signed_in(client)
    except api.MfaRequired as exc:
        key = secrets.token_urlsafe(18)
        _sign_ins()[key] = {"pending": exc.pending, "methods": exc.methods, "chosen": exc.preferred, "email": email,
                            "until": time.monotonic() + SIGN_IN_TIME}
        session["openreview_sign_in"] = key
        return redirect(url_for("imports.connect"))
    except ActionError as exc:
        return _connect_page(str(exc), email)


def _second_step(action: Callable[[dict], Response | None]) -> Response:
    """Run `action` on the waiting sign-in and go back to its page, where a problem is shown. Always a redirect: reloading an
    answer to a form would send a wrong code once more, and OpenReview locks the sign-in after five of them."""
    step = _step()
    if step is None:
        flash("The sign-in was not finished in time. Start again with your password.", "error")
        return redirect(url_for("imports.connect"))
    try:
        done = action(step)
    except ActionError as exc:
        step["problem"], done = str(exc), None
    return done or redirect(url_for("imports.connect"))


@bp.post("/openreview/code")
def code() -> Answer:
    method, typed = request.form.get("method", ""), "".join(request.form.get("code", "").split())

    def verify(step: dict) -> Response:
        if method not in step["methods"] or method not in CODE_KINDS or not typed:
            raise ActionError("Choose where the code comes from, and type it.")
        step["chosen"] = method
        client = api.Client()
        client.verify_mfa(step["pending"], method, typed)
        return _signed_in(client)
    return _second_step(verify)


@bp.post("/openreview/email-code")
def email_code() -> Answer:
    def send(step: dict) -> None:
        api.Client().request_email_code(step["pending"])
        step["chosen"], step["mailed"] = "emailOtp", True
    return _second_step(send)


@bp.post("/openreview/disconnect")
def disconnect() -> Answer:
    _forget_step()
    try:
        api.disconnect(cfg())
        flash("Disconnected from OpenReview. The access token was removed from this computer.", "ok")
    except ActionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("settings.page" if request.form.get("from") == "settings" else "imports.start"))


# ---------------------------------------------------------------- the user's papers on OpenReview
def _papers_page(client: api.Client, problem: str = "") -> Answer:
    known = {forum: paper for paper in papers() for sub in paper["submissions"] for forum in importers.forums_of(sub)}
    items: list[dict] = []
    try:
        items = [{**item, "paper": known.get(item["forum"])} for item in client.my_submissions()]
    except api.NotSignedIn:
        raise
    except ActionError as exc:
        problem = problem or str(exc)
    items.sort(key=lambda item: str(item.get("submitted") or ""), reverse=True)
    page = render_template("import/openreview_papers.html", fresh=[i for i in items if not i["paper"]], account=_account(),
                           known=[i for i in items if i["paper"]], problem=problem)
    return page, 422 if problem else 200


def _import_one(client: api.Client, forum: str) -> dict:
    """Fetch one paper and import it: into the paper it belongs to, or as a new one."""
    imported = client.fetch(forum)
    with ws().lock():                               # not during the download
        slug = importers.match_paper(ws(), imported)
        plan = importers.plan(ws(), imported, slug)
        warnings = [*imported["warnings"], *plan["warnings"]]
        if slug is None:
            name = importers.short_name(imported["title"])
            warnings += filter(None, [importers.namesake(ws(), imported["title"])])
            slug = importers.apply(ws(), imported, None, name=name)
        elif plan["changes"]:
            importers.apply(ws(), imported, slug)
        name = store.load(ws(), slug)["name"]
    return {"title": imported["title"], "slug": slug, "name": name, "plan": plan, "warnings": warnings}


def _import_each(client: api.Client, titles: dict[str, str]) -> Iterator[dict]:
    """What happened to each selected paper; `titles` are the selected ones by forum id. A problem with one does not stop the
    others; a lost connection does, and so does the time limit, because the browser would give up waiting for the page."""
    started, stopped = time.monotonic(), ""
    for forum, title in titles.items():
        result = {"forum": forum, "title": title}
        if not stopped and time.monotonic() - started > IMPORT_TIME:
            stopped = "Not done yet, because the others took long. Select it again."
        try:
            yield {**result, "problem": stopped} if stopped else {**result, **_import_one(client, forum)}
        except api.NotSignedIn as exc:
            stopped = str(exc)
            yield {**result, "problem": stopped}
        except ActionError as exc:
            yield {**result, "problem": str(exc)}


@bp.errorhandler(api.NotSignedIn)
def not_signed_in(exc: api.NotSignedIn) -> Answer:
    """No token, or OpenReview no longer accepts it, whatever the user was doing."""
    flash(str(exc), "error")
    return redirect(url_for("imports.connect"))


@bp.route("/openreview/papers", methods=["GET", "POST"])
def openreview_papers() -> Answer:
    client = api.client(cfg())
    if request.method == "GET":
        return _papers_page(client)
    link = request.form.get("link", "").strip()
    if link:
        forum = _typed_forum(link)
        if forum is None:
            return _papers_page(client, "That is not the address of a paper's page on OpenReview. It looks like "
                                        "https://openreview.net/forum?id=…")
        try:
            return _to_preview(client.fetch(forum))
        except api.NotSignedIn:
            raise
        except ActionError as exc:
            return _papers_page(client, str(exc))
    titles = {f: request.form.get(f"title_{f}", "") for f in request.form.getlist("forum") if NOTE_ID.fullmatch(f)}
    if not titles:
        return _papers_page(client, "Select at least one paper.")
    return render_template("import/summary.html", results=list(_import_each(client, titles)))


@bp.post("/papers/<slug>/openreview")
def resync(slug: str) -> Answer:
    """Look for news about one paper: a preview when there is any, else back to the paper."""
    forum = api.forum_to_check(store.last_submission(get_paper(slug)) or {})
    try:
        if forum is None:
            raise ActionError("Paperdesk does not know this paper's page on OpenReview. Import the paper once, then it does.")
        imported = api.client(cfg()).fetch(forum)
        if importers.plan(ws(), imported, slug)["changes"]:
            return _to_preview(imported, slug)
        flash("Nothing new on OpenReview", "ok")
    except api.NotSignedIn:
        raise
    except ActionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("papers.page", slug=slug))
