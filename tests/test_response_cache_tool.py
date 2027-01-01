"""Unit tests for verifying a direct cross-cache-replica experiment."""

import copy
import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location(
    "response_cache_tool", Path(__file__).resolve().parents[1] / "scripts" / "test-response-cache.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class CacheToolTests(unittest.TestCase):
    def setUp(self):
        def case(name, cache, pod, index):
            return {"case": name, "cache_status": cache, "cache_replica": pod,
                    "http_status": 200, "error": None, "cache_write": None,
                    "choices_sha256": "matching-choices", "completion_id": str(index),
                    "model_timings_present": cache != "HIT"}

        self.cases = [
            case("cold_on_a", "MISS", "cache-a", 1),
            case("same_request_on_b", "HIT", "cache-b", 2),
            case("other_client_on_b", "MISS", "cache-b", 3),
            case("changed_max_tokens_on_a", "MISS", "cache-a", 4),
            case("original_on_a", "HIT", "cache-a", 5),
        ]

    def test_shared_cache_verified(self):
        self.assertTrue(MODULE.verified(self.cases))

    def test_same_replica_not_verified(self):
        cases = copy.deepcopy(self.cases)
        cases[1]["cache_replica"] = "cache-a"
        self.assertFalse(MODULE.verified(cases))

    def test_cross_client_hit_not_verified(self):
        cases = copy.deepcopy(self.cases)
        cases[2]["cache_status"] = "HIT"
        self.assertFalse(MODULE.verified(cases))

    def test_changed_parameters_hit_not_verified(self):
        cases = copy.deepcopy(self.cases)
        cases[3]["cache_status"] = "HIT"
        self.assertFalse(MODULE.verified(cases))

    def test_expiry_and_refill_verified(self):
        self.assertTrue(MODULE.expiry_verified(self.cases[:2], -2, 299))

    def test_prior_key_must_be_expired(self):
        self.assertFalse(MODULE.expiry_verified(self.cases[:2], 10, 299))

    def test_refilled_key_requires_new_ttl(self):
        self.assertFalse(MODULE.expiry_verified(self.cases[:2], -2, -1))

    def test_cached_answer_must_match(self):
        cases = copy.deepcopy(self.cases)
        cases[1]["choices_sha256"] = "different"
        self.assertFalse(MODULE.verified(cases))


if __name__ == "__main__":
    unittest.main()
