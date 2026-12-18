import json
import tempfile
import unittest
import uuid
from pathlib import Path

from nimbusdesk.platform.config import ConfigError
from nimbusdesk.platform.seed import DOCUMENT_SCHEMA, read_documents, read_domain, validate_record


class SeedValidationTests(unittest.TestCase):
    def test_document_accepts_unseen_ids_and_changed_values(self) -> None:
        document = {
            "document_id": uuid.uuid4().hex,
            "version": 19,
            "title": "New policy",
            "text": "A previously unseen limit is 3877 units.",
            "scope": "public",
            "tenant_id": None,
            "status": "current",
            "source_kind": "generated-test",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "knowledge.jsonl"
            path.write_text(json.dumps(document))
            self.assertEqual(read_documents(path), [document])

    def test_document_rejects_malformed_metadata_and_evaluator_fields(self) -> None:
        document = {
            "document_id": "new",
            "version": 1,
            "title": "Title",
            "text": "Body",
            "scope": "public",
            "tenant_id": None,
            "status": "current",
            "source_kind": "test",
        }
        for field, value in [("version", True), ("title", ""), ("expected_answer", "answer")]:
            with self.subTest(field=field):
                invalid = {**document, field: value}
                with self.assertRaises(ConfigError):
                    validate_record(invalid, DOCUMENT_SCHEMA, "document")

    def test_state_schema_and_collections_are_validated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = {
                "schema_version": 1,
                "accounts": [],
                "identities": [],
                "service_statuses": [],
                "tickets": [],
            }
            path.write_text(json.dumps(state))
            self.assertEqual(
                read_domain(path), {key: [] for key in state if key != "schema_version"}
            )
            state["schema_version"] = True
            path.write_text(json.dumps(state))
            with self.assertRaises(ConfigError):
                read_domain(path)


if __name__ == "__main__":
    unittest.main()
