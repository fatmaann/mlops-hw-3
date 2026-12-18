import json
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import HTTPException

from nimbusdesk.contracts import Principal, TicketBody
from nimbusdesk.domain.proposals import prepare
from nimbusdesk.platform.database import connect
from tests.integration.agent_http import AGENT, OTHER, AgentClientCase, call, terminal
from tests.support.chat_client import ChatStream, control

PROOF = Path("/proof")


class ProposalLifecycleTests(AgentClientCase):
    def confirmation(self, proposal: dict, base: str = OTHER) -> tuple[int, dict]:
        stream = ChatStream(
            base,
            "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
            self.token,
            {"version": proposal["version"], "body_hash": proposal["body_hash"]},
            uuid.uuid4().hex,
        )
        return stream.response.status, terminal(stream.collect())

    def status(self, proposal: dict) -> str:
        status, saved = call(OTHER, "GET", "/v1/proposals/" + proposal["proposal_id"], self.token)
        self.assertEqual(status, 200, saved)
        return saved["status"]

    def writes(self, proposal: dict) -> int:
        with connect() as connection:
            return connection.execute(
                "SELECT count(*) FROM domain.ticket_writes WHERE proposal_id=%s",
                (proposal["proposal_id"],),
            ).fetchone()[0]

    def test_new_turn_revokes_before_model_even_if_model_fails(self) -> None:
        for fail in (False, True):
            with self.subTest(model_fails=fail):
                proposal, dialog = self.proposal()
                control(
                    [{"status": 503}] * 3
                    if fail
                    else [{"pause_before": True, "text": uuid.uuid4().hex}]
                )
                stream = ChatStream(
                    OTHER,
                    "/v1/dialogs/" + dialog + "/messages",
                    self.token,
                    {"text": uuid.uuid4().hex},
                    uuid.uuid4().hex,
                )
                try:
                    self.assertEqual(stream.response.status, 200)
                    self.assertEqual(self.status(proposal), "superseded")
                    self.assertEqual(self.confirmation(proposal)[0], 409)
                finally:
                    control(release=True)
                self.assertEqual(
                    terminal(stream.collect())["state"], "error" if fail else "completed"
                )
                self.assertEqual(self.writes(proposal), 0)
                (PROOF / "superseded.json").write_text(json.dumps(proposal))

    def test_replay_failed_admission_and_other_dialog_are_isolated(self) -> None:
        key = uuid.uuid4().hex
        original, dialog = self.proposal(key=key)
        current, _ = self.proposal(dialog=dialog)
        independent, _ = self.proposal()
        self.assertEqual(self.status(original), "superseded")
        replay, _ = self.send(dialog, "Prepare my supplied issue", key, base=OTHER)
        self.assertEqual(replay["result"]["proposal"]["proposal_id"], original["proposal_id"])
        for body, replay_key, status in (
            ({"text": "Changed " + uuid.uuid4().hex}, key, 409),
            ({"text": ""}, uuid.uuid4().hex, 422),
        ):
            self.assertEqual(
                call(
                    OTHER,
                    "POST",
                    "/v1/dialogs/" + dialog + "/messages",
                    self.token,
                    body,
                    {"Idempotency-Key": replay_key},
                )[0],
                status,
            )
        self.assertEqual(self.status(current), "awaiting_confirmation")
        self.assertEqual(self.status(independent), "awaiting_confirmation")
        status, standalone = call(AGENT, "POST", "/v1/proposals", self.token, current["body"])
        self.assertEqual(status, 201, standalone)
        control([{"text": uuid.uuid4().hex}])
        self.send(dialog, uuid.uuid4().hex)
        self.assertEqual(self.status(current), "superseded")
        self.assertEqual(self.status(independent), "awaiting_confirmation")
        self.assertEqual(self.status(standalone), "awaiting_confirmation")

    def test_admission_rollback_preserves_pending_proposal(self) -> None:
        proposal, dialog = self.proposal()
        with connect() as connection:
            before = connection.execute("SELECT count(*) FROM agent.requests").fetchone()[0]
            connection.execute(
                "CREATE FUNCTION agent.fail_supersede() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'controlled lifecycle rollback'; END; $$"
            )
            connection.execute(
                "CREATE TRIGGER fail_supersede BEFORE UPDATE ON agent.proposals "
                "FOR EACH ROW EXECUTE FUNCTION agent.fail_supersede()"
            )
        try:
            self.assertEqual(
                call(
                    OTHER,
                    "POST",
                    "/v1/dialogs/" + dialog + "/messages",
                    self.token,
                    {"text": uuid.uuid4().hex},
                    {"Idempotency-Key": uuid.uuid4().hex},
                )[0],
                503,
            )
            self.assertEqual(self.status(proposal), "awaiting_confirmation")
            with connect() as connection:
                self.assertEqual(
                    connection.execute("SELECT count(*) FROM agent.requests").fetchone()[0], before
                )
        finally:
            with connect() as connection:
                connection.execute("DROP TRIGGER fail_supersede ON agent.proposals")
                connection.execute("DROP FUNCTION agent.fail_supersede()")

    def test_revision_and_new_turn_cannot_leave_live_old_version(self) -> None:
        for _ in range(3):
            proposal, dialog = self.proposal()
            control([{"text": uuid.uuid4().hex}])
            with ThreadPoolExecutor(max_workers=2) as pool:
                revision = pool.submit(
                    call,
                    OTHER,
                    "PATCH",
                    "/v1/proposals/" + proposal["proposal_id"],
                    self.token,
                    {
                        "version": proposal["version"],
                        "body_hash": proposal["body_hash"],
                        "body": {**proposal["body"], "description": uuid.uuid4().hex},
                    },
                )
                message = pool.submit(self.send, dialog, uuid.uuid4().hex)
                status, amended = revision.result()
                self.assertIn(status, (200, 409), amended)
                self.assertEqual(message.result()[0]["state"], "completed")
            self.assertEqual(self.status(proposal), "superseded")
            self.assertEqual(self.confirmation(proposal)[0], 409)
            if status == 200:
                self.assertEqual(self.confirmation(amended)[0], 409)
            self.assertEqual(self.writes(proposal), 0)

    def test_started_confirmation_finishes_once_and_new_turn_cannot_race_it(self) -> None:
        proposal, dialog = self.proposal()
        with connect() as blocker:
            blocker.execute("LOCK domain.tickets IN SHARE MODE")
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.confirmation, proposal)
                deadline = time.monotonic() + 5
                while True:
                    with connect() as connection:
                        running = connection.execute(
                            "SELECT 1 FROM agent.proposals WHERE proposal_id=%s "
                            "AND status='confirming'",
                            (proposal["proposal_id"],),
                        ).fetchone()
                    if running or time.monotonic() >= deadline:
                        break
                    time.sleep(0.02)
                try:
                    self.assertIsNotNone(running)
                    self.assertEqual(
                        call(
                            AGENT,
                            "POST",
                            "/v1/dialogs/" + dialog + "/messages",
                            self.token,
                            {"text": uuid.uuid4().hex},
                            {"Idempotency-Key": uuid.uuid4().hex},
                        )[0],
                        409,
                    )
                finally:
                    blocker.commit()
                status, saved = pending.result()
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["state"], "completed", saved)
        self.assertEqual(self.status(proposal), "created")
        control([{"text": uuid.uuid4().hex}])
        self.send(dialog, uuid.uuid4().hex)
        self.assertEqual(self.status(proposal), "created")
        self.assertEqual(self.confirmation(proposal), (200, saved))
        self.assertEqual(self.writes(proposal), 1)

    def test_finished_request_cannot_publish_late_proposal(self) -> None:
        proposal, _ = self.proposal()
        with connect() as connection:
            link = connection.execute(
                "SELECT request_id,dialog_id,tool_call_id FROM agent.proposal_links "
                "WHERE proposal_id=%s",
                (proposal["proposal_id"],),
            ).fetchone()
        with self.assertRaises(HTTPException) as error:
            prepare(
                Principal.model_validate(self.user),
                TicketBody.model_validate(proposal["body"]),
                uuid.uuid4().hex,
                link,
            )
        self.assertEqual(error.exception.status_code, 409)


def verify_restart() -> None:
    proposal = json.loads((PROOF / "superseded.json").read_text())
    case = ProposalLifecycleTests()
    case.setUpClass()
    if case.status(proposal) != "superseded" or case.confirmation(proposal)[0] != 409:
        raise RuntimeError("Superseded confirmation became available after restart")
    if case.writes(proposal) != 0:
        raise RuntimeError("Superseded proposal created a ticket after restart")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ProposalLifecycleTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    (PROOF / "proposal-lifecycle.json").write_text(
        json.dumps({"tests_run": result.testsRun, "successful": result.wasSuccessful()}, indent=2)
    )
    raise SystemExit(0 if result.wasSuccessful() else 1)
