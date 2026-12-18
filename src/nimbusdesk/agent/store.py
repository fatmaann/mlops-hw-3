import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException
from psycopg import Connection
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from pydantic import JsonValue, TypeAdapter

from nimbusdesk.agent.contracts import AgentHalt, StoredRequest
from nimbusdesk.agent.dialog_lock import lock_dialog
from nimbusdesk.contracts import Principal
from nimbusdesk.observability.tracing import annotate, current_trace, traced
from nimbusdesk.platform.config import Config
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.security import canonical, namespace

REQUEST_JSON = """
jsonb_build_object('request_id',r.request_id,'dialog_id',r.dialog_id,'state',r.state,
'text',r.partial_text,'result',r.result,'config_fingerprint',r.config_fingerprint,'body',r.body)
"""


def digest(value: object) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def owner(principal: Principal) -> tuple[str, str, str]:
    return namespace(), principal.user_id, principal.tenant_id


def owned_dialog(principal: Principal, dialog_id: str) -> None:
    with connect() as connection:
        row = connection.execute(
            "SELECT 1 FROM agent.dialogs WHERE namespace=%s AND user_id=%s AND "
            "tenant_id=%s AND dialog_id=%s",
            (*owner(principal), dialog_id),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Dialog unavailable")


def create_dialog(principal: Principal) -> dict[str, str]:
    dialog_id = uuid.uuid4().hex
    with connect() as connection:
        connection.execute(
            "INSERT INTO agent.dialogs (namespace,user_id,tenant_id,dialog_id) VALUES (%s,"
            "%s,%s,%s)",
            (*owner(principal), dialog_id),
        )
    return {"dialog_id": dialog_id}


def request_lock(request_id: str) -> str:
    return "agent-request:" + namespace() + ":" + request_id


def recover_request(request_id: str) -> None:
    with connect() as probe:
        probe.autocommit = True
        locked = probe.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (request_lock(request_id),)
        ).fetchone() == (True,)
        with connect() as connection:
            connection.execute(
                "UPDATE agent.requests SET state='error',finished_at=clock_timestamp(),result=%s "
                "WHERE namespace=%s AND request_id=%s AND state='running' "
                "AND (%s OR deadline_at<=clock_timestamp())",
                (
                    Jsonb(
                        {
                            "code": "execution_interrupted",
                            "message": "Execution stopped; retry with a new key",
                        }
                    ),
                    namespace(),
                    request_id,
                    locked,
                ),
            )


def get_request(principal: Principal, request_id: str) -> StoredRequest:
    with connect() as connection:
        row = connection.execute(
            "SELECT "
            + REQUEST_JSON
            + " FROM agent.requests r WHERE namespace=%s AND user_id=%s AND tenant_id=%s "
            "AND request_id=%s",
            (*owner(principal), request_id),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "Request unavailable")
    saved = StoredRequest.model_validate(row[0])
    if saved.state == "running":
        recover_request(request_id)
        with connect() as connection:
            row = connection.execute(
                "SELECT "
                + REQUEST_JSON
                + " FROM agent.requests r WHERE namespace=%s AND user_id=%s AND "
                "tenant_id=%s AND request_id=%s",
                (*owner(principal), request_id),
            ).fetchone()
        if row is None:
            raise HTTPException(404, "Request unavailable")
        saved = StoredRequest.model_validate(row[0])
    return saved


@dataclass
class RequestLease:
    request: StoredRequest
    connection: Connection[tuple[object, ...]]

    def close(self) -> None:
        self.connection.close()


def admit(
    principal: Principal,
    dialog_id: str,
    key: str,
    body: dict[str, JsonValue],
    operation: Literal["message", "confirm"],
    config: Config,
) -> tuple[StoredRequest, RequestLease | None]:
    owned_dialog(principal, dialog_id)
    with connect() as connection:
        live = connection.execute(
            "SELECT request_id FROM agent.requests WHERE namespace=%s AND state='running'",
            (namespace(),),
        ).fetchall()
    for candidate in live:
        if isinstance(candidate[0], str):
            recover_request(candidate[0])
    key_hash = digest(key)
    body_hash = digest(body)
    with connect() as connection:
        existing = connection.execute(
            "SELECT request_id,body_hash FROM agent.requests WHERE namespace=%s AND "
            "user_id=%s AND tenant_id=%s AND dialog_id=%s AND operation=%s AND key_hash=%s",
            (*owner(principal), dialog_id, operation, key_hash),
        ).fetchone()
        active = connection.execute(
            "SELECT request_id FROM agent.requests WHERE namespace=%s AND dialog_id=%s AND "
            "state='running'",
            (namespace(), dialog_id),
        ).fetchone()
    if existing is not None:
        if existing[1] != body_hash or not isinstance(existing[0], str):
            raise HTTPException(409, "Idempotency key already belongs to a different message")
        saved = get_request(principal, existing[0])
        if saved.state == "running":
            raise HTTPException(409, {"code": "already_running", "request_id": saved.request_id})
        return saved, None
    if active is not None and isinstance(active[0], str):
        recover_request(active[0])
    trace = current_trace()
    request_id = trace.trace_id if trace else uuid.uuid4().hex
    guard = connect()
    guard.autocommit = True
    guard.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))", (request_lock(request_id),))
    try:
        with connect() as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                ("agent-capacity:" + namespace(),),
            )
            lock_dialog(connection, dialog_id)
            count = connection.execute(
                "SELECT count(*) FROM agent.requests WHERE namespace=%s AND state='running'",
                (namespace(),),
            ).fetchone()
            if (
                count is not None
                and isinstance(count[0], int)
                and count[0] >= config.max_concurrency
            ):
                raise HTTPException(429, "Agent capacity reached; retry later")
            if operation == "confirm":
                proposal = connection.execute(
                    "SELECT p.status,p.body_hash FROM agent.proposals p "
                    "JOIN agent.proposal_links l USING (namespace,proposal_id) "
                    "WHERE p.namespace=%s AND p.user_id=%s AND p.tenant_id=%s "
                    "AND l.dialog_id=%s AND p.proposal_id=%s AND p.version=%s",
                    (*owner(principal), dialog_id, body.get("proposal_id"), body.get("version")),
                ).fetchone()
                if proposal is None:
                    raise HTTPException(404, "Proposal unavailable")
                if proposal[0] == "superseded" or proposal[1] != body.get("body_hash"):
                    raise HTTPException(409, "Proposal changed; prepare and confirm a new proposal")
            row = connection.execute(
                "INSERT INTO agent.requests AS r "
                "(namespace,user_id,tenant_id,dialog_id,request_id,operation,key_hash,"
                "body_hash,body,config_fingerprint,state,deadline_at,received_at,root_span_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'running',"
                "clock_timestamp()+%s*interval '1 second',%s,%s) RETURNING " + REQUEST_JSON,
                (
                    *owner(principal),
                    dialog_id,
                    request_id,
                    operation,
                    key_hash,
                    body_hash,
                    Jsonb(body),
                    config.fingerprint,
                    config.deadline_seconds,
                    datetime.fromtimestamp(trace.started_ns / 1e9, UTC) if trace else None,
                    trace.span_id if trace else None,
                ),
            ).fetchone()
            if operation == "message":
                connection.execute(
                    "INSERT INTO agent.messages (namespace,request_id,dialog_id,role,text) "
                    "VALUES (%s,%s,%s,'user',%s)",
                    (namespace(), request_id, dialog_id, body["text"]),
                )
                connection.execute(
                    "UPDATE agent.proposals p SET status='superseded' "
                    "FROM agent.proposal_links l WHERE p.namespace=l.namespace "
                    "AND p.proposal_id=l.proposal_id AND p.namespace=%s "
                    "AND p.user_id=%s AND p.tenant_id=%s AND l.dialog_id=%s "
                    "AND p.status='awaiting_confirmation'",
                    (*owner(principal), dialog_id),
                )
            else:
                changed = connection.execute(
                    "UPDATE agent.proposal_links SET resume_request_id=%s "
                    "WHERE namespace=%s AND proposal_id=%s AND dialog_id=%s",
                    (request_id, namespace(), body.get("proposal_id"), dialog_id),
                ).rowcount
                if changed != 1:
                    raise HTTPException(404, "Proposal execution unavailable")
        if row is None:
            raise HTTPException(503, "Cannot start request; retry with the same key")
        saved = StoredRequest.model_validate(row[0])
        return saved, RequestLease(saved, guard)
    except UniqueViolation:
        guard.close()
        with connect() as connection:
            row = connection.execute(
                "SELECT request_id FROM agent.requests WHERE namespace=%s AND dialog_id=%s "
                "AND state='running'",
                (namespace(), dialog_id),
            ).fetchone()
        raise HTTPException(
            409, {"code": "dialog_busy", "request_id": None if row is None else row[0]}
        ) from None
    except BaseException:
        guard.close()
        raise


def running(request_id: str) -> bool:
    with connect() as connection:
        row = connection.execute(
            "SELECT state='running' AND deadline_at>clock_timestamp() FROM agent.requests "
            "WHERE namespace=%s AND request_id=%s",
            (namespace(), request_id),
        ).fetchone()
    return row == (True,)


def emit(request_id: str, kind: str, payload: dict[str, JsonValue], text: str = "") -> int:
    with connect() as connection:
        row = connection.execute(
            "UPDATE agent.requests SET next_event=next_event+1,partial_text=partial_text||%s,"
            "first_text_at=CASE WHEN first_text_at IS NULL AND %s THEN clock_timestamp() "
            "ELSE first_text_at END "
            "WHERE namespace=%s AND request_id=%s AND state='running' RETURNING next_event",
            (text, bool(text.strip()), namespace(), request_id),
        ).fetchone()
        if row is None or not isinstance(row[0], int):
            raise AgentHalt("request_not_running", "Request is no longer running")
        connection.execute(
            "INSERT INTO agent.request_events (namespace,request_id,seq,kind,payload) "
            "VALUES (%s,%s,%s,%s,%s)",
            (namespace(), request_id, row[0], kind, Jsonb(payload)),
        )
    return row[0]


@traced("request.commit")
def finish(
    request_id: str,
    state: Literal["completed", "error", "cancelled"],
    result: dict[str, JsonValue],
    bindings: dict[str, JsonValue],
) -> bool:
    with connect() as connection:
        row = connection.execute(
            "UPDATE agent.requests SET state=%s,result=%s,finished_at=clock_timestamp(),"
            "next_event=next_event+1 WHERE namespace=%s AND request_id=%s AND "
            "state='running' RETURNING dialog_id,partial_text,next_event",
            (state, Jsonb(result), namespace(), request_id),
        ).fetchone()
        annotate({"request_id": request_id, "state": state, "changed": row is not None})
        if row is None:
            return False
        if state == "completed":
            connection.execute(
                "INSERT INTO agent.messages (namespace,request_id,dialog_id,role,text,"
                "bindings) VALUES (%s,%s,%s,'assistant',%s,%s) ON CONFLICT DO NOTHING",
                (namespace(), request_id, row[0], row[1], Jsonb(bindings)),
            )
        connection.execute(
            "INSERT INTO agent.request_events (namespace,request_id,seq,kind,payload) "
            "VALUES (%s,%s,%s,'terminal',%s)",
            (namespace(), request_id, row[2], Jsonb({"state": state, "result": result})),
        )
    return True


@traced("history.load")
def history(
    principal: Principal, dialog_id: str, limit: int = 100, after: int = 0, recent: bool = False
) -> list[dict[str, JsonValue]]:
    owned_dialog(principal, dialog_id)
    with connect() as connection:
        rows = connection.execute(
            "SELECT jsonb_build_object('position',m.position,'role',m.role,'text',m.text,"
            "'request_id',m.request_id,'request_state',r.state,'bindings',m.bindings) "
            "FROM agent.messages m JOIN agent.requests r ON r.namespace=m.namespace AND "
            "r.request_id=m.request_id "
            "WHERE r.namespace=%s AND r.user_id=%s AND r.tenant_id=%s AND r.dialog_id=%s "
            "AND m.position>%s ORDER BY m.position " + ("DESC" if recent else "ASC") + " LIMIT %s",
            (*owner(principal), dialog_id, after, limit),
        ).fetchall()
    result = TypeAdapter(list[dict[str, JsonValue]]).validate_python([row[0] for row in rows])
    return list(reversed(result)) if recent else result
