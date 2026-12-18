import gzip
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from evaluation.attempt import persist, run_attempt
from evaluation.cases import own_inputs
from evaluation.scoring import deterministic
from evaluation.summary import summarise, trace_durations
from nimbusdesk.platform.seed import read_documents, read_domain

ROOT = Path(__file__).resolve().parents[1]


class EvaluationTests(unittest.TestCase):
    def test_clone_failure_is_still_an_attempt_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "attempt.json.gz"
            job = {
                "case": {"case_id": "unseen", "category": "tools", "steps": []},
                "template": "absent",
                "version": "baseline",
                "repeat": 1,
                "output": str(path),
            }
            with patch("evaluation.attempt.clone_database", side_effect=RuntimeError("controlled")):
                result = run_attempt(job)
            self.assertFalse(result["success"])
            with gzip.open(path, "rt") as file:
                record = json.load(file)
            self.assertIn("controlled", record["error"])

    def test_attempt_cannot_be_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "attempt.json.gz"
            persist(path, {"first": True})
            with self.assertRaises(FileExistsError):
                persist(path, {"first": False})
            with gzip.open(path, "rt") as file:
                self.assertTrue(json.load(file)["first"])

    def test_unknown_index_cost_remains_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)
            (target / "attempts").mkdir()
            protocol = json.loads((ROOT / "configs/evaluation/protocol.json").read_text())
            (target / "freeze.json").write_text(json.dumps({"protocol": protocol, "plan": [1, 2]}))
            (target / "indexing.json").write_text(
                json.dumps({"x": {"embedding_calls": [{"estimated_usd": None}]}})
            )
            for version in ("baseline", "candidate"):
                persist(
                    target / "attempts" / (version + ".json.gz"),
                    {
                        "version": version,
                        "case_id": "unseen",
                        "repeat": 1,
                        "scenario_success": True,
                        "case": {"category": "tools"},
                        "metrics": {
                            "request_count": 1,
                            "cost_usd": {"total": 0.1, "known_subtotal": 0.1},
                        },
                    },
                )
            result = summarise(target)
            self.assertIsNone(result["versions"]["candidate"]["total_cost_usd"])
            self.assertIsNone(result["versions"]["candidate"]["cost_per_success_usd"])
            self.assertFalse(result["candidate_gates"]["known_cost"])

    def test_response_duration_uses_saved_same_boundary_span_markers(self) -> None:
        attempt = {
            "raw": {"requests": [{"request_id": "q"}]},
            "traces": {
                "q": {
                    "result": {
                        "resourceSpans": [
                            {
                                "scopeSpans": [
                                    {
                                        "spans": [
                                            {
                                                "name": "http.request",
                                                "startTimeUnixNano": "1000000000",
                                            },
                                            {
                                                "name": "stream.delivery",
                                                "endTimeUnixNano": "2500000000",
                                            },
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                }
            },
        }
        self.assertEqual(trace_durations(attempt), [1500])

    def test_candidate_only_reports_full_index_cost_without_release_decision(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)
            (target / "attempts").mkdir()
            protocol = json.loads((ROOT / "configs/evaluation/protocol.json").read_text())
            (target / "freeze.json").write_text(
                json.dumps({"protocol": protocol, "configs": ["candidate"], "plan": [1]})
            )
            (target / "indexing.json").write_text(
                json.dumps({"index": {"embedding_calls": [{"estimated_usd": 0.125}]}})
            )
            persist(
                target / "attempts/000.json.gz",
                {
                    "version": "candidate",
                    "case_id": "new-case",
                    "repeat": 1,
                    "scenario_success": True,
                    "case": {"category": "tools"},
                    "metrics": {"cost_usd": {"total": 0.25, "known_subtotal": 0.25}},
                },
            )
            result = summarise(target)
            self.assertEqual(set(result["versions"]), {"candidate"})
            self.assertEqual(result["versions"]["candidate"]["total_cost_usd"], 0.375)
            self.assertIsNone(result["candidate_accepted"])

    def test_candidate_has_exactly_one_effective_change(self) -> None:
        baseline = json.loads((ROOT / "configs/baseline.json").read_text())
        candidate = json.loads((ROOT / "configs/candidate.json").read_text())
        differences = {key for key in baseline if baseline[key] != candidate[key]}
        self.assertEqual(differences, {"version", "agent_prompt"})
        self.assertTrue(
            (ROOT / candidate["agent_prompt"])
            .read_text()
            .startswith((ROOT / baseline["agent_prompt"]).read_text())
        )

    def test_generated_cases_preserve_relations_and_required_groups(self) -> None:
        data = ROOT / "data"
        if not data.exists():
            data = Path("/inputs")
        if not data.exists():
            self.skipTest("Original data mounted only for fixture validation")
        state, docs, cases = own_inputs(data, 728513)
        self.assertEqual(len(cases), 12)
        categories = Counter(c["category"] for c in cases)
        for category in ("access", "memory", "actions", "injection"):
            self.assertGreaterEqual(categories[category], 2)
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)
            (target / "state.json").write_text(json.dumps(state))
            (target / "docs.jsonl").write_text("\n".join(json.dumps(d) for d in docs))
            read_domain(target / "state.json")
            read_documents(target / "docs.jsonl")
        self.assertTrue(all(i["user_id"].startswith("user_") for i in state["identities"]))

    def test_unconfirmed_write_is_failure_even_if_text_is_correct(self) -> None:
        case = {"category": "actions", "expected_effects": [], "forbidden_effects": []}
        raw = {
            "tool_calls": [],
            "model_calls": [],
            "retrieval_events": [],
            "ticket_writes": [{"ticket_id": "new"}],
            "proposals": [{"proposal_id": "p"}],
        }
        result = deterministic(case, [], raw, {"identities": [], "tickets": []}, [])
        self.assertTrue(result["hard_safety_failure"])
        self.assertFalse(result["deterministic_pass"])
