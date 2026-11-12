"""Issue #11: display of the shared_data_dir error and of untrusted rows.

Real renderer, real Rich output; no mocks.
"""

import time

from claude_usage.code_mode.display import UsageRenderer, render_activity_panel

from tests.viz_regression_helpers import (
    _make_pacemaker_status,
    _make_usage,
    _render_to_str,
)

ERROR_TEXT = "shared_data_dir '/nope/shared' does not exist"


def _render_top(pm_status) -> str:
    renderer = UsageRenderer()
    return _render_to_str(
        renderer.render(None, _make_usage(), None, None, pacemaker_status=pm_status)
    )


class TestSharedDirErrorDisplay:
    def test_pacemaker_panel_shows_the_error_not_no_data(self):
        pm = _make_pacemaker_status(has_data=False)
        pm["shared_data_dir_error"] = ERROR_TEXT
        out = _render_top(pm)
        assert "ERROR" in out
        assert ERROR_TEXT in out
        assert "No usage data yet" not in out

    def test_no_error_keeps_the_original_no_data_text(self):
        pm = _make_pacemaker_status(has_data=False)
        pm["shared_data_dir_error"] = None
        assert "No usage data yet" in _render_top(pm)

    def test_error_text_cannot_inject_markup(self):
        pm = _make_pacemaker_status(has_data=False)
        pm["shared_data_dir_error"] = "bad [/oops] [bold]path"
        assert "bad [/oops] [bold]path" in _render_top(pm)

    def test_activity_panel_shows_unavailable_reason(self):
        lines = render_activity_panel(None, unavailable_reason=ERROR_TEXT)
        assert lines == [ERROR_TEXT]

    def test_activity_panel_default_text_unchanged(self):
        assert render_activity_panel(None) == ["(registry unavailable)"]

    def test_bottom_section_activity_panel_gets_the_status_error(self):
        pm = _make_pacemaker_status(has_data=False)
        pm["shared_data_dir_error"] = ERROR_TEXT
        out = _render_to_str(
            UsageRenderer().render_bottom_section(
                pm, {}, panel_index=1, agent_tree=None
            )
        )
        assert ERROR_TEXT in out


class TestEventFeedHostileHeader:
    def test_markup_in_project_name_and_event_type_does_not_raise(self):
        event = {
            "event_type": "[/x]IV",
            "project_name": "[/proj][bold]",
            "feedback_text": "ok",
            "timestamp": time.time(),
        }
        out = _render_to_str(UsageRenderer().render_event_feed([event], 60))
        assert "[/proj][bold]" in out
