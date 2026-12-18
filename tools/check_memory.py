import argparse
import json
import os
import secrets
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

from tools.check_environment import available_subnet, variant_inputs
from tools.check_rag import key_from_file
from tools.configure import auth_values

ROOT = Path(__file__).resolve().parents[1]


def run_check(live_key_file: Path | None) -> None:
    live = live_key_file is not None
    environment = dict(os.environ)
    environment.update(
        {
            "COMPOSE_PROJECT_NAME": "nimbusmemory-" + uuid.uuid4().hex[:10],
            "POSTGRES_USER": "check_admin",
            "POSTGRES_DB": "memory_check",
            "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
            "AGENT_DB_PASSWORD": secrets.token_urlsafe(32),
            "DOMAIN_DB_PASSWORD": secrets.token_urlsafe(32),
            "AGENT_PORT": "0",
            "JAEGER_PORT": "0",
            "DOCKER_SUBNET": available_subnet(),
            "CONFIG": "baseline",
            "NIMBUS_NAMESPACE": "scope_" + uuid.uuid4().hex,
            "OTHER_MEMORY_NAMESPACE": "scope_" + uuid.uuid4().hex,
            "OPENAI_API_KEY": key_from_file(live_key_file)
            if live_key_file
            else "offline-test-credential",
            "OPENAI_BASE_URL": "https://api.openai.com/v1"
            if live
            else "http://embedding-provider:8080/v1",
            "MEMORY_LIVE": "1" if live else "0",
            "BUILDX_CONFIG": str(ROOT / ".runtime/buildx"),
            "PGHOST": "postgres",
            "CONFIG_FILE": "/app/configs/baseline.json",
            "MEMORY_COMPOSE_BASE": str(ROOT / "compose.yaml"),
        }
    )
    environment.update(
        PGDATABASE=environment["POSTGRES_DB"],
        PGUSER=environment["POSTGRES_USER"],
        PGPASSWORD=environment["POSTGRES_PASSWORD"],
    )
    with tempfile.TemporaryDirectory(prefix="memory-check-", dir=ROOT / ".runtime") as directory:
        folder = Path(directory)
        folder.chmod(0o777)
        variant_inputs(folder)
        state_path = folder / "state.json"
        state = json.loads(state_path.read_text())
        own = next(i["tenant_id"] for i in state["identities"] if i["role"] == "operator")
        other = next(a["tenant_id"] for a in state["accounts"] if a["tenant_id"] != own)
        state["identities"].append(
            {"user_id": "operator_" + uuid.uuid4().hex, "tenant_id": other, "role": "operator"}
        )
        state_path.write_text(json.dumps(state))
        environment.update(auth_values(state_path))
        environment["SERVICE_STATE_FILE"] = str(state_path)
        config = json.loads((ROOT / "configs/baseline.json").read_text())
        config.update(memory_max_facts=3, memory_top_k=3)
        if not live:
            config.update(embedding_dimensions=8, embedding_usd_per_million=0)
        config_path = folder / "config.json"
        config_path.write_text(json.dumps(config))
        proof = folder / "proof"
        proof.mkdir(mode=0o777)
        proof.chmod(0o777)
        override = folder / "compose.json"
        override.write_text(
            json.dumps(
                {
                    "services": {
                        name: {"volumes": [str(config_path) + ":/app/configs/baseline.json:ro"]}
                        for name in ("agent-api", "other-scope-agent")
                    }
                }
            )
        )

        def compose(*arguments: str, required: bool = True) -> subprocess.CompletedProcess:
            completed = subprocess.run(
                [
                    "docker",
                    "compose",
                    "-f",
                    "compose.yaml",
                    "-f",
                    "tests/compose/embeddings.yaml",
                    "-f",
                    "tests/compose/memory.yaml",
                    "-f",
                    str(override),
                    *arguments,
                ],
                cwd=ROOT,
                env=environment,
                capture_output=True,
                text=True,
            )
            if required and completed.returncode:
                raise RuntimeError(completed.stdout[-6000:] + completed.stderr[-6000:])
            return completed

        def client(*command: str, required: bool = True) -> subprocess.CompletedProcess:
            args = ["run", "--rm", "--no-deps"]
            for name in (
                "CLIENT_TOKENS",
                "PGHOST",
                "PGDATABASE",
                "PGUSER",
                "PGPASSWORD",
                "CONFIG_FILE",
                "OPENAI_API_KEY",
                "OPENAI_BASE_URL",
                "MEMORY_LIVE",
                "NIMBUS_NAMESPACE",
            ):
                args.extend(["-e", name])
            args.extend(
                [
                    "-v",
                    str(folder) + ":/test-data:ro",
                    "-v",
                    str(proof) + ":/proof",
                    "-v",
                    str(config_path) + ":/app/configs/baseline.json:ro",
                    "tests",
                    *command,
                ]
            )
            return compose(*args, required=required)

        try:
            print(
                "Starting isolated memory checks: "
                + ("PAID OpenAI embeddings" if live else "offline provider contracts"),
                flush=True,
            )
            compose("build", "migrate", "tests")
            services = ["agent-api", "domain-api", "other-scope-agent", "jaeger"] + (
                [] if live else ["embedding-provider"]
            )
            compose(
                "--profile", "memory-tests", "--profile", "rag-tests", "up", "--wait", *services
            )
            compose("run", "--rm", "seed-domain")
            completed = client("python", "-m", "tests.integration.memory_http", required=False)
            print(completed.stderr[-12000:], flush=True)
            if completed.returncode:
                raise RuntimeError("Memory HTTP checks failed")
            result = json.loads((proof / "result.json").read_text())
            if not result["successful"] or not result["tests_run"]:
                raise RuntimeError("Memory checks did not execute successfully")
            compose("restart", "postgres", "agent-api", "domain-api", "other-scope-agent", "jaeger")
            compose(
                "--profile",
                "memory-tests",
                "up",
                "--wait",
                "agent-api",
                "domain-api",
                "other-scope-agent",
                "jaeger",
            )
            client(
                "python",
                "-c",
                "from tests.integration.memory_http import verify_restart; verify_restart()",
            )
            result = json.loads((proof / "result.json").read_text())
            result.update(
                checked_at=datetime.now(UTC).isoformat(),
                restart_preserved_memory=True,
                randomised_source_data=True,
                owner_and_namespace_isolation=True,
            )
            exported = {
                name: (proof / name).read_text() for name in ("retrieval.json", "trace.json")
            }
        finally:
            cleanup = compose(
                "--profile",
                "memory-tests",
                "--profile",
                "rag-tests",
                "down",
                "--volumes",
                "--remove-orphans",
                required=False,
            )
            if cleanup.returncode:
                raise RuntimeError(
                    "Cannot clean isolated memory resources: " + cleanup.stderr[-2000:]
                )
            for kind in ("container", "network", "volume"):
                args = ["docker", kind, "ls", "--quiet"] + (
                    ["--all"] if kind == "container" else []
                )
                args.extend(
                    [
                        "--filter",
                        "label=com.docker.compose.project=" + environment["COMPOSE_PROJECT_NAME"],
                    ]
                )
                if subprocess.check_output(args, cwd=ROOT, text=True).strip():
                    raise RuntimeError("Temporary memory " + kind + " resources remain")
        result["temporary_resources_removed"] = True
        target = ROOT / "artifacts/memory" / ("live" if live else "offline")
        target.mkdir(parents=True, exist_ok=True)
        (target / "checks.json").write_text(json.dumps(result, indent=2) + "\n")
        for name, value in exported.items():
            (target / name).write_text(value + "\n")
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Isolated memory checks; offline and free by default"
    )
    parser.add_argument(
        "--live-key-file", type=Path, help="Explicit paid OpenAI smoke with an external key file"
    )
    run_check(parser.parse_args().live_key_file)
