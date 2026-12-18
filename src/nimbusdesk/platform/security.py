import base64
import hashlib
import hmac
import json
import os
import re

from fastapi import HTTPException

from nimbusdesk.contracts import Principal, TicketBody
from nimbusdesk.platform.config import ConfigError, object_value


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def body_hash(body: TicketBody) -> str:
    return hashlib.sha256(canonical(body.model_dump())).hexdigest()


def namespace() -> str:
    value = os.environ.get("NIMBUS_NAMESPACE", "local")
    if not value or len(value) > 256:
        raise ConfigError("NIMBUS_NAMESPACE must contain 1 to 256 characters")
    return value


def bearer(authorization: str | None) -> str:
    if authorization is None:
        raise HTTPException(401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"})
    scheme, separator, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not separator or not token or len(token) > 512:
        raise HTTPException(401, "Invalid bearer token", headers={"WWW-Authenticate": "Bearer"})
    return token


def auth_hashes() -> dict[str, str]:
    try:
        encoded = os.environ["AUTH_TOKEN_HASHES"]
        payload: object = json.loads(base64.b64decode(encoded, altchars=b"-_", validate=True))
        mapping = object_value(payload, "AUTH_TOKEN_HASHES")
    except (KeyError, ValueError):
        raise ConfigError("Authentication is not configured; run make configure") from None
    result = {}
    for digest, owner in mapping.items():
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not isinstance(owner, str) or not owner:
            raise ConfigError("AUTH_TOKEN_HASHES must map token SHA-256 digests to user IDs")
        result[digest] = owner
    if not result:
        raise ConfigError("Configure at least one test identity token")
    return result


def token_owner(token: str) -> str:
    mapping = auth_hashes()
    digest = hashlib.sha256(token.encode()).hexdigest()
    owner = mapping.get(digest)
    if owner is None:
        raise HTTPException(401, "Invalid bearer token", headers={"WWW-Authenticate": "Bearer"})
    return owner


def confirmation_mac(
    principal: Principal, proposal_id: str, version: int, body: TicketBody, key: str
) -> str:
    secret = os.environ.get("CONFIRMATION_SECRET", "")
    if len(secret) < 32:
        raise HTTPException(503, "Confirmation secret is not configured; run make configure")
    message = {
        "namespace": namespace(),
        "user_id": principal.user_id,
        "tenant_id": principal.tenant_id,
        "proposal_id": proposal_id,
        "version": version,
        "body_hash": body_hash(body),
        "idempotency_key": key,
        "operation": "POST /v1/tickets",
    }
    return hmac.new(secret.encode(), canonical(message), hashlib.sha256).hexdigest()


def require_confirmation(
    principal: Principal, proposal_id: str, version: int, body: TicketBody, key: str, mac: str
) -> None:
    expected = confirmation_mac(principal, proposal_id, version, body, key)
    if len(mac) != 64 or not hmac.compare_digest(expected, mac):
        raise HTTPException(403, "Valid confirmation of this exact proposal is required")
