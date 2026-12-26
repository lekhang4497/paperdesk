"""OpenReview's JSON (notes) -> the normalised import of base.py.

A note of API 2 looks like this; the submission is the note whose id is the forum's:

    {"id": "abc", "forum": "abc", "domain": "ICLR.cc/2027/Conference", "number": 7,
     "invitations": ["ICLR.cc/2027/Conference/-/Submission", ...],          the first one says what the note is
     "signatures": ["ICLR.cc/2027/Conference/Submission7/Authors"], "cdate": 1759000000000, "tmdate": ..., "ddate": deleted
     "content": {"title": {"value": "..."}, "rating": {"value": 6}}, "details": {"presentation": [...]}}

API 1 (venues before 2024) has one `invitation` and plain content values; `as_v2` gives those notes the same shape.

Every venue names its stages and fields as it likes. Its group says which name means what (review_rating, accept_decision_options,
...); without the group the usual names are tried. The API leaves out what the user may not read, so nothing is checked here.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

from . import places
from .base import MADE_TITLE, NOTE_ID, Field, ImportProblem, Page, Reply, build, clean, day, key_of, line, pretty

SKIP = {"title", "authors", "authorids", "venue", "venueid", "paperhash", "pdf", "html"}
NOT_SIGNED_IN = ("OpenReview did not give out the notes, because you were not signed in. Sign in at openreview.net, paste the "
                 "address into a new tab again and save that page.")


def as_v2(note: dict) -> dict:
    """An API 1 note in the shape of API 2."""
    content = note.get("content") if isinstance(note.get("content"), dict) else {}
    return {**note, "invitations": [str(note.get("invitation") or "")], "content": {k: {"value": v} for k, v in content.items()}}


def settings_of(group: Any) -> dict:
    """The venue group's settings as {name: value}: from the API's answer, from a group, or already in that form."""
    if not isinstance(group, dict):
        return {}
    if isinstance(group.get("groups"), list):
        group = group["groups"][0] if group["groups"] and isinstance(group["groups"][0], dict) else {}
    content = group["content"] if isinstance(group.get("content"), dict) else group
    return {k: v["value"] if isinstance(v, dict) and "value" in v else v for k, v in content.items()}


def notes_in(data: Any) -> list[dict]:
    """The notes in a saved answer: {"notes": [...]}, a plain list, or one submission with its replies in `details`.
    ImportProblem when it is something else, such as OpenReview's error message."""
    if isinstance(data, dict) and "notes" not in data:
        if data.get("status") in (401, 403) or data.get("name") in ("ChallengeRequiredError", "ForbiddenError"):
            raise ImportProblem(NOT_SIGNED_IN)
        if "id" not in data:
            raise ImportProblem("This JSON file does not come from an OpenReview page. The Import page explains how to get the "
                                "right file.")
    notes = data["notes"] if isinstance(data, dict) and "notes" in data else data if isinstance(data, list) else [data]
    out = [note for note in notes if _is_note(note)] if isinstance(notes, list) else []
    if not out:
        raise ImportProblem("The file has no notes. Check that the link was the one of your paper, and that you are signed in to "
                            "OpenReview with the account that submitted it.")
    for note in list(out):
        details = note.get("details") if isinstance(note.get("details"), dict) else {}
        replies = details.get("replies") or details.get("directReplies")
        out += [reply for reply in replies if _is_note(reply)] if isinstance(replies, list) else []
    return list({note["id"]: note for note in reversed(out)}.values())[::-1]


def _is_note(note: Any) -> bool:
    return isinstance(note, dict) and isinstance(note.get("id"), str) and NOTE_ID.fullmatch(note["id"]) is not None


def from_notes(notes: list, venue_group: dict | None = None, api: int = 2) -> dict:
    """The normalised import for the notes of one forum. `venue_group` is the venue's group or its settings, None when unknown.

    `api` is the version the notes come from; a note that has the other version's shape is recognised anyway.
    """
    notes = [dict(n) if "invitations" in n else as_v2(n) for n in notes_in(notes)]
    for note in notes:
        if not isinstance(note.get("content"), dict):
            note["content"] = {}
        if not isinstance(note["invitations"], list) or not note["invitations"]:
            note["invitations"] = [""]
    root = _submission(notes)
    names = settings_of(venue_group)
    domain = line(root.get("domain") or str(root["invitations"][0]).split("/-/")[0])
    place = places.from_domain(domain, names, line(_value(root, "venue")))
    page = Page(source="openreview-api", place=place, title=_text(_value(root, "title")), fields=_fields(root), names=names,
                replies=[_reply(n) for n in notes if n is not root and not n.get("ddate")], authors=_authors(root),
                signers=_signers(root), forum=root["id"], domain=domain, number=_number(root),
                submitted=day_of(root, "cdate", "tcdate"), state=_state(root, domain, names))
    return build(page)


def _submission(notes: list[dict]) -> dict:
    roots = [n for n in notes if n["id"] == n.get("forum")]
    if len(roots) > 1:
        raise ImportProblem("This file has several papers. Open the page of one paper and save its notes.")
    if not roots:
        raise ImportProblem("The submission itself is missing from the notes. Use the address shown on the Import page: it asks "
                            "for everything on the page of your paper.")
    return roots[0]


# ---------------------------------------------------------------- one note
def _value(note: dict, name: str) -> Any:
    item = note["content"].get(name)
    return item.get("value") if isinstance(item, dict) else None


def _text(value: Any) -> str:
    """What the page would show for a value."""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        return f"{value:g}"
    if isinstance(value, list):
        parts = [str(v.get("fullname") or "") if isinstance(v, dict) else str(v) for v in value]
        return clean(", ".join(p for p in parts if p))
    if isinstance(value, dict):
        return ""
    text = clean(value)
    return "(a file on OpenReview)" if text.startswith(("/attachment/", "/pdf/")) else text


def _fields(note: dict) -> list[Field]:
    """The note's fields in the order of the page. `details.presentation` has that order and the words for a choice, such as
    "3 = Findings: ..." where the note itself only has 3."""
    details = note.get("details") if isinstance(note.get("details"), dict) else {}
    given = details.get("presentation") if isinstance(details.get("presentation"), list) else []
    shown = {p["name"]: p for p in given if isinstance(p, dict) and isinstance(p.get("name"), str)}
    out = []
    for name in dict.fromkeys([*shown, *note["content"]]):
        value = _value(note, name)
        if name in SKIP or name.startswith("_") or value in (None, "", []):
            continue
        words = shown.get(name, {}).get("description")
        words = " ".join(str(w) for w in words if w) if isinstance(words, list) else words
        out.append(Field(key_of(name), line(shown.get(name, {}).get("fieldName")) or pretty(name), _text(words) or _text(value),
                         value if isinstance(value, (int, float)) and not isinstance(value, bool) else None))
    return out


def _reply(note: dict) -> Reply:
    kind = line(str(note["invitations"][0]).split("/-/")[-1].replace("_", " "))
    title = line(_value(note, "title"))
    title = "" if MADE_TITLE.match(title) else title
    return Reply(type=kind, who=signature(note), fields=_fields(note), id=note["id"], title=title,
                 replyto=note["replyto"] if isinstance(note.get("replyto"), str) else None, date=day_of(note, "cdate", "tcdate"),
                 modified=day_of(note, "mdate", "tmdate"))


def signature(note: dict) -> str:
    """Who wrote a note, as the page shows it: 'Reviewer aB3d', 'Area Chair 9kLm', 'Authors', or a person's name."""
    signatures = note.get("signatures") if isinstance(note.get("signatures"), list) else []
    return line(", ".join(person(str(s)) if str(s).startswith("~") else str(s).rsplit("/", 1)[-1].replace("_", " ")
                          for s in signatures))


def person(profile: str) -> str:
    """'~Ada_Example1' -> 'Ada Example'"""
    return " ".join(re.sub(r"[_\d]+", " ", profile.lstrip("~")).split())


def _authors(root: dict) -> list[str]:
    value = _value(root, "authors")
    names = [v.get("fullname") if isinstance(v, dict) else v for v in value] if isinstance(value, list) else []
    return [line(n) for n in names if isinstance(n, str) and n.strip() and n != "Anonymous"]


def _signers(root: dict) -> list[str]:
    """The authors' names as they appear under a note that somebody signed as a person, not as "Authors"."""
    ids = _value(root, "authorids")
    ids = list(ids) if isinstance(ids, list) else []
    written = _value(root, "authors")
    ids += [a.get("username") for a in written if isinstance(a, dict)] if isinstance(written, list) else []
    return [person(i) for i in ids if isinstance(i, str) and i.startswith("~")]


def _number(root: dict) -> str:
    return str(root["number"]) if isinstance(root.get("number"), int) else ""


def day_of(note: dict, *keys: str) -> str | None:
    """The date of a time stamp (milliseconds) in this computer's time zone, as the page shows it in the browser."""
    for key in keys:
        stamp = note.get(key)
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
            try:
                return day(dt.datetime.fromtimestamp(stamp / 1000, dt.UTC).astimezone())
            except (OverflowError, OSError, ValueError):
                continue
    return None


def _state(root: dict, domain: str, names: dict) -> dict | None:
    """The outcome that OpenReview keeps in the submission's venue id, for venues that show no decision note."""
    venue_id = _value(root, "venueid")
    if not isinstance(venue_id, str) or not venue_id:
        return None
    ends = (("withdrawn_venue_id", "Withdrawn_Submission", "withdrawn"), ("rejected_venue_id", "Rejected_Submission", "rejected"),
            ("desk_rejected_venue_id", "Desk_Rejected_Submission", "desk-rejected"))
    for setting, end, result in ends:
        if venue_id in (names.get(setting), f"{domain}/{end}"):
            return {"result": result, "track": "", "date": day_of(root, "mdate", "tmdate")}
    if venue_id != domain:
        return None
    words = re.search(r"\b(oral|spotlight|poster|findings|highlight)\b", str(_value(root, "venue") or ""), re.I)
    track = words.group(1).capitalize() if words else ""
    return {"result": "accepted", "track": track, "date": day_of(root, "pdate", "mdate", "tmdate")}


def join(reviewed: dict, committed: dict) -> dict:
    """One import from an ARR submission and its commitment to a venue, which has a page of its own: the reviews come from the
    first and the decision from the second."""
    thread = sorted([*reviewed["thread"], *committed["thread"]], key=lambda t: t["date"] or "")
    return {**reviewed, "commitment": committed["commitment"], "decision": committed["decision"], "thread": thread,
            "warnings": list(dict.fromkeys(reviewed["warnings"] + committed["warnings"]))}
