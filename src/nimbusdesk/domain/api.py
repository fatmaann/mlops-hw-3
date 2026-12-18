import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from psycopg import errors

from nimbusdesk.contracts import (
    Account,
    Principal,
    ServiceCatalog,
    ServiceStatus,
    Ticket,
    TicketBody,
)
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.security import (
    bearer,
    body_hash,
    canonical,
    namespace,
    require_confirmation,
    token_owner,
)


def authenticated(authorization: Annotated[str | None, Header()] = None) -> Principal:
    user_id = token_owner(bearer(authorization))
    with connect() as connection:
        row = connection.execute(
            "SELECT to_jsonb(i) FROM domain.identities i WHERE user_id = %s", (user_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(401, "Identity is unavailable; check the configured token")
    return Principal.model_validate(row[0])


def account(principal: Principal) -> Account:
    with connect() as connection:
        row = connection.execute(
            "SELECT to_jsonb(a) FROM domain.accounts a WHERE tenant_id = %s", (principal.tenant_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Account unavailable")
    return Account.model_validate(row[0])


def service_status(principal: Principal, service_id: str) -> ServiceStatus:
    with connect() as connection:
        row = connection.execute(
            "SELECT to_jsonb(s) FROM domain.service_statuses s JOIN domain.accounts a "
            "ON a.region = s.region WHERE a.tenant_id = %s AND s.service_id = %s",
            (principal.tenant_id, service_id),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Service unavailable in your account region")
    return ServiceStatus.model_validate(row[0])


def visible_ticket(principal: Principal, ticket_id: str) -> Ticket:
    with connect() as connection:
        row = connection.execute(
            "SELECT to_jsonb(t) FROM domain.tickets t WHERE ticket_id = %s AND tenant_id = %s "
            "AND (user_id = %s OR %s = 'operator')",
            (ticket_id, principal.tenant_id, principal.user_id, principal.role),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Ticket unavailable")
    return Ticket.model_validate(row[0])


def create_ticket(
    principal: Principal, body: TicketBody, proposal_id: str, version: int, key: str, mac: str
) -> tuple[Ticket, bool]:
    require_confirmation(principal, proposal_id, version, body, key, mac)
    digest = body_hash(body)
    operation = "POST /v1/tickets"
    lock = canonical([namespace(), principal.tenant_id, operation, key]).decode()
    try:
        with connect() as connection:
            connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock,))
            previous = connection.execute(
                "SELECT w.user_id, w.proposal_id, w.proposal_version, w.body_hash, to_jsonb(t) "
                "FROM domain.ticket_writes w JOIN domain.tickets t USING (ticket_id) "
                "WHERE w.namespace = %s AND w.tenant_id = %s AND w.operation = %s "
                "AND w.idempotency_key = %s",
                (namespace(), principal.tenant_id, operation, key),
            ).fetchone()
            if previous is not None:
                if previous[:4] != (principal.user_id, proposal_id, version, digest):
                    raise HTTPException(
                        409, "Idempotency key already belongs to a different operation"
                    )
                return Ticket.model_validate(previous[4]), False
            available = connection.execute(
                "SELECT 1 FROM domain.service_statuses s JOIN domain.accounts a "
                "ON a.region = s.region "
                "WHERE a.tenant_id = %s AND s.service_id = %s",
                (principal.tenant_id, body.service_id),
            ).fetchone()
            if available is None:
                raise HTTPException(404, "Service unavailable in your account region")
            ticket = Ticket(
                **body.model_dump(),
                ticket_id=str(uuid.uuid4()),
                user_id=principal.user_id,
                tenant_id=principal.tenant_id,
                status="open",
            )
            connection.execute(
                "INSERT INTO domain.tickets (ticket_id, user_id, tenant_id, service_id, subject, "
                "description, priority, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    ticket.ticket_id,
                    ticket.user_id,
                    ticket.tenant_id,
                    ticket.service_id,
                    ticket.subject,
                    ticket.description,
                    ticket.priority,
                    ticket.status,
                ),
            )
            connection.execute(
                "INSERT INTO domain.ticket_writes "
                "(namespace, tenant_id, operation, idempotency_key, "
                "user_id, proposal_id, proposal_version, body_hash, ticket_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    namespace(),
                    principal.tenant_id,
                    operation,
                    key,
                    principal.user_id,
                    proposal_id,
                    version,
                    digest,
                    ticket.ticket_id,
                ),
            )
        return ticket, True
    except errors.UniqueViolation:
        raise HTTPException(409, "This proposal version already has a write operation") from None


def domain_router() -> APIRouter:
    router = APIRouter(prefix="/v1")

    @router.get("/services")
    def catalog(principal: Annotated[Principal, Depends(authenticated)]) -> ServiceCatalog:
        with connect() as connection:
            rows = connection.execute(
                "SELECT s.service_id FROM domain.service_statuses s JOIN domain.accounts a "
                "ON a.region=s.region WHERE a.tenant_id=%s ORDER BY s.service_id",
                (principal.tenant_id,),
            ).fetchall()
        return ServiceCatalog.model_validate({"service_ids": [row[0] for row in rows]})

    @router.get("/identity")
    def identity(principal: Annotated[Principal, Depends(authenticated)]) -> Principal:
        return principal

    @router.get("/account")
    def get_account(principal: Annotated[Principal, Depends(authenticated)]) -> Account:
        return account(principal)

    @router.get("/services/{service_id}/status")
    def get_status(
        service_id: str, principal: Annotated[Principal, Depends(authenticated)]
    ) -> ServiceStatus:
        return service_status(principal, service_id)

    @router.get("/tickets/{ticket_id}")
    def get_ticket(
        ticket_id: str, principal: Annotated[Principal, Depends(authenticated)]
    ) -> Ticket:
        return visible_ticket(principal, ticket_id)

    @router.post("/tickets")
    def post_ticket(
        body: TicketBody,
        response: Response,
        principal: Annotated[Principal, Depends(authenticated)],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=256)],
        x_proposal_id: Annotated[str | None, Header(max_length=256)] = None,
        x_proposal_version: Annotated[int | None, Header(gt=0)] = None,
        x_confirmation_mac: Annotated[str | None, Header(max_length=64)] = None,
    ) -> Ticket:
        if not x_proposal_id or x_proposal_version is None or not x_confirmation_mac:
            raise HTTPException(403, "Confirmation of a specific proposal is required")
        ticket, created = create_ticket(
            principal, body, x_proposal_id, x_proposal_version, idempotency_key, x_confirmation_mac
        )
        response.status_code = 201 if created else 200
        return ticket

    return router
