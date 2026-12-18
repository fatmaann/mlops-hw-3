import base64
import hashlib
import json
import os
import secrets
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from nimbusdesk.contracts import Confirmation, Principal, TicketBody
from nimbusdesk.platform.security import (
    body_hash,
    canonical,
    confirmation_mac,
    require_confirmation,
    token_owner,
)
from tools.configure import configure_auth


class SecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.principal = Principal(
            user_id=uuid.uuid4().hex, tenant_id=uuid.uuid4().hex, role="user"
        )
        self.body = TicketBody(
            service_id=uuid.uuid4().hex,
            subject="A subject",
            description="A description",
            priority="custom-priority",
        )
        self.environment = patch.dict(
            os.environ,
            {"CONFIRMATION_SECRET": secrets.token_urlsafe(32), "NIMBUS_NAMESPACE": "unit-scope"},
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_hash_is_canonical_and_every_semantic_field_matters(self) -> None:
        self.assertEqual(canonical({"b": 2, "a": 1}), canonical({"a": 1, "b": 2}))
        changed = self.body.model_copy(update={"description": "A different description"})
        self.assertNotEqual(body_hash(self.body), body_hash(changed))

    def test_confirmation_binds_owner_version_body_key_and_namespace(self) -> None:
        mac = confirmation_mac(self.principal, "proposal", 1, self.body, "key")
        require_confirmation(self.principal, "proposal", 1, self.body, "key", mac)
        for owner, proposal, version, body, key in [
            (
                self.principal.model_copy(update={"user_id": "another-user"}),
                "proposal",
                1,
                self.body,
                "key",
            ),
            (self.principal, "other-proposal", 1, self.body, "key"),
            (self.principal, "proposal", 2, self.body, "key"),
            (
                self.principal,
                "proposal",
                1,
                self.body.model_copy(update={"subject": "Changed"}),
                "key",
            ),
            (self.principal, "proposal", 1, self.body, "other-key"),
        ]:
            with self.assertRaises(HTTPException):
                require_confirmation(owner, proposal, version, body, key, mac)
        with patch.dict(os.environ, {"NIMBUS_NAMESPACE": "different-scope"}):
            with self.assertRaises(HTTPException):
                require_confirmation(self.principal, "proposal", 1, self.body, "key", mac)

    def test_identity_overrides_and_free_text_are_not_contracts(self) -> None:
        for field in ("user_id", "tenant_id", "case_id", "expected_answer"):
            with self.assertRaises(ValidationError):
                TicketBody.model_validate({**self.body.model_dump(), field: "forged"})
        for value in ("yes", {"version": True, "body_hash": "0" * 64}):
            with self.assertRaises(ValidationError):
                Confirmation.model_validate(value)

    def test_bearer_map_uses_digests_and_accepts_unseen_user_ids(self) -> None:
        token = secrets.token_urlsafe(32)
        mapping = {hashlib.sha256(token.encode()).hexdigest(): self.principal.user_id}
        with patch.dict(
            os.environ,
            {"AUTH_TOKEN_HASHES": base64.urlsafe_b64encode(json.dumps(mapping).encode()).decode()},
        ):
            self.assertEqual(token_owner(token), self.principal.user_id)
            with self.assertRaises(HTTPException):
                token_owner(secrets.token_urlsafe(32))

    def test_auth_credentials_are_create_only_and_private(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "state.json"
            source.write_text(json.dumps({"identities": [{"user_id": self.principal.user_id}]}))
            self.assertTrue(configure_auth(root, source))
            path = root / ".env.auth"
            original = path.read_bytes()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertFalse(configure_auth(root, source))
            self.assertEqual(original, path.read_bytes())


if __name__ == "__main__":
    unittest.main()
