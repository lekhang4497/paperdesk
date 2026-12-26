"""The command line around the app: finding the data folder, refusing unsafe settings, and the real server."""
from __future__ import annotations

import contextlib
import datetime as dt
import http.client
import json
import os
import random
import re
import signal
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import paperdesk
from paperdesk import cli, store, venues
from paperdesk.errors import ActionError
from paperdesk.userconfig import UserConfig
from paperdesk.workspace import Workspace


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_setup_creates_the_folder_and_remembers_it(capsys, monkeypatch, tmp_path):
    monkeypatch.delenv("PAPERDESK_HOME")
    code, _, err = run(capsys, "list")
    assert code == 1 and "paperdesk setup" in err
    code, out, _ = run(capsys, "setup", "--data", str(tmp_path / "My papers"), "--field", "cv")
    assert code == 0 and "My papers" in out and UserConfig.load().data["data_dir"] == str(tmp_path / "My papers")
    assert "CVPR" in Workspace(tmp_path / "My papers").settings()["watch"]
    code, out, _ = run(capsys, "list")
    assert code == 0 and "No papers yet" in out and "paperdesk add" in out
    assert "My papers" in run(capsys, "where")[1]


def test_a_folder_with_other_files_is_refused(capsys, tmp_path):
    (tmp_path / "thesis").mkdir()
    (tmp_path / "thesis" / "main.tex").write_text("x")
    for command in ("setup", "list", "serve"):
        code, _, err = run(capsys, command, "--data", str(tmp_path / "thesis"))
        assert code == 1 and "thesis" in err
    assert os.listdir(tmp_path / "thesis") == ["main.tex"]


def test_a_missing_folder_from_the_config_is_not_made_again(capsys, monkeypatch, tmp_path, cfg):
    """An unplugged drive must not look like an empty Paperdesk."""
    monkeypatch.delenv("PAPERDESK_HOME")
    cfg.data["data_dir"] = str(tmp_path / "usb" / "papers")
    cfg.save()
    code, _, err = run(capsys, "list")
    assert code == 1 and "does not exist" in err and not (tmp_path / "usb").exists()


def test_commands_on_papers(capsys, ws, paper_at, catalogue):
    paper_at("rebuttal")
    for command in (["list"], ["show", "lantern"], ["deadlines", "--mine"], ["suggest", "lantern"],
                    ["deadlines", "--days", "400"]):
        code, out, err = run(capsys, *command, "--data", str(ws.root))
        assert code == 0 and out and not err, command
    code, _, err = run(capsys, "show", "nobody", "--data", str(ws.root))
    assert code == 1 and "no paper called 'nobody'" in err
    (ws.papers_dir / "bad.yaml").write_text("- a\n")
    code, out, err = run(capsys, "list", "--data", str(ws.root))
    assert code == 0 and "lantern" in out and "papers/bad.yaml" in err


def test_an_error_inside_a_command_is_not_called_a_missing_paper(ws, paper_at, monkeypatch):
    paper_at("reviews")
    monkeypatch.setattr(store, "venue_label", lambda sub: {}["bug"])
    with pytest.raises(KeyError):
        cli.main(["show", "lantern", "--data", str(ws.root)])


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "my-desktop", "::"])
def test_other_computers_need_a_password(capsys, ws, host):
    code, _, err = run(capsys, "serve", "--host", host, "--no-browser", "--data", str(ws.root))
    assert code == 1 and ("password" in err or "IPv6" in err)


def test_password_file(capsys, ws, tmp_path):
    (tmp_path / "pw").write_text("\n")
    code, _, err = run(capsys, "serve", "--password-file", str(tmp_path / "pw"), "--data", str(ws.root))
    assert code == 1 and "empty" in err
    code, _, err = run(capsys, "serve", "--password-file", str(tmp_path / "gone"), "--data", str(ws.root))
    assert code == 1 and "cannot be read" in err


def test_a_password_file_from_windows(capsys, ws, tmp_path):
    file = tmp_path / "pw"
    file.write_bytes("open sesame\n".encode("utf-16"))                  # what > writes in Windows PowerShell
    code, _, err = run(capsys, "serve", "--no-browser", "--password-file", str(file), "--data", str(ws.root))
    assert code == 1 and "UTF-8" in err
    file.write_bytes(b"\xef\xbb\xbfopen sesame\r\n")
    assert cli.read_password(cli.build_parser().parse_args(["serve", "--password-file", str(file)])) == "open sesame"


@pytest.mark.parametrize("port", ["99999", "-1", "65536"])
def test_impossible_ports_are_refused(capsys, ws, port):
    code, _, err = run(capsys, "serve", "--no-browser", f"--port={port}", "--data", str(ws.root))
    assert code == 1 and f"no port {port}" in err


def test_a_file_is_not_a_data_folder(capsys, tmp_path):
    (tmp_path / "file").write_text("x")
    for command in ("setup", "list", "serve"):
        for path in ("file", "file/below"):
            code, _, err = run(capsys, command, "--data", str(tmp_path / path))
            assert code == 1 and "file" in err and "Traceback" not in err, (command, path)
    assert "is a file, not a folder" in run(capsys, "setup", "--data", str(tmp_path / "file"))[2]


def test_a_name_the_terminal_cannot_show(ws, paper_at):
    paper_at("reviews")
    with store.edit(ws, "lantern") as paper:
        store.update_details(paper, {"name": "Laterne 灯", "title": "Ein kleines Licht"})
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    for command in (["show", "lantern"], ["list"], ["show", "灯"]):
        done = subprocess.run([sys.executable, "-m", "paperdesk", *command], env=env, capture_output=True)
        assert b"Traceback" not in done.stderr and done.returncode == (1 if "灯" in command else 0), command
    assert b"Laterne ?" in subprocess.run([sys.executable, "-m", "paperdesk", "show", "lantern"], env=env,
                                          capture_output=True).stdout


def test_the_data_folder_can_be_named_before_the_command(capsys, ws, paper_at, monkeypatch, tmp_path):
    paper_at("reviews")
    monkeypatch.setenv("PAPERDESK_HOME", str(tmp_path / "other"))
    for argv in (["--data", str(ws.root), "list"], [f"--data={ws.root}", "list"], ["list", "--data", str(ws.root)]):
        assert "lantern" in run(capsys, *argv)[1], argv
    assert cli._with_command(["--data", "x"]) == cli._with_command(["serve", "--data", "x"]) == ["serve", "--data", "x"]
    assert cli._with_command([]) == ["serve"] and cli._with_command(["--port", "1"]) == ["serve", "--port", "1"]
    with pytest.raises(SystemExit) as end:
        cli.main(["--version"])
    assert end.value.code == 0 and paperdesk.__version__ in capsys.readouterr().out


def test_suggest_makes_no_estimate_when_they_are_off(capsys, ws, paper_at, catalogue):
    paper_at("awaiting")
    assert "with the current scores" in run(capsys, "suggest", "lantern", "--data", str(ws.root))[1]
    ws.save_settings({"show_estimates": False})
    assert "with the current scores" not in run(capsys, "suggest", "lantern", "--data", str(ws.root))[1]


@contextlib.contextmanager
def server(*options: str, command: str = "serve"):
    """`paperdesk serve` (or demo) in its own process, on a free port. The system chooses the port and the server says which:
    one that is looked for here could be taken by a test in another process before the server is up.

    The guard of conftest.py against the network does not reach another process, and the first start fetches the venue data.
    So its way out is a proxy on this computer that does not exist.
    """
    line = [sys.executable, "-m", "paperdesk", command, "--port", "0", "--no-browser", *options]
    env = {**os.environ, "https_proxy": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9", "no_proxy": ""}
    process = subprocess.Popen(line, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        said = process.stdout.readline()
        assert "is running at" in said, said + process.stdout.read()
        yield int(said.rpartition(":")[2])
        process.terminate()
        process.wait(timeout=20)
        if os.name != "nt":             # Windows ends a process without telling it
            assert process.returncode == 0, "SIGTERM should end the server in an orderly way"
    finally:
        process.kill()
        process.wait(timeout=20)
        process.stdout.close()


def fetch(port: int, path: str, method: str = "GET", body: str | None = None, **headers: str) -> tuple[int, str, dict]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    names = {k.replace("_", "-"): v for k, v in headers.items()}
    if body is not None:
        names["Content-Type"] = "application/x-www-form-urlencoded"
    connection.request(method, path, body, names)
    answer = connection.getresponse()
    text = answer.read().decode("utf-8", "replace")
    out = answer.status, text, dict(answer.getheaders())
    connection.close()
    return out


def test_the_real_server(ws, paper_at, catalogue, tmp_path):
    paper_at("reviews")
    with server("--data", str(ws.root)) as port:
        for path in ("/", "/papers/lantern", "/deadlines", "/venues", "/venues/ACL", "/import", "/settings", "/conflicts",
                     "/static/js/app.js", "/static/js/theme.js", "/static/css/app.css"):
            assert fetch(port, path)[0] == 200, path
        assert fetch(port, "/nope")[0] == 404
        assert fetch(port, "/", Host=f"evil.example:{port}")[0] == 400
        assert fetch(port, "/", Host="evil.example")[0] == 400
        status, page, headers = fetch(port, "/papers/lantern")
        token = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
        cookie = headers["Set-Cookie"].split(";")[0]
        assert fetch(port, "/papers/lantern/log", "POST", "text=no")[0] == 400
        assert fetch(port, "/papers/lantern/log", "POST", f"text=from+the+browser&_csrf={token}", Cookie=cookie)[0] == 302
        assert "Server" not in headers
    assert store.load(ws, "lantern")["log"][-1]["text"] == "from the browser"


def test_the_real_server_with_a_password(ws, tmp_path):
    (tmp_path / "pw").write_text("open sesame\n")
    with server("--data", str(ws.root), "--password-file", str(tmp_path / "pw")) as port:
        assert fetch(port, "/")[0] == 401
        assert fetch(port, "/", Authorization="Basic bWU6b3BlbiBzZXNhbWU=")[0] == 200


def test_https_that_a_web_server_in_front_provides(ws):
    """Only the scheme is taken from the proxy's headers: a foreign name does not get in with X-Forwarded-Host."""
    with server("--data", str(ws.root), "--allow-host", "papers.example.org") as port:
        warned = [text in fetch(port, path, Host="papers.example.org", **headers)[1]
                  for path, text in (("/settings", "not encrypted"), ("/openreview/connect", "without encryption"))
                  for headers in ({}, {"X_Forwarded_Proto": "https"})]
        assert warned == [True, False, True, False]
        assert fetch(port, "/", Host="evil.example", X_Forwarded_Host="papers.example.org")[0] == 400


def test_the_real_server_before_setup(tmp_path, monkeypatch):
    monkeypatch.delenv("PAPERDESK_HOME")
    with server() as port:
        status, _, headers = fetch(port, "/")
        assert status == 302 and headers["Location"] == "/setup" and fetch(port, "/setup")[0] == 200


def test_a_busy_port_is_explained(capsys, ws):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        code, _, err = run(capsys, "serve", "--port", str(busy.getsockname()[1]), "--no-browser", "--data", str(ws.root))
    assert code == 1 and "--port" in err


def test_a_second_start_takes_the_next_port_and_says_so(capsys, app, monkeypatch):
    """On Windows a second program can listen on a port that is in use; the two would then answer in turns."""
    import waitress.server
    monkeypatch.setattr(cli, "DEFAULT_PORT", random.randrange(20000, 30000))        # where no other test listens
    opened, made = [], waitress.server.create_server

    def create(*args, **options):               # listens at once, as the real one does when it runs
        opened.append(made(*args, **options))
        return opened[-1]
    monkeypatch.setattr(waitress.server, "create_server", create)
    try:
        ports = [cli.open_port(app, "127.0.0.1", None).effective_port for _ in range(2)]
        assert ports[0] != ports[1] and f"Port {ports[0]} is in use, perhaps by another Paperdesk." in capsys.readouterr().out
        monkeypatch.setattr(cli, "_answers", lambda port: True)
        with pytest.raises(ActionError, match="are all in use"):
            cli.open_port(app, "127.0.0.1", None)
    finally:
        for one in opened:
            one.close()


def test_the_real_demo(tmp_path):
    with server(command="demo") as port:
        status, page, _ = fetch(port, "/")
        assert status == 200 and "Tidepool" in page
        assert fetch(port, "/papers/tidepool")[0] == 200
    assert not (tmp_path / "data").exists() and not (tmp_path / "config").exists()      # nothing of the user's was touched


# ---------------------------------------------------------------- around the server, without a real one
class FakeSync:
    """Stands in for gitsync.Sync and notes what is done with it."""

    def __init__(self, ws, cfg):
        self.done: list[str] = []
        FakeSync.last = self

    def start(self):
        self.done.append("start")

    def stop(self):
        self.done.append("stop")

    def on_change(self, message):
        self.done.append(message)

    def state(self):
        return {"mode": "off", "status": "off", "message": "", "ahead": 0, "last": None, "remote": "", "conflicts": 0}


class FakeServer:
    effective_port = 8730

    def __init__(self, while_running):
        self.run = while_running

    def close(self):
        pass


@pytest.fixture
def fake_serve(ws, monkeypatch):
    """fake_serve(action) runs `paperdesk serve` with a server that only does `action(app)`; returns the exit code."""
    monkeypatch.setattr("paperdesk.gitsync.Sync", FakeSync)
    FakeSync.last = None

    def serve(action=lambda app: None) -> int:
        monkeypatch.setattr(cli, "open_port", lambda app, host, port: FakeServer(lambda: action(app)))
        return cli.main(["serve", "--no-browser", "--data", str(ws.root)])
    return serve


def test_sync_runs_while_the_server_does(ws, fake_serve):
    assert fake_serve(lambda app: store.create(ws_of(app), "lantern", "Lantern")) == 0
    assert FakeSync.last.done == ["start", "Lantern: Paper added", "stop"]


def ws_of(app) -> Workspace:
    return app.extensions["paperdesk"]["ws"]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such signals")
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_signal_stops_the_sync_too(fake_serve, name):
    before = signal.getsignal(getattr(signal, name))
    with pytest.raises(SystemExit) as end:
        fake_serve(lambda app: os.kill(os.getpid(), getattr(signal, name)) or time.sleep(5))
    assert end.value.code == 0 and FakeSync.last.done == ["start", "stop"]
    assert signal.getsignal(getattr(signal, name)) == before


def test_the_sync_of_the_users_own_folder_stops_when_the_demo_is_open(fake_serve):
    def open_demo(app) -> None:
        box = app.extensions["paperdesk"]
        box["own"], box["sync"] = {"sync": box["sync"]}, None
    fake_serve(open_demo)
    assert FakeSync.last.done == ["start", "stop"]


def test_a_sync_that_fails_does_not_keep_the_papers_away(fake_serve, monkeypatch):
    def fail(self):
        raise RuntimeError("no such thing")
    monkeypatch.setattr(FakeSync, "start", fail)
    seen = []
    assert fake_serve(lambda app: seen.append(app.extensions["paperdesk"]["sync"])) == 0 and seen == [None]


def test_the_first_start_fetches_the_venue_data(ws, fake_serve, monkeypatch):
    asked = []
    monkeypatch.setattr(venues, "refresh_in_background", lambda folder: asked.append(folder.root))
    fake_serve()
    assert asked == [ws.root]


def test_a_later_start_fetches_only_what_is_old(ws, catalogue, fake_serve, monkeypatch):
    asked = []
    monkeypatch.setattr(venues, "refresh_in_background", lambda folder: asked.append(folder.root))
    for days, count in ((0, 0), (6, 0), (8, 1)):
        fetched = dt.datetime.now(venues.UTC) - dt.timedelta(days=days)
        venues.catalog_file(ws).write_text(json.dumps({**catalogue, "fetched": fetched.isoformat()}), encoding="utf-8")
        fake_serve()
        assert len(asked) == count, days


def test_python_without_certificates_uses_those_of_the_mac(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", "")         # so that it is put back afterwards
    monkeypatch.delenv("SSL_CERT_FILE")
    for system, known, used in (("linux", None, None), ("darwin", "/x/cert.pem", None), ("darwin", None, "/etc/ssl/cert.pem")):
        monkeypatch.setattr(cli, "sys", SimpleNamespace(platform=system))
        monkeypatch.setattr(cli.ssl, "get_default_verify_paths", lambda known=known: SimpleNamespace(cafile=known))
        cli.find_certificates()
        assert os.environ.get("SSL_CERT_FILE") == used
