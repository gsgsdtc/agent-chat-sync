from __future__ import annotations

import json
import os
import re
import sys
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


class ConfigError(RuntimeError):
    """Raised when configuration is missing, invalid, or unsafe."""


_PROJECT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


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


@dataclass(frozen=True)
class SyncSettings:
    lookback_days: int = 7
    min_idle_seconds: int = 120
    on_secret: str = "quarantine"
    on_diverged: str = "skip"
    use_state_db_only: bool = True
    current_account_only: bool = False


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


def _render_toml(cfg: AppConfig) -> str:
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
    overwrite: bool = False,
) -> AppConfig:
    target = path or default_config_path()
    if target.exists() and not overwrite:
        return load_config(target)
    if on_secret not in {"quarantine", "redact"}:
        raise ConfigError(f"Unsupported on_secret policy: {on_secret}")
    cfg = AppConfig(
        source_id=source_id or str(uuid.uuid4()),
        codex_bin=codex_bin,
        codex_home=codex_home,
        sync=SyncSettings(on_secret=on_secret),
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
