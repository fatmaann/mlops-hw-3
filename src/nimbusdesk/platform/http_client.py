import http.client
import json
from urllib.parse import urlsplit


class TransportError(Exception):
    pass


def request_json(
    url: str,
    method: str,
    headers: dict[str, str],
    body: object | None,
    timeout: float,
    max_response_bytes: int = 131072,
) -> tuple[int, object]:
    target = urlsplit(url)
    if (
        target.scheme not in {"http", "https"}
        or not target.hostname
        or target.username
        or target.password
    ):
        raise TransportError("Configure a plain HTTP(S) service URL without credentials")
    connection_class = (
        http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_class(target.hostname, target.port, timeout=timeout)
    try:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        path = target.path or "/"
        if target.query:
            path += "?" + target.query
        connection.request(
            method, path, body=data, headers={"Content-Type": "application/json", **headers}
        )
        response = connection.getresponse()
        content = response.read(max_response_bytes + 1)
        if len(content) > max_response_bytes or not 200 <= response.status < 600:
            raise TransportError("Unexpected service response; inspect service health")
        if 300 <= response.status < 400:
            raise TransportError("Service redirect refused; check the configured URL")
        payload: object = json.loads(content)
        return response.status, payload
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise TransportError("Service response unavailable; retry the same operation") from error
    finally:
        connection.close()
