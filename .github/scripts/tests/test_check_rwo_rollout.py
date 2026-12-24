"""Pin which Deployment and claim shapes the single-node rollout check rejects."""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "check_rwo_rollout.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_rwo_rollout", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = _load()


def _claim(mode, namespace="default"):
    return {
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "data", "namespace": namespace},
        "spec": {"accessModes": [mode]},
    }


def _deployment(strategy=None):
    volumes = [{"name": "tmp", "emptyDir": {}}, {"name": "data", "persistentVolumeClaim": {"claimName": "data"}}]
    return {
        "kind": "Deployment",
        "metadata": {"name": "app", "namespace": "default"},
        "spec": {"strategy": strategy, "template": {"spec": {"volumes": volumes}}},
    }


class RolloutTest(unittest.TestCase):
    """Only a surge onto a claim that one node can hold is a deadlock."""

    def _failing(self, claim, strategy=None):
        return len(check.problems([claim, _deployment(strategy)])[0])

    def test_rolling_update_on_rwo_fails(self):
        for strategy in (None, {"type": "RollingUpdate"}, {"rollingUpdate": {"maxSurge": 1}}):
            for mode in ("ReadWriteOnce", "ReadWriteOncePod"):
                self.assertEqual(self._failing(_claim(mode), strategy), 1, (mode, strategy))

    def test_stopping_the_old_pod_first_passes(self):
        for strategy in ({"type": "Recreate"}, {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 0}}):
            self.assertEqual(self._failing(_claim("ReadWriteOnce"), strategy), 0, strategy)

    def test_shared_claim_passes_and_is_not_counted(self):
        self.assertEqual(check.problems([_claim("ReadWriteMany"), _deployment()]), ([], 0))

    def test_claim_missing_from_the_namespace_fails(self):
        self.assertEqual(self._failing(_claim("ReadWriteMany", "other")), 1)

    def test_a_rendered_file_with_nulls_and_a_bare_equals_sign(self):
        deployment = """
kind: Deployment
metadata: {name: %s, namespace: default}
spec:
  strategy: null
  template: {spec: {volumes: %s}}
"""
        mounted = "[{persistentVolumeClaim: {claimName: data}}]"
        crd = "kind: CustomResourceDefinition\nspec:\n  enum:\n    - =\n"
        for name, text, code in (
            ("fails", crd + "---" + deployment % ("a", "null") + "---" + deployment % ("b", mounted), 1),
            ("reads nothing", crd + "---" + deployment % ("a", "null"), 1),
            ("passes", (deployment % ("b", mounted)).replace("strategy: null", "strategy: {type: Recreate}"), 0),
        ):
            with tempfile.TemporaryDirectory() as tmp, self.subTest(name):
                path = Path(tmp) / "rendered.yaml"
                path.write_text(text, encoding="utf-8")
                with patch("sys.argv", ["check", str(path)]):
                    self.assertEqual(check.main(), code)


if __name__ == "__main__":
    unittest.main()
