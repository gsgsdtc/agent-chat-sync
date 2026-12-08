import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import MemoryObjectStore

from agent_chat_sync.adapters.codex import CodexAdapter
from agent_chat_sync.index import query_index, sync_index
from agent_chat_sync.obs import ObsChatStore


CODEX_BIN = shutil.which("codex")


@unittest.skipUnless(CODEX_BIN is not None, "codex CLI not installed")
class RealIsolatedCodexTest(unittest.TestCase):
    def test_real_codex_app_server_to_obs_and_sqlite_index(self) -> None:
        assert CODEX_BIN is not None
        with tempfile.TemporaryDirectory(prefix="pa-real-codex-") as tmp:
            real_tmp = Path(os.path.realpath(tmp))
            home = real_tmp / "codex_home"
            proj = real_tmp / "personal-repo"
            proj.mkdir(parents=True)

            tid = str(uuid.uuid4())
            turn_id = str(uuid.uuid4())
            sdir = home / "sessions" / "2026" / "12" / "08"
            sdir.mkdir(parents=True)
            rollout = sdir / f"rollout-2026-12-08T10-00-00-{tid}.jsonl"
            lines = [
                {
                    "timestamp": "2026-12-08T02:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": tid,
                        "timestamp": "2026-12-08T02:00:00Z",
                        "cwd": str(proj),
                        "originator": "codex_cli_rs",
                        "cli_version": "0.171.0",
                        "source": "cli",
                    },
                },
                {"timestamp": "2026-12-08T02:00:01Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": turn_id}},
                {"timestamp": "2026-12-08T02:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Use WAL mode for SQLite"}},
                {"timestamp": "2026-12-08T02:00:02Z", "type": "event_msg", "payload": {"type": "agent_message", "message": "Checking...", "phase": "commentary"}},
                {"timestamp": "2026-12-08T02:00:03Z", "type": "event_msg", "payload": {"type": "agent_message", "message": "Enabled WAL and FTS5 triggers.", "phase": "final_answer"}},
                {"timestamp": "2026-12-08T02:00:04Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn_id}},
            ]
            rollout.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            adapter = CodexAdapter(
                codex_bin=CODEX_BIN,
                codex_home=str(home),
                use_state_db_only=False,
            )
            cands, truncated = adapter.list_candidates([str(proj)])
            self.assertFalse(truncated)
            self.assertEqual([c.thread_id for c in cands], [tid])

            snap = adapter.read_conversation(
                source_id="src-real-test",
                project_key="personal-repo",
                allowed_cwds=[str(proj)],
                thread_id=tid,
            )
            self.assertEqual(
                [(m.ordinal, m.role, m.text) for m in snap.messages],
                [
                    (1, "user", "Use WAL mode for SQLite"),
                    (2, "assistant", "Enabled WAL and FTS5 triggers."),
                ],
            )

            obs = ObsChatStore(MemoryObjectStore(), prefix="codex/v1/")
            res = obs.sync_snapshot(snap, batch_id="real-test-1")
            self.assertEqual(res.outcome, "created")

            db_path = real_tmp / "index.sqlite"
            stats = sync_index(db_path, obs)
            self.assertEqual(stats["indexed"], 1)

            hits = query_index(db_path, project_key="personal-repo", query="FTS5 triggers")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["native_thread_id"], tid)

    def test_real_codex_desktop_vscode_source_is_collected_by_default(self) -> None:
        assert CODEX_BIN is not None
        with tempfile.TemporaryDirectory(prefix="pa-real-desktop-") as tmp:
            real_tmp = Path(os.path.realpath(tmp))
            home = real_tmp / "codex_home"
            proj = real_tmp / "desktop-repo"
            proj.mkdir(parents=True)

            tid = str(uuid.uuid4())
            turn_id = str(uuid.uuid4())
            sdir = home / "sessions" / "2026" / "12" / "08"
            sdir.mkdir(parents=True)
            rollout = sdir / f"rollout-2026-12-08T11-00-00-{tid}.jsonl"
            lines = [
                {
                    "timestamp": "2026-12-08T03:00:00Z",
                    "type": "session_meta",
                    "payload": {
                        "id": tid,
                        "timestamp": "2026-12-08T03:00:00Z",
                        "cwd": str(proj),
                        "originator": "Codex Desktop",
                        "cli_version": "0.171.0",
                        "source": "vscode",
                    },
                },
                {"timestamp": "2026-12-08T03:00:01Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": turn_id}},
                {"timestamp": "2026-12-08T03:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Hello from Codex Desktop"}},
                {"timestamp": "2026-12-08T03:00:02Z", "type": "event_msg", "payload": {"type": "agent_message", "message": "Desktop reply ok.", "phase": "final_answer"}},
                {"timestamp": "2026-12-08T03:00:03Z", "type": "event_msg", "payload": {"type": "task_complete", "turn_id": turn_id}},
            ]
            rollout.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

            adapter = CodexAdapter(
                codex_bin=CODEX_BIN,
                codex_home=str(home),
                use_state_db_only=False,
            )
            cands, _ = adapter.list_candidates([str(proj)])
            self.assertEqual([c.thread_id for c in cands], [tid])
            self.assertEqual(cands[0].source, "vscode")
            snap = adapter.read_conversation(
                source_id="src-desktop",
                project_key="desktop-repo",
                allowed_cwds=[str(proj)],
                thread_id=tid,
            )
            self.assertEqual([(m.role, m.text) for m in snap.messages], [("user", "Hello from Codex Desktop"), ("assistant", "Desktop reply ok.")])


if __name__ == "__main__":
    unittest.main()
