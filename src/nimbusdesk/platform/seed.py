import json
import math
from pathlib import Path
from typing import Literal

from psycopg import sql
from pydantic import ValidationError

from nimbusdesk.contracts import KnowledgeDocument
from nimbusdesk.platform.config import ConfigError, object_value
from nimbusdesk.platform.database import connect

type FieldKind = Literal["text", "nullable_text", "number", "integer"]

DOMAIN_SCHEMAS: dict[str, dict[str, FieldKind]] = {
    "accounts": {
        "tenant_id": "text",
        "name": "text",
        "plan": "text",
        "region": "text",
        "storage_used_gib": "number",
        "storage_limit_gib": "number",
    },
    "identities": {"user_id": "text", "tenant_id": "text", "role": "text"},
    "service_statuses": {
        "service_id": "text",
        "region": "text",
        "status": "text",
        "incident_id": "nullable_text",
        "description": "text",
    },
    "tickets": {
        "ticket_id": "text",
        "user_id": "text",
        "tenant_id": "text",
        "service_id": "text",
        "subject": "text",
        "description": "text",
        "priority": "text",
        "status": "text",
    },
}
DOCUMENT_SCHEMA: dict[str, FieldKind] = {
    "document_id": "text",
    "version": "integer",
    "title": "text",
    "text": "text",
    "scope": "text",
    "tenant_id": "nullable_text",
    "status": "text",
    "source_kind": "text",
}
DOMAIN_KEYS = {
    "accounts": ("tenant_id",),
    "identities": ("user_id",),
    "service_statuses": ("service_id", "region"),
    "tickets": ("ticket_id",),
}


def validate_record(
    value: object, schema: dict[str, FieldKind], location: str
) -> dict[str, object]:
    record = object_value(value, location)
    if set(record) != set(schema):
        raise ConfigError(f"{location}: fields differ from the input schema")
    for key, kind in schema.items():
        item = record[key]
        valid = False
        if kind in {"text", "nullable_text"}:
            valid = isinstance(item, str) and bool(item.strip())
            valid = valid or (kind == "nullable_text" and item is None)
        elif kind == "integer":
            valid = type(item) is int and item > 0
        elif type(item) is int:
            valid = item >= 0
        elif isinstance(item, float):
            valid = math.isfinite(item) and item >= 0
        if not valid:
            raise ConfigError(f"{location}.{key}: invalid {kind}; correct the seed input")
    return record


def read_domain(path: Path) -> dict[str, list[dict[str, object]]]:
    payload: object = json.loads(path.read_text(encoding="utf-8"))
    root = object_value(payload, "service_state")
    if set(root) != {"schema_version", *DOMAIN_SCHEMAS} or type(root["schema_version"]) is not int:
        raise ConfigError("service_state: invalid fields or schema_version")
    if root["schema_version"] != 1:
        raise ConfigError("service_state: unsupported schema_version")
    result = {}
    for name, schema in DOMAIN_SCHEMAS.items():
        rows = root[name]
        if not isinstance(rows, list):
            raise ConfigError(f"service_state.{name}: provide an array")
        result[name] = [
            validate_record(row, schema, f"{name}[{index}]") for index, row in enumerate(rows)
        ]
    return result


def read_documents(path: Path) -> list[dict[str, object]]:
    records = []
    versions: set[tuple[str, int]] = set()
    current: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            value: object = json.loads(line)
            record = validate_record(value, DOCUMENT_SCHEMA, f"document line {number}")
            try:
                document = KnowledgeDocument.model_validate(record)
            except ValidationError as error:
                raise ConfigError(f"document line {number}: invalid document metadata") from error
            if (document.scope == "public") != (document.tenant_id is None):
                raise ConfigError(f"document line {number}: scope and tenant_id disagree")
            key = (document.document_id, document.version)
            if key in versions or (
                document.status == "current" and document.document_id in current
            ):
                raise ConfigError(f"document line {number}: duplicate version or current document")
            versions.add(key)
            if document.status == "current":
                current.add(document.document_id)
            records.append(record)
    if not records:
        raise ConfigError("Knowledge corpus is empty; provide versioned documents")
    return records


def seed_domain(path: Path) -> dict[str, int]:
    data = read_domain(path)
    inserted = {}
    with connect() as connection:
        for table, schema in DOMAIN_SCHEMAS.items():
            columns = list(schema)
            query = sql.SQL("INSERT INTO {} ({}) VALUES ({}) ON CONFLICT ({}) DO NOTHING").format(
                sql.Identifier("domain", table),
                sql.SQL(", ").join(map(sql.Identifier, columns)),
                sql.SQL(", ").join(sql.Placeholder() for _ in columns),
                sql.SQL(", ").join(map(sql.Identifier, DOMAIN_KEYS[table])),
            )
            with connection.cursor() as cursor:
                cursor.executemany(
                    query, [tuple(row[key] for key in columns) for row in data[table]]
                )
                inserted[table] = cursor.rowcount
    return inserted


def seed_documents(path: Path) -> dict[str, int]:
    records = read_documents(path)
    columns = list(DOCUMENT_SCHEMA)
    query = sql.SQL(
        "INSERT INTO rag.documents ({}) VALUES ({}) ON CONFLICT (document_id, version) DO NOTHING"
    ).format(
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(sql.Placeholder() for _ in columns),
    )
    inserted = 0
    with connect() as connection:
        for record in records:
            cursor = connection.execute(query, tuple(record[key] for key in columns))
            inserted += cursor.rowcount
            existing = connection.execute(
                sql.SQL(
                    "SELECT {} FROM rag.documents WHERE document_id = %s AND version = %s"
                ).format(sql.SQL(", ").join(map(sql.Identifier, columns))),
                (record["document_id"], record["version"]),
            ).fetchone()
            if existing != tuple(record[key] for key in columns):
                raise ConfigError(
                    "Document version already has different data; increment its version"
                )
    return {"documents": inserted}
