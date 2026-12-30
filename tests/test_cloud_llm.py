import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app.core.cloud_llm import ModelUnavailable, ToolCallingClient, _retry_after


@pytest.fixture
def server():
    class Handler(BaseHTTPRequestHandler):
        status, body, seen = 200, b"", {}

        delay = 0

        def do_POST(self):
            time.sleep(Handler.delay)
            Handler.seen = {"auth": self.headers["Authorization"],
                            "body": json.loads(self.rfile.read(int(self.headers["Content-Length"])))}
            self.send_response(Handler.status)
            self.end_headers()
            self.wfile.write(Handler.body)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield Handler, ToolCallingClient("Test", f"http://127.0.0.1:{httpd.server_port}/", "some-model", "secret-key", "low")
    httpd.shutdown()
    httpd.server_close()


def test_request_and_reply(server):
    handler, client = server
    handler.body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "hi"}}]}).encode()
    assert client.chat([{"role": "user", "content": "hello"}], [{"type": "function"}])["content"] == "hi"
    assert handler.seen["auth"] == "Bearer secret-key"
    assert handler.seen["body"]["model"] == "some-model" and handler.seen["body"]["tools"]
    assert handler.seen["body"]["reasoning_effort"] == "low"


@pytest.mark.parametrize("status, body", [(429, b"secret-key"), (200, b"not json"), (200, b"{}"), (200, b'{"choices": []}')])
def test_bad_replies_become_one_safe_error(server, status, body):
    handler, client = server
    handler.status, handler.body = status, body
    with pytest.raises(ModelUnavailable) as error:
        client.chat([], [])
    assert "secret-key" not in str(error.value)


def test_a_daily_limit_is_told_apart_from_a_short_one(server):
    handler, client = server
    for body, reason in ((b'{"error": {"message": "Rate limit reached on tokens per day (TPD): Limit 200000, Used 199000"}}', "has used up its allowance for today"),
                         (b'{"error": {"message": "Rate limit reached on tokens per minute (TPM): Limit 8000"}}', "is at its usage limit")):
        handler.status, handler.body = 429, body
        with pytest.raises(ModelUnavailable) as error:
            client.chat([], [])
        assert error.value.reason == reason


def test_slow_reply_is_reported_as_a_timeout(server):
    handler, client = server
    handler.delay = 0.6
    with pytest.raises(ModelUnavailable) as error:
        client.chat([], [], timeout=0.2)
    assert error.value.reason == "took too long to answer"


def test_rejected_key_is_explained(server):
    handler, client = server
    handler.status = 401
    with pytest.raises(ModelUnavailable) as error:
        client.chat([], [])
    assert error.value.reason == "rejected the API key"


def test_server_error_keeps_only_the_status_word(server):
    handler, client = server
    handler.status, handler.body = 503, b'[{"error": {"message": "secret-key", "status": "UNAVAILABLE"}}]'
    with pytest.raises(ModelUnavailable) as error:
        client.chat([], [])
    assert str(error.value) == "Test returned HTTP 503 UNAVAILABLE"


@pytest.mark.parametrize("header, seconds", [("7", 7), ("0.2", 1), ("900", 900), ("90000", 3600), (None, 60), ("soon", 60)])
def test_retry_after(header, seconds):
    assert _retry_after(header) == seconds
