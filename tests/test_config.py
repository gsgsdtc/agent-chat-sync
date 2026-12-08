import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from agent_chat_sync.config import (
    ConfigError,
    add_project,
    init_config,
    load_config,
    resolve_obs_credentials,
    run_init_wizard,
)


class ConfigTest(unittest.TestCase):
    def test_init_and_load_config_sets_private_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg" / "codex-chat.toml"
            cfg = init_config(
                cfg_path,
                codex_bin="/opt/homebrew/bin/codex",
                codex_home="~/.codex",
                obs_endpoint="http://192.168.50.16:9000",
                obs_bucket="personal-assistant",
                obs_prefix="chats/codex/v1/",
                mc_alias="pa-gh",
            )
            self.assertTrue(cfg_path.exists())
            mode = stat.S_IMODE(cfg_path.stat().st_mode)
            self.assertEqual(mode, 0o600)
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.source_id, cfg.source_id)
            self.assertEqual(loaded.sync.on_secret, "quarantine")
            self.assertEqual(loaded.sync.min_idle_seconds, 120)
            self.assertEqual(loaded.obs.prefix, "chats/codex/v1/")

    def test_add_project_canonicalizes_realpath_and_rejects_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "codex-chat.toml"
            init_config(cfg_path)
            real_proj = Path(tmp) / "repo"
            real_proj.mkdir()
            symlink_proj = Path(tmp) / "repo-link"
            symlink_proj.symlink_to(real_proj)

            add_project(cfg_path, "demo", str(symlink_proj))
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.projects["demo"], [os.path.realpath(real_proj)])

            with self.assertRaises(ConfigError):
                add_project(cfg_path, "missing", str(Path(tmp) / "nope"))

    def test_resolve_obs_credentials_from_mc_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mc_path = Path(tmp) / "mc.json"
            mc_path.write_text(
                json.dumps(
                    {
                        "aliases": {
                            "pa-gh": {
                                "url": "http://192.168.50.16:9000",
                                "accessKey": "ak-test",
                                "secretKey": "sk-test",
                            }
                        }
                    }
                )
            )
            cfg_path = Path(tmp) / "codex-chat.toml"
            cfg = init_config(cfg_path, mc_alias="pa-gh")
            creds = resolve_obs_credentials(cfg.obs, mc_config_path=mc_path, environ={})
            self.assertEqual(creds.access_key, "ak-test")
            self.assertEqual(creds.secret_key, "sk-test")
            self.assertEqual(creds.endpoint, "http://192.168.50.16:9000")

    def test_interactive_init_wizard_guides_user_and_saves_projects_and_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "cfg" / "codex-chat.toml"
            proj_dir = root / "my-repo"
            proj_dir.mkdir()
            mc_path = root / "mc.json"
            mc_path.write_text(
                json.dumps({"aliases": {"pa-gh": {"url": "http://192.168.50.16:9000", "accessKey": "a", "secretKey": "s"}}})
            )
            fake_bin = root / "codex"
            fake_bin.write_text("#!/bin/sh\necho codex 0.171.0\n")
            os.chmod(fake_bin, 0o755)

            answers = iter(
                [
                    str(fake_bin),  # codex binary path
                    str(root / ".codex"),  # codex home
                    "1",  # source kinds: cli + vscode (Desktop/IDE)
                    "my-repo",  # first project key
                    str(proj_dir),  # first project cwd
                    "",  # stop adding projects
                    "1",  # use mc alias
                    "1",  # select detected alias pa-gh
                    "",  # confirm detected OBS endpoint
                    "personal-assistant-chats",  # bucket
                    "codex/v1/",  # prefix
                    "7",  # lookback days
                    "120",  # min idle seconds
                    "1",  # secret policy: quarantine
                ]
            )
            prompts: list[str] = []

            def fake_input(prompt: str) -> str:
                prompts.append(prompt)
                return next(answers)

            cfg = run_init_wizard(
                cfg_path,
                input_fn=fake_input,
                output_fn=lambda _: None,
                mc_config_path=mc_path,
                detected_bins=[(str(fake_bin), "Codex CLI")],
            )
            self.assertEqual(cfg.codex_bin, str(fake_bin))
            self.assertEqual(cfg.sync.source_kinds, ["cli", "vscode"])
            self.assertEqual(cfg.projects["my-repo"], [os.path.realpath(proj_dir)])
            self.assertEqual(cfg.obs.mc_alias, "pa-gh")
            self.assertEqual(cfg.obs.bucket, "personal-assistant-chats")
            self.assertEqual(cfg.sync.on_secret, "quarantine")
            self.assertGreaterEqual(len(prompts), 10)


if __name__ == "__main__":
    unittest.main()
