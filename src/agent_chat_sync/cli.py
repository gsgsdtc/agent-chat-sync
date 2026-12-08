from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from agent_chat_sync.adapters.codex import CodexAdapter, CodexProtocolError, CodexScopeError, ThreadUnstableError
from agent_chat_sync.config import (
    ConfigError,
    add_project,
    default_config_path,
    discover_codex_binaries,
    init_config,
    load_config,
    resolve_obs_credentials,
    run_init_wizard,
)
from agent_chat_sync.index import export_conversation, query_index, rebuild_index, sync_index
from agent_chat_sync.obs import BotoObjectStore, HistoryDivergedError, ObsChatStore
from agent_chat_sync.schedule import (
    SyncLockedError,
    install_schedule,
    run_sync_auto,
    schedule_status,
    uninstall_schedule,
)


def _print_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _build_obs(cfg_path: Path | None) -> tuple[Any, ObsChatStore]:
    cfg = load_config(cfg_path)
    creds = resolve_obs_credentials(cfg.obs)
    return cfg, ObsChatStore(BotoObjectStore(creds), prefix=creds.prefix)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-chat-sync")
    parser.add_argument("--config", help="Path to TOML config file")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize private local config (interactive in TTY)")
    p_init.add_argument("--non-interactive", action="store_true", help="Skip interactive wizard and use flags/defaults")
    p_init.add_argument("--codex-bin", default=None)
    p_init.add_argument("--codex-home", default="~/.codex")
    p_init.add_argument("--source-kinds", default="cli,vscode", help="Comma-separated Codex sources: cli,vscode")
    p_init.add_argument("--obs-endpoint", default="http://192.168.50.16:9000")
    p_init.add_argument("--obs-bucket", default="personal-assistant-chats")
    p_init.add_argument("--obs-prefix", default="codex/v1/")
    p_init.add_argument("--mc-alias", default="pa-gh")
    p_init.add_argument("--credentials-env", default="")
    p_init.add_argument("--on-secret", choices=["quarantine", "redact"], default="quarantine")
    p_init.add_argument("--overwrite", action="store_true")

    p_proj = sub.add_parser("project", help="Manage allowlisted projects")
    proj_sub = p_proj.add_subparsers(dest="project_cmd", required=True)
    p_proj_add = proj_sub.add_parser("add", help="Add an allowlisted project directory")
    p_proj_add.add_argument("project_key")
    p_proj_add.add_argument("cwd")
    proj_sub.add_parser("list", help="List allowlisted projects")

    p_scan = sub.add_parser("scan", help="List eligible Codex threads without reading bodies")
    p_scan.add_argument("--project", default=None)
    p_scan.add_argument("--days", type=int, default=None)

    p_sync = sub.add_parser("sync-auto", help="Run scheduled or manual allowlisted sync to OBS")
    p_sync.add_argument("--project", default=None)
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--with-index", action="store_true")

    p_rev = sub.add_parser("revoke", help="Write a revoked tombstone manifest for a conversation")
    p_rev.add_argument("--conversation", required=True)
    p_rev.add_argument("--confirm", action="store_true")

    p_idx = sub.add_parser("index", help="Step 2: local rebuildable SQLite FTS5 index")
    idx_sub = p_idx.add_subparsers(dest="index_cmd", required=True)
    p_idx_sync = idx_sub.add_parser("sync", help="Incrementally sync OBS manifests/snapshots to SQLite")
    p_idx_sync.add_argument("--project", default=None)
    p_idx_reb = idx_sub.add_parser("rebuild", help="Rebuild local SQLite index from scratch from OBS")
    p_idx_reb.add_argument("--project", default=None)
    p_idx_q = idx_sub.add_parser("query", help="Search or list indexed conversations")
    p_idx_q.add_argument("--project", default=None)
    p_idx_q.add_argument("--q", default=None)
    p_idx_q.add_argument("--since", default=None)
    p_idx_q.add_argument("--limit", type=int, default=20)
    p_idx_exp = idx_sub.add_parser("export", help="Export one indexed conversation for Agent distillation")
    p_idx_exp.add_argument("--conversation", required=True)
    p_idx_exp.add_argument("--format", choices=["json", "md"], default="json")

    p_sched = sub.add_parser("schedule", help="Install or inspect OS scheduled task")
    sched_sub = p_sched.add_subparsers(dest="sched_cmd", required=True)
    p_sched_inst = sched_sub.add_parser("install", help="Install launchd/systemd periodic task")
    p_sched_inst.add_argument("--every-minutes", type=int, default=15)
    p_sched_inst.add_argument("--with-index", action="store_true")
    sched_sub.add_parser("status", help="Show scheduled task installation status")
    sched_sub.add_parser("uninstall", help="Uninstall scheduled task")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()

    try:
        if args.cmd == "init":
            if not args.non_interactive and sys.stdin.isatty():
                cfg = run_init_wizard(cfg_path, overwrite=args.overwrite)
                _print_json({"config_path": str(cfg_path), "source_id": cfg.source_id, "obs_bucket": cfg.obs.bucket})
                return 0
            detected = discover_codex_binaries()
            codex_bin = args.codex_bin or (detected[0][0] if detected else "/opt/homebrew/bin/codex")
            source_kinds = [s.strip() for s in args.source_kinds.split(",") if s.strip()]
            cfg = init_config(
                cfg_path,
                codex_bin=codex_bin,
                codex_home=args.codex_home,
                obs_endpoint=args.obs_endpoint,
                obs_bucket=args.obs_bucket,
                obs_prefix=args.obs_prefix,
                mc_alias=args.mc_alias,
                credentials_env=args.credentials_env,
                on_secret=args.on_secret,
                source_kinds=source_kinds,
                overwrite=args.overwrite,
            )
            _print_json({"config_path": str(cfg_path), "source_id": cfg.source_id, "obs_bucket": cfg.obs.bucket})
            return 0

        if args.cmd == "project":
            if args.project_cmd == "add":
                cfg = add_project(cfg_path, args.project_key, args.cwd)
                _print_json({"project_key": args.project_key, "cwds": cfg.projects[args.project_key]})
                return 0
            cfg = load_config(cfg_path)
            _print_json({"projects": cfg.projects})
            return 0

        if args.cmd == "scan":
            cfg = load_config(cfg_path)
            days = args.days if args.days is not None else cfg.sync.lookback_days
            since_unix = int(time.time()) - days * 86400
            adapter = CodexAdapter(
                codex_bin=cfg.codex_bin,
                codex_home=cfg.codex_home,
                source_kinds=cfg.sync.source_kinds,
                use_state_db_only=cfg.sync.use_state_db_only,
                current_account_only=cfg.sync.current_account_only,
            )
            targets = {args.project: cfg.projects[args.project]} if args.project else cfg.projects
            if args.project and args.project not in cfg.projects:
                raise ConfigError(f"Project not in allowlist: {args.project}")
            out: list[dict[str, Any]] = []
            for pkey, cwds in sorted(targets.items()):
                cands, truncated = adapter.list_candidates(cwds, since_unix=since_unix)
                out.append(
                    {
                        "project_key": pkey,
                        "truncated": truncated,
                        "candidates": [
                            {"thread_id": c.thread_id, "created_at": c.created_at, "updated_at": c.updated_at}
                            for c in cands
                        ],
                    }
                )
            _print_json({"projects": out})
            return 0

        if args.cmd == "sync-auto":
            cfg, obs = _build_obs(cfg_path)
            result = run_sync_auto(
                cfg,
                obs,
                project_key=args.project,
                dry_run=args.dry_run,
                sync_local_index=args.with_index,
            )
            _print_json(result)
            return 0

        if args.cmd == "revoke":
            if not args.confirm:
                raise ConfigError("revoke requires --confirm")
            _, obs = _build_obs(cfg_path)
            res = obs.revoke_conversation(args.conversation)
            _print_json({"conversation_id": res.conversation_id, "outcome": res.outcome, "revision": res.revision})
            return 0

        if args.cmd == "index":
            if args.index_cmd in ("sync", "rebuild"):
                cfg, obs = _build_obs(cfg_path)
                db_path = Path(cfg.index_db_path)
                stats = (
                    sync_index(db_path, obs, project_key=args.project)
                    if args.index_cmd == "sync"
                    else rebuild_index(db_path, obs, project_key=args.project)
                )
                _print_json({"index_db_path": str(db_path), "stats": stats})
                return 0
            cfg = load_config(cfg_path)
            db_path = Path(cfg.index_db_path)
            if args.index_cmd == "query":
                hits = query_index(db_path, project_key=args.project, query=args.q, since=args.since, limit=args.limit)
                _print_json({"hits": hits, "count": len(hits)})
                return 0
            if args.index_cmd == "export":
                text = export_conversation(db_path, args.conversation, fmt=args.format)
                sys.stdout.write(text + ("\n" if not text.endswith("\n") else ""))
                return 0

        if args.cmd == "schedule":
            cfg = load_config(cfg_path)
            if args.sched_cmd == "install":
                res = install_schedule(
                    config_path=cfg_path,
                    state_dir=Path(cfg.state_dir),
                    interval_minutes=args.every_minutes,
                    with_index=args.with_index,
                )
                _print_json(res)
                return 0
            if args.sched_cmd == "status":
                _print_json(schedule_status())
                return 0
            if args.sched_cmd == "uninstall":
                _print_json(uninstall_schedule())
                return 0

    except (ConfigError, CodexScopeError, ValueError, KeyError) as exc:
        _print_json({"error": {"code": "INVALID_OR_SCOPE", "message": str(exc)}})
        return 2
    except (SyncLockedError, ThreadUnstableError) as exc:
        _print_json({"error": {"code": "RETRYABLE", "message": str(exc)}})
        return 3
    except (CodexProtocolError, HistoryDivergedError, Exception) as exc:
        _print_json({"error": {"code": "FAILED", "message": str(exc)}})
        return 4

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
