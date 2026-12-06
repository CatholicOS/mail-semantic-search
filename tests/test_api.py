"""The search API against a migrated database."""

from __future__ import annotations

import importlib

import httpx
import psycopg
import pytest
from conftest import Database, requires_db
from fastapi.testclient import TestClient

pytestmark = requires_db

AUTH = {"Authorization": "Bearer test-token"}


def unit(i: int) -> list[float]:
    """A unit vector along axis i: cosine similarity 1 with itself, 0 with the others."""
    v = [0.0] * 768
    v[i] = 1.0
    return v


def vec(v: list[float]) -> str:
    return "[" + ",".join(str(x) for x in v) + "]"


@pytest.fixture
def client(migrated_db: Database, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", migrated_db.url)
    monkeypatch.setenv("API_TOKEN", "test-token")
    import api

    api = importlib.reload(api)

    def embed(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"model": "fake", "ready": True})
        return httpx.Response(200, json={"embedding": unit(0)})

    monkeypatch.setattr(api, "_http", httpx.Client(transport=httpx.MockTransport(embed)))

    # Three INBOX messages: uid 10 matches the query exactly, uid 11 partly, uid 12 not at all.
    with psycopg.connect(migrated_db.url) as conn:
        for uid, v in ((10, unit(0)), (11, [0.6, 0.8] + [0.0] * 766), (12, unit(5))):
            h = bytes([uid])
            conn.execute(
                "INSERT INTO indexed_hashes (content_hash, chunk_count) VALUES (%s, 1)", (h,)
            )
            conn.execute(
                "INSERT INTO email_embeddings (content_hash, chunk_index, embedding)"
                " VALUES (%s, 0, %s::vector)",
                (h, vec(v)),
            )
            conn.execute(
                "INSERT INTO mailbox_items (mailbox, folder, uidvalidity, uid, maildir_base,"
                " content_hash, msg_date) VALUES ('u@example.com', 'INBOX', 1, %s, 'b', %s,"
                " '2026-12-01T00:00:00Z')",
                (uid, h),
            )
    return TestClient(api.app)


def test_health(client: TestClient) -> None:
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["indexed_items"] == 3


def test_search_ranks_by_similarity(client: TestClient) -> None:
    r = client.post("/search", headers=AUTH, json={"mailbox": "u@example.com", "query": "work"})
    assert r.status_code == 200
    body = r.json()
    assert body["indexed"] is True
    assert [h["uid"] for h in body["results"]] == [10, 11]
    assert body["results"][0]["score"] == pytest.approx(1.0)


def test_search_unknown_mailbox_is_not_indexed(client: TestClient) -> None:
    r = client.post("/search", headers=AUTH, json={"mailbox": "x@example.com", "query": "work"})
    assert r.json()["indexed"] is False


def test_search_requires_token(client: TestClient) -> None:
    payload = {"mailbox": "u@example.com", "query": "work"}
    assert client.post("/search", json=payload).status_code == 401
    bad = {"Authorization": "Bearer wrong"}
    assert client.post("/search", headers=bad, json=payload).status_code == 403
