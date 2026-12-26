"""Check the documentation against the code, so that it cannot promise what the program does not do.

    uv run python .github/check_docs.py

  * every link to a file or heading of this repository leads somewhere
  * every `paperdesk ...` command in a code block is accepted by the real command line
  * every PAPERDESK_... variable that is mentioned exists in the code
  * the example record in docs/data-format.md is a valid record
"""
from __future__ import annotations

import contextlib
import io
import re
import shlex
import sys
from pathlib import Path

from paperdesk import cli, store

ROOT = Path(__file__).resolve().parent.parent
PAGES = [*sorted(ROOT.glob("*.md")), *sorted((ROOT / "docs").glob("*.md"))]
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)")
FENCE = re.compile(r"^```(\w*)\n(.*?)^```", re.M | re.S)


def anchors(page: Path) -> set[str]:
    """The names GitHub gives to the headings of a page."""
    text = FENCE.sub("", page.read_text(encoding="utf-8"))
    headings = re.findall(r"^#+ (.+)$", text, re.M)
    return {re.sub(r"[^\w\- ]", "", heading.lower()).strip().replace(" ", "-") for heading in headings}


def check_links(page: Path) -> list[str]:
    problems = []
    for target in LINK.findall(FENCE.sub("", page.read_text(encoding="utf-8"))):
        if re.match(r"[a-z]+:", target):
            continue
        name, _, heading = target.partition("#")
        path = (page.parent / name).resolve() if name else page
        if not path.exists():
            problems.append(f"links to {target}, which does not exist")
        elif heading and heading not in anchors(path):
            problems.append(f"links to {target}, but there is no such heading")
    return problems


def commands(page: Path) -> list[list[str]]:
    """The arguments of every `paperdesk` command in the page's code blocks, also behind `uvx --from ...` and `uv run`."""
    found = []
    for language, block in FENCE.findall(page.read_text(encoding="utf-8")):
        if language not in ("", "bash", "sh"):
            continue
        for line in block.replace("\\\n", " ").splitlines():
            match = re.match(r"(?:uvx --from \S+ |uv run )?paperdesk(?: |$)(.*)", line)
            if match:
                found.append(shlex.split(match.group(1), comments=True))
    return found


def check_command(arguments: list[str]) -> str | None:
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said), contextlib.redirect_stdout(said):
            cli.build_parser().parse_args(cli._with_command(arguments))
    except SystemExit as stop:
        if stop.code:
            return said.getvalue().strip().splitlines()[-1]
    return None


def check_variables(page: Path) -> list[str]:
    code = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "paperdesk").rglob("*.py"))
    code += "".join(f" PAPERDESK_{name.upper()}_TOKEN" for name in ("github", "overleaf", "openreview") if f'"{name}"' in code)
    names = set(re.findall(r"PAPERDESK_[A-Z_]+[A-Z]", page.read_text(encoding="utf-8")))
    return [f"mentions {name}, which the code does not know" for name in sorted(names) if name not in code]


def check_example() -> list[str]:
    text = (ROOT / "docs/data-format.md").read_text(encoding="utf-8")
    record = next(block for language, block in FENCE.findall(text) if language == "yaml" and block.startswith("slug:"))
    return [f"the example record: {problem}" for problem in store.validate(store.parse_record(record, "lantern"), strict=True)]


def main() -> int:
    problems = []
    for page in PAGES:
        wrong = [f"`paperdesk {' '.join(c)}`: {problem}" for c in commands(page) if (problem := check_command(c))]
        problems += [f"{page.relative_to(ROOT)}: {text}" for text in check_links(page) + wrong + check_variables(page)]
    problems += [f"docs/data-format.md: {text}" for text in check_example()]
    print("\n".join(problems) or f"{len(PAGES)} pages are fine.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
