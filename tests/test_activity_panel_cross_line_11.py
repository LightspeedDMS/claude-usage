"""Issue #11 re-review: markup must not pair up across Activity panel lines.

Real renderer and real Rich output; no test doubles.
"""

import random
import time

from claude_usage.code_mode.display import UsageRenderer

from tests.viz_regression_helpers import _make_pacemaker_status, _render_to_str

FUZZ_ALPHABET = "[]/\\ab #@"
FUZZ_SEED = 424242
FUZZ_CASES = 400
FUZZ_MAX_LEN = 12
FUZZ_MAX_AGENTS = 4
ACTIVITY_PANEL_INDEX = 1


def _agent(index: int, workspace: str, target: str) -> dict:
    return {
        "agent_id": f"a-{index}",
        "workspace_root": workspace,
        "status": "active",
        "subagents": [],
        "actions": [{"tool_name": "Edit", "target": target, "ts": time.time()}],
    }


def _render_activity(tree) -> str:
    return _render_to_str(
        UsageRenderer().render_bottom_section(
            _make_pacemaker_status(),
            {},
            panel_index=ACTIVITY_PANEL_INDEX,
            agent_tree=tree,
        )
    )


def test_closing_tag_split_across_two_agent_lines_does_not_raise():
    # line 1 ends with "[/" and line 2 starts with "▸ ]evil": joined by "\n"
    # they used to form the closing tag "[/\n▸ ]".
    tree = [_agent(0, "/w/one", "zzzzzz[/"), _agent(1, "/w/]evil", "ok")]
    out = _render_activity(tree)
    assert "Activity" in out
    assert "zzzzzz[/" in out
    assert "]evil" in out


def _junk(rng: random.Random) -> str:
    return "".join(
        rng.choice(FUZZ_ALPHABET) for _ in range(rng.randint(1, FUZZ_MAX_LEN))
    )


def test_seeded_fuzz_over_the_activity_panel():
    rng = random.Random(FUZZ_SEED)
    for _ in range(FUZZ_CASES):
        tree = [
            _agent(i, "/w/" + _junk(rng), _junk(rng))
            for i in range(rng.randint(1, FUZZ_MAX_AGENTS))
        ]
        out = _render_activity(tree)
        assert "Activity" in out, repr(tree)
