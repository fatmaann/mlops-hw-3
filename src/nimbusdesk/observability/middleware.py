import json
import logging
import secrets
import time
from datetime import UTC, datetime

import psycopg
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from nimbusdesk.observability.tracing import TraceContext, annotate, parse_parent, publish, span
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.security import namespace


def delivery(request_id: str, column: str, instant_ns: int) -> str | None:
    if column not in {"first_emitted_at", "http_finished_at"}:
        raise ValueError("Invalid delivery timing column")
    try:
        with connect() as connection:
            row = connection.execute(
                "UPDATE agent.requests SET " + column + "=COALESCE(" + column + ",%s) "
                "WHERE namespace=%s AND request_id=%s RETURNING state",
                (datetime.fromtimestamp(instant_ns / 1e9, UTC), namespace(), request_id),
            ).fetchone()
        return row[0] if row is not None and isinstance(row[0], str) else None
    except psycopg.Error:
        logging.getLogger(__name__).warning("Request timing persistence unavailable")
        return None


def text_delta(body: bytes) -> bool:
    if b"event: text_delta\n" not in body:
        return False
    try:
        for line in body.splitlines():
            if line.startswith(b"data: "):
                value: object = json.loads(line[6:])
                if isinstance(value, dict):
                    delta = value.get("delta")
                    return isinstance(delta, str) and bool(delta.strip())
    except (ValueError, UnicodeError):
        return False
    return False


class TraceMiddleware:
    def __init__(self, app: ASGIApp, service: str, fingerprint: str) -> None:
        self.app = app
        self.service = service
        self.fingerprint = fingerprint

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        parent = parse_parent(headers.get(b"traceparent", b"").decode("ascii", errors="replace"))
        token = headers.get(b"authorization", b"").decode("utf-8", errors="replace")
        with span(
            "http.request",
            {"method": scope["method"], "config_fingerprint": self.fingerprint},
            parent=parent if self.service == "domain" else None,
            service=self.service,
            sensitive=(token, token.removeprefix("Bearer ")) if token else (),
        ) as trace:
            emitted = False
            stream: TraceContext | None = None
            chunks = 0
            sent_bytes = 0

            async def observed_send(message: Message) -> None:
                nonlocal emitted, stream, chunks, sent_bytes
                if message["type"] == "http.response.start":
                    annotate({"http_status": message["status"]})
                    if any(
                        key == b"content-type" and b"text/event-stream" in value
                        for key, value in message.get("headers", [])
                    ):
                        stream = TraceContext(
                            trace.trace_id,
                            secrets.token_hex(8),
                            self.service,
                            time.time_ns(),
                            {},
                            trace.secrets,
                        )
                    message["headers"] = [
                        *message.get("headers", []),
                        (b"x-trace-id", trace.trace_id.encode()),
                    ]
                await send(message)
                if stream is not None and message["type"] == "http.response.body":
                    chunks += 1
                    sent_bytes += len(message.get("body", b""))
                if (
                    self.service == "agent"
                    and not emitted
                    and message["type"] == "http.response.body"
                    and text_delta(message.get("body", b""))
                ):
                    emitted = True
                    delivery(trace.trace_id, "first_emitted_at", time.time_ns())

            try:
                await self.app(scope, receive, observed_send)
            finally:
                ended_ns = time.time_ns()
                if stream is not None:
                    stream.attributes.update(
                        {"chunks": chunks, "bytes": sent_bytes, "nonempty_text_emitted": emitted}
                    )
                    publish(stream, "stream.delivery", trace.span_id, ended_ns)
                if self.service == "agent":
                    state = delivery(trace.trace_id, "http_finished_at", ended_ns)
                    if state:
                        annotate({"request_id": trace.trace_id, "state": state})
