import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Provider(BaseHTTPRequestHandler):
    mode = "normal"
    waiting = threading.Event()
    released = threading.Event()

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/control":
            Provider.mode = body["mode"]
            if Provider.mode == "paused":
                Provider.waiting.clear()
                Provider.released.clear()
            else:
                Provider.released.set()
            self.reply(200, {"mode": Provider.mode})
            return
        if self.path != "/v1/embeddings":
            self.reply(404, {"error": "missing"})
            return
        if Provider.mode == "unavailable":
            self.reply(503, {"error": "test-controlled outage"})
            return
        if Provider.mode == "paused":
            Provider.waiting.set()
            if not Provider.released.wait(15):
                self.reply(503, {"error": "test pause deadline"})
                return
        vectors = []
        for index, text in enumerate(body["input"]):
            seed = hashlib.sha256(text.encode()).digest()
            size = body["dimensions"] - (1 if Provider.mode == "malformed" else 0)
            vector = [(seed[offset % len(seed)] + 1) / 256 for offset in range(size)]
            vectors.append({"index": index, "embedding": vector})
        tokens = sum(len(text.encode()) for text in body["input"])
        self.reply(
            200,
            {
                "model": body["model"],
                "data": list(reversed(vectors)),
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            },
        )

    def do_GET(self) -> None:
        self.reply(200, {"waiting": Provider.waiting.is_set()})

    def reply(self, status: int, payload: object) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Provider).serve_forever()
