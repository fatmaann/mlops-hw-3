import io
import json
import os
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from tools import check_llm_health


class LLMHealthTest(unittest.TestCase):
    def test_command_reports_model_access_separately_and_never_echoes_credentials(self) -> None:
        config_path = Path(__file__).resolve().parents[1] / "configs/baseline.json"
        model = check_llm_health.load_config(config_path).model
        credential = "offline-model-health-fixture"
        calls: list[tuple[str, str | None]] = []
        provider_status = 200
        returned_model = model

        class Fixture(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                calls.append((self.path, self.headers.get("Authorization")))
                if self.path == "/health":
                    code, response = 200, {"status": "available", "service": "agent"}
                else:
                    code, response = provider_status, {"id": returned_model, "detail": credential}
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

            def log_message(self, format: str, *args: object) -> None:
                pass

        with HTTPServer(("127.0.0.1", 0), Fixture) as server:
            thread = Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
            )
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_port}"
            try:
                for code, returned_model, key, status, reason in (
                    (200, model, "", "not_configured", None),
                    (200, model, credential, "available", None),
                    (
                        200,
                        "different-model",
                        credential,
                        "unavailable",
                        "unexpected_model_metadata",
                    ),
                    (401, None, credential, "unavailable", "credentials_rejected"),
                    (404, None, credential, "unavailable", "model_missing_or_no_access"),
                    (503, None, credential, "unavailable", "provider_http_error"),
                ):
                    with self.subTest(code=code, status=status, reason=reason):
                        provider_status = code
                        calls.clear()
                        output = io.StringIO()
                        environment = {
                            "CONFIG_FILE": str(config_path),
                            "OPENAI_API_KEY": key,
                            "OPENAI_BASE_URL": base_url + "/v1",
                        }
                        with (
                            patch.dict(os.environ, environment),
                            patch.object(check_llm_health, "HEALTH_URL", base_url + "/health"),
                            redirect_stdout(output),
                        ):
                            exit_code = check_llm_health.main()
                        response = json.loads(output.getvalue())
                        self.assertEqual(response["status"], "available")
                        self.assertEqual(response["llm"]["status"], status)
                        self.assertEqual(response["llm"].get("reason"), reason)
                        self.assertEqual(exit_code, int(status == "unavailable"))
                        self.assertNotIn(credential, output.getvalue())
                        expected_calls = [("/health", None)]
                        if key:
                            expected_calls.append((f"/v1/models/{model}", f"Bearer {key}"))
                        self.assertEqual(calls, expected_calls)
            finally:
                server.shutdown()
                thread.join()
