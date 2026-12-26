"""The text of a PDF with its structure, read with pypdf.

A browser writes tagged PDFs: next to the drawn text there is a tree of elements (H2, H4, P, LI, Strong, Link, ...) whose
leaves point at numbered pieces of the pages. `leaves` walks that tree and gives the text in reading order, each piece with
the elements around it. What is not in the tree is decoration: the browser's header and footer, icons, the addresses that a
print style adds after links, and formulas, whose characters are drawn by a style sheet.

`runs` is the drawn text itself with its position and weight, for a PDF without tags.
"""
from __future__ import annotations

import contextlib
import io
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from pypdf import PageObject, PdfReader

from .base import ImportProblem

MAX_PAGES = 600
MAX_NODES = 400_000             # elements of the tree; a long discussion has some thousands


@dataclass
class Run:
    """Text drawn in one go. `mark` ties it to the tree; None for decoration. y grows upwards, as in every PDF."""

    text: str
    mark: int | None
    x: float
    y: float
    size: float
    bold: bool


@dataclass
class Leaf:
    """A piece of text and the elements around it, outermost first: (("Document", 1), ("P", 7)). The number identifies one
    element, so two pieces of the same paragraph have the same pair. `formula` marks text that comes from a formula."""

    path: tuple[tuple[str, int], ...]
    text: str
    url: str = ""
    formula: bool = False
    at: tuple[int, float, float] | None = None              # page, y, x of its first character

    def roles(self) -> set[str]:
        return {role for role, _ in self.path}


@dataclass
class Document:
    pages: list[list[Run]]
    leaves: list[Leaf] = field(default_factory=list)        # empty when the PDF has no tags
    title: str = ""
    created: str = ""                                       # ISO time, "" when the file does not say it
    creator: str = ""                                       # the program that printed it
    height: float = 792.0


def read(data: bytes) -> Document:
    """ImportProblem when the PDF cannot be opened or has no text."""
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise ImportProblem("This PDF is protected with a password. Print the page again from the browser.")
        if len(reader.pages) > MAX_PAGES:
            raise ImportProblem(f"This PDF has more than {MAX_PAGES} pages. Upload the printed OpenReview page of one paper.")
        pages = [_runs(page) for page in reader.pages]
        if not any(run.text.strip() for page in pages for run in page):
            raise ImportProblem("This PDF has no text, only pictures. Use the browser's own print window and choose “Save as "
                                "PDF”.")
        created = reader.metadata.creation_date if reader.metadata else None
        document = Document(pages, title=str((reader.metadata or {}).get("/Title") or ""),
                            created=created.isoformat(timespec="seconds") if created else "",
                            creator=str((reader.metadata or {}).get("/Creator") or ""),
                            height=float(reader.pages[0].mediabox.height))
        with contextlib.suppress(AttributeError, IndexError, KeyError, RecursionError, TypeError, ValueError):
            document.leaves = _leaves(reader, document)         # with a broken tree the looks of the text must do
        return document
    except ImportProblem:
        raise
    except Exception as exc:  # noqa: BLE001  (a damaged file can fail anywhere inside pypdf)
        raise ImportProblem("This PDF cannot be read. It may be damaged: print the page again and choose “Save as PDF”.") from exc


# ---------------------------------------------------------------- drawn text
SHOW = (b"Tj", b"TJ", b"'", b'"')         # the operators that draw text


def _runs(page: PageObject) -> list[Run]:
    """The visitors of pypdf in one place. The position it hands over with a text is where the pen was before the last move, so
    the place of the first drawn character is noted here."""
    out: list[Run] = []
    marks: list[int | None] = []
    first: tuple[float, float] | None = None            # where the text that is being collected starts
    drawing: tuple[float, float] | None = None          # where the operator at work draws

    def before(operator: bytes, operands: Any, cm: Any, tm: Any) -> None:
        nonlocal first, drawing
        if operator == b"BDC":
            given = operands[1] if len(operands) > 1 else None
            mark = given.get("/MCID") if hasattr(given, "get") else None
            marks.append(int(mark) if isinstance(mark, int) else None)
        elif operator == b"BMC":
            marks.append(None)
        elif operator in SHOW:
            drawing = tm[4] * cm[0] + tm[5] * cm[2] + cm[4], tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            first = first or drawing

    def after(operator: bytes, _operands: Any, _cm: Any, _tm: Any) -> None:
        nonlocal drawing
        if operator == b"EMC" and marks:
            marks.pop()
        elif operator in SHOW:
            drawing = None

    def text(value: str, cm: Any, tm: Any, font: Any, size: float) -> None:
        nonlocal first
        if not value:
            return
        mark = next((m for m in reversed(marks) if m is not None), None)
        x, y = first or (0.0, 0.0)
        out.append(Run(value, mark, x, y, abs((size or 0) * tm[3] * cm[3]), _is_bold(font)))
        if value.strip():
            first = drawing             # a text can be handed over while the next one is drawn already

    page.extract_text(visitor_operand_before=before, visitor_operand_after=after, visitor_text=text)
    return out


def _is_bold(font: Any) -> bool:
    """By the weight or, for a font that does not tell it, by the name."""
    try:
        name, inner = str(font.get("/BaseFont") or ""), font.get("/DescendantFonts")
        described = (inner[0].get_object() if inner else font).get("/FontDescriptor")
        described = described.get_object() if described is not None else {}
        return float(described.get("/FontWeight") or 0) >= 600 or "bold" in f"{name}{described.get('/FontName') or ''}".lower()
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


# ---------------------------------------------------------------- the tree
def _leaves(reader: PdfReader, document: Document) -> list[Leaf]:
    root = reader.trailer["/Root"].get("/StructTreeRoot")
    if root is None:
        return []
    ids = {page.indirect_reference.idnum: i for i, page in enumerate(reader.pages) if page.indirect_reference}
    drawn: dict[tuple[int, int], list[Run]] = {}
    for number, page in enumerate(document.pages):
        for run in page:
            if run.mark is not None:
                drawn.setdefault((number, run.mark), []).append(run)
    out = []
    for path, page, item in _walk(root.get_object().get("/K"), ids):
        if isinstance(item, str):
            out.append(Leaf(path, "", url=item))
        elif found := drawn.get((page, item)):
            if out and out[-1].at and out[-1].path == path and out[-1].at[0] != page:
                out[-1].text += "\n"                        # the page ends inside a paragraph
            out.append(Leaf(path, "".join(run.text for run in found), at=(page, found[0].y, found[0].x)))
    return _add_formulas(out, document.pages, document.height)


def _walk(top: Any, ids: dict[int, int]) -> Iterator[tuple[tuple[tuple[str, int], ...], int, int | str]]:
    """(path, page, number of the piece) or (path, page, address of a link) for everything in the tree, in reading order."""
    stack: list[tuple[Any, int, tuple[tuple[str, int], ...]]] = [(top, -1, ())]
    seen: set[int] = set()
    count = 0
    while stack and count < MAX_NODES:
        item, page, path = stack.pop()
        count += 1
        identity = getattr(item, "idnum", -count)           # the number of the object in the file; a nested one has none
        node = item.get_object() if hasattr(item, "get_object") else item
        if isinstance(node, int):
            yield path, page, int(node)
        elif isinstance(node, list):
            stack.extend((kid, page, path) for kid in reversed(node))
        elif hasattr(node, "raw_get"):
            if "/Pg" in node:
                page = ids.get(getattr(node.raw_get("/Pg"), "idnum", -1), page)
            if node.get("/Type") == "/MCR":
                yield path, page, int(node["/MCID"])
            elif node.get("/Type") == "/OBJR":
                yield path, page, _address(node)
            elif "/K" in node and identity not in seen and len(path) < 200:     # a damaged tree can contain itself
                seen.add(identity)
                stack.append((node.raw_get("/K"), page, (*path, (str(node.get("/S") or "")[1:], identity))))


def _address(reference: Any) -> str:
    """The address of a link, from the reference that the tree has to it."""
    target = reference.get("/Obj")
    action = target.get("/A") if hasattr(target, "get") else None
    return str(action.get("/URI") or "") if hasattr(action, "get") else ""


# ---------------------------------------------------------------- formulas
# Drawn outside the tree as well, but no formulas: icons, and the addresses that the print style writes after links.
_DECORATION = re.compile(r"[\s\0\ue000-\uf8ff]*")
ADDRESS = re.compile(r"\s*\((?:/|#|https?:|mailto:)")
_TEXT_ROLES = {"P", "LI", "TD", "TH", "BlockQuote"}
# What the browser prints around the page: date and time, title, address, "3/12". The page's own text can be as near to the edge,
# so a line counts only when it has the address, the title or a time; "3/12" is on the same line as the address.
_EDGE = re.compile(r"https?://\S*openreview\.net/|\| OpenReview\s*$|^\s*\d+ ?[./-] ?\d+ ?[./-] ?\d+\D{0,8}\d?\d:\d\d")
EDGE = 30.0                         # points


def without_margins(page: list[Run], height: float) -> list[Run]:
    """The runs of a page without the browser's header and footer."""
    rows = [run.y for run in page if not EDGE < run.y < height - EDGE and _EDGE.search(run.text)]
    return [run for run in page if not any(abs(run.y - row) < 1 for row in rows)]


def _loose(page: list[Run], height: float) -> Iterator[Run]:
    """What was drawn outside the tree and is no known decoration."""
    in_address = False              # a long address is drawn in several lines
    for run in without_margins([run for run in page if run.mark is None], height):
        if _DECORATION.fullmatch(run.text):
            continue
        if in_address or ADDRESS.match(run.text):
            in_address = ")" not in run.text
        else:
            yield run


def _add_formulas(leaves: list[Leaf], pages: list[list[Run]], height: float) -> list[Leaf]:
    """The leaves with a `formula` leaf where characters were drawn that the tree does not have.

    MathJax writes formulas with a style sheet, so the tree skips them, and the browser draws them after the rest of the page.
    Their position tells where they belong: behind the last piece of text that starts above them, or left on the same line.
    The characters come one after the other: x² becomes "x2", which is why such a text is marked.
    """
    places = [(leaf.at, index) for index, leaf in enumerate(leaves) if leaf.at]
    found: dict[int, str] = {}
    for number, page in enumerate(pages):
        for run in _loose(page, height):
            before = [index for (n, y, x), index in places if n < number or (n == number and (
                y > run.y + run.size or (abs(y - run.y) <= run.size and x < run.x)))]
            if before and leaves[max(before)].roles() & _TEXT_ROLES:
                found[max(before)] = found.get(max(before), "") + run.text
    out = []
    for index, leaf in enumerate(leaves):
        out.append(leaf)
        if index in found:
            out.append(Leaf(leaf.path, " ".join(found[index].split()), formula=True))
    return out
