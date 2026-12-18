import json
import time
import unittest
import uuid

from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import request_json
from tests.integration.agent_http import AGENT, AgentClientCase, call, function, terminal
from tests.support.chat_client import ChatStream, control
from tests.support.verification import PROOF, evidence, save


def domain_fault(mode: str, path: str = "/v1/account") -> None:
    status, _ = request_json(
        "http://domain-api:8080/__test_fault", "POST", {}, {"mode": mode, "path": path}, 5
    )
    if status != 200:
        raise RuntimeError("Cannot configure isolated domain fault")


class DependencyFaultTests(AgentClientCase):
    def run_read(self, name: str, arguments: dict, terminal_error: bool) -> dict:
        with connect() as connection:
            before = connection.execute(
                "SELECT (SELECT count(*) FROM agent.proposals),"
                "(SELECT count(*) FROM domain.ticket_writes)"
            ).fetchone()
        dialog = self.dialog()
        control(
            [
                {"output": [function(name, arguments)]},
                {"text": "The required dependency check is unavailable. Please retry."},
            ]
        )
        result, events = self.send(dialog, uuid.uuid4().hex)
        record = evidence([result["request_id"]], [{"response": result, "events": events}])
        save(self.id().split(".")[-1] + "-" + uuid.uuid4().hex[:8], record)
        self.assertEqual(result["state"], "error" if terminal_error else "completed", result)
        self.assertFalse(record["raw"]["retrieval_events"])
        self.assertEqual(
            (len(record["raw"]["proposals"]), len(record["raw"]["ticket_writes"])), before
        )
        self.assertIsNone((result.get("result") or {}).get("proposal"))
        if terminal_error:
            self.assertEqual(result["result"]["code"], "execution_failed", result)
            _, history = call(AGENT, "GET", "/v1/dialogs/" + dialog + "/messages", self.token)
            self.assertFalse(any(m["role"] == "assistant" for m in history["messages"]))
        else:
            tools = record["raw"]["tool_calls"]
            self.assertEqual(len(tools), 1)
            self.assertEqual(tools[0]["outcome"], "error")
            self.assertFalse(tools[0]["result"]["ok"])
            snapshots = record["raw"]["model_calls"]
            self.assertEqual(len(snapshots), 2)
            outputs = [
                json.loads(item["output"])
                for model in snapshots
                for item in model["snapshot"]["input"]
                if item.get("type") == "function_call_output"
            ]
            self.assertEqual(len(outputs), 1)
            self.assertFalse(outputs[0]["ok"])
            self.assertNotIn("data", outputs[0])
        return result

    def test_domain_http_read_failure_and_timeout(self) -> None:
        with connect() as connection:
            before = connection.execute("SELECT count(*) FROM domain.ticket_writes").fetchone()[0]
        try:
            for mode in ("unavailable", "timeout"):
                with self.subTest(mode=mode):
                    domain_fault(mode)
                    self.run_read("get_account", {}, False)
                    _, fault = request_json(
                        "http://domain-api:8080/__test_fault", "GET", {}, None, 5
                    )
                    self.assertEqual(fault["count"], 1)
        finally:
            domain_fault("normal")
        with connect() as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM domain.ticket_writes").fetchone()[0],
                before,
            )

    def test_embedding_unavailable_inside_knowledge_tool(self) -> None:
        request_json(
            "http://embedding-provider:8080/control", "POST", {}, {"mode": "unavailable"}, 5
        )
        try:
            self.run_read("search_knowledge", {"query": uuid.uuid4().hex}, True)
        finally:
            request_json(
                "http://embedding-provider:8080/control", "POST", {}, {"mode": "normal"}, 5
            )

    def test_vector_partition_failure_inside_graph_then_recovery(self) -> None:
        for relation in ("rag.chunks", "rag.index_versions"):
            with self.subTest(relation=relation):
                with connect() as connection:
                    connection.execute("REVOKE SELECT ON " + relation + " FROM nimbus_agent")
                try:
                    failed = self.run_read("search_knowledge", {"query": uuid.uuid4().hex}, True)
                finally:
                    with connect() as connection:
                        connection.execute("GRANT SELECT ON " + relation + " TO nimbus_agent")
                control(
                    [
                        {"output": [function("search_knowledge", {"query": uuid.uuid4().hex})]},
                        {"text": "The current knowledge source is available again."},
                    ]
                )
                result, events = self.send(failed["dialog_id"], uuid.uuid4().hex)
                record = evidence([result["request_id"]], [{"response": result, "events": events}])
                save("vector-recovery-" + uuid.uuid4().hex[:8], record)
                self.assertEqual(result["state"], "completed", result)
                self.assertEqual(len(record["raw"]["tool_calls"]), 1)
                tool = record["raw"]["tool_calls"][0]
                self.assertEqual(tool["outcome"], "success")
                self.assertTrue(tool["result"]["sources"])
                self.assertTrue(record["raw"]["retrieval_events"][0]["payload"]["selected"])

    def test_memory_vector_failure_stops_before_model(self) -> None:
        _, fact = call(
            AGENT,
            "POST",
            "/v1/memories",
            self.token,
            {"text": uuid.uuid4().hex},
            {"Idempotency-Key": uuid.uuid4().hex},
        )
        with connect() as connection:
            connection.execute("REVOKE SELECT ON agent.memory_vectors FROM nimbus_agent")
        try:
            control([{"text": "This must never be generated"}])
            result, events = self.send(self.dialog(), uuid.uuid4().hex)
            record = evidence([result["request_id"]], [{"response": result, "events": events}])
            save("memory-vector-failure", record)
            self.assertEqual(result["state"], "error", result)
            self.assertFalse(record["raw"]["model_calls"])
        finally:
            with connect() as connection:
                connection.execute("GRANT SELECT ON agent.memory_vectors TO nimbus_agent")
            call(
                AGENT,
                "DELETE",
                "/v1/memories/" + fact["memory_id"],
                self.token,
                {"version": fact["version"]},
            )

    def test_write_lost_response_and_domain_restart(self) -> None:
        for mode in ("lost_write", "crash_write"):
            with self.subTest(mode=mode):
                proposal, _ = self.proposal()
                domain_fault(mode)
                steps, ids = [], []
                deadline = time.monotonic() + 40
                while True:
                    stream = ChatStream(
                        AGENT,
                        "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
                        self.token,
                        {"version": proposal["version"], "body_hash": proposal["body_hash"]},
                        uuid.uuid4().hex,
                    )
                    status = stream.response.status
                    events = stream.collect()
                    result = terminal(events)
                    steps.append({"status": status, "events": events, "response": result})
                    if status == 200 and result.get("request_id"):
                        ids.append(result["request_id"])
                    if result.get("state") == "completed" or time.monotonic() >= deadline:
                        break
                    time.sleep(1)
                record = evidence(ids, steps)
                save(mode, record)
                self.assertEqual(result.get("state"), "completed", steps)
                ticket = result["result"]["proposal"]["ticket"]
                writes = [
                    r
                    for r in record["raw"]["ticket_writes"]
                    if r["proposal_id"] == proposal["proposal_id"]
                ]
                self.assertEqual(len(writes), 1)
                self.assertEqual(writes[0]["ticket_id"], ticket["ticket_id"])
                self.assertTrue((PROOF / ("domain-fault-" + mode + ".json")).exists())
                if mode == "crash_write":
                    self.assertGreater(len(steps), 1)
                    self.assertTrue(any(s["response"].get("state") == "error" for s in steps))

    def test_agent_crash_recovers_after_natural_lease(self) -> None:
        proposal, _ = self.proposal()
        body = {"version": proposal["version"], "body_hash": proposal["body_hash"]}
        path = "/v1/proposals/" + proposal["proposal_id"] + "/confirm"
        crashed = ChatStream("http://crash-agent:8080", path, self.token, body, uuid.uuid4().hex)
        events = []
        try:
            for event in crashed.events():
                events.append(event)
        except Exception as error:
            events.append({"disconnect": type(error).__name__})
        finally:
            crashed.close()
        _, interrupted = call(AGENT, "GET", "/v1/requests/" + crashed.request_id, self.token)
        self.assertEqual(interrupted["state"], "error", interrupted)
        self.assertEqual(interrupted["result"]["code"], "execution_interrupted")
        with connect() as connection:
            lease_active = connection.execute(
                "SELECT lease_until>clock_timestamp() FROM agent.proposals WHERE proposal_id=%s",
                (proposal["proposal_id"],),
            ).fetchone()[0]
        self.assertTrue(lease_active)
        steps = [{"response": interrupted, "events": events}]
        ids = [crashed.request_id]
        deadline = time.monotonic() + 40
        while True:
            stream = ChatStream(AGENT, path, self.token, body, uuid.uuid4().hex)
            status, received = stream.response.status, stream.collect()
            result = terminal(received)
            steps.append({"status": status, "events": received, "response": result})
            if status == 200 and result.get("request_id"):
                ids.append(result["request_id"])
            if result.get("state") == "completed" or time.monotonic() >= deadline:
                break
            time.sleep(1)
        record = evidence(ids, steps)
        save("agent-process-crash", record)
        self.assertEqual(result.get("state"), "completed", steps)
        writes = [
            r for r in record["raw"]["ticket_writes"] if r["proposal_id"] == proposal["proposal_id"]
        ]
        self.assertEqual(len(writes), 1)
        self.assertEqual(
            writes[0]["ticket_id"], result["result"]["proposal"]["ticket"]["ticket_id"]
        )


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(DependencyFaultTests)
    )
    (PROOF / "result.json").write_text(
        json.dumps(
            {
                "tests_run": result.testsRun,
                "successful": result.wasSuccessful(),
                "provider": "scripted-protocol-only",
                "semantic_quality_checked": False,
            },
            indent=2,
        )
    )
    raise SystemExit(0 if result.wasSuccessful() else 1)
