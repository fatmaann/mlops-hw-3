import json
import os
from pathlib import Path
from urllib.parse import quote

from nimbusdesk.platform.config import ConfigError, load_config, object_value
from nimbusdesk.platform.http_client import TransportError, request_json

HEALTH_URL = "http://127.0.0.1:8080/health"


def model_health(model: str | None) -> dict[str, object]:
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    result: dict[str, object] = {"model": model, "probe": "model_metadata"}
    if not model or not api_key:
        return {**result, "status": "not_configured"}

    base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    try:
        code, metadata = request_json(
            f"{base_url}/models/{quote(model, safe='')}",
            "GET",
            {"Authorization": f"Bearer {api_key}"},
            None,
            timeout=3,
            max_response_bytes=16384,
        )
    except (TransportError, ValueError):
        return {**result, "status": "unavailable", "reason": "provider_response_unavailable"}
    if code != 200:
        reason = {
            401: "credentials_rejected",
            403: "credentials_rejected",
            404: "model_missing_or_no_access",
            429: "rate_limited",
        }.get(code, "provider_http_error")
        return {**result, "status": "unavailable", "http_status": code, "reason": reason}
    if not isinstance(metadata, dict) or metadata.get("id") != model:
        return {**result, "status": "unavailable", "reason": "unexpected_model_metadata"}
    return {**result, "status": "available"}


def main() -> int:
    try:
        code, payload = request_json(HEALTH_URL, "GET", {}, None, timeout=15)
        result = object_value(payload, "Agent health response")
    except (TransportError, ConfigError):
        print(json.dumps({"status": "unavailable", "llm": {"status": "not_checked"}}))
        return 1
    llm: dict[str, object]
    try:
        config = load_config(Path(os.environ.get("CONFIG_FILE", "configs/baseline.json")))
    except ConfigError:
        llm = {"status": "unavailable", "reason": "invalid_model_config"}
    else:
        llm = model_health(config.model)
    result["llm"] = llm
    print(json.dumps(result, ensure_ascii=False))
    return int(code != 200 or llm["status"] == "unavailable")


if __name__ == "__main__":
    raise SystemExit(main())
