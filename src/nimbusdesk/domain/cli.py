import argparse
import base64
import json
import os
import sys
from pathlib import Path
from urllib.parse import quote

from nimbusdesk.platform.http_client import TransportError, request_json


def load_token(path: Path, user_id: str) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if name == "CLIENT_TOKENS":
            decoded: object = json.loads(base64.b64decode(value, altchars=b"-_", validate=True))
            if isinstance(decoded, dict):
                token = decoded.get(user_id)
                if isinstance(token, str) and token:
                    return token
    raise ValueError("User token is not configured; check --user and --credentials")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", required=True)
    parser.add_argument("--url", default=os.environ.get("AGENT_URL", "http://127.0.0.1:18080"))
    parser.add_argument("--credentials", type=Path, default=Path(".env.auth"))
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--input", type=Path, required=True)
    get = commands.add_parser("get")
    get.add_argument("proposal_id")
    update = commands.add_parser("update")
    update.add_argument("proposal_id")
    update.add_argument("--input", type=Path, required=True)
    confirm = commands.add_parser("confirm")
    confirm.add_argument("proposal_id")
    confirm.add_argument("--version", type=int, required=True)
    confirm.add_argument("--body-hash", required=True)
    arguments = parser.parse_args()
    try:
        token = load_token(arguments.credentials, arguments.user)
        path = "/v1/proposals"
        method = "GET"
        body: object | None = None
        if arguments.command == "prepare":
            method = "POST"
            body = json.loads(arguments.input.read_text())
        else:
            path += "/" + quote(arguments.proposal_id, safe="")
            if arguments.command == "update":
                method = "PATCH"
                body = json.loads(arguments.input.read_text())
            elif arguments.command == "confirm":
                method = "POST"
                path += "/confirm"
                body = {"version": arguments.version, "body_hash": arguments.body_hash}
        status, result = request_json(
            arguments.url.rstrip("/") + path, method, {"Authorization": "Bearer " + token}, body, 50
        )
    except (OSError, ValueError, TransportError) as error:
        print(f"Request failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(status >= 400)


if __name__ == "__main__":
    raise SystemExit(main())
