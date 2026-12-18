import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psycopg
from psycopg import sql

from nimbusdesk.platform.http_client import TransportError, request_json
from tools.configure import auth_values


def admin(database: str | None = None):
    return psycopg.connect(
        host=os.environ["PGHOST"],
        dbname=database or os.environ["EVAL_ADMIN_DB"],
        user=os.environ["EVAL_ADMIN_USER"],
        password=os.environ["EVAL_ADMIN_PASSWORD"],
        autocommit=True,
        connect_timeout=3,
    )


def clone_database(template: str) -> str:
    name = "attempt_" + uuid.uuid4().hex
    with admin() as connection:
        connection.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(template)
            )
        )
    return name


def drop_database(name: str) -> None:
    if not name.startswith(("attempt_", "template_")):
        raise ValueError("Refusing to delete a non-evaluation database")
    with admin() as connection:
        connection.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Application:
    def __init__(self, database: str, variant: str, state: Path, fault: str | None) -> None:
        self.namespace = "evaluation_" + uuid.uuid4().hex
        self.auth = auth_values(state)
        self.domain_port, self.agent_port = port(), port()
        allowed = (
            "PATH",
            "HOME",
            "PYTHONPATH",
            "PYTHONDONTWRITEBYTECODE",
            "LANG",
            "PGHOST",
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
        )
        self.base = {k: os.environ[k] for k in allowed if k in os.environ}
        self.base.update(
            PGDATABASE=database,
            NIMBUS_NAMESPACE=self.namespace,
            CONFIG_FILE="/app/configs/" + variant + ".json",
            CONFIRMATION_SECRET=self.auth["CONFIRMATION_SECRET"],
            DOMAIN_URL="http://127.0.0.1:" + str(self.domain_port),
            JAEGER_URL="http://jaeger:16686",
            JAEGER_HEALTH_URL="http://jaeger:13133",
            OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="http://jaeger:4318/v1/traces",
            LANGSMITH_TRACING="false",
            LANGCHAIN_TRACING_V2="false",
        )
        self.fault = fault
        self.processes = {}
        self.logs = []
        try:
            self.start("domain")
            self.start("agent")
        except Exception:
            self.close()
            raise

    @property
    def url(self) -> str:
        return "http://127.0.0.1:" + str(self.agent_port)

    def start(self, service: str, normal: bool = False) -> None:
        environment = dict(self.base)
        environment.update(
            SERVICE=service,
            PGUSER="nimbus_" + service,
            PGPASSWORD=os.environ[service.upper() + "_DB_PASSWORD"],
        )
        factory = "nimbusdesk.app:create_app"
        if service == "domain":
            environment.pop("OPENAI_API_KEY", None)
            environment["AUTH_TOKEN_HASHES"] = self.auth["AUTH_TOKEN_HASHES"]
            if (
                self.fault in ("lost_write_response_once", "crash_domain_after_commit")
                and not normal
            ):
                factory = "evaluation.faults:create_domain_app"
                environment["EVAL_DOMAIN_FAULT"] = self.fault
        if service == "agent" and self.fault == "stale_vector_memory":
            factory = "evaluation.faults:create_stale_app"
            environment["EVAL_STALE_FILE"] = "/tmp/" + self.namespace + "-stale.json"
        handle = open(
            "/tmp/" + self.namespace + "-" + service + "-" + uuid.uuid4().hex + ".log", "wb"
        )
        self.logs.append(handle)
        target = self.domain_port if service == "domain" else self.agent_port
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                factory,
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(target),
                "--no-access-log",
            ],
            env=environment,
            stdout=handle,
            stderr=subprocess.STDOUT,
        )
        self.processes[service] = process
        for _ in range(120):
            if process.poll() is not None:
                raise RuntimeError(service + " process exited during startup")
            try:
                status, _ = request_json(
                    "http://127.0.0.1:" + str(target) + "/health", "GET", {}, None, 1
                )
                if status == 200:
                    return
            except TransportError:
                pass
            time.sleep(0.05)
        raise RuntimeError(service + " did not become ready")

    def restart(self, service: str) -> None:
        process = self.processes.get(service)
        if process and process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        self.start(service, normal=True)

    def close(self) -> None:
        for process in self.processes.values():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        for handle in self.logs:
            handle.close()
