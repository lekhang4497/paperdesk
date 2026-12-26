"""Paper records and the actions that move a paper through its life cycle.

A record is one YAML file, papers/<slug>.yaml. In memory it is a plain dict:

    slug, name, title, notes: str        areas: [str]        status: key of config.STATUSES        round: int
    project: {dirs: [path], github: url}
    paper: {overleaf: url, latex_dir: path, main_tex: str, pdf: path}
    submissions: [{id, round, venue, edition, target, form, number, url, submitted, reviews_received,
                   form_fields, form_primary                         only for a venue whose form is not in config.FORMS
                   reviews: [{reviewer, scores: {key: number}, file, id}], meta: {date, note, score},
                   rebuttal: {due, tz, dir, sent}, commitment: {venue, date}, decision: {result, date, track, note},
                   version: {overleaf, latex_dir, main_tex, pdf, github, kept, commit, pdf_copy, note,
                             extra: [{label, short, file}]}}]
    deadlines: [{label, date, done, tz}]        tz: "local" (the user's zone) or "aoe"; without tz it is AoE
    log: [{date, text}]

Dates are ISO strings. Keys this version does not know are kept. Every key above exists after `load`, except inside
version, meta, rebuttal, commitment and decision, which are empty until the step has happened.

How to change a record:

    with store.edit(ws, "lantern") as paper:        # lock, load, (your change), validate, save, tell the listeners
        store.rebuttal_sent(paper)

Nothing is written when the block raises or changes nothing. Functions that read or write files take the workspace first;
pure life-cycle functions take the paper dict and change it in place.

Paths of this computer (folders, the PDF, review files elsewhere) never enter the synced file: `save` moves them to
.local/paths.yaml and `load` puts them back. Records written by an older version still hold them: `split_all` moves them
when the folder is opened, or `save` does. When none of a record's paths exists here, the record comes from another computer;
its paths then stay in the file until that computer has taken them, because they are the only copy.
"""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import hashlib
import logging
import math
import os
import re
import secrets
import time
import unicodedata
from collections.abc import Iterator
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

import yaml

from . import config, gitcmd, venues
from .config import FORMS, RESULTS, STATUSES
from .errors import ActionError, RecordError
from .workspace import Workspace, YamlLoader, check_settings, write_bytes_atomic, write_text_atomic, yaml_problem

__all__ = ["ActionError", "RecordError"]
log = logging.getLogger(__name__)

SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,48}")              # always with fullmatch: `$` would accept a trailing newline
SUBMISSION_ID = re.compile(r"[A-Za-z0-9_-]{1,40}")
RESERVED = {"con", "prn", "aux", "nul", *(f"{n}{i}" for n in ("com", "lpt") for i in range(1, 10))}   # Windows devices
MAX_RECORD = 4_000_000                                      # bytes; a record is text, a bigger file is a mistake
MAX_PDF = 50_000_000                                        # GitHub refuses big files, and one refused file blocks every push
MAX_DEPTH = 40                                              # groups inside groups; a record needs about 7
MAX_SCORE = 1_000_000                                       # and -MAX_SCORE; beyond it the statistics overflow


# ---------------------------------------------------------------- small helpers
def today() -> str:
    return dt.date.today().isoformat()


def clean_date(value: Any, default: str | None = None) -> str | None:
    """'2026-12-04' from a date, datetime or string; `default` when empty; ActionError when it is unreadable or the year is
    a typing mistake."""
    if value is None or value == "":
        return default
    text = value.isoformat() if isinstance(value, dt.date) else str(value).strip()     # a datetime is a date too
    try:
        date = dt.date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ActionError(f"'{text[:40]}' is not a date (use YYYY-MM-DD)") from exc
    if not config.FIRST_YEAR <= date.year <= config.LAST_YEAR:
        raise ActionError(f"Check the year of '{text[:10]}': it should be between {config.FIRST_YEAR} and {config.LAST_YEAR}")
    return date.isoformat()


def nice(date: str | None) -> str:
    """'Dec 1, 2026' for '2026-12-01'."""
    if not date:
        return ""
    day = dt.date.fromisoformat(date)
    return f"{day:%b} {day.day}, {day.year}"


def clean_text(value: Any) -> str:
    """Text as it can be stored: Unix line ends (browsers send \\r\\n), no NULs and no half characters, stripped."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").replace("\0", "")
    return re.sub("[\ud800-\udfff]", "\ufffd", text).strip()


def is_web_url(value: Any) -> bool:
    """True for http and https addresses. Anything else (javascript:, file:, ...) is never shown as a link."""
    try:
        parts = urlsplit(str(value or "").strip())
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def clean_url(value: Any, what: str = "The link") -> str:
    """A web address that is safe to show as a link. 'github.com/me/x' and 'git@github.com:me/x.git' are completed; a login
    inside the address (https://name:token@host) is dropped, because records are synced."""
    text = clean_text(value)
    if not text:
        return ""
    if is_web_url(text):
        return re.sub(r"^(https?://)[^/?#]*@", r"\1", text, flags=re.I)
    ssh = re.fullmatch(r"(?:ssh://)?git@([\w.-]+)[:/](.+?)(?:\.git)?", text)
    if ssh:
        return f"https://{ssh.group(1)}/{ssh.group(2)}"
    if re.fullmatch(r"[\w-]+(\.[\w-]+)*\.[a-z]{2,}(:\d+)?(/\S*)?", text, re.I):
        return f"https://{text}"
    raise ActionError(f"{what} must be a web address that starts with https://")


def is_machine_path(text: str) -> bool:
    """True for a path that only means something on one computer, in the notation of any system."""
    return text.startswith("~") or PurePosixPath(text).is_absolute() or PureWindowsPath(text).is_absolute()


def local_path(text: str) -> Path:
    """A path the user typed, with ~ expanded."""
    try:
        return Path(text).expanduser()
    except RuntimeError:                # ~someone who does not exist
        return Path(text)


def is_pdf(path: Path) -> bool:
    """True when the file really is a PDF. Its name is not enough: the app must not hand out other files."""
    try:
        if not path.is_file():
            return False
        with path.open("rb") as fh:
            return fh.read(5) == b"%PDF-"
    except (OSError, ValueError):
        return False


def pdf_problem(text: str) -> str | None:
    """Why the PDF at this path cannot be used, or None."""
    path = local_path(text)
    if is_pdf(path):
        return "it is larger than 50 MB" if path.stat().st_size > MAX_PDF else None
    try:
        return "it is not a PDF" if path.is_file() else "the file was not found"
    except (OSError, ValueError):
        return "the file was not found"


# ---------------------------------------------------------------- YAML
class _Dumper(yaml.SafeDumper):
    """Plain, stable YAML: no anchors for repeated values, and odd line separators escaped (see _text)."""

    def ignore_aliases(self, data: Any) -> bool:
        return True


def _text(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    # YAML treats these three as line breaks. Unquoted they come back as spaces or \n, so they are written as escapes.
    style = '"' if re.search("[\u0085\u2028\u2029]", value) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _text)


def _dump(data: Any) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=110, default_flow_style=False)


def _plain(value: Any, depth: int = 0) -> Any:
    """A copy as records keep it: YAML turns unquoted dates into date objects, here they are ISO strings; half characters are
    repaired. ValueError when groups are nested so deeply that later steps would fail."""
    if depth > MAX_DEPTH:
        raise ValueError("it has too many groups inside each other")
    if isinstance(value, dict):
        return {k: _plain(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v, depth + 1) for v in value]
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, str):
        return re.sub("[\ud800-\udfff]", "\ufffd", value)
    return value


def _alias_line(text: str) -> int | None:
    """The line of the first YAML anchor or alias (&x, *x), or None.

    Paperdesk never writes them, and a record from elsewhere could use them to do harm: an alias can contain itself, and a
    few nested ones in a tiny file stand for millions of values.
    """
    if "&" not in text and "*" not in text:
        return None
    for event in yaml.parse(text, Loader=YamlLoader):
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            return event.start_mark.line + 1
    return None


# ---------------------------------------------------------------- the shape of a record
def _template(slug: str) -> dict:
    return {
        "slug": slug,
        "name": slug,
        "title": "",
        "areas": [],
        "notes": "",
        "project": {"dirs": [], "github": ""},
        "paper": {"overleaf": "", "latex_dir": "", "main_tex": "", "pdf": ""},
        "status": "preparing",
        "round": 1,
        "submissions": [],
        "deadlines": [],
        "log": [],
    }


NOT_UNDERSTOOD = "it holds something that cannot be understood"


class _Checker:
    """Brings a record into the documented shape and collects what cannot be repaired.

    Harmless slips of a hand edit are repaired: a year without quotes, an empty list, a missing reviewer name. What would
    be a guess goes to `problems`, and the record is not used: a broken structure, an unsafe id, a deadline without a
    readable date. What the app can live with goes to `doubts`: a submission date that is none, a score that is not finite.
    """

    def __init__(self, paper: dict):
        self.paper = paper
        self.problems: list[str] = []
        self.doubts: list[str] = []

    def run(self) -> dict:
        paper = self.paper
        for key, default in _template(str(paper.get("slug") or "")).items():
            if paper.get(key) is None:
                paper[key] = default
            elif isinstance(default, dict):
                for name, value in (default.items() if self._is(paper, key, dict, key) else ()):
                    if paper[key].get(name) is None:
                        paper[key][name] = value
        self._texts(paper, ("name", "title", "notes"), "")
        paper["name"] = paper["name"].strip() or paper["slug"]
        paper["areas"] = self._strings(paper["areas"], "areas")
        self._texts(paper["project"], ("github",), "project")
        paper["project"]["dirs"] = self._strings(paper["project"].get("dirs"), "project folders")
        self._texts(paper["paper"], ("overleaf", "latex_dir", "main_tex", "pdf"), "paper")
        try:
            paper["round"] = max(1, int(paper["round"]))
            if paper["round"] > 1000:
                raise ValueError
        except (TypeError, ValueError, OverflowError):      # OverflowError: .inf
            paper["round"] = 1
            self.problems.append("round should be a small number")
        self._submissions()
        self._deadlines()
        self._log()
        self._status()
        return paper

    # ---- building blocks
    def _is(self, box: dict, key: str, kind: type, where: str) -> bool:
        """Check that box[key] is a dict or a list; replace it with an empty one if not, so that the check can go on."""
        if isinstance(box[key], kind):
            return True
        self.problems.append(f"{where} should be a {'list' if kind is list else 'group of named fields'}")
        box[key] = kind()
        return False

    def _texts(self, box: dict, keys: tuple[str, ...], where: str) -> None:
        """Numbers and empty values become text; only keys that are there."""
        for key in keys:
            value = box.get(key)
            if key not in box or isinstance(value, str):
                continue
            if isinstance(value, (dict, list)):
                self.problems.append(f"{where + ': ' if where else ''}{key} should be text")
            box[key] = "" if value is None or isinstance(value, (dict, list)) else str(value)

    def _strings(self, value: Any, where: str) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        if not isinstance(value, list):
            self.problems.append(f"{where} should be a list")
            return []
        return [str(v) for v in value if v is not None and not isinstance(v, (dict, list))]

    def _dicts(self, box: dict, key: str, where: str) -> list[dict]:
        """box[key] as a list of dicts; anything else in it is reported and left out."""
        if box.get(key) is None:
            box[key] = []
        self._is(box, key, list, where)
        if any(not isinstance(item, dict) for item in box[key]):
            self.problems.append(f"every entry of {where} should be a group of named fields")
            box[key] = [item for item in box[key] if isinstance(item, dict)]
        return box[key]

    def _need_date(self, box: dict, key: str, where: str) -> None:
        """For dates that are deadlines: a silent gap would hide one."""
        try:
            box[key] = clean_date(box.get(key))
        except ActionError as exc:
            self.problems.append(f"{where}: {exc}")

    def _want_dates(self, box: dict, keys: tuple[str, ...], where: str) -> None:
        """For dates that are only displayed: a wrong one is shown as it is."""
        for key in keys:
            try:
                clean_date(box.get(key))
            except ActionError as exc:
                self.doubts.append(f"{where}: {key.replace('_', ' ')}: {exc}")

    # ---- parts of the record
    def _submissions(self) -> None:
        subs = self._dicts(self.paper, "submissions", "submissions")
        taken = {str(s["id"]) for s in subs if s.get("id") is not None}
        seen: set[str] = set()
        for number, sub in enumerate(subs, start=1):
            if sub.get("id") is None:           # always the same one, so that links work before the next save
                free = number
                while f"s{free}" in taken:
                    free += len(subs)
                sub["id"] = f"s{free}"
                taken.add(sub["id"])
            sub["id"] = str(sub["id"])
            where = f"submission {number}"
            if not SUBMISSION_ID.fullmatch(sub["id"]):
                self.problems.append(f"{where}: its id may only have letters, digits, - and _")
            elif sub["id"] in seen:
                self.problems.append(f"two submissions have the id {sub['id']}")
            seen.add(sub["id"])
            self._texts(sub, ("venue", "edition", "target", "form", "number", "url"), where)
            sub["form"] = sub.get("form") or "generic"
            for key in ("rebuttal", "meta", "commitment", "decision"):
                if sub.get(key) is None:
                    sub[key] = {}
                self._is(sub, key, dict, f"{where}: {key}")
            self._texts(sub["commitment"], ("venue",), where)
            self._texts(sub["decision"], ("result", "track", "note"), where)
            self._texts(sub["meta"], ("note",), where)
            self._texts(sub["rebuttal"], ("dir",), where)
            if sub["rebuttal"].get("due"):
                self._need_date(sub["rebuttal"], "due", f"{where}: rebuttal")
            self._want_dates(sub, ("submitted", "reviews_received"), where)
            self._want_dates(sub["rebuttal"], ("sent",), f"{where}: rebuttal")
            for key in ("meta", "commitment", "decision"):
                self._want_dates(sub[key], ("date",), f"{where}: {key}")
            if "score" in sub["meta"]:
                sub["meta"]["score"] = self._number(sub["meta"]["score"], f"{where}: meta-review score")
                if sub["meta"]["score"] is None:
                    del sub["meta"]["score"]
            self._reviews(sub, where)
            self._version(sub, where)
            given = sub.get("form_fields") or []
            if not isinstance(given, list) or len(_custom_fields(sub)) < len(given):
                self.doubts.append(f"{where}: some of its form_fields cannot be used")

    def _reviews(self, sub: dict, where: str) -> None:
        reviews = self._dicts(sub, "reviews", f"{where}: reviews")
        for index, review in enumerate(reviews, start=1):
            self._texts(review, ("reviewer", "file", "id"), f"{where}, review {index}")
            review["reviewer"] = (review.get("reviewer") or "").strip()
        self._reviewer_names(reviews, where)
        for review in reviews:
            if review.get("scores") is None:
                review["scores"] = {}
            if self._is(review, "scores", dict, f"{where}: scores of {review['reviewer']}"):
                scores = {str(k): self._number(v, f"{where}: {k} of {review['reviewer']}") for k, v in review["scores"].items()}
                review["scores"] = {k: v for k, v in scores.items() if v is not None}

    def _reviewer_names(self, reviews: list[dict], where: str) -> None:
        """Every review of a submission gets its own name. Links, files and "replace the review of R1" go by the name, so
        with a repeated one the second review would be out of reach."""
        taken, seen = {r["reviewer"] for r in reviews}, set()
        for index, review in enumerate(reviews, start=1):
            name = review["reviewer"]
            if name and name not in seen:
                seen.add(name)
                continue
            number, free = (2, f"{name} (2)") if name else (index, f"R{index}")
            while free in taken:
                number += 1
                free = f"{name} ({number})" if name else f"R{number}"
            if name:
                self.doubts.append(f"{where}: there are two reviews by {name}; the later one is called '{free}'")
            review["reviewer"] = free
            taken.add(free)
            seen.add(free)

    def _number(self, value: Any, where: str) -> float | int | None:
        """A score, or None for an empty one and for nan and inf, which an older version could save."""
        if value is None or value == "":
            return None
        try:
            number = float(value) if isinstance(value, str) else value
        except ValueError:
            number = None
        if isinstance(number, float) and not math.isfinite(number):
            self.doubts.append(f"{where} is not a finite number and was left out")
            return None
        if isinstance(number, bool) or not isinstance(number, (int, float)) or abs(number) > MAX_SCORE:
            self.problems.append(f"{where} should be a number")
            return None
        return number

    def _version(self, sub: dict, where: str) -> None:
        if sub.get("version") is None:
            sub.pop("version", None)
            return
        if self._is(sub, "version", dict, f"{where}: version"):
            version = sub["version"]
            self._texts(version, ("overleaf", "latex_dir", "main_tex", "pdf", "github", "commit", "pdf_copy", "note"), where)
            self._want_dates(version, ("kept",), f"{where}: version")
            if "extra" in version:
                self._dicts(version, "extra", f"{where}: extra versions")

    def _deadlines(self) -> None:
        for item in self._dicts(self.paper, "deadlines", "deadlines"):
            self._texts(item, ("label",), "deadline")
            item["label"] = item.get("label") or "Deadline"
            self._need_date(item, "date", f"deadline '{item['label']}'")
            if not item["date"]:
                self.problems.append(f"deadline '{item['label']}' has no date")
            item["done"] = bool(item.get("done"))

    def _log(self) -> None:
        if isinstance(self.paper["log"], list):
            self.paper["log"] = [{"date": "", "text": e} if isinstance(e, str) else e for e in self.paper["log"]]
        for entry in self._dicts(self.paper, "log", "log"):
            for key in ("date", "text"):
                entry[key] = "" if entry.get(key) is None else str(entry[key])
            self._want_dates(entry, ("date",), "log")

    def _status(self) -> None:
        status = self.paper["status"]
        if not isinstance(status, str) or status not in STATUSES:
            self.problems.append(f"status should be one of {', '.join(STATUSES)}")
            self.paper["status"] = "preparing"
        elif status != "preparing" and current(self.paper) is None:
            self.problems.append(f"the status is '{status}', but no submission is in progress")


def validate(paper: dict, strict: bool = False) -> list[str]:
    """What is wrong with a record, in words for the user; empty when it is fine. The record is not changed.

    Without `strict` these are exactly the reasons why `load` and `save` refuse a record, so a merge that passes can be used.
    `strict` adds what they tolerate in a hand-written record but no program should write: submission, decision and log dates
    that are none, form fields that cannot be used, scores that are not finite, two reviews by the same reviewer.
    """
    if not isinstance(paper, dict):
        return ["it should be a group of named fields"]
    checker = _checked(paper)
    return checker.problems + (checker.doubts if strict else [])


def _valid(paper: dict) -> dict:
    """A copy of the record in the documented shape, or ActionError with what is wrong."""
    checker = _checked(paper)
    if checker.problems:
        raise ActionError(f"{paper.get('name') or paper.get('slug')} was not saved: {'; '.join(checker.problems)}")
    return checker.paper


def _checked(paper: dict) -> _Checker:
    """The checker after it went over a copy of the record. Never raises: whatever the record holds, the answer is a sentence."""
    try:
        checker = _Checker(_plain(paper))
        checker.run()
    except Exception:  # noqa: BLE001
        checker = _Checker(_template(str(paper.get("slug"))))
        checker.problems = [NOT_UNDERSTOOD]
    return checker


def parse_record(text: str, slug: str) -> dict:
    """The record in a file's text, in the documented shape but without this computer's paths. RecordError when unusable.

    `load` is the normal way in; this one is for text that is not in the papers folder, e.g. a version from git.
    """
    file = f"papers/{slug}.yaml"
    try:
        paper, checker = _parse(text, slug, file)
    except RecordError:
        raise
    except yaml.YAMLError as exc:
        raise RecordError(file, [yaml_problem(exc)]) from exc
    except Exception as exc:  # noqa: BLE001  (one strange file must never take the other papers down)
        raise RecordError(file, [NOT_UNDERSTOOD]) from exc
    if checker.problems:
        raise RecordError(file, checker.problems)
    for doubt in checker.doubts:
        log.warning("%s: %s", file, doubt)
    return paper


def _parse(text: str, slug: str, file: str) -> tuple[dict, _Checker]:
    marker = re.search(r"^(<<<<<<<|>>>>>>>) ", text, re.M)
    if marker:
        line = text.count("\n", 0, marker.start()) + 1
        raise RecordError(file, [f"line {line} is left over from an unfinished merge. Keep one version of each part and remove "
                                 "the lines with <<<<<<<, ======= and >>>>>>>"])
    alias = _alias_line(text)
    if alias:
        raise RecordError(file, [f"line {alias} has a word after & or *, which YAML reads as a reference. Put quotes around the "
                                 "text, or write the value out"])
    try:
        data = yaml.load(text, Loader=YamlLoader)
    except ValueError as exc:                           # e.g. an unquoted 2026-02-31
        raise RecordError(file, ["it has a date or number that does not exist"]) from exc
    if data is None:
        raise RecordError(file, ["it is empty"])
    if not isinstance(data, dict):
        raise RecordError(file, ["it should be a group of named fields, not a list or a single value"])
    try:
        paper = _plain(data)
    except ValueError as exc:
        raise RecordError(file, [str(exc)]) from exc
    paper["slug"] = slug
    checker = _Checker(paper)
    return checker.run(), checker


def dump_record(paper: dict) -> str:
    """The text of a record's file. The opposite of `parse_record`; every path that belongs to one computer is left out.
    ActionError when the record is not valid."""
    return _dump(_split(_valid(paper))[0])


# ---------------------------------------------------------------- paths of this computer
Place = tuple[str, ...]


def _places(record: dict) -> Iterator[tuple[dict, str, Place]]:
    """Where a record can hold a path of one computer: (box, key, place), so that box[key] is the path and `place` leads to
    it in this paper's entry of paths.yaml. A review text inside the data folder is not such a path: see `_paths`."""
    yield record["project"], "dirs", ("dirs",)
    yield record["paper"], "latex_dir", ("latex_dir",)
    yield record["paper"], "pdf", ("pdf",)
    for sub in record["submissions"]:
        here = ("submissions", sub["id"])
        yield sub["rebuttal"], "dir", (*here, "rebuttal_dir")
        if sub.get("version"):
            yield sub["version"], "latex_dir", (*here, "version_latex_dir")
            yield sub["version"], "pdf", (*here, "version_pdf")
        for review in sub["reviews"]:
            yield review, "file", (*here, "review_files", review["reviewer"])


def _paths(record: dict) -> dict[Place, Any]:
    """The paths of one computer that a record holds, by place. `dirs` is a list, everything else text."""
    return {place: box[key] for box, key, place in _places(record)
            if box.get(key) and (key != "file" or is_machine_path(box[key]))}


def _at(local: Any, place: Place) -> Any:
    """What this computer's entry has at a place: text or, for `dirs`, a list of texts. None when there is nothing usable."""
    for step in place:
        local = local.get(step) if isinstance(local, dict) else None
    if place == ("dirs",):
        return [d for d in local if isinstance(d, str)] or None if isinstance(local, list) else None
    return local if isinstance(local, str) and local else None


def _is_here(path: str) -> bool:
    try:
        return local_path(path).is_absolute() and local_path(path).exists()
    except (OSError, ValueError):
        return False


def _foreign(ws: Workspace, path: Path) -> dict[Place, Any]:
    """The paths in a record's file that belong to another computer; none when at least one of them exists on this one.

    One is enough, because folders get moved and deleted: a record made here usually names some that are gone.
    """
    try:
        found = _paths(ws.cached(path, _read_record))
    except (RecordError, OSError):
        return {}
    names = [name for value in found.values() for name in (value if isinstance(value, list) else [value])]
    return {} if any(map(_is_here, names)) else found


def _split(paper: dict, foreign: dict[Place, Any] | None = None, own: dict | None = None) -> tuple[dict, dict]:
    """(synced record, paths of this computer). `foreign` are the paths of another computer that the file holds now; they stay
    in it, unless the user cleared them. `own` is what this computer had before: clearing that does not clear theirs."""
    record, local = copy.deepcopy(paper), {}
    for box, key, place in _places(record):
        value, theirs = box.get(key), (foreign or {}).get(place)
        if key == "file" and not is_machine_path(value or "") and (value or not theirs):
            continue                            # a file in the data folder, the same for everyone
        if value and value != theirs:
            entry = local
            for step in place[:-1]:
                entry = entry.setdefault(step, {})
            entry[place[-1]] = value
        if theirs and (value or _at(own, place)):
            box[key] = theirs
        else:
            box.pop(key, None)
    return record, local


def _merge(paper: dict, local: Any) -> None:
    """Put this computer's paths back. A path still in the record stays unless this computer has its own."""
    for box, key, place in _places(paper):
        own = _at(local, place)
        if own is not None and (key != "file" or not box.get(key) or is_machine_path(box[key])):
            box[key] = own


def _check_paths(data: dict) -> list[str]:
    """What `_merge` cannot use in paths.yaml, in words for the user."""
    def usable(value: Any) -> bool:
        if isinstance(value, dict):
            return all(map(usable, value.values()))
        return isinstance(value, str) or (isinstance(value, list) and all(isinstance(v, str) for v in value))
    return [f"{slug}: every folder and file should be text" for slug, local in data.items()
            if not isinstance(local, dict) or not usable(local)]


def _save_paths(ws: Workspace, slug: str, local: dict | None) -> None:
    """Replace one paper's entry in paths.yaml (None removes it). A broken file is put aside, not overwritten."""
    known, problem = ws.optional_yaml(ws.paths_file)
    try:
        data = _plain({k: v for k, v in known.items() if k != slug})
    except ValueError as exc:
        data, problem = {}, str(exc)
    if problem:
        with contextlib.suppress(OSError):
            os.replace(ws.paths_file, ws.paths_file.with_name(f"paths-broken-{dt.datetime.now():%Y%m%d-%H%M%S}.yaml"))
    elif (known.get(slug) or None) == (local or None):
        return
    if local:
        data[slug] = local
    write_text_atomic(ws.paths_file, _dump(data))
    ws.forget(ws.paths_file)


def split_all(ws: Workspace, *, everything: bool = False) -> dict[str, list[str]]:
    """Take the paths of this computer out of every record that still holds them (from an older version, or typed into the
    file). Returns {"moved": [slug], "left": [slug]}; `left` names records whose paths all belong to another computer.

    Workspace.create runs it, so an old folder is converted when it is opened. `everything` also takes the foreign paths, so
    that no record names a folder of anybody: for the first commit to a new, empty repository. The record as it was is kept in
    .local/before-split/, because this rewrites files without being asked.
    """
    moved, left = [], []
    for path in _record_files(ws):
        with contextlib.suppress(RecordError, KeyError, OSError):      # broken, or deleted just now
            if not _well_named(path) or not _paths(ws.cached(path, _read_record)):
                continue
            if not everything and _foreign(ws, path):
                left.append(path.stem)
                continue
            with ws.lock():
                paper = load(ws, path.stem, fresh=True)
                kept = ws.local / "before-split" / path.name
                if not kept.exists():
                    write_text_atomic(kept, path.read_text(encoding="utf-8"))
                _write(ws, paper, {})
                moved.append(path.stem)
    if moved:
        ws.changed("Folders of this computer taken out of the papers' files")
    return {"moved": moved, "left": left}


# ---------------------------------------------------------------- load and save
def path_for(ws: Workspace, slug: str) -> Path:
    if not isinstance(slug, str) or not SLUG.fullmatch(slug):
        raise ActionError(f"'{slug}' is not a valid paper id (lowercase letters, digits, - and _)")
    return ws.papers_dir / f"{slug}.yaml"


def _read_record(path: Path) -> dict:
    file = f"papers/{path.name}"
    root = path.parent.parent.resolve()
    if root not in path.resolve().parents:
        raise RecordError(file, ["it is a link to a file outside the data folder"])
    if path.stat().st_size > MAX_RECORD:
        raise RecordError(file, ["it is far too large for a paper record"])
    try:
        text = path.read_text(encoding="utf-8")
        for _ in range(10):
            if text:
                break
            time.sleep(0.02)                    # git may be filling it right now with the changes of another computer
            text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise RecordError(file, [yaml_problem(exc)]) from exc
    return parse_record(text, path.stem)


def load(ws: Workspace, slug: str, *, fresh: bool = False) -> dict:
    """One paper. KeyError when there is none with this id, RecordError when its file cannot be used.

    The result is the caller's own copy, but changing it changes nothing on disk: use `edit` for that. `fresh` skips the
    in-memory copy of the file.
    """
    path = path_for(ws, slug)
    if fresh:
        ws.forget(path)
    try:
        paper = copy.deepcopy(ws.cached(path, _read_record))
    except FileNotFoundError as exc:
        raise KeyError(slug) from exc
    except OSError as exc:
        raise RecordError(f"papers/{slug}.yaml", [yaml_problem(exc)]) from exc
    _merge(paper, ws.optional_yaml(ws.paths_file)[0].get(slug))
    return paper


def _record_files(ws: Workspace) -> list[Path]:
    try:
        return sorted(p for p in ws.papers_dir.iterdir() if not p.name.startswith(".") and p.suffix.lower() in (".yaml", ".yml"))
    except OSError:
        return []


def _well_named(path: Path) -> bool:
    return path.suffix == ".yaml" and SLUG.fullmatch(path.stem) is not None


def load_all(ws: Workspace) -> list[dict]:
    """Every readable paper: those that need action first (rebuttal, reviews), then by name. See `broken` for the rest."""
    papers = []
    for path in _record_files(ws):
        if _well_named(path):
            with contextlib.suppress(RecordError, KeyError):
                papers.append(load(ws, path.stem))
    urgency = {"rebuttal": 0, "reviews": 1, "awaiting": 2, "submitted": 3, "preparing": 4, "accepted": 5, "published": 6}
    return sorted(papers, key=lambda p: (urgency[p["status"]], p["name"].lower()))


def broken(ws: Workspace) -> list[dict]:
    """Files that cannot be used, as {"file", "error"}: papers that `load_all` leaves out, and settings files that are broken
    or hold a value of the wrong kind.

    The pages show them in a banner. The app works without them; nothing is changed or deleted.
    """
    out = []
    for path in _record_files(ws):
        file = f"papers/{path.name}"
        if not _well_named(path):
            out.append({"file": file, "error": "its name should be lowercase letters, digits, - and _, and end with .yaml"})
            continue
        try:
            ws.cached(path, _read_record)
        except RecordError as exc:
            out.append({"file": file, "error": "; ".join(exc.problems)})
        except FileNotFoundError:
            continue
        except OSError as exc:
            out.append({"file": file, "error": yaml_problem(exc)})
    from .estimate import check_calibration  # estimate needs this module

    for name, check in (("settings.yaml", check_settings), ("extras.yaml", venues.check_extras),
                        ("calibration.yaml", check_calibration), (".local/paths.yaml", _check_paths)):
        data, problem = ws.optional_yaml(ws.root / name)
        try:
            error = problem or "; ".join(check(data))
        except Exception:  # noqa: BLE001  (a list that contains itself, for example)
            error = NOT_UNDERSTOOD
        if error:
            out.append({"file": name, "error": error[:500]})
    return out


def save(ws: Workspace, paper: dict) -> None:
    """Write a record; ActionError when it is not valid. Tells nobody: `edit`, `create` and `delete` do."""
    path = path_for(ws, paper.get("slug", ""))
    with ws.lock():
        _write(ws, paper, _foreign(ws, path))


def _write(ws: Workspace, paper: dict, foreign: dict[Place, Any]) -> None:
    """Check a record, split it and write both parts. The caller holds the lock."""
    path, name = path_for(ws, paper["slug"]), paper.get("name") or paper["slug"]
    record, local = _split(_valid(paper), foreign, ws.optional_yaml(ws.paths_file)[0].get(paper["slug"]))
    try:
        data = _dump(record).encode("utf-8")
    except (ValueError, RecursionError) as exc:     # e.g. a number with 5,000 digits under a key this version does not know
        raise ActionError(f"{name} was not saved: {NOT_UNDERSTOOD}") from exc
    if len(data) > MAX_RECORD:                      # it could not be read again
        raise ActionError(f"{name} was not saved: its record would be larger than {MAX_RECORD // 1_000_000} MB. "
                          "Shorten the notes, or keep the long text in a file of its own.")
    need_inside(ws, path.parent)
    try:
        _save_paths(ws, paper["slug"], local)
        write_bytes_atomic(path, data)
    except OSError as exc:
        raise ActionError(f"The paper could not be saved in {ws.root}: {exc.strerror or exc}.") from exc
    finally:
        ws.forget(path)


@contextlib.contextmanager
def edit(ws: Workspace, slug: str, message: str | None = None) -> Iterator[dict]:
    """Change one paper safely: `with edit(ws, slug) as paper: ...`.

    The lock is held from load to save, so two tabs, the command line and a sync cannot lose each other's change. The
    listeners get "<name>: <message>", by default with the text of the new log entry. KeyError when there is no such paper.
    """
    with ws.lock():
        paper = load(ws, slug, fresh=True)
        before = copy.deepcopy(paper)
        yield paper
        if paper == before:
            return
        paper["slug"] = slug
        save(ws, paper)
        logged = len(paper["log"]) > len(before["log"])
        text = message or (paper["log"][-1]["text"] if logged else "Details changed")
        ws.changed(_one_line(f"{paper['name']}: {text}"))


def _one_line(text: str) -> str:
    return " ".join(text.split())[:200]


def exists(ws: Workspace, slug: str) -> bool:
    return SLUG.fullmatch(slug or "") is not None and path_for(ws, slug).exists()


_LETTERS = str.maketrans({"đ": "d", "ø": "o", "ł": "l", "ß": "ss", "æ": "ae", "œ": "oe", "ı": "i", "þ": "th", "ð": "d"})


def slugify(text: str) -> str:
    """An id made from a name: 'Ünïcode Paper' becomes 'unicode-paper'. A name without Latin letters becomes 'paper'."""
    plain = unicodedata.normalize("NFKD", (text or "").lower().translate(_LETTERS))
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    slug = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:40].strip("-") or "paper"
    return f"{slug}-paper" if slug in RESERVED else slug


def unique_slug(ws: Workspace, name: str) -> str:
    """An id for a new paper called `name` that is not taken: lantern, lantern-2, ... Hold the lock until it is used, or let
    `create` do both."""
    base = slugify(name)
    slug, number = base, 2
    while exists(ws, slug):
        slug, number = f"{base}-{number}", number + 1
    return slug


def _known_areas(areas: list[str] | None) -> list[str]:
    return [a for a in dict.fromkeys(areas or []) if a in config.AREAS]


def create(ws: Workspace, slug: str | None, name: str, title: str = "", areas: list[str] | None = None) -> dict:
    """Add a paper and return it. With `slug` None it gets a free id made from its name; that is chosen under the lock, so two
    papers of the same name can be added at the same moment."""
    if slug in RESERVED:
        raise ActionError(f"'{slug}' cannot be used as an id, because Windows reserves that name. Choose another one.")
    with ws.lock():
        slug = unique_slug(ws, name) if slug is None else slug
        path_for(ws, slug)
        if exists(ws, slug):
            raise ActionError(f"A paper with the id '{slug}' already exists")
        paper = _template(slug)
        paper["name"] = clean_text(name) or slug
        paper["title"] = clean_text(title)
        paper["areas"] = _known_areas(areas)
        add_log(paper, "Paper added")
        save(ws, paper)
        ws.changed(_one_line(f"{paper['name']}: Paper added"))
    return load(ws, slug)


def delete(ws: Workspace, slug: str) -> Path | None:
    """Take a paper out of Paperdesk. Its record, reviews and kept versions move to .local/trash/, so that a mistake can be
    undone by hand and a later paper with the same id starts clean. Returns that folder, or None if there was no such paper."""
    path = path_for(ws, slug)
    with ws.lock():
        if not path.exists():
            return None
        try:
            name = load(ws, slug)["name"]
        except RecordError:
            name = slug
        trash = ws.local / "trash" / f"{slug}-{dt.datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
        moved: list[tuple[Path, Path]] = []
        try:
            trash.mkdir(parents=True)
            local = ws.optional_yaml(ws.paths_file)[0].get(slug)
            if local:
                write_text_atomic(trash / "paths.yaml", _dump(_plain(local)))
            for source, target in ((ws.reviews_dir / slug, "reviews"), (ws.versions_dir / slug, "versions"), (path, path.name)):
                if source.exists():
                    os.replace(source, trash / target)          # in one step; the trash is on the same disk
                    moved.append((source, trash / target))
            _save_paths(ws, slug, None)
        except OSError as exc:                      # all or nothing: a paper without its reviews would even be synced
            with contextlib.suppress(OSError):
                for source, target in reversed(moved):
                    os.replace(target, source)
                (trash / "paths.yaml").unlink(missing_ok=True)
                trash.rmdir()                       # only when nothing is left in it
            raise ActionError(f"{name} could not be removed: {exc.strerror or exc}. Close its files and try again.") from exc
        finally:
            ws.forget(path)
        ws.changed(_one_line(f"{name}: Removed from Paperdesk"))
    return trash


# ---------------------------------------------------------------- files in the data folder
def rel_file(ws: Workspace, path: Path) -> str:
    """How a file inside the data folder is written in a record: relative, with forward slashes on every system."""
    try:
        return path.resolve().relative_to(ws.root.resolve()).as_posix()
    except ValueError as exc:
        raise ActionError(f"{path} is not in the data folder") from exc


def need_inside(ws: Workspace, folder: Path) -> None:
    """ActionError unless files written to this folder end up in the data folder. Ask before writing: a shared repository can
    hold a link to a folder elsewhere."""
    if not ws.root.is_dir():
        raise ActionError(ws.problem() or f"The folder {ws.root} is gone")
    with contextlib.suppress(OSError, RuntimeError):    # RuntimeError: links that lead to each other
        if folder.resolve().is_relative_to(ws.root.resolve()):
            return
    link = next((p for p in [*reversed(folder.parents), folder] if ws.root in p.parents and p.is_symlink()), folder)
    raise ActionError(f"{link} is a link to a folder outside the data folder. Paperdesk writes nothing there. Replace the link "
                      "with a normal folder; to use another disk, move the whole data folder.")


def write_data_file(ws: Workspace, path: Path, data: bytes | str) -> str:
    """Write a file into the data folder and return how a record names it. For everything but records and settings: review
    texts, kept PDFs, source archives, imports. ActionError when the folder is a link to elsewhere or cannot be written."""
    need_inside(ws, path.parent)
    try:
        write_bytes_atomic(path, data.encode("utf-8") if isinstance(data, str) else data)
    except OSError as exc:
        raise ActionError(f"{path.name} could not be written in {path.parent}: {exc.strerror or exc}.") from exc
    return rel_file(ws, path)


def open_data_file(ws: Workspace, rel: str, suffixes: set[str] | tuple[str, ...]) -> Path:
    """The real path of a file named in a record. Everything the app serves goes through here.

    Records can come from another computer or a shared repository, so the name is not trusted: the file must be inside the
    data folder after links are followed, not in a hidden folder (.local, .git), have one of the suffixes, and be a real
    PDF if it says so. ActionError otherwise, with one message for all cases.
    """
    missing = ActionError("This file is not in the data folder")
    text = str(rel or "").replace("\\", "/")
    if not text or "\0" in text or is_machine_path(text):
        raise missing
    try:
        root = ws.root.resolve()
        path = (root / text).resolve()
        inside = path.relative_to(root).parts
        if any(part.startswith(".") for part in inside) or path.suffix.lower() not in suffixes or not path.is_file():
            raise missing
    except (OSError, ValueError) as exc:
        raise missing from exc
    if path.suffix.lower() == ".pdf" and not is_pdf(path):
        raise missing
    return path


def review_dir(ws: Workspace, slug: str, sub_id: str) -> Path:
    """reviews/<slug>/<submission id>/: review texts, meta-review.md, discussion.md and import.json of one submission. Write
    into it with `write_data_file`."""
    if not SLUG.fullmatch(slug) or not SUBMISSION_ID.fullmatch(sub_id):
        raise ActionError("This submission has an id that cannot be used for a folder")
    return ws.reviews_dir / slug / sub_id


def write_review(ws: Workspace, paper: dict, sub: dict, reviewer: str, text: str) -> str:
    """Keep the text of a review and return the relative path to put in review["file"].

    The file is called after the reviewer. A name that is not a plain file name gets a short checksum, so that 'R/1' and
    'R-1' stay apart. ('R1' and 'r1' do so only where the disk tells large letters from small ones.)
    """
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", reviewer).strip("-")[:60]
    if safe != reviewer or not safe or safe.lower() in RESERVED | {"meta-review", "discussion"}:
        safe = f"{safe or 'review'}-{_checksum(reviewer)}"
    return write_data_file(ws, review_dir(ws, paper["slug"], sub["id"]) / f"{safe}.md", clean_text(text) + "\n")


def _checksum(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:6]


def outside_reviews(paper: dict) -> list[dict]:
    """Reviews of an old record whose text is in a file elsewhere on this computer."""
    return [r for sub in paper["submissions"] for r in sub["reviews"] if is_machine_path(r.get("file") or "")]


def adopt_reviews(ws: Workspace, paper: dict) -> int:
    """Copy the review texts that are elsewhere on this computer into the data folder; returns how many.

    The app only shows files of the data folder, so older records need this once. It runs when the user asks for it, never
    by itself: a record from a shared repository could name any file.
    """
    count = 0
    for sub in paper["submissions"]:
        for review in sub["reviews"]:
            path = local_path(review.get("file") or "")
            if not is_machine_path(review.get("file") or "") or path.suffix.lower() not in (".md", ".txt", ".markdown"):
                continue
            try:
                if not path.is_file() or path.stat().st_size > MAX_RECORD:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            review["file"] = write_review(ws, paper, sub, review["reviewer"], text)
            count += 1
    return count


def adopt_all(ws: Workspace) -> int:
    """`adopt_reviews` for every paper; returns how many texts were copied. Ask the user first, e.g. when sync is set up:
    only texts in the data folder reach the other computers."""
    count = 0
    for paper in load_all(ws):
        if outside_reviews(paper):
            with edit(ws, paper["slug"], "Review texts added") as current_paper:
                count += adopt_reviews(ws, current_paper)
    return count


# ---------------------------------------------------------------- reading a record
def add_log(paper: dict, text: str, date: str | None = None) -> None:
    paper["log"].append({"date": date or today(), "text": text})


def current(paper: dict) -> dict | None:
    """The submission in progress: the latest one that has no outcome yet, or the accepted one."""
    if not paper["submissions"]:
        return None
    last = paper["submissions"][-1]
    result = (last.get("decision") or {}).get("result")
    return last if not result or result == "accepted" else None


def last_submission(paper: dict) -> dict | None:
    return paper["submissions"][-1] if paper["submissions"] else None


def find_submission(paper: dict, sub_id: str) -> dict | None:
    return next((s for s in paper["submissions"] if s["id"] == sub_id), None)


def new_submission_id(paper: dict) -> str:
    """Random, because two computers that both add 'the second submission' must not end up with the same id."""
    taken = {s.get("id") for s in paper["submissions"]}
    while (sub_id := f"s{secrets.token_hex(3)}") in taken:
        pass
    return sub_id


def venue_label(sub: dict) -> str:
    """'ICLR 2027' or 'ARR October 2026'."""
    return " ".join(p for p in (str(sub.get("venue") or "").strip(), str(sub.get("edition") or "").strip()) if p)


def result_info(result: str | None) -> dict:
    """Label and tone of an outcome, also for one this version does not know."""
    return RESULTS.get(result or "") or {"label": str(result or "").replace("-", " ").capitalize(), "tone": "neutral"}


def _custom_fields(sub: dict) -> list[dict]:
    """The usable entries of a submission's own review form; of two with the same key the first."""
    out: list[dict] = []
    for field in sub.get("form_fields") if isinstance(sub.get("form_fields"), list) else ():
        try:
            key, low, high = str(field["key"]), float(field["min"]), float(field["max"])
            step = float(field.get("step") or 1)
        except (TypeError, KeyError, ValueError, AttributeError, OverflowError):
            continue
        usable = -MAX_SCORE <= low < high <= MAX_SCORE and 0 < step < math.inf      # nan fails every comparison
        if usable and re.fullmatch(r"\w{1,60}", key) and key not in [f["key"] for f in out]:
            numbers = [int(n) if n == int(n) else n for n in (low, high, step)]
            out.append({"key": key, "label": str(field.get("label") or key.replace("_", " ").capitalize()),
                        "min": numbers[0], "max": numbers[1], "step": numbers[2]})
    return out


def form_of(sub: dict) -> dict:
    """The review form of a submission: its own fields when an import brought them, else the one from config.FORMS."""
    own = _custom_fields(sub)
    if own:
        keys = [f["key"] for f in own]
        primary = sub.get("form_primary")
        if primary not in keys:
            primary = next((k for k in keys if "confidence" not in k), keys[0])
        return {"label": venue_label(sub) or "Other", "primary": primary, "fields": own, "marks": {}, "labels": {}}
    return FORMS.get(sub.get("form") or "generic", FORMS["generic"])


def primary_scores(sub: dict) -> list[float]:
    key = form_of(sub)["primary"]
    return [float(r["scores"][key]) for r in sub.get("reviews", []) if (r.get("scores") or {}).get(key) is not None]


# ---------------------------------------------------------------- versions
VERSION_LINKS = ("overleaf", "latex_dir", "main_tex", "pdf")


def _git_head(folder: str) -> str:
    """'1a2b3c4 (2026-05-24)' for a folder that is a git checkout or in one, else ''."""
    path, program = local_path(folder) if folder else None, gitcmd.git_path()
    if path is None or program is None or not path.is_dir():
        return ""
    safe = [part for option in gitcmd.SAFE for part in ("-c", option)]      # the folder's own git settings are not trusted
    try:
        out = gitcmd.execute([program, *safe, "-C", str(path), "log", "-1", "--no-show-signature", "--format=%h (%ad)",
                              "--date=short"], env={**gitcmd.environment(), "GIT_NO_LAZY_FETCH": "1"}, timeout=20)
    except gitcmd.GitError:
        return ""
    return out.text if out.code == 0 else ""


def _version_path(ws: Workspace, slug: str, sub: dict, data: bytes) -> Path:
    """versions/<slug>/<sub>-<venue>.pdf. A kept version is never overwritten by a different file."""
    if not SLUG.fullmatch(slug) or not SUBMISSION_ID.fullmatch(sub["id"]):
        raise ActionError("This submission has an id that cannot be used for a file name")
    stem = f"{sub['id']}-{slugify(venue_label(sub))}"
    path, number = ws.versions_dir / slug / f"{stem}.pdf", 2
    while path.is_symlink() or (path.exists() and path.read_bytes() != data):
        path, number = path.with_name(f"{stem}-{number}.pdf"), number + 1
    return path


def keep_pdf(ws: Workspace, paper: dict, sub: dict, data: bytes) -> str:
    """Store the PDF that was submitted and note it in sub["version"]. Returns its relative path.

    An earlier copy stays reachable under version["extra"]. ActionError when `data` is not a PDF or is too large.
    """
    if not data.startswith(b"%PDF-"):
        raise ActionError("That file is not a PDF")
    if len(data) > MAX_PDF:
        raise ActionError("That PDF is larger than 50 MB, which is too big to keep with the paper")
    if not sub.get("version"):
        sub["version"] = {"kept": today()}
        if sub is current(paper):
            sub["version"] = _links(paper)
    version = sub["version"]
    need_inside(ws, ws.versions_dir / paper["slug"])
    try:
        path = _version_path(ws, paper["slug"], sub, data)
        rel = rel_file(ws, path) if path.exists() else write_data_file(ws, path, data)
    except OSError as exc:
        raise ActionError(f"The PDF could not be kept in {ws.versions_dir}: {exc.strerror or exc}.") from exc
    old = version.get("pdf_copy")
    if old and old != rel:
        extra = version.setdefault("extra", [])
        extra.append({"label": f"Replaced on {nice(today())}", "short": f"Earlier PDF {len(extra) + 1}", "file": old})
    version["pdf_copy"] = rel
    return rel


def _links(paper: dict) -> dict:
    version = {key: paper["paper"].get(key, "") for key in VERSION_LINKS}
    version["github"] = paper["project"].get("github", "")
    version["kept"] = today()
    commit = _git_head(version["latex_dir"])
    if commit:
        version["commit"] = commit
    return version


def freeze_version(ws: Workspace, paper: dict, sub: dict, note: str = "") -> dict:
    """Keep the paper links of a submission, a copy of its PDF and its git commit, so that the record of this version
    survives when the paper moves to a new Overleaf project or folder. Does nothing if already kept.

    The copy is made only when the file really is a PDF: anything else at that path stays where it is.
    """
    if sub.get("version"):
        return sub["version"]
    sub["version"] = _links(paper)
    pdf = local_path(sub["version"]["pdf"]) if sub["version"]["pdf"] else None
    if pdf and not pdf_problem(str(pdf)):
        try:
            keep_pdf(ws, paper, sub, pdf.read_bytes())
        except OSError as exc:
            raise ActionError(f"The PDF {pdf} could not be read: {exc.strerror or exc}.") from exc
    if note.strip():
        sub["version"]["note"] = note.strip()
    return sub["version"]


# ---------------------------------------------------------------- actions
def _need(paper: dict, *statuses: str) -> dict:
    """The submission in progress, after checking that the paper is in one of `statuses`."""
    if paper["status"] not in statuses:
        allowed = ", ".join(STATUSES[s]["label"] for s in statuses)
        raise ActionError(f"{paper['name']} is in “{STATUSES[paper['status']]['label']}”. This step is for papers in: {allowed}.")
    sub = current(paper)
    if sub is None and "preparing" not in statuses:
        raise ActionError("There is no submission in progress")
    return sub  # type: ignore[return-value]


def update_details(paper: dict, fields: dict) -> None:
    """Name, title, areas, notes and the project / paper links. Only the keys in `fields` change."""
    links = {"github": "The code repository", "overleaf": "The Overleaf link"}
    cleaned = {key: clean_url(fields[key], what) for key, what in links.items() if key in fields}
    for key in ("name", "title", "notes"):
        if key in fields:
            paper[key] = clean_text(fields[key])
    if "areas" in fields:       # an area of a newer version, set on another computer, is not lost
        paper["areas"] = _known_areas(fields["areas"]) + [a for a in paper["areas"] if a not in config.AREAS]
    if "dirs" in fields:
        paper["project"]["dirs"] = [clean_text(d) for d in fields["dirs"] if clean_text(d)]
    if "github" in cleaned:
        paper["project"]["github"] = cleaned["github"]
    if "overleaf" in cleaned:
        paper["paper"]["overleaf"] = cleaned["overleaf"]
    for key in ("latex_dir", "main_tex", "pdf"):
        if key in fields:
            paper["paper"][key] = clean_text(fields[key])
    if not paper["name"]:
        paper["name"] = paper["slug"]


def submit(ws: Workspace, paper: dict, venue: str, edition: str = "", form: str = "generic", number: str = "", url: str = "",
           date: str | None = None, target: str = "", *, form_fields: list[dict] | None = None,
           form_primary: str | None = None) -> dict:
    """Record a submission and return it. `form_fields` and `form_primary` describe a review form config.FORMS lacks."""
    _need(paper, "preparing")
    if not clean_text(venue):
        raise ActionError("Name the venue")
    if form not in FORMS:
        raise ActionError(f"Unknown review form '{form}'")
    sub = {
        "id": new_submission_id(paper),
        "round": paper["round"],
        "venue": clean_text(venue),
        "edition": clean_text(edition),
        "target": clean_text(target),
        "form": form,
        "number": clean_text(number),
        "url": clean_url(url, "The submission page"),
        "submitted": clean_date(date, today()),
        "reviews": [],
        "rebuttal": {},
        "meta": {},
        "commitment": {},
        "decision": {},
    }
    if form_fields:
        sub["form_fields"] = copy.deepcopy(form_fields)
        sub["form_primary"] = form_primary
    paper["submissions"].append(sub)
    freeze_version(ws, paper, sub)
    paper["status"] = "submitted"
    add_log(paper, f"Submitted to {venue_label(sub)}" + (f" (#{sub['number']})" if sub["number"] else ""), sub["submitted"])
    return sub


def edit_submission(paper: dict, venue: str, edition: str = "", number: str = "", url: str = "", date: str | None = None,
                    target: str = "", form: str | None = None) -> None:
    """Correct what was recorded about the submission in progress. The review form can change as long as there are no scores."""
    sub = _need(paper, *(status for status in STATUSES if status != "preparing"))
    if not clean_text(venue):
        raise ActionError("Name the venue")
    if form is not None and form != sub["form"]:
        if form not in FORMS:
            raise ActionError(f"Unknown review form '{form}'")
        if sub["reviews"] or sub["meta"]:
            raise ActionError("The review form cannot change any more, because there are reviews already")
        sub["form"] = form
    was = venue_label(sub)
    sub.update(venue=clean_text(venue), edition=clean_text(edition), number=clean_text(number), target=clean_text(target),
               url=clean_url(url, "The submission page"), submitted=clean_date(date, sub.get("submitted") or today()))
    now = venue_label(sub)
    add_log(paper, "Submission corrected" + (f": {was} is {now}" if was != now else ""))


def clean_score(field: dict, raw: Any) -> float | int | None:
    """A score typed by the user or read from a file, checked against its scale. None when empty."""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ActionError(f"{field['label']}: '{str(raw)[:20]}' is not a number") from exc
    if not field["min"] <= value <= field["max"]:       # also refuses nan and inf
        raise ActionError(f"{field['label']} must be between {field['min']} and {field['max']}")
    return int(value) if value == int(value) else value


def _clean_scores(form: dict, scores: dict) -> dict:
    values = {field["key"]: clean_score(field, scores.get(field["key"])) for field in form["fields"]}
    return {key: value for key, value in values.items() if value is not None}


def _next_name(sub: dict) -> str:
    """R3 for the third review; the next free one when that name is taken, so that no other review is replaced."""
    taken, number = {r["reviewer"] for r in sub["reviews"]}, len(sub["reviews"]) + 1
    while f"R{number}" in taken:
        number += 1
    return f"R{number}"


def add_review(paper: dict, reviewer: str, scores: dict, file: str = "", date: str | None = None) -> dict:
    """Add a review, or change the given scores of the one from the same reviewer; the rest of it stays. Returns the review."""
    sub = _need(paper, "submitted", "reviews", "rebuttal", "awaiting")
    reviewer = clean_text(reviewer) or _next_name(sub)
    review = {"reviewer": reviewer, "scores": _clean_scores(form_of(sub), scores)}
    if file:
        review["file"] = file
    existing = next((r for r in sub["reviews"] if r["reviewer"] == reviewer), None)
    if existing is not None:
        review["scores"] = {**existing["scores"], **review["scores"]}
        existing.update(review)
        review = existing
    else:
        sub["reviews"].append(review)
    if paper["status"] == "submitted":
        paper["status"] = "reviews"
        sub["reviews_received"] = clean_date(date, today())
        add_log(paper, f"Reviews received from {venue_label(sub)}", sub["reviews_received"])
    return review


def remove_review(paper: dict, reviewer: str) -> None:
    sub = current(paper)
    if sub:
        sub["reviews"] = [r for r in sub["reviews"] if r["reviewer"] != reviewer]


_SCORE_KEYS = {"overall assessment": "overall", "overall evaluation": "score", "overall": "overall", "rating": "rating",
               "score": "score", "recommendation": "overall", "soundness": "soundness", "excitement": "excitement",
               "confidence": "confidence", "presentation": "presentation", "contribution": "contribution",
               "originality": "originality", "significance": "significance", "clarity": "clarity", "quality": "quality",
               "reproducibility": "reproducibility"}
_SCORE_LINE = re.compile(rf"^[\s>*_#-]*({'|'.join(_SCORE_KEYS)})[\s*_]*:[\s*_]*(-?[0-9]+(?:\.[0-9]+)?)", re.I | re.M)
_REVIEWER_FILE = re.compile(r"(?:(?:reviewer|review)[ _-]*|r[ _-]+|r(?=\d))(.+)", re.I)


def parse_review_text(text: str) -> dict[str, float]:
    """Scores found in a saved review (lines like 'Overall Assessment: 3.5 = ...')."""
    scores: dict[str, float] = {}
    for label, value in _SCORE_LINE.findall(text):
        scores.setdefault(_SCORE_KEYS[label.lower()], float(value))
    return scores


def _review_scores(text: str, form: dict) -> dict | None:
    """The scores in a saved review, checked against the form. None when it has no main score, or only one under another name
    that does not fit the scale: that is a review from another venue."""
    scores = parse_review_text(text)
    main = next(f for f in form["fields"] if f["key"] == form["primary"])
    if main["key"] not in scores:
        fitting = [scores[k] for k in ("overall", "rating", "score") if k in scores and main["min"] <= scores[k] <= main["max"]]
        if not fitting:
            return None
        scores[main["key"]] = fitting[0]
    return _clean_scores(form, scores)


def import_reviews(ws: Workspace, paper: dict, directory: str, date: str | None = None) -> int:
    """Read every .md file with score lines in a folder of this computer into the current submission; returns how many.

    The texts are copied into the data folder, but only after every file was read without a problem. The main score is found
    under any of its usual names, and a meta-review in the same folder is not counted as a reviewer.
    """
    sub = _need(paper, "submitted", "reviews", "rebuttal", "awaiting")
    if paper["status"] == "submitted":          # the only case in which it is used; so not an error of the first file
        date = clean_date(date, today())
    folder, form = local_path(directory.strip()), form_of(sub)
    if not directory.strip() or not folder.is_dir():
        raise ActionError(f"{folder} is not a folder on this computer")
    found: dict[str, tuple[dict, str]] = {}
    for path in sorted(folder.glob("*.md")):
        try:
            if not path.is_file() or path.stat().st_size > MAX_RECORD or re.search(r"meta[ _-]?review", path.stem, re.I):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            scores = _review_scores(text, form)
        except OSError as exc:
            raise ActionError(f"{path.name} cannot be read: {exc.strerror or exc}. No review was imported.") from exc
        except ActionError as exc:
            raise ActionError(f"{path.name}: {exc}. No review was imported.") from exc
        if scores is None:
            continue
        match = _REVIEWER_FILE.fullmatch(path.stem)
        reviewer = clean_text(match.group(1) if match else path.stem) or path.stem
        # review_1.md and r1.md are two reviews
        found[next((name for name in (reviewer, path.stem) if name not in found), path.name)] = scores, text
    if not found:
        label = next(f["label"] for f in form["fields"] if f["key"] == form["primary"])
        raise ActionError(f"No .md file with a score line such as “{label}: 4” was found in {folder}")
    reviews = {name: add_review(paper, name, scores, date=date) for name, (scores, _) in found.items()}
    for name, (_, text) in found.items():
        reviews[name]["file"] = write_review(ws, paper, sub, name, text)
    return len(found)


def _tz(value: str) -> str:
    if value not in ("local", "aoe"):
        raise ActionError(f"Unknown time zone choice '{value}' for a deadline")
    return value


def start_rebuttal(paper: dict, due: str | None = None, folder: str = "", tz: str = "local") -> None:
    """Also for a rebuttal in progress, to change its due date and folder. `tz` says when the due date ends: "local" for the
    user's own midnight, "aoe" for the last place on Earth."""
    sub = _need(paper, "reviews", "submitted", "rebuttal")
    sub["rebuttal"] = {**sub["rebuttal"], "due": clean_date(due), "tz": _tz(tz), "dir": clean_text(folder)}
    what = "Rebuttal changed" if paper["status"] == "rebuttal" else "Rebuttal started"
    paper["status"] = "rebuttal"
    add_log(paper, what + (f" (due {nice(sub['rebuttal']['due'])})" if sub["rebuttal"]["due"] else ""))


def rebuttal_sent(paper: dict, date: str | None = None) -> None:
    """Also for a paper that already moved on: then only the date is noted."""
    sub = _need(paper, "rebuttal", "reviews", "awaiting")
    sub["rebuttal"]["sent"] = clean_date(date, today())
    paper["status"] = "awaiting"
    add_log(paper, "Rebuttal sent", sub["rebuttal"]["sent"])


def skip_rebuttal(paper: dict) -> None:
    _need(paper, "reviews", "rebuttal")
    paper["status"] = "awaiting"
    add_log(paper, "Moved to awaiting decision without a rebuttal")


def record_meta(paper: dict, score: Any = None, date: str | None = None, note: str = "") -> None:
    """The meta-review. Its score is on the scale of the form's main score."""
    sub = _need(paper, "reviews", "rebuttal", "awaiting")
    form = form_of(sub)
    field = next(f for f in form["fields"] if f["key"] == form["primary"])
    value = clean_score({**field, "label": "Meta-review score"}, score)
    meta = {**sub["meta"], "date": clean_date(date, today()), "note": clean_text(note)}
    meta.pop("score", None)
    if value is not None:
        meta["score"] = value
    sub["meta"] = meta
    paper["status"] = "awaiting"
    add_log(paper, "Meta-review received" + (f": {value:g}" if value is not None else ""), meta["date"])


def commit(paper: dict, venue: str, date: str | None = None) -> None:
    sub = _need(paper, "reviews", "rebuttal", "awaiting")
    if not clean_text(venue):
        raise ActionError("Name the venue you are committing to")
    sub["commitment"] = {"venue": clean_text(venue), "date": clean_date(date, today())}
    paper["status"] = "awaiting"
    add_log(paper, f"Committed to {clean_text(venue)}", sub["commitment"]["date"])


def decide(ws: Workspace, paper: dict, result: str, date: str | None = None, track: str = "", note: str = "",
           assumed: bool = False) -> None:
    """Record the outcome. Anything but an acceptance starts a new round in Preparing. `assumed` marks one that nobody told us:
    an import knows that a round has ended, because a newer submission followed."""
    sub = _need(paper, "submitted", "reviews", "rebuttal", "awaiting")
    if result not in RESULTS:
        raise ActionError(f"Unknown result '{result}'")
    sub["decision"] = {"result": result, "date": clean_date(date, today()), "track": clean_text(track), "note": clean_text(note)}
    if assumed:
        sub["decision"]["assumed"] = True
    freeze_version(ws, paper, sub)  # before the paper's links move on to the next version
    where = sub["commitment"].get("venue") or venue_label(sub)
    label = RESULTS[result]["label"] + (" (assumed)" if assumed else "")
    if result == "accepted":
        paper["status"] = "accepted"
        track = sub["decision"]["track"]
        add_log(paper, f"Accepted at {where}" + (f" ({track})" if track else ""), sub["decision"]["date"])
    else:
        paper["status"] = "preparing"
        paper["round"] = int(paper.get("round", 1)) + 1
        add_log(paper, f"{label}: {where}. Back to preparing (round {paper['round']})", sub["decision"]["date"])


def mark_published(paper: dict, date: str | None = None) -> None:
    _need(paper, "accepted")
    paper["status"] = "published"
    add_log(paper, "Camera-ready done / published", clean_date(date, today()))


def can_reopen(paper: dict) -> bool:
    sub = last_submission(paper)
    return bool(sub and (sub.get("decision") or {}).get("result"))


def reopen(paper: dict) -> None:
    """Undo the last outcome, e.g. one recorded by mistake. A published paper goes back to accepted first."""
    sub = last_submission(paper)
    if not sub or not can_reopen(paper):
        raise ActionError("There is no recorded outcome to undo")
    if paper["status"] == "published":
        paper["status"] = "accepted"
        add_log(paper, "No longer marked as published")
        return
    was = sub["decision"]["result"]
    sub["decision"] = {}
    if was != "accepted":
        paper["round"] = max(1, int(paper.get("round", 1)) - 1)
    paper["status"] = "awaiting"
    add_log(paper, "Outcome removed; awaiting decision again")


def correct_outcome(paper: dict, sub_id: str, result: str, date: str | None = None, track: str = "", note: str = "") -> None:
    """Change the outcome of an earlier submission, e.g. one that an import had to assume because a newer submission followed.
    The paper is further on, so its status and round stay. For the last submission there is `reopen`."""
    sub = find_submission(paper, sub_id)
    if sub is None or not sub["decision"].get("result"):
        raise ActionError("This submission has no recorded outcome")
    moves = result != sub["decision"]["result"] and "accepted" in (result, sub["decision"]["result"])
    if moves and sub is last_submission(paper):
        raise ActionError("This changes where the paper stands. Undo the last outcome first, then record the right one.")
    if result not in RESULTS:
        raise ActionError(f"Unknown result '{result}'")
    sub["decision"] = {"result": result, "date": clean_date(date, sub["decision"].get("date") or today()),
                       "track": clean_text(track), "note": clean_text(note)}
    add_log(paper, f"Outcome corrected: {venue_label(sub)}, {RESULTS[result]['label']}")


# ---------------------------------------------------------------- the paper's own deadlines
def add_deadline(paper: dict, label: str, date: str, tz: str = "local") -> None:
    """`tz`: "local" when the day ends at the user's midnight, "aoe" when it ends anywhere on Earth."""
    if not clean_text(label):
        raise ActionError("Describe the deadline")
    when = clean_date(date)
    if not when:
        raise ActionError("Give the deadline's date")
    paper["deadlines"].append({"label": clean_text(label), "date": when, "done": False, "tz": _tz(tz)})
    paper["deadlines"].sort(key=lambda d: d["date"])


def _deadline(paper: dict, index: int, label: str | None) -> int:
    """`label` is what the user saw at that place; when the list has changed since, the wrong one must not be touched."""
    if not isinstance(index, int) or not 0 <= index < len(paper["deadlines"]):
        raise ActionError("That deadline is no longer there")
    if label is not None and paper["deadlines"][index]["label"] != label:
        raise ActionError("The deadlines changed since this page was opened. Look at them again and retry.")
    return index


def toggle_deadline(paper: dict, index: int, label: str | None = None) -> None:
    item = paper["deadlines"][_deadline(paper, index, label)]
    item["done"] = not item.get("done")


def remove_deadline(paper: dict, index: int, label: str | None = None) -> None:
    del paper["deadlines"][_deadline(paper, index, label)]
