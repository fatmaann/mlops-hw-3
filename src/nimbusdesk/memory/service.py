import secrets
import time
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Response
from psycopg.types.json import Jsonb

from nimbusdesk.contracts import (
    Contract,
    MemoryFact,
    MemoryText,
    MemoryUpdate,
    MemoryVersion,
    Principal,
    SearchQuery,
)
from nimbusdesk.domain.client import DomainClient
from nimbusdesk.memory.store import (
    STORED,
    StoredMemory,
    created_fact,
    creation_guard,
    delete_fact,
    memory_pipeline,
    memory_state,
    owned_fact,
    owner_parameters,
    store_vector,
    text_hash,
)
from nimbusdesk.observability.privacy import safe_snapshot
from nimbusdesk.observability.tracing import current_trace, export_trace
from nimbusdesk.platform.config import Config
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.embeddings import Embeddings, vector_literal
from nimbusdesk.platform.security import bearer, canonical, namespace


class MemoryHit(MemoryFact):
    score: float


class MemorySearchResult(Contract):
    trace_id: str
    snapshot_id: str
    pipeline_id: str
    facts: list[MemoryHit]
    context: str
    context_utf8_bytes: int
    token_upper_bound: int
    token_budget: int
    budget_method: Literal["utf8_bytes_upper_bound"] = "utf8_bytes_upper_bound"
    trust: Literal["untrusted_user_memory"] = "untrusted_user_memory"
    trace_exported: bool


ELIGIBLE = """
FROM agent.memory_vectors v JOIN agent.memory_facts f
ON f.namespace=v.namespace AND f.memory_id=v.memory_id AND f.version=v.version
WHERE f.namespace=%s AND f.user_id=%s AND f.tenant_id=%s AND NOT f.deleted
AND v.content_hash=f.content_hash AND v.pipeline_id=%s
"""


def memory_candidates(
    principal: Principal, pipeline_id: str, vector: list[float], limit: int
) -> list[MemoryHit]:
    with connect() as connection:
        rows = connection.execute(
            "SELECT "
            + STORED
            + ",1-(v.embedding <=> %s::vector) "
            + ELIGIBLE
            + " ORDER BY v.embedding <=> %s::vector,f.memory_id LIMIT %s",
            (
                vector_literal(vector),
                *owner_parameters(principal),
                pipeline_id,
                vector_literal(vector),
                limit,
            ),
        ).fetchall()
    return [
        MemoryHit(**StoredMemory.model_validate(row[0]).public().model_dump(), score=float(row[1]))
        for row in rows
        if isinstance(row[1], (int, float))
    ]


def recheck_memory(
    principal: Principal,
    pipeline_id: str,
    found: list[MemoryHit],
    exclusions: list[dict[str, object]] | None = None,
) -> list[MemoryHit]:
    if not found:
        return []
    with connect() as connection:
        rows = connection.execute(
            "SELECT " + STORED + ELIGIBLE + " AND f.memory_id=ANY(%s)",
            (*owner_parameters(principal), pipeline_id, [fact.memory_id for fact in found]),
        ).fetchall()
    current: dict[str, MemoryFact] = {}
    for row in rows:
        fact = StoredMemory.model_validate(row[0])
        current[fact.memory_id] = fact.public()
    accepted: list[MemoryHit] = []
    for hit in found:
        if current.get(hit.memory_id) == MemoryFact.model_validate(
            hit.model_dump(exclude={"score"})
        ):
            accepted.append(hit)
        elif exclusions is not None:
            try:
                latest = owned_fact(principal, hit.memory_id)
                reason = (
                    "deleted"
                    if latest.deleted
                    else "version_changed"
                    if latest.version != hit.version
                    else "content_or_vector_changed"
                )
            except HTTPException:
                reason = "not_accessible"
            exclusions.append(
                {"memory_id": hit.memory_id, "version": hit.version, "reason": reason}
            )
    return accepted


def memory_context(facts: list[MemoryHit]) -> str:
    return canonical(
        {
            "type": "untrusted_user_memory",
            "authority": "personal_assertion",
            "facts": [fact.model_dump() for fact in facts],
        }
    ).decode()


def bounded_memory(facts: list[MemoryHit], budget: int) -> tuple[list[MemoryHit], str, int]:
    selected: list[MemoryHit] = []
    for fact in facts:
        if len(memory_context([*selected, fact]).encode()) <= budget:
            selected.append(fact)
    context = memory_context(selected)
    if len(context.encode()) > budget:
        return [], "", 0
    return selected, context, len(context.encode())


def search_memory(
    query: SearchQuery, token: str, client: DomainClient, embeddings: Embeddings, config: Config
) -> MemorySearchResult:
    principal = client.identity(token)
    pipeline_id = memory_pipeline(embeddings)
    count, pending = memory_state(principal, pipeline_id)
    if pending:
        raise HTTPException(503, "Memory index incomplete or incompatible; run reindex-memory")
    snapshot_id = secrets.token_hex(16)
    current = current_trace()
    trace_id = current.trace_id if current else snapshot_id
    started_ns = time.time_ns()
    found: list[MemoryHit] = []
    if count:
        vector = embeddings.embed([query.query], "memory_query", snapshot_id)[0]
        if client.identity(token) != principal:
            raise HTTPException(409, "Identity changed during memory search; retry")
        found = memory_candidates(principal, pipeline_id, vector, config.memory_top_k)
    if client.identity(token) != principal:
        raise HTTPException(409, "Identity changed during memory search; retry")
    exclusions: list[dict[str, object]] = []
    checked = recheck_memory(principal, pipeline_id, found, exclusions)
    selected, context, used = bounded_memory(checked, config.memory_context_tokens)
    selected_ids = {fact.memory_id for fact in selected}
    metadata: dict[str, object] = {
        "request_trace_id": trace_id,
        "duration_ms": (time.time_ns() - started_ns) / 1e6,
        "snapshot_ref": "agent.memory_retrieval_events:" + snapshot_id,
        "pipeline_id": pipeline_id,
        "config_fingerprint": config.fingerprint,
        "filters": {
            "namespace": namespace(),
            "user_id": principal.user_id,
            "tenant_id": principal.tenant_id,
            "deleted": False,
            "version": "current",
        },
        "candidates": [
            {"memory_id": f.memory_id, "version": f.version, "score": f.score} for f in checked
        ],
        "selected": [f.memory_id for f in selected],
        "dropped": [
            {"memory_id": f.memory_id, "reason": "context_budget"}
            for f in checked
            if f.memory_id not in selected_ids
        ],
        "recheck_removed": len(found) - len(checked),
        "recheck_exclusions": exclusions,
        "context_utf8_bytes": used,
        "token_upper_bound": used,
        "token_budget": config.memory_context_tokens,
        "budget_method": "utf8_bytes_upper_bound",
        "trust": "untrusted_user_memory",
    }
    with connect() as connection:
        connection.execute(
            "INSERT INTO agent.memory_retrieval_events "
            "(trace_id,namespace,user_id,tenant_id,payload) "
            "VALUES (%s,%s,%s,%s,%s)",
            (
                snapshot_id,
                namespace(),
                principal.user_id,
                principal.tenant_id,
                Jsonb(safe_snapshot({**metadata, "query": query.query, "context": context})),
            ),
        )
    return MemorySearchResult(
        trace_id=trace_id,
        snapshot_id=snapshot_id,
        pipeline_id=pipeline_id,
        facts=selected,
        context=context,
        context_utf8_bytes=used,
        token_upper_bound=used,
        token_budget=config.memory_context_tokens,
        trace_exported=export_trace(
            trace_id,
            started_ns,
            metadata,
            "memory.search",
            "nimbusdesk.memory.service",
            "memory.retrieval",
        ),
    )


def memory_router(client: DomainClient, embeddings: Embeddings, config: Config) -> APIRouter:
    router = APIRouter(prefix="/v1/memories")

    @router.post("", status_code=201)
    def save_memory(
        body: MemoryText,
        response: Response,
        idempotency_key: Annotated[
            str, Header(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9._:-]+$")
        ],
        authorization: Annotated[str | None, Header()] = None,
    ) -> MemoryFact:
        token = bearer(authorization)
        principal = client.identity(token)
        content_hash = text_hash(body.text)
        with creation_guard(principal):
            existing = created_fact(principal, idempotency_key)
            if existing:
                if existing.creation_body_hash != content_hash:
                    raise HTTPException(
                        409, "Idempotency key already belongs to another memory fact body"
                    )
                response.status_code = 200
                return existing.public()
            if memory_state(principal, memory_pipeline(embeddings))[0] >= config.memory_max_facts:
                raise HTTPException(
                    409, "Memory fact limit reached; delete unused facts before saving"
                )
            memory_id = uuid.uuid4().hex
            vector = embeddings.embed([body.text], "memory_index", memory_id)[0]
            if client.identity(token) != principal:
                raise HTTPException(
                    409, "Identity changed during memory save; retry with the same key"
                )
            with connect() as connection:
                connection.execute(
                    "INSERT INTO agent.memory_facts "
                    "(namespace,memory_id,user_id,tenant_id,version,text,content_hash,"
                    "creation_key_hash,creation_body_hash) "
                    "VALUES (%s,%s,%s,%s,1,%s,%s,%s,%s)",
                    (
                        namespace(),
                        memory_id,
                        principal.user_id,
                        principal.tenant_id,
                        body.text,
                        content_hash,
                        text_hash(idempotency_key),
                        content_hash,
                    ),
                )
                store_vector(
                    connection, memory_id, 1, content_hash, memory_pipeline(embeddings), vector
                )
            return MemoryFact(memory_id=memory_id, version=1, text=body.text, deleted=False)

    @router.post("/search")
    def post_search(
        query: SearchQuery, authorization: Annotated[str | None, Header()] = None
    ) -> MemorySearchResult:
        return search_memory(query, bearer(authorization), client, embeddings, config)

    @router.get("/{memory_id}")
    def get_memory(
        memory_id: str, authorization: Annotated[str | None, Header()] = None
    ) -> MemoryFact:
        return owned_fact(client.identity(bearer(authorization)), memory_id).public()

    @router.patch("/{memory_id}")
    def update_memory(
        memory_id: str, body: MemoryUpdate, authorization: Annotated[str | None, Header()] = None
    ) -> MemoryFact:
        token = bearer(authorization)
        principal = client.identity(token)
        original = owned_fact(principal, memory_id)
        if original.deleted or original.version != body.version:
            raise HTTPException(409, "Memory version changed or was deleted; refresh the fact")
        vector = embeddings.embed([body.text], "memory_index", uuid.uuid4().hex)[0]
        if client.identity(token) != principal:
            raise HTTPException(409, "Identity changed during memory update; refresh the fact")
        content_hash = text_hash(body.text)
        with connect() as connection:
            row = connection.execute(
                "UPDATE agent.memory_facts f SET "
                "version=version+1,text=%s,content_hash=%s,updated_at=now() "
                "WHERE f.namespace=%s AND f.user_id=%s AND f.tenant_id=%s AND f.memory_id=%s "
                "AND f.version=%s AND NOT f.deleted RETURNING " + STORED,
                (body.text, content_hash, *owner_parameters(principal), memory_id, body.version),
            ).fetchone()
            if row is None:
                raise HTTPException(409, "Memory version changed or was deleted; refresh the fact")
            updated = StoredMemory.model_validate(row[0])
            store_vector(
                connection,
                memory_id,
                updated.version,
                content_hash,
                memory_pipeline(embeddings),
                vector,
            )
        return updated.public()

    @router.delete("/{memory_id}")
    def remove_memory(
        memory_id: str, body: MemoryVersion, authorization: Annotated[str | None, Header()] = None
    ) -> MemoryFact:
        return delete_fact(client.identity(bearer(authorization)), memory_id, body.version)

    return router
