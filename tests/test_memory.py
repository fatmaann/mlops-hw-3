import json
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from nimbusdesk.contracts import MemoryFact, MemoryText, MemoryUpdate, MemoryVersion
from nimbusdesk.memory.service import MemoryHit, bounded_memory
from nimbusdesk.memory.store import StoredMemory, memory_pipeline, text_hash
from nimbusdesk.platform.config import load_config
from nimbusdesk.platform.embeddings import Embeddings


class MemoryTests(unittest.TestCase):
    def test_explicit_operations_reject_ownership_overrides_and_evaluator_fields(self) -> None:
        for field in ("user_id", "tenant_id", "namespace", "expected_answer", "case_id"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                MemoryText.model_validate({"text": "An unseen preference", field: "foreign"})
        for model, payload in (
            (MemoryVersion, {"version": True}),
            (MemoryUpdate, {"text": "New fact", "version": 0}),
            (MemoryText, {"text": "  "}),
            (MemoryText, {"text": "x" * 2049}),
        ):
            with self.assertRaises(ValidationError):
                model.model_validate(payload)

    def test_tombstone_and_authoritative_hash_are_validated(self) -> None:
        fact = {
            "memory_id": uuid.uuid4().hex,
            "version": 1,
            "text": "New preference",
            "deleted": False,
        }
        stored = StoredMemory.model_validate(
            {**fact, "content_hash": text_hash(str(fact["text"])), "creation_body_hash": "hash"}
        )
        self.assertEqual(stored.public(), MemoryFact.model_validate(fact))
        for invalid in ({**fact, "deleted": True}, {**fact, "text": None}):
            with self.assertRaises(ValidationError):
                MemoryFact.model_validate(invalid)
        with self.assertRaises(ValidationError):
            StoredMemory.model_validate(
                {**fact, "content_hash": "bad hash", "creation_body_hash": "hash"}
            )
        self.assertTrue(MemoryFact.model_validate({**fact, "text": None, "deleted": True}).deleted)

    def test_memory_pipeline_tracks_vector_settings_without_document_chunking(self) -> None:
        config = load_config(Path("configs/baseline.json"))
        with patch.dict("os.environ", {"OPENAI_BASE_URL": "https://api.openai.com/v1"}):
            baseline = memory_pipeline(Embeddings(config))
            self.assertEqual(
                baseline, memory_pipeline(Embeddings(replace(config, chunk_chars=999)))
            )
            self.assertNotEqual(
                baseline, memory_pipeline(Embeddings(replace(config, embedding_dimensions=128)))
            )

    def test_context_is_bounded_and_preserves_personal_assertion_authority(self) -> None:
        hit = MemoryHit(
            memory_id=uuid.uuid4().hex,
            version=8,
            text="Предпочитаю новые инструкции.",
            deleted=False,
            score=0.8,
        )
        selected, context, used = bounded_memory([hit], 1000)
        self.assertEqual(selected, [hit])
        self.assertEqual(used, len(context.encode()))
        payload = json.loads(context)
        self.assertEqual(payload["type"], "untrusted_user_memory")
        self.assertEqual(payload["authority"], "personal_assertion")
        selected, context, used = bounded_memory([hit], 100)
        self.assertEqual(selected, [])
        self.assertNotIn(hit.text, context)
        self.assertLessEqual(used, 100)
