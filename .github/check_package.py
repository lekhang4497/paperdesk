"""Check a built wheel: does it hold everything the app needs, and does every file name the same version?

    uv build && uv run python .github/check_package.py dist/*.whl

Templates, fonts and data are not Python files, so a wrong build setting leaves them out without any error message, and only
the people who install the package notice.
"""
from __future__ import annotations

import re
import sys
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MUST_HAVE = ("paperdesk/templates/base.html", "paperdesk/static/css/app.css", "paperdesk/static/js/app.js",
             "paperdesk/icons.json", "paperdesk/data/calibration.yaml", "paperdesk/data/extras.yaml")


def package_files() -> set[str]:
    """Every file of the package in this folder, as a wheel names it."""
    return {path.relative_to(ROOT).as_posix() for path in (ROOT / "paperdesk").rglob("*")
            if path.is_file() and "__pycache__" not in path.parts and not path.name.startswith(".")}


def check_wheel(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        info = next(name.split("/")[0] for name in names if name.endswith(".dist-info/METADATA"))
        metadata = archive.read(f"{info}/METADATA").decode("utf-8")
    problems = [f"the wheel lacks {name}" for name in sorted((package_files() | set(MUST_HAVE)) - names)]
    texts = ["LICENSE", "THIRD_PARTY_NOTICES.md", *(name for name in package_files() if name.startswith("paperdesk/licenses/"))]
    problems += [f"the wheel lacks the licence file {name}" for name in texts if f"{info}/licenses/{name}" not in names]
    head = metadata.split("\n\n", 1)[0]
    if "License-Expression: MIT AND OFL-1.1 AND ISC" not in head:
        problems.append("the metadata does not name the licences")
    if re.search(r"^Author-email:", head, re.M):
        problems.append("the metadata holds an e-mail address")
    return problems


def check_versions() -> list[str]:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    said = re.escape(version)
    places = {"paperdesk/__init__.py": rf'^__version__ = "{said}"$', "CITATION.cff": rf'^version: "?{said}"?$',
              "CHANGELOG.md": rf"^## {said}\b"}
    return [f"{name} does not name version {version}, but pyproject.toml does" for name, pattern in places.items()
            if not re.search(pattern, (ROOT / name).read_text(encoding="utf-8"), re.M)]


def main() -> int:
    if len(sys.argv) != 2:
        print("Give one wheel, for example dist/paperdesk-0.1.0-py3-none-any.whl", file=sys.stderr)
        return 2
    problems = check_wheel(Path(sys.argv[1])) + check_versions()
    print("\n".join(problems) or "The wheel is complete.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
