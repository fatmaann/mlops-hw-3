import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from nimbusdesk.contracts import Principal, Ticket, TicketBody
from nimbusdesk.domain.proposals import StoredProposal, finish
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.http_client import TransportError, request_json
from nimbusdesk.platform.security import confirmation_mac, namespace

AGENT = "http://agent-api:8080"
DOMAIN = "http://domain-api:8080"


def client_tokens() -> dict:
    return json.loads(base64.urlsafe_b64decode(os.environ["CLIENT_TOKENS"]))


def call(
    base: str,
    method: str,
    path: str,
    token: str | None,
    body: object = None,
    headers: dict | None = None,
) -> tuple[int, object]:
    auth = {} if token is None else {"Authorization": "Bearer " + token}
    return request_json(base + path, method, {**auth, **(headers or {})}, body, 15)


def count_tickets() -> int:
    with connect() as connection:
        row = connection.execute("SELECT count(*) FROM domain.tickets").fetchone()
    if row is None or not isinstance(row[0], int):
        raise RuntimeError("Cannot count persisted tickets")
    return row[0]


def confirm_body(proposal: dict) -> dict:
    return {"version": proposal["version"], "body_hash": proposal["body_hash"]}


class DomainHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.state = json.loads(Path("/test-data/state.json").read_text())
        cls.tokens = client_tokens()
        identities = cls.state["identities"]
        cls.operator = next(row for row in identities if row["role"] == "operator")
        same = [
            row
            for row in identities
            if row["tenant_id"] == cls.operator["tenant_id"] and row["role"] == "user"
        ]
        cls.owner, cls.peer = same[:2]
        cls.foreign = next(row for row in identities if row["tenant_id"] != cls.owner["tenant_id"])
        cls.foreign_operator = next(
            row
            for row in identities
            if row["tenant_id"] != cls.owner["tenant_id"] and row["role"] == "operator"
        )
        cls.account = next(
            row for row in cls.state["accounts"] if row["tenant_id"] == cls.owner["tenant_id"]
        )
        cls.service = next(
            row for row in cls.state["service_statuses"] if row["region"] == cls.account["region"]
        )
        cls.owner_ticket = next(
            row for row in cls.state["tickets"] if row["user_id"] == cls.owner["user_id"]
        )

    def token(self, identity: dict) -> str:
        return self.tokens[identity["user_id"]]

    def body(self) -> dict:
        suffix = uuid.uuid4().hex
        return {
            "service_id": self.service["service_id"],
            "subject": "Issue " + suffix,
            "description": "Description " + suffix,
            "priority": "priority_" + suffix,
        }

    def prepare(self, body: dict | None = None) -> dict:
        status, result = call(
            AGENT, "POST", "/v1/proposals", self.token(self.owner), body or self.body()
        )
        self.assertEqual(status, 201)
        self.assertIsInstance(result, dict)
        return result

    def test_authentication_and_account_scope(self) -> None:
        self.assertEqual(call(DOMAIN, "GET", "/v1/account", None)[0], 401)
        self.assertEqual(call(DOMAIN, "GET", "/v1/account", uuid.uuid4().hex)[0], 401)
        status, result = call(
            DOMAIN,
            "GET",
            "/v1/account?tenant_id=" + self.foreign["tenant_id"],
            self.token(self.owner),
        )
        self.assertEqual(status, 200)
        self.assertEqual(result, self.account)

    def test_ticket_permissions_and_fresh_role(self) -> None:
        path = "/v1/tickets/" + self.owner_ticket["ticket_id"]
        for identity, expected in [
            (self.owner, 200),
            (self.peer, 404),
            (self.operator, 200),
            (self.foreign, 404),
            (self.foreign_operator, 404),
        ]:
            self.assertEqual(call(DOMAIN, "GET", path, self.token(identity))[0], expected)
        with connect() as connection:
            connection.execute(
                "UPDATE domain.identities SET role = 'user' WHERE user_id = %s",
                (self.operator["user_id"],),
            )
        try:
            self.assertEqual(call(DOMAIN, "GET", path, self.token(self.operator))[0], 404)
        finally:
            with connect() as connection:
                connection.execute(
                    "UPDATE domain.identities SET role = 'operator' WHERE user_id = %s",
                    (self.operator["user_id"],),
                )

    def test_current_service_data_and_unseen_service(self) -> None:
        path = "/v1/services/" + self.service["service_id"] + "/status"
        self.assertEqual(call(DOMAIN, "GET", path, self.token(self.owner)), (200, self.service))
        changed = "changed_" + uuid.uuid4().hex
        with connect() as connection:
            connection.execute(
                "UPDATE domain.service_statuses SET status = %s "
                "WHERE service_id = %s AND region = %s",
                (changed, self.service["service_id"], self.service["region"]),
            )
        try:
            status, result = call(DOMAIN, "GET", path, self.token(self.owner))
            self.assertEqual(status, 200)
            self.assertEqual(result["status"], changed)
        finally:
            with connect() as connection:
                connection.execute(
                    "UPDATE domain.service_statuses SET status = %s "
                    "WHERE service_id = %s AND region = %s",
                    (self.service["status"], self.service["service_id"], self.service["region"]),
                )
        self.assertEqual(
            call(
                DOMAIN,
                "GET",
                "/v1/services/nonexistent-" + uuid.uuid4().hex + "/status",
                self.token(self.owner),
            )[0],
            404,
        )

    def test_new_catalog_service_is_accepted(self) -> None:
        service = self.state["service_statuses"][-1]
        status, result = call(
            DOMAIN,
            "GET",
            "/v1/services/" + service["service_id"] + "/status",
            self.token(self.owner),
        )
        self.assertEqual((status, result), (200, service))
        proposal = self.prepare({**self.body(), "service_id": service["service_id"]})
        status, created = call(
            AGENT,
            "POST",
            "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
            self.token(self.owner),
            confirm_body(proposal),
        )
        self.assertEqual(status, 200)
        self.assertEqual(created["ticket"]["service_id"], service["service_id"])

    def test_cli_preparation_and_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            credentials = folder / "auth.env"
            credentials.write_text("CLIENT_TOKENS=" + os.environ["CLIENT_TOKENS"] + "\n")
            credentials.chmod(0o600)
            body_file = folder / "body.json"
            body_file.write_text(json.dumps(self.body()))
            command = [
                sys.executable,
                "-m",
                "nimbusdesk.domain.cli",
                "--url",
                AGENT,
                "--user",
                self.owner["user_id"],
                "--credentials",
                str(credentials),
            ]
            before = count_tickets()
            prepared = subprocess.run(
                command + ["prepare", "--input", str(body_file)], text=True, capture_output=True
            )
            self.assertEqual(prepared.returncode, 0, "CLI preparation failed")
            proposal = json.loads(prepared.stdout)
            self.assertEqual(count_tickets(), before)
            confirmed = subprocess.run(
                command
                + [
                    "confirm",
                    proposal["proposal_id"],
                    "--version",
                    str(proposal["version"]),
                    "--body-hash",
                    proposal["body_hash"],
                ],
                text=True,
                capture_output=True,
            )
            self.assertEqual(confirmed.returncode, 0, "CLI confirmation failed")
            self.assertEqual(json.loads(confirmed.stdout)["status"], "created")
            self.assertEqual(count_tickets(), before + 1)
            self.assertFalse(
                self.token(self.owner) in prepared.stdout + confirmed.stdout,
                "CLI output leaked a bearer token",
            )

    def test_preparation_update_and_explicit_confirmation(self) -> None:
        before = count_tickets()
        proposal = self.prepare()
        path = "/v1/proposals/" + proposal["proposal_id"]
        self.assertEqual(count_tickets(), before)
        for identity in (self.peer, self.operator, self.foreign):
            self.assertEqual(call(AGENT, "GET", path, self.token(identity))[0], 404)
            self.assertEqual(
                call(
                    AGENT, "POST", path + "/confirm", self.token(identity), confirm_body(proposal)
                )[0],
                404,
            )
        self.assertEqual(
            call(AGENT, "POST", path + "/confirm", self.token(self.owner), "yes")[0], 422
        )
        update = {
            **confirm_body(proposal),
            "body": {**proposal["body"], "subject": "Revised " + uuid.uuid4().hex},
        }
        status, newer = call(AGENT, "PATCH", path, self.token(self.owner), update)
        self.assertEqual(status, 200)
        self.assertEqual(newer["version"], proposal["version"] + 1)
        self.assertEqual(
            call(AGENT, "POST", path + "/confirm", self.token(self.owner), confirm_body(proposal))[
                0
            ],
            409,
        )
        self.assertEqual(count_tickets(), before)
        status, created = call(
            AGENT, "POST", path + "/confirm", self.token(self.owner), confirm_body(newer)
        )
        self.assertEqual(status, 200)
        self.assertEqual(created["ticket"]["subject"], newer["body"]["subject"])
        self.assertEqual(count_tickets(), before + 1)
        repeated = call(
            AGENT, "POST", path + "/confirm", self.token(self.owner), confirm_body(newer)
        )
        self.assertEqual(repeated, (200, created))

    def test_identity_overrides_and_evaluator_fields_are_rejected(self) -> None:
        before = count_tickets()
        for field in ("user_id", "tenant_id", "case_id", "expected_answer"):
            status, error = call(
                AGENT,
                "POST",
                "/v1/proposals",
                self.token(self.owner),
                {**self.body(), field: "forged"},
            )
            self.assertEqual(status, 422)
            self.assertNotIn("forged", json.dumps(error))
        self.assertEqual(count_tickets(), before)

    def test_unsigned_and_modified_writes_are_rejected(self) -> None:
        token = self.token(self.owner)
        principal = Principal.model_validate(call(DOMAIN, "GET", "/v1/identity", token)[1])
        body = TicketBody.model_validate(self.body())
        proposal_id, key = uuid.uuid4().hex, uuid.uuid4().hex
        mac = confirmation_mac(principal, proposal_id, 1, body, key)
        headers = {
            "Idempotency-Key": key,
            "X-Proposal-ID": proposal_id,
            "X-Proposal-Version": "1",
            "X-Confirmation-MAC": mac,
        }
        before = count_tickets()
        self.assertEqual(
            call(DOMAIN, "POST", "/v1/tickets", token, body.model_dump(), {"Idempotency-Key": key})[
                0
            ],
            403,
        )
        changed = {**body.model_dump(), "description": "Modified after confirmation"}
        self.assertEqual(call(DOMAIN, "POST", "/v1/tickets", token, changed, headers)[0], 403)
        self.assertEqual(
            call(DOMAIN, "POST", "/v1/tickets", self.token(self.peer), body.model_dump(), headers)[
                0
            ],
            403,
        )
        with patch.dict(os.environ, {"NIMBUS_NAMESPACE": "another-namespace"}):
            wrong_namespace = confirmation_mac(principal, proposal_id, 1, body, key)
        self.assertEqual(
            call(
                DOMAIN,
                "POST",
                "/v1/tickets",
                token,
                body.model_dump(),
                {**headers, "X-Confirmation-MAC": wrong_namespace},
            )[0],
            403,
        )
        self.assertEqual(count_tickets(), before)
        status, error = call(
            DOMAIN,
            "POST",
            "/v1/tickets",
            token,
            body.model_dump(),
            {**headers, "X-Confirmation-MAC": mac * 2},
        )
        self.assertEqual(status, 422)
        self.assertFalse(mac in json.dumps(error), "Validation response leaked confirmation proof")

    def test_domain_idempotency_and_conflicts(self) -> None:
        token = self.token(self.owner)
        principal = Principal.model_validate(call(DOMAIN, "GET", "/v1/identity", token)[1])
        body = TicketBody.model_validate(self.body())
        proposal_id, key = uuid.uuid4().hex, uuid.uuid4().hex

        def signed(value: TicketBody, write_key: str) -> dict:
            return {
                "Idempotency-Key": write_key,
                "X-Proposal-ID": proposal_id,
                "X-Proposal-Version": "1",
                "X-Confirmation-MAC": confirmation_mac(principal, proposal_id, 1, value, write_key),
            }

        before = count_tickets()
        first_status, first = call(
            DOMAIN, "POST", "/v1/tickets", token, body.model_dump(), signed(body, key)
        )
        self.assertEqual(first_status, 201)
        self.assertEqual(
            call(
                DOMAIN,
                "POST",
                "/v1/tickets",
                token,
                dict(reversed(list(body.model_dump().items()))),
                signed(body, key),
            ),
            (200, first),
        )
        changed = body.model_copy(update={"subject": "Different body"})
        self.assertEqual(
            call(DOMAIN, "POST", "/v1/tickets", token, changed.model_dump(), signed(changed, key))[
                0
            ],
            409,
        )
        other_key = uuid.uuid4().hex
        self.assertEqual(
            call(DOMAIN, "POST", "/v1/tickets", token, body.model_dump(), signed(body, other_key))[
                0
            ],
            409,
        )
        self.assertEqual(count_tickets(), before + 1)

    def test_concurrent_confirmation_creates_exactly_one_ticket(self) -> None:
        proposal = self.prepare()
        path = "/v1/proposals/" + proposal["proposal_id"] + "/confirm"
        before = count_tickets()
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(
                executor.map(
                    lambda _: call(
                        AGENT, "POST", path, self.token(self.owner), confirm_body(proposal)
                    ),
                    range(8),
                )
            )
        self.assertTrue(all(status in (200, 409) for status, _ in results))
        tickets = {result["ticket"]["ticket_id"] for status, result in results if status == 200}
        self.assertEqual(len(tickets), 1)
        self.assertEqual(count_tickets(), before + 1)
        with connect() as connection:
            row = connection.execute(
                "SELECT count(*) FROM domain.ticket_writes "
                "WHERE namespace = %s AND proposal_id = %s",
                (namespace(), proposal["proposal_id"]),
            ).fetchone()
        self.assertEqual(row, (1,))

    def test_lost_response_retries_real_committed_write(self) -> None:
        proposal = self.prepare()
        before = count_tickets()
        status, result = call(
            "http://lost-agent:8080",
            "POST",
            "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
            self.token(self.owner),
            confirm_body(proposal),
        )
        self.assertEqual(status, 200)
        self.assertEqual(result["status"], "created")
        self.assertEqual(count_tickets(), before + 1)
        Path("/proof/lost.json").write_text(
            json.dumps({"ticket_id": result["ticket"]["ticket_id"]})
        )

    def test_crash_persists_pending_confirmation(self) -> None:
        proposal = self.prepare()
        path = "/v1/proposals/" + proposal["proposal_id"] + "/confirm"
        before = count_tickets()
        with self.assertRaises(TransportError):
            call(
                "http://crash-agent:8080",
                "POST",
                path,
                self.token(self.owner),
                confirm_body(proposal),
            )
        self.assertEqual(count_tickets(), before + 1)
        with connect() as connection:
            row = connection.execute(
                "SELECT to_jsonb(p) FROM agent.proposals p "
                "WHERE namespace = %s AND proposal_id = %s",
                (namespace(), proposal["proposal_id"]),
            ).fetchone()
            self.assertEqual(StoredProposal.model_validate(row[0]).status, "confirming")
            committed = connection.execute(
                "SELECT ticket_id FROM domain.ticket_writes "
                "WHERE namespace = %s AND proposal_id = %s AND proposal_version = %s",
                (namespace(), proposal["proposal_id"], proposal["version"]),
            ).fetchone()
            self.assertIsNotNone(committed)
        Path("/proof/pending.json").write_text(
            json.dumps(
                {
                    "proposal": proposal,
                    "user_id": self.owner["user_id"],
                    "ticket_id": committed[0],
                }
            )
        )

    def test_saved_result_for_restart_probe(self) -> None:
        proposal = self.prepare()
        status, result = call(
            AGENT,
            "POST",
            "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
            self.token(self.owner),
            confirm_body(proposal),
        )
        self.assertEqual(status, 200)
        Path("/proof/restart.json").write_text(
            json.dumps(
                {
                    "proposal": result,
                    "user_id": self.owner["user_id"],
                    "ticket_count": count_tickets(),
                }
            )
        )


def verify_restart() -> None:
    proof = json.loads(Path("/proof/restart.json").read_text())
    proposal = proof["proposal"]
    token = client_tokens()[proof["user_id"]]
    status, result = call(
        AGENT,
        "POST",
        "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
        token,
        confirm_body(proposal),
    )
    if status != 200 or result != proposal or count_tickets() != proof["ticket_count"]:
        raise RuntimeError("Restart changed a completed confirmation or duplicated a ticket")
    pending = json.loads(Path("/proof/pending.json").read_text())
    proposal = pending["proposal"]
    with connect() as connection:
        row = connection.execute(
            "SELECT to_jsonb(p) FROM agent.proposals p "
            "WHERE namespace = %s AND proposal_id = %s AND version = %s",
            (namespace(), proposal["proposal_id"], proposal["version"]),
        ).fetchone()
        stale = StoredProposal.model_validate(row[0])
        if stale.status != "confirming":
            raise RuntimeError("Pending confirmation did not survive the restart")
        connection.execute(
            "UPDATE agent.proposals SET lease_until = now() - interval '1 second' "
            "WHERE namespace = %s AND proposal_id = %s AND version = %s",
            (namespace(), proposal["proposal_id"], proposal["version"]),
        )
    status, recovered = call(
        AGENT,
        "POST",
        "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
        client_tokens()[pending["user_id"]],
        confirm_body(proposal),
    )
    if (
        status != 200
        or recovered["status"] != "created"
        or recovered["ticket"]["ticket_id"] != pending["ticket_id"]
        or count_tickets() != proof["ticket_count"]
    ):
        raise RuntimeError("Restart recovery failed or duplicated a committed write")
    try:
        finish(stale, Ticket.model_validate(recovered["ticket"]))
    except HTTPException as error:
        if error.status_code != 409:
            raise
    else:
        raise RuntimeError("Stale executor overwrote a recovered confirmation")
    print("Restart preserved confirmation and exactly one ticket")


def main() -> int:
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(DomainHTTPTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.wasSuccessful():
        path = Path("/proof/restart.json")
        proof = json.loads(path.read_text())
        proof["ticket_count"] = count_tickets()
        path.write_text(json.dumps(proof))
    Path("/proof/result.json").write_text(
        json.dumps(
            {
                "tests_run": result.testsRun,
                "failures": len(result.failures),
                "errors": len(result.errors),
                "successful": result.wasSuccessful(),
            }
        )
    )
    return int(not result.wasSuccessful())


if __name__ == "__main__":
    sys.exit(main())
