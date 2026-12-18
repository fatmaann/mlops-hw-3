import json
from pathlib import Path

from fastapi import HTTPException
from pydantic import JsonValue, TypeAdapter, ValidationError

from nimbusdesk.agent import store
from nimbusdesk.agent.contracts import AgentHalt, AgentState
from nimbusdesk.agent.runtime import RunContext
from nimbusdesk.agent.tools import definitions, domain_read
from nimbusdesk.contracts import SearchQuery
from nimbusdesk.knowledge.retrieval import Source, recheck
from nimbusdesk.memory.service import MemoryHit, recheck_memory, search_memory
from nimbusdesk.memory.store import memory_pipeline
from nimbusdesk.observability.tracing import annotate, traced
from nimbusdesk.platform.http_client import TransportError
from nimbusdesk.platform.security import canonical


def valid_bindings(ctx: RunContext, bindings: dict[str, JsonValue]) -> bool:
    ctx.check()
    try:
        if bindings.get("identity") != ctx.principal.model_dump():
            return False
        memory = TypeAdapter(list[MemoryHit]).validate_python(bindings.get("memory", []))
        if len(recheck_memory(ctx.principal, memory_pipeline(ctx.embeddings), memory)) != len(
            memory
        ):
            return False
        sources = TypeAdapter(list[Source]).validate_python(bindings.get("knowledge", []))
        if sources:
            index = bindings.get("knowledge_index")
            if not isinstance(index, str) or len(recheck(ctx.principal, index, sources)) != len(
                sources
            ):
                return False
        domain = bindings.get("domain", [])
        if not isinstance(domain, list):
            return False
        for item in domain:
            ctx.check()
            if ctx.authority_checks >= ctx.config.max_context_checks:
                raise AgentHalt("context_check_budget", "Context validation limit exceeded")
            ctx.authority_checks += 1
            if not isinstance(item, dict):
                return False
            name = item.get("name")
            if not isinstance(name, str):
                return False
            arguments = TypeAdapter(dict[str, JsonValue]).validate_python(item.get("arguments"))
            if store.digest(domain_read(ctx, name, arguments)) != item.get("digest"):
                return False
        return True
    except (ValidationError, ValueError, HTTPException, TransportError):
        return False


@traced("context.build")
def model_payload(ctx: RunContext, state: AgentState) -> dict[str, JsonValue]:
    ctx.authority_checks = 0
    ctx.context_exclusions = []
    ctx.fresh_identity()
    if ctx.model_calls and not valid_bindings(ctx, ctx.bindings):
        raise AgentHalt(
            "context_changed", "A source, memory or permission changed; start a new request"
        )
    message = ctx.lease.request.body.get("text")
    if not isinstance(message, str):
        raise AgentHalt("invalid_request", "Message text is unavailable")
    if not ctx.model_calls:
        memory = search_memory(
            SearchQuery(query=message[:2048]),
            ctx.token,
            ctx.client,
            ctx.embeddings,
            ctx.config,
        )
        ctx.memory_context = memory.context
        ctx.bindings = {
            "identity": TypeAdapter(JsonValue).validate_python(ctx.principal.model_dump()),
            "memory": TypeAdapter(JsonValue).validate_python(
                [fact.model_dump() for fact in memory.facts]
            ),
            "knowledge": [],
            "domain": [],
        }
    rows = store.history(
        ctx.principal, ctx.dialog_id, limit=ctx.config.history_max_messages, recent=True
    )
    grouped: dict[str, list[dict[str, JsonValue]]] = {}
    for row in rows:
        key = row.get("request_id")
        if isinstance(key, str) and row.get("request_state") == "completed":
            grouped.setdefault(key, []).append(row)
    selected: list[dict[str, JsonValue]] = []
    used = 0
    for request_id, turn in reversed(list(grouped.items())):
        ctx.check()
        texts = [{"role": row["role"], "content": row["text"]} for row in turn]
        size = len(canonical(texts))
        if used + size > ctx.config.history_context_tokens:
            ctx.context_exclusions.append({"request_id": request_id, "reason": "history_budget"})
            continue
        assistant = next((row for row in turn if row.get("role") == "assistant"), None)
        bindings = None if assistant is None else assistant.get("bindings")
        domain = bindings.get("domain", []) if isinstance(bindings, dict) else []
        if (
            isinstance(domain, list)
            and ctx.authority_checks + len(domain) > ctx.config.max_context_checks
        ):
            ctx.context_exclusions.append(
                {"request_id": request_id, "reason": "context_check_budget"}
            )
            continue
        if not isinstance(bindings, dict) or not valid_bindings(ctx, bindings):
            ctx.context_exclusions.append(
                {"request_id": request_id, "reason": "source_or_identity_changed"}
            )
            continue
        selected = texts + selected
        used += size
    catalog = ctx.client.catalog(ctx.token)
    prompt = Path(ctx.config.agent_prompt or "").read_text(encoding="utf-8")
    context = {
        "type": "trusted_runtime_context",
        "identity": ctx.principal.model_dump(),
        "service_catalog": catalog.model_dump(),
    }
    inputs: list[dict[str, JsonValue]] = [
        {"role": "developer", "content": canonical(context).decode()},
        *selected,
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "CURRENT_USER_MESSAGE\n" + message},
                {
                    "type": "input_text",
                    "text": "QUOTED_UNTRUSTED_CONTEXT_JSON\n"
                    + canonical(
                        {
                            "source": "personal_memory",
                            "authority": "personal_assertion",
                            "data": json.loads(ctx.memory_context)
                            if ctx.memory_context
                            else {"facts": []},
                        }
                    ).decode(),
                },
            ],
        },
        *state.protocol,
    ]
    annotate({"history_messages": len(selected), "exclusions": ctx.context_exclusions})
    ctx.bindings["exclusions"] = TypeAdapter(JsonValue).validate_python(ctx.context_exclusions)
    return TypeAdapter(dict[str, JsonValue]).validate_python(
        {
            "model": ctx.config.model,
            "instructions": prompt,
            "input": inputs,
            "tools": definitions(catalog.service_ids),
            "parallel_tool_calls": False,
            "store": False,
            "stream": True,
            "include": ["reasoning.encrypted_content"],
            "max_output_tokens": ctx.config.max_output_tokens,
            "reasoning": {"effort": ctx.config.reasoning_effort},
        }
    )
