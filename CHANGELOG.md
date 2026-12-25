# Changelog

## [2.21.0] - 2026-12-25

Support for new models (#12).

### Added
- **Every model-scoped weekly limit is shown.** Each `limits` entry of kind `weekly_scoped` renders as a 7-day bar named from the API's `display_name`, on both refresh paths, so a new model needs no code change. The older `seven_day_opus` / `seven_day_sonnet` fields still render; a model present in both shapes is shown once. Malformed entries are skipped and long names are truncated. (`model_limits.py`, `display.py`, `monitor.py`)
- **Fable in `token_cost_analyzer`.** A fourth model family with list prices (input $8.00, output $40.00, cache read $0.20, cache create $10.00 per MTok). Raw mode now has 16 features, weighted mode adds a `fable_cost` column (also in `--output-json`), and the reports add Fable rows and a Fable/Sonnet ratio.

### Fixed
- **Long Hook Model IDs were wrapped or cut.** An ID that does not fit beside the label now gets its own right-aligned line, and the ID is markup-escaped.

### Changed
- Test fixtures use a neutral Codex profile name.

## [2.20.3] - 2026-11-12

### Fixed
- **A markup tag could pair up across two Activity panel lines.** `render_bottom_section` parsed `"\n".join(lines)` as one markup string, so an action target ending in `zzzzzz[/` on one agent line and a workspace `/w/]evil` on the next formed a closing tag, raised `MarkupError` and turned the whole Activity view into "Display error". The activity, left and right columns are now parsed line by line (`_markup_lines`). Regression test with that exact two-agent tree plus a seeded cross-line fuzz. (`display.py`)

### Changed
- Documented in `shared_umask` that it and pace-maker's own `_umask_scope` (inside `UsageModel`) are separate refcounts over the one process umask, which is safe only because all DB opens happen on the main thread (the other thread is the stdin key reader).

## [2.20.2] - 2026-11-12

Re-review fixes for the shared data dir support (#11).

### Fixed
- **Governance feedback could still raise `MarkupError` (H2).** `_md_to_rich` escaped the whole text first and then inserted `[bold]`/`[cyan]` tags, so a backslash before a marker (`` \`x` ``, `a \**b**`) escaped the inserted tag. It now tokenizes first and escapes each piece (`_escape_piece`), counting trailing backslashes itself so the result does not depend on the rich version; the code-fence branch and the activity panel's dimmed lines use the same rule. A seeded 100k-string fuzz over `[]/\*`ab #@\n` gives 0 errors.
- **A markup tag could span two feed lines.** The event feed joined its lines and parsed them as one markup string, so hostile feedback wrapped as `[x` / `]` formed a tag. Lines are now parsed one by one.
- **One bad event no longer blanks the whole screen.** `render_with_event_feed` degrades only the feed column to an "Event feed error" line; `_safe_get_display` remains the last resort.

### Changed
- `PaceMakerReader.db_path` setter accepts `None`, `Path` or path-like values (`os.fspath`) and raises `TypeError` otherwise, so a non-path can no longer become a stray SQLite file.
- `token_cost_analyzer` exits cleanly on `sqlite3.Error` too, and treats an explicit `--db-path` located directly in the configured shared dir as untrusted (read-only, symlinks refused).
- Shared read-only opens (monitor and token analyzer) run connect plus first query under a refcounted `umask(0o007)` scope (`shared_umask`, like pace-maker's `_umask_scope`), because SQLite creates `-wal`/`-shm` even for `mode=ro`. The shared dir therefore still needs setgid plus a group-rw default ACL (see `CLAUDE.md`).

## [2.20.1] - 2026-11-12

Code-review fixes for the shared data dir support (#11).

### Fixed
- **A forged blockage category could kill the monitor.** A category such as `[/]` in the shared `usage.db` raised `MarkupError` in the Live loop. Categories not matching `[a-z0-9_]{1,64}` are now dropped (and not counted), and blockage labels are markup-escaped. (`pacemaker_integration.py`, `display.py`)
- **Governance feedback could still inject a Rich tag.** `_md_to_rich` and the code-fence branch now use `rich.markup.escape` (a plain `replace("[", "\\[")` turned an attacker's `\[/]` into a real tag). The Live loop also survives any render error: `CodeMonitor._safe_get_display()` shows a "Display error" panel instead of exiting. (`display.py`, `monitor.py`)
- **Invalid `shared_data_dir` no longer reaches pace-maker's `UsageModel`.** It was built with the sentinel path every second (log spam, mkdir attempts). All four construction sites go through `PaceMakerReader._usage_model()`, which returns `None` while `shared_data_dir_error()` is set; `_refresh_from_model` returns early.
- **`token_cost_analyzer` no longer creates or follows files in the shared dir.** For a shared `usage.db` it refuses symlinks/FIFOs, treats a missing DB as an error (it used to create an empty 0644 `usage.db`) and opens it `mode=ro`. (`tools/token_cost_analyzer/core.py`, `cli.py`)
- The shared dir must now be readable **and writable** (like pace-maker's own validation); an `r-x` dir is reported as an error instead of silently showing "No usage data yet".
- Stray `<MagicMock name='Path()' ...>` SQLite files created in the repo root by `tests/test_new_status_indicators.py` (the `db_path` setter no longer wraps the value in `Path()`).

### Changed
- Documentation now states exactly what is read-only: the monitor's own SQLite readers and the token analyzer. `UsageModel` is pace-maker's own reader/writer (it may create/migrate the shared `usage.db`, like any hook) and uses pace-maker's shared-file handling.
- The shared DB's file identity is re-checked after the first query (`confirm_same_file`); a swap after that point cannot be detected because SQLite cannot be told not to follow symlinks.
- The current OS user (for the `@user` label) comes from `pwd`, not `LOGNAME`/`USER`.
- `config.json`'s `shared_data_dir` is cached on (mtime, size); `SharedDataDirError` is an `OSError`; error messages use pace-maker's `pace-maker: ...` wording.

## [2.20.0] - 2026-11-12

### Added
- **Shared pace-maker data dir support (#11, claude-pace-maker#187).** When `~/.claude-pace-maker/config.json` has `"shared_data_dir"`, the monitor reads `usage.db` and `session_registry.db` from that directory (usage snapshots, blockage stats, governance/activity events, Langfuse/secrets metrics and the agent tree, including other OS users' sessions). `config.json`, `state.json`, rule YAMLs, logs, `install_source` and `profile_cache.json` stay per user. The setting is re-read on every access, so changes apply without restarting the monitor. Default installs (setting absent or null) behave exactly as before. (`claude_usage/code_mode/shared_data_dir.py`, `claude_usage/code_mode/pacemaker_integration.py`)
- **No silent fallback:** a configured but invalid value (not a non-empty string, not absolute, the per-user dir itself), a missing/unreadable shared dir, or a symlink/special file where a shared DB is expected shows a `Pace Maker: ERROR` panel (and the reason in the Activity panel) instead of stale per-user data.
- The monitor's own SQLite readers open shared DBs read-only (`mode=ro`); pace-maker's `UsageModel` is pace-maker's own reader/writer (see 2.20.1).
- Agent view labels sessions of another OS user as `workspace@user` (from the nullable `os_user` column; own-user and NULL rows render as before, older registries without the column keep working).
- `token_cost_analyzer --db-path` defaults to the monitoring data dir's `usage.db`; an invalid setting exits with the error.

### Security
- Text read from the shared DBs (workspace, subagent type, tool name, action target, event type/project/session/feedback, `os_user`) is stripped of control characters / ANSI sequences / newlines and length-bounded (120 chars, `os_user` 32), and Rich markup in it is escaped so another OS user cannot inject terminal escapes or crash rendering.

## [2.19.6] - 2026-10-15

### Fixed
- **macOS: stale credentials file beat the Keychain after a Claude account switch (#10).** On Darwin the Keychain is now the source of truth and `~/.claude/.credentials.json` is only a cache, used (with a logged warning) solely when the Keychain read fails; the file is rewritten whenever the Keychain differs (`accessToken`, `subscriptionType`, `rateLimitTier`). Linux is unchanged. (`claude_usage/code_mode/auth.py`)
- **Credentials are re-resolved on every poll cycle**, including when pace-maker's UsageModel supplies the usage data. When the access token changes, the cached profile is dropped and fetched again so the tier display follows the new account. (`claude_usage/code_mode/monitor.py`)
- **Pace-maker `profile_cache.json` fallback is validated**: ignored when older than 24h (`CodeMonitor.PROFILE_CACHE_MAX_AGE_SECONDS`) or when its `token_fingerprint` (first 16 hex of sha256 of the access token) differs from the current token. Caches without the key are age-checked only.
- **The Keychain read times out after 3s** (`KEYCHAIN_TIMEOUT_SECONDS`), so an open Keychain prompt can no longer freeze the monitor; on timeout it falls back to the file with a warning. (`claude_usage/code_mode/auth.py`)
- **`~/.claude/.credentials.json` is written atomically with mode 0600** (temp file in the same directory, then `os.replace`), so the token file is no longer world-readable. (`claude_usage/code_mode/auth.py`)

## [2.19.0] - 2026-06-18

### Added
- **Antigravity CLI (agy) governance feed tag.** All 11 agy model aliases (`agy`, `agy-flash`, `agy-flash-low`, `agy-flash-medium`, `agy-flash-high`, `agy-pro`, `agy-pro-low`, `agy-pro-high`, `agy-gpt-oss`, `agy-sonnet`, `agy-opus`) map to `[Agy]` tag rendered in `bright_green` in the governance event feed. Hook Model column shows `bright_green` for any agy model. (`claude_usage/code_mode/display.py`)

## [2.18.0] - 2026-05-13

### Fixed
- **Stale session cleanup**: Dead sessions no longer linger in the activity panel for 20 minutes when the pace-maker stop hook fails to call `mark_agent_ended()`. Root agents with no heartbeat for 3 minutes (`AGENT_STALE_VISUAL_SECONDS`) are dimmed as `ended_visible` and removed after 60s

## [2.17.0] - 2026-05-13

### Fixed
- **Activity panel line wrapping**: Collapse newlines and tabs in tool action targets to single spaces so each agent line fits on one row

## [2.16.0] - 2026-05-13

### Changed
- **Full-width activity panel**: Activity view takes the entire bottom section width instead of sharing with Blockages column
- **Removed redundant (ended) text**: Ended agents use dim styling only — no explicit "(ended)" suffix

## [2.15.0] - 2026-05-13

### Added
- **Agent Activity panel** (#6): Live cross-session agent tree in bottom-left carousel (LEFT/RIGHT arrows toggle Settings/Activity views)
- **Agent tree display**: Root agents show `▸ workspace_name` with tool trails (`E:foo.py`, `B:pytest`), subagents show `↳ subagent_type`
- **Tool abbreviations**: E=Edit, W=Write, R=Read, B=Bash, G=Grep, L=Glob, T=Task, F=WebFetch, S=WebSearch, N=NotebookEdit
- **2-second cache**: `get_active_agent_tree_cached()` reads session_registry.db with WAL mode and 5s timeout

## [2.14.0] - 2026-05-13

### Added
- **Random/failover hook model display** (#67): Hook Model column shows `rand` in `bright_magenta` for random expressions (`*`), `fo` in `bright_yellow` for failover expressions (`|`), with full expression shown as subtitle. Governance feed shows `[Rand]` tag in magenta and `[FO]` tag in yellow for corresponding reviewer identifiers

## [2.11.0] - 2026-04-07

### Added
- **Competitive expression subtitle** (#63): Hook Model column now shows the full expression (e.g. `opus+gpt-5->haiku`) as a second line in `bright_blue` below the `comp` label

## [2.9.0] - 2026-04-06

### Added
- **Competitive hook model display** (#63): Hook Model column shows `comp` in `bright_blue` when a competitive expression (`m1+m2->synthesizer`) is configured — compact and readable on dark backgrounds

### Changed
- **`[Comp]` governance tag color** (#63): Changed from dark `blue` to `bright_blue` for readability on dark terminal backgrounds
- **Bracket reviewer tag format** (#63): Competitive expressions displayed as `[expression]` (e.g. `[opus+gpt-5->haiku]`) in governance event feed instead of `REVIEWER:` prefix format

## [2.8.2] - 2026-04-05

### Fixed
- **Gemini hook model display** (#54): Hook model column now shows `gem-flash`/`gem-pro` (short names) instead of raw `gemini-flash`/`gemini-pro` strings
- **Gemini reviewer tags** (#54): `REVIEWER_TAGS` updated with `gem-flash` and `gem-pro` keys replacing old `gemini` key; `[Gem]` label displayed in cyan in governance event feed
- **Gemini hook model color** (#54): `gemini` hook models now rendered in cyan in the Hook Model display column, matching reviewer tag color

## [2.8.1] - 2026-04-05

### Fixed
- **Danger bash blockage stats missing** (#58): Added `intent_validation_dangerbash` to hardcoded categories list in `get_blockage_stats()` — blockages were recorded in DB but silently dropped by the monitor query

## [2.8.0] - 2026-04-05

### Added
- **Danger Bash status indicator** (#58): "Danger Bash: on/off" status line in monitor left column pacing status display
- **Danger Bash rules count with breakdown** (#58): Shows merged rule count with compact math format (same pattern as clean code rules display); `DEFAULT_DANGER_BASH_RULES_COUNT = 55`
- **"Danger Bash" blockage row** (#58): New row in blockage stats right column for `intent_validation_dangerbash` events
- **Reviewer tags in governance event feed** (#60): Extracts `[REVIEWER:xxx]` tag from governance event feedback and displays colored reviewer identity — `[Codex]` yellow, `[SDK]` green, `[Gem]` cyan; backwards compatible with legacy events (no tag = no display)

### Changed
- **Hook Model PAYG display** (#59): Codex PAYG mode (`limit_id="premium"`) now displays in cyan; subscription mode preserves existing red/orange/yellow color coding based on usage thresholds
- **`codex_limit_id` and `codex_plan_type`** (#59): Wired through `pacemaker_integration.py` status dict for downstream display consumption

## [2.7.0] - 2026-04-04

### Added
- **Merged rule count display** (#55): `_get_clean_code_rules_count()` now calls `load_rules()` for actual merged count (defaults minus deleted plus custom) instead of `get_default_rules()` for default-only count
- **`_get_clean_code_rules_breakdown()`**: Returns custom/deleted counts for display; returns None when no customizations exist
- **Colored rule breakdown**: Rules field shows compact math format `25 (25 + 1 - 0)` with green defaults, cyan custom, red deleted when customizations exist; plain green count when none

### Changed
- **`DEFAULT_CLEAN_CODE_RULES_COUNT`**: Updated from 25 to 20 to match pace-maker v2.11.0 refactored rule set

## [2.6.0] - 2026-04-04

### Added
- **Codex GPT-5 usage color-coding** (#57): Hook Model field now color-codes "gpt-5" based on Codex subscription usage read from pace-maker's `codex_usage` SQLite table — green (≤50%), yellow (51–75%), orange (76–95%), red (>95%)
- **`_read_codex_usage()`** in `pacemaker_integration.py`: Reads single-record `codex_usage` table from pace-maker `usage.db`; gracefully returns `None` on missing table or DB errors
- **`codex_primary_pct` / `codex_secondary_pct`** added to pacemaker status dict: Populated in both `has_data=True` and `has_data=False` paths for consistent downstream consumption
- **Color threshold constants**: `CODEX_RED_THRESHOLD=95`, `CODEX_ORANGE_THRESHOLD=75`, `CODEX_YELLOW_THRESHOLD=50`, `COLOR_ORANGE="#ff8c00"` in `display.py`
- **11 new unit tests**: `tests/test_codex_usage_display.py` covering all 4 color tiers at exact boundary values (50, 51, 75, 76, 95, 96), `max(primary, secondary)` logic, no-data default green, non-GPT model passthrough, and auto model cyan preservation

## [2.5.0] - 2026-03-30

### Added
- **Live governance event feed** (#52): Two-column layout with scrollable event feed showing intent validation rejections (✖), TDD failures (⚠), and clean code violations (⟡) from all Claude sessions
- **`get_governance_events()`**: Reads governance events from pace-maker SQLite DB with 1h time window, graceful degradation on errors
- **`render_event_feed()`**: Rich-rendered event feed with markdown formatting (bold, code, bullets), scroll indicators, and dynamic visible lines based on terminal height
- **`render_with_event_feed()`**: Two-column grid layout — fixed left column (existing metrics) + fluid right column (event feed) separated by │
- **Responsive layout**: Event feed appears at >= 85 columns, hides below; right column expands fluidly with terminal width
- **Keyboard scrolling**: Non-blocking daemon thread captures ↑/↓ arrow keys for scrolling through event history with cbreak terminal mode
- **Scroll state machine**: Auto-scroll to newest on new events unless user has manually scrolled; preserves position when user is reading
- **20 new tests**: `test_governance_events.py` (7), `test_event_feed_renderer.py` (7), `test_two_column_event_layout.py` (6)

### Fixed
- **Terminal display garbled during Live refresh**: Changed `tty.setraw()` to `tty.setcbreak()` for keyboard input — raw mode was disabling output processing needed by Rich

## [2.4.0] - 2026-03-26

### Added
- **`importlib.reload()` for pacemaker modules**: Rules count and version now update in real-time after `./install.sh` without requiring a monitor restart
- **`tests/conftest.py`**: Sets `PACEMAKER_TEST_MODE=1` globally to prevent test runs from polluting the production pace-maker log file
- **Module reload tests**: `test_pacemaker_module_reload.py` verifies rules count and version pick up changes dynamically

### Fixed
- **Stale rules count**: `DEFAULT_CLEAN_CODE_RULES_COUNT` updated from 17 to 25 to match pace-maker v2.5.0
- **Stale import in test**: `test_new_status_indicators.py` now imports `DEFAULT_CLEAN_CODE_RULES_COUNT` from the module instead of hardcoding 17
- **Test log pollution**: Test suite no longer writes errors/warnings to `~/.claude-pace-maker/pace-maker-*.log` (was inflating "Errors in 24hrs" counter)
