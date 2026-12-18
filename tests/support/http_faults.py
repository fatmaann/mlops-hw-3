import json
import os
import threading
from pathlib import Path

from fastapi import FastAPI

from nimbusdesk.app import create_app
from nimbusdesk.contracts import Principal, Ticket, TicketBody
from nimbusdesk.domain.client import DomainClient
from nimbusdesk.platform.config import load_config
from nimbusdesk.platform.http_client import TransportError


class LostResponseClient(DomainClient):
    def __init__(self) -> None:
        super().__init__(load_config(Path(os.environ["CONFIG_FILE"])))
        self.lock = threading.Lock()
        self.lost = False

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
        ticket = super().create_ticket(
            token, principal, proposal_id, version, body, key, timeout=timeout
        )
        with self.lock:
            if not self.lost:
                self.lost = True
                Path("/tmp/response-discarded").write_text(
                    json.dumps(
                        {
                            "phase": "after-real-domain-response",
                            "ticket_id": ticket.ticket_id,
                        }
                    )
                )
                raise TransportError("Test transport discarded a committed response")
        return ticket


class CrashAfterCommitClient(DomainClient):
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
        super().create_ticket(token, principal, proposal_id, version, body, key, timeout=timeout)
        print("Test worker exited after real domain commit", flush=True)
        os._exit(23)


def create_lost_app() -> FastAPI:
    return create_app(LostResponseClient())


def create_crash_app() -> FastAPI:
    config = load_config(Path(os.environ["CONFIG_FILE"]))
    return create_app(CrashAfterCommitClient(config))
