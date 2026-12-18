from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import Connection
from psycopg.rows import dict_row

from nimbusdesk.platform.database import connect


def checkpoint_connection() -> Connection[dict[str, object]]:
    with connect() as connection:
        dsn = connection.info.dsn
    return Connection.connect(
        dsn,
        autocommit=True,
        prepare_threshold=0,
        row_factory=dict_row,
        options="-c search_path=graph,public -c statement_timeout=5000",
    )


def setup_checkpoints() -> None:
    with checkpoint_connection() as connection:
        connection.execute("SELECT pg_advisory_lock(hashtext('nimbusdesk-checkpoint-setup'))")
        PostgresSaver(connection).setup()
        connection.execute(
            "GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA graph TO nimbus_agent"
        )
