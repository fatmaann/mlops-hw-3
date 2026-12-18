import math
import os
import time
import uuid
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from nimbusdesk.observability.tracing import annotate, current_trace, traced
from nimbusdesk.platform.config import Config, ConfigError
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import TransportError, request_json
from nimbusdesk.platform.security import canonical


class EmbeddingError(Exception):
    pass


class EmbeddingItem(BaseModel):
    model_config = ConfigDict(strict=True)
    index: Annotated[int, Field(ge=0)]
    embedding: list[Annotated[float, Field(allow_inf_nan=False)]]


class EmbeddingUsage(BaseModel):
    model_config = ConfigDict(strict=True)
    prompt_tokens: Annotated[int, Field(ge=0)]
    total_tokens: Annotated[int, Field(ge=0)]


class EmbeddingResponse(BaseModel):
    model_config = ConfigDict(strict=True)
    model: str
    data: list[EmbeddingItem]
    usage: EmbeddingUsage


class Embeddings:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        target = urlsplit(self.base_url)
        if (
            target.scheme not in {"http", "https"}
            or not target.hostname
            or target.username
            or target.password
            or target.query
            or target.fragment
        ):
            raise ConfigError("OPENAI_BASE_URL must be an HTTP(S) base URL without credentials")

    def vector_settings(self) -> dict[str, object]:
        return {
            "model": self.config.embedding_model,
            "dimensions": self.config.embedding_dimensions,
            "provider": self.base_url,
        }

    def settings(self) -> dict[str, object]:
        return {
            **self.vector_settings(),
            "splitter": "paragraph-offsets-v1",
            "chunk_chars": self.config.chunk_chars,
            "chunk_overlap": self.config.chunk_overlap,
        }

    def embed(
        self,
        texts: list[str],
        purpose: Literal["index", "query", "memory_index", "memory_query"],
        operation_id: str,
    ) -> list[list[float]]:
        key = os.environ.get("OPENAI_API_KEY", "")
        if not key:
            raise EmbeddingError("Set OPENAI_API_KEY for the explicit embeddings operation")
        if not texts or any(not text.strip() or len(text.encode()) > 8192 for text in texts):
            raise EmbeddingError("Embedding input is empty or exceeds the UTF-8 token upper bound")
        deadline = time.monotonic() + self.config.deadline_seconds
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.config.embedding_batch_size):
            batch = texts[start : start + self.config.embedding_batch_size]
            vectors.extend(self.batch(batch, purpose, operation_id, key, deadline))
        return vectors

    @traced("embeddings.call")
    def batch(
        self,
        texts: list[str],
        purpose: str,
        operation_id: str,
        key: str,
        deadline: float,
    ) -> list[list[float]]:
        annotate({"purpose": purpose, "model": self.config.embedding_model})
        for attempt in range(self.config.max_retries + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise EmbeddingError("Embeddings deadline exceeded; retry the operation")
            started = time.monotonic()
            status: int | None = None
            tokens: int | None = None
            outcome = "transport_error"
            retry = True
            try:
                status, payload = request_json(
                    self.base_url + "/embeddings",
                    "POST",
                    {"Authorization": "Bearer " + key},
                    {
                        "input": texts,
                        "model": self.config.embedding_model,
                        "dimensions": self.config.embedding_dimensions,
                        "encoding_format": "float",
                    },
                    min(remaining, self.config.provider_timeout_seconds),
                    max_response_bytes=8_388_608,
                )
                outcome = "http_error"
                retry = status == 429 or status >= 500
                if status != 200:
                    raise EmbeddingError(
                        "Embedding provider rejected the request; check credentials and quota"
                    )
                outcome = "invalid_response"
                retry = False
                if isinstance(payload, dict):
                    usage = EmbeddingUsage.model_validate(payload.get("usage"))
                    tokens = usage.prompt_tokens
                response = EmbeddingResponse.model_validate(payload)
                tokens = response.usage.prompt_tokens
                items = sorted(response.data, key=lambda item: item.index)
                if (
                    response.model != self.config.embedding_model
                    or response.usage.total_tokens != tokens
                    or [item.index for item in items] != list(range(len(texts)))
                    or any(
                        len(item.embedding) != self.config.embedding_dimensions
                        or math.hypot(*item.embedding) == 0
                        for item in items
                    )
                ):
                    raise EmbeddingError("Invalid embeddings response; check model and dimensions")
                outcome = "success"
                return [item.embedding for item in items]
            except (TransportError, ValidationError, EmbeddingError) as error:
                if not retry or attempt == self.config.max_retries:
                    raise EmbeddingError(
                        "Embeddings unavailable; check provider configuration and retry"
                    ) from error
            finally:
                trace = current_trace()
                with connect() as connection:
                    connection.execute(
                        "INSERT INTO agent.embedding_calls "
                        "(call_id, operation_id, purpose, model, dimensions, attempt, outcome, "
                        "http_status, input_tokens, estimated_usd, price_usd_per_million, "
                        "price_url, price_date, duration_ms,request_id,namespace) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            uuid.uuid4().hex,
                            operation_id,
                            purpose,
                            self.config.embedding_model,
                            self.config.embedding_dimensions,
                            attempt,
                            outcome,
                            status,
                            tokens,
                            None
                            if tokens is None
                            else tokens * self.config.embedding_usd_per_million / 1_000_000,
                            self.config.embedding_usd_per_million,
                            self.config.embedding_price_url,
                            self.config.embedding_price_date,
                            (time.monotonic() - started) * 1000,
                            trace.trace_id if trace else None,
                            os.environ.get("NIMBUS_NAMESPACE"),
                        ),
                    )
        raise EmbeddingError("Embeddings retry limit exceeded")


def vector_literal(vector: list[float]) -> str:
    return canonical(vector).decode()
