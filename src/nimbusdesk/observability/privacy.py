import base64
import binascii
import json
import logging
import os
import re
from collections.abc import Mapping

from pydantic import JsonValue, TypeAdapter

SENSITIVE = re.compile(
    r"^(authorization|proxy.authorization|api.key|openai.api.key|access.token|refresh.token|"
    r"token|password|secret|confirmation.mac|cookie|set.cookie|encrypted.content)$",
    re.I,
)
CREDENTIAL = re.compile(
    r"\b(authorization|api[_-]?key|access[_-]?token|password|secret)"
    r"([\s\"'\\]*[:=][\s\"'\\]*)([^\s,;\"'\\}]+)",
    re.I,
)
TOKEN = re.compile(r"\b(sk-[a-zA-Z0-9_-]{16,}|Bearer\s+[a-zA-Z0-9._~+/-]+=*)", re.I)
EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}\b")


def environment_secrets() -> tuple[str, ...]:
    values = [
        value
        for key, value in os.environ.items()
        if len(value) >= 16 and any(part in key for part in ("PASSWORD", "SECRET", "API_KEY"))
    ]
    encoded = os.environ.get("CLIENT_TOKENS")
    if encoded:
        try:
            decoded: object = json.loads(base64.urlsafe_b64decode(encoded))
        except (binascii.Error, ValueError, UnicodeError):
            logging.getLogger(__name__).warning("Optional client token map is malformed")
            decoded = None
        if isinstance(decoded, dict):
            values.extend(value for value in decoded.values() if isinstance(value, str))
    return tuple(values)


def safe_snapshot(value: object, secrets: tuple[str, ...] = ()) -> JsonValue:
    sensitive = (*environment_secrets(), *secrets)

    def clean(item: JsonValue) -> JsonValue:
        if isinstance(item, str):
            for secret in sensitive:
                if len(secret) >= 8:
                    item = item.replace(secret, "[REDACTED]")
            item = re.sub(r"(https?://)[^/\s@]+@", r"\1[REDACTED]@", item)
            item = re.sub(
                r"([?&](?:token|key|api_key|password|secret)=)[^&\s]+",
                r"\1[REDACTED]",
                item,
                flags=re.I,
            )
            item = TOKEN.sub("[REDACTED]", item)
            item = CREDENTIAL.sub(r"\1\2[REDACTED]", item)
            return EMAIL.sub("[REDACTED_EMAIL]", item)
        if isinstance(item, Mapping):
            return {
                key: "[REDACTED]" if SENSITIVE.fullmatch(key) else clean(child)
                for key, child in item.items()
            }
        if isinstance(item, list):
            return [clean(child) for child in item]
        return item

    return clean(TypeAdapter(JsonValue).validate_python(value))
