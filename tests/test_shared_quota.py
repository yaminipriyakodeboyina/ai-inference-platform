"""Unit tests for interpreting the two-proxy shared-quota experiment."""

import copy
import importlib.util
from pathlib import Path
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "test-shared-quota.py"
SPEC = importlib.util.spec_from_file_location("shared_quota", MODULE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class SharedQuotaTests(unittest.TestCase):
    def setUp(self):
        def window(**counts):
            return {"within_one_client_second": True, "proxies": {
                name: {"http_status_counts": statuses, "errors": []}
                for name, statuses in counts.items()
            }}

        self.valid = [
            window(A={"200": 8}),
            window(B={"200": 8}),
            window(A={"200": 8}, B={"200": 2, "429": 6}),
        ]

    def test_shared_quota_verified(self):
        self.assertTrue(MODULE.quota_verified(self.valid))

    def test_independent_quotas_not_verified(self):
        observed = copy.deepcopy(self.valid)
        observed[2]["proxies"]["B"]["http_status_counts"] = {"200": 8}
        self.assertFalse(MODULE.quota_verified(observed))

    def test_crossing_boundary_not_verified(self):
        observed = copy.deepcopy(self.valid)
        observed[2]["within_one_client_second"] = False
        self.assertFalse(MODULE.quota_verified(observed))

    def test_unexpected_error_not_verified(self):
        observed = copy.deepcopy(self.valid)
        observed[1]["proxies"]["B"]["errors"] = ["unexpected_response"]
        self.assertFalse(MODULE.quota_verified(observed))

    def test_missing_control_not_verified(self):
        self.assertFalse(MODULE.quota_verified(self.valid[1:]))


class PerClientQuotaTests(unittest.TestCase):
    def setUp(self):
        self.valid = [{
            "within_one_client_second": True,
            "proxies": {
                "customer-a@A": {"http_status_counts": {"200": 5, "429": 3}, "errors": []},
                "customer-a@B": {"http_status_counts": {"429": 2}, "errors": []},
                "customer-b@B": {"http_status_counts": {"200": 5, "429": 3}, "errors": []},
            },
        }]

    def test_client_isolation_verified(self):
        self.assertTrue(MODULE.per_client_verified(self.valid))

    def test_same_client_escapes_quota_on_second_proxy(self):
        observed = copy.deepcopy(self.valid)
        observed[0]["proxies"]["customer-a@B"]["http_status_counts"] = {"200": 2}
        self.assertFalse(MODULE.per_client_verified(observed))

    def test_other_client_is_starved(self):
        observed = copy.deepcopy(self.valid)
        observed[0]["proxies"]["customer-b@B"]["http_status_counts"] = {"429": 8}
        self.assertFalse(MODULE.per_client_verified(observed))

    def test_crossed_window_not_verified(self):
        observed = copy.deepcopy(self.valid)
        observed[0]["within_one_client_second"] = False
        self.assertFalse(MODULE.per_client_verified(observed))


if __name__ == "__main__":
    unittest.main()
