import time
import uuid
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException
from psycopg import Connection
from psycopg.types.json import Jsonb

from nimbusdesk.agent.dialog_lock import lock_dialog
from nimbusdesk.contracts import (
    Confirmation,
    Principal,
    Proposal,
    ProposalUpdate,
    Ticket,
    TicketBody,
)
from nimbusdesk.domain.client import DomainClient
from nimbusdesk.platform.config import Config
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import TransportError
from nimbusdesk.platform.security import bearer, body_hash, namespace


class StoredProposal(Proposal):
    namespace: str
    user_id: str
    tenant_id: str
    idempotency_key: str
    fence: int
    lease_until: str | None

    def public(self) -> Proposal:
        return Proposal(
            proposal_id=self.proposal_id,
            version=self.version,
            body=self.body,
            body_hash=self.body_hash,
            status=self.status,
            ticket=self.ticket,
        )


def lock_proposal_dialog(
    connection: Connection[tuple[object, ...]], principal: Principal, proposal_id: str
) -> None:
    row = connection.execute(
        "SELECT l.dialog_id FROM agent.proposal_links l JOIN agent.proposals p "
        "USING (namespace,proposal_id) WHERE l.namespace=%s AND l.proposal_id=%s "
        "AND p.user_id=%s AND p.tenant_id=%s LIMIT 1",
        (namespace(), proposal_id, principal.user_id, principal.tenant_id),
    ).fetchone()
    if row is not None and isinstance(row[0], str):
        lock_dialog(connection, row[0])


def owned_proposal(principal: Principal, proposal_id: str) -> StoredProposal:
    with connect() as connection:
        row = connection.execute(
            "SELECT to_jsonb(p) FROM agent.proposals p WHERE namespace = %s AND proposal_id = %s "
            "AND user_id = %s AND tenant_id = %s ORDER BY version DESC LIMIT 1",
            (namespace(), proposal_id, principal.user_id, principal.tenant_id),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Proposal unavailable")
    return StoredProposal.model_validate(row[0])


def prepare(
    principal: Principal,
    body: TicketBody,
    proposal_id: str | None = None,
    link: tuple[str, str, str] | None = None,
) -> Proposal:
    proposal_id = proposal_id or str(uuid.uuid4())
    with connect() as connection:
        if link is not None:
            request_id, dialog_id, _ = link
            lock_dialog(connection, dialog_id)
            active = connection.execute(
                "SELECT 1 FROM agent.requests WHERE namespace=%s AND request_id=%s "
                "AND dialog_id=%s AND user_id=%s AND tenant_id=%s AND operation='message' "
                "AND state='running' AND deadline_at>clock_timestamp()",
                (namespace(), request_id, dialog_id, principal.user_id, principal.tenant_id),
            ).fetchone()
            if active is None:
                raise HTTPException(409, "Proposal request ended; prepare a new proposal")
        row = connection.execute(
            "INSERT INTO agent.proposals AS p "
            "(namespace, proposal_id, user_id, tenant_id, version, "
            "body, body_hash, status, idempotency_key) VALUES (%s, %s, %s, %s, 1, %s, %s, "
            "'awaiting_confirmation', %s) ON CONFLICT (namespace,proposal_id,version) DO "
            "NOTHING RETURNING to_jsonb(p)",
            (
                namespace(),
                proposal_id,
                principal.user_id,
                principal.tenant_id,
                Jsonb(body.model_dump()),
                body_hash(body),
                str(uuid.uuid4()),
            ),
        ).fetchone()
        if row is None:
            row = connection.execute(
                "SELECT to_jsonb(p) FROM agent.proposals p WHERE namespace=%s AND proposal_id=%s "
                "AND user_id=%s AND tenant_id=%s ORDER BY version DESC LIMIT 1",
                (namespace(), proposal_id, principal.user_id, principal.tenant_id),
            ).fetchone()
        if row is None:
            raise HTTPException(409, "Proposal key is unavailable")
        previous = StoredProposal.model_validate(row[0])
        if previous.body_hash != body_hash(body):
            raise HTTPException(409, "Proposal key already belongs to a different body")
        if link is not None:
            connection.execute(
                "INSERT INTO agent.proposal_links "
                "(namespace,proposal_id,request_id,dialog_id,tool_call_id) "
                "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (namespace(), proposal_id, *link),
            )
            current = connection.execute(
                "SELECT request_id,dialog_id,tool_call_id FROM agent.proposal_links "
                "WHERE namespace=%s AND proposal_id=%s",
                (namespace(), proposal_id),
            ).fetchone()
            if current != link:
                raise HTTPException(409, "Proposal execution binding changed")
    return previous.public()


def revise(principal: Principal, proposal_id: str, update: ProposalUpdate) -> Proposal:
    with connect() as connection:
        lock_proposal_dialog(connection, principal, proposal_id)
        row = connection.execute(
            "SELECT to_jsonb(p) FROM agent.proposals p WHERE namespace = %s AND proposal_id = %s "
            "AND version = %s AND user_id = %s AND tenant_id = %s FOR UPDATE",
            (namespace(), proposal_id, update.version, principal.user_id, principal.tenant_id),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Proposal unavailable")
        previous = StoredProposal.model_validate(row[0])
        if previous.status != "awaiting_confirmation" or previous.body_hash != update.body_hash:
            raise HTTPException(
                409, "Proposal changed or confirmation started; fetch its current version"
            )
        connection.execute(
            "UPDATE agent.proposals SET status = 'superseded' "
            "WHERE namespace = %s AND proposal_id = %s AND version = %s",
            (namespace(), proposal_id, previous.version),
        )
        saved = connection.execute(
            "INSERT INTO agent.proposals AS p "
            "(namespace, proposal_id, user_id, tenant_id, version, "
            "body, body_hash, status, idempotency_key) VALUES (%s, %s, %s, %s, %s, %s, %s, "
            "'awaiting_confirmation', %s) RETURNING to_jsonb(p)",
            (
                namespace(),
                proposal_id,
                principal.user_id,
                principal.tenant_id,
                previous.version + 1,
                Jsonb(update.body.model_dump()),
                body_hash(update.body),
                str(uuid.uuid4()),
            ),
        ).fetchone()
    if saved is None:
        raise HTTPException(503, "Proposal update unavailable; fetch its current version")
    return StoredProposal.model_validate(saved[0]).public()


def claim(
    principal: Principal, proposal_id: str, confirmation: Confirmation, config: Config
) -> StoredProposal:
    with connect() as connection:
        lock_proposal_dialog(connection, principal, proposal_id)
        row = connection.execute(
            "SELECT to_jsonb(p), COALESCE(lease_until > now(), false) FROM agent.proposals p "
            "WHERE namespace = %s AND proposal_id = %s AND version = %s "
            "AND user_id = %s AND tenant_id = %s FOR UPDATE",
            (
                namespace(),
                proposal_id,
                confirmation.version,
                principal.user_id,
                principal.tenant_id,
            ),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "Proposal unavailable")
        proposal = StoredProposal.model_validate(row[0])
        if proposal.body_hash != confirmation.body_hash or proposal.status == "superseded":
            raise HTTPException(409, "Confirmation does not match the current proposal")
        if proposal.status == "created":
            return proposal
        if proposal.status == "confirming" and row[1] is True:
            raise HTTPException(409, "Confirmation is already running; retry this version later")
        reserved = connection.execute(
            "UPDATE agent.proposals AS p SET status = 'confirming', fence = fence + 1, "
            "lease_until = now() + %s * interval '1 second' "
            "WHERE namespace = %s AND proposal_id = %s AND version = %s RETURNING to_jsonb(p)",
            (config.confirmation_lease_seconds, namespace(), proposal_id, proposal.version),
        ).fetchone()
    if reserved is None:
        raise HTTPException(503, "Cannot reserve confirmation; retry the same version")
    return StoredProposal.model_validate(reserved[0])


def finish(proposal: StoredProposal, ticket: Ticket) -> Proposal:
    with connect() as connection:
        row = connection.execute(
            "UPDATE agent.proposals AS p SET status = 'created', ticket = %s, lease_until = NULL "
            "WHERE namespace = %s AND proposal_id = %s AND version = %s AND fence = %s "
            "AND status = 'confirming' RETURNING to_jsonb(p)",
            (
                Jsonb(ticket.model_dump()),
                proposal.namespace,
                proposal.proposal_id,
                proposal.version,
                proposal.fence,
            ),
        ).fetchone()
    if row is None:
        raise HTTPException(409, "Confirmation ownership changed; fetch the current proposal")
    return StoredProposal.model_validate(row[0]).public()


def confirm(
    client: DomainClient,
    principal: Principal,
    token: str,
    proposal_id: str,
    confirmation: Confirmation,
    config: Config,
    check: Callable[[], None] | None = None,
    remaining: Callable[[], float] | None = None,
) -> Proposal:
    proposal = claim(principal, proposal_id, confirmation, config)
    if proposal.status == "created":
        return proposal.public()
    deadline = time.monotonic() + config.deadline_seconds
    try:
        for attempt in range(config.max_retries + 1):
            try:
                if check:
                    check()
                time_left = min(
                    deadline - time.monotonic(),
                    remaining() if remaining else config.deadline_seconds,
                )
                if time_left <= 0:
                    raise HTTPException(503, "Confirmation deadline reached; retry this version")
                ticket = client.create_ticket(
                    token,
                    principal,
                    proposal_id,
                    proposal.version,
                    proposal.body,
                    proposal.idempotency_key,
                    timeout=time_left,
                )
                return finish(proposal, ticket)
            except TransportError:
                if attempt == config.max_retries or time.monotonic() >= deadline:
                    raise HTTPException(
                        503, "Write result is uncertain; retry confirmation of this version"
                    ) from None
        raise HTTPException(503, "Confirmation unavailable; retry the same version")
    finally:
        with connect() as connection:
            connection.execute(
                "UPDATE agent.proposals SET lease_until = now() "
                "WHERE namespace = %s AND proposal_id = %s "
                "AND version = %s AND fence = %s AND status = 'confirming'",
                (proposal.namespace, proposal.proposal_id, proposal.version, proposal.fence),
            )


def proposal_router(client: DomainClient, config: Config) -> APIRouter:
    router = APIRouter(prefix="/v1/proposals")

    @router.post("", status_code=201)
    def post_proposal(
        body: TicketBody, authorization: Annotated[str | None, Header()] = None
    ) -> Proposal:
        token = bearer(authorization)
        principal = client.identity(token)
        client.service_status(token, body.service_id)
        return prepare(principal, body)

    @router.get("/{proposal_id}")
    def get_proposal(
        proposal_id: str, authorization: Annotated[str | None, Header()] = None
    ) -> Proposal:
        return owned_proposal(client.identity(bearer(authorization)), proposal_id).public()

    @router.patch("/{proposal_id}")
    def patch_proposal(
        proposal_id: str,
        update: ProposalUpdate,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Proposal:
        token = bearer(authorization)
        principal = client.identity(token)
        client.service_status(token, update.body.service_id)
        return revise(principal, proposal_id, update)

    return router
