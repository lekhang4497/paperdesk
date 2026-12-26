"""The data folder: creation, settings, lock, listeners, atomic writes, cached reads."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading

import pytest
import yaml

from paperdesk import config, store, venues, workspace
from paperdesk.errors import ActionError
from paperdesk.workspace import Workspace, read_yaml, write_text_atomic


def test_create_makes_the_folders_and_keeps_existing_files(tmp_path):
    root = tmp_path / "desk"
    (root / "papers").mkdir(parents=True)
    (root / "papers" / "mosaic.yaml").write_text("name: Mosaic\n")
    (root / ".gitignore").write_text("*.bak")
    ws = Workspace.create(root)
    assert ws.is_valid() and ws.problem() is None
    assert read_yaml(root / "paperdesk.yaml") == {"schema": 1}
    lines = (root / ".gitignore").read_text().splitlines()
    assert lines[0] == "*.bak" and "/.local/" in lines
    assert (root / "papers" / "mosaic.yaml").read_text() == "name: Mosaic\n"
    before = (root / ".gitignore").read_text()
    Workspace.create(root)
    assert (root / ".gitignore").read_text() == before


def test_opening_a_workspace_touches_nothing(tmp_path):
    ws = Workspace(tmp_path / "nothing")
    assert not ws.is_valid() and not ws.root.exists()
    assert store.load_all(ws) == [] and store.broken(ws) == []
    assert not ws.root.exists()


def test_problem_explains_a_missing_foreign_or_newer_folder(tmp_path):
    assert "does not exist" in Workspace(tmp_path / "gone").problem()
    assert "not a Paperdesk folder" in Workspace(tmp_path).problem()
    (tmp_path / "file").write_text("x")
    assert "is a file" in Workspace(tmp_path / "file").problem()
    ws = Workspace.create(tmp_path / "new")
    write_text_atomic(ws.root / "paperdesk.yaml", "schema: 99\n")
    assert "newer version" in ws.problem()


# ---------------------------------------------------------------- settings
def test_new_folder_watches_nothing_until_a_field_is_chosen(tmp_path):
    settings = Workspace.create(tmp_path / "d").settings()
    assert settings["fields"] == [] and settings["watch"] == {} and settings["show_estimates"] is True


def test_settings_store_only_what_differs_from_the_presets(ws):
    stored = read_yaml(ws.settings_file)
    assert stored == {"timezone": "UTC", "fields": ["nlp", "ml"], "watch": {}, "show_estimates": True} or \
        stored == {"fields": ["nlp", "ml"], "watch": {}, "show_estimates": True}         # UTC is this machine's zone
    settings = ws.settings()
    assert settings["watch"]["ACL"] == {"areas": ["nlp"], "form": "arr", "arr": True}
    del settings["watch"]["ACL"]
    settings["watch"]["Tiny Workshop"] = {"areas": ["hci"], "form": "generic"}
    ws.save_settings(settings)
    assert read_yaml(ws.settings_file)["watch"] == {"Tiny Workshop": {"areas": ["hci"], "form": "generic"}, "ACL": False}
    assert "ACL" not in ws.settings()["watch"] and "Tiny Workshop" in ws.settings()["watch"]


def test_changing_the_field_keeps_the_users_own_venues(ws):
    settings = ws.settings()
    settings["watch"]["Tiny Workshop"] = {"areas": [], "form": "generic"}
    ws.save_settings(settings)
    settings = ws.settings()
    settings["fields"] = ["cv"]                 # watch still holds the NLP list, as in a settings form
    ws.save_settings(settings)
    watch = ws.settings()["watch"]
    assert "CVPR" in watch and "Tiny Workshop" in watch and "ACL" not in watch


def test_settings_of_an_older_version_are_the_whole_watch_list(ws):
    ws.settings_file.write_text("timezone: Asia/Tokyo\nwatch:\n  ICLR: {areas: [ml], form: iclr}\n")
    settings = ws.settings()
    assert settings["timezone"] == "Asia/Tokyo" and list(settings["watch"]) == ["ICLR"]
    ws.save_settings(settings)
    assert list(ws.settings()["watch"]) == ["ICLR"]


@pytest.mark.parametrize("text", ["timezone: Tokyo\n", "timezone: [\n", "watch: [ACL]\n", "watch:\n  CVPR:\n", "- a\n",
                                  "watch:\n  CVPR: {areas: cv, form: cvpr}\n", "fields: nlp\n", "timezone: 9\n", "watch: 3\n"])
def test_broken_settings_still_give_usable_ones(ws, text):
    ws.settings_file.write_text(text)
    settings = ws.settings()
    assert settings["timezone"] and isinstance(settings["watch"], dict)
    for info in settings["watch"].values():
        assert isinstance(info["areas"], list) and info["form"] in config.FORMS


BROKEN_BY_A_MERGE = ("timezone: Europe/Paris\nfields: [cv]\n<<<<<<< HEAD\nshow_estimates: false\n=======\n"
                     "show_estimates: true\n>>>>>>> x\nwatch: {ECAI: {areas: [ai]}}\nmy_note: keep me\n")


@pytest.mark.parametrize("text", [BROKEN_BY_A_MERGE, "- a\n", "watch: [\n"])
def test_a_broken_settings_file_is_never_overwritten(ws, text):
    ws.settings_file.write_text(text)
    with pytest.raises(ActionError, match="settings.yaml cannot be read"):
        ws.save_settings({**ws.settings(), "fields": ["ml"]})
    assert ws.settings_file.read_text() == text


def test_saving_one_setting_leaves_the_others_as_they_are_in_the_file(ws):
    """Also the ones that make no sense: the banner tells the user about them, so they must not vanish on the way."""
    ws.settings_file.write_text("timezone: Tokyo\nfields: nlp\nshow_estimates: perhaps\nmy_note: keep me\n")
    ws.save_settings({"watch": {"Tiny Workshop": {"areas": ["hci"], "form": "generic"}}})
    assert read_yaml(ws.settings_file) == {
        "timezone": "Tokyo", "fields": "nlp", "show_estimates": "perhaps", "my_note": "keep me",
        "watch": {"Tiny Workshop": {"areas": ["hci"], "form": "generic"}}}
    ws.save_settings({"fields": ["ml"], "timezone": "Asia/Tokyo", "show_estimates": False})
    settings = ws.settings()
    assert settings["timezone"] == "Asia/Tokyo" and settings["show_estimates"] is False and settings["my_note"] == "keep me"
    assert {"ICML", "Tiny Workshop"} <= set(settings["watch"])


def test_a_choice_of_the_user_outlives_the_presets_that_say_the_same(ws):
    def choose(*fields):
        ws.save_settings({**ws.settings(), "fields": list(fields)})
    choose("nlp")
    settings = ws.settings()
    settings["watch"]["CVPR"] = config.watch_for(["cv"])["CVPR"]        # added by hand, with the values of the preset
    ws.save_settings(settings)
    choose("nlp", "cv")
    choose("nlp")
    assert "CVPR" in ws.settings()["watch"] and "ICCV" not in ws.settings()["watch"]
    choose("cv")
    settings = ws.settings()
    del settings["watch"]["ICCV"]                                       # removed by hand
    ws.save_settings(settings)
    choose("nlp")
    choose("cv")
    assert "ICCV" not in ws.settings()["watch"] and "ECCV" in ws.settings()["watch"]


def test_a_field_of_a_newer_version_is_not_lost(ws):
    ws.settings_file.write_text("fields: [nlp, from-a-newer-version]\n")
    ws.save_settings({**ws.settings(), "fields": ["cv"]})
    assert read_yaml(ws.settings_file)["fields"] == ["cv", "from-a-newer-version"] and ws.settings()["fields"] == ["cv"]


def test_settings_that_cannot_be_written_are_explained(ws, monkeypatch):
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    before = ws.settings_file.read_bytes()
    with pytest.raises(ActionError, match="No space left"):
        ws.save_settings({"fields": ["cv"]})
    assert ws.settings_file.read_bytes() == before


def test_unknown_zone_is_refused_when_saving(ws):
    with pytest.raises(ActionError, match="not a time zone"):
        ws.save_settings({**ws.settings(), "timezone": "Tokyo"})


def test_unknown_settings_are_kept(ws):
    ws.save_settings({**ws.settings(), "from_a_newer_version": 7})
    assert ws.settings()["from_a_newer_version"] == 7


def test_missing_zone_database_does_not_break_anything():
    code = ("from paperdesk import timezones as t; import datetime as dt;"
            "print(t.is_zone('Asia/Tokyo'), t.zone('Asia/Tokyo') is t.UTC, t.system_zone(), t.zone(None) is t.UTC)")
    env = {**os.environ, "PYTHONTZPATH": "/nonexistent", "TZ": ""}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout.split()
    if out[0] == "False":                       # the tzdata package may be installed, then the zone is known after all
        assert out == ["False", "True", "UTC", "True"]


# ---------------------------------------------------------------- lock and listeners
def test_lock_can_be_taken_again_by_the_same_thread(ws):
    with ws.lock(), ws.lock():
        pass
    with ws.lock():
        pass


def test_lock_gives_up_with_a_clear_message(ws, monkeypatch):
    monkeypatch.setattr(workspace, "LOCK_TIMEOUT", 0.05)
    other = Workspace(ws.root)                  # another process is another object with its own file lock
    with other.lock(), pytest.raises(ActionError, match="Another Paperdesk"), ws.lock():
        pass
    with ws.lock():                             # and it works again afterwards
        pass


def test_a_data_folder_that_went_away_is_not_made_again(ws):
    """An unplugged disk. A new folder in its place would be empty and without the .gitignore that protects .local/."""
    shutil.rmtree(ws.root)
    paper = {"slug": "lantern", "name": "Lantern"}
    for write in (lambda: store.create(ws, None, "Lantern"), lambda: store.save(ws, paper), lambda: store.delete(ws, "lantern"),
                  lambda: ws.save_settings({"fields": ["cv"]}), lambda: ws.lock().__enter__(),
                  lambda: store.write_data_file(ws, ws.reviews_dir / "x.md", "x")):
        with pytest.raises(ActionError, match="does not exist. If it is on an external"):
            write()
    assert "does not exist" in venues.refresh(ws)["errors"][0]
    assert not ws.root.exists()


def test_listeners_run_after_the_lock_is_released(ws):
    seen = []

    def can_lock():
        with ws.lock():
            seen.append("free")

    def listener(message):
        seen.append(message)
        other = threading.Thread(target=can_lock)           # would wait forever if the lock were still held
        other.start()
        other.join(timeout=5)
    ws.listeners.append(listener)
    with ws.lock():
        ws.changed("one")
        with ws.lock():
            ws.changed("two")
        assert seen == []
    assert seen == ["one", "free", "two", "free"]


def test_a_failing_listener_does_not_undo_the_change(ws):
    seen = []
    ws.listeners += [lambda m: 1 / 0, seen.append]
    store.create(ws, "lantern", "Lantern")
    assert seen == ["Lantern: Paper added"] and store.exists(ws, "lantern")


def test_changes_are_announced(ws, paper_at):
    seen = []
    ws.listeners.append(seen.append)
    paper_at("submitted")
    with store.edit(ws, "lantern") as paper:
        store.add_deadline(paper, "Poster", "2027-01-20")
    with store.edit(ws, "lantern", "Poster date added") as paper:
        store.add_deadline(paper, "Poster 2", "2027-01-21")
    with store.edit(ws, "lantern"):
        pass
    store.delete(ws, "lantern")
    assert seen == ["Lantern: Paper added", "Lantern: Submitted to ARR October 2026 (#123)", "Lantern: Details changed",
                    "Lantern: Poster date added", "Lantern: Removed from Paperdesk"]


# ---------------------------------------------------------------- files
def test_atomic_write_keeps_the_old_file_when_it_fails(tmp_path, monkeypatch):
    path = tmp_path / "a.txt"
    write_text_atomic(path, "old\n")
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        write_text_atomic(path, "new\n")
    assert path.read_text() == "old\n" and [p.name for p in tmp_path.iterdir() if p.is_file()] == ["a.txt"]


def test_atomic_write_retries_when_a_scanner_holds_the_file(tmp_path, monkeypatch):
    real, calls = os.replace, []

    def flaky(a, b):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        real(a, b)
    monkeypatch.setattr(os, "replace", flaky)
    write_text_atomic(tmp_path / "a.txt", "x\ny\n")
    assert (tmp_path / "a.txt").read_bytes() == b"x\ny\n" and len(calls) == 3


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such permissions")
def test_secret_files_are_private_from_the_start(tmp_path):
    write_text_atomic(tmp_path / "s", "x", mode=0o600)
    assert (tmp_path / "s").stat().st_mode & 0o777 == 0o600


def test_cached_reads_again_only_after_a_change(ws):
    calls = []

    def parse(path):
        calls.append(1)
        return path.read_text()
    path = ws.root / "x.txt"
    write_text_atomic(path, "one")
    assert [ws.cached(path, parse), ws.cached(path, parse)] == ["one", "one"] and len(calls) == 1
    write_text_atomic(path, "two!")
    assert ws.cached(path, parse) == "two!"


def test_yaml_stays_valid_for_git(ws):
    assert "/.local/\n" in (ws.root / ".gitignore").read_text()
    assert "papers/*.yaml text eol=lf -merge" in (ws.root / ".gitattributes").read_text()
    assert yaml.safe_load((ws.root / "paperdesk.yaml").read_text())["schema"] == 1
