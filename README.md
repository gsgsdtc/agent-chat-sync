# agent-chat-sync

Read-only, allowlist-scoped collector that syncs coding-agent conversations to S3-compatible OBS as clean, citation-ready JSON snapshots, and builds a local rebuildable SQLite FTS5 index for search and knowledge distillation.

Currently supports **Codex** (`codex app-server` read-only protocol) as V1; designed with pluggable source adapters for future agents.

## Two-Step Architecture

1. **Step 1 — Sync to OBS (Source of Truth):** Read-only extraction via `codex app-server` (`user` + `assistant` visible messages with `turn_id` / `item_id`), secret scanning (`quarantine` by default), and conditional S3/MinIO writes (`snapshots/<sha256>.json` + `conversations/<conversation_id>/manifest.json` + `runs/`).
2. **Step 2 — Rebuildable SQLite FTS5 Index:** Incremental `index sync` and full `index rebuild` from OBS manifests/snapshots into local SQLite FTS5, ready for keyword search and agent distillation exports.
