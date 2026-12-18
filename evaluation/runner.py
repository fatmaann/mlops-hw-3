import gzip
import hashlib
import json
import os
import random
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path

from evaluation.attempt import persist, run_attempt
from evaluation.cases import own_inputs
from evaluation.environment import admin
from evaluation.summary import summarise
from nimbusdesk.agent.checkpoints import setup_checkpoints
from nimbusdesk.knowledge.index import index_documents
from nimbusdesk.observability.metrics import versions
from nimbusdesk.platform.config import load_config
from nimbusdesk.platform.database import migrate
from nimbusdesk.platform.embeddings import Embeddings
from nimbusdesk.platform.seed import seed_domain


def template(name: str, state: Path, docs: Path, config_name: str) -> dict:
    from psycopg import sql

    with admin() as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    config_path = Path("configs") / (config_name + ".json")
    os.environ.update(
        PGDATABASE=name,
        PGUSER=os.environ["EVAL_ADMIN_USER"],
        PGPASSWORD=os.environ["EVAL_ADMIN_PASSWORD"],
        NIMBUS_NAMESPACE="template",
        CONFIG_FILE=str(config_path.resolve()),
    )
    migrate(Path("migrations"))
    setup_checkpoints()
    seed_domain(state)
    indexing = index_documents(docs, Embeddings(load_config(config_path)))
    from nimbusdesk.platform.database import connect

    with connect() as connection:
        rows = connection.execute("SELECT to_jsonb(e) FROM agent.embedding_calls e").fetchall()
        connection.execute("DELETE FROM agent.embedding_calls")
    return {"index": indexing, "embedding_calls": [r[0] for r in rows]}


def main() -> None:
    proof = Path("/proof")
    inputs = Path("/inputs")
    protocol = json.loads(Path("configs/evaluation/protocol.json").read_text())
    state, docs, own = own_inputs(inputs, protocol["randomisation_seed"])
    own_state = proof / "own-state.json"
    own_state.write_text(json.dumps(state, ensure_ascii=False))
    own_docs = proof / "own-knowledge.jsonl"
    own_docs.write_text("\n".join(json.dumps(d, ensure_ascii=False) for d in docs) + "\n")
    original_state = json.loads((inputs / "service_state.json").read_text())
    original_docs = [json.loads(s) for s in (inputs / "knowledge.jsonl").read_text().splitlines()]
    provided = [json.loads(s) for s in (inputs / "cases_eval.jsonl").read_text().splitlines()]
    phase = os.environ.get("EVAL_PHASE", "final")
    if phase == "dev":
        provided = [json.loads(s) for s in (inputs / "cases_dev.jsonl").read_text().splitlines()]
        provided = [provided[i] for i in (0, 6, 10, 14, 16, 20)]
        own = [own[2], own[4]]
    cases = provided + own
    (proof / "cases.jsonl").write_text(
        "\n".join(json.dumps(c, ensure_ascii=False) for c in cases) + "\n"
    )
    repeats = 1 if phase == "dev" else protocol["repeats"]
    config = os.environ.get("EVAL_CONFIG")
    versions_to_run = (config,) if config else ("baseline", "candidate")
    plan = [
        {"version": v, "repeat": r, "case": c}
        for v in versions_to_run
        for r in range(1, repeats + 1)
        for c in cases
    ]
    random.Random(protocol["randomisation_seed"]).shuffle(plan)
    freeze = {
        "created_at": datetime.now(UTC).isoformat(),
        "phase": phase,
        "configs": versions_to_run,
        "protocol": protocol,
        "versions": versions(),
        "files": {},
        "plan": [
            {"version": j["version"], "repeat": j["repeat"], "case_id": j["case"]["case_id"]}
            for j in plan
        ],
    }
    for path in [
        Path("configs/baseline.json"),
        Path("configs/candidate.json"),
        *Path("configs/prompts").glob("*.txt"),
        inputs / "cases_eval.jsonl",
        inputs / "knowledge.jsonl",
        inputs / "service_state.json",
        Path("Dockerfile"),
        Path("compose.yaml"),
        Path("tools/evaluate.py"),
        *Path("migrations").glob("*.sql"),
        *Path(".").glob("requirements*.lock"),
        proof / "cases.jsonl",
        own_state,
        own_docs,
        *Path("evaluation").glob("*.py"),
    ]:
        if path.exists():
            freeze["files"][str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    (proof / "freeze.json").write_text(json.dumps(freeze, indent=2, ensure_ascii=False))
    os.environ["EVAL_ADMIN_DB"] = os.environ["PGDATABASE"]
    prefix = "template_" + os.environ["EVAL_RUN_ID"].replace("-", "_")
    templates = {"provided": prefix + "_provided", "own": prefix + "_own"}
    indexing = {
        "provided": template(
            templates["provided"],
            inputs / "service_state.json",
            inputs / "knowledge.jsonl",
            versions_to_run[0],
        ),
        "own": template(templates["own"], own_state, own_docs, versions_to_run[0]),
    }
    (proof / "indexing.json").write_text(json.dumps(indexing, indent=2, ensure_ascii=False))
    (proof / "attempts").mkdir(exist_ok=True)
    jobs = []
    for n, job in enumerate(plan):
        changed = job["case"].get("input_variant") == "own"
        jobs.append(
            {
                **job,
                "template": templates["own" if changed else "provided"],
                "state_path": str(own_state if changed else inputs / "service_state.json"),
                "state": state if changed else original_state,
                "docs": docs if changed else original_docs,
                "protocol": protocol,
                "output": str(proof / "attempts" / f"{n:03d}.json.gz"),
            }
        )
    results = []
    with ProcessPoolExecutor(max_workers=protocol["concurrency"]) as pool:
        pending = {}
        position = 0
        while position < len(jobs) or pending:
            while position < len(jobs) and len(pending) < protocol["concurrency"]:
                future = pool.submit(run_attempt, jobs[position])
                pending[future] = position
                position += 1
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                index = pending.pop(future)
                try:
                    result = future.result()
                except Exception as error:
                    job = jobs[index]
                    record = {
                        "version": job["version"],
                        "case_id": job["case"]["case_id"],
                        "case": job["case"],
                        "repeat": job["repeat"],
                        "steps": [],
                        "scenario_success": False,
                        "error": type(error).__name__,
                    }
                    if not Path(job["output"]).exists():
                        persist(Path(job["output"]), record)
                    result = {
                        "path": job["output"],
                        "version": job["version"],
                        "case_id": job["case"]["case_id"],
                        "repeat": job["repeat"],
                        "success": False,
                        "error": type(error).__name__,
                    }
                results.append(result)
                print(
                    json.dumps({"done": len(results), "planned": len(jobs), **result}), flush=True
                )
            (proof / "progress.json").write_text(json.dumps(results, indent=2))
            known = 0.0
            for path in (proof / "attempts").glob("*.json.gz"):
                with gzip.open(path, "rt") as file:
                    attempt = json.load(file)
                known += attempt.get("metrics", {}).get("cost_usd", {}).get("known_subtotal", 0)
                known += sum(
                    a.get("estimated_usd") or 0
                    for a in attempt.get("judge", {}).get("attempts", [])
                )
            if known >= protocol["estimated_spend_stop_usd"]:
                (proof / "budget-stop.json").write_text(
                    json.dumps({"known_spend_usd": known, "unstarted": len(jobs) - position})
                )
                jobs = jobs[:position]
    summarise(proof)


if __name__ == "__main__":
    main()
