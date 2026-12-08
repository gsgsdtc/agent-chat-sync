from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping


class ConfigError(RuntimeError):
    """Raised when configuration is missing, invalid, or unsafe."""


_PROJECT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_VALID_SOURCE_KINDS = ("cli", "vscode")
DEFAULT_SOURCE_KINDS = ["cli", "vscode"]


def default_config_path() -> Path:
    env_path = os.environ.get("AGENT_CHAT_SYNC_CONFIG")
    if env_path:
        return Path(os.path.expanduser(env_path))
    return Path.home() / ".config" / "personal-assistant" / "codex-chat.toml"


def default_data_dir() -> Path:
    env_dir = os.environ.get("AGENT_CHAT_SYNC_DATA_DIR")
    if env_dir:
        return Path(os.path.expanduser(env_dir))
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "personal-assistant" / "codex-chat"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(os.path.expanduser(xdg)) if xdg else (Path.home() / ".local" / "share")
    return base / "personal-assistant" / "codex-chat"


def discover_codex_binaries() -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    probes: list[tuple[str | None, str]] = [
        (shutil.which("codex"), "Codex CLI (PATH)"),
        ("/opt/homebrew/bin/codex", "Codex CLI (Homebrew)"),
        ("/Applications/Codex.app/Contents/Resources/codex", "Codex 桌面版内置"),
        (
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            "ChatGPT 桌面版内置 Codex",
        ),
    ]
    for path, label in probes:
        if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
            continue
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        ver = ""
        try:
            res = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=3, check=False)
            if res.returncode == 0 and res.stdout.strip():
                ver = f" · {res.stdout.strip()}"
        except Exception:
            pass
        candidates.append((path, f"{label}{ver}"))
    return candidates


def discover_mc_aliases(mc_config_path: Path | None = None) -> list[tuple[str, str]]:
    mc_path = mc_config_path or (Path.home() / ".mc" / "config.json")
    if not mc_path.exists():
        return []
    try:
        data = json.loads(mc_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    aliases = data.get("aliases") or {}
    out: list[tuple[str, str]] = []
    for name, entry in sorted(aliases.items()):
        if isinstance(entry, dict) and entry.get("accessKey") and entry.get("secretKey"):
            out.append((str(name), str(entry.get("url", ""))))
    return out


@dataclass(frozen=True)
class SyncSettings:
    lookback_days: int = 7
    min_idle_seconds: int = 120
    on_secret: str = "quarantine"
    on_diverged: str = "skip"
    use_state_db_only: bool = True
    current_account_only: bool = False
    source_kinds: list[str] = field(default_factory=lambda: list(DEFAULT_SOURCE_KINDS))


@dataclass(frozen=True)
class ObsSettings:
    endpoint: str = "http://192.168.50.16:9000"
    bucket: str = "personal-assistant-chats"
    prefix: str = "codex/v1/"
    region: str = "us-east-1"
    mc_alias: str = "pa-gh"
    credentials_env: str = ""


@dataclass(frozen=True)
class ResolvedObsCredentials:
    endpoint: str
    bucket: str
    prefix: str
    region: str
    access_key: str
    secret_key: str


@dataclass(frozen=True)
class AppConfig:
    source_id: str
    codex_bin: str = "/opt/homebrew/bin/codex"
    codex_home: str = "~/.codex"
    projects: dict[str, list[str]] = field(default_factory=dict)
    sync: SyncSettings = field(default_factory=SyncSettings)
    obs: ObsSettings = field(default_factory=ObsSettings)
    index_db_path: str = field(default_factory=lambda: str(default_data_dir() / "index.sqlite"))
    state_dir: str = field(default_factory=lambda: str(default_data_dir()))


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_bool(value: bool) -> str:
    return "true" if value else "false"


def _normalize_prefix(prefix: str) -> str:
    cleaned = prefix.lstrip("/")
    if cleaned and not cleaned.endswith("/"):
        cleaned += "/"
    return cleaned


def _normalize_source_kinds(kinds: list[str] | None) -> list[str]:
    items = list(DEFAULT_SOURCE_KINDS) if kinds is None else [str(k).strip() for k in kinds if str(k).strip()]
    if not items:
        raise ConfigError("sync.source_kinds cannot be empty")
    for k in items:
        if k not in _VALID_SOURCE_KINDS:
            raise ConfigError(f"Unsupported source kind: {k}")
    return list(dict.fromkeys(items))


def _render_toml(cfg: AppConfig) -> str:
    sk_list = ", ".join(_toml_str(k) for k in cfg.sync.source_kinds)
    lines: list[str] = [
        f"source_id = {_toml_str(cfg.source_id)}",
        f"codex_bin = {_toml_str(cfg.codex_bin)}",
        f"codex_home = {_toml_str(cfg.codex_home)}",
        f"index_db_path = {_toml_str(cfg.index_db_path)}",
        f"state_dir = {_toml_str(cfg.state_dir)}",
        "",
        "[sync]",
        f"lookback_days = {cfg.sync.lookback_days}",
        f"min_idle_seconds = {cfg.sync.min_idle_seconds}",
        f"on_secret = {_toml_str(cfg.sync.on_secret)}",
        f"on_diverged = {_toml_str(cfg.sync.on_diverged)}",
        f"use_state_db_only = {_toml_bool(cfg.sync.use_state_db_only)}",
        f"current_account_only = {_toml_bool(cfg.sync.current_account_only)}",
        f"source_kinds = [{sk_list}]",
        "",
        "[obs]",
        f"endpoint = {_toml_str(cfg.obs.endpoint)}",
        f"bucket = {_toml_str(cfg.obs.bucket)}",
        f"prefix = {_toml_str(_normalize_prefix(cfg.obs.prefix))}",
        f"region = {_toml_str(cfg.obs.region)}",
        f"mc_alias = {_toml_str(cfg.obs.mc_alias)}",
        f"credentials_env = {_toml_str(cfg.obs.credentials_env)}",
        "",
    ]
    for key in sorted(cfg.projects):
        cwds = ", ".join(_toml_str(p) for p in cfg.projects[key])
        lines.extend([f"[projects.{key}]", f"cwds = [{cwds}]", ""])
    return "\n".join(lines)


def _write_private_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def init_config(
    path: Path | None = None,
    *,
    source_id: str | None = None,
    codex_bin: str = "/opt/homebrew/bin/codex",
    codex_home: str = "~/.codex",
    obs_endpoint: str = "http://192.168.50.16:9000",
    obs_bucket: str = "personal-assistant-chats",
    obs_prefix: str = "codex/v1/",
    mc_alias: str = "pa-gh",
    credentials_env: str = "",
    on_secret: str = "quarantine",
    lookback_days: int = 7,
    min_idle_seconds: int = 120,
    source_kinds: list[str] | None = None,
    projects: dict[str, list[str]] | None = None,
    overwrite: bool = False,
) -> AppConfig:
    target = path or default_config_path()
    if target.exists() and not overwrite:
        return load_config(target)
    if on_secret not in {"quarantine", "redact"}:
        raise ConfigError(f"Unsupported on_secret policy: {on_secret}")
    normalized_kinds = _normalize_source_kinds(source_kinds)
    cfg = AppConfig(
        source_id=source_id or str(uuid.uuid4()),
        codex_bin=codex_bin,
        codex_home=codex_home,
        projects=projects or {},
        sync=SyncSettings(
            lookback_days=lookback_days,
            min_idle_seconds=min_idle_seconds,
            on_secret=on_secret,
            source_kinds=normalized_kinds,
        ),
        obs=ObsSettings(
            endpoint=obs_endpoint,
            bucket=obs_bucket,
            prefix=_normalize_prefix(obs_prefix),
            mc_alias=mc_alias,
            credentials_env=credentials_env,
        ),
    )
    _write_private_file(target, _render_toml(cfg))
    return cfg


def load_config(path: Path | None = None) -> AppConfig:
    target = path or default_config_path()
    if not target.exists():
        raise ConfigError(f"Config file not found: {target}")
    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to read config {target}: {exc}") from exc

    source_id = str(raw.get("source_id", "")).strip()
    if not source_id:
        raise ConfigError("Config missing required source_id")

    sync_raw = raw.get("sync") or {}
    on_secret = str(sync_raw.get("on_secret", "quarantine"))
    if on_secret not in {"quarantine", "redact"}:
        raise ConfigError(f"Invalid sync.on_secret: {on_secret}")
    on_diverged = str(sync_raw.get("on_diverged", "skip"))
    if on_diverged not in {"skip", "fail"}:
        raise ConfigError(f"Invalid sync.on_diverged: {on_diverged}")
    lookback_days = int(sync_raw.get("lookback_days", 7))
    if lookback_days < 1 or lookback_days > 365:
        raise ConfigError("sync.lookback_days must be between 1 and 365")
    min_idle_seconds = int(sync_raw.get("min_idle_seconds", 120))
    if min_idle_seconds < 0:
        raise ConfigError("sync.min_idle_seconds must be >= 0")
    raw_kinds = sync_raw.get("source_kinds")
    source_kinds = _normalize_source_kinds(raw_kinds if isinstance(raw_kinds, list) else None)

    obs_raw = raw.get("obs") or {}
    projects_raw = raw.get("projects") or {}
    projects: dict[str, list[str]] = {}
    for key, section in projects_raw.items():
        if not _PROJECT_KEY_RE.match(key):
            raise ConfigError(f"Invalid project key: {key}")
        cwds = section.get("cwds") if isinstance(section, dict) else None
        if not isinstance(cwds, list) or not cwds:
            raise ConfigError(f"Project {key} must define a non-empty cwds list")
        normalized = []
        for cwd in cwds:
            expanded = os.path.expanduser(str(cwd))
            normalized.append(os.path.realpath(expanded))
        projects[key] = list(dict.fromkeys(normalized))

    return AppConfig(
        source_id=source_id,
        codex_bin=os.path.expanduser(str(raw.get("codex_bin", "/opt/homebrew/bin/codex"))),
        codex_home=os.path.expanduser(str(raw.get("codex_home", "~/.codex"))),
        projects=projects,
        sync=SyncSettings(
            lookback_days=lookback_days,
            min_idle_seconds=min_idle_seconds,
            on_secret=on_secret,
            on_diverged=on_diverged,
            use_state_db_only=bool(sync_raw.get("use_state_db_only", True)),
            current_account_only=bool(sync_raw.get("current_account_only", False)),
            source_kinds=source_kinds,
        ),
        obs=ObsSettings(
            endpoint=str(obs_raw.get("endpoint", "http://192.168.50.16:9000")),
            bucket=str(obs_raw.get("bucket", "personal-assistant-chats")),
            prefix=_normalize_prefix(str(obs_raw.get("prefix", "codex/v1/"))),
            region=str(obs_raw.get("region", "us-east-1")),
            mc_alias=str(obs_raw.get("mc_alias", "pa-gh")),
            credentials_env=str(obs_raw.get("credentials_env", "")),
        ),
        index_db_path=os.path.expanduser(str(raw.get("index_db_path", str(default_data_dir() / "index.sqlite")))),
        state_dir=os.path.expanduser(str(raw.get("state_dir", str(default_data_dir())))),
    )


def add_project(path: Path | None, project_key: str, cwd: str) -> AppConfig:
    if not _PROJECT_KEY_RE.match(project_key):
        raise ConfigError(f"Invalid project key: {project_key}")
    expanded = os.path.expanduser(cwd)
    if not os.path.isdir(expanded):
        raise ConfigError(f"Project directory does not exist: {cwd}")
    canonical = os.path.realpath(expanded)
    target = path or default_config_path()
    cfg = load_config(target)
    projects = dict(cfg.projects)
    existing = list(projects.get(project_key, []))
    if canonical not in existing:
        existing.append(canonical)
    projects[project_key] = existing
    updated = AppConfig(
        source_id=cfg.source_id,
        codex_bin=cfg.codex_bin,
        codex_home=cfg.codex_home,
        projects=projects,
        sync=cfg.sync,
        obs=cfg.obs,
        index_db_path=cfg.index_db_path,
        state_dir=cfg.state_dir,
    )
    _write_private_file(target, _render_toml(updated))
    return updated


def run_init_wizard(
    path: Path | None = None,
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    mc_config_path: Path | None = None,
    detected_bins: list[tuple[str, str]] | None = None,
    overwrite: bool = False,
) -> AppConfig:
    target = path or default_config_path()
    existing_source_id: str | None = None
    existing_projects: dict[str, list[str]] = {}
    if target.exists():
        try:
            old = load_config(target)
            existing_source_id = old.source_id
            existing_projects = dict(old.projects)
        except ConfigError:
            pass
        if not overwrite:
            ans = input_fn(f"配置文件已存在 ({target})，是否重新向导配置并覆盖？[y/N]: ").strip().lower()
            if ans not in {"y", "yes"}:
                return load_config(target)

    output_fn("=== agent-chat-sync 初始化向导 ===")
    output_fn("提示：直接按回车可使用 [括号内] 的默认值；配置将仅保存在本机 0600 私有文件中。\n")

    # Step 1: Codex binary & CODEX_HOME
    bins = detected_bins if detected_bins is not None else discover_codex_binaries()
    default_bin = bins[0][0] if bins else "/opt/homebrew/bin/codex"
    output_fn("【第 1/5 步 · Codex 程序与数据目录】")
    output_fn("说明：采集器通过本机 Codex 的只读协议读取历史记录（支持 CLI 与桌面版共用存储）。")
    if bins:
        for idx, (bpath, blabel) in enumerate(bins, start=1):
            output_fn(f"  {idx}) {blabel}: {bpath}")
    while True:
        choice = input_fn(f"请输入序号或 Codex 可执行文件绝对路径 [{default_bin}]: ").strip()
        if not choice:
            codex_bin = default_bin
        elif choice.isdigit() and 1 <= int(choice) <= len(bins):
            codex_bin = bins[int(choice) - 1][0]
        else:
            codex_bin = os.path.expanduser(choice)
        if os.path.isfile(codex_bin) and os.access(codex_bin, os.X_OK):
            break
        output_fn(f"  ! 找不到可执行文件: {codex_bin}，请重新输入。")

    codex_home = input_fn("请输入 Codex 数据目录（CLI 与桌面版默认共用 ~/.codex）[~/.codex]: ").strip() or "~/.codex"

    # Step 2: Source kinds (CLI vs Desktop/IDE)
    output_fn("\n【第 2/5 步 · 选择要同步的会话来源】")
    output_fn("说明：Codex CLI 产生 cli 来源会话，ChatGPT/Codex 桌面版与 VS Code 插件产生 vscode 来源会话。")
    output_fn("  1) 同时收集 CLI + 桌面版/IDE (cli, vscode) [推荐]")
    output_fn("  2) 仅收集 Codex CLI (cli)")
    output_fn("  3) 仅收集桌面版/IDE (vscode)")
    while True:
        src_choice = input_fn("请选择 [1]: ").strip() or "1"
        if src_choice == "1":
            source_kinds = ["cli", "vscode"]
            break
        if src_choice == "2":
            source_kinds = ["cli"]
            break
        if src_choice == "3":
            source_kinds = ["vscode"]
            break
        output_fn("  ! 请输入 1、2 或 3。")

    # Step 3: Project allowlist
    output_fn("\n【第 3/5 步 · 登记个人项目白名单】")
    output_fn("说明：只有明确登记的项目目录才会被读取和上传，公司项目和未登记目录一律跳过。")
    projects: dict[str, list[str]] = dict(existing_projects)
    while True:
        pkey = input_fn("新增项目标识（小写字母/数字/.-_，如 personal-assistant，直接回车结束）: ").strip()
        if not pkey:
            break
        if not _PROJECT_KEY_RE.match(pkey):
            output_fn("  ! 项目标识格式无效，请只用小写字母、数字、点、下划线或短横线。")
            continue
        while True:
            raw_cwd = input_fn(f"请输入项目 '{pkey}' 的工作目录路径: ").strip()
            if not raw_cwd:
                break
            expanded_cwd = os.path.expanduser(raw_cwd)
            if os.path.isdir(expanded_cwd):
                canonical_cwd = os.path.realpath(expanded_cwd)
                cur = list(projects.get(pkey, []))
                if canonical_cwd not in cur:
                    cur.append(canonical_cwd)
                projects[pkey] = cur
                output_fn(f"  + 已登记 {pkey} -> {canonical_cwd}")
                break
            output_fn(f"  ! 目录不存在: {raw_cwd}，请重新输入。")

    # Step 4: OBS storage & credentials
    output_fn("\n【第 4/5 步 · 配置 OBS（MinIO / S3）归档目标】")
    output_fn("说明：第一步会把清洗后的对话快照上传到私有 OBS；建议与 Admin 资料库分桶或分前缀存放。")
    aliases = discover_mc_aliases(mc_config_path)
    mc_alias = ""
    credentials_env = ""
    obs_endpoint = "http://192.168.50.16:9000"
    if aliases:
        output_fn("  1) 复用本机 MinIO mc 别名（不把密钥写入本配置文件）")
        output_fn("  2) 使用独立的 0600 凭据 env 文件")
        cred_mode = input_fn("请选择凭据方式 [1]: ").strip() or "1"
    else:
        cred_mode = "2"

    if cred_mode == "1" and aliases:
        for idx, (aname, aurl) in enumerate(aliases, start=1):
            output_fn(f"    {idx}) {aname} ({aurl})")
        while True:
            ac = input_fn("请选择别名序号 [1]: ").strip() or "1"
            if ac.isdigit() and 1 <= int(ac) <= len(aliases):
                mc_alias, detected_url = aliases[int(ac) - 1]
                if detected_url:
                    obs_endpoint = detected_url
                break
            output_fn("  ! 请输入有效的别名序号。")
        obs_endpoint = input_fn(f"确认 OBS Endpoint [{obs_endpoint}]: ").strip() or obs_endpoint
    else:
        obs_endpoint = input_fn(f"请输入 OBS Endpoint [{obs_endpoint}]: ").strip() or obs_endpoint
        credentials_env = input_fn("请输入 0600 凭据 env 文件路径（留空则运行时读取环境变量）: ").strip()

    obs_bucket = (
        input_fn("请输入 OBS 桶名（测试可用 personal-assistant，正式建议独立桶）[personal-assistant-chats]: ").strip()
        or "personal-assistant-chats"
    )
    obs_prefix = input_fn("请输入 OBS 对象前缀 [codex/v1/]: ").strip() or "codex/v1/"

    # Step 5: Sync cadence & secret handling
    output_fn("\n【第 5/5 步 · 同步窗口与安全策略】")
    while True:
        raw_days = input_fn("每次扫描最近多少天内有更新的会话（1–365）[7]: ").strip() or "7"
        if raw_days.isdigit() and 1 <= int(raw_days) <= 365:
            lookback_days = int(raw_days)
            break
        output_fn("  ! 请输入 1 到 365 之间的整数。")

    while True:
        raw_idle = input_fn("会话停止更新多少秒后再采集（避开正在聊的轮次）[120]: ").strip() or "120"
        if raw_idle.isdigit():
            min_idle_seconds = int(raw_idle)
            break
        output_fn("  ! 请输入非负整数。")

    output_fn("正文命中疑似 API Key / Token / 私钥时的处理策略：")
    output_fn("  1) quarantine — 跳过该会话并告警，其他会话继续上传（推荐）")
    output_fn("  2) redact     — 自动打码脱敏后照常上传")
    while True:
        sec_choice = input_fn("请选择 [1]: ").strip() or "1"
        if sec_choice == "1":
            on_secret = "quarantine"
            break
        if sec_choice == "2":
            on_secret = "redact"
            break
        output_fn("  ! 请输入 1 或 2。")

    cfg = init_config(
        target,
        source_id=existing_source_id,
        codex_bin=codex_bin,
        codex_home=codex_home,
        obs_endpoint=obs_endpoint,
        obs_bucket=obs_bucket,
        obs_prefix=obs_prefix,
        mc_alias=mc_alias,
        credentials_env=credentials_env,
        on_secret=on_secret,
        lookback_days=lookback_days,
        min_idle_seconds=min_idle_seconds,
        source_kinds=source_kinds,
        projects=projects,
        overwrite=True,
    )
    output_fn(f"\n配置已写入: {target} (权限 0600)")
    output_fn("建议下一步先试跑预览：")
    output_fn("  agent-chat-sync sync-auto --dry-run")
    output_fn("确认无误后执行同步并建立本地索引：")
    output_fn("  agent-chat-sync sync-auto --with-index")
    return cfg


def _parse_env_file(env_path: Path) -> dict[str, str]:
    if not env_path.exists():
        raise ConfigError(f"Credentials env file not found: {env_path}")
    if env_path.is_symlink():
        raise ConfigError(f"Refusing symlink credentials file: {env_path}")
    mode = env_path.stat().st_mode
    if mode & 0o077:
        raise ConfigError(f"Credentials env file permissions too permissive (expected 0600): {env_path}")
    values: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def resolve_obs_credentials(
    obs: ObsSettings,
    *,
    mc_config_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> ResolvedObsCredentials:
    env = os.environ if environ is None else environ
    ak = env.get("AGENT_CHAT_SYNC_OBS_ACCESS_KEY") or env.get("AWS_ACCESS_KEY_ID") or ""
    sk = env.get("AGENT_CHAT_SYNC_OBS_SECRET_KEY") or env.get("AWS_SECRET_ACCESS_KEY") or ""
    endpoint = env.get("AGENT_CHAT_SYNC_OBS_ENDPOINT") or obs.endpoint

    if (not ak or not sk) and obs.credentials_env:
        env_vals = _parse_env_file(Path(os.path.expanduser(obs.credentials_env)))
        ak = ak or env_vals.get("OBS_ACCESS_KEY") or env_vals.get("AWS_ACCESS_KEY_ID") or ""
        sk = sk or env_vals.get("OBS_SECRET_KEY") or env_vals.get("AWS_SECRET_ACCESS_KEY") or ""
        endpoint = env_vals.get("OBS_ENDPOINT") or endpoint

    if (not ak or not sk) and obs.mc_alias:
        mc_path = mc_config_path or (Path.home() / ".mc" / "config.json")
        if mc_path.exists():
            try:
                mc_data = json.loads(mc_path.read_text(encoding="utf-8"))
                alias_entry = (mc_data.get("aliases") or {}).get(obs.mc_alias)
                if isinstance(alias_entry, dict):
                    ak = ak or str(alias_entry.get("accessKey", ""))
                    sk = sk or str(alias_entry.get("secretKey", ""))
                    endpoint = endpoint or str(alias_entry.get("url", ""))
            except (OSError, json.JSONDecodeError) as exc:
                raise ConfigError(f"Failed to read mc config {mc_path}: {exc}") from exc

    if not ak or not sk:
        raise ConfigError("Unable to resolve OBS credentials from env, credentials_env, or mc alias")
    if not endpoint:
        raise ConfigError("OBS endpoint is empty")

    return ResolvedObsCredentials(
        endpoint=endpoint,
        bucket=obs.bucket,
        prefix=_normalize_prefix(obs.prefix),
        region=obs.region,
        access_key=ak,
        secret_key=sk,
    )
