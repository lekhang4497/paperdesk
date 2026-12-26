"""Overleaf, played by the small git server of test_sync_git with the answers of Overleaf's own git bridge."""
from __future__ import annotations

import io
import os
import subprocess
import threading
import time
import zipfile

import pytest
from test_sync_git import server  # noqa: F401  (a fixture)

from paperdesk import gitcmd, overleaf, store, vault
from paperdesk.errors import ActionError

TOKEN = "olp_dummytoken123"
PROJECT = "0123456789abcdef01234567"
LINK = f"https://www.overleaf.com/project/{PROJECT}"
EXPIRED = "Your Overleaf Git authentication token has expired.\n\nGenerate a new authentication token in your Overleaf Account"


class Project:
    """An Overleaf project: every `edit` is a commit whose author date is the time of the edit."""

    def __init__(self, repo, work, branch: str):
        self.repo, self.work, self.branch = repo, work, branch
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        self.git("symbolic-ref", "HEAD", f"refs/heads/{branch}")

    def git(self, *args: str, **env: str) -> None:
        subprocess.run(["git", "-C", str(self.work), "-c", "user.name=Kim", "-c", "user.email=kim@localhost", *args], check=True,
                       env={**os.environ, **env}, capture_output=True)

    def edit(self, when: str, **files: str | bytes | None) -> None:
        for name, content in files.items():
            path = self.work / name.replace("__", "/").replace("_", ".")
            path.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                path.unlink()
            else:
                path.write_bytes(content if isinstance(content, bytes) else content.encode())
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "Update on Overleaf.", GIT_AUTHOR_DATE=when)
        self.git("push", "-q", str(self.repo), f"HEAD:refs/heads/{self.branch}")


@pytest.fixture(params=["main"])
def project(request, server, tmp_path, monkeypatch) -> Project:  # noqa: F811
    monkeypatch.setattr(overleaf, "HOST", server.url)
    monkeypatch.setattr(overleaf, "_paused_until", 0.0)
    vault.put("overleaf", TOKEN)
    server.token = TOKEN
    made = Project(server.repo(PROJECT, request.param), tmp_path / "work", request.param)
    made.edit("2026-10-01T10:00:00+02:00", main_tex="one\ntwo\n", figures__plot_pdf=b"%PDF-\0\1")
    return made


@pytest.fixture
def paper(ws, paper_at) -> dict:
    paper_at("submitted")
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"overleaf": LINK})
        paper["submissions"][0]["submitted"] = "2026-10-12"
    return store.load(ws, "lantern")


# ---------------------------------------------------------------- links
@pytest.mark.parametrize(("url", "expected"), [
    (LINK, PROJECT), (f"{LINK}/", PROJECT), (f"{LINK}?x=1#y", PROJECT),
    (f"https://overleaf.com/project/{PROJECT}/detached", PROJECT),
    (f"https://git.overleaf.com/{PROJECT}", PROJECT), (f"https://git@git.overleaf.com/{PROJECT}.git", PROJECT),
    ("https://www.overleaf.com/read/abcdefghijkl", None), ("https://www.overleaf.com/1234567890bcdfgh", None),
    (f"https://evil.example/project/{PROJECT}", None), (f"https://www.overleaf.com.evil.example/project/{PROJECT}", None),
    ("https://www.overleaf.com/project/0123", None), ("https://www.overleaf.com/project", None), ("", None), ("http://[x", None),
    (f"https://www.overleaf.com/project/{PROJECT}0", None),
])
def test_project_id(url, expected):
    assert overleaf.project_id(url) == expected


def test_status(cfg, monkeypatch):
    assert overleaf.status(cfg) == {"token": False, "where": ""}
    vault.put("overleaf", TOKEN)
    assert overleaf.status(cfg) == {"token": True, "where": "file"}


# ---------------------------------------------------------------- the last edit
@pytest.mark.parametrize("project", ["main", "master"], indirect=True)
def test_check(ws, cfg, paper, project, server):  # noqa: F811
    first = overleaf.check(ws, cfg, paper)
    assert (first["edited"], first["author"], len(first["commit"])) == ("2026-10-01T10:00:00+02:00", "Kim", 40)
    project.edit("2026-10-20T09:30:00+02:00", main_tex="one\nthree\n")
    assert overleaf.check(ws, cfg, paper)["edited"] == "2026-10-20T09:30:00+02:00"
    assert set(server.logins) == {("git", TOKEN)}
    assert not any("receive-pack" in path for path in server.paths)         # never a push


def test_a_project_whose_head_names_a_missing_branch(ws, cfg, paper, project):
    subprocess.run(["git", "-C", str(project.repo), "symbolic-ref", "HEAD", "refs/heads/other"], check=True)
    assert overleaf.check(ws, cfg, paper)["author"] == "Kim"
    subprocess.run(["git", "-C", str(project.repo), "update-ref", "-d", "refs/heads/main"], check=True)
    with pytest.raises(ActionError, match="sent nothing"):
        overleaf.check(ws, cfg, paper)


# ---------------------------------------------------------------- keeping the source
def test_freeze_source(ws, cfg, paper, project):
    sub_id = paper["submissions"][0]["id"]
    told = []
    ws.listeners.append(told.append)
    result = overleaf.freeze_source(ws, cfg, "lantern", sub_id)
    assert result["file"] == f"versions/lantern/{sub_id}-source.zip" and result["late"] is False
    version = store.load(ws, "lantern")["submissions"][0]["version"]
    assert version["source_copy"] == result["file"] and version["source_commit"] == result["commit"]
    with zipfile.ZipFile(ws.root / result["file"]) as archive:
        assert sorted(n for n in archive.namelist() if not n.endswith("/")) == ["figures/plot.pdf", "main.tex"]
        assert archive.read("main.tex") == b"one\ntwo\n"
    assert told == ["Lantern: Overleaf source kept"]


def test_freezing_again(ws, cfg, paper, project):
    sub_id = paper["submissions"][0]["id"]
    first = overleaf.freeze_source(ws, cfg, "lantern", sub_id)
    assert overleaf.freeze_source(ws, cfg, "lantern", sub_id)["file"] == first["file"]          # the same: one file
    project.edit("2026-10-13T00:30:00+02:00", main_tex="after the deadline\n")
    second = overleaf.freeze_source(ws, cfg, "lantern", sub_id)
    assert second["file"].endswith("-source-2.zip") and second["late"] is True
    assert (ws.root / first["file"]).exists()
    assert store.load(ws, "lantern")["submissions"][0]["version"]["source_copy"] == second["file"]


def test_an_old_submission_without_a_version(ws, cfg, paper, project):
    with store.edit(ws, "lantern") as changed:
        changed["submissions"][0].pop("version", None)
    overleaf.freeze_source(ws, cfg, "lantern", paper["submissions"][0]["id"])
    version = store.load(ws, "lantern")["submissions"][0]["version"]
    assert version["overleaf"] == LINK and version["kept"]


def test_the_lock_is_free_while_overleaf_is_asked(ws, cfg, paper, project, server):  # noqa: F811
    server.hang.set()
    worker = threading.Thread(target=overleaf.freeze_source, args=(ws, cfg, "lantern", paper["submissions"][0]["id"]))
    worker.start()
    while not server.logins and not server.paths:
        time.sleep(0.01)
    with store.edit(ws, "lantern") as changed:                  # another tab
        store.update_details(changed, {"notes": "written meanwhile"})
    server.hang.clear()
    worker.join(20)
    after = store.load(ws, "lantern")
    assert after["notes"] == "written meanwhile" and after["submissions"][0]["version"]["source_copy"]


def test_a_source_that_is_too_large(ws, cfg, paper, project, monkeypatch):
    monkeypatch.setattr(overleaf, "MAX_ZIP", 100)
    with pytest.raises(ActionError, match="keeps at most"):
        overleaf.freeze_source(ws, cfg, "lantern", paper["submissions"][0]["id"])
    assert not ws.versions_dir.joinpath("lantern").exists() or not list(ws.versions_dir.joinpath("lantern").glob("*.zip"))
    assert not list((ws.local / "overleaf").glob("*.zip"))


def test_a_submission_that_is_gone(ws, cfg, paper, project):
    with pytest.raises(ActionError, match="submission is not there"):
        overleaf.freeze_source(ws, cfg, "lantern", "s999")
    with pytest.raises(ActionError, match="paper is not there"):
        overleaf.freeze_source(ws, cfg, "tidepool", "s1")


# ---------------------------------------------------------------- changes since
def changes(ws, cfg) -> str:
    paper = store.load(ws, "lantern")
    return overleaf.changes_since(ws, cfg, paper, paper["submissions"][0])


def test_changes_since(ws, cfg, paper, project):
    with pytest.raises(ActionError, match="no copy of the source"):
        changes(ws, cfg)
    overleaf.freeze_source(ws, cfg, "lantern", paper["submissions"][0]["id"])
    assert changes(ws, cfg) == "Nothing changed since the source was kept."
    project.edit("2026-11-02T09:00:00+01:00", main_tex="one\nthree\nfour\n", figures__plot_pdf=b"%PDF-\0\2",
                 refs_bib="@article{x}\n")
    assert changes(ws, cfg).splitlines() == [
        "3 files changed since the source was kept. Last edit: Nov 2, 2026 by Kim",
        "figures/plot.pdf: changed", "main.tex: 2 lines added, 1 removed", "refs.bib: new"]


def test_changes_on_another_computer(ws, cfg, paper, project):
    """Only the zip travels to the other computer; the downloaded repository does not."""
    overleaf.freeze_source(ws, cfg, "lantern", paper["submissions"][0]["id"])
    (ws.local / "overleaf").rename(ws.local / "left-behind")
    project.edit("2026-11-02T09:00:00+01:00", main_tex=None, odd__na_me=b"x")
    assert changes(ws, cfg).splitlines()[1:] == ["main.tex: removed", "odd/na.me: new"]


@pytest.mark.skipif(os.name == "nt", reason='Windows allows no " and no \\ in a file name')
def test_file_names_with_strange_characters(ws, cfg, paper, project):
    (project.work / 'fig "1" ü\\b.tex').write_text("x\n")
    project.edit("2026-10-05T10:00:00+02:00", main_tex="one\n")
    overleaf.freeze_source(ws, cfg, "lantern", paper["submissions"][0]["id"])
    assert changes(ws, cfg).startswith("Nothing changed")


@pytest.mark.parametrize("content", [b"no zip at all", b""])
def test_a_damaged_copy(ws, cfg, paper, project, content):
    file = overleaf.freeze_source(ws, cfg, "lantern", paper["submissions"][0]["id"])["file"]
    (ws.root / file).write_bytes(content)
    with pytest.raises(ActionError, match="damaged"):
        changes(ws, cfg)


def test_a_zip_bomb_is_not_unpacked(ws, cfg, paper, project, monkeypatch):
    file = overleaf.freeze_source(ws, cfg, "lantern", paper["submissions"][0]["id"])["file"]
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("big.tex", b"0" * 100_000)
    (ws.root / file).write_bytes(data.getvalue())
    monkeypatch.setattr(overleaf, "MAX_UNPACKED", 50_000)
    with pytest.raises(ActionError, match="damaged"):
        changes(ws, cfg)


# ---------------------------------------------------------------- problems
@pytest.mark.parametrize(("refuse", "text"), [
    ((401, EXPIRED), "has expired"),
    ((401, "Enter your Git authentication token when prompted for a password."), "does not accept the token"),
    ((404, "This Overleaf project does not exist."), "paid Overleaf plan"),
    ((403, "Forbidden"), "paid Overleaf plan"),
    ((200, "<html>Sign in to this wifi</html>"), "Overleaf"),
    ((200, ""), "sign in first"),
    ((503, "down"), "did not answer properly"),
])
def test_what_overleaf_may_say(ws, cfg, paper, project, server, refuse, text, caplog):  # noqa: F811
    server.refuse = refuse
    if refuse[0] == 401:
        server.token = "another"
    with pytest.raises(ActionError, match=text) as caught:
        overleaf.check(ws, cfg, paper)
    assert TOKEN not in str(caught.value) + caplog.text


def test_a_number_in_the_address_is_not_taken_for_an_answer():
    """Project ids are long and may hold any three digits."""
    address = f"unable to access 'https://git.overleaf.com/{PROJECT[:9]}429{PROJECT[12:]}/': The requested URL returned error:"
    many, down = (gitcmd.GitError("busy", f"fatal: {address} {code}") for code in (429, 503))
    assert overleaf._wants_a_pause(many) and "too many requests" in overleaf._explain(many)
    assert not overleaf._wants_a_pause(down) and "did not answer properly" in overleaf._explain(down)


def test_no_git_access_in_a_normal_answer(ws, cfg, paper, project, server, monkeypatch):  # noqa: F811
    """The bridge reports a project without a paid owner inside git's protocol, with status 200."""
    monkeypatch.setattr(gitcmd.Git, "run", lambda self, *args, **kw: (_ for _ in ()).throw(
        gitcmd.GitError("unknown", "fatal: remote error: no git access\nThis Overleaf project currently has no git access")))
    (ws.local / "overleaf" / f"{PROJECT}.git").mkdir(parents=True)
    (ws.local / "overleaf" / f"{PROJECT}.git" / "HEAD").write_text("ref: refs/heads/main\n")
    with pytest.raises(ActionError, match="paid Overleaf plan"):
        overleaf.check(ws, cfg, paper)


def test_too_many_requests_pause_everything_for_an_hour(ws, cfg, paper, project, server, monkeypatch):  # noqa: F811
    server.refuse = (429, "Rate limit exceeded. Please wait and try again later.")
    with pytest.raises(ActionError, match="too many requests"):
        overleaf.check(ws, cfg, paper)
    asked = len(server.paths)
    assert asked <= 3, server.paths          # git 2.56.1 repeats it thousands of times when left alone
    with pytest.raises(ActionError, match="Try again after"):
        overleaf.check(ws, cfg, paper)
    assert len(server.paths) == asked
    server.refuse = None
    monkeypatch.setattr(overleaf, "_paused_until", time.time() - 1)
    assert overleaf.check(ws, cfg, paper)["author"] == "Kim"


def test_no_token_no_network_no_git_no_link(ws, cfg, paper, project, server, monkeypatch):  # noqa: F811
    vault.remove("overleaf")
    with pytest.raises(ActionError, match="no Overleaf token yet"):
        overleaf.check(ws, cfg, paper)
    vault.put("overleaf", TOKEN)
    monkeypatch.setattr(overleaf, "HOST", "http://127.0.0.1:9")
    with pytest.raises(ActionError, match="could not be reached"):
        overleaf.check(ws, cfg, paper)
    monkeypatch.setattr(gitcmd, "find", lambda name: None)
    with pytest.raises(ActionError, match="Git is not installed"):
        overleaf.check(ws, cfg, paper)
    for link, text in (("", "no Overleaf link"), ("https://www.overleaf.com/read/abcdefghijkl", "sharing link")):
        with pytest.raises(ActionError, match=text):
            overleaf.check(ws, cfg, {**paper, "paper": {**paper["paper"], "overleaf": link}})


def test_the_token_is_nowhere_in_the_data_folder(ws, cfg, paper, project):
    overleaf.freeze_source(ws, cfg, "lantern", paper["submissions"][0]["id"])
    assert not any(TOKEN.encode() in p.read_bytes() for p in ws.root.rglob("*") if p.is_file())
