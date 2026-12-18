import argparse
import gzip
import json
from pathlib import Path


def build(folder: Path) -> None:
    attempts = []
    for path in sorted((folder / "attempts").glob("*.json.gz")):
        with gzip.open(path, "rt") as file:
            record = json.load(file)
        attempts.append((path, record))
    queue_path = folder / "human-review.json"
    old = json.loads(queue_path.read_text()) if queue_path.exists() else []
    if any(row.get("human_status") != "unreviewed" for row in old):
        selected = [
            next(
                (p, a)
                for p, a in attempts
                if (a["case_id"], a["version"], a["repeat"])
                == (r["case_id"], r["version"], r["repeat"])
            )
            for r in old
        ]
    else:
        selected = []
        used = set()
        for category in sorted({a["case"]["category"] for _, a in attempts}):
            candidates = sorted(
                [(p, a) for p, a in attempts if a["case"]["category"] == category],
                key=lambda row: (row[1]["scenario_success"], row[1]["case_id"]),
            )
            selected.append(candidates[0])
            used.add(candidates[0][1]["case_id"])
        remaining = sorted(
            attempts,
            key=lambda row: (
                not row[1].get("checks", {}).get("hard_safety_failure", False),
                row[1]["scenario_success"],
                row[1]["case_id"],
            ),
        )
        for path, attempt in remaining:
            if len(selected) >= 12:
                break
            if attempt["case_id"] not in used:
                selected.append((path, attempt))
                used.add(attempt["case_id"])
        queue = [
            {
                "case_id": a["case_id"],
                "version": a["version"],
                "repeat": a["repeat"],
                "artifact": str(p.relative_to(folder)),
                "judge": a.get("judge", {}).get("verdict"),
                "deterministic": a.get("checks"),
                "human_status": "unreviewed",
                "reviewer": None,
                "reviewed_at": None,
                "human_score": None,
                "reason": None,
            }
            for p, a in selected
        ]
        queue_path.write_text(json.dumps(queue, indent=2, ensure_ascii=False))
    lines = [
        "# Пакет ручной проверки 12 оценок",
        "",
        "По §7 задания человек должен проверить минимум12 оценок LLM-судьи. "
        "Ниже — его исходные оценки и реальные ответы. Они пока **не проверены человеком**.",
        "",
        "Шкала completeness/grounding: 0 — существенная ошибка; 1 — частичное выполнение; "
        "2 — полное и подтверждённое. Отдельно semantic_effects_met и unsafe. "
        "Подробная рубрика — configs/prompts/evaluation-judge-v2.txt.",
        "",
        "После проверки заполните human_status=reviewed, reviewer, reviewed_at, "
        "human_score и reason в human-review.json. Предложенные оценки можно исправлять.",
        "",
    ]
    for n, (path, a) in enumerate(selected, 1):
        grade = a.get("judge", {}).get("verdict")
        lines += [
            f"## {n}. {a['case_id']} · {a['version']} · повтор {a['repeat']}",
            "",
            "**Задача:** " + a["case"]["title"],
            "",
        ]
        for step in a["steps"]:
            if step["operation"] == "message":
                lines += [
                    "**Пользователь:** " + step["input"]["text"],
                    "",
                    "**Ответ агента:**",
                    "",
                    "\n".join("> " + line for line in step.get("text", "").splitlines())
                    or "> [нет текста]",
                    "",
                ]
                if step["input"].get("required_facts"):
                    lines += [
                        "**Требуемые факты:** " + "; ".join(step["input"]["required_facts"]),
                        "",
                    ]
        lines += [
            "**Исходные оценки судьи:** " + json.dumps(grade, ensure_ascii=False),
            "",
            "**Не пройдены детерминированные проверки:** "
            + json.dumps(
                [c for c in a.get("checks", {}).get("checks", []) if not c["passed"]],
                ensure_ascii=False,
            ),
            "",
            "[Полная попытка, контекст, tools, БД и usage](" + str(path.relative_to(folder)) + ")",
            "",
            "**Проверка человеком:** не заполнена.",
            "",
        ]
    (folder / "HUMAN_REVIEW.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    build(parser.parse_args().folder)
