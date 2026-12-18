import argparse
import hashlib
import json
import os
import secrets
import subprocess
import tarfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

from tools.check_environment import available_subnet
from tools.check_rag import key_from_file

ROOT = Path(__file__).resolve().parents[1]


def run(
    api_key: str, phase: str, *, load: bool, config: str | None, concurrency: int | None
) -> None:
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    output = ROOT / ("artifacts/load" if load else "artifacts/evaluation/" + phase) / run_id
    output.mkdir(parents=True)
    output.chmod(0o777)
    environment = dict(os.environ)
    environment.update(
        COMPOSE_PROJECT_NAME="nimbuseval-" + uuid.uuid4().hex[:10],
        POSTGRES_USER="evaluation_admin",
        POSTGRES_DB="evaluation_admin",
        POSTGRES_PASSWORD=secrets.token_urlsafe(32),
        AGENT_DB_PASSWORD=secrets.token_urlsafe(32),
        DOMAIN_DB_PASSWORD=secrets.token_urlsafe(32),
        AGENT_PORT="0",
        JAEGER_PORT="0",
        DOCKER_SUBNET=available_subnet(),
        BUILDX_CONFIG=str(ROOT / ".runtime/buildx"),
        OPENAI_API_KEY=api_key,
        PGHOST="postgres",
        PGDATABASE="evaluation_admin",
        EVAL_ADMIN_DB="evaluation_admin",
        EVAL_ADMIN_USER="evaluation_admin",
        EVAL_RUN_ID=run_id,
        EVAL_PHASE=phase,
        EVAL_CONFIG=config or "",
        LOAD_CONCURRENCY=str(concurrency) if concurrency is not None else "",
        OPENAI_BASE_URL="https://api.openai.com/v1",
    )
    environment["EVAL_ADMIN_PASSWORD"] = environment["POSTGRES_PASSWORD"]

    def compose(*args: str, required: bool = True):
        completed = subprocess.run(
            ["docker", "compose", *args], cwd=ROOT, env=environment, capture_output=True, text=True
        )
        if required and completed.returncode:
            raise RuntimeError(completed.stderr[-4000:])
        return completed

    try:
        sources = [
            Path("Makefile"),
            Path("Dockerfile"),
            Path("compose.yaml"),
            Path("tools/evaluate.py"),
            *Path("migrations").glob("*.sql"),
            *Path(".").glob("requirements*.lock"),
            *Path("src").rglob("*.py"),
            *Path("evaluation").glob("*.py"),
            *Path("benchmarks").glob("*.py"),
            *Path("configs").rglob("*.json"),
            *Path("configs/prompts").glob("*.txt"),
            *Path("data").glob("*.json*"),
        ]
        with tarfile.open(output / "reproduction-source.tar.gz", "w:gz") as archive:
            for path in sources:
                archive.add(path, arcname=str(path), recursive=False)
        (output / "provenance.json").write_text(
            json.dumps(
                {"files": {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}},
                indent=2,
            )
        )
        compose("build", "tests")
        compose("up", "--wait", "postgres", "jaeger")
        args = ["run", "--rm", "--no-deps"]
        for name in (
            "PGHOST",
            "PGDATABASE",
            "EVAL_ADMIN_DB",
            "EVAL_ADMIN_USER",
            "EVAL_ADMIN_PASSWORD",
            "AGENT_DB_PASSWORD",
            "DOMAIN_DB_PASSWORD",
            "EVAL_RUN_ID",
            "EVAL_PHASE",
            "EVAL_CONFIG",
            "LOAD_CONCURRENCY",
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
        ):
            args += ["-e", name]
        args += [
            "-v",
            str(ROOT / "data") + ":/inputs:ro",
            "-v",
            str(output) + ":/proof",
            "tests",
            "python",
            "-m",
            "benchmarks.load" if load else "evaluation.runner",
        ]
        with (output / "progress.log").open("w") as log:
            process = subprocess.Popen(
                ["docker", "compose", *args],
                cwd=ROOT,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            print("Evaluation running: " + str(output), flush=True)
            code = process.wait()
        if code:
            raise RuntimeError("Evaluation runner failed; evidence retained at " + str(output))
    finally:
        cleanup = compose("down", "--volumes", "--remove-orphans", required=False)
        if cleanup.returncode:
            raise RuntimeError("Evaluation resource cleanup failed")
        for kind in ("container", "network", "volume"):
            args = [
                "docker",
                kind,
                "ls",
                "--quiet",
                "--filter",
                "label=com.docker.compose.project=" + environment["COMPOSE_PROJECT_NAME"],
            ]
            if kind == "container":
                args.append("--all")
            if subprocess.check_output(args, text=True).strip():
                raise RuntimeError("Evaluation temporary resources remain: " + kind)
        (output / "cleanup.json").write_text(json.dumps({"temporary_resources_removed": True}))
    summary = (output / "summary.json").read_text()
    if load:
        pointer = ROOT / "artifacts/load/latest.json"
        result = json.loads(summary)
        publish_pointer = result["completed"] and (
            result["selected_config"] == result["protocol"]["selected_config"]
        )
    else:
        pointer = ROOT / "artifacts/evaluation" / ("latest-" + phase + ".json")
        publish_pointer = config is None
    if publish_pointer:
        pointer.write_text(json.dumps({"path": str(output.relative_to(ROOT))}))
    print(summary, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Paid isolated evaluation or load test")
    parser.add_argument("--key-file", type=Path, help="Override OPENAI_KEY_FILE and OPENAI_API_KEY")
    parser.add_argument("--phase", choices=("dev", "final"), default="final")
    parser.add_argument("--load", action="store_true", help="Run the explicit real-provider load")
    args = parser.parse_args()
    config = os.environ.get("CONFIG") or None
    if config == "both" and not args.load:
        config = None
    if config not in (None, "baseline", "candidate"):
        parser.error("Set CONFIG to baseline or candidate, or use both for a paired eval")
    concurrency = None
    if args.load and (level := os.environ.get("CONCURRENCY", "").strip()):
        levels = json.loads((ROOT / "configs/load.json").read_text())["levels"]
        choices = [str(value) for value in levels]
        if level not in choices:
            parser.error("Set CONCURRENCY to one of the configured levels: " + ", ".join(choices))
        concurrency = int(level)
    key_file = args.key_file
    if key_file is None and (path := os.environ.get("OPENAI_KEY_FILE")):
        key_file = Path(path)
    try:
        key = key_from_file(key_file) if key_file else os.environ.get("OPENAI_API_KEY", "").strip()
    except (OSError, ValueError):
        parser.error("Cannot read the OpenAI key file. Check its path and OPENAI_API_KEY entry.")
    if not key:
        parser.error("Set OPENAI_API_KEY in the environment or supply OPENAI_KEY_FILE")
    run(key, args.phase, load=args.load, config=config, concurrency=concurrency)


if __name__ == "__main__":
    main()
