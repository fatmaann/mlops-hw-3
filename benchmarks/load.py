import hashlib
import json
import os
import random
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path

from evaluation.attempt import persist
from evaluation.environment import Application, clone_database, drop_database
from evaluation.runner import template
from nimbusdesk.observability.metrics import raw_rows, summarize, versions
from nimbusdesk.platform.http_client import request_json
from tests.support.chat_client import ChatStream


def call(app: Application, token: str, method: str, path: str, body=None):
    return request_json(app.url + path, method, {"Authorization": "Bearer " + token}, body, 10)


def request(app: Application, token: str, job: dict, deadline: float) -> dict:
    record = {
        **job,
        "events": [],
        "http_status": None,
        "request_id": None,
        "first_text_ms": None,
        "outcome": "error",
        "error": None,
    }
    stream, timer = None, None
    begin = time.monotonic_ns()
    record["client_started_ns"] = begin
    record["started_at"] = datetime.now(UTC).isoformat()
    try:
        stream = ChatStream(
            app.url,
            "/v1/dialogs/" + job["dialog_id"] + "/messages",
            token,
            {"text": job["text"]},
            uuid.uuid4().hex,
        )
        record.update(http_status=stream.response.status, request_id=stream.request_id)

        def abort() -> None:
            try:
                if stream.connection.sock:
                    stream.connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            stream.connection.close()

        timer = threading.Timer(max(0, deadline - (time.monotonic_ns() - begin) / 1e9), abort)
        timer.start()
        for event in stream.events():
            record["events"].append(event)
            if (
                event["event"] == "text_delta"
                and event["data"].get("delta", "").strip()
                and record["first_text_ms"] is None
            ):
                record["first_text_ms"] = (time.monotonic_ns() - begin) / 1e6
            if event["event"] in ("terminal", "json"):
                record["terminal"] = event["data"]
                record["outcome"] = event["data"].get("state", "error")
    except Exception as error:
        record["error"] = type(error).__name__
    finally:
        record["client_finished_ns"] = time.monotonic_ns()
        record["duration_ms"] = (record["client_finished_ns"] - begin) / 1e6
        if timer:
            timer.cancel()
        if stream:
            stream.close()
    if record["request_id"] and record["outcome"] != "completed":
        try:
            for attempt in range(50):
                status, state = call(app, token, "GET", "/v1/requests/" + record["request_id"])
                if status != 200 or state.get("state") != "running":
                    record["server_final"] = state
                    break
                if attempt == 20:
                    call(app, token, "POST", "/v1/requests/" + record["request_id"] + "/cancel")
                time.sleep(0.1)
        except Exception as error:
            record["recovery_error"] = type(error).__name__
    return record


def traces(request_ids: list[str], accepted: set[str]) -> dict:
    result = {}
    for request_id in request_ids:
        for _ in range(30):
            status, trace = request_json(
                "http://jaeger:16686/api/v3/traces/" + request_id,
                "GET",
                {},
                None,
                3,
                max_response_bytes=4_194_304,
            )
            spans = [
                s
                for r in trace.get("result", {}).get("resourceSpans", [])
                for scope in r.get("scopeSpans", [])
                for s in scope.get("spans", [])
            ]
            root = any(s["name"] == "http.request" and not s.get("parentSpanId") for s in spans)
            delivered = request_id not in accepted or any(
                s["name"] == "stream.delivery" for s in spans
            )
            if status == 200 and root and delivered:
                result[request_id] = trace
                break
            time.sleep(0.1)
        else:
            result[request_id] = {"error": "trace_not_exported_before_timeout"}
    return result


def batch(
    app: Application,
    token: str,
    mix: list[dict],
    count: int,
    concurrency: int,
    folder: Path,
    deadline: float,
) -> None:
    folder.mkdir(parents=True)
    jobs = []
    for number in range(count):
        status, dialog = call(app, token, "POST", "/v1/dialogs")
        if status != 201:
            raise RuntimeError("Cannot prepare an independent load dialog")
        jobs.append({"number": number, **mix[number % len(mix)], "dialog_id": dialog["dialog_id"]})
    rows = []
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        pending = {pool.submit(request, app, token, job, deadline): job for job in jobs}
        for future in as_completed(pending):
            row = future.result()
            persist(folder / (str(row["number"]).zfill(3) + ".json.gz"), row)
            rows.append(row)
            print(
                json.dumps(
                    {
                        "level": concurrency,
                        "phase": folder.name,
                        "done": len(rows),
                        "n": count,
                        "outcome": row["outcome"],
                    }
                ),
                flush=True,
            )
    dialogs = {job["dialog_id"] for job in jobs}
    observed = [r["request_id"] for r in raw_rows()["requests"] if r["dialog_id"] in dialogs]
    request_ids = sorted(set(observed) | {r["request_id"] for r in rows if r["request_id"]})
    raw = raw_rows(request_ids)
    exported = traces(request_ids, {r["request_id"] for r in raw["requests"]})
    raw = raw_rows(request_ids)
    persist(folder / "evidence.json.gz", {"raw": raw, "traces": exported})
    (folder / "metrics.json").write_text(json.dumps(summarize(raw), indent=2))


def main() -> None:
    proof, inputs = Path("/proof"), Path("/inputs")
    protocol = json.loads(Path("configs/load.json").read_text())
    config = os.environ.get("EVAL_CONFIG") or protocol["selected_config"]
    level = os.environ.get("LOAD_CONCURRENCY")
    levels = [int(level)] if level else protocol["levels"]
    mix = protocol["mix"] * (protocol["requests_per_level"] // len(protocol["mix"]))
    random.Random(protocol["schedule_seed"]).shuffle(mix)
    (proof / "freeze.json").write_text(
        json.dumps(
            {
                "created_at": datetime.now(UTC).isoformat(),
                "protocol": protocol,
                "selected_config": config,
                "selected_levels": levels,
                "schedule": mix,
                "versions": versions(),
                "agent_config": json.loads((Path("configs") / (config + ".json")).read_text()),
                "input_sha256": {
                    str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in (inputs / "knowledge.jsonl", inputs / "service_state.json")
                },
                "client_measurement": (
                    "POST message headers/body to terminal or transport error; "
                    "independent dialogs prepared outside the measured window"
                ),
                "server_measurement": (
                    "ASGI receive to first nonempty sent text / HTTP finish; "
                    "provider internal time unavailable"
                ),
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    template_name = "template_load_" + uuid.uuid4().hex
    try:
        indexing = template(
            template_name, inputs / "service_state.json", inputs / "knowledge.jsonl", config
        )
        (proof / "indexing.json").write_text(json.dumps(indexing, indent=2))
        state = json.loads((inputs / "service_state.json").read_text())
        user = next(i for i in state["identities"] if i["role"] == "user")
        for concurrency in levels:
            database, app = clone_database(template_name), None
            try:
                app = Application(database, config, inputs / "service_state.json", None)
                os.environ.update(PGDATABASE=database, NIMBUS_NAMESPACE=app.namespace)
                import base64

                token = json.loads(base64.urlsafe_b64decode(app.auth["CLIENT_TOKENS"]))[
                    user["user_id"]
                ]
                folder = proof / ("level-" + str(concurrency))
                batch(
                    app,
                    token,
                    protocol["mix"],
                    protocol["warmup_per_level"],
                    concurrency,
                    folder / "warmup",
                    protocol["client_deadline_seconds"],
                )
                batch(
                    app,
                    token,
                    mix,
                    protocol["requests_per_level"],
                    concurrency,
                    folder / "measured",
                    protocol["client_deadline_seconds"],
                )
                (folder / "child-logs.json").write_text(
                    json.dumps(
                        [Path(h.name).read_text(errors="replace")[-12000:] for h in app.logs]
                    )
                )
                spent = sum(
                    json.loads(p.read_text())["cost_usd"]["known_subtotal"]
                    for p in proof.glob("level-*/*/metrics.json")
                )
                if spent >= protocol["estimated_spend_stop_usd"]:
                    (proof / "budget-stop.json").write_text(json.dumps({"known_spend_usd": spent}))
                    raise RuntimeError(
                        "Observed estimated spend stop reached; retain partial load evidence"
                    )
            finally:
                if app:
                    app.close()
                drop_database(database)
    finally:
        drop_database(template_name)
        from benchmarks.report import build

        build(proof)


if __name__ == "__main__":
    main()
