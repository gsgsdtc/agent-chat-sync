import unittest

from agent_chat_sync.models import (
    ConversationSnapshot,
    MessageRecord,
    compute_content_hash,
    derive_conversation_id,
)
from agent_chat_sync.secrets import SecretPolicyError, scan_snapshot_secrets


class ModelsAndSecretsTest(unittest.TestCase):
    def test_derive_conversation_id_is_deterministic_uuidv5(self) -> None:
        a = derive_conversation_id("codex", "src-1", "thr-1")
        b = derive_conversation_id("codex", "src-1", "thr-1")
        c = derive_conversation_id("codex", "src-2", "thr-1")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a), 36)

    def test_content_hash_normalizes_newlines_and_ignores_volatile_fields(self) -> None:
        m1 = [
            MessageRecord(turn_id="t1", item_id="i1", ordinal=1, role="user", text="hi\r\nthere"),
            MessageRecord(turn_id="t1", item_id="i2", ordinal=2, role="assistant", text="ok"),
        ]
        m2 = [
            MessageRecord(turn_id="t1", item_id="i1", ordinal=1, role="user", text="hi\nthere"),
            MessageRecord(turn_id="t1", item_id="i2", ordinal=2, role="assistant", text="ok"),
        ]
        s1 = ConversationSnapshot(
            schema_version=1,
            platform="codex",
            source_id="src-1",
            conversation_id=derive_conversation_id("codex", "src-1", "thr-1"),
            native_thread_id="thr-1",
            project_key="pa",
            created_at="2026-12-08T01:00:00Z",
            messages=m1,
        )
        s2 = ConversationSnapshot(
            schema_version=1,
            platform="codex",
            source_id="src-1",
            conversation_id=derive_conversation_id("codex", "src-1", "thr-1"),
            native_thread_id="thr-1",
            project_key="pa",
            created_at="2026-12-08T01:00:00Z",
            messages=m2,
        )
        self.assertEqual(compute_content_hash(s1), compute_content_hash(s2))

    def test_quarantine_detects_tokens_and_private_keys(self) -> None:
        snap = ConversationSnapshot(
            schema_version=1,
            platform="codex",
            source_id="src-1",
            conversation_id=derive_conversation_id("codex", "src-1", "thr-sec"),
            native_thread_id="thr-sec",
            project_key="pa",
            created_at="2026-12-08T01:00:00Z",
            messages=[
                MessageRecord(
                    turn_id="t1",
                    item_id="i1",
                    ordinal=1,
                    role="user",
                    text="use github_pat_11AC45UWA0KtQ8yb13aRuv_abcdefghijklmnopqrstuvwxyz1234567890",
                )
            ],
        )
        findings = scan_snapshot_secrets(snap, mode="quarantine")
        self.assertTrue(len(findings) >= 1)
        self.assertEqual(findings[0].rule, "github_pat")

    def test_clean_snapshot_has_no_secret_findings(self) -> None:
        snap = ConversationSnapshot(
            schema_version=1,
            platform="codex",
            source_id="src-1",
            conversation_id=derive_conversation_id("codex", "src-1", "thr-clean"),
            native_thread_id="thr-clean",
            project_key="pa",
            created_at="2026-12-08T01:00:00Z",
            messages=[
                MessageRecord(
                    turn_id="t1",
                    item_id="i1",
                    ordinal=1,
                    role="user",
                    text="Summarize the SQLite FTS5 schema in docs/personal-data/03a.md",
                )
            ],
        )
        self.assertEqual(scan_snapshot_secrets(snap, mode="quarantine"), [])


if __name__ == "__main__":
    unittest.main()
