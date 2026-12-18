import logging
import os
import re
import secrets
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import ParamSpec, TypeVar

from nimbusdesk.observability.privacy import safe_snapshot
from nimbusdesk.platform.http_client import TransportError, request_json
from nimbusdesk.platform.security import canonical

P = ParamSpec("P")
R = TypeVar("R")
LOGGER = logging.getLogger(__name__)
RETRY_EXPORT_AFTER = 0.0


@dataclass
class TraceContext:
    trace_id: str
    span_id: str
    service: str
    started_ns: int
    attributes: dict[str, object] = field(default_factory=dict)
    secrets: tuple[str, ...] = field(default=(), repr=False)


CURRENT: ContextVar[TraceContext | None] = ContextVar("nimbus_trace", default=None)


def current_trace() -> TraceContext | None:
    return CURRENT.get()


def trace_headers() -> dict[str, str]:
    current = current_trace()
    return (
        {}
        if current is None
        else {"traceparent": "00-" + current.trace_id + "-" + current.span_id + "-01"}
    )


def parse_parent(value: str) -> tuple[str, str] | None:
    match = re.fullmatch(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})", value)
    if match is None or int(match[1], 16) == 0 or int(match[2], 16) == 0:
        return None
    return match[1], match[2]


def annotate(values: dict[str, object]) -> None:
    current = current_trace()
    if current is not None:
        current.attributes.update(values)


@contextmanager
def use_trace(value: TraceContext | None) -> Generator[None, None, None]:
    token = CURRENT.set(value)
    try:
        yield
    finally:
        CURRENT.reset(token)


def publish(context: TraceContext, name: str, parent: str | None, ended_ns: int) -> bool:
    global RETRY_EXPORT_AFTER
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    if not endpoint or time.monotonic() < RETRY_EXPORT_AFTER:
        return False
    data: dict[str, object] = {
        "traceId": context.trace_id,
        "spanId": context.span_id,
        "name": name,
        "kind": 2 if name == "http.request" else 1,
        "startTimeUnixNano": str(context.started_ns),
        "endTimeUnixNano": str(ended_ns),
        "attributes": [
            {
                "key": "nimbusdesk.details",
                "value": {
                    "stringValue": canonical(
                        safe_snapshot(context.attributes, context.secrets)
                    ).decode()
                },
            }
        ],
        "status": {"code": 2 if context.attributes.get("error_type") else 1},
    }
    if parent:
        data["parentSpanId"] = parent
    try:
        status, response = request_json(
            endpoint,
            "POST",
            {},
            {
                "resourceSpans": [
                    {
                        "resource": {
                            "attributes": [
                                {
                                    "key": "service.name",
                                    "value": {"stringValue": "nimbusdesk-" + context.service},
                                }
                            ]
                        },
                        "scopeSpans": [{"scope": {"name": "nimbusdesk"}, "spans": [data]}],
                    }
                ]
            },
            0.05,
            max_response_bytes=131072,
        )
        accepted = (
            status == 200 and isinstance(response, dict) and not response.get("partialSuccess")
        )
    except TransportError:
        accepted = False
    if not accepted:
        RETRY_EXPORT_AFTER = time.monotonic() + 5
        LOGGER.warning("Trace export failed for trace_id=%s span=%s", context.trace_id, name)
    return accepted


@contextmanager
def span(
    name: str,
    attributes: dict[str, object] | None = None,
    *,
    parent: tuple[str, str] | None = None,
    service: str | None = None,
    sensitive: tuple[str, ...] = (),
) -> Generator[TraceContext, None, None]:
    previous = current_trace()
    trace_id = parent[0] if parent else previous.trace_id if previous else secrets.token_hex(16)
    parent_id = parent[1] if parent else previous.span_id if previous else None
    context = TraceContext(
        trace_id,
        secrets.token_hex(8),
        service or (previous.service if previous else "agent"),
        time.time_ns(),
        attributes or {},
        sensitive or (previous.secrets if previous else ()),
    )
    with use_trace(context):
        try:
            yield context
        except BaseException as error:
            annotate({"error_type": type(error).__name__})
            raise
        finally:
            publish(context, name, parent_id, time.time_ns())


def traced(name: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    def decorate(function: Callable[P, R]) -> Callable[P, R]:
        @wraps(function)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            with span(name):
                return function(*args, **kwargs)

        return wrapped

    return decorate


def export_trace(
    trace_id: str,
    started_ns: int,
    payload: dict[str, object],
    name: str,
    scope: str,
    attribute: str,
) -> bool:
    parent = current_trace()
    context = TraceContext(
        parent.trace_id if parent else trace_id,
        secrets.token_hex(8),
        parent.service if parent else "agent",
        started_ns,
        {attribute: payload},
        parent.secrets if parent else (),
    )
    return publish(context, name, parent.span_id if parent else None, time.time_ns())
