"""Issue #11 integration: DBs written by the real pace-maker are read back.

pace-maker's own code (database.py, session_registry) runs in a subprocess
under a temp HOME with shared_data_dir configured; the monitor then reads the
result. Skipped when pace-maker's source tree is not available.
"""

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from contextlib import closing
from pathlib import Path

import pytest

from claude_usage.code_mode.pacemaker_integration import PaceMakerReader

PM_SRC = Path(
    os.environ.get(
        "CLAUDE_USAGE_TEST_PACEMAKER_SRC",
        str(Path.home() / "Dev" / "claude-pace-maker" / "src"),
    )
)

pytestmark = pytest.mark.skipif(
    not (PM_SRC / "pacemaker" / "data_dir.py").is_file(),
    reason="pace-maker with shared data dir support (#187) not available",
)

WRITER = textwrap.dedent(
    """
    import os, time
    from pacemaker import database
    from pacemaker.session_registry import registry
    from pacemaker.data_dir import monitoring_db_path

    usage = monitoring_db_path("usage.db")
    reg = monitoring_db_path("session_registry.db")
    assert database.initialize_database(usage)
    database.record_blockage(usage, "intent_validation", "r", "pre_tool_use", "s1")
    database.record_blockage(usage, "intent_validation", "r", "pre_tool_use", "s1")
    database.record_governance_event(usage, "IV", "projX", "s1", "needs work")
    registry.register_agent("agent-1", "sess-1", "root", "/work/projX", reg)
    registry.record_action("agent-1", "Edit", {"file_path": "/work/projX/a.py"},
                           time.time(), reg)
    from pacemaker.usage_model import UsageModel
    UsageModel(db_path=usage).store_api_response({
        "five_hour": {"utilization": 12.5, "resets_at": "2099-01-01T00:00:00+00:00"},
        "seven_day": {"utilization": 30.0, "resets_at": "2099-01-02T00:00:00+00:00"},
    })
    """
)


@pytest.fixture
def shared_setup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    pm = home / ".claude-pace-maker"
    pm.mkdir(parents=True)
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o770)
    (pm / "config.json").write_text(
        json.dumps({"enabled": True, "shared_data_dir": str(shared)})
    )
    env = dict(os.environ, HOME=str(home), PYTHONPATH=str(PM_SRC),
               PACEMAKER_TEST_MODE="1")
    result = subprocess.run(
        [sys.executable, "-c", WRITER], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    (pm / "install_source").write_text(str(PM_SRC.parent))
    monkeypatch.setenv("HOME", str(home))
    return home, shared


def test_pacemaker_wrote_the_dbs_into_the_shared_dir(shared_setup):
    home, shared = shared_setup
    assert (shared / "usage.db").is_file()
    assert (shared / "session_registry.db").is_file()
    assert not (home / ".claude-pace-maker" / "usage.db").exists()
    assert not (home / ".claude-pace-maker" / "session_registry.db").exists()


def test_monitor_reads_blockages_governance_and_agents(shared_setup):
    reader = PaceMakerReader()
    assert reader.shared_data_dir_error() is None
    assert reader.get_blockage_stats()["total"] == 2
    event = reader.get_governance_events()[0]
    assert (event["event_type"], event["project_name"]) == ("IV", "projX")
    tree = reader.get_active_agent_tree()
    assert [n["workspace_root"] for n in tree] == ["/work/projX"]
    assert tree[0]["actions"][0]["tool_name"] == "Edit"
    assert "os_user" not in tree[0]  # written by the current user


def test_usage_model_path_works_in_shared_mode(shared_setup):
    # UsageModel is pace-maker's own reader/writer (it may create/migrate the
    # shared DB like any hook); the monitor reaches it via _usage_model().
    reader = PaceMakerReader()
    usage = reader._get_latest_usage()
    assert usage is not None
    assert usage["five_hour_util"] == 12.5
    assert usage["seven_day_util"] == 30.0
    assert reader.is_fallback_active() is False
    assert reader.get_status()["has_data"] is True


def test_other_os_user_rows_are_labelled(shared_setup):
    _, shared = shared_setup
    with closing(sqlite3.connect(str(shared / "session_registry.db"))) as conn:
        conn.execute("UPDATE agents SET os_user = 'claudedev'")
        conn.commit()
    tree = PaceMakerReader().get_active_agent_tree()
    assert tree[0]["os_user"] == "claudedev"
