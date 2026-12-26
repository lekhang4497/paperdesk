"""First-run setup, settings, sync on the pages, conflicts, export, demo and the Overleaf buttons.

The sync is mostly a stand-in with the contract of gitsync.Sync; where git itself matters the real one runs against a folder.
"""
from __future__ import annotations

import copy
import datetime as dt
import io
import json
import logging
import re
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

from paperdesk import logs, overleaf, store, vault, venues
from paperdesk.errors import ActionError
from paperdesk.gitsync import Sync
from paperdesk.timezones import ago
from paperdesk.web import common, imports, settings
from paperdesk.workspace import Workspace

TOKEN = "github_pat_INVENTED0123456789"
SUBMISSION = {"venue": "ICLR", "form": "iclr", "keep_source": "1"}
PROJECT = "https://www.overleaf.com/project/0123456789abcdef01234567"


class FakeSync:
    """What the pages need from gitsync.Sync. `public` is a repository that it refuses, as the real one does."""

    made: list[FakeSync] = []

    def __init__(self, ws, cfg):
        self.ws, self.cfg, self.calls, self.answer = ws, cfg, [], {}
        FakeSync.made.append(self)

    def state(self):
        mode = self.cfg.data["sync"]["mode"]
        status = {"status": "off", "message": "Saved on this computer"} if mode == "off" else \
            {"status": "ok", "message": "Synced with GitHub 2 min ago"}
        return {"mode": mode, "ahead": 0, "last": None, "remote": self.cfg.data["sync"]["remote"], "link": "", "conflicts": 0,
                "name": "ada/paperdesk-data", "private": True, "skipped": [], "syncing": False, **status, **self.answer}

    def setup_github(self, repo, create=False, login="gh"):
        self.calls.append(("github", repo, create, login))
        if repo.endswith("public"):
            raise ActionError(f"{repo} is public")
        self.cfg.data["sync"] = {"mode": "github", "remote": f"https://github.com/{repo}.git", "login": login}
        self.cfg.save()

    def __getattr__(self, name):
        def call(*args):
            self.calls.append((name, *args))
        return call


@pytest.fixture
def fakes(monkeypatch):
    """No network and no GitHub: the sync is a stand-in and gh says that ada is signed in. Returns the list of what happened."""
    happened = []
    FakeSync.made = []
    monkeypatch.setattr(settings, "Sync", FakeSync)
    monkeypatch.setattr(settings.github, "gh_status", lambda: {"installed": True, "login": "ada", "id": 1, "error": None})
    monkeypatch.setattr(venues, "refresh_in_background", lambda ws: happened.append(("fetch", ws.root)))
    return happened


@pytest.fixture
def new_user(make_app, fakes):
    """The browser of somebody who has just started Paperdesk for the first time."""
    return make_app(ws=None).test_client()


@pytest.fixture
def synced(make_app, ws, cfg, fakes):
    """(client, sync) of a folder that is connected to GitHub."""
    cfg.data["data_dir"] = str(ws.root)
    cfg.data["sync"] = {"mode": "github", "remote": "https://github.com/ada/paperdesk-data.git", "login": "gh"}
    sync = FakeSync(ws, cfg)
    return make_app(sync=sync).test_client(), sync


def toast(page) -> str:
    return " ".join(re.findall(r'<div class="toast[^"]*".*?<span>(.*?)</span>', page.text, re.S))


def problem(page) -> str:
    found = re.search(r'id="problem".*?<div class="banner-body">(.*?)</div>', page.text, re.S)
    return found.group(1) if found else ""


# ---------------------------------------------------------------- the wizard
def test_the_wizard_from_the_first_start_to_the_papers(new_user, cfg, fakes, tmp_path):
    root = tmp_path / "my papers"
    assert new_user.get("/").location == "/setup"
    page = new_user.get("/setup")
    assert "Welcome to Paperdesk" in page.text and "sidebar" not in page.text
    answer = new_user.post("/setup", data={"kind": "new", "folder": f" {root} "})
    assert answer.location == "/setup/field" and Workspace(root).is_valid() and cfg.data["data_dir"] == str(root)
    assert ("fetch", root) in fakes                             # the deadlines are on their way while the user reads on
    page = new_user.get("/setup/field")
    assert "Computer vision" in page.text and "Asia/Tokyo" in page.text
    answer = new_user.post("/setup/field", data={"fields": ["cv", "ml", "astrology"], "timezone": "Asia/Tokyo"})
    assert answer.location == "/setup/copy"
    chosen = Workspace(root).settings()
    assert chosen["fields"] == ["ml", "cv"] and chosen["timezone"] == "Asia/Tokyo" and "CVPR" in chosen["watch"]
    assert "GitHub account ada" in new_user.get("/setup/copy").text
    assert new_user.post("/setup/copy", data={"mode": "off"}).location == "/setup/accounts"
    assert "Connect OpenReview" in new_user.get("/setup/accounts").text
    page = new_user.get("/")
    for text in ("No papers yet", "Import from OpenReview", "Add a paper", "See the demo", "Saved on this computer"):
        assert text in page.text


def test_the_log_moves_to_the_folder_that_was_chosen(make_app, fakes, tmp_path):
    """`paperdesk doctor` and `paperdesk where` look for it there, also before the first restart."""
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    try:
        client = make_app(ws=None, log_file=logs.start(tmp_path / "config" / "paperdesk.log")).test_client()
        client.post("/setup", data={"kind": "new", "folder": str(tmp_path / "new")})
        logging.getLogger("paperdesk").error("something broke")
        path = tmp_path / "new" / ".local" / "paperdesk.log"
        assert "something broke" in path.read_text(encoding="utf-8") and str(path) in client.get("/settings").text
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
            handler.close()
        root.setLevel(level)


def test_the_wizard_can_be_left_after_the_first_step(new_user, tmp_path):
    """Closing the window halfway leaves a Paperdesk that works, and later steps cannot come first."""
    for step in ("field", "copy", "accounts"):
        assert new_user.get(f"/setup/{step}").location == "/setup"
        assert new_user.post(f"/setup/{step}", data={"mode": "off"}).location == "/setup"
    new_user.post("/setup", data={"kind": "new", "folder": str(tmp_path / "new")})
    for url in ("/", "/deadlines", "/venues", "/settings", "/import"):
        assert new_user.get(url).status_code == 200, url


@pytest.mark.parametrize("kind,folder,message", [
    ("new", "", "Write down which folder"), ("new", "papers", "Write the whole path"), ("new", "{tmp}/full", "holds other files"),
    ("new", "{tmp}/full/note.txt", "is a file"), ("new", "{tmp}/config", "settings of this computer"),
    ("new", "{tmp}", "settings of this computer"), ("new", "{tmp}/config/papers", "settings of this computer"),
    ("existing", "{tmp}/nowhere", "does not exist"), ("existing", "{tmp}/full", "is not a Paperdesk folder"),
    ("new", "~nobody-here/x", "home folder"), ("new", "{tmp}/full/note.txt/x", "cannot be"),
])
def test_a_folder_that_cannot_be_used_is_explained(new_user, cfg, tmp_path, kind, folder, message):
    (tmp_path / "full").mkdir()
    (tmp_path / "full" / "note.txt").write_text("mine")
    folder = folder.format(tmp=tmp_path)
    page = new_user.post("/setup", data={"kind": kind, "folder": folder})
    assert page.status_code == 200 and message in problem(page)
    assert re.search(rf'value="{kind}" checked', page.text) and (not folder or f'value="{folder}"' in page.text)
    assert cfg.data["data_dir"] is None and new_user.get("/").location == "/setup"
    assert [p.name for p in (tmp_path / "full").iterdir()] == ["note.txt"]


def test_a_folder_that_is_there_already_is_opened(new_user, old_folder, monkeypatch):
    """Also one of an older version, without paperdesk.yaml, and also when the user said it would be new."""
    assert not (old_folder.root / "paperdesk.yaml").exists()
    page = new_user.post("/setup", data={"kind": "new", "folder": str(old_folder.root)}, follow_redirects=True)
    assert "was there already" in toast(page)
    page = new_user.get("/")
    assert "Tidepool" in page.text and "Lantern" in page.text


def test_the_wizard_proposes_a_folder_that_exists(new_user, tmp_path, monkeypatch):
    root = tmp_path / "home" / "Paperdesk"
    assert 'id="kind-new" name="kind" value="new" checked' in new_user.get("/setup").text
    Workspace.create(root)
    page = new_user.get("/setup").text
    assert 'value="existing" checked' in page and f'value="{root}"' in page


def test_a_second_computer_copies_from_github(new_user, cfg, tmp_path):
    root = tmp_path / "copy"
    form = {"kind": "copy", "folder": str(root), "login": "token", "token": TOKEN}
    page = new_user.post("/setup", data={**form, "repo": "ada/public"})
    assert "is public" in problem(page) and TOKEN not in page.text and cfg.data["sync"]["mode"] == "off"
    assert cfg.data["data_dir"] is None and new_user.get("/").location == "/setup"
    assert "owner/name" in problem(new_user.post("/setup", data={**form, "repo": "not a name"}))
    answer = new_user.post("/setup", data={**form, "token": "", "repo": "ada/paperdesk-data"})      # the saved token is enough
    assert answer.location == "/setup/field"
    sync = FakeSync.made[-1]
    assert sync.calls[0] == ("github", "ada/paperdesk-data", False, "token") and ("start",) in sync.calls
    assert cfg.data["sync"]["mode"] == "github" and cfg.data["data_dir"] == str(root)
    page = new_user.get("/setup/copy").text                     # the step about the copy has nothing left to ask
    assert "Connected to ada/paperdesk-data" in page and "<form" not in page and 'href="/setup/accounts"' in page
    page = new_user.get("/setup/copy?from=settings").text       # but the settings can change it, starting from what is in use
    assert 'value="ada/paperdesk-data"' in page and 'value="existing" checked' in page and 'value="token" checked' in page


def test_a_copy_never_goes_into_a_folder_with_papers(new_user, ws, paper_at):
    paper_at("preparing")
    page = new_user.post("/setup", data={"kind": "copy", "folder": str(ws.root), "repo": "ada/paperdesk-data"})
    assert "There are papers in" in problem(page)


def test_another_folder_is_never_sent_to_the_old_repository(synced, cfg, tmp_path, ws):
    client, first = synced
    client.post("/setup", data={"kind": "existing", "folder": str(ws.root)})
    assert first.calls == [] and cfg.data["sync"]["mode"] == "github"                   # the same folder: nothing changes
    client.post("/setup", data={"kind": "new", "folder": str(tmp_path / "other")})
    assert first.calls == [("stop",)] and cfg.data["sync"]["mode"] == "off" and cfg.data["data_dir"] == str(tmp_path / "other")
    client.post("/papers", data={"name": "Mosaic"})
    assert first.calls == [("stop",)] and any(call[0] == "on_change" for call in FakeSync.made[-1].calls)


def test_the_old_folder_stays_open_when_the_copy_fails(synced, cfg, tmp_path, ws):
    client, first = synced
    page = client.post("/setup", data={"kind": "copy", "folder": str(tmp_path / "other"), "repo": "ada/public", "login": "gh"})
    assert "is public" in problem(page) and first.calls == [("stop",), ("start",)]
    assert cfg.data["sync"]["mode"] == "github" and cfg.data["data_dir"] == str(ws.root)


def test_setup_helps_when_the_folder_is_gone(client, ws, fakes, tmp_path):
    ws.root.rename(tmp_path / "unplugged")
    page = client.get("/")
    assert page.status_code == 503 and 'href="/setup"' in page.text
    assert client.get("/setup").status_code == 200 and client.get("/setup/field").location == "/setup"
    client.post("/setup", data={"kind": "existing", "folder": str(tmp_path / "unplugged")})
    assert client.get("/").status_code == 200 and not ws.root.exists()


# ---------------------------------------------------------------- where a copy goes
def test_github_is_connected_from_the_wizard(synced, cfg):
    client, sync = synced
    cfg.data["sync"]["mode"] = "off"
    form = {"mode": "github", "login": "gh", "repo_is": "new", "repo": "paperdesk-data"}
    assert client.post("/setup/copy", data=form).location == "/setup/accounts"
    assert client.post("/setup/copy", data={**form, "from": "settings"}).location == "/settings#sync"
    client.post("/setup/copy", data={**form, "repo_is": "existing", "repo": "ada/mine"})
    client.post("/setup/copy", data={**form, "login": "token", "token": TOKEN, "repo": "ada/other"})
    assert [call for call in sync.calls if call[0] == "github"] == [
        ("github", "paperdesk-data", True, "gh"), ("github", "paperdesk-data", True, "gh"), ("github", "ada/mine", False, "gh"),
        ("github", "ada/other", False, "token")]
    assert vault.get("github") == TOKEN


def test_a_refused_repository_leaves_everything_as_it_was(synced, cfg):
    client, sync = synced
    cfg.data["sync"]["mode"] = "off"
    page = client.post("/setup/copy", data={"mode": "github", "login": "token", "token": TOKEN, "repo": "ada/public"})
    assert "ada/public is public" in problem(page) and 'value="ada/public"' in page.text and TOKEN not in page.text
    for form, message in (({"mode": "github", "repo": "x y"}, "owner/name"), ({"mode": "nope"}, "Choose where"),
                          ({"mode": "github", "login": "token", "token": "no good", "repo": "ada/x"}, "look like a token")):
        assert message in problem(client.post("/setup/copy", data=form)), form


def test_choosing_this_computer_only_turns_sync_off(synced):
    client, sync = synced
    page = client.post("/setup/copy", data={"mode": "off", "from": "settings"}, follow_redirects=True)
    assert ("turn_off",) in sync.calls and "stay on this computer" in toast(page)


def test_without_git_the_wizard_says_what_to_do(synced, cfg, monkeypatch):
    client, _ = synced
    cfg.data["sync"]["mode"] = "off"
    monkeypatch.setattr(settings.gitcmd, "git_path", lambda: None)
    page = client.get("/setup/copy").text
    assert "git-scm.com" in page and re.search(r'value="github"\s+disabled', page)
    assert "git-scm.com" in problem(client.post("/setup/copy", data={"mode": "git", "url": "/tmp/x"}))


def test_a_folder_of_a_cloud_service_gets_a_warning(make_app, tmp_path, fakes):
    client = make_app(ws=Workspace.create(tmp_path / "Dropbox (Lab)" / "Paperdesk")).test_client()
    assert "seems to be inside Dropbox" in client.get("/setup/copy").text


def test_a_real_git_folder_as_the_copy(make_app, ws, cfg, paper_at, tmp_path):
    """No stand-ins: the form, the real sync and git, against a repository in a folder."""
    paper_at("reviews")
    cfg.data["data_dir"] = str(ws.root)
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "server.git")], check=True)
    client = make_app(sync=Sync(ws, cfg)).test_client()
    try:
        page = client.post("/setup/copy", data={"mode": "git", "url": str(tmp_path / "server.git"), "from": "settings"},
                           follow_redirects=True)
        assert "Connected to" in toast(page) and "Disconnect" in page.text
        client.post("/papers/lantern/log", data={"text": "a note for the other computer"})
        assert "Synced" in toast(client.post("/sync", follow_redirects=True))
        files = subprocess.run(["git", "-C", str(tmp_path / "server.git"), "show", "main:papers/lantern.yaml"], check=True,
                               capture_output=True, text=True).stdout
        assert "a note for the other computer" in files
        client.post("/sync/off")
        assert cfg.data["sync"]["mode"] == "off" and "Set up sync" in client.get("/settings").text
    finally:
        client.application.extensions["paperdesk"]["sync"].stop()


def test_a_folder_inside_a_code_repository_is_politely_refused(make_app, ws, cfg, tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    client = make_app(sync=Sync(ws, cfg)).test_client()
    page = client.post("/setup/copy", data={"mode": "git", "url": str(tmp_path / "server.git")})
    assert "part of another git repository" in problem(page) and client.get("/").status_code == 200


# ---------------------------------------------------------------- what the sync says on the pages
@pytest.mark.parametrize("status,message,line", [
    ("ok", "Synced with GitHub just now", "Synced with GitHub just now"), ("offline", "Offline, 3 changes waiting",
                                                                          "Offline, 3 changes waiting"),
    ("auth", "GitHub does not accept your login any more.", "Not synced: sign in again"),
    ("public", "Sync has stopped, because ada/x is public.", "Sync stopped: repository is public"),
    ("error", "Git said: disk full", "Not synced: see the settings"), ("something new", "A new state", "A new state"),
    ("conflict", "2 changes wait for your choice", "Changed on two computers"),
])
def test_the_line_in_the_sidebar(synced, status, message, line):
    client, sync = synced
    sync.answer = {"status": status, "message": message}
    page = client.get("/").text
    assert re.search(r"data-sync-line>(.*?)<", page).group(1) == line
    tone = "warning" if status == "conflict" else "danger" if status in ("auth", "public", "error") else ""
    assert client.get("/status").json == {"fetching": False, "line": line, "tone": tone}
    assert message in client.get("/settings").text
    assert ("Everybody can read your repository" in page) == (status == "public")


def test_a_sync_that_breaks_does_not_break_the_pages(synced, monkeypatch):
    client, _ = synced
    monkeypatch.setattr(FakeSync, "state", lambda self: 1 / 0)
    for url in ("/", "/settings", "/setup/copy", "/status"):
        page = client.get(url)
        assert page.status_code == 200, url
    assert "Restart Paperdesk" in client.get("/settings").text


def test_sync_now(synced):
    client, sync = synced
    page = client.post("/sync", data={"next": "/deadlines"}, follow_redirects=True)
    assert ("now",) in sync.calls and page.request.path == "/deadlines" and "Synced with GitHub" in toast(page)
    sync.answer = {"status": "auth", "message": "Run gh auth login"}
    page = client.post("/sync", follow_redirects=True)
    assert 'class="toast error"' in page.text and "Run gh auth login" in toast(page)


# ---------------------------------------------------------------- conflicts
def test_the_user_decides_between_two_versions(make_app, ws, cfg, paper_at):
    """With the real sync: this computer has the reviews, the other one has recorded that the paper was rejected."""
    paper = paper_at("reviews")
    other = copy.deepcopy(paper)
    store.decide(ws, other, "rejected", "2026-12-01")
    for name in ("lantern-one", "lantern-two"):
        folder = ws.conflicts_dir / name
        folder.mkdir(parents=True)
        (folder / "lantern.yaml").write_text(store.dump_record(other), encoding="utf-8")
        info = {"kind": "record", "path": "papers/lantern.yaml", "found": "2026-12-02T10:00:00+00:00",
                "changed": "2026-12-01T10:00:00+00:00"}
        (folder / "info.json").write_text(json.dumps(info))
    cfg.data["sync"] = {"mode": "git", "remote": "/nowhere", "login": "git"}
    sync = Sync(ws, cfg)
    client = make_app(sync=sync).test_client()
    page = client.get("/")
    assert "changed on two computers" in page.text and 'href="/conflicts"' in page.text
    paper_at("preparing", slug="harbor")
    assert "was set aside" in client.get("/papers/lantern").text and "was set aside" not in client.get("/papers/harbor").text
    page = client.get("/conflicts").text
    assert "Reviews in" in page and "Preparing" in page and "Rejected" in page
    page = client.post("/conflicts/lantern-one", data={"keep": "mine"}, follow_redirects=True)
    assert page.request.path == "/conflicts" and store.load(ws, "lantern")["status"] == "reviews"
    assert 'class="toast error"' in client.post("/conflicts/lantern-two", data={"keep": "x"}, follow_redirects=True).text
    page = client.post("/conflicts/lantern-two", data={"keep": "theirs"}, follow_redirects=True)
    assert page.request.path == "/" and store.load(ws, "lantern")["status"] == "preparing"
    assert "Nothing to decide" in client.get("/conflicts").text
    assert "already made" in toast(client.post("/conflicts/lantern-two", data={"keep": "mine"}, follow_redirects=True))


# ---------------------------------------------------------------- settings
def test_every_section_saves_only_itself(client, ws, fakes):
    client.post("/settings", data={"section": "timezone", "timezone": "Europe/Paris"})
    client.post("/settings", data={"section": "fields", "fields": ["robotics"]})
    client.post("/settings", data={"section": "estimates"})
    now = ws.settings()
    assert (now["timezone"], now["fields"], now["show_estimates"]) == ("Europe/Paris", ["robotics"], False)
    assert "ICRA" in client.get("/settings").text
    client.post("/settings", data={"section": "estimates", "show_estimates": "1"})
    client.post("/settings", data={"section": "timezone", "timezone": ""})
    assert ws.settings()["show_estimates"] is True and "timezone" not in ws.settings_file.read_text()
    assert client.post("/settings", data={"section": "nope"}).status_code == 400
    page = client.post("/settings", data={"section": "timezone", "timezone": "Mars/Base"}, follow_redirects=True)
    assert "not a time zone" in toast(page)


def test_a_settings_file_that_cannot_be_read_is_not_replaced(client, ws):
    ws.settings_file.write_text("<<<<<<< HEAD\n")
    page = client.post("/settings", data={"section": "fields", "fields": ["nlp"]}, follow_redirects=True)
    assert "cannot be read" in toast(page) and ws.settings_file.read_text() == "<<<<<<< HEAD\n"


def test_an_unusual_time_zone_stays_in_the_list(client, ws):
    ws.save_settings({"timezone": "Etc/GMT-9"})
    assert '<option value="Etc/GMT-9" selected>' in client.get("/settings").text


@pytest.mark.parametrize("name", ["overleaf", "github"])
def test_a_token_is_saved_and_never_shown(client, ws, cfg, fakes, name):
    page = client.post(f"/settings/token/{name}", data={"token": f" {TOKEN}\n"}, follow_redirects=True)
    assert "saved in a private file" in toast(page) and vault.get(name) == TOKEN
    for url in ("/settings", "/setup/copy", "/setup/accounts", "/"):
        assert TOKEN not in client.get(url).text
    assert TOKEN not in cfg.path.read_text() and not [p for p in ws.root.rglob("*") if p.is_file() and TOKEN in p.read_text()]
    client.post(f"/settings/token/{name}", data={"op": "remove"})
    assert vault.where(name) is None


def test_a_wrong_token_is_not_repeated(client):
    for token in ("", "two words", "short"):
        page = client.post("/settings/token/overleaf", data={"token": token}, follow_redirects=True)
        assert 'class="toast error"' in page.text and "two words" not in page.text
    assert client.post("/settings/token/openreview", data={"token": TOKEN}).status_code == 404


def test_a_token_of_the_environment_cannot_be_removed(client, monkeypatch):
    monkeypatch.setenv("PAPERDESK_OVERLEAF_TOKEN", TOKEN)
    page = client.get("/settings").text
    assert "an environment variable" in page and "Remove the Overleaf token" not in page and TOKEN not in page


def test_a_warning_before_a_token_goes_over_the_network(make_app, fakes):
    client = make_app(hosts=["my-desktop.lan"]).test_client()
    for url in ("/settings", "/setup/accounts", "/setup/copy"):
        assert "not encrypted" in client.get(url, base_url="http://my-desktop.lan:8730").text
        assert "not encrypted" not in client.get(url, base_url="http://127.0.0.1:8730").text


def test_old_review_texts_are_copied_when_the_user_asks(make_app, old_folder, fakes):
    client = make_app(ws=old_folder).test_client()
    assert "outside this folder" in client.get("/settings").text and "Also copy" in client.get("/setup/copy").text
    page = client.post("/settings/adopt", follow_redirects=True)
    assert re.search(r"Copied \d+ review text", toast(page)) and "outside this folder" not in page.text


def test_the_licences_can_be_read(client):
    names = re.findall(r'href="(/licences/[^"]+)"', client.get("/settings").text)
    assert names and all(client.get(name).mimetype == "text/plain" for name in names)
    assert client.get("/licences/..%2f..%2fpyproject.toml").status_code == 404
    assert client.get("/licences/nope.txt").status_code == 404


# ---------------------------------------------------------------- export
def test_the_export_holds_everything_but_what_belongs_to_this_computer(client, ws, paper_at, make_app, tmp_path):
    paper_at("reviews")
    vault.put("overleaf", TOKEN)
    for name in (".git/config", ".local/paths.yaml", "versions/lantern/s1.pdf", "papers/.x.tmp"):
        (ws.root / name).parent.mkdir(parents=True, exist_ok=True)
        (ws.root / name).write_text("x")
    (tmp_path / "secret.txt").write_text("CANARY")
    if sys.platform != "win32":                             # links need special rights on Windows
        (ws.root / "reviews" / "link.md").symlink_to(tmp_path / "secret.txt")
        (ws.root / "reviews" / "folder").symlink_to(tmp_path)
    answer = client.get("/export.zip")
    today = dt.date.today().isoformat()
    assert answer.mimetype == "application/zip" and f"paperdesk-{today}.zip" in answer.headers["Content-Disposition"]
    with zipfile.ZipFile(io.BytesIO(answer.data)) as archive:
        names = {name.split("/", 1)[1] for name in archive.namelist()}
        archive.extractall(tmp_path / "unpacked")
    assert {"paperdesk.yaml", "settings.yaml", "papers/lantern.yaml", "versions/lantern/s1.pdf", ".gitignore"} <= names
    assert not [n for n in names if n.startswith((".git/", ".local/")) or n.endswith(".tmp") or "link" in n or "secret" in n]
    again = make_app(ws=Workspace.create(tmp_path / "unpacked" / f"paperdesk-{today}")).test_client()
    assert "Lantern" in again.get("/").text


# ---------------------------------------------------------------- the demo
def test_the_demo_opens_beside_the_own_papers(synced, ws, paper_at, catalogue):
    client, sync = synced
    app = client.application
    paper_at("preparing", slug="harvest")
    files = {p: p.read_bytes() for p in ws.root.rglob("*") if p.is_file()}
    sync.calls.clear()
    page = client.post("/demo", follow_redirects=True).text
    assert "This is a demo" in page and "Harvest" not in page and "Lantern" in page and "Back to my papers" in page
    shown = app.extensions["paperdesk"]["ws"]
    assert shown.root != ws.root and venues.catalog(shown)["venues"]            # the user's own deadlines are there at once
    client.post("/papers", data={"name": "Only in the demo"})
    client.post("/demo")                                                        # a second click changes nothing
    assert app.extensions["paperdesk"]["ws"] is shown
    for url in ("/", "/deadlines", "/venues", "/settings", "/papers/lantern", "/import"):
        assert client.get(url).status_code == 200, url
    assert client.get("/setup").location == "/" and "demo" in toast(client.post("/sync", follow_redirects=True))
    assert "demo" in toast(client.post("/settings/token/overleaf", data={"token": TOKEN}, follow_redirects=True))
    page = client.post("/demo/end", follow_redirects=True).text
    assert "This is a demo" not in page and "Harvest" in page and "Only in the demo" not in page
    assert sync.calls == [] and app.extensions["paperdesk"]["sync"] is sync and not shown.root.exists()
    assert {p: p.read_bytes() for p in ws.root.rglob("*") if p.is_file()} == files


def test_two_tabs_that_open_the_demo_at_once(app, ws):
    """The second one must not take the first demo for the user's own folder."""
    box, build, gate = app.extensions["paperdesk"], settings.invented.build, threading.Barrier(2)

    def open_it() -> None:
        with app.app_context():
            gate.wait(10)
            common.open_demo(build)
    threads = [threading.Thread(target=open_it) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert box["own"]["ws"] is ws and box["ws"] is not ws
    with app.app_context():
        common.close_demo()
    assert box["ws"] is ws and ws.is_valid()


def test_a_demo_of_the_command_line_cannot_be_left(client):
    client.application.config["DEMO"] = True
    page = client.get("/").text
    assert "This is a demo" in page and "Back to my papers" not in page and "See the demo" not in page
    client.post("/demo/end")
    assert "This is a demo" in client.get("/").text


# ---------------------------------------------------------------- Overleaf
@pytest.fixture
def with_overleaf(client, ws, paper_at, monkeypatch):
    """(client, calls): a paper with an Overleaf project, a saved token, and no network."""
    calls, late = [], False

    def check(ws, cfg, paper):
        calls.append("check")
        return {"edited": (dt.datetime.now(dt.UTC) - dt.timedelta(hours=3)).isoformat(), "author": "Ben <b>", "commit": "abc"}

    def freeze(ws, cfg, slug, sub_id):
        calls.append(("freeze", slug, sub_id))
        with store.edit(ws, slug) as paper:
            path = ws.versions_dir / slug / f"{sub_id}-source.zip"
            sub = store.find_submission(paper, sub_id)
            sub["version"]["source_copy"] = store.write_data_file(ws, path, b"PK")
        return {"file": "", "edited": "", "author": "", "commit": "", "late": late}
    monkeypatch.setattr(overleaf, "check", check)
    monkeypatch.setattr(overleaf, "freeze_source", freeze)
    monkeypatch.setattr(overleaf, "changes_since", lambda ws, cfg, paper, sub: " main.tex | 4 ++--")
    vault.put("overleaf", "olp_invented0123456789")
    paper_at("preparing")
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"overleaf": PROJECT})
    return client, calls


def test_the_source_is_kept_with_the_submission(with_overleaf, ws):
    client, calls = with_overleaf
    assert "Keep a copy of the Overleaf source" in client.get("/papers/lantern").text
    page = client.post("/papers/lantern/submit", data=SUBMISSION, follow_redirects=True)
    sub = store.current(store.load(ws, "lantern"))
    assert calls == [("freeze", "lantern", sub["id"])] and "Kept a copy" in toast(page) and "Submission recorded" in toast(page)
    assert client.get(f"/papers/lantern/versions/{sub['id']}.zip").data == b"PK"
    client.post("/papers/lantern/submit", data=SUBMISSION)          # refused, because it is under review now
    assert len(calls) == 1


def test_the_submission_counts_even_when_overleaf_fails(with_overleaf, ws, monkeypatch):
    client, _ = with_overleaf

    def fail(*_):
        raise ActionError("The token has expired")
    monkeypatch.setattr(overleaf, "freeze_source", fail)
    monkeypatch.setattr(overleaf, "check", fail)
    page = client.post("/papers/lantern/submit", data=SUBMISSION, follow_redirects=True)
    assert "is recorded, but" in toast(page) and "expired" in toast(page)
    sub = store.current(store.load(ws, "lantern"))
    page = client.post("/papers/lantern/overleaf/freeze", data={"sub": sub["id"]}, follow_redirects=True)
    assert "expired" in toast(page) and "is recorded, but" not in toast(page)
    assert "expired" in toast(client.post("/papers/lantern/overleaf/check", follow_redirects=True))
    assert client.post("/papers/lantern/overleaf/freeze", data={"sub": "other"}).status_code == 404


def test_a_copy_that_may_be_too_new_gets_a_warning(with_overleaf, monkeypatch):
    client, _ = with_overleaf
    monkeypatch.setattr(overleaf, "freeze_source", lambda *_: {"late": True})
    page = client.post("/papers/lantern/submit", data=SUBMISSION, follow_redirects=True)
    assert "edited after the day of the submission" in toast(page)


def test_the_last_edit_and_what_changed_since(with_overleaf, ws):
    client, calls = with_overleaf
    page = client.post("/papers/lantern/overleaf/check", follow_redirects=True).text
    assert "Last edited 3 hours ago by Ben &lt;b&gt;" in page and "Changes since" not in page
    client.post("/papers/lantern/submit", data={"venue": "ICLR", "form": "iclr"})
    sub = store.current(store.load(ws, "lantern"))
    assert "Copy from Overleaf" in client.get("/papers/lantern").text
    client.post("/papers/lantern/overleaf/freeze", data={"sub": sub["id"]})
    page = client.post("/papers/lantern/overleaf/check", follow_redirects=True).text
    assert "Changes since the submission" in page and "main.tex | 4 ++--" in page


def test_no_overleaf_buttons_without_a_token_or_a_project(with_overleaf, ws):
    client, _ = with_overleaf
    vault.remove("overleaf")
    page = client.get("/papers/lantern").text
    assert "/overleaf/check" not in page and "Keep a copy" not in page and f'href="{PROJECT}"' in page
    vault.put("overleaf", "olp_invented0123456789")
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"overleaf": "https://www.overleaf.com/read/abcdefgh"})
    assert "/overleaf/check" not in client.get("/papers/lantern").text


# ---------------------------------------------------------------- the way to the import
def test_every_place_leads_to_the_import(client, paper_at, monkeypatch):
    assert client.get("/").text.count('href="/import"') == 3                    # sidebar, empty page, new paper dialog
    paper_at("submitted")
    page = client.get("/papers/lantern").text
    assert 'href="/import?paper=lantern"' in page and "Check OpenReview" not in page
    monkeypatch.setattr(imports, "openreview_connected", lambda: True)
    page = client.get("/papers/lantern").text
    assert "Check OpenReview" in page and 'action="/papers/lantern/openreview"' in page
    client.application.config["DEMO"] = True
    assert "Check OpenReview" not in client.get("/papers/lantern").text


# ---------------------------------------------------------------- small things on every page
def test_ids_are_unique_and_every_page_has_the_icon(synced, paper_at, catalogue):
    client, _ = synced
    paper_at("reviews")
    pages = ("/", "/papers/lantern", "/deadlines", "/venues", "/venues/ACL", "/settings", "/conflicts", "/nope", "/setup",
             "/setup/field", "/setup/copy", "/setup/accounts", "/import")
    for url in pages:
        text = client.get(url).text
        ids = re.findall(r'\sid="([^"]+)"', text)
        assert len(ids) == len(set(ids)), (url, sorted(i for i in ids if ids.count(i) > 1))
        assert text.count("<h1") == 1 and 'rel="icon"' in text, url
        labels = set(re.findall(r'<label[^>]* for="([^"]+)"', text))
        assert labels <= set(ids), (url, labels - set(ids))
    icon = client.get("/static/favicon.svg")
    assert icon.status_code == 200 and icon.mimetype == "image/svg+xml"


def test_every_icon_exists():
    """An unknown name would quietly show the "info" icon."""
    folder = Path(common.__file__).parent.parent / "templates"
    names = {name for path in folder.rglob("*.html") for name in re.findall(r"icon\('([^']+)'", path.read_text(encoding="utf-8"))}
    assert len(names) > 20 and names | set(common.SYNC_ICONS.values()) <= set(common.ICONS)


def test_errors_without_templates_have_the_icon_too(client):
    assert "favicon.svg" in client.post("/papers", csrf=False).text


@pytest.mark.parametrize("seconds,text", [(-5, "just now"), (59, "just now"), (60, "1 min ago"), (3599, "59 min ago"),
                                          (3600, "1 hour ago"), (7300, "2 hours ago"), (86400, "1 day ago"),
                                          (6 * 86400, "6 days ago")])
def test_how_long_ago(seconds, text):
    now = dt.datetime(2026, 12, 20, 12, tzinfo=dt.UTC)
    moment = now - dt.timedelta(seconds=seconds)
    assert ago(moment, now) == text and ago(moment.isoformat(), now) == text
    assert ago(moment.replace(tzinfo=None).isoformat(), now) == text


def test_long_ago_is_a_date_and_nonsense_is_nothing():
    now = dt.datetime.now(dt.UTC)
    assert ago(now - dt.timedelta(days=8), now).startswith("on ")
    assert ago("soon") == "" and ago(None) == ""


def test_the_folder_of_a_typed_path(tmp_path):
    assert settings.typed_folder(f' "{tmp_path}/a/../b/" ') == tmp_path / "b"
    assert settings.typed_folder("~/Paperdesk") == Path.home() / "Paperdesk"
