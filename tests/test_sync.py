"""Sync between computers. Each "computer" is a data folder with its own config; the repository between them is a bare one
on this disk, or a small web server where the network matters."""
from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from test_sync_git import BACKEND, posix, program, server  # noqa: F401  (`server` is a fixture)

from paperdesk import gitcmd, github, gitmerge, gitsync, store, vault
from paperdesk.errors import ActionError
from paperdesk.gitsync import Sync
from paperdesk.userconfig import DEFAULTS, UserConfig
from paperdesk.workspace import Workspace, read_yaml

TOKEN = "dummy-token-1"
PDF = b"%PDF-1.4\n%%EOF\n"


class Computer:
    """A data folder, its config and its sync object, connected as the app does it."""

    def __init__(self, folder: Path):
        self.ws = Workspace.create(folder / "data")
        self.cfg = UserConfig(folder / "config.yaml", copy.deepcopy(DEFAULTS))
        self.sync = Sync(self.ws, self.cfg)
        self.ws.listeners.append(self.sync.on_change)

    def git(self, *args: str, **env: str) -> str:
        """git as a user would type it in the data folder."""
        out = subprocess.run(["git", "-c", "user.name=me", "-c", "user.email=me@localhost", "-C", str(self.ws.root), *args],
                             capture_output=True, text=True, env={**os.environ, **env})
        assert out.returncode == 0 or env.get("MAY_FAIL"), out.stderr
        return out.stdout

    def load(self, slug: str = "lantern") -> dict:
        return store.load(self.ws, slug)

    def edit(self, slug: str = "lantern", message: str | None = None):
        return store.edit(self.ws, slug, message)

    def set(self, slug: str = "lantern", **fields) -> None:
        with self.edit(slug) as paper:
            store.update_details(paper, fields)

    def files(self) -> dict[str, bytes]:
        """Everything that should be the same on every computer."""
        return {p.relative_to(self.ws.root).as_posix(): p.read_bytes() for p in self.ws.root.rglob("*")
                if p.is_file() and p.relative_to(self.ws.root).parts[0] not in (".git", ".local")}


def ok(*computers: Computer) -> None:
    """One after the other syncs, and again all but the last, so that everybody has everything."""
    for computer in (*computers, *computers[:-1]):
        state = computer.sync.now()
        assert state["status"] in ("ok", "conflict"), state
    assert all(c.files() == computers[0].files() for c in computers)
    for computer in computers:
        assert store.broken(computer.ws) == []
        assert not (computer.ws.root / ".git" / "MERGE_HEAD").exists()
        assert computer.git("status", "--porcelain") == ""


@pytest.fixture
def remote(tmp_path) -> Path:
    path = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    return path


@pytest.fixture(autouse=True)
def no_waiting_for_the_disk(monkeypatch) -> None:
    """A temp folder need not survive a power cut; see `isolated` in conftest.py. git then takes half the time."""
    monkeypatch.setattr(gitcmd, "SAFE", [option for option in gitcmd.SAFE if "fsync" not in option] + ["core.fsync=none"])


_template: list[Path] = []           # the folders of `pair`, made once and copied for every test


@pytest.fixture
def pair(tmp_path, remote, tmp_path_factory) -> tuple[Computer, Computer]:
    """Two computers that share the paper "lantern"."""
    if not _template:
        folder = tmp_path_factory.mktemp("pair")
        shutil.copytree(remote, folder / "remote.git")
        first, second = Computer(folder / "first"), Computer(folder / "second")
        store.create(first.ws, "lantern", "Lantern", "Small lights", ["nlp"])
        for computer in (first, second):
            computer.sync.setup_remote(str(folder / "remote.git"))
        assert second.load() == first.load()
        _template.append(folder)
    shutil.copytree(_template[0], tmp_path, dirs_exist_ok=True)
    out = []
    for name in ("first", "second"):
        subprocess.run(["git", "-C", str(tmp_path / name / "data"), "config", "remote.origin.url", str(remote)], check=True)
        computer = Computer(tmp_path / name)
        computer.cfg.data["sync"] = {"mode": "git", "remote": str(remote), "login": "git", "branch": "main"}
        out.append(computer)
    return out[0], out[1]


def submit(computer: Computer, venue: str, slug: str = "lantern") -> str:
    with computer.edit(slug) as paper:
        return store.submit(computer.ws, paper, venue, "2027", "generic")["id"]


# ---------------------------------------------------------------- off
def test_while_sync_is_off_nothing_happens(ws, cfg):
    sync = Sync(ws, cfg)
    ws.listeners.append(sync.on_change)
    sync.start()
    store.create(ws, "lantern", "Lantern")
    assert sync.now()["status"] == "off" and sync.state()["message"] == "Saved on this computer"
    sync.stop()
    assert not (ws.root / ".git").exists() and not (ws.local / "sync.json").exists()


def test_without_git_the_app_says_so(pair, monkeypatch):
    first, _ = pair
    monkeypatch.setattr(gitcmd, "find", lambda name: None)
    first.set(notes="still saved")
    assert first.sync.now()["status"] == "no-git" and "git-scm.com" in first.sync.state()["message"]
    assert first.load()["notes"] == "still saved"


# ---------------------------------------------------------------- the first connection
def test_only_papers_are_synced(tmp_path, remote):
    first = Computer(tmp_path / "first")
    store.create(first.ws, "lantern", "Lantern")
    first.set(dirs=["/home/me/lantern"], pdf="/home/me/lantern/main.pdf")
    (first.ws.root / "my-passwords.txt").write_text("not for the repository")
    (first.ws.root / "research").mkdir()
    (first.ws.root / "research" / "a.txt").write_text("x")
    state = first.sync.setup_remote(str(remote))
    assert state["status"] == "ok" and state["mode"] == "git" and state["message"] == "Synced just now"
    names = first.git("ls-tree", "-r", "--name-only", "origin/main").split()
    assert names == [".gitattributes", ".gitignore", "paperdesk.yaml", "papers/lantern.yaml"]
    assert "/home/me" not in first.git("log", "-p", "origin/main")
    assert first.load()["project"]["dirs"] == ["/home/me/lantern"]      # still here


def test_an_old_record_gives_up_its_paths_before_the_first_commit(old_folder, tmp_path, remote):
    (tmp_path / "first").mkdir()
    old_folder.root.rename(tmp_path / "first" / "data")
    (tmp_path / "oldhome").rename(tmp_path / "gone")                    # as if the paths belonged to another computer
    first = Computer(tmp_path / "first")
    first.sync.setup_remote(str(remote))
    assert str(tmp_path) not in first.git("log", "-p", "origin/main")
    assert not any("cache/" in name for name in first.git("ls-files").split())


def test_the_second_computer_gets_everything(pair):
    first, second = pair
    data = {"reviews/lantern/s1/aB3d.md": b"Clear paper.\n", "versions/lantern/s1-icml.pdf": PDF,
            "reviews/lantern/s1/n\xc3\xb6te.md".encode("latin-1").decode(): b"umlaut\n"}
    for name, content in data.items():
        store.write_data_file(first.ws, first.ws.root / name, content)
    first.ws.changed("Lantern: files")
    ok(first, second)
    assert second.files().items() >= data.items()


def test_a_repository_that_holds_something_else_is_refused_without_a_trace(tmp_path, remote):
    work = tmp_path / "code"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
    (work / "main.py").write_text("print()\n")
    for args in (["add", "."], ["-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "code"],
                 ["push", "-q", "origin", "HEAD"]):
        subprocess.run(["git", "-C", str(work), *args], check=True)
    first = Computer(tmp_path / "first")
    with pytest.raises(ActionError, match="does not hold Paperdesk papers"):
        first.sync.setup_remote(str(remote))
    assert not (first.ws.root / ".git").exists() and not list(first.ws.local.glob("connect-*"))
    assert first.sync.state()["status"] == "off" and not first.cfg.path.exists()


def test_the_data_folder_inside_another_repository_is_left_alone(tmp_path, remote):
    subprocess.run(["git", "init", "-q", str(tmp_path / "project")], check=True)
    first = Computer(tmp_path / "project" / "first")
    store.create(first.ws, "lantern", "Lantern")
    with pytest.raises(ActionError, match="part of another git repository"):
        first.sync.setup_remote(str(remote))
    assert not (first.ws.root / ".git").exists()
    assert first.sync.state()["status"] == "off"
    first.set(notes="works as before")


def test_an_address_that_leads_nowhere(tmp_path):
    first = Computer(tmp_path / "first")
    with pytest.raises(ActionError, match="was not found"):
        first.sync.setup_remote(str(tmp_path / "nothing.git"))
    with pytest.raises(ActionError, match="could not be reached"):
        first.sync.setup_remote("http://127.0.0.1:9/x.git")
    assert first.sync.state()["mode"] == "off"


def test_a_repository_where_the_user_may_only_read_is_refused_first(server, tmp_path):  # noqa: F811
    """Its papers must not be in the data folder already when the push fails."""
    server.repo("papers.git")
    server.refuse_push = (403, "Write access to repository not granted.")
    first = Computer(tmp_path / "first")
    before = first.files()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(github, "is_public", lambda url: False)
        with pytest.raises(ActionError, match="may not write"):
            first.sync.setup_remote(f"{server.url}/papers.git")
    assert not (first.ws.root / ".git").exists() and first.files() == before


def test_a_failed_change_of_the_repository_keeps_the_earlier_one(pair, tmp_path, monkeypatch):
    first, second = pair
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    with monkeypatch.context() as patch:
        patch.setattr(first.sync, "_need_private", lambda: (_ for _ in ()).throw(ActionError("something broke")))
        with pytest.raises(ActionError, match="something broke"):
            first.sync.setup_remote(str(other))
    first.set(notes="still synced")
    ok(first, second)
    assert second.load()["notes"] == "still synced"


def test_moving_to_another_repository(pair, tmp_path):
    first, second = pair
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    for computer in pair:
        computer.git("pack-refs", "--all")                      # where the old place of origin/main is then kept
        computer.sync.setup_remote(str(other))
    first.set(notes="in the new one")
    ok(first, second)
    assert second.load()["notes"] == "in the new one"


def test_a_folder_that_somebody_works_in(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "work")], check=True)
    subprocess.run(["git", "-C", str(tmp_path / "work"), "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
    first = Computer(tmp_path / "first")
    with pytest.raises(ActionError, match="git init --bare"):
        first.sync.setup_remote(str(tmp_path / "work"))


def test_a_repository_whose_branch_is_called_master(tmp_path, remote):
    subprocess.run(["git", "-C", str(remote), "symbolic-ref", "HEAD", "refs/heads/master"], check=True)
    first, second = Computer(tmp_path / "first"), Computer(tmp_path / "second")
    store.create(first.ws, "lantern", "Lantern")
    first.sync.setup_remote(str(remote))
    subprocess.run(["git", "-C", str(remote), "branch", "-m", "main", "master"], check=True)
    second.sync.setup_remote(str(remote))
    second.set(notes="from the second")
    assert second.sync.now()["status"] == "ok"
    assert "from the second" in subprocess.run(["git", "-C", str(remote), "show", "master:papers/lantern.yaml"],
                                               capture_output=True, text=True).stdout


def test_papers_that_both_had_before_they_were_connected(tmp_path, remote):
    first, second = Computer(tmp_path / "first"), Computer(tmp_path / "second")
    store.create(first.ws, "lantern", "Lantern", "Small lights")
    store.create(second.ws, "tidepool", "Tidepool", "Waves")
    first.ws.save_settings({"fields": ["nlp"], "timezone": "Asia/Tokyo"})
    second.ws.save_settings({"fields": ["cv"]})
    first.sync.setup_remote(str(remote))
    second.sync.setup_remote(str(remote))
    ok(first, second)
    assert {p["slug"] for p in store.load_all(first.ws)} == {"lantern", "tidepool"}
    assert set(first.ws.settings()["fields"]) == {"nlp", "cv"} and first.ws.settings()["timezone"] == "Asia/Tokyo"


def test_two_papers_with_the_same_id_both_stay(tmp_path, remote):
    first, second = Computer(tmp_path / "first"), Computer(tmp_path / "second")
    store.create(first.ws, "draft", "Draft", "On small lights")
    store.create(second.ws, "draft", "Draft", "On deep water")
    with second.edit("draft") as paper:
        sub = store.submit(second.ws, paper, "ICML", "2027", "icml")
        review = store.add_review(paper, "aB3d", {"overall": 4})
        review["file"] = store.write_review(second.ws, paper, sub, "aB3d", "Nice.")
        store.update_details(paper, {"dirs": ["/home/me/water"]})
    first.sync.setup_remote(str(remote))
    second.sync.setup_remote(str(remote))
    ok(first, second)
    assert {p["slug"]: p["title"] for p in store.load_all(first.ws)} == {"draft": "On small lights", "draft-2": "On deep water"}
    moved = second.load("draft-2")
    assert moved["project"]["dirs"] == ["/home/me/water"] and second.load("draft")["project"]["dirs"] == []
    file = moved["submissions"][0]["reviews"][0]["file"]
    assert file.startswith("reviews/draft-2/")
    assert store.open_data_file(first.ws, file, {".md"}).read_text() == "Nice.\n"
    assert not (first.ws.reviews_dir / "draft").exists()
    assert first.sync.conflicts() == []


def test_the_same_paper_entered_on_both_computers_becomes_one(tmp_path, remote):
    first, second = Computer(tmp_path / "first"), Computer(tmp_path / "second")
    store.create(first.ws, "lantern", "Lantern", "Small lights")
    store.create(second.ws, "lantern", "Lantern", "small  Lights.")
    first.set(notes="from the first")
    second.set(notes="from the second", areas=["cv"])
    first.sync.setup_remote(str(remote))
    second.sync.setup_remote(str(remote))
    ok(first, second)
    paper, = store.load_all(first.ws)
    assert paper["notes"].splitlines() == ["from the second", "from the first"] and paper["areas"] == ["cv"]
    assert first.sync.conflicts() == []


# ---------------------------------------------------------------- merging
def test_different_papers(pair):
    first, second = pair
    store.create(first.ws, "tidepool", "Tidepool")
    second.set(notes="new note")
    ok(first, second)
    assert first.load()["notes"] == "new note" and second.load("tidepool")["name"] == "Tidepool"


def test_different_parts_of_the_same_paper(pair):
    first, second = pair
    with first.edit() as paper:
        store.update_details(paper, {"title": "A better title", "areas": ["nlp", "ml"], "overleaf": "https://www.overleaf.com/x"})
        store.add_deadline(paper, "Draft to coauthors", "2027-01-10")
        store.add_log(paper, "Call with coauthors", "2026-12-01")
        store.add_log(paper, "Call with coauthors", "2026-12-01")       # twice on the same day is twice
    with second.edit() as paper:
        store.update_details(paper, {"notes": "Fix table 3", "areas": ["cv"], "github": "https://github.com/jane/lantern"})
        store.add_deadline(paper, "Camera-ready", "2027-01-05")
        store.submit(second.ws, paper, "ICML", "2027", "icml")
    ok(first, second)
    paper = first.load()
    assert (paper["title"], paper["notes"], paper["status"]) == ("A better title", "Fix table 3", "submitted")
    assert sorted(paper["areas"]) == ["cv", "ml"]                       # nlp was removed on the second computer
    assert paper["paper"]["overleaf"] and paper["project"]["github"]
    assert [d["label"] for d in paper["deadlines"]] == ["Camera-ready", "Draft to coauthors"]
    assert [entry["text"] for entry in paper["log"]].count("Call with coauthors") == 2
    assert any("Submitted" in entry["text"] for entry in paper["log"])
    assert first.sync.conflicts() == []


def test_deadlines_that_were_removed_or_done(pair):
    first, second = pair
    with first.edit() as paper:
        for label in ("one", "two", "three"):
            store.add_deadline(paper, label, "2027-02-01")
    ok(first, second)
    with first.edit() as paper:
        store.remove_deadline(paper, 0)
    with second.edit() as paper:
        store.toggle_deadline(paper, 1)
    ok(first, second)
    assert [(d["label"], d["done"]) for d in first.load()["deadlines"]] == [("two", True), ("three", False)]


def commit_at(computer: Computer, when: str, **fields) -> None:
    """An edit whose commit has a certain time; "newer" has a resolution of a second."""
    listeners, computer.ws.listeners = computer.ws.listeners, []
    computer.set(**fields)
    computer.ws.listeners = listeners
    computer.git("commit", "-qam", "edit", GIT_COMMITTER_DATE=when)


@pytest.mark.parametrize(("first_at", "second_at", "kept"), [("2027-01-01T10:00Z", "2027-01-01T11:00Z", "Title of the second"),
                                                             ("2027-01-01T11:00Z", "2027-01-01T10:00Z", "Title of the first")])
def test_the_same_field_on_both_the_newer_one_stays_and_the_log_has_the_other(pair, first_at, second_at, kept):
    first, second = pair
    commit_at(first, first_at, title="Title of the first")
    commit_at(second, second_at, title="Title of the second")
    ok(first, second)
    assert first.load()["title"] == kept
    line = first.load()["log"][-1]["text"]
    assert "title was changed on two computers" in line and "Title of the first" in line and "Title of the second" in line


def test_a_value_beats_an_emptied_field_and_notes_keep_the_lines_of_both(pair):
    first, second = pair
    first.set(notes="common line", title="Working title")
    ok(first, second)
    first.set(notes="common line\nfirst line", title="")
    second.set(notes="second line\ncommon line", title="Final title")
    ok(first, second)
    paper = first.load()
    assert set(paper["notes"].splitlines()) == {"common line", "first line", "second line"} and paper["title"] == "Final title"


def test_settings_are_merged(pair):
    first, second = pair
    first.ws.save_settings({"fields": ["nlp"], "watch": {}})
    second.ws.save_settings({"show_estimates": False})
    ok(first, second)
    assert first.ws.settings()["fields"] == ["nlp"] and first.ws.settings()["show_estimates"] is False


def test_settings_that_cannot_be_read_give_way(pair):
    first, second = pair
    (first.ws.root / "settings.yaml").write_text("fields: [nlp\n")
    first.ws.changed("edited by hand")
    second.ws.save_settings({"fields": ["cv"]})
    for computer in (first, second, first):
        computer.sync.now()
    assert first.ws.settings()["fields"] == ["cv"]
    conflict, = first.sync.conflicts()
    assert (conflict["kind"], conflict["path"], conflict["slug"]) == ("file", "settings.yaml", "")
    with pytest.raises(ActionError, match="cannot be read"):
        first.sync.resolve(conflict["id"], "theirs")
    first.sync.resolve(conflict["id"], "mine")
    assert first.sync.conflicts() == []


# ---------------------------------------------------------------- the life cycle: the user decides
def test_a_submission_on_each_computer(pair):
    first, second = pair
    submit(first, "ICML")
    submit(second, "SIGKDD")
    first.set(notes="note of the first")
    second.set(title="Title of the second")
    ok(first, second)
    paper, state = second.load(), second.sync.state()
    assert [s["venue"] for s in paper["submissions"]] == ["SIGKDD"] and paper["status"] == "submitted"
    assert (paper["notes"], paper["title"]) == ("note of the first", "Title of the second")     # the rest is merged
    assert state["status"] == "conflict" and state["conflicts"] == 1 and "your choice" in state["message"]
    conflict, = first.sync.conflicts()                                  # the first computer shows the same
    assert conflict == second.sync.conflicts()[0]
    assert (conflict["kind"], conflict["slug"], conflict["name"]) == ("record", "lantern", "Lantern")
    assert conflict["differences"] == [{"label": "SIGKDD 2027", "mine": "recorded", "theirs": "not recorded"},
                                       {"label": "ICML 2027", "mine": "not recorded", "theirs": "recorded"}]


@pytest.mark.parametrize(("keep", "venue"), [("mine", "SIGKDD"), ("theirs", "ICML")])
def test_the_choice_reaches_the_other_computer(pair, keep, venue):
    first, second = pair
    submit(first, "ICML")
    submit(second, "SIGKDD")
    ok(first, second)
    second.set(title="Changed while the choice was open")
    first.sync.resolve(first.sync.conflicts()[0]["id"], keep)
    ok(first, second)
    for computer in pair:
        paper = computer.load()
        assert [s["venue"] for s in paper["submissions"]] == [venue]
        assert paper["title"] == "Changed while the choice was open"
        assert computer.sync.conflicts() == [] and not computer.ws.conflicts_dir.exists()
        assert computer.sync.state()["status"] == "ok"


def test_the_folders_of_this_computer_survive_the_choice(pair):
    first, second = pair
    submit(first, "ICML")
    submit(second, "SIGKDD")
    ok(first, second)
    first.set(dirs=["/home/me/lantern"], latex_dir="/home/me/lantern/tex")
    first.sync.resolve(first.sync.conflicts()[0]["id"], "theirs")
    assert first.load()["project"]["dirs"] == ["/home/me/lantern"]
    assert "/home/me" not in (first.ws.papers_dir / "lantern.yaml").read_text()


@pytest.mark.parametrize("later", ["first", "second"])
def test_a_meta_review_here_and_a_rejection_there(pair, later, make_app):
    """Merged field by field this gave a paper in "Awaiting decision" with a rejected submission, and an error page."""
    first, second = pair
    submit(first, "ICML")
    with first.edit() as paper:
        store.add_review(paper, "R1", {"score": 6})
    ok(first, second)

    def act(computer: Computer) -> None:
        with computer.edit() as paper:
            if computer is first:
                store.record_meta(paper, 7)
            else:
                store.decide(second.ws, paper, "rejected")
    for computer in (pair if later == "second" else reversed(pair)):
        act(computer)
    ok(first, second)
    assert second.load()["status"] == "preparing" and second.load()["round"] == 2
    labels = {row["label"]: (row["mine"], row["theirs"]) for row in first.sync.conflicts()[0]["differences"]}
    assert labels["Status"] == ("Preparing", "Awaiting decision") and labels["ICML 2027: decision"][1] == "none"
    assert make_app(ws=first.ws, sync=first.sync).test_client().get("/papers/lantern").status_code == 200


def test_both_did_the_same(pair):
    first, second = pair
    submit(first, "ICML")
    ok(first, second)
    for computer in pair:
        with computer.edit() as paper:
            store.decide(computer.ws, paper, "accepted", "2027-01-20")
    ok(first, second)
    assert first.load()["status"] == "accepted" and first.sync.conflicts() == []


def test_three_computers(pair, tmp_path, remote):
    first, second = pair
    third = Computer(tmp_path / "third")
    third.sync.setup_remote(str(remote))
    for computer, venue, note in ((first, "ICML", "a"), (second, "SIGKDD", "b"), (third, "WSDM", "c")):
        submit(computer, venue)
        store.create(computer.ws, f"paper-{note}", f"Paper {note}")
        computer.set(notes=f"note {note}")
    ok(first, second, third)
    assert {p["slug"] for p in store.load_all(first.ws)} == {"lantern", "paper-a", "paper-b", "paper-c"}
    assert set(first.load()["notes"].splitlines()) == {"note a", "note b", "note c"}
    conflicts = first.sync.conflicts()
    assert len(conflicts) == 2 and first.sync.state()["message"].startswith("2 changes")
    venues = {row["label"] for conflict in conflicts for row in conflict["differences"]} | \
             {f"{s['venue']} 2027" for s in first.load()["submissions"]}
    assert venues == {"ICML 2027", "SIGKDD 2027", "WSDM 2027"}          # nobody's submission is lost
    for conflict in conflicts:
        third.sync.now()
        third.sync.resolve(conflict["id"], "mine")
    ok(first, second, third)
    assert first.sync.state()["status"] == "ok"


# ---------------------------------------------------------------- removed papers
def with_review(computer: Computer) -> str:
    with computer.edit() as paper:
        sub = store.submit(computer.ws, paper, "ICML", "2027", "icml")
        review = store.add_review(paper, "R1", {"overall": 4})
        review["file"] = store.write_review(computer.ws, paper, sub, "R1", "Fine.")
        return review["file"]


def test_removed_here_and_changed_there(pair):
    first, second = pair
    file = with_review(first)
    ok(first, second)
    store.delete(first.ws, "lantern")
    second.set(notes="still working on it")
    ok(first, second)
    paper = first.load()
    assert paper["notes"] == "still working on it" and "Removed on one computer" in paper["log"][-1]["text"]
    assert store.open_data_file(first.ws, file, {".md"}).read_text() == "Fine.\n"     # its files are back too


def test_changed_here_and_removed_there(pair):
    first, second = pair
    file = with_review(first)
    ok(first, second)
    first.set(notes="still working on it")
    store.delete(second.ws, "lantern")
    ok(first, second)
    assert second.load()["notes"] == "still working on it"
    assert store.open_data_file(second.ws, file, {".md"}).exists()


def test_removed_and_not_changed(pair):
    first, second = pair
    with_review(first)
    ok(first, second)
    store.delete(first.ws, "lantern")
    ok(first, second)
    assert store.load_all(second.ws) == [] and not (second.ws.reviews_dir / "lantern").exists()


def test_the_folders_of_a_removed_paper_do_not_go_to_the_next_one(pair, tmp_path):
    first, second = pair
    (tmp_path / "old.pdf").write_bytes(PDF)
    second.set(dirs=["/home/me/old"], pdf=str(tmp_path / "old.pdf"))
    store.delete(first.ws, "lantern")
    ok(first, second)
    store.create(first.ws, "lantern", "Lantern", "Another paper")
    ok(first, second)
    assert second.load()["project"]["dirs"] == [] and second.load()["paper"]["pdf"] == ""
    submit(second, "ICML")
    assert not list(second.ws.versions_dir.rglob("*.pdf"))


@pytest.mark.parametrize("merged_on", ["first", "second"])
@pytest.mark.parametrize("keep", ["mine", "theirs"])
def test_removed_and_added_again_while_the_other_one_works_on_it(pair, keep, merged_on):
    """Both papers are "lantern" and differ in their submissions. Whichever the user keeps has its texts. "mine" is the version
    of the computer that merged."""
    first, second = pair
    with_review(first)
    ok(first, second)
    store.delete(first.ws, "lantern")
    store.create(first.ws, "lantern", "Lantern", "Small lights")
    with_review(first)
    with second.edit() as paper:
        review = store.add_review(paper, "R2", {"overall": 3})
        review["file"] = store.write_review(second.ws, paper, paper["submissions"][0], "R2", "Good.")
    ok(*(pair if merged_on == "second" else pair[::-1]))
    conflict, = first.sync.conflicts()
    first.sync.resolve(conflict["id"], keep)
    ok(first, second)
    for computer in pair:
        reviews = computer.load()["submissions"][0]["reviews"]
        assert len(reviews) == (2 if (keep, merged_on) in (("mine", "second"), ("theirs", "first")) else 1)
        for review in reviews:
            assert store.open_data_file(computer.ws, review["file"], {".md"}).exists()


# ---------------------------------------------------------------- other files, and broken ones
def test_a_text_that_both_changed(pair):
    first, second = pair
    path = "reviews/lantern/s1/aB3d.md"
    for computer, text in ((first, "one\n"), (second, "two\n")):
        store.write_data_file(computer.ws, computer.ws.root / path, text)
        computer.ws.changed("Lantern: review text")
    ok(first, second)
    conflict, = first.sync.conflicts()
    assert (conflict["kind"], conflict["path"], conflict["slug"]) == ("file", path, "lantern")
    assert (first.ws.root / path).read_text() == "two\n"
    first.sync.resolve(conflict["id"], "theirs")
    ok(first, second)
    assert (second.ws.root / path).read_text() == "one\n"


def test_a_discussion_that_only_got_longer_is_no_conflict(pair):
    first, second = pair
    path = "reviews/lantern/s1/discussion.md"
    for computer, text in ((first, "one\ntwo\n"), (second, "one\n")):
        store.write_data_file(computer.ws, computer.ws.root / path, text)
        computer.ws.changed("Lantern: discussion")
    ok(first, second)
    assert (second.ws.root / path).read_text() == "one\ntwo\n" and first.sync.conflicts() == []


@pytest.mark.parametrize("broken_one", ["first", "second"])
def test_a_record_that_cannot_be_read_gives_way(pair, broken_one):
    first, second = pair
    bad, good = pair if broken_one == "first" else (second, first)
    (bad.ws.papers_dir / "lantern.yaml").write_text("name: [\n")
    bad.ws.changed("edited by hand")
    good.set(notes="good one")
    for computer in (*pair, *pair):
        computer.sync.now()
    for computer in pair:
        assert computer.load()["notes"] == "good one"
        conflict, = computer.sync.conflicts()
        assert conflict["differences"][0]["theirs"] == "cannot be read"
        assert (computer.ws.conflicts_dir / conflict["id"] / "lantern.yaml").read_text() == "name: [\n"
    with pytest.raises(ActionError, match="cannot be read"):
        first.sync.resolve(conflict["id"], "theirs")
    first.sync.resolve(conflict["id"], "mine")
    ok(first, second)


def test_a_conflict_from_a_shared_repository_cannot_write_elsewhere(pair, tmp_path):
    first, _ = pair
    for number, path in enumerate(("../../evil.md", "/tmp/evil.md", ".git/hooks/x", ".local/paths.yaml", "papers/../../x.md",
                                   "reviews\\..\\..\\x.md", "conflicts/x/info.json")):
        folder = first.ws.conflicts_dir / f"x-{number}"
        folder.mkdir(parents=True)
        (folder / "info.json").write_text(json.dumps({"kind": "file", "path": path, "found": "2026-12-01"}))
        (folder / path.split("/")[-1]).write_text("evil")
        with pytest.raises(ActionError, match="cannot be read"):
            first.sync.resolve(folder.name, "theirs")
    shown = first.sync.conflicts()
    assert len(shown) == 7 and {row["differences"][0]["theirs"] for row in shown} == {"cannot be read"}
    for row in shown:
        first.sync.resolve(row["id"], "mine")                   # the user can get rid of them
    assert first.sync.state()["conflicts"] == 0
    with pytest.raises(ActionError, match="already made"):
        first.sync.resolve("../first", "theirs")
    with pytest.raises(ActionError, match="which version"):
        first.sync.resolve("x-0", "both")
    assert not (tmp_path / "evil.md").exists()


@posix
def test_links_and_a_local_folder_in_a_shared_repository(pair, tmp_path):
    first, second = pair
    secret = tmp_path / "secret.txt"
    secret.write_text("not for others")
    (first.ws.papers_dir / "evil.yaml").symlink_to(secret)
    first.git("add", "-A")
    first.git("commit", "-qm", "a link")
    first.sync.now()
    second.sync.now()
    planted = second.ws.papers_dir / "evil.yaml"
    assert planted.exists() and not planted.is_symlink() and "not for others" not in planted.read_text()
    (first.ws.papers_dir / "evil.yaml").unlink()
    first.git("add", "-f", ".local/paths.yaml") if (first.ws.local / "paths.yaml").exists() else first.set(dirs=["/x"])
    first.git("add", "-f", ".local/paths.yaml")
    first.git("commit", "-qam", "private folder")
    first.sync.now()
    state = second.sync.now()
    assert state["status"] == "error" and ".local" in state["message"]
    assert not (second.ws.local / "paths.yaml").exists()


# ---------------------------------------------------------------- git in odd states
def test_a_lock_that_a_crash_left(pair):
    first, second = pair
    lock = first.ws.root / ".git" / "index.lock"
    lock.touch()
    first.set(notes="written while git was locked")
    state = first.sync.now()
    assert state["status"] == "pending" and "git command" in state["message"] and lock.exists()     # may be in use
    os.utime(lock, (time.time() - 3600,) * 2)
    ok(first, second)
    assert second.load()["notes"] == "written while git was locked"


def test_a_merge_that_was_cut_off(pair):
    """A half finished `git merge` of the user, with conflict marks in the files."""
    first, second = pair
    for name in ("reviews/lantern/s1/a.md", "settings.yaml"):
        for computer, text in ((first, "fields: [nlp]\n"), (second, "fields: [cv]\n")):
            store.write_data_file(computer.ws, computer.ws.root / name, text)
            computer.ws.changed("files")
    first.sync.now()
    second.git("fetch", "-q")
    second.git("merge", "origin/main", MAY_FAIL="1")
    assert (second.ws.root / ".git" / "MERGE_HEAD").exists()
    assert "<<<<<<<" in (second.ws.root / "settings.yaml").read_text()
    second.set(notes="edited in between")
    ok(first, second)
    assert sorted(first.ws.settings()["fields"]) == ["cv", "nlp"] and first.load()["notes"] == "edited in between"
    assert not any(b"<<<<<<<" in content for content in first.files().values())
    assert len(first.sync.conflicts()) == 1


def test_an_update_that_was_cut_off(pair):
    """The power went while git was writing the files of the other computer: some are new, the history is not."""
    first, second = pair
    store.create(first.ws, "tidepool", "Tidepool")
    submit(first, "ICML")
    first.sync.now()
    second.git("fetch", "-q")
    (second.ws.papers_dir / "lantern.yaml").write_bytes((first.ws.papers_dir / "lantern.yaml").read_bytes())
    ok(first, second)
    assert second.load()["status"] == "submitted" and second.load("tidepool") and second.sync.conflicts() == []


@pytest.mark.parametrize("then", ["there is space", "still full", "restarted"])
def test_a_disk_that_is_full_while_git_writes_the_files(pair, monkeypatch, then):
    """git removes the old files, makes the new ones and cannot fill them. Nobody may take that for a change of the user."""
    first, second = pair
    submit(first, "ICML")
    for slug in ("tidepool", "mosaic"):
        store.create(first.ws, slug, slug.capitalize(), f"All about {slug}")
    ok(first, second)
    for slug in ("lantern", "tidepool", "mosaic"):
        first.set(slug, notes="A longer note, " * 9)
    for name in ("reviews/lantern/s1/a.md", "reviews/lantern/s1/b.md"):
        store.write_data_file(first.ws, first.ws.root / name, "Clear paper.\n")
    first.ws.changed("Lantern: files")
    first.sync.now()
    before = second.files()
    git = gitcmd.Git.run

    def full(self, *args, **options):
        if args[0] != "merge":
            return git(self, *args, **options)
        for number, path in enumerate(git(self, "diff", "--name-only", "-z", "HEAD", args[-1]).names):
            data = git(self, "cat-file", "blob", f"{args[-1]}:{path}").out
            (second.ws.root / path).parent.mkdir(parents=True, exist_ok=True)
            (second.ws.root / path).write_bytes(data[:(0, 30, len(data))[number % 3]])
        raise gitcmd.GitError("unknown", "No space left on device")
    with monkeypatch.context() as patch:
        patch.setattr(gitcmd.Git, "run", full)
        if then != "there is space":
            patch.setattr(store, "write_data_file", lambda *args: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        assert second.sync.now()["status"] == "error"
        if then == "still full":
            assert "No space left on device" in second.sync.now()["message"]
    assert second.files() == before if then == "there is space" else "it is empty" in str(store.broken(second.ws))
    if then == "restarted":
        second = Computer(second.ws.root.parent)
        second.cfg.data["sync"] = first.cfg.data["sync"]
    ok(second, first)
    for slug in ("lantern", "tidepool", "mosaic"):
        assert first.load(slug)["notes"].startswith("A longer note") and first.load(slug)["title"]
    assert len(first.load()["submissions"]) == 1 and second.sync.conflicts() == []
    assert second.files()["reviews/lantern/s1/b.md"] == b"Clear paper.\n"


def test_an_empty_record_never_replaces_a_paper(pair):
    first, second = pair
    submit(first, "ICML")
    ok(first, second)
    (second.ws.papers_dir / "lantern.yaml").write_bytes(b"")
    assert store.broken(second.ws) == [{"file": "papers/lantern.yaml", "error": "it is empty"}]
    ok(second, first)
    assert first.load() == second.load() and len(first.load()["submissions"]) == 1
    (second.ws.papers_dir / "lantern.yaml").write_text("name: Lantern\nstatus: [half", encoding="utf-8")
    assert second.sync.now()["status"] == "ok"                  # a hand edit that is not finished is the user's
    assert (second.ws.papers_dir / "lantern.yaml").read_text(encoding="utf-8").endswith("[half")


def test_an_unfinished_rebase_belongs_to_the_user(pair):
    first, _ = pair
    (first.ws.root / ".git" / "rebase-merge").mkdir()
    state = first.sync.now()
    assert state["status"] == "error" and "rebase is unfinished" in state["message"]


@pytest.mark.parametrize("what", ["the last commit", "index", "HEAD", "refs/heads/main"])
def test_a_damaged_history_is_repaired_by_connecting_again(pair, remote, what):
    """Files that a power cut left empty. The title differs from the one on the other side, which must not look like another
    paper with the same id: `sync.json` still knows how far this folder had come."""
    first, second = pair
    first.sync.now()
    first.set(title="Only on the first")
    if what == "the last commit":
        head = first.git("rev-parse", "HEAD").strip()
        what = f"objects/{head[:2]}/{head[2:]}"
    broken = first.ws.root / ".git" / what
    broken.chmod(0o600)
    broken.write_bytes(b"")
    second.set(notes="from the second")
    second.sync.now()
    state = first.sync.now()
    assert state["status"] == "error" and "in Settings" in state["message"]
    first.sync.setup_remote(str(remote))
    ok(first, second)
    paper, = store.load_all(second.ws)
    assert (paper["title"], paper["notes"]) == ("Only on the first", "from the second")
    assert first.sync.conflicts() == []


def test_a_file_in_the_way(pair):
    first, second = pair
    (first.ws.root / "README.md").write_bytes(b"from GitHub\n")          # write_text makes other line ends on Windows
    first.git("add", "README.md")
    first.git("commit", "-qm", "readme")
    first.sync.now()
    (second.ws.root / "README.md").write_text("my own\n")
    state = second.sync.now()
    assert state["status"] == "error" and "README.md" in state["message"]
    assert (second.ws.root / "README.md").read_text() == "my own\n"
    (second.ws.root / "README.md").unlink()
    ok(first, second)


def test_another_data_folder_is_not_mixed_in(pair, tmp_path):
    """The setting is for this computer. With --data another folder may be open."""
    first, _ = pair
    other = Workspace.create(tmp_path / "other")
    store.create(other, "private", "Private")
    sync = Sync(other, first.cfg)
    sync.on_change("x")
    assert sync.now()["status"] == "error" and "not the one that is synced" in sync.state()["message"]
    assert not (other.root / ".git").exists()


def test_a_data_folder_that_is_gone(pair, tmp_path):
    first, _ = pair
    first.ws.root.rename(tmp_path / "unplugged")
    state = first.sync.now()
    assert state["status"] == "error" and "does not exist" in state["message"]
    first.sync.on_change("x")
    assert not first.ws.root.exists()


def test_a_file_that_is_too_large_stays_here(pair):
    first, second = pair
    big = first.ws.versions_dir / "lantern" / "video.zip"
    big.parent.mkdir(parents=True)
    with big.open("wb") as fh:
        fh.truncate(gitsync.MAX_FILE + 1)           # takes no space on the disk
    first.set(notes="with a big file")
    first.sync.now()
    second.sync.now()
    state = first.sync.state()
    assert state["status"] == "ok" and state["skipped"] == ["versions/lantern/video.zip"]
    assert state["message"] == "Synced just now, except video.zip (over 50 MB)"
    assert second.load()["notes"] == "with a big file" and not (second.ws.versions_dir / "lantern").exists()


def test_the_other_side_was_faster(pair, monkeypatch):
    """Somebody pushes between our fetch and our push."""
    first, second = pair
    first.set(notes="from the first")
    second.set(title="From the second")
    original, pushes = Sync._git_remote, []

    def slow(self, git, login, timeout, *args):
        if self is first.sync and args[0] == "push":
            pushes.append(1)
            if len(pushes) == 1:
                assert second.sync.now()["status"] == "ok"
        return original(self, git, login, timeout, *args)
    monkeypatch.setattr(Sync, "_git_remote", slow)
    assert first.sync.now()["status"] == "ok" and len(pushes) == 2
    ok(first, second)
    assert (second.load()["notes"], first.load()["title"]) == ("from the first", "From the second")


def test_two_syncs_at_once_on_one_computer(pair):
    """The server and the command line, each with its own Sync object."""
    first, second = pair
    other = Sync(first.ws, first.cfg)
    first.set(notes="x")
    threads = [threading.Thread(target=sync.now) for sync in (first.sync, other, first.sync, other)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert first.sync.state()["status"] == other.state()["status"] == "ok"
    ok(first, second)


@posix
def test_the_users_global_git_settings_do_not_disturb(pair, tmp_path):
    first, second = pair
    hook = program(tmp_path / "hooks", "pre-commit", "exit 1")
    ignore = tmp_path / "ignore"
    ignore.write_text("build.yaml\nreviews\n")
    Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text(
        f"[core]\n hooksPath = {hook.parent}\n excludesFile = {ignore}\n autocrlf = true\n"
        "[commit]\n gpgsign = true\n[gpg]\n program = /bin/false\n[merge]\n ff = only\n verifySignatures = true\n")
    store.create(first.ws, "build", "Build")
    second.set(notes="x")
    ok(first, second)
    assert second.load("build")["name"] == "Build"


# ---------------------------------------------------------------- the network
@pytest.fixture
def online(server, tmp_path):  # noqa: F811
    """A computer that is connected to the web server, as to GitHub without a token."""
    server.repo("papers.git")
    server.token = "dummy"
    Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text(
        f'[credential "{server.url}"]\n helper = "!f() {{ test $1 = get && echo username=me && echo password=dummy; }}; f"\n')
    computer = Computer(tmp_path / "first")
    store.create(computer.ws, "lantern", "Lantern")
    computer.sync.setup_remote(f"{server.url}/papers.git")
    return computer


def test_offline_changes_wait(online, server):  # noqa: F811
    address = server._http.server_address
    server.close()
    online.set(notes="on a train")
    online.set(notes="on a train, second edit")
    state = online.sync.now()
    assert state["status"] == "offline" and state["message"] == "Offline, 2 changes waiting" and state["ahead"] == 2
    assert Sync(online.ws, online.cfg).state()["message"] == state["message"]       # also after a restart
    assert address


def test_a_server_with_problems_counts_as_offline(online, server):  # noqa: F811
    server.refuse = (503, "down for maintenance")
    state = online.sync.now()
    assert state["status"] == "offline" and "did not answer properly" in state["message"]


def test_a_login_that_is_no_longer_accepted(online, server):  # noqa: F811
    server.token = "changed"
    online.set(notes="x")
    state = online.sync.now()
    assert state["status"] == "auth" and "did not accept your login" in state["message"] and state["ahead"] == 1
    server.token = "dummy"
    assert online.sync.now()["status"] == "ok"


def test_a_repository_where_the_user_may_only_read(online, server):  # noqa: F811
    server.refuse_push = (403, "Write access to repository not granted.")
    online.set(notes="x")
    state = online.sync.now()
    assert state["status"] == "error" and "may not write" in state["message"]


def test_a_repository_that_was_removed(online, server):  # noqa: F811
    (server.folder / "papers.git").rename(server.folder / "renamed.git")
    state = online.sync.now()
    assert state["status"] == "error" and "was not found" in state["message"]


def test_a_public_repository_is_refused(server, tmp_path):  # noqa: F811
    server.repo("papers.git")
    server.token, server.public = "dummy", True
    computer = Computer(tmp_path / "first")
    with pytest.raises(ActionError, match="is public"):
        computer.sync.setup_remote(f"{server.url}/papers.git")
    assert not (computer.ws.root / ".git").exists()


def test_a_repository_that_becomes_public_gets_nothing_more(online, server):  # noqa: F811
    server.public = True
    online.sync._checked_at = -gitsync.DAILY            # as after a day, or a restart
    online.set(notes="secret idea")
    before = len(server.paths)
    state = online.sync.now()
    assert state["status"] == "public" and "is public" in state["message"] and state["private"] is False
    assert not any("receive-pack" in path for path in server.paths[before:])
    assert online.git("log", "-1", "--format=%s").strip() == "Lantern: Details changed"     # kept here
    online.sync.now()
    server.public = False
    assert online.sync.now()["status"] == "ok"
    assert "secret idea" in online.git("show", "origin/main:papers/lantern.yaml")


# ---------------------------------------------------------------- GitHub
@pytest.fixture
def hub(server, monkeypatch):  # noqa: F811
    """github.com, played by the web server; `info` is what its interface says about the repository."""
    server.repo("jane/papers.git")
    server.token = TOKEN
    info = {"full_name": "jane/papers", "private": True, "visibility": "private", "archived": False, "push": True,
            "url": f"{server.url}/jane/papers"}
    monkeypatch.setattr(github, "HOST", server.url)
    monkeypatch.setattr(github, "whoami", lambda login: {"login": "jane", "id": 4711})
    monkeypatch.setattr(github, "repo_info", lambda owner, name, login: info)
    monkeypatch.setattr(github, "create_repo", lambda name, login: name)
    vault.put("github", TOKEN)
    return info


def test_github_with_a_token(hub, server, tmp_path, caplog):  # noqa: F811
    computer = Computer(tmp_path / "first")
    store.create(computer.ws, "lantern", "Lantern")
    state = computer.sync.setup_github("papers", create=True, login="token")
    assert (state["mode"], state["status"], state["name"], state["private"]) == ("github", "ok", "jane/papers", True)
    assert state["message"] == "Synced with GitHub just now" and state["link"] == f"{server.url}/jane/papers"
    assert computer.git("log", "-1", "--format=%ae %an").strip() == "4711+jane@users.noreply.github.com jane"
    assert {login for login in server.logins} == {("x-access-token", TOKEN)}
    # The token is nowhere but in the vault.
    server.token = "expired"
    state = computer.sync.now()
    assert state["status"] == "auth" and "token" in state["message"]
    kept = [p.read_bytes() for p in computer.ws.root.rglob("*") if p.is_file()] + [computer.cfg.path.read_bytes()]
    assert not any(TOKEN.encode() in content for content in kept)
    assert TOKEN not in json.dumps(state) + caplog.text + repr(vars(computer.sync))
    computer.sync.turn_off()
    assert vault.where("github") is None and computer.sync.state()["status"] == "off"
    assert UserConfig(computer.cfg.path, read_yaml(computer.cfg.path)).data["sync"]["mode"] == "off"
    assert (computer.ws.root / ".git").exists()                 # the history stays


@posix
def test_github_with_the_gh_command(hub, server, tmp_path, monkeypatch):  # noqa: F811
    program(tmp_path / "with space", "gh", f'test "$3" = get && echo username=jane && echo password={TOKEN}')
    monkeypatch.setenv("PATH", f"{tmp_path / 'with space'}{os.pathsep}{os.environ['PATH']}")
    vault.remove("github")
    computer = Computer(tmp_path / "first")
    assert computer.sync.setup_github("jane/papers", login="gh")["status"] == "ok"
    assert set(server.logins) == {("jane", TOKEN)}
    assert Path(os.environ["GIT_CONFIG_GLOBAL"]).exists() is False      # the user's settings are not touched
    monkeypatch.setattr(gitcmd, "find", lambda name: None if name == "gh" else "git")
    assert computer.sync.now()["status"] == "auth"


def test_a_rule_that_turns_github_into_ssh_is_not_used(hub, server, tmp_path):  # noqa: F811
    Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text(f'[url "git@example.invalid:"]\n insteadOf = {server.url}/\n'
                                                     f'[url "ssh://git@example.invalid/"]\n pushInsteadOf = {server.url}/\n')
    computer = Computer(tmp_path / "first")
    assert computer.sync.setup_github("jane/papers", login="token")["status"] == "ok"


@pytest.mark.parametrize(("change", "text"), [
    ({"private": False, "visibility": "public"}, "is public"), ({"private": False, "visibility": "internal"}, "organisation"),
    ({"archived": True}, "archived"), ({"push": False}, "not write"),
])
def test_github_repositories_that_are_refused(hub, tmp_path, change, text):
    hub.update(change)
    computer = Computer(tmp_path / "first")
    with pytest.raises(ActionError, match=text):
        computer.sync.setup_github("jane/papers", login="token")
    assert not (computer.ws.root / ".git").exists() and computer.sync.state()["mode"] == "off"


def test_github_becomes_public(hub, server, tmp_path):  # noqa: F811
    computer = Computer(tmp_path / "first")
    computer.sync.setup_github("jane/papers", login="token")
    hub.update(private=False, visibility="public")
    fresh = Sync(computer.ws, computer.cfg)                             # the next start
    assert fresh.now()["status"] == "public"


def test_github_name_that_is_taken(hub, tmp_path, monkeypatch):
    def taken(name, login):
        raise github.GithubError("exists", "You already have a repository with this name.")
    monkeypatch.setattr(github, "create_repo", taken)
    with pytest.raises(ActionError, match="Connect that one"):
        Computer(tmp_path / "first").sync.setup_github("papers", create=True, login="token")


def test_github_without_a_way_to_sign_in(hub, tmp_path):
    computer = Computer(tmp_path / "first")
    with pytest.raises(ActionError, match="owner/name"):
        computer.sync.setup_github("papers", login="git")
    with pytest.raises(ActionError, match="how to sign in"):
        computer.sync.setup_github("jane/papers", login="password")
    vault.remove("github")
    with pytest.raises(ActionError, match="token is gone"):
        computer.sync.setup_github("jane/papers", login="token")


# ---------------------------------------------------------------- the background thread
@pytest.fixture
def quick(monkeypatch) -> None:
    """Seconds become hundredths."""
    for name, value in {"COMMIT_DELAY": 0.1, "COMMIT_LATEST": 1.0, "PUSH_DELAY": 0.3, "PUSH_LATEST": 2.0, "STOP_LIMIT": 0.5,
                        "RETRY": (0.2, 0.2, 0.2)}.items():
        monkeypatch.setattr(gitsync, name, value)


def wait_for(condition, seconds: float = 30.0) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.02)


def sync_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == gitsync.THREAD]


def test_changes_are_sent_in_the_background(pair, quick):
    first, second = pair
    second.set(title="Made before the start")
    second.sync.now()
    first.sync.start()
    try:
        wait_for(lambda: first.load()["title"] == "Made before the start")
        first.set(notes="typed in the browser")
        assert first.sync.state()["message"] in ("1 change waiting", "Syncing…")
        wait_for(lambda: first.sync.state()["status"] == "ok")
    finally:
        first.sync.stop()
    second.sync.now()
    assert second.load()["notes"] == "typed in the browser"


def test_200_quick_edits_become_a_few_commits(pair, quick, monkeypatch):
    first, second = pair
    monkeypatch.setattr(gitsync, "COMMIT_DELAY", 0.5)
    first.sync.start()
    wait_for(lambda: not first.sync.state()["syncing"])
    begin = time.monotonic()
    for number in range(200):
        first.set(notes=f"Step {number}")
    took = time.monotonic() - begin
    first.sync.stop()
    commits = first.git("log", "--format=%s", "-200").splitlines()
    assert sum(line.startswith("Lantern: ") for line in commits) <= 3 + took / 0.5
    second.sync.now()
    assert second.load()["notes"] == "Step 199"


def test_start_and_stop_leave_no_threads(pair, quick):
    first, _ = pair
    for _ in range(5):
        first.sync.start()
        first.sync.start()                              # twice is once
        assert len(sync_threads()) == 1
        first.sync.stop()
        first.sync.stop()
        assert sync_threads() == []


def test_the_last_changes_are_sent_at_the_end(pair, monkeypatch):
    first, second = pair
    first.sync.start()
    wait_for(lambda: first.sync.state()["status"] == "ok" and not first.sync.state()["syncing"])
    first.set(notes="right before the end")             # the normal delays: 2 s to the commit, 20 s to the push
    first.sync.stop()
    second.sync.now()
    assert second.load()["notes"] == "right before the end"


def test_stopping_while_the_server_hangs(online, server, quick):  # noqa: F811
    server.hang.set()
    online.sync.start()
    wait_for(lambda: online.sync.state()["syncing"])
    begin = time.monotonic()
    online.sync.stop()
    assert time.monotonic() - begin < 5 and sync_threads() == []


def test_a_change_during_the_first_round_after_being_offline_is_pushed_soon(pair, quick, monkeypatch):
    """While the state still says "offline", a change does not set the clock; the round that succeeds has to do it."""
    first, _ = pair
    first.sync.now()
    original, done = Sync._git_remote, []

    def slow(self, git, login, timeout, *args):
        if args[0] == "fetch" and not done:
            done.append(1)
            first.set(title="Changed during the fetch")
        return original(self, git, login, timeout, *args)
    monkeypatch.setattr(Sync, "_git_remote", slow)
    first.sync._status = "offline"
    first.sync.start()
    try:
        wait_for(lambda: done and first.sync.state()["status"] == "ok" and not first.sync.state()["ahead"])
        assert first.git("status", "--porcelain") == "" and first.git("rev-list", "origin/main..HEAD") == ""
    finally:
        first.sync._ahead, first.sync._messages = 0, []         # so that stop() does not push it
        first.sync.stop()


def test_a_change_during_a_round_is_pushed_soon(pair, quick, monkeypatch):
    first, second = pair
    original, done = Sync._git_remote, []

    def slow(self, git, login, timeout, *args):
        result = original(self, git, login, timeout, *args)
        if args[0] == "push" and not done:
            done.append(1)
            first.set(title="Changed during the push")
        return result
    monkeypatch.setattr(Sync, "_git_remote", slow)
    first.sync.start()
    try:
        first.set(notes="x")
        wait_for(lambda: done and first.sync.state()["status"] == "ok" and not first.sync.state()["ahead"])
    finally:
        first.sync._ahead, first.sync._messages = 0, []         # so that stop() does not push it
        first.sync.stop()
    second.sync.now()
    assert second.load()["title"] == "Changed during the push"


def test_the_thread_comes_back_after_a_failure(online, server, quick):  # noqa: F811
    server.refuse = (503, "down")
    online.sync.start()
    try:
        wait_for(lambda: online.sync.state()["status"] == "offline")
        online.set(notes="waits")
        server.refuse = None
        wait_for(lambda: online.sync.state()["status"] == "ok" and online.sync.state()["ahead"] == 0)
    finally:
        online.sync.stop()


def test_a_refused_login_is_not_tried_again_and_again(online, server, quick):  # noqa: F811
    server.token = "changed"
    online.sync.start()
    try:
        wait_for(lambda: online.sync.state()["status"] == "auth")
        tries = len(server.logins)
        online.set(notes="still committed")
        wait_for(lambda: "still committed" in online.git("show", "HEAD:papers/lantern.yaml"))
        time.sleep(0.5)                                     # longer than the pause before a push
        assert len(server.logins) == tries
    finally:
        online.sync.stop()


def test_a_bug_does_not_end_the_thread(pair, quick, monkeypatch, caplog):
    first, _ = pair
    monkeypatch.setattr(first.sync, "_need_private", lambda: 1 / 0)
    first.sync.start()
    try:
        wait_for(lambda: first.sync.state()["status"] == "error")
        assert "log file" in first.sync.state()["message"] and len(sync_threads()) == 1
    finally:
        first.sync.stop()


def test_connecting_while_the_app_runs_starts_the_thread(tmp_path, remote, quick):
    first = Computer(tmp_path / "first")
    first.sync.start()
    assert sync_threads() == []
    first.sync.setup_remote(str(remote))
    assert len(sync_threads()) == 1
    first.sync.turn_off()
    assert sync_threads() == []
    first.set(notes="x") if store.exists(first.ws, "lantern") else store.create(first.ws, "lantern", "Lantern")
    assert "lantern" not in first.git("ls-files")


def test_the_web_app_commits_what_the_user_does(pair, make_app):
    first, second = pair
    client = make_app(ws=first.ws, sync=first.sync).test_client()
    client.post("/papers/lantern/log", data={"text": "Sent the draft to Kim", "date": "2026-12-20"})
    ok(first, second)
    assert "Lantern: Sent the draft to Kim" in first.git("log", "--format=%s")
    assert second.load()["log"][-1]["text"] == "Sent the draft to Kim"


# ---------------------------------------------------------------- small parts
@pytest.mark.parametrize(("changes", "subject", "lines"), [
    ([], "Save changes", 1),
    (["Lantern: Rebuttal sent"], "Lantern: Rebuttal sent", 1),
    (["Lantern: a", "Lantern: a", " "], "Lantern: a", 1),
    (["Lantern: a", "Lantern: b"], "Lantern: 2 changes", 4),
    (["Lantern: a", "Tidepool: b", "Settings saved"], "3 changes", 5),
    ([f"Lantern: {n}" for n in range(70)], "Lantern: 70 changes", 53),
    (["two\nlines"], "two lines", 1),
])
def test_commit_message(changes, subject, lines):
    message = gitsync.commit_message(changes).splitlines()
    assert message[0] == subject and len(message) == lines


@pytest.mark.parametrize("url", ["https://example.org/me/x.git", "git@example.org:me/x.git", "ssh://git@example.org:22/x.git",
                                 "https://me@bitbucket.org/team/x.git", "file:///srv/x.git", "/srv/papers.git"])
def test_clean_remote(url):
    assert gitsync.clean_remote(f" {url} ") == (str(Path(url)) if url.startswith("/") else url)      # \\srv on Windows


@pytest.mark.parametrize("url", ["", "--upload-pack=x", "ext::sh -c x", "https://me:pw@example.org/x", "just words", "x\ny",
                                 "https://ghp_abcdefgh@github.com/a/b", "relative/path"])
def test_clean_remote_refuses(url):
    with pytest.raises(ActionError) as caught:
        gitsync.clean_remote(url)
    assert "ghp_abc" not in str(caught.value) and ":pw" not in str(caught.value)


def test_unknown_parts_of_a_record_are_merged_too():
    base = {"slug": "x", "status": "preparing", "round": 1, "submissions": [], "log": [], "later": {"a": 1, "b": 1}, "gone": 1}
    ours = {**copy.deepcopy(base), "later": {"a": 2, "b": 1}, "mine": "here"}
    theirs = {**copy.deepcopy(base), "later": {"a": 1, "b": 3, "c": 4}}
    del ours["gone"]
    merged, clash = gitmerge.merge_records(base, ours, theirs, theirs_newer=True)
    assert merged["later"] == {"a": 2, "b": 3, "c": 4} and merged["mine"] == "here" and "gone" not in merged and not clash


def test_the_backend_for_these_tests_exists():
    if BACKEND is None:
        (pytest.fail if os.environ.get("CI") else pytest.skip)("this git has no http server, so the tests about the network were "
                                                               "skipped")
