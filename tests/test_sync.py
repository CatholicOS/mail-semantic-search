"""Maildir parsing and the incremental sync, against a migrated database."""

from __future__ import annotations

import hashlib
import json
from email.message import EmailMessage
from pathlib import Path

import httpx
import psycopg
import pytest
from conftest import Database, requires_db

import sync

# -- a tiny Dovecot Maildir -----------------------------------------------------------------


def make_message(subject: str, body: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = "bob@example.com"
    msg["Subject"] = subject
    msg["Date"] = "Tue, 01 Dec 2026 10:00:00 +0000"
    msg.set_content(body)
    return bytes(msg)


def write_folder(folder: Path, uidvalidity: int, messages: dict[int, bytes]) -> None:
    """Write messages into cur/ and a matching dovecot-uidlist."""
    (folder / "cur").mkdir(parents=True, exist_ok=True)
    (folder / "new").mkdir(exist_ok=True)
    for old in (folder / "cur").iterdir():
        old.unlink()
    lines = [f"3 V{uidvalidity} N{max(messages, default=0) + 1} G0"]
    for uid, raw in sorted(messages.items()):
        base = f"1700000000.M{uid}P1.host"
        (folder / "cur" / f"{base}:2,S").write_bytes(raw)
        lines.append(f"{uid} :{base}")
    (folder / "dovecot-uidlist").write_text("\n".join(lines) + "\n")


def fake_embedder() -> httpx.Client:
    """An embedding service that returns a deterministic 768-dimension vector per text."""

    def handler(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.content)["texts"]
        vectors = []
        for text in texts:
            digest = hashlib.sha256(text.encode()).digest()
            vectors.append([(digest[i % 32] - 128) / 128 for i in range(768)])
        return httpx.Response(200, json={"embeddings": vectors, "dimensions": 768})

    return httpx.Client(transport=httpx.MockTransport(handler))


# -- parsing --------------------------------------------------------------------------------


def test_parse_uidlist(tmp_path: Path) -> None:
    write_folder(tmp_path, 1234, {5: make_message("a", "b"), 9: make_message("c", "d")})
    uidvalidity, mapping = sync.parse_uidlist(tmp_path / "dovecot-uidlist")
    assert uidvalidity == 1234
    assert mapping == {5: "1700000000.M5P1.host", 9: "1700000000.M9P1.host"}


def test_parse_uidlist_without_validity(tmp_path: Path) -> None:
    (tmp_path / "dovecot-uidlist").write_text("3 N1\n")
    assert sync.parse_uidlist(tmp_path / "dovecot-uidlist") == (None, {})


def test_discover_folders_maps_dovecot_names(tmp_path: Path) -> None:
    write_folder(tmp_path, 1, {})
    write_folder(tmp_path / ".Archive", 2, {})
    write_folder(tmp_path / ".Trash", 3, {})
    (tmp_path / ".NoUidlist").mkdir()

    folders = sync.discover_folders(tmp_path, {"INBOX.Trash"})
    assert [name for name, _ in folders] == ["INBOX", "INBOX.Archive"]


def test_chunk_text_overlaps_and_caps() -> None:
    text = " ".join(f"word{i}" for i in range(2000))
    chunks = sync.chunk_text(text, max_chunks=3)
    assert len(chunks) == 3
    assert all(len(c) <= sync.CHUNK_SIZE for c in chunks)
    # consecutive chunks share text
    assert chunks[0][-50:].split()[-1] in chunks[1]


def test_parse_message_in_ram() -> None:
    body = "Laborem exercens and the dignity of labour, read with the earlier social encyclicals."
    raw = make_message("Encyclical on work", body)
    msg_date, has_attachment, chunks = sync.parse_message_in_ram(raw, 0.0)
    assert msg_date is not None and msg_date.year == 2026
    assert has_attachment is False
    assert chunks[0][0] == 0
    assert "Subject: Encyclical on work" in chunks[0][1]
    assert "dignity of labour" in chunks[0][1]


@pytest.mark.xfail(strict=True, reason="short plain-text bodies with no HTML part are dropped")
def test_parse_message_keeps_short_plain_body() -> None:
    raw = make_message("Lunch", "See you at noon.")
    _, _, chunks = sync.parse_message_in_ram(raw, 0.0)
    assert "See you at noon." in chunks[0][1]


# -- incremental sync -----------------------------------------------------------------------


def rows(db: Database) -> list[tuple[str, int]]:
    with psycopg.connect(db.url) as conn:
        return conn.execute("SELECT folder, uid FROM mailbox_items ORDER BY folder, uid").fetchall()


@requires_db
def test_sync_adds_moves_and_deletes(migrated_db: Database, tmp_path: Path) -> None:
    maildir = tmp_path / "Maildir"
    first, second = make_message("First", "one " * 50), make_message("Second", "two " * 50)
    write_folder(maildir, 100, {1: first, 2: second})
    write_folder(maildir / ".Archive", 200, {})

    with psycopg.connect(migrated_db.url) as conn, fake_embedder() as client:
        stats = sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert stats["added"] == 2
        assert rows(migrated_db) == [("INBOX", 1), ("INBOX", 2)]

        # Move message 2 to Archive: its vectors are reused, not embedded again.
        write_folder(maildir, 100, {1: first})
        write_folder(maildir / ".Archive", 200, {7: second})
        stats = sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert stats["deleted"] == 1
        assert stats["reused"] == 1
        assert rows(migrated_db) == [("INBOX", 1), ("INBOX.Archive", 7)]

        # Delete message 1; its hash is garbage-collected.
        write_folder(maildir, 100, {})
        sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert sync.gc_orphans(conn) == 1
        assert rows(migrated_db) == [("INBOX.Archive", 7)]


@requires_db
def test_uidlist_entries_without_a_file_are_not_indexed(
    migrated_db: Database, tmp_path: Path
) -> None:
    """dovecot-uidlist keeps expunged messages' entries until Dovecot rewrites it."""
    maildir = tmp_path / "Maildir"
    write_folder(maildir, 100, {1: make_message("Kept", "kept " * 50)})
    uidlist = maildir / "dovecot-uidlist"
    uidlist.write_text(uidlist.read_text() + "2 :1700000000.M2P1.host\n")  # file expunged

    with psycopg.connect(migrated_db.url) as conn, fake_embedder() as client:
        stats = sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert stats["added"] == 1
        assert rows(migrated_db) == [("INBOX", 1)]
        # Nothing is left to retry on the next run.
        stats = sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert stats["added"] == 0 and stats["errors"] == 0


@requires_db
def test_expunged_message_leaves_the_index_while_still_in_the_uidlist(
    migrated_db: Database, tmp_path: Path
) -> None:
    maildir = tmp_path / "Maildir"
    write_folder(maildir, 100, {1: make_message("A", "a " * 50), 2: make_message("B", "b " * 50)})

    with psycopg.connect(migrated_db.url) as conn, fake_embedder() as client:
        sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert rows(migrated_db) == [("INBOX", 1), ("INBOX", 2)]

        # Dovecot deletes the file of message 2 but has not rewritten the uidlist yet.
        (maildir / "cur" / "1700000000.M2P1.host:2,S").unlink()
        stats = sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert stats["deleted"] == 1
        assert rows(migrated_db) == [("INBOX", 1)]


def test_present_files_lists_new_and_cur(tmp_path: Path) -> None:
    folder = tmp_path / "Maildir"
    write_folder(folder, 100, {1: make_message("A", "a")})
    (folder / "new" / "1700000000.M9P1.host").write_bytes(b"x")
    files = sync.present_files(folder, {1: "1700000000.M1P1.host", 9: "1700000000.M9P1.host"})
    assert set(files) == {"1700000000.M1P1.host", "1700000000.M9P1.host"}


def test_parse_uidlist_strips_flag_suffix(tmp_path: Path) -> None:
    """Dovecot may store the last known file name, flags included."""
    uidlist = tmp_path / "dovecot-uidlist"
    uidlist.write_text("3 V100 N3 G0\n1 :1700000000.M1P1.host:2,S\n2 :1700000000.M2P1.host\n")
    assert sync.parse_uidlist(uidlist) == (
        100,
        {1: "1700000000.M1P1.host", 2: "1700000000.M2P1.host"},
    )


@requires_db
def test_flag_suffixed_uidlist_entry_keeps_its_index_row(
    migrated_db: Database, tmp_path: Path
) -> None:
    """A uidlist name with flags still matches its file in cur/, so the row is kept."""
    maildir = tmp_path / "Maildir"
    write_folder(maildir, 100, {1: make_message("A", "a " * 50)})

    with psycopg.connect(migrated_db.url) as conn, fake_embedder() as client:
        sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert rows(migrated_db) == [("INBOX", 1)]

        uidlist = maildir / "dovecot-uidlist"
        uidlist.write_text(uidlist.read_text().replace(".host\n", ".host:2,S\n"))
        assert ":2,S" in uidlist.read_text()
        stats = sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert stats["deleted"] == 0 and stats["errors"] == 0
        assert rows(migrated_db) == [("INBOX", 1)]


@requires_db
def test_unlistable_folder_keeps_its_index_rows(
    migrated_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    maildir = tmp_path / "Maildir"
    write_folder(maildir, 100, {1: make_message("A", "a " * 50)})

    with psycopg.connect(migrated_db.url) as conn, fake_embedder() as client:
        sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert rows(migrated_db) == [("INBOX", 1)]

        monkeypatch.setattr(sync, "index_folder_files", lambda folder: None)
        stats = sync.sync_mailbox(conn, client, "http://embed", "u@example.com", maildir, set())
        assert stats["errors"] == 1 and stats["deleted"] == 0
        assert rows(migrated_db) == [("INBOX", 1)]
