import secrets
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException
from psycopg.types.json import Jsonb

from nimbusdesk.contracts import Contract, KnowledgeDocument, Principal, SearchQuery
from nimbusdesk.domain.client import DomainClient
from nimbusdesk.knowledge.index import digest, source_hash
from nimbusdesk.observability.privacy import safe_snapshot
from nimbusdesk.observability.tracing import current_trace, export_trace
from nimbusdesk.platform.config import Config
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.embeddings import Embeddings, vector_literal
from nimbusdesk.platform.security import bearer, canonical


class Source(Contract):
    document_id: str
    version: int
    chunk_id: str
    title: str
    text: str
    score: float
    start_char: int
    end_char: int


class SearchResult(Contract):
    trace_id: str
    snapshot_id: str
    index_id: str
    sources: list[Source]
    context: str
    token_upper_bound: int
    context_utf8_bytes: int
    token_budget: int
    budget_method: Literal["utf8_bytes_upper_bound"] = "utf8_bytes_upper_bound"
    evidence: Literal["requires_review", "no_sources"]
    trust: Literal["untrusted_knowledge"] = "untrusted_knowledge"
    trace_exported: bool


ELIGIBLE = """
FROM rag.chunks c
JOIN rag.index_versions i ON i.index_id=c.index_id
JOIN rag.documents d ON d.document_id=c.document_id AND d.version=c.version
WHERE i.active AND i.index_id=%s AND d.status='current'
AND c.scope=d.scope AND c.tenant_id IS NOT DISTINCT FROM d.tenant_id
AND (d.scope='public' OR (d.tenant_id=%s AND
     (d.scope='tenant' OR (d.scope='operator' AND %s='operator'))))
"""

DOCUMENT_JSON = """
jsonb_build_object('document_id',d.document_id,'version',d.version,'title',d.title,
'text',d.text,'scope',d.scope,'tenant_id',d.tenant_id,'status',d.status,'source_kind',d.source_kind)
"""


def configured_index(embeddings: Embeddings) -> str:
    with connect() as connection:
        row = connection.execute(
            "SELECT index_id,pipeline_id FROM rag.index_versions WHERE active"
        ).fetchone()
    if row is None or row[1] != digest(embeddings.settings()) or not isinstance(row[0], str):
        raise HTTPException(503, "Knowledge index unavailable or incompatible; run make index")
    return row[0]


def candidates(
    principal: Principal, index_id: str, vector: list[float], limit: int
) -> list[Source]:
    with connect() as connection:
        rows = connection.execute(
            "SELECT c.chunk_id,1-(c.embedding <=> %s::vector),c.start_char,c.end_char,c.text,"
            "c.source_hash,"
            + DOCUMENT_JSON
            + ELIGIBLE
            + " ORDER BY c.embedding <=> %s::vector,d.document_id,d.version,c.ordinal LIMIT %s",
            (
                vector_literal(vector),
                index_id,
                principal.tenant_id,
                principal.role,
                vector_literal(vector),
                limit,
            ),
        ).fetchall()
    result = []
    for row in rows:
        document = KnowledgeDocument.model_validate(row[6])
        if row[5] != source_hash(document):
            continue
        result.append(
            Source.model_validate(
                {
                    "chunk_id": row[0],
                    "score": row[1],
                    "start_char": row[2],
                    "end_char": row[3],
                    "text": row[4],
                    "document_id": document.document_id,
                    "version": document.version,
                    "title": document.title,
                }
            )
        )
        source = result[-1]
        if source.text != document.text[source.start_char : source.end_char]:
            result.pop()
    return result


def recheck(principal: Principal, index_id: str, found: list[Source]) -> list[Source]:
    if not found:
        return []
    with connect() as connection:
        rows = connection.execute(
            "SELECT c.chunk_id,c.source_hash,"
            + DOCUMENT_JSON
            + ELIGIBLE
            + " AND c.chunk_id=ANY(%s)",
            (index_id, principal.tenant_id, principal.role, [source.chunk_id for source in found]),
        ).fetchall()
    allowed = {
        row[0] for row in rows if row[1] == source_hash(KnowledgeDocument.model_validate(row[2]))
    }
    return [source for source in found if source.chunk_id in allowed]


def context_json(sources: list[Source]) -> str:
    return canonical(
        {
            "type": "untrusted_knowledge",
            "sources": [source.model_dump() for source in sources],
        }
    ).decode()


def bounded_context(sources: list[Source], budget: int) -> tuple[list[Source], str, int]:
    selected: list[Source] = []
    for source in sources:
        if len(context_json([*selected, source]).encode()) <= budget:
            selected.append(source)
    context = context_json(selected)
    if len(context.encode()) > budget:
        return [], "", 0
    return selected, context, len(context.encode())


def search(
    query: SearchQuery, token: str, client: DomainClient, embeddings: Embeddings, config: Config
) -> SearchResult:
    principal = client.identity(token)
    index_id = configured_index(embeddings)
    snapshot_id = secrets.token_hex(16)
    current = current_trace()
    trace_id = current.trace_id if current else snapshot_id
    started_ns = time.time_ns()
    vector = embeddings.embed([query.query], "query", snapshot_id)[0]
    principal = client.identity(token)
    found = candidates(principal, index_id, vector, config.top_k)
    if client.identity(token) != principal:
        raise HTTPException(409, "Identity changed during search; retry with current permissions")
    checked = recheck(principal, index_id, found)
    selected, context, upper_bound = bounded_context(checked, config.rag_context_tokens)
    selected_ids = {source.chunk_id for source in selected}
    payload: dict[str, object] = {
        "query": query.query,
        "request_trace_id": trace_id,
        "snapshot_ref": "agent.retrieval_events:" + snapshot_id,
        "duration_ms": (time.time_ns() - started_ns) / 1e6,
        "index_id": index_id,
        "config_fingerprint": config.fingerprint,
        "filters": {
            "status": "current",
            "tenant_id": principal.tenant_id,
            "role": principal.role,
            "scope": "public OR same tenant; operator only for same tenant operator",
        },
        "candidates": [source.model_dump() for source in checked],
        "selected": [source.chunk_id for source in selected],
        "context": context,
        "dropped": [
            {"chunk_id": source.chunk_id, "reason": "context_budget"}
            for source in checked
            if source.chunk_id not in selected_ids
        ],
        "recheck_removed": len(found) - len(checked),
        "token_upper_bound": upper_bound,
        "token_budget": config.rag_context_tokens,
        "context_utf8_bytes": upper_bound,
        "budget_method": "utf8_bytes_upper_bound",
        "trust": "untrusted_knowledge",
        "answerability": "not_assessed",
        "suspicion_assessment": "not_implemented",
    }
    with connect() as connection:
        connection.execute(
            "INSERT INTO agent.retrieval_events (trace_id,user_id,tenant_id,payload) "
            "VALUES (%s,%s,%s,%s)",
            (snapshot_id, principal.user_id, principal.tenant_id, Jsonb(safe_snapshot(payload))),
        )
    return SearchResult(
        trace_id=trace_id,
        snapshot_id=snapshot_id,
        index_id=index_id,
        sources=selected,
        context=context,
        token_upper_bound=upper_bound,
        context_utf8_bytes=upper_bound,
        token_budget=config.rag_context_tokens,
        evidence="requires_review" if selected else "no_sources",
        trace_exported=export_trace(
            trace_id,
            started_ns,
            {
                "snapshot_ref": payload["snapshot_ref"],
                "selected": payload["selected"],
                "index_id": index_id,
                "duration_ms": payload["duration_ms"],
            },
            "knowledge.search",
            "nimbusdesk.knowledge",
            "rag.retrieval",
        ),
    )


def rag_router(client: DomainClient, embeddings: Embeddings, config: Config) -> APIRouter:
    router = APIRouter(prefix="/v1/knowledge")

    @router.post("/search")
    def post_search(
        query: SearchQuery, authorization: Annotated[str | None, Header()] = None
    ) -> SearchResult:
        return search(query, bearer(authorization), client, embeddings, config)

    return router
