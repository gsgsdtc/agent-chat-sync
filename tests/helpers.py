from __future__ import annotations

import hashlib
from dataclasses import dataclass

from agent_chat_sync.obs import ObjectMeta, PreconditionFailedError, StorageNotFoundError


@dataclass
class _StoredObj:
    body: bytes
    etag: str
    content_type: str


class MemoryObjectStore:
    def __init__(self) -> None:
        self._objects: dict[str, _StoredObj] = {}
        self._seq = 0
        self.before_put_hook = None

    def get_object(self, key: str) -> tuple[bytes, str]:
        obj = self._objects.get(key)
        if obj is None:
            raise StorageNotFoundError(f"Not found: {key}")
        return obj.body, obj.etag

    def put_object(
        self,
        key: str,
        body: bytes,
        content_type: str = "application/json",
        *,
        if_none_match: str | None = None,
        if_match: str | None = None,
    ) -> str:
        if self.before_put_hook is not None:
            self.before_put_hook(key)
        existing = self._objects.get(key)
        if if_none_match == "*" and existing is not None:
            raise PreconditionFailedError(f"Object already exists: {key}")
        if if_match is not None:
            if existing is None or existing.etag != if_match:
                raise PreconditionFailedError(f"ETag mismatch for {key}")
        self._seq += 1
        etag = f'"{hashlib.md5(body).hexdigest()}-{self._seq}"'
        self._objects[key] = _StoredObj(body=body, etag=etag, content_type=content_type)
        return etag

    def list_objects(self, prefix: str) -> list[ObjectMeta]:
        return [
            ObjectMeta(key=k, etag=v.etag, size=len(v.body))
            for k, v in sorted(self._objects.items())
            if k.startswith(prefix)
        ]
