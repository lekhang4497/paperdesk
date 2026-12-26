"""Tokens: environment, keyring, private file. The keyring is a fake one; no test opens the real one."""
from __future__ import annotations

import json
import logging
import os
import stat
import sys
import time
import types

import pytest

from paperdesk import vault
from paperdesk.errors import ActionError
from paperdesk.userconfig import config_dir

TOKEN = "dummy-token-1"


class FakeKeyring:
    priority = 5

    def __init__(self, limit: int = 10_000):
        self.kept: dict[tuple[str, str], str] = {}
        self.locked = False
        self.limit = limit

    def _open(self) -> None:
        if self.locked:
            raise RuntimeError(f"locked, and the value was {TOKEN}")

    def get_password(self, service, user):
        self._open()
        return self.kept.get((service, user))

    def set_password(self, service, user, value):
        self._open()
        self.kept[service, user] = value[: self.limit]

    def delete_password(self, service, user):
        self._open()
        del self.kept[service, user]


@pytest.fixture
def keyring(monkeypatch) -> FakeKeyring:
    ring = FakeKeyring()
    monkeypatch.setitem(sys.modules, "keyring", types.SimpleNamespace(get_keyring=lambda: ring))
    return ring


@pytest.fixture
def no_keyring(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "keyring", None)       # `import keyring` fails


def secrets_file() -> dict:
    return json.loads((config_dir() / "secrets.json").read_text())


# ---------------------------------------------------------------- the private file
def test_without_a_keyring_the_token_goes_into_a_private_file(no_keyring):
    assert (vault.get("github"), vault.where("github")) == (None, None)
    assert vault.put("github", f"  {TOKEN}\n") == "file"
    assert (vault.get("github"), vault.where("github")) == (TOKEN, "file")
    if os.name == "posix":
        assert stat.S_IMODE((config_dir() / "secrets.json").stat().st_mode) == 0o600
    vault.put("overleaf", "another-dummy")
    vault.remove("github")
    assert vault.get("github") is None and vault.get("overleaf") == "another-dummy"
    vault.remove("github")          # twice is fine


@pytest.mark.skipif(os.name != "posix", reason="permissions of POSIX systems")
def test_a_file_that_others_can_read_is_made_private_again(no_keyring):
    vault.put("github", TOKEN)
    (config_dir() / "secrets.json").chmod(0o644)
    assert vault.get("github") == TOKEN
    assert stat.S_IMODE((config_dir() / "secrets.json").stat().st_mode) == 0o600


def test_a_broken_file_holds_no_token(no_keyring):
    config_dir().mkdir(parents=True, exist_ok=True)
    (config_dir() / "secrets.json").write_text("{not json")
    assert vault.get("github") is None and vault.where("github") is None
    assert vault.put("github", TOKEN) == "file" and vault.get("github") == TOKEN


@pytest.mark.parametrize("value", ["", "short", "two words here", "line\nbreak-in-it", "x" * 9000, "tökenwithumlaut"])
def test_what_cannot_be_a_token_is_refused_without_repeating_it(no_keyring, value):
    with pytest.raises(ActionError) as caught:
        vault.put("github", value)
    assert not value or value not in str(caught.value)
    assert vault.where("github") is None


def test_only_known_names():
    for call in (vault.get, vault.remove, vault.where):
        with pytest.raises(ValueError):
            call("password")


# ---------------------------------------------------------------- the environment
def test_the_environment_wins(no_keyring, monkeypatch):
    vault.put("overleaf", TOKEN)
    monkeypatch.setenv("PAPERDESK_OVERLEAF_TOKEN", "from-the-environment")
    assert (vault.get("overleaf"), vault.where("overleaf")) == ("from-the-environment", "environment")
    monkeypatch.setenv("PAPERDESK_OVERLEAF_TOKEN", " ")
    assert vault.where("overleaf") == "file"


# ---------------------------------------------------------------- the keyring
def test_with_a_keyring_the_file_only_says_where_the_token_is(keyring):
    assert vault.put("openreview", TOKEN) == "keyring"
    assert (vault.get("openreview"), vault.where("openreview")) == (TOKEN, "keyring")
    assert list(keyring.kept.values()) == [TOKEN]
    assert TOKEN not in json.dumps(secrets_file())
    vault.remove("openreview")
    assert keyring.kept == {} and vault.where("openreview") is None


def test_moving_from_the_file_to_the_keyring(keyring):
    keyring.locked = True
    assert vault.put("github", "older-dummy-token") == "file"
    keyring.locked = False
    assert vault.put("github", TOKEN) == "keyring"
    assert "older-dummy-token" not in json.dumps(secrets_file()) and vault.get("github") == TOKEN


def test_a_token_that_the_keyring_cuts_off_goes_into_the_file(keyring):
    keyring.limit = 5
    assert vault.put("openreview", TOKEN) == "file"
    assert vault.get("openreview") == TOKEN and keyring.kept == {}


def test_a_last_resort_backend_is_not_used(keyring, monkeypatch):
    monkeypatch.setattr(FakeKeyring, "priority", 0)
    assert vault.put("github", TOKEN) == "file"


def test_a_locked_keyring_is_not_the_same_as_no_token(keyring, caplog):
    vault.put("github", TOKEN)
    keyring.locked = True
    with caplog.at_level(logging.DEBUG):
        for call in (vault.get, vault.remove):
            with pytest.raises(ActionError, match="did not open") as caught:
                call("github")
            assert TOKEN not in str(caught.value) and caught.value.__cause__ is None
    assert TOKEN not in caplog.text
    assert vault.where("github") == "keyring"


def test_a_token_that_was_deleted_in_the_keyring(keyring):
    vault.put("github", TOKEN)
    keyring.kept.clear()
    assert vault.get("github") is None
    vault.remove("github")
    assert vault.where("github") is None


def test_a_keyring_that_waits_for_a_password_nobody_sees(keyring, monkeypatch):
    vault.put("github", TOKEN)
    monkeypatch.setattr(vault, "KEYRING_TIMEOUT", 0.05)
    monkeypatch.setattr(keyring, "get_password", lambda *args: time.sleep(1))
    begin = time.monotonic()
    with pytest.raises(ActionError, match="did not open"):
        vault.get("github")
    assert time.monotonic() - begin < 0.9


def test_a_second_installation_has_its_own_entry(keyring, monkeypatch, tmp_path):
    vault.put("github", TOKEN)
    monkeypatch.setenv("PAPERDESK_CONFIG", str(tmp_path / "other"))
    vault.put("github", "second-dummy")
    monkeypatch.setenv("PAPERDESK_CONFIG", str(tmp_path / "config"))
    assert vault.get("github") == TOKEN
