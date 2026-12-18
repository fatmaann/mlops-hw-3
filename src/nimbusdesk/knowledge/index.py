import hashlib
import uuid
from dataclasses import dataclass
from pathlib import Path

from psycopg import Connection
from psycopg.types.json import Jsonb

from nimbusdesk.contracts import KnowledgeDocument
from nimbusdesk.platform.config import ConfigError
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.embeddings import Embeddings, vector_literal
from nimbusdesk.platform.security import canonical
from nimbusdesk.platform.seed import read_documents


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def source_hash(document: KnowledgeDocument) -> str:
    return digest(document.model_dump(exclude={"status"}))


@dataclass(frozen=True)
class Chunk:
    document: KnowledgeDocument
    chunk_id: str
    ordinal: int
    start_char: int
    end_char: int
    text: str


def split_document(document: KnowledgeDocument, size: int, overlap: int) -> list[Chunk]:
    if not 0 <= overlap < size:
        raise ConfigError("Chunk overlap must be smaller than its size")
    chunks: list[Chunk] = []
    start = 0
    while start < len(document.text):
        end = min(start + size, len(document.text))
        if end < len(document.text):
            boundary = document.text.rfind("\n\n", start + overlap + 1, end)
            if boundary >= 0:
                end = boundary + 2
        text = document.text[start:end]
        if text.strip():
            chunks.append(
                Chunk(
                    document,
                    digest([document.document_id, document.version, start, end]),
                    len(chunks),
                    start,
                    end,
                    text,
                )
            )
        if end == len(document.text):
            break
        start = end - overlap
    return chunks


def active_index(connection: Connection[tuple[object, ...]]) -> str | None:
    row = connection.execute("SELECT index_id FROM rag.index_versions WHERE active").fetchone()
    if row is None:
        return None
    if not isinstance(row[0], str):
        raise ConfigError("Invalid active RAG index; inspect database migrations")
    return row[0]


def validate_existing(
    connection: Connection[tuple[object, ...]], documents: list[KnowledgeDocument]
) -> None:
    for document in documents:
        rows = connection.execute(
            "SELECT jsonb_build_object('document_id',document_id,'version',version,'title',title,"
            "'text',text,'scope',scope,'tenant_id',tenant_id,'status',status,"
            "'source_kind',source_kind) "
            "FROM rag.documents WHERE document_id = %s",
            (document.document_id,),
        ).fetchall()
        for row in rows:
            existing = KnowledgeDocument.model_validate(row[0])
            if existing.version == document.version and source_hash(existing) != source_hash(
                document
            ):
                raise ConfigError("Document version changed in place; increment its version")
            if (
                document.status == "current"
                and existing.status == "current"
                and existing.version > document.version
            ):
                raise ConfigError("Current document version cannot move backwards")


def index_documents(path: Path, embeddings: Embeddings) -> dict[str, object]:
    with connect() as guard:
        guard.autocommit = True
        locked = guard.execute(
            "SELECT pg_try_advisory_lock(hashtext('nimbusdesk-rag-build'))"
        ).fetchone()
        if locked != (True,):
            raise ConfigError("Knowledge index is being built; wait for its completion and retry")
        return build_index(path, embeddings)


def build_index(path: Path, embeddings: Embeddings) -> dict[str, object]:
    documents = [KnowledgeDocument.model_validate(row) for row in read_documents(path)]
    documents.sort(key=lambda document: (document.document_id, document.version))
    settings = embeddings.settings()
    pipeline_id = digest(settings)
    corpus_hash = digest([document.model_dump() for document in documents])
    index_id = digest([pipeline_id, corpus_hash])
    with connect() as connection:
        initial = active_index(connection)
        validate_existing(connection, documents)
        if initial == index_id:
            return {"index_id": index_id, "reused": True, "embedding_calls": 0}
        if connection.execute(
            "SELECT 1 FROM rag.index_versions WHERE index_id=%s", (index_id,)
        ).fetchone():
            raise ConfigError(
                "Refusing to reactivate an old snapshot; publish a new document version"
            )
    chunks = [
        chunk
        for document in documents
        if document.status == "current"
        for chunk in split_document(
            document, embeddings.config.chunk_chars, embeddings.config.chunk_overlap
        )
    ]
    if not chunks:
        raise ConfigError("Corpus has no current documents; nothing to index")
    operation_id = uuid.uuid4().hex
    vectors = embeddings.embed([chunk.text for chunk in chunks], "index", operation_id)
    with connect() as connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('nimbusdesk-rag-publish'))")
        current = active_index(connection)
        if current == index_id:
            return {"index_id": index_id, "reused": True, "operation_id": operation_id}
        if current != initial:
            raise ConfigError("RAG index changed while building; reload the corpus and retry")
        validate_existing(connection, documents)
        connection.execute("UPDATE rag.documents SET status='obsolete' WHERE status='current'")
        for document in documents:
            connection.execute(
                "INSERT INTO rag.documents "
                "(document_id,version,title,text,scope,tenant_id,status,source_kind) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (document_id,version) DO UPDATE SET status=EXCLUDED.status",
                (
                    document.document_id,
                    document.version,
                    document.title,
                    document.text,
                    document.scope,
                    document.tenant_id,
                    document.status,
                    document.source_kind,
                ),
            )
        connection.execute("UPDATE rag.index_versions SET active=false WHERE active")
        connection.execute(
            "INSERT INTO rag.index_versions (index_id,pipeline_id,corpus_hash,settings,active) "
            "VALUES (%s,%s,%s,%s,true)",
            (index_id, pipeline_id, corpus_hash, Jsonb(settings)),
        )
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO rag.chunks "
                "(index_id,document_id,version,chunk_id,ordinal,start_char,end_char,text,title,"
                "scope,tenant_id,source_hash,embedding) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector)",
                [
                    (
                        index_id,
                        c.document.document_id,
                        c.document.version,
                        c.chunk_id,
                        c.ordinal,
                        c.start_char,
                        c.end_char,
                        c.text,
                        c.document.title,
                        c.document.scope,
                        c.document.tenant_id,
                        source_hash(c.document),
                        vector_literal(v),
                    )
                    for c, v in zip(chunks, vectors, strict=True)
                ],
            )
    return {
        "index_id": index_id,
        "pipeline_id": pipeline_id,
        "documents": len(documents),
        "chunks": len(chunks),
        "reused": False,
        "operation_id": operation_id,
    }
