"""Which paper, submission and review an import is about. One rule for every way in: the id when both sides have one, else the
names. So a review that came from a PDF without an id is found again when the API delivers it with one."""
from __future__ import annotations

import datetime as dt
import re
import unicodedata
from typing import Any

from .. import store
from ..workspace import Workspace
from .base import forum_in
from .places import MONTHS


def fold(text: Any) -> str:
    """Letters and digits only, in lower case and without accents, to compare names and titles."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(text or "")).casefold() if c.isalnum())


def days_apart(one: Any, two: Any) -> int | None:
    """Days from `two` to `one`; None when one of them is no date."""
    try:
        return (dt.date.fromisoformat(str(one or "")[:10]) - dt.date.fromisoformat(str(two or "")[:10])).days
    except ValueError:
        return None


# ---------------------------------------------------------------- submissions
def forums_of(sub: dict) -> set[str]:
    """The OpenReview pages of a submission: its own, and the one of its commitment to a venue."""
    return {found for url in (sub.get("url"), (sub.get("commitment") or {}).get("url")) if (found := forum_in(url))}


def pages_of(imported: dict) -> set[str]:
    """The pages an import has something to say about."""
    return {imported["forum"], imported["reviewed_in"], (imported["commitment"] or {}).get("forum")} - {None}


def _place(venue: str, edition: str) -> tuple[str, str, str, str]:
    """(name, year, month, rest), so that "ICLR 2027" and "ICLR" + "2027", or "ACL ARR 2026 Oct" and "ARR" + "October 2026",
    agree."""
    text = re.sub(r"\bACL (?:Rolling Review|ARR)\b", "ARR", f"{venue} {edition}", flags=re.I)
    year = re.search(r"\b(?:19|20)\d\d\b", text)
    text = text.replace(year.group(), " ") if year else text
    month = next((m for m in MONTHS if re.search(rf"\b{m[:3]}(?:{m[3:]}|t)?\b", text, re.I)), "") if "ARR" in text.upper() else ""
    text = re.sub(rf"\b{month[:3]}[a-z]*\b", " ", text, flags=re.I) if month else text
    words = [w for w in re.split(r"[^\w&]+", text) if w and w.lower() not in ("conference", "main")]
    return fold(words[0]) if words else "", year.group() if year else "", month, fold(" ".join(words[1:]))


def _has_year(sub: dict) -> bool:
    return bool(_place(sub["venue"], sub["edition"])[1])


def same_place(sub: dict, imported: dict) -> bool:
    """Whether venue, edition and number agree, as far as both have them."""
    one, two = _place(sub["venue"], sub["edition"]), _place(imported["venue"], imported["edition"])
    if one[0] != two[0] or any(a and b and a != b for a, b in zip(one[1:], two[1:], strict=True)):
        return False
    numbers = [re.sub(r"\D", "", str(x or "")) for x in (sub["number"], imported["number"])]
    return not all(numbers) or numbers[0] == numbers[1]


def _same_cycle(sub: dict, imported: dict) -> bool:
    """An ARR submission that the user recorded under the name of the venue it aims at, such as "ACL 2027"."""
    apart = days_apart(sub.get("submitted"), imported["submitted"])
    return sub["form"] == "arr" == imported["form"] and apart is not None and abs(apart) <= 3


def find_submission(paper: dict, imported: dict) -> dict | None:
    """The submission of this paper that the import is about, or None when it is a new one."""
    latest_first = paper["submissions"][::-1]
    known = next((s for s in latest_first if pages_of(imported) & forums_of(s)), None)
    if known is not None:
        return known
    if imported["reviewed_in"]:                 # a commitment: the ARR submission of this paper that can have been committed
        target = fold(imported["commitment"]["venue"])
        return next((s for s in latest_first if s["form"] == "arr" and not s["commitment"].get("url")
                     and fold(s["commitment"].get("venue")) in ("", target)), None)
    # Typed in by hand, so without a link. One that links to another page is another submission.
    typed = [s for s in latest_first if not (imported["forum"] and forums_of(s))]
    return next((s for s in typed if same_place(s, imported) and (_has_year(s) or s is latest_first[0])),
                next((s for s in typed if _same_cycle(s, imported)), None))


def match_paper(ws: Workspace, imported: dict, name: str) -> str | None:
    """The paper an import belongs to: by the id of the page, then by venue, edition and number, then by the earlier
    submission that an ARR resubmission names, then by the title, then by the short name `name` of a paper that has neither title
    nor submission yet. None when no paper fits, or more than one."""
    title = fold(imported["title"])

    def by_number(sub: dict) -> bool:
        linked = imported["forum"] and forums_of(sub)
        return bool(imported["number"] and sub["number"] and _has_year(sub) and same_place(sub, imported) and not linked)

    tests = (lambda p: any(pages_of(imported) & forums_of(s) for s in p["submissions"]),
             lambda p: any(map(by_number, p["submissions"])),
             lambda p: any(imported["previous"] in forums_of(s) for s in p["submissions"]),
             lambda p: bool(title) and title in (fold(p["title"]), fold(p["name"])),
             lambda p: bool(title) and not p["title"] and fold(p["name"]) == fold(name)
             and (not p["submissions"] or find_submission(p, imported) is not None))
    papers = store.load_all(ws)
    for test in tests:
        found = [p["slug"] for p in papers if test(p)]
        if found:
            return found[0] if len(found) == 1 else None
    return None


# ---------------------------------------------------------------- reviews
def same_review(review: dict, others: list[dict]) -> dict | None:
    """The one of `others` that is this review. Two ids that differ are two reviews, whatever the names are."""
    known = next((o for o in others if review["id"] and review["id"] == o.get("id")), None)
    if known is not None:
        return known
    open_to_name = [o for o in others if not (review["id"] and o.get("id"))]
    return next((o for o in open_to_name if o["reviewer"] == review["reviewer"]),
                next((o for o in open_to_name if _person(o["reviewer"]) == _person(review["reviewer"])), None))


def _person(name: str) -> str:
    """'Reviewer aB3d', 'ab3d' and 'aB3d.' are one person."""
    return fold(re.sub(r"^\s*(?:reviewer|program committee)\b", "", name, flags=re.I))


def is_position(name: str) -> bool:
    """R1, Reviewer 2, #3: names that count instead of naming."""
    return re.fullmatch(r"\s*(?:reviewer|review|rev|r)?[\s#._-]*\d{1,2}\.?\s*", name, re.I) is not None


def _distance(one: dict, two: dict) -> tuple[int, float]:
    """How far two sets of scores are apart: how many differ, then by how much. Nothing in common is farthest."""
    shared = [key for key in one if key in two]
    return sum(one[k] != two[k] for k in shared) + (0 if shared else 99), sum(abs(one[k] - two[k]) for k in shared)


def pair_reviews(reviews: list[dict], recorded: list[dict]) -> list[tuple[dict, dict | None]]:
    """Every imported review with the recorded one that it is, or None for a new one.

    Reviews that the user recorded as R1, R2, ... are given to the imported ones that are left, the closest scores first: the
    order on the page depends on how the user sorted it, and a reviewer may have changed a score since.
    """
    pairs: list[tuple[dict, dict | None]] = []
    free = list(recorded)
    for review in reviews:
        known = same_review(review, free)
        free = [r for r in free if r is not known]
        pairs.append((review, known))
    counted = [r for r in free if not r.get("id") and is_position(r["reviewer"])]
    while counted and (left := [i for i, (_, known) in enumerate(pairs) if known is None]):
        index, best = min(((i, r) for i in left for r in counted),
                          key=lambda pair: _distance(pairs[pair[0]][0]["scores"], pair[1]["scores"]))
        pairs[index] = (pairs[index][0], best)
        counted = [r for r in counted if r is not best]
    return pairs
