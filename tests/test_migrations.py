"""The migrations reproduce the live schema, on a new database and on the existing one."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

import psycopg
import pytest
from conftest import Database, requires_db

FIXTURES = Path(__file__).parent / "fixtures"

pytestmark = requires_db


def dump_schema(db: Database) -> str:
    """Return ``pg_dump --schema-only`` output for ``db``.

    PG_DUMP may name the command to use, such as ``docker exec mss-pg pg_dump -U postgres``,
    for a pg_dump matching the server version; the database name is appended.
    """
    flags = ["--schema-only", "--no-owner", "--no-privileges"]
    if os.environ.get("PG_DUMP"):
        cmd = shlex.split(os.environ["PG_DUMP"]) + flags + ["-d", db.name]
    else:
        cmd = ["pg_dump", *flags, "--dbname", db.url]
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def normalize(dump: str) -> list[str]:
    """Reduce a schema dump to its statements, without comments, settings or Alembic's table."""
    lines = [
        line
        for line in dump.splitlines()
        if line.strip()
        and not line.startswith("--")
        and not line.startswith("SET ")
        and not line.startswith("SELECT pg_catalog.set_config")
        and not re.match(r"\\(un)?restrict ", line)
    ]
    statements = [s.strip() for s in "\n".join(lines).split(";\n") if s.strip()]
    return [s.rstrip(";") for s in statements if "alembic_version" not in s]


def version(db: Database) -> str | None:
    with psycopg.connect(db.url) as conn:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    return row[0] if row else None


LIVE = normalize((FIXTURES / "live_schema.sql").read_text(encoding="utf-8"))


def test_fixture_is_a_real_schema() -> None:
    assert any(s.startswith("CREATE TABLE public.mailbox_items") for s in LIVE)
    assert any("USING hnsw" in s for s in LIVE)


def test_new_database_gets_the_live_schema(migrated_db: Database) -> None:
    assert normalize(dump_schema(migrated_db)) == LIVE
    assert version(migrated_db) == "0001"


def test_existing_database_is_only_stamped(empty_db: Database) -> None:
    # The live database was created from schema.sql, before Alembic.
    empty_db.execute_file(FIXTURES / "original_schema.sql")
    with psycopg.connect(empty_db.url) as conn:
        conn.execute("INSERT INTO indexed_hashes (content_hash, chunk_count) VALUES ('\\x01', 1)")
        conn.commit()

    empty_db.alembic("upgrade", "head")

    assert normalize(dump_schema(empty_db)) == LIVE
    assert version(empty_db) == "0001"
    with psycopg.connect(empty_db.url) as conn:
        assert conn.execute("SELECT count(*) FROM indexed_hashes").fetchone()[0] == 1


def test_downgrade_then_upgrade(migrated_db: Database) -> None:
    migrated_db.alembic("downgrade", "base")
    with psycopg.connect(migrated_db.url) as conn:
        tables = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        ).fetchall()
    assert [t[0] for t in tables] == ["alembic_version"]

    migrated_db.alembic("upgrade", "head")
    assert normalize(dump_schema(migrated_db)) == LIVE


def test_single_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from conftest import REPO

    heads = ScriptDirectory.from_config(Config(str(REPO / "alembic.ini"))).get_heads()
    assert len(heads) == 1, f"migration history has several heads: {heads}"


@pytest.mark.parametrize("revision", ["0001"])
def test_offline_sql_renders(revision: str, empty_db: Database) -> None:
    out = empty_db.alembic("upgrade", f"base:{revision}", "--sql").stdout
    assert "CREATE TABLE IF NOT EXISTS mailbox_items" in out
