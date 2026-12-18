import json
import os
import time
import unittest
import uuid

from nimbusdesk.observability.metrics import Scenario, raw_rows, summarize, versions
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import request_json
from tests.integration.agent_http import AGENT, OTHER, PROOF, AgentClientCase, call, function
from tests.support.chat_client import ChatStream, control


def trace_export(request_id: str) -> dict:
    for _ in range(35):
        status, value = request_json(
            "http://jaeger:16686/api/v3/traces/" + request_id,
            "GET",
            {},
            None,
            3,
            max_response_bytes=4_194_304,
        )
        if status == 200 and isinstance(value, dict):
            spans = [
                s
                for r in value.get("result", {}).get("resourceSpans", [])
                for scope in r.get("scopeSpans", [])
                for s in scope.get("spans", [])
            ]
            roots = [s for s in spans if not s.get("parentSpanId")]
            if roots and any(s["name"] == "stream.delivery" for s in spans):
                return value
        time.sleep(0.1)
    raise RuntimeError("Complete trace did not arrive in Jaeger: " + request_id)


class TraceHTTPTests(AgentClientCase):
    def test_cross_worker_cancel_keeps_terminal_commit_in_target_trace(self) -> None:
        control(
            [{"text": "prefixsuffix", "chunks": ["prefix", "suffix"], "pause_after_delta": True}]
        )
        stream = ChatStream(
            AGENT,
            "/v1/dialogs/" + self.dialog() + "/messages",
            self.token,
            {"text": "A cancellable response"},
            uuid.uuid4().hex,
        )
        try:
            for event in stream.events():
                if event["event"] == "text_delta":
                    break
            status, result = call(
                OTHER, "POST", "/v1/requests/" + stream.request_id + "/cancel", self.token
            )
            self.assertEqual(status, 200, result)
            stream.collect()
            trace = trace_export(stream.request_id)
            commits = [
                s
                for r in trace["result"]["resourceSpans"]
                for scope in r["scopeSpans"]
                for s in scope["spans"]
                if s["name"] == "request.commit"
            ]
            details = [
                json.loads(a["value"]["stringValue"])
                for s in commits
                for a in s["attributes"]
                if a["key"] == "nimbusdesk.details"
            ]
            self.assertTrue(
                any(d.get("changed") and d.get("state") == "cancelled" for d in details)
            )
            (PROOF / "trace-cancel.json").write_text(json.dumps(trace, indent=2))
        finally:
            control(release=True)
            stream.close()

    def test_four_required_traces_metrics_and_private_snapshots(self) -> None:
        canary = uuid.uuid4().hex
        status, fact = call(
            AGENT,
            "POST",
            "/v1/memories",
            self.token,
            {"text": "Prefer concise instructions. password: " + canary},
            {"Idempotency-Key": uuid.uuid4().hex},
        )
        self.assertEqual(status, 201, fact)
        account = next(
            a for a in self.state["accounts"] if a["tenant_id"] == self.user["tenant_id"]
        )
        service = next(
            s for s in self.state["service_statuses"] if s["region"] == account["region"]
        )
        cases = (
            (
                "normal",
                AGENT,
                [
                    {"output": [function("search_knowledge", {"query": "restore deleted file"})]},
                    {"text": "The retrieved source is available."},
                ],
                "completed",
            ),
            (
                "multiple-tools",
                AGENT,
                [
                    {
                        "output": [
                            function("get_account", {}),
                            function("get_service_status", {"service_id": service["service_id"]}),
                        ]
                    },
                    {"text": "The live account and service were checked."},
                ],
                "completed",
            ),
            ("recovery", AGENT, [{"status": 503}, {"text": "Recovered response."}], "completed"),
            (
                "limit",
                "http://limited-agent:8080",
                [{"text": " " + "x" * 200, "chunks": [" ", "x" * 200]}],
                "error",
            ),
        )
        manifest = []
        for name, base, plans, outcome in cases:
            control(plans)
            result, _ = self.send(
                self.dialog(base),
                "Inspect the current data. password: " + canary + " Bearer " + self.token,
                base=base,
            )
            self.assertEqual(result["state"], outcome, result)
            request_id = result["request_id"]
            trace = trace_export(request_id)
            resource_spans = trace["result"]["resourceSpans"]
            spans = [s for r in resource_spans for scope in r["scopeSpans"] for s in scope["spans"]]
            ids = {s["spanId"] for s in spans}
            self.assertEqual({s["traceId"] for s in spans}, {request_id})
            self.assertTrue(
                all(not s.get("parentSpanId") or s["parentSpanId"] in ids for s in spans)
            )
            names = {s["name"] for s in spans}
            self.assertTrue(
                {
                    "http.request",
                    "context.build",
                    "history.load",
                    "memory.search",
                    "llm.attempt",
                    "request.commit",
                    "stream.delivery",
                }
                <= names,
                names,
            )
            services = {
                a["value"]["stringValue"]
                for r in resource_spans
                for a in r["resource"]["attributes"]
                if a["key"] == "service.name"
            }
            self.assertTrue({"nimbusdesk-agent", "nimbusdesk-domain"} <= services)
            if name == "normal":
                self.assertIn("knowledge.search", names)
            (PROOF / ("trace-" + name + ".json")).write_text(json.dumps(trace, indent=2))
            manifest.append(
                {
                    "scenario_id": name,
                    "request_ids": [request_id],
                    "successful": outcome == "completed",
                    "trace_id": request_id,
                }
            )
        ids = [row["trace_id"] for row in manifest]
        raw = raw_rows(ids)
        metrics = summarize(
            raw,
            [
                Scenario.model_validate({k: v for k, v in row.items() if k != "trace_id"})
                for row in manifest
            ],
        )
        self.assertEqual(metrics["terminal_denominator"], 4)
        self.assertEqual(metrics["rates"]["limited"], 0.25)
        self.assertEqual(metrics["rates"]["retried"], 0.25)
        self.assertIsNone(metrics["cost_per_successful_scenario_usd"])
        limit = next(row for row in metrics["requests"] if row["request_id"] == ids[-1])
        self.assertIsNone(limit["first_text_ms"])
        self.assertGreater(metrics["requests"][0]["http_duration_ms"], 0)
        encoded = json.dumps(raw)
        self.assertNotIn(canary, encoded)
        self.assertNotIn(self.token, encoded)
        self.assertIn("Prefer concise instructions", encoded)
        with connect() as connection:
            snapshots = connection.execute(
                "SELECT snapshot::text FROM agent.model_calls WHERE request_id=ANY(%s)", (ids,)
            ).fetchall()
        self.assertTrue(all(canary not in row[0] and self.token not in row[0] for row in snapshots))
        (PROOF / "versions.json").write_text(json.dumps(versions(), indent=2))
        (PROOF / "manifest.json").write_text(json.dumps(manifest, indent=2))
        (PROOF / "metrics.json").write_text(json.dumps(metrics, indent=2))
        (PROOF / "raw.json").write_text(json.dumps(raw, indent=2))


def verify_restart() -> None:
    manifest = json.loads((PROOF / "manifest.json").read_text())
    ids = [row["trace_id"] for row in manifest]
    current = raw_rows(ids)
    before = json.loads((PROOF / "raw.json").read_text())
    if current != before:
        for key in before:
            if sorted(json.dumps(r, sort_keys=True) for r in current[key]) != sorted(
                json.dumps(r, sort_keys=True) for r in before[key]
            ):
                raise RuntimeError("Observability data changed after restart: " + key)
    for request_id in ids:
        trace_export(request_id)


def main() -> int:
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(TraceHTTPTests)
    )
    (PROOF / "result.json").write_text(
        json.dumps(
            {
                "tests_run": result.testsRun,
                "successful": result.wasSuccessful(),
                "failures": len(result.failures),
                "errors": len(result.errors),
                "provider": "scripted-protocol-only",
                "semantic_quality_checked": False,
                "trace_families": 4,
                "namespace": os.environ["NIMBUS_NAMESPACE"],
            },
            indent=2,
        )
    )
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
