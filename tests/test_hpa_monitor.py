"""Unit tests for interpreting autoscaling observations."""
import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location(
    "watch_hpa", Path(__file__).resolve().parents[1] / "scripts" / "watch-hpa.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def sample(current, desired, ready):
    return {"min_replicas": 3, "max_replicas": 6,
            "hpa_current_replicas": current, "hpa_desired_replicas": desired,
            "deployment_ready_replicas": ready}


class HpaMonitorTests(unittest.TestCase):
    def test_complete_cycle(self):
        self.assertTrue(MODULE.verified([
            sample(3, 3, 3), sample(3, 5, 5), sample(6, 6, 6),
            sample(6, 5, 5), sample(5, 4, 4), sample(4, 3, 3), sample(3, 3, 3),
        ]))

    def test_no_recovery(self):
        self.assertFalse(MODULE.verified([sample(3, 3, 3), sample(6, 6, 6)]))

    def test_no_ready_scale_up(self):
        self.assertFalse(MODULE.verified([sample(3, 5, 3), sample(3, 3, 3)]))

    def test_recovery_requires_agreement(self):
        self.assertFalse(MODULE.verified([sample(5, 5, 5), sample(4, 3, 3)]))

    def test_sample_error_ignored(self):
        self.assertTrue(MODULE.verified([
            sample(5, 5, 5), {"error": "TimeoutExpired"}, sample(3, 3, 3),
        ]))
        self.assertFalse(MODULE.verified([{"error": "TimeoutExpired"}]))


if __name__ == "__main__":
    unittest.main()
