"""A stand-in for the Claude Messages API, for the tutor tests: streams scripted answers as SSE.

    mock = MockAnthropic(key="test-key")      # serves on 127.0.0.1:<mock.port>
    mock.reply = lambda body: Reply("Hello <note>x</note>")
    ... LLLM_TUTOR_BASE_URL=mock.url ...
    mock.requests                              # every request body, in order
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Reply:
    def __init__(self, text="", status=200, stop="end_turn", chunk=3, delay=0.0, usage=None, before=None):
        self.text, self.status, self.stop, self.chunk, self.delay = text, status, stop, chunk, delay
        self.usage = usage or {"input_tokens": 50, "cache_creation_input_tokens": 1000,
                               "cache_read_input_tokens": 0, "output_tokens": 20,
                               "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 800}}
        self.before = before  # called just before answering (to change something meanwhile)


class MockAnthropic:
    def __init__(self, key="test-key"):
        self.key, self.requests = key, []
        self.reply = lambda body: Reply("Plain answer.")
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                auth = self.headers.get("Authorization", "")
                key = self.headers.get("x-api-key") or (auth[7:] if auth.startswith("Bearer ") else None)
                body["_headers"] = {"key": key, "anthropic-version": self.headers.get("anthropic-version")}
                mock.requests.append(body)
                if self.path.split("?")[0] != "/v1/messages":
                    return self._json(404, {"type": "error", "error": {"type": "not_found_error", "message": "no"}})
                if key != mock.key:
                    return self._json(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})
                r = mock.reply(body)
                if r.before:
                    r.before()
                if r.status != 200:
                    return self._json(r.status, {"type": "error", "error": {"type": "api_error", "message": r.text}})
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                u = r.usage
                start = {"input_tokens": u["input_tokens"], "output_tokens": 1,
                         "cache_creation_input_tokens": u["cache_creation_input_tokens"],
                         "cache_read_input_tokens": u["cache_read_input_tokens"], "cache_creation": u.get("cache_creation")}
                try:
                    self._event("message_start", {"type": "message_start", "message": {
                        "id": "msg_mock", "type": "message", "role": "assistant", "model": body.get("model"),
                        "content": [], "stop_reason": None, "stop_sequence": None, "usage": start}})
                    self._event("content_block_start", {"type": "content_block_start", "index": 0,
                                                        "content_block": {"type": "text", "text": ""}})
                    for i in range(0, len(r.text), r.chunk):
                        self._event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                            "delta": {"type": "text_delta", "text": r.text[i:i + r.chunk]}})
                        if r.delay:
                            time.sleep(r.delay)
                    self._event("content_block_stop", {"type": "content_block_stop", "index": 0})
                    self._event("message_delta", {"type": "message_delta",
                                                  "delta": {"stop_reason": r.stop, "stop_sequence": None},
                                                  "usage": {"output_tokens": u["output_tokens"]}})
                    self._event("message_stop", {"type": "message_stop"})
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client stopped reading (a cancelled answer)

            def _event(self, name, data):
                self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
