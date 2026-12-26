"""What the views and the templates share.

In a view:
    ws(), cfg(), sync()     the data folder, the user's config and the sync object (None when there is none)
    papers()                all readable papers, loaded once per request (so call it before you change one, or redirect)
    get_paper(slug)         one paper, or the 404 page
    edit_paper(slug, action, done)      run one action on a paper, save it, show a toast, go to the paper's page
    back(endpoint)          redirect after a POST: to the form's `next` field if it is a page of this app, else to `endpoint`
    use_workspace(new_ws)   setup is done: the app now works on this folder
    sync_state()            what the sync does, with one line for the user; never fails

In a template, besides the variables of the view:
    globals     icon, STATUSES, RESULTS, FORMS, AREAS, STEPS, KIND_LABEL, charts, days_text, days_tone, venue_label, form_of,
                result_info, area_label, venue_href(key) ('' when the catalogue does not have it), csrf_field(), csrf_token()
    filters     day, moment (day and time of an event), ago ('5 min ago'), g, chance, chances, pct1, share, thousands, basename,
                safe_url ('' unless it is http or https: use it for every link that comes from a record or from downloaded data)
    context     all_papers, problems (broken files), fetched (date of the venue data), fetching, today, data_dir,
                show_estimates, sync_state (see there), demo (True while the invented papers are shown), leave_demo (True when
                the demo was opened from the app and can be left again)
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from flask import Flask, Response, abort, current_app, flash, g, redirect, request, url_for
from markupsafe import Markup, escape

from .. import charts, config, estimate, store, venues
from ..errors import ActionError
from ..timezones import ago, zone
from ..userconfig import UserConfig
from ..workspace import Workspace

log = logging.getLogger(__name__)
ICONS = json.loads((Path(__file__).parent.parent / "icons.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- the app's objects
def ws_or_none() -> Workspace | None:
    return current_app.extensions["paperdesk"]["ws"]


def ws() -> Workspace:
    """The data folder. In setup mode there is none, but then only the setup pages run."""
    found = ws_or_none()
    if found is None:
        raise ActionError("Paperdesk is not set up yet")
    return found


def cfg() -> UserConfig:
    return current_app.extensions["paperdesk"]["cfg"]


def sync() -> Any:
    return current_app.extensions["paperdesk"]["sync"]


def use_workspace(new: Workspace, app: Flask | None = None, sync: Any = None) -> None:
    """Work on this data folder from now on, and tell the sync object about its changes.

    This is the only place that connects the two: a Sync never adds itself to ws.listeners. `sync` replaces the current one.
    """
    box = (app or current_app).extensions["paperdesk"]
    if sync is not None:
        if box["ws"] is not None and box["sync"] is not None and box["sync"].on_change in box["ws"].listeners:
            box["ws"].listeners.remove(box["sync"].on_change)
        box["sync"] = sync
    box["ws"] = new
    if box["sync"] is not None and box["sync"].on_change not in new.listeners:
        new.listeners.append(box["sync"].on_change)


# ---------------------------------------------------------------- the demo
def demo() -> bool:
    """True while the app shows invented papers: `paperdesk demo` sets app.config["DEMO"], and so does `open_demo`."""
    return bool(current_app.config.get("DEMO"))


def own_ws() -> Workspace | None:
    """The user's own folder while the demo is open, or None when the demo was started from the command line."""
    return current_app.extensions["paperdesk"].get("own", {}).get("ws")


_switching = threading.Lock()        # two tabs that open the demo at once must not take the first demo for the user's folder


def open_demo(build: Callable[[Path], Workspace]) -> None:
    """Show invented papers in a temporary folder. The user's folder and its sync stay as they are, and nothing done in the
    demo reaches them."""
    with _switching:
        if demo():
            return
        box = current_app.extensions["paperdesk"]
        folder = tempfile.TemporaryDirectory(prefix="paperdesk-demo-", ignore_cleanup_errors=True)
        shown = build(Path(folder.name) / "Paperdesk")
        box["own"] = {"ws": box["ws"], "sync": box["sync"], "folder": folder}
        box.update(ws=shown, sync=None)
        current_app.config["DEMO"] = True


def close_demo() -> None:
    """Back to the user's own papers. A demo that was started from the command line stays open."""
    with _switching:
        box = current_app.extensions["paperdesk"]
        own = box.pop("own", None)
        if own is not None:
            box.update(ws=own["ws"], sync=own["sync"])
            current_app.config["DEMO"] = False
            own["folder"].cleanup()


# ---------------------------------------------------------------- sync in one line
SYNC_OFF = {"mode": "off", "status": "off", "message": "Saved on this computer", "ahead": 0, "last": None, "remote": "",
            "link": "", "name": "", "conflicts": 0, "private": None, "skipped": [], "syncing": False}
SYNC_ICONS = {"off": "monitor", "ok": "cloud", "pending": "cloud-upload", "offline": "cloud-off", "conflict": "split",
              "no-git": "cloud-off", "auth": "key-round"}
# These need the user, and their full message would not fit into the sidebar: status -> (line, tone).
SYNC_NEEDS_USER = {"conflict": ("Changed on two computers", "warning"), "no-git": ("Not synced: git is missing", "warning"),
                   "auth": ("Not synced: sign in again", "danger"), "public": ("Sync stopped: repository is public", "danger"),
                   "error": ("Not synced: see the settings", "danger")}


def sync_state() -> dict:
    """What gitsync.Sync.state gives, plus how the pages show it: `line` for the sidebar, `icon` and `tone`.

    It is on every page, so a sync that fails to answer is shown as a problem and never takes the page down.
    """
    current = sync()
    try:
        state = {**SYNC_OFF, **(current.state() if current is not None else {})}
    except Exception:  # noqa: BLE001
        log.exception("The state of the sync could not be read")
        state = {**SYNC_OFF, "mode": cfg().data["sync"]["mode"], "status": "error",
                 "message": "The state of the sync could not be read. Restart Paperdesk."}
    line, tone = SYNC_NEEDS_USER.get(state["status"], (state["message"], ""))
    return {**state, "line": line, "icon": SYNC_ICONS.get(state["status"], "triangle-alert"), "tone": tone}


# ---------------------------------------------------------------- papers
def papers() -> list[dict]:
    if "papers" not in g:
        g.papers = store.load_all(ws())
    return g.papers


def settings() -> dict:
    if "settings" not in g:
        g.settings = ws().settings()
    return g.settings


def get_paper(slug: str) -> dict:
    """The paper, or the 404 page. A file that cannot be read becomes a page that says what is wrong with it."""
    if not store.exists(ws(), slug):
        abort(404)
    try:
        return store.load(ws(), slug)
    except KeyError:
        abort(404)


def edit_paper(slug: str, action: Callable[[dict], Any], done: str | None = None, message: str | None = None) -> Response:
    """Run `action(paper)` inside store.edit and go back to the paper's page.

    `done` is the toast; "{result}" in it is what the action returned. `message` describes the change for the sync history
    when the action writes no log entry. An ActionError becomes a red toast and nothing is saved.
    """
    try:
        with store.edit(ws(), slug, message) as paper:
            result = action(paper)
        if done:
            flash(done.replace("{result}", str(result)), "ok")
    except KeyError:
        if store.exists(ws(), slug):
            raise
        abort(404)
    except ActionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("papers.page", slug=slug))


# ---------------------------------------------------------------- pages
def back(endpoint: str, **values: Any) -> Response:
    """Redirect after a POST. The form may name the page it was on in a hidden field `next`; only paths of this app count."""
    target = request.form.get("next", "")
    if target.startswith("/") and not target.startswith("//") and "\\" not in target and target.isprintable():
        return redirect(target)
    return redirect(url_for(endpoint, **values))


def plain_page(title: str, text: str, status: int, link: tuple[str, str] = ("/", "Back to papers")) -> Response:
    """A page that needs neither templates nor data, for errors that can happen anywhere. `link` is (address, label)."""
    body = Markup("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Paperdesk</title><script src="{theme}"></script><link rel="stylesheet" href="{css}">
<link rel="icon" type="image/svg+xml" href="{mark}"></head>
<body><div class="page"><div class="empty"><h1 class="title">{title}</h1><p class="empty-text">{text}</p>
<a class="btn btn-secondary" href="{href}">{label}</a></div></div></body></html>""")
    root = current_app.static_url_path
    return Response(body.format(title=title, text=text, theme=f"{root}/js/theme.js", css=f"{root}/css/app.css",
                                mark=f"{root}/favicon.svg", href=link[0], label=link[1]), status, mimetype="text/html")


# ---------------------------------------------------------------- for the templates
def icon(name: str, cls: str = "") -> Markup:
    body = ICONS.get(name, ICONS["info"])
    return Markup(f'<svg class="icon {escape(cls)}" viewBox="0 0 24 24" aria-hidden="true">{body}</svg>')


def days_text(days: int) -> str:
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    if days == -1:
        return "yesterday"
    if days < 0:
        return f"{-days} days ago"
    if days < 60:
        return f"in {days} days"
    return f"in {round(days / 30.4)} months"


def days_tone(days: int) -> str:
    return "danger" if days <= 7 else "warning" if days <= 21 else "neutral"


def as_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def fmt_day(value: Any, year: bool | None = None) -> str:
    """'Dec 23', with the year when it is not the current one (or always, with year=True). Other text is shown as it is."""
    date = as_date(value)
    if not date:
        return str(value) if isinstance(value, str) else ""
    show_year = year if year is not None else date.year != dt.date.today().year
    return f"{date:%b} {date.day}" + (f", {date.year}" if show_year else "")


def fmt_moment(event: dict, year: bool | None = None) -> str:
    """'Jan 12, 06:59': when an event ends on the user's clock, with the year when it is far away (or with year=True). The time
    is part of it, because 23:59 AoE is the next morning for most people. A day that the user entered in their own time has
    none: it simply ends."""
    if year is None and not event["past"]:
        year = event["days"] > 300
    day = fmt_day(event["local"], year)
    return day if event["tz"] == "your time" else f"{day}, {event['local']:%H:%M}"


def _local_day(moment: str | None) -> dt.date | None:
    """The day of an ISO time in the user's zone."""
    try:
        return dt.datetime.fromisoformat(moment or "").astimezone(zone(settings()["timezone"])).date()
    except ValueError:
        return None


def thousands(value: Any) -> str:
    return f"{value:,}" if isinstance(value, (int, float)) and value else "–"


def basename(path: Any) -> str:
    """The last part of a path in the notation of any system."""
    return str(path or "").replace("\\", "/").rstrip("/").split("/")[-1]


def safe_url(value: Any) -> str:
    return str(value).strip() if store.is_web_url(value) else ""


def area_label(key: str) -> str:
    return config.AREAS.get(key, key)


def venue_href(key: str) -> str:
    return url_for("venues.page", key=key) if key in venues.catalog(ws())["venues"] else ""


def init_app(app: Flask) -> None:
    """Register the globals, filters and the context every template gets."""
    app.jinja_env.globals.update(
        icon=icon, STATUSES=config.STATUSES, RESULTS=config.RESULTS, FORMS=config.FORMS, AREAS=config.AREAS,
        STEPS=config.STEPS, KIND_LABEL=venues.KIND_LABEL, charts=charts, days_text=days_text, days_tone=days_tone,
        venue_label=store.venue_label, form_of=store.form_of, result_info=store.result_info, area_label=area_label,
        venue_href=venue_href)
    app.jinja_env.filters.update(
        day=fmt_day, moment=fmt_moment, ago=ago, g=lambda v: f"{float(v):g}", chance=estimate.chance, chances=estimate.chances,
        pct1=lambda v: f"{v:.1%}", share=lambda v: f"{v:.1%}" if v < 0.095 else f"{v:.0%}", thousands=thousands,
        basename=basename, safe_url=safe_url)

    @app.context_processor
    def shared() -> dict:
        out: dict[str, Any] = {"all_papers": [], "problems": [], "fetched": None, "fetching": False, "today": dt.date.today(),
                               "data_dir": "", "show_estimates": True, "sync_state": None, "demo": demo(),
                               "leave_demo": own_ws() is not None}
        found = ws_or_none()
        if found is not None and not found.problem():       # the setup pages also work while the folder is gone
            out.update(all_papers=papers(), problems=store.broken(found), fetched=_local_day(venues.catalog(found)["fetched"]),
                       fetching=venues.refreshing(found), data_dir=str(found.root), show_estimates=settings()["show_estimates"],
                       sync_state=sync_state())
        return out
