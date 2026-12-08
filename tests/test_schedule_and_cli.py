import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import MemoryObjectStore
from test_codex_adapter import _write_fake_codex_script

from agent_chat_sync.adapters.codex import CodexAdapter
from agent_chat_sync.cli import main as cli_main
from agent_chat_sync.config import add_project, init_config, load_config
from agent_chat_sync.index import query_index
from agent_chat_sync.obs import ObsChatStore
from agent_chat_sync.schedule import (
    install_schedule,
    render_launchd_plist,
    run_sync_auto,
    schedule_status,
    uninstall_schedule,
)


class ScheduleAndCliTest(unittest.TestCase):
    def test_sync_auto_respects_idle_window_quarantines_secrets_and_syncs_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "cfg" / "codex-chat.toml"
            proj_dir = os.path.realpath(root / "proj")
            os.makedirs(proj_dir)

            cfg = init_config(cfg_path, codex_home=str(root / "codex_home"))
            add_project(cfg_path, "demo", proj_dir)
            cfg = load_config(cfg_path)
            cfg = type(cfg)(
                source_id=cfg.source_id,
                codex_bin=cfg.codex_bin,
                codex_home=cfg.codex_home,
                projects=cfg.projects,
                sync=cfg.sync,
                obs=cfg.obs,
                index_db_path=str(root / "state" / "index.sqlite"),
                state_dir=str(root / "state"),
            )

            now_unix = 1700001000
            scenario = {
                "threads": [
                    {
                        "id": "thr-clean",
                        "cwd": proj_dir,
                        "source": "cli",
                        "ephemeral": False,
                        "parentThreadId": None,
                        "forkedFromId": None,
                        "attachedToThreadId": None,
                        "createdAt": 1700000000,
                        "updatedAt": now_unix - 300,
                    },
                    {
                        "id": "thr-active",
                        "cwd": proj_dir,
                        "source": "cli",
                        "ephemeral": False,
                        "parentThreadId": None,
                        "forkedFromId": None,
                        "attachedToThreadId": None,
                        "createdAt": 1700000000,
                        "updatedAt": now_unix - 10,
                    },
                    {
                        "id": "thr-secret",
                        "cwd": proj_dir,
                        "source": "cli",
                        "ephemeral": False,
                        "parentThreadId": None,
                        "forkedFromId": None,
                        "attachedToThreadId": None,
                        "createdAt": 1700000000,
                        "updatedAt": now_unix - 400,
                    },
                ],
                "turns": {
                    "thr-clean": [
                        {
                            "id": "t1",
                            "status": "completed",
                            "itemsView": "full",
                            "items": [
                                {"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": "clean question"}]},
                                {"type": "agentMessage", "id": "a1", "text": "clean answer", "phase": "final_answer"},
                            ],
                        }
                    ],
                    "thr-secret": [
                        {
                            "id": "t2",
                            "status": "completed",
                            "itemsView": "full",
                            "items": [
                                {"type": "userMessage", "id": "u2", "content": [{"type": "text", "text": "token ghp_1234567890abcdefghij123456"}]},
                            ],
                        }
                    ],
                },
            }
            fake = _write_fake_codex_script(root, scenario)
            adapter = CodexAdapter(codex_bin=str(fake), codex_home=cfg.codex_home)
            mem = MemoryObjectStore()
            obs = ObsChatStore(mem, prefix=cfg.obs.prefix)

            dry = run_sync_auto(cfg, obs, adapter=adapter, dry_run=True, now_unix=now_unix)
            self.assertEqual(dry["counts"]["would_create"], 1)
            self.assertEqual(dry["counts"]["skipped_active"], 1)
            self.assertEqual(dry["counts"]["quarantined"], 1)
            self.assertEqual(mem.list_objects(cfg.obs.prefix), [])

            real = run_sync_auto(cfg, obs, adapter=adapter, dry_run=False, now_unix=now_unix, sync_local_index=True)
            self.assertEqual(real["counts"]["created"], 1)
            self.assertEqual(real["counts"]["skipped_active"], 1)
            self.assertEqual(real["counts"]["quarantined"], 1)
            self.assertTrue(real["run_receipt_key"].startswith(cfg.obs.prefix + "runs/"))

            hits = query_index(Path(cfg.index_db_path), project_key="demo", query="clean answer")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["item_id"], "a1")

    def test_launchd_plist_install_status_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plist = render_launchd_plist(
                executable="/usr/local/bin/agent-chat-sync",
                config_path=root / "codex-chat.toml",
                state_dir=root / "state",
                interval_minutes=15,
                with_index=True,
            )
            self.assertIn("<integer>900</integer>", plist)
            self.assertIn("--with-index", plist)

            launch_dir = root / "LaunchAgents"
            installed = install_schedule(
                config_path=root / "codex-chat.toml",
                state_dir=root / "state",
                interval_minutes=15,
                with_index=False,
                platform_override="darwin",
                target_dir=launch_dir,
                executable="/usr/local/bin/agent-chat-sync",
                load_service=False,
            )
            self.assertTrue(Path(installed["unit_path"]).exists())
            st = schedule_status(platform_override="darwin", target_dir=launch_dir)
            self.assertTrue(st["installed"])
            uninstall_schedule(platform_override="darwin", target_dir=launch_dir, unload_service=False)
            self.assertFalse(Path(installed["unit_path"]).exists())

    def test_cli_init_and_project_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "cfg.toml"
            proj = root / "my-proj"
            proj.mkdir()
            rc1 = cli_main(["--config", str(cfg_path), "init"])
            self.assertEqual(rc1, 0)
            rc2 = cli_main(["--config", str(cfg_path), "project", "add", "my-proj", str(proj)])
            self.assertEqual(rc2, 0)
            loaded = load_config(cfg_path)
            self.assertIn("my-proj", loaded.projects)


if __name__ == "__main__":
    unittest.main()
