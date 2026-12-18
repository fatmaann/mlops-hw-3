import asyncio
import json
import os
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse

from nimbusdesk.app import create_app


def create_fault_app():
    app = create_app()
    state = {"mode": "normal", "path": "", "count": 0}

    @app.post("/__test_fault")
    async def configure(request: Request):
        value = await request.json()
        state.update(mode=value["mode"], path=value.get("path", "/v1/account"), count=0)
        return state

    @app.get("/__test_fault")
    async def inspect_fault():
        return state

    @app.middleware("http")
    async def fault(request: Request, call_next):
        mode = state["mode"]
        if request.url.path == state["path"] and mode in ("unavailable", "timeout"):
            state["count"] += 1
            if mode == "timeout":
                await asyncio.sleep(7)
            return JSONResponse({"error": "Controlled unavailable domain read"}, status_code=503)
        response = await call_next(request)
        if (
            request.url.path == "/v1/tickets"
            and request.method == "POST"
            and response.status_code in (200, 201)
            and mode in ("lost_write", "crash_write")
        ):
            state["mode"] = "normal"
            Path("/proof/domain-fault-" + mode + ".json").write_text(
                json.dumps({"phase": "after-real-domain-commit", "mode": mode})
            )
            if mode == "crash_write":
                os._exit(23)
            raise RuntimeError("Controlled connection loss after a committed domain write")
        return response

    return app
