"""Which venue, edition and review form an OpenReview page belongs to.

Three sources, best first: the venue id that every note of API 2 carries ("ICLR.cc/2027/Conference"), the venue group's own
subtitle ("KITE 2027"), and the line of text a page shows ("ICLR 2027 Conference Submission"), which is all a printed page has.
"""
from __future__ import annotations

import re
from typing import NamedTuple


class Place(NamedTuple):
    venue: str          # "ICLR"
    edition: str        # "2027", "October 2026" for an ARR cycle, "2027 Position Paper Track"; "" for a journal
    form: str           # key of config.FORMS


# lower-case name in a venue id -> (how Paperdesk spells it, review form)
KNOWN = {
    "iclr": ("ICLR", "iclr"), "neurips": ("NeurIPS", "neurips"), "nips": ("NeurIPS", "neurips"), "icml": ("ICML", "icml"),
    "aaai": ("AAAI", "aaai"), "colm": ("COLM", "colm"),
    **{name.lower(): (name, "arr") for name in ("ACL", "EMNLP", "NAACL", "EACL", "AACL", "IJCNLP", "COLING")},
}
ARR_ONLY_SINCE = 2024           # before that the ACL venues had reviews and forms of their own
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
          "December")
YEAR = re.compile(r"(?:19|20)\d\d")
ARR = re.compile(rf"\bARR\W+(?:(\d{{4}})\W+({'|'.join(MONTHS)})|({'|'.join(MONTHS)})\W+(\d{{4}}))\b", re.I)
# What follows the venue's name in the text of a page: the state of the paper, not part of the name.
STATE = re.compile(r"\s*\b(?:(?:Withdrawn|Rejected|Desk Rejected) )?Submission\d*$|\s*\b(?:oral|poster|spotlight|regular)$",
                   re.I)


def from_domain(domain: str, group: dict | None = None, text: str = "") -> Place:
    """The place for a venue id. `group` holds the venue group's settings, `text` the page's venue line; both may be empty."""
    if arr := ARR.search(domain.replace("/", " ")):
        return _arr(arr)
    parts = [p for p in domain.split("/") if p]
    at = next((i for i, part in enumerate(parts) if YEAR.fullmatch(part)), None)
    if at:
        name = re.sub(r"\.\w{2,4}$", "", parts[at - 1])             # NeurIPS.cc, AAAI.org
        track = [p.replace("_", " ") for p in parts[at + 1:] if p not in ("Conference", "Main_Conference")]
        workshop = track[:1] == ["Workshop"]
        named = None if workshop or _known(name) else _named(group, text)       # "KiteConf.org/2027" calls itself "KITE 2027"
        return named or _place(name, parts[at], " ".join(track))
    return _named(group, text) or Place(domain.replace("_", " ").replace("/", " ").strip(), "", "generic")


def from_text(text: str) -> Place | None:
    """The place in a line such as "ACL ARR 2026 October Submission", "Submitted to ICLR 2026" or "NeurIPS 2025 poster"."""
    text = " ".join(text.split())
    if arr := ARR.search(text):
        return _arr(arr)
    text = STATE.sub("", re.sub(r"^(?:Submitted to|Accepted (?:at|to|by))\s+", "", text, flags=re.I))
    found = re.fullmatch(rf"(.*?)[\s-]*(?:({YEAR.pattern})|(?<=-)(\d\d))(?:\W+(.*))?", text)       # also "AAAI-27"
    if not found or not found.group(1).strip(" -,"):
        return Place(text, "", "generic") if text.upper() == "TMLR" else None
    name = found.group(1).strip(" -,")
    track = re.sub(r"^(?:Main )?Conference\b\s*", "", found.group(4) or "").strip(" -,")
    return _place(name, found.group(2) or f"20{found.group(3)}", track)


def _arr(found: re.Match) -> Place:
    year, month = found.group(1) or found.group(4), found.group(2) or found.group(3)
    return Place("ARR", f"{month.capitalize()} {year}", "arr")


def _known(name: str) -> tuple[str, str] | None:
    """(spelling, form) of a venue of the table. Joint conferences count by their first known part: AACL-IJCNLP."""
    if name.lower() in KNOWN:
        return KNOWN[name.lower()]
    form = next((KNOWN[part][1] for part in re.split(r"[^a-z]+", name.lower()) if part in KNOWN), None)
    return (name, form) if form else None


def _place(name: str, year: str, track: str) -> Place:
    spelled, form = _known(name) or (name.replace("_", " "), "generic")
    if form == "arr" and int(year) < ARR_ONLY_SINCE:
        form = "generic"
    if "workshop" in track.lower():
        return Place(f"{spelled} {track}", year, "generic")
    return Place(spelled, f"{year} {track}".strip(), form)


def _named(group: dict | None, text: str) -> Place | None:
    """From the venue's own subtitle or title, or from the text of the page."""
    for line in ((group or {}).get("subtitle"), text, (group or {}).get("title")):
        found = from_text(line) if isinstance(line, str) and line.strip() else None
        if found:
            return found
    title = (group or {}).get("subtitle") or (group or {}).get("title")
    return Place(" ".join(title.split()), "", "generic") if isinstance(title, str) and title.strip() else None
