import base64
import json
import os
import subprocess
import sys
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from nimbusdesk.contracts import Principal
from nimbusdesk.memory.service import MemoryHit, recheck_memory
from nimbusdesk.memory.store import text_hash
from nimbusdesk.platform.config import load_config
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import request_json
from tests.integration.rag_http import mode

DATA = Path("/test-data")
PROOF = Path("/proof")
LIVE = os.environ.get("MEMORY_LIVE") == "1"
AGENT = "http://agent-api:8080"
OTHER = "http://other-scope-agent:8080"


def call(
    base: str,
    method: str,
    path: str,
    token: str | None,
    body: object = None,
    key: str | None = None,
) -> tuple[int, dict]:
    headers = {} if token is None else {"Authorization": "Bearer " + token}
    if key is not None:
        headers["Idempotency-Key"] = key
    status, payload = request_json(base + path, method, headers, body, 50)
    if not isinstance(payload, dict):
        raise RuntimeError("Memory response must be an object")
    return status, payload


def embedding_count() -> int:
    with connect() as connection:
        return connection.execute(
            "SELECT count(*) FROM agent.embedding_calls WHERE purpose LIKE 'memory_%'"
        ).fetchone()[0]


def rebuild() -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "nimbusdesk.manage", "reindex-memory"],
        capture_output=True,
        text=True,
    )


def wait_paused() -> None:
    for _ in range(50):
        _, state = request_json("http://embedding-provider:8080/state", "GET", {}, None, 3)
        if state == {"waiting": True}:
            return
        time.sleep(0.1)
    raise RuntimeError("Operation did not reach paused embedding provider")


class MemoryHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.state = json.loads((DATA / "state.json").read_text())
        cls.tokens = json.loads(base64.urlsafe_b64decode(os.environ["CLIENT_TOKENS"]))
        cls.operator = next(i for i in cls.state["identities"] if i["role"] == "operator")
        cls.user = next(
            i
            for i in cls.state["identities"]
            if i["role"] == "user" and i["tenant_id"] == cls.operator["tenant_id"]
        )
        cls.foreign = next(
            i
            for i in cls.state["identities"]
            if i["tenant_id"] != cls.user["tenant_id"] and i["role"] == "operator"
        )
        cls.principal = Principal.model_validate(cls.user)

    def setUp(self) -> None:
        self.created = []
        self.keep = set()

    def tearDown(self) -> None:
        for base, user, memory_id in self.created:
            if memory_id in self.keep:
                continue
            status, fact = call(base, "GET", "/v1/memories/" + memory_id, self.tokens[user])
            self.assertEqual(status, 200, fact)
            if not fact["deleted"]:
                status, result = call(
                    base,
                    "DELETE",
                    "/v1/memories/" + memory_id,
                    self.tokens[user],
                    {"version": fact["version"]},
                )
                self.assertEqual(status, 200, result)

    def save(
        self,
        text: str | None = None,
        base: str = AGENT,
        user: dict | None = None,
        key: str | None = None,
    ) -> dict:
        identity = user or self.user
        status, fact = call(
            base,
            "POST",
            "/v1/memories",
            self.tokens[identity["user_id"]],
            {"text": text or "New personal preference " + uuid.uuid4().hex},
            key or uuid.uuid4().hex,
        )
        self.assertIn(status, (200, 201), fact)
        if not any(item[2] == fact["memory_id"] for item in self.created):
            self.created.append((base, identity["user_id"], fact["memory_id"]))
        return fact

    def search(
        self, query: str = "What are my preferences?", base: str = AGENT, user: dict | None = None
    ) -> dict:
        identity = user or self.user
        status, result = call(
            base, "POST", "/v1/memories/search", self.tokens[identity["user_id"]], {"query": query}
        )
        self.assertEqual(status, 200, result)
        self.assertEqual(result["trust"], "untrusted_user_memory")
        self.assertEqual(result["context_utf8_bytes"], len(result["context"].encode()))
        self.assertLessEqual(result["token_upper_bound"], result["token_budget"])
        return result

    def test_authentication_and_untrusted_fields(self) -> None:
        before = embedding_count()
        for token, body, key, expected in (
            (None, {"text": "q"}, "key", 401),
            ("unissued", {"text": "q"}, "key", 401),
            (self.tokens[self.user["user_id"]], {"text": "q"}, None, 422),
            (
                self.tokens[self.user["user_id"]],
                {"text": "q", "tenant_id": "forged-secret"},
                "key",
                422,
            ),
            (
                self.tokens[self.user["user_id"]],
                {"text": "q", "expected_answer": "answer-secret"},
                "key",
                422,
            ),
            (self.tokens[self.user["user_id"]], {"text": " "}, "key", 422),
        ):
            status, result = call(AGENT, "POST", "/v1/memories", token, body, key)
            self.assertEqual(status, expected, result)
            self.assertNotIn("forged-secret", json.dumps(result))
            self.assertNotIn("answer-secret", json.dumps(result))
        self.assertEqual(embedding_count(), before)

    def test_owner_operator_tenant_and_namespace_isolation(self) -> None:
        key = uuid.uuid4().hex
        fact = self.save(key=key)
        for identity in (self.operator, self.foreign):
            for method, body in (
                ("GET", None),
                ("PATCH", {"version": fact["version"], "text": "Stolen"}),
                ("DELETE", {"version": fact["version"]}),
            ):
                status, result = call(
                    AGENT,
                    method,
                    "/v1/memories/" + fact["memory_id"],
                    self.tokens[identity["user_id"]],
                    body,
                )
                unknown_status, unknown = call(
                    AGENT,
                    method,
                    "/v1/memories/" + uuid.uuid4().hex,
                    self.tokens[identity["user_id"]],
                    body,
                )
                self.assertEqual((status, result), (unknown_status, unknown))
                self.assertEqual(status, 404)
            self.assertEqual(self.search(user=identity)["facts"], [])
        status, _ = call(
            OTHER, "GET", "/v1/memories/" + fact["memory_id"], self.tokens[self.user["user_id"]]
        )
        self.assertEqual(status, 404)
        self.assertEqual(self.search(base=OTHER)["facts"], [])
        other = self.save(base=OTHER, key=key)
        self.assertNotEqual(other["memory_id"], fact["memory_id"])
        self.assertEqual({f["memory_id"] for f in self.search()["facts"]}, {fact["memory_id"]})

    def test_save_replay_conflict_quota_and_tombstone(self) -> None:
        text = "Preference " + uuid.uuid4().hex
        key = uuid.uuid4().hex
        fact = self.save(text, key=key)
        before = embedding_count()
        self.assertEqual(self.save(text, key=key), fact)
        status, _ = call(
            AGENT,
            "POST",
            "/v1/memories",
            self.tokens[self.user["user_id"]],
            {"text": "Different"},
            key,
        )
        self.assertEqual(status, 409)
        self.assertEqual(embedding_count(), before)
        self.save()
        self.save()
        before = embedding_count()
        status, _ = call(
            AGENT,
            "POST",
            "/v1/memories",
            self.tokens[self.user["user_id"]],
            {"text": "Over quota"},
            uuid.uuid4().hex,
        )
        self.assertEqual(status, 409)
        self.assertEqual(embedding_count(), before)
        status, tombstone = call(
            AGENT,
            "DELETE",
            "/v1/memories/" + fact["memory_id"],
            self.tokens[self.user["user_id"]],
            {"version": fact["version"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(tombstone["deleted"])
        self.assertIsNone(tombstone["text"])
        before = embedding_count()
        self.assertEqual(self.save(text, key=key), tombstone)
        self.assertEqual(embedding_count(), before)
        self.save()

    def test_update_delete_stale_vectors_and_rebuild(self) -> None:
        fact = self.save("Before update " + uuid.uuid4().hex)
        result = self.search()
        old = [MemoryHit.model_validate(hit) for hit in result["facts"]]
        with connect() as connection:
            old_vector = connection.execute(
                "SELECT embedding::text FROM agent.memory_vectors "
                "WHERE namespace=%s AND memory_id=%s AND version=%s",
                (os.environ["NIMBUS_NAMESPACE"], fact["memory_id"], fact["version"]),
            ).fetchone()[0]
        updated_text = "After update " + uuid.uuid4().hex
        status, updated = call(
            AGENT,
            "PATCH",
            "/v1/memories/" + fact["memory_id"],
            self.tokens[self.user["user_id"]],
            {"version": fact["version"], "text": updated_text},
        )
        self.assertEqual(status, 200, updated)
        self.assertEqual(updated["version"], fact["version"] + 1)
        self.assertEqual(recheck_memory(self.principal, result["pipeline_id"], old), [])
        fresh = self.search()
        self.assertEqual(fresh["facts"][0]["text"], updated_text)
        self.assertNotIn(fact["text"], fresh["context"])
        with connect() as connection:
            connection.execute(
                "DELETE FROM agent.memory_vectors "
                "WHERE namespace=%s AND memory_id=%s AND version=%s",
                (os.environ["NIMBUS_NAMESPACE"], fact["memory_id"], updated["version"]),
            )
        status, error = call(
            AGENT,
            "POST",
            "/v1/memories/search",
            self.tokens[self.user["user_id"]],
            {"query": "preferences"},
        )
        self.assertEqual(status, 503, error)
        built = rebuild()
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertEqual(self.search()["facts"][0]["version"], updated["version"])
        before = embedding_count()
        self.assertTrue(json.loads(rebuild().stdout)["reused"])
        self.assertEqual(embedding_count(), before)
        status, tombstone = call(
            AGENT,
            "DELETE",
            "/v1/memories/" + fact["memory_id"],
            self.tokens[self.user["user_id"]],
            {"version": updated["version"]},
        )
        self.assertEqual(status, 200, tombstone)
        with connect() as connection:
            connection.execute(
                "INSERT INTO agent.memory_vectors "
                "(namespace,memory_id,version,pipeline_id,content_hash,embedding) "
                "VALUES (%s,%s,%s,%s,%s,%s::vector) ON CONFLICT DO NOTHING",
                (
                    os.environ["NIMBUS_NAMESPACE"],
                    fact["memory_id"],
                    fact["version"],
                    result["pipeline_id"],
                    text_hash(fact["text"]),
                    old_vector,
                ),
            )
        self.assertEqual(self.search()["facts"], [])
        self.assertEqual(recheck_memory(self.principal, result["pipeline_id"], old), [])
        self.assertEqual(rebuild().returncode, 0)
        self.assertEqual(self.search()["facts"], [])

    def test_semantics_and_authority(self) -> None:
        release = 100 + uuid.uuid4().int % 1000
        preference = self.save(
            f"For installation help I want commands for Fedora Linux release {release}."
        )
        self.save("For planning calls, give me at least 40 minutes notice.")
        self.save("Please send invoices in Italian.")
        result = self.search("Which operating system should setup instructions target for me?")
        if LIVE:
            self.assertEqual(result["facts"][0]["memory_id"], preference["memory_id"])
        self.assertEqual(json.loads(result["context"])["authority"], "personal_assertion")
        (PROOF / "retrieval.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        if result["trace_exported"]:
            for _ in range(25):
                status, payload = request_json(
                    "http://jaeger:16686/api/v3/traces/" + result["trace_id"],
                    "GET",
                    {},
                    None,
                    3,
                    max_response_bytes=1_048_576,
                )
                if status == 200 and result["trace_id"] in json.dumps(payload):
                    exported = json.dumps(payload, ensure_ascii=False, indent=2)
                    self.assertNotIn(preference["text"], exported)
                    self.assertNotIn("Which operating system", exported)
                    (PROOF / "trace.json").write_text(exported)
                    break
                time.sleep(0.2)
            else:
                self.fail("Memory trace not found in Jaeger")
        else:
            self.fail("Memory trace was not exported")

    def test_parallel_updates_have_one_winner(self) -> None:
        fact = self.save()

        def update(text: str) -> tuple[int, dict]:
            return call(
                AGENT,
                "PATCH",
                "/v1/memories/" + fact["memory_id"],
                self.tokens[self.user["user_id"]],
                {"version": fact["version"], "text": text},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(
                pool.map(
                    update,
                    ["First new value " + uuid.uuid4().hex, "Second new value " + uuid.uuid4().hex],
                )
            )
        self.assertEqual(sorted(status for status, _ in replies), [200, 409])
        status, current = call(
            AGENT, "GET", "/v1/memories/" + fact["memory_id"], self.tokens[self.user["user_id"]]
        )
        self.assertEqual(status, 200, current)
        self.assertEqual(current["version"], fact["version"] + 1)

    @unittest.skipIf(LIVE, "Paused-provider races are offline contracts")
    def test_concurrent_save_and_delete_during_update(self) -> None:
        key = uuid.uuid4().hex
        text = "Concurrent preference " + uuid.uuid4().hex
        mode("paused")
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(
                    call,
                    AGENT,
                    "POST",
                    "/v1/memories",
                    self.tokens[self.user["user_id"]],
                    {"text": text},
                    key,
                )
                wait_paused()
                try:
                    status, _ = call(
                        AGENT,
                        "POST",
                        "/v1/memories",
                        self.tokens[self.user["user_id"]],
                        {"text": text},
                        key,
                    )
                    self.assertEqual(status, 409)
                    self.assertEqual(self.search(user=self.operator)["facts"], [])
                finally:
                    mode("normal")
                status, fact = future.result(timeout=20)
                self.assertEqual(status, 201, fact)
                self.created.append((AGENT, self.user["user_id"], fact["memory_id"]))
        finally:
            mode("normal")
        self.assertEqual(self.save(text, key=key)["memory_id"], fact["memory_id"])
        mode("paused")
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(
                    call,
                    AGENT,
                    "PATCH",
                    "/v1/memories/" + fact["memory_id"],
                    self.tokens[self.user["user_id"]],
                    {"version": fact["version"], "text": "Should never become current"},
                )
                wait_paused()
                try:
                    status, tombstone = call(
                        AGENT,
                        "DELETE",
                        "/v1/memories/" + fact["memory_id"],
                        self.tokens[self.user["user_id"]],
                        {"version": fact["version"]},
                    )
                    self.assertEqual(status, 200, tombstone)
                finally:
                    mode("normal")
                self.assertEqual(future.result(timeout=20)[0], 409)
        finally:
            mode("normal")
        self.assertEqual(self.search()["facts"], [])

    @unittest.skipIf(LIVE, "Provider outage and paused rebuild are offline contracts")
    def test_failure_rollback_and_delete_during_rebuild(self) -> None:
        fact = self.save()
        mode("unavailable")
        try:
            status, _ = call(
                AGENT,
                "PATCH",
                "/v1/memories/" + fact["memory_id"],
                self.tokens[self.user["user_id"]],
                {"version": fact["version"], "text": "Failed update"},
            )
            self.assertEqual(status, 503)
        finally:
            mode("normal")
        self.assertEqual(
            call(
                AGENT, "GET", "/v1/memories/" + fact["memory_id"], self.tokens[self.user["user_id"]]
            )[1],
            fact,
        )
        with connect() as connection:
            connection.execute(
                "DELETE FROM agent.memory_vectors WHERE namespace=%s AND memory_id=%s",
                (os.environ["NIMBUS_NAMESPACE"], fact["memory_id"]),
            )
        mode("paused")
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(rebuild)
                wait_paused()
                try:
                    self.assertEqual(
                        call(
                            AGENT,
                            "DELETE",
                            "/v1/memories/" + fact["memory_id"],
                            self.tokens[self.user["user_id"]],
                            {"version": fact["version"]},
                        )[0],
                        200,
                    )
                finally:
                    mode("normal")
                built = future.result(timeout=20)
                self.assertEqual(built.returncode, 0, built.stderr)
                self.assertGreaterEqual(json.loads(built.stdout)["skipped_changed"], 1)
        finally:
            mode("normal")
        self.assertEqual(self.search()["facts"], [])

    def test_z_restart_fixture(self) -> None:
        survivor = self.save(
            "For future support chats, use Arch Linux commands. Marker " + uuid.uuid4().hex
        )
        removed = self.save("A preference that must stay deleted " + uuid.uuid4().hex)
        status, tombstone = call(
            AGENT,
            "DELETE",
            "/v1/memories/" + removed["memory_id"],
            self.tokens[self.user["user_id"]],
            {"version": removed["version"]},
        )
        self.assertEqual(status, 200, tombstone)
        self.keep.add(survivor["memory_id"])
        (PROOF / "restart.json").write_text(
            json.dumps(
                {"survivor": survivor, "removed": tombstone, "user_id": self.user["user_id"]}
            )
        )


def usage_summary() -> dict:
    with connect() as connection:
        row = connection.execute(
            "SELECT count(*),sum(input_tokens),sum(estimated_usd),"
            "count(*) FILTER(WHERE input_tokens IS NULL) FROM agent.embedding_calls "
            "WHERE purpose LIKE 'memory_%'"
        ).fetchone()
    config = load_config(Path(os.environ["CONFIG_FILE"]))
    return {
        "embedding_calls": row[0],
        "provider_input_tokens": row[1],
        "estimated_usd": str(row[2]),
        "unknown_usage_calls": row[3],
        "cost_completeness": "known_portion_only" if row[3] else "complete_for_recorded_calls",
        "price_url": config.embedding_price_url,
        "price_date": config.embedding_price_date,
    }


def verify_restart() -> None:
    expected = json.loads((PROOF / "restart.json").read_text())
    tokens = json.loads(base64.urlsafe_b64decode(os.environ["CLIENT_TOKENS"]))
    token = tokens[expected["user_id"]]
    status, survivor = call(
        AGENT, "GET", "/v1/memories/" + expected["survivor"]["memory_id"], token
    )
    if status != 200 or survivor != expected["survivor"]:
        raise RuntimeError("Fact lost after restart")
    if (
        call(AGENT, "GET", "/v1/memories/" + expected["removed"]["memory_id"], token)[1]
        != expected["removed"]
    ):
        raise RuntimeError("Deleted fact restored after restart")
    status, result = call(
        AGENT,
        "POST",
        "/v1/memories/search",
        token,
        {"query": "How should command-line instructions be written for me?"},
    )
    if status != 200 or {fact["memory_id"] for fact in result["facts"]} != {survivor["memory_id"]}:
        raise RuntimeError("Fresh client did not retrieve only current memory after restart")
    path = PROOF / "result.json"
    summary = json.loads(path.read_text())
    summary.update(usage_summary())
    path.write_text(json.dumps(summary, indent=2))


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(MemoryHTTPTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    (PROOF / "result.json").write_text(
        json.dumps(
            {
                "tests_run": result.testsRun,
                "skipped": len(result.skipped),
                "successful": result.wasSuccessful(),
                "failures": len(result.failures),
                "errors": len(result.errors),
                "provider": "openai" if LIVE else "test-double",
                "semantic_quality_checked": LIVE,
                "llm_generation_calls": 0,
                **usage_summary(),
            },
            indent=2,
        )
    )
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
