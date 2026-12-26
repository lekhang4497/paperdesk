"""Compare the venue lists that ship with Paperdesk with the live public data. For maintainers; needs the network.

    uv run python scripts/check_venues.py

It fetches the venue data like the app does and prints what has to be changed by hand:
  * a venue of a field preset (paperdesk/config.py) that the catalogue does not have, because it was renamed or misspelled
  * a preset venue without an edition in the last two years
  * a date in paperdesk/data/extras.yaml that has passed
The exit code is 1 when there is something to do.
"""
from __future__ import annotations

import datetime as dt
import sys
import tempfile
from pathlib import Path

import yaml

from paperdesk import config, venues
from paperdesk.workspace import Workspace


def findings(known: dict[str, dict], extras: dict, today: dt.date) -> list[str]:
    """What is out of date, one line each. `known` is catalog(ws)["venues"], `extras` the packaged extras.yaml."""
    out = []
    for field, preset in config.PRESETS.items():
        for key in preset["watch"]:
            if key not in known:
                out.append(f"config.py, {field}: the catalogue has no venue called {key}")
            elif max((e["year"] or 0 for e in known[key]["editions"]), default=0) < today.year - 1:
                out.append(f"config.py, {field}: {key} has no recent edition")
    for item in extras.get("dates") or []:
        if str(item["date"]) < today.isoformat():
            out.append(f"extras.yaml: {item['venue']}, {item['kind']} on {item['date']} has passed")
    return out


def main() -> int:
    with tempfile.TemporaryDirectory() as folder:
        ws = Workspace.create(Path(folder))
        result = venues.refresh(ws)
        known = venues.catalog(ws)["venues"]
    packaged = yaml.safe_load((venues.PACKAGED / "extras.yaml").read_text(encoding="utf-8"))
    found = [f"could not be fetched: {error}" for error in result["errors"]]
    found += findings(known, packaged, dt.date.today()) if known else []
    print("\n".join(found) or f"All preset venues are among the {len(known)} of the catalogue, and no packaged date has passed.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
