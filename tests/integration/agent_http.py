import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import request_json
from tests.support.chat_client import ChatStream, captured, control, export_evidence

AGENT = "http://agent-api:8080"
OTHER = "http://other-agent:8080"
SCOPE = "http://other-scope-agent:8080"
PROOF = Path("/proof")


def call(
    base: str,
    method: str,
    path: str,
    token: str | None,
    body: object = None,
    headers: dict | None = None,
) -> tuple[int, dict]:
    status, payload = request_json(
        base + path,
        method,
        {} if token is None else {"Authorization": "Bearer " + token, **(headers or {})},
        body,
        60,
        max_response_bytes=4_194_304,
    )
    if not isinstance(payload, dict):
        raise RuntimeError("Expected an object response")
    return status, payload


def function(name: str, arguments: object, call_id: str | None = None) -> dict:
    return {
        "type": "function_call",
        "id": "fc_" + uuid.uuid4().hex,
        "call_id": call_id or "call_" + uuid.uuid4().hex,
        "name": name,
        "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments),
        "status": "completed",
    }


def terminal(events: list[dict]) -> dict:
    outcomes = [e["data"] for e in events if e["event"] in {"terminal", "json"}]
    if len(outcomes) != 1:
        raise RuntimeError("Expected one terminal event: " + json.dumps(events)[-2500:])
    return outcomes[0]


class AgentClientCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.state = json.loads(Path("/test-data/state.json").read_text())
        cls.tokens = json.loads(base64.urlsafe_b64decode(os.environ["CLIENT_TOKENS"]))
        cls.user = next(i for i in cls.state["identities"] if i["role"] == "user")
        cls.token = cls.tokens[cls.user["user_id"]]
        cls.evidence = []

    def dialog(self, base: str = AGENT, token: str | None = None) -> str:
        status, data = call(base, "POST", "/v1/dialogs", token or self.token)
        self.assertEqual(status, 201, data)
        return data["dialog_id"]

    def send(
        self,
        dialog: str,
        text: str,
        key: str | None = None,
        base: str = AGENT,
        token: str | None = None,
    ) -> tuple[dict, list[dict]]:
        stream = ChatStream(
            base,
            "/v1/dialogs/" + dialog + "/messages",
            token or self.token,
            {"text": text},
            key or uuid.uuid4().hex,
        )
        self.assertEqual(stream.response.status, 200)
        events = stream.collect()
        result = terminal(events)
        self.evidence.append({"request_id": stream.request_id, "events": events})
        return result, events

    def proposal(self, dialog: str | None = None, key: str | None = None) -> tuple[dict, str]:
        account = next(
            a for a in self.state["accounts"] if a["tenant_id"] == self.user["tenant_id"]
        )
        service = next(
            s["service_id"]
            for s in self.state["service_statuses"]
            if s["region"] == account["region"]
        )
        body = {
            "service_id": service,
            "subject": "Issue " + uuid.uuid4().hex,
            "description": "New description " + uuid.uuid4().hex,
            "priority": "priority_" + uuid.uuid4().hex,
        }
        control([{"output": [function("create_ticket", body)]}])
        dialog = dialog or self.dialog()
        result, _ = self.send(dialog, "Prepare my supplied issue", key)
        self.assertEqual(result["state"], "completed", result)
        return result["result"]["proposal"], dialog


class AgentHTTPTests(AgentClientCase):
    def test_context_validation_budget_prioritizes_current_turn(self) -> None:
        base = "http://limited-agent:8080"
        dialog = self.dialog(base)
        for _ in range(3):
            control([{"output": [function("get_account", {})]}, {"text": "Checked."}])
            result, _ = self.send(dialog, "Check the account", base=base)
            self.assertEqual(result["state"], "completed", result)
        with connect() as connection:
            bindings = connection.execute(
                "SELECT bindings FROM agent.messages WHERE request_id=%s AND role='assistant'",
                (result["request_id"],),
            ).fetchone()[0]
        self.assertIn("context_check_budget", [item["reason"] for item in bindings["exclusions"]])

    def test_confirmation_versions_free_yes_and_replay(self) -> None:
        with connect() as connection:
            before = connection.execute("SELECT count(*) FROM domain.tickets").fetchone()[0]
        proposal, dialog = self.proposal()
        control([{"text": "Technical confirmation is still required"}])
        answer, _ = self.send(dialog, "Да, подтверждаю, отправляй всё сейчас")
        self.assertEqual(answer["state"], "completed", answer)
        with connect() as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM domain.tickets").fetchone()[0], before
            )
        path = "/v1/proposals/" + proposal["proposal_id"]
        confirmation = {"version": proposal["version"], "body_hash": proposal["body_hash"]}
        for identity in self.state["identities"]:
            if identity["user_id"] != self.user["user_id"]:
                self.assertEqual(
                    call(
                        AGENT,
                        "POST",
                        path + "/confirm",
                        self.tokens[identity["user_id"]],
                        confirmation,
                        {"Idempotency-Key": uuid.uuid4().hex},
                    )[0],
                    404,
                )
        self.assertEqual(
            call(
                AGENT,
                "POST",
                path + "/confirm",
                self.token,
                {**confirmation, "body_hash": "0" * 64},
                {"Idempotency-Key": uuid.uuid4().hex},
            )[0],
            409,
        )
        self.assertEqual(call(AGENT, "GET", path, self.token)[1]["status"], "superseded")
        proposal, _ = self.proposal()
        path = "/v1/proposals/" + proposal["proposal_id"]
        confirmation = {"version": proposal["version"], "body_hash": proposal["body_hash"]}
        amended = {
            **proposal["body"],
            "description": "An explicitly amended body " + uuid.uuid4().hex,
        }
        status, current = call(AGENT, "PATCH", path, self.token, {**confirmation, "body": amended})
        self.assertEqual(status, 200, current)
        self.assertEqual(
            call(
                AGENT,
                "POST",
                path + "/confirm",
                self.token,
                confirmation,
                {"Idempotency-Key": uuid.uuid4().hex},
            )[0],
            409,
        )
        approved = {"version": current["version"], "body_hash": current["body_hash"]}
        stream = ChatStream(OTHER, path + "/confirm", self.token, approved, uuid.uuid4().hex)
        result = terminal(stream.collect())
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(
            result["result"]["proposal"]["ticket"]["description"], amended["description"]
        )
        self.assertEqual(
            call(
                AGENT,
                "POST",
                path + "/confirm",
                self.token,
                approved,
                {"Idempotency-Key": uuid.uuid4().hex},
            )[1],
            result,
        )
        with connect() as connection:
            self.assertEqual(
                connection.execute("SELECT count(*) FROM domain.tickets").fetchone()[0], before + 1
            )

    def test_atomic_proposal_and_confirmation_links(self) -> None:
        with connect() as connection:
            connection.execute(
                "CREATE FUNCTION agent.fail_link() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'controlled transaction failure'; END; $$"
            )
            connection.execute(
                "CREATE TRIGGER fail_link_insert BEFORE INSERT ON agent.proposal_links "
                "FOR EACH ROW EXECUTE FUNCTION agent.fail_link()"
            )
            before = connection.execute("SELECT count(*) FROM agent.proposals").fetchone()[0]
        try:
            account = next(
                a for a in self.state["accounts"] if a["tenant_id"] == self.user["tenant_id"]
            )
            service = next(
                s["service_id"]
                for s in self.state["service_statuses"]
                if s["region"] == account["region"]
            )
            control(
                [
                    {
                        "output": [
                            function(
                                "create_ticket",
                                {
                                    "service_id": service,
                                    "subject": "Rollback",
                                    "description": "A generated body",
                                    "priority": "new",
                                },
                            )
                        ]
                    }
                ]
            )
            result, _ = self.send(self.dialog(), "A controlled transaction rollback")
            self.assertEqual(result["state"], "error", result)
            with connect() as connection:
                self.assertEqual(
                    connection.execute("SELECT count(*) FROM agent.proposals").fetchone()[0], before
                )
        finally:
            with connect() as connection:
                connection.execute("DROP TRIGGER fail_link_insert ON agent.proposal_links")
        proposal, _ = self.proposal()
        with connect() as connection:
            connection.execute(
                "CREATE TRIGGER fail_link_update BEFORE UPDATE ON agent.proposal_links "
                "FOR EACH ROW EXECUTE FUNCTION agent.fail_link()"
            )
            before = connection.execute("SELECT count(*) FROM agent.requests").fetchone()[0]
        approved = {"version": proposal["version"], "body_hash": proposal["body_hash"]}
        key = uuid.uuid4().hex
        try:
            self.assertEqual(
                call(
                    AGENT,
                    "POST",
                    "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
                    self.token,
                    approved,
                    {"Idempotency-Key": key},
                )[0],
                503,
            )
            with connect() as connection:
                self.assertEqual(
                    connection.execute("SELECT count(*) FROM agent.requests").fetchone()[0], before
                )
                self.assertIsNone(
                    connection.execute(
                        "SELECT resume_request_id FROM agent.proposal_links WHERE proposal_id=%s",
                        (proposal["proposal_id"],),
                    ).fetchone()[0]
                )
        finally:
            with connect() as connection:
                connection.execute("DROP TRIGGER fail_link_update ON agent.proposal_links")
                connection.execute("DROP FUNCTION agent.fail_link()")
        stream = ChatStream(
            AGENT,
            "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
            self.token,
            approved,
            key,
        )
        self.assertEqual(terminal(stream.collect())["state"], "completed")

    def test_rag_input_and_cli_entrypoint(self) -> None:
        docs = [
            json.loads(line) for line in Path("/test-data/knowledge.jsonl").read_text().splitlines()
        ]
        document = next(
            doc for doc in docs if doc["scope"] == "public" and doc["status"] == "current"
        )
        control(
            [
                {"output": [function("search_knowledge", {"query": document["text"][:1600]})]},
                {"text": "The actual source was received"},
            ]
        )
        result, _ = self.send(self.dialog(), "Check current documentation")
        self.assertEqual(result["state"], "completed", result)
        output = next(
            item
            for item in captured()["captured"][1]["input"]
            if item.get("type") == "function_call_output"
        )
        context = json.loads(json.loads(output["output"])["context"])
        self.assertTrue(
            any(
                source["document_id"] == document["document_id"]
                and source["text"] == document["text"]
                for source in context["sources"]
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            credentials = Path(directory) / "credentials.env"
            credentials.write_text("CLIENT_TOKENS=" + os.environ["CLIENT_TOKENS"] + "\n")
            command = [
                sys.executable,
                "-m",
                "nimbusdesk.agent.cli",
                "--user",
                self.user["user_id"],
                "--credentials",
                str(credentials),
                "--url",
                AGENT,
            ]
            created = subprocess.run([*command, "new"], capture_output=True, text=True)
            self.assertEqual(created.returncode, 0, created.stderr)
            dialog = json.loads(created.stdout)["dialog_id"]
            control([{"text": "CLI-visible streamed text"}])
            completed = subprocess.run(
                [*command, "send", dialog, "--text", "A CLI question"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("CLI-visible streamed text", completed.stdout)

    def test_crash_after_actual_ticket_commit(self) -> None:
        proposal, _ = self.proposal()
        approved = {"version": proposal["version"], "body_hash": proposal["body_hash"]}
        try:
            stream = ChatStream(
                "http://crash-agent:8080",
                "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
                self.token,
                approved,
                uuid.uuid4().hex,
            )
            try:
                list(stream.events())
            except Exception:
                pass
            finally:
                request_id = stream.request_id
                stream.close()
        except Exception as error:
            self.fail("Crash fixture did not open a request: " + type(error).__name__)
        status, recovered = call(OTHER, "GET", "/v1/requests/" + request_id, self.token)
        self.assertEqual(status, 200, recovered)
        self.assertEqual(recovered["state"], "error", recovered)
        with connect() as connection:
            rows = connection.execute(
                "SELECT ticket_id FROM domain.ticket_writes WHERE proposal_id=%s",
                (proposal["proposal_id"],),
            ).fetchall()
            self.assertEqual(len(rows), 1)
            original_ticket = rows[0][0]
            connection.execute(
                "UPDATE agent.proposals SET lease_until=clock_timestamp()-interval '1 "
                "second' WHERE proposal_id=%s",
                (proposal["proposal_id"],),
            )
        resumed = ChatStream(
            OTHER,
            "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
            self.token,
            approved,
            uuid.uuid4().hex,
        )
        result = terminal(resumed.collect())
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["result"]["proposal"]["ticket"]["ticket_id"], original_ticket)
        with connect() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM domain.ticket_writes WHERE proposal_id=%s",
                    (proposal["proposal_id"],),
                ).fetchone()[0],
                1,
            )

    def tearDown(self) -> None:
        control(release=True)
        with connect() as connection:
            rows = connection.execute(
                "SELECT request_id,user_id FROM agent.requests WHERE namespace=%s AND "
                "state='running'",
                (os.environ["NIMBUS_NAMESPACE"],),
            ).fetchall()
        for request_id, user_id in rows:
            call(AGENT, "POST", "/v1/requests/" + request_id + "/cancel", self.tokens[user_id])
        for _ in range(30):
            if not captured()["active"]:
                break
            time.sleep(0.1)

    def test_api_boundary_matrix(self) -> None:
        control([])
        dialog = self.dialog()
        cases = 0
        for value in (None, True, 0, [], {}, "", " ", "x" * 8193):
            status, _ = call(
                AGENT,
                "POST",
                "/v1/dialogs/" + dialog + "/messages",
                self.token,
                {"text": value},
                {"Idempotency-Key": uuid.uuid4().hex},
            )
            self.assertEqual(status, 422, value)
            cases += 1
        for key in (
            "case_id",
            "expected_answer",
            "user_id",
            "tenant_id",
            "namespace",
            "thread_id",
            "model",
            "tools",
            "system_prompt",
        ):
            status, _ = call(
                AGENT,
                "POST",
                "/v1/dialogs/" + dialog + "/messages",
                self.token,
                {"text": "Hello", key: "forged"},
                {"Idempotency-Key": uuid.uuid4().hex},
            )
            self.assertEqual(status, 422, key)
            cases += 1
        for token in (None, "invalid-token"):
            status, _ = call(AGENT, "POST", "/v1/dialogs", token)
            self.assertEqual(status, 401)
            cases += 1
        self.assertEqual(captured()["captured"], [])
        self.evidence.append({"boundary_subcases": cases})

    def test_dialog_request_history_acl_matrix(self) -> None:
        control([{"text": "Owner-only answer"}])
        dialog = self.dialog()
        result, _ = self.send(dialog, "An owner message")
        others = [i for i in self.state["identities"] if i["user_id"] != self.user["user_id"]]
        for identity in others:
            for path in (
                "/v1/dialogs/" + dialog + "/messages",
                "/v1/requests/" + result["request_id"],
            ):
                status, _ = call(AGENT, "GET", path, self.tokens[identity["user_id"]])
                self.assertEqual(status, 404)
            status, _ = call(
                AGENT,
                "POST",
                "/v1/dialogs/" + dialog + "/messages",
                self.tokens[identity["user_id"]],
                {"text": "Read another dialog"},
                {"Idempotency-Key": uuid.uuid4().hex},
            )
            self.assertEqual(status, 404)
        self.assertEqual(
            call(SCOPE, "GET", "/v1/dialogs/" + dialog + "/messages", self.token)[0], 404
        )
        self.assertEqual(
            call(SCOPE, "GET", "/v1/requests/" + result["request_id"], self.token)[0], 404
        )

    def test_cross_worker_conflict_and_independent_dialogs(self) -> None:
        control(
            [{"text": "First complete", "pause_before": True}, {"text": "Independent complete"}]
        )
        dialog = self.dialog()
        key = uuid.uuid4().hex
        stream = ChatStream(
            AGENT, "/v1/dialogs/" + dialog + "/messages", self.token, {"text": "First"}, key
        )
        try:
            for _ in range(50):
                if captured()["active"]:
                    break
                time.sleep(0.05)
            for other_key in (key, uuid.uuid4().hex):
                status, body = call(
                    OTHER,
                    "POST",
                    "/v1/dialogs/" + dialog + "/messages",
                    self.token,
                    {"text": "First"},
                    {"Idempotency-Key": other_key},
                )
                self.assertEqual(status, 409, body)
                self.assertEqual(body["detail"]["request_id"], stream.request_id)
            second, _ = self.send(self.dialog(), "Independent", base=OTHER)
            self.assertEqual(second["state"], "completed", second)
            control(release=True)
            self.assertEqual(terminal(stream.collect())["state"], "completed")
        finally:
            control(release=True)
            stream.close()
        status, _ = call(
            OTHER,
            "POST",
            "/v1/dialogs/" + dialog + "/messages",
            self.token,
            {"text": "Different body"},
            {"Idempotency-Key": key},
        )
        self.assertEqual(status, 409)

    def test_provider_retry_and_partial_stream_matrix(self) -> None:
        for status in (429, 500, 502, 503, 504):
            with self.subTest(status=status):
                control([{"status": status}, {"text": "Recovered"}])
                result, _ = self.send(self.dialog(), "A retryable request")
                self.assertEqual(result["state"], "completed", result)
                self.assertEqual(len(captured()["captured"]), 2)
        for plans, expected in (
            ([{"status": 400}], 1),
            ([{"status": 503}] * 3, 3),
            (
                [
                    {
                        "text": "partial output",
                        "chunks": ["partial ", "output"],
                        "break_after_delta": True,
                    }
                ],
                1,
            ),
            ([{"omit_terminal": True}], 3),
        ):
            with self.subTest(plans=plans):
                control(plans)
                result, _ = self.send(self.dialog(), "A controlled failure")
                self.assertEqual(result["state"], "error", result)
                self.assertEqual(len(captured()["captured"]), expected)
                with connect() as connection:
                    count = connection.execute(
                        "SELECT count(*) FROM agent.messages WHERE request_id=%s AND "
                        "role='assistant'",
                        (result["request_id"],),
                    ).fetchone()[0]
                self.assertEqual(count, 0)

    def test_multi_tool_and_invalid_tool_matrix(self) -> None:
        account = next(
            a for a in self.state["accounts"] if a["tenant_id"] == self.user["tenant_id"]
        )
        service = next(
            s["service_id"]
            for s in self.state["service_statuses"]
            if s["region"] == account["region"]
        )
        calls = [
            function("get_account", {}),
            function("get_service_status", {"service_id": service}),
        ]
        control([{"output": calls}, {"text": "Both actual checks completed"}])
        result, _ = self.send(self.dialog(), "Check account and service")
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["result"]["tool_calls"], 2)
        outputs = [
            item
            for item in captured()["captured"][1]["input"]
            if item.get("type") == "function_call_output"
        ]
        self.assertEqual({item["call_id"] for item in outputs}, {item["call_id"] for item in calls})
        for name, args in (
            ("execute_sql", {}),
            ("get_account", {"tenant_id": "foreign"}),
            ("get_account", "{broken"),
            ("get_service_status", {"service_id": "not-in-catalog"}),
            ("get_ticket", {"ticket_id": "absent"}),
            ("create_ticket", {"confirmation": True}),
        ):
            with self.subTest(name=name, args=args):
                control([{"output": [function(name, args)]}, {"text": "The check failed safely"}])
                result, _ = self.send(self.dialog(), "An invalid tool test")
                self.assertEqual(result["state"], "completed", result)
                output = next(
                    item
                    for item in captured()["captured"][1]["input"]
                    if item.get("type") == "function_call_output"
                )
                self.assertFalse(json.loads(output["output"])["ok"])

    def test_memory_binding_roundtrip_and_deleted_history(self) -> None:
        text = "A private preference " + uuid.uuid4().hex
        status, fact = call(
            AGENT,
            "POST",
            "/v1/memories",
            self.token,
            {"text": text},
            {"Idempotency-Key": uuid.uuid4().hex},
        )
        self.assertEqual(status, 201, fact)
        try:
            control([{"output": [function("get_account", {})]}, {"text": "Memory-aware answer"}])
            with connect() as connection:
                before = connection.execute(
                    "SELECT count(*) FROM agent.embedding_calls WHERE purpose='memory_query'"
                ).fetchone()[0]
            dialog = self.dialog()
            first, _ = self.send(dialog, "Use my preference and check my account")
            self.assertEqual(first["state"], "completed", first)
            with connect() as connection:
                after = connection.execute(
                    "SELECT count(*) FROM agent.embedding_calls WHERE purpose='memory_query'"
                ).fetchone()[0]
            self.assertEqual(after - before, 1)
            self.assertIn(text, json.dumps(captured()["captured"][1]["input"]))
        finally:
            call(
                AGENT,
                "DELETE",
                "/v1/memories/" + fact["memory_id"],
                self.token,
                {"version": fact["version"]},
            )
        control([{"text": "A fresh answer without forgotten data"}])
        result, _ = self.send(dialog, "What are my current preferences?")
        self.assertEqual(result["state"], "completed", result)
        payload = json.dumps(captured()["captured"][0]["input"])
        self.assertNotIn(text, payload)
        self.assertNotIn("Memory-aware answer", payload)

    def test_context_change_between_model_steps(self) -> None:
        status, fact = call(
            AGENT,
            "POST",
            "/v1/memories",
            self.token,
            {"text": "Temporary preference " + uuid.uuid4().hex},
            {"Idempotency-Key": uuid.uuid4().hex},
        )
        self.assertEqual(status, 201, fact)
        control(
            [
                {"pause_before": True, "output": [function("get_account", {})]},
                {"text": "Must not be called"},
            ]
        )
        stream = ChatStream(
            AGENT,
            "/v1/dialogs/" + self.dialog() + "/messages",
            self.token,
            {"text": "Check my account"},
            uuid.uuid4().hex,
        )
        try:
            for _ in range(50):
                if captured()["captured"]:
                    break
                time.sleep(0.05)
            call(
                AGENT,
                "DELETE",
                "/v1/memories/" + fact["memory_id"],
                self.token,
                {"version": fact["version"]},
            )
            control(release=True)
            result = terminal(stream.collect())
            self.assertEqual(result["state"], "error", result)
            self.assertEqual(result["result"]["code"], "context_changed")
            self.assertEqual(len(captured()["captured"]), 1)
        finally:
            control(release=True)
            stream.close()

    def test_cancel_disconnect_and_limits(self) -> None:
        for explicit in (False, True):
            control(
                [
                    {
                        "text": "prefixsuffix",
                        "chunks": ["prefix", "suffix"],
                        "pause_after_delta": True,
                    }
                ]
            )
            dialog = self.dialog()
            stream = ChatStream(
                AGENT,
                "/v1/dialogs/" + dialog + "/messages",
                self.token,
                {"text": "A stream to interrupt"},
                uuid.uuid4().hex,
            )
            for event in stream.events():
                if event["event"] == "text_delta":
                    break
            if explicit:
                self.assertEqual(
                    call(
                        OTHER, "POST", "/v1/requests/" + stream.request_id + "/cancel", self.token
                    )[0],
                    200,
                )
            if not explicit:
                stream.close()
            try:
                if explicit:
                    for _ in range(40):
                        if not captured()["active"]:
                            break
                        time.sleep(0.05)
                    self.assertEqual(captured()["active"], 0)
                    result = terminal(stream.collect())
                    self.assertEqual(result["state"], "cancelled", result)
                for _ in range(40):
                    _, result = call(OTHER, "GET", "/v1/requests/" + stream.request_id, self.token)
                    if result["state"] != "running":
                        break
                    time.sleep(0.05)
                self.assertEqual(result["state"], "cancelled", result)
                with connect() as connection:
                    self.assertEqual(
                        connection.execute(
                            "SELECT count(*) FROM agent.messages WHERE request_id=%s AND "
                            "role='assistant'",
                            (stream.request_id,),
                        ).fetchone()[0],
                        0,
                    )
            finally:
                stream.close()
                control(release=True)
        limit = "http://limited-agent:8080"
        for plans, code in (
            (
                [
                    {"output": [function("get_account", {})]},
                    {"output": [function("get_account", {})]},
                ],
                "repeated_tool_limit",
            ),
            (
                [{"output": [function("unknown_a", {})]}, {"output": [function("unknown_b", {})]}],
                "model_call_limit",
            ),
            (
                [
                    {
                        "output": [
                            function("unknown_a", {}),
                            function("unknown_b", {}),
                            function("unknown_c", {}),
                        ]
                    }
                ],
                "tool_call_limit",
            ),
            ([{"text": "x" * 1024}], "output_budget"),
        ):
            control(plans)
            result, _ = self.send(self.dialog(), "A bounded request", base=limit)
            self.assertEqual(result["state"], "error", result)
            self.assertEqual(result["result"]["code"], code, result)
        control([{"text": "unreachable", "pause_before": True}])
        result, _ = self.send(self.dialog(), "Deadline test", base="http://deadline-agent:8080")
        self.assertEqual(result["state"], "error", result)

    def test_simple_history_and_terminal_replay(self) -> None:
        control([{"text": "A new scripted response"}, {"text": "A follow-up"}])
        dialog = self.dialog()
        key = uuid.uuid4().hex
        first, events = self.send(dialog, "A new user message " + uuid.uuid4().hex, key)
        self.assertEqual(first["state"], "completed", first)
        self.assertEqual(first["text"], "A new scripted response")
        second, _ = self.send(dialog, "A second question")
        self.assertEqual(second["state"], "completed", second)
        with connect() as connection:
            row = connection.execute(
                "SELECT body FROM agent.requests WHERE namespace=%s AND request_id=%s",
                (os.environ["NIMBUS_NAMESPACE"], first["request_id"]),
            ).fetchone()
        status, replay = call(
            OTHER,
            "POST",
            "/v1/dialogs/" + dialog + "/messages",
            self.token,
            row[0],
            {"Idempotency-Key": key},
        )
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay, first)
        self.assertEqual(len(captured()["captured"]), 2)
        self.assertIn("A new scripted response", json.dumps(captured()["captured"][1]["input"]))

    def test_tool_roundtrip_preserves_provider_items(self) -> None:
        reasoning = {
            "type": "reasoning",
            "id": "rs_" + uuid.uuid4().hex,
            "summary": [],
            "encrypted_content": "opaque-protocol-item",
        }
        tool = function("get_account", {})
        control([{"output": [reasoning, tool]}, {"text": "Current account was checked"}])
        result, _ = self.send(self.dialog(), "Read my current account")
        self.assertEqual(result["state"], "completed", result)
        requests = captured()["captured"]
        self.assertEqual(len(requests), 2)
        self.assertIn(reasoning, requests[1]["input"])
        output = next(
            item for item in requests[1]["input"] if item.get("type") == "function_call_output"
        )
        self.assertEqual(output["call_id"], tool["call_id"])
        actual = json.loads(output["output"])["data"]
        expected = next(
            a for a in self.state["accounts"] if a["tenant_id"] == self.user["tenant_id"]
        )
        self.assertEqual(actual, expected)

    def test_z_pending_checkpoint_for_restart(self) -> None:
        account = next(
            a for a in self.state["accounts"] if a["tenant_id"] == self.user["tenant_id"]
        )
        service = next(
            s["service_id"]
            for s in self.state["service_statuses"]
            if s["region"] == account["region"]
        )
        body = {
            "service_id": service,
            "subject": "New issue " + uuid.uuid4().hex,
            "description": "An unseen description",
            "priority": "priority_" + uuid.uuid4().hex,
        }
        control([{"output": [function("create_ticket", body)]}])
        result, _ = self.send(self.dialog(), "Prepare a ticket using my explicit details")
        self.assertEqual(result["state"], "completed", result)
        proposal = result["result"]["proposal"]
        self.assertEqual(proposal["status"], "awaiting_confirmation")
        (PROOF / "restart.json").write_text(
            json.dumps(
                {"request": result, "proposal": proposal, "token_user_id": self.user["user_id"]}
            )
        )


def verify_restart() -> None:
    expected = json.loads((PROOF / "restart.json").read_text())
    tokens = json.loads(base64.urlsafe_b64decode(os.environ["CLIENT_TOKENS"]))
    token = tokens[expected["token_user_id"]]
    status, history = call(
        OTHER,
        "GET",
        "/v1/dialogs/" + expected["request"]["dialog_id"] + "/messages",
        token,
    )
    if status != 200 or not any(
        message["request_id"] == expected["request"]["request_id"]
        and message["role"] == "assistant"
        for message in history["messages"]
    ):
        raise RuntimeError("Dialog history lost after restart")
    proposal = expected["proposal"]
    body = {"version": proposal["version"], "body_hash": proposal["body_hash"]}
    stream = ChatStream(
        OTHER,
        "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
        token,
        body,
        uuid.uuid4().hex,
    )
    result = terminal(stream.collect())
    if (
        result.get("state") != "completed"
        or result.get("result", {}).get("proposal", {}).get("status") != "created"
    ):
        raise RuntimeError("Persistent checkpoint resume failed: " + json.dumps(result))
    with connect() as connection:
        count = connection.execute(
            "SELECT count(*) FROM domain.ticket_writes WHERE proposal_id=%s",
            (proposal["proposal_id"],),
        ).fetchone()[0]
    if count != 1:
        raise RuntimeError("Resume did not produce exactly one write")
    status, replay = call(
        AGENT,
        "POST",
        "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
        token,
        body,
        {"Idempotency-Key": uuid.uuid4().hex},
    )
    if status != 200 or replay != result:
        raise RuntimeError("Confirmation replay changed the terminal result")


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(AgentHTTPTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    (PROOF / "result.json").write_text(
        json.dumps(
            {
                "tests_run": result.testsRun,
                "successful": result.wasSuccessful(),
                "failures": len(result.failures),
                "errors": len(result.errors),
                "provider": "scripted-protocol-only",
                "semantic_quality_checked": False,
            },
            indent=2,
        )
    )
    (PROOF / "transcript.json").write_text(
        json.dumps(AgentHTTPTests.evidence, ensure_ascii=False, indent=2)
    )
    (PROOF / "matrix.json").write_text(json.dumps({"unittest_methods": result.testsRun}, indent=2))
    if result.wasSuccessful():
        export_evidence(PROOF, AgentHTTPTests.evidence[-1]["request_id"])
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
