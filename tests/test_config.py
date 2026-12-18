import json
import tempfile
import unittest
from pathlib import Path

from nimbusdesk.platform.config import ConfigError, load_config
from tools.configure import configure

ROOT = Path(__file__).resolve().parents[1]


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "config.json"
        self.data = json.loads((ROOT / "configs/baseline.json").read_text())

    def load(self) -> None:
        self.path.write_text(json.dumps(self.data))
        load_config(self.path)

    def test_environment_starts_without_model_or_key(self) -> None:
        self.data["model"] = None
        self.path.write_text(json.dumps(self.data))
        config = load_config(self.path)
        self.assertIsNone(config.model)
        self.assertFalse(config.query_rewrite)

    def test_invalid_inputs_fail_with_actionable_errors(self) -> None:
        for field, value in [
            ("top_k", True),
            ("max_concurrency", 0),
            ("model", ""),
            ("chunk_overlap", self.data["chunk_chars"]),
            ("provider_timeout_seconds", 100000),
            ("query_rewrite", "false"),
        ]:
            with self.subTest(field=field):
                original = self.data[field]
                self.data[field] = value
                with self.assertRaises(ConfigError):
                    self.load()
                self.data[field] = original

    def test_unknown_fields_and_missing_fields_are_rejected(self) -> None:
        self.data["expected_answer"] = "must not reach runtime"
        with self.assertRaises(ConfigError):
            self.load()
        del self.data["expected_answer"]
        del self.data["max_tool_calls"]
        with self.assertRaises(ConfigError):
            self.load()

    def test_fingerprint_ignores_json_format_but_tracks_changes(self) -> None:
        self.path.write_text(json.dumps(self.data))
        original = load_config(self.path).fingerprint
        self.path.write_text(json.dumps(self.data, indent=4, sort_keys=True))
        self.assertEqual(original, load_config(self.path).fingerprint)
        self.data["top_k"] += 1
        self.path.write_text(json.dumps(self.data))
        self.assertNotEqual(original, load_config(self.path).fingerprint)

    def test_rewrite_needs_a_versioned_prompt(self) -> None:
        self.data["query_rewrite"] = True
        with self.assertRaises(ConfigError):
            self.load()


class ConfigureTests(unittest.TestCase):
    def test_creates_private_project_secrets_and_preserves_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env.example").write_text((ROOT / ".env.example").read_text())
            self.assertTrue(configure(root))
            target = root / ".env"
            first = target.read_bytes()
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            values = dict(line.split("=", 1) for line in first.decode().splitlines())
            self.assertEqual(values["OPENAI_API_KEY"], "")
            passwords = [
                values[name]
                for name in ("POSTGRES_PASSWORD", "AGENT_DB_PASSWORD", "DOMAIN_DB_PASSWORD")
            ]
            self.assertTrue(all(len(password) >= 32 for password in passwords))
            self.assertEqual(len(set(passwords)), len(passwords))
            self.assertFalse(configure(root))
            self.assertEqual(target.read_bytes(), first)


if __name__ == "__main__":
    unittest.main()
