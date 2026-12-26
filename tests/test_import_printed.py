"""A page printed by the browser gives the same import as the JSON of that page. The PDFs in fixtures/openreview are prints of
invented pages with the content of the JSON samples, made with Chromium, with the browser's own header and footer."""
from __future__ import annotations

import io
import re

import pytest
from pypdf import PdfWriter
from test_import_notes import FOLDER, sample

from paperdesk import importers
from paperdesk.importers import ImportProblem, pdftext, printed


@pytest.fixture(scope="module")
def pdf():
    """pdf("arr") -> the bytes of a sample"""
    return lambda name: (FOLDER / f"{name}.pdf").read_bytes()


@pytest.fixture(scope="module")
def pages(pdf):
    """The import of each sample, read once: a PDF takes a third of a second."""
    return {name: importers.load_file(f"{name}.pdf", pdf(name)) for name in ("arr", "iclr", "iclr-untagged")}


@pytest.fixture
def changed(pdf, monkeypatch):
    """changed("arr", edit) -> the import of a page whose text pieces `edit(leaves)` changed first."""
    def read(name: str, edit) -> dict:
        document = pdftext.read(pdf(name))
        document.leaves = edit(document.leaves) or document.leaves
        monkeypatch.setattr(pdftext, "read", lambda data: document)
        return printed.from_pdf(b"")
    return read


def words(text: str) -> str:
    """Text without the marks of Markdown and without formulas, which a page draws and does not write."""
    text = re.sub(r"\$[^$]*\$|\[formula: [^\]]*\]", " ", text)
    return " ".join(re.sub(r"\*\*|^#+ |^- |^\d+\. ", "", text, flags=re.M).split())


@pytest.mark.parametrize("name", ["arr", "iclr"])
def test_the_page_says_the_same_as_the_json(name, pages):
    page, notes = pages[name], sample(name)
    for key in ("forum", "url", "number", "title", "abstract", "keywords", "authors", "domain", "venue", "edition", "form",
                "form_fields", "form_primary", "submitted", "previous", "decision", "complete"):
        assert page[key] == notes[key], key
    assert page["source"] == "openreview-pdf"
    for mine, theirs in zip(page["reviews"], notes["reviews"], strict=True):
        for key in ("id", "reviewer", "date", "modified", "scores", "score_text"):
            assert mine[key] == theirs[key], (theirs["reviewer"], key)
        assert [(s["label"], words(s["text"])) for s in mine["sections"]] == [
            (s["label"], words(s["text"])) for s in theirs["sections"]]
    assert [(m["kind"], m["author"], m["date"], words(m["text"])) for m in page["thread"]] == [
        (m["kind"], m["author"], m["date"], words(m["text"])) for m in notes["thread"]]


@pytest.mark.parametrize("name", ["long", "long-untagged"])
def test_words_stay_whole_where_a_line_or_a_page_ends(pdf, name):
    """The sample has long paragraphs: a title and links that are broken after a hyphen, a dash or a question mark, "pre- and
    post-sorting", and a page that ends between two words of one paragraph. Without tags, as in a print from Firefox, a new
    page always begins a paragraph, also in the middle of a link."""
    page, notes = importers.load_file("long.pdf", pdf(name)), sample("long")
    assert page["title"] == notes["title"] == "Tidepool: Learning With Small Pools and a State-of-the-Art Model"
    assert words(page["abstract"]) == words(notes["abstract"])
    for mine, theirs in ((page["reviews"][0]["sections"], notes["reviews"][0]["sections"]), (page["thread"], notes["thread"])):
        assert [words(part["text"].replace("?\n\nwith=", "?with=")) for part in mine] == [words(part["text"]) for part in theirs]


def test_line_breaks_in_code_stay():
    code = printed.Item("text", "x = long-\nname", block=1, code=True)
    assert printed._compose([code]) == "x = long-\nname"


def test_the_meta_review_of_a_page(pages):
    page, notes = pages["arr"]["meta"], sample("arr")["meta"]
    assert page["id"] is None                       # the page shows an id only for notes that were edited
    assert {k: v for k, v in page.items() if k != "id"} == {k: v for k, v in notes.items() if k != "id"}


def test_markdown_of_a_reviewer_is_no_field(pages):
    """The review has "## Major", "#### Minor issues" and "**Rating:** 9" in its text."""
    review = next(r for r in pages["arr"]["reviews"] if r["reviewer"] == "aB3d")
    assert review["scores"]["overall"] == 3 and "rating" not in review["scores"]
    text = next(s["text"] for s in review["sections"] if s["label"] == "Summary Of Weaknesses")
    assert text.startswith("Major\n\nNovelty: the marking step")
    assert "Minor issues\n\n1. Table 2 has no error bars.\n2. The office scenario" in text
    assert text.endswith("Rating: 9 would need more evidence.")


def test_headings_of_a_reviewer_are_no_authors(changed):
    """The authors are in an H3, and so is "### Major"."""
    def edit(leaves):
        for leaf in leaves:
            if leaf.text.strip() == "Major":
                leaf.path = tuple(("H3" if role == "H2" else role, number) for role, number in leaf.path)
    assert changed("arr", edit)["authors"] == ["Ada Example", "Ben Sample"]


def test_formulas_are_marked_and_mentioned(pages):
    texts = {s["label"]: s["text"] for r in pages["arr"]["reviews"] if r["reviewer"] == "aB3d" for s in r["sections"]}
    assert "The bound of [formula: O(n^2)] comparisons" in texts["Summary Of Weaknesses"]
    assert "definition of [formula: ai] to Section 2." in texts["Comments Suggestions And Typos"]
    assert pages["arr"]["warnings"] == [printed.MATH] and pages["arr"]["complete"]


def test_firefox_does_not_mark_formulas(pdf, monkeypatch):
    document = pdftext.read(pdf("arr"))
    assert "Chrome" in document.creator
    document.creator = "Firefox"
    monkeypatch.setattr(pdftext, "read", lambda data: document)
    assert printed.from_pdf(b"")["warnings"] == [printed.FIREFOX]


def test_header_footer_and_buttons_stay_out(pages):
    everything = str({k: v for k, v in pages["arr"].items() if k != "url"})
    for text in ("/5", "openreview.net/", "| OpenReview", "≡", "Add:", "/revisions", "long-term project", "Everyone", "ﬁ"):
        assert text not in everything, text


def test_a_pdf_without_tags_is_read_by_its_looks(pages):
    page, notes = pages["iclr-untagged"], sample("iclr")
    assert page["warnings"][0] == printed.NO_TAGS
    for key in ("forum", "number", "title", "authors", "venue", "edition", "submitted", "abstract", "form_fields"):
        assert page[key] == notes[key], key
    assert [(r["id"], r["reviewer"], r["scores"], r["date"]) for r in page["reviews"]] == [
        (r["id"], r["reviewer"], r["scores"], r["date"]) for r in notes["reviews"]]
    assert [s["label"] for s in page["reviews"][0]["sections"]] == [s["label"] for s in notes["reviews"][0]["sections"]]
    assert [m["author"] for m in page["thread"]] == ["Authors", "Dana Reader"]


def test_without_bold_type_the_usual_names_must_do(pdf, monkeypatch):
    document = pdftext.read(pdf("iclr-untagged"))
    for page in document.pages:
        for run in page:
            run.bold = False
    monkeypatch.setattr(pdftext, "read", lambda data: document)
    assert [r["scores"]["rating"] for r in printed.from_pdf(b"")["reviews"]] == [6, 5, 3]


# ---------------------------------------------------------------- pages that are not complete
def replace(old: str, new: str):
    def edit(leaves):
        for leaf in leaves:
            leaf.text = leaf.text.replace(old, new)
    return edit


def test_a_filter_hides_replies(changed):
    found = changed("arr", replace("7 / 7 replies", "7 / 9 replies"))
    assert not found["complete"] and "only 7 of 9 replies" in found["warnings"][0] and "filter" in found["warnings"][0]


def test_the_page_counts_more_replies_than_the_file_has(changed):
    found = changed("arr", replace("7 / 7 replies", "9 / 9 replies"))
    assert not found["complete"] and "9 replies, but only 7 were found" in found["warnings"][0]


def test_folded_replies(changed):
    def edit(leaves):
        """The site writes a folded reply as a heading alone: "Official Review • by Reviewer aB3d"."""
        start = next(i for i, leaf in enumerate(leaves) if "H4" in leaf.roles() and "aB3d" in leaf.text)
        end = next(i for i, leaf in enumerate(leaves) if i > start and "H4" in leaf.roles() and "xY9z" in leaf.text)
        leaves[start].text = "Official Review • by Reviewer aB3d"
        return leaves[:start + 1] + leaves[end:]
    found = changed("arr", edit)
    assert [r["reviewer"] for r in found["reviews"]] == ["xY9z", "Qw7e"]
    assert not found["complete"] and any("folded" in w for w in found["warnings"])


def test_a_review_that_is_cut_off(changed):
    def edit(leaves):
        """Partly folded reviews end after some lines, before the scores."""
        start = next(i for i, leaf in enumerate(leaves) if "Strong" in leaf.roles() and "Conﬁdence" in leaf.text)
        end = next(i for i, leaf in enumerate(leaves) if i > start and "Div" in leaf.roles())
        return leaves[:start] + leaves[end:]
    found = changed("arr", edit)
    assert found["reviews"][1]["scores"] == {} and any("review by aB3d" in w and "cut off" in w for w in found["warnings"])


@pytest.mark.parametrize(("line", "result", "track"), [
    ("ICLR 2027 Conference Withdrawn Submission", "withdrawn", ""), ("Submitted to ICLR 2027", "rejected", ""),
    ("ICLR 2027 Poster", "accepted", "Poster"), ("ICLR 2027 Conference Desk Rejected Submission", "desk-rejected", "")])
def test_the_venue_line_tells_the_outcome(changed, line, result, track):
    found = changed("iclr", replace("ICLR 2027 Conference Submission", line))
    assert (found["decision"]["result"], found["decision"]["track"]) == (result, track)
    assert (found["venue"], found["edition"]) == ("ICLR", "2027")


def test_ids_come_from_the_page_or_stay_empty(changed):
    def edit(leaves):
        for leaf in leaves:
            if "/revisions?" in leaf.url:
                leaf.url = ""
    found = changed("arr", edit)
    assert [r["id"] for r in found["reviews"]] == [None, None, None] and found["forum"] == "LanTern001"


# ---------------------------------------------------------------- files that are something else
def test_other_pdfs_are_refused(pdf, monkeypatch):
    blank, out = PdfWriter(), io.BytesIO()
    blank.add_blank_page(200, 200)
    blank.write(out)
    with pytest.raises(ImportProblem, match="no text"):
        importers.load_file("scan.pdf", out.getvalue())
    with pytest.raises(ImportProblem, match="cannot be read"):
        importers.load_file("cut.pdf", pdf("arr")[:3000])
    bill = pdftext.Document([[pdftext.Run("Total: 12 euros", None, 90, 500, 10, True)]], title="Bill")
    monkeypatch.setattr(pdftext, "read", lambda data: bill)
    with pytest.raises(ImportProblem, match="not a page of OpenReview"):
        printed.from_pdf(b"")


def test_a_browser_that_tags_the_printed_addresses(changed):
    """Firefox puts "(/profile?id=...)" and the buttons beside a reply into the tree."""
    def edit(leaves):
        out = []
        for leaf in leaves:
            out.append(leaf)
            if "Link" in leaf.roles() and leaf.text.strip():
                out += [pdftext.Leaf(leaf.path, text) for text in (" (", "/profile?id=~Ada_Example1", ")")]
            elif leaf.text.startswith("4 = Quite sure"):
                leaf.text += "\n−\n＝\n≡"
        return out
    found = changed("arr", edit)
    assert found["authors"] == ["Ada Example", "Ben Sample"]
    assert found["reviews"][1]["score_text"]["confidence"].endswith("affect my ratings.")
