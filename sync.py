#!/usr/bin/env python3
"""Incremental, zero-plaintext Maildir -> PostgreSQL pgvector synchronizer.

Reads Dovecot Maildirs read-only, diffs dovecot-uidlist against mailbox_items:
- Moves between folders reuse existing vectors via SHA-256 content_hash (no re-embedding).
- Deletions remove mailbox_items rows and garbage-collect orphaned embeddings.
- Plain text of emails and PDF attachments is extracted in RAM, embedded via the
  local multilingual embedding service, and immediately discarded.
"""

import argparse
import email
import email.header
import email.utils
import fcntl
import hashlib
import io
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx
import psycopg
from pypdf import PdfReader

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
log = logging.getLogger("mail-semantic-sync")

# Tuning constants (tuned for LaBSE 256-token window)
CHUNK_SIZE = 750
CHUNK_OVERLAP = 120
MAX_BODY_CHUNKS = 8
MAX_ATTACH_CHUNKS = 6
MAX_PDF_BYTES = 10 * 1024 * 1024  # 10 MB cap per PDF attachment
MAX_PDF_PAGES = 15
EMBED_BATCH_SIZE = 24
MSG_COMMIT_BATCH = 40
# The systemd unit points this into its RuntimeDirectory; the default suits manual runs.
LOCK_PATH = os.environ.get("SYNC_LOCK_PATH", "/tmp/mail-semantic-sync.lock")

WHITESPACE_RE = re.compile(r"\s+")
QUOTED_REPLY_RE = re.compile(r"(?m)^>.*$")


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._parts: List[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() in ("script", "style", "head", "noscript"):
            self._skip += 1
        elif tag.lower() in ("p", "br", "div", "tr", "li", "h1", "h2", "h3", "h4"):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style", "head", "noscript") and self._skip > 0:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._skip == 0 and data:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def html_to_text(raw_html: str) -> str:
    parser = _HTMLTextExtractor()
    try:
        parser.feed(raw_html)
        parser.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", raw_html)
    return parser.text()


def decode_header_value(val: Optional[str]) -> str:
    if not val:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(val)))
    except Exception:
        return val


def normalize_text(text: str) -> str:
    text = text.replace("\x00", " ")
    text = WHITESPACE_RE.sub(" ", text).strip()
    return text


def chunk_text(text: str, max_chunks: int) -> List[str]:
    text = normalize_text(text)
    if not text:
        return []
    chunks: List[str] = []
    start = 0
    n = len(text)
    while start < n and len(chunks) < max_chunks:
        end = min(start + CHUNK_SIZE, n)
        if end < n:
            # Try breaking at a word boundary
            sp = text.rfind(" ", start + CHUNK_SIZE // 2, end)
            if sp > start:
                end = sp
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - CHUNK_OVERLAP, start + 1)
    return chunks


def extract_pdf_text(data: bytes) -> str:
    if len(data) > MAX_PDF_BYTES:
        return ""
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            return ""
        parts: List[str] = []
        for page in reader.pages[:MAX_PDF_PAGES]:
            try:
                t = page.extract_text() or ""
                if t:
                    parts.append(t)
            except Exception:
                continue
        return "\n".join(parts)
    except Exception:
        return ""


def parse_message_in_ram(raw: bytes, fallback_mtime: float) -> Tuple[Optional[datetime], bool, List[Tuple[int, str]]]:
    """Extract (msg_date, has_attachment, [(source_kind, chunk_text), ...]) in RAM.

    source_kind: 0 = email headers+body, 1 = attachment.
    Nothing returned here is ever written to disk or DB; caller embeds and drops it.
    """
    msg = email.message_from_bytes(raw)

    # Parse date
    msg_date: Optional[datetime] = None
    raw_date = msg.get("Date")
    if raw_date:
        try:
            dt = email.utils.parsedate_to_datetime(raw_date)
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                # Guard against absurd far-past/future dates
                if 1990 <= dt.year <= 2100:
                    msg_date = dt
        except Exception:
            pass
    if msg_date is None:
        msg_date = datetime.fromtimestamp(fallback_mtime, tz=timezone.utc)

    subject = decode_header_value(msg.get("Subject"))
    sender = decode_header_value(msg.get("From"))
    recip = decode_header_value(msg.get("To"))

    plain_parts: List[str] = []
    html_parts: List[str] = []
    attach_texts: List[str] = []
    has_attachment = False

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            disp = (part.get_content_disposition() or "").lower()
            ctype = (part.get_content_type() or "").lower()
            fname = decode_header_value(part.get_filename())

            is_attach = disp == "attachment" or bool(fname and ctype not in ("text/plain", "text/html"))
            if is_attach:
                has_attachment = True
                if ctype == "application/pdf" or fname.lower().endswith(".pdf"):
                    payload = part.get_payload(decode=True)
                    if payload:
                        pdf_txt = extract_pdf_text(payload)
                        if pdf_txt:
                            prefix = f"Attachment {fname}: " if fname else "Attachment: "
                            attach_texts.append(prefix + pdf_txt)
                elif ctype in ("text/plain", "text/csv", "text/markdown") and fname:
                    payload = part.get_payload(decode=True)
                    if payload and len(payload) <= 200_000:
                        charset = part.get_content_charset() or "utf-8"
                        try:
                            attach_texts.append(f"Attachment {fname}: " + payload.decode(charset, "replace"))
                        except Exception:
                            pass
                continue

            if ctype == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        plain_parts.append(payload.decode(charset, "replace"))
                    except Exception:
                        plain_parts.append(payload.decode("latin-1", "replace"))
            elif ctype == "text/html":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        html_parts.append(payload.decode(charset, "replace"))
                    except Exception:
                        html_parts.append(payload.decode("latin-1", "replace"))
    else:
        ctype = (msg.get_content_type() or "").lower()
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, "replace")
            except Exception:
                decoded = payload.decode("latin-1", "replace")
            if ctype == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)

    plain_text = normalize_text("\n".join(plain_parts))
    html_text = normalize_text(html_to_text("\n".join(html_parts))) if html_parts else ""

    # Prefer plain text unless HTML has substantially more content (e.g. newsletter/receipt)
    body = plain_text if len(plain_text) >= max(80, len(html_text) // 3) else html_text
    # Trim excessive quoted lines if plain text was very long
    if len(body) > 4000:
        trimmed = normalize_text(QUOTED_REPLY_RE.sub("", "\n".join(plain_parts)))
        if len(trimmed) >= 200:
            body = trimmed

    header_line = " | ".join(p for p in [
        f"Subject: {subject}" if subject else "",
        f"From: {sender}" if sender else "",
        f"To: {recip}" if recip else "",
    ] if p)

    full_body = f"{header_line}\n{body}".strip() if header_line else body
    chunks: List[Tuple[int, str]] = []
    for c in chunk_text(full_body, MAX_BODY_CHUNKS):
        chunks.append((0, c))

    if attach_texts:
        combined_attach = "\n".join(attach_texts)
        # Prepend subject context so attachment chunks stay linked to the email topic
        if subject:
            combined_attach = f"{subject} — {combined_attach}"
        for c in chunk_text(combined_attach, MAX_ATTACH_CHUNKS):
            chunks.append((1, c))

    return msg_date, has_attachment, chunks


def parse_uidlist(path: Path) -> Tuple[Optional[int], Dict[int, str]]:
    """Parse Dovecot dovecot-uidlist -> (uidvalidity, {uid: maildir_base})."""
    uidvalidity: Optional[int] = None
    mapping: Dict[int, str] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline().strip()
            if not first:
                return None, {}
            for tok in first.split():
                if tok.startswith("V") and tok[1:].isdigit():
                    uidvalidity = int(tok[1:])
                    break
            if uidvalidity is None:
                return None, {}
            for line in fh:
                line = line.rstrip("\r\n")
                if not line:
                    continue
                pos = line.find(" :")
                if pos == -1:
                    continue
                head = line[:pos]
                # The last known file name, possibly with its flags ("base:2,S").
                base = line[pos + 2:].split(":", 1)[0]
                uid_str = head.split(" ", 1)[0]
                if uid_str.isdigit() and base:
                    mapping[int(uid_str)] = base
    except OSError as exc:
        log.warning("Could not read %s: %s", path, exc)
        return None, {}
    return uidvalidity, mapping


def discover_folders(maildir: Path, exclude: set) -> List[Tuple[str, Path]]:
    """Map Maildir subdirectories to exact Dovecot IMAP folder names."""
    folders: List[Tuple[str, Path]] = []
    if (maildir / "dovecot-uidlist").is_file():
        if "INBOX" not in exclude:
            folders.append(("INBOX", maildir))
    try:
        entries = sorted(maildir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        log.error("Cannot list %s: %s", maildir, exc)
        return folders
    for entry in entries:
        if not entry.is_dir() or not entry.name.startswith("."):
            continue
        if not (entry / "dovecot-uidlist").is_file():
            continue
        imap_name = "INBOX." + entry.name[1:]
        if imap_name in exclude:
            continue
        folders.append((imap_name, entry))
    return folders


def index_folder_files(folder_dir: Path) -> Optional[Dict[str, Path]]:
    """Return {maildir_base: full_path} for new/ and cur/, or None if listing failed."""
    files: Dict[str, Path] = {}
    # new/ first: a message Dovecot moves from new/ to cur/ meanwhile is then seen in one.
    for sub in ("new", "cur"):
        d = folder_dir / sub
        if not d.is_dir():
            continue
        try:
            with os.scandir(d) as it:
                for ent in it:
                    if ent.is_file():
                        base = ent.name.split(":", 1)[0]
                        files[base] = Path(ent.path)
        except OSError as exc:
            log.warning("Could not list %s: %s", d, exc)
            return None
    return files


def present_files(folder_dir: Path, uids: Dict[int, str]) -> Optional[Dict[str, Path]]:
    """Return {maildir_base: full_path} for the folder's message files, or None.

    Dovecot renames a file when its flags change, and a directory listing may miss a file
    renamed while it runs. So if a listed base seems to have no file, the folder is listed
    once more before the message is treated as gone. None means a listing failed: the
    folder's contents are then unknown, and nothing may be deleted on that basis.
    """
    files = index_folder_files(folder_dir)
    if files is not None and any(base not in files for base in uids.values()):
        again = index_folder_files(folder_dir)
        if again is None:
            return None
        files.update(again)
    return files


def embed_texts(client: httpx.Client, embed_url: str, texts: List[str]) -> List[List[float]]:
    if not texts:
        return []
    vectors: List[List[float]] = []
    for i in range(0, len(texts), EMBED_BATCH_SIZE):
        batch = texts[i : i + EMBED_BATCH_SIZE]
        resp = client.post(f"{embed_url}/embed/batch", json={"texts": batch}, timeout=120.0)
        resp.raise_for_status()
        data = resp.json()
        vectors.extend(data["embeddings"])
    return vectors


def format_vec(vec: List[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


def sync_mailbox(
    conn: psycopg.Connection,
    client: httpx.Client,
    embed_url: str,
    mailbox: str,
    maildir: Path,
    exclude_folders: set,
    max_new: Optional[int] = None,
    dry_run: bool = False,
) -> Dict[str, int]:
    stats = {"folders": 0, "added": 0, "reused": 0, "deleted": 0, "chunks": 0, "errors": 0}
    folders = discover_folders(maildir, exclude_folders)
    active_folder_names = {name for name, _ in folders}

    # Remove rows for folders that no longer exist or are now excluded
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT folder FROM mailbox_items WHERE mailbox = %s", (mailbox,))
        db_folders = {r[0] for r in cur.fetchall()}
    removed_folders = db_folders - active_folder_names
    if removed_folders and not dry_run:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM mailbox_items WHERE mailbox = %s AND folder = ANY(%s)",
                (mailbox, list(removed_folders)),
            )
            stats["deleted"] += cur.rowcount
        conn.commit()

    remaining_budget = max_new

    for folder_name, folder_dir in folders:
        stats["folders"] += 1
        uidvalidity, current_uids = parse_uidlist(folder_dir / "dovecot-uidlist")
        if uidvalidity is None:
            continue
        # dovecot-uidlist keeps the entries of expunged messages until Dovecot rewrites it,
        # so a UID counts only while its file exists. Otherwise a deleted message stays in
        # the index (and in search results), and is retried as "new" on every run.
        file_map = present_files(folder_dir, current_uids)
        if file_map is None:
            stats["errors"] += 1
            continue  # contents unknown: neither delete nor add anything in this folder
        current_uids = {uid: base for uid, base in current_uids.items() if base in file_map}

        with conn.cursor() as cur:
            # Clear stale UIDVALIDITY if folder was recreated
            cur.execute(
                "DELETE FROM mailbox_items WHERE mailbox = %s AND folder = %s AND uidvalidity <> %s",
                (mailbox, folder_name, uidvalidity),
            )
            if cur.rowcount and not dry_run:
                stats["deleted"] += cur.rowcount
            cur.execute(
                "SELECT uid FROM mailbox_items WHERE mailbox = %s AND folder = %s AND uidvalidity = %s",
                (mailbox, folder_name, uidvalidity),
            )
            db_uids = {r[0] for r in cur.fetchall()}
        if not dry_run:
            conn.commit()

        deleted_uids = db_uids - current_uids.keys()
        if deleted_uids:
            if not dry_run:
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM mailbox_items WHERE mailbox = %s AND folder = %s AND uidvalidity = %s AND uid = ANY(%s)",
                        (mailbox, folder_name, uidvalidity, list(deleted_uids)),
                    )
                    stats["deleted"] += cur.rowcount
                conn.commit()
            else:
                stats["deleted"] += len(deleted_uids)

        new_uids = sorted(current_uids.keys() - db_uids, reverse=True)
        if not new_uids:
            continue
        if remaining_budget is not None:
            if remaining_budget <= 0:
                break
            new_uids = new_uids[:remaining_budget]
            remaining_budget -= len(new_uids)

        if dry_run:
            log.info("[dry-run] %s %s: %d new, %d deleted", mailbox, folder_name, len(new_uids), len(deleted_uids))
            stats["added"] += len(new_uids)
            continue

        log.info("Syncing %s %s: %d new, %d deleted", mailbox, folder_name, len(new_uids), len(deleted_uids))

        for b_start in range(0, len(new_uids), MSG_COMMIT_BATCH):
            batch_uids = new_uids[b_start : b_start + MSG_COMMIT_BATCH]
            batch_records = []  # (uid, base, chash, raw, mtime)
            for uid in batch_uids:
                base = current_uids[uid]
                fpath = file_map.get(base)
                if not fpath:
                    continue
                try:
                    raw = fpath.read_bytes()
                    mtime = fpath.stat().st_mtime
                except OSError:
                    stats["errors"] += 1
                    continue
                chash = hashlib.sha256(raw).digest()
                batch_records.append((uid, base, chash, raw, mtime))

            if not batch_records:
                continue

            unique_hashes = list({r[2] for r in batch_records})
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT content_hash FROM indexed_hashes WHERE content_hash = ANY(%s)",
                    (unique_hashes,),
                )
                already_indexed = {bytes(r[0]) for r in cur.fetchall()}

            # Parse messages in RAM; only chunk+embed ones whose content_hash is new
            to_embed_hashes: Dict[bytes, List[Tuple[int, str]]] = {}
            item_rows = []
            for uid, base, chash, raw, mtime in batch_records:
                try:
                    msg_date, has_att, chunks = parse_message_in_ram(raw, mtime)
                except Exception as exc:
                    log.warning("Parse error %s %s uid=%d: %s", mailbox, folder_name, uid, exc)
                    stats["errors"] += 1
                    msg_date = datetime.fromtimestamp(mtime, tz=timezone.utc)
                    has_att = False
                    chunks = []

                item_rows.append((mailbox, folder_name, uidvalidity, uid, base, chash, msg_date, has_att))
                if chash in already_indexed:
                    stats["reused"] += 1
                elif chash not in to_embed_hashes:
                    to_embed_hashes[chash] = chunks

            # Drop raw bytes from batch_records immediately
            batch_records.clear()

            # Embed all new chunks in one batched pass
            flat_texts: List[str] = []
            flat_meta: List[Tuple[bytes, int, int]] = []  # (chash, chunk_idx, source_kind)
            for chash, chunks in to_embed_hashes.items():
                for idx, (kind, text) in enumerate(chunks):
                    flat_texts.append(text)
                    flat_meta.append((chash, idx, kind))

            vectors: List[List[float]] = []
            if flat_texts:
                vectors = embed_texts(client, embed_url, flat_texts)
            # Discard plain text immediately after embedding
            flat_texts.clear()

            with conn.cursor() as cur:
                for chash, chunks in to_embed_hashes.items():
                    cur.execute(
                        """
                        INSERT INTO indexed_hashes (content_hash, chunk_count)
                        VALUES (%s, %s)
                        ON CONFLICT (content_hash) DO NOTHING
                        """,
                        (chash, len(chunks)),
                    )
                if flat_meta:
                    cur.executemany(
                        """
                        INSERT INTO email_embeddings (content_hash, chunk_index, source_kind, embedding)
                        VALUES (%s, %s, %s, %s::vector)
                        ON CONFLICT (content_hash, chunk_index) DO NOTHING
                        """,
                        [
                            (chash, idx, kind, format_vec(vec))
                            for (chash, idx, kind), vec in zip(flat_meta, vectors)
                        ],
                    )
                    stats["chunks"] += len(flat_meta)
                cur.executemany(
                    """
                    INSERT INTO mailbox_items
                        (mailbox, folder, uidvalidity, uid, maildir_base, content_hash, msg_date, has_attachment)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (mailbox, folder, uidvalidity, uid) DO UPDATE
                        SET maildir_base = EXCLUDED.maildir_base,
                            content_hash = EXCLUDED.content_hash,
                            msg_date = EXCLUDED.msg_date,
                            has_attachment = EXCLUDED.has_attachment
                    """,
                    item_rows,
                )
            conn.commit()
            stats["added"] += len(item_rows)
            if stats["added"] % 400 == 0:
                log.info("  progress %s %s: %d msgs synced, %d chunks embedded", mailbox, folder_name, stats["added"], stats["chunks"])

    return stats


def gc_orphans(conn: psycopg.Connection) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            DELETE FROM indexed_hashes h
            WHERE NOT EXISTS (
                SELECT 1 FROM mailbox_items m WHERE m.content_hash = h.content_hash
            )
            """
        )
        pruned = cur.rowcount
    conn.commit()
    return pruned


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync Maildirs into zero-plaintext pgvector index")
    ap.add_argument("--config", default="/etc/mail-semantic-search/mailboxes.json")
    ap.add_argument("--mailbox", help="Sync only this mailbox address")
    ap.add_argument("--max-new", type=int, default=None, help="Cap newly indexed messages per mailbox")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    # Non-blocking flock so overlapping systemd timer runs exit cleanly
    lock_fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("Another sync is already running; exiting cleanly.")
        return 0

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    exclude_folders = set(cfg.get("exclude_folders", []))
    db_url = os.environ["DATABASE_URL"]
    embed_url = os.environ.get("EMBED_URL", "http://127.0.0.1:8002").rstrip("/")

    t0 = time.monotonic()
    # A Postgres restart (package upgrade, maintenance) drops the connection mid-run.
    # sync_mailbox skips what is already indexed and commits in batches, so rerunning
    # the whole pass after reconnecting is safe and resumes where it stopped.
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        try:
            with psycopg.connect(db_url) as conn, httpx.Client() as client:
                for entry in cfg.get("mailboxes", []):
                    mb = entry["mailbox"]
                    if args.mailbox and mb != args.mailbox:
                        continue
                    md = Path(entry["maildir"])
                    if not md.is_dir():
                        log.warning("Maildir missing for %s: %s", mb, md)
                        continue
                    st = sync_mailbox(
                        conn, client, embed_url, mb, md, exclude_folders,
                        max_new=args.max_new, dry_run=args.dry_run,
                    )
                    log.info("Finished %s: %s", mb, json.dumps(st))

                if not args.dry_run:
                    pruned = gc_orphans(conn)
                    if pruned:
                        log.info("Orphan GC pruned %d unreferenced email hashes", pruned)
            break
        except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
            if attempt == max_attempts:
                log.error("Database connection lost; giving up after %d attempts: %s", attempt, exc)
                raise
            delay = 20 * attempt
            log.warning("Database connection lost (%s); retry %d/%d in %ds",
                        type(exc).__name__, attempt, max_attempts - 1, delay)
            time.sleep(delay)

    log.info("Sync completed in %.1fs", time.monotonic() - t0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
