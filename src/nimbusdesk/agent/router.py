import asyncio
import json
import queue
import threading
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import JsonValue, TypeAdapter

from nimbusdesk.agent import store
from nimbusdesk.agent.contracts import MessageBody, StoredRequest
from nimbusdesk.agent.graph import run
from nimbusdesk.agent.runtime import RunContext
from nimbusdesk.agent.tools import NoArguments
from nimbusdesk.contracts import Confirmation
from nimbusdesk.domain.client import DomainClient
from nimbusdesk.domain.proposals import confirm, owned_proposal
from nimbusdesk.observability.tracing import TraceContext, current_trace, use_trace
from nimbusdesk.platform.config import Config
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.embeddings import Embeddings
from nimbusdesk.platform.security import bearer, namespace

Key = Annotated[str, Header(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9._:-]+$")]


def public_request(saved: StoredRequest) -> dict[str, JsonValue]:
    return TypeAdapter(dict[str, JsonValue]).validate_python(saved.model_dump(exclude={"body"}))


def start_response(
    request: Request, ctx: RunContext, thread_id: str, resume: bool = False
) -> StreamingResponse:
    worker = threading.Thread(target=run, args=(ctx, thread_id, resume), daemon=True)
    worker.start()
    threading.Thread(target=ctx.monitor, daemon=True).start()

    async def stream() -> AsyncIterator[str]:
        try:
            while True:
                if await request.is_disconnected():
                    ctx.stop("client_disconnected", "Client disconnected")
                    ctx.finish(
                        "cancelled",
                        {"code": "client_disconnected", "message": "Client disconnected"},
                    )
                    break
                if ctx.remaining() <= 0 and not ctx.finished.is_set():
                    ctx.stop("deadline_exceeded", "Request deadline exceeded", "error")
                    ctx.finish(
                        "error",
                        {"code": "deadline_exceeded", "message": "Request deadline exceeded"},
                    )
                try:
                    event = await asyncio.to_thread(ctx.events.get, True, 0.2)
                    yield (
                        "id: "
                        + str(event["seq"])
                        + "\nevent: "
                        + str(event["event"])
                        + "\ndata: "
                        + json.dumps(event["data"], ensure_ascii=False)
                        + "\n\n"
                    )
                except queue.Empty:
                    saved = await asyncio.to_thread(
                        store.get_request, ctx.principal, ctx.request_id
                    )
                    if saved.state != "running" and not ctx.finished.is_set():
                        ctx.stop("request_not_running", "Request is no longer running")
                    if ctx.finished.is_set():
                        yield (
                            "event: terminal\ndata: "
                            + json.dumps(public_request(saved), ensure_ascii=False)
                            + "\n\n"
                        )
                        break
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            ctx.stop("client_disconnected", "Client disconnected")
            await asyncio.to_thread(
                ctx.finish,
                "cancelled",
                {"code": "client_disconnected", "message": "Client disconnected"},
            )
            raise
        finally:
            if not ctx.finished.is_set():
                ctx.stop("client_disconnected", "Client disconnected")
                await asyncio.to_thread(
                    ctx.finish,
                    "cancelled",
                    {"code": "client_disconnected", "message": "Client disconnected"},
                )

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Request-ID": ctx.request_id,
        },
    )


def agent_router(client: DomainClient, embeddings: Embeddings, config: Config) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/dialogs", status_code=201)
    async def post_dialog(
        body: NoArguments = NoArguments(), authorization: Annotated[str | None, Header()] = None
    ) -> dict[str, str]:
        principal = await asyncio.to_thread(client.identity, bearer(authorization))
        return await asyncio.to_thread(store.create_dialog, principal)

    @router.get("/v1/dialogs/{dialog_id}/messages")
    async def get_messages(
        dialog_id: str,
        authorization: Annotated[str | None, Header()] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
        after: Annotated[int, Query(ge=0)] = 0,
    ) -> dict[str, JsonValue]:
        principal = await asyncio.to_thread(client.identity, bearer(authorization))
        messages = await asyncio.to_thread(store.history, principal, dialog_id, limit, after)
        return {
            "messages": [
                {key: value for key, value in message.items() if key != "bindings"}
                for message in messages
            ]
        }

    @router.get("/v1/requests/{request_id}")
    async def get_request(
        request_id: str, authorization: Annotated[str | None, Header()] = None
    ) -> dict[str, JsonValue]:
        principal = await asyncio.to_thread(client.identity, bearer(authorization))
        return public_request(await asyncio.to_thread(store.get_request, principal, request_id))

    @router.post("/v1/requests/{request_id}/cancel")
    async def cancel_request(
        request_id: str, authorization: Annotated[str | None, Header()] = None
    ) -> dict[str, JsonValue]:
        principal = await asyncio.to_thread(client.identity, bearer(authorization))
        await asyncio.to_thread(store.get_request, principal, request_id)
        with connect() as connection:
            row = connection.execute(
                "SELECT root_span_id FROM agent.requests WHERE namespace=%s AND request_id=%s",
                (namespace(), request_id),
            ).fetchone()
        parent = current_trace()
        target = parent
        if row is not None and isinstance(row[0], str):
            target = TraceContext(
                request_id, row[0], "agent", 0, {}, parent.secrets if parent else ()
            )
        with use_trace(target):
            await asyncio.to_thread(
                store.finish,
                request_id,
                "cancelled",
                {"code": "cancelled_by_user", "message": "Request cancelled by its owner"},
                {},
            )
        return public_request(await asyncio.to_thread(store.get_request, principal, request_id))

    @router.post("/v1/dialogs/{dialog_id}/messages", response_model=None)
    async def post_message(
        dialog_id: str,
        body: MessageBody,
        request: Request,
        idempotency_key: Key,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:
        token = bearer(authorization)
        principal = await asyncio.to_thread(client.identity, token)
        payload = TypeAdapter(dict[str, JsonValue]).validate_python(body.model_dump())
        saved, lease = await asyncio.to_thread(
            store.admit, principal, dialog_id, idempotency_key, payload, "message", config
        )
        if lease is None:
            return JSONResponse(public_request(saved))
        ctx = RunContext(lease, principal, token, config, client, embeddings)
        return start_response(request, ctx, saved.request_id)

    @router.post("/v1/proposals/{proposal_id}/confirm", response_model=None)
    async def post_confirmation(
        proposal_id: str,
        body: Confirmation,
        request: Request,
        idempotency_key: Annotated[str | None, Header(max_length=256)] = None,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:
        token = bearer(authorization)
        principal = await asyncio.to_thread(client.identity, token)
        proposal = await asyncio.to_thread(owned_proposal, principal, proposal_id)
        with connect() as connection:
            link = connection.execute(
                "SELECT request_id,dialog_id,resume_request_id FROM agent.proposal_links "
                "WHERE namespace=%s AND proposal_id=%s",
                (namespace(), proposal_id),
            ).fetchone()
        if link is None:
            value = await asyncio.to_thread(
                confirm, client, principal, token, proposal_id, body, config
            )
            return JSONResponse(value.model_dump())
        if (
            proposal.status == "superseded"
            or proposal.version != body.version
            or proposal.body_hash != body.body_hash
        ):
            raise HTTPException(409, "Confirmation does not match the current proposal")
        original_id, dialog_id, resume_id = link
        if not isinstance(original_id, str) or not isinstance(dialog_id, str):
            raise HTTPException(503, "Proposal execution link is unavailable")
        original = await asyncio.to_thread(store.get_request, principal, original_id)
        if original.state != "completed":
            raise HTTPException(
                409, "Proposal request is incomplete or its graph configuration changed"
            )
        if isinstance(resume_id, str):
            previous = await asyncio.to_thread(store.get_request, principal, resume_id)
            if previous.state == "completed":
                return JSONResponse(public_request(previous))
            if previous.state == "running":
                raise HTTPException(409, {"code": "already_running", "request_id": resume_id})
        if original.config_fingerprint != config.fingerprint:
            raise HTTPException(409, "Proposal graph configuration changed; prepare a new proposal")
        if not idempotency_key:
            raise HTTPException(422, "Idempotency-Key is required for dialog confirmation")
        payload = TypeAdapter(dict[str, JsonValue]).validate_python(
            {"proposal_id": proposal_id, **body.model_dump()}
        )
        saved, lease = await asyncio.to_thread(
            store.admit, principal, dialog_id, idempotency_key, payload, "confirm", config
        )
        if lease is None:
            return JSONResponse(public_request(saved))
        ctx = RunContext(lease, principal, token, config, client, embeddings, body, proposal_id)
        return start_response(request, ctx, original_id, True)

    return router
