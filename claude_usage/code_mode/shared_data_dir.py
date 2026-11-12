"""Resolver for pace-maker's shared monitoring data directory (issue #11).

pace-maker (claude-pace-maker#187) can move its two monitoring SQLite
databases (``usage.db``, ``session_registry.db``) to a directory shared by
several OS users. The opt-in is ``"shared_data_dir"`` in the per-user
``~/.claude-pace-maker/config.json``. Everything else (config, state, rule
YAMLs, logs, install_source, profile_cache.json) stays per user.

This is a deliberately small local re-implementation of pace-maker's
``pacemaker.data_dir`` validation rules (rather than an import of it) so the
monitor works with any installed pace-maker version and a configured but
unusable setting is a clear error, never a silent fallback to the per-user
database.

Rules (same as pace-maker):
- absent / null / unreadable / unparseable config.json -> legacy (per-user dir)
- present value must be a non-empty string and an absolute path, and must not
  be the per-user dir (compared by realpath)

Rows in the shared databases are written by other OS users and are untrusted:
``sanitize_text`` must be applied to any text from them rendered to a terminal.
"""

import json
import logging
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Any

SHARED_DATA_DIR_KEY = "shared_data_dir"
SANITIZE_DEFAULT_MAX_LEN = 120
_SIDE_FILE_SUFFIXES = ("-wal", "-shm", "-journal")
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class SharedDataDirError(RuntimeError):
    """shared_data_dir is configured but invalid, missing or unusable."""


def _read_raw_setting(pm_dir: Path) -> Any:
    """Return the raw ``shared_data_dir`` value or None (legacy mode).

    A missing config.json means "not configured". An unreadable or malformed
    one is also legacy mode, exactly like pace-maker (the monitor's own
    config reader already degrades on a broken config); it is logged at debug
    level only because this runs on every poll and the TUI owns the terminal.
    """
    config_path = pm_dir / "config.json"
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        logging.debug("shared_data_dir: cannot read %s: %s", config_path, exc)
        return None
    if not isinstance(data, dict):
        logging.debug("shared_data_dir: %s is not a JSON object", config_path)
        return None
    return data.get(SHARED_DATA_DIR_KEY)


def resolve_monitoring_dir(pm_dir: Path) -> Path:
    """Directory holding the monitoring DBs: the shared dir if configured.

    Args:
        pm_dir: The per-user pace-maker directory (holds config.json).

    Raises:
        SharedDataDirError: the setting is present but not a usable path.
    """
    value = _read_raw_setting(pm_dir)
    if value is None:
        return pm_dir
    if not isinstance(value, str) or not value.strip():
        raise SharedDataDirError(
            f"{SHARED_DATA_DIR_KEY} must be a non-empty string, got {value!r}"
        )
    expanded = os.path.expanduser(value.strip())
    if not os.path.isabs(expanded):
        raise SharedDataDirError(
            f"{SHARED_DATA_DIR_KEY} '{value}' must be an absolute path"
        )
    normalized = os.path.normpath(expanded)
    if os.path.realpath(normalized) == os.path.realpath(str(pm_dir)):
        raise SharedDataDirError(
            f"{SHARED_DATA_DIR_KEY} must not be the per-user directory "
            f"'{normalized}'"
        )
    return Path(normalized)


def check_monitoring_dir(monitoring_dir: Path, pm_dir: Path) -> None:
    """Raise SharedDataDirError if a shared dir is unusable. No-op in legacy mode."""
    if monitoring_dir == pm_dir:
        return
    if not monitoring_dir.exists():
        raise SharedDataDirError(
            f"{SHARED_DATA_DIR_KEY} '{monitoring_dir}' does not exist"
        )
    if not monitoring_dir.is_dir():
        raise SharedDataDirError(
            f"{SHARED_DATA_DIR_KEY} '{monitoring_dir}' is not a directory"
        )
    if not os.access(str(monitoring_dir), os.R_OK | os.X_OK):
        raise SharedDataDirError(
            f"{SHARED_DATA_DIR_KEY} '{monitoring_dir}' is not readable"
        )


def ensure_regular_db(db_path: Path) -> None:
    """Refuse a symlink/special file where a shared DB (or side file) belongs.

    The shared dir is writable by other OS users, who could plant a symlink or
    FIFO there. A missing file is fine (pace-maker has not written it yet).
    """
    for suffix in ("",) + _SIDE_FILE_SUFFIXES:
        candidate = str(db_path) + suffix
        try:
            mode = os.lstat(candidate).st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise SharedDataDirError(
                f"shared database file '{candidate}' is not a regular file "
                "(symlink or special file refused)"
            )


def sanitize_text(value: Any, max_len: int = SANITIZE_DEFAULT_MAX_LEN) -> str:
    """Make untrusted text safe for a single terminal line.

    Removes ANSI CSI sequences and control/format characters, collapses any
    whitespace (newlines, tabs, Unicode line separators) to single spaces and
    bounds the length (last character becomes an ellipsis when cut).
    """
    if max_len < 1:
        raise ValueError("max_len must be >= 1")
    if value is None:
        return ""
    text = _CSI_RE.sub("", str(value))
    text = "".join(
        ch
        for ch in text
        if ch.isspace() or unicodedata.category(ch) not in ("Cc", "Cf")
    )
    text = " ".join(text.split())
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


OS_USER_MAX_LEN = 32
FEEDBACK_MAX_LEN = 4000
# code point -> replacement: Unicode line/paragraph separators become newlines
# (category Zl/Zp would otherwise survive the Cc/Cf filter), tabs become spaces.
_NEWLINE_TRANSLATION = {0x2028: "\n", 0x2029: "\n", 0x0D: "\n", 0x09: " "}


def sanitize_multiline_text(value: Any, max_len: int = FEEDBACK_MAX_LEN) -> str:
    """Like sanitize_text but keeps newlines (for wrapped multi-line feedback).

    Removes ANSI CSI sequences and control/format characters other than
    newline; CR, Unicode line separators become newlines, tabs become spaces.
    Length is bounded with a trailing ellipsis, as in sanitize_text.
    """
    if max_len < 1:
        raise ValueError("max_len must be >= 1")
    if value is None:
        return ""
    text = _CSI_RE.sub("", str(value)).translate(_NEWLINE_TRANSLATION)
    text = "".join(
        ch for ch in text if ch == "\n" or unicodedata.category(ch) not in ("Cc", "Cf")
    )
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text
