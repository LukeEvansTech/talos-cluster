"""Exercise mirror selection, export completeness and failure handling without network access."""

import gzip
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[3] / "kubernetes/apps/default/gickup/app/resources"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


metadata = _load("metadata")
with patch.dict(sys.modules, {"metadata": metadata}):
    verify = _load("verify")


def _repo(key, owner, fork):
    return {
        "id": key,
        "node_id": str(key),
        "owner": {"login": owner, "id": key},
        "fork": fork,
        "private": True,
        "name": "test",
    }


def _response(data, headers=None):
    response = io.BytesIO(json.dumps(data).encode())
    response.headers = headers or {}
    return response


class BackupTests(unittest.TestCase):
    """Keep failed or incomplete backups visible."""

    def setUp(self):
        self.enterContext(patch.object(metadata, "excluded_owner", return_value=99))

    def test_only_the_explicit_exclusion_can_be_missing(self):
        metadata.check_access(None)
        metadata.check_access("partial-results; organizations=99")
        for ids in ("", "1", "991", "99,1", "1, 99", "unknown"):
            with self.assertRaisesRegex(RuntimeError, "SSO"):
                metadata.check_access("partial-results; organizations=" + ids)

    def test_personal_forks_and_shared_nonforks_only(self):
        rows = [_repo(1, metadata.ACCOUNT, True), _repo(2, "others", True), _repo(3, "others", False)]
        rows.append(_repo(99, "excluded", False))
        with patch.object(metadata, "request", return_value=({"login": metadata.ACCOUNT}, {})):
            with patch.object(metadata, "pages", return_value=rows):
                self.assertEqual(set(metadata.inventory()), {1, 3})
            with patch.object(metadata, "pages", return_value=rows[1:]):
                with self.assertRaises(ValueError):
                    metadata.inventory()

    def test_rest_next_page_stays_on_same_endpoint(self):
        pages = [([1], {"Link": '<unused>; rel="next"'}), ([2], {})]
        with patch.object(metadata, "request", side_effect=pages) as request:
            self.assertEqual(list(metadata.pages("/items?sort=created")), [1, 2])
            request.assert_called_with("/items?sort=created&per_page=100&page=2")

    def test_rest_next_page_prefers_the_cursor(self):
        link = '<https://x/items?page=1&before=old%3D>; rel="prev", <https://x/items?page=3&after=new%3D>; rel="next"'
        with patch.object(metadata, "request", side_effect=[([1], {"Link": link}), ([2], {})]) as request:
            self.assertEqual(list(metadata.pages("/items")), [1, 2])
            request.assert_called_with("/items?per_page=100&after=new%3D")

    def test_comments_continue_past_the_silent_limit(self):
        def comment(key):
            return {"id": key, "created_at": f"2026-01-0{key}T00:00:00Z"}

        # The second window repeats comment 1, edited since, and comment 2, where the first one stopped.
        windows = [[comment(1), comment(2)], [comment(1), comment(2), comment(3)], [comment(3)]]
        with patch.object(metadata, "pages", side_effect=windows) as pages:
            self.assertEqual([c["id"] for c in metadata.comments("/r")], [1, 2, 3])
        starts = [call.args[0].rpartition("=")[2] for call in pages.call_args_list]
        self.assertEqual(starts[1:], ["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"])

    def test_review_overflow_and_pr_pagination(self):
        def page(nodes, cursor=None):
            info = {"hasNextPage": bool(cursor), "endCursor": cursor}
            return {"nodes": nodes, "pageInfo": info}

        def response(items):
            return {"data": {"node": {"items": items}}}, {}

        first = {"id": "p", "reviews": page([1], "reviews")}
        second = {"id": "q", "reviews": page([])}
        responses = [response(page([first], "pulls")), response(page([2])), response(page([second]))]
        with patch.object(metadata, "pages", return_value=[]), patch.object(metadata, "request", side_effect=responses):
            rows = list(metadata.records({"id": 1, "node_id": "a"}))
        self.assertEqual(rows[1:], [("pulls", {"id": "p", "reviews": [1, 2]}), ("pulls", {"id": "q", "reviews": []})])

    def test_interrupted_export_preserves_previous_copy(self):
        def interrupted(_):
            yield "issues", {"id": 2}
            raise RuntimeError

        with tempfile.TemporaryDirectory() as temp, patch.object(metadata, "ROOT", Path(temp)):
            with patch.object(metadata, "records", return_value=[("issues", {"id": 1})]):
                metadata.export({"id": 7})
            with patch.object(metadata, "records", interrupted), self.assertRaises(RuntimeError):
                metadata.export({"id": 7})
            with gzip.open(Path(temp) / "7.jsonl.gz") as archive:
                self.assertEqual(json.load(archive)["data"]["id"], 1)

    def test_missing_repository_cannot_pass_capture(self):
        star = _repo(2, "others", False)
        with (
            patch.object(metadata, "inventory", return_value={1: _repo(1, metadata.ACCOUNT, True)}),
            patch.object(metadata, "pages", return_value=[star]),
            patch.object(metadata, "request", return_value=({"data": {"nodes": [None, None]}}, {})),
            self.assertRaises(ValueError),
        ):
            verify.capture()

    def test_missing_commit_fails_even_after_sync_accepted(self):
        with (
            patch.object(Path, "read_text", side_effect=['{"owner/project":"abc"}', "unused"]),
            patch.object(verify, "present", return_value=False),
            patch.object(verify.time, "sleep"),
            self.assertRaises(RuntimeError),
        ):
            verify.verify()

    def test_access_and_rate_limit_errors(self):
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "400"}
        responses = [
            urllib.error.HTTPError("", 429, "", {"Retry-After": "60"}, None),
            _response({"data": {"nodes": [None]}, "errors": [{}]}, headers),
            _response({"data": {}}),
            _response([], {"X-GitHub-SSO": "partial-results"}),
        ]
        with (
            patch.object(Path, "read_text", return_value="unused"),
            patch.object(metadata.urllib.request, "urlopen", side_effect=responses),
            patch.object(metadata.time, "time", return_value=100),
            patch.object(metadata.time, "sleep") as sleep,
        ):
            self.assertEqual(metadata.request("/graphql", {})[0], {"data": {}})
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [60, 301])
            with self.assertRaisesRegex(RuntimeError, "SSO"):
                metadata.request("/user/repos")

    def test_inventory_only_changes_after_complete_export(self):
        repos = {i: {"id": i, "full_name": str(i)} for i in range(4)}
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(metadata, "ROOT", Path(temp)),
            patch.object(metadata.os, "umask"),
            patch.object(metadata, "inventory", return_value=repos),
            patch.object(metadata, "export", side_effect=RuntimeError) as export,
        ):
            inventory = Path(temp) / "inventory.json"
            inventory.write_text("{}", encoding="utf-8")
            for failures in (1, 3):
                export.reset_mock()
                export.side_effect = [RuntimeError] * failures + [1] * (len(repos) - failures)
                with self.assertRaisesRegex(RuntimeError, "Incomplete"):
                    metadata.main()
                self.assertEqual(export.call_count, len(repos))
                self.assertEqual(inventory.read_text(encoding="utf-8"), "{}")
            export.side_effect = None
            export.return_value = 1
            metadata.main()
            self.assertEqual(json.loads(inventory.read_text(encoding="utf-8")), {str(i): str(i) for i in repos})

    def test_capture_filters_stars_and_rejects_unresolved_or_duplicate_targets(self):
        own = _repo(1, metadata.ACCOUNT, True)
        stars = [own, _repo(2, "others", True), _repo(3, "others", False), _repo(4, "others", False)]
        stars[2]["name"] = "deluge-unrar"
        stars.append(_repo(99, "excluded", False))
        project = {"nameWithOwner": "owner/repo", "isEmpty": False, "defaultBranchRef": {"target": {"oid": "abc"}}}
        empty = {"nameWithOwner": "others/test", "isEmpty": True, "defaultBranchRef": None}
        nodes = [project, empty]
        with (
            patch.object(metadata, "inventory", side_effect=lambda: {1: own}),
            patch.object(metadata, "pages", return_value=stars),
            patch.object(metadata, "request", return_value=({"data": {"nodes": nodes}}, {})) as request,
        ):
            self.assertEqual(verify.capture(), {"owner/repo": "abc", "others/test": None})
            self.assertEqual(request.call_args.args[1]["variables"]["ids"], ["1", "4"])
            empty["isEmpty"] = False
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                verify.capture()
            nodes[1] = project
            with self.assertRaisesRegex(ValueError, "duplicate"):
                verify.capture()

    def test_forgejo_commit_and_empty_repository_checks(self):
        def error(code):
            return urllib.error.HTTPError("", code, "", {}, None)

        responses = [
            error(404),
            error(503),
            TimeoutError(),
            _response({"mirror": True, "private": False}),
            _response({"mirror": False, "private": True}),
            _response({"mirror": True, "private": True}),
            _response({"sha": "other"}),
            _response({"mirror": True, "private": True}),
            _response({"sha": "abc"}),
            _response({"mirror": True, "private": False}),
            _response({"mirror": True, "private": True}),
            error(403),
        ]
        with patch.object(verify.urllib.request, "urlopen", side_effect=responses):
            for expected in (False, False, False, False, False, False, True):
                self.assertEqual(verify.present("owner/repo", "abc", "unused"), expected)
            self.assertFalse(verify.present("owner/repo", None, "unused"))
            self.assertTrue(verify.present("owner/repo", None, "unused"))
            with self.assertRaises(urllib.error.HTTPError):
                verify.present("owner/repo", "abc", "unused")

    def test_stale_exclusion_prevents_sync(self):
        org = {"id": 99, "login": "excluded", "type": "Organization"}
        with (
            patch.object(verify.signal, "signal"),
            patch.object(verify.signal, "alarm"),
            patch.object(metadata, "request", return_value=(org, {})),
            patch.object(Path, "read_text", return_value='- "excluded"\n- "excluded"') as config,
            patch.object(verify, "capture") as capture,
        ):
            verify.validate_exclusion()
            for value in ("", '- "excluded"', '- "old"\n- "old"'):
                config.return_value = value
                self.assertEqual(verify.main("capture"), 1)
            capture.assert_not_called()

    def test_unavailable_issues_must_not_replace_a_complete_archive(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(metadata, "ROOT", Path(temp)),
            patch.object(Path, "read_text", return_value="unused"),
            patch.object(metadata.urllib.request, "urlopen", side_effect=urllib.error.HTTPError("", 410, "", {}, None)),
        ):
            dest = Path(temp) / "1.jsonl.gz"
            dest.write_bytes(b"last good copy")
            with self.assertRaisesRegex(metadata.BackupError, "HTTP 410"):
                metadata.export({"id": 1})
            self.assertEqual(dest.read_bytes(), b"last good copy")

    def test_capture_outage_allows_sync_but_fails_the_job(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(verify, "TARGETS", Path(temp) / "targets.json"),
            patch.object(verify, "validate_exclusion"),
            patch.object(verify.signal, "signal"),
            patch.object(verify.signal, "alarm") as alarm,
            patch.object(verify, "capture", side_effect=lambda: verify.deadline(None, None)),
        ):
            self.assertEqual(verify.main("capture"), 0)
            self.assertEqual([call.args[0] for call in alarm.call_args_list], [180, 0])
            self.assertEqual(verify.main("verify"), 1)

    def test_verification_retries_only_missing_objects(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(verify, "TARGETS", Path(temp) / "targets.json"),
            patch.object(verify, "validate_exclusion"),
            patch.object(verify.signal, "signal"),
            patch.object(verify.signal, "alarm"),
            patch.object(verify, "capture", return_value={"owner/empty": None, "owner/project": "abc"}),
            patch.object(verify.time, "sleep"),
            patch.object(verify, "present", side_effect=[True, False, True]) as present,
        ):
            self.assertEqual(verify.main("capture"), 0)
            saved = verify.TARGETS.read_text(encoding="utf-8")
            with patch.object(Path, "read_text", side_effect=[saved, "unused"]):
                self.assertEqual(verify.main("verify"), 0)
            self.assertEqual(
                [call.args[0] for call in present.call_args_list], ["owner/empty", "owner/project", "owner/project"]
            )

    def test_wait_limit_and_star_exclusion_match_configuration(self):
        self.assertEqual(metadata.retry_delay({"Retry-After": "86400"}, 0), 3601)
        config = (SCRIPTS.parent / "externalsecret.yaml").read_text(encoding="utf-8")
        self.assertEqual(config.count('- "{{ .GITHUB_EXCLUDED_ORG }}"'), 2)
        personal, shared, star_source = (
            config.split("github:", 1)[1].split("starred: true", 1)[0].split("- token_file:")[1:]
        )
        # Gickup copies the source token onto each star mirror, so it must be the public-only one.
        self.assertEqual(star_source.split()[0], "/secrets/GITHUB_STARS_TOKEN")
        self.assertIn("includeorgs:", personal)
        self.assertNotIn("excludeforks:", personal)
        self.assertIn("excludeorgs:", shared)
        self.assertIn("excludeforks: true", shared)
        stars = config.split("starred: true", 1)[1].split("destination:", 1)[0]
        self.assertIn("excludeforks: true", stars)
        self.assertIn("- " + metadata.ACCOUNT, stars)
        names = stars.split("exclude:\n", 1)[1].split("wiki:", 1)[0]
        self.assertEqual(
            [line.partition("#")[0].strip() for line in names.splitlines() if line.strip()], ["- deluge-unrar"]
        )
