import ipaddress
import json
import os
import secrets
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from tools.configure import auth_values

ROOT = Path(__file__).resolve().parents[1]


def trace_present(payload: object, trace_id: str, span_id: str) -> bool:
    if not isinstance(payload, dict) or not isinstance(payload.get("result"), dict):
        return False
    resources = payload["result"].get("resourceSpans")
    if not isinstance(resources, list):
        return False
    for resource in resources:
        if not isinstance(resource, dict) or not isinstance(resource.get("scopeSpans"), list):
            continue
        for scope in resource["scopeSpans"]:
            if not isinstance(scope, dict) or not isinstance(scope.get("spans"), list):
                continue
            for span in scope["spans"]:
                if (
                    isinstance(span, dict)
                    and span.get("traceId") == trace_id
                    and span.get("spanId") == span_id
                ):
                    return True
    return False


def available_subnet() -> str:
    ids = subprocess.check_output(["docker", "network", "ls", "--quiet"], text=True).split()
    networks = json.loads(
        subprocess.check_output(["docker", "network", "inspect", *ids], text=True)
    )
    used = [
        ipaddress.ip_network(config["Subnet"])
        for network in networks
        for config in network.get("IPAM", {}).get("Config", []) or []
        if config.get("Subnet")
    ]
    pool = ipaddress.ip_network(os.environ.get("CHECK_NETWORK_POOL", "10.250.0.0/16"))
    for candidate in pool.subnets(new_prefix=28):
        if not any(candidate.overlaps(network) for network in used if network.version == 4):
            return str(candidate)
    raise RuntimeError("No free check subnet; set CHECK_NETWORK_POOL to an unused IPv4 /16")


def variant_inputs(directory: Path) -> dict:
    state = json.loads((ROOT / "data/service_state.json").read_text())
    docs = [json.loads(line) for line in (ROOT / "data/knowledge.jsonl").read_text().splitlines()]
    tenants = {row["tenant_id"]: "org_" + uuid.uuid4().hex for row in state["accounts"]}
    users = {row["user_id"]: "user_" + uuid.uuid4().hex for row in state["identities"]}
    services = {
        row["service_id"]: "service_" + uuid.uuid4().hex for row in state["service_statuses"]
    }
    documents = {row["document_id"]: "doc_" + uuid.uuid4().hex for row in docs}
    for row in state["accounts"]:
        row["tenant_id"] = tenants[row["tenant_id"]]
        row["plan"] = "plan_" + uuid.uuid4().hex
        row["storage_limit_gib"] += 53
    for row in state["identities"]:
        row["user_id"] = users[row["user_id"]]
        row["tenant_id"] = tenants[row["tenant_id"]]
    for row in state["service_statuses"]:
        row["service_id"] = services[row["service_id"]]
        row["status"] = "state_" + uuid.uuid4().hex
    for row in state["tickets"]:
        row["ticket_id"] = "ticket_" + uuid.uuid4().hex
        row["tenant_id"] = tenants[row["tenant_id"]]
        row["user_id"] = users[row["user_id"]]
        row["service_id"] = services[row["service_id"]]
    for row in docs:
        row["document_id"] = documents[row["document_id"]]
        if row["tenant_id"] is not None:
            row["tenant_id"] = tenants[row["tenant_id"]]
    (directory / "state.json").write_text(json.dumps(state))
    (directory / "knowledge.jsonl").write_text("\n".join(json.dumps(doc) for doc in docs))
    return {
        **{
            name: len(state[name])
            for name in ("accounts", "identities", "service_statuses", "tickets")
        },
        "documents": len(docs),
    }


def run_check() -> None:
    environment = dict(os.environ)
    environment.update(
        {
            "COMPOSE_PROJECT_NAME": "nimbuscheck-" + uuid.uuid4().hex[:10],
            "POSTGRES_USER": "check_admin",
            "POSTGRES_DB": "check_database",
            "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
            "AGENT_DB_PASSWORD": secrets.token_urlsafe(32),
            "DOMAIN_DB_PASSWORD": secrets.token_urlsafe(32),
            "AGENT_PORT": "0",
            "JAEGER_PORT": "0",
            "DOCKER_SUBNET": available_subnet(),
            "OPENAI_API_KEY": "",
            "CONFIG": "baseline",
            "BUILDX_CONFIG": str(ROOT / ".runtime/buildx"),
        }
    )

    def compose(
        *arguments: str, input_text: str | None = None, required: bool = True
    ) -> subprocess.CompletedProcess:
        result = subprocess.run(
            ["docker", "compose", *arguments],
            cwd=ROOT,
            env=environment,
            input=input_text,
            text=True,
            capture_output=True,
        )
        if required and result.returncode:
            raise RuntimeError(result.stderr[-4000:] + result.stdout[-2000:])
        return result

    def query(
        statement: str, variables: dict[str, str] | None = None, required: bool = True
    ) -> subprocess.CompletedProcess:
        args = [
            "exec",
            "-T",
            "postgres",
            "psql",
            "-qAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            environment["POSTGRES_USER"],
            "-d",
            environment["POSTGRES_DB"],
        ]
        for key, value in (variables or {}).items():
            args.extend(["--set", f"{key}={value}"])
        return compose(*args, input_text=statement, required=required)

    def get_json(url: str) -> dict:
        with urlopen(url, timeout=15) as response:
            return json.load(response)

    def wait_for(url: str) -> dict:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                return get_json(url)
            except (OSError, URLError):
                time.sleep(0.3)
        raise RuntimeError("Health did not recover within 30 seconds; inspect project logs")

    def wait_for_trace(url: str, trace_id: str, span_id: str) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if trace_present(get_json(url), trace_id, span_id):
                    return
            except OSError:
                pass
            time.sleep(0.3)
        raise RuntimeError("Sent trace/span was not returned by Jaeger within 30 seconds")

    with tempfile.TemporaryDirectory(prefix="env-check-", dir=ROOT / ".runtime") as directory:
        directory_path = Path(directory)
        expected = variant_inputs(directory_path)
        environment.update(auth_values(directory_path / "state.json"))
        environment["SERVICE_STATE_FILE"] = str(directory_path / "state.json")
        environment["KNOWLEDGE_FILE"] = str(directory_path / "knowledge.jsonl")
        checks = []
        try:
            print("Starting isolated environment with changed IDs and values", flush=True)
            compose("up", "--build", "--wait", "agent-api", "domain-api", "jaeger")
            agent = "http://" + compose("port", "agent-api", "8080").stdout.strip()
            viewer = "http://" + compose("port", "jaeger", "16686").stdout.strip()
            health = wait_for(agent + "/health")
            if health["llm"]["status"] != "not_configured":
                raise RuntimeError("Offline health incorrectly claims live LLM access")
            checks.append("real_dependency_health_without_openai")
            for _ in range(2):
                compose("run", "--rm", "seed-domain")
                compose("run", "--rm", "seed-documents")
            count_query = "SELECT json_build_object(" + ", ".join(
                f"'{table}', (SELECT count(*) FROM domain.{table})"
                for table in ("accounts", "identities", "service_statuses", "tickets")
            )
            count_query += ", 'documents', (SELECT count(*) FROM rag.documents));"
            if json.loads(query(count_query).stdout) != expected:
                raise RuntimeError("Seed duplicated or lost input records")
            checks.append("seed_twice_no_duplicates_on_changed_data")
            ticket_id = "new_" + uuid.uuid4().hex
            query(
                "INSERT INTO domain.tickets SELECT :'ticket', user_id, tenant_id, service_id, "
                "'Persistence check', 'Created after seed', priority, status "
                "FROM domain.tickets LIMIT 1; "
                "UPDATE domain.accounts SET plan = 'changed-after-seed';",
                {"ticket": ticket_id},
            )
            compose("run", "--rm", "seed-domain")
            probe = query(
                "SELECT count(*) FROM domain.tickets WHERE ticket_id = :'ticket'; "
                "SELECT count(*) FROM domain.accounts WHERE plan = 'changed-after-seed';",
                {"ticket": ticket_id},
            ).stdout.splitlines()
            if probe != ["1", str(expected["accounts"])]:
                raise RuntimeError("Seed overwrote an application change or removed a new ticket")
            checks.append("seed_preserves_new_ticket_and_modified_account")
            denied = query(
                "SET ROLE nimbus_agent; SELECT count(*) FROM domain.accounts;", required=False
            )
            if denied.returncode == 0 or "permission denied" not in denied.stderr:
                raise RuntimeError("Agent database role can read domain data")
            for role, table in [
                ("nimbus_agent", "rag.documents"),
                ("nimbus_domain", "domain.accounts"),
            ]:
                query(f"SET ROLE {role}; SELECT count(*) FROM {table};")
            checks.append("role_separation_and_own_schema_access")
            for statement in (
                "UPDATE rag.documents SET title = title WHERE false;",
                "DELETE FROM rag.documents WHERE false;",
                "INSERT INTO rag.documents SELECT * FROM rag.documents WHERE false;",
            ):
                rejected = query("SET ROLE nimbus_agent; " + statement, required=False)
                if rejected.returncode == 0 or "permission denied" not in rejected.stderr:
                    raise RuntimeError("Agent runtime can modify the knowledge corpus")
            checks.append("agent_cannot_insert_update_delete_knowledge")
            compose(
                "exec",
                "-T",
                "agent-api",
                "python",
                "-c",
                "from pathlib import Path; import os; "
                "assert not list(Path('/app').rglob('cases_*.jsonl')); "
                "assert not os.getenv('DOMAIN_DB_PASSWORD'); "
                "assert os.getenv('PGUSER') == 'nimbus_agent'",
            )
            checks.append("runtime_excludes_evaluation_files_and_other_role_secrets")
            corpus = directory_path / "knowledge.jsonl"
            original_corpus = corpus.read_text()
            new_document = json.loads(original_corpus.splitlines()[0])
            new_document.update(document_id="doc_" + uuid.uuid4().hex, version=1)
            invalid_document = {**new_document, "version": 0}
            try:
                corpus.write_text(
                    original_corpus
                    + "\n"
                    + json.dumps(new_document)
                    + "\n"
                    + json.dumps(invalid_document)
                )
                failed_seed = compose("run", "--rm", "seed-documents", required=False)
                if failed_seed.returncode == 0:
                    raise RuntimeError("Invalid corpus was accepted")
                if query("SELECT count(*) FROM rag.documents;").stdout.strip() != str(
                    expected["documents"]
                ):
                    raise RuntimeError("Failed corpus transaction left partial documents")
            finally:
                corpus.write_text(original_corpus)
            compose("run", "--rm", "seed-documents")
            if (
                query(
                    "SELECT count(*) FROM domain.tickets WHERE ticket_id = :'ticket';",
                    {"ticket": ticket_id},
                ).stdout.strip()
                != "1"
            ):
                raise RuntimeError("Failed seed or retry removed an existing ticket")
            checks.append("invalid_corpus_rejected_without_partial_writes_and_retry_is_safe")
            trace_id = secrets.token_hex(16)
            span_id = secrets.token_hex(8)
            now = time.time_ns()
            span = {
                "resourceSpans": [
                    {
                        "resource": {
                            "attributes": [
                                {
                                    "key": "service.name",
                                    "value": {"stringValue": "environment-check"},
                                }
                            ]
                        },
                        "scopeSpans": [
                            {
                                "spans": [
                                    {
                                        "traceId": trace_id,
                                        "spanId": span_id,
                                        "name": "storage-restart-check",
                                        "kind": 1,
                                        "startTimeUnixNano": str(now),
                                        "endTimeUnixNano": str(now + 1000000),
                                    }
                                ]
                            }
                        ],
                    }
                ]
            }
            compose(
                "exec",
                "-T",
                "agent-api",
                "python",
                "-c",
                "import sys, urllib.request; "
                "request=urllib.request.Request('http://jaeger:4318/v1/traces', "
                "data=sys.stdin.buffer.read(), headers={'Content-Type':'application/json'}); "
                "urllib.request.urlopen(request, timeout=5).read()",
                input_text=json.dumps(span),
            )
            wait_for_trace(viewer + "/api/v3/traces/" + trace_id, trace_id, span_id)
            compose("down")
            compose("up", "--wait", "agent-api", "domain-api", "jaeger")
            agent = "http://" + compose("port", "agent-api", "8080").stdout.strip()
            viewer = "http://" + compose("port", "jaeger", "16686").stdout.strip()
            wait_for(agent + "/health")
            if (
                query(
                    "SELECT count(*) FROM domain.tickets WHERE ticket_id = :'ticket';",
                    {"ticket": ticket_id},
                ).stdout.strip()
                != "1"
            ):
                raise RuntimeError("New ticket did not survive down/up")
            wait_for_trace(viewer + "/api/v3/traces/" + trace_id, trace_id, span_id)
            checks.append("database_and_jaeger_trace_survive_down_up")
            compose("stop", "domain-api")
            try:
                get_json(agent + "/health")
                raise RuntimeError("Health stayed successful with domain API stopped")
            except HTTPError as error:
                if error.code != 503:
                    raise
            compose("start", "domain-api")
            wait_for(agent + "/health")
            checks.append("health_reports_dependency_failure_and_recovers")
            output = {
                "checked_at": datetime.now(UTC).isoformat(),
                "checks": checks,
                "input_counts": expected,
                "trace_id": trace_id,
                "config_fingerprint": health["config_fingerprint"],
                "paid_calls": 0,
            }
            artifacts = ROOT / "artifacts/environment"
            artifacts.mkdir(parents=True, exist_ok=True)
            (artifacts / "checks.json").write_text(json.dumps(output, indent=2))
            print(json.dumps(output, indent=2), flush=True)
        finally:
            compose("down", "--volumes", "--remove-orphans", required=False)


if __name__ == "__main__":
    (ROOT / ".runtime").mkdir(exist_ok=True)
    run_check()
