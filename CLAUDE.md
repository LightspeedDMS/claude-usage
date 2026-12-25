# Claude Usage Monitor

## Overview

Live-updating terminal dashboard for monitoring Claude Code and Anthropic Console account usage. Supports dual-mode operation:
- **Code Mode**: 5-hour and 7-day rate limits, utilization tracking (30-second polling)
- **Console Mode**: Personal Claude Code usage, MTD cost tracking, EOM projections (5-minute polling)

## Architecture

**Modular design with 5 components:**

- **auth.py**: Authentication management
  - `OAuthManager`: Claude Code OAuth tokens
  - `AdminAuthManager`: Anthropic Console Admin API keys

- **api.py**: API client wrapper
  - `ClaudeAPIClient`: Code mode - Usage and profile endpoints
  - `ConsoleAPIClient`: Console mode - Organization info, per-user Claude Code usage

- **storage.py**: Database and analytics
  - `UsageStorage`: SQLite operations for both Code and Console snapshots
  - `UsageAnalytics`: Rate calculation and projections for both modes

- **display.py**: UI rendering
  - `UsageRenderer`: Code mode - 5-hour and 7-day limits display
  - `ConsoleRenderer`: Console mode - Current user's Claude Code usage only

- **monitor.py**: Main orchestration
  - Dual-mode support with automatic detection
  - Mode-specific polling: 30s (Code) / 5min (Console)
  - Entry point

## Key Features

### Code Mode
- **OAuth Authentication**: Claude Code OAuth tokens for usage/profile data
- **5-Hour Limit Tracking**: Real-time utilization percentage and reset countdown
- **7-Day Limit Tracking**: Extended rate limit when active
- **Polling**: Every 30 seconds

### Console Mode
- **Admin API Key**: Environment variable or credentials file
- **Mode Detection**: Automatic based on Admin API key presence
- **Current User Claude Code Usage Only**: Personal usage tracking via `/v1/organizations/usage_report/claude_code` endpoint
  - Day-by-day aggregation of costs by user email
  - Current user identification via system username matching or OAuth profile
  - Displays "Your Claude Code Usage: $X.XX" for current user only
  - **NOT organization-wide** - only your personal costs
- **MTD Tracking**: Month-to-date personal spending
- **EOM Projections**: End-of-month cost forecasting based on progressive window rate calculation
- **Error Display**: Rate limits and API errors shown prominently
- **Polling**: Every 5 minutes (respects Admin API rate limits)

## Data Flow

### Code Mode
1. OAuth token → usage/profile APIs
2. Usage data displayed with 5-hour and 7-day limits
3. Updates every 30 seconds

### Console Mode
1. Admin API key → organization and usage APIs
2. MTD date ranges calculated automatically
3. Per-user Claude Code usage fetched via day-by-day parallel iteration
4. Current user email identified via system username or OAuth profile
5. ONLY current user's cost displayed (not organization-wide)
6. Progressive window rate calculation for EOM projections
7. Updates every 5 minutes
8. Errors displayed with red border and warning messages

## Danger Bash Display

The monitor displays danger bash validation status from pace-maker in the left column pacing status section:

- **"Danger Bash: on/off"**: Status indicator read from `danger_bash_enabled` in pace-maker config
- **Rules count with breakdown**: Shows merged rule count using compact math format (e.g., `55 (55 + 0 - 0)`) with green defaults, cyan custom, red deleted — same display pattern as clean code rules
- **Blockage row**: "Danger Bash" row in the right column blockage stats for `intent_validation_dangerbash` events

**Key constant**: `DEFAULT_DANGER_BASH_RULES_COUNT = 55` in `pacemaker_integration.py`

---

## Codex PAYG Billing Display

Hook Model field color-coding handles both subscription and PAYG Codex billing:

- **PAYG mode** (`codex_limit_id == "premium"`): Displays in **cyan** — no usage percentage available for PAYG plans
- **Subscription mode**: Preserves existing threshold-based coloring — green (<=50%), yellow (51-75%), orange (76-95%), red (>95%)

The `codex_limit_id` and `codex_plan_type` fields are read from pace-maker's `codex_usage` SQLite table via `pacemaker_integration.py`.

A Hook Model value that does not fit beside its label gets its own right-aligned line (`render_bottom_section`); it is external text and is escaped.

---

## Per-Model Limits and Model Families (issue #12)

- `code_mode/model_limits.py::model_limits()` turns both API shapes (`limits[]` entries of kind `weekly_scoped`, and `seven_day_opus`/`seven_day_sonnet`) into the rendered rows; never hardcode a model list. A usage key the renderer needs must also be in the key tuple of `monitor.py::_refresh_from_model`, or the API-cache path drops it.
- `token_cost_analyzer`: `core.py::MODEL_FAMILIES` sizes every feature column and report row (append only). A new family also needs an `API_PRICING` entry (keep equal to pace-maker's `API_PRICING`) and, if wanted, a row in `regression.py::_RATIO_PAIRS`.

---

## Reviewer Tags in Governance Event Feed

The governance event feed displays reviewer identity extracted from `[REVIEWER:xxx]` tags in event feedback text:

- **`[Codex]`**: Yellow — indicates GPT-5 Codex was the reviewing model
- **`[SDK]`**: Green — indicates Anthropic SDK (Claude) was the reviewing model
- **`[Gem]`**: Cyan — indicates Gemini was the reviewing model
- **No tag**: Legacy events without reviewer identity display normally (backwards compatible)

---

## RS/DG Activity & Governance Indicators (issue #8)

pace-maker 2.36.x added two activity/governance event codes on top of the pre-existing `IV`/`TD`/`CC` PreToolUse trio:

- **`RS`** — Reasoning-Summary intent exception (claude-pace-maker issue #151): an APPROVED verdict reached via a reasoning-summary or visible-text intent source rather than a formal `INTENT:` declaration. Recorded with activity status `"green"`.
- **`DG`** — Degraded review (claude-pace-maker issue #131): an APPROVED verdict where one or more verifiers failed to respond. Recorded with activity status `"yellow"`.

Both are wired in `display.py`:
- `_ACTIVITY_GROUPS`'s first tuple is `("IV", "TD", "CC", "RS", "DG")` — RS/DG sit next to the intent-validation indicators on the activity line (`▸ IV·TD·CC·RS·DG ST·CX ...`).
- `_STATUS_STYLES` has a `"yellow": "bold yellow"` entry (previously only green/red/blue existed) so an active DG event renders distinctly instead of falling back to dim.
- `render_event_feed()`'s `_ICON_MAP` maps `RS` → `✓` (check mark) and `DG` → `⚡` (high voltage), so governance events of these types no longer render the `"?"` fallback icon.

See `tests/test_issue_8_rs_dg_indicators.py` for the regression coverage.

Reviewer tag extraction uses the `_REVIEWER_TAG_RE` regex pattern in `display.py`, matching against the `REVIEWER_TAGS` lookup dict.

---

## Agent Activity Panel

The bottom-left panel has a 2-view carousel toggled with LEFT/RIGHT arrow keys:

- **Settings (1/2)**: Pacing status indicators (default view)
- **Activity (2/2)**: Live cross-session agent tree

The Activity view reads `~/.claude-pace-maker/session_registry.db` (read-only WAL, 5s timeout) via `PaceMakerReader.get_active_agent_tree_cached()` (2s TTL). Returns `None` when DB is missing (displays "(registry unavailable)") or `[]` when no active agents.

Tree structure: root agents show `▸ workspace_name` with tool trails (`E:foo.py → B:pytest`), subagents show `↳ subagent_type`. Ended agents are dimmed with `(ended)` suffix. Orphan subagents (root already purged) group under `(parent ended)`.

Tool abbreviations: E=Edit, W=Write, R=Read, B=Bash, G=Grep, L=Glob, T=Task, F=WebFetch, S=WebSearch, N=NotebookEdit.

Key functions: `format_action()`, `format_trail()`, `render_agent_line()`, `render_activity_panel()` in `display.py`. Panel state: `CodeMonitor.panel_index` (0 or 1).

---

## Shared Data Dir (issue #11, pace-maker #187)

- `PaceMakerReader.db_path` / `.registry_path` are properties resolved on every access by `code_mode/shared_data_dir.py::resolve_monitoring_dir(pm_dir)`. Only `usage.db` and `session_registry.db` move; `config_path`, `state_path`, rule YAMLs, logs, `install_source`, `profile_cache.json` stay under `pm_dir`. Never build those two DB paths from `pm_dir` directly.
- The resolver is a small local copy of pace-maker's `pacemaker.data_dir` rules (non-empty string, absolute, not the per-user dir by realpath; absent/null/unparseable config = legacy) so it works with any installed pace-maker version. Keep it in sync if pace-maker's rules change (`claude-pace-maker/docs/dev/shared-data-dir.md`).
- Configured-but-unusable setting (invalid value, dir missing or not readable AND writable by the current user like pace-maker's `validate_shared_data_dir`, symlink/special file where a DB belongs): `_monitoring_file()` returns a path under `UNUSABLE_SHARED_DIR` (cannot exist), so every reader reports "no data"; `shared_data_dir_error()` returns the reason and `get_status()` puts it in `shared_data_dir_error`, which the Pace Maker panel and the Activity panel show. No fallback to the per-user DBs, ever. `SharedDataDirError` is an `OSError` so readers that catch `(sqlite3.Error, OSError)` degrade instead of crashing. `config.json` is parsed once per (mtime, size).
- **What is read-only:** the monitor's own SQLite readers (`_open_db()`: blockage/Langfuse/secrets metrics, governance and activity events, codex usage, agent tree) and the token analyzer (`open_untrusted_db`) open shared DBs with URI `mode=ro`, refuse symlinks/FIFOs (`ensure_regular_db`) and re-check the file identity after the first query (`confirm_same_file`; a swap after that cannot be detected because SQLite cannot be told not to follow symlinks).
- **What is NOT read-only:** pace-maker's `UsageModel` (usage snapshots, fallback state, coefficients; also `CodeMonitor._refresh_from_model`) is pace-maker's own reader/writer. It may create, migrate or chmod the shared `usage.db` exactly like a pace-maker hook, going through pace-maker's own shared-file handling; the monitor user is a pace-maker user too, hence the writable-dir requirement. Every construction goes through `PaceMakerReader._usage_model()`, which returns `None` (no model, no log lines, no mkdir) while `shared_data_dir_error()` is set.
- Rows are untrusted (written by other OS users): everything rendered goes through `sanitize_text` / `sanitize_multiline_text`; blockage categories must match `VALID_BLOCKAGE_CATEGORY` (`[a-z0-9_]{1,64}`) or the row is dropped; `render_agent_line`, `render_activity_panel`, blockage labels, the event-feed header and feedback (`rich.markup.escape`, not a hand-rolled `replace`) are markup-escaped, and `CodeMonitor._safe_get_display()` turns any remaining render failure into an error panel instead of ending the Live loop. Add a forged-row test for any new rendered column. The current OS user for the `@user` label comes from `pwd` (`current_os_user()`), never from `LOGNAME`/`USER`.
- Markup safety rules: never escape text and then insert tags (a backslash in the text escapes the tag): tokenize first, then escape each piece with `_escape_piece(piece, before_tag)`. The event feed parses its lines one by one (a tag must never span two lines). The feed column degrades alone (`render_with_event_feed`), `_safe_get_display` is the last resort. rich >= 15 drops one backslash in front of a non-tag `[` (cosmetic), so fuzz tests compare modulo that.
- Shared read-only opens run connect plus first query inside `shared_umask()` (refcounted umask 007, like pace-maker's `_umask_scope`) because SQLite creates `-wal`/`-shm` even for `mode=ro`. The shared dir itself must be setgid with a group-rw default ACL (README of pace-maker, "Shared data directory"); the umask scope only narrows the creation window, it does not replace the ACL.
- `os_user` (nullable, additive) is read from `agents` only if the column exists; it is attached to root nodes only when it differs from the current user.
- Tests: `tests/test_shared_data_dir_11.py`, `test_pacemaker_shared_dir_11*.py` (real files under a temp HOME; the integration test runs real pace-maker code from `~/Dev/claude-pace-maker/src` or `CLAUDE_USAGE_TEST_PACEMAKER_SRC`, skipped if absent). Running the suite needs `pytest`, `rich`, `requests`, `numpy`.

## Technologies

- **Rich**: Terminal UI with progress bars and live updates
- **SQLite**: Local usage history storage
- **Requests**: HTTP client for API calls
- **Python 3.6+**: Core language
