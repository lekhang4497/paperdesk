"""Five invented papers for `paperdesk demo` and the "See the demo" button.

    ws = demo.build(Path("/some/new/folder"))

Together the papers cover the whole life cycle, and one of them has a finished round with the PDF that was submitted. All
dates count from today, so the demo never looks old. The papers, the people and the reviews are made up; the venues are real
ones, because their deadlines and acceptance rates then work as for a paper of the user. Nothing here uses the network.
"""
from __future__ import annotations

import datetime as dt
import textwrap
from collections.abc import Callable
from pathlib import Path

from . import store
from .errors import ActionError
from .workspace import Workspace, write_bytes_atomic

ARR_MONTHS = (1, 3, 5, 8, 10)               # the months in which an ARR cycle starts


def build(root: Path, today: dt.date | None = None) -> Workspace:
    """Make a data folder with the five papers at `root`, which must not hold papers yet, and return it."""
    ws = Workspace.create(root)
    if any(ws.papers_dir.iterdir()):
        raise ActionError(f"There are papers in {ws.root} already. The demo needs a new or empty folder.")
    ws.save_settings({"fields": ["nlp", "ml", "cv"]})
    for tell in (_lantern, _tidepool, _mosaic, _harbor, _compass):
        tell(ws, today or dt.date.today())
    return ws


# ---------------------------------------------------------------- telling a paper's story
class _Story:
    """One paper that goes through its life cycle with the app's own actions, on one day after the other. A day is a number of
    days from today: -40 is forty days ago. The paper is saved by `tell`, once, at the end."""

    def __init__(self, ws: Workspace, today: dt.date, paper: dict):
        self.ws, self.today, self.paper = ws, today, paper

    def day(self, offset: int) -> str:
        return (self.today + dt.timedelta(days=offset)).isoformat()

    @property
    def sub(self) -> dict:
        return self.paper["submissions"][-1]

    def on(self, offset: int, action: Callable[..., None], *args: str, **options: str) -> None:
        """Run a life-cycle action that notes the day on which it runs, as if today were that day."""
        known = len(self.paper["log"])
        action(self.paper, *args, **options)
        for entry in self.paper["log"][known:]:
            entry["date"] = self.day(offset)

    def submit(self, offset: int, venue: str, edition: str, form: str, number: str, target: str = "") -> None:
        store.submit(self.ws, self.paper, venue, edition, form, number, date=self.day(offset), target=target)
        self.sub["version"]["kept"] = self.day(offset)

    def reviews(self, offset: int, reviews: tuple[tuple[str, dict, str], ...]) -> None:
        """Every review as (reviewer, scores, text)."""
        for reviewer, scores, text in reviews:
            review = store.add_review(self.paper, reviewer, scores, date=self.day(offset))
            review["file"] = store.write_review(self.ws, self.paper, self.sub, reviewer, text)

    def rebuttal(self, start: int, due: int, sent: int | None = None) -> None:
        self.on(start, store.start_rebuttal, self.day(due), tz="aoe")
        if sent is not None:
            store.rebuttal_sent(self.paper, self.day(sent))

    def meta(self, offset: int, score: float, note: str, text: str) -> None:
        store.record_meta(self.paper, score, self.day(offset), note)
        self.keep("meta-review", text)

    def keep(self, name: str, text: str) -> None:
        """A text next to the reviews: meta-review or discussion."""
        store.write_data_file(self.ws, store.review_dir(self.ws, self.paper["slug"], self.sub["id"]) / f"{name}.md", text + "\n")

    def decide(self, offset: int, result: str, track: str = "") -> None:
        store.decide(self.ws, self.paper, result, self.day(offset), track)

    def deadline(self, offset: int, label: str, tz: str = "local") -> None:
        store.add_deadline(self.paper, label, self.day(offset), tz)


def _tell(ws: Workspace, today: dt.date, name: str, title: str, areas: list[str], added: int,
          steps: Callable[[_Story], None], **details: str) -> None:
    """Add a paper, give it a PDF, take the steps and save it. `added` is the day on which it was added."""
    slug = store.create(ws, None, name, title, areas)["slug"]
    pdf = ws.local / "drafts" / f"{slug}.pdf"
    write_bytes_atomic(pdf, tiny_pdf(title, "Anonymous authors", ABSTRACTS[slug]))
    with store.edit(ws, slug, "Demo") as paper:
        story = _Story(ws, today, paper)
        paper["log"][0]["date"] = story.day(added)
        store.update_details(paper, {"pdf": str(pdf), **details})
        steps(story)


def _cycle(latest: dt.date) -> tuple[str, int]:
    """The last ARR cycle that started by `latest`: its name, and how many days before `latest` it started."""
    starts = [dt.date(year, month, 1) for year in (latest.year - 1, latest.year) for month in ARR_MONTHS]
    start = max(day for day in starts if day <= latest)
    return f"{start:%B %Y}", (latest - start).days


# ---------------------------------------------------------------- the papers
def _lantern(ws: Workspace, today: dt.date) -> None:
    """Rebuttal in progress at ACL Rolling Review."""
    edition, before = _cycle(today - dt.timedelta(days=35))

    def steps(story: _Story) -> None:
        story.submit(-35 - before + 11, "ARR", edition, "arr", "1482")          # in the second week of the cycle
        story.reviews(-4, LANTERN_REVIEWS)
        story.rebuttal(start=-3, due=3)
        story.deadline(1, "Ablation without the confidence output")
        story.deadline(2, "Rebuttal draft to all co-authors")
    _tell(ws, today, "Lantern", "Lantern: Small Language Models that Say When They Are Lost", ["nlp"], -160, steps,
          overleaf="https://www.overleaf.com/project/000000000000000000000001", github="https://example.org/lantern")


def _tidepool(ws: Workspace, today: dt.date) -> None:
    """Rejected once, now preparing round 2: a finished round with its reviews and the PDF that was submitted."""
    def steps(story: _Story) -> None:
        story.submit(-150, "ICLR", str((today + dt.timedelta(days=120)).year), "iclr", "7310")
        story.reviews(-95, TIDEPOOL_REVIEWS)
        story.rebuttal(start=-94, due=-87, sent=-88)
        story.meta(-44, 5, "The idea is liked; the evaluation is too small.", TIDEPOOL_META)
        story.decide(-40, "rejected")
        story.deadline(-6, "Rerun the experiments on 32 GPUs")
        store.toggle_deadline(story.paper, 0)
        story.deadline(9, "New evaluation section")
        story.deadline(16, "Internal review")
    _tell(ws, today, "Tidepool", "Tidepool: Sharing GPU Memory between Training Jobs that Take Turns", ["ml", "systems"], -230,
          steps, github="https://example.org/tidepool", notes="Round 2 needs a real cluster trace. Ask for access early.")


def _mosaic(ws: Workspace, today: dt.date) -> None:
    """Under review, no reviews yet."""
    def steps(story: _Story) -> None:
        story.submit(-38, "CVPR", str((today + dt.timedelta(days=170)).year), "generic", "5126")
    _tell(ws, today, "Mosaic", "Mosaic: Repairing Damaged Wall Paintings with Old Photographs", ["cv", "ml"], -120, steps)


def _harbor(ws: Workspace, today: dt.date) -> None:
    """Rebuttal sent, waiting for the decision."""
    def steps(story: _Story) -> None:
        story.submit(-105, "AAAI", str((today + dt.timedelta(days=60)).year), "aaai", "20417")
        story.reviews(-34, HARBOR_REVIEWS)
        story.rebuttal(start=-33, due=-27, sent=-28)
        story.keep("discussion", HARBOR_DISCUSSION)
    _tell(ws, today, "Harbor", "Harbor: Planning Ferry Timetables with Unreliable Passenger Counts", ["ai", "ml"], -190, steps,
          github="https://example.org/harbor")


def _compass(ws: Workspace, today: dt.date) -> None:
    """Reviewed at ARR, committed to a conference and accepted; the camera-ready version is due."""
    edition, before = _cycle(today - dt.timedelta(days=130))
    venue = f"EACL {(today + dt.timedelta(days=75)).year}"

    def steps(story: _Story) -> None:
        story.submit(-130 - before + 11, "ARR", edition, "arr", "903", target=venue)
        story.reviews(-92, COMPASS_REVIEWS)
        story.rebuttal(start=-91, due=-86, sent=-87)
        story.meta(-72, 3.5, "Accept if the annotation guidelines are released.", COMPASS_META)
        store.commit(story.paper, venue, story.day(-70))
        story.decide(-12, "accepted", "Main conference")
        story.deadline(13, "Camera-ready version", tz="aoe")
        story.deadline(20, "Release the annotation guidelines")
    _tell(ws, today, "Compass", "Compass: Asking Fewer Questions to Annotate Rare Languages", ["nlp"], -260, steps)


# ---------------------------------------------------------------- a small PDF
def tiny_pdf(title: str, author: str, text: str) -> bytes:
    """A one-page PDF with a title, an author line and a text, in fonts that every PDF reader has. Enough to show how a kept
    version works without shipping a file or a library that writes PDFs. Letters outside Latin-1 become '?'."""
    lines = [("F2", 16, line) for line in textwrap.wrap(title, 52)] + [("F1", 11, author), ("F1", 11, "")]
    lines += [("F1", 11, line) for paragraph in text.split("\n\n") for line in [*textwrap.wrap(paragraph, 88), ""]]
    drawn, y = [], 770
    for font, size, line in lines:
        safe = line.encode("latin-1", "replace").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
        drawn.append(b"BT /%s %d Tf 60 %d Td (%s) Tj ET" % (font.encode(), size, y, safe))
        y -= round(size * 1.4)
    page = b"\n".join(drawn)
    font_object = b"<< /Type /Font /Subtype /Type1 /BaseFont /%s /Encoding /WinAnsiEncoding >>"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(page), page),
        font_object % b"Times-Roman",
        font_object % b"Times-Bold",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + b"xref\n0 %d\n%strailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(offsets) + 1, table, len(offsets) + 1, len(out))


# ---------------------------------------------------------------- invented texts
ABSTRACTS = {
    "lantern": "Small language models answer questions they know nothing about in the same tone as questions they know well. "
               "Lantern adds a second, very small output that says how lost the model is. It is trained on the model's own "
               "mistakes and costs less than one percent of extra computation.",
    "tidepool": "Training jobs on a shared cluster rarely need all of their memory at the same time. Tidepool lets two jobs "
                "use the same GPU memory in turns and moves what is not needed to the host. On four workloads the jobs finish "
                "a third earlier than when they wait for each other.",
    "mosaic": "Wall paintings lose parts of their surface over the centuries. Mosaic fills the gaps with the help of old "
              "photographs, and marks what it filled, so that a restorer can always tell paint from guesswork.",
    "harbor": "Ferry timetables are planned from passenger counts that are often wrong. Harbor plans with a range of counts "
              "instead of one number, and keeps the timetable stable when a count changes.",
    "compass": "Annotating a rare language is slow because few people speak it. Compass picks the questions whose answers "
               "teach a tagger most, and needs a third of the questions that a random choice needs.",
}


def _review(summary: str, strengths: str, weaknesses: str, scores: str) -> str:
    parts = (("Paper summary", summary), ("Strengths", strengths), ("Weaknesses", weaknesses), ("Scores", scores))
    return "\n\n".join(f"## {label}\n\n{text}" for label, text in parts)


LANTERN_REVIEWS = (
    ("aB3d", {"overall": 3.5, "soundness": 4, "excitement": 3.5, "confidence": 4}, _review(
        "The paper adds a small output to a language model that says when an answer is likely to be wrong.",
        "- The idea is simple and easy to add to other models.\n- The error analysis in Section 5 is unusually honest.",
        "- Only English data is used.\n- I would like to see how the method behaves when the topic changes.",
        "Overall Assessment: 3.5\nSoundness: 4\nExcitement: 3.5\nConfidence: 4")),
    ("kQ7x", {"overall": 2.5, "soundness": 3, "excitement": 2.5, "confidence": 4}, _review(
        "A confidence signal for small models, trained on the model's own mistakes.",
        "- Clear writing.\n- The extra cost is low.",
        "- The comparison leaves out the simplest baseline: asking the model twice.\n- It is not clear how much of the gain "
        "comes from the second output and how much from the extra training data.",
        "Overall Assessment: 2.5\nSoundness: 3\nExcitement: 2.5\nConfidence: 4")),
    ("mN2p", {"overall": 3, "soundness": 3.5, "excitement": 3, "confidence": 3}, _review(
        "The authors teach small language models to say when they do not know an answer.",
        "- A useful problem, and the released code runs.",
        "- Table 3 has no error bars.\n- The related work should discuss selective prediction.",
        "Overall Assessment: 3\nSoundness: 3.5\nExcitement: 3\nConfidence: 3")),
)

TIDEPOOL_REVIEWS = (
    ("R1", {"rating": 6, "confidence": 4, "soundness": 3, "presentation": 3, "contribution": 3}, _review(
        "Two training jobs share the memory of one GPU by taking turns.",
        "- Well motivated, and the design is easy to follow.",
        "- All experiments use four GPUs. Clusters are larger than that.",
        "Rating: 6\nConfidence: 4")),
    ("R2", {"rating": 3, "confidence": 4, "soundness": 2, "presentation": 3, "contribution": 2}, _review(
        "A memory manager that swaps the state of a paused training job to the host.",
        "- The overhead of a swap is measured carefully.",
        "- The workloads are artificial. Without a trace of a real cluster I cannot judge the gain.",
        "Rating: 3\nConfidence: 4")),
    ("R3", {"rating": 5, "confidence": 3, "soundness": 3, "presentation": 2, "contribution": 2}, _review(
        "The paper proposes to share GPU memory between jobs.",
        "- The numbers for two jobs look convincing.",
        "- What happens with three jobs?\n- Figure 4 cannot be read when it is printed.",
        "Rating: 5\nConfidence: 3")),
)
TIDEPOOL_META = ("The reviewers like the idea and the careful measurements. They agree that four GPUs and artificial workloads "
                 "are not enough to support the claims, and the response could not add a real trace in time. I encourage the "
                 "authors to submit again with a larger evaluation.")

HARBOR_REVIEWS = (
    ("9fTz", {"rating": 7, "confidence": 3}, _review(
        "Timetables that stay good when the passenger counts are wrong.",
        "- A practical problem with data from three harbours.\n- The model is small enough to be solved on a laptop.",
        "- The running time grows quickly with the number of lines.",
        "Rating: 7\nConfidence: 3")),
    ("Lw4c", {"rating": 5, "confidence": 4}, _review(
        "The paper plans ferry timetables with a range of passenger counts.",
        "- The writing is clear.",
        "- The method is known from bus networks; the paper should say what is different here.",
        "Rating: 5\nConfidence: 4")),
    ("vU8s", {"rating": 6, "confidence": 2}, _review(
        "Robust planning for ferries.",
        "- Good figures.\n- The stability of the timetable is a nice goal.",
        "- I miss a comparison with the timetable that is used today.",
        "Rating: 6\nConfidence: 2")),
)
HARBOR_DISCUSSION = ("## Author response\n\nThank you for the careful reviews. We added the timetable that is used today to "
                     "Table 2: it needs two more ships than ours. The new Section 3.4 explains what makes ferries different from "
                     "buses: a missed connection costs hours, not minutes.\n\n## Lw4c\n\nThis answers my question. "
                     "I keep my score.")

COMPASS_REVIEWS = (
    ("aB3d", {"overall": 4, "soundness": 4, "excitement": 3.5, "confidence": 4}, _review(
        "A way to choose which sentences a speaker of a rare language should annotate.",
        "- Tested with two speakers in the field, which few papers do.\n- Strong results with 200 questions.",
        "- The annotation guidelines should be released.",
        "Overall Assessment: 4\nSoundness: 4\nExcitement: 3.5\nConfidence: 4")),
    ("pD6h", {"overall": 3.5, "soundness": 4, "excitement": 3, "confidence": 3}, _review(
        "Active learning for tagging with very few annotators.",
        "- Careful evaluation on five languages.",
        "- The languages are closely related.",
        "Overall Assessment: 3.5\nSoundness: 4\nExcitement: 3\nConfidence: 3")),
    ("tY1e", {"overall": 3, "soundness": 3.5, "excitement": 3, "confidence": 3}, _review(
        "The paper reduces the number of questions that an annotator has to answer.",
        "- A sensible method, explained well.",
        "- The gain over uncertainty sampling is small for one of the languages.",
        "Overall Assessment: 3\nSoundness: 3.5\nExcitement: 3\nConfidence: 3")),
)
COMPASS_META = ("All reviewers see a careful study of a problem that matters to people who document languages. The response "
                "cleared up how the speakers were found and paid. The authors promise to release the annotation guidelines.\n\n"
                "Overall Assessment: 3.5")
