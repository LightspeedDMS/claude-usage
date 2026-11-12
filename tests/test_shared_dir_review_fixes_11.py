"""Issue #11 code-review fixes (H1, H2, M1-M3, L1-L4).

Real files and real SQLite under a temp HOME; no test doubles.
"""

import json
import os
import pwd
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from rich.text import Text

from claude_usage.code_mode.display import (
    UsageRenderer,
    _md_to_rich,
)
from claude_usage.code_mode.monitor import CodeMonitor
from claude_usage.code_mode.pacemaker_integration import PaceMakerReader
from claude_usage.code_mode.shared_data_dir import (
    SharedDataDirError,
    check_monitoring_dir,
    confirm_same_file,
    current_os_user,
    ensure_regular_db,
    resolve_monitoring_dir,
)

from tests.test_pacemaker_shared_dir_11 import _seed_registry
from tests.viz_regression_helpers import _make_pacemaker_status, _render_to_str

NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
INVALID_SENTINEL = "/nonexistent/claude-usage-invalid-shared_data_dir"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".claude-pace-maker").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def pm_dir(home):
    return home / ".claude-pace-maker"


@pytest.fixture
def shared(tmp_path):
    d = tmp_path / "shared"
    d.mkdir()
    return d


@pytest.fixture
def core():
    pytest.importorskip("numpy")
    from claude_usage.tools.token_cost_analyzer import core as core_module

    return core_module


def _config(home: Path, **extra) -> None:
    cfg = {"enabled": True}
    cfg.update(extra)
    (home / ".claude-pace-maker" / "config.json").write_text(json.dumps(cfg))


def _blockage_db(path: Path, *categories: str) -> None:
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute(
            "CREATE TABLE blockage_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " timestamp INTEGER, category TEXT, reason TEXT, hook_type TEXT,"
            " session_id TEXT, details TEXT)"
        )
        for cat in categories:
            conn.execute(
                "INSERT INTO blockage_events (timestamp, category) VALUES (?, ?)",
                (int(time.time()), cat),
            )
        conn.commit()


# ---------------------------------------------------------------- H1 -------
class TestForgedBlockageCategory:
    @pytest.mark.parametrize(
        "cat", ["[/]", "\x1b[2J", "has space", "x" * 65, "UPPER", "a\nb", ""]
    )
    def test_forged_category_is_dropped(self, home, shared, cat):
        _blockage_db(shared / "usage.db", cat, "intent_validation")
        _config(home, shared_data_dir=str(shared))
        stats = PaceMakerReader().get_blockage_stats()
        assert cat not in stats
        assert stats["total"] == 1

    def test_legit_unknown_category_is_still_listed(self, home, shared):
        _blockage_db(shared / "usage.db", "future_cat_2")
        _config(home, shared_data_dir=str(shared))
        stats = PaceMakerReader().get_blockage_stats()
        assert stats["future_cat_2"] == 1 and stats["total"] == 1

    def test_labels_cannot_break_the_bottom_section(self):
        out = _render_to_str(
            UsageRenderer().render_bottom_section(
                _make_pacemaker_status(), {"[/]": 3, "[bold]x": 1, "Total": 4}
            )
        )
        assert "[/]" in out and "[bold]x" in out and "Total" in out


# ---------------------------------------------------------------- H2 -------
class TestFeedbackMarkupEscaping:
    def test_backslash_bracket_stays_literal_text(self):
        rendered = Text.from_markup(_md_to_rich("ok \\[/] tail"))
        assert rendered.plain == "ok \\[/] tail"

    def test_bold_and_code_formatting_still_works(self):
        assert _md_to_rich("**b** `c`") == "[bold]b[/bold] [cyan]c[/cyan]"

    @pytest.mark.parametrize(
        "feedback",
        ["ok \\[/] tail", "```\nok \\[/] tail\n```", "- item \\[/] tail", "[/] tail"],
    )
    def test_event_feed_survives_hostile_feedback(self, feedback):
        event = {
            "event_type": "IV",
            "project_name": "p",
            "feedback_text": feedback,
            "timestamp": time.time(),
        }
        out = _render_to_str(UsageRenderer().render_event_feed([event], 60))
        assert "[/]" in out and "tail" in out


class TestGuardedDisplayRefresh:
    def test_display_failure_becomes_an_error_panel(self):
        # A half-built monitor genuinely fails inside get_display().
        monitor = CodeMonitor.__new__(CodeMonitor)
        out = _render_to_str(monitor._safe_get_display())
        assert "Display error" in out


# ---------------------------------------------------------------- M1 -------
class TestWritableDirRequired:
    @NOT_ROOT
    def test_r_x_dir_is_an_error(self, home, pm_dir, shared):
        shared.chmod(0o555)
        try:
            with pytest.raises(SharedDataDirError, match="not writable"):
                check_monitoring_dir(shared, pm_dir)
            _config(home, shared_data_dir=str(shared))
            reader = PaceMakerReader()
            assert "not writable" in reader.shared_data_dir_error()
            assert "not writable" in reader.get_status()["shared_data_dir_error"]
        finally:
            shared.chmod(0o755)

    def test_direct_sqlite_readers_open_shared_dbs_read_only(self, home, shared):
        _blockage_db(shared / "usage.db", "intent_validation")
        _config(home, shared_data_dir=str(shared))
        reader = PaceMakerReader()
        with closing(reader._open_db(reader.db_path)) as conn:
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE should_fail (a)")


# ---------------------------------------------------------------- M2 -------
class TestInvalidModeNeverBuildsUsageModel:
    @pytest.fixture
    def invalid(self, home):
        _config(home, shared_data_dir="relative/dir")
        return PaceMakerReader()

    def test_helper_returns_none(self, invalid):
        assert invalid._usage_model() is None

    def test_callers_do_nothing_and_create_nothing(self, pm_dir, invalid):
        before = sorted(os.listdir(pm_dir))
        assert invalid.is_fallback_active() is False
        assert invalid._get_latest_usage() is None
        assert invalid.get_status()["has_data"] is False
        monitor = CodeMonitor.__new__(CodeMonitor)
        monitor.pacemaker_reader = invalid
        assert monitor._refresh_from_model() is False
        assert sorted(os.listdir(pm_dir)) == before  # no log file, no db
        assert not os.path.exists(INVALID_SENTINEL)


# ---------------------------------------------------------------- M3 -------
def _snapshots_db(path: Path) -> None:
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute(
            "CREATE TABLE usage_snapshots (timestamp INTEGER,"
            " five_hour_util REAL, seven_day_util REAL)"
        )
        conn.execute("INSERT INTO usage_snapshots VALUES (1, 10.0, 20.0)")
        conn.commit()


class TestTokenAnalyzerLoadSnapshots:
    def test_untrusted_reads_existing_db(self, tmp_path, core):
        _snapshots_db(tmp_path / "usage.db")
        rows = core.load_snapshots(str(tmp_path / "usage.db"), untrusted=True)
        assert rows == [(1, 10.0, 20.0)]

    def test_untrusted_db_is_opened_read_only(self, tmp_path, core):
        _snapshots_db(tmp_path / "usage.db")
        with closing(core.open_untrusted_db(str(tmp_path / "usage.db"))) as conn:
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE should_fail (a)")

    def test_untrusted_missing_db_is_an_error_and_not_created(self, tmp_path, core):
        with pytest.raises(FileNotFoundError):
            core.load_snapshots(str(tmp_path / "usage.db"), untrusted=True)
        assert list(tmp_path.iterdir()) == []

    def test_untrusted_symlink_is_refused(self, tmp_path, core):
        _snapshots_db(tmp_path / "real.db")
        (tmp_path / "usage.db").symlink_to(tmp_path / "real.db")
        with pytest.raises(SharedDataDirError):
            core.load_snapshots(str(tmp_path / "usage.db"), untrusted=True)

    def test_untrusted_fifo_is_refused(self, tmp_path, core):
        os.mkfifo(tmp_path / "usage.db")
        with pytest.raises(SharedDataDirError):
            core.load_snapshots(str(tmp_path / "usage.db"), untrusted=True)

    def test_cli_marks_shared_default_untrusted(self, home, shared, core, monkeypatch):
        from claude_usage.tools.token_cost_analyzer import cli

        monkeypatch.setattr(sys, "argv", ["x"])
        assert cli._parse_args().untrusted_db is False
        _config(home, shared_data_dir=str(shared))
        assert cli._parse_args().untrusted_db is True


# ---------------------------------------------------------------- L1 -------
class TestFileIdentity:
    def test_identity_returned_and_none_when_missing(self, tmp_path):
        p = tmp_path / "usage.db"
        assert ensure_regular_db(p) is None
        p.write_text("x")
        st = os.stat(p)
        assert ensure_regular_db(p) == (st.st_dev, st.st_ino)

    def test_unchanged_file_confirms(self, tmp_path):
        p = tmp_path / "usage.db"
        p.write_text("x")
        # returns None and does not raise while the file is the same inode
        assert confirm_same_file(p, ensure_regular_db(p)) is None

    def test_replaced_file_is_refused(self, tmp_path):
        p = tmp_path / "usage.db"
        p.write_text("x")
        ident = ensure_regular_db(p)
        other = tmp_path / "other"
        other.write_text("y")
        os.replace(other, p)
        with pytest.raises(SharedDataDirError, match="replaced"):
            confirm_same_file(p, ident)

    def test_symlink_swapped_in_is_refused(self, tmp_path):
        p = tmp_path / "usage.db"
        p.write_text("x")
        ident = ensure_regular_db(p)
        p.unlink()
        p.symlink_to(tmp_path / "elsewhere")
        with pytest.raises(SharedDataDirError):
            confirm_same_file(p, ident)


# ---------------------------------------------------------------- L2 -------
class TestCurrentOsUser:
    def test_uses_passwd_not_environment(self, monkeypatch):
        real = pwd.getpwuid(os.getuid()).pw_name
        monkeypatch.setenv("LOGNAME", "mallory")
        monkeypatch.setenv("USER", "mallory")
        assert current_os_user() == real

    def test_env_spoof_cannot_hide_a_foreign_user(self, home, shared, monkeypatch):
        # The row's os_user equals the SPOOFED environment name, not the real
        # passwd user. If the environment were trusted the row would look like
        # "my own" and be hidden; with passwd it is correctly shown as foreign.
        monkeypatch.setenv("LOGNAME", "mallory")
        monkeypatch.setenv("USER", "mallory")
        _seed_registry(
            shared, {"agent_id": "a-1", "root": "/w/p", "os_user": "mallory"}
        )
        _config(home, shared_data_dir=str(shared))
        tree = PaceMakerReader().get_active_agent_tree()
        assert [n.get("os_user") for n in tree] == ["mallory"]


# ---------------------------------------------------------------- L3 -------
class TestSettingCacheAndErrorType:
    def test_shared_data_dir_error_is_an_oserror(self):
        assert issubclass(SharedDataDirError, OSError)

    def test_unchanged_config_identity_hits_the_cache(self, tmp_path, pm_dir):
        cfg = pm_dir / "config.json"
        a, b = str(tmp_path / "aaaa"), str(tmp_path / "bbbb")
        cfg.write_text(json.dumps({"shared_data_dir": a}))
        st = os.stat(cfg)
        assert resolve_monitoring_dir(pm_dir) == Path(a)
        cfg.write_text(json.dumps({"shared_data_dir": b}))  # same size
        os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns))
        assert resolve_monitoring_dir(pm_dir) == Path(a)  # cached on (mtime, size)
        cfg.write_text(json.dumps({"shared_data_dir": b + "x"}))  # size changes
        assert resolve_monitoring_dir(pm_dir) == Path(b + "x")

    def test_unparseable_config_is_cached_as_legacy_then_recovers(
        self, tmp_path, pm_dir
    ):
        cfg = pm_dir / "config.json"
        cfg.write_text("{broken")
        assert resolve_monitoring_dir(pm_dir) == pm_dir
        cfg.write_text(json.dumps({"shared_data_dir": str(tmp_path / "s")}))
        assert resolve_monitoring_dir(pm_dir) == tmp_path / "s"

    def test_callers_catching_only_sqlite_and_os_errors_survive_a_bad_setting(
        self, home, shared
    ):
        _blockage_db(shared / "usage.db", "intent_validation")
        reader = PaceMakerReader()
        reader.db_path = shared / "usage.db"  # explicit path ...
        _config(home, shared_data_dir="relative/dir")  # ... setting now invalid
        assert reader._read_codex_usage() is None
        assert reader.get_blockage_stats() is None


# ---------------------------------------------------------------- L4 -------
class TestPaceMakerWording:
    def test_resolver_errors_use_pace_maker_prefix(self, pm_dir):
        for value in ["rel/ative", "", str(pm_dir)]:
            (pm_dir / "config.json").write_text(json.dumps({"shared_data_dir": value}))
            with pytest.raises(SharedDataDirError, match=r"^pace-maker: "):
                resolve_monitoring_dir(pm_dir)

    def test_dir_and_file_errors_use_pace_maker_prefix(self, tmp_path, pm_dir):
        with pytest.raises(SharedDataDirError, match=r"^pace-maker: .*does not exist"):
            check_monitoring_dir(tmp_path / "nope", pm_dir)
        fifo = tmp_path / "usage.db"
        os.mkfifo(fifo)
        with pytest.raises(
            SharedDataDirError, match=r"^pace-maker: shared database file"
        ):
            ensure_regular_db(fifo)
