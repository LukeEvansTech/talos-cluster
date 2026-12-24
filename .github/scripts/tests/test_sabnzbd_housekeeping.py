"""Pin what counts as a stalled SABnzbd repair, and the log line the SabnzbdRepairStalled alert reads."""

import importlib.util
import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "kubernetes/apps/downloads/sabnzbd/app/resources/housekeeping.py"
RULES = ROOT / "kubernetes/apps/observability/vmalert/app/helmrelease.yaml"


def _load():
    spec = importlib.util.spec_from_file_location("housekeeping", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


housekeeping = _load()


def _job(line, status="Repairing", nzo_id="a"):
    return {"nzo_id": nzo_id, "status": status, "action_line": line}


class StalledTest(unittest.TestCase):
    """The clock restarts whenever the status line moves."""

    def test_unchanged_line_stalls_at_the_limit(self):
        seen = {}
        self.assertEqual(housekeeping.stalled([_job("Repairing 10%")], seen, 0), [])
        self.assertEqual(housekeeping.stalled([_job("Repairing 10%")], seen, 1799), [])
        self.assertEqual(housekeeping.stalled([_job("Repairing 10%")], seen, 1800), [_job("Repairing 10%")])

    def test_progress_restarts_the_clock(self):
        seen = {}
        housekeeping.stalled([_job("Repairing 10%")], seen, 0)
        housekeeping.stalled([_job("Repairing 11%")], seen, 1700)
        self.assertEqual(housekeeping.stalled([_job("Repairing 11%")], seen, 1900), [])

    def test_a_job_that_left_and_returned_starts_again(self):
        seen = {}
        housekeeping.stalled([_job("Verifying 1/9", "Verifying")], seen, 0)
        housekeeping.stalled([_job("Verifying 1/9", "Verifying", "b")], seen, 900)
        self.assertEqual(housekeeping.stalled([_job("Verifying 1/9", "Verifying")], seen, 1900), [])

    def test_the_alert_matches_the_logged_line(self):
        out = io.StringIO()
        reply = {"history": {"slots": [_job("Repairing 10%")]}}
        seen = {"a": (("Repairing", "Repairing 10%"), 0)}
        with (
            patch.object(housekeeping, "api", return_value=reply),
            patch.object(housekeeping.time, "monotonic", return_value=1800),
            redirect_stdout(out),
        ):
            housekeeping.report_stalled(seen)
        phrase = "housekeeping: repair stalled"
        self.assertIn(phrase, out.getvalue())
        self.assertIn(f'"{phrase}"', RULES.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
