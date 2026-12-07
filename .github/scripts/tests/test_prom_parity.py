"""Tests for the diff and substitution logic in scripts/prom_parity.py.

Run locally:  python3 -m unittest discover -s .github/scripts/tests
"""

from __future__ import annotations

import collections
import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "prom_parity.py"
SPEC = importlib.util.spec_from_file_location("prom_parity", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
parity = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parity)


class PromParityTests(unittest.TestCase):
    """Identical inputs report nothing; each kind of difference reports one line."""

    def test_metrics_identical(self) -> None:
        """The same data on both sides is zero differences."""
        counts, labels = {"a": 100, "": 5}, {"a": {"job", "pod"}, "": {"x"}}
        self.assertEqual(parity.diff_metrics(counts, counts, labels, labels, 1), [])

    def test_metrics_differences(self) -> None:
        """One-sided job, count beyond tolerance and a label difference each report."""
        lines = parity.diff_metrics(
            {"a": 100, "b": 100, "c": 100, "gone": 1},
            {"a": 100, "b": 98, "c": 101, "new": 1},
            {"a": {"job", "pod"}, "b": {"job"}, "c": {"job"}},
            {"a": {"job"}, "b": {"job"}, "c": {"job"}},
            1,
        )
        self.assertEqual(
            lines,
            [
                "label names: a only-first=['pod'] only-second=[]",
                "series count: b first=100 second=98",
                "job only on first: gone",
                "job only on second: new",
            ],
        )

    def test_alert_and_rule_keys(self) -> None:
        """A state change and a health change are both differences."""
        alert = {"labels": {"alertname": "X", "pod": "p"}, "state": "firing"}
        first = parity.alert_keys({"alerts": [alert]})
        second = parity.alert_keys({"alerts": [{**alert, "state": "pending"}]})
        self.assertEqual(parity.diff_counters(first, first, "alert"), [])
        self.assertEqual(len(parity.diff_counters(first, second, "alert")), 2)
        rules = {"groups": [{"rules": [{"type": "alerting", "name": "X", "health": "ok"}] * 2}]}
        self.assertEqual(parity.rule_keys(rules), collections.Counter({("alerting", "X", "ok"): 2}))

    def test_substitute(self) -> None:
        """Range variables become 5m, template variables `.*`, and equality on a variable a regex match."""
        self.assertEqual(
            parity.substitute('rate(m{ns="$ns",pod=~"${pod:regex}",x!="[[x]]"}[$__rate_interval])'),
            'rate(m{ns=~".*",pod=~".*",x!=".*"}[5m])',
        )
        self.assertEqual(parity.substitute("rate(m[$res]) * $__interval_ms", {"res"}), "rate(m[5m]) * 300000")

    def test_panel_exprs(self) -> None:
        """A non-Prometheus target is a reason, never a silent skip."""
        panel = {"targets": [{"expr": "up"}, {"expr": "{a}", "datasource": {"type": "loki"}}, {"refId": "C"}]}
        self.assertEqual(parity.panel_exprs(panel, set()), (["up"], ["datasource type loki", "target has no expr"]))


if __name__ == "__main__":
    unittest.main()
