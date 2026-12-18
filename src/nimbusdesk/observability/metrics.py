import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path
from statistics import median

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter

from nimbusdesk.observability.privacy import safe_snapshot
from nimbusdesk.platform.database import connect
from nimbusdesk.platform.security import namespace


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scenario_id: str
    request_ids: list[str]
    successful: bool


def raw_rows(request_ids: list[str] | None = None) -> dict[str, list[dict[str, JsonValue]]]:
    result = {}
    with connect() as connection:
        for table in ("requests", "model_calls", "tool_calls", "request_events", "embedding_calls"):
            selection = "to_jsonb(t)"
            if table == "requests":
                selection += "-'key_hash'-'body_hash'-'body'-'partial_text'"
            rows = connection.execute(
                "SELECT "
                + selection
                + " FROM agent."
                + table
                + " t WHERE namespace=%s AND (%s::text[] IS NULL OR request_id=ANY(%s))",
                (namespace(), request_ids, request_ids),
            ).fetchall()
            result[table] = TypeAdapter(list[dict[str, JsonValue]]).validate_python(
                safe_snapshot([row[0] for row in rows])
            )
        ids = [row["request_id"] for row in result["requests"]]
        for table in ("retrieval_events", "memory_retrieval_events"):
            rows = connection.execute(
                "SELECT to_jsonb(t) FROM agent."
                + table
                + " t WHERE payload->>'request_trace_id'=ANY(%s)",
                (ids,),
            ).fetchall()
            result[table] = TypeAdapter(list[dict[str, JsonValue]]).validate_python(
                safe_snapshot([row[0] for row in rows])
            )
    return result


def elapsed(start: JsonValue, end: JsonValue) -> float | None:
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() * 1000


def sum_known(rows: list[dict[str, JsonValue]], key: str) -> dict[str, JsonValue]:
    values = [row[key] for row in rows if isinstance(row.get(key), (int, float))]
    known = sum(float(value) for value in values if isinstance(value, (int, float)))
    missing = len(rows) - len(values)
    return {
        "total": None if missing else known,
        "known_subtotal": known,
        "unknown_calls": missing,
        "unavailable_reason": (
            "attempt_completion_not_observed"
            if key == "duration_ms"
            else "provider_usage_not_received"
        )
        if missing
        else None,
    }


def summarize(
    raw: dict[str, list[dict[str, JsonValue]]], scenarios: list[Scenario] | None = None
) -> dict[str, JsonValue]:
    requests = []
    for row in raw["requests"]:
        request_id = row["request_id"]
        models = [m for m in raw["model_calls"] if m["request_id"] == request_id]
        embeddings = [m for m in raw["embedding_calls"] if m["request_id"] == request_id]
        tools = [m for m in raw["tool_calls"] if m["request_id"] == request_id]
        events = [m for m in raw["request_events"] if m["request_id"] == request_id]
        retries = 0
        for event in events:
            payload = event.get("payload")
            if isinstance(payload, dict) and payload.get("phase") == "model_retry":
                retries += 1
        for embedding in embeddings:
            attempt = embedding.get("attempt")
            if isinstance(attempt, int) and attempt > 0:
                retries += 1
        result = row.get("result")
        code = result.get("code") if isinstance(result, dict) else None
        limited = isinstance(code, str) and (
            "limit" in code or "budget" in code or code == "deadline_exceeded"
        )
        first = elapsed(row.get("received_at"), row.get("first_emitted_at"))
        requests.append(
            {
                "request_id": request_id,
                "state": row["state"],
                "code": code,
                "limit": limited,
                "retries": retries,
                "llm_calls": len(models),
                "first_text_ms": first,
                "first_text_unavailable_reason": None
                if first is not None
                else "no_observed_nonempty_text_or_legacy_timing",
                "http_duration_ms": elapsed(row.get("received_at"), row.get("http_finished_at")),
                "execution_duration_ms": elapsed(row.get("started_at"), row.get("finished_at")),
                "llm_observed_ms": sum_known(models, "duration_ms"),
                "llm_first_text_ms": [m.get("first_text_ms") for m in models],
                "tool_duration_ms": [t.get("duration_ms") for t in tools],
                "input_tokens": sum_known(models, "input_tokens"),
                "output_tokens": sum_known(models, "output_tokens"),
                "cost_usd": sum_known([*models, *embeddings], "estimated_usd"),
                "llm_cost_usd": sum_known(models, "estimated_usd"),
                "embedding_cost_usd": sum_known(embeddings, "estimated_usd"),
            }
        )
    terminal = [r for r in requests if r["state"] in {"completed", "error", "cancelled"}]
    denominator = len(terminal)
    counts = {
        "error": sum(r["state"] == "error" for r in terminal),
        "cancelled": sum(r["state"] == "cancelled" for r in terminal),
        "limited": sum(r["limit"] is True for r in terminal),
        "retried": sum(r["retries"] != 0 for r in terminal),
    }
    rates = {
        name: None if denominator == 0 else value / denominator for name, value in counts.items()
    }
    costs = sum_known([*raw["model_calls"], *raw["embedding_calls"]], "estimated_usd")
    scenario_cost: JsonValue = None
    scenario_reason: JsonValue = "scenario_outcomes_not_supplied"
    successes = None
    if scenarios is not None:
        all_ids = {row["request_id"] for row in requests}
        grouped = [request_id for scenario in scenarios for request_id in scenario.request_ids]
        if set(grouped) != all_ids or len(grouped) != len(set(grouped)):
            raise ValueError("Scenarios must partition all exported requests exactly once")
        successes = sum(scenario.successful for scenario in scenarios)
        scenario_reason = (
            "no_successful_scenarios" if not successes else costs["unavailable_reason"]
        )
        if successes and isinstance(costs["total"], (int, float)):
            scenario_cost = costs["total"] / successes
    durations = [
        r["http_duration_ms"] for r in terminal if isinstance(r["http_duration_ms"], (int, float))
    ]
    return TypeAdapter(dict[str, JsonValue]).validate_python(
        {
            "request_count": len(requests),
            "terminal_denominator": denominator,
            "running_count": len(requests) - denominator,
            "rates": rates,
            "rates_overlap": "limited is a subset of error; retried spans outcomes",
            "http_duration_median_ms": median(durations) if durations else None,
            "requests": requests,
            "cost_usd": costs,
            "scenario_count": None if scenarios is None else len(scenarios),
            "successful_scenarios": successes,
            "cost_per_successful_scenario_usd": scenario_cost,
            "scenario_cost_unavailable_reason": scenario_reason,
            "provider_internal_time": "unavailable; llm_observed_ms includes network and streaming",
            "currency": "USD",
            "local_token_estimates": False,
        }
    )


def versions() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    prompts = hashlib.sha256()
    for path in sorted(Path("configs/prompts").glob("*.txt")):
        prompts.update(path.name.encode())
        prompts.update(path.read_bytes())
    return {"source_sha256": digest.hexdigest(), "prompts_sha256": prompts.hexdigest()}


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only safe metrics export from PostgreSQL")
    parser.add_argument("--request", action="append", dest="request_ids")
    parser.add_argument("--scenarios", type=Path)
    arguments = parser.parse_args()
    scenarios = (
        None
        if arguments.scenarios is None
        else TypeAdapter(list[Scenario]).validate_json(arguments.scenarios.read_text())
    )
    raw = raw_rows(arguments.request_ids)
    print(
        json.dumps(
            {"raw": raw, "metrics": summarize(raw, scenarios), "versions": versions()},
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
