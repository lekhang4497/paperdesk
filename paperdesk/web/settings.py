"""First-run setup, settings, sync, conflicts, the export and the demo.

    setup, setup_field, setup_sync, setup_accounts    /setup...   the wizard: folder, field and time zone, a copy, accounts
    page                    /settings            one page; POST saves the section named in the form field `section`
    token                   POST /settings/token/<github|overleaf>       save or remove an access token
    adopt                   POST /settings/adopt     copy review texts of an older version into the data folder
    sync_now, sync_off      POST /sync, /sync/off
    conflicts, resolve      /conflicts...        papers that were changed on two computers
    export                  /export.zip          the whole data folder as one file
    status                  /status              what the footer says, as JSON; app.js asks now and then
    demo, demo_end          POST /demo, /demo/end
    licence                 /licences/<name>     the licence texts that come with Paperdesk

The wizard is stateless: after its first step the app works on the chosen folder with sensible defaults, so somebody who closes
the window halfway has a working Paperdesk. Endpoints that start with "settings.setup" also run before a folder is chosen and
while it is missing.

A token is a password: it arrives in a POST form, goes straight into the vault, and never appears again in a page, a message,
an address or a log.
"""
from __future__ import annotations

import datetime as dt
import functools
import importlib.metadata
import os
import shutil
import tempfile
import zipfile
import zoneinfo
from collections.abc import Iterator
from pathlib import Path, PurePath
from typing import Any

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for

from .. import __version__, config, gitcmd, github, logs, overleaf, store, vault, venues
from .. import demo as invented
from ..errors import ActionError
from ..gitsync import Sync
from ..importers import openreview
from ..timezones import is_zone, system_zone
from ..userconfig import config_dir, default_data_dir
from ..workspace import Workspace
from . import common, security
from .common import back, cfg, sync, ws, ws_or_none

bp = Blueprint("settings", __name__)
LICENCES = Path(__file__).parent.parent / "licenses"
STEPS = (("settings.setup", "Folder"), ("settings.setup_field", "Field"), ("settings.setup_sync", "Backup"),
         ("settings.setup_accounts", "Accounts"))
TOKENS = {"github": "GitHub", "overleaf": "Overleaf"}       # OpenReview has a sign-in of its own, in imports.py
ZONE_REGIONS = ("Africa", "America", "Antarctica", "Arctic", "Asia", "Atlantic", "Australia", "Europe", "Indian", "Pacific")
CLOUD_FOLDERS = ("OneDrive", "Dropbox", "Google Drive", "GoogleDrive", "CloudStorage", "Mobile Documents", "iCloudDrive",
                 "Nextcloud", "ownCloud", "Syncthing")


# ---------------------------------------------------------------- the folder
def typed_folder(text: str) -> Path:
    """The folder a user typed. A relative path would depend on where Paperdesk was started, so it is refused."""
    text = text.strip().strip('"')
    if not text:
        raise ActionError("Write down which folder to use")
    try:
        root = Path(text).expanduser()
    except RuntimeError as exc:                         # ~somebody who does not exist
        raise ActionError(f"There is no home folder for '{text}'") from exc
    if "\0" in text or not root.is_absolute():
        example = r"C:\Users\ada\Paperdesk" if os.name == "nt" else "/home/ada/Paperdesk or ~/Paperdesk"
        raise ActionError(f"Write the whole path of the folder, such as {example}")
    return Path(os.path.normpath(root))


def check_folder(root: Path, kind: str) -> None:
    """ActionError unless `root` can become the data folder. `kind` is "new", "existing" or "copy" (from GitHub)."""
    settings_dir = config_dir()
    if settings_dir.is_relative_to(root) or root.is_relative_to(settings_dir):
        raise ActionError(f"{root} cannot be used, because it holds the settings of this computer, which must not be synced. "
                          "Choose a folder of its own.")
    chosen = Workspace(root)
    try:
        if root.exists() and not root.is_dir():
            raise ActionError(f"{root} is a file, not a folder.")
        empty = not root.exists() or not any(root.iterdir())
    except OSError as exc:
        raise ActionError(f"The folder {root} cannot be opened: {exc.strerror or exc}.") from exc
    problem = chosen.problem()
    if problem and kind == "existing":
        raise ActionError(f"{problem} Check the path, or choose “A new folder”.")
    if problem and not empty:
        raise ActionError(f"{root} already holds other files. Choose an empty folder, or a new name such as "
                          f"{root / 'Paperdesk'}.")
    if kind == "copy" and not empty and any(chosen.papers_dir.glob("*.yaml")):
        raise ActionError(f"There are papers in {root} already. Choose an empty folder for the copy, or open this one and "
                          "connect it to GitHub in a later step.")


def use_folder(root: Path, github_form: Any = None) -> Workspace:
    """Work on this folder from now on, and remember it for the next start.

    With `github_form` the folder is first filled from the GitHub repository named there. When that fails, Paperdesk goes on
    as before and only an empty folder is left behind.
    """
    known, old = cfg().data, sync()
    # A connection belongs to its folder. Another folder, or a new one at the same place, must not be sent there.
    same = known["data_dir"] == str(root) and Workspace(root).problem() is None
    before = known["sync"]
    new = Workspace.create(root)
    if old is not None:
        old.stop()                              # it reads the same config, which changes now
    try:
        if not same:
            known["sync"] = {"mode": "off", "remote": "", "login": ""}
        connected = Sync(new, cfg())
        if github_form is not None:
            connected.setup_github(github_form.get("repo", ""), False, github_login(github_form))
        known["data_dir"] = str(root)
        cfg().save()
    except ActionError:
        known["sync"] = before
        if old is not None:
            old.start()
        raise
    common.use_workspace(new, sync=connected)
    box = current_app.extensions["paperdesk"]
    if box["log_file"]:                         # `paperdesk doctor` looks for the errors beside the papers
        box["log_file"] = logs.start(new.local / "paperdesk.log")
    connected.start()
    fetch_first(new)
    return new


def fetch_first(folder: Workspace) -> None:
    """Get the conference deadlines in the background when there are none yet, or old ones, as `paperdesk serve` does."""
    if venues.is_old(folder):
        venues.refresh_in_background(folder)


def cloud_service(root: Path) -> str:
    """The name of the file service this folder seems to be in, or ''. Such a service and git disturb each other."""
    parts = [part.lower() for part in root.parts]
    return next((name for name in CLOUD_FOLDERS if any(part.startswith(name.lower()) for part in parts)), "")


# ---------------------------------------------------------------- field and time zone
@functools.lru_cache(maxsize=1)
def _known_zones() -> dict[str, tuple[str, ...]]:
    """Every time zone this computer knows, by continent. Old aliases such as 'Japan' are left out."""
    names = sorted(zoneinfo.available_timezones())
    return {region: tuple(n for n in names if n.startswith(f"{region}/")) for region in ZONE_REGIONS}


def zone_choices(current: str) -> dict[str, list[str]]:
    """The zones for the select, with the one in use even when it has an unusual name."""
    groups = {region: list(names) for region, names in _known_zones().items() if names}
    groups["Other"] = ["UTC"]
    if not any(current in names for names in groups.values()):
        groups["Other"].append(current)
    return groups


def save_field(form: Any) -> None:
    """The fields and the time zone of the wizard. An empty zone follows this computer."""
    ws().save_settings({"fields": _fields(form), "timezone": _zone(form)})


def _fields(form: Any) -> list[str]:
    return [key for key in config.PRESETS if key in form.getlist("fields")]


def _zone(form: Any) -> str:
    name = form.get("timezone", "").strip()
    if name and not is_zone(name):
        raise ActionError(f"'{name}' is not a time zone this computer knows")
    return name


# ---------------------------------------------------------------- tokens and sync
def save_token(name: str, form: Any) -> str:
    """Put the token of the form into the vault, which checks it. Returns a sentence that says where it is."""
    token = form.get("token", "").strip()
    if not token:
        raise ActionError(f"Paste the {TOKENS[name]} token first")
    return f"{TOKENS[name]} token saved in {token_place(vault.put(name, token))}"


def token_place(place: str | None) -> str:
    """Where the vault keeps a token, in words."""
    return {"keyring": "the keyring of this computer", "file": "a private file of this computer",
            "environment": "an environment variable"}.get(place or "", "")


def need_git() -> None:
    if not gitcmd.git_path():
        raise ActionError("Paperdesk needs git for this, and it is not installed. Get it from git-scm.com, then start Paperdesk "
                          "again.")


def need_sync() -> Any:
    """The sync object of the open folder; made now when Paperdesk was started without one."""
    if common.demo():
        raise ActionError("The demo is not synced. Leave the demo first.")
    need_git()
    if sync() is None:
        common.use_workspace(ws(), sync=Sync(ws(), cfg()))
    return sync()


def github_login(form: Any) -> str:
    """"gh" or "token", after saving a token that was typed in."""
    if form.get("login") != "token":
        return "gh"
    if form.get("token", "").strip() or not vault.where("github"):
        save_token("github", form)
    return "token"


def connect_sync(form: Any) -> str:
    """Do what the "where to keep a copy" form asks for. Returns the message for the user."""
    mode = form.get("mode", "off")
    if mode == "off":
        if common.sync_state()["mode"] != "off":
            need_sync().turn_off()
        return "Your papers stay on this computer"
    connection = need_sync()
    if form.get("adopt"):                       # before the first round, so that the texts are part of it
        store.adopt_all(ws())
    if mode == "github":
        create = form.get("login") != "token" and form.get("repo_is") != "existing"     # a token cannot make repositories
        name = form.get("repo", "")
        github.parse_repo(name)                 # a typing mistake is found before the token is stored
        connection.setup_github(name, create, github_login(form))
    elif mode == "git":
        connection.setup_remote(form.get("url", ""))
    else:
        raise ActionError("Choose where to keep a copy")
    connection.start()
    return f"Connected to {common.sync_state()['name']}"


# ---------------------------------------------------------------- the wizard
def _wizard(step: str, error: str = "", **values: Any) -> str:
    """One page of the wizard. A mistake shows the same page again with what was typed, except a token."""
    names = [name for name, _ in STEPS]
    return render_template(f"setup/{step.removeprefix('settings.setup').strip('_') or 'folder'}.html", steps=STEPS, step=step,
                           number=names.index(step) + 1, error=error, typed=request.form, **values)


@bp.before_request
def _setup_first() -> Response | None:
    """The later steps need the folder of the first one, and nothing of the user's is set up from inside the demo."""
    endpoint = request.endpoint or ""
    if not endpoint.startswith("settings.setup"):
        return None
    if common.demo():
        return redirect(url_for("papers.index"))
    chosen = ws_or_none()
    if endpoint != "settings.setup" and (chosen is None or chosen.problem()):
        return redirect(url_for("settings.setup"))
    return None


@bp.route("/setup", methods=["GET", "POST"])
def setup() -> Any:
    """Step 1: a new folder, one that is there already, or a copy of the user's GitHub repository."""
    error = ""
    if request.method == "POST":
        try:
            kind = request.form.get("kind", "new")
            root = typed_folder(request.form.get("folder", ""))
            here = ws_or_none()
            if here is None or here.root != root or here.problem():
                check_folder(root, kind)
                if kind == "copy":
                    need_git()
                    github.parse_repo(request.form.get("repo", ""))         # a typing mistake is found before anything is made
                use_folder(root, request.form if kind == "copy" else None)
                if kind == "new" and common.papers():
                    flash(f"{root} was there already, so Paperdesk opened it", "ok")
            return redirect(url_for("settings.setup_field"))
        except ActionError as exc:
            error = str(exc)
    here = ws_or_none()
    proposed = here.root if here else Path(cfg().data["data_dir"] or default_data_dir())
    # The first page must be instant, so it does not ask gh who is signed in; that takes a network request.
    return _wizard("settings.setup", error, proposed=proposed, found=Workspace(proposed).problem() is None,
                   gh={"installed": bool(gitcmd.find("gh")), "login": None, "error": None}, **_github_values())


@bp.route("/setup/field", methods=["GET", "POST"])
def setup_field() -> Any:
    """Step 2: what the user works on, which decides the conferences to watch, and the time zone."""
    error = ""
    if request.method == "POST":
        try:
            save_field(request.form)
            return redirect(url_for("settings.setup_sync"))
        except ActionError as exc:
            error = str(exc)
    return _wizard("settings.setup_field", error, **_field_values())


@bp.route("/setup/copy", methods=["GET", "POST"])
def setup_sync() -> Any:
    """Step 3: where a copy goes. The settings page uses it too (?from=settings), to change the connection later."""
    later = request.values.get("from") == "settings"
    error = ""
    if request.method == "POST":
        try:
            done = connect_sync(request.form)
            if request.form.get("mode", "off") != "off" or later:
                flash(done, "ok")
            return redirect(url_for("settings.page", _anchor="sync") if later else url_for("settings.setup_accounts"))
        except ActionError as exc:
            error = str(exc)
    outside = sum(len(store.outside_reviews(paper)) for paper in common.papers())
    values = _github_values()
    return _wizard("settings.setup_sync", error, later=later, gh=github.gh_status() if values["git"] else {},
                   state=common.sync_state(), cloud=cloud_service(ws().root), outside=outside,
                   exposed=not security.is_private_connection(), **values)


@bp.route("/setup/accounts", methods=["GET", "POST"])
def setup_accounts() -> Any:
    """Step 4: OpenReview and Overleaf, both optional."""
    error = ""
    if request.method == "POST":
        try:
            flash(save_token("overleaf", request.form), "ok")
            return redirect(url_for("settings.setup_accounts"))
        except ActionError as exc:
            error = str(exc)
    return _wizard("settings.setup_accounts", error, **_account_values())


def _field_values() -> dict:
    """What the forms for the fields and the time zone show. `follows` is True while no zone was chosen."""
    stored, _ = ws().optional_yaml(ws().settings_file)
    current = ws().settings()
    zone = current["timezone"]
    return {"presets": config.PRESETS, "chosen": current["fields"], "zones": zone_choices(zone), "zone": zone,
            "system_zone": system_zone(), "follows": not stored.get("timezone")}


def _github_values() -> dict:
    """What the form that connects GitHub shows. `used_login` is "gh" or "token" when it is connected already."""
    return {"git": bool(gitcmd.git_path()), "repo": github.DEFAULT_REPO, "github_token": token_place(vault.where("github")),
            "used_login": cfg().data["sync"]["login"],
            "pages": {"repo": github.NEW_REPO_PAGE, "token": github.NEW_TOKEN_PAGE, "command": github.SIGN_IN_COMMAND}}


def _account_values() -> dict:
    return {"openreview": openreview.status(cfg()), "token_place": token_place,
            "exposed": not security.is_private_connection(),
            "overleaf": {**overleaf.status(cfg()), "token_page": overleaf.TOKEN_PAGE, "help_page": overleaf.HELP_PAGE}}


# ---------------------------------------------------------------- settings
@bp.get("/settings")
def page() -> str:
    folder = ws()
    outside = sum(len(store.outside_reviews(paper)) for paper in common.papers())
    return render_template("settings.html", settings=folder.settings(), outside=outside, version=__version__,
                           links=_project_links(), licences=sorted(p.name for p in LICENCES.glob("*.txt")),
                           log_file=current_app.extensions["paperdesk"]["log_file"], config_dir=config_dir(),
                           github_token=vault.where("github") if not common.demo() else None,
                           **_field_values(), **_account_values())


@bp.post("/settings")
def save() -> Response:
    """Save one section. Each has its own form, so that a change in one never touches another."""
    section = request.form.get("section", "")
    try:
        if section == "fields":
            ws().save_settings({"fields": _fields(request.form)})
            fetch_first(ws())
        elif section == "timezone":
            ws().save_settings({"timezone": _zone(request.form)})
        elif section == "estimates":
            ws().save_settings({"show_estimates": bool(request.form.get("show_estimates"))})
        else:
            abort(400)
        flash("Settings saved", "ok")
    except ActionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("settings.page", _anchor=section))


@bp.post("/settings/token/<any(github, overleaf):name>")
def token(name: str) -> Response:
    try:
        if common.demo():
            raise ActionError("Accounts are not part of the demo. Leave the demo first.")
        if request.form.get("op") == "remove":
            vault.remove(name)
            flash(f"{TOKENS[name]} token removed from this computer. You can also revoke it on the {TOKENS[name]} site.", "ok")
        else:
            flash(save_token(name, request.form), "ok")
    except ActionError as exc:
        flash(str(exc), "error")
    return back("settings.page", _anchor=name if name == "overleaf" else "sync")


@bp.post("/settings/adopt")
def adopt() -> Response:
    try:
        count = store.adopt_all(ws())
        flash(f"Copied {count} review text{'s' if count != 1 else ''} into the data folder", "ok")
    except ActionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("settings.page", _anchor="folder"))


def _project_links() -> dict[str, str]:
    """The addresses of the project, as pyproject.toml gives them. Empty when Paperdesk runs without being installed."""
    try:
        lines = importlib.metadata.metadata("paperdesk").get_all("Project-URL") or []
    except importlib.metadata.PackageNotFoundError:
        return {}
    return dict(line.split(", ", 1) for line in lines if ", " in line)


@bp.get("/licences/<name>")
def licence(name: str) -> Response:
    if name not in {path.name for path in LICENCES.glob("*.txt")}:
        abort(404)
    return send_file(LICENCES / name, mimetype="text/plain; charset=utf-8")


# ---------------------------------------------------------------- sync and conflicts
@bp.post("/sync")
def sync_now() -> Response:
    try:
        need_sync().now()
        state = common.sync_state()
        flash(state["message"], "error" if state["tone"] == "danger" else "ok")
    except ActionError as exc:
        flash(str(exc), "error")
    return back("settings.page", _anchor="sync")


@bp.post("/sync/off")
def sync_off() -> Response:
    try:
        need_sync().turn_off()
        flash("Disconnected. Your papers stay on this computer, and the repository keeps what it has.", "ok")
    except ActionError as exc:
        flash(str(exc), "error")
    return redirect(url_for("settings.page", _anchor="sync"))


@bp.get("/conflicts")
def conflicts() -> str:
    return render_template("conflicts.html", conflicts=sync().conflicts() if sync() is not None else [])


@bp.post("/conflicts/<conflict_id>")
def resolve(conflict_id: str) -> Response:
    keep = request.form.get("keep", "")
    try:
        need_sync().resolve(conflict_id, keep)
        flash("Kept the version in use" if keep == "mine" else "Took over the other version", "ok")
    except ActionError as exc:
        flash(str(exc), "error")
    more = common.sync_state()["conflicts"]
    return redirect(url_for("settings.conflicts" if more else "papers.index"))


@bp.get("/status")
def status() -> Response:
    """What can change while a page is open."""
    state = common.sync_state()
    return jsonify(fetching=venues.refreshing(ws()), line=state["line"], tone=state["tone"])


# ---------------------------------------------------------------- export
def exported_files(root: Path) -> Iterator[Path]:
    """Every file of the data folder but the parts that belong to this computer (.local) and to git. Links are left out: the
    archive must not hold a file from outside the folder."""
    for folder, names, files in os.walk(root):
        names[:] = sorted(n for n in names if n != ".git" and not (n == ".local" and Path(folder) == root))
        for name in sorted(files):
            path = Path(folder, name)
            if name != ".git" and not name.endswith(".tmp") and path.is_file() and not path.is_symlink():
                yield path


@bp.get("/export.zip")
def export() -> Response:
    """The data folder as a zip. It goes through a temporary file, because kept PDFs can make it larger than the memory."""
    root, name = ws().root, f"paperdesk-{dt.date.today().isoformat()}"
    out = tempfile.TemporaryFile()  # noqa: SIM115  (send_file closes it after the download)
    try:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as archive:
            for path in exported_files(root):
                try:
                    archive.write(path, PurePath(name, path.relative_to(root)))
                except FileNotFoundError:               # removed at this moment
                    continue
    except OSError as exc:
        out.close()
        raise ActionError(f"The export could not be written: {exc.strerror or exc}. Is the disk full?") from exc
    out.seek(0)
    return send_file(out, mimetype="application/zip", as_attachment=True, download_name=f"{name}.zip")


# ---------------------------------------------------------------- the demo
@bp.post("/demo")
def demo() -> Response:
    """Show the invented papers. Deadlines come from the user's own venue data, when there is some."""
    source = venues.catalog_file(ws())
    try:
        common.open_demo(invented.build)
        target = venues.catalog_file(ws())
        if source != target and source.is_file() and not target.exists():
            shutil.copyfile(source, target)
        fetch_first(ws())
    except OSError as exc:
        raise ActionError(f"The demo could not be made: {exc.strerror or exc}.") from exc
    return redirect(url_for("papers.index"))


@bp.post("/demo/end")
def demo_end() -> Response:
    common.close_demo()
    return redirect(url_for("papers.index"))
