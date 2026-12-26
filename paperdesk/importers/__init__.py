"""Bring submissions, reviews and decisions from OpenReview into the papers.

    imported = load_file("page.pdf", data)      a printed page or a JSON file; notes.py and openreview.py give the same dict
    slug = match_paper(ws, imported)            the paper it belongs to, or None
    plan(ws, imported, slug)                    what `apply` would do; changes nothing
    apply(ws, imported, slug)                   do it; slug None makes a new paper

Modules: openreview.py talks to the site, notes.py reads its JSON, printed.py a printed page (pdftext.py gets the text out of
the PDF, items.py finds headings and fields in it). All of them hand over to base.py, where the normalised import is described;
places.py knows the venues. match.py finds the paper, submission and review, merge.py changes the record, render.py writes the
texts.
"""
from __future__ import annotations

import copy
import json
import math
from typing import Any

from .. import config, store
from ..errors import ActionError
from ..workspace import Workspace
from . import base, match, notes
from .base import ImportProblem
from .match import forums_of
from .merge import Merge

__all__ = ["ImportProblem", "apply", "forums_of", "load_file", "match_paper", "namesake", "plan", "short_name"]
MAX_FILE = 32_000_000
HTML = ("That is the web page itself. OpenReview adds the reviews later, so a saved page does not have them. Print the page "
        "instead and choose “Save as PDF”.")
UNKNOWN = "Upload the page printed as a PDF, or the JSON file. Paperdesk cannot read this file."


def load_file(name: str, data: bytes) -> dict:
    """The normalised import in an uploaded file, a .json or a .pdf. What the file holds counts, not how it is called."""
    if not data.strip():
        raise ImportProblem(f"{name or 'The file'} is empty.")
    if len(data) > MAX_FILE:
        raise ImportProblem(f"{name or 'The file'} is larger than {MAX_FILE // 1_000_000} MB. The printed page of a paper is "
                            "much smaller.")
    if b"%PDF-" in data[:1024]:
        from .printed import from_pdf  # pypdf takes a moment to load, and the app often never needs it

        return from_pdf(data)
    text = _decode(data).strip()
    if text[:1] in ("{", "["):
        try:
            found = json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise ImportProblem("This JSON file is not complete. Open the address again, wait until the page has loaded, and "
                                "save it.") from exc
        out = {**notes.from_notes(found), "source": "openreview-json"}
        count = found.get("count") if isinstance(found, dict) else None
        if isinstance(count, int) and isinstance(found.get("notes"), list) and count > len(found["notes"]):
            out["complete"] = False
            out["warnings"].append(f"This file has {len(found['notes'])} of {count} notes of the page. Use the address on the "
                                   "Import page: it asks for all of them.")
        return out
    raise ImportProblem(HTML if text[:200].lstrip("\ufeff").lower().startswith(("<!doctype html", "<html", "<!--")) else UNKNOWN)


def _decode(data: bytes) -> str:
    """Text of a file that a browser or an editor saved."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    return data.decode("utf-8-sig", errors="replace")


def _checked(imported: dict) -> dict:
    """A copy that can be relied on. The user may have changed title, venue, edition, number, date and scores in the preview, so
    dates are checked and the review form is fitted to the scores again."""
    out = base.complete(imported)
    for key in ("title", "venue", "edition", "number"):
        out[key] = base.line(out[key])
    if not out["venue"]:
        raise ImportProblem("Name the venue")
    if out["form"] not in config.FORMS:
        out["form"] = "generic"
    out["submitted"] = store.clean_date(out["submitted"])
    for item in [*out["reviews"], *([out["meta"]] if out["meta"] else [])]:
        item["scores"] = {k: v for k, v in item["scores"].items() if _is_number(v)}
    out["form_fields"], out["form_primary"] = base.form_for(
        out["form"], out["edition"], [r["scores"] for r in out["reviews"]], out["form_primary"], out["form_fields"])
    return out


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def match_paper(ws: Workspace, imported: dict) -> str | None:
    """The slug of the paper an import belongs to, or None when no paper fits, or more than one. See match.py."""
    imported = base.complete(imported)
    return match.match_paper(ws, imported, short_name(imported["title"]))


def plan(ws: Workspace, imported: dict, slug: str | None) -> dict:
    """What `apply` would do, for the preview:

        slug, submission_id     None when they do not exist yet
        new_paper, new_submission
        changes                 one sentence per change; empty when there is nothing new
        warnings                what will be left alone, and why

    ActionError when the import does not fit this paper, with the same message that `apply` gives.
    """
    imported = _checked(imported)
    paper = store.parse_record("{}", "paper") if slug is None else _load(ws, slug)
    if slug is None:
        paper["title"] = imported["title"]
    merge = Merge(ws, paper, imported, write=False)
    merge.run()
    return {"slug": slug, "submission_id": None if merge.new_submission else merge.sub["id"], "new_paper": slug is None,
            "new_submission": merge.new_submission, "changes": merge.changes, "warnings": merge.warnings}


def _load(ws: Workspace, slug: str) -> dict:
    try:
        return store.load(ws, slug, fresh=True)
    except KeyError as exc:
        raise ActionError("That paper is no longer in Paperdesk. Choose another one, or import as a new paper.") from exc


def short_name(title: str) -> str:
    """What a new paper is called unless the user types something else: 'Lantern' for 'Lantern: Small Lights for Reading', else
    the first words."""
    head, colon, _ = title.partition(":")
    if colon and 0 < len(head.strip()) <= 30:
        return head.strip()
    return " ".join(title.split()[:4]).rstrip(".,;:") or "Imported paper"


def namesake(ws: Workspace, title: str) -> str:
    """A warning when a new paper would be called like one that is there already, or ''. `match_paper` did not find it, so only
    the user knows whether it is the same paper."""
    name = short_name(title)
    same = [paper for paper in store.load_all(ws) if paper["name"].casefold() == name.casefold()]
    if not same:
        return ""
    return f"You already have a paper called {name}{', with another title' if all(p['title'] for p in same) else ''}."


def apply(ws: Workspace, imported: dict, slug: str | None, *, name: str | None = None, areas: list[str] | None = None) -> str:
    """Write the import into a paper, or into a new one called `name` when `slug` is None, and return the slug. Importing the
    same data again changes nothing."""
    imported = _checked(imported)
    with ws.lock():
        plan(ws, imported, slug)                # refuses before anything is written
        if slug is None:
            created = store.create(ws, None, name or short_name(imported["title"]), imported["title"], areas)["slug"]
            try:
                return _merge(ws, imported, created)
            except Exception:
                store.delete(ws, created)       # no empty paper is left behind
                raise
        return _merge(ws, imported, slug)


def _merge(ws: Workspace, imported: dict, slug: str) -> str:
    with store.edit(ws, slug, "Imported from OpenReview") as paper:
        before = copy.deepcopy(paper)
        merge = Merge(ws, paper, imported, write=True)
        merge.run()
        name, only_files = paper["name"], merge.wrote and paper == before
    if only_files:                              # `edit` announces changes of the record only
        ws.changed(f"{name}: Review texts imported from OpenReview")
    return slug
