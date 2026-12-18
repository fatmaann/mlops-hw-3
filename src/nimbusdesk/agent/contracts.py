from typing import Annotated, Literal

from pydantic import Field, JsonValue, field_validator

from nimbusdesk.contracts import Contract, Proposal


class MessageBody(Contract):
    text: Annotated[str, Field(min_length=1, max_length=8192)]

    @field_validator("text")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip() or len(value.encode()) > 16384:
            raise ValueError("Provide a non-empty message within the UTF-8 input limit")
        return value


class RequestResult(Contract):
    request_id: str
    dialog_id: str
    state: Literal["running", "completed", "cancelled", "error"]
    text: str
    result: dict[str, JsonValue] | None
    config_fingerprint: str


class StoredRequest(RequestResult):
    body: dict[str, JsonValue]


class ToolCall(Contract):
    type: Literal["function_call"] = "function_call"
    call_id: Annotated[str, Field(min_length=1, max_length=256)]
    name: Annotated[str, Field(min_length=1, max_length=128)]
    arguments: Annotated[str, Field(max_length=16384)]


class AgentState(Contract):
    protocol: list[dict[str, JsonValue]] = []
    calls: list[ToolCall] = []
    proposal: Proposal | None = None
    pending_call_id: str | None = None
    answer: str = ""
    waiting: bool = False


class AgentHalt(Exception):
    def __init__(
        self, code: str, message: str, state: Literal["error", "cancelled"] = "error"
    ) -> None:
        super().__init__(message)
        self.code = code
        self.state = state
