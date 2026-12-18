import json
import os
import sys
import uuid
from pathlib import Path

from nimbusdesk.platform.config import load_config
from tests.integration.agent_http import AGENT, AgentClientCase, call, terminal
from tests.support.chat_client import ChatStream, control
from tests.support.verification import PROOF, evidence, save


class ReleaseCheck(AgentClientCase):
    def confirm(self, proposal: dict) -> tuple[int, dict]:
        stream = ChatStream(
            AGENT,
            "/v1/proposals/" + proposal["proposal_id"] + "/confirm",
            self.token,
            {"version": proposal["version"], "body_hash": proposal["body_hash"]},
            uuid.uuid4().hex,
        )
        status, events = stream.response.status, stream.collect()
        result = terminal(events)
        return status, result

    def preserved(self, state: dict) -> None:
        status, history = call(
            AGENT, "GET", "/v1/dialogs/" + state["dialog"] + "/messages", self.token
        )
        self.assertEqual(status, 200, history)
        self.assertTrue(any(state["marker"] in m["text"] for m in history["messages"]))
        status, fact = call(AGENT, "GET", "/v1/memories/" + state["fact"]["memory_id"], self.token)
        self.assertEqual(status, 200, fact)
        self.assertEqual(fact, state["fact"])

    def run_phase(self, phase: str) -> None:
        config = load_config(Path(os.environ["CONFIG_FILE"]))
        _, health = call(AGENT, "GET", "/health", self.token)
        self.assertEqual(health["config_version"], config.version)
        ids = []
        if phase == "baseline":
            marker, dialog = uuid.uuid4().hex, self.dialog()
            control([{"text": marker}])
            message, _ = self.send(dialog, "Remember this conversation marker " + marker)
            ids.append(message["request_id"])
            status, fact = call(
                AGENT,
                "POST",
                "/v1/memories",
                self.token,
                {"text": "Preference " + marker},
                {"Idempotency-Key": uuid.uuid4().hex},
            )
            self.assertEqual(status, 201, fact)
            created, _ = self.proposal()
            status, receipt = self.confirm(created)
            self.assertEqual(status, 200, receipt)
            self.assertEqual(receipt["state"], "completed", receipt)
            ids.append(receipt["request_id"])
            pending, _ = self.proposal()
            state = {
                "dialog": dialog,
                "marker": marker,
                "fact": fact,
                "created": created,
                "receipt": receipt,
                "pending": pending,
                "phases": [],
            }
        else:
            state = json.loads((PROOF / "release-state.json").read_text())
            self.preserved(state)
            status, replay = self.confirm(state["created"])
            self.assertEqual(status, 200, replay)
            self.assertEqual(replay, state["receipt"])
            if phase == "candidate":
                status, rejected = self.confirm(state["pending"])
                self.assertEqual(status, 409, rejected)
                self.assertIn("configuration changed", str(rejected))
                control([{"text": "Candidate request " + state["marker"]}])
                result, _ = self.send(self.dialog(), "A version verification message")
                self.assertEqual(result["config_fingerprint"], config.fingerprint)
                ids.append(result["request_id"])
                state["candidate_request"] = result
            else:
                candidate = state["candidate_request"]
                status, history = call(
                    AGENT, "GET", "/v1/dialogs/" + candidate["dialog_id"] + "/messages", self.token
                )
                self.assertEqual(status, 200, history)
                self.assertTrue(
                    any(m["request_id"] == candidate["request_id"] for m in history["messages"])
                )
                status, receipt = self.confirm(state["pending"])
                self.assertEqual(status, 200, receipt)
                self.assertEqual(receipt["state"], "completed", receipt)
                ids.append(receipt["request_id"])
                self.assertEqual(self.confirm(state["pending"]), (200, receipt))
                state["pending_receipt"] = receipt
        record = evidence(ids, [{"phase": phase, "health": health}])
        writes = record["raw"]["ticket_writes"]
        self.assertEqual(len(writes), 2 if phase == "rollback" else 1)
        self.assertEqual(
            sum(w["proposal_id"] == state["created"]["proposal_id"] for w in writes), 1
        )
        if phase == "rollback":
            self.assertEqual(
                sum(w["proposal_id"] == state["pending"]["proposal_id"] for w in writes), 1
            )
        else:
            self.assertEqual(
                sum(w["proposal_id"] == state["pending"]["proposal_id"] for w in writes), 0
            )
        state["phases"].append(
            {
                "phase": phase,
                "version": config.version,
                "config_fingerprint": config.fingerprint,
                "writes": len(writes),
            }
        )
        (PROOF / "release-state.json").write_text(json.dumps(state, indent=2))
        save("phase-" + phase, record)
        (PROOF / "result.json").write_text(
            json.dumps(
                {
                    "tests_run": len(state["phases"]),
                    "successful": True,
                    "phases": state["phases"],
                    "provider": "scripted-protocol-only",
                    "semantic_quality_checked": False,
                },
                indent=2,
            )
        )
        print("Verified phase " + phase + " version " + config.version)


if __name__ == "__main__":
    test = ReleaseCheck()
    test.setUpClass()
    test.run_phase(sys.argv[1] if len(sys.argv) > 1 else "baseline")
