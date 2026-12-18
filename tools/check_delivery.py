import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

from tools.check_environment import available_subnet

ROOT = Path(__file__).resolve().parents[1]


def files() -> list[Path]:
    result = []
    for folder in (
        "src",
        "configs",
        "migrations",
        "tests",
        "tools",
        "evaluation",
        "benchmarks",
        "reports",
        "todo",
        "data",
        ".github",
        "artifacts",
    ):
        for path in (ROOT / folder).rglob("*"):
            if (
                not path.is_file()
                or {
                    "__pycache__",
                    ".git",
                    ".runtime",
                    ".venv",
                    ".mypy_cache",
                    ".ruff_cache",
                }.intersection(path.relative_to(ROOT).parts)
                or path.suffix in (".pyc", ".pyo")
                or path.name in (".DS_Store", ".env")
                or path.name.startswith(".env.")
            ):
                continue
            result.append(path)
    result.extend(
        ROOT / name
        for name in (
            "README.md",
            "ASSIGNMENT.md",
            "Makefile",
            "Dockerfile",
            "compose.yaml",
            "pyproject.toml",
            ".dockerignore",
            ".gitignore",
            ".env.example",
            "requirements.in",
            "requirements.lock",
            "requirements-dev.in",
            "requirements-dev.lock",
        )
    )
    return sorted(result)


def main() -> None:
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    target = ROOT / "artifacts/release" / ("delivery-" + run_id)
    logs = ROOT / ".runtime/logs" / target.name
    source = files()
    manifest = {
        str(p.relative_to(ROOT)): {
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "bytes": p.stat().st_size,
        }
        for p in source
    }
    target.mkdir(parents=True)
    logs.mkdir(parents=True)
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    result = {"public_files": len(source), "successful": False, "commands": []}
    try:
        with tempfile.TemporaryDirectory(prefix="nimbus-delivery-") as directory:
            copy = Path(directory).resolve()
            if copy.is_relative_to(ROOT):
                raise RuntimeError("Set TMPDIR to a directory outside the source tree")
            for path in source:
                destination = copy / path.relative_to(ROOT)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, destination)
            if any(
                (copy / name).exists()
                for name in (".env", ".env.auth", ".git", ".venv", ".runtime")
            ):
                raise RuntimeError("Private state was included in the public copy")
            compose_file = copy / "compose.yaml"
            if not compose_file.is_file():
                raise RuntimeError("The delivery is missing compose.yaml")
            project_variables = {
                line.partition("=")[0] for line in (copy / ".env.example").read_text().splitlines()
            }
            environment = {
                name: value for name, value in os.environ.items() if not name.startswith("COMPOSE_")
            }
            for name in project_variables | {
                "AUTH_TOKEN_HASHES",
                "CLIENT_TOKENS",
                "CONFIRMATION_SECRET",
                "KNOWLEDGE_FILE",
                "MAKEFILES",
                "MAKEFLAGS",
                "MAKEOVERRIDES",
                "MFLAGS",
                "OPENAI_KEY_FILE",
                "PYTHONPATH",
                "SERVICE_STATE_FILE",
            }:
                environment.pop(name, None)
            environment.update(
                COMPOSE_FILE=str(compose_file),
                COMPOSE_PROJECT_NAME="nimbusdelivery-" + run_id.lower(),
                DOCKER_SUBNET=available_subnet(),
            )
            compose = [
                "docker",
                "compose",
                "-f",
                str(compose_file),
                "--env-file",
                ".env",
                "--env-file",
                ".env.auth",
            ]

            def check(label: str, *args: str, log_stdout: bool = True) -> str:
                completed = subprocess.run(
                    args,
                    cwd=copy,
                    env=environment,
                    capture_output=True,
                    text=True,
                )
                log = logs / (label + ".log")
                log.write_text((completed.stdout if log_stdout else "") + completed.stderr)
                result["commands"].append({"command": label, "exit_code": completed.returncode})
                if completed.returncode:
                    raise RuntimeError(f"Clean-copy {label} failed. See {log}")
                return completed.stdout

            check("configure", "make", "configure", "PYTHON=" + sys.executable)
            services = json.loads(
                check(
                    "compose-config",
                    *compose,
                    "--profile",
                    "tools",
                    "config",
                    "--format",
                    "json",
                    log_stdout=False,
                )
            )["services"]
            contexts = {
                Path(service["build"]["context"]).resolve()
                for service in services.values()
                if "build" in service
            }
            if contexts != {copy}:
                raise RuntimeError("Compose build contexts must all point to the independent copy")
            result.update(
                independent_copy=True,
                compose_file=compose_file.name,
                build_contexts_in_copy=True,
            )
            try:
                for command in ("check", "check-environment"):
                    check(command, "make", command, "PYTHON=" + sys.executable)
                check(
                    "release-status", sys.executable, "-m", "tools.release_status", log_stdout=False
                )
            finally:
                check("down", *compose, "down", "--volumes", "--remove-orphans")
            result.update(
                successful=True,
                no_existing_env_or_auth_or_git=True,
                generated_fresh_secrets=True,
                paid_api_calls=0,
            )
    finally:
        (target / "checks.json").write_text(json.dumps(result, indent=2))
        (ROOT / "artifacts/release/delivery-latest.json").write_text(
            json.dumps({"path": str(target.relative_to(ROOT))})
        )
    print(json.dumps({"path": str(target.relative_to(ROOT)), **result}, indent=2))


if __name__ == "__main__":
    main()
