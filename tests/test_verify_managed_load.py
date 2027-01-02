"""Test paced load verification against synthetic counter samples."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify-managed-load.py"
SPEC = importlib.util.spec_from_file_location("verify_managed_load", SCRIPT)
verifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verifier)


def series(pod, *counts):
    return {"metric": {"pod": pod},
            "values": [[15 * i, str(value)] for i, value in enumerate(counts)]}


def load():
    return {"summary": {"started_at_utc": "1970-01-01T00:00:16+00:00", "duration_seconds": 25,
                        "scheduled_requests": 2, "requests": 2, "successes": 2, "failures": 0,
                        "missed_slots": 0, "warmup_requests": 0,
                        "url": "http://localhost:8080/v1/models/managed-demo/chat/completions"},
            "requests": [{"status": 200, "mock_backend": "model-managed-demo-abc", "success": True}
                         for _ in range(2)]}


class ManagedLoadTests(unittest.TestCase):
    def test_uses_closest_bracketing_samples_and_sums_proxies(self):
        samples = [series("a", 1, 10, 11, 12, 99), series("b", 7, 8, 10, 11, 20)]
        result = verifier.counter_report(samples, 16, 41)
        self.assertEqual((result["before"], result["after"], result["delta"]), (18, 23, 5))

    def test_rejects_reset_scrape_gap_duplicate_and_missing_coverage(self):
        sample = series("a", 0, 1, 2, 3)
        gap = series("a", 0, 1, 2, 3)
        gap["values"].pop(2)
        for samples in ([], [sample, sample], [gap], [series("a", 0, 1, 0, 3)],
                        [series("a", 0, 1, 2)]):
            with self.subTest(samples=samples), self.assertRaises(ValueError):
                verifier.counter_report(samples, 16, 41)

    def test_distinguishes_listener_and_route_counts(self):
        listener = [series("a", 1, 2, 3, 4), series("b", 0, 0, 0, 0)]
        for final, expected in [(8, True), (9, False)]:
            with patch.object(verifier, "fetch", side_effect=[listener, [series("a", 6, 6, 7, final)]]):
                self.assertEqual(verifier.verify(load(), "localhost")["verified"], expected)

    def test_exact_counters_do_not_hide_skipped_requests_or_503(self):
        for missed, failed in ((1, 0), (0, 1)):
            run = load()
            run["summary"].update(scheduled_requests=2 + missed, missed_slots=missed,
                                  failures=failed, successes=2 - failed)
            if failed:
                run["requests"][0].update(success=False, status=503, mock_backend=None)
            with patch.object(verifier, "fetch", return_value=[series("a", 0, 0, 1, 2)]):
                report = verifier.verify(run, "localhost")
            self.assertFalse(report["verified"])
            self.assertTrue(report["checks"]["counters_match_sent"])
            self.assertEqual(report["checks"]["all_slots_sent"], not missed)
            self.assertEqual(report["checks"]["all_sent_succeeded"], not failed)

    def test_rejects_wrong_backend_and_missed_slots_even_if_counts_match(self):
        for change in ("backend", "missed"):
            run = load()
            if change == "backend":
                run["requests"][0]["mock_backend"] = "mock-inference-abc"
            else:
                run["summary"]["missed_slots"] = 1
            with patch.object(verifier, "fetch", return_value=[series("a", 0, 0, 1, 2)]):
                self.assertFalse(verifier.verify(run, "localhost")["verified"])
