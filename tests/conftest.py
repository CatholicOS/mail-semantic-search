"""Shared fixtures: throwaway PostgreSQL databases built the way install.sh builds them.

Database tests need a PostgreSQL server with pgvector and a superuser URL in
TEST_ADMIN_DATABASE_URL, for example:

    docker run -d --name mss-pg -e POSTGRES_PASSWORD=test -p 127.0.0.1:55432:5432 \
        pgvector/pgvector:pg18
    export TEST_ADMIN_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/postgres

Without it those tests are skipped.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import psycopg
import pytest

REPO = Path(__file__).resolve().parent.parent

# The API and sync read these at import time; tests that need a database override them.
os.environ.setdefault("DATABASE_URL", "postgresql://unused@127.0.0.1:1/unused")
os.environ.setdefault("API_TOKEN", "test-token")
sys.path.insert(0, str(REPO))

ADMIN_URL = os.environ.get("TEST_ADMIN_DATABASE_URL")
requires_db = pytest.mark.skipif(not ADMIN_URL, reason="TEST_ADMIN_DATABASE_URL is not set")


# Query parameters that would override the credentials or database set in the URL itself.
_IDENTITY_PARAMS = {"user", "password", "dbname"}


def _with_credentials(url: str, user: str, password: str, dbname: str) -> str:
    """Return ``url`` with other credentials and database, keeping host, port and routing."""
    parts = urlsplit(url)
    # The host part of netloc as written, so IPv6 brackets and an empty socket host survive.
    hostport = parts.netloc.rpartition("@")[2]
    netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{hostport}"
    # Drop identity parameters but keep the others exactly as written (no re-encoding).
    query = "&".join(
        p
        for p in parts.query.split("&")
        if p and unquote(p.partition("=")[0]) not in _IDENTITY_PARAMS
    )
    return urlunsplit((parts.scheme, netloc, "/" + dbname, query, ""))


class Database:
    """A database owned by a non-superuser role, with pgvector installed by a superuser.

    Attributes:
        name: Database name.
        url: Connection URL for the owner role (what DATABASE_URL holds in production).
    """

    def __init__(self, name: str, url: str) -> None:
        self.name = name
        self.url = url

    def alembic(self, *args: str) -> subprocess.CompletedProcess[str]:
        """Run the alembic CLI against this database."""
        env = {**os.environ, "DATABASE_URL": self.url}
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(REPO / "alembic.ini"), *args],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )

    def execute_file(self, path: Path) -> None:
        """Run an SQL file as the owner role."""
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(path.read_text(encoding="utf-8"))


@pytest.fixture
def empty_db() -> Iterator[Database]:
    """A new empty database and owner role, removed afterwards."""
    if not ADMIN_URL:
        pytest.skip("TEST_ADMIN_DATABASE_URL is not set")
    suffix = uuid.uuid4().hex[:10]
    name, role, password = f"mss_test_{suffix}", f"mss_owner_{suffix}", uuid.uuid4().hex
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        admin.execute(f"CREATE DATABASE {name} OWNER {role}")
    # As the admin, in the new database: keyword arguments override what the URL says.
    with psycopg.connect(ADMIN_URL, dbname=name) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    try:
        yield Database(name, _with_credentials(ADMIN_URL, role, password, name))
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            admin.execute(f"DROP ROLE IF EXISTS {role}")


@pytest.fixture
def migrated_db(empty_db: Database) -> Database:
    """A database at the latest migration."""
    empty_db.alembic("upgrade", "head")
    return empty_db
