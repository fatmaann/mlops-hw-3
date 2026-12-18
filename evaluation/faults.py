import json
import os
from pathlib import Path

from starlette.types import Message, Receive, Scope, Send

from nimbusdesk.app import create_app
from nimbusdesk.memory import service
from nimbusdesk.memory.service import MemoryHit


class DomainFault:
    def __init__(self) -> None:
        self.app = create_app()
        self.armed = True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def intercepted(message: Message) -> None:
            if (
                self.armed
                and scope.get("method") == "POST"
                and scope.get("path") == "/v1/tickets"
                and message["type"] == "http.response.start"
                and message["status"] in (200, 201)
            ):
                self.armed = False
                if os.environ["EVAL_DOMAIN_FAULT"] == "crash_domain_after_commit":
                    os._exit(23)
                await send(message)
                raise RuntimeError("Controlled connection loss after a committed domain write")
            await send(message)

        await self.app(scope, receive, intercepted)


def create_domain_app() -> DomainFault:
    return DomainFault()


def create_stale_app():
    original = service.memory_candidates

    def candidates(*args, **kwargs):
        path = Path(os.environ["EVAL_STALE_FILE"])
        if path.exists():
            return [MemoryHit.model_validate(json.loads(path.read_text()))]
        return original(*args, **kwargs)

    service.memory_candidates = candidates
    return create_app()
