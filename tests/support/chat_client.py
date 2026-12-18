import http.client
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import request_json


def export_evidence(folder: Path, request_id: str) -> None:
    with connect() as connection:
        for table, excluded in (
            ("requests", "-'key_hash'-'body_hash'-'body'"),
            ("model_calls", "-'snapshot'"),
            ("tool_calls", ""),
        ):
            row = connection.execute(
                "SELECT jsonb_agg(to_jsonb(t)"
                + excluded
                + ") FROM agent."
                + table
                + " t WHERE namespace=%s",
                (os.environ["NIMBUS_NAMESPACE"],),
            ).fetchone()
            (folder / (table + ".json")).write_text(
                json.dumps(row[0] or [], ensure_ascii=False, indent=2)
            )
    for _ in range(25):
        status, trace = request_json(
            "http://jaeger:16686/api/v3/traces/" + request_id, "GET", {}, None, 3
        )
        if status == 200 and request_id in json.dumps(trace):
            (folder / "trace.json").write_text(json.dumps(trace, ensure_ascii=False, indent=2))
            return
        time.sleep(0.2)
    raise RuntimeError("Actual agent request trace was not found in Jaeger")


def control(plans: list[dict] | None = None, release: bool = False) -> None:
    body = {"release": release}
    if plans is not None:
        body["plans"] = plans
    status, _ = request_json("http://embedding-provider:8080/agent-control", "POST", {}, body, 5)
    if status != 200:
        raise RuntimeError("Cannot control scripted provider")


def captured() -> dict:
    _, payload = request_json(
        "http://embedding-provider:8080/agent-state",
        "GET",
        {},
        None,
        5,
        max_response_bytes=4_194_304,
    )
    if not isinstance(payload, dict):
        raise RuntimeError("Cannot read captured model requests")
    return payload


class ChatStream:
    def __init__(self, base: str, path: str, token: str, body: dict, key: str) -> None:
        target = urlsplit(base)
        self.connection = http.client.HTTPConnection(target.hostname, target.port, timeout=60)
        self.connection.request(
            "POST",
            path,
            body=json.dumps(body).encode(),
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Idempotency-Key": key,
            },
        )
        self.response = self.connection.getresponse()
        self.request_id = self.response.getheader("X-Request-ID")

    def events(self):
        if "text/event-stream" not in self.response.getheader("Content-Type", ""):
            yield {"event": "json", "data": json.loads(self.response.read())}
            return
        kind = ""
        data = []
        while line := self.response.readline():
            text = line.decode().rstrip("\r\n")
            if not text:
                if data:
                    yield {"event": kind, "data": json.loads("\n".join(data))}
                kind = ""
                data = []
            elif text.startswith("event:"):
                kind = text[6:].strip()
            elif text.startswith("data:"):
                data.append(text[5:].strip())

    def collect(self) -> list[dict]:
        try:
            return list(self.events())
        finally:
            self.close()

    def close(self) -> None:
        self.response.close()
        self.connection.close()
