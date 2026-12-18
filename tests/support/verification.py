import gzip
import json
import time
from pathlib import Path

from nimbusdesk.observability.metrics import raw_rows
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import request_json
from tests.integration.agent_http import AGENT, call

PROOF = Path("/proof")


def evidence(request_ids: list[str], steps: list[dict]) -> dict:
    raw = raw_rows(request_ids)
    with connect() as connection:
        for name in ("proposals", "memory_facts"):
            rows = connection.execute("SELECT to_jsonb(t) FROM agent." + name + " t").fetchall()
            raw[name] = [row[0] for row in rows]
        raw["ticket_writes"] = [
            row[0]
            for row in connection.execute(
                "SELECT to_jsonb(t) FROM domain.ticket_writes t"
            ).fetchall()
        ]
    traces = {}
    interrupted = {
        r["request_id"]
        for r in raw["requests"]
        if isinstance(r.get("result"), dict) and r["result"].get("code") == "execution_interrupted"
    }
    for request_id in request_ids:
        for _ in range(25):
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
                for resource in trace.get("result", {}).get("resourceSpans", [])
                for scope in resource.get("scopeSpans", [])
                for s in scope.get("spans", [])
            ]
            complete = any(
                s["name"] == "http.request" and not s.get("parentSpanId") for s in spans
            ) and any(s["name"] == "stream.delivery" for s in spans)
            if status == 200 and spans and (complete or request_id in interrupted):
                traces[request_id] = trace
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Missing actual Jaeger trace for " + request_id)
    return {"raw": raw, "steps": steps, "traces": traces}


def save(name: str, record: dict) -> None:
    path = PROOF / (name + ".json.gz")
    with path.open("xb") as file:
        with gzip.GzipFile(fileobj=file, mode="wb") as compressed:
            compressed.write(json.dumps(record, ensure_ascii=False).encode())


def verify_restart() -> None:
    from tests.integration.agent_http import AgentClientCase

    case = AgentClientCase()
    case.setUpClass()
    for path in PROOF.glob("*.json.gz"):
        with gzip.open(path, "rt") as file:
            record = json.load(file)
        for request in record["raw"]["requests"]:
            status, saved = call(AGENT, "GET", "/v1/requests/" + request["request_id"], case.token)
            if status != 200 or saved["state"] != request["state"]:
                raise RuntimeError("Request state changed after restart")
