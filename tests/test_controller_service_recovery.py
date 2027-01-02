"""Test the evidence interpretation without mutating a live cluster."""
import copy
import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location(
    "controller_service_recovery",
    Path(__file__).resolve().parents[1] / "scripts" / "test-controller-service-recovery.py",
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.model = {"metadata": {"uid": "owner"}}
        self.before = {"uid": "original", "selector": {"app": "demo"}, "ports": [{"port": 8000}]}
        self.service = {
            "metadata": {"uid": "replacement", "ownerReferences": [
                {"uid": "owner", "name": "managed-demo", "kind": "ModelDeployment", "controller": True}
            ]},
            "spec": {"selector": {"app": "demo"}, "ports": [{"port": 8000}], "clusterIP": "10.96.1.2"},
        }

    def test_replacement_verified(self):
        self.assertTrue(MODULE.restored(self.service, self.before, self.model))

    def test_same_uid_not_verified(self):
        service = copy.deepcopy(self.service)
        service["metadata"]["uid"] = "original"
        self.assertFalse(MODULE.restored(service, self.before, self.model))

    def test_wrong_owner_not_verified(self):
        service = copy.deepcopy(self.service)
        service["metadata"]["ownerReferences"][0]["uid"] = "other"
        self.assertFalse(MODULE.restored(service, self.before, self.model))

    def test_wrong_selector_not_verified(self):
        service = copy.deepcopy(self.service)
        service["spec"]["selector"] = {"app": "other"}
        self.assertFalse(MODULE.restored(service, self.before, self.model))

    def test_missing_service_not_verified(self):
        self.assertFalse(MODULE.restored(None, self.before, self.model))
