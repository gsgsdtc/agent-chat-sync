from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

CHAT_NAMESPACE = uuid.UUID("c1d8858b-2d73-4f7e-9d60-6a98b1161862")


def derive_conversation_id(platform: str, source_id: str, native_thread_id: str) -> str:
    payload = json.dumps([platform, source_id, native_thread_id], separators=(",", ":"), ensure_ascii=False)
    return str(uuid.uuid5(CHAT_NAMESPACE, payload))


def normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def iso_from_unix(ts: int | float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class MessageRecord:
    turn_id: str
    item_id: str
    ordinal: int
    role: Literal["user", "assistant"]
    text: str

    def to_dict(self) -> dict[str, object]:
        return {
            "turn_id": self.turn_id,
            "item_id": self.item_id,
            "ordinal": self.ordinal,
            "role": self.role,
            "text": normalize_text(self.text),
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> MessageRecord:
        return cls(
            turn_id=str(data["turn_id"]),
            item_id=str(data["item_id"]),
            ordinal=int(data["ordinal"]),  # type: ignore[arg-type]
            role=str(data["role"]),  # type: ignore[arg-type]
            text=normalize_text(str(data["text"])),
        )


@dataclass(frozen=True)
class ConversationSnapshot:
    schema_version: int
    platform: str
    source_id: str
    conversation_id: str
    native_thread_id: str
    project_key: str
    created_at: str | None
    messages: list[MessageRecord]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "platform": self.platform,
            "source_id": self.source_id,
            "conversation_id": self.conversation_id,
            "native_thread_id": self.native_thread_id,
            "project_key": self.project_key,
            "created_at": self.created_at,
            "messages": [m.to_dict() for m in self.messages],
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> ConversationSnapshot:
        raw_msgs = data.get("messages") or []
        return cls(
            schema_version=int(data["schema_version"]),  # type: ignore[arg-type]
            platform=str(data["platform"]),
            source_id=str(data["source_id"]),
            conversation_id=str(data["conversation_id"]),
            native_thread_id=str(data["native_thread_id"]),
            project_key=str(data["project_key"]),
            created_at=str(data["created_at"]) if data.get("created_at") is not None else None,
            messages=[MessageRecord.from_dict(m) for m in raw_msgs],  # type: ignore[arg-type]
        )


def serialize_snapshot(snapshot: ConversationSnapshot) -> bytes:
    return json.dumps(
        snapshot.to_dict(),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def compute_content_hash(snapshot: ConversationSnapshot) -> str:
    return hashlib.sha256(serialize_snapshot(snapshot)).hexdigest()
