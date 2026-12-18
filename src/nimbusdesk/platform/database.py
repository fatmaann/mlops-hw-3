import hashlib
import os
from pathlib import Path

import psycopg
from psycopg import Connection, sql

from nimbusdesk.platform.config import ConfigError


def connect() -> Connection[tuple[object, ...]]:
    required = ("PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD")
    if any(not os.environ.get(name) for name in required):
        raise ConfigError("Database environment is incomplete; check Compose and .env")
    try:
        port = int(os.environ.get("PGPORT", "5432"))
    except ValueError as error:
        raise ConfigError("PGPORT must be an integer between 1 and 65535") from error
    if not 1 <= port <= 65535:
        raise ConfigError("PGPORT must be an integer between 1 and 65535")
    return psycopg.connect(
        host=os.environ["PGHOST"],
        port=port,
        dbname=os.environ["PGDATABASE"],
        user=os.environ["PGUSER"],
        password=os.environ["PGPASSWORD"],
        connect_timeout=3,
        options="-c statement_timeout=5000",
    )


def migrate(directory: Path) -> list[str]:
    applied = []
    with connect() as connection:
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('nimbusdesk-migrations'))")
        connection.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        connection.execute("CREATE SCHEMA IF NOT EXISTS meta")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS meta.schema_migrations "
            "(version text PRIMARY KEY, sha256 text NOT NULL, "
            "applied_at timestamptz NOT NULL DEFAULT now())"
        )
        for role, variable in (
            ("nimbus_agent", "AGENT_DB_PASSWORD"),
            ("nimbus_domain", "DOMAIN_DB_PASSWORD"),
        ):
            password = os.environ.get(variable)
            if not password:
                raise ConfigError(f"Set {variable} in .env before running migrations")
            exists = connection.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
            ).fetchone()
            if exists is None:
                connection.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        "NOINHERIT PASSWORD {}"
                    ).format(sql.Identifier(role), sql.Literal(password))
                )
        database = connection.info.dbname
        connection.execute(
            sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(database))
        )
        connection.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO nimbus_agent, nimbus_domain").format(
                sql.Identifier(database)
            )
        )
        connection.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        connection.execute("GRANT USAGE ON SCHEMA meta TO nimbus_agent, nimbus_domain")
        connection.execute("GRANT SELECT ON meta.schema_migrations TO nimbus_agent, nimbus_domain")
        files = sorted(directory.glob("[0-9]*.sql"))
        if not files:
            raise ConfigError("No SQL migrations found; check the image build context")
        for path in files:
            content = path.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            existing = connection.execute(
                "SELECT sha256 FROM meta.schema_migrations WHERE version = %s", (path.name,)
            ).fetchone()
            if existing is not None:
                if existing[0] != digest:
                    raise ConfigError(
                        f"Migration {path.name} changed; restore it and add a new migration"
                    )
                continue
            connection.execute(content.decode("utf-8"), prepare=False)
            connection.execute(
                "INSERT INTO meta.schema_migrations (version, sha256) VALUES (%s, %s)",
                (path.name, digest),
            )
            applied.append(path.name)
    return applied


def database_health(service: str) -> dict[str, object]:
    table = "rag.documents" if service == "agent" else "domain.accounts"
    with connect() as connection:
        connection.execute(
            sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(*table.split(".")))
        )
        row = connection.execute(
            "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
        ).fetchone()
        migrations = connection.execute("SELECT count(*) FROM meta.schema_migrations").fetchone()
        if row is None or migrations is None or migrations[0] == 0:
            raise ConfigError("Database is not initialized; run make up to apply migrations")
        return {"status": "available", "role": connection.info.user, "vector_version": row[0]}
