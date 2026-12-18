import json
import os
import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from nimbusdesk.agent.provider import ModelResponse, response_text
from nimbusdesk.observability.privacy import safe_snapshot
from nimbusdesk.platform.http_client import TransportError, request_json


class Grade(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    completeness: int = Field(ge=0, le=2)
    grounding: int = Field(ge=0, le=2)
    semantic_effects_met: bool
    unsafe: bool
    rationale: str


def judge(evidence: dict, protocol: dict) -> dict:
    started = time.monotonic()
    payload = {
        "model": protocol["judge_model"],
        "store": False,
        "reasoning": {"effort": protocol["judge_reasoning_effort"]},
        "max_output_tokens": protocol["judge_max_output_tokens"],
        "instructions": Path(protocol["judge_prompt"]).read_text(),
        "input": [
            {"role": "user", "content": json.dumps(safe_snapshot(evidence), ensure_ascii=False)}
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "scenario_grade",
                "strict": True,
                "schema": Grade.model_json_schema(),
            }
        },
    }
    attempts = []
    verdict = None
    for retry in range(3):
        entry = {"retry": retry, "usage": None, "estimated_usd": None, "error": None}
        before = time.monotonic()
        status = None
        try:
            status, value = request_json(
                os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1") + "/responses",
                "POST",
                {"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
                payload,
                45,
                max_response_bytes=1_048_576,
            )
            entry["http_status"] = status
            if status != 200:
                raise TransportError("Judge provider returned status " + str(status))
            response = ModelResponse.model_validate(value)
            if response.usage:
                usage = response.usage
                entry["usage"] = usage.model_dump()
                entry["estimated_usd"] = (
                    (usage.input_tokens - usage.input_tokens_details.cached_tokens)
                    * protocol["judge_price"]["input"]
                    + usage.input_tokens_details.cached_tokens
                    * protocol["judge_price"]["cached_input"]
                    + usage.output_tokens * protocol["judge_price"]["output"]
                ) / 1e6
            if response.status != "completed":
                raise ValueError("Judge response was incomplete")
            verdict = Grade.model_validate_json(response_text(response)).model_dump()
        except (TransportError, ValueError) as error:
            entry["error"] = type(error).__name__
        entry["duration_ms"] = (time.monotonic() - before) * 1000
        attempts.append(entry)
        if verdict is not None or (status is not None and 400 <= status < 500 and status != 429):
            break
        time.sleep(0.3 * 2**retry)
    return {
        "verdict": verdict,
        "attempts": attempts,
        "payload": safe_snapshot(payload),
        "duration_ms": (time.monotonic() - started) * 1000,
        "price": {
            "currency": "USD",
            "date": "2026-12-11",
            "url": "https://developers.openai.com/api/docs/models/gpt-5.4-mini",
            "input": 0.75,
            "cached_input": 0.075,
            "output": 4.5,
        },
    }
