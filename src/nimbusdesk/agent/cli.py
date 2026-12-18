import argparse
import http.client
import json
import os
import sys
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

from nimbusdesk.domain.cli import load_token


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", required=True)
    parser.add_argument("--credentials", type=Path, default=Path(".env.auth"))
    parser.add_argument("--url", default=os.environ.get("AGENT_URL", "http://127.0.0.1:18080"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("new")
    for name in ("history", "send"):
        command = commands.add_parser(name)
        command.add_argument("dialog_id")
        if name == "send":
            command.add_argument("--text", required=True)
            command.add_argument("--key", default=None)
    status = commands.add_parser("status")
    status.add_argument("request_id")
    confirm = commands.add_parser("confirm")
    confirm.add_argument("proposal_id")
    confirm.add_argument("--version", type=int, required=True)
    confirm.add_argument("--body-hash", required=True)
    confirm.add_argument("--key", default=None)
    memory = commands.add_parser("memory-save")
    memory.add_argument("--text", required=True)
    memory.add_argument("--key", default=None)
    search = commands.add_parser("memory-search")
    search.add_argument("--query", required=True)
    args = parser.parse_args()
    connection: http.client.HTTPConnection | None = None
    try:
        token = load_token(args.credentials, args.user)
        target = urlsplit(args.url)
        if (
            target.scheme not in {"http", "https"}
            or not target.hostname
            or target.username
            or target.password
        ):
            raise ValueError("Configure a plain HTTP(S) agent URL")
        connection_class = (
            http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        )
        connection = connection_class(target.hostname, target.port, timeout=90)
        method = "POST"
        body: object = None
        key = getattr(args, "key", None) or uuid.uuid4().hex
        if args.command == "new":
            path = "/v1/dialogs"
        elif args.command in {"history", "send"}:
            path = "/v1/dialogs/" + quote(args.dialog_id, safe="") + "/messages"
            if args.command == "history":
                method = "GET"
            else:
                body = {"text": args.text}
        elif args.command == "status":
            method = "GET"
            path = "/v1/requests/" + quote(args.request_id, safe="")
        elif args.command == "confirm":
            path = "/v1/proposals/" + quote(args.proposal_id, safe="") + "/confirm"
            body = {"version": args.version, "body_hash": args.body_hash}
        elif args.command == "memory-save":
            path = "/v1/memories"
            body = {"text": args.text}
        else:
            path = "/v1/memories/search"
            body = {"query": args.query}
        connection.request(
            method,
            path,
            body=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Idempotency-Key": key,
            },
        )
        response = connection.getresponse()
        if "text/event-stream" not in response.getheader("Content-Type", ""):
            result = json.loads(response.read(4_194_304))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return int(
                response.status >= 400
                or (isinstance(result, dict) and result.get("state") in {"error", "cancelled"})
            )
        print(
            "request_id=" + str(response.getheader("X-Request-ID")) + " key=" + key, file=sys.stderr
        )
        kind = ""
        data = []
        terminal = None
        while line := response.readline():
            value = line.decode().rstrip("\r\n")
            if value.startswith("event:"):
                kind = value[6:].strip()
            elif value.startswith("data:"):
                data.append(value[5:].strip())
            elif not value and data:
                event: object = json.loads("\n".join(data))
                if isinstance(event, dict):
                    if kind == "text_delta" and isinstance(event.get("delta"), str):
                        print(event["delta"], end="", flush=True)
                    elif kind == "terminal":
                        terminal = event
                    else:
                        print(
                            json.dumps({"event": kind, "data": event}, ensure_ascii=False),
                            file=sys.stderr,
                        )
                data = []
        print()
        if not isinstance(terminal, dict):
            print("Stream interrupted; inspect the request ID before retrying", file=sys.stderr)
            return 1
        print(json.dumps(terminal, ensure_ascii=False), file=sys.stderr)
        return int(terminal.get("state") != "completed")
    except KeyboardInterrupt:
        print("\nStream closed; inspect request status", file=sys.stderr)
        return 130
    except (OSError, ValueError, http.client.HTTPException) as error:
        print(
            "Client request failed: "
            + type(error).__name__
            + "; check URL, credentials and health",
            file=sys.stderr,
        )
        return 1
    finally:
        if connection:
            connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
