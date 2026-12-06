#!/usr/bin/env python3
"""Localhost-only zero-plaintext semantic mail search API.

Never accesses Maildir and never stores or returns email text.
Returns only (folder, uid, uidvalidity, msg_date, has_attachment, score)
so Roundcube (or an MCP server) fetches the message itself from Dovecot.
"""

import hmac
import os
import time
from datetime import datetime
from typing import List, Optional

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

DATABASE_URL = os.environ["DATABASE_URL"]
EMBED_URL = os.environ.get("EMBED_URL", "http://127.0.0.1:8002").rstrip("/")
API_TOKEN = os.environ["API_TOKEN"]

app = FastAPI(title="Mail Semantic Search", version="0.1.0", docs_url=None, redoc_url=None)
_http = httpx.Client(timeout=30.0)


def require_auth(authorization: Optional[str] = Header(default=None)) -> None:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = authorization[7:].strip()
    if not hmac.compare_digest(token, API_TOKEN):
        raise HTTPException(status_code=403, detail="Invalid token")


class SearchRequest(BaseModel):
    mailbox: str = Field(..., min_length=3, max_length=254)
    query: str = Field(..., min_length=1, max_length=2000)
    folders: Optional[List[str]] = None
    since: Optional[str] = None
    before: Optional[str] = None
    has_attachment: Optional[bool] = None
    limit: int = Field(default=50, ge=1, le=200)
    min_score: float = Field(default=0.30, ge=0.0, le=1.0)


class SearchHit(BaseModel):
    folder: str
    uid: int
    uidvalidity: int
    msg_date: Optional[str] = None
    has_attachment: bool
    score: float


class SearchResponse(BaseModel):
    mailbox: str
    indexed: bool
    total: int
    query_ms: int
    results: List[SearchHit]


def format_vec(vec: List[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def parse_iso_dt(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid ISO datetime: {val}")


@app.get("/health")
def health():
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM mailbox_items")
            items = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM indexed_hashes")
            hashes = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM email_embeddings")
            chunks = cur.fetchone()[0]
    emb = _http.get(f"{EMBED_URL}/health", timeout=5.0).json()
    return {
        "status": "ok",
        "indexed_items": items,
        "indexed_hashes": hashes,
        "indexed_chunks": chunks,
        "embed_model": emb.get("model"),
        "embed_ready": emb.get("ready"),
    }


@app.get("/mailboxes", dependencies=[Depends(require_auth)])
def list_mailboxes():
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT mailbox, count(*) AS items, count(DISTINCT folder) AS folders
                FROM mailbox_items
                GROUP BY mailbox
                ORDER BY mailbox
                """
            )
            rows = cur.fetchall()
    return {
        "mailboxes": [
            {"mailbox": r[0], "items": r[1], "folders": r[2]} for r in rows
        ]
    }


@app.post("/search", response_model=SearchResponse, dependencies=[Depends(require_auth)])
def search(req: SearchRequest):
    t0 = time.monotonic()
    since_dt = parse_iso_dt(req.since)
    before_dt = parse_iso_dt(req.before)

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM mailbox_items WHERE mailbox = %s LIMIT 1",
                (req.mailbox,),
            )
            if cur.fetchone() is None:
                return SearchResponse(
                    mailbox=req.mailbox,
                    indexed=False,
                    total=0,
                    query_ms=int((time.monotonic() - t0) * 1000),
                    results=[],
                )

        # Embed query text (in RAM, never persisted)
        resp = _http.post(f"{EMBED_URL}/embed", json={"text": req.query})
        resp.raise_for_status()
        qvec = format_vec(resp.json()["embedding"])

        where = ["m.mailbox = %s"]
        params: list = [req.mailbox]

        if req.folders:
            where.append("m.folder = ANY(%s)")
            params.append(req.folders)
        if since_dt is not None:
            where.append("m.msg_date >= %s")
            params.append(since_dt)
        if before_dt is not None:
            where.append("m.msg_date <= %s")
            params.append(before_dt)
        if req.has_attachment is not None:
            where.append("m.has_attachment = %s")
            params.append(req.has_attachment)

        where_sql = " AND ".join(where)
        sql = f"""
            WITH candidates AS (
                SELECT
                    m.folder,
                    m.uid,
                    m.uidvalidity,
                    m.msg_date,
                    m.has_attachment,
                    MAX(1.0 - (e.embedding <=> %s::vector)) AS score
                FROM mailbox_items m
                JOIN email_embeddings e ON e.content_hash = m.content_hash
                WHERE {where_sql}
                GROUP BY m.folder, m.uid, m.uidvalidity, m.msg_date, m.has_attachment
            )
            SELECT folder, uid, uidvalidity, msg_date, has_attachment, score
            FROM candidates
            WHERE score >= %s
            ORDER BY score DESC, msg_date DESC NULLS LAST
            LIMIT %s
        """
        full_params = [qvec] + params + [req.min_score, req.limit]

        with conn.cursor() as cur:
            cur.execute("SET LOCAL hnsw.ef_search = 100")
            cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
            cur.execute(sql, full_params)
            rows = cur.fetchall()

    hits = [
        SearchHit(
            folder=r[0],
            uid=int(r[1]),
            uidvalidity=int(r[2]),
            msg_date=r[3].isoformat() if r[3] else None,
            has_attachment=bool(r[4]),
            score=round(float(r[5]), 4),
        )
        for r in rows
    ]
    return SearchResponse(
        mailbox=req.mailbox,
        indexed=True,
        total=len(hits),
        query_ms=int((time.monotonic() - t0) * 1000),
        results=hits,
    )
