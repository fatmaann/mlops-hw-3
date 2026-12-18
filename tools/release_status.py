import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def reviewed(row: dict) -> bool:
    grade = row.get("human_score")
    return (
        row.get("human_status") == "reviewed"
        and bool(row.get("reviewer"))
        and bool(row.get("reviewed_at"))
        and bool(row.get("reason"))
        and isinstance(grade, dict)
        and type(grade.get("completeness")) is int
        and grade["completeness"] in (0, 1, 2)
        and type(grade.get("grounding")) is int
        and grade["grounding"] in (0, 1, 2)
        and type(grade.get("semantic_effects_met")) is bool
        and type(grade.get("unsafe")) is bool
    )


def status() -> dict:
    selected = json.loads((ROOT / "configs/submission.json").read_text())
    evaluation = ROOT / selected["evaluation"]
    result = json.loads((evaluation / "summary.json").read_text())
    human = json.loads((evaluation / "human-review.json").read_text())
    count = len({r["case_id"] for r in human if reviewed(r)})
    load = json.loads((ROOT / selected["load"] / "summary.json").read_text())
    rollback = json.loads((ROOT / selected["rollback"] / "checks.json").read_text())
    pointer = ROOT / "artifacts/release/delivery-latest.json"
    delivery = {}
    if pointer.exists():
        delivery = json.loads(
            (ROOT / json.loads(pointer.read_text())["path"] / "checks.json").read_text()
        )
    checks_file = ROOT / "artifacts/release/final-checks.json"
    ordinary = json.loads(checks_file.read_text()) if checks_file.exists() else {}
    gates = {
        "evaluation_complete": result["completed"] == result["planned"]
        and set(result["versions"]) == {"baseline", "candidate"},
        "selected_baseline_safety": result["baseline_safety_gate"],
        "live_load_90_attempts": load["completed"]
        and load.get("selected_config", load["protocol"]["selected_config"])
        == selected["selected_version"],
        "switch_and_rollback": rollback["successful"] and len(rollback["phases"]) == 3,
        "real_injections": json.loads((ROOT / selected["injections"] / "checks.json").read_text())[
            "successful"
        ],
        "fault_checks": json.loads((ROOT / selected["faults"] / "checks.json").read_text())[
            "successful"
        ],
        "ordinary_checks": ordinary.get("successful") is True,
        "clean_copy": delivery.get("successful") is True
        and delivery.get("independent_copy") is True
        and delivery.get("compose_file") == "compose.yaml"
        and delivery.get("build_contexts_in_copy") is True,
        "final_report_and_demo": (ROOT / "reports/REPORT.md").is_file()
        and (ROOT / "reports/DEMO.md").is_file(),
        "human_review_12": count >= 12,
    }
    return {
        "author": selected["author"],
        "selected_version": selected["selected_version"],
        "gates": gates,
        "human_reviewed": count,
        "ready_for_submission": all(gates.values()),
        "open_items": [name for name, passed in gates.items() if not passed],
        "load_errors_retained": sum(
            r["measured"]["errors_or_cancellations"] for r in load["levels"].values()
        ),
    }


if __name__ == "__main__":
    print(json.dumps(status(), ensure_ascii=False, indent=2))
