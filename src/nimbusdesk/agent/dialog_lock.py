from psycopg import Connection

from nimbusdesk.platform.security import namespace


def lock_dialog(connection: Connection[tuple[object, ...]], dialog_id: str) -> None:
    connection.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        ("agent-dialog:" + namespace() + ":" + dialog_id,),
    )
