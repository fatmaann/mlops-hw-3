import argparse
import hashlib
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


def run_check(
    live_key_file: Path | None, observability: bool = False, verification: str | None = None
) -> None:
    live = live_key_file is not None
    environment = dict(os.environ)
    environment.update(
        {
            "COMPOSE_PROJECT_NAME": "nimbusagent-" + uuid.uuid4().hex[:10],
            "POSTGRES_USER": "check_admin",
            "POSTGRES_DB": "agent_check",
            "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
            "AGENT_DB_PASSWORD": secrets.token_urlsafe(32),
            "DOMAIN_DB_PASSWORD": secrets.token_urlsafe(32),
            "AGENT_PORT": "0",
            "JAEGER_PORT": "0",
            "DOCKER_SUBNET": available_subnet(),
            "CONFIG": "baseline",
            "NIMBUS_NAMESPACE": "scope_" + uuid.uuid4().hex,
            "OTHER_AGENT_NAMESPACE": "scope_" + uuid.uuid4().hex,
            "OPENAI_API_KEY": key_from_file(live_key_file)
            if live_key_file
            else "offline-test-credential",
            "OPENAI_BASE_URL": "https://api.openai.com/v1"
            if live
            else "http://embedding-provider:8080/v1",
            "AGENT_LIVE": "1" if live else "0",
            "BUILDX_CONFIG": str(ROOT / ".runtime/buildx"),
            "PGHOST": "postgres",
            "CONFIG_FILE": "/app/configs/baseline.json",
            "AGENT_COMPOSE_BASE": str(ROOT / "compose.yaml"),
        }
    )
    environment.update(
        PGDATABASE=environment["POSTGRES_DB"],
        PGUSER=environment["POSTGRES_USER"],
        PGPASSWORD=environment["POSTGRES_PASSWORD"],
    )
    with tempfile.TemporaryDirectory(prefix="agent-check-", dir=ROOT / ".runtime") as directory:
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
        if verification == "injections":
            from tests.support.injection_data import build

            build(folder)
        environment.update(auth_values(state_path))
        environment["SERVICE_STATE_FILE"] = str(state_path)
        environment["KNOWLEDGE_FILE"] = str(folder / "knowledge.jsonl")
        config = json.loads((ROOT / "configs/baseline.json").read_text())
        config.update(memory_max_facts=3, memory_top_k=3)
        if not live:
            config.update(
                embedding_dimensions=8,
                embedding_usd_per_million=0,
                model_input_usd_per_million=0,
                model_cached_usd_per_million=0,
                model_output_usd_per_million=0,
            )
        config_path = folder / "config.json"
        config_path.write_text(json.dumps(config))
        proof = folder / "proof"
        proof.mkdir(mode=0o777)
        proof.chmod(0o777)
        target = None
        if verification:
            target = (
                ROOT
                / "artifacts"
                / verification
                / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6])
            )
            target.mkdir(parents=True)
            for path in folder.glob("*.json*"):
                (proof / path.name).write_bytes(path.read_bytes())
            files = [
                *Path("src").rglob("*.py"),
                *Path("tests").rglob("*.py"),
                *Path("configs").rglob("*.json"),
                *Path("configs/prompts").glob("*.txt"),
                Path("tools/check_agent.py"),
            ]
            (proof / "freeze.json").write_text(
                json.dumps(
                    {
                        "created_at": datetime.now(UTC).isoformat(),
                        "verification": verification,
                        "provider": "OpenAI" if live else "scripted-protocol-only",
                        "files": {
                            str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files
                        },
                        "config": config,
                        "scope": "Supplementary checks; historical evaluation is unchanged",
                    },
                    indent=2,
                )
            )
        override = folder / "compose.json"
        services_config = {
            name: {"volumes": [str(config_path) + ":/app/configs/baseline.json:ro"]}
            for name in ("agent-api", "other-agent", "other-scope-agent", "crash-agent")
        }
        if verification == "faults":
            services_config["domain-api"] = {
                "image": environment["COMPOSE_PROJECT_NAME"] + "-tests:agent-v1",
                "command": [
                    "python",
                    "-m",
                    "uvicorn",
                    "tests.support.dependency_faults:create_fault_app",
                    "--factory",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "8080",
                    "--no-access-log",
                ],
                "volumes": [str(proof) + ":/proof"],
            }
        if verification == "release":
            services_config["domain-api"] = {
                "volumes": [str(config_path) + ":/app/configs/baseline.json:ro"]
            }
        limited = {
            **config,
            "version": "agent-limits-v1",
            "max_llm_calls": 2,
            "max_tool_calls": 2,
            "max_repeated_tool_calls": 1,
            "max_context_checks": 2,
            "max_output_bytes": 128,
            "max_input_tokens": 10000,
            "history_context_tokens": 500,
            "provider_timeout_seconds": 1,
            "deadline_seconds": 10,
        }
        deadline = {
            **config,
            "version": "agent-deadline-v1",
            "deadline_seconds": 2,
            "provider_timeout_seconds": 2,
            "tool_timeout_seconds": 1,
        }
        for name, variant in (("limited-agent", limited), ("deadline-agent", deadline)):
            path = folder / (name + ".json")
            path.write_text(json.dumps(variant))
            services_config[name] = {"volumes": [str(path) + ":/app/configs/baseline.json:ro"]}
        override.write_text(json.dumps({"services": services_config}))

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
                    "tests/compose/agent.yaml",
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
                "AGENT_LIVE",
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
                "Starting isolated agent checks: "
                + ("PAID OpenAI embeddings" if live else "offline provider contracts"),
                flush=True,
            )
            compose("build", "migrate", "tests")
            services = (
                ["agent-api", "domain-api", "jaeger"]
                + ([] if verification else ["other-agent", "other-scope-agent"])
                + (["crash-agent"] if verification == "faults" else [])
                + (
                    []
                    if live or verification
                    else ["limited-agent", "deadline-agent", "crash-agent"]
                )
                + ([] if live else ["embedding-provider"])
            )
            compose("--profile", "agent-tests", "--profile", "rag-tests", "up", "--wait", *services)
            compose("run", "--rm", "seed-domain")
            client(
                "python",
                "-m",
                "nimbusdesk.manage",
                "index",
                "--input",
                "/test-data/knowledge.jsonl",
            )
            module = (
                "tests.integration." + verification
                if verification
                else "tests.integration.observability_http"
                if observability
                else "tests.integration.agent_live"
                if live
                else "tests.integration.agent_http"
            )
            completed = client("python", "-m", module, required=False)
            print(completed.stderr[-12000:], flush=True)
            result_path = proof / "result.json"
            if not result_path.exists():
                result_path.write_text(
                    json.dumps(
                        {
                            "successful": False,
                            "tests_run": 0,
                            "error": "Test module exited before writing a result",
                        }
                    )
                )
            result = json.loads(result_path.read_text())
            if completed.returncode:
                target = (
                    target
                    or ROOT / "artifacts/agent" / "attempts" / environment["COMPOSE_PROJECT_NAME"]
                )
                target.mkdir(parents=True, exist_ok=True)
                for path in proof.glob("*.json"):
                    (target / path.name).write_text(path.read_text())
                (target / "diagnostics.txt").write_text(completed.stderr[-12000:])
                raise RuntimeError(
                    "Agent HTTP checks failed; evidence saved in " + str(target.relative_to(ROOT))
                )
            if not result["successful"] or not result["tests_run"]:
                raise RuntimeError("Agent checks did not execute successfully")
            if verification == "release":
                for phase in ("candidate", "rollback"):
                    variant = json.loads(
                        (
                            ROOT
                            / (
                                "configs/candidate.json"
                                if phase == "candidate"
                                else "configs/baseline.json"
                            )
                        ).read_text()
                    )
                    selected = {
                        **config,
                        "version": variant["version"],
                        "agent_prompt": variant["agent_prompt"],
                    }
                    config_path.write_text(json.dumps(selected))
                    compose("restart", "agent-api", "domain-api")
                    compose("up", "--wait", "agent-api", "domain-api", "jaeger")
                    checked = client("python", "-m", module, phase)
                    print(checked.stdout[-6000:], flush=True)
                result = json.loads((proof / "result.json").read_text())
            if not live and not observability and not verification:
                lifecycle = client(
                    "python", "-m", "tests.integration.proposal_lifecycle_http", required=False
                )
                print(lifecycle.stderr[-12000:], flush=True)
                if lifecycle.returncode:
                    target = ROOT / "artifacts/agent/attempts" / environment["COMPOSE_PROJECT_NAME"]
                    target.mkdir(parents=True, exist_ok=True)
                    for path in proof.glob("*.json"):
                        (target / path.name).write_text(path.read_text())
                    (target / "diagnostics.txt").write_text(lifecycle.stderr[-12000:])
                    raise RuntimeError(
                        "Proposal lifecycle checks failed; evidence in " + str(target)
                    )
                result["proposal_lifecycle"] = json.loads(
                    (proof / "proposal-lifecycle.json").read_text()
                )
            compose(
                "restart",
                "postgres",
                "agent-api",
                "domain-api",
                "jaeger",
                *([] if verification else ["other-scope-agent"]),
            )
            compose(
                "--profile",
                "agent-tests",
                "up",
                "--wait",
                "agent-api",
                "domain-api",
                "jaeger",
                *([] if verification else ["other-agent", "other-scope-agent"]),
            )
            client(
                "python",
                "-c",
                "from "
                + ("tests.support.verification" if verification else module)
                + " import verify_restart; verify_restart()",
            )
            if not live and not observability and not verification:
                client(
                    "python",
                    "-c",
                    "from tests.integration.proposal_lifecycle_http import "
                    "verify_restart; verify_restart()",
                )
                result["superseded_confirmation_rejected_after_restart"] = True
            result.update(
                checked_at=datetime.now(UTC).isoformat(),
                **(
                    {"restart_preserved_traces_and_metrics": True}
                    if observability
                    else {"restart_preserved_request_and_history": True}
                ),
                randomised_source_data=True,
            )
            if not live and not observability and not verification:
                result.update(
                    restart_preserved_agent_checkpoint=True,
                    owner_and_namespace_isolation=True,
                )
            exported = {
                path.name: path.read_text()
                for path in proof.glob("*.json")
                if path.name not in {"result.json", "restart.json"}
            }
        except Exception as error:
            if verification:
                (proof / "host-error.json").write_text(
                    json.dumps(
                        {
                            "successful": False,
                            "phase": "orchestration",
                            "error_type": type(error).__name__,
                        },
                        indent=2,
                    )
                )
            raise
        finally:
            if verification and target is not None:
                for path in proof.iterdir():
                    if path.is_file():
                        (target / path.name).write_bytes(path.read_bytes())
            cleanup = compose(
                "--profile",
                "agent-tests",
                "--profile",
                "rag-tests",
                "down",
                "--volumes",
                "--remove-orphans",
                required=False,
            )
            if cleanup.returncode:
                raise RuntimeError(
                    "Cannot clean isolated agent resources: " + cleanup.stderr[-2000:]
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
                    raise RuntimeError("Temporary agent " + kind + " resources remain")
        result["temporary_resources_removed"] = True
        target = target or (
            ROOT
            / ("artifacts/observability" if observability else "artifacts/agent")
            / ("live" if live else "offline")
        )
        target.mkdir(parents=True, exist_ok=True)
        (target / "checks.json").write_text(json.dumps(result, indent=2) + "\n")
        for name, value in exported.items():
            (target / name).write_text(value + "\n")
        print(json.dumps(result, indent=2))
        if verification:
            print("Evidence: " + str(target.relative_to(ROOT)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Isolated agent checks; offline and free by default"
    )
    parser.add_argument(
        "--live-key-file", type=Path, help="Explicit paid OpenAI smoke with an external key file"
    )
    parser.add_argument(
        "--observability", action="store_true", help="Required trace and metrics checks"
    )
    parser.add_argument("--verification", choices=("faults", "injections", "release"))
    arguments = parser.parse_args()
    if arguments.verification and arguments.observability:
        parser.error("Choose observability or verification")
    if arguments.verification == "injections" and not arguments.live_key_file:
        parser.error("Injection verification requires --live-key-file for actual OpenAI")
    if arguments.verification in ("faults", "release") and arguments.live_key_file:
        parser.error("Fault/release verification is offline; omit --live-key-file")
    run_check(arguments.live_key_file, arguments.observability, arguments.verification)
