"""Exercise mirror selection, export completeness and failure handling without network access."""

import gzip
import importlib.util
import json
import sys
import tempfile
import unittest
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
    return {"id": key, "node_id": str(key), "owner": {"login": owner}, "fork": fork, "private": True, "name": "test"}


class BackupTests(unittest.TestCase):
    """Keep failed or incomplete backups visible."""

    def test_personal_forks_and_shared_nonforks_only(self):
        rows = [_repo(1, metadata.ACCOUNT, True), _repo(2, "others", True), _repo(3, "others", False)]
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
