import uuid

from nimbusdesk.memory.store import STORED, StoredMemory, memory_pipeline, store_vector
from nimbusdesk.platform.config import ConfigError
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.embeddings import Embeddings
from nimbusdesk.platform.security import namespace


def rebuild_memory(embeddings: Embeddings) -> dict[str, object]:
    pipeline_id = memory_pipeline(embeddings)
    with connect() as guard:
        guard.autocommit = True
        locked = guard.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))",
            ("memory-rebuild:" + namespace(),),
        ).fetchone()
        if locked != (True,):
            raise ConfigError("Memory index rebuild is running; wait and retry")
        with connect() as connection:
            rows = connection.execute(
                "SELECT "
                + STORED
                + " FROM agent.memory_facts f WHERE f.namespace=%s AND NOT f.deleted "
                "AND NOT EXISTS (SELECT 1 FROM agent.memory_vectors v WHERE "
                "v.namespace=f.namespace "
                "AND v.memory_id=f.memory_id AND v.version=f.version AND "
                "v.content_hash=f.content_hash "
                "AND v.pipeline_id=%s) ORDER BY f.memory_id",
                (namespace(), pipeline_id),
            ).fetchall()
        facts = [StoredMemory.model_validate(row[0]) for row in rows]
        texts = [fact.text for fact in facts if fact.text is not None]
        operation_id = uuid.uuid4().hex
        vectors = embeddings.embed(texts, "memory_index", operation_id) if texts else []
        inserted = 0
        with connect() as connection:
            for fact, vector in zip(facts, vectors, strict=True):
                inserted += store_vector(
                    connection, fact.memory_id, fact.version, fact.content_hash, pipeline_id, vector
                )
            pruned = connection.execute(
                "DELETE FROM agent.memory_vectors v WHERE v.namespace=%s "
                "AND NOT EXISTS (SELECT 1 FROM agent.memory_facts f "
                "WHERE f.namespace=v.namespace AND f.memory_id=v.memory_id AND f.version=v.version "
                "AND f.content_hash=v.content_hash AND NOT f.deleted)",
                (namespace(),),
            ).rowcount
        return {
            "pipeline_id": pipeline_id,
            "operation_id": operation_id,
            "indexed": inserted,
            "skipped_changed": len(facts) - inserted,
            "pruned": pruned,
            "reused": not facts,
        }
