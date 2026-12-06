"""Reference embedding service for mail-semantic-search (optional).

The API and the sync call an embedding service at EMBED_URL. Any service with this
interface works; this one runs sentence-transformers/LaBSE on CPU:

    GET  /health       -> {"status": "ok", "model": str, "ready": bool}
    POST /embed        {"text": str}
                       -> {"embedding": [float], "dimensions": int, "model": str}
    POST /embed/batch  {"texts": [str, ...]}
                       -> {"embeddings": [[float]], "dimensions": int, "model": str}

The database stores 768-dimension vectors, so the model must produce 768 dimensions.
Pin EMBEDDING_MODEL_REVISION: vectors from different model revisions are not comparable,
and changing the model means re-indexing every mailbox.
"""

from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator
from sentence_transformers import SentenceTransformer

MODEL_NAME = os.environ.get("EMBEDDING_MODEL", "sentence-transformers/LaBSE")
MODEL_REVISION = os.environ.get("EMBEDDING_MODEL_REVISION", "").strip() or None
MAX_TEXT_LENGTH = 10_000
MAX_BATCH_SIZE = 128

log = logging.getLogger("mail-semantic-embed")
model: SentenceTransformer | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Load the model once at startup."""
    global model
    start = time.monotonic()
    model = SentenceTransformer(MODEL_NAME, revision=MODEL_REVISION)
    log.warning(
        "loaded %s @ %s in %.1fs",
        MODEL_NAME,
        MODEL_REVISION[:8] if MODEL_REVISION else "unpinned",
        time.monotonic() - start,
    )
    yield


app = FastAPI(title="Mail Semantic Search embeddings", lifespan=lifespan, docs_url=None)


class EmbedRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=MAX_TEXT_LENGTH)


class EmbedResponse(BaseModel):
    embedding: list[float]
    dimensions: int
    model: str


class BatchEmbedRequest(BaseModel):
    texts: list[str] = Field(..., min_length=1, max_length=MAX_BATCH_SIZE)

    @field_validator("texts")
    @classmethod
    def check_lengths(cls, texts: list[str]) -> list[str]:
        for i, text in enumerate(texts):
            if not text or len(text) > MAX_TEXT_LENGTH:
                raise ValueError(f"texts[{i}] must be 1 to {MAX_TEXT_LENGTH} characters")
        return texts


class BatchEmbedResponse(BaseModel):
    embeddings: list[list[float]]
    dimensions: int
    model: str


def _model() -> SentenceTransformer:
    if model is None:
        raise HTTPException(status_code=503, detail="Model not loaded yet")
    return model


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "model": MODEL_NAME, "ready": model is not None}


@app.post("/embed", response_model=EmbedResponse)
def embed(req: EmbedRequest) -> EmbedResponse:
    vector = _model().encode(req.text).tolist()
    return EmbedResponse(embedding=vector, dimensions=len(vector), model=MODEL_NAME)


@app.post("/embed/batch", response_model=BatchEmbedResponse)
def embed_batch(req: BatchEmbedRequest) -> BatchEmbedResponse:
    vectors = _model().encode(req.texts).tolist()
    return BatchEmbedResponse(embeddings=vectors, dimensions=len(vectors[0]), model=MODEL_NAME)
