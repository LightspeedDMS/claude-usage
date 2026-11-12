"""Issue #11 re-review: markdown/markup escaping (H2) and the four lows.

Real objects and files only; no test doubles.
"""

import json
import os
import random
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.text import Text

from claude_usage.code_mode.display import (
    _MD_TOKEN_RE,
    UsageRenderer,
    _format_feedback_lines,
    _md_to_rich,
)
from claude_usage.code_mode.pacemaker_integration import PaceMakerReader
from claude_usage.code_mode.shared_data_dir import shared_umask

from tests.viz_regression_helpers import _render_to_str

FUZZ_ALPHABET = "[]/\\*`ab #@\n"
FUZZ_SEED = 20261112
FUZZ_FEED_SEED = 7
FUZZ_CASES = 5000
FUZZ_FEED_CASES = 300
FUZZ_MAX_LEN = 14
FUZZ_FEED_MAX_LEN = 40
BARRIER_TIMEOUT_S = 5
JOIN_TIMEOUT_S = 10
FEED_WIDTH = 60
TERMINAL_WIDTH = 140
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _expected_plain(source: str) -> str:
    """What the reader should see: markers consumed, everything else literal."""
    return _MD_TOKEN_RE.sub(lambda m: m.group(1) or m.group(2), source)


def _same_text(a: str, b: str) -> bool:
    """Equal ignoring backslashes directly before '[': rich >= 15 drops one in
    front of a non-tag bracket (older rich keeps it). Cosmetic, never an error."""

    def normalise(text: str) -> str:
        while "\\[" in text:
            text = text.replace("\\[", "[")
        return text

    return normalise(a) == normalise(b)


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


# ------------------------------------------------------------- H2 ----------
class TestMarkdownToRich:
    def test_backslash_before_backtick_reproducer(self):
        rendered = Text.from_markup(_md_to_rich("\\`x`"))
        assert rendered.plain == "\\x"

    def test_backslash_before_bold_reproducer(self):
        rendered = Text.from_markup(_md_to_rich("a \\**b**"))
        assert rendered.plain == "a \\b"

    def test_trailing_backslash_inside_a_marker(self):
        rendered = Text.from_markup(_md_to_rich("**b\\** and `c\\`"))
        assert rendered.plain == "b\\ and c\\"

    def test_formatting_is_still_applied(self):
        assert _md_to_rich("**b** `c`") == "[bold]b[/bold] [cyan]c[/cyan]"

    def test_seeded_fuzz_never_raises_and_text_round_trips(self):
        rng = random.Random(FUZZ_SEED)
        for _ in range(FUZZ_CASES):
            source = "".join(
                rng.choice(FUZZ_ALPHABET) for _ in range(rng.randint(0, FUZZ_MAX_LEN))
            )
            rendered = Text.from_markup(_md_to_rich(source))
            assert _same_text(rendered.plain, _expected_plain(source)), repr(source)

    def test_code_fence_trailing_backslash_and_tags(self):
        lines = _format_feedback_lines("```\nx\\\n[/y] \\[/z]\n```", FEED_WIDTH)
        plain = [Text.from_markup(line).plain for line in lines]
        assert plain == ["  x\\", "  [/y] \\[/z]"]

    def test_fuzzed_event_feed_renders_the_feedback(self):
        rng = random.Random(FUZZ_FEED_SEED)
        for _ in range(FUZZ_FEED_CASES):
            feedback = "".join(
                rng.choice(FUZZ_ALPHABET)
                for _ in range(rng.randint(0, FUZZ_FEED_MAX_LEN))
            )
            event = {
                "event_type": "IV",
                "project_name": "p",
                "feedback_text": feedback,
                "timestamp": time.time(),
            }
            out = _render_to_str(
                UsageRenderer().render_with_event_feed(
                    Text("MAIN"), [event], terminal_width=TERMINAL_WIDTH
                )
            )
            assert "Event feed error" not in out, repr(feedback)
            visible = _expected_plain(feedback).split()
            single_plain_line = (
                "\n" not in feedback and not feedback.lstrip().startswith(("-", "```"))
            )
            if visible and single_plain_line:
                token = visible[0].replace("\\", "")
                shown = ANSI_RE.sub("", out).replace("\\", "")
                assert token in shown, repr(feedback)


class TestEventFeedDegradesAlone:
    def test_failing_feed_keeps_the_main_panel(self):
        # A malformed event (not a dict) makes the feed itself fail.
        out = _render_to_str(
            UsageRenderer().render_with_event_feed(
                Text("MAIN-PANEL-OK"), [None], terminal_width=TERMINAL_WIDTH
            )
        )
        assert "MAIN-PANEL-OK" in out
        assert "Event feed error" in out


# ------------------------------------------------------------- Low 1 -------
class TestDbPathSetter:
    def test_str_and_path_become_paths(self, home, tmp_path):
        reader = PaceMakerReader()
        reader.db_path = str(tmp_path / "a.db")
        assert reader.db_path == tmp_path / "a.db"
        reader.db_path = tmp_path / "b.db"
        assert reader.db_path == tmp_path / "b.db"

    def test_none_clears_the_override(self, home, tmp_path):
        reader = PaceMakerReader()
        reader.db_path = tmp_path / "a.db"
        reader.db_path = None
        assert reader.db_path == home / ".claude-pace-maker" / "usage.db"

    def test_non_path_like_value_is_rejected(self, home):
        reader = PaceMakerReader()
        with pytest.raises(TypeError):
            reader.db_path = object()


# ------------------------------------------------------------- Low 2/3 -----
@pytest.fixture
def cli(home):
    pytest.importorskip("numpy")
    from claude_usage.tools.token_cost_analyzer import cli as cli_module

    return cli_module


class TestTokenAnalyzerCli:
    def test_sqlite_error_is_a_clean_error_exit(self, tmp_path, cli, capsys):
        db = tmp_path / "usage.db"
        with closing(sqlite3.connect(str(db))) as conn:
            conn.execute("CREATE TABLE unrelated (a)")
            conn.commit()
        args = SimpleNamespace(
            since=None,
            db_path=str(db),
            untrusted_db=True,
            transcripts_dir=str(tmp_path),
            verbose=False,
        )
        with pytest.raises(SystemExit) as exc:
            cli._load_events(args)
        assert exc.value.code == 1
        assert "ERROR" in capsys.readouterr().err

    def test_explicit_path_inside_the_shared_dir_is_untrusted(
        self, home, shared, cli, monkeypatch
    ):
        _config(home, shared_data_dir=str(shared))
        monkeypatch.setattr(sys, "argv", ["x", "--db-path", str(shared / "usage.db")])
        assert cli._parse_args().untrusted_db is True

    def test_explicit_path_elsewhere_stays_trusted(
        self, home, shared, tmp_path, cli, monkeypatch
    ):
        _config(home, shared_data_dir=str(shared))
        monkeypatch.setattr(sys, "argv", ["x", "--db-path", str(tmp_path / "o.db")])
        assert cli._parse_args().untrusted_db is False

    def test_explicit_path_with_invalid_setting_does_not_exit(
        self, home, tmp_path, cli, monkeypatch
    ):
        _config(home, shared_data_dir="relative/dir")
        monkeypatch.setattr(sys, "argv", ["x", "--db-path", str(tmp_path / "o.db")])
        assert cli._parse_args().untrusted_db is False


# ------------------------------------------------------------- Low 4 -------
def _current_umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask


class TestSharedUmask:
    def test_umask_is_007_inside_and_restored_after(self):
        before = os.umask(0o022)
        try:
            with shared_umask():
                assert _current_umask() == 0o007
            assert _current_umask() == 0o022
        finally:
            os.umask(before)

    def test_nested_scopes_restore_only_on_the_last_exit(self):
        before = os.umask(0o027)
        try:
            with shared_umask():
                with shared_umask():
                    assert _current_umask() == 0o007
                assert _current_umask() == 0o007
            assert _current_umask() == 0o027
        finally:
            os.umask(before)

    def test_restored_after_an_exception(self):
        before = os.umask(0o022)
        try:
            with pytest.raises(RuntimeError):
                with shared_umask():
                    raise RuntimeError("boom")
            assert _current_umask() == 0o022
        finally:
            os.umask(before)

    def test_overlapping_threads_restore_the_original(self):
        before = os.umask(0o022)
        try:
            overlap = threading.Barrier(2, timeout=BARRIER_TIMEOUT_S)
            errors = []

            def worker():
                try:
                    with shared_umask():
                        overlap.wait()  # both threads are inside at once
                except Exception as exc:  # surfaced by the assertion below
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(JOIN_TIMEOUT_S)
                assert not t.is_alive()
            assert errors == []
            assert _current_umask() == 0o022
        finally:
            os.umask(before)

    def test_shared_ro_open_restores_the_process_umask(self, home, shared):
        with closing(sqlite3.connect(str(shared / "usage.db"))) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE t (a)")
            conn.commit()
        _config(home, shared_data_dir=str(shared))
        before = os.umask(0o022)
        try:
            reader = PaceMakerReader()
            with closing(reader._open_db(reader.db_path)):
                pass
            assert _current_umask() == 0o022
        finally:
            os.umask(before)
