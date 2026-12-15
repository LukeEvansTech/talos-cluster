"""Tests for the app-template rename check.

The known-bad control replays #7916 before its fix: a second `route:` on garage renamed the S3
route `garage` to `garage-app`.

Run locally:  python3 -m unittest discover -s .github/scripts/tests
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "check_apptemplate_renames.py"
SPEC = importlib.util.spec_from_file_location("check_apptemplate_renames", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)


def hr(values: str) -> str:
    """A minimal HelmRelease named garage with the given (already indented) values."""
    return (
        "apiVersion: helm.toolkit.fluxcd.io/v2\nkind: HelmRelease\nmetadata:\n  name: garage\nspec:\n  values:\n"
        + values
    )


ONE_ROUTE = hr("    route:\n      app:\n        hostnames: [s3]\n")
TWO_ROUTES = hr("    route:\n      app:\n        hostnames: [s3]\n      admin:\n        hostnames: [ui]\n")
TWO_ROUTES_PINNED = hr(
    '    route:\n      app:\n        forceRename: "{{ .Release.Name }}"\n        hostnames: [s3]\n'
    "      admin:\n        hostnames: [ui]\n"
)


class Renames(unittest.TestCase):
    """Each case compares a base and head HelmRelease and asserts the renames reported."""

    def test_second_route_renames_the_first(self) -> None:
        problems = check.renames(ONE_ROUTE, TWO_ROUTES)
        self.assertEqual(len(problems), 1)
        self.assertIn("route.app renders as 'garage-app', was 'garage'", problems[0])

    def test_allowlist_accepts_only_the_exact_rename(self) -> None:
        problems = check.renames(ONE_ROUTE, TWO_ROUTES)
        key = "garage: route.app renders as 'garage-app', was 'garage'"
        self.assertEqual(check.unaccepted(problems, {key: "wanted"}), [])
        self.assertEqual(check.unaccepted(problems, {key.replace("garage-app", "garage-s3"): "other"}), problems)

    def test_allowlist_cannot_accept_an_unevaluable_name(self) -> None:
        templated = hr('    route:\n      app:\n        forceRename: "{{ .Values.x }}"\n')
        problems = check.renames(templated, ONE_ROUTE)
        self.assertEqual(len(problems), 1)
        self.assertEqual(check.unaccepted(problems, {problems[0].split("; ")[0]: "r"}), problems)

    def test_force_rename_keeps_the_name(self) -> None:
        self.assertEqual(check.renames(ONE_ROUTE, TWO_ROUTES_PINNED), [])

    def test_removing_the_second_renames_the_survivor(self) -> None:
        self.assertEqual(len(check.renames(TWO_ROUTES, ONE_ROUTE)), 1)

    def test_disabled_entry_does_not_count(self) -> None:
        disabled = hr("    route:\n      app:\n        hostnames: [s3]\n      admin:\n        enabled: false\n")
        self.assertEqual(check.renames(ONE_ROUTE, disabled), [])

    def test_identifier_equal_to_release_is_not_suffixed(self) -> None:
        base = hr("    controllers:\n      garage:\n        type: statefulset\n")
        head = hr("    controllers:\n      garage:\n        type: statefulset\n      sync:\n        type: cronjob\n")
        self.assertEqual(check.renames(base, head), [])

    def test_second_claim_renames_the_first(self) -> None:
        base = hr("    persistence:\n      data:\n        size: 1Gi\n      config:\n        type: configMap\n")
        head = hr("    persistence:\n      data:\n        size: 1Gi\n      queue:\n        size: 1Gi\n")
        self.assertEqual(len(check.renames(base, head)), 1)

    def test_existing_claim_is_not_counted(self) -> None:
        base = hr("    persistence:\n      data:\n        size: 1Gi\n")
        head = hr("    persistence:\n      data:\n        size: 1Gi\n      media:\n        existingClaim: media\n")
        self.assertEqual(check.renames(base, head), [])

    def test_other_charts_are_skipped(self) -> None:
        other = {"garage": "oci://ghcr.io/example/charts/headlamp"}
        self.assertEqual(check.renames(ONE_ROUTE, TWO_ROUTES, other), [])
        at = {"garage": "oci://ghcr.io/bjw-s-labs/helm/app-template"}

        def with_ref(text: str) -> str:
            return text.replace("spec:\n", "spec:\n  chartRef:\n    kind: OCIRepository\n    name: garage\n")

        self.assertEqual(len(check.renames(with_ref(ONE_ROUTE), with_ref(TWO_ROUTES), at)), 1)

        def inline(text: str, url: str) -> str:
            return text.replace(
                "spec:\n", f"spec:\n  chart:\n    kind: OCIRepository\n    spec:\n      url: {url}\n", 1
            )

        self.assertEqual(len(check.renames(inline(ONE_ROUTE, at["garage"]), inline(TWO_ROUTES, at["garage"]), {})), 1)
        self.assertEqual(check.renames(inline(ONE_ROUTE, other["garage"]), inline(TWO_ROUTES, other["garage"]), {}), [])

    def test_fullname_override_change_is_a_rename(self) -> None:
        base = hr("    fullnameOverride: old\n" + ONE_ROUTE.split("values:\n")[1])
        head = hr("    fullnameOverride: new\n" + ONE_ROUTE.split("values:\n")[1])
        self.assertEqual(len(check.renames(base, head)), 1)

    def test_suffix_change_is_a_rename(self) -> None:
        base = hr("    persistence:\n      data:\n        suffix: storage\n")
        head = hr("    persistence:\n      data:\n        suffix: cache\n")
        self.assertIn("'garage-cache', was 'garage-storage'", check.renames(base, head)[0])

    def test_second_service_account_renames_the_first(self) -> None:
        base = hr("    serviceAccount:\n      garage: {}\n")
        head = hr("    serviceAccount:\n      garage: {}\n      audit: {}\n")
        self.assertEqual(check.renames(base, head), [])
        base = hr("    serviceAccount:\n      sa: {}\n")
        head = hr("    serviceAccount:\n      sa: {}\n      audit: {}\n")
        self.assertEqual(len(check.renames(base, head)), 1)

    def test_top_level_name_override_is_ignored(self) -> None:
        head = hr("    nameOverride: different\n" + ONE_ROUTE.split("values:\n")[1])
        self.assertEqual(check.renames(ONE_ROUTE, head), [])

    def test_unevaluable_template_fails_closed(self) -> None:
        base = hr('    persistence:\n      data:\n        forceRename: "{{ .Values.global.nameOverride }}-data"\n')
        self.assertIn("cannot evaluate", check.renames(base, base)[0])

    def test_unrelated_value_change_is_silent(self) -> None:
        self.assertEqual(check.renames(TWO_ROUTES, TWO_ROUTES.replace("[ui]", "[ui2]")), [])


if __name__ == "__main__":
    unittest.main()
