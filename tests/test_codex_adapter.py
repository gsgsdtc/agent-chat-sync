import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from agent_chat_sync.adapters.codex import (
    CodexAdapter,
    CodexProtocolError,
    CodexScopeError,
    ThreadUnstableError,
)


def _write_fake_codex_script(directory: Path, scenario: dict[str, object]) -> Path:
    script = directory / "fake_codex.py"
    data_file = directory / "scenario.json"
    data_file.write_text(json.dumps(scenario), encoding="utf-8")
    script.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json
            import sys

            SCENARIO = json.loads(open({str(data_file)!r}, encoding="utf-8").read())
            read_count = {{}}

            def send(obj):
                sys.stdout.write(json.dumps(obj) + "\\n")
                sys.stdout.flush()

            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                msg = json.loads(line)
                mid = msg.get("id")
                method = msg.get("method")
                params = msg.get("params") or {{}}
                if method == "initialize":
                    send({{"id": mid, "result": {{"userAgent": "fake-codex/0.171.0"}}}})
                elif method == "initialized":
                    continue
                elif method == "thread/list":
                    included = params.get("includedThreadIds")
                    threads = SCENARIO.get("threads", [])
                    if included is not None:
                        threads = [t for t in threads if t["id"] in included]
                    cursor = params.get("cursor")
                    if cursor == "loop":
                        send({{"id": mid, "result": {{"data": threads, "nextCursor": "loop"}}}})
                    else:
                        send({{"id": mid, "result": {{"data": threads, "nextCursor": None}}}})
                elif method == "thread/read":
                    tid = params["threadId"]
                    t = next((x for x in SCENARIO.get("threads", []) if x["id"] == tid), None)
                    if t is None:
                        send({{"id": mid, "error": {{"code": -32000, "message": "not found"}}}})
                    else:
                        send({{"id": mid, "result": {{"thread": t}}}})
                elif method == "thread/turns/list":
                    tid = params["threadId"]
                    read_count[tid] = read_count.get(tid, 0) + 1
                    turns_key = "turns_second" if (read_count[tid] > 1 and "turns_second" in SCENARIO) else "turns"
                    turns = SCENARIO.get(turns_key, {{}}).get(tid, [])
                    cursor = params.get("cursor")
                    if SCENARIO.get("cycle_turns_cursor"):
                        send({{"id": mid, "result": {{"data": turns, "nextCursor": "c1"}}}})
                    elif cursor is None and len(turns) > 1 and SCENARIO.get("paginate_turns"):
                        send({{"id": mid, "result": {{"data": turns[:1], "nextCursor": "p2"}}}})
                    elif cursor == "p2":
                        send({{"id": mid, "result": {{"data": turns[1:], "nextCursor": None}}}})
                    else:
                        send({{"id": mid, "result": {{"data": turns, "nextCursor": None}}}})
                else:
                    send({{"id": mid, "error": {{"code": -32601, "message": f"unexpected {{method}}"}}}})
            """
        ),
        encoding="utf-8",
    )
    os.chmod(script, 0o755)
    return script


class CodexAdapterTest(unittest.TestCase):
    def test_filters_non_cli_forks_and_out_of_scope_cwds_and_projects_clean_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            allowed_dir = os.path.realpath(root / "proj-a")
            other_dir = os.path.realpath(root / "proj-b")
            os.makedirs(allowed_dir)
            os.makedirs(other_dir)

            scenario = {
                "paginate_turns": True,
                "threads": [
                    {
                        "id": "thr-good",
                        "cwd": allowed_dir,
                        "source": "cli",
                        "ephemeral": False,
                        "parentThreadId": None,
                        "forkedFromId": None,
                        "attachedToThreadId": None,
                        "createdAt": 1700000000,
                        "updatedAt": 1700000500,
                    },
                    {
                        "id": "thr-fork",
                        "cwd": allowed_dir,
                        "source": "cli",
                        "ephemeral": False,
                        "parentThreadId": None,
                        "forkedFromId": "thr-old",
                        "attachedToThreadId": None,
                        "createdAt": 1700000000,
                        "updatedAt": 1700000500,
                    },
                    {
                        "id": "thr-other",
                        "cwd": other_dir,
                        "source": "cli",
                        "ephemeral": False,
                        "parentThreadId": None,
                        "forkedFromId": None,
                        "attachedToThreadId": None,
                        "createdAt": 1700000000,
                        "updatedAt": 1700000500,
                    },
                ],
                "turns": {
                    "thr-good": [
                        {
                            "id": "turn-1",
                            "status": "completed",
                            "itemsView": "full",
                            "items": [
                                {"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": "hello"}]},
                                {"type": "agentMessage", "id": "a0", "text": "thinking...", "phase": "commentary"},
                                {"type": "commandExecution", "id": "cmd1", "command": "ls"},
                                {"type": "agentMessage", "id": "a1", "text": "done", "phase": "final_answer"},
                            ],
                        },
                        {
                            "id": "turn-2",
                            "status": "failed",
                            "itemsView": "full",
                            "items": [
                                {"type": "userMessage", "id": "u2", "content": [{"type": "text", "text": "skip me"}]}
                            ],
                        },
                        {
                            "id": "turn-3",
                            "status": "completed",
                            "itemsView": "full",
                            "items": [
                                {"type": "agentMessage", "id": "a2", "text": "legacy answer", "phase": None},
                            ],
                        },
                    ]
                },
            }
            fake = _write_fake_codex_script(root, scenario)
            adapter = CodexAdapter(codex_bin=str(fake), codex_home=str(root / "home"))
            candidates, truncated = adapter.list_candidates([allowed_dir], since_unix=1699999999)
            self.assertFalse(truncated)
            self.assertEqual([c.thread_id for c in candidates], ["thr-good"])

            snap = adapter.read_conversation(
                source_id="src-1",
                project_key="proj-a",
                allowed_cwds=[allowed_dir],
                thread_id="thr-good",
            )
            self.assertEqual(
                [(m.ordinal, m.role, m.item_id, m.text) for m in snap.messages],
                [
                    (1, "user", "u1", "hello"),
                    (2, "assistant", "a1", "done"),
                    (3, "assistant", "a2", "legacy answer"),
                ],
            )

            with self.assertRaises(CodexScopeError):
                adapter.read_conversation(
                    source_id="src-1",
                    project_key="proj-a",
                    allowed_cwds=[allowed_dir],
                    thread_id="thr-other",
                )

    def test_rejects_in_progress_and_unstable_double_read_and_cursor_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            allowed_dir = os.path.realpath(root / "proj")
            os.makedirs(allowed_dir)

            base_thread = {
                "id": "thr-1",
                "cwd": allowed_dir,
                "source": "cli",
                "ephemeral": False,
                "parentThreadId": None,
                "forkedFromId": None,
                "attachedToThreadId": None,
                "createdAt": 1700000000,
                "updatedAt": 1700000500,
            }

            fake_live = _write_fake_codex_script(
                root,
                {
                    "threads": [base_thread],
                    "turns": {"thr-1": [{"id": "t1", "status": "inProgress", "itemsView": "full", "items": []}]},
                },
            )
            with self.assertRaises(ThreadUnstableError):
                CodexAdapter(codex_bin=str(fake_live), codex_home=str(root / "h1")).read_conversation(
                    source_id="s", project_key="p", allowed_cwds=[allowed_dir], thread_id="thr-1"
                )

            fake_drift = _write_fake_codex_script(
                root,
                {
                    "threads": [base_thread],
                    "turns": {
                        "thr-1": [
                            {
                                "id": "t1",
                                "status": "completed",
                                "itemsView": "full",
                                "items": [{"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": "v1"}]}],
                            }
                        ]
                    },
                    "turns_second": {
                        "thr-1": [
                            {
                                "id": "t1",
                                "status": "completed",
                                "itemsView": "full",
                                "items": [{"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": "v2"}]}],
                            }
                        ]
                    },
                },
            )
            with self.assertRaises(ThreadUnstableError):
                CodexAdapter(codex_bin=str(fake_drift), codex_home=str(root / "h2")).read_conversation(
                    source_id="s", project_key="p", allowed_cwds=[allowed_dir], thread_id="thr-1"
                )

            fake_cycle = _write_fake_codex_script(
                root,
                {
                    "cycle_turns_cursor": True,
                    "threads": [base_thread],
                    "turns": {"thr-1": []},
                },
            )
            with self.assertRaises(CodexProtocolError):
                CodexAdapter(codex_bin=str(fake_cycle), codex_home=str(root / "h3")).read_conversation(
                    source_id="s", project_key="p", allowed_cwds=[allowed_dir], thread_id="thr-1"
                )


if __name__ == "__main__":
    unittest.main()
