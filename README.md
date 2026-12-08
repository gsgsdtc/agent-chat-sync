# agent-chat-sync

Read-only, allowlist-scoped collector that syncs coding-agent conversations to S3-compatible OBS as clean, citation-ready JSON snapshots, and builds a local rebuildable SQLite FTS5 index for search and agent knowledge distillation.

- **V1 Source**: Codex CLI & Desktop/IDE (`codex app-server --listen stdio://` read-only protocol, covering `cli` and `vscode` local sources)
- **License**: MIT

## Two-Step Architecture

1. **Step 1 — Sync to OBS (Source of Truth):**
   Runs on each workstation where Codex is used. Reads allowlisted personal projects via `codex app-server`, extracts only `completed` user/assistant visible text with `turn_id` and `item_id`, applies secret scanning (`quarantine` by default), and uploads immutable snapshots + ETag-guarded manifests to S3/MinIO OBS (`snapshots/<sha256>.json`, `conversations/<conversation_id>/manifest.json`, `runs/<YYYY>/<MM>/<DD>/<run_id>.json`).
2. **Step 2 — Rebuildable SQLite FTS5 Index:**
   Runs on the main assistant host. Incrementally syncs OBS manifests and snapshots into a local SQLite database (`WAL` + external-content `FTS5`) for fast project-scoped search, citation lookup (`conversation_id` + `item_id`), and agent distillation exports. Deleting the SQLite file is safe — `index rebuild` reconstructs it from OBS.

## Installation

```sh
# From GitHub
uv tool install git+https://github.com/gsgsdtc/agent-chat-sync.git

# Or editable local install from a parent repo submodule
uv tool install -e ./tools/agent-chat-sync
```

## Quick Start

```sh
# 1. Run the interactive 5-step wizard in a terminal (auto-detects Codex CLI / Desktop binary and mc aliases)
agent-chat-sync init

# Or run non-interactively with explicit flags:
agent-chat-sync init --non-interactive --obs-bucket personal-assistant-chats --obs-prefix codex/v1/ --mc-alias pa-gh

# 2. Add/list allowlisted personal project directories (canonicalized with realpath)
agent-chat-sync project add personal-assistant /path/to/personal-assistant

# 3. Preview candidates without writing to OBS
agent-chat-sync scan
agent-chat-sync sync-auto --dry-run

# 4. Run scheduled upload + local SQLite index sync
agent-chat-sync sync-auto --with-index

# 5. Install periodic OS scheduler (macOS launchd or Linux systemd --user)
agent-chat-sync schedule install --every-minutes 15 --with-index
agent-chat-sync schedule status
```

## Step 2 Index & Distillation Commands

```sh
agent-chat-sync index sync
agent-chat-sync index query --project personal-assistant --q "FTS5"
agent-chat-sync index export --conversation <conversation_id> --format md
agent-chat-sync index rebuild
```

## Revocation

```sh
agent-chat-sync revoke --conversation <conversation_id> --confirm
agent-chat-sync index sync
```

Revocation writes a `revoked` tombstone manifest in OBS via conditional write (`IfMatch`), preventing future sync runs from re-importing the conversation and immediately purging its indexed messages during `index sync`.

## Development & Tests

```sh
uv run python -m unittest discover -s tests -p 'test_*.py' -v
```
