import argparse
import gzip
import json
from pathlib import Path
from statistics import median, quantiles


def timings(values: list[float | None]) -> dict:
    valid = [v for v in values if v is not None]
    return {
        "observed": len(valid),
        "missing": len(values) - len(valid),
        "p50_ms": median(valid) if valid else None,
        "p95_ms": quantiles(valid, n=100, method="inclusive")[94]
        if len(valid) > 1
        else valid[0]
        if valid
        else None,
    }


def read(path: Path) -> dict:
    with gzip.open(path, "rt") as file:
        return json.load(file)


def phase(folder: Path) -> dict:
    rows = [read(p) for p in sorted(folder.glob("[0-9][0-9][0-9].json.gz"))]
    metrics_path = folder / "metrics.json"
    metrics = json.loads(metrics_path.read_text()) if metrics_path.exists() else {}
    raw_path = folder / "evidence.json.gz"
    raw = read(raw_path).get("raw", {}) if raw_path.exists() else {}
    window = (
        (max(r["client_finished_ns"] for r in rows) - min(r["client_started_ns"] for r in rows))
        / 1e9
        if rows
        else None
    )
    successful = sum(r["outcome"] == "completed" for r in rows)
    server = metrics.get("requests", [])
    models = raw.get("model_calls", [])
    return {
        "requests": len(rows),
        "successes": successful,
        "errors_or_cancellations": len(rows) - successful,
        "success_rate": successful / len(rows) if rows else None,
        "client_ttft": timings([r["first_text_ms"] for r in rows]),
        "client_full": timings([r["duration_ms"] for r in rows]),
        "server_ttft": timings([r["first_text_ms"] for r in server]),
        "server_full": timings([r["http_duration_ms"] for r in server]),
        "measurement_window_seconds": window,
        "throughput_attempts_per_second": len(rows) / window if window else None,
        "successful_throughput_per_second": successful / window if window else None,
        "provider_429_attempts": sum(m.get("http_status") == 429 for m in models),
        "http_429_requests": sum(r["http_status"] == 429 for r in rows),
        "llm_calls": len(models),
        "model_retry_events": sum(r["retries"] for r in server),
        "input_tokens_known": sum(m.get("input_tokens") or 0 for m in models),
        "output_tokens_known": sum(m.get("output_tokens") or 0 for m in models),
        "unknown_usage_calls": sum(
            m.get("input_tokens") is None or m.get("output_tokens") is None for m in models
        ),
        "cost_usd": metrics.get("cost_usd"),
        "error_outcomes": [
            {
                "number": r["number"],
                "http_status": r["http_status"],
                "outcome": r["outcome"],
                "error": r["error"],
                "terminal": r.get("terminal"),
            }
            for r in rows
            if r["outcome"] != "completed"
        ],
    }


def build(folder: Path) -> dict:
    freeze = json.loads((folder / "freeze.json").read_text())
    protocol = freeze["protocol"]
    selected_levels = freeze.get("selected_levels", protocol["levels"])
    levels = {}
    for level in selected_levels:
        directory = folder / ("level-" + str(level))
        levels[str(level)] = {name: phase(directory / name) for name in ("warmup", "measured")}
    result = {
        "protocol": protocol,
        "levels": levels,
        "completed": set(selected_levels) == set(protocol["levels"])
        and all(
            r["measured"]["requests"] == protocol["requests_per_level"] for r in levels.values()
        ),
        "warmup_excluded_from_measured": True,
        "latency_quantile_method": (
            "linear interpolation R7 (statistics.quantiles inclusive); p95 at n30 is imprecise"
        ),
        "success_definition": "HTTP/SSE request completed; load does not grade answer quality",
        "window_definition": (
            "first POST start to last terminal/client transport-error timestamp; "
            "dialog setup and post-run export excluded"
        ),
        "cost_definition": (
            "actual provider usage/price from runtime ledgers; "
            "warmup separate, indexing separate, no judge"
        ),
    }
    if "selected_config" in freeze:
        result["selected_config"] = freeze["selected_config"]
    (folder / "summary.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    print(json.dumps(build(parser.parse_args().folder), indent=2, ensure_ascii=False))
