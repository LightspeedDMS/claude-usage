"""Issue #11: token_cost_analyzer --db-path default follows shared_data_dir."""

import json
import sys

import pytest

pytest.importorskip("numpy")

from claude_usage.tools.token_cost_analyzer import cli  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".claude-pace-maker").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setattr(sys, "argv", ["token-cost-analyzer"])
    return h


def _config(home, **cfg) -> None:
    (home / ".claude-pace-maker" / "config.json").write_text(json.dumps(cfg))


def test_default_is_per_user_usage_db(home):
    assert cli._parse_args().db_path == str(home / ".claude-pace-maker" / "usage.db")


def test_shared_dir_usage_db_is_the_default_when_configured(home, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    _config(home, shared_data_dir=str(shared))
    assert cli._parse_args().db_path == str(shared / "usage.db")


def test_explicit_db_path_wins_even_with_bad_setting(home, monkeypatch):
    _config(home, shared_data_dir="relative")
    monkeypatch.setattr(sys, "argv", ["x", "--db-path", "/tmp/explicit.db"])
    assert cli._parse_args().db_path == "/tmp/explicit.db"


def test_invalid_setting_exits_with_error_not_per_user_db(home, capsys):
    _config(home, shared_data_dir="relative")
    with pytest.raises(SystemExit) as exc:
        cli._parse_args()
    assert exc.value.code != 0
    assert "absolute" in capsys.readouterr().err


def test_missing_shared_dir_exits_with_error(home, tmp_path, capsys):
    _config(home, shared_data_dir=str(tmp_path / "nope"))
    with pytest.raises(SystemExit):
        cli._parse_args()
    assert "does not exist" in capsys.readouterr().err
