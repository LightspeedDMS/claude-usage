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
- a shared dir must exist and be a directory the current user can read AND
  write (pace-maker's own readers, e.g. UsageModel, write to it)

Rows in the shared databases are written by other OS users and are untrusted:
``sanitize_text`` must be applied to any text from them rendered to a terminal.
"""

import json
import logging
import os
import pwd
import re
import stat
import threading
import unicodedata
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

SHARED_DATA_DIR_KEY = "shared_data_dir"
SANITIZE_DEFAULT_MAX_LEN = 120
_SIDE_FILE_SUFFIXES = ("-wal", "-shm", "-journal")
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

FileIdentity = Tuple[int, int]


class SharedDataDirError(OSError):
    """shared_data_dir is configured but invalid, missing or unusable.

    An OSError so that every reader that already degrades on
    ``(sqlite3.Error, OSError)`` also degrades on this instead of crashing.
    """


@lru_cache(maxsize=1)
def current_os_user() -> str:
    """Login name of the OS user running this process, from the passwd database.

    Not getpass.getuser(): that trusts LOGNAME/USER, which a caller can set.
    Cached because the uid is fixed for the life of the process.
    """
    return pwd.getpwuid(os.getuid()).pw_name


# Parsed setting per config path, keyed on the file's (mtime_ns, size) like
# pace-maker's data_dir._raw_setting: hot paths do not re-parse JSON on every
# call, yet a changed config is picked up.
_setting_cache: Dict[str, Tuple[Tuple[int, int], Any]] = {}
_setting_cache_lock = threading.Lock()


def _parse_raw_setting(config_path: Path) -> Any:
    """Parse config.json; any problem means legacy mode (None)."""
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError) as exc:
        logging.debug("shared_data_dir: cannot read %s: %s", config_path, exc)
        return None
    if not isinstance(data, dict):
        logging.debug("shared_data_dir: %s is not a JSON object", config_path)
        return None
    return data.get(SHARED_DATA_DIR_KEY)


def _read_raw_setting(pm_dir: Path) -> Any:
    """Return the raw ``shared_data_dir`` value or None (legacy mode).

    A missing config.json means "not configured". An unreadable or malformed
    one is also legacy mode, exactly like pace-maker (the monitor's own
    config reader already degrades on a broken config); it is logged at debug
    level only because the TUI owns the terminal. Cached on (mtime_ns, size).
    """
    config_path = pm_dir / "config.json"
    try:
        st = os.stat(config_path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        logging.debug("shared_data_dir: cannot stat %s: %s", config_path, exc)
        return None
    ident = (st.st_mtime_ns, st.st_size)
    key = str(config_path)
    with _setting_cache_lock:
        cached = _setting_cache.get(key)
        if cached is not None and cached[0] == ident:
            return cached[1]
    value = _parse_raw_setting(config_path)
    with _setting_cache_lock:
        _setting_cache[key] = (ident, value)
    return value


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
            f"pace-maker: {SHARED_DATA_DIR_KEY} must be a non-empty string, "
            f"got {value!r}"
        )
    expanded = os.path.expanduser(value.strip())
    if not os.path.isabs(expanded):
        raise SharedDataDirError(
            f"pace-maker: {SHARED_DATA_DIR_KEY} '{value}' must be an absolute path"
        )
    normalized = os.path.normpath(expanded)
    if os.path.realpath(normalized) == os.path.realpath(str(pm_dir)):
        raise SharedDataDirError(
            f"pace-maker: {SHARED_DATA_DIR_KEY} must not be the per-user "
            f"directory '{normalized}' (it holds code, config and secrets)"
        )
    return Path(normalized)


def check_monitoring_dir(monitoring_dir: Path, pm_dir: Path) -> None:
    """Raise SharedDataDirError if a shared dir is unusable. No-op in legacy mode.

    Mirrors pace-maker's validate_shared_data_dir: the dir must exist, be a
    directory and be writable (and searchable) by the current user.
    """
    if monitoring_dir == pm_dir:
        return
    if not monitoring_dir.exists():
        raise SharedDataDirError(
            f"pace-maker: {SHARED_DATA_DIR_KEY} '{monitoring_dir}' does not exist"
        )
    if not monitoring_dir.is_dir():
        raise SharedDataDirError(
            f"pace-maker: {SHARED_DATA_DIR_KEY} '{monitoring_dir}' is not a directory"
        )
    if not os.access(str(monitoring_dir), os.W_OK | os.X_OK):
        raise SharedDataDirError(
            f"pace-maker: {SHARED_DATA_DIR_KEY} '{monitoring_dir}' is not "
            f"writable by {current_os_user()} (need group rw, setgid dir)"
        )


def _not_regular(candidate: str) -> SharedDataDirError:
    return SharedDataDirError(
        f"pace-maker: shared database file '{candidate}' is not a regular file "
        "(symlink or special file refused)"
    )


def ensure_regular_db(db_path: Path) -> Optional[FileIdentity]:
    """Refuse a symlink/special file where a shared DB (or side file) belongs.

    The shared dir is writable by other OS users, who could plant a symlink or
    FIFO there. A missing file is fine (pace-maker has not written it yet).

    Returns:
        (st_dev, st_ino) of the main DB file, or None if it does not exist, so
        the caller can re-check it with confirm_same_file after connecting.
    """
    identity: Optional[FileIdentity] = None
    for suffix in ("",) + _SIDE_FILE_SUFFIXES:
        candidate = str(db_path) + suffix
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode):
            raise _not_regular(candidate)
        if suffix == "":
            identity = (st.st_dev, st.st_ino)
    return identity


def confirm_same_file(db_path: Path, expected: Optional[FileIdentity]) -> None:
    """Raise if the main DB file is no longer the one ensure_regular_db saw.

    Called after the connection's first query. It narrows (it cannot close)
    the window in which another user swaps the file between our lstat and
    SQLite's own open(): SQLite cannot be told not to follow symlinks.
    """
    try:
        st = os.lstat(str(db_path))
    except FileNotFoundError:
        st = None
    if st is not None and not stat.S_ISREG(st.st_mode):
        raise _not_regular(str(db_path))
    actual = None if st is None else (st.st_dev, st.st_ino)
    if actual != expected:
        raise SharedDataDirError(
            f"pace-maker: shared database '{db_path}' was replaced while opening it"
        )


SHARED_UMASK = 0o007
_umask_lock = threading.Lock()
_umask_depth = 0
_umask_saved = 0


@contextmanager
def shared_umask() -> Iterator[None]:
    """Hold umask 007 (refcounted under a lock); restore on the last exit.

    SQLite creates ``-wal``/``-shm`` lazily with the process umask, even for
    a ``mode=ro`` connection, and only fixes their mode afterwards; with
    umask 022 another OS user can hit that window. Same design as pace-maker's
    ``data_dir._umask_scope``: the umask is process-wide, so entries are
    counted and the original value is restored by the last one out. Keep the
    scope tight (connect + first query only).

    Caveat: this refcount and pace-maker's own ``_umask_scope`` (entered
    inside UsageModel) are two separate refcounts over the one process
    umask. Overlapping scopes from different threads could therefore
    restore a wrong value. That is safe here only because every DB open
    happens on the main thread; the other thread is the stdin key reader,
    which never touches a database.
    """
    global _umask_depth, _umask_saved
    with _umask_lock:
        if _umask_depth == 0:
            _umask_saved = os.umask(SHARED_UMASK)
        _umask_depth += 1
    try:
        yield
    finally:
        with _umask_lock:
            _umask_depth -= 1
            if _umask_depth == 0:
                os.umask(_umask_saved)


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
