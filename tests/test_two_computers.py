"""Records that still hold paths of one computer, and what two computers that share a data folder must not do to each other."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from paperdesk import store
from paperdesk.workspace import Workspace, read_yaml


@pytest.fixture
def old_file(old_folder) -> str:
    return (old_folder.papers_dir / "tidepool.yaml").read_text(encoding="utf-8")


@pytest.fixture
def away(tmp_path):
    """away(True) hides the folders the old records point at, as on another computer; away(False) brings them back."""
    def switch(gone: bool) -> None:
        here, hidden = tmp_path / "oldhome", tmp_path / "hidden"
        (here if gone else hidden).rename(hidden if gone else here)
    return switch


def paths_of(paper: dict) -> list:
    sub = paper["submissions"][0]
    return [paper["project"]["dirs"], paper["paper"]["pdf"], paper["paper"]["latex_dir"], sub["rebuttal"]["dir"],
            sub["version"]["pdf"], [r.get("file") for s in paper["submissions"] for r in s["reviews"]]]


# ---------------------------------------------------------------- opening an old folder
def test_opening_an_old_folder_takes_the_paths_out_of_every_record(old_folder, tmp_path, old_file):
    before = {p["slug"]: p for p in store.load_all(old_folder)}
    ws = Workspace.create(old_folder.root)
    for path in ws.papers_dir.glob("*.yaml"):
        assert str(tmp_path) not in path.read_text(encoding="utf-8"), path.name
    assert {p["slug"]: p for p in store.load_all(ws)} == before         # the user sees no difference
    assert (ws.local / "before-split" / "tidepool.yaml").read_text(encoding="utf-8") == old_file
    assert not (ws.local / "before-split" / "mosaic.yaml").exists()     # had no paths, so it was not touched


def test_opening_it_again_changes_nothing(old_folder):
    ws = Workspace.create(old_folder.root)
    files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in ws.root.rglob("*") if p.is_file()}
    assert store.split_all(Workspace.create(old_folder.root)) == {"moved": [], "left": []}
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in ws.root.rglob("*") if p.is_file()} == files


def test_a_broken_record_does_not_stop_the_others(old_folder, tmp_path):
    (old_folder.papers_dir / "bad.yaml").write_text("name: [\n")
    ws = Workspace.create(old_folder.root)
    assert str(tmp_path) not in (ws.papers_dir / "tidepool.yaml").read_text(encoding="utf-8")
    assert (ws.papers_dir / "bad.yaml").read_text() == "name: [\n"


def test_a_busy_folder_can_still_be_opened(old_folder, monkeypatch):
    monkeypatch.setattr("paperdesk.workspace.LOCK_TIMEOUT", 0.05)
    with old_folder.lock():
        ws = Workspace.create(old_folder.root)
    assert store.load(ws, "tidepool")["project"]["dirs"]


# ---------------------------------------------------------------- the other computer is first
def test_a_save_on_the_second_computer_keeps_the_paths_of_the_first(old_folder, old_file, tmp_path, away):
    """The first computer still has the record of an older version. The second one gets the file, e.g. from a shared drive,
    and saves it first."""
    first = store.load(old_folder, "tidepool")
    away(True)
    second = Workspace.create(tmp_path / "second")
    (second.papers_dir / "tidepool.yaml").write_text(old_file, encoding="utf-8")
    Workspace.create(second.root)                                   # opening it there takes nothing over
    assert store.split_all(second) == {"moved": [], "left": ["tidepool"]}
    with store.edit(second, "tidepool") as paper:
        store.update_details(paper, {"notes": "typo", "dirs": ["/second/tidepool"]})
        store.add_review(paper, "aB3d", {"overall": 4})
    there = store.load(second, "tidepool")
    assert there["project"]["dirs"] == ["/second/tidepool"] and "/second" not in dumped(second, "tidepool")

    away(False)
    shutil.copy(second.papers_dir / "tidepool.yaml", old_folder.papers_dir)
    ws = Workspace.create(old_folder.root)
    back = store.load(ws, "tidepool")
    assert back["notes"] == "typo" and paths_of(back) == paths_of(first)
    assert str(tmp_path) not in dumped(ws, "tidepool")              # and now they are where they belong
    assert store.adopt_all(ws) == 4 and store.adopt_all(ws) == 0    # the review texts can still be copied in
    assert "FIRST ROUND" in store.open_data_file(ws, store.load(ws, "tidepool")["submissions"][0]["reviews"][0]["file"],
                                                 {".md"}).read_text()


def dumped(ws: Workspace, slug: str) -> str:
    return (ws.papers_dir / f"{slug}.yaml").read_text(encoding="utf-8")


def test_clearing_a_path_of_the_other_computer(old_folder, away):
    """The user sees it and removes it: gone. Removing one's own path does not remove the other computer's."""
    away(True)
    for value in ("", "/here/main.pdf"):
        with store.edit(old_folder, "tidepool") as paper:
            store.update_details(paper, {"pdf": value})
        assert store.load(old_folder, "tidepool")["paper"]["pdf"] == value
    raw = read_yaml(old_folder.papers_dir / "tidepool.yaml")
    assert "pdf" not in raw["paper"] and raw["project"]["dirs"]
    theirs = raw["project"]["dirs"]
    for value in (["/here"], []):
        with store.edit(old_folder, "tidepool") as paper:
            store.update_details(paper, {"dirs": value})
    assert read_yaml(old_folder.papers_dir / "tidepool.yaml")["project"]["dirs"] == theirs


def test_a_record_with_one_folder_that_exists_belongs_here(old_folder, tmp_path):
    """The old records name folders that were moved since; they are taken over with the rest."""
    first = store.load(old_folder, "tidepool")
    assert not Path(first["project"]["dirs"][1]).exists() and Path(first["project"]["dirs"][0]).exists()
    ws = Workspace.create(old_folder.root)
    assert first["project"]["dirs"][1] in ws.paths_file.read_text(encoding="utf-8")


def test_nothing_of_any_computer_is_left_before_the_first_commit(old_folder, tmp_path, away):
    away(True)
    before = store.load(old_folder, "tidepool")
    assert store.split_all(old_folder)["left"] == ["lantern", "tidepool"]
    seen = []
    old_folder.listeners.append(seen.append)
    assert store.split_all(old_folder, everything=True) == {"moved": ["lantern", "tidepool"], "left": []}
    assert str(tmp_path) not in dumped(old_folder, "tidepool") + dumped(old_folder, "lantern") and len(seen) == 1
    assert store.load(old_folder, "tidepool") == before


# ---------------------------------------------------------------- what is synced
def test_no_paper_is_hidden_by_the_ignore_file(ws, pdf_file):
    """`cache` is a folder of the data folder and could be the id of a paper."""
    for name in ("Cache", "Local", "Conflicts"):
        slug = store.create(ws, None, name)["slug"]
        with store.edit(ws, slug) as paper:
            store.update_details(paper, {"pdf": str(pdf_file)})
            sub = store.submit(ws, paper, "OSDI")
            store.add_review(paper, "R1", {"score": 5}, file=store.write_review(ws, paper, sub, "R1", "text"))
    (ws.cache_dir / "catalog.json").write_text("{}")
    (ws.root / "cache").mkdir()
    (ws.root / "cache" / "old.json").write_text("{}")                   # where an older version kept the venue data
    subprocess.run(["git", "init", "-q", str(ws.root)], check=True)
    listed = subprocess.run(["git", "-C", str(ws.root), "ls-files", "-o", "--exclude-standard"], capture_output=True, text=True,
                            check=True).stdout.split()
    for slug in ("cache", "local", "conflicts"):
        assert sum(name.startswith((f"reviews/{slug}/", f"versions/{slug}/")) for name in listed) == 2, slug
    assert not [name for name in listed if name.startswith((".local/", "cache/"))]


def test_two_reviews_by_the_same_name_keep_their_own_files(ws):
    (ws.papers_dir / "lantern.yaml").write_text(
        "status: reviews\nsubmissions:\n- id: s1\n  venue: X\n  reviews:\n  - {reviewer: R1, file: /a/one.md}\n"
        "  - {reviewer: R1, file: /a/two.md}\n  - {file: /a/three.md}\n")
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"notes": "x"})
    store.split_all(ws, everything=True)
    reviews = store.load(ws, "lantern")["submissions"][0]["reviews"]
    assert [r["file"] for r in reviews] == ["/a/one.md", "/a/two.md", "/a/three.md"]


def test_a_wrong_value_in_the_paths_file_is_passed_over_and_reported(ws, paper_at, client):
    sub_id = paper_at("reviews")["submissions"][0]["id"]
    for text in ("lantern: 5\n", "lantern: {pdf: [1], dirs: [{a: 1}], latex_dir: {a: 1}}\n", "lantern: {submissions: [1]}\n",
                 f"lantern: {{submissions: {{{sub_id}: {{rebuttal_dir: [1], review_files: {{aB3d: 5, R2: [x]}}}}}}}}\n",
                 "lantern: &a {dirs: *a}\n"):
        ws.paths_file.write_text(text)
        assert [p["file"] for p in store.broken(ws)] == [".local/paths.yaml"], text
        for url in ("/", "/papers/lantern", f"/papers/lantern/reviews/{sub_id}?by=aB3d"):
            assert client.get(url).status_code in (200, 404), (text, url)
        with store.edit(ws, "lantern") as paper:
            store.add_log(paper, "still works")
