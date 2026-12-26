"""The commands add, import, sync, doctor and demo. The commands around the server are in test_serve.py."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import paperdesk
from paperdesk import cli, importers, store, venues, workspace
from paperdesk.errors import ActionError
from paperdesk.gitsync import Sync
from paperdesk.importers import ImportProblem
from paperdesk.userconfig import UserConfig


@pytest.fixture
def run(capsys, ws):
    """run("list") -> (exit code, stdout, stderr) on the data folder `ws`."""
    def call(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = cli.main([*argv, "--data", str(ws.root)])
        out = capsys.readouterr()
        return code, out.out, out.err
    return call


# ---------------------------------------------------------------- add
def test_adding_a_paper(run, ws):
    code, out, _ = run("add", "Lantern", "--title", "Small lights", "--area", "nlp", "--area", "ml")
    paper = store.load(ws, "lantern")
    assert code == 0 and "paperdesk show lantern" in out
    assert paper["title"] == "Small lights" and paper["areas"] == ["nlp", "ml"] and paper["status"] == "preparing"
    assert run("add", "Lantern")[0] == 0 and store.load(ws, "lantern-2")["name"] == "Lantern"
    assert run("add", "Tide pool", "--id", "My Id")[0] == 0 and store.load(ws, "my-id")["name"] == "Tide pool"
    code, _, err = run("add", "Other", "--id", "my-id")
    assert code == 1 and "already exists" in err
    code, _, err = run("add", "  ")
    assert code == 1 and "short name" in err and len(store.load_all(ws)) == 3


def test_an_unknown_area_is_refused(run, capsys):
    with pytest.raises(SystemExit):
        run("add", "Lantern", "--area", "astrology")
    assert "astrology" in capsys.readouterr().err


# ---------------------------------------------------------------- show and deadlines
def test_a_paper_is_found_by_its_name(run, ws):
    run("add", "Lantern")
    run("add", "東京 Lights")
    run("add", "Mosaic")
    run("add", "mosaic", "--id", "tiles")
    assert run("show", "Lantern")[0] == 0 and run("show", "LANTERN")[0] == 0
    assert run("show", "東京 lights")[1].startswith("東京 Lights")
    store.delete(ws, "mosaic")
    assert run("show", "Mosaic")[0] == 0
    run("add", "Mosaic", "--id", "more-tiles")
    code, _, err = run("suggest", "Mosaic")
    assert code == 1 and "several papers" in err and "tiles" in err and "more-tiles" in err
    names = {line.split()[0]: line for line in run("list")[1].splitlines()}
    assert "(" not in names["lantern"] and names["tiles"].endswith("(mosaic)") and names["lights"].endswith("(東京 Lights)")


def test_the_venue_that_decides_is_in_the_list(run, ws, paper_at):
    paper_at("awaiting")
    with store.edit(ws, "lantern") as paper:
        store.commit(paper, "COLING 2027")
    assert "COLING 2027" in run("list")[1] and "committed to COLING 2027" in run("show", "lantern")[1]


def test_the_name_is_not_repeated_in_front_of_the_title(run):
    run("add", "Lantern", "--title", "Lantern: Small lights")
    run("add", "Tidepool", "--title", "Sharing memory")
    run("add", "Mosaic")
    assert [run("show", slug)[1].splitlines()[0] for slug in ("lantern", "tidepool", "mosaic")] == [
        "Lantern: Small lights", "Tidepool: Sharing memory", "Mosaic"]


def test_an_estimate_is_called_a_model(run, paper_at):
    paper_at("reviews")
    out = run("show", "lantern")[1]
    assert "Estimate: The model puts these scores" in out and "not a prediction by the venue" in out


def test_mine_shows_only_what_concerns_the_papers(run, paper_at, catalogue):
    assert run("deadlines", "--mine")[1] == "Nothing in the next 120 days for your papers.\n"
    paper_at("submitted")                   # in the October cycle of the sample catalogue, not in the January one
    out = run("deadlines", "--mine")[1]
    assert "ARR October 2026" in out and "ARR January 2027" not in out and "ICML" not in out
    assert "ARR January 2027" in run("deadlines")[1]


# ---------------------------------------------------------------- import
IMPORTED = {"title": "Small lights", "venue": "ARR", "edition": "October 2026", "warnings": ["Two replies are missing"]}


@pytest.fixture
def importer(monkeypatch, tmp_path):
    """The importers replaced by a stand-in; a dict that a test changes, with what was applied under "applied"."""
    state = {"match": None, "plan": {"new_paper": True, "changes": ["Add the review of aB3d"]}, "applied": []}
    monkeypatch.setattr(importers, "load_file", lambda name, data: dict(IMPORTED))
    monkeypatch.setattr(importers, "match_paper", lambda ws, found: state["match"])
    monkeypatch.setattr(importers, "plan", lambda ws, found, slug: {**state["plan"], "slug": slug})
    monkeypatch.setattr(importers, "apply", lambda ws, found, slug: state["applied"].append(slug) or slug or "small-lights")
    (tmp_path / "page.pdf").write_bytes(b"%PDF-")
    state["file"] = str(tmp_path / "page.pdf")
    return state


def answer(monkeypatch, text: str) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda question: text)


def test_import_shows_the_changes_and_asks(run, importer, monkeypatch):
    answer(monkeypatch, "n")
    code, out, _ = run("import", importer["file"])
    assert code == 0 and importer["applied"] == [] and "Nothing was imported" in out
    for text in ("Small lights (ARR October 2026)", "a new paper", "Add the review of aB3d", "Two replies are missing"):
        assert text in out
    answer(monkeypatch, "y")
    code, out, _ = run("import", importer["file"])
    assert code == 0 and importer["applied"] == [None] and "paperdesk show small-lights" in out


def test_import_without_a_terminal_needs_yes(run, importer, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    code, _, err = run("import", importer["file"])
    assert code == 1 and "--yes" in err and importer["applied"] == []
    assert run("import", importer["file"], "--yes")[0] == 0 and importer["applied"] == [None]


def test_import_finds_the_paper_or_takes_the_named_one(run, importer, paper_at):
    paper_at("submitted")
    paper_at("submitted", slug="mosaic")
    importer["plan"]["new_paper"] = False
    importer["match"] = "lantern"
    assert "the paper lantern" in run("import", importer["file"], "--yes")[1]
    assert "the paper mosaic" in run("import", importer["file"], "--yes", "--paper", "mosaic")[1]
    assert importer["applied"] == ["lantern", "mosaic"]
    code, _, err = run("import", importer["file"], "--yes", "--paper", "nobody")
    assert code == 1 and "no paper called 'nobody'" in err and len(importer["applied"]) == 2


def test_import_with_nothing_new_changes_nothing(run, importer):
    importer["plan"]["changes"] = []
    code, out, _ = run("import", importer["file"], "--yes")
    assert code == 0 and "Nothing new" in out and importer["applied"] == []


def test_import_problems_are_explained(run, importer, monkeypatch, tmp_path):
    code, _, err = run("import", str(tmp_path / "gone.pdf"))
    assert code == 1 and "gone.pdf cannot be read" in err

    def refuse(name, data):
        raise ImportProblem("This PDF is not an OpenReview page.")
    monkeypatch.setattr(importers, "load_file", refuse)
    code, _, err = run("import", importer["file"])
    assert code == 1 and err == "This PDF is not an OpenReview page.\n"


# ---------------------------------------------------------------- sync
@pytest.fixture
def sync_on(cfg, monkeypatch):
    """sync_on(status, message) switches sync on, with a stand-in that ends in that state."""
    cfg.data["sync"] = {"mode": "github", "remote": "https://github.com/someone/secret-papers", "login": "gh"}
    cfg.save()

    def make(status: str, message: str = "", ahead: int = 0, conflicts: int = 0) -> None:
        state = {"mode": "github", "status": status, "message": message, "ahead": ahead, "last": None,
                 "remote": cfg.data["sync"]["remote"], "conflicts": conflicts}
        fake = type("Sync", (), {"__init__": lambda self, ws, cfg: None, "now": lambda self: state, "state": lambda self: state})
        monkeypatch.setattr("paperdesk.gitsync.Sync", fake)
    return make


def test_sync_says_what_happened(run, sync_on):
    sync_on("ok", "Synced with GitHub just now")
    assert run("sync")[:2] == (0, "Synced with GitHub just now\n")
    sync_on("conflict", "1 change from two computers waits for your choice", conflicts=1)      # the exchange itself worked
    code, out, _ = run("sync")
    assert code == 0 and "waits for your choice" in out and "Papers page" in out
    sync_on("auth", "Sign in to GitHub again")
    assert run("sync") == (1, "", "Sign in to GitHub again\n")


def test_sync_for_real_between_two_folders(run, ws, cfg, tmp_path):
    """With the real gitsync and a folder as the other side, as on a USB stick."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    subprocess.run(["git", "init", "--quiet", "--bare", str(tmp_path / "copy.git")], check=True)
    Sync(ws, cfg).setup_remote(str(tmp_path / "copy.git"))
    run("add", "Lantern")
    code, out, err = run("sync")
    assert code == 0 and "ynced" in out, err
    log = subprocess.run(["git", "-C", str(tmp_path / "copy.git"), "ls-tree", "-r", "--name-only", "main"], capture_output=True,
                         text=True)
    assert "papers/lantern.yaml" in log.stdout and ".local" not in log.stdout


def test_sync_that_is_off_says_how_to_turn_it_on(run):
    code, _, err = run("sync")
    assert code == 1 and "Sync is off" in err and "settings" in err


# ---------------------------------------------------------------- doctor
@pytest.fixture
def gh(monkeypatch):
    status = {"installed": True, "login": "someone", "error": None}
    monkeypatch.setattr("paperdesk.github.gh_status", lambda: status)
    return status


def test_the_report_holds_nothing_private(run, ws, gh, paper_at, sync_on, monkeypatch, catalogue):
    paper_at("reviews", slug="secretproject")
    sync_on("conflict", "Secretproject changed on two computers", ahead=2, conflicts=1)
    (ws.papers_dir / "hushhush.yaml").write_text("status: gone\nname: Hushhush\n")
    (ws.root / "extras.yaml").write_text("dates: 5\n")
    (ws.local / "paperdesk.log").write_text("x ERROR y: secretproject\nx INFO y: fine\n")
    monkeypatch.setenv("PAPERDESK_GITHUB_TOKEN", "ghp_abcdefghijklmnop1234")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(ws.root.parent))
    code, out, _ = run("doctor")
    assert code == 0
    for private in ("secretproject", "hushhush", "secret-papers", "someone", "ghp_", "aB3d", str(ws.root.parent)):
        assert private.lower() not in out.lower(), private
    for text in (paperdesk.__version__, "1, 1 cannot be read, extras.yaml has a problem", "signed in to GitHub",
                 "github, conflict, 2 changes waiting, 1 in conflict", "github from the environment", "overleaf none",
                 "9 venues, 2 ARR cycles", ", 1 error (", f"Data folder  ~{os.sep}{ws.root.name}\n"):
        assert text in out, text


def test_the_users_name_is_hidden_outside_the_home_folder(monkeypatch):
    monkeypatch.setattr(cli.getpass, "getuser", lambda: "ada")
    path = Path(os.sep) / "mnt" / "ada" / "canada"
    assert cli._private(path) == str(path).replace(f"{os.sep}ada{os.sep}", f"{os.sep}<user>{os.sep}")
    assert cli._private(Path.home() / "x") == f"~{os.sep}x"
    assert cli._private(Path(f"{Path.home()}-2")) != "~-2"


def test_doctor_works_when_things_are_broken(capsys, monkeypatch, tmp_path, gh):
    def doctor() -> str:
        capsys.readouterr()
        assert cli.main(["doctor"]) == 0
        return capsys.readouterr().out
    monkeypatch.delenv("PAPERDESK_HOME")
    assert "not chosen yet" in doctor()
    cfg = UserConfig.load()
    cfg.data["data_dir"] = str(tmp_path / "usb")
    cfg.save()
    assert "does not exist" in doctor() and not (tmp_path / "usb").exists()
    (tmp_path / "usb").mkdir()
    (tmp_path / "usb" / "thesis.tex").write_text("x")
    assert "not a data folder" in doctor()
    cfg.path.write_text("a: [")
    assert "config.yaml in it cannot be read" in doctor()
    monkeypatch.setattr("paperdesk.github.gh_status", lambda: 1 / 0)
    monkeypatch.setattr("paperdesk.gitcmd.git_path", lambda: None)
    out = doctor()
    assert "could not be checked (ZeroDivisionError)" in out and "not found (only needed for sync" in out


def test_doctor_sees_a_folder_inside_another_repository(run, ws, gh):
    assert "another git repository" not in run("doctor")[1]
    (ws.root.parent / ".git").mkdir()
    assert "inside another git repository, so sync does not run" in run("doctor")[1]


def test_doctor_changes_nothing(run, ws, gh, tmp_path, monkeypatch):
    before = sorted(p for p in ws.root.rglob("*"))
    monkeypatch.setattr(workspace.Workspace, "create", lambda root: pytest.fail("doctor only looks"))
    run("doctor")
    assert sorted(p for p in ws.root.rglob("*")) == before


# ---------------------------------------------------------------- demo
@pytest.fixture
def opened(monkeypatch):
    """Replaces the server of the demo; holds what it would have served."""
    seen: dict = {}

    def run_app(args, ws, cfg, password, sync, log_file, demo=False):
        seen.update(ws=ws, papers=len(store.load_all(ws)), config=cfg.path, sync=sync, demo=demo,
                    keyring=os.environ["PYTHON_KEYRING_BACKEND"], token=os.environ.get("PAPERDESK_GITHUB_TOKEN"))
    monkeypatch.setattr(cli, "run_app", run_app)
    monkeypatch.setenv("PAPERDESK_GITHUB_TOKEN", "ghp_abcdefghijklmnop1234")
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "")
    return seen


def test_the_demo_keeps_away_from_the_users_things(opened, tmp_path):
    assert cli.main(["demo", "--no-browser"]) == 0
    assert opened["papers"] == 5 and opened["demo"] and opened["sync"] is None
    assert opened["token"] is None and "fail" in opened["keyring"]
    assert tmp_path / "config" not in opened["config"].parents and not (tmp_path / "config").exists()
    assert not (tmp_path / "data").exists() and not opened["ws"].root.exists()          # gone when it stops


def test_a_demo_can_be_kept(opened, tmp_path, capsys):
    folder = tmp_path / "try"
    assert cli.main(["demo", "--data", str(folder)]) == 0 and (folder / "papers" / "lantern.yaml").is_file()
    assert cli.main(["demo", "--data", str(folder)]) == 1 and "not empty" in capsys.readouterr().err


def test_the_demo_checks_its_port(capsys):
    assert cli.main(["demo", "--port", "99999"]) == 1 and "no port 99999" in capsys.readouterr().err


# ---------------------------------------------------------------- what every command has in common
def test_every_command_is_in_the_help():
    names = cli.build_parser()._subparsers._group_actions[0].choices
    assert set(names) == {"serve", "demo", "setup", "add", "list", "show", "deadlines", "suggest", "import", "refresh", "sync",
                          "where", "doctor"}
    assert all(f"paperdesk {name}" in cli.__doc__ for name in names)


def test_refresh_reports_the_sources_it_could_not_reach(run, monkeypatch):
    def offline(url):
        raise OSError("no route")
    monkeypatch.setattr(venues, "_download", offline)
    code, out, err = run("refresh")
    assert code == 0 and "0 venues" in out and err.count("Could not fetch") == 3


def test_errors_for_the_user_have_no_traceback(run, monkeypatch):
    def fail(*_, **__):
        raise ActionError("The disk is full.")
    monkeypatch.setattr(store, "create", fail)
    assert run("add", "x") == (1, "", "The disk is full.\n")
