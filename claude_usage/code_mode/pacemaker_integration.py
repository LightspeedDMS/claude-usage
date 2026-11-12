"""Integration with Claude Pace Maker system

Reads pace-maker database and config to display throttling status
in the usage monitor without requiring pace-maker to be installed.
"""

import json
import logging
import os
import pathlib
import re
import sqlite3
from pathlib import Path
from typing import Optional, Dict, Any
from datetime import datetime
from urllib.parse import quote

from .shared_data_dir import (
    OS_USER_MAX_LEN,
    SharedDataDirError,
    check_monitoring_dir,
    confirm_same_file,
    current_os_user,
    ensure_regular_db,
    resolve_monitoring_dir,
    shared_umask,
    sanitize_multiline_text,
    sanitize_text,
)

# Stand-in directory used when shared_data_dir is configured but unusable:
# it cannot exist, so no reader ever falls back to the per-user databases.
UNUSABLE_SHARED_DIR = Path("/nonexistent/claude-usage-invalid-shared_data_dir")

# Constants for time calculations
SECONDS_IN_24_HOURS = 86400
BLOCKAGE_LOOKBACK_SECONDS = 3600  # 60 min — window for get_blockage_stats()

# Default clean code rules count from pace-maker
DEFAULT_CLEAN_CODE_RULES_COUNT = 20
DEFAULT_DANGER_BASH_RULES_COUNT = 55

# Langfuse connection timeout in seconds
LANGFUSE_CONNECTION_TIMEOUT = 3

# Default log level (2 = WARNING)
DEFAULT_LOG_LEVEL = 2

# SQLite connection timeout in seconds (used for all direct DB reads)
DB_TIMEOUT = 5.0

# Codex usage table singleton row id (pace-maker stores exactly one record)
CODEX_USAGE_ROW_ID = 1

# Agent activity tree constants
AGENT_STALE_SECONDS = 1200  # 20 min — agents not seen beyond this are excluded
AGENT_ENDED_VISIBLE_SECONDS = 60  # 60 sec — recently-ended agents remain visible
AGENT_STALE_VISUAL_SECONDS = (
    180  # 3 min — active agents not seen beyond this are dimmed
)
AGENT_TREE_CACHE_TTL_SECONDS = 2  # 2 sec — TTL for get_active_agent_tree_cached


PLUGIN_CACHE_RELATIVE = "plugins/cache/lightspeed-claude-plugins/claude-pace-maker"

# Blockage categories pace-maker may write to blockage_events.category, in
# display order, with their human-readable panel labels. Kept in sync with
# claude-pace-maker's src/pacemaker/constants.py BLOCKAGE_CATEGORIES.
# A category written by pace-maker but not listed here is NOT dropped: per
# claude-pace-maker CLAUDE.md's "Cross-Process Data Access Pattern" ("tolerate
# additive producer changes"), get_blockage_stats() appends it after this
# known list instead, and get_blockage_stats_with_labels() falls back to
# _humanize_blockage_category() for its label. See issue #7.
KNOWN_BLOCKAGE_CATEGORIES = [
    ("intent_validation", "Intent Val."),
    ("intent_validation_tdd", "Intent TDD"),
    ("intent_validation_cleancode", "Clean Code"),
    ("intent_validation_dangerbash", "Danger Bash"),
    ("intent_validation_bug", "Bug Detected"),
    ("intent_validation_deferred", "IV Deferred"),
    ("intent_validation_reviewer_unavailable", "Reviewer Unavail."),
    ("pacing_tempo", "Pacing Tempo"),
    ("pacing_quota", "Pacing Quota"),
    ("other", "Other"),
]

_KNOWN_BLOCKAGE_LABELS = dict(KNOWN_BLOCKAGE_CATEGORIES)

# Shape of a legitimate blockage category (pace-maker uses snake_case tokens).
VALID_BLOCKAGE_CATEGORY = re.compile(r"[a-z0-9_]{1,64}")


def _humanize_blockage_category(category: str) -> str:
    """Fallback label for a blockage category not in _KNOWN_BLOCKAGE_LABELS.

    Renders a snake_case category as Title Case words, e.g.
    "some_new_category" -> "Some New Category", so a category pace-maker
    adds in the future is still legible without a code change here.
    """
    if not category:
        return category
    return " ".join(word.capitalize() for word in category.split("_"))


def _parse_version_tuple(version_str: str) -> tuple:
    """Parse a version string like '2.18.0' into a comparable tuple of ints.

    Non-numeric segments are treated as 0 so the function never raises.
    """
    parts = []
    for segment in version_str.split("."):
        try:
            parts.append(int(segment))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _find_plugin_cache_src(claude_dir: Path) -> Optional[Path]:
    """Find pace-maker src directory inside the Claude plugin cache.

    Scans ``<claude_dir>/plugins/cache/lightspeed-claude-plugins/
    claude-pace-maker/<version>/src`` and returns the src path from the
    highest version that contains a valid ``src`` directory.

    Args:
        claude_dir: Path to the ``~/.claude`` directory.

    Returns:
        Path to the ``src`` directory of the latest cached version,
        or ``None`` if none is found.
    """
    plugin_base = claude_dir / PLUGIN_CACHE_RELATIVE
    if not plugin_base.is_dir():
        return None

    candidates = []
    for entry in plugin_base.iterdir():
        if not entry.is_dir():
            continue
        version_tuple = _parse_version_tuple(entry.name)
        if not version_tuple or version_tuple == (0,):
            continue
        src_dir = entry / "src"
        if src_dir.is_dir():
            candidates.append((version_tuple, src_dir))

    if not candidates:
        return None

    candidates.sort(key=lambda c: c[0])
    return candidates[-1][1]


def _is_pipx_installation(install_path: str) -> bool:
    """Check if installation path indicates pipx installation

    Args:
        install_path: Path from install_source file

    Returns:
        True if path contains pipx venv structure
    """
    return ".local/share/pipx/venvs/" in install_path


def _find_pipx_site_packages(install_path: str) -> Optional[str]:
    """Find site-packages directory in pipx venv

    Args:
        install_path: Path from install_source file (typically share directory)

    Returns:
        Path to site-packages directory or None if not found
    """
    path = Path(install_path)

    # Navigate up to venv root (from share/claude-pace-maker to venv root)
    # Typical structure: ~/.local/share/pipx/venvs/claude-pace-maker/share/claude-pace-maker
    # We need to get to: ~/.local/share/pipx/venvs/claude-pace-maker

    # Find the venv root by looking for parent containing 'venvs' directory
    current = path
    venv_root = None

    # Go up the directory tree to find venv root
    while current.parent != current:  # Stop at filesystem root
        if current.parent.name == "venvs":
            venv_root = current
            break
        current = current.parent

    if not venv_root:
        return None

    # Look for lib/pythonX.Y/site-packages
    lib_dir = venv_root / "lib"
    if not lib_dir.exists():
        return None

    # Find any pythonX.Y directory
    for python_dir in lib_dir.iterdir():
        if python_dir.is_dir() and python_dir.name.startswith("python"):
            site_packages = python_dir / "site-packages"
            if site_packages.exists():
                return str(site_packages)

    return None


class PaceMakerReader:
    """Reads pace-maker state from database and config files"""

    def __init__(self):
        """Initialize pace-maker reader with default paths"""
        self.pm_dir = Path.home() / ".claude-pace-maker"
        self.config_path = self.pm_dir / "config.json"
        self.state_path = self.pm_dir / "state.json"
        # Cache for blockage stats (AC4)
        self._blockage_stats_cache = None
        self._blockage_stats_cache_time = 0
        self._cache_ttl_seconds = 5

    # Explicit usage.db override (tests / tools); None = follow config.json.
    # Class-level default so instances built with __new__ also work.
    _db_path_override: Optional[Path] = None

    @property
    def db_path(self) -> Path:
        """usage.db location (explicit override, else shared/per-user dir)."""
        if self._db_path_override is not None:
            return self._db_path_override
        return self._monitoring_file("usage.db")

    @db_path.setter
    def db_path(self, value) -> None:
        # os.fspath raises TypeError for objects that are not path-like
        # (a mock would otherwise become a stray SQLite file named after it).
        if value is None or isinstance(value, pathlib.Path):
            self._db_path_override = value
        else:
            self._db_path_override = pathlib.Path(os.fspath(value))

    def _checked_monitoring_file(self, filename: str) -> Path:
        """Path of a monitoring DB; raises SharedDataDirError if unusable."""
        monitoring_dir = resolve_monitoring_dir(self.pm_dir)
        check_monitoring_dir(monitoring_dir, self.pm_dir)
        path = monitoring_dir / filename
        if monitoring_dir != self.pm_dir:
            ensure_regular_db(path)
        return path

    def _monitoring_file(self, filename: str) -> Path:
        """Like _checked_monitoring_file but never raises.

        An unusable shared dir maps to a path that cannot exist, so every
        reader reports "no data" instead of reading the per-user DB; the
        reason is exposed by shared_data_dir_error() and shown by the UI.
        """
        try:
            return self._checked_monitoring_file(filename)
        except SharedDataDirError as exc:
            logging.debug("shared_data_dir unusable for %s: %s", filename, exc)
            return UNUSABLE_SHARED_DIR / filename

    @property
    def registry_path(self) -> Path:
        """session_registry.db location (shared/per-user dir)."""
        return self._monitoring_file("session_registry.db")

    def shared_data_dir_error(self) -> Optional[str]:
        """Why a configured shared_data_dir is unusable, or None if fine."""
        try:
            self._checked_monitoring_file("usage.db")
            self._checked_monitoring_file("session_registry.db")
        except SharedDataDirError as exc:
            return str(exc)
        return None

    def _usage_model(self):
        """Build pace-maker's UsageModel for self.db_path, or None if unusable.

        UsageModel is pace-maker's own reader/writer: like any pace-maker hook
        it may create or migrate the usage DB and, in shared mode, goes through
        pace-maker's shared-file handling. It is therefore never built for an
        unusable shared_data_dir (that would log on every poll and try to
        create directories); callers treat None as "no data".

        Raises:
            ImportError: pace-maker is not importable.
        """
        if self.shared_data_dir_error():
            return None
        import sys

        pm_src = self._get_pacemaker_src_path()
        if pm_src and str(pm_src) not in sys.path:
            sys.path.insert(0, str(pm_src))

        from pacemaker.usage_model import UsageModel

        return UsageModel(db_path=str(self.db_path))

    def _open_db(self, path: Path) -> sqlite3.Connection:
        """Open a monitoring DB for reading.

        Databases in the shared dir are opened read-only (other OS users own
        and write them); the per-user DB keeps its original open sequence.
        Symlinks/special files are refused before opening, and the file's
        identity is re-checked after the first query. A swap between that
        re-check and later queries on the same connection is not detectable
        (SQLite cannot be told not to follow symlinks); the sticky bit on the
        shared dir narrows it further.
        Raises SharedDataDirError if the shared setting is unusable.
        """
        monitoring_dir = resolve_monitoring_dir(self.pm_dir)
        if monitoring_dir != self.pm_dir and path.parent == monitoring_dir:
            identity = ensure_regular_db(path)
            uri = "file:" + quote(str(path)) + "?mode=ro"
            # -wal/-shm are created (group-writable thanks to the umask) by
            # the connect + first query even for a read-only connection.
            with shared_umask():
                conn = sqlite3.connect(uri, timeout=DB_TIMEOUT, uri=True)
                try:
                    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
                    confirm_same_file(path, identity)
                except (sqlite3.Error, SharedDataDirError):
                    conn.close()
                    raise
            return conn
        conn = sqlite3.connect(str(path), timeout=DB_TIMEOUT)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _get_pacemaker_src_path(self) -> Optional[Path]:
        """Find pace-maker source directory path.

        Returns:
            Path to pace-maker src directory, or None if not found
        """
        pm_src = None

        # Check if install_source file exists
        install_source_file = self.pm_dir / "install_source"
        if install_source_file.exists():
            try:
                with open(install_source_file) as f:
                    source_path = f.read().strip()

                    # Check if this is a pipx installation
                    if _is_pipx_installation(source_path):
                        # Find site-packages in pipx venv
                        site_packages = _find_pipx_site_packages(source_path)
                        if site_packages:
                            pm_src = Path(site_packages)
                    else:
                        # Regular dev installation - use src directory
                        pm_src = Path(source_path) / "src"
            except (OSError, ValueError):
                # Failed to read install_source - will try fallback location
                pass

        # Fallback: check standard installation location
        if not pm_src or not pm_src.exists():
            pm_src = self.pm_dir / "src"

        if pm_src and pm_src.exists():
            return pm_src

        # Fallback: check Claude plugin cache
        plugin_src = _find_plugin_cache_src(Path.home() / ".claude")
        if plugin_src:
            return plugin_src

        return None

    def is_installed(self) -> bool:
        """Check if pace-maker is installed"""
        return self.pm_dir.exists() and self.config_path.exists()

    def is_enabled(self) -> bool:
        """Check if pace-maker throttling is enabled"""
        config = self._read_config()
        if not config:
            return False
        return config.get("enabled", False)

    def is_fallback_active(self) -> bool:
        """Check if pace-maker is currently in fallback mode.

        Delegates to UsageModel.is_fallback_active() which reads fallback_state_v2
        from SQLite (single source of truth).

        Returns:
            True if fallback state is 'fallback', False otherwise.
        """
        try:
            model = self._usage_model()
            if model is None:
                return False
            return model.is_fallback_active()
        except ImportError:
            # UsageModel not installed — pace-maker not available
            return False
        except Exception as e:
            logging.warning(
                "Unexpected error checking fallback state via UsageModel: %s", e
            )
            return False

    def get_status(self) -> Optional[Dict[str, Any]]:
        """Get current pace-maker status including throttling state

        Returns:
            Dict with pace-maker status or None if not available:
            {
                'enabled': bool,
                'five_hour': {
                    'utilization': float,
                    'target': float,
                    'deviation': float,
                    'time_elapsed_pct': float
                },
                'seven_day': {
                    'utilization': float,
                    'target': float,
                    'deviation': float,
                    'time_elapsed_pct': float
                },
                'constrained_window': str ('5-hour' or '7-day'),
                'should_throttle': bool,
                'delay_seconds': int,
                'last_update': datetime,
                'tdd_enabled': bool,
                'preferred_subagent_model': str,
                'clean_code_rules_count': int
            }
        """
        if not self.is_installed():
            return None

        config = self._read_config()
        if not config:
            return None

        enabled = config.get("enabled", False)

        # Get latest usage data from database
        # A configured-but-unusable shared_data_dir is reported, never papered
        # over with the (stale) per-user databases.
        shared_error = self.shared_data_dir_error()
        usage_data = None if shared_error else self._get_latest_usage()
        if not usage_data:
            codex = None if shared_error else self._read_codex_usage()
            return {
                "enabled": enabled,
                "has_data": False,
                "shared_data_dir_error": shared_error,
                "intent_validation_enabled": config.get(
                    "intent_validation_enabled", False
                ),
                "tdd_enabled": config.get("tdd_enabled", False),
                "tempo_enabled": config.get("tempo_enabled", True),
                "subagent_reminder_enabled": config.get(
                    "subagent_reminder_enabled", True
                ),
                "weekly_limit_enabled": config.get("weekly_limit_enabled", True),
                "five_hour_limit_enabled": config.get("five_hour_limit_enabled", True),
                "preferred_subagent_model": config.get(
                    "preferred_subagent_model", "auto"
                ),
                "hook_model": config.get("hook_model", "auto"),
                "codex_primary_pct": codex["primary_used_pct"] if codex else None,
                "codex_secondary_pct": codex["secondary_used_pct"] if codex else None,
                "codex_limit_id": codex.get("limit_id") if codex else None,
                "codex_plan_type": codex.get("plan_type") if codex else None,
                "clean_code_rules_count": self._get_clean_code_rules_count(),
                "clean_code_rules_breakdown": self._get_clean_code_rules_breakdown(),
                "danger_bash_enabled": config.get("danger_bash_enabled", True),
                "cross_session_awareness_enabled": config.get(
                    "cross_session_awareness_enabled", True
                ),
                "danger_bash_rules_count": self._get_danger_bash_rules_count(),
                "danger_bash_rules_breakdown": self._get_danger_bash_rules_breakdown(),
                "log_level": config.get("log_level", DEFAULT_LOG_LEVEL),
                "coefficients_5h": None,
                "coefficients_7d": None,
                "coefficients_5x_overridden": False,
                "coefficients_20x_overridden": False,
            }

        # Calculate pacing decision using pace-maker's algorithm
        try:
            # Import pace-maker's pacing engine
            import sys

            # Use shared helper to find pace-maker source directory (P7: no duplication)
            pm_src = self._get_pacemaker_src_path()

            # Add to path if exists
            if pm_src and str(pm_src) not in sys.path:
                sys.path.insert(0, str(pm_src))

            from pacemaker import pacing_engine

            decision = pacing_engine.calculate_pacing_decision(
                five_hour_util=usage_data["five_hour_util"],
                five_hour_resets_at=usage_data["five_hour_resets_at"],
                seven_day_util=usage_data["seven_day_util"],
                seven_day_resets_at=usage_data["seven_day_resets_at"],
                threshold_percent=config.get("threshold_percent", 0),
                base_delay=config.get("base_delay", 5),
                max_delay=config.get("max_delay", 350),
                safety_buffer_pct=config.get("safety_buffer_pct", 95.0),
                preload_hours=config.get("preload_hours", 12.0),
                weekly_limit_enabled=config.get("weekly_limit_enabled", True),
                five_hour_limit_enabled=config.get("five_hour_limit_enabled", True),
            )

            status_result = {
                "enabled": enabled,
                "has_data": True,
                "five_hour": decision["five_hour"],
                "seven_day": decision["seven_day"],
                "constrained_window": decision["constrained_window"],
                "deviation_percent": decision["deviation_percent"],
                "should_throttle": decision["should_throttle"],
                "delay_seconds": decision["delay_seconds"],
                "strategy": decision.get("strategy", "unknown"),
                "weekly_limit_enabled": config.get("weekly_limit_enabled", True),
                "five_hour_limit_enabled": config.get("five_hour_limit_enabled", True),
                "tempo_enabled": config.get("tempo_enabled", True),
                "subagent_reminder_enabled": config.get(
                    "subagent_reminder_enabled", True
                ),
                "intent_validation_enabled": config.get(
                    "intent_validation_enabled", False
                ),
                "tdd_enabled": config.get("tdd_enabled", False),
                "preferred_subagent_model": config.get(
                    "preferred_subagent_model", "auto"
                ),
                "hook_model": config.get("hook_model", "auto"),
                "clean_code_rules_count": self._get_clean_code_rules_count(),
                "clean_code_rules_breakdown": self._get_clean_code_rules_breakdown(),
                "danger_bash_enabled": config.get("danger_bash_enabled", True),
                "cross_session_awareness_enabled": config.get(
                    "cross_session_awareness_enabled", True
                ),
                "danger_bash_rules_count": self._get_danger_bash_rules_count(),
                "danger_bash_rules_breakdown": self._get_danger_bash_rules_breakdown(),
                "log_level": config.get("log_level", DEFAULT_LOG_LEVEL),
                "last_update": usage_data["timestamp"],
            }

            # Populate codex usage percentages and billing mode for Hook Model color-coding
            codex = self._read_codex_usage()
            status_result["codex_primary_pct"] = (
                codex["primary_used_pct"] if codex else None
            )
            status_result["codex_secondary_pct"] = (
                codex["secondary_used_pct"] if codex else None
            )
            status_result["codex_limit_id"] = codex.get("limit_id") if codex else None
            status_result["codex_plan_type"] = codex.get("plan_type") if codex else None

            # Propagate stale data flag if present
            # Use 'is True' to avoid false positives from MagicMock objects in tests
            if decision.get("stale_data") is True:
                status_result["stale_data"] = True
                if decision.get("error"):
                    status_result["error"] = decision["error"]

            # Fetch coefficients (calibrated preferred, fallback to defaults)
            try:
                from pacemaker.fallback import _DEFAULT_TOKEN_COSTS

                coeff_5h_5x = _DEFAULT_TOKEN_COSTS["5x"]["coefficient_5h"]
                coeff_5h_20x = _DEFAULT_TOKEN_COSTS["20x"]["coefficient_5h"]
                coeff_7d_5x = _DEFAULT_TOKEN_COSTS["5x"]["coefficient_7d"]
                coeff_7d_20x = _DEFAULT_TOKEN_COSTS["20x"]["coefficient_7d"]

                model = self._usage_model()
                if model is None:
                    raise ImportError("shared_data_dir unusable")
                cal_5x = model._get_calibrated_coefficients("5x")
                if cal_5x is not None:
                    coeff_5h_5x, coeff_7d_5x = cal_5x
                cal_20x = model._get_calibrated_coefficients("20x")
                if cal_20x is not None:
                    coeff_5h_20x, coeff_7d_20x = cal_20x

                status_result["coefficients_5h"] = {
                    "5x": coeff_5h_5x,
                    "20x": coeff_5h_20x,
                }
                status_result["coefficients_7d"] = {
                    "5x": coeff_7d_5x,
                    "20x": coeff_7d_20x,
                }
                status_result["coefficients_5x_overridden"] = cal_5x is not None
                status_result["coefficients_20x_overridden"] = cal_20x is not None
            except Exception as e:
                # Coefficients are optional display data; log for debugging but don't fail
                logging.debug("Failed to fetch pacemaker coefficients: %s", e)

            # Add fallback mode indicators (Story #38)
            fallback_active = self.is_fallback_active()
            status_result["fallback_mode"] = fallback_active
            status_result["is_synthetic"] = fallback_active
            if fallback_active:
                status_result["fallback_message"] = (
                    "API unavailable - using estimated pacing"
                )
                # _get_latest_usage() already returns synthetic values from
                # UsageModel/SQLite during fallback, so the main
                # calculate_pacing_decision call above already has correct data.
                # Just clear stale markers so display.py doesn't short-circuit.
                status_result.pop("error", None)
                status_result.pop("stale_data", None)
            else:
                status_result["fallback_message"] = None

            return status_result

        except ImportError:
            # Pace-maker not installed or import failed
            return {
                "enabled": enabled,
                "has_data": True,
                "error": "Cannot import pace-maker modules",
                "tdd_enabled": config.get("tdd_enabled", False),
                "preferred_subagent_model": config.get(
                    "preferred_subagent_model", "auto"
                ),
                "hook_model": config.get("hook_model", "auto"),
                "clean_code_rules_count": self._get_clean_code_rules_count(),
                "clean_code_rules_breakdown": self._get_clean_code_rules_breakdown(),
                "danger_bash_enabled": config.get("danger_bash_enabled", True),
                "cross_session_awareness_enabled": config.get(
                    "cross_session_awareness_enabled", True
                ),
                "danger_bash_rules_count": self._get_danger_bash_rules_count(),
                "danger_bash_rules_breakdown": self._get_danger_bash_rules_breakdown(),
                "log_level": config.get("log_level", DEFAULT_LOG_LEVEL),
                "coefficients_5h": None,
                "coefficients_7d": None,
                "coefficients_5x_overridden": False,
                "coefficients_20x_overridden": False,
            }

    def _read_codex_usage(self) -> Optional[Dict[str, Any]]:
        """Read Codex usage from the codex_usage table in pace-maker DB.

        Returns:
            Dict with primary_used_pct and secondary_used_pct, or None if
            the table doesn't exist, is empty, or on any error.
        """
        if not self.db_path.exists():
            return None
        try:
            with self._open_db(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT primary_used_pct, secondary_used_pct, plan_type, limit_id"
                    " FROM codex_usage WHERE id = ?",
                    (CODEX_USAGE_ROW_ID,),
                )
                row = cursor.fetchone()
            if row is None:
                return None
            return {
                "primary_used_pct": row["primary_used_pct"],
                "secondary_used_pct": row["secondary_used_pct"],
                "plan_type": row["plan_type"],
                "limit_id": row["limit_id"] if "limit_id" in row.keys() else None,
            }
        except (sqlite3.Error, OSError) as e:
            logging.debug("Failed to read codex_usage from DB: %s", e)
            return None

    def _read_config(self) -> Optional[Dict[str, Any]]:
        """Read pace-maker configuration file"""
        try:
            if not self.config_path.exists():
                return None

            with open(self.config_path) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

    def _get_latest_usage(self) -> Optional[Dict[str, Any]]:
        """Get latest usage snapshot via UsageModel (single source of truth).

        During fallback mode, UsageModel.get_current_usage() returns synthetic
        estimates from fallback_state_v2 + accumulated_costs, so the monitor
        always sees current values rather than stale real-API data.

        Returns:
            Dict with keys: timestamp, five_hour_util, five_hour_resets_at,
            seven_day_util, seven_day_resets_at. Returns None if no data.
        """
        try:
            model = self._usage_model()
            if model is None:
                return None
            snapshot = model.get_current_usage()
            if snapshot is None:
                return None

            return {
                "timestamp": snapshot.timestamp,
                "five_hour_util": snapshot.five_hour_util,
                "five_hour_resets_at": snapshot.five_hour_resets_at,
                "seven_day_util": snapshot.seven_day_util,
                "seven_day_resets_at": snapshot.seven_day_resets_at,
            }
        except ImportError:
            # UsageModel not installed — pace-maker not available
            return None
        except Exception as e:
            logging.warning(
                "Unexpected error getting latest usage via UsageModel: %s", e
            )
            return None

    def _fetch_blockage_rows(self, cutoff_timestamp: int):
        """Run the grouped blockage_events query for get_blockage_stats().

        Connection is always closed, including when the query raises.

        Returns:
            List of (category, count) tuples, ordered by category.
        """
        conn = None
        try:
            conn = self._open_db(self.db_path)
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT category, COUNT(*) as count
                FROM blockage_events
                WHERE timestamp >= ?
                GROUP BY category
                ORDER BY category
                """,
                (cutoff_timestamp,),
            )
            return cursor.fetchall()
        finally:
            if conn is not None:
                conn.close()

    def get_blockage_stats(self) -> Optional[Dict[str, int]]:
        """Get blockage counts per category for the last 60 minutes.

        Every category the DB returns is included, not just the ones known
        when this reader was written: known categories
        (KNOWN_BLOCKAGE_CATEGORIES) are zero-filled and listed first, in
        order; any other category is appended afterward (alphabetically) so
        an unrecognized/future category is never silently dropped (issue #7).

        Returns:
            Dict mapping each category to its count (known categories
            zero-filled when absent), plus a 'total' key summing every row
            the DB returned (known and unknown categories alike).
            Returns None if database is unavailable.
        """
        if not self.is_installed():
            return None

        if not self.db_path.exists():
            return None

        try:
            import time

            cutoff_timestamp = int(time.time()) - BLOCKAGE_LOOKBACK_SECONDS
            rows = self._fetch_blockage_rows(cutoff_timestamp)

            result = {category: 0 for category, _ in KNOWN_BLOCKAGE_CATEGORIES}
            total = 0
            for category, count in rows:
                # Categories come from a DB other OS users may write: a name
                # that is not a plain snake_case token is dropped.
                if not isinstance(category, str) or not (
                    VALID_BLOCKAGE_CATEGORY.fullmatch(category)
                ):
                    continue
                total += count
                result[category] = count
            result["total"] = total

            return result

        except (sqlite3.Error, OSError):
            return None

    def get_blockage_stats_with_labels(self) -> Optional[Dict[str, int]]:
        """Get blockage stats with human-readable category labels.

        Labels come from _KNOWN_BLOCKAGE_LABELS; any category get_blockage_stats()
        returned that isn't in that map (a category this reader doesn't know
        about yet) still gets a row, via _humanize_blockage_category() (issue #7).

        Returns:
            Dict mapping human-readable labels to counts, plus 'Total'.
            Returns None if database is unavailable.
        """
        stats = self.get_blockage_stats()
        if stats is None:
            return None

        result = {}
        for category, count in stats.items():
            if category == "total":
                continue
            label = _KNOWN_BLOCKAGE_LABELS.get(category) or _humanize_blockage_category(
                category
            )
            result[label] = count

        result["Total"] = stats.get("total", 0)
        return result

    def get_blockage_stats_cached(self) -> Optional[Dict[str, int]]:
        """Get blockage stats with caching to avoid excessive database queries.

        Returns cached result if cache is valid (within TTL), otherwise
        fetches fresh data from database.

        Returns:
            Dict mapping each category to its count, plus 'total'.
            Returns None if database is unavailable.
        """
        import time

        current_time = time.time()

        # Check if cache is valid
        if self._blockage_stats_cache is not None:
            cache_age = current_time - self._blockage_stats_cache_time
            if cache_age < self._cache_ttl_seconds:
                return self._blockage_stats_cache

        # Cache miss or expired - fetch fresh data
        fresh_stats = self.get_blockage_stats()

        # Update cache
        self._blockage_stats_cache = fresh_stats
        self._blockage_stats_cache_time = current_time

        return fresh_stats

    def get_langfuse_metrics(self) -> Optional[Dict[str, int]]:
        """Get Langfuse metrics for the last 24 hours.

        Reads from langfuse_metrics table in pace-maker database and sums
        all buckets within the 24-hour window.

        Returns:
            Dict with keys:
            - sessions: Total sessions created in last 24h
            - traces: Total traces created in last 24h
            - spans: Total spans created in last 24h
            - total: Sum of all three metrics
            Returns None if database is unavailable or table doesn't exist.
        """
        if not self.db_path.exists():
            return None

        try:
            import time

            cutoff = time.time() - SECONDS_IN_24_HOURS

            conn = self._open_db(self.db_path)
            try:
                cursor = conn.cursor()

                # Query sum of all metrics within 24-hour window
                cursor.execute(
                    """
                    SELECT COALESCE(SUM(sessions_count), 0),
                           COALESCE(SUM(traces_count), 0),
                           COALESCE(SUM(spans_count), 0)
                    FROM langfuse_metrics
                    WHERE bucket_timestamp >= ?
                    """,
                    (cutoff,),
                )

                row = cursor.fetchone()

                if not row:
                    return None

                sessions = int(row[0])
                traces = int(row[1])
                spans = int(row[2])
                total = sessions + traces + spans

                return {
                    "sessions": sessions,
                    "traces": traces,
                    "spans": spans,
                    "total": total,
                }
            finally:
                conn.close()

        except (sqlite3.Error, OSError):
            # Graceful degradation - return None when database is unavailable
            # This is acceptable since return type documents None on failure
            return None

    def get_secrets_metrics(self) -> Optional[Dict[str, int]]:
        """Get secrets metrics for the last 24 hours.

        Reads from secrets_metrics table in pace-maker database and sums
        all buckets within the 24-hour window.

        Returns:
            Dict with keys:
            - secrets_masked: Total secrets masked in last 24h
            Returns None if database is unavailable or table doesn't exist.
        """
        if not self.db_path.exists():
            return None

        try:
            import time

            cutoff = time.time() - SECONDS_IN_24_HOURS

            conn = self._open_db(self.db_path)
            try:
                cursor = conn.cursor()

                # Query sum of all secrets masked within 24-hour window
                cursor.execute(
                    """
                    SELECT COALESCE(SUM(secrets_masked_count), 0)
                    FROM secrets_metrics
                    WHERE bucket_timestamp >= ?
                    """,
                    (cutoff,),
                )

                row = cursor.fetchone()

                if not row:
                    return None

                secrets_masked = int(row[0])

                # Query count of stored secrets
                cursor.execute("SELECT COUNT(*) FROM secrets")
                stored_row = cursor.fetchone()
                secrets_stored = int(stored_row[0]) if stored_row else 0

                return {
                    "secrets_masked": secrets_masked,
                    "secrets_stored": secrets_stored,
                }
            finally:
                conn.close()

        except (sqlite3.Error, OSError):
            # Graceful degradation - return None when database is unavailable
            # This is acceptable since return type documents None on failure
            return None

    def get_langfuse_status(self) -> bool:
        """Check if Langfuse integration is enabled and properly configured.

        Langfuse is considered enabled if ALL conditions are met:
        1. langfuse_enabled flag is True
        2. langfuse_public_key is present and non-empty
        3. langfuse_secret_key is present and non-empty

        Returns:
            True if Langfuse is enabled and configured, False otherwise
        """
        config = self._read_config()
        if not config:
            return False

        # Check enabled flag
        if not config.get("langfuse_enabled", False):
            return False

        # Check public key
        public_key = config.get("langfuse_public_key")
        if not public_key or (isinstance(public_key, str) and not public_key.strip()):
            return False

        # Check secret key
        secret_key = config.get("langfuse_secret_key")
        if not secret_key or (isinstance(secret_key, str) and not secret_key.strip()):
            return False

        return True

    def _get_clean_code_rules_count(self) -> int:
        """Get the count of merged clean code rules from pace-maker.

        Calls load_rules() to get the actual merged count (defaults minus
        deleted plus custom), not just the default count.

        Returns:
            Number of clean code rules configured, defaults to DEFAULT_CLEAN_CODE_RULES_COUNT
        """
        try:
            import sys

            # Get pace-maker source directory
            pm_src = self._get_pacemaker_src_path()
            if not pm_src:
                return DEFAULT_CLEAN_CODE_RULES_COUNT

            # Add to path if not already present
            if str(pm_src) not in sys.path:
                sys.path.insert(0, str(pm_src))

            # Reload if already cached so changes after ./install.sh are picked up
            # without restarting the monitor (fixes module import caching issue).
            import importlib

            _ccr_module_name = "pacemaker.clean_code_rules"
            if _ccr_module_name in sys.modules:
                try:
                    importlib.reload(sys.modules[_ccr_module_name])
                except (TypeError, AttributeError, ImportError):
                    pass  # Reload failed (e.g., mock in tests); use cached module

            from pacemaker.clean_code_rules import load_rules

            config_path = str(self.pm_dir / "clean_code_rules.yaml")
            rules = load_rules(config_path)
            return len(rules)

        except (ImportError, AttributeError, OSError) as e:
            logging.debug("Clean-code rules load failed, using default count: %s", e)
            return DEFAULT_CLEAN_CODE_RULES_COUNT

    def _get_clean_code_rules_breakdown(self) -> Optional[Dict[str, int]]:
        """Get breakdown of clean code rules by source (custom/deleted).

        Returns:
            Dict with 'custom' and 'deleted' counts, or None if unavailable
            or no customizations exist.
        """
        try:
            import sys

            pm_src = self._get_pacemaker_src_path()
            if not pm_src:
                return None

            if str(pm_src) not in sys.path:
                sys.path.insert(0, str(pm_src))

            from pacemaker.clean_code_rules import (
                get_rules_metadata,
                _load_custom_config,
            )

            config_path = str(self.pm_dir / "clean_code_rules.yaml")
            metadata = get_rules_metadata(config_path)
            custom_config = _load_custom_config(config_path)

            custom_count = sum(1 for m in metadata if m.get("source") == "custom")
            deleted_count = len(custom_config.get("deleted_rules", []))

            if custom_count == 0 and deleted_count == 0:
                return None  # No customizations — caller skips breakdown display

            return {"custom": custom_count, "deleted": deleted_count}

        except (ImportError, AttributeError, OSError, KeyError, TypeError) as e:
            logging.debug("Rules breakdown unavailable, skipping display: %s", e)
            return None

    def _ensure_pm_on_sys_path(self) -> bool:
        """Ensure pace-maker source is on sys.path for dynamic imports.

        Returns:
            True if path is available and added, False otherwise.
        """
        import sys

        pm_src = self._get_pacemaker_src_path()
        if not pm_src:
            return False
        if str(pm_src) not in sys.path:
            sys.path.insert(0, str(pm_src))
        return True

    def _get_danger_bash_rules_count(self) -> int:
        """Get the count of merged danger bash rules from pace-maker.

        Returns:
            Number of danger bash rules configured, defaults to
            DEFAULT_DANGER_BASH_RULES_COUNT.
        """
        try:
            if not self._ensure_pm_on_sys_path():
                return DEFAULT_DANGER_BASH_RULES_COUNT

            import importlib
            import sys

            _mod = "pacemaker.danger_bash_rules"
            if _mod in sys.modules:
                try:
                    importlib.reload(sys.modules[_mod])
                except (TypeError, AttributeError, ImportError) as e:
                    logging.debug(
                        "Reload of %s skipped: %s; using cached module", _mod, e
                    )

            from pacemaker.danger_bash_rules import load_rules

            config_path = str(self.pm_dir / "danger_bash_rules.yaml")
            return len(load_rules(config_path))

        except (ImportError, AttributeError, OSError) as e:
            logging.debug("Danger-bash rules load failed: %s", e)
            return DEFAULT_DANGER_BASH_RULES_COUNT

    def _get_danger_bash_rules_breakdown(self) -> Optional[Dict[str, int]]:
        """Get breakdown of danger bash rules by source (custom/deleted).

        Returns:
            Dict with 'custom' and 'deleted' counts, or None if no
            customizations.
        """
        try:
            if not self._ensure_pm_on_sys_path():
                return None

            from pacemaker.danger_bash_rules import (
                get_rules_metadata,
                _load_custom_config,
            )

            config_path = str(self.pm_dir / "danger_bash_rules.yaml")
            metadata = get_rules_metadata(config_path)
            custom_config = _load_custom_config(config_path)

            custom_count = sum(1 for m in metadata if m.get("source") == "custom")
            deleted_count = len(custom_config.get("deleted_rules", []))

            if custom_count == 0 and deleted_count == 0:
                return None

            return {"custom": custom_count, "deleted": deleted_count}

        except (ImportError, AttributeError, OSError, KeyError, TypeError) as e:
            logging.debug("Danger-bash breakdown unavailable: %s", e)
            return None

    def test_langfuse_connection(self) -> Dict[str, Any]:
        """Test Langfuse API connectivity.

        Returns:
            Dict with 'connected' (bool) and 'message' (str)
        """
        config = self._read_config()
        if not config:
            return {"connected": False, "message": "Config not found"}

        base_url = config.get("langfuse_base_url")
        public_key = config.get("langfuse_public_key")
        secret_key = config.get("langfuse_secret_key")

        if not all([base_url, public_key, secret_key]):
            return {"connected": False, "message": "Not configured"}

        try:
            import sys

            # Get pace-maker source directory
            pm_src = self._get_pacemaker_src_path()
            if not pm_src:
                return {"connected": False, "message": "Langfuse client unavailable"}

            # Add to path if not already present
            if str(pm_src) not in sys.path:
                sys.path.insert(0, str(pm_src))

            from pacemaker.langfuse.client import test_connection

            return test_connection(
                base_url, public_key, secret_key, timeout=LANGFUSE_CONNECTION_TIMEOUT
            )
        except ImportError:
            return {"connected": False, "message": "Langfuse client unavailable"}
        except Exception as e:
            return {"connected": False, "message": str(e)}

    def get_pacemaker_version(self) -> str:
        """Get pace-maker version string.

        Returns:
            Version string like "1.4.0" or "unknown"
        """
        import importlib
        import sys

        pm_src = self._get_pacemaker_src_path()
        if pm_src:
            if str(pm_src) not in sys.path:
                sys.path.insert(0, str(pm_src))

            # Reload pacemaker package if already cached so version changes after
            # ./install.sh are picked up without restarting the monitor.
            if "pacemaker" in sys.modules:
                try:
                    importlib.reload(sys.modules["pacemaker"])
                except (TypeError, AttributeError, ImportError) as exc:
                    logging.debug(
                        "pacemaker reload failed, using cached module: %s", exc
                    )

            try:
                from pacemaker import __version__

                return __version__
            except ImportError:
                logging.debug(
                    "pacemaker __version__ not importable; falling back to metadata"
                )

        # Fallback: works for any pip/pipx install even before install.sh runs
        try:
            from importlib.metadata import PackageNotFoundError
            from importlib.metadata import version as _meta_version

            return _meta_version("claude_pace_maker")
        except (ImportError, PackageNotFoundError) as exc:
            logging.debug("claude_pace_maker metadata not found: %s", exc)
            return "unknown"

    def get_governance_events(self, window_seconds: int = 3600) -> list:
        """Get governance events from the pace-maker database.

        Reads from the governance_events table and returns events within
        the specified time window, ordered newest first.

        Args:
            window_seconds: How many seconds back to look (default 3600 = 1h)

        Returns:
            List of dicts with event_type, project_name, session_id,
            feedback_text, and timestamp keys. Returns [] on any error.
        """
        if not self.db_path.exists():
            return []

        try:
            import time

            cutoff = time.time() - window_seconds

            conn = self._open_db(self.db_path)
            try:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT event_type, project_name, session_id,
                           feedback_text, timestamp
                    FROM governance_events
                    WHERE timestamp >= ?
                    ORDER BY timestamp DESC
                    """,
                    (cutoff,),
                )
                rows = cursor.fetchall()
                return [
                    {
                        "event_type": sanitize_text(row[0]),
                        "project_name": sanitize_text(row[1]),
                        "session_id": sanitize_text(row[2]),
                        "feedback_text": sanitize_multiline_text(row[3]),
                        "timestamp": row[4],
                    }
                    for row in rows
                ]
            finally:
                conn.close()

        except (sqlite3.Error, OSError):
            return []

    def get_recent_activity(self, window_seconds: int = 10) -> list:
        """Get the most recent activity event per event_code within the time window.

        Reads from the activity_events table in the pace-maker SQLite database.
        Returns one entry per event_code (most recent across all sessions).

        Args:
            window_seconds: How many seconds back to look (default 10)

        Returns:
            List of dicts with 'event_code' and 'status' keys.
            Returns [] if database is unavailable or table does not exist.
        """
        if not self.db_path.exists():
            return []

        try:
            import time

            cutoff = time.time() - window_seconds

            conn = self._open_db(self.db_path)
            try:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT event_code, status
                    FROM activity_events
                    WHERE timestamp > ?
                      AND id IN (
                          SELECT id FROM activity_events ae2
                          WHERE ae2.event_code = activity_events.event_code
                            AND ae2.timestamp > ?
                          ORDER BY ae2.timestamp DESC
                          LIMIT 1
                      )
                    GROUP BY event_code
                    """,
                    (cutoff, cutoff),
                )
                rows = cursor.fetchall()
                return [
                    {
                        "event_code": sanitize_text(row[0]),
                        "status": sanitize_text(row[1]),
                    }
                    for row in rows
                ]
            finally:
                conn.close()

        except (sqlite3.Error, OSError):
            return []

    def get_active_agent_tree(self):
        """Read the agent activity tree from session_registry.db.

        Returns list of root dicts or None if registry unavailable.
        An empty list means no active agents.
        None means the DB is missing or a read error occurred.
        """
        import time as _time

        registry_path = self.registry_path
        if not registry_path.exists():
            return None
        try:
            conn = self._open_db(registry_path)
            conn.row_factory = sqlite3.Row
            try:
                now = _time.time()
                stale_cutoff = now - AGENT_STALE_SECONDS
                ended_cutoff = now - AGENT_ENDED_VISIBLE_SECONDS

                # os_user is an additive nullable column (pace-maker #187);
                # registries written by older pace-maker versions lack it.
                agent_cols = {r[1] for r in conn.execute("PRAGMA table_info(agents)")}
                user_col = "os_user" if "os_user" in agent_cols else "NULL AS os_user"
                rows = conn.execute(
                    "SELECT agent_id, session_id, role, subagent_type, "
                    f"workspace_root, last_seen, ended_at, {user_col} "
                    "FROM agents "
                    "WHERE (ended_at IS NULL AND last_seen >= ?) "
                    "OR (ended_at IS NOT NULL AND ended_at >= ?) "
                    "ORDER BY session_id, "
                    "CASE role WHEN 'root' THEN 0 ELSE 1 END, "
                    "last_seen DESC",
                    (stale_cutoff, ended_cutoff),
                ).fetchall()

                return self._agent_build_tree(conn, rows, now)
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            logging.debug("get_active_agent_tree failed reading registry: %s", exc)
            return None

    def get_active_agent_tree_cached(self):
        """Cached version of get_active_agent_tree with AGENT_TREE_CACHE_TTL_SECONDS TTL."""
        import time as _time

        now = _time.time()
        cache = getattr(self, "_agent_tree_cache", None)
        cache_time = getattr(self, "_agent_tree_cache_time", 0)
        if cache is not None and (now - cache_time) < AGENT_TREE_CACHE_TTL_SECONDS:
            return cache
        result = self.get_active_agent_tree()
        self._agent_tree_cache = result
        self._agent_tree_cache_time = now
        return result

    def _agent_classify_status(self, ended_at, now: float) -> str:
        """Classify an agent row as active, ended_visible, or purged.

        Args:
            ended_at: Unix timestamp of agent termination, or None if still running.
            now: Current Unix timestamp for comparison.

        Returns:
            'active', 'ended_visible', or 'purged'.
        """
        if ended_at is None:
            return "active"
        if now - ended_at <= AGENT_ENDED_VISIBLE_SECONDS:
            return "ended_visible"
        return "purged"

    def _agent_get_actions(self, conn, agent_id: str) -> list:
        """Fetch the 3 most recent actions for an agent, oldest first.

        Args:
            conn: Open sqlite3 connection with row_factory set to sqlite3.Row.
            agent_id: Agent identifier to query.

        Returns:
            List of dicts with keys tool_name, target, ts — oldest action first.
        """
        action_rows = conn.execute(
            "SELECT tool_name, target, ts FROM agent_actions "
            "WHERE agent_id = ? ORDER BY ts DESC, id DESC LIMIT 3",
            (agent_id,),
        ).fetchall()
        return list(
            reversed(
                [
                    {
                        "tool_name": sanitize_text(r["tool_name"]),
                        "target": sanitize_text(r["target"]),
                        "ts": r["ts"],
                    }
                    for r in action_rows
                ]
            )
        )

    @staticmethod
    def _foreign_os_user(raw) -> str:
        """Sanitised os_user of a row, or '' when absent or the current user.

        Single-user installs therefore render exactly as before; only other
        OS users sharing the registry (pace-maker #187) are labelled.
        """
        user = sanitize_text(raw, OS_USER_MAX_LEN)
        return "" if user == current_os_user() else user

    def _agent_build_tree(self, conn, rows, now: float) -> list:
        """Assemble the agent tree from DB rows.

        Groups subagents under their root sessions.  Subagents whose root
        session is absent are collected under a synthetic '(parent ended)' group.

        Args:
            conn: Open sqlite3 connection for action queries.
            rows: Fetched agent rows from the agents table.
            now: Current Unix timestamp.

        Returns:
            Sorted list of root/group dicts ready for display.
        """
        roots_map = {}
        subagent_rows = []

        for row in rows:
            status = self._agent_classify_status(row["ended_at"], now)
            if row["role"] == "root":
                if (
                    status == "active"
                    and (now - row["last_seen"]) > AGENT_STALE_VISUAL_SECONDS
                ):
                    status = "ended_visible"
                root = {
                    "agent_id": row["agent_id"],
                    "workspace_root": sanitize_text(row["workspace_root"]),
                    "actions": self._agent_get_actions(conn, row["agent_id"]),
                    "status": status,
                    "subagents": [],
                }
                foreign_user = self._foreign_os_user(row["os_user"])
                if foreign_user:
                    root["os_user"] = foreign_user
                roots_map[row["session_id"]] = root
            else:
                subagent_rows.append((row, status))

        orphans = []
        for row, status in subagent_rows:
            sub = {
                "agent_id": row["agent_id"],
                "subagent_type": sanitize_text(row["subagent_type"]),
                "actions": self._agent_get_actions(conn, row["agent_id"]),
                "status": status,
            }
            parent = roots_map.get(row["session_id"])
            if parent is not None:
                parent["subagents"].append(sub)
            else:
                orphans.append(sub)

        result = list(roots_map.values())
        if orphans:
            result.append(
                {
                    "label": "(parent ended)",
                    "workspace_root": "",
                    "status": "ended_visible",
                    "subagents": orphans,
                }
            )
        result.sort(
            key=lambda r: (r.get("status") != "active", r.get("workspace_root", ""))
        )
        return result

    def get_recent_error_count(self, hours: int = 24) -> int:
        """Count ERROR-level log entries from the last N hours.

        Scans rotated log files (today's and yesterday's) for errors.

        Args:
            hours: Number of hours to look back (default: 24)

        Returns:
            Count of ERROR entries within the time window
        """
        import re
        from datetime import timedelta

        LOG_FILE_PREFIX = "pace-maker-"
        LOG_FILE_SUFFIX = ".log"

        try:
            cutoff_time = datetime.now() - timedelta(hours=hours)
            error_count = 0
            pattern = re.compile(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[ERROR\]")

            # Get log files for last 2 days
            log_files = []
            for i in range(2):
                date = datetime.now() - timedelta(days=i)
                date_str = date.strftime("%Y-%m-%d")
                log_path = self.pm_dir / f"{LOG_FILE_PREFIX}{date_str}{LOG_FILE_SUFFIX}"
                if log_path.exists():
                    log_files.append(log_path)

            if not log_files:
                return 0

            for log_file in log_files:
                try:
                    with open(log_file, "r") as f:
                        for line in f:
                            match = pattern.match(line)
                            if match:
                                try:
                                    ts = datetime.strptime(
                                        match.group(1), "%Y-%m-%d %H:%M:%S"
                                    )
                                    if ts >= cutoff_time:
                                        error_count += 1
                                except ValueError:
                                    continue
                except (OSError, IOError):
                    continue

            return error_count
        except Exception:
            return 0
