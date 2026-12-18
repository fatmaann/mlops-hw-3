import base64
import hashlib
import json
import os
import secrets
from pathlib import Path


def auth_values(state_path: Path) -> dict[str, str]:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    tokens = {}
    for identity in state["identities"]:
        user_id = identity["user_id"]
        if not isinstance(user_id, str) or not user_id or user_id in tokens:
            raise ValueError("Authentication requires unique non-empty user IDs in seed data")
        tokens[user_id] = secrets.token_urlsafe(32)
    hashes = {hashlib.sha256(token.encode()).hexdigest(): owner for owner, token in tokens.items()}
    return {
        "AUTH_TOKEN_HASHES": base64.urlsafe_b64encode(json.dumps(hashes).encode()).decode(),
        "CONFIRMATION_SECRET": secrets.token_urlsafe(32),
        "CLIENT_TOKENS": base64.urlsafe_b64encode(json.dumps(tokens).encode()).decode(),
    }


def configure_auth(root: Path, state_path: Path) -> bool:
    target = root / ".env.auth"
    if target.exists():
        return False
    values = auth_values(state_path)
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write("\n".join(f"{name}={value}" for name, value in values.items()) + "\n")
    return True


def configure(root: Path) -> bool:
    target = root / ".env"
    if target.exists():
        return False
    lines = (root / ".env.example").read_text(encoding="utf-8").splitlines()
    passwords = {"POSTGRES_PASSWORD", "AGENT_DB_PASSWORD", "DOMAIN_DB_PASSWORD"}
    rendered = []
    for line in lines:
        name, separator, value = line.partition("=")
        if name in passwords and not value:
            value = secrets.token_urlsafe(32)
        rendered.append(name + separator + value)
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write("\n".join(rendered) + "\n")
    return True


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    created = configure(root)
    print(
        "Created ignored .env with project-local passwords"
        if created
        else "Existing .env preserved"
    )
    auth_created = configure_auth(
        root, Path(os.environ.get("SERVICE_STATE_FILE", root / "data/service_state.json"))
    )
    print(
        "Created ignored .env.auth for seed identities"
        if auth_created
        else "Existing .env.auth preserved"
    )
