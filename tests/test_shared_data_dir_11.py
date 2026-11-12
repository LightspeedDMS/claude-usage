"""Issue #11: resolver for pace-maker's shared monitoring data dir.

Real files under pytest's tmp_path; no mocks.
"""

import json
import os
from pathlib import Path

import pytest

from claude_usage.code_mode.shared_data_dir import (
    SharedDataDirError,
    check_monitoring_dir,
    ensure_regular_db,
    resolve_monitoring_dir,
    sanitize_text,
)


@pytest.fixture
def pm_dir(tmp_path):
    d = tmp_path / "home" / ".claude-pace-maker"
    d.mkdir(parents=True)
    return d


def _write_config(pm_dir: Path, payload) -> None:
    (pm_dir / "config.json").write_text(
        payload if isinstance(payload, str) else json.dumps(payload)
    )


class TestResolveMonitoringDir:
    def test_no_config_file_is_legacy(self, pm_dir):
        assert resolve_monitoring_dir(pm_dir) == pm_dir

    def test_absent_key_is_legacy(self, pm_dir):
        _write_config(pm_dir, {"enabled": True})
        assert resolve_monitoring_dir(pm_dir) == pm_dir

    def test_null_is_legacy(self, pm_dir):
        _write_config(pm_dir, {"shared_data_dir": None})
        assert resolve_monitoring_dir(pm_dir) == pm_dir

    @pytest.mark.parametrize("raw", ["{not json", "[1, 2]", "", "[" * 100000])
    def test_unparseable_or_non_object_config_is_legacy(self, pm_dir, raw):
        _write_config(pm_dir, raw)
        assert resolve_monitoring_dir(pm_dir) == pm_dir

    def test_valid_absolute_path(self, pm_dir, tmp_path):
        shared = tmp_path / "shared"
        _write_config(pm_dir, {"shared_data_dir": str(shared)})
        assert resolve_monitoring_dir(pm_dir) == shared

    def test_path_is_normalised(self, pm_dir, tmp_path):
        _write_config(pm_dir, {"shared_data_dir": f"{tmp_path}/a/../shared/"})
        assert resolve_monitoring_dir(pm_dir) == tmp_path / "shared"

    @pytest.mark.parametrize("bad", ["", "   ", 5, True, ["x"], {"a": 1}])
    def test_wrong_type_or_empty_raises(self, pm_dir, bad):
        _write_config(pm_dir, {"shared_data_dir": bad})
        with pytest.raises(SharedDataDirError, match="shared_data_dir"):
            resolve_monitoring_dir(pm_dir)

    def test_relative_path_raises(self, pm_dir):
        _write_config(pm_dir, {"shared_data_dir": "relative/dir"})
        with pytest.raises(SharedDataDirError, match="absolute"):
            resolve_monitoring_dir(pm_dir)

    def test_per_user_dir_itself_raises(self, pm_dir):
        _write_config(pm_dir, {"shared_data_dir": str(pm_dir)})
        with pytest.raises(SharedDataDirError, match="per-user"):
            resolve_monitoring_dir(pm_dir)

    def test_symlink_to_per_user_dir_raises(self, pm_dir, tmp_path):
        link = tmp_path / "link"
        link.symlink_to(pm_dir)
        _write_config(pm_dir, {"shared_data_dir": str(link)})
        with pytest.raises(SharedDataDirError, match="per-user"):
            resolve_monitoring_dir(pm_dir)

    def test_config_change_is_picked_up_immediately(self, pm_dir, tmp_path):
        shared = tmp_path / "shared"
        assert resolve_monitoring_dir(pm_dir) == pm_dir
        _write_config(pm_dir, {"shared_data_dir": str(shared)})
        assert resolve_monitoring_dir(pm_dir) == shared


class TestCheckMonitoringDir:
    def test_legacy_dir_is_not_checked(self, pm_dir):
        # Legacy behaviour: a missing/odd dir is the caller's existing concern.
        check_monitoring_dir(pm_dir, pm_dir)

    def test_missing_shared_dir_raises(self, pm_dir, tmp_path):
        with pytest.raises(SharedDataDirError, match="does not exist"):
            check_monitoring_dir(tmp_path / "nope", pm_dir)

    def test_file_instead_of_dir_raises(self, pm_dir, tmp_path):
        f = tmp_path / "afile"
        f.write_text("x")
        with pytest.raises(SharedDataDirError, match="not a directory"):
            check_monitoring_dir(f, pm_dir)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
    def test_unwritable_shared_dir_raises(self, pm_dir, tmp_path):
        d = tmp_path / "locked"
        d.mkdir()
        d.chmod(0o500)
        try:
            with pytest.raises(SharedDataDirError, match="not writable"):
                check_monitoring_dir(d, pm_dir)
        finally:
            d.chmod(0o700)

    def test_usable_shared_dir_passes(self, pm_dir, tmp_path):
        d = tmp_path / "shared"
        d.mkdir()
        check_monitoring_dir(d, pm_dir)


class TestEnsureRegularDb:
    def test_missing_db_is_fine(self, tmp_path):
        ensure_regular_db(tmp_path / "usage.db")

    def test_regular_file_is_fine(self, tmp_path):
        p = tmp_path / "usage.db"
        p.write_text("x")
        ensure_regular_db(p)

    def test_symlink_is_refused(self, tmp_path):
        target = tmp_path / "other"
        target.write_text("x")
        p = tmp_path / "usage.db"
        p.symlink_to(target)
        with pytest.raises(SharedDataDirError, match="not a regular file"):
            ensure_regular_db(p)

    def test_planted_side_file_symlink_is_refused(self, tmp_path):
        p = tmp_path / "usage.db"
        p.write_text("x")
        (tmp_path / "usage.db-wal").symlink_to(tmp_path / "elsewhere")
        with pytest.raises(SharedDataDirError, match="not a regular file"):
            ensure_regular_db(p)

    def test_fifo_is_refused(self, tmp_path):
        p = tmp_path / "usage.db"
        os.mkfifo(p)
        with pytest.raises(SharedDataDirError, match="not a regular file"):
            ensure_regular_db(p)


class TestSanitizeText:
    def test_plain_text_unchanged(self):
        assert sanitize_text("hello world") == "hello world"

    def test_none_becomes_empty(self):
        assert sanitize_text(None) == ""

    def test_non_string_is_coerced(self):
        assert sanitize_text(42) == "42"

    def test_newlines_and_tabs_collapse_to_single_spaces(self):
        assert sanitize_text("a\nb\t\tc\r\nd") == "a b c d"

    def test_ansi_sequence_and_c0_c1_controls_removed(self):
        out = sanitize_text("x\x1b[31mred\x07\x00\x9b y")
        assert out == "xred y"

    def test_unicode_separators_collapse_and_bidi_zero_width_stripped(self):
        out = sanitize_text("a b c‮d​e")
        assert out == "a b cde"

    def test_length_bounded_with_ellipsis(self):
        out = sanitize_text("a" * 500, max_len=20)
        assert len(out) == 20 and out.endswith("…")

    def test_default_bound_is_120(self):
        assert len(sanitize_text("b" * 1000)) == 120

    def test_invalid_max_len_raises(self):
        with pytest.raises(ValueError):
            sanitize_text("x", max_len=0)
