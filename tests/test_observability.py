import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from nimbusdesk.observability.metrics import Scenario, summarize
from nimbusdesk.observability.middleware import text_delta
from nimbusdesk.observability.privacy import safe_snapshot
from nimbusdesk.observability.tracing import parse_parent, span


class ObservabilityTests(unittest.TestCase):
    def test_optional_malformed_token_map_cannot_break_snapshot(self) -> None:
        secret = "explicit-private-token-1234567"
        with patch.dict(os.environ, {"CLIENT_TOKENS": "malformed-map"}):
            value = safe_snapshot({"text": secret}, (secret,))
        self.assertNotIn(secret, json.dumps(value))

    def test_unavailable_exporter_does_not_consume_request_deadline(self) -> None:
        class SlowCollector(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_POST(self) -> None:
                time.sleep(0.3)
                self.send_response(200)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), SlowCollector)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with (
                patch.dict(
                    os.environ,
                    {
                        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:"
                        + str(server.server_port)
                        + "/v1/traces"
                    },
                ),
                patch("nimbusdesk.observability.tracing.RETRY_EXPORT_AFTER", 0.0),
            ):
                started = time.monotonic()
                for _ in range(5):
                    with span("working.operation"):
                        result = "completed"
                self.assertEqual(result, "completed")
                self.assertLess(time.monotonic() - started, 0.25)
        finally:
            server.shutdown()
            server.server_close()

    def test_snapshot_preserves_evidence_but_removes_credentials(self) -> None:
        secret = "private-user-token-123456789"
        raw = {
            "input_tokens": 12,
            "sources": [{"document_id": "new-document", "text": "Retention is seven days."}],
            "Authorization": "Bearer " + secret,
            "context": "password: pumpkin-secret email: person@example.com "
            "https://someone:password@service/path?api_key=another-secret " + secret,
        }
        cleaned = safe_snapshot(raw, (secret,))
        value = json.dumps(cleaned)
        for forbidden in (
            secret,
            "pumpkin-secret",
            "person@example.com",
            "someone",
            "another-secret",
        ):
            self.assertNotIn(forbidden, value)
        self.assertIn("Retention is seven days.", value)
        self.assertIn('"input_tokens": 12', value)
        self.assertIn("[REDACTED]", value)

    def test_first_text_excludes_protocol_and_whitespace(self) -> None:
        for frame in (
            b'event: status\ndata: {"phase":"model"}\n\n',
            b'event: tool\ndata: {"arguments":"not answer text"}\n\n',
            b'event: text_delta\ndata: {"delta":"  "}\n\n',
            b": keepalive\n\n",
        ):
            self.assertFalse(text_delta(frame))
        self.assertTrue(text_delta(b'event: text_delta\ndata: {"delta":"Answer"}\n\n'))

    def test_unknown_cost_and_failed_requests_do_not_improve_aggregates(self) -> None:
        raw = {
            "requests": [
                {
                    "request_id": "one",
                    "state": "completed",
                    "result": {},
                    "received_at": "2026-12-11T00:00:00+00:00",
                    "first_emitted_at": "2026-12-11T00:00:01+00:00",
                },
                {"request_id": "two", "state": "error", "result": {"code": "output_budget"}},
            ],
            "model_calls": [
                {
                    "request_id": "one",
                    "input_tokens": 10,
                    "output_tokens": 4,
                    "estimated_usd": 0.1,
                    "duration_ms": 30,
                },
                {
                    "request_id": "two",
                    "input_tokens": None,
                    "output_tokens": None,
                    "estimated_usd": None,
                    "duration_ms": 40,
                },
            ],
            "embedding_calls": [],
            "tool_calls": [],
            "request_events": [],
        }
        scenarios = [
            Scenario(scenario_id="a", request_ids=["one"], successful=True),
            Scenario(scenario_id="b", request_ids=["two"], successful=False),
        ]
        result = summarize(raw, scenarios)
        self.assertEqual(result["terminal_denominator"], 2)
        self.assertEqual(result["rates"]["error"], 0.5)
        self.assertEqual(result["rates"]["limited"], 0.5)
        self.assertIsNone(result["cost_usd"]["total"])
        self.assertEqual(result["cost_usd"]["known_subtotal"], 0.1)
        self.assertIsNone(result["cost_per_successful_scenario_usd"])
        self.assertIsNone(result["requests"][1]["first_text_ms"])
        self.assertEqual(result["requests"][0]["first_text_ms"], 1000)
        raw["model_calls"][1]["estimated_usd"] = 0.2
        result = summarize(raw, scenarios)
        self.assertAlmostEqual(result["cost_per_successful_scenario_usd"], 0.3)

    def test_invalid_traceparent_cannot_reuse_zero_or_malformed_ids(self) -> None:
        for value in (
            "",
            "00-" + "0" * 32 + "-" + "1" * 16 + "-01",
            "00-" + "1" * 32 + "-" + "0" * 16 + "-01",
            "forged-header",
        ):
            self.assertIsNone(parse_parent(value))
