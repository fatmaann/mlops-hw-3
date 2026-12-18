import json
import select
import socket
import threading
import time
import uuid
from collections import deque
from http.server import ThreadingHTTPServer

from tests.support.embedding_provider import Provider


class AgentProvider(Provider):
    protocol_version = "HTTP/1.1"
    plans: deque = deque()
    captured: list = []
    release = threading.Event()
    lock = threading.Lock()
    active = 0

    def do_GET(self) -> None:
        if self.path == "/agent-state":
            with self.lock:
                self.reply(
                    200,
                    {
                        "captured": self.captured,
                        "active": AgentProvider.active,
                        "remaining": len(self.plans),
                    },
                )
        else:
            super().do_GET()

    def do_POST(self) -> None:
        if self.path not in {"/agent-control", "/v1/responses"}:
            super().do_POST()
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/agent-control":
            with self.lock:
                if "plans" in body:
                    self.plans.clear()
                    self.plans.extend(body["plans"])
                    self.captured.clear()
                    self.release.clear()
                if body.get("release"):
                    self.release.set()
                self.reply(200, {"ok": True})
            return
        with self.lock:
            self.captured.append(body)
            plan = self.plans.popleft() if self.plans else {"status": 503}
            AgentProvider.active += 1
        try:
            if plan.get("pause_before"):
                self.wait_for_release()
            status = plan.get("status", 200)
            if status != 200:
                self.reply(status, {"error": {"message": "Controlled provider status"}})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            response_id = "resp_" + uuid.uuid4().hex
            model = plan.get("model", body["model"])
            output = list(plan.get("output", []))
            text = plan.get("text", "")
            if text:
                output.insert(
                    0,
                    {
                        "type": "message",
                        "id": "msg_" + uuid.uuid4().hex,
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": text, "annotations": []}],
                    },
                )
            self.event(
                {
                    "type": "response.created",
                    "response": {"id": response_id, "status": "in_progress"},
                }
            )
            chunks = plan.get("chunks", [text] if text else [])
            for index, chunk in enumerate(chunks):
                if plan.get("pause_after_delta") and index:
                    self.wait_for_release()
                time.sleep(plan.get("delay", 0))
                self.event(
                    {
                        "type": "response.output_text.delta",
                        "delta": chunk,
                        "output_index": 0,
                        "content_index": 0,
                    }
                )
                if plan.get("break_after_delta"):
                    return
            if plan.get("pause_after_text"):
                self.wait_for_release()
            final = {
                "id": response_id,
                "model": model,
                "status": plan.get("final_status", "completed"),
                "output": output,
                "usage": {
                    "input_tokens": max(1, len(json.dumps(body)) // 4),
                    "output_tokens": max(1, len(text) // 4),
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            }
            if "usage" in plan:
                final["usage"] = plan["usage"]
            if plan.get("omit_terminal"):
                return
            self.event({"type": "response." + final["status"], "response": final})
        except (BrokenPipeError, ConnectionError, OSError):
            pass
        finally:
            with self.lock:
                AgentProvider.active -= 1
            self.close_connection = True

    def wait_for_release(self) -> None:
        until = time.monotonic() + 30
        while not self.release.is_set() and time.monotonic() < until:
            ready, _, _ = select.select([self.connection], [], [], 0.05)
            if ready and not self.connection.recv(1, socket.MSG_PEEK):
                raise ConnectionError("Provider peer closed the connection")

    def event(self, payload: object) -> None:
        self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")
        self.wfile.flush()


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), AgentProvider).serve_forever()
