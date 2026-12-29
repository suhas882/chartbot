import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.core.cloud_llm import ModelUnavailable, ToolCallingClient


@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        status, body, seen = 200, b"", {}

        def do_POST(self):
            Handler.seen = {"auth": self.headers["Authorization"],
                            "body": json.loads(self.rfile.read(int(self.headers["Content-Length"])))}
            self.send_response(Handler.status)
            self.end_headers()
            self.wfile.write(Handler.body)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield Handler, ToolCallingClient("Test", f"http://127.0.0.1:{httpd.server_port}/", "some-model", "secret-key")
    httpd.shutdown()
    httpd.server_close()


def test_request_and_reply(server):
    handler, client = server
    handler.body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "hi"}}]}).encode()
    assert client.chat([{"role": "user", "content": "hello"}], [{"type": "function"}])["content"] == "hi"
    assert handler.seen["auth"] == "Bearer secret-key"
    assert handler.seen["body"]["model"] == "some-model" and handler.seen["body"]["tools"]


@pytest.mark.parametrize("status, body", [(429, b"secret-key"), (200, b"not json"), (200, b"{}"), (200, b'{"choices": []}')])
def test_bad_replies_become_one_safe_error(server, status, body):
    handler, client = server
    handler.status, handler.body = status, body
    with pytest.raises(ModelUnavailable) as error:
        client.chat([], [])
    assert "secret-key" not in str(error.value)
