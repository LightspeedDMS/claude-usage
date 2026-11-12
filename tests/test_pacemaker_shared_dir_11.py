"""Issue #11: PaceMakerReader follows pace-maker's shared_data_dir (#187).

Real files and real SQLite under a temp HOME; no mocks.
"""

import getpass
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from rich.text import Text

from claude_usage.code_mode.display import (
    render_activity_panel,
    render_agent_line,
)
from claude_usage.code_mode.pacemaker_integration import PaceMakerReader
from claude_usage.code_mode.shared_data_dir import (
    OS_USER_MAX_LEN,
    SANITIZE_DEFAULT_MAX_LEN,
)

TOO_LONG = SANITIZE_DEFAULT_MAX_LEN * 4


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".claude-pace-maker").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def shared(tmp_path):
    d = tmp_path / "shared"
    d.mkdir()
    return d


def _config(home: Path, **extra) -> None:
    cfg = {"enabled": True}
    cfg.update(extra)
    (home / ".claude-pace-maker" / "config.json").write_text(json.dumps(cfg))


def _seed_registry(directory: Path, *agents, with_os_user=True, actions=()):
    """Create session_registry.db in ``directory``.

    agents: dicts with agent_id, root, role, sub, os_user.
    actions: (agent_id, tool_name, target) tuples.
    """
    extra = ", os_user TEXT" if with_os_user else ""
    now = time.time()
    with closing(sqlite3.connect(str(directory / "session_registry.db"))) as conn:
        conn.execute(
            "CREATE TABLE agents (agent_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,"
            " role TEXT NOT NULL, subagent_type TEXT, workspace_root TEXT NOT NULL,"
            " start_time REAL NOT NULL, last_seen REAL NOT NULL, ended_at REAL"
            + extra
            + ")"
        )
        conn.execute(
            "CREATE TABLE agent_actions (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " agent_id TEXT NOT NULL, tool_name TEXT NOT NULL, target TEXT NOT NULL,"
            " ts REAL NOT NULL)"
        )
        for a in agents:
            cols = "agent_id,session_id,role,subagent_type,workspace_root,start_time,last_seen"
            vals = [
                a["agent_id"],
                "s-1",
                a.get("role", "root"),
                a.get("sub"),
                a["root"],
                now - 5,
                now,
            ]
            if with_os_user:
                cols += ",os_user"
                vals.append(a.get("os_user"))
            conn.execute(
                f"INSERT INTO agents ({cols}) VALUES ({','.join('?' * len(vals))})",
                vals,
            )
        for agent_id, tool, target in actions:
            conn.execute(
                "INSERT INTO agent_actions (agent_id, tool_name, target, ts)"
                " VALUES (?,?,?,?)",
                (agent_id, tool, target, now),
            )
        conn.commit()


def _usage_db(path: Path, blockages: int = 0, governance=()) -> None:
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute(
            "CREATE TABLE blockage_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " timestamp INTEGER, category TEXT, reason TEXT, hook_type TEXT,"
            " session_id TEXT, details TEXT)"
        )
        conn.execute(
            "CREATE TABLE governance_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " timestamp REAL, event_type TEXT, project_name TEXT, session_id TEXT,"
            " feedback_text TEXT)"
        )
        for _ in range(blockages):
            conn.execute(
                "INSERT INTO blockage_events (timestamp, category) VALUES (?, ?)",
                (int(time.time()), "intent_validation"),
            )
        for row in governance:
            conn.execute(
                "INSERT INTO governance_events (timestamp, event_type, project_name,"
                " session_id, feedback_text) VALUES (?,?,?,?,?)",
                (time.time(),) + tuple(row),
            )
        conn.commit()


class TestDefaultInstallUnchanged:
    def test_paths_are_per_user(self, home):
        r = PaceMakerReader()
        pm = home / ".claude-pace-maker"
        assert r.db_path == pm / "usage.db"
        assert r.registry_path == pm / "session_registry.db"
        assert r.shared_data_dir_error() is None

    def test_null_setting_is_per_user(self, home):
        _config(home, shared_data_dir=None)
        assert PaceMakerReader().db_path == home / ".claude-pace-maker" / "usage.db"

    def test_explicit_db_path_override_still_works(self, home, tmp_path):
        r = PaceMakerReader()
        r.db_path = tmp_path / "custom.db"
        assert r.db_path == tmp_path / "custom.db"


class TestSharedPaths:
    def test_monitoring_dbs_come_from_shared_dir(self, home, shared):
        _config(home, shared_data_dir=str(shared))
        r = PaceMakerReader()
        assert r.db_path == shared / "usage.db"
        assert r.registry_path == shared / "session_registry.db"

    def test_everything_else_stays_per_user(self, home, shared):
        _config(home, shared_data_dir=str(shared))
        r = PaceMakerReader()
        pm = home / ".claude-pace-maker"
        assert r.config_path == pm / "config.json"
        assert r.state_path == pm / "state.json"
        assert r.pm_dir == pm

    def test_setting_change_is_followed_without_restart(self, home, shared):
        r = PaceMakerReader()
        assert r.db_path.parent == home / ".claude-pace-maker"
        _config(home, shared_data_dir=str(shared))
        assert r.db_path.parent == shared

    def test_blockage_stats_read_shared_db_not_stale_per_user_db(self, home, shared):
        _usage_db(home / ".claude-pace-maker" / "usage.db", blockages=1)
        _usage_db(shared / "usage.db", blockages=4)
        _config(home, shared_data_dir=str(shared))
        assert PaceMakerReader().get_blockage_stats()["total"] == 4

    def test_agent_tree_read_from_shared_registry(self, home, shared):
        _seed_registry(
            home / ".claude-pace-maker", {"agent_id": "a-old", "root": "/w/stale"}
        )
        _seed_registry(shared, {"agent_id": "a-new", "root": "/w/shared-proj"})
        _config(home, shared_data_dir=str(shared))
        tree = PaceMakerReader().get_active_agent_tree()
        assert [n["workspace_root"] for n in tree] == ["/w/shared-proj"]


class TestNoSilentFallback:
    @pytest.mark.parametrize(
        "setting", ["relative/dir", "", 7, "MISSING_DIR", "PER_USER"]
    )
    def test_bad_setting_gives_error_and_no_per_user_data(
        self, home, tmp_path, setting
    ):
        pm = home / ".claude-pace-maker"
        _usage_db(pm / "usage.db", blockages=3)
        _seed_registry(pm, {"agent_id": "a-stale", "root": "/w/stale"})
        if setting == "MISSING_DIR":
            setting = str(tmp_path / "does-not-exist")
        elif setting == "PER_USER":
            setting = str(pm)
        _config(home, shared_data_dir=setting)
        r = PaceMakerReader()
        assert r.shared_data_dir_error()
        assert r.get_blockage_stats() is None
        assert r.get_active_agent_tree() is None
        assert r.get_governance_events() == []
        assert r.get_recent_activity() == []
        assert r.db_path != pm / "usage.db"
        assert r.registry_path != pm / "session_registry.db"

    def test_get_status_carries_the_error(self, home, tmp_path):
        _config(home, shared_data_dir=str(tmp_path / "does-not-exist"))
        status = PaceMakerReader().get_status()
        assert status["has_data"] is False
        assert "does not exist" in status["shared_data_dir_error"]

    def test_symlinked_shared_db_is_refused(self, home, shared, tmp_path):
        _usage_db(tmp_path / "elsewhere.db", blockages=2)
        (shared / "usage.db").symlink_to(tmp_path / "elsewhere.db")
        _config(home, shared_data_dir=str(shared))
        r = PaceMakerReader()
        assert "not a regular file" in r.shared_data_dir_error()
        assert r.get_blockage_stats() is None

    def test_missing_db_in_valid_shared_dir_is_just_no_data(self, home, shared):
        _config(home, shared_data_dir=str(shared))
        r = PaceMakerReader()
        assert r.shared_data_dir_error() is None
        assert r.get_blockage_stats() is None
        assert r.get_active_agent_tree() is None


class TestReadOnlyAccess:
    def test_reads_work_without_write_access_to_shared_dir(self, home, shared):
        _usage_db(shared / "usage.db", blockages=1)
        _seed_registry(shared, {"agent_id": "a-1", "root": "/w/p"})
        for f in shared.iterdir():
            f.chmod(0o444)
        shared.chmod(0o555)
        try:
            _config(home, shared_data_dir=str(shared))
            r = PaceMakerReader()
            assert r.get_blockage_stats()["total"] == 1
            assert r.get_governance_events() == []
            assert len(r.get_active_agent_tree()) == 1
        finally:
            shared.chmod(0o755)


class TestUntrustedRows:
    def test_tree_fields_are_sanitised(self, home, shared):
        evil = "x\x1b[31m\nINJECT\x07" + "y" * TOO_LONG
        _seed_registry(
            shared,
            {"agent_id": "a-1", "root": evil},
            {"agent_id": "a-2", "root": "/w/ok", "role": "sub", "sub": evil},
            actions=[("a-1", evil, evil)],
        )
        _config(home, shared_data_dir=str(shared))
        tree = PaceMakerReader().get_active_agent_tree()
        blob = json.dumps(tree)
        assert "\\u001b" not in blob and "\\u0007" not in blob and "\\n" not in blob
        for node in tree:
            assert len(node["workspace_root"]) <= SANITIZE_DEFAULT_MAX_LEN
            for sub in node["subagents"]:
                assert len(sub["subagent_type"]) <= SANITIZE_DEFAULT_MAX_LEN
            for a in node["actions"]:
                assert len(a["target"]) <= SANITIZE_DEFAULT_MAX_LEN
                assert len(a["tool_name"]) <= SANITIZE_DEFAULT_MAX_LEN

    def test_governance_event_fields_are_sanitised(self, home, shared):
        _usage_db(
            shared / "usage.db",
            governance=[("IV\x1b[2J", "p\nq", "s\x00", "line1\nline2\x1b[0m")],
        )
        _config(home, shared_data_dir=str(shared))
        ev = PaceMakerReader().get_governance_events()[0]
        assert ev["event_type"] == "IV"
        assert ev["project_name"] == "p q"
        assert ev["session_id"] == "s"
        # feedback is multi-line by design: newlines kept, escapes stripped
        assert ev["feedback_text"] == "line1\nline2"

    def test_markup_in_untrusted_names_cannot_break_rendering(self):
        node = {
            "workspace_root": "/w/[/oops][bold]x",
            "status": "active",
            "actions": [{"tool_name": "Bash", "target": "[/nope]", "ts": 1}],
            "subagents": [{"subagent_type": "[/bad]", "status": "active"}],
        }
        for line in render_activity_panel([node]):
            Text.from_markup(line)  # must not raise MarkupError
        Text.from_markup(render_agent_line(node))


class TestOsUser:
    def test_foreign_os_user_is_exposed_and_rendered(self, home, shared):
        _seed_registry(shared, {"agent_id": "a-1", "root": "/w/proj", "os_user": "dev"})
        _config(home, shared_data_dir=str(shared))
        tree = PaceMakerReader().get_active_agent_tree()
        assert tree[0]["os_user"] == "dev"
        assert "@dev" in render_agent_line(tree[0])

    def test_own_user_and_null_are_not_shown(self, home, shared):
        _seed_registry(
            shared,
            {"agent_id": "a-1", "root": "/w/mine", "os_user": getpass.getuser()},
            {"agent_id": "b-1", "root": "/w/old", "os_user": None},
        )
        _config(home, shared_data_dir=str(shared))
        for node in PaceMakerReader().get_active_agent_tree():
            assert "os_user" not in node
            assert "@" not in render_agent_line(node)

    def test_old_registry_without_os_user_column_still_works(self, home):
        _seed_registry(
            home / ".claude-pace-maker",
            {"agent_id": "a-1", "root": "/w/legacy"},
            with_os_user=False,
        )
        tree = PaceMakerReader().get_active_agent_tree()
        assert tree[0]["workspace_root"] == "/w/legacy"

    def test_os_user_is_sanitised_and_bounded(self, home, shared):
        _seed_registry(
            shared,
            {"agent_id": "a-1", "root": "/w/p", "os_user": "bob\x1b[31m\nroot" + "z" * 200},
        )
        _config(home, shared_data_dir=str(shared))
        user = PaceMakerReader().get_active_agent_tree()[0]["os_user"]
        assert "\x1b" not in user and "\n" not in user
        assert len(user) <= OS_USER_MAX_LEN
