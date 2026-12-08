import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import MemoryObjectStore

from agent_chat_sync.index import (
    export_conversation,
    query_index,
    rebuild_index,
    sync_index,
)
from agent_chat_sync.models import ConversationSnapshot, MessageRecord, derive_conversation_id
from agent_chat_sync.obs import ObsChatStore


def _snap(project: str, tid: str, msgs: list[tuple[str, str, str, str]]) -> ConversationSnapshot:
    return ConversationSnapshot(
        schema_version=1,
        platform="codex",
        source_id="src-1",
        conversation_id=derive_conversation_id("codex", "src-1", tid),
        native_thread_id=tid,
        project_key=project,
        created_at="2026-12-08T01:00:00Z",
        messages=[
            MessageRecord(turn_id=t, item_id=i, ordinal=idx + 1, role=r, text=txt)  # type: ignore[arg-type]
            for idx, (t, i, r, txt) in enumerate(msgs)
        ],
    )


class SqliteIndexTest(unittest.TestCase):
    def test_sync_query_revoke_and_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "index.sqlite"
            mem = MemoryObjectStore()
            obs = ObsChatStore(mem, prefix="codex/v1/")

            s1 = _snap("proj-a", "thr-1", [("t1", "u1", "user", "FTS5 index design"), ("t1", "a1", "assistant", "Use external content table")])
            s2 = _snap("proj-b", "thr-2", [("t1", "u2", "user", "Unrelated project note")])
            obs.sync_snapshot(s1, batch_id="b1")
            obs.sync_snapshot(s2, batch_id="b2")

            stats1 = sync_index(db_path, obs)
            self.assertEqual(stats1["indexed"], 2)

            # Incremental no-op should skip unchanged ETags
            stats2 = sync_index(db_path, obs)
            self.assertEqual(stats2["indexed"], 0)
            self.assertEqual(stats2["unchanged"], 2)

            hits = query_index(db_path, project_key="proj-a", query="external content")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["conversation_id"], s1.conversation_id)
            self.assertEqual(hits[0]["item_id"], "a1")

            # Project isolation
            self.assertEqual(query_index(db_path, project_key="proj-b", query="external content"), [])

            # Export formats
            exported_json = json.loads(export_conversation(db_path, s1.conversation_id, fmt="json"))
            self.assertEqual(len(exported_json["messages"]), 2)
            exported_md = export_conversation(db_path, s1.conversation_id, fmt="md")
            self.assertIn("[u1]", exported_md)
            self.assertIn("Use external content table", exported_md)

            # Update s1 and sync incrementally
            s1_v2 = _snap(
                "proj-a",
                "thr-1",
                [
                    ("t1", "u1", "user", "FTS5 index design"),
                    ("t1", "a1", "assistant", "Use external content table"),
                    ("t2", "u3", "user", "What about tombstone revocation?"),
                ],
            )
            obs.sync_snapshot(s1_v2, batch_id="b3")
            stats3 = sync_index(db_path, obs)
            self.assertEqual(stats3["indexed"], 1)
            self.assertEqual(len(query_index(db_path, project_key="proj-a", query="tombstone")), 1)

            # Revoke s1 in OBS -> sync_index removes its messages & hides from search
            obs.revoke_conversation(s1.conversation_id)
            stats4 = sync_index(db_path, obs)
            self.assertEqual(stats4["revoked"], 1)
            self.assertEqual(query_index(db_path, project_key="proj-a", query="FTS5"), [])
            with self.assertRaises(KeyError):
                export_conversation(db_path, s1.conversation_id, fmt="json")

            # Delete SQLite and rebuild from OBS -> s2 remains, s1 remains revoked/hidden
            db_path.unlink()
            rebuilt = rebuild_index(db_path, obs)
            self.assertEqual(rebuilt["indexed"], 1)
            self.assertEqual(rebuilt["revoked"], 1)
            self.assertEqual(len(query_index(db_path, project_key="proj-b", query="Unrelated")), 1)
            self.assertEqual(query_index(db_path, project_key="proj-a", query="FTS5"), [])


if __name__ == "__main__":
    unittest.main()
