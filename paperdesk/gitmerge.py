"""Merging two versions of the data folder, and saying how two versions of a paper differ. Used by gitsync.py.

    TreeMerge(git, base, ours, theirs, options).run()   the id of a new commit that joins two others
    merge_records(base, ours, theirs, theirs_newer)     the same for one paper's record
    differences(mine, theirs)                           rows for the page where the user picks one of two versions

A merge only writes git objects and one commit. The folder and git's index stay as they are, so a crash changes nothing and
a merge that cannot be finished was never started. gitsync.py describes the rules for the user's data.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import secrets
from collections import Counter
from collections.abc import Iterator
from pathlib import PurePosixPath
from typing import Any

import yaml

from . import store
from .config import STATUSES
from .errors import ActionError, RecordError
from .gitcmd import Git
from .workspace import YamlLoader

log = logging.getLogger(__name__)
MERGE_INDEX = "paperdesk-index-"    # beginning of the name of a temporary file in .git


# ---------------------------------------------------------------- merging one record
LIFE_CYCLE = ("status", "round", "submissions")
LABELS = {"name": "name", "title": "title", "overleaf": "Overleaf link", "github": "code repository", "main_tex": "main file"}
_GONE: Any = object()               # stands for a key that is not there


def merge_records(base: dict | None, ours: dict, theirs: dict, theirs_newer: bool) -> tuple[dict, bool]:
    """(merged record, True when both changed the life cycle and ours was kept).

    All three are in the shape of store.parse_record. `base` is what both started from, None when there is no such version.
    """
    base = base or {"status": "preparing", "round": 1, "submissions": []}
    lost: list[str] = []
    out: dict = {}
    for key in [*ours, *(k for k in theirs if k not in ours)]:
        if key not in LIFE_CYCLE:
            value = _merge_value(key, base.get(key, _GONE), ours.get(key, _GONE), theirs.get(key, _GONE), theirs_newer, lost)
            if value is _GONE:
                continue
            out[key] = value
        else:
            out[key] = None                             # keeps its place in the file
    mine, other, before = ([record.get(k) for k in LIFE_CYCLE] for record in (ours, theirs, base))
    clash = mine != other and mine != before and other != before
    out.update(zip(LIFE_CYCLE, other if mine == before else mine, strict=True))
    for text in lost:
        store.add_log(out, text)
    return out, clash


def _merge_value(key: str, base: Any, ours: Any, theirs: Any, theirs_newer: bool, lost: list[str]) -> Any:
    """One field, three versions. `lost` collects a sentence for every value that had to give way."""
    if ours == theirs or theirs == base:
        return ours
    if ours == base:
        return theirs
    if key == "log":
        return _merge_log(ours, theirs)
    if key == "deadlines":
        return _merge_deadlines(base if isinstance(base, list) else [], ours, theirs, theirs_newer)
    if key == "notes":
        return _merge_lines(base if isinstance(base, str) else "", str(ours), str(theirs))
    if isinstance(ours, dict) and isinstance(theirs, dict):
        return _merge_dicts(base, ours, theirs, theirs_newer, lost)
    if _plain_list(ours) and _plain_list(theirs):
        gone = {x for x in base if x not in ours or x not in theirs} if _plain_list(base) else set()
        return [x for x in dict.fromkeys([*ours, *theirs]) if x not in gone]
    for one, two in ((ours, theirs), (theirs, ours)):   # cleared here, changed there
        if two is _GONE or two in (None, "", [], {}):
            return one
    kept, other = (theirs, ours) if theirs_newer else (ours, theirs)
    if isinstance(kept, (dict, list)) or isinstance(other, (dict, list)):
        lost.append(f"{key} was changed on two computers. The newer version was kept")
    else:
        lost.append(f"The {LABELS.get(key, key)} was changed on two computers. Kept: “{kept}”. The other one was: “{other}”")
    return kept


def _merge_dicts(base: Any, ours: dict, theirs: dict, theirs_newer: bool, lost: list[str]) -> dict:
    base = base if isinstance(base, dict) else {}
    merged = {key: _merge_value(str(key), base.get(key, _GONE), ours.get(key, _GONE), theirs.get(key, _GONE), theirs_newer, lost)
              for key in [*ours, *(k for k in theirs if k not in ours)]}
    return {key: value for key, value in merged.items() if value is not _GONE}


def _plain_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(x, (str, int, float)) for x in value)


def _merge_log(ours: list[dict], theirs: list[dict]) -> list[dict]:
    """Every entry of both; what both have once is there once. Ours keep their order, the others go in by date."""
    def key(entry: dict) -> tuple[str, str]:
        return str(entry.get("date")), str(entry.get("text"))
    here = Counter(map(key, ours))
    out = list(ours)
    for entry in theirs:
        if here[key(entry)]:
            here[key(entry)] -= 1
            continue
        place = len(out)
        while place and str(out[place - 1].get("date")) > str(entry.get("date")):
            place -= 1
        out.insert(place, entry)
    return out


def _merge_deadlines(base: list[dict], ours: list[dict], theirs: list[dict], theirs_newer: bool) -> list[dict]:
    """By label, date and zone. One that was removed on a computer stays removed, unless the other one changed it."""
    def keyed(items: list[dict]) -> dict[tuple, dict]:
        out: dict[tuple, dict] = {}
        for item in items:
            key = (item.get("label"), item.get("date"), item.get("tz"))
            out[(*key, sum(k[:3] == key for k in out))] = item          # the same one may be there twice
        return out
    merged = _merge_dicts(keyed(base), keyed(ours), keyed(theirs), theirs_newer, [])
    return sorted(merged.values(), key=lambda item: str(item.get("date")))


def _merge_lines(base: str, ours: str, theirs: str) -> str:
    """Free text: ours, followed by the lines that only the other computer added or changed."""
    known = {line.strip() for line in f"{base}\n{ours}".splitlines()}
    new = [line for line in theirs.splitlines() if line.strip() not in known]
    return "\n".join([ours.rstrip("\n"), *new]) if new else ours


def _same_paper(ours: dict, theirs: dict) -> bool:
    """Whether two records that were made separately under one id are about the same paper."""
    if {s["id"] for s in ours["submissions"]} & {s["id"] for s in theirs["submissions"]}:
        return True
    titles = [" ".join(re.findall(r"\w+", record["title"].lower())) for record in (ours, theirs)]
    return titles[0] == titles[1] or not all(titles)


def _named_files(record: dict) -> Iterator[tuple[dict, str]]:
    """Where a record names a review text or a kept version: (box, key), so that box[key] is the path."""
    for sub in record["submissions"]:
        version = sub.get("version") or {}
        for box, key in [*((r, "file") for r in sub["reviews"]), (version, "pdf_copy"), (version, "source_copy"),
                         *((extra, "file") for extra in version.get("extra") or [])]:
            if isinstance(box.get(key), str):
                yield box, key


# ---------------------------------------------------------------- merging two versions of the folder
Entry = tuple[str, str]             # mode and id of a file in git


def _tree(git: Git, commit: str | None) -> dict[str, Entry]:
    if commit is None:
        return {}
    out = {}
    for line in git.run("ls-tree", "-r", "-z", commit).names:
        head, _, path = line.partition("\t")
        mode, _, blob = head.split(" ")
        out[path] = (mode, blob)
    return out


def slug_of(path: str) -> str | None:
    """The paper that a file belongs to: papers/<slug>.yaml, reviews/<slug>/..., versions/<slug>/..."""
    parts = path.split("/")
    if len(parts) == 2 and parts[0] == "papers" and parts[1].endswith(".yaml"):
        return parts[1].removesuffix(".yaml")
    return parts[1] if len(parts) > 2 and parts[0] in ("reviews", "versions") else None


class TreeMerge:
    """Works out the files of a merge. It writes git objects and one commit; the folder and the index stay as they are."""

    def __init__(self, git: Git, base: str | None, ours: str, theirs: str, options: list[str]):
        self.git = git
        self.options = options                              # who the commit is by
        self.commits = (ours, theirs)
        self.base, self.ours, self.theirs = _tree(git, base), _tree(git, ours), _tree(git, theirs)
        self.head = dict(self.ours)
        self.result: dict[str, Entry] = {}
        self.renamed: dict[str, str] = {}                   # papers of this computer that got a new id

    def run(self) -> str:
        """Merge and return the id of the new commit."""
        self._separate_papers()
        survivors = self._removed_but_changed()
        for path in {**self.base, **self.ours, **self.theirs}:
            before, ours, theirs = self.base.get(path), self.ours.get(path), self.theirs.get(path)
            survivor = survivors.get(slug_of(path) or "")
            if survivor is not None:
                entry = survivor.get(path) or ours or theirs
                if entry and path.startswith("papers/"):
                    entry = self._note_removed(path, entry)
            elif ours == theirs or theirs == before:
                entry = ours
            elif ours == before:
                entry = theirs
            elif ours is None or theirs is None:
                entry = ours or theirs
            else:
                entry = self._both(path, before, ours, theirs)
            if entry:
                self.result[path] = entry
        self._keep_named_files()
        return self._commit()

    # ---- reading and writing objects
    def _read(self, entry: Entry) -> bytes:
        return self.git.run("cat-file", "blob", entry[1]).out

    def _write(self, data: bytes, mode: str = "100644") -> Entry:
        return mode, self.git.text("hash-object", "-w", "--stdin", data=data)

    def _record(self, entry: Entry | None, slug: str) -> dict | None:
        """The record, or None when there is none or it cannot be read."""
        if entry is None:
            return None
        try:
            return store.parse_record(self._read(entry).decode("utf-8"), slug)
        except (RecordError, UnicodeDecodeError):
            return None

    def _changed_at(self, path: str) -> list[int]:
        """When the file was last changed on this computer and on the other one, in seconds."""
        return [int(self.git.text("log", "-1", "--format=%ct", commit, "--", f":(top,literal){path}") or 0)
                for commit in self.commits]

    def _theirs_newer(self, path: str) -> bool:
        ours, theirs = self._changed_at(path)
        return theirs > ours

    def _commit(self) -> str:
        """Commit `result`. It uses an index of its own; one that a crash leaves behind is removed later."""
        index = self.git.dir / f"{MERGE_INDEX}{secrets.token_hex(4)}"
        removed = [path for path in self.head if path not in self.result]
        changed = [path for path, entry in self.result.items() if entry != self.head.get(path)]
        none = "0" * len(self.commits[0])
        lines = [f"0 {none}\t{path}" for path in removed]
        lines += [f"{self.result[path][0]} {self.result[path][1]}\t{path}" for path in changed]
        try:
            self.git.run("read-tree", self.commits[0], index=index)
            if lines:
                self.git.run("update-index", "-z", "--index-info", index=index,
                             data=("\0".join(lines) + "\0").encode("utf-8", "surrogateescape"))
            tree = self.git.text("write-tree", index=index)
            return self.git.text("commit-tree", tree, "-p", self.commits[0], "-p", self.commits[1],
                                 "-m", "Merge changes from another computer", options=self.options)
        finally:
            index.unlink(missing_ok=True)

    # ---- papers as a whole
    def _separate_papers(self) -> None:
        """Two papers that got the same id on two computers: the one of this computer moves to a new id, with its files."""
        for path in [p for p in self.ours if slug_of(p) and p.startswith("papers/")]:
            if path in self.base or self.theirs.get(path, self.ours[path]) == self.ours[path]:
                continue
            slug = slug_of(path) or ""
            ours, theirs = self._record(self.ours[path], slug), self._record(self.theirs[path], slug)
            if ours is None or theirs is None or _same_paper(ours, theirs):
                continue
            number = 2
            while f"papers/{slug[:44]}-{number}.yaml" in {**self.ours, **self.theirs}:
                number += 1
            self._move(slug, f"{slug[:44]}-{number}", ours)

    def _move(self, slug: str, new: str, record: dict) -> None:
        self.renamed[slug] = new
        for old in [p for p in self.ours if slug_of(p) == slug]:
            entry = self.ours.pop(old)
            if not old.startswith("papers/"):
                top, _, rest = old.split("/", 2)
                self.ours[f"{top}/{new}/{rest}"] = entry
        for box, key in _named_files(record):
            box[key] = re.sub(rf"^(reviews|versions)/{re.escape(slug)}/", rf"\1/{new}/", box[key])
        record["slug"] = new
        store.add_log(record, f"Its id is now {new}, because another computer already had a paper with the id {slug}")
        self.ours[f"papers/{new}.yaml"] = self._write(store.dump_record(record).encode("utf-8"))

    def _removed_but_changed(self) -> dict[str, dict[str, Entry]]:
        """Papers that one computer removed while the other one changed them: {slug: the files that still have it}. All files
        of such a paper stay, not only the record."""
        out = {}
        for path, before in self.base.items():
            slug = slug_of(path)
            if not slug or not path.startswith("papers/"):
                continue
            for keeps, other in ((self.ours, self.theirs), (self.theirs, self.ours)):
                if path not in other and keeps.get(path, before) != before:
                    out[slug] = keeps
        return out

    def _note_removed(self, path: str, entry: Entry) -> Entry:
        record = self._record(entry, slug_of(path) or "")
        if record is None:
            return entry
        store.add_log(record, "Removed on one computer, but kept because it was changed on another one")
        return self._write(store.dump_record(record).encode("utf-8"), entry[0])

    def _keep_named_files(self) -> None:
        """One computer removed a paper and imported it again while the other one worked on it: the record that stays, or the one
        that waits for the user's choice, must not lose its review texts and versions."""
        known = {**self.base, **self.theirs, **self.ours}
        changed = {slug_of(path) for path in known if self.ours.get(path) != self.theirs.get(path)}
        for path in list(self.result):
            slug = PurePosixPath(path).stem
            if path.endswith(".yaml") and (path.startswith("papers/") and slug in changed
                                           or path.startswith("conflicts/") and path not in self.ours):
                record = self._record(self.result[path], slug) or {"submissions": []}
                for file in {box[key] for box, key in _named_files(record)} & known.keys():
                    self.result.setdefault(file, known[file])

    # ---- one file that both changed
    def _both(self, path: str, before: Entry | None, ours: Entry, theirs: Entry) -> Entry:
        top = path.split("/")[0]
        if ours[1] == theirs[1] or path == "paperdesk.yaml" or top == "conflicts":
            return ours
        if slug_of(path) and top == "papers":
            return self._both_records(path, before, ours, theirs)
        if path == "settings.yaml":
            return self._both_settings(path, before, ours, theirs)
        if PurePosixPath(path).name == "import.json":       # written by the app; the last import counts
            return theirs if self._theirs_newer(path) else ours
        mine, other = self._read(ours), self._read(theirs)
        if not mine or not other:                           # a crash can leave an empty file behind
            return ours if mine else theirs
        if path in (".gitignore", ".gitattributes"):
            merged = _merge_lines("", mine.decode("utf-8", "replace"), other.decode("utf-8", "replace"))
            return self._write(merged.rstrip("\n").encode("utf-8") + b"\n")
        if not path.endswith((".pdf", ".zip")):             # a discussion that only got longer is no conflict
            lines, others = ({line.strip() for line in text.splitlines()} for text in (mine, other))
            if others <= lines:
                return ours
            if lines <= others:
                return theirs
        self._set_aside("file", path, other)
        return ours

    def _both_records(self, path: str, before: Entry | None, ours: Entry, theirs: Entry) -> Entry:
        slug = slug_of(path) or ""
        mine, other = self._record(ours, slug), self._record(theirs, slug)
        if mine is None or other is None:                   # one that can be read is better than one that cannot
            use, aside = (theirs, ours) if mine is None and other is not None else (ours, theirs)
            self._set_aside("record", path, self._read(aside), side=0 if aside is ours else 1)
            return use
        merged, clash = merge_records(self._record(before, slug), mine, other, self._theirs_newer(path))
        try:
            text = store.dump_record(merged)                # refuses a record that the app could not open
            aside = store.dump_record({**merged, **{k: other[k] for k in LIFE_CYCLE}}) if clash else None
        except ActionError as exc:
            log.warning("%s could not be merged: %s", path, exc)
            text, aside = store.dump_record(mine), store.dump_record(other)
        if aside is not None:
            self._set_aside("record", path, aside.encode("utf-8"))
        return self._write(text.encode("utf-8"), ours[0])

    def _both_settings(self, path: str, before: Entry | None, ours: Entry, theirs: Entry) -> Entry:
        mine, other = (read_settings(self._read(entry)) for entry in (ours, theirs))
        if mine is None or other is None:
            use, aside = (theirs, ours) if mine is None and other is not None else (ours, theirs)
            self._set_aside("file", path, self._read(aside), side=0 if aside is ours else 1)
            return use
        base = read_settings(self._read(before)) if before else None
        merged = _merge_dicts(base, mine, other, self._theirs_newer(path), [])
        return self._write(yaml.safe_dump(merged, sort_keys=False, allow_unicode=True).encode("utf-8"), ours[0])

    def _set_aside(self, kind: str, path: str, data: bytes, side: int = 1) -> None:
        """Put a version of a file into conflicts/: of the other computer, or with `side` 0 of this one. The id follows from
        the content, so the same conflict that is found twice is one conflict."""
        name = PurePosixPath(path).name
        digest = hashlib.sha256(path.encode("utf-8", "surrogateescape") + b"\0" + data).hexdigest()[:10]
        folder = f"conflicts/{store.slugify(PurePosixPath(path).stem)}-{digest}"
        if f"{folder}/info.json" in self.ours:
            return
        info = {"kind": kind, "path": path, "found": now_iso(), "changed": _iso(self._changed_at(path)[side])}
        self.result[f"{folder}/info.json"] = self._write(to_json(info).encode("utf-8"))
        self.result[f"{folder}/{name}"] = self._write(data)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _iso(seconds: int) -> str:
    return dt.datetime.fromtimestamp(seconds).astimezone().isoformat(timespec="seconds")


def to_json(data: dict) -> str:
    return json.dumps(data, indent=1, ensure_ascii=False) + "\n"


# ---------------------------------------------------------------- conflicts, as the user sees them
def _submission_facts(sub: dict) -> dict[str, str]:
    """What a submission says, one line per step, to compare two versions of it."""
    primary = store.form_of(sub)["primary"]
    reviews = [f"{r['reviewer']} ({r['scores'][primary]:g})" if primary in r["scores"] else r["reviewer"] for r in sub["reviews"]]
    rebuttal, meta, commitment, decision = (sub.get(k) or {} for k in ("rebuttal", "meta", "commitment", "decision"))
    result = store.result_info(decision["result"])["label"] if decision.get("result") else ""
    version = sub.get("version") or {}
    return {
        "Submitted": _words(sub.get("number") and f"#{sub['number']}", _day(sub.get("submitted"))),
        "Reviews": ", ".join(reviews),
        "Author response": _words("sent", _day(rebuttal["sent"])) if rebuttal.get("sent")
        else _words("due", _day(rebuttal["due"])) if rebuttal.get("due") else "",
        "Meta-review": _words(meta.get("score"), _day(meta.get("date")), meta.get("note")),
        "Commitment": _words(commitment.get("venue"), _day(commitment.get("date"))),
        "Decision": _words(result, decision.get("track"), _day(decision.get("date")), decision.get("note")),
        "Kept files": ", ".join(PurePosixPath(str(version[k])).name for k in ("pdf_copy", "source_copy") if version.get(k)),
    }


def _words(*parts: Any) -> str:
    return ", ".join(str(part) for part in parts if part not in (None, ""))


def _day(value: Any) -> str:
    try:
        return store.nice(value)
    except (TypeError, ValueError):
        return str(value)


def differences(mine: dict | None, theirs: dict | None) -> list[dict[str, str]]:
    """[{"label", "mine", "theirs"}]: what the life cycles of two versions of a record do not have in common."""
    if mine is None or theirs is None:
        return [{"label": "The paper", "mine": "is here" if mine else "cannot be read or was removed",
                 "theirs": "is here" if theirs else "cannot be read"}]
    rows = [("Status", *(STATUSES[r["status"]]["label"] for r in (mine, theirs))),
            ("Round", *(str(r["round"]) for r in (mine, theirs)))]
    subs = [{s["id"]: s for s in record["submissions"]} for record in (mine, theirs)]
    for sub_id in dict.fromkeys([*subs[0], *subs[1]]):
        here, there = (side.get(sub_id) for side in subs)
        label = store.venue_label(here or there or {}) or "Submission"
        if here is None or there is None:
            rows.append((label, "recorded" if here else "not recorded", "recorded" if there else "not recorded"))
            continue
        facts = _submission_facts(there)
        rows.extend((f"{label}: {name.lower()}", value, facts[name]) for name, value in _submission_facts(here).items())
    return [{"label": label, "mine": one or "none", "theirs": two or "none"} for label, one, two in rows if one != two]


# ---------------------------------------------------------------- small helpers
def read_record(data: bytes, slug: str) -> dict | None:
    try:
        return store.parse_record(data.decode("utf-8"), slug)
    except (RecordError, UnicodeDecodeError):
        return None


def read_settings(data: bytes) -> dict | None:
    """The content of a YAML file with named settings, None when it is something else."""
    try:
        found = yaml.load(data, Loader=YamlLoader)
    except (yaml.YAMLError, ValueError):
        return None
    return {} if found is None else found if isinstance(found, dict) else None
