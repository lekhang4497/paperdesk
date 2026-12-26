"""config.yaml of this computer, and where the data folder is looked for."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from paperdesk.errors import ActionError
from paperdesk.userconfig import UserConfig, config_dir, resolve_data_dir


def test_first_load_makes_the_keys_and_keeps_them(cfg):
    assert len(cfg.data["import_key"]) >= 32 and len(cfg.data["secret_key"]) >= 32
    assert cfg.data["import_key"] != cfg.data["secret_key"]
    again = UserConfig.load()
    assert again.data == cfg.data and again.path == config_dir() / "config.yaml"
    assert cfg.data["sync"]["mode"] == "off" and cfg.data["hosts"] == []


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such permissions")
def test_only_the_user_can_read_it(cfg):
    assert cfg.path.stat().st_mode & 0o777 == 0o600
    cfg.path.chmod(0o644)                       # as after a restore from a backup
    assert UserConfig.load().data == cfg.data and cfg.path.stat().st_mode & 0o777 == 0o600


def test_odd_values_are_replaced_and_unknown_ones_kept(cfg):
    cfg.path.write_text(f"sync: nonsense\nhosts: my-desktop\nopenreview: {{name: Ada}}\nfuture: 1\n"
                        f"secret_key: {cfg.data['secret_key']}\n")
    data = UserConfig.load().data
    assert data["sync"] == {"mode": "off", "remote": "", "login": ""} and data["hosts"] == []
    assert data["openreview"]["name"] == "Ada" and data["openreview"]["emails"] == [] and data["future"] == 1
    assert data["secret_key"] == cfg.data["secret_key"]


@pytest.mark.parametrize("text", ["sync: [\n", "- a\n"])
def test_a_broken_file_is_reported_and_not_overwritten(cfg, text):
    cfg.path.write_text(text)
    with pytest.raises(ActionError, match="config.yaml"):
        UserConfig.load()
    assert cfg.path.read_text() == text


def test_data_folder_lookup_order(cfg, monkeypatch, tmp_path):
    cfg.data["data_dir"] = str(tmp_path / "from-config")
    assert resolve_data_dir(str(tmp_path / "flag"), cfg) == tmp_path / "flag"
    assert resolve_data_dir(None, cfg) == tmp_path / "data"                 # $PAPERDESK_HOME of the fixture
    monkeypatch.delenv("PAPERDESK_HOME")
    assert resolve_data_dir(None, cfg) == tmp_path / "from-config"
    cfg.data["data_dir"] = "~/Papers"
    assert resolve_data_dir(None, cfg) == Path.home() / "Papers"
    cfg.data["data_dir"] = None
    assert resolve_data_dir(None, cfg) is None
