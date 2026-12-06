"""Baseline: the schema as first deployed (PostgreSQL 18 + pgvector).

Zero-plaintext: the tables hold only content hashes, folder/UID pointers, dates,
attachment flags and 768-dimension LaBSE vectors. No subject, body, sender,
recipient, filename or attachment text is stored.

Every statement is IF NOT EXISTS, so running this on a database created from the
original schema.sql changes nothing and only records the revision.

Revision ID: 0001
Revises:
Create Date: 2026-12-06
"""

from __future__ import annotations

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Creating the extension needs a superuser unless it already exists; install.sh
    # creates it as postgres before the first migration.
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS indexed_hashes (
            content_hash BYTEA PRIMARY KEY,
            chunk_count  SMALLINT NOT NULL,
            indexed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS email_embeddings (
            content_hash BYTEA NOT NULL
                REFERENCES indexed_hashes(content_hash) ON DELETE CASCADE,
            chunk_index  SMALLINT NOT NULL,
            source_kind  SMALLINT NOT NULL DEFAULT 0, -- 0 = headers/body, 1 = attachment
            embedding    vector(768) NOT NULL,
            PRIMARY KEY (content_hash, chunk_index)
        )
        """
    )
    op.execute(
        """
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
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mailbox_items_mailbox_folder"
        " ON mailbox_items (mailbox, folder)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mailbox_items_content_hash ON mailbox_items (content_hash)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mailbox_items_mailbox_date"
        " ON mailbox_items (mailbox, msg_date DESC)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_email_embeddings_hnsw"
        " ON email_embeddings USING hnsw (embedding vector_cosine_ops)"
        " WITH (m = 16, ef_construction = 64)"
    )


def downgrade() -> None:
    # Drops all indexed data. The vector extension is left in place.
    op.execute("DROP TABLE IF EXISTS mailbox_items")
    op.execute("DROP TABLE IF EXISTS email_embeddings")
    op.execute("DROP TABLE IF EXISTS indexed_hashes")
