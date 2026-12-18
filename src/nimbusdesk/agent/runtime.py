import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import JsonValue

from nimbusdesk.agent import store
from nimbusdesk.agent.contracts import AgentHalt
from nimbusdesk.contracts import Confirmation, Principal
from nimbusdesk.domain.client import DomainClient
from nimbusdesk.observability.tracing import TraceContext, current_trace, use_trace
from nimbusdesk.platform.config import Config
from nimbusdesk.platform.embeddings import Embeddings


@dataclass
class RunContext:
    lease: store.RequestLease
    principal: Principal
    token: str = field(repr=False)
    config: Config
    client: DomainClient
    embeddings: Embeddings
    approval: Confirmation | None = None
    proposal_id: str | None = None
    events: queue.Queue[dict[str, JsonValue]] = field(
        default_factory=lambda: queue.Queue(maxsize=64)
    )
    stopped: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    reason: AgentHalt | None = None
    closer: Callable[[], None] | None = field(default=None, repr=False)
    started: float = field(default_factory=time.monotonic)
    model_calls: int = 0
    tool_calls: int = 0
    repeated: dict[str, int] = field(default_factory=dict)
    text: str = ""
    bindings: dict[str, JsonValue] = field(default_factory=dict)
    context_exclusions: list[dict[str, JsonValue]] = field(default_factory=list)
    memory_context: str = ""
    authority_checks: int = 0
    trace: TraceContext | None = field(default_factory=current_trace, repr=False)

    def monitor(self) -> None:
        with use_trace(self.trace):
            try:
                while not self.finished.wait(0.2):
                    if self.remaining() <= 0:
                        self.stop("deadline_exceeded", "Request deadline exceeded", "error")
                        self.finish(
                            "error",
                            {"code": "deadline_exceeded", "message": "Request deadline exceeded"},
                        )
                        return
                    if not store.running(self.request_id):
                        self.stop("request_not_running", "Request is no longer running")
                        return
            except Exception:
                self.stop("dependency_unavailable", "Request monitor lost the database", "error")

    @property
    def request_id(self) -> str:
        return self.lease.request.request_id

    @property
    def dialog_id(self) -> str:
        return self.lease.request.dialog_id

    def remaining(self) -> float:
        return self.config.deadline_seconds - (time.monotonic() - self.started)

    def check(self) -> None:
        if self.reason is not None:
            raise self.reason
        if self.stopped.is_set():
            raise AgentHalt("client_disconnected", "Client disconnected", "cancelled")
        if self.remaining() <= 0:
            raise AgentHalt("deadline_exceeded", "Request deadline exceeded")
        if not store.running(self.request_id):
            raise AgentHalt(
                "request_not_running", "Request is cancelled or no longer running", "cancelled"
            )

    def stop(
        self, code: str, message: str, state: Literal["error", "cancelled"] = "cancelled"
    ) -> None:
        if self.reason is None:
            self.reason = AgentHalt(code, message, state)
        self.stopped.set()
        if self.closer:
            self.closer()

    def push(self, kind: str, payload: dict[str, JsonValue]) -> None:
        self.check()
        seq = store.emit(self.request_id, kind, payload)
        event: dict[str, JsonValue] = {"seq": seq, "event": kind, "data": payload}
        while True:
            self.check()
            try:
                self.events.put(event, timeout=0.1)
                return
            except queue.Full:
                pass

    def delta(self, value: str) -> None:
        if not value:
            return
        self.check()
        if len((self.text + value).encode()) > self.config.max_output_bytes:
            raise AgentHalt("output_budget", "Output byte limit exceeded")
        seq = store.emit(self.request_id, "text_delta", {"delta": value}, value)
        self.text += value
        event: dict[str, JsonValue] = {"seq": seq, "event": "text_delta", "data": {"delta": value}}
        while True:
            self.check()
            try:
                self.events.put(event, timeout=0.1)
                return
            except queue.Full:
                pass

    def finish(
        self, state: Literal["completed", "error", "cancelled"], result: dict[str, JsonValue]
    ) -> None:
        result = {**result, "trace_id": self.request_id}
        store.finish(self.request_id, state, result, self.bindings)
        self.finished.set()

    def fresh_identity(self) -> None:
        self.check()
        if self.client.identity(self.token) != self.principal:
            raise AgentHalt("identity_changed", "Permissions changed; start a new request")
