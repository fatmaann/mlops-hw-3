import json
import time
import uuid

from fastapi import HTTPException
from psycopg.types.json import Jsonb
from pydantic import Field, JsonValue, TypeAdapter, ValidationError

from nimbusdesk.agent.contracts import AgentHalt, ToolCall
from nimbusdesk.agent.runtime import RunContext
from nimbusdesk.agent.store import digest
from nimbusdesk.contracts import Contract, SearchQuery, TicketBody
from nimbusdesk.domain.proposals import prepare
from nimbusdesk.knowledge.retrieval import search
from nimbusdesk.observability.privacy import safe_snapshot
from nimbusdesk.observability.tracing import annotate, traced
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import TransportError
from nimbusdesk.platform.security import namespace


class NoArguments(Contract):
    pass


class ServiceArguments(Contract):
    service_id: str = Field(min_length=1, max_length=256)


class TicketArguments(Contract):
    ticket_id: str = Field(min_length=1, max_length=256)


SCHEMAS: dict[str, type[Contract]] = {
    "search_knowledge": SearchQuery,
    "get_account": NoArguments,
    "get_service_status": ServiceArguments,
    "get_ticket": TicketArguments,
    "create_ticket": TicketBody,
}
DESCRIPTIONS = {
    "search_knowledge": (
        "Search current accessible NimbusDesk documents for policies and procedures. "
        "Read text and cite document_id/version. Scores are not proof."
    ),
    "get_account": "Read the authenticated organisation's current plan, usage, quota and region.",
    "get_service_status": "Check current status for an ID from the server catalog.",
    "get_ticket": "Read a ticket only if the authenticated user currently has access.",
    "create_ticket": (
        "Prepare a ticket proposal without writing a ticket. "
        "The user must separately confirm its exact ID/version/hash through the API."
    ),
}


def definitions(service_ids: list[str]) -> list[dict[str, JsonValue]]:
    result = []
    adapter = TypeAdapter(dict[str, JsonValue])
    for name, model in SCHEMAS.items():
        schema = model.model_json_schema()
        if name in {"get_service_status", "create_ticket"}:
            properties = schema.get("properties")
            if (
                isinstance(properties, dict)
                and isinstance(properties.get("service_id"), dict)
                and service_ids
            ):
                properties["service_id"]["enum"] = service_ids
        result.append(
            adapter.validate_python(
                {
                    "type": "function",
                    "name": name,
                    "description": DESCRIPTIONS[name],
                    "parameters": schema,
                    "strict": True,
                }
            )
        )
    return result


def domain_read(
    ctx: RunContext, name: str, arguments: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    if name == "get_account":
        value = ctx.client.account(ctx.token).model_dump()
    elif name == "get_service_status":
        value = ctx.client.service_status(
            ctx.token, ServiceArguments.model_validate(arguments).service_id
        ).model_dump()
    elif name == "get_ticket":
        value = ctx.client.ticket(
            ctx.token, TicketArguments.model_validate(arguments).ticket_id
        ).model_dump()
    else:
        raise AgentHalt("unknown_tool", "Unregistered domain operation")
    return TypeAdapter(dict[str, JsonValue]).validate_python(value)


@traced("tool.execute")
def execute(ctx: RunContext, call: ToolCall) -> dict[str, JsonValue]:
    annotate({"tool": call.name, "call_id": call.call_id})
    ctx.fresh_identity()
    if ctx.tool_calls >= ctx.config.max_tool_calls:
        raise AgentHalt("tool_call_limit", "Tool call limit reached")
    ctx.tool_calls += 1
    started = time.monotonic()
    arguments: dict[str, JsonValue] = {}
    result: dict[str, JsonValue]
    outcome = "error"
    try:
        arguments = TypeAdapter(dict[str, JsonValue]).validate_python(json.loads(call.arguments))
        model = SCHEMAS.get(call.name)
        if model is None:
            result = {"ok": False, "code": "unknown_tool", "message": "Tool is not registered"}
        else:
            model.model_validate(arguments)
            signature = digest([call.name, arguments])
            ctx.repeated[signature] = ctx.repeated.get(signature, 0) + 1
            if ctx.repeated[signature] > ctx.config.max_repeated_tool_calls:
                raise AgentHalt("repeated_tool_limit", "Repeated tool call limit reached")
            ctx.push("tool", {"phase": "started", "name": call.name, "call_id": call.call_id})
            if call.name == "search_knowledge":
                found = search(
                    SearchQuery.model_validate(arguments),
                    ctx.token,
                    ctx.client,
                    ctx.embeddings,
                    ctx.config,
                )
                source_data = [source.model_dump() for source in found.sources]
                result = TypeAdapter(dict[str, JsonValue]).validate_python(
                    {
                        "ok": True,
                        "context": found.context,
                        "evidence": found.evidence,
                        "sources": [
                            source.model_dump(exclude={"text"}) for source in found.sources
                        ],
                    }
                )
                knowledge = ctx.bindings.setdefault("knowledge", [])
                ctx.bindings["knowledge_index"] = found.index_id
                if isinstance(knowledge, list):
                    knowledge.extend(TypeAdapter(list[JsonValue]).validate_python(source_data))
            elif call.name == "create_ticket":
                body = TicketBody.model_validate(arguments)
                ctx.client.service_status(ctx.token, body.service_id)
                proposal_id = uuid.uuid5(uuid.UUID(ctx.request_id), call.call_id).hex
                ctx.check()
                proposal = prepare(
                    ctx.principal, body, proposal_id, (ctx.request_id, ctx.dialog_id, call.call_id)
                )
                result = TypeAdapter(dict[str, JsonValue]).validate_python(
                    {"ok": True, "proposal": proposal.model_dump(), "requires_confirmation": True}
                )
            else:
                data = domain_read(ctx, call.name, arguments)
                result = {"ok": True, "data": data}
                domain = ctx.bindings.setdefault("domain", [])
                if isinstance(domain, list):
                    domain.append(
                        {"name": call.name, "arguments": arguments, "digest": digest(data)}
                    )
            outcome = "success"
    except (ValidationError, ValueError):
        result = {
            "ok": False,
            "code": "invalid_arguments",
            "message": "Tool arguments violate its schema",
        }
    except HTTPException as error:
        result = {
            "ok": False,
            "code": "domain_rejected",
            "status": error.status_code,
            "message": "Requested data or action is unavailable",
        }
    except TransportError:
        result = {
            "ok": False,
            "code": "dependency_unavailable",
            "message": "Domain check failed; no replacement fact is available",
        }
    finally:
        duration = (time.monotonic() - started) * 1000
    with connect() as connection:
        connection.execute(
            "INSERT INTO agent.tool_calls (namespace,request_id,call_id,name,arguments,"
            "result,outcome,duration_ms) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (
                namespace(),
                ctx.request_id,
                call.call_id,
                call.name,
                Jsonb(safe_snapshot(arguments, (ctx.token,))),
                Jsonb(safe_snapshot(result, (ctx.token,))),
                outcome,
                duration,
            ),
        )
    ctx.push(
        "tool",
        {
            "phase": "finished",
            "name": call.name,
            "call_id": call.call_id,
            "ok": result.get("ok", False),
        },
    )
    annotate({"outcome": outcome})
    return result
