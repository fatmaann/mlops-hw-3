import http.client
import json
import os
import socket
import time
import uuid
from typing import Self
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from nimbusdesk.agent.contracts import AgentHalt
from nimbusdesk.agent.runtime import RunContext
from nimbusdesk.observability.privacy import safe_snapshot
from nimbusdesk.observability.tracing import annotate, traced
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.security import canonical, namespace


class TokenDetails(BaseModel):
    model_config = ConfigDict(strict=True)
    cached_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)


class Usage(BaseModel):
    model_config = ConfigDict(strict=True)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    input_tokens_details: TokenDetails = TokenDetails()
    output_tokens_details: TokenDetails = TokenDetails()

    @model_validator(mode="after")
    def categories(self) -> Self:
        if (
            self.input_tokens_details.cached_tokens > self.input_tokens
            or self.output_tokens_details.reasoning_tokens > self.output_tokens
        ):
            raise ValueError("Usage categories exceed total tokens")
        return self


class ModelResponse(BaseModel):
    model_config = ConfigDict(strict=True)
    id: str
    model: str
    status: str
    output: list[dict[str, JsonValue]]
    usage: Usage | None = None


class ProviderFailure(Exception):
    def __init__(self, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def response_text(response: ModelResponse) -> str:
    result = []
    for item in response.output:
        if item.get("type") == "message":
            content = item.get("content")
            if not isinstance(content, list):
                raise ProviderFailure("Invalid assistant content")
            for part in content:
                if isinstance(part, dict):
                    value = (
                        part.get("text")
                        if part.get("type") == "output_text"
                        else part.get("refusal")
                    )
                    if isinstance(value, str):
                        result.append(value)
    return "".join(result)


def model_call(ctx: RunContext, payload: dict[str, JsonValue]) -> ModelResponse:
    for retry in range(ctx.config.max_retries + 1):
        ctx.fresh_identity()
        if ctx.model_calls >= ctx.config.max_llm_calls:
            raise AgentHalt("model_call_limit", "Model attempt limit reached")
        ctx.model_calls += 1
        try:
            return attempt(ctx, payload)
        except ProviderFailure as error:
            ctx.check()
            if not error.retryable or ctx.text or retry == ctx.config.max_retries:
                raise AgentHalt("provider_failure", str(error)) from error
            ctx.push("status", {"phase": "model_retry", "attempt": ctx.model_calls})
            ctx.stopped.wait(min(ctx.remaining(), ctx.config.retry_delay_ms / 1000 * 2**retry))
    raise AgentHalt("provider_failure", "Model retry limit reached")


@traced("llm.attempt")
def attempt(ctx: RunContext, payload: dict[str, JsonValue]) -> ModelResponse:
    key = os.environ.get("OPENAI_API_KEY", "")
    if not key:
        raise AgentHalt("model_not_configured", "Set OPENAI_API_KEY to run the agent")
    if len(canonical(payload)) > ctx.config.max_input_tokens:
        raise AgentHalt(
            "input_budget", "Serialized model input exceeds its conservative token bound"
        )
    call_id = uuid.uuid4().hex
    started = time.monotonic()
    status: int | None = None
    completed: ModelResponse | None = None
    outcome = "transport_error"
    first_text: float | None = None
    streamed = ""
    price = {
        "input": ctx.config.model_input_usd_per_million,
        "cached_input": ctx.config.model_cached_usd_per_million,
        "output": ctx.config.model_output_usd_per_million,
        "currency": "USD",
        "unit": "1M tokens",
        "url": ctx.config.model_price_url,
        "date": ctx.config.model_price_date,
    }
    with connect() as db:
        db.execute(
            "INSERT INTO agent.model_calls (call_id,namespace,request_id,attempt,model,"
            "outcome,price,snapshot) VALUES (%s,%s,%s,%s,%s,'started',%s,%s)",
            (
                call_id,
                namespace(),
                ctx.request_id,
                ctx.model_calls,
                ctx.config.model,
                Jsonb(price),
                Jsonb(safe_snapshot(payload, (ctx.token,))),
            ),
        )
    annotate(
        {
            "call_id": call_id,
            "attempt": ctx.model_calls,
            "model": ctx.config.model,
            "prompt_version": ctx.config.agent_prompt,
            "snapshot_ref": "agent.model_calls:" + call_id,
        }
    )
    target = urlsplit(ctx.embeddings.base_url + "/responses")
    if not target.hostname:
        raise AgentHalt("model_not_configured", "Configure the provider base URL")
    connection_class = (
        http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_class(
        target.hostname,
        target.port,
        timeout=min(ctx.remaining(), ctx.config.provider_timeout_seconds),
    )
    response: http.client.HTTPResponse | None = None
    wire: socket.socket | None = None

    def close() -> None:
        if wire:
            try:
                wire.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        connection.close()

    try:
        connection.connect()
        wire = connection.sock
        ctx.closer = close
        ctx.check()
        connection.request(
            "POST",
            target.path,
            body=canonical(payload),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + key,
                "Accept": "text/event-stream",
            },
        )
        response = connection.getresponse()
        status = response.status
        outcome = "provider_error"
        if status != 200:
            raise ProviderFailure(
                "Model provider rejected the request; check credentials, model and quota",
                status == 429 or status >= 500,
            )
        if "text/event-stream" not in response.getheader("Content-Type", ""):
            raise ProviderFailure("Model provider did not return an SSE stream")
        outcome = "invalid_stream"
        buffer = b""
        received = 0
        adapter = TypeAdapter(dict[str, JsonValue])
        while True:
            ctx.check()
            chunk = response.read1(8192)
            if not chunk:
                ctx.check()
                break
            received += len(chunk)
            buffer = (buffer + chunk).replace(b"\r\n", b"\n")
            if received > 8_388_608 or len(buffer) > 2_097_152:
                raise ProviderFailure("Model event stream exceeds the protocol size limit")
            while b"\n\n" in buffer:
                block, buffer = buffer.split(b"\n\n", 1)
                data = b"\n".join(
                    line[5:].lstrip() for line in block.splitlines() if line.startswith(b"data:")
                )
                if not data or data == b"[DONE]":
                    continue
                event = adapter.validate_python(json.loads(data))
                kind = event.get("type")
                if kind in {"response.output_text.delta", "response.refusal.delta"}:
                    delta = event.get("delta")
                    if not isinstance(delta, str):
                        raise ProviderFailure("Invalid text delta in model stream")
                    if first_text is None and delta.strip():
                        first_text = (time.monotonic() - started) * 1000
                    streamed += delta
                    ctx.delta(delta)
                elif kind in {"response.completed", "response.incomplete", "response.failed"}:
                    completed = ModelResponse.model_validate(event.get("response"))
                    if completed.model != ctx.config.model:
                        raise ProviderFailure("Provider returned a different model version")
                    if completed.status != "completed" or kind != "response.completed":
                        raise ProviderFailure("Model response did not complete")
                    text = response_text(completed)
                    if not streamed and text:
                        if text.strip():
                            first_text = (time.monotonic() - started) * 1000
                        ctx.delta(text)
                    elif text != streamed:
                        raise ProviderFailure("Model final text differs from streamed text")
                    if (
                        completed.usage
                        and completed.usage.output_tokens > ctx.config.max_output_tokens
                    ):
                        raise AgentHalt("output_budget", "Provider output exceeded token limit")
                    outcome = "success"
                    return completed
                elif kind == "error":
                    raise ProviderFailure("Model provider reported a stream error")
        raise ProviderFailure("Model stream ended without a terminal response", True)
    except (OSError, http.client.HTTPException) as error:
        outcome = "transport_error"
        ctx.check()
        raise ProviderFailure(
            "Model connection interrupted or timed out: " + type(error).__name__, True
        ) from error
    except (ValueError, ValidationError) as error:
        outcome = "invalid_response"
        raise ProviderFailure("Invalid model stream or response schema") from error
    finally:
        ctx.closer = None
        if outcome != "success":
            close()
        else:
            connection.close()
        if response:
            response.close()
        usage = None if completed is None else completed.usage
        cost = (
            None
            if usage is None
            else (
                (usage.input_tokens - usage.input_tokens_details.cached_tokens)
                * ctx.config.model_input_usd_per_million
                + usage.input_tokens_details.cached_tokens * ctx.config.model_cached_usd_per_million
                + usage.output_tokens * ctx.config.model_output_usd_per_million
            )
            / 1_000_000
        )
        annotate(
            {
                "outcome": outcome,
                "http_status": status,
                "input_tokens": None if usage is None else usage.input_tokens,
                "output_tokens": None if usage is None else usage.output_tokens,
                "estimated_usd": cost,
                "first_text_ms": first_text,
                "usage_unavailable_reason": "provider_usage_not_received"
                if usage is None
                else None,
            }
        )
        with connect() as db:
            db.execute(
                "UPDATE agent.model_calls SET outcome=%s,http_status=%s,response_id=%s,"
                "input_tokens=%s,cached_input_tokens=%s,output_tokens=%s,"
                "reasoning_tokens=%s,estimated_usd=%s,duration_ms=%s,first_text_ms=%s "
                "WHERE call_id=%s",
                (
                    outcome,
                    status,
                    None if completed is None else completed.id,
                    None if usage is None else usage.input_tokens,
                    None if usage is None else usage.input_tokens_details.cached_tokens,
                    None if usage is None else usage.output_tokens,
                    None if usage is None else usage.output_tokens_details.reasoning_tokens,
                    cost,
                    (time.monotonic() - started) * 1000,
                    first_text,
                    call_id,
                ),
            )
