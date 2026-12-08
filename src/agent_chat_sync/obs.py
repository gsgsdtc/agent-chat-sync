from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

from agent_chat_sync.config import ResolvedObsCredentials
from agent_chat_sync.models import (
    ConversationSnapshot,
    compute_content_hash,
    serialize_snapshot,
    utc_now_iso,
)


class StorageNotFoundError(RuntimeError):
    """Raised when an OBS object does not exist."""


class PreconditionFailedError(RuntimeError):
    """Raised when S3 conditional write (If-Match / If-None-Match) fails."""


class HistoryDivergedError(RuntimeError):
    """Raised when an incoming snapshot does not strictly extend the existing OBS snapshot."""


@dataclass(frozen=True)
class ObjectMeta:
    key: str
    etag: str
    size: int


class ObjectStore(Protocol):
    def get_object(self, key: str) -> tuple[bytes, str]: ...

    def put_object(
        self,
        key: str,
        body: bytes,
        content_type: str = "application/json",
        *,
        if_none_match: str | None = None,
        if_match: str | None = None,
    ) -> str: ...

    def list_objects(self, prefix: str) -> list[ObjectMeta]: ...


class BotoObjectStore:
    def __init__(self, creds: ResolvedObsCredentials) -> None:
        import boto3
        from botocore.config import Config

        self.bucket = creds.bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=creds.endpoint,
            aws_access_key_id=creds.access_key,
            aws_secret_access_key=creds.secret_key,
            region_name=creds.region,
            config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 3, "mode": "standard"}),
        )

    def get_object(self, key: str) -> tuple[bytes, str]:
        from botocore.exceptions import ClientError

        try:
            resp = self._client.get_object(Bucket=self.bucket, Key=key)
            return resp["Body"].read(), str(resp.get("ETag", ""))
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = exc.response.get("Error", {}).get("Code", "")
            if status == 404 or code in ("NoSuchKey", "404"):
                raise StorageNotFoundError(f"Object not found: {key}") from exc
            raise

    def put_object(
        self,
        key: str,
        body: bytes,
        content_type: str = "application/json",
        *,
        if_none_match: str | None = None,
        if_match: str | None = None,
    ) -> str:
        from botocore.exceptions import ClientError

        kwargs: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": body,
            "ContentType": content_type,
        }
        if if_none_match is not None:
            kwargs["IfNoneMatch"] = if_none_match
        if if_match is not None:
            kwargs["IfMatch"] = if_match
        try:
            resp = self._client.put_object(**kwargs)
            return str(resp.get("ETag", ""))
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = exc.response.get("Error", {}).get("Code", "")
            if status in (409, 412) or code in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise PreconditionFailedError(f"Conditional write conflict for {key}: {code}") from exc
            raise

    def list_objects(self, prefix: str) -> list[ObjectMeta]:
        paginator = self._client.get_paginator("list_objects_v2")
        items: list[ObjectMeta] = []
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for obj in page.get("Contents") or []:
                items.append(
                    ObjectMeta(
                        key=str(obj["Key"]),
                        etag=str(obj.get("ETag", "")),
                        size=int(obj.get("Size", 0)),
                    )
                )
        return items


@dataclass(frozen=True)
class SyncOutcome:
    conversation_id: str
    outcome: str
    revision: int
    content_hash: str | None
    snapshot_key: str | None


def _is_strict_prefix(previous: ConversationSnapshot, current: ConversationSnapshot) -> bool:
    if len(current.messages) < len(previous.messages):
        return False
    for prev_msg, curr_msg in zip(previous.messages, current.messages):
        if (
            prev_msg.turn_id != curr_msg.turn_id
            or prev_msg.item_id != curr_msg.item_id
            or prev_msg.ordinal != curr_msg.ordinal
            or prev_msg.role != curr_msg.role
            or prev_msg.text != curr_msg.text
        ):
            return False
    return True


class ObsChatStore:
    def __init__(self, store: ObjectStore, *, prefix: str = "codex/v1/") -> None:
        self.store = store
        cleaned = prefix.lstrip("/")
        if cleaned and not cleaned.endswith("/"):
            cleaned += "/"
        self.prefix = cleaned

    def snapshot_key(self, content_hash: str) -> str:
        return f"{self.prefix}snapshots/{content_hash}.json"

    def manifest_key(self, conversation_id: str) -> str:
        return f"{self.prefix}conversations/{conversation_id}/manifest.json"

    def run_key(self, run_id: str, started_at: str | None = None) -> str:
        if started_at:
            dt = datetime.fromisoformat(started_at.replace("Z", "+00:00")).astimezone(timezone.utc)
        else:
            dt = datetime.now(timezone.utc)
        return f"{self.prefix}runs/{dt:%Y/%m/%d}/{run_id}.json"

    def read_manifest(self, conversation_id: str) -> tuple[dict[str, Any], str]:
        raw, etag = self.store.get_object(self.manifest_key(conversation_id))
        return json.loads(raw.decode("utf-8")), etag

    def read_snapshot(self, snapshot_key: str) -> ConversationSnapshot:
        raw, _ = self.store.get_object(snapshot_key)
        return ConversationSnapshot.from_dict(json.loads(raw.decode("utf-8")))

    def list_manifest_metas(self) -> list[ObjectMeta]:
        base = f"{self.prefix}conversations/"
        return [m for m in self.store.list_objects(base) if m.key.endswith("/manifest.json")]

    def sync_snapshot(self, snapshot: ConversationSnapshot, *, batch_id: str) -> SyncOutcome:
        content_hash = compute_content_hash(snapshot)
        snap_key = self.snapshot_key(content_hash)
        snap_bytes = serialize_snapshot(snapshot)
        try:
            self.store.put_object(snap_key, snap_bytes, "application/json", if_none_match="*")
        except PreconditionFailedError:
            pass

        m_key = self.manifest_key(snapshot.conversation_id)
        for attempt in range(3):
            current: tuple[dict[str, Any], str] | None = None
            try:
                current = self.read_manifest(snapshot.conversation_id)
            except StorageNotFoundError:
                current = None

            if current is not None:
                manifest, etag = current
                if manifest.get("status") == "revoked":
                    return SyncOutcome(
                        conversation_id=snapshot.conversation_id,
                        outcome="revoked",
                        revision=int(manifest.get("revision", 0)),
                        content_hash=None,
                        snapshot_key=None,
                    )
                if manifest.get("current_hash") == content_hash:
                    return SyncOutcome(
                        conversation_id=snapshot.conversation_id,
                        outcome="unchanged",
                        revision=int(manifest["revision"]),
                        content_hash=content_hash,
                        snapshot_key=manifest.get("snapshot_key"),
                    )
                prev_snap_key = manifest.get("snapshot_key")
                if prev_snap_key:
                    prev_snap = self.read_snapshot(str(prev_snap_key))
                    if not _is_strict_prefix(prev_snap, snapshot):
                        raise HistoryDivergedError(
                            f"Snapshot for {snapshot.conversation_id} diverged from revision {manifest.get('revision')}"
                        )
                next_rev = int(manifest["revision"]) + 1
                next_manifest = {
                    "schema_version": 1,
                    "conversation_id": snapshot.conversation_id,
                    "platform": snapshot.platform,
                    "source_id": snapshot.source_id,
                    "native_thread_id": snapshot.native_thread_id,
                    "project_key": snapshot.project_key,
                    "revision": next_rev,
                    "status": "active",
                    "current_hash": content_hash,
                    "snapshot_key": snap_key,
                    "message_count": len(snapshot.messages),
                    "created_at": snapshot.created_at,
                    "updated_at": utc_now_iso(),
                    "batch_id": batch_id,
                }
                cond = {"if_match": etag}
                outcome = "updated"
            else:
                next_rev = 1
                next_manifest = {
                    "schema_version": 1,
                    "conversation_id": snapshot.conversation_id,
                    "platform": snapshot.platform,
                    "source_id": snapshot.source_id,
                    "native_thread_id": snapshot.native_thread_id,
                    "project_key": snapshot.project_key,
                    "revision": 1,
                    "status": "active",
                    "current_hash": content_hash,
                    "snapshot_key": snap_key,
                    "message_count": len(snapshot.messages),
                    "created_at": snapshot.created_at,
                    "updated_at": utc_now_iso(),
                    "batch_id": batch_id,
                }
                cond = {"if_none_match": "*"}
                outcome = "created"

            try:
                self.store.put_object(
                    m_key,
                    json.dumps(next_manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"),
                    "application/json",
                    **cond,
                )
                return SyncOutcome(
                    conversation_id=snapshot.conversation_id,
                    outcome=outcome,
                    revision=next_rev,
                    content_hash=content_hash,
                    snapshot_key=snap_key,
                )
            except PreconditionFailedError:
                if attempt == 2:
                    raise

        raise RuntimeError("Unreachable sync retry state")

    def revoke_conversation(
        self,
        conversation_id: str,
        *,
        platform: str = "codex",
        source_id: str = "",
        native_thread_id: str = "",
        project_key: str = "",
    ) -> SyncOutcome:
        m_key = self.manifest_key(conversation_id)
        for attempt in range(3):
            try:
                manifest, etag = self.read_manifest(conversation_id)
                if manifest.get("status") == "revoked":
                    return SyncOutcome(
                        conversation_id=conversation_id,
                        outcome="revoked",
                        revision=int(manifest.get("revision", 0)),
                        content_hash=None,
                        snapshot_key=None,
                    )
                next_rev = int(manifest["revision"]) + 1
                next_manifest = {
                    "schema_version": 1,
                    "conversation_id": conversation_id,
                    "platform": manifest.get("platform", platform),
                    "source_id": manifest.get("source_id", source_id),
                    "native_thread_id": manifest.get("native_thread_id", native_thread_id),
                    "project_key": manifest.get("project_key", project_key),
                    "revision": next_rev,
                    "status": "revoked",
                    "current_hash": None,
                    "snapshot_key": None,
                    "message_count": 0,
                    "created_at": manifest.get("created_at"),
                    "updated_at": utc_now_iso(),
                    "revoked_at": utc_now_iso(),
                }
                cond = {"if_match": etag}
            except StorageNotFoundError:
                next_rev = 1
                next_manifest = {
                    "schema_version": 1,
                    "conversation_id": conversation_id,
                    "platform": platform,
                    "source_id": source_id,
                    "native_thread_id": native_thread_id,
                    "project_key": project_key,
                    "revision": 1,
                    "status": "revoked",
                    "current_hash": None,
                    "snapshot_key": None,
                    "message_count": 0,
                    "created_at": None,
                    "updated_at": utc_now_iso(),
                    "revoked_at": utc_now_iso(),
                }
                cond = {"if_none_match": "*"}

            try:
                self.store.put_object(
                    m_key,
                    json.dumps(next_manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"),
                    "application/json",
                    **cond,
                )
                return SyncOutcome(
                    conversation_id=conversation_id,
                    outcome="revoked",
                    revision=next_rev,
                    content_hash=None,
                    snapshot_key=None,
                )
            except PreconditionFailedError:
                if attempt == 2:
                    raise

        raise RuntimeError("Unreachable revoke retry state")

    def write_run_receipt(self, receipt: dict[str, Any]) -> str:
        run_id = str(receipt["run_id"])
        key = self.run_key(run_id, receipt.get("started_at"))
        self.store.put_object(
            key,
            json.dumps(receipt, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"),
            "application/json",
            if_none_match="*",
        )
        return key
