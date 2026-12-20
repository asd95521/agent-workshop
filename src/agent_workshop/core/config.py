"""Layered configuration loader for agent-workshop."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]


APP_DIR_NAME = "agent-workshop"
PROJECT_CONFIG_FILENAME = ".agent-workshop.toml"
ALLOWED_SANDBOXES = frozenset({"workspace-write", "read-only"})
_MODULE_NAMES = ("collab", "memory", "roles", "jobs")


class ConfigError(ValueError):
    """Raised when configuration loading or validation fails."""


@dataclass(frozen=True)
class ModulesConfig:
    collab: bool = True
    memory: bool = True
    roles: bool = True
    jobs: bool = True


@dataclass(frozen=True)
class CollabConfig:
    default_backend: str = "codex"
    default_sandbox: str = "workspace-write"
    default_model: str | None = None
    default_effort: str | None = None
    timeout_sec: int = 600
    strip_proxy_env: bool = True
    extra_args: tuple[str, ...] = ()
    backends: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class MemoryConfig:
    root: Path | None = None
    max_index_lines: int = 80
    max_card_lines: int = 250
    max_file_bytes: int = 65536
    allow_delete_sync: bool = False


@dataclass(frozen=True)
class SecretGuardConfig:
    fail_closed: bool = True
    extra_patterns: tuple[str, ...] = ()
    extra_blocked_filenames: tuple[str, ...] = ()
    ignore_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class RolesConfig:
    trusted_auto_activation_projects: tuple[str, ...] = ()
    skill_link_target: Path | None = None


@dataclass(frozen=True)
class AppConfig:
    state_dir: Path
    collab: CollabConfig = field(default_factory=CollabConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    secret_guard: SecretGuardConfig = field(default_factory=SecretGuardConfig)
    loaded_files: tuple[Path, ...] = ()
    modules: ModulesConfig = field(default_factory=ModulesConfig)
    roles: RolesConfig = field(default_factory=RolesConfig)


def default_user_config_path(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
) -> Path:
    """Return the default per-user config file path for the current platform."""
    env_map = os.environ if env is None else env
    os_name = os.name if platform_name is None else platform_name

    if os_name == "nt":
        base = env_map.get("APPDATA")
        if base:
            return Path(base) / APP_DIR_NAME / "config.toml"
        return Path.home() / "AppData" / "Roaming" / APP_DIR_NAME / "config.toml"

    xdg_config = env_map.get("XDG_CONFIG_HOME")
    if xdg_config:
        return Path(xdg_config) / APP_DIR_NAME / "config.toml"
    return Path.home() / ".config" / APP_DIR_NAME / "config.toml"


def default_state_dir(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
) -> Path:
    """Return the default runtime state directory for the current platform."""
    env_map = os.environ if env is None else env
    os_name = os.name if platform_name is None else platform_name

    if os_name == "nt":
        base = env_map.get("LOCALAPPDATA")
        if base:
            return Path(base) / APP_DIR_NAME
        return Path.home() / "AppData" / "Local" / APP_DIR_NAME

    xdg_state = env_map.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state) / APP_DIR_NAME
    return Path.home() / ".local" / "state" / APP_DIR_NAME


def _read_toml_file(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Failed to read config file {path}: {exc}") from exc

    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError(f"Config root must be a table in {path}.")
    if "modules" in data:
        _parse_module_values(data)
    if "state_dir" in data:
        # Anchor relative paths before merging loses the declaring file's location.
        state_dir = Path(_require_str(data["state_dir"], "state_dir")).expanduser()
        data["state_dir"] = str(path.parent / state_dir)
    return data


def _merge_dict(base: dict[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _merge_dict(dict(merged[key]), value)
        else:
            merged[key] = value
    return merged


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Config field '{name}' must be a non-empty string.")
    return value.strip()


def _require_optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"Config field '{name}' must be a string or null.")
    stripped = value.strip()
    return stripped or None


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"Config field '{name}' must be a positive integer.")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"Config field '{name}' must be a boolean.")
    return value


def _require_str_tuple(value: Any, name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ConfigError(f"Config field '{name}' must be a list of strings.")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ConfigError(f"All items in '{name}' must be strings.")
        items.append(item)
    return tuple(items)


def _require_table(data: Mapping[str, Any], section: str) -> Mapping[str, Any]:
    raw = data.get(section, {})
    if not isinstance(raw, Mapping):
        raise ConfigError(f"Config section '[{section}]' must be a table.")
    return raw


def _merge_config(base: dict[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Additional scan rules accumulate across layers, even if a layer supplies []."""
    merged = _merge_dict(base, patch)
    additions = _require_table(patch, "secret_guard")
    for key in ("extra_patterns", "extra_blocked_filenames"):
        if key in additions:
            name = f"secret_guard.{key}"
            existing = _require_str_tuple(_require_table(base, "secret_guard").get(key, ()), name)
            extra = _require_str_tuple(additions[key], name)
            merged["secret_guard"] = {
                **merged["secret_guard"], key: tuple(dict.fromkeys(existing + extra)),
            }
    return merged


def is_local_absolute_path(value: str) -> bool:
    """Reject network, device and traversal forms before any filesystem access."""
    path = Path(value)
    portable = value.replace("\\", "/")
    return (
        path.is_absolute() and not portable.startswith("//") and "\x00" not in value
        and ".." not in portable.split("/") and ":" not in value[len(path.drive):]
    )


def _skill_link_target(value: Any) -> Path | None:
    if value is None:
        return None
    if not isinstance(value, str) or not is_local_absolute_path(value) or Path(value).parent == Path(value):
        raise ConfigError("roles.skill_link_target must be a local absolute directory below a drive root.")
    # Do not resolve here: the health check verifies every component before use.
    return Path(value)


def _trusted_projects(value: Any) -> tuple[str, ...]:
    name = "roles.trusted_auto_activation_projects"
    projects: dict[Path, None] = {}
    for item in _require_str_tuple(value, name):
        if not is_local_absolute_path(item):
            raise ConfigError(f"Items in '{name}' must be local absolute paths without '..'.")
        try:
            path = Path(item).expanduser().resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ConfigError(f"Could not resolve a path in '{name}'.") from exc
        if not is_local_absolute_path(str(path)):
            raise ConfigError(f"Paths in '{name}' must resolve to local absolute paths.")
        projects[path] = None
    return tuple(map(str, projects))


def _parse_module_values(data: Mapping[str, Any]) -> dict[str, bool]:
    switches = {}
    for name, value in _require_table(data, "modules").items():
        if name not in _MODULE_NAMES:
            raise ConfigError(f"Unknown config field 'modules.{name}'.")
        switches[name] = _require_bool(value, f"modules.{name}")
    return switches


def _apply_env_overrides(data: dict[str, Any], env_map: Mapping[str, str]) -> dict[str, Any]:
    updated = _merge_dict(data, {})
    collab = dict(_require_table(updated, "collab"))
    memory = dict(_require_table(updated, "memory"))

    if state_dir := env_map.get("AGENT_WORKSHOP_STATE_DIR", "").strip():
        updated["state_dir"] = state_dir
    if backend := env_map.get("AGENT_WORKSHOP_DEFAULT_BACKEND", "").strip():
        collab["default_backend"] = backend
    if sandbox := env_map.get("AGENT_WORKSHOP_DEFAULT_SANDBOX", "").strip():
        collab["default_sandbox"] = sandbox
    if model := env_map.get("AGENT_WORKSHOP_DEFAULT_MODEL", "").strip():
        collab["default_model"] = model
    if effort := env_map.get("AGENT_WORKSHOP_DEFAULT_EFFORT", "").strip():
        collab["default_effort"] = effort
    if timeout_raw := env_map.get("AGENT_WORKSHOP_TIMEOUT_SEC", "").strip():
        try:
            collab["timeout_sec"] = int(timeout_raw)
        except ValueError as exc:
            raise ConfigError(
                f"AGENT_WORKSHOP_TIMEOUT_SEC must be an integer, got {timeout_raw!r}."
            ) from exc
    if mem_root := env_map.get("AGENT_WORKSHOP_MEMORY_ROOT", "").strip():
        memory["root"] = mem_root

    modules = dict(_require_table(updated, "modules"))
    for name in _MODULE_NAMES:
        env_key = f"AGENT_WORKSHOP_MODULE_{name.upper()}"
        value = env_map.get(env_key, "").strip().lower()
        if not value:
            continue
        if value in ("1", "true", "yes", "on"):
            modules[name] = True
        elif value in ("0", "false", "no", "off"):
            modules[name] = False
        else:
            raise ConfigError(f"{env_key} must be a boolean (1/0, true/false, yes/no, or on/off).")

    updated["collab"] = collab
    updated["memory"] = memory
    updated["modules"] = modules
    return updated


def load_config(
    *,
    project_root: Path | None = None,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> AppConfig:
    """Load configuration with precedence: CLI/overrides > env > project > user > defaults."""
    env_map = os.environ if env is None else env
    loaded_files: list[Path] = []
    merged: dict[str, Any] = {}

    # 1. User global config (or explicit config path / AGENT_WORKSHOP_CONFIG)
    explicit_env_cfg = env_map.get("AGENT_WORKSHOP_CONFIG", "").strip()
    if config_path is not None:
        resolved_user_cfg = Path(config_path)
        if not resolved_user_cfg.is_file():
            raise ConfigError(f"Explicit config file not found: {resolved_user_cfg}")
        merged = _merge_dict(merged, _read_toml_file(resolved_user_cfg))
        loaded_files.append(resolved_user_cfg)
    elif explicit_env_cfg:
        resolved_user_cfg = Path(explicit_env_cfg)
        if not resolved_user_cfg.is_file():
            raise ConfigError(
                f"Config file from AGENT_WORKSHOP_CONFIG not found: {resolved_user_cfg}"
            )
        merged = _merge_dict(merged, _read_toml_file(resolved_user_cfg))
        loaded_files.append(resolved_user_cfg)
    else:
        default_cfg = default_user_config_path(env_map)
        if default_cfg.is_file():
            merged = _merge_dict(merged, _read_toml_file(default_cfg))
            loaded_files.append(default_cfg)

    # 2. Project config cannot supply worker commands, bypass scans, or enable modules.
    if project_root is not None:
        proj_cfg = Path(project_root) / PROJECT_CONFIG_FILENAME
        if proj_cfg.is_file():
            project = _read_toml_file(proj_cfg)
            for section, key in (
                ("collab", "backends"),
                ("collab", "extra_args"),
                ("secret_guard", "ignore_paths"),
                ("roles", "trusted_auto_activation_projects"),
                ("roles", "skill_link_target"),
            ):
                if key in _require_table(project, section):
                    raise ConfigError(
                        f"Security-sensitive field '{section}.{key}' cannot be set "
                        f"by project config {proj_cfg}."
                    )
            if "modules" in project:
                project["modules"] = {
                    name: False for name, enabled in project["modules"].items() if not enabled
                }
            merged = _merge_config(merged, project)
            loaded_files.append(proj_cfg)

    # 3. Environment variables
    merged = _apply_env_overrides(merged, env_map)

    # 4. Programmatic / CLI overrides
    if overrides:
        merged = _merge_config(merged, overrides)

    # Parse and validate sections
    raw_state_dir = merged.get("state_dir")
    if raw_state_dir is None:
        state_dir = default_state_dir(env_map)
    else:
        state_dir = Path(_require_str(raw_state_dir, "state_dir")).expanduser().resolve()

    collab_tbl = _require_table(merged, "collab")
    sandbox = _require_str(
        collab_tbl.get("default_sandbox", CollabConfig.default_sandbox),
        "collab.default_sandbox",
    )
    if sandbox not in ALLOWED_SANDBOXES:
        allowed = ", ".join(sorted(ALLOWED_SANDBOXES))
        raise ConfigError(
            f"Unsupported sandbox mode {sandbox!r}; allowed values: {allowed}."
        )

    raw_backends = collab_tbl.get("backends", {})
    if not isinstance(raw_backends, Mapping):
        raise ConfigError("Config section '[collab.backends]' must be a table.")
    backends: dict[str, dict[str, Any]] = {}
    for backend_name, backend_cfg in raw_backends.items():
        if not isinstance(backend_name, str) or not backend_name.strip():
            raise ConfigError("Backend names in '[collab.backends]' must be non-empty strings.")
        if backend_name.strip() in backends:
            raise ConfigError("Duplicate backend name in '[collab.backends]'.")
        if not isinstance(backend_cfg, Mapping):
            raise ConfigError(f"Config section '[collab.backends.{backend_name}]' must be a table.")
        backends[backend_name.strip()] = dict(backend_cfg)

    collab = CollabConfig(
        default_backend=_require_str(
            collab_tbl.get("default_backend", CollabConfig.default_backend),
            "collab.default_backend",
        ),
        default_sandbox=sandbox,
        default_model=_require_optional_str(
            collab_tbl.get("default_model", CollabConfig.default_model),
            "collab.default_model",
        ),
        default_effort=_require_optional_str(
            collab_tbl.get("default_effort", CollabConfig.default_effort),
            "collab.default_effort",
        ),
        timeout_sec=_require_positive_int(
            collab_tbl.get("timeout_sec", CollabConfig.timeout_sec),
            "collab.timeout_sec",
        ),
        strip_proxy_env=_require_bool(
            collab_tbl.get("strip_proxy_env", CollabConfig.strip_proxy_env),
            "collab.strip_proxy_env",
        ),
        extra_args=_require_str_tuple(
            collab_tbl.get("extra_args", ()),
            "collab.extra_args",
        ),
        backends=backends,
    )

    mem_tbl = _require_table(merged, "memory")
    mem_root_raw = _require_optional_str(mem_tbl.get("root"), "memory.root")
    memory = MemoryConfig(
        root=Path(mem_root_raw).expanduser() if mem_root_raw is not None else None,
        max_index_lines=_require_positive_int(
            mem_tbl.get("max_index_lines", MemoryConfig.max_index_lines),
            "memory.max_index_lines",
        ),
        max_card_lines=_require_positive_int(
            mem_tbl.get("max_card_lines", MemoryConfig.max_card_lines),
            "memory.max_card_lines",
        ),
        max_file_bytes=_require_positive_int(
            mem_tbl.get("max_file_bytes", MemoryConfig.max_file_bytes),
            "memory.max_file_bytes",
        ),
        allow_delete_sync=_require_bool(
            mem_tbl.get("allow_delete_sync", MemoryConfig.allow_delete_sync),
            "memory.allow_delete_sync",
        ),
    )

    sg_tbl = _require_table(merged, "secret_guard")
    secret_guard = SecretGuardConfig(
        fail_closed=_require_bool(
            sg_tbl.get("fail_closed", SecretGuardConfig.fail_closed),
            "secret_guard.fail_closed",
        ),
        extra_patterns=_require_str_tuple(
            sg_tbl.get("extra_patterns", ()),
            "secret_guard.extra_patterns",
        ),
        extra_blocked_filenames=_require_str_tuple(
            sg_tbl.get("extra_blocked_filenames", ()),
            "secret_guard.extra_blocked_filenames",
        ),
        ignore_paths=_require_str_tuple(
            sg_tbl.get("ignore_paths", ()),
            "secret_guard.ignore_paths",
        ),
    )

    return AppConfig(
        state_dir=state_dir,
        collab=collab,
        memory=memory,
        secret_guard=secret_guard,
        loaded_files=tuple(loaded_files),
        modules=ModulesConfig(**_parse_module_values(merged)),
        roles=RolesConfig(
            skill_link_target=_skill_link_target(_require_table(merged, "roles").get("skill_link_target")),
            trusted_auto_activation_projects=_trusted_projects(
                _require_table(merged, "roles").get("trusted_auto_activation_projects", ())
            ),
        ),
    )
