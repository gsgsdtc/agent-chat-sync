from __future__ import annotations

import re
from dataclasses import dataclass

from agent_chat_sync.models import ConversationSnapshot, MessageRecord


class SecretPolicyError(RuntimeError):
    """Raised when a secret policy violation blocks processing."""


@dataclass(frozen=True)
class SecretFinding:
    rule: str
    ordinal: int
    item_id: str


_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key_pem", re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("openai_or_sk_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("bearer_header", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{24,}")),
    ("db_url_with_password", re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^:\s/]+:[^@\s]{6,}@")),
]


def scan_snapshot_secrets(snapshot: ConversationSnapshot, mode: str = "quarantine") -> list[SecretFinding]:
    if mode not in {"quarantine", "redact"}:
        raise SecretPolicyError(f"Unsupported secret policy mode: {mode}")
    findings: list[SecretFinding] = []
    for msg in snapshot.messages:
        for rule, pattern in _SECRET_PATTERNS:
            if pattern.search(msg.text):
                findings.append(SecretFinding(rule=rule, ordinal=msg.ordinal, item_id=msg.item_id))
    return findings


def apply_secret_policy(
    snapshot: ConversationSnapshot, mode: str = "quarantine"
) -> tuple[ConversationSnapshot, list[SecretFinding]]:
    findings = scan_snapshot_secrets(snapshot, mode=mode)
    if not findings or mode == "quarantine":
        return snapshot, findings

    redacted_messages: list[MessageRecord] = []
    for msg in snapshot.messages:
        text = msg.text
        for rule, pattern in _SECRET_PATTERNS:
            text = pattern.sub(f"[REDACTED:{rule}]", text)
        redacted_messages.append(
            MessageRecord(
                turn_id=msg.turn_id,
                item_id=msg.item_id,
                ordinal=msg.ordinal,
                role=msg.role,
                text=text,
            )
        )
    return (
        ConversationSnapshot(
            schema_version=snapshot.schema_version,
            platform=snapshot.platform,
            source_id=snapshot.source_id,
            conversation_id=snapshot.conversation_id,
            native_thread_id=snapshot.native_thread_id,
            project_key=snapshot.project_key,
            created_at=snapshot.created_at,
            messages=redacted_messages,
        ),
        findings,
    )
