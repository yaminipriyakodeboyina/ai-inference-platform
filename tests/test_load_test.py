"""Deterministic unit tests for the HTTP benchmark tool (no running cluster required)."""

from contextlib import redirect_stderr, redirect_stdout
from concurrent.futures import Future
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "load-test.py"
SPEC = importlib.util.spec_from_file_location("load_test", SCRIPT)
load_test = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(load_test)


def fake_response(model, mock_backend=None, completion_tokens=None):
    data = {"model": model, "choices": [{"message": {"content": "response"}}]}
    if completion_tokens is not None:
        data["usage"] = {"completion_tokens": completion_tokens}
    response = io.BytesIO(json.dumps(data).encode())
    response.status = 200
    response.headers = {"X-Mock-Backend": mock_backend} if mock_backend else {}
    return response


class LoadTestTests(unittest.TestCase):
    def invoke(self, arguments, handler):
        output = io.StringIO()
        with patch.object(sys, "argv", ["load-test.py", *arguments]), \
                patch.object(load_test, "urlopen", side_effect=handler), redirect_stdout(output):
            status = load_test.main()
        return status, json.loads(output.getvalue())

    def test_nearest_rank_percentiles(self):
        self.assertEqual(load_test.percentile([1, 2, 3, 4], 0.5), 2)
        self.assertEqual(load_test.percentile([1, 2, 3, 4], 0.95), 4)
        self.assertIsNone(load_test.percentile([], 0.99))

    def test_pacing_spaces_starts_and_includes_full_last_slot(self):
        clock = [10.0]
        def advance(seconds):
            clock[0] += seconds

        pool = Mock()
        def submit(send, index):
            future = Future()
            future.set_result(send(index))
            return future

        pool.submit.side_effect = submit
        with patch.object(load_test.time, "perf_counter", side_effect=lambda: clock[0]), \
                patch.object(load_test.time, "sleep", side_effect=advance):
            starts = load_test.schedule_paced(pool, lambda i: (i, clock[0]), 10, 4, 2, 1)
        self.assertEqual(starts, [(1, 10), (2, 10.5), (3, 11), (4, 11.5)])
        self.assertEqual(clock[0], 12)

    def test_pacing_does_not_queue_requests_behind_busy_worker(self):
        clock = [0.0]
        busy = Future()
        pool = Mock()
        pool.submit.return_value = busy

        def advance(seconds):
            clock[0] += seconds
            if clock[0] >= 1:
                busy.set_result("completed")

        with patch.object(load_test.time, "perf_counter", side_effect=lambda: clock[0]), \
                patch.object(load_test.time, "sleep", side_effect=advance):
            results = load_test.schedule_paced(pool, None, 0, 4, 4, 1)
        self.assertEqual(results, ["completed"])
        self.assertEqual(pool.submit.call_count, 1)

    def test_missed_slots_fail_run_separately_from_http_failures(self):
        def skip_expired(pool, send, start, count, rps, concurrency):
            return [send(1), send(3)]

        with patch.object(load_test, "schedule_paced", side_effect=skip_expired):
            status, summary = self.invoke(
                ["--requests", "3", "--rps", "2", "--warmup", "1"],
                lambda request, timeout: fake_response("mock-model", "pod-a"),
            )
        self.assertEqual(status, 1)
        self.assertEqual(summary["requests"], 2)
        self.assertEqual(summary["scheduled_duration_seconds"], 1.5)
        self.assertEqual(summary["missed_slots"], 1)
        self.assertEqual(summary["failures"], 0)

    def test_pacing_discards_expired_slots_after_pause(self):
        pool = Mock()
        done = Future()
        done.set_result("ok")
        pool.submit.return_value = done
        with patch.object(load_test.time, "perf_counter", return_value=2.5), \
                patch.object(load_test.time, "sleep"):
            results = load_test.schedule_paced(pool, None, 0, 3, 1, 1)
        self.assertEqual(results, ["ok"])
        pool.submit.assert_called_once_with(None, 3)

    def test_mock_report_and_warmup_exclusion(self):
        calls = []

        def handler(request, timeout):
            calls.append(json.loads(request.data))
            return fake_response("mock-model", "mock-inference-test")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            status, summary = self.invoke(
                ["--requests", "6", "--concurrency", "2", "--warmup", "2", "--output", str(path)],
                handler,
            )
            report = json.loads(path.read_text())
        self.assertEqual(status, 0)
        self.assertEqual(len(calls), 8)
        self.assertEqual(summary["successes"], 6)
        self.assertEqual(summary["failures"], 0)
        self.assertEqual(summary["mock_backend_counts"], {"mock-inference-test": 6})
        self.assertEqual(len(report["requests"]), 6)
        self.assertEqual(report["summary"], summary)

    def test_real_route_header_and_token_total(self):
        def handler(request, timeout):
            headers = {key.lower(): value for key, value in request.header_items()}
            self.assertEqual(headers["x-inference-backend"], "real")
            self.assertEqual(json.loads(request.data)["model"], "qwen-0.5b")
            return fake_response("qwen-0.5b", completion_tokens=7)

        status, summary = self.invoke(
            ["--backend", "real", "--requests", "4", "--concurrency", "2", "--warmup", "0"],
            handler,
        )
        self.assertEqual(status, 0)
        self.assertEqual(summary["completion_tokens"], 28)
        self.assertEqual(summary["successes"], 4)
        self.assertEqual(summary["mock_backend_counts"], {})

    def test_warmup_failure_does_not_save_benchmark(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "result.json"

            def handler(request, timeout):
                raise URLError("connection refused")

            status, report = self.invoke(
                ["--requests", "2", "--output", str(output)],
                handler,
            )
            self.assertFalse(output.exists())
        self.assertEqual(status, 1)
        self.assertEqual(report["warmup_failed"]["error"], "URLError")

    def test_http_error_is_counted(self):
        def handler(request, timeout):
            raise HTTPError(request.full_url, 503, "Unavailable", {}, io.BytesIO(b""))

        status, summary = self.invoke(
            ["--requests", "3", "--concurrency", "1", "--warmup", "0"],
            handler,
        )
        self.assertEqual(status, 1)
        self.assertEqual(summary["failures"], 3)
        self.assertEqual(summary["http_status_counts"], {"503": 3})
        self.assertIsNone(summary["successful_request_latency_ms"]["p95"])

    def test_wrong_model_fails_contract(self):
        status, summary = self.invoke(
            ["--requests", "1", "--warmup", "0"],
            lambda request, timeout: fake_response("wrong-model", "mock-inference-test"),
        )
        self.assertEqual(status, 1)
        self.assertEqual(summary["error_counts"], {"unexpected_response": 1})

    def test_existing_output_is_rejected_before_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            path.write_text("existing")
            with patch.object(sys, "argv", ["load-test.py", "--output", str(path)]), \
                    patch.object(load_test, "urlopen") as request, redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    load_test.main()
            self.assertEqual(exc.exception.code, 2)
            request.assert_not_called()
            self.assertEqual(path.read_text(), "existing")


if __name__ == "__main__":
    unittest.main()
