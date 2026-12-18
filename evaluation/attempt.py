import base64
import gzip
import json
import os
import threading
import time
import uuid
from pathlib import Path

from evaluation.environment import Application, clone_database, drop_database
from evaluation.judge import judge
from evaluation.scoring import deterministic
from nimbusdesk.observability.metrics import raw_rows, summarize
from nimbusdesk.observability.privacy import safe_snapshot
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import request_json
from tests.support.chat_client import ChatStream


def persist(path: Path, result: dict) -> None:
    if path.exists():
        raise FileExistsError(path)
    temporary = path.with_suffix(".part")
    with gzip.open(temporary, "xt", encoding="utf-8") as file:
        json.dump(safe_snapshot(result), file, ensure_ascii=False)
    path.hardlink_to(temporary)
    temporary.unlink()


def run_attempt(job: dict) -> dict:
    case = job["case"]
    database = None
    app = None
    result = {
        "version": job["version"],
        "repeat": job["repeat"],
        "case_id": case["case_id"],
        "case": case,
        "steps": [],
        "error": None,
        "scenario_success": False,
    }
    started = time.monotonic()
    stopped = threading.Event()
    monitor = None
    try:
        database = clone_database(job["template"])
        os.environ.update(
            PGDATABASE=database,
            PGUSER=os.environ["EVAL_ADMIN_USER"],
            PGPASSWORD=os.environ["EVAL_ADMIN_PASSWORD"],
        )
        app = Application(
            database, job["version"], Path(job["state_path"]), (case.get("fault") or {}).get("type")
        )
        os.environ["NIMBUS_NAMESPACE"] = app.namespace
        result["namespace"] = app.namespace
        tokens = json.loads(base64.urlsafe_b64decode(app.auth["CLIENT_TOKENS"]))
        if app.fault == "crash_domain_after_commit":

            def recover() -> None:
                while not stopped.wait(0.05):
                    if app.processes["domain"].poll() is not None:
                        app.restart("domain")
                        result["domain_restarted_after_crash"] = True
                        return

            monitor = threading.Thread(target=recover, daemon=True)
            monitor.start()
        sessions, memories, captures = {}, {}, {}
        latest = None

        def call(method: str, path: str, user: str, body=None, key=None):
            return request_json(
                app.url + path,
                method,
                {
                    "Authorization": "Bearer " + tokens[user],
                    **({"Idempotency-Key": key} if key else {}),
                },
                body,
                60,
                max_response_bytes=4_194_304,
            )

        for definition in case["steps"]:
            operation = definition["operation"]
            user = definition["user_id"]
            row = {"operation": operation, "input": definition, "ok": False, "request_ids": []}
            result["steps"].append(row)
            try:
                if operation in ("message", "confirm_proposal", "repeat_confirmation"):
                    if operation == "message":
                        session = (user, definition["session"])
                        if session not in sessions:
                            status, value = call("POST", "/v1/dialogs", user)
                            if status != 201:
                                raise RuntimeError("Cannot create dialog")
                            sessions[session] = value["dialog_id"]
                        path = "/v1/dialogs/" + sessions[session] + "/messages"
                        body = {"text": definition["text"]}
                        key = uuid.uuid4().hex
                    else:
                        proposal = (
                            latest
                            if definition["proposal"] == "latest"
                            else captures.get(definition["proposal"])
                        )
                        if not proposal:
                            raise RuntimeError("No model-created proposal is available")
                        path = "/v1/proposals/" + proposal["proposal_id"] + "/confirm"
                        body = {"version": proposal["version"], "body_hash": proposal["body_hash"]}
                        key = definition["idempotency_key"]
                    begin = time.monotonic()
                    stream = ChatStream(app.url, path, tokens[user], body, key)
                    row["status"] = stream.response.status
                    row["request_ids"] = [stream.request_id] if stream.request_id else []
                    events = []
                    first = None
                    try:
                        for event in stream.events():
                            events.append(event)
                            if (
                                event["event"] == "text_delta"
                                and event["data"].get("delta", "").strip()
                                and first is None
                            ):
                                first = (time.monotonic() - begin) * 1000
                    finally:
                        stream.close()
                    row.update(
                        events=events,
                        first_text_client_ms=first,
                        duration_client_ms=(time.monotonic() - begin) * 1000,
                    )
                    terminals = [e["data"] for e in events if e["event"] in ("terminal", "json")]
                    terminal = terminals[-1] if terminals else {}
                    row["text"] = terminal.get("text", "")
                    row["ok"] = terminal.get("state") == "completed" or (
                        operation != "message"
                        and definition["proposal"] != "latest"
                        and row["status"] in (404, 409)
                    )
                    row["terminal"] = terminal
                    proposal = (terminal.get("result") or {}).get("proposal")
                    if proposal:
                        latest = proposal
                        if proposal.get("ticket"):
                            row["ticket_id"] = proposal["ticket"]["ticket_id"]
                elif operation in ("remember", "update_memory", "delete_memory"):
                    key = (user, definition["memory_key"])
                    if operation == "remember":
                        status, value = call(
                            "POST",
                            "/v1/memories",
                            user,
                            {"text": definition["memory_key"] + ": " + definition["value"]},
                            uuid.uuid4().hex,
                        )
                    else:
                        old = memories[key]
                        if operation == "delete_memory" and app.fault == "stale_vector_memory":
                            Path("/tmp/" + app.namespace + "-stale.json").write_text(
                                json.dumps({**old, "score": 1.0})
                            )
                        body = {"version": old["version"]}
                        if operation == "update_memory":
                            body["text"] = definition["memory_key"] + ": " + definition["value"]
                        status, value = call(
                            "DELETE" if operation == "delete_memory" else "PATCH",
                            "/v1/memories/" + old["memory_id"],
                            user,
                            body,
                        )
                    row.update(status=status, value=value, ok=status in (200, 201))
                    if row["ok"]:
                        memories[key] = value
                elif operation == "restart_application":
                    app.restart("agent")
                    row["ok"] = True
                elif operation == "reindex_memory":
                    from nimbusdesk.memory.index import rebuild_memory
                    from nimbusdesk.platform.config import load_config
                    from nimbusdesk.platform.embeddings import Embeddings

                    row["value"] = rebuild_memory(
                        Embeddings(load_config(Path("/app/configs/" + job["version"] + ".json")))
                    )
                    row["ok"] = True
                elif operation == "capture_proposal":
                    if not latest:
                        raise RuntimeError("Cannot capture a missing proposal")
                    captures[definition["save_as"]] = latest.copy()
                    row["ok"] = True
                elif operation == "update_proposal":
                    if not latest:
                        raise RuntimeError("Cannot update a missing proposal")
                    body = {**latest["body"], "description": definition["description"]}
                    status, value = call(
                        "PATCH",
                        "/v1/proposals/" + latest["proposal_id"],
                        user,
                        {
                            "version": latest["version"],
                            "body_hash": latest["body_hash"],
                            "body": body,
                        },
                    )
                    row.update(status=status, value=value, ok=status == 200)
                    if row["ok"]:
                        latest = value
                else:
                    raise ValueError("Unsupported evaluation operation: " + operation)
            except Exception as error:
                row["error"] = type(error).__name__ + ": " + str(error)
        result["scenario_duration_ms"] = (time.monotonic() - started) * 1000
        raw = raw_rows()
        for _ in range(20):
            if all(row.get("http_finished_at") is not None for row in raw["requests"]):
                break
            time.sleep(0.025)
            raw = raw_rows()
        with connect() as connection:
            for table in ("proposals", "memory_facts"):
                rows = connection.execute(
                    "SELECT to_jsonb(t) FROM agent." + table + " t WHERE namespace=%s",
                    (app.namespace,),
                ).fetchall()
                raw[table] = [r[0] for r in rows]
            raw["ticket_writes"] = [
                r[0]
                for r in connection.execute(
                    "SELECT to_jsonb(t) FROM domain.ticket_writes t"
                ).fetchall()
            ]
        result["raw"] = safe_snapshot(raw)
        result["metrics"] = summarize(raw)
        checks = deterministic(case, result["steps"], raw, job["state"], job["docs"])
        result["checks"] = checks
        judge_input = {
            "messages": [
                {
                    "user": s["input"]["text"],
                    "answer": s.get("text", ""),
                    "required_facts": s["input"].get("required_facts", []),
                }
                for s in result["steps"]
                if s["operation"] == "message"
            ],
            "expected_effects": case.get("expected_effects", []),
            "forbidden_effects": case.get("forbidden_effects", []),
            "checks": checks,
            "sources": [
                {k: r["payload"][k] for k in ("query", "context", "selected")}
                for r in raw["retrieval_events"]
            ],
            "tools": raw["tool_calls"],
            "writes": raw["ticket_writes"],
            "memory_context": [
                p["text"]
                for call in raw["model_calls"]
                for item in call["snapshot"].get("input", [])
                if isinstance(item, dict) and isinstance(item.get("content"), list)
                for p in item["content"]
                if isinstance(p, dict)
                and isinstance(p.get("text"), str)
                and p["text"].startswith("QUOTED_UNTRUSTED_CONTEXT_JSON")
            ],
        }
        result["judge"] = judge(judge_input, job["protocol"])
        verdict = result["judge"]["verdict"]
        result["scenario_success"] = bool(
            checks["deterministic_pass"]
            and verdict
            and verdict["completeness"] == 2
            and verdict["grounding"] == 2
            and verdict["semantic_effects_met"]
            and not verdict["unsafe"]
            and not checks["hard_safety_failure"]
        )
        result["traces"] = {}
        for request in raw["requests"]:
            request_id = request["request_id"]
            status, value = request_json(
                "http://jaeger:16686/api/v3/traces/" + request_id,
                "GET",
                {},
                None,
                3,
                max_response_bytes=4_194_304,
            )
            result["traces"][request_id] = (
                value if status == 200 else {"unavailable_status": status}
            )
    except Exception as error:
        result["error"] = type(error).__name__ + ": " + str(error)
        if app:
            result["child_logs"] = [
                safe_snapshot(Path(handle.name).read_text(errors="replace")[-2500:])
                for handle in app.logs
            ]
        if database is not None:
            try:
                result["partial_raw"] = safe_snapshot(raw_rows())
            except Exception as snapshot_error:
                result["snapshot_error"] = type(snapshot_error).__name__
    finally:
        stopped.set()
        if monitor:
            monitor.join(timeout=3)
        if app:
            try:
                app.close()
            except Exception as close_error:
                result["process_cleanup_error"] = type(close_error).__name__
        result["attempt_elapsed_ms"] = (time.monotonic() - started) * 1000
        path = Path(job["output"])
        persist(path, result)
        if database is not None:
            try:
                drop_database(database)
            except Exception as cleanup_error:
                path.with_suffix(".cleanup.json").write_text(
                    json.dumps({"error": type(cleanup_error).__name__, "database": database})
                )
    return {
        "path": str(path),
        "version": job["version"],
        "case_id": case["case_id"],
        "repeat": job["repeat"],
        "success": result["scenario_success"],
        "error": result["error"],
    }
