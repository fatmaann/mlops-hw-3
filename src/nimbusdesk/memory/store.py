import hashlib
from collections.abc import Generator
from contextlib import contextmanager
from typing import Self

from fastapi import HTTPException
from psycopg import Connection
from pydantic import model_validator

from nimbusdesk.contracts import MemoryFact, Principal
from nimbusdesk.platform.config import ConfigError
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.embeddings import Embeddings, vector_literal
from nimbusdesk.platform.security import canonical, namespace

STORED = """
jsonb_build_object('memory_id',f.memory_id,'version',f.version,'text',f.text,
'deleted',f.deleted,'content_hash',f.content_hash,'creation_body_hash',f.creation_body_hash)
"""


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def memory_pipeline(embeddings: Embeddings) -> str:
    return hashlib.sha256(
        canonical({"memory_vector": "v1", **embeddings.vector_settings()})
    ).hexdigest()


class StoredMemory(MemoryFact):
    content_hash: str
    creation_body_hash: str

    @model_validator(mode="after")
    def valid_source_hash(self) -> Self:
        if self.text is not None and text_hash(self.text) != self.content_hash:
            raise ValueError("Memory content hash does not match its authoritative text")
        return self

    def public(self) -> MemoryFact:
        return MemoryFact.model_validate(
            self.model_dump(exclude={"content_hash", "creation_body_hash"})
        )


def owner_parameters(principal: Principal) -> tuple[str, str, str]:
    return namespace(), principal.user_id, principal.tenant_id


def owned_fact(principal: Principal, memory_id: str) -> StoredMemory:
    with connect() as connection:
        row = connection.execute(
            "SELECT " + STORED + " FROM agent.memory_facts f "
            "WHERE f.namespace=%s AND f.user_id=%s AND f.tenant_id=%s AND f.memory_id=%s",
            (*owner_parameters(principal), memory_id),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Memory fact unavailable")
    return StoredMemory.model_validate(row[0])


def created_fact(principal: Principal, key: str) -> StoredMemory | None:
    with connect() as connection:
        row = connection.execute(
            "SELECT " + STORED + " FROM agent.memory_facts f "
            "WHERE f.namespace=%s AND f.user_id=%s AND f.tenant_id=%s AND f.creation_key_hash=%s",
            (*owner_parameters(principal), text_hash(key)),
        ).fetchone()
    return None if row is None else StoredMemory.model_validate(row[0])


@contextmanager
def creation_guard(principal: Principal) -> Generator[None, None, None]:
    with connect() as guard:
        guard.autocommit = True
        locked = guard.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
            (canonical(owner_parameters(principal)).decode(),),
        ).fetchone()
        if locked != (True,):
            raise HTTPException(
                409, "A memory save is running; retry with the same idempotency key"
            )
        yield


def memory_state(principal: Principal, pipeline_id: str) -> tuple[int, int]:
    with connect() as connection:
        row = connection.execute(
            "SELECT count(*),count(*) FILTER(WHERE NOT EXISTS (SELECT 1 FROM "
            "agent.memory_vectors v "
            "WHERE v.namespace=f.namespace AND v.memory_id=f.memory_id AND v.version=f.version "
            "AND v.content_hash=f.content_hash AND v.pipeline_id=%s)) FROM agent.memory_facts f "
            "WHERE f.namespace=%s AND f.user_id=%s AND f.tenant_id=%s AND NOT f.deleted",
            (pipeline_id, *owner_parameters(principal)),
        ).fetchone()
    if row is None or not isinstance(row[0], int) or not isinstance(row[1], int):
        raise ConfigError("Cannot inspect memory index; check migrations")
    return row[0], row[1]


def store_vector(
    connection: Connection[tuple[object, ...]],
    memory_id: str,
    version: int,
    content_hash: str,
    pipeline_id: str,
    vector: list[float],
) -> bool:
    cursor = connection.execute(
        "INSERT INTO agent.memory_vectors "
        "(namespace,memory_id,version,pipeline_id,content_hash,embedding) "
        "SELECT f.namespace,f.memory_id,f.version,%s,f.content_hash,%s::vector "
        "FROM agent.memory_facts f "
        "WHERE f.namespace=%s AND f.memory_id=%s AND f.version=%s AND "
        "f.content_hash=%s AND NOT f.deleted "
        "ON CONFLICT (namespace,memory_id,version,pipeline_id) DO UPDATE "
        "SET embedding=EXCLUDED.embedding,content_hash=EXCLUDED.content_hash",
        (pipeline_id, vector_literal(vector), namespace(), memory_id, version, content_hash),
    )
    return cursor.rowcount == 1


def delete_fact(principal: Principal, memory_id: str, version: int) -> MemoryFact:
    owned_fact(principal, memory_id)
    with connect() as connection:
        row = connection.execute(
            "UPDATE agent.memory_facts f SET "
            "version=version+1,text=NULL,deleted=true,updated_at=now() "
            "WHERE f.namespace=%s AND f.user_id=%s AND f.tenant_id=%s AND f.memory_id=%s "
            "AND f.version=%s AND NOT f.deleted RETURNING " + STORED,
            (*owner_parameters(principal), memory_id, version),
        ).fetchone()
    if row is None:
        raise HTTPException(409, "Memory version changed or was deleted; refresh the fact")
    return StoredMemory.model_validate(row[0]).public()
