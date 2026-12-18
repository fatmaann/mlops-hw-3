import hashlib
import json
import math
from dataclasses import dataclass, fields
from pathlib import Path


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    version: str
    model: str | None
    embedding_model: str
    embedding_dimensions: int
    embedding_batch_size: int
    embedding_usd_per_million: float
    embedding_price_url: str
    embedding_price_date: str
    rag_context_tokens: int
    memory_top_k: int
    memory_context_tokens: int
    memory_max_facts: int
    history_context_tokens: int
    history_max_messages: int
    max_context_checks: int
    max_output_bytes: int
    max_repeated_tool_calls: int
    retry_delay_ms: int
    reasoning_effort: str
    model_input_usd_per_million: float
    model_cached_usd_per_million: float
    model_output_usd_per_million: float
    model_price_url: str
    model_price_date: str
    agent_prompt: str | None
    rewrite_prompt: str | None
    chunk_chars: int
    chunk_overlap: int
    top_k: int
    query_rewrite: bool
    max_input_tokens: int
    max_output_tokens: int
    max_llm_calls: int
    max_tool_calls: int
    deadline_seconds: int
    provider_timeout_seconds: int
    tool_timeout_seconds: int
    confirmation_lease_seconds: int
    max_retries: int
    max_concurrency: int
    fingerprint: str


def object_value(value: object, location: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ConfigError(f"{location}: expected a JSON object; check its schema")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ConfigError(f"{location}: keys must be strings")
        result[key] = item
    return result


def text_value(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{key}: provide a non-empty string")
    return value


def integer_value(data: dict[str, object], key: str, minimum: int = 1) -> int:
    value = data.get(key)
    if type(value) is not int or value < minimum:
        raise ConfigError(f"{key}: provide an integer >= {minimum}")
    return value


def optional_text(data: dict[str, object], key: str) -> str | None:
    return None if data.get(key) is None else text_value(data, key)


def price_value(data: dict[str, object], key: str) -> float:
    value = data.get(key)
    if type(value) not in {int, float} or not isinstance(value, (int, float)):
        raise ConfigError(f"{key} must be a non-negative finite number")
    if not math.isfinite(value) or value < 0:
        raise ConfigError(f"{key} must be a non-negative finite number")
    return float(value)


def load_config(path: Path) -> Config:
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ConfigError("Cannot read configuration; check CONFIG and its JSON file") from error
    data = object_value(payload, "config")
    expected = {field.name for field in fields(Config)} - {"fingerprint"}
    if set(data) != expected:
        raise ConfigError(
            "Configuration fields differ from the schema; check configs/baseline.json"
        )
    query_rewrite = data["query_rewrite"]
    if not isinstance(query_rewrite, bool):
        raise ConfigError("query_rewrite: provide a boolean")
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    config = Config(
        version=text_value(data, "version"),
        model=optional_text(data, "model"),
        embedding_model=text_value(data, "embedding_model"),
        embedding_dimensions=integer_value(data, "embedding_dimensions"),
        embedding_batch_size=integer_value(data, "embedding_batch_size"),
        embedding_usd_per_million=price_value(data, "embedding_usd_per_million"),
        embedding_price_url=text_value(data, "embedding_price_url"),
        embedding_price_date=text_value(data, "embedding_price_date"),
        rag_context_tokens=integer_value(data, "rag_context_tokens"),
        memory_top_k=integer_value(data, "memory_top_k"),
        memory_context_tokens=integer_value(data, "memory_context_tokens"),
        memory_max_facts=integer_value(data, "memory_max_facts"),
        history_context_tokens=integer_value(data, "history_context_tokens"),
        history_max_messages=integer_value(data, "history_max_messages"),
        max_context_checks=integer_value(data, "max_context_checks"),
        max_output_bytes=integer_value(data, "max_output_bytes"),
        max_repeated_tool_calls=integer_value(data, "max_repeated_tool_calls"),
        retry_delay_ms=integer_value(data, "retry_delay_ms", 0),
        reasoning_effort=text_value(data, "reasoning_effort"),
        model_input_usd_per_million=price_value(data, "model_input_usd_per_million"),
        model_cached_usd_per_million=price_value(data, "model_cached_usd_per_million"),
        model_output_usd_per_million=price_value(data, "model_output_usd_per_million"),
        model_price_url=text_value(data, "model_price_url"),
        model_price_date=text_value(data, "model_price_date"),
        agent_prompt=optional_text(data, "agent_prompt"),
        rewrite_prompt=optional_text(data, "rewrite_prompt"),
        chunk_chars=integer_value(data, "chunk_chars"),
        chunk_overlap=integer_value(data, "chunk_overlap", 0),
        top_k=integer_value(data, "top_k"),
        query_rewrite=query_rewrite,
        max_input_tokens=integer_value(data, "max_input_tokens"),
        max_output_tokens=integer_value(data, "max_output_tokens"),
        max_llm_calls=integer_value(data, "max_llm_calls"),
        max_tool_calls=integer_value(data, "max_tool_calls"),
        deadline_seconds=integer_value(data, "deadline_seconds"),
        provider_timeout_seconds=integer_value(data, "provider_timeout_seconds"),
        tool_timeout_seconds=integer_value(data, "tool_timeout_seconds"),
        confirmation_lease_seconds=integer_value(data, "confirmation_lease_seconds"),
        max_retries=integer_value(data, "max_retries", 0),
        max_concurrency=integer_value(data, "max_concurrency"),
        fingerprint=hashlib.sha256(canonical.encode()).hexdigest(),
    )
    if config.chunk_overlap >= config.chunk_chars:
        raise ConfigError("chunk_overlap must be smaller than chunk_chars")
    if config.chunk_chars > 2048 or config.embedding_dimensions > 16000:
        raise ConfigError("chunk_chars must be <= 2048 and embedding_dimensions <= 16000")
    if config.embedding_batch_size > 16:
        raise ConfigError("embedding_batch_size must be <= 16 for bounded provider responses")
    if config.top_k > 100 or config.rag_context_tokens < 64:
        raise ConfigError("top_k must be <= 100 and rag_context_tokens >= 64")
    if not 64 <= config.memory_context_tokens or config.memory_top_k > 100:
        raise ConfigError("memory_context_tokens must be >= 64 and memory_top_k <= 100")
    if config.memory_max_facts > 1000:
        raise ConfigError("memory_max_facts must be <= 1000 for bounded memory indexing")
    if (
        config.rag_context_tokens + config.memory_context_tokens
        > config.max_input_tokens - config.max_output_tokens
    ):
        raise ConfigError("Reserve input space outside RAG and memory for the agent")
    if config.provider_timeout_seconds > config.deadline_seconds:
        raise ConfigError("provider_timeout_seconds must not exceed deadline_seconds")
    if config.query_rewrite and config.rewrite_prompt is None:
        raise ConfigError("query_rewrite requires a versioned rewrite_prompt")
    if config.reasoning_effort not in {"none", "low", "medium", "high", "xhigh"}:
        raise ConfigError("Configure a supported reasoning_effort")
    if config.model and config.agent_prompt is None:
        raise ConfigError("A configured model requires a versioned agent_prompt")
    if config.tool_timeout_seconds > config.deadline_seconds:
        raise ConfigError("tool_timeout_seconds must not exceed deadline_seconds")
    if config.confirmation_lease_seconds <= config.tool_timeout_seconds * (config.max_retries + 1):
        raise ConfigError("confirmation lease must exceed the configured HTTP retry window")
    return config
