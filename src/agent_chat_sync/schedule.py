from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from xml.sax.saxutils import escape as xml_escape

from agent_chat_sync.adapters.codex import (
    CodexAdapter,
    CodexProtocolError,
    CodexScopeError,
    ThreadUnstableError,
)
from agent_chat_sync.config import AppConfig
from agent_chat_sync.index import sync_index
from agent_chat_sync.models import compute_content_hash, derive_conversation_id, utc_now_iso
from agent_chat_sync.obs import HistoryDivergedError, ObsChatStore, StorageNotFoundError
from agent_chat_sync.secrets import apply_secret_policy

LAUNCHD_LABEL = "com.personal-assistant.agent-chat-sync"
SYSTEMD_UNIT = "agent-chat-sync"


class SyncLockedError(RuntimeError):
    """Raised when another sync-auto process already holds the local lock."""


@contextmanager
def _exclusive_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lock_path.parent, 0o700)
    except OSError:
        pass
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SyncLockedError(f"Another sync-auto run holds lock {lock_path}") from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def run_sync_auto(
    cfg: AppConfig,
    obs: ObsChatStore,
    *,
    adapter: CodexAdapter | None = None,
    project_key: str | None = None,
    dry_run: bool = False,
    now_unix: int | None = None,
    sync_local_index: bool = False,
) -> dict[str, Any]:
    if project_key is not None and project_key not in cfg.projects:
        raise ValueError(f"Project not in allowlist: {project_key}")

    target_projects = (
        {project_key: cfg.projects[project_key]} if project_key is not None else dict(cfg.projects)
    )
    now_ts = int(time.time()) if now_unix is None else int(now_unix)
    since_unix = now_ts - cfg.sync.lookback_days * 86400
    started_at = utc_now_iso()
    run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"

    src_adapter = adapter or CodexAdapter(
        codex_bin=cfg.codex_bin,
        codex_home=cfg.codex_home,
        source_kinds=cfg.sync.source_kinds,
        use_state_db_only=cfg.sync.use_state_db_only,
        current_account_only=cfg.sync.current_account_only,
    )

    lock_path = Path(cfg.state_dir) / "sync-auto.lock"
    counts: dict[str, int] = {
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "revoked": 0,
        "skipped_active": 0,
        "quarantined": 0,
        "diverged": 0,
        "failed": 0,
    }
    if dry_run:
        counts["would_create"] = 0
        counts["would_update"] = 0
        counts["would_unchanged"] = 0

    quarantined: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    truncated_projects: list[str] = []

    with _exclusive_lock(lock_path):
        for pkey, cwds in sorted(target_projects.items()):
            candidates, truncated = src_adapter.list_candidates(cwds, since_unix=since_unix)
            if truncated:
                truncated_projects.append(pkey)
            for cand in candidates:
                if (
                    cand.updated_at is not None
                    and cfg.sync.min_idle_seconds > 0
                    and (now_ts - cand.updated_at) < cfg.sync.min_idle_seconds
                ):
                    counts["skipped_active"] += 1
                    continue
                try:
                    snap = src_adapter.read_conversation(
                        source_id=cfg.source_id,
                        project_key=pkey,
                        allowed_cwds=cwds,
                        thread_id=cand.thread_id,
                    )
                except ThreadUnstableError:
                    counts["skipped_active"] += 1
                    continue
                except (CodexScopeError, CodexProtocolError) as exc:
                    counts["failed"] += 1
                    errors.append({"thread_id": cand.thread_id, "project_key": pkey, "error": str(exc)})
                    continue

                if not snap.messages:
                    continue

                processed_snap, findings = apply_secret_policy(snap, mode=cfg.sync.on_secret)
                if findings and cfg.sync.on_secret == "quarantine":
                    counts["quarantined"] += 1
                    quarantined.append(
                        {
                            "conversation_id": snap.conversation_id,
                            "native_thread_id": snap.native_thread_id,
                            "project_key": pkey,
                            "rules": sorted({f.rule for f in findings}),
                        }
                    )
                    continue

                if dry_run:
                    cid = processed_snap.conversation_id
                    new_hash = compute_content_hash(processed_snap)
                    try:
                        manifest, _ = obs.read_manifest(cid)
                        if manifest.get("status") == "revoked":
                            counts["revoked"] += 1
                        elif manifest.get("current_hash") == new_hash:
                            counts["would_unchanged"] += 1
                        else:
                            counts["would_update"] += 1
                    except StorageNotFoundError:
                        counts["would_create"] += 1
                    continue

                try:
                    res = obs.sync_snapshot(processed_snap, batch_id=run_id)
                    counts[res.outcome] = counts.get(res.outcome, 0) + 1
                except HistoryDivergedError as exc:
                    counts["diverged"] += 1
                    errors.append({"thread_id": cand.thread_id, "project_key": pkey, "error": str(exc)})
                except Exception as exc:
                    counts["failed"] += 1
                    errors.append({"thread_id": cand.thread_id, "project_key": pkey, "error": str(exc)})

        finished_at = utc_now_iso()
        receipt = {
            "schema_version": 1,
            "run_id": run_id,
            "platform": "codex",
            "source_id": cfg.source_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "dry_run": dry_run,
            "counts": counts,
            "quarantined": quarantined,
            "truncated_projects": truncated_projects,
            "errors": errors,
        }

        run_receipt_key: str | None = None
        if not dry_run:
            run_receipt_key = obs.write_run_receipt(receipt)
            if sync_local_index:
                receipt["index_sync"] = sync_index(Path(cfg.index_db_path), obs, project_key=project_key)

    if run_receipt_key is not None:
        receipt["run_receipt_key"] = run_receipt_key
    return receipt


def render_launchd_plist(
    *,
    executable: str,
    config_path: Path,
    state_dir: Path,
    interval_minutes: int = 15,
    with_index: bool = False,
) -> str:
    logs_dir = state_dir / "logs"
    args = [executable, "--config", str(config_path), "sync-auto"]
    if with_index:
        args.append("--with-index")
    arg_lines = "\n".join(f"        <string>{xml_escape(a)}</string>" for a in args)
    interval_seconds = max(60, int(interval_minutes) * 60)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
{arg_lines}
    </array>
    <key>StartInterval</key>
    <integer>{interval_seconds}</integer>
    <key>RunAtLoad</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{xml_escape(str(logs_dir / "sync-auto.out.log"))}</string>
    <key>StandardErrorPath</key>
    <string>{xml_escape(str(logs_dir / "sync-auto.err.log"))}</string>
</dict>
</plist>
"""


def render_systemd_units(
    *,
    executable: str,
    config_path: Path,
    interval_minutes: int = 15,
    with_index: bool = False,
) -> tuple[str, str]:
    exec_cmd = f'"{executable}" --config "{config_path}" sync-auto'
    if with_index:
        exec_cmd += " --with-index"
    service = (
        "[Unit]\n"
        "Description=agent-chat-sync periodic Codex chat upload\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_cmd}\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Run agent-chat-sync periodically\n\n"
        "[Timer]\n"
        "OnBootSec=2m\n"
        f"OnUnitActiveSec={max(1, int(interval_minutes))}m\n"
        "Persistent=true\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer


def _default_schedule_dir(platform_name: str) -> Path:
    if platform_name == "darwin":
        return Path.home() / "Library" / "LaunchAgents"
    return Path.home() / ".config" / "systemd" / "user"


def install_schedule(
    *,
    config_path: Path,
    state_dir: Path,
    interval_minutes: int = 15,
    with_index: bool = False,
    platform_override: str | None = None,
    target_dir: Path | None = None,
    executable: str | None = None,
    load_service: bool = True,
) -> dict[str, Any]:
    plat = platform_override or sys.platform
    exe = executable or shutil.which("agent-chat-sync") or sys.executable
    dest_dir = target_dir or _default_schedule_dir(plat)
    dest_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = state_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    if plat == "darwin":
        plist_path = dest_dir / f"{LAUNCHD_LABEL}.plist"
        plist_path.write_text(
            render_launchd_plist(
                executable=exe,
                config_path=config_path,
                state_dir=state_dir,
                interval_minutes=interval_minutes,
                with_index=with_index,
            ),
            encoding="utf-8",
        )
        if load_service:
            uid = os.getuid()
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(plist_path)], check=False, capture_output=True)
            subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], check=True, capture_output=True)
        return {"platform": plat, "unit_path": str(plist_path), "interval_minutes": interval_minutes}

    service_text, timer_text = render_systemd_units(
        executable=exe,
        config_path=config_path,
        interval_minutes=interval_minutes,
        with_index=with_index,
    )
    service_path = dest_dir / f"{SYSTEMD_UNIT}.service"
    timer_path = dest_dir / f"{SYSTEMD_UNIT}.timer"
    service_path.write_text(service_text, encoding="utf-8")
    timer_path.write_text(timer_text, encoding="utf-8")
    if load_service:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", f"{SYSTEMD_UNIT}.timer"], check=True, capture_output=True)
    return {"platform": plat, "unit_path": str(timer_path), "service_path": str(service_path), "interval_minutes": interval_minutes}


def schedule_status(*, platform_override: str | None = None, target_dir: Path | None = None) -> dict[str, Any]:
    plat = platform_override or sys.platform
    dest_dir = target_dir or _default_schedule_dir(plat)
    if plat == "darwin":
        plist_path = dest_dir / f"{LAUNCHD_LABEL}.plist"
        return {"platform": plat, "installed": plist_path.exists(), "unit_path": str(plist_path)}
    timer_path = dest_dir / f"{SYSTEMD_UNIT}.timer"
    return {"platform": plat, "installed": timer_path.exists(), "unit_path": str(timer_path)}


def uninstall_schedule(
    *,
    platform_override: str | None = None,
    target_dir: Path | None = None,
    unload_service: bool = True,
) -> dict[str, Any]:
    plat = platform_override or sys.platform
    dest_dir = target_dir or _default_schedule_dir(plat)
    if plat == "darwin":
        plist_path = dest_dir / f"{LAUNCHD_LABEL}.plist"
        if unload_service and plist_path.exists():
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist_path)], check=False, capture_output=True)
        if plist_path.exists():
            plist_path.unlink()
        return {"platform": plat, "removed": True, "unit_path": str(plist_path)}

    service_path = dest_dir / f"{SYSTEMD_UNIT}.service"
    timer_path = dest_dir / f"{SYSTEMD_UNIT}.timer"
    if unload_service:
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{SYSTEMD_UNIT}.timer"], check=False, capture_output=True)
    for p in (timer_path, service_path):
        if p.exists():
            p.unlink()
    return {"platform": plat, "removed": True, "unit_path": str(timer_path)}
