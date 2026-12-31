#!/usr/bin/env python3
"""Exercise the dashboard pane's timer without a terminal or a real profile."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from unittest.mock import patch

from dashboard_tui import DashboardTUI, rd
from test_dashboard import _bootstrap, _task, _write_session


class DashboardRefresh(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root, profile = _bootstrap(tmp.name, {"protected_blocks": [
            {"label": "Lunch", "start": "12:00", "end": "13:00"},
        ]})
        _write_session(profile, [_task("a", "Draft", "in_progress", started_at="09:00")])
        self.view = profile / "session" / "dashboard-view.txt"
        self.view.write_text("old view")
        self.pane = DashboardTUI()
        self.now = datetime.now().replace(hour=9, minute=10, second=0, microsecond=0)
        idle = [(self.now - timedelta(minutes=5), self.now - timedelta(minutes=2))]
        for change in (
            patch.dict(os.environ, WPL_ROOT=str(root)),
            patch.object(rd, "resolve_active_profile", return_value=profile),
            patch.object(rd, "_get_idle_periods", return_value=idle),
        ):
            change.start()
            self.addCleanup(change.stop)

    def test_minute_tick_preserves_config_and_idle_time(self):
        with patch.object(rd, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now
            self.pane._rerender()
            self.assertIn("09:10", self.view.read_text().splitlines()[0])
            self.pane.last_minute = "previous minute"
            clock.now.return_value += timedelta(minutes=1)
            self.assertTrue(self.pane._check_changes())
        text = self.view.read_text()
        self.assertIn("09:11", text.splitlines()[0])
        self.assertIn("Lunch", text)
        self.assertIn("8m/30m", text)
        self.assertIn("(-3m idle)", text)

    def test_invalid_session_does_not_replace_the_view(self):
        rd.get_paths()["session"].write_text("{")
        self.pane._rerender()
        self.assertTrue(self.pane.refresh_failed)
        self.assertEqual(self.view.read_text(), "old view")

    def test_failure_keeps_last_view_and_warning_clears_on_success(self):
        with patch.object(rd, "render", side_effect=OSError("private details")):
            self.pane._rerender()
        with redirect_stdout(io.StringIO()) as output:
            self.pane._display()
        self.assertIn("old view", output.getvalue())
        self.assertIn("Refresh failed", output.getvalue())
        self.assertNotIn("private details", output.getvalue())
        self.pane._rerender()
        with redirect_stdout(io.StringIO()) as output:
            self.pane._display()
        self.assertIn("Draft", output.getvalue())
        self.assertNotIn("Refresh failed", output.getvalue())


if __name__ == "__main__":
    unittest.main()
