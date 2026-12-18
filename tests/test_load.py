import json
import tempfile
import unittest
from pathlib import Path

from benchmarks.report import build
from evaluation.attempt import persist


class LoadReportTests(unittest.TestCase):
    def test_warmup_and_missing_error_ttft_do_not_improve_measured_results(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "freeze.json").write_text(
                json.dumps(
                    {
                        "protocol": {"levels": [1, 4, 8], "requests_per_level": 2},
                        "selected_levels": [4],
                    }
                )
            )
            for name in ("warmup", "measured"):
                target = folder / "level-4" / name
                target.mkdir(parents=True)
                for number in range(1 if name == "warmup" else 2):
                    error = name == "measured" and number == 1
                    persist(
                        target / (str(number).zfill(3) + ".json.gz"),
                        {
                            "number": number,
                            "client_started_ns": number * 1_000_000_000,
                            "client_finished_ns": (number + 1) * 1_000_000_000,
                            "outcome": "error" if error else "completed",
                            "http_status": 429 if error else 200,
                            "first_text_ms": None if error else 200,
                            "duration_ms": 1000,
                            "error": None,
                        },
                    )
            report = build(folder)
            self.assertEqual(list(report["levels"]), ["4"])
            measured = report["levels"]["4"]["measured"]
            self.assertFalse(report["completed"])
            self.assertEqual(measured["requests"], 2)
            self.assertEqual(measured["success_rate"], 0.5)
            self.assertEqual(measured["http_429_requests"], 1)
            self.assertEqual(measured["client_ttft"]["missing"], 1)
            self.assertEqual(measured["client_ttft"]["p50_ms"], 200)
            self.assertEqual(measured["throughput_attempts_per_second"], 1)
            self.assertIsNone(measured["cost_usd"])
