"""Pin that the commit status Alert watches every namespace that includes the alerts component.

An eventSources entry names one namespace and has no wildcard, so a namespace missing from the list
posts no commit statuses and raises no error.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

APPS = Path(__file__).resolve().parents[3] / "kubernetes" / "apps"
ALERT = APPS / "flux-system" / "github-status" / "alert.yaml"
COMPONENT = re.compile(r"^\s*- \.\./\.\./components/alerts/?$", re.MULTILINE)
NAMESPACE = re.compile(r"^namespace: (\S+)$", re.MULTILINE)
SOURCE_NAMESPACE = re.compile(r"^      namespace: (\S+)$", re.MULTILINE)
SCOPE = "kustomize.toolkit.fluxcd.io/name: cluster-apps"


def _namespaces_with_alerts() -> list[str]:
    found: list[str] = []
    for path in APPS.glob("*/kustomization.yaml"):
        text = path.read_text(encoding="utf-8")
        if COMPONENT.search(text):
            found.extend(NAMESPACE.findall(text))
    return sorted(found)


def _event_sources() -> list[str]:
    _, _, sources = ALERT.read_text(encoding="utf-8").partition("  eventSources:\n")
    return re.split(r"^    - ", sources, flags=re.MULTILINE)[1:]


class GithubStatusAlertTest(unittest.TestCase):
    """The namespace list and the label scope both fail silently when they drift."""

    def test_every_namespace_is_listed(self) -> None:
        """The Alert lists each namespace that includes the component, once and in order."""
        listed = SOURCE_NAMESPACE.findall("".join(_event_sources()))
        expected = _namespaces_with_alerts()
        self.assertTrue(expected)
        self.assertEqual(listed, expected, "update eventSources in github-status")

    def test_every_source_keeps_the_label_scope(self) -> None:
        """A source without the scope would match Kustomizations from another Git repository."""
        for source in _event_sources():
            with self.subTest(source=source):
                self.assertIn(SCOPE, source)


if __name__ == "__main__":
    unittest.main()
