import os
from urllib.parse import quote

from fastapi import HTTPException
from pydantic import ValidationError

from nimbusdesk.contracts import (
    Account,
    Principal,
    ServiceCatalog,
    ServiceStatus,
    Ticket,
    TicketBody,
)
from nimbusdesk.observability.tracing import annotate, trace_headers, traced
from nimbusdesk.platform.config import Config
from nimbusdesk.platform.http_client import TransportError, request_json
from nimbusdesk.platform.security import confirmation_mac


class DomainClient:
    def __init__(self, config: Config) -> None:
        self.timeout = config.tool_timeout_seconds
        self.url = os.environ.get("DOMAIN_URL", "http://domain-api:8080").rstrip("/")

    @traced("domain.http")
    def request(
        self,
        method: str,
        path: str,
        token: str,
        body: object | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> object:
        annotate({"method": method, "operation": path.split("/")[2]})
        status, payload = request_json(
            self.url + path,
            method,
            {"Authorization": "Bearer " + token, **(headers or {}), **trace_headers()},
            body,
            self.timeout if timeout is None else min(self.timeout, timeout),
        )
        annotate({"http_status": status})
        if status >= 500:
            raise TransportError("Domain service unavailable; retry the same operation")
        if status >= 400:
            messages = {
                401: "Invalid bearer token",
                403: "Action not permitted",
                404: "Requested data unavailable",
                409: "Operation conflicts with stored state; refresh the proposal",
                422: "Invalid operation arguments",
            }
            raise HTTPException(
                status if status in messages else 502, messages.get(status, "Domain request failed")
            )
        return payload

    def identity(self, token: str) -> Principal:
        try:
            return Principal.model_validate(self.request("GET", "/v1/identity", token))
        except ValidationError as error:
            raise TransportError("Invalid identity response from domain service") from error

    def service_status(self, token: str, service_id: str) -> ServiceStatus:
        try:
            return ServiceStatus.model_validate(
                self.request("GET", "/v1/services/" + quote(service_id, safe="") + "/status", token)
            )
        except ValidationError as error:
            raise TransportError("Invalid service response from domain service") from error

    def account(self, token: str) -> Account:
        return Account.model_validate(self.request("GET", "/v1/account", token))

    def ticket(self, token: str, ticket_id: str) -> Ticket:
        return Ticket.model_validate(
            self.request("GET", "/v1/tickets/" + quote(ticket_id, safe=""), token)
        )

    def catalog(self, token: str) -> ServiceCatalog:
        return ServiceCatalog.model_validate(self.request("GET", "/v1/services", token))

    def create_ticket(
        self,
        token: str,
        principal: Principal,
        proposal_id: str,
        version: int,
        body: TicketBody,
        key: str,
        *,
        timeout: float | None = None,
    ) -> Ticket:
        payload = self.request(
            "POST",
            "/v1/tickets",
            token,
            body.model_dump(),
            {
                "Idempotency-Key": key,
                "X-Proposal-ID": proposal_id,
                "X-Proposal-Version": str(version),
                "X-Confirmation-MAC": confirmation_mac(principal, proposal_id, version, body, key),
            },
            timeout=timeout,
        )
        try:
            ticket = Ticket.model_validate(payload)
        except ValidationError as error:
            raise TransportError("Invalid ticket response from domain service") from error
        actual = TicketBody.model_validate(ticket.model_dump(include=set(TicketBody.model_fields)))
        if (
            actual != body
            or ticket.user_id != principal.user_id
            or ticket.tenant_id != principal.tenant_id
        ):
            raise TransportError("Ticket response differs from the confirmed operation")
        return ticket
