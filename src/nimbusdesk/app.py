import os
from pathlib import Path
from urllib.request import urlopen

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from nimbusdesk.agent.router import agent_router
from nimbusdesk.domain.api import domain_router
from nimbusdesk.domain.client import DomainClient
from nimbusdesk.domain.proposals import proposal_router
from nimbusdesk.knowledge.retrieval import configured_index, rag_router
from nimbusdesk.memory.service import memory_router
from nimbusdesk.observability.middleware import TraceMiddleware
from nimbusdesk.platform.config import ConfigError, load_config
from nimbusdesk.platform.database import database_health
from nimbusdesk.platform.embeddings import EmbeddingError, Embeddings
from nimbusdesk.platform.http_client import TransportError
from nimbusdesk.platform.security import auth_hashes, namespace


def create_app(domain_client: DomainClient | None = None) -> FastAPI:
    config = load_config(Path(os.environ.get("CONFIG_FILE", "configs/baseline.json")))
    service = os.environ.get("SERVICE", "agent")
    if service not in {"agent", "domain"}:
        raise ConfigError("SERVICE must be agent or domain")
    app = FastAPI(title=f"NimbusDesk {service}", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TraceMiddleware, service=service, fingerprint=config.fingerprint)
    namespace()
    if len(os.environ.get("CONFIRMATION_SECRET", "")) < 32:
        raise ConfigError("Run make configure and load .env.auth before starting services")
    if service == "domain":
        auth_hashes()
        app.include_router(domain_router())
    else:
        client = domain_client or DomainClient(config)
        embeddings = Embeddings(config)
        app.include_router(proposal_router(client, config))
        app.include_router(rag_router(client, embeddings, config))
        app.include_router(memory_router(client, embeddings, config))
        app.include_router(agent_router(client, embeddings, config))

    @app.exception_handler(EmbeddingError)
    async def embeddings_unavailable(request: Request, error: EmbeddingError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(error)})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {"loc": issue["loc"], "type": issue["type"], "msg": issue["msg"]}
                    for issue in error.errors()
                ]
            },
        )

    @app.exception_handler(psycopg.Error)
    async def database_unavailable(request: Request, error: psycopg.Error) -> JSONResponse:
        return JSONResponse(
            status_code=503, content={"detail": "Database unavailable; retry the same operation"}
        )

    @app.exception_handler(TransportError)
    async def domain_unavailable(request: Request, error: TransportError) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": "Domain service unavailable; retry the same operation"},
        )

    @app.exception_handler(ValidationError)
    async def invalid_response(request: Request, error: ValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=502, content={"detail": "Stored or upstream response violates its contract"}
        )

    @app.get("/health")
    def health() -> JSONResponse:
        dependencies: dict[str, object] = {}
        ready = True
        try:
            dependencies["database"] = database_health(service)
        except (psycopg.Error, ConfigError):
            ready = False
            dependencies["database"] = {
                "status": "unavailable",
                "action": "Check database health, .env and migrations",
            }
        if service == "agent":
            for name, variable, endpoint in (
                ("domain", "DOMAIN_URL", "/health"),
                ("jaeger_query", "JAEGER_URL", "/api/v3/services"),
                ("jaeger_collector", "JAEGER_HEALTH_URL", "/status"),
            ):
                try:
                    with urlopen(os.environ[variable] + endpoint, timeout=3) as response:
                        response.read(1024)
                    dependencies[name] = {"status": "available"}
                except (KeyError, OSError, ValueError):
                    ready = False
                    dependencies[name] = {
                        "status": "unavailable",
                        "action": f"Check {name} service and its URL",
                    }
        llm = (
            "not_configured"
            if not config.model or not os.environ.get("OPENAI_API_KEY")
            else "not_checked"
        )
        knowledge: dict[str, object] = {"status": "not_applicable"}
        if service == "agent" and ready:
            try:
                knowledge = {"status": "indexed", "index_id": configured_index(Embeddings(config))}
            except HTTPException:
                knowledge = {"status": "not_indexed_or_incompatible", "action": "Run make index"}
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "status": "available" if ready else "unavailable",
                "service": service,
                "config_version": config.version,
                "config_fingerprint": config.fingerprint,
                "dependencies": dependencies,
                "knowledge": knowledge,
                "embeddings": {
                    "status": "not_checked"
                    if service == "agent" and os.environ.get("OPENAI_API_KEY")
                    else "not_configured",
                    "model": config.embedding_model,
                    "reason": "Health does not make paid provider requests",
                },
                "llm": {"status": llm, "reason": "Live LLM checks belong to the integration stage"},
            },
        )

    return app
