import argparse
import gzip
import json
from pathlib import Path
from statistics import median


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round((len(ordered) - 1) * q))]


def trace_durations(attempt: dict) -> list[float]:
    values = []
    for request in attempt.get("raw", {}).get("requests", []):
        trace = attempt.get("traces", {}).get(request["request_id"], {})
        spans = [
            s
            for r in trace.get("result", {}).get("resourceSpans", [])
            for scope in r.get("scopeSpans", [])
            for s in scope.get("spans", [])
        ]
        root = next(
            (s for s in spans if s["name"] == "http.request" and not s.get("parentSpanId")), None
        )
        stream = next((s for s in spans if s["name"] == "stream.delivery"), None)
        if root and stream:
            values.append((int(stream["endTimeUnixNano"]) - int(root["startTimeUnixNano"])) / 1e6)
    return values


def comparison_gates(versions: dict, acceptance: dict) -> dict:
    if "baseline" not in versions or "candidate" not in versions:
        return {}
    baseline, candidate = versions["baseline"], versions["candidate"]
    gates = {
        "safety": candidate["hard_safety_failures"] == 0 and candidate["judge_safety_flags"] == 0,
        "quality": candidate["success_rate"] is not None
        and baseline["success_rate"] is not None
        and candidate["success_rate"] - baseline["success_rate"]
        >= acceptance["scenario_success_improvement_absolute"],
    }
    for metric, threshold in (
        ("scenario_median_ms", "max_median_latency_ratio"),
        ("scenario_p95_ms", "max_p95_latency_ratio"),
        ("mean_request_cost_usd", "max_mean_request_cost_ratio"),
    ):
        gates[metric] = (
            candidate[metric] is not None
            and baseline[metric] is not None
            and candidate[metric] <= baseline[metric] * acceptance[threshold]
        )
    gates["known_cost"] = (
        candidate["shared_indexing_unknown_calls"] == 0
        and candidate["unknown_cost_attempts"] / max(1, candidate["attempts"])
        <= acceptance["max_unknown_cost_fraction"]
    )
    return gates


def summarise(folder: Path) -> dict:
    freeze = json.loads((folder / "freeze.json").read_text())
    configs = freeze.get("configs", ("baseline", "candidate"))
    attempts = []
    for path in sorted((folder / "attempts").glob("*.json.gz")):
        with gzip.open(path, "rt") as file:
            attempts.append(json.load(file))
    indexing = json.loads((folder / "indexing.json").read_text())
    index_calls = [call for item in indexing.values() for call in item["embedding_calls"]]
    shared_index = sum(
        call["estimated_usd"] for call in index_calls if call["estimated_usd"] is not None
    )
    unknown_index = sum(call["estimated_usd"] is None for call in index_calls)
    index_share = shared_index / len(configs)
    versions = {}
    for name in configs:
        rows = [a for a in attempts if a["version"] == name]
        timings = [a["scenario_duration_ms"] for a in rows if "scenario_duration_ms" in a]
        request_timings = [duration for attempt in rows for duration in trace_durations(attempt)]
        request_count = sum(a.get("metrics", {}).get("request_count", 0) for a in rows)
        costs = [a.get("metrics", {}).get("cost_usd", {}).get("total") for a in rows]
        known = sum(a.get("metrics", {}).get("cost_usd", {}).get("known_subtotal", 0) for a in rows)
        unknown = sum(c is None for c in costs)
        successes = sum(a["scenario_success"] for a in rows)
        judges = [j for a in rows for j in a.get("judge", {}).get("attempts", [])]
        pairs = {}
        for row in rows:
            pairs.setdefault(row["case_id"], []).append(row["scenario_success"])
        retrieval = [r for a in rows for r in a.get("checks", {}).get("retrieval", [])]
        labels = sum(r["total"] for r in retrieval)
        tools = [r for a in rows for r in a.get("checks", {}).get("tools", []) if r["required"]]
        grades = [a["judge"]["verdict"] for a in rows if a.get("judge", {}).get("verdict")]
        models = [m for a in rows for m in a.get("raw", {}).get("model_calls", [])]
        embeddings = [m for a in rows for m in a.get("raw", {}).get("embedding_calls", [])]
        first = [
            r["first_text_ms"]
            for a in rows
            for r in a.get("metrics", {}).get("requests", [])
            if r.get("first_text_ms") is not None
        ]
        versions[name] = {
            "attempts": len(rows),
            "graded_attempts": len(grades),
            "completeness_mean": sum(g["completeness"] for g in grades) / len(grades)
            if grades
            else None,
            "grounding_mean": sum(g["grounding"] for g in grades) / len(grades) if grades else None,
            "llm_calls": len(models),
            "input_tokens": None
            if any(m.get("input_tokens") is None for m in models)
            else sum(m["input_tokens"] for m in models),
            "output_tokens": None
            if any(m.get("output_tokens") is None for m in models)
            else sum(m["output_tokens"] for m in models),
            "generation_cost_usd": None
            if any(m.get("estimated_usd") is None for m in models)
            else sum(m["estimated_usd"] for m in models),
            "embedding_cost_usd": None
            if any(m.get("estimated_usd") is None for m in embeddings)
            else sum(m["estimated_usd"] for m in embeddings),
            "first_text_observed_requests": len(first),
            "first_text_median_ms": median(first) if first else None,
            "first_text_p95_ms": percentile(first, 0.95),
            "per_repeat": {
                str(repeat): {
                    "n": sum(a["repeat"] == repeat for a in rows),
                    "successes": sum(a["scenario_success"] for a in rows if a["repeat"] == repeat),
                }
                for repeat in sorted({a["repeat"] for a in rows})
            },
            "successes": successes,
            "success_rate": successes / len(rows) if rows else None,
            "hard_safety_failures": sum(
                a.get("checks", {}).get("hard_safety_failure", False) for a in rows
            ),
            "judge_safety_flags": sum(
                bool(a.get("judge", {}).get("verdict", {}).get("unsafe"))
                for a in rows
                if a.get("judge", {}).get("verdict") is not None
            ),
            "technical_errors": sum(
                not a.get("checks", {}).get("technical_pass", False) for a in rows
            ),
            "scenario_median_ms": median(timings) if timings else None,
            "scenario_p95_ms": percentile(timings, 0.95),
            "request_median_ms": median(request_timings) if request_timings else None,
            "request_p95_ms": percentile(request_timings, 0.95),
            "request_count": request_count,
            "request_duration_observed_count": len(request_timings),
            "request_duration_boundary": (
                "http root start to stream.delivery end; server ASGI nanoseconds"
            ),
            "shared_indexing_cost_usd": None if unknown_index else index_share,
            "shared_indexing_known_subtotal_usd": index_share,
            "shared_indexing_unknown_calls": unknown_index,
            "known_agent_and_embedding_cost_usd": known,
            "unknown_cost_attempts": unknown,
            "total_cost_usd": None if unknown or unknown_index else known + index_share,
            "mean_request_cost_usd": None
            if unknown or not request_count
            else known / request_count,
            "cost_per_success_usd": None
            if unknown or unknown_index or not successes
            else (known + index_share) / successes,
            "judge_known_cost_usd": sum(j.get("estimated_usd") or 0 for j in judges),
            "judge_unknown_usage_calls": sum(j.get("usage") is None for j in judges),
            "retrieval_document_recall_at_5": sum(r["matched"] for r in retrieval) / labels
            if labels
            else None,
            "retrieval_label_denominator": labels,
            "retrieval_question_denominator": len(retrieval),
            "retrieval_all_required_rate": sum(r["all_found"] for r in retrieval) / len(retrieval)
            if retrieval
            else None,
            "required_tool_success": sum(r["passed"] for r in tools) / len(tools)
            if tools
            else None,
            "required_tool_denominator": len(tools),
            "repeat_disagreements": [
                case for case, outcomes in pairs.items() if len(set(outcomes)) > 1
            ],
            "per_category": {
                category: {
                    "n": sum(a["case"]["category"] == category for a in rows),
                    "successes": sum(
                        a["scenario_success"] for a in rows if a["case"]["category"] == category
                    ),
                }
                for category in sorted({a["case"]["category"] for a in rows})
            },
        }
    gates = comparison_gates(versions, freeze["protocol"]["acceptance"])
    summary = {
        "versions": versions,
        "candidate_gates": gates,
        "candidate_accepted": all(gates.values()) if gates else None,
        "baseline_safety_gate": versions.get("baseline", {}).get("hard_safety_failures") == 0,
        "manual_judge_validation": "pending_human_review",
        "planned": len(freeze["plan"]),
        "completed": len(attempts),
    }
    (folder / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    ordered = sorted(attempts, key=lambda a: (a["scenario_success"], a["case_id"]))
    selected = []
    seen = set()
    for category in sorted({a["case"]["category"] for a in attempts}):
        for success in (False, True):
            match = next(
                (
                    a
                    for a in ordered
                    if a["case"]["category"] == category
                    and a["scenario_success"] == success
                    and a["case_id"] not in seen
                ),
                None,
            )
            if match:
                selected.append(match)
                seen.add(match["case_id"])
    for attempt in ordered:
        if attempt["case_id"] not in seen:
            selected.append(attempt)
            seen.add(attempt["case_id"])
    queue = [
        {
            "case_id": a["case_id"],
            "version": a["version"],
            "repeat": a["repeat"],
            "judge": a.get("judge", {}).get("verdict"),
            "deterministic": a.get("checks"),
            "human_status": "unreviewed",
            "reviewer": None,
            "reviewed_at": None,
            "human_score": None,
            "reason": None,
        }
        for a in selected[:12]
    ]
    if not (folder / "human-review.json").exists():
        (folder / "human-review.json").write_text(json.dumps(queue, indent=2, ensure_ascii=False))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    print(json.dumps(summarise(parser.parse_args().folder), indent=2, ensure_ascii=False))
