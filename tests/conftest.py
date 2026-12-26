"""Fixtures for every test. No test touches the network, the real home folder or the real config folder.

    ws          an empty data folder (fields NLP and machine learning, zone UTC)
    cfg         this test's UserConfig, in a temp config folder
    catalogue   puts a sample venue catalogue into the cache of `ws`; dates are relative to today; returns the dict
    paper_at    paper_at("rebuttal", slug="lantern") -> a paper that has walked to that status with the real actions
    app         the Flask app on `ws` (use `make_app(...)` for other options)
    client      a test client that sends the CSRF token with every POST; client.post(url, csrf=False) leaves it out
    pdf_file    a small real PDF outside the data folder
    old_folder  a data folder as an older version left it (tests/fixtures/old_records), with absolute paths and s1 ids

All papers, people and reviews are invented. Never paste a real review into a test.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import socket
from pathlib import Path

import pytest
from flask import Flask
from flask.testing import FlaskClient
from jinja2.bccache import Bucket, BytecodeCache

from paperdesk import gitcmd, store, venues
from paperdesk.userconfig import UserConfig
from paperdesk.web import create_app
from paperdesk.workspace import Workspace, write_text_atomic

FIXTURES = Path(__file__).parent / "fixtures"
PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n" \
      b"trailer<</Root 1 0 R>>\n%%EOF\n"


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every folder the app may look for is a temp folder, and only this computer can be reached."""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("PAPERDESK_CONFIG", str(tmp_path / "config"))
    monkeypatch.setenv("PAPERDESK_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "gh"))
    find = gitcmd.find

    def find_no_real_gh(name: str) -> str | None:       # it would use the login of whoever runs the tests
        path = find(name)
        return path if name != "gh" or path and Path(path).is_relative_to(tmp_path) else None
    monkeypatch.setattr(gitcmd, "find", find_no_real_gh)
    for name in ("PAPERDESK_PASSWORD", "PAPERDESK_GITHUB_TOKEN", "PAPERDESK_OVERLEAF_TOKEN", "PAPERDESK_OPENREVIEW_TOKEN",
                 "GITHUB_TOKEN", "GH_TOKEN", "SSH_AUTH_SOCK", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(os, "fsync", lambda fd: None)       # a temp folder need not survive a power cut; a third faster
    connect = socket.socket.connect

    def local_only(self: socket.socket, address) -> None:
        if isinstance(address, tuple):
            host = address[0]
            if host not in ("localhost", "::1") and not str(host).startswith("127."):
                raise OSError(f"tests must not use the network ({host})")
        connect(self, address)
    monkeypatch.setattr(socket.socket, "connect", local_only)
    lookup = socket.getaddrinfo

    def local_names(host, *args, **kwargs):
        if host not in (None, "localhost", "127.0.0.1", "::1"):
            raise socket.gaierror(f"tests must not use the network ({host})")
        return lookup(host, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", local_names)


@pytest.fixture
def ws(tmp_path: Path) -> Workspace:
    out = Workspace.create(tmp_path / "data")
    out.save_settings({"timezone": "UTC", "fields": ["nlp", "ml"], "watch": {}})
    return out


@pytest.fixture
def cfg(isolated: None) -> UserConfig:
    return UserConfig.load()


# ---------------------------------------------------------------- the app
class CsrfClient(FlaskClient):
    """Sends the session's CSRF token, like a form of the app does."""

    def post(self, *args, csrf: bool = True, **kwargs):
        if csrf:
            with self.session_transaction() as session:
                token = session.setdefault("csrf", "test-token")
            kwargs["headers"] = {"X-CSRF-Token": token, **dict(kwargs.get("headers") or {})}
        return super().post(*args, **kwargs)


class CompiledTemplates(BytecodeCache):
    """Every test makes its own app; compiling the templates again each time would take most of the test run."""

    known: dict[str, bytes] = {}

    def load_bytecode(self, bucket: Bucket) -> None:
        if bucket.key + bucket.checksum in self.known:
            bucket.bytecode_from_string(self.known[bucket.key + bucket.checksum])

    def dump_bytecode(self, bucket: Bucket) -> None:
        self.known[bucket.key + bucket.checksum] = bucket.bytecode_to_string()


@pytest.fixture
def make_app(ws: Workspace, cfg: UserConfig):
    """make_app(password="x", hosts=["my-desktop"], ws=None, ...) -> Flask"""
    def make(**options) -> Flask:
        folder = options.pop("ws", ws)
        app = create_app(folder, cfg, **options)
        app.test_client_class = CsrfClient
        app.jinja_env.bytecode_cache = CompiledTemplates()
        return app
    return make


@pytest.fixture
def app(make_app) -> Flask:
    return make_app()


@pytest.fixture
def client(app: Flask) -> CsrfClient:
    return app.test_client()


# ---------------------------------------------------------------- papers
@pytest.fixture
def pdf_file(tmp_path: Path) -> Path:
    path = tmp_path / "elsewhere" / "main.pdf"
    path.parent.mkdir()
    path.write_bytes(PDF)
    return path


@pytest.fixture
def paper_at(ws: Workspace):
    """A factory: paper_at(status, slug="lantern", form="arr", venue="ARR", edition="October 2026") -> the paper dict."""
    steps = ("submitted", "reviews", "rebuttal", "awaiting", "accepted", "published")

    def make(status: str = "preparing", slug: str = "lantern", venue: str = "ARR", edition: str = "October 2026",
             form: str = "arr") -> dict:
        store.create(ws, slug, slug.capitalize(), f"{slug.capitalize()}: an invented paper about small lights", ["nlp"])
        if status == "preparing":
            return store.load(ws, slug)
        with store.edit(ws, slug) as paper:
            primary = store.FORMS[form]["primary"]
            actions = (
                lambda: store.submit(ws, paper, venue, edition, form, number="123", url="https://openreview.net/forum?id=abc123"),
                lambda: [store.add_review(paper, name, {primary: value, "confidence": 4})
                         for name, value in (("aB3d", 3), ("R2", 4), ("xY9z", 2.5 if form == "arr" else 3))],
                lambda: store.start_rebuttal(paper, (dt.date.today() + dt.timedelta(days=5)).isoformat()),
                lambda: store.rebuttal_sent(paper),
                lambda: store.decide(ws, paper, "accepted", track="Main"),
                lambda: store.mark_published(paper),
            )
            for action in actions[: steps.index(status) + 1]:
                action()
        return store.load(ws, slug)
    return make


@pytest.fixture
def old_folder(tmp_path: Path) -> Workspace:
    """Not opened with Workspace.create: there is no paperdesk.yaml, as in a folder from before it existed. OLDHOME in the
    records is replaced by a real temp folder that holds the review files and the PDF they point at."""
    root, elsewhere = tmp_path / "old", tmp_path / "oldhome"
    shutil.copytree(FIXTURES / "old_records" / "data", root)
    shutil.copytree(FIXTURES / "old_records" / "elsewhere", elsewhere)
    (elsewhere / "tidepool" / "paper").mkdir(parents=True, exist_ok=True)
    (elsewhere / "tidepool" / "paper" / "main.pdf").write_bytes(PDF)
    (root / "versions" / "tidepool").mkdir(parents=True)
    (root / "versions" / "tidepool" / "s1-arr-may-2026.pdf").write_bytes(PDF)
    for path in (root / "papers").glob("*.yaml"):
        path.write_text(path.read_text(encoding="utf-8").replace("OLDHOME", elsewhere.as_posix()), encoding="utf-8")
    return Workspace(root)


# ---------------------------------------------------------------- venue data
def sample_catalogue(today: dt.date | None = None) -> dict:
    """A small catalogue in the shape venues.py documents. Real conference names, invented dates and numbers."""
    today = today or dt.date.today()

    def day(offset: int) -> str:
        return (today + dt.timedelta(days=offset)).isoformat()

    def venue(key: str, sub: str, core: str, ccf: str, offsets: list[tuple[int, str]], rates=(0.31, 0.27, 0.25),
              link: str = "https://example.org/", tz: str = "AoE") -> dict:
        timeline = [{"deadline": f"{day(offset)} 23:59:59", "comment": comment} for offset, comment in offsets]
        year = (today + dt.timedelta(days=200)).year
        return {"key": key, "description": f"The {key} conference", "sub": sub, "rank": {"core": core, "ccf": ccf},
                "editions": [{"year": year, "link": link, "timezone": tz, "date": "somewhen", "place": "Reykjavik, Iceland",
                              "timeline": timeline},
                             {"year": year - 1, "link": link, "timezone": tz, "date": "earlier", "place": "Quito, Ecuador",
                              "timeline": [{"deadline": f"{day(-300)} 23:59:59", "comment": ""}]}],
                "accept_rates": [{"year": year - len(rates) + i, "submitted": 2000 + 100 * i,
                                  "accepted": round((2000 + 100 * i) * rate), "rate": rate, "source": "https://example.org/r"}
                                 for i, rate in enumerate(rates)]}

    entries = [
        venue("ACL", "AI", "A*", "A", [(40, "ARR submission deadline"), (110, "ARR commitment deadline")]),
        venue("EMNLP", "AI", "A*", "B", [(190, "ARR submission deadline")]),
        venue("ICLR", "AI", "A*", "A", [(65, "")], tz="UTC-12"),
        venue("NeurIPS", "AI", "A*", "A", [(130, "")]),
        venue("ICML", "AI", "A*", "A", [(20, "")]),
        venue("SIGKDD", "DB", "A*", "A", [(75, "")]),
        venue("CVPR", "CG", "A*", "A", [(90, "")]),
        venue("IEEE/ACM CGO", "DS", "A", "B", [(55, "")]),
        venue("ECAI", "AI", "A", "B", [], rates=()),
    ]
    cycles = [{"cycle": "October 2026", "submission": day(-60), "reviews_due": day(-20), "response_start": day(3),
               "response_end": day(8), "meta_release": day(25), "cycle_end": day(30)},
              {"cycle": "January 2027", "submission": day(40), "reviews_due": day(75), "response_start": day(80),
               "response_end": day(86), "meta_release": day(100), "cycle_end": day(105)}]
    year = (today + dt.timedelta(days=200)).year
    feeds = [{"venue": f"ACL {year}", "final_submission": day(40), "final_submission_text": "", "commitment": day(110)},
             {"venue": f"AACL {year}", "final_submission": day(40), "final_submission_text": "", "commitment": day(95)}]
    return {"fetched": dt.datetime.now(venues.UTC).isoformat(timespec="seconds"), "errors": [],
            "venues": {v["key"]: v for v in entries}, "arr": {"cycles": cycles, "venues": feeds}}


@pytest.fixture
def catalogue(ws: Workspace) -> dict:
    data = sample_catalogue()
    write_text_atomic(venues.catalog_file(ws), json.dumps(data))
    return data
