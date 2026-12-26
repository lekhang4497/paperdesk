"""The command line.

  paperdesk                             start the web app and open it in the browser (same as `paperdesk serve`)
  paperdesk serve [--host H] [--port N] [--no-browser] [--password-file F] [--allow-host NAME]
  paperdesk demo [--port N]             the web app with invented papers, in a temporary folder
  paperdesk setup --data FOLDER         choose or create the folder for your papers
  paperdesk add NAME [--title T] [--area A] [--id ID]
  paperdesk list                        papers and their status
  paperdesk show PAPER                  one paper: links, current submission, scores, estimate
  paperdesk deadlines [--days N] [--mine]
  paperdesk suggest PAPER               where the paper can go next
  paperdesk import FILE [--paper PAPER] [--yes]
                                        reviews from an OpenReview page saved as PDF or JSON
  paperdesk refresh                     fetch conference deadlines and acceptance rates
  paperdesk sync                        exchange changes with your repository now
  paperdesk where                       the folders Paperdesk uses
  paperdesk doctor                      what works on this computer, to read or to paste into an issue
  paperdesk --version

Every command takes --data FOLDER, before or after its name, to work on another data folder than the usual one.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import getpass
import importlib.metadata
import logging
import os
import platform
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import webbrowser
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__, config, estimate, logs, store, venues
from .errors import ActionError
from .timezones import is_zone
from .userconfig import UserConfig, config_dir, default_data_dir, resolve_data_dir
from .workspace import Workspace

if TYPE_CHECKING:
    from flask import Flask

log = logging.getLogger(__name__)
DEFAULT_PORT = 8730


# ---------------------------------------------------------------- the data folder
def holds_files(root: Path) -> bool:
    """False when a new data folder can be made at `root`: it does not exist or is empty."""
    try:
        return root.exists() and (not root.is_dir() or any(root.iterdir()))
    except OSError as exc:
        raise ActionError(f"The folder {root} cannot be opened: {exc.strerror or exc}.") from exc


def open_workspace(args: argparse.Namespace, cfg: UserConfig) -> Workspace | None:
    """The data folder of this command, or None when Paperdesk is not set up yet.

    A folder named with --data or $PAPERDESK_HOME is made when it does not exist or is empty. One that holds something else
    is refused: an empty Paperdesk inside the wrong folder looks as if every paper was gone.
    """
    root = resolve_data_dir(args.data, cfg)
    if root is None:
        return None
    ws = Workspace(root)
    named = bool(args.data or os.environ.get("PAPERDESK_HOME"))
    if named and not holds_files(root):
        return Workspace.create(root)
    problem = ws.problem()
    if problem:
        raise ActionError(f"{problem} Choose the folder with: paperdesk setup --data FOLDER")
    return Workspace.create(root)       # adds what an older folder lacks, such as the .gitignore for .local/


def need_workspace(args: argparse.Namespace, cfg: UserConfig) -> Workspace:
    ws = open_workspace(args, cfg)
    if ws is None:
        raise ActionError(f"Paperdesk is not set up yet. Run: paperdesk setup --data {default_data_dir()}")
    return ws


def load_paper(ws: Workspace, wanted: str) -> dict:
    """A paper by its id or, regardless of case, by its name when only one has it."""
    slug = wanted if store.exists(ws, wanted) else wanted.lower()
    if not store.exists(ws, slug):
        named = [paper["slug"] for paper in store.load_all(ws) if paper["name"].casefold() == wanted.strip().casefold()]
        if len(named) != 1:
            several = f"There are several papers called '{wanted}': {', '.join(named)}. Use the id."
            raise ActionError(several if named else f"There is no paper called '{wanted}'. See: paperdesk list")
        slug = named[0]
    return store.load(ws, slug)


def warn_broken(ws: Workspace) -> None:
    for item in store.broken(ws):
        print(f"Cannot be read: {item['file']}: {item['error']}", file=sys.stderr)


# ---------------------------------------------------------------- commands
def cmd_setup(args: argparse.Namespace, cfg: UserConfig) -> None:
    root = resolve_data_dir(args.data, cfg) or default_data_dir()
    if holds_files(root):
        if root.is_dir() and not Workspace(root).is_valid():
            raise ActionError(f"{root} holds other files. Choose an empty or new folder, or an existing Paperdesk folder.")
        problem = Workspace(root).problem()
        if problem:
            raise ActionError(problem)
    ws = Workspace.create(root)
    if args.field:
        ws.save_settings({**ws.settings(), "fields": args.field})
    cfg.data["data_dir"] = str(root)
    cfg.save()
    print(f"Your papers are kept in {root}\nStart Paperdesk with: paperdesk")


def cmd_where(args: argparse.Namespace, cfg: UserConfig) -> None:
    root = resolve_data_dir(args.data, cfg)
    print(f"Data folder:   {root or 'not chosen yet (paperdesk setup)'}")
    print(f"Settings:      {config_dir()}")
    if root:
        print(f"Log file:      {Workspace(root).local / 'paperdesk.log'}")


def cmd_add(args: argparse.Namespace, cfg: UserConfig) -> None:
    ws = need_workspace(args, cfg)
    name = store.clean_text(args.name)
    if not name:
        raise ActionError("Give the paper a short name, such as: paperdesk add Lantern")
    paper = store.create(ws, store.slugify(args.id) if args.id else None, name, args.title, args.area)
    print(f"Added {paper['name']}. Its id is {paper['slug']}; see it with: paperdesk show {paper['slug']}")


def cmd_list(args: argparse.Namespace, cfg: UserConfig) -> None:
    ws = need_workspace(args, cfg)
    papers = store.load_all(ws)
    warn_broken(ws)
    if not papers:
        print("No papers yet. Add one with: paperdesk add NAME, or in the web app: paperdesk")
        return
    for paper in papers:
        sub = store.current(paper)
        where = (sub["commitment"].get("venue") or store.venue_label(sub)) if sub else ""
        scores = " / ".join(f"{s:g}" for s in store.primary_scores(sub)) if sub else ""
        name = f"  ({paper['name']})" if paper["name"].casefold() != paper["slug"] else ""
        print(f"{paper['slug']:<16} {config.STATUSES[paper['status']]['label']:<18} {where:<22} {scores}{name}".rstrip())


def cmd_show(args: argparse.Namespace, cfg: UserConfig) -> None:
    ws = need_workspace(args, cfg)
    paper = load_paper(ws, args.paper)
    named = paper["title"].startswith(paper["name"])            # many titles start with the short name
    print(paper["title"] if named else ": ".join(filter(None, (paper["name"], paper["title"]))))
    print(f"Status: {config.STATUSES[paper['status']]['label']} (round {paper['round']})")
    for label, value in (("Folders", ", ".join(paper["project"]["dirs"])), ("Repository", paper["project"]["github"]),
                         ("Overleaf", paper["paper"]["overleaf"]), ("LaTeX", paper["paper"]["latex_dir"]),
                         ("PDF", paper["paper"]["pdf"])):
        if value:
            print(f"{label}: {value}")
    sub = store.current(paper)
    if not sub:
        return
    print(f"Submission: {store.venue_label(sub)}" + (f" #{sub['number']}" if sub.get("number") else "")
          + (f", submitted {sub['submitted']}" if sub.get("submitted") else "")
          + (f", committed to {sub['commitment']['venue']}" if sub["commitment"].get("venue") else ""))
    for review in sub["reviews"]:
        print(f"  {review['reviewer']}: " + ", ".join(f"{k} {v:g}" for k, v in review["scores"].items()))
    open_still = paper["status"] not in ("accepted", "published")
    guess = estimate.estimate(ws, sub) if open_still and sub["reviews"] and ws.settings()["show_estimates"] else None
    if guess:
        print(f"Estimate: {guess['verdict']}")
        for row in guess["rows"]:
            span = guess.get("range", {}).get({"Main conference": "main"}.get(row["label"], ""))
            spread = f"  ({estimate.chances(span)} across editions)" if span else ""
            print(f"  {row['label']}: {estimate.chance(row['p'])}{spread}")
        if guess["rows"]:
            print("  This is a rough model, not a prediction by the venue. The web app says what it is based on.")
    for note in estimate.insights(sub):
        print(f"  - {note}")


def cmd_deadlines(args: argparse.Namespace, cfg: UserConfig) -> None:
    from .web.papers import relevant_events

    ws = need_workspace(args, cfg)
    settings, papers = ws.settings(), store.load_all(ws)
    warn_broken(ws)
    if not venues.catalog(ws)["venues"]:
        print("No venue data yet. Run: paperdesk refresh")
    events = venues.upcoming(ws, settings, papers, days=args.days)
    if args.mine:
        events = relevant_events(papers, events)
    if not events:
        print(f"Nothing in the next {args.days} days" + (" for your papers." if args.mine else " at the venues you watch."))
    for event in events:
        print(f"{event['local']:%Y-%m-%d %H:%M}  {event['days']:>4}d  {event['venue']:<20} {event['label']}")


def cmd_suggest(args: argparse.Namespace, cfg: UserConfig) -> None:
    ws = need_workspace(args, cfg)
    plan = estimate.suggest(ws, load_paper(ws, args.paper), ws.settings())
    for item in plan["commits"]:
        print(f"commit  {item['venue']:<16} by {item['event']['local']:%Y-%m-%d %H:%M} ({item['days']}d)")
    if plan["commits"] and plan["commits"][0]["estimate"]:
        print(f"        with the current scores: {plan['commits'][0]['estimate']['verdict']}")
    for item in plan["options"][: args.top]:
        rate = f"{item['rate']['rate']:.1%} ({item['rate']['year']})" if item["rate"] else "-"
        fit = ",".join(item["fit"]) or ("-" if plan["has_areas"] else "?")
        print(f"submit  {item['venue']:<16} {item['event']['local']:%Y-%m-%d %H:%M} ({item['days']:>3}d)  tier {item['tier']}  "
              f"accepts {rate:<14} fit {fit}")
    if not plan["commits"] and not plan["options"]:
        print("No open deadline among the venues you watch. Fetch the venue data (paperdesk refresh) or watch more venues.")


def cmd_refresh(args: argparse.Namespace, cfg: UserConfig) -> None:
    result = venues.refresh(need_workspace(args, cfg))
    print(f"{result['venues']} venues, {result['arr_cycles']} ARR cycles.")
    for error in result["errors"]:
        print(f"Could not fetch {error}", file=sys.stderr)


def cmd_import(args: argparse.Namespace, cfg: UserConfig) -> None:
    """Show what the file would change, ask, then import it. The same code as the Import page."""
    from . import importers

    ws = need_workspace(args, cfg)
    if args.paper:
        args.paper = load_paper(ws, args.paper)["slug"]
    file = Path(args.file).expanduser()
    try:
        data = file.read_bytes()
    except OSError as exc:
        raise ActionError(f"{file} cannot be read: {exc.strerror or exc}.") from exc
    found = importers.load_file(file.name, data)
    slug = args.paper or importers.match_paper(ws, found)
    plan = importers.plan(ws, found, slug)
    place = " ".join(filter(None, (found.get("venue"), found.get("edition"))))
    print(f"{found.get('title') or 'A paper without a title'}" + (f" ({place})" if place else ""))
    print("Goes to a new paper" if plan["new_paper"] else f"Goes to the paper {slug}")
    namesake = importers.namesake(ws, found.get("title") or "") if plan["new_paper"] else ""
    if namesake:
        print(f"  Note: {namesake} If it is the same one, use --paper with its id from: paperdesk list")
    for warning in [*(found.get("warnings") or []), *plan.get("warnings", [])]:
        print(f"  Note: {warning}")
    if not plan["changes"]:
        print("Nothing new in this file.")
        return
    for change in plan["changes"]:
        print(f"  - {change}")
    if not args.yes and not confirm("Import this?"):
        print("Nothing was imported.")
        return
    slug = importers.apply(ws, found, slug)
    print(f"Imported. See it with: paperdesk show {slug}")


def confirm(question: str) -> bool:
    """Ask on the terminal. Only a clear yes counts; without a terminal there is nobody to ask."""
    if not sys.stdin or not sys.stdin.isatty():
        raise ActionError("Nothing was imported, because there is no terminal to ask you on. Add --yes to import without asking.")
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


# ---------------------------------------------------------------- sync
def cmd_sync(args: argparse.Namespace, cfg: UserConfig) -> None:
    from .gitsync import Sync

    ws = need_workspace(args, cfg)
    if cfg.data["sync"]["mode"] == "off":
        raise ActionError("Sync is off: your papers are only on this computer. Turn it on in the settings of the web app.")
    state = Sync(ws, cfg).now()
    if state["status"] not in ("ok", "pending", "conflict"):        # with a conflict both sides did exchange their changes
        raise ActionError(state["message"])
    print(state["message"] + ("\nChoose on the Papers page: paperdesk" if state["status"] == "conflict" else ""))


# ---------------------------------------------------------------- the server
def read_password(args: argparse.Namespace) -> str | None:
    """$PAPERDESK_PASSWORD, or the first line of --password-file. Never an option: options are visible to every user."""
    if args.password_file:
        try:
            # utf-8-sig: Windows editors may put an invisible mark at the start, which is not part of the password
            lines = Path(args.password_file).expanduser().read_text(encoding="utf-8-sig").splitlines()
        except OSError as exc:
            raise ActionError(f"The password file cannot be read: {exc.strerror}") from exc
        except UnicodeDecodeError as exc:
            raise ActionError("The password file is not in UTF-8. Save it again in a text editor with the encoding UTF-8 "
                              "(the > of Windows PowerShell writes another one).") from exc
        if not lines or not lines[0].strip():
            raise ActionError("The password file is empty. Put the password on its first line.")
        return lines[0].strip()
    return os.environ.get("PAPERDESK_PASSWORD") or None


def can_open_browser() -> bool:
    """False on a server or in an SSH session, where the default 'browser' may be a text program in this terminal."""
    if os.environ.get("SSH_CONNECTION"):
        return False
    return sys.platform in ("win32", "darwin") or bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def cmd_serve(args: argparse.Namespace, cfg: UserConfig) -> None:
    from .web.security import is_local_address

    check_address(args)
    password = read_password(args)
    if not is_local_address(args.host) and not password:
        raise ActionError(f"With --host {args.host} other computers can reach your papers and reviews, so a password is needed. "
                          "Set PAPERDESK_PASSWORD or use --password-file. The connection itself is not encrypted.")
    ws = open_workspace(args, cfg)
    log_file = logs.start((ws.local if ws else config_dir()) / "paperdesk.log")
    run_app(args, ws, cfg, password, start_sync(ws, cfg), log_file)


def cmd_demo(args: argparse.Namespace, _: None) -> None:
    """The web app on invented papers. The user's own folder, settings, tokens and keyring are not touched: the demo gets its
    own config folder, and what is done in it is gone when it stops, unless --data names a folder to keep it in."""
    from . import demo

    check_address(args)
    for name in ("GITHUB", "OVERLEAF", "OPENREVIEW"):
        os.environ.pop(f"PAPERDESK_{name}_TOKEN", None)
    with tempfile.TemporaryDirectory(prefix="paperdesk-demo-", ignore_cleanup_errors=True) as folder:
        os.environ["PAPERDESK_CONFIG"] = str(Path(folder) / "config")
        os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
        root = Path(args.data).expanduser() if args.data else Path(folder) / "Paperdesk"
        if holds_files(root):
            raise ActionError(f"{root} is not empty. The demo needs a new or empty folder.")
        ws = demo.build(root)
        cfg = UserConfig.load()
        cfg.data["data_dir"] = str(ws.root)
        cfg.save()
        try:
            run_app(args, ws, cfg, None, None, logs.start(ws.local / "paperdesk.log"), demo=True)
        finally:
            logging.shutdown()      # closes the log file: Windows does not delete a folder with an open file in it


def check_address(args: argparse.Namespace) -> None:
    """Refuse what cannot work, before anything is opened."""
    if args.port is not None and not 0 <= args.port <= 65535:
        raise ActionError(f"There is no port {args.port}. Choose one from 1024 to 65535, such as {DEFAULT_PORT}.")
    if ":" in args.host:
        raise ActionError("IPv6 addresses are not supported. Use --host 127.0.0.1.")


def start_sync(ws: Workspace | None, cfg: UserConfig) -> Any:
    """The running gitsync.Sync, or None before setup. With sync switched off it costs nothing, and without git it only says so.
    One that cannot start must not keep the papers from the user."""
    if ws is None:
        return None
    try:
        from .gitsync import Sync

        sync = Sync(ws, cfg)
        sync.start()
        return sync
    except Exception:  # noqa: BLE001
        log.exception("The sync could not start")
        return None


def stop_sync(app: Flask) -> None:
    """Stop the sync that runs now, which pushes what is waiting. The settings page can have replaced the first one, and while
    the demo is open in the app the user's own one is put aside."""
    box = app.extensions["paperdesk"]
    for sync in (box.get("sync"), (box.get("own") or {}).get("sync")):
        if sync is not None:
            try:
                sync.stop()
            except Exception:  # noqa: BLE001
                log.exception("The sync did not stop cleanly")


@contextlib.contextmanager
def stop_on_signals() -> Iterator[None]:
    """Let SIGTERM (a service that stops, a shutdown) and SIGHUP (a closed terminal) end the server like Ctrl+C does, so that
    the last changes are still pushed. Python would otherwise end at once, without any clean-up."""
    def stop(number: int, frame: object) -> None:
        for one in before:                      # a second signal while cleaning up must not interrupt the push
            signal.signal(one, signal.SIG_IGN)
        raise SystemExit(0)

    before: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():       # Python allows it nowhere else
        numbers = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP", "SIGBREAK") if hasattr(signal, name)]
        before.update({number: signal.signal(number, stop) for number in numbers})
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def _answers(port: int) -> bool:
    """Whether a program on this computer listens on the port."""
    with socket.socket() as probe:
        probe.settimeout(0.3)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def open_port(app: Flask, host: str, port: int | None) -> Any:
    """The waitress server on `port`, or without one on the first free port from DEFAULT_PORT on."""
    from waitress.server import create_server

    ports = [port] if port is not None else [*range(DEFAULT_PORT, DEFAULT_PORT + 10)]
    # A web server on this computer may add HTTPS; then the pages need not warn about an open connection. Nothing else is
    # taken from such a header, and one that comes from another computer does not count.
    behind = {"trusted_proxy": "127.0.0.1", "trusted_proxy_headers": {"x-forwarded-proto"}}
    for number in ports:
        if port is None and _answers(number):       # on Windows a second program could take the port all the same
            print(f"Port {number} is in use, perhaps by another Paperdesk.")
            continue
        try:
            return create_server(app, host=host, port=number, threads=8, ident=None, **behind)
        except OSError as exc:
            if number == ports[-1]:
                raise ActionError(f"Port {number} cannot be used: {exc.strerror or exc}. "
                                  "Choose another one with --port.") from exc
    raise ActionError(f"The ports {ports[0]} to {ports[-1]} are all in use. Choose another one with --port.")


def run_app(args: argparse.Namespace, ws: Workspace | None, cfg: UserConfig, password: str | None, sync: Any, log_file: Path,
            demo: bool = False) -> None:
    """Serve the app until Ctrl+C or a signal, then stop the sync."""
    from .web import create_app
    from .web.security import ANY_ADDRESS

    logging.getLogger("waitress.queue").setLevel(logging.ERROR)     # "queue depth" is not a problem of the user
    app = create_app(ws, cfg, password, sync, hosts=[args.host, *args.allow_host], log_file=log_file)
    app.config["DEMO"] = demo
    with stop_on_signals():
        server = None
        try:
            server = open_port(app, args.host, args.port)
            shown = "127.0.0.1" if args.host in ANY_ADDRESS else args.host
            address = f"http://{shown}:{server.effective_port}"
            place = "\nThe papers in it are invented." if demo else f"\nYour papers are in {ws.root}" if ws else ""
            print(f"Paperdesk is running at {address}{place}\nPress Ctrl+C to stop.", flush=True)
            if ws and venues.is_old(ws):
                venues.refresh_in_background(ws)            # the pages say "Fetching deadlines..."
            if not args.no_browser and can_open_browser():
                threading.Timer(0.3, webbrowser.open, [address]).start()
            server.run()
        finally:
            if server is not None:
                server.close()
            stop_sync(app)


# ---------------------------------------------------------------- doctor
def cmd_doctor(args: argparse.Namespace, _: None) -> None:
    """What works on this computer. Made to be pasted into an issue: no paper names, no addresses, no tokens, and the home
    folder is written as ~. Every check stands alone, because doctor is for when something is broken."""
    print(logs.redact(report(args)))


def report(args: argparse.Namespace) -> str:
    try:
        cfg, settings = UserConfig.load(), _private(config_dir())
    except ActionError:
        cfg, settings = None, f"{_private(config_dir())}, but config.yaml in it cannot be read"
    root = resolve_data_dir(args.data, cfg or UserConfig(config_dir() / "config.yaml", {}))
    ws = Workspace(root) if root else None
    folder_problem = _folder_problem(ws)
    lines: list[tuple[str, Callable[[], str]]] = [
        ("Paperdesk", lambda: __version__),
        ("Python", lambda: f"{platform.python_version()} on {platform.platform()}"),
        ("Libraries", _libraries),
        ("Time zones", lambda: "found" if is_zone("Asia/Tokyo") else "not found, so times are shown in UTC"),
        ("git", _git),
        ("gh", _gh),
        ("Settings", lambda: settings),
        ("Data folder", lambda: folder_problem or _folder(ws)),
    ]
    if ws and not folder_problem:
        lines += [("Papers", lambda: _papers(ws)), ("Venue data", lambda: _venue_data(ws)), ("Sync", lambda: _sync(ws, cfg))]
    log_folder = ws.local if ws and not folder_problem else config_dir()
    lines += [("Tokens", _tokens), ("Log", lambda: _log_errors(log_folder / "paperdesk.log"))]
    width = max(len(name) for name, _ in lines)
    shown = [f"{name:<{width}}  {_answer(check)}" for name, check in lines]
    return "\n".join([*shown, "", "This report holds no paper names and no tokens. You can paste it into an issue."])


def _answer(check: Callable[[], str]) -> str:
    try:
        return check()
    except Exception as exc:  # noqa: BLE001  (its text could name a paper)
        return f"could not be checked ({type(exc).__name__})"


def _private(path: Path) -> str:
    """A path without the user's name: the home folder is ~, and the name is hidden in paths outside of it."""
    text = str(path)
    for home in (str(Path.home()), str(Path.home().resolve())):
        if text == home or text.startswith(home + os.sep):
            return "~" + text[len(home):]
    with contextlib.suppress(Exception):        # no user name on this computer
        user = getpass.getuser()
        text = os.sep.join("<user>" if part == user else part for part in text.split(os.sep))
    return text


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def _libraries() -> str:
    found = []
    for name in ("flask", "waitress", "pypdf", "filelock", "keyring"):
        try:
            found.append(f"{name} {importlib.metadata.version(name)}")
        except importlib.metadata.PackageNotFoundError:
            found.append(f"no {name}")
    return ", ".join(found)


def _git() -> str:
    from .gitcmd import git_path

    program = git_path()
    if program is None:
        return "not found (only needed for sync and Overleaf)"
    done = subprocess.run([program, "--version"], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    return done.stdout.strip().removeprefix("git version ") or "does not answer"


def _gh() -> str:
    from .github import gh_status

    status = gh_status()
    if not status["installed"]:
        return "not found (optional)"
    return "signed in to GitHub" if status["login"] else "found, but not signed in to GitHub"


def _folder_problem(ws: Workspace | None) -> str:
    """Why there is no data folder to look into, or ''."""
    if ws is None:
        return "not chosen yet (paperdesk setup)"
    if not ws.root.exists():
        return f"{_private(ws.root)}, which does not exist. Is it on a disk that is not connected?"
    if ws.problem():
        return f"{_private(ws.root)}, which is not a data folder that this version can use"
    return ""


def _folder(ws: Workspace) -> str:
    from .gitsync import outer_repository

    notes = [_private(ws.root)]
    if not os.access(ws.root, os.W_OK):
        notes.append("cannot be written")
    if outer_repository(ws.root):
        notes.append("inside another git repository, so sync does not run")
    return ", ".join(notes)


def _papers(ws: Workspace) -> str:
    """Counts only. What is wrong with a file can quote a reviewer or a deadline, so `paperdesk list` shows that."""
    bad = [item["file"] for item in store.broken(ws)]
    papers = sum(file.startswith("papers/") for file in bad)
    problems = [f"{papers} cannot be read"] if papers else []
    problems += [f"{file} has a problem" for file in bad if not file.startswith("papers/")]
    text = ", ".join([str(len(store.load_all(ws))), *problems])
    return f"{text} (paperdesk list says why)" if problems else text


def _day(moment: str | None) -> str:
    return dt.datetime.fromisoformat(moment or "").astimezone().date().isoformat()


def _venue_data(ws: Workspace) -> str:
    data = venues.catalog(ws)
    if not data["venues"]:
        return "none yet (paperdesk refresh)"
    return f"{len(data['venues'])} venues, {len(data['arr']['cycles'])} ARR cycles, from {_day(data['fetched'])}"


def _sync(ws: Workspace, cfg: UserConfig | None) -> str:
    """Without the state's message and address, which can name the repository."""
    if cfg is None:
        return "unknown, because config.yaml cannot be read"
    mode = cfg.data["sync"]["mode"]
    if mode == "off":
        return "off"
    from .gitsync import Sync

    state = Sync(ws, cfg).state()
    return f"{mode}, {state['status']}, {_count(state['ahead'], 'change')} waiting, {state['conflicts']} in conflict"


def _tokens() -> str:
    from . import vault

    places = {"environment": "from the environment", "keyring": "in the system keyring", "file": "in a private file"}
    found = ((name, vault.where(name)) for name in ("github", "overleaf", "openreview"))
    return ", ".join(f"{name} {places.get(where, where) if where else 'none'}" for name, where in found)


def _log_errors(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as lines:
            count = sum(" ERROR " in line for line in lines)
    except FileNotFoundError:
        return f"{_private(path)}, empty"
    return f"{_private(path)}, {_count(count, 'error')}" + (" (it can name papers: read it before you share it)" if count else "")


# ---------------------------------------------------------------- arguments
def build_parser() -> argparse.ArgumentParser:
    text = (__doc__ or "").partition("\n\n")[2]
    parser = argparse.ArgumentParser(prog="paperdesk", description=text, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"paperdesk {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func: Callable, text: str, *more: argparse.ArgumentParser,
            data: str = "the data folder (default: the one chosen at setup)") -> argparse.ArgumentParser:
        command = commands.add_parser(name, parents=more, help=text, description=text[0].upper() + text[1:] + ".")
        command.add_argument("--data", metavar="FOLDER", help=data)
        command.set_defaults(func=func)
        return command

    web = argparse.ArgumentParser(add_help=False)
    web.add_argument("--port", type=int, help=f"default {DEFAULT_PORT}, or the next free one")
    web.add_argument("--no-browser", action="store_true", help="do not open the browser")
    serve = add("serve", cmd_serve, "start the web app", web)
    serve.add_argument("--host", default="127.0.0.1", help="address to listen on; anything but this computer needs a password")
    serve.add_argument("--password-file", metavar="FILE", help="file whose first line is the password")
    serve.add_argument("--allow-host", metavar="NAME", action="append", default=[],
                       help="another name the app is opened under, e.g. my-desktop.lan; can be repeated")
    demo = add("demo", cmd_demo, "the web app with invented papers; your own are not touched", web,
               data="keep the invented papers in this new or empty folder (default: a temporary one)")
    demo.set_defaults(host="127.0.0.1", allow_host=[])
    setup = add("setup", cmd_setup, "choose or create the data folder")
    setup.add_argument("--field", action="append", choices=list(config.PRESETS), help="your field; can be repeated")
    add("where", cmd_where, "show the folders Paperdesk uses")
    paper = add("add", cmd_add, "add a paper")
    paper.add_argument("name", help="a short name, such as Lantern")
    paper.add_argument("--title", default="", help="the full title")
    paper.add_argument("--area", action="append", choices=list(config.AREAS), help="used to suggest venues; can be repeated")
    paper.add_argument("--id", help="the name of its file; made from the name when left out")
    add("list", cmd_list, "papers and their status")
    add("show", cmd_show, "one paper").add_argument("paper")
    deadlines = add("deadlines", cmd_deadlines, "upcoming deadlines in your time zone")
    deadlines.add_argument("--days", type=int, default=120)
    deadlines.add_argument("--mine", action="store_true", help="only deadlines that concern your papers")
    suggest = add("suggest", cmd_suggest, "where a paper can go next")
    suggest.add_argument("paper")
    suggest.add_argument("--top", type=int, default=10)
    add("refresh", cmd_refresh, "fetch the venue data")
    imported = add("import", cmd_import, "import reviews from an OpenReview page that was saved as PDF or JSON")
    imported.add_argument("file")
    imported.add_argument("--paper", metavar="PAPER", help="the paper it belongs to (default: found by itself, or a new one)")
    imported.add_argument("--yes", action="store_true", help="do not ask before importing")
    add("sync", cmd_sync, "exchange changes with your repository now")
    add("doctor", cmd_doctor, "show what works on this computer, to read or to paste into an issue")
    return parser


def _with_command(argv: list[str]) -> list[str]:
    """The arguments with the command first: `serve` when there is none, and a --data in front of it moved behind it."""
    data: list[str] = []
    while argv and argv[0].split("=")[0] == "--data":
        size = 1 if "=" in argv[0] else 2
        data, argv = data + argv[:size], argv[size:]
    if not argv or (argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version")):
        argv = ["serve", *argv]
    return [argv[0], *data, *argv[1:]]


def find_certificates() -> None:
    """The Python of python.org knows no certificates on a Mac until a script beside it was run, and then no https address
    can be opened. macOS has a list of its own."""
    if sys.platform == "darwin" and ssl.get_default_verify_paths().cafile is None:
        os.environ.setdefault("SSL_CERT_FILE", "/etc/ssl/cert.pem")


def main(argv: list[str] | None = None) -> int:
    """Run one command; without one, `serve`. Returns the exit code."""
    for stream in (sys.stdout, sys.stderr):     # a paper's name may have characters this terminal or file cannot hold
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(_with_command(sys.argv[1:] if argv is None else argv))
    find_certificates()
    try:
        # doctor must work when config.yaml is broken, and the demo must not touch the user's
        args.func(args, None if args.command in ("doctor", "demo") else UserConfig.load())
    except ActionError as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
