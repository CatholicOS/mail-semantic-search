-- Zero-plaintext semantic email search schema (PostgreSQL 18 + pgvector 0.8.7).
-- Stores ONLY content hashes, folder/UID pointers, dates, attachment flags, and 768-dim LaBSE vectors.
-- No email subject, body, sender, recipient, filename, or attachment text is stored.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS indexed_hashes (
    content_hash BYTEA PRIMARY KEY,
    chunk_count  SMALLINT NOT NULL,
    indexed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS email_embeddings (
    content_hash BYTEA NOT NULL REFERENCES indexed_hashes(content_hash) ON DELETE CASCADE,
    chunk_index  SMALLINT NOT NULL,
    source_kind  SMALLINT NOT NULL DEFAULT 0, -- 0 = email headers/body, 1 = attachment
    embedding    vector(768) NOT NULL,
    PRIMARY KEY (content_hash, chunk_index)
);

CREATE TABLE IF NOT EXISTS mailbox_items (
    mailbox        TEXT NOT NULL,
    folder         TEXT NOT NULL,
    uidvalidity    BIGINT NOT NULL,
    uid            BIGINT NOT NULL,
    maildir_base   TEXT NOT NULL,
    content_hash   BYTEA NOT NULL REFERENCES indexed_hashes(content_hash),
    msg_date       TIMESTAMPTZ,
    has_attachment BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (mailbox, folder, uidvalidity, uid)
);

CREATE INDEX IF NOT EXISTS idx_mailbox_items_mailbox_folder
    ON mailbox_items (mailbox, folder);

CREATE INDEX IF NOT EXISTS idx_mailbox_items_content_hash
    ON mailbox_items (content_hash);

CREATE INDEX IF NOT EXISTS idx_mailbox_items_mailbox_date
    ON mailbox_items (mailbox, msg_date DESC);

CREATE INDEX IF NOT EXISTS idx_email_embeddings_hnsw
    ON email_embeddings
    USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);
