import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import MemoryObjectStore

from agent_chat_sync.models import ConversationSnapshot, MessageRecord, derive_conversation_id
from agent_chat_sync.obs import HistoryDivergedError, ObsChatStore


def _make_snapshot(thread_id: str, messages: list[tuple[str, str, str, str]]) -> ConversationSnapshot:
    return ConversationSnapshot(
        schema_version=1,
        platform="codex",
        source_id="src-1",
        conversation_id=derive_conversation_id("codex", "src-1", thread_id),
        native_thread_id=thread_id,
        project_key="pa",
        created_at="2026-12-08T01:00:00Z",
        messages=[
            MessageRecord(turn_id=t, item_id=i, ordinal=idx + 1, role=r, text=txt)  # type: ignore[arg-type]
            for idx, (t, i, r, txt) in enumerate(messages)
        ],
    )


class ObsSyncTest(unittest.TestCase):
    def test_create_idempotent_append_diverge_and_revoke(self) -> None:
        mem = MemoryObjectStore()
        obs = ObsChatStore(mem, prefix="codex/v1/")

        s1 = _make_snapshot("thr-1", [("t1", "u1", "user", "hi"), ("t1", "a1", "assistant", "hello")])
        r1 = obs.sync_snapshot(s1, batch_id="run-1")
        self.assertEqual(r1.outcome, "created")
        self.assertEqual(r1.revision, 1)

        # Idempotent repeat
        r2 = obs.sync_snapshot(s1, batch_id="run-2")
        self.assertEqual(r2.outcome, "unchanged")
        self.assertEqual(r2.revision, 1)

        # Strict append
        s2 = _make_snapshot(
            "thr-1",
            [
                ("t1", "u1", "user", "hi"),
                ("t1", "a1", "assistant", "hello"),
                ("t2", "u2", "user", "next"),
                ("t2", "a2", "assistant", "sure"),
            ],
        )
        r3 = obs.sync_snapshot(s2, batch_id="run-3")
        self.assertEqual(r3.outcome, "updated")
        self.assertEqual(r3.revision, 2)

        # Diverged history is rejected without overwriting revision 2
        s_div = _make_snapshot("thr-1", [("t1", "u1", "user", "edited"), ("t1", "a1", "assistant", "hello")])
        with self.assertRaises(HistoryDivergedError):
            obs.sync_snapshot(s_div, batch_id="run-4")
        manifest, _ = obs.read_manifest(s1.conversation_id)
        self.assertEqual(manifest["revision"], 2)

        # Revoke writes tombstone and blocks future syncs
        rev = obs.revoke_conversation(s1.conversation_id)
        self.assertEqual(rev.outcome, "revoked")
        self.assertEqual(rev.revision, 3)

        r_after = obs.sync_snapshot(s2, batch_id="run-5")
        self.assertEqual(r_after.outcome, "revoked")
        self.assertEqual(r_after.revision, 3)

    def test_if_match_conflict_retries_and_does_not_overwrite_newer_version(self) -> None:
        mem = MemoryObjectStore()
        obs = ObsChatStore(mem, prefix="codex/v1/")
        s1 = _make_snapshot("thr-2", [("t1", "u1", "user", "hi")])
        obs.sync_snapshot(s1, batch_id="run-1")

        s2 = _make_snapshot("thr-2", [("t1", "u1", "user", "hi"), ("t2", "u2", "user", "second")])
        s3 = _make_snapshot(
            "thr-2",
            [("t1", "u1", "user", "hi"), ("t2", "u2", "user", "second"), ("t3", "u3", "user", "third")],
        )

        fired = False

        def race_once(key: str) -> None:
            nonlocal fired
            if not fired and key.endswith("manifest.json"):
                fired = True
                mem.before_put_hook = None
                obs.sync_snapshot(s3, batch_id="run-concurrent")

        mem.before_put_hook = race_once
        with self.assertRaises(HistoryDivergedError):
            obs.sync_snapshot(s2, batch_id="run-stale")

        manifest, _ = obs.read_manifest(s1.conversation_id)
        self.assertEqual(manifest["revision"], 2)
        self.assertEqual(manifest["message_count"], 3)

    def test_write_run_receipt_has_no_message_body(self) -> None:
        mem = MemoryObjectStore()
        obs = ObsChatStore(mem, prefix="codex/v1/")
        key = obs.write_run_receipt(
            {
                "run_id": "20261208T120000Z-abc",
                "started_at": "2026-12-08T12:00:00Z",
                "finished_at": "2026-12-08T12:00:01Z",
                "counts": {"created": 1, "updated": 0, "unchanged": 0, "quarantined": 0, "failed": 0},
            }
        )
        raw, _ = mem.get_object(key)
        doc = json.loads(raw)
        self.assertEqual(doc["counts"]["created"], 1)
        self.assertTrue(key.startswith("codex/v1/runs/2026/12/08/"))


if __name__ == "__main__":
    unittest.main()
