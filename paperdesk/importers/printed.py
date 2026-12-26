"""A page of OpenReview, printed to a PDF by the browser -> the normalised import of base.py.

What a printed page looks like, from top to bottom, in the names of the PDF's own structure:

    H2 title, H3 authors, a line with date, venue and readers, then the fields: Strong "Abstract:" and its value
    "7 / 7 replies shown"
    per reply   three buttons, H4 title, a line "Official Review by Reviewer aB3d 17 Nov 2026, 12:00 (modified: ...) <readers>
                Revisions", the fields, "Add:" and buttons; replies to a reply follow inside it

items.py turns the PDF into a list of headings, field names and texts; this module finds the submission and the replies in it.
A reviewer's Markdown may contain headings as well, so a reply starts at a heading that is followed by such a "by ... date"
line, and the value of a field is what follows its name inside the same element.

Note ids are only in the page when a note was edited ("Revisions" links to it), so an id may be missing.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from . import pdftext, places
from .base import MADE_TITLE, NOTE_ID, Field, ImportProblem, Page, Reply, build, clean, day, forum_in, key_of, line
from .items import BYLINE, DATE, Item, by_looks, by_tags
from .pdftext import Document

_FOLDED = re.compile(r"(?P<type>.{2,120}?) • by (?P<who>\S.{0,120})")
_SHOWN = re.compile(r"(\d+) / (\d+) repl(?:y|ies) shown")
MATH = ("A PDF does not keep formulas well. They are marked with [formula: ...] in the texts; look them up on OpenReview when "
        "they matter, or import the JSON instead.")
FIREFOX = ("Firefox does not mark formulas in a PDF, so they can turn up as loose letters in the texts. Compare a text that has "
           "some with OpenReview, or import the JSON instead.")
NO_TAGS = ("This PDF has no structure, so the fields were found by their looks. Compare the scores with OpenReview. Printing "
           "from Chrome or Firefox with “Save as PDF” gives a better file.")
NO_PAGE = ("This PDF is not a page of OpenReview. Open the page of your paper on openreview.net (the one with the reviews), "
           "print it from the browser and choose “Save as PDF”.")
NO_VENUE = ("This PDF does not say which venue it is from. Print the page of your paper on openreview.net, from its title to the "
            "last reply.")


@dataclass
class Part:
    """The submission at the top of the page, or one reply."""

    heading: str = ""
    byline: re.Match | None = None
    before: list[Item] = field(default_factory=list)            # what stands before the first field
    fields: list[tuple[str, list[Item]]] = field(default_factory=list)


def from_pdf(data: bytes) -> dict:
    """ImportProblem when the PDF is not a page of OpenReview."""
    document = pdftext.read(data)
    items, warnings = list(by_tags(document.leaves)), []
    parts, folded = _split(items)
    if len(parts) == 1 and not parts[0].fields:
        items, warnings = list(by_looks(document)), [NO_TAGS]
        parts, folded = _split(items)
    page = _submission(document, parts[0])
    if page is None:
        raise ImportProblem(NO_VENUE if len(parts) > 1 else NO_PAGE)
    replies = [_reply(part) for part in parts[1:]]
    page.replies, page.number = replies, page.number or _number_in(parts[1:])
    whole = " ".join("".join(i.text for i in items).split())
    page.complete, incomplete = _is_complete(whole, len(replies), folded)
    math = [MATH] if any(i.formula for part in parts for _, value in part.fields for i in value) else []
    if "Firefox" in document.creator:
        math = [FIREFOX]
    imported = build(page)
    without = [r["reviewer"] for r in imported["reviews"] if not r["scores"]]
    if without and len(without) < len(imported["reviews"]):
        incomplete.append(f"No scores were found in the review by {', '.join(without)}. The page may be cut off there: click ≡ "
                          "(expand all) above the replies and print it again.")
    imported["warnings"] = [*warnings, *incomplete, *math, *imported["warnings"]]
    imported["fetched"] = document.created or imported["fetched"]
    return imported


# ---------------------------------------------------------------- items -> submission and replies
def _split(items: list[Item]) -> tuple[list[Part], int]:
    """(the submission and then every reply, how many replies were folded)"""
    parts, folded = [Part()], 0
    value: list[Item] | None = None
    scope: int | None = None
    for index, item in enumerate(items):
        if item.kind == "heading":
            byline = BYLINE.match(_following(items, index))
            if byline or _FOLDED.fullmatch(line(item.text)):
                value = None
                if byline:
                    parts.append(Part(item.text, byline))
                else:
                    folded += 1
                continue
        if item.kind == "label":
            value, scope = [], item.scope
            parts[-1].fields.append((line(item.text).rstrip(": "), value))
        elif value is None:
            parts[-1].before.append(item)
        elif scope is None or scope in item.inside:
            # After a paragraph only the page's own words are outside of one, such as "Add:".
            if item.block or item.url or (item.text.strip() != "Add:" and not any(i.block for i in value)):
                value.append(item)
    return parts, folded


def _following(items: list[Item], index: int) -> str:
    """The text between a heading and the next heading or field, where a reply says what it is and who wrote it."""
    out = ""
    for item in items[index + 1:index + 40]:
        if item.kind != "text" or (item.block and item.inside) or len(out) > 600:
            break
        out += item.text
    return line(out)


_BROKEN = re.compile(r"(?<=[^\s\-–—])([-–—])[ \t]*\n\s*(?=\S)(?!(?:and|or|to|nor)\b(?!-))"       # not in "short- and long-term"
                     r"|(?<=\S)\n\s*(?=—\S)|(?<=\?)\n\s*(?=\w+=)")                           # before a dash; in a link


def unbroken(text: str) -> str:
    """Take out the line breaks that the browser made inside a word or a link. A PDF only has the lines as they are drawn."""
    return _BROKEN.sub(lambda m: m.group(1) or "", text)


def _compose(items: list[Item]) -> str:
    """The value of a field as text: one line per paragraph, "- " and "1. " before list items, "a | b" for the row of a table,
    code as it is."""
    blocks: list[list[Item]] = []
    for item in items:
        if not item.text:
            continue
        if blocks and blocks[-1][0].block == item.block and not item.lead:
            blocks[-1].append(item)
        else:
            blocks.append([item])
    out, tight = "", False
    for block in blocks:
        text = "".join(f" [formula: {i.text}] " if i.formula else i.text for i in block)
        text = clean(text) if block[0].code else line(re.sub(r"\] ([.,;:)?!])", r"]\1", unbroken(text)))
        if not text:
            continue
        was_tight, tight = tight, bool(block[0].lead or block[0].row)
        out += ("\n" if tight and was_tight else "\n\n") + block[0].lead + text
    return clean(out)


# ---------------------------------------------------------------- the pieces of the import
def _fields(part: Part) -> list[Field]:
    return [Field(key_of(name), name, _compose(value)) for name, value in part.fields if name]


def _date(found: re.Match | None) -> str | None:
    """'2026-11-17' for '17 Nov 2026, 12:00'. The browser writes 'Sept' and leaves the day out at the start of a month."""
    if not found:
        return None
    month = "jan feb mar apr may jun jul aug sep oct nov dec".find(found["month"][:3].lower()) // 4 + 1
    try:
        return day(dt.date(int(found["year"]), month, int(found["day"] or 1))) if month else None
    except ValueError:
        return None


def _reply(part: Part) -> Reply:
    byline = part.byline
    assert byline is not None
    when, title = _date(byline), line(part.heading)
    return Reply(type=line(byline["type"]), who=line(byline["who"]), fields=_fields(part), id=_note_id(part.before), date=when,
                 modified=_date(DATE.search(byline["modified"] or "")) or when, title="" if MADE_TITLE.match(title) else title)


def _note_id(items: list[Item], *pages: str) -> str | None:
    """The id in the link to a note's revisions (or to another page of the site)."""
    for item in items:
        found = re.search(rf"/(?:{'|'.join(pages or ('revisions',))})\?id=([A-Za-z0-9_-]+)", re.sub(r"\s", "", item.url))
        if found and NOTE_ID.fullmatch(found.group(1)):
            return found.group(1)
    return None


def _number_in(replies: list[Part]) -> str:
    """'1234' from headings like "Official Review of Submission1234 by ..."."""
    return next((found.group(1) for part in replies if (found := re.search(r"\b(?:Submission|Paper)(\d+)\b", part.heading))), "")


_STATES = ((r"Desk Rejected Submission", "desk-rejected"), (r"Withdrawn Submission", "withdrawn"),
           (r"Rejected Submission|^Submitted to\b", "rejected"), (r"\b(oral|poster|spotlight|main|findings)$", "accepted"))
_VENUE_LINK = re.compile(r"/group\?id=(?!OpenReview)([^#&\s]+?)(?:/(?:Authors|Reviewers|Program_Committee))?(?=[#&\s]|$)")


def _submission(document: Document, part: Part) -> Page | None:
    """The page without its replies; None when nothing says which venue it is from."""
    at = next((n for n, i in enumerate(part.before) if i.kind == "title"), -1)      # above it is only the site's menu
    title = line(unbroken(part.before[at].text) if at >= 0 else "") or document.title
    texts = [line(i.text) for i in part.before[at + 1:] if i.kind == "text" and i.text.strip()]
    head = " ".join(texts)
    dates = re.search(rf"(?P<published>Published: )?{DATE.pattern}(?:,? \(?(?:Last )?[Mm]odified: (?P<modified>[^)]*)\)?)?", head)
    group = next((found.group(1) for i in part.before if (found := _VENUE_LINK.search(i.url))), "")
    # The venue line has an element of its own in a tagged PDF; in the others it stands between the date and the readers.
    rest = head[dates.end():] if dates else head
    cut = re.match(r"\W*(.*?(?:Submission\d*|oral|poster|spotlight|Main|Findings)\b)", rest)
    known = [t for t in (*texts, cut.group(1) if cut else "") if t and not DATE.search(t)]
    venue_line = next((t for t in known if places.from_text(t)), "")
    if not group and not venue_line:
        return None
    place = places.from_domain(group, None, venue_line) if group else places.from_text(venue_line)
    modified = _date(DATE.search(dates["modified"] or "")) if dates else None
    state = next(({"result": result, "track": found.group(1).capitalize() if found.lastindex else "", "date": modified}
                  for pattern, result in _STATES if (found := re.search(pattern, venue_line, re.I))), None)
    fields = _fields(part)
    return Page(source="openreview-pdf", place=place, title=title, fields=fields, replies=[], authors=_authors(part),
                forum=_forum(document, part), domain=group or None, state=state,
                number=next((f.text for f in fields if f.key == "submission_number" and f.text.isdigit()), ""),
                submitted=_date(dates) if dates and not dates["published"] else None)


def _authors(part: Part) -> list[str]:
    text = line("".join(i.text for i in part.before if i.kind == "authors"))
    names = (re.sub(r"[\d*†‡]+$", "", name).strip() for name in text.split(","))        # without the marks of institutions
    return [name for name in names if name and "@" not in name]


def _forum(document: Document, part: Part) -> str | None:
    """The browser's footer has the address of the page; the link to the paper's PDF has the same id."""
    margins = "".join(run.text for page in document.pages for run in page if run.mark is None)
    found = forum_in(next(iter(re.findall(r"openreview\.net/\s*forum\?\S+", margins)), ""))
    return found or _note_id(part.before, "pdf", "revisions")


def _is_complete(whole: str, found: int, folded: int) -> tuple[bool, list[str]]:
    """Compare with the page's own count, "5 / 7 replies shown"."""
    out = []
    count = _SHOWN.search(whole)
    shown, total = (int(count.group(1)), int(count.group(2))) if count else (found + folded, found + folded)
    if folded:
        out.append(f"{folded} {'reply is' if folded == 1 else 'replies are'} folded on this page, so the text is missing. Click "
                   "≡ (expand all) above the replies and print the page again.")
    if shown < total:
        out.append(f"The page shows only {shown} of {total} replies, because a filter is on. Clear the filters and print it "
                   "again.")
    elif found + folded < shown or "View More Replies" in whole:
        out.append(f"The page has {total} replies, but only {found + folded} were found in the PDF. Scroll to the end of the "
                   "page, click “View More Replies” if it is there, and print it again.")
    return not out, out
