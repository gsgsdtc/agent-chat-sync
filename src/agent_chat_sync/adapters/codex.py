from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any

from agent_chat_sync.models import (
    ConversationSnapshot,
    MessageRecord,
    compute_content_hash,
    derive_conversation_id,
    iso_from_unix,
)


class CodexProtocolError(RuntimeError):
    """Raised when Codex app-server returns incompatible or malformed responses."""


class CodexScopeError(RuntimeError):
    """Raised when a thread does not satisfy project/source/safety boundaries."""


class ThreadUnstableError(RuntimeError):
    """Raised when a thread is actively changing or has an inProgress turn."""


@dataclass(frozen=True)
class CodexThreadCandidate:
    thread_id: str
    cwd: str
    created_at: int | None
    updated_at: int | None
    source: str


class _AppServerSession:
    def __init__(
        self,
        codex_bin: str,
        codex_home: str,
        *,
        request_timeout: float = 15.0,
        max_line_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self.codex_bin = codex_bin
        self.codex_home = codex_home
        self.request_timeout = request_timeout
        self.max_line_bytes = max_line_bytes
        self._proc: subprocess.Popen[str] | None = None
        self._queue: queue.Queue[dict[str, Any] | Exception | None] = queue.Queue()
        self._next_id = 1

    def __enter__(self) -> _AppServerSession:
        env = {
            k: v
            for k, v in os.environ.items()
            if k in ("PATH", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME")
        }
        expanded_home = os.path.expanduser(self.codex_home)
        env["HOME"] = os.path.dirname(expanded_home) if os.path.basename(expanded_home) == ".codex" else os.path.expanduser("~")
        env["CODEX_HOME"] = expanded_home
        args = [self.codex_bin]
        if not self.codex_bin.endswith(".py"):
            args.extend(["app-server", "--listen", "stdio://"])
        self._proc = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
        )
        threading.Thread(target=self._reader_loop, daemon=True).start()
        self.request("initialize", {"clientInfo": {"name": "agent-chat-sync", "version": "0.1.0"}})
        self.notify("initialized")
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        proc = self._proc
        if proc is None:
            return
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def _reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            for raw_line in self._proc.stdout:
                if len(raw_line.encode("utf-8", errors="replace")) > self.max_line_bytes:
                    self._queue.put(CodexProtocolError("App-server response line exceeded max_line_bytes"))
                    return
                line = raw_line.strip()
                if not line:
                    continue
                self._queue.put(json.loads(line))
        except Exception as exc:
            self._queue.put(exc)
        finally:
            self._queue.put(None)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        payload: dict[str, Any] = {"method": method}
        if params is not None:
            payload["params"] = params
        self._proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self._proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdin is not None
        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self._proc.stdin.flush()

        deadline = time.monotonic() + self.request_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ThreadUnstableError(f"Timed out waiting for Codex app-server response to {method}")
            try:
                item = self._queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise ThreadUnstableError(f"Timed out waiting for Codex app-server response to {method}") from exc
            if item is None:
                raise CodexProtocolError(f"Codex app-server closed stream before replying to {method}")
            if isinstance(item, Exception):
                raise CodexProtocolError(f"Codex app-server stream error: {item}") from item
            if item.get("id") == req_id:
                if "error" in item and item["error"] is not None:
                    raise CodexProtocolError(f"{method} returned error: {item['error']}")
                result = item.get("result")
                if not isinstance(result, dict):
                    raise CodexProtocolError(f"{method} returned non-object result")
                return result


def _is_eligible_thread(
    thread: dict[str, Any], allowed_cwds_set: set[str], allowed_sources: set[str]
) -> bool:
    source = thread.get("source")
    if not isinstance(source, str) or source not in allowed_sources:
        return False
    if thread.get("ephemeral") is not False:
        return False
    if thread.get("parentThreadId") is not None:
        return False
    if thread.get("forkedFromId") is not None:
        return False
    if thread.get("attachedToThreadId") is not None:
        return False
    cwd = thread.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return False
    if os.path.realpath(cwd) not in allowed_cwds_set:
        return False
    return True


class CodexAdapter:
    def __init__(
        self,
        *,
        codex_bin: str = "/opt/homebrew/bin/codex",
        codex_home: str = "~/.codex",
        source_kinds: list[str] | None = None,
        use_state_db_only: bool = True,
        current_account_only: bool = False,
        request_timeout: float = 15.0,
        max_candidates: int = 200,
        max_turns: int = 2000,
    ) -> None:
        self.codex_bin = codex_bin
        self.codex_home = codex_home
        self.source_kinds = list(source_kinds) if source_kinds else ["cli", "vscode"]
        self.use_state_db_only = use_state_db_only
        self.current_account_only = current_account_only
        self.request_timeout = request_timeout
        self.max_candidates = max_candidates
        self.max_turns = max_turns

    def list_candidates(
        self, allowed_cwds: list[str], *, since_unix: int | None = None
    ) -> tuple[list[CodexThreadCandidate], bool]:
        canonical_cwds = [os.path.realpath(os.path.expanduser(c)) for c in allowed_cwds]
        allowed_set = set(canonical_cwds)
        allowed_sources = set(self.source_kinds)
        if not canonical_cwds:
            return [], False

        candidates: list[CodexThreadCandidate] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None
        truncated = False

        with _AppServerSession(self.codex_bin, self.codex_home, request_timeout=self.request_timeout) as rpc:
            while True:
                params: dict[str, Any] = {
                    "sourceKinds": self.source_kinds,
                    "archived": False,
                    "cwd": canonical_cwds,
                    "sortKey": "updated_at",
                    "sortDirection": "desc",
                    "limit": 20,
                    "useStateDbOnly": self.use_state_db_only,
                }
                if self.current_account_only:
                    params["currentAccountOnly"] = True
                if cursor is not None:
                    params["cursor"] = cursor

                res = rpc.request("thread/list", params)
                rows = res.get("data")
                if not isinstance(rows, list):
                    raise CodexProtocolError("thread/list response missing data array")

                reached_cutoff = False
                for row in rows:
                    if not isinstance(row, dict):
                        raise CodexProtocolError("thread/list row is not an object")
                    updated_at = row.get("updatedAt")
                    if since_unix is not None and isinstance(updated_at, int) and updated_at < since_unix:
                        reached_cutoff = True
                        break
                    if not _is_eligible_thread(row, allowed_set, allowed_sources):
                        continue
                    candidates.append(
                        CodexThreadCandidate(
                            thread_id=str(row["id"]),
                            cwd=os.path.realpath(str(row["cwd"])),
                            created_at=int(row["createdAt"]) if isinstance(row.get("createdAt"), int) else None,
                            updated_at=int(updated_at) if isinstance(updated_at, int) else None,
                            source=str(row["source"]),
                        )
                    )
                    if len(candidates) >= self.max_candidates:
                        truncated = True
                        break

                if truncated or reached_cutoff:
                    break
                next_cursor = res.get("nextCursor")
                if not next_cursor:
                    break
                if next_cursor in seen_cursors:
                    raise CodexProtocolError("Detected cursor cycle in thread/list")
                seen_cursors.add(next_cursor)
                cursor = str(next_cursor)

        return candidates, truncated

    def _read_once(
        self,
        rpc: _AppServerSession,
        *,
        source_id: str,
        project_key: str,
        allowed_cwds: list[str],
        thread_id: str,
    ) -> tuple[ConversationSnapshot, dict[str, Any]]:
        allowed_set = {os.path.realpath(os.path.expanduser(c)) for c in allowed_cwds}
        allowed_sources = set(self.source_kinds)
        list_params: dict[str, Any] = {
            "sourceKinds": self.source_kinds,
            "archived": False,
            "cwd": list(allowed_set),
            "includedThreadIds": [thread_id],
            "useStateDbOnly": self.use_state_db_only,
            "limit": 5,
        }
        if self.current_account_only:
            list_params["currentAccountOnly"] = True
        list_res = rpc.request("thread/list", list_params)
        matched = [row for row in (list_res.get("data") or []) if isinstance(row, dict) and row.get("id") == thread_id]
        if not matched:
            raise CodexScopeError(f"Thread {thread_id} not found within authorized scope")

        meta_res = rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False})
        thread = meta_res.get("thread")
        if not isinstance(thread, dict) or thread.get("id") != thread_id:
            raise CodexProtocolError("thread/read returned malformed thread metadata")
        if not _is_eligible_thread(thread, allowed_set, allowed_sources):
            raise CodexScopeError(f"Thread {thread_id} failed metadata scope validation")

        turns: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {
                "threadId": thread_id,
                "sortDirection": "asc",
                "itemsView": "full",
                "limit": 20,
            }
            if cursor is not None:
                params["cursor"] = cursor
            page = rpc.request("thread/turns/list", params)
            page_turns = page.get("data")
            if not isinstance(page_turns, list):
                raise CodexProtocolError("thread/turns/list missing data array")
            for turn in page_turns:
                if not isinstance(turn, dict):
                    raise CodexProtocolError("Turn entry is not an object")
                if turn.get("itemsView", "full") != "full":
                    raise CodexProtocolError(f"Expected full itemsView, got {turn.get('itemsView')}")
                turns.append(turn)
                if len(turns) > self.max_turns:
                    raise CodexProtocolError(f"Thread {thread_id} exceeded max_turns ({self.max_turns})")
            next_cursor = page.get("nextCursor")
            if not next_cursor:
                break
            if next_cursor in seen_cursors:
                raise CodexProtocolError("Detected cursor cycle in thread/turns/list")
            seen_cursors.add(next_cursor)
            cursor = str(next_cursor)

        messages: list[MessageRecord] = []
        ordinal = 0
        for turn in turns:
            status = turn.get("status")
            if status == "inProgress":
                raise ThreadUnstableError(f"Thread {thread_id} has an inProgress turn")
            if status != "completed":
                continue
            turn_id = str(turn.get("id", ""))
            for item in turn.get("items") or []:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                item_id = str(item.get("id", ""))
                if item_type == "userMessage":
                    parts: list[str] = []
                    for part in item.get("content") or []:
                        if isinstance(part, dict) and part.get("type") == "text":
                            txt = part.get("text")
                            if isinstance(txt, str) and txt:
                                parts.append(txt)
                    joined = "\n".join(parts)
                    if joined.strip():
                        ordinal += 1
                        messages.append(
                            MessageRecord(turn_id=turn_id, item_id=item_id, ordinal=ordinal, role="user", text=joined)
                        )
                elif item_type == "agentMessage":
                    phase = item.get("phase")
                    if phase not in ("final_answer", "partial_answer", None):
                        continue
                    txt = item.get("text")
                    if isinstance(txt, str) and txt.strip():
                        ordinal += 1
                        messages.append(
                            MessageRecord(turn_id=turn_id, item_id=item_id, ordinal=ordinal, role="assistant", text=txt)
                        )

        snap = ConversationSnapshot(
            schema_version=1,
            platform="codex",
            source_id=source_id,
            conversation_id=derive_conversation_id("codex", source_id, thread_id),
            native_thread_id=thread_id,
            project_key=project_key,
            created_at=iso_from_unix(thread.get("createdAt")),
            messages=messages,
        )
        return snap, thread

    def read_conversation(
        self,
        *,
        source_id: str,
        project_key: str,
        allowed_cwds: list[str],
        thread_id: str,
    ) -> ConversationSnapshot:
        with _AppServerSession(self.codex_bin, self.codex_home, request_timeout=self.request_timeout) as rpc:
            first_snap, first_meta = self._read_once(
                rpc, source_id=source_id, project_key=project_key, allowed_cwds=allowed_cwds, thread_id=thread_id
            )
            second_snap, second_meta = self._read_once(
                rpc, source_id=source_id, project_key=project_key, allowed_cwds=allowed_cwds, thread_id=thread_id
            )

        if (
            compute_content_hash(first_snap) != compute_content_hash(second_snap)
            or first_meta.get("updatedAt") != second_meta.get("updatedAt")
            or first_meta.get("cwd") != second_meta.get("cwd")
        ):
            raise ThreadUnstableError(f"Thread {thread_id} changed during read")

        return first_snap
