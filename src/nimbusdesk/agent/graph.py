from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt
from pydantic import JsonValue, TypeAdapter

from nimbusdesk.agent.checkpoints import checkpoint_connection
from nimbusdesk.agent.context import model_payload
from nimbusdesk.agent.contracts import AgentHalt, AgentState, ToolCall
from nimbusdesk.agent.provider import model_call, response_text
from nimbusdesk.agent.runtime import RunContext
from nimbusdesk.agent.tools import execute
from nimbusdesk.contracts import Proposal
from nimbusdesk.domain.proposals import confirm, owned_proposal
from nimbusdesk.observability.tracing import traced, use_trace
from nimbusdesk.platform.security import canonical


def model_node(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, object]:
    ctx = runtime.context
    ctx.push("status", {"phase": "model"})
    response = model_call(ctx, model_payload(ctx, state))
    calls = []
    previous = {
        item.get("call_id") for item in state.protocol if item.get("type") == "function_call"
    }
    for item in response.output:
        kind = item.get("type")
        if kind == "function_call":
            call = ToolCall.model_validate(
                {key: item.get(key) for key in ("type", "call_id", "name", "arguments")}
            )
            if call.call_id in previous:
                raise AgentHalt("invalid_tool_protocol", "Provider reused a function call ID")
            previous.add(call.call_id)
            calls.append(call)
        elif kind not in {"message", "reasoning"}:
            raise AgentHalt(
                "invalid_tool_protocol", "Provider returned an unregistered output type"
            )
    answer = response_text(response)
    if not calls and not answer.strip():
        raise AgentHalt("empty_response", "Model returned no user text or tool calls")
    return {"protocol": [*state.protocol, *response.output], "calls": calls, "answer": answer}


def tool_node(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, object]:
    ctx = runtime.context
    protocol = list(state.protocol)
    proposal: Proposal | None = None
    pending: str | None = None
    for call in state.calls:
        result = execute(ctx, call)
        value = result.get("proposal")
        if call.name == "create_ticket" and result.get("ok") is True and isinstance(value, dict):
            if proposal is not None:
                raise AgentHalt(
                    "multiple_writes", "Only one proposal can await confirmation in a request"
                )
            proposal = Proposal.model_validate(value)
            pending = call.call_id
            ctx.push(
                "proposal", TypeAdapter(dict[str, JsonValue]).validate_python(proposal.model_dump())
            )
        else:
            protocol.append(
                {
                    "type": "function_call_output",
                    "call_id": call.call_id,
                    "output": canonical(result).decode(),
                }
            )
    return {
        "protocol": protocol,
        "proposal": proposal,
        "pending_call_id": pending,
        "waiting": proposal is not None,
        "calls": [],
    }


def await_confirmation(state: AgentState, runtime: Runtime[RunContext]) -> dict[str, object]:
    ctx = runtime.context
    if state.proposal is None or state.pending_call_id is None:
        raise AgentHalt("checkpoint_invalid", "Confirmation checkpoint is incomplete")
    interrupt({"proposal_id": state.proposal.proposal_id})
    ctx.fresh_identity()
    if ctx.approval is None or ctx.proposal_id != state.proposal.proposal_id:
        raise AgentHalt("confirmation_required", "A separate exact confirmation is required")
    proposal = confirm(
        ctx.client,
        ctx.principal,
        ctx.token,
        ctx.proposal_id,
        ctx.approval,
        ctx.config,
        ctx.check,
        ctx.remaining,
    )
    if proposal.ticket is None:
        raise AgentHalt("write_unconfirmed", "Confirmed ticket result is unavailable")
    result = TypeAdapter(dict[str, JsonValue]).validate_python(
        {"ok": True, "ticket": proposal.ticket.model_dump(), "proposal_version": proposal.version}
    )
    ctx.delta(canonical(result).decode())
    ctx.bindings = {
        "identity": TypeAdapter(JsonValue).validate_python(ctx.principal.model_dump()),
        "memory": [],
        "knowledge": [],
        "domain": [],
    }
    return {
        "protocol": [
            *state.protocol,
            {
                "type": "function_call_output",
                "call_id": state.pending_call_id,
                "output": canonical(result).decode(),
            },
        ],
        "waiting": False,
        "proposal": proposal,
        "answer": ctx.text,
    }


def compile_graph(
    saver: PostgresSaver,
) -> CompiledStateGraph[AgentState, RunContext, AgentState, AgentState]:
    builder = StateGraph(AgentState, context_schema=RunContext)
    builder.add_node("model", model_node)
    builder.add_node("tools", tool_node)
    builder.add_node("await_confirmation", await_confirmation)
    builder.add_edge(START, "model")
    builder.add_conditional_edges("model", lambda state: "tools" if state.calls else END)
    builder.add_conditional_edges(
        "tools", lambda state: "await_confirmation" if state.waiting else "model"
    )
    builder.add_edge("await_confirmation", END)
    return builder.compile(checkpointer=saver)


def run(ctx: RunContext, thread_id: str, resume: bool = False) -> None:
    with use_trace(ctx.trace):
        execute_graph(ctx, thread_id, resume)


@traced("agent.run")
def execute_graph(ctx: RunContext, thread_id: str, resume: bool = False) -> None:
    try:
        ctx.push("meta", {"request_id": ctx.request_id, "dialog_id": ctx.dialog_id})
        with checkpoint_connection() as connection:
            graph = compile_graph(PostgresSaver(connection))
            configuration: RunnableConfig = {
                "configurable": {"thread_id": thread_id},
                "recursion_limit": ctx.config.max_llm_calls * 3 + 8,
            }
            previous = graph.get_state(configuration) if resume else None
            if previous is not None and not previous.next:
                proposal = owned_proposal(ctx.principal, ctx.proposal_id or "")
                if (
                    proposal.ticket is None
                    or ctx.approval is None
                    or proposal.version != ctx.approval.version
                    or proposal.body_hash != ctx.approval.body_hash
                ):
                    raise AgentHalt(
                        "checkpoint_unavailable", "Confirmation checkpoint is unavailable"
                    )
                ctx.delta(canonical({"ok": True, "ticket": proposal.ticket.model_dump()}).decode())
            else:
                graph.invoke(
                    Command(resume=True) if resume else AgentState(),
                    configuration,
                    context=ctx,
                    durability="sync",
                )
            raw: object = graph.get_state(configuration).values
            state = AgentState.model_validate(raw)
        ctx.check()
        if state.waiting and state.proposal:
            ctx.delta(
                "\n"
                + canonical(
                    {
                        "proposal": state.proposal.model_dump(),
                        "confirmation": "Separate confirmation API required",
                    }
                ).decode()
            )
        result: dict[str, JsonValue] = {
            "model_calls": ctx.model_calls,
            "tool_calls": ctx.tool_calls,
            "proposal": None
            if state.proposal is None
            else TypeAdapter(JsonValue).validate_python(state.proposal.model_dump()),
        }
        ctx.finish("completed", result)
    except AgentHalt as error:
        ctx.finish(
            error.state,
            {
                "code": error.code,
                "message": str(error),
                "model_calls": ctx.model_calls,
                "tool_calls": ctx.tool_calls,
            },
        )
    except Exception as error:
        ctx.finish(
            "error",
            {
                "code": "execution_failed",
                "message": "Execution failed; inspect the request trace and retry with a new key",
                "error_type": type(error).__name__,
            },
        )
    finally:
        if ctx.closer:
            ctx.closer()
        ctx.lease.close()
        ctx.finished.set()
