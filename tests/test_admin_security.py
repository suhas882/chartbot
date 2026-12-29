import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import DATA_DIR, RAW_DOCS_DIR
from app.core.files import safe_document_path

KEY = {"X-Admin-Key": "test-admin-key"}
EVENT = {"name": "Probe", "venue_name": "Hall", "city": "Pune", "event_date": "2027-02-01"}


class FakeStore:
    def add_chunks(self, chunks):
        pass

    def delete_document(self, filename):
        return 0


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin-key")
    monkeypatch.setattr(main, "vector_store", FakeStore())
    return TestClient(main.app)


def upload(client, name, body=b"# Title\nSome text to index.", headers=KEY):
    return client.post("/api/documents/upload", files={"file": (name, body, "text/markdown")}, headers=headers)


ADMIN_CALLS = [
    ("POST", "/api/events/create", {"json": EVENT}),
    ("POST", "/api/documents/upload", {"files": {"file": ("a.md", b"text")}}),
    ("DELETE", "/api/documents/a.md", {}),
    ("GET", "/api/agent/tickets", {}),
    ("POST", "/api/agent/approve", {"json": {"ticket_id": "x", "action": "approve"}}),
]


@pytest.mark.parametrize("method, path, kwargs", ADMIN_CALLS)
def test_admin_calls_need_the_key(client, monkeypatch, method, path, kwargs):
    assert client.request(method, path, **kwargs).status_code == 401
    assert client.request(method, path, headers={"X-Admin-Key": "wrong"}, **kwargs).status_code == 401
    monkeypatch.delenv("ADMIN_API_KEY")
    assert client.request(method, path, headers=KEY, **kwargs).status_code == 403


def test_admin_can_create_event(client):
    assert client.post("/api/events/create", json=EVENT, headers=KEY).status_code == 200


def test_public_chat_still_works_without_a_key(client):
    assert client.post("/api/chat", json={"message": "Show me all events"}).status_code == 200


@pytest.mark.parametrize("name", ["../../escape.md", "..\\..\\escape.md", "/etc/escape.md", "a:b.md", ".env.md"])
def test_unsafe_upload_names_are_rejected(client, name):
    before = {p for p in DATA_DIR.rglob("*.md")}
    assert upload(client, name).status_code == 400
    assert {p for p in DATA_DIR.rglob("*.md")} == before


@pytest.mark.parametrize("name", ["", "..", "C:\\escape.md", "a/../b.md", "notes.md ", "a\n.md"])
def test_unsafe_names_never_become_paths(name):
    with pytest.raises(ValueError):
        safe_document_path(name)


def test_upload_and_delete(client):
    assert upload(client, "My notes (v2).md").status_code == 200
    assert (RAW_DOCS_DIR / "My notes (v2).md").exists()
    assert client.delete("/api/documents/My notes (v2).md", headers=KEY).status_code == 200
    assert not (RAW_DOCS_DIR / "My notes (v2).md").exists()


def test_failed_upload_keeps_the_earlier_file(client):
    upload(client, "keep.md", b"original text")
    assert upload(client, "keep.md", b"").status_code == 400
    assert (RAW_DOCS_DIR / "keep.md").read_bytes() == b"original text"


def test_oversized_upload_is_rejected(client, monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 10)
    assert upload(client, "big.md").status_code == 413
