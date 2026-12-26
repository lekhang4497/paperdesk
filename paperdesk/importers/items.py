"""A printed page as a list of headings, field names and texts, in reading order.

`by_tags` uses the structure that Chrome and Firefox write into a PDF. There a field name is a Strong that is not inside a
paragraph, list, heading, table or quotation: that tells "Rating:" on the page from "**Rating:** 9" in a reviewer's Markdown.
`by_looks` is for a PDF without tags. It has only positions, sizes and bold type, so it can be wrong; printed.py warns then.
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from . import pdftext
from .base import key_of, line
from .pdftext import Document, Leaf, Run

# "17 Nov 2026, 12:00". The browser writes "25 Sept 2026", and leaves the day out at the start of a month.
DATE = re.compile(r"(?:(?P<day>\d{1,2}) )?(?P<month>[A-Z][a-z]{2,8}) (?P<year>(?:19|20)\d\d)(?:, \d{1,2}:\d\d)?")
# The line below the heading of a reply: "Official Review by Reviewer aB3d 17 Nov 2026, 12:00 (modified: 25 Nov 2026, 12:00)"
BYLINE = re.compile(rf"(?P<type>[A-Z][^\n]{{1,70}}?) by (?P<who>\S.{{0,120}}?)\s*(?:\([^)]*\))?\s*{DATE.pattern}"
                    r"(?: \(modified: (?P<modified>[^)]*)\))?")
_MARKDOWN = {"P", "LI", "Lbl", "H1", "H2", "H3", "H4", "H5", "H6", "TD", "TH", "BlockQuote", "Caption", "Link"}
_PARAGRAPHS = {"P", "TR", "H1", "H2", "H3", "H4", "H5", "H6"}
_BUTTONS = {"Form", "Figure", "Artifact"}


@dataclass
class Item:
    """One step through the page: "title", "authors", "heading", "label" (a field name) or "text".

    A text knows its paragraph (`block`, 0 outside Markdown), what stands before it (`lead`, such as "- "), the elements around
    it (`inside`) and the address it links to. For a label, `scope` is the element that the field's value stays in.
    """

    kind: str
    text: str = ""
    block: int = 0
    lead: str = ""
    row: bool = False                   # of a table
    code: bool = False
    formula: bool = False
    url: str = ""
    inside: frozenset[int] = frozenset()
    scope: int | None = None


# ---------------------------------------------------------------- a tagged PDF as a list of items
def by_tags(leaves: list[Leaf]) -> Iterator[Item]:
    marks: dict[int, str] = {}              # list item -> "2.", as drawn; a round bullet is a shape and has no text
    started: set[int] = set()
    merged: Item | None = None              # title, heading or label in progress; they come in several pieces
    owner = 0
    last_cell = (0, 0)
    for leaf in _without_extras(leaves):
        roles = leaf.roles()
        if roles & _BUTTONS:
            continue
        if "Lbl" in roles:
            marks[_innermost(leaf, {"LI"})] = leaf.text.strip().strip("•◦▪")
            continue
        kind, element = _kind(leaf)
        if merged and element != owner:
            yield merged
            merged = None
        inside = frozenset(number for _, number in leaf.path)
        if kind != "text" and not leaf.url:
            if merged:
                merged.text += leaf.text
            else:
                position = next((i for i, (_, number) in enumerate(leaf.path) if number == element), 0)
                merged = Item(kind, leaf.text, element, inside=inside, scope=leaf.path[position - 1][1] if position else None)
                owner = element
            continue
        block = _innermost(leaf, _PARAGRAPHS) or _innermost(leaf, {"LI", "Code", "BlockQuote"})
        entry, lead = _innermost(leaf, {"LI"}), ""
        if entry and entry not in started and leaf.text.strip():
            started.add(entry)
            depth = sum(role == "LI" for role, _ in leaf.path) - 1
            lead = "  " * depth + (marks.get(entry) or "-") + " "
        cell, text = (_innermost(leaf, {"TR"}), _innermost(leaf, {"TD", "TH"})), leaf.text
        if cell[1] and cell[0] == last_cell[0] and cell[1] != last_cell[1]:
            text = f" | {text.strip()}"
        last_cell = cell
        yield Item("text", text, block, lead, block > 0 and block == cell[0], "Code" in roles and not roles & {"P", "LI"},
                   leaf.formula, leaf.url, inside)
    if merged:
        yield merged


def _without_extras(leaves: list[Leaf]) -> list[Leaf]:
    """Firefox puts two things into the tree that Chrome leaves out: the addresses printed after links, in several pieces, and
    the three buttons beside a reply, which end up behind whatever text was drawn before them."""
    links: dict[int, list[Leaf]] = {}
    for leaf in leaves:
        leaf.text = re.sub(r"\s*−\s*[＝=]\s*≡\s*$", "", leaf.text)
        if number := _innermost(leaf, {"Link"}):
            links.setdefault(number, []).append(leaf)
    for parts in links.values():
        found = re.search(r"\s*\((?:/|#|https?:|mailto:)[^)]*\)\s*$", "".join(part.text for part in parts))
        if found:
            keep = found.start()
            for part in parts:
                part.text, keep = part.text[:max(0, keep)], keep - len(part.text)
    return leaves


def _innermost(leaf: Leaf, roles: set[str]) -> int:
    return next((number for role, number in reversed(leaf.path) if role in roles), 0)


def _kind(leaf: Leaf) -> tuple[str, int]:
    """(kind of item, the element that makes it one)"""
    roles = leaf.roles()
    for role, kind in (("H4", "heading"), ("H2", "title"), ("H3", "authors")):
        if role in roles and not roles & {"P", "LI"}:
            return kind, _innermost(leaf, {role})
    if "Strong" in roles and not roles & _MARKDOWN:
        return "label", _innermost(leaf, {"Strong"})
    return "text", 0


# ---------------------------------------------------------------- a PDF without tags as a list of items
@dataclass
class _Line:
    page: int
    y: float
    runs: list[Run]
    urls: list[str]

    @property
    def text(self) -> str:
        return re.sub(r"^[−=≡\s]+(?=\S)", "", line("".join(run.text for run in self.runs)))        # buttons beside a heading

    @property
    def size(self) -> float:
        return max((run.size for run in self.runs if run.text.strip()), default=0.0)


_UI = re.compile(r"[−=＝≡\s]*|Add:.*|Edit|Filter by .*|Search keywords.*|Sort: .*|Download PDF|View More Replies.*|"
                 r".*\| OpenReview")
_FIELD = re.compile(r"summary|strength|weakness|question|comment|limitation|ethic|justif|rebuttal|decision|review|abstract|"
                    r"keyword|tl_?dr|knowledge|polic|conduct|certif|submission_number|previous_url|paper_link|reasons|"
                    r"suggest|typo|rating|recommendation|assessment|confidence|soundness|presentation|contribution|"
                    r"excitement|reproducib|significance|originality|quality|clarity|informativ|novelty|dataset|software|"
                    r"score|merit|expertise")


def _lines(document: Document) -> list[_Line]:
    """The text line by line, without the browser's header and footer. Formulas are drawn last; their height puts them back
    into their line."""
    out: list[_Line] = []
    for number, page in enumerate(document.pages):
        lines: list[_Line] = []
        address = ""
        for run in pdftext.without_margins(page, document.height):
            if not run.text.strip("\0\n"):
                continue
            at = next((x for x in lines if abs(x.y - run.y) <= max(2.0, 0.35 * run.size)), None)
            if address or pdftext.ADDRESS.match(run.text):          # printed after a link: "(/revisions?id=...)"
                address += run.text.strip()
                if ")" in address:
                    if at or lines:
                        (at or lines[-1]).urls.append(address.strip("()"))
                    address = ""
                continue
            if at is None and run.text.strip():
                lines.append(at := _Line(number, run.y, [], []))
            if at:
                at.runs.append(run)
        for entry in lines:
            entry.runs.sort(key=lambda run: run.x)
        out += sorted(lines, key=lambda x: -x.y)
    return out


def by_looks(document: Document) -> Iterator[Item]:
    """By looks: a reply starts at the larger line above a "by ... date" line, a field at a bold name with a colon. When nothing
    is bold, the usual names of fields must do."""
    lines = _lines(document)
    sizes: dict[float, int] = {}
    for entry in lines:
        sizes[round(entry.size, 1)] = sizes.get(round(entry.size, 1), 0) + len(entry.text)
    body = max(sizes, key=lambda size: sizes[size], default=10.0)
    bold = any(run.bold and run.text.strip().endswith(":") for entry in lines for run in entry.runs)
    title = line(re.sub(r"\s*\| OpenReview$", "", document.title))
    yield Item("title", title)
    block, last, headed = 1, None, False            # `headed`: between a reply's heading and its first field
    answered, stage = False, "top"                  # top, title, authors, and body from the line with the date on
    for index, entry in enumerate(lines):
        yield from (Item("text", url=url) for url in entry.urls)
        if answered and entry.text.startswith("About OpenReview"):
            return                                  # the site's footer
        if not entry.text or _UI.fullmatch(entry.text):
            last = None
            continue
        if entry.size > body and _starts_reply(lines, index):
            if not headed:                          # a heading of two lines counts once
                yield Item("heading", entry.text + " ")
            headed, answered, last = True, True, None
            continue
        name, rest = _name_and_value(entry, bold)
        if name and (not answered or _FIELD.search(key_of(name))):
            yield Item("label", name)
            block, last, headed = block + 1, None, False
            if rest:
                yield Item("text", rest + "\n", block)            # printed.unbroken needs to see where a line ends
                last = entry
            continue
        if stage in ("top", "title") and entry.text in title:
            stage = "title"
            continue
        if stage != "body" and not DATE.search(entry.text):
            if stage != "top":                      # above the title is only the site's menu
                stage = "authors"
                yield Item("authors", entry.text + " ")
            continue
        stage = "body"
        if last is None or last.page != entry.page or last.y - entry.y > 1.9 * entry.size:
            block += 1
        yield Item("text", entry.text + "\n", 0 if headed else block)
        last = entry


def _starts_reply(lines: list[_Line], index: int) -> bool:
    """Whether a line is the heading of a reply: larger than the "by ... date" line that follows. A heading can be two lines."""
    size = lines[index].size
    following = [x for x in lines[index + 1:index + 8] if x.text and not _UI.fullmatch(x.text) and x.size < size - 0.1]
    return BYLINE.match(" ".join(x.text for x in following[:5])) is not None


def _name_and_value(entry: _Line, bold: bool) -> tuple[str, str]:
    """("Rating:", "6: marginally above ...") when a line starts with the name of a field."""
    if bold:
        name = ""
        for run in entry.runs:
            if not run.bold and run.text.strip():
                break
            name += run.text
    else:
        found = re.match(r"[A-Z][A-Za-z ,;&/'-]{2,70}:(?=\s|$)", entry.text)
        name = found.group() if found else ""
    name = line(name)
    return (name, entry.text[len(name):].strip()) if name.endswith(":") else ("", "")
