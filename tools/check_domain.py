import json
import os
import secrets
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path

from tools.check_environment import available_subnet, variant_inputs
from tools.configure import auth_values

ROOT = Path(__file__).resolve().parents[1]


def run_check() -> None:
    environment = dict(os.environ)
    environment.update(
        {
            "COMPOSE_PROJECT_NAME": "nimbusdomain-" + uuid.uuid4().hex[:10],
            "POSTGRES_USER": "check_admin",
            "POSTGRES_DB": "domain_check",
            "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
            "AGENT_DB_PASSWORD": secrets.token_urlsafe(32),
            "DOMAIN_DB_PASSWORD": secrets.token_urlsafe(32),
            "AGENT_PORT": "0",
            "JAEGER_PORT": "0",
            "DOCKER_SUBNET": available_subnet(),
            "OPENAI_API_KEY": "",
            "CONFIG": "baseline",
            "NIMBUS_NAMESPACE": "scope_" + uuid.uuid4().hex,
            "BUILDX_CONFIG": str(ROOT / ".runtime/buildx"),
        }
    )

    def compose(*arguments: str, required: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                "compose.yaml",
                "-f",
                "tests/compose/domain.yaml",
                *arguments,
            ],
            cwd=ROOT,
            env=environment,
            text=True,
            capture_output=True,
        )
        if required and result.returncode:
            raise RuntimeError(result.stdout[-8000:] + result.stderr[-8000:])
        return result

    with tempfile.TemporaryDirectory(prefix="domain-check-", dir=ROOT / ".runtime") as directory:
        folder = Path(directory)
        variant_inputs(folder)
        state_path = folder / "state.json"
        state = json.loads(state_path.read_text())
        first_tenant = next(
            row["tenant_id"] for row in state["identities"] if row["role"] == "operator"
        )
        other_tenant = next(
            row["tenant_id"] for row in state["accounts"] if row["tenant_id"] != first_tenant
        )
        state["identities"].append(
            {
                "user_id": "operator_" + uuid.uuid4().hex,
                "tenant_id": other_tenant,
                "role": "operator",
            }
        )
        account = next(row for row in state["accounts"] if row["tenant_id"] == first_tenant)
        state["service_statuses"].append(
            {
                "service_id": "new_service_" + uuid.uuid4().hex,
                "region": account["region"],
                "status": "new_state_" + uuid.uuid4().hex,
                "incident_id": None,
                "description": "A service added only to the isolated input catalog",
            }
        )
        for ticket in state["tickets"]:
            ticket["priority"] = "priority_" + uuid.uuid4().hex
        state_path.write_text(json.dumps(state))
        environment.update(auth_values(state_path))
        environment["SERVICE_STATE_FILE"] = str(state_path)
        environment["KNOWLEDGE_FILE"] = str(folder / "knowledge.jsonl")
        environment.update(
            PGHOST="postgres",
            PGDATABASE=environment["POSTGRES_DB"],
            PGUSER=environment["POSTGRES_USER"],
            PGPASSWORD=environment["POSTGRES_PASSWORD"],
        )
        proof = folder / "proof"
        proof.mkdir(mode=0o777)
        proof.chmod(0o777)
        client_environment = (
            "CLIENT_TOKENS",
            "CONFIRMATION_SECRET",
            "NIMBUS_NAMESPACE",
            "PGHOST",
            "PGDATABASE",
            "PGUSER",
            "PGPASSWORD",
        )

        def client(*command: str) -> subprocess.CompletedProcess:
            arguments = ["run", "--rm", "--no-deps"]
            for name in client_environment:
                arguments.extend(["-e", name])
            arguments.extend(
                [
                    "-v",
                    str(state_path) + ":/test-data/state.json:ro",
                    "-v",
                    str(proof) + ":/proof",
                    "tests",
                    *command,
                ]
            )
            return compose(*arguments)

        try:
            print(
                "Starting isolated real HTTP domain checks with changed identities and data",
                flush=True,
            )
            compose(
                "up",
                "--build",
                "--wait",
                "agent-api",
                "domain-api",
                "jaeger",
                "lost-agent",
                "crash-agent",
            )
            compose("run", "--rm", "seed-domain")
            compose("run", "--rm", "seed-documents")
            completed = client("python", "-m", "tests.integration.domain_http")
            print(completed.stderr[-12000:], flush=True)
            result = json.loads((proof / "result.json").read_text())
            if not result["successful"] or not result["tests_run"]:
                raise RuntimeError("Domain HTTP checks did not execute successfully")
            discarded = json.loads(
                compose(
                    "exec",
                    "-T",
                    "lost-agent",
                    "python",
                    "-c",
                    "from pathlib import Path; print(Path('/tmp/response-discarded').read_text())",
                ).stdout
            )
            expected_lost = json.loads((proof / "lost.json").read_text())
            if (
                discarded.get("phase") != "after-real-domain-response"
                or discarded.get("ticket_id") != expected_lost["ticket_id"]
            ):
                raise RuntimeError("Lost-response retry changed the originally committed ticket")
            crash = json.loads(compose("ps", "--all", "--format", "json", "crash-agent").stdout)
            if crash["ExitCode"] != 23:
                raise RuntimeError("Crash-after-commit transport did not run")
            compose("restart", "agent-api", "domain-api")
            compose("up", "--wait", "agent-api", "domain-api", "jaeger")
            client(
                "python",
                "-c",
                "from tests.integration.domain_http import verify_restart; verify_restart()",
            )
            result.update(
                {
                    "checked_at": datetime.now(UTC).isoformat(),
                    "changed_source_ids": True,
                    "lost_response_after_real_commit": True,
                    "worker_crashed_after_real_commit": True,
                    "restart_preserved_result": True,
                    "llm_calls": 0,
                }
            )
        finally:
            cleanup = compose(
                "--profile", "fault-tests", "down", "--volumes", "--remove-orphans", required=False
            )
            if cleanup.returncode:
                raise RuntimeError(
                    "Cannot clean the isolated domain environment: " + cleanup.stderr[-2000:]
                )
            for kind in ("container", "network", "volume"):
                arguments = ["docker", kind, "ls", "--quiet"]
                if kind == "container":
                    arguments.append("--all")
                arguments.extend(
                    [
                        "--filter",
                        "label=com.docker.compose.project=" + environment["COMPOSE_PROJECT_NAME"],
                    ]
                )
                remaining = subprocess.check_output(
                    arguments,
                    text=True,
                ).strip()
                if remaining:
                    raise RuntimeError(
                        "Temporary domain test resources remain; inspect project cleanup"
                    )
        result["temporary_resources_removed"] = True
        output = ROOT / "artifacts/domain"
        output.mkdir(parents=True, exist_ok=True)
        (output / "checks.json").write_text(json.dumps(result, indent=2))
        print(json.dumps(result, indent=2), flush=True)


if __name__ == "__main__":
    (ROOT / ".runtime").mkdir(exist_ok=True)
    run_check()
