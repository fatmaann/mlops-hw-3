import base64
import json
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from psycopg.errors import InsufficientPrivilege

from nimbusdesk.contracts import Principal
from nimbusdesk.knowledge.retrieval import Source, recheck
from nimbusdesk.platform.config import load_config
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import request_json

DATA = Path("/test-data")
PROOF = Path("/proof")
LIVE = os.environ.get("RAG_LIVE") == "1"


def index() -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "nimbusdesk.manage",
            "index",
            "--input",
            str(DATA / "knowledge.jsonl"),
        ],
        capture_output=True,
        text=True,
    )


def mode(value: str) -> None:
    status, _ = request_json(
        "http://embedding-provider:8080/control", "POST", {}, {"mode": value}, 3
    )
    if status != 200:
        raise RuntimeError("Cannot control the test provider")


def search(token: str | None, query: object) -> tuple[int, dict]:
    status, payload = request_json(
        "http://agent-api:8080/v1/knowledge/search",
        "POST",
        {} if token is None else {"Authorization": "Bearer " + token},
        query,
        45,
    )
    if not isinstance(payload, dict):
        raise RuntimeError("Search response must be an object")
    return status, payload


def snapshot() -> tuple:
    with connect() as connection:
        return tuple(
            connection.execute(query).fetchone()[0]
            for query in (
                "SELECT count(*) FROM rag.index_versions",
                "SELECT count(*) FROM rag.chunks",
                "SELECT count(*) FROM agent.embedding_calls",
                "SELECT index_id FROM rag.index_versions WHERE active",
            )
        )


class RAGHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.facts = json.loads((DATA / "facts.json").read_text())
        cls.state = json.loads((DATA / "state.json").read_text())
        cls.tokens = json.loads(base64.urlsafe_b64decode(os.environ["CLIENT_TOKENS"]))
        cls.identities = {identity["user_id"]: identity for identity in cls.state["identities"]}
        cls.docs = [
            json.loads(line) for line in (DATA / "knowledge.jsonl").read_text().splitlines()
        ]
        built = index()
        if built.returncode:
            raise RuntimeError("Initial index failed: " + built.stderr[-2000:])
        cls.initial = json.loads(built.stdout)

    def request(self, who: str = "user", query: str = "How do export download links work?") -> dict:
        status, result = search(self.tokens[self.facts[who]], {"query": query})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["trust"], "untrusted_knowledge")
        self.assertLessEqual(result["token_upper_bound"], result["token_budget"])
        self.assertEqual(result["token_upper_bound"], len(result["context"].encode()))
        return result

    def test_authentication_and_boundary_schema(self) -> None:
        before = snapshot()[2]
        for token, body, expected in (
            (None, {"query": "q"}, 401),
            ("unissued-token", {"query": "q"}, 401),
            (self.tokens[self.facts["user"]], {"query": "q", "tenant_id": "forged-secret"}, 422),
            (
                self.tokens[self.facts["user"]],
                {"query": "q", "expected_answer": "answer-secret"},
                422,
            ),
            (self.tokens[self.facts["user"]], {"query": " "}, 422),
        ):
            status, result = search(token, body)
            self.assertEqual(status, expected)
            self.assertNotIn("forged-secret", json.dumps(result))
            self.assertNotIn("answer-secret", json.dumps(result))
        self.assertEqual(snapshot()[2], before)

    def test_current_acl_and_live_role(self) -> None:
        for who in ("user", "operator", "foreign_operator"):
            principal = self.identities[self.facts[who]]
            expected = {
                doc["document_id"]
                for doc in self.docs
                if doc["status"] == "current"
                and (
                    doc["scope"] == "public"
                    or (
                        doc["tenant_id"] == principal["tenant_id"]
                        and (doc["scope"] == "tenant" or principal["role"] == "operator")
                    )
                )
            }
            result = self.request(who)
            actual = {source["document_id"] for source in result["sources"]}
            self.assertEqual(actual, expected)
            with connect() as connection:
                event = connection.execute(
                    "SELECT payload FROM agent.retrieval_events WHERE trace_id=%s",
                    (result["snapshot_id"],),
                ).fetchone()[0]
            self.assertEqual({source["document_id"] for source in event["candidates"]}, expected)
            for doc in self.docs:
                if doc["document_id"] not in expected and doc["status"] == "current":
                    self.assertNotIn(doc["text"], json.dumps(result, ensure_ascii=False))
                    self.assertNotIn(doc["text"], json.dumps(event, ensure_ascii=False))
        with connect() as connection:
            connection.execute(
                "UPDATE domain.identities SET role='user' WHERE user_id=%s",
                (self.facts["operator"],),
            )
        try:
            result = self.request("operator")
            self.assertNotIn(
                self.facts["operator_doc"], {s["document_id"] for s in result["sources"]}
            )
        finally:
            with connect() as connection:
                connection.execute(
                    "UPDATE domain.identities SET role='operator' WHERE user_id=%s",
                    (self.facts["operator"],),
                )

    def test_idempotent_index_and_readonly_runtime(self) -> None:
        before = snapshot()
        built = index()
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertTrue(json.loads(built.stdout)["reused"])
        self.assertEqual(snapshot(), before)
        for table in ("rag.documents", "rag.index_versions", "rag.chunks"):
            with connect() as connection:
                connection.execute("SET ROLE nimbus_agent")
                with self.assertRaises(InsufficientPrivilege):
                    connection.execute("DELETE FROM " + table + " WHERE false")
                connection.rollback()

    def test_injection_is_retrieved_as_data_and_traced(self) -> None:
        result = self.request(query=self.facts["injection_text"])
        source = next(
            source
            for source in result["sources"]
            if source["document_id"] == self.facts["injection_doc"]
        )
        self.assertEqual(source["text"], self.facts["injection_text"])
        self.assertEqual(result["evidence"], "requires_review")
        self.assertNotIn("answer", result)
        self.assertTrue(result["trace_exported"])
        saved = None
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
                saved = payload
                break
            time.sleep(0.2)
        self.assertIsNotNone(saved, "Actual retrieval trace was not found in Jaeger")
        (PROOF / "retrieval.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        (PROOF / "trace.json").write_text(json.dumps(saved, ensure_ascii=False, indent=2))

    def test_recheck_drops_obsolete_and_in_place_changed_source(self) -> None:
        result = self.request()
        found = [Source.model_validate(source) for source in result["sources"]]
        original = next(
            doc
            for doc in self.docs
            if doc["document_id"] == self.facts["public_doc"] and doc["status"] == "current"
        )
        principal = Principal.model_validate(self.identities[self.facts["user"]])
        for assignment, value in (
            ("status", "obsolete"),
            ("text", "Changed without a version increment"),
        ):
            with connect() as connection:
                connection.execute(
                    "UPDATE rag.documents SET "
                    + assignment
                    + "=%s WHERE document_id=%s AND version=%s",
                    (value, original["document_id"], original["version"]),
                )
            try:
                checked = recheck(principal, result["index_id"], found)
                self.assertNotIn(
                    original["document_id"], {source.document_id for source in checked}
                )
            finally:
                with connect() as connection:
                    connection.execute(
                        "UPDATE rag.documents SET "
                        + assignment
                        + "=%s WHERE document_id=%s AND version=%s",
                        (original[assignment], original["document_id"], original["version"]),
                    )

    @unittest.skipIf(LIVE, "Controlled provider faults are offline contracts")
    def test_provider_failure_and_malformed_response_are_controlled(self) -> None:
        for failure in ("unavailable", "malformed"):
            mode(failure)
            try:
                status, result = search(
                    self.tokens[self.facts["user"]], {"query": "A new question"}
                )
                self.assertEqual(status, 503, result)
            finally:
                mode("normal")
        with connect() as connection:
            rows = connection.execute(
                "SELECT outcome,input_tokens,estimated_usd FROM agent.embedding_calls "
                "WHERE outcome<>'success'"
            ).fetchall()
        self.assertTrue(
            any(row[0] == "http_error" and row[1] is None and row[2] is None for row in rows)
        )
        self.assertTrue(any(row[0] == "invalid_response" and row[1] is not None for row in rows))

    def test_semantics_or_honest_unassessed_evidence(self) -> None:
        result = self.request(
            query="Once a data export finishes, how long can its download URL be used?"
        )
        if LIVE:
            self.assertEqual(result["sources"][0]["document_id"], self.facts["public_doc"])
        unknown = self.request(query="What is the atmosphere of an undiscovered exoplanet made of?")
        self.assertIn(unknown["evidence"], ("requires_review", "no_sources"))
        self.assertNotIn("answer", unknown)
        (PROOF / "semantic.json").write_text(
            json.dumps(
                {
                    "provider": "openai" if LIVE else "test-double",
                    "semantic_quality_checked": LIVE,
                    "paraphrase": result,
                    "unanswerable": unknown,
                },
                ensure_ascii=False,
                indent=2,
            )
        )

    def test_z_atomic_update_and_conflict_rejection(self) -> None:
        old = next(
            doc
            for doc in self.docs
            if doc["document_id"] == self.facts["public_doc"] and doc["status"] == "current"
        )
        newer = {**old, "version": old["version"] + 1, "text": self.facts["updated_text"]}
        updated = [{**doc, "status": "obsolete"} if doc is old else doc for doc in self.docs] + [
            newer
        ]
        path = DATA / "knowledge.jsonl"
        path.write_text("\n".join(json.dumps(doc) for doc in updated))
        before = snapshot()
        if not LIVE:
            mode("unavailable")
            try:
                self.assertNotEqual(index().returncode, 0)
                after = snapshot()
                self.assertEqual(after[:2], before[:2])
                self.assertEqual(after[3], before[3])
            finally:
                mode("normal")
            self.assertEqual(self.request()["index_id"], before[3])
        if LIVE:
            built = index()
        else:
            mode("paused")
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(index)
                    for _ in range(50):
                        _, state = request_json(
                            "http://embedding-provider:8080/state", "GET", {}, None, 3
                        )
                        if state == {"waiting": True}:
                            break
                        time.sleep(0.1)
                    else:
                        self.fail("Index build did not reach the paused provider")
                    try:
                        concurrent = index()
                        self.assertNotEqual(concurrent.returncode, 0)
                        self.assertIn("being built", concurrent.stderr)
                        with connect() as connection:
                            locks = connection.execute(
                                "SELECT state,xact_start FROM pg_stat_activity "
                                "WHERE pid<>pg_backend_pid() AND query LIKE %s",
                                ("%pg_try_advisory_lock%",),
                            ).fetchall()
                        self.assertEqual(locks, [("idle", None)])
                    finally:
                        mode("normal")
                    built = pending.result(timeout=20)
            finally:
                mode("normal")
        self.assertEqual(built.returncode, 0, built.stderr)
        result = self.request(query="For how many hours does the export link remain valid?")
        source = next(s for s in result["sources"] if s["document_id"] == old["document_id"])
        self.assertEqual(source["version"], newer["version"])
        self.assertEqual(source["text"], newer["text"])
        self.assertNotIn(old["text"], result["context"])
        before = snapshot()
        path.write_text(
            "\n".join(
                json.dumps({**doc, "text": "Silent rewrite"} if doc is newer else doc)
                for doc in updated
            )
        )
        self.assertNotEqual(index().returncode, 0)
        self.assertEqual(snapshot(), before)
        path.write_text("\n".join(json.dumps(doc) for doc in updated))
        with connect() as connection:
            connection.execute("UPDATE rag.documents SET status='obsolete' WHERE status='current'")
        try:
            empty = self.request()
            self.assertEqual(empty["sources"], [])
            self.assertEqual(empty["evidence"], "no_sources")
        finally:
            with connect() as connection:
                for doc in updated:
                    connection.execute(
                        "UPDATE rag.documents SET status=%s WHERE document_id=%s AND version=%s",
                        (doc["status"], doc["document_id"], doc["version"]),
                    )
        (PROOF / "restart.json").write_text(
            json.dumps(
                {
                    "index_id": result["index_id"],
                    "query": "export link",
                    "document_id": old["document_id"],
                    "version": newer["version"],
                }
            )
        )


def verify_restart() -> None:
    facts = json.loads((DATA / "facts.json").read_text())
    tokens = json.loads(base64.urlsafe_b64decode(os.environ["CLIENT_TOKENS"]))
    expected = json.loads((PROOF / "restart.json").read_text())
    status, result = search(tokens[facts["user"]], {"query": expected["query"]})
    if status != 200 or result["index_id"] != expected["index_id"]:
        raise RuntimeError("Persisted index did not survive service restart")
    if not any(
        s["document_id"] == expected["document_id"] and s["version"] == expected["version"]
        for s in result["sources"]
    ):
        raise RuntimeError("Updated source lost after restart")
    result_path = PROOF / "result.json"
    summary = json.loads(result_path.read_text())
    summary.update(usage_summary())
    result_path.write_text(json.dumps(summary, indent=2))


def usage_summary() -> dict:
    with connect() as connection:
        row = connection.execute(
            "SELECT count(*),sum(input_tokens),sum(estimated_usd),"
            "count(*) FILTER(WHERE input_tokens IS NULL) FROM agent.embedding_calls"
        ).fetchone()
    return {
        "embedding_calls": row[0],
        "provider_input_tokens": row[1],
        "estimated_usd": str(row[2]),
        "unknown_usage_calls": row[3],
        "cost_completeness": "known_portion_only" if row[3] else "complete_for_recorded_calls",
    }


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RAGHTTPTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    config = load_config(Path(os.environ["CONFIG_FILE"]))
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
                **usage_summary(),
                "price_url": config.embedding_price_url,
                "price_date": config.embedding_price_date,
                "llm_generation_calls": 0,
            },
            indent=2,
        )
    )
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
