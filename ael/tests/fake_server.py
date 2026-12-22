"""A fake model server for tests: answers like Ollama (/api/*) or an OpenAI-compatible server (/v1/*)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeServer:
    """Answers like Ollama (/api/*) or an OpenAI-compatible server (/v1/*). `routes[path]` -> fn(body) -> (code, json)."""

    def __init__(self):
        self.requests: list[tuple[str, dict]] = []
        self.routes: dict = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, body):
                fake.requests.append((self.path, body))
                route = fake.routes.get(self.path)
                code, data = route(body) if route else (404, {"error": "no route"})
                raw = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self._reply(json.loads(self.rfile.read(length) or b"{}"))

            def do_GET(self):
                self._reply({})

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def bodies(self, path):
        return [b for p, b in self.requests if p == path]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def ollama_chat(content, **extra):
    def route(body):
        text = content(body) if callable(content) else content
        return 200, {"model": body["model"], "message": {"role": "assistant", "content": text},
                     "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 5, **extra}
    return route
