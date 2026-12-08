from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from agent_chat_sync.models import compute_content_hash, utc_now_iso
from agent_chat_sync.obs import ObsChatStore

SCHEMA_VERSION = 1

_SCHEMA_SQL = """
PRAGMA user_version = 1;
CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    source_id TEXT NOT NULL,
    native_thread_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    status TEXT NOT NULL,
    revision INTEGER NOT NULL,
    content_hash TEXT,
    snapshot_key TEXT,
    manifest_etag TEXT NOT NULL,
    message_count INTEGER NOT NULL,
    created_at TEXT,
    updated_at TEXT,
    synced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_project_updated
    ON conversations(project_key, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    turn_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    UNIQUE(conversation_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_messages_conv_item
    ON messages(conversation_id, item_id);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text,
    content='messages',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO messages_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TABLE IF NOT EXISTS index_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(db_path.parent, 0o700)
    except OSError:
        pass
    is_new = not db_path.exists()
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.executescript(_SCHEMA_SQL)
    if is_new:
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass
    return conn


def _conv_id_from_manifest_key(key: str, prefix: str) -> str | None:
    base = f"{prefix}conversations/"
    if not key.startswith(base) or not key.endswith("/manifest.json"):
        return None
    mid = key[len(base) : -len("/manifest.json")]
    if not mid or "/" in mid:
        return None
    return mid


def sync_index(db_path: Path, obs: ObsChatStore, *, project_key: str | None = None) -> dict[str, int]:
    metas = obs.list_manifest_metas()
    stats = {"indexed": 0, "unchanged": 0, "revoked": 0, "skipped": 0}
    conn = _connect(db_path)
    try:
        existing_rows = {
            row["conversation_id"]: row
            for row in conn.execute(
                "SELECT conversation_id, manifest_etag, revision, content_hash, status FROM conversations"
            ).fetchall()
        }
        now = utc_now_iso()
        for meta in metas:
            cid = _conv_id_from_manifest_key(meta.key, obs.prefix)
            if cid is None:
                continue
            prev = existing_rows.get(cid)
            if prev is not None and meta.etag and prev["manifest_etag"] == meta.etag:
                stats["unchanged"] += 1
                continue

            manifest, etag = obs.read_manifest(cid)
            if int(manifest.get("schema_version", 0)) != SCHEMA_VERSION:
                stats["skipped"] += 1
                continue
            if project_key is not None and manifest.get("project_key") != project_key:
                stats["skipped"] += 1
                continue

            status = str(manifest.get("status", "active"))
            if status == "revoked":
                with conn:
                    conn.execute("DELETE FROM messages WHERE conversation_id = ?", (cid,))
                    conn.execute(
                        """
                        INSERT INTO conversations (
                            conversation_id, platform, source_id, native_thread_id, project_key,
                            status, revision, content_hash, snapshot_key, manifest_etag,
                            message_count, created_at, updated_at, synced_at
                        ) VALUES (?, ?, ?, ?, ?, 'revoked', ?, NULL, NULL, ?, 0, ?, ?, ?)
                        ON CONFLICT(conversation_id) DO UPDATE SET
                            status = 'revoked',
                            revision = excluded.revision,
                            content_hash = NULL,
                            snapshot_key = NULL,
                            manifest_etag = excluded.manifest_etag,
                            message_count = 0,
                            updated_at = excluded.updated_at,
                            synced_at = excluded.synced_at
                        """,
                        (
                            cid,
                            str(manifest.get("platform", "codex")),
                            str(manifest.get("source_id", "")),
                            str(manifest.get("native_thread_id", "")),
                            str(manifest.get("project_key", "")),
                            int(manifest.get("revision", 0)),
                            etag,
                            manifest.get("created_at"),
                            manifest.get("updated_at"),
                            now,
                        ),
                    )
                stats["revoked"] += 1
                continue

            content_hash = str(manifest.get("current_hash") or "")
            snapshot_key = str(manifest.get("snapshot_key") or "")
            if (
                prev is not None
                and prev["status"] == "active"
                and prev["content_hash"] == content_hash
                and int(prev["revision"]) == int(manifest.get("revision", 0))
            ):
                with conn:
                    conn.execute(
                        "UPDATE conversations SET manifest_etag = ?, synced_at = ? WHERE conversation_id = ?",
                        (etag, now, cid),
                    )
                stats["unchanged"] += 1
                continue

            snap = obs.read_snapshot(snapshot_key)
            if compute_content_hash(snap) != content_hash:
                raise ValueError(f"Snapshot hash mismatch for {cid}")

            with conn:
                conn.execute("DELETE FROM messages WHERE conversation_id = ?", (cid,))
                conn.executemany(
                    """
                    INSERT INTO messages (conversation_id, ordinal, turn_id, item_id, role, text)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (cid, m.ordinal, m.turn_id, m.item_id, m.role, m.text)
                        for m in snap.messages
                    ],
                )
                conn.execute(
                    """
                    INSERT INTO conversations (
                        conversation_id, platform, source_id, native_thread_id, project_key,
                        status, revision, content_hash, snapshot_key, manifest_etag,
                        message_count, created_at, updated_at, synced_at
                    ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        platform = excluded.platform,
                        source_id = excluded.source_id,
                        native_thread_id = excluded.native_thread_id,
                        project_key = excluded.project_key,
                        status = 'active',
                        revision = excluded.revision,
                        content_hash = excluded.content_hash,
                        snapshot_key = excluded.snapshot_key,
                        manifest_etag = excluded.manifest_etag,
                        message_count = excluded.message_count,
                        created_at = excluded.created_at,
                        updated_at = excluded.updated_at,
                        synced_at = excluded.synced_at
                    """,
                    (
                        cid,
                        snap.platform,
                        snap.source_id,
                        snap.native_thread_id,
                        snap.project_key,
                        int(manifest.get("revision", 1)),
                        content_hash,
                        snapshot_key,
                        etag,
                        len(snap.messages),
                        snap.created_at,
                        manifest.get("updated_at"),
                        now,
                    ),
                )
            stats["indexed"] += 1

        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO index_state(key, value) VALUES ('last_sync_at', ?)",
                (now,),
            )
    finally:
        conn.close()
    return stats


def rebuild_index(db_path: Path, obs: ObsChatStore, *, project_key: str | None = None) -> dict[str, int]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = db_path.with_name(f".{db_path.name}.rebuild.{os.getpid()}")
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{tmp_db}{suffix}")
        if p.exists():
            p.unlink()
    try:
        stats = sync_index(tmp_db, obs, project_key=project_key)
        conn = sqlite3.connect(str(tmp_db))
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        for suffix in ("-wal", "-shm"):
            p = Path(f"{db_path}{suffix}")
            if p.exists():
                p.unlink()
            tp = Path(f"{tmp_db}{suffix}")
            if tp.exists():
                tp.unlink()
        os.replace(tmp_db, db_path)
        os.chmod(db_path, 0o600)
        return stats
    finally:
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{tmp_db}{suffix}")
            if p.exists():
                p.unlink()


def _fts_query(raw: str) -> str:
    tokens = [tok for tok in re.split(r"\s+", raw.strip()) if tok]
    return " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)


def query_index(
    db_path: Path,
    *,
    project_key: str | None = None,
    query: str | None = None,
    since: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    conn = _connect(db_path)
    try:
        if query and query.strip():
            fts_expr = _fts_query(query)
            sql = """
                SELECT
                    c.conversation_id,
                    c.project_key,
                    c.native_thread_id,
                    c.revision,
                    c.created_at,
                    c.updated_at,
                    m.ordinal,
                    m.turn_id,
                    m.item_id,
                    m.role,
                    snippet(messages_fts, 0, '[', ']', '...', 24) AS snippet,
                    m.text
                FROM messages_fts
                JOIN messages m ON m.id = messages_fts.rowid
                JOIN conversations c ON c.conversation_id = m.conversation_id
                WHERE messages_fts MATCH ?
                  AND c.status = 'active'
            """
            args: list[Any] = [fts_expr]
            if project_key is not None:
                sql += " AND c.project_key = ?"
                args.append(project_key)
            if since is not None:
                sql += " AND c.updated_at >= ?"
                args.append(since)
            sql += " ORDER BY bm25(messages_fts), c.updated_at DESC, m.ordinal ASC LIMIT ?"
            args.append(limit)
            return [dict(row) for row in conn.execute(sql, args).fetchall()]

        sql = """
            SELECT
                conversation_id,
                platform,
                project_key,
                native_thread_id,
                revision,
                message_count,
                created_at,
                updated_at
            FROM conversations
            WHERE status = 'active'
        """
        args = []
        if project_key is not None:
            sql += " AND project_key = ?"
            args.append(project_key)
        if since is not None:
            sql += " AND updated_at >= ?"
            args.append(since)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        args.append(limit)
        return [dict(row) for row in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def export_conversation(db_path: Path, conversation_id: str, *, fmt: str = "json") -> str:
    if not db_path.exists():
        raise KeyError(f"Index database does not exist: {db_path}")
    conn = _connect(db_path)
    try:
        conv = conn.execute(
            "SELECT * FROM conversations WHERE conversation_id = ? AND status = 'active'",
            (conversation_id,),
        ).fetchone()
        if conv is None:
            raise KeyError(f"Active conversation not found in index: {conversation_id}")
        msgs = conn.execute(
            "SELECT turn_id, item_id, ordinal, role, text FROM messages WHERE conversation_id = ? ORDER BY ordinal ASC",
            (conversation_id,),
        ).fetchall()
    finally:
        conn.close()

    if fmt == "json":
        payload = {
            "schema_version": SCHEMA_VERSION,
            "conversation_id": conv["conversation_id"],
            "platform": conv["platform"],
            "project_key": conv["project_key"],
            "native_thread_id": conv["native_thread_id"],
            "revision": conv["revision"],
            "created_at": conv["created_at"],
            "updated_at": conv["updated_at"],
            "messages": [dict(m) for m in msgs],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
    if fmt == "md":
        lines = [
            f"# Conversation {conv['conversation_id']}",
            f"- project: `{conv['project_key']}`",
            f"- platform: `{conv['platform']}`",
            f"- native_thread_id: `{conv['native_thread_id']}`",
            f"- revision: `{conv['revision']}`",
            "",
        ]
        for m in msgs:
            lines.append(f"## [{m['ordinal']}] {m['role']} [{m['item_id']}]")
            lines.append("")
            lines.append(m["text"])
            lines.append("")
        return "\n".join(lines)
    raise ValueError(f"Unsupported export format: {fmt}")
