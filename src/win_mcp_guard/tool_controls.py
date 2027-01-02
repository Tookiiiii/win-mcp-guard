from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .config import GuardConfig


TOOL_GROUPS = {
    "file_read": ("文件读取", ("file_read", "file_list", "file_tree", "file_grep", "file_outline")),
    "file_write": ("文件修改", ("file_write", "file_edit", "file_patch", "file_delete")),
    "shell_python": ("命令与脚本", ("run_shell", "run_python")),
    "jobs": ("后台任务", ("job_start", "job_list", "job_tail", "job_stop", "job_cleanup")),
    "git_image": ("版本与图片", ("git_checkpoint", "image_view")),
    "gui": ("桌面自动化", ("gui_list", "gui_state", "gui_action")),
    "browser": ("浏览器", ("browser_open", "browser_snapshot", "browser_act", "browser_close")),
    "continuity": ("任务协作", ("task_begin", "task_report", "task_context", "console_say")),
    "system": ("系统", ("everything_search", "desktop_notify", "machine_profile")),
}
TOOL_GROUP = {name: group for group, (_, names) in TOOL_GROUPS.items() for name in names}
NATIVE_NAMES = frozenset(TOOL_GROUPS["continuity"][1] + TOOL_GROUPS["system"][1])
_MINIMAL = frozenset({
    "file_read", "file_write", "file_edit", "file_grep", "file_outline", "run_shell", "run_python",
    *TOOL_GROUPS["continuity"][1],
})
_PROFILES = {
    "full": frozenset(TOOL_GROUP),
    "minimal": _MINIMAL,
    "dev": _MINIMAL.union({"file_patch", "file_list", "file_tree", "git_checkpoint", "everything_search"},
                          TOOL_GROUPS["jobs"][1]),
}


def _has_module(name: str) -> bool:
    try:
        __import__(name)
        return True
    except Exception:
        return False


def call_name(params: Any) -> str | None:
    name = params.get("name") if isinstance(params, dict) else None
    return name if isinstance(name, str) and name.strip() and name == name.strip() else None


class ToolControls:
    def __init__(self, config: GuardConfig, *, tasks_available: bool = True):
        self._config = config.native_tools
        self.proxy = config.server.mode == "proxy"
        self._lock = threading.RLock()
        self._path = config.resolve_local_path(config.oauth.state_dir) / "tools_state.json"
        self._upstream: dict[str, dict[str, Any]] = {}
        self._missing: dict[str, str] = {}
        if sys.platform != "win32" or not _has_module("uiautomation"):
            self._missing["gui"] = "需要 Windows 和 uiautomation"
        if not _has_module("playwright"):
            self._missing["browser"] = "需要 playwright"
        if not tasks_available:
            self._missing["continuity"] = "任务服务不可用"
        self._overrides: dict[str, bool] = {}
        self._profile_override: str | None = None
        self._revision: int = 0
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("overrides"), dict):
                raise ValueError("Invalid overrides")
            self._overrides = {name: value for name, value in payload["overrides"].items()
                               if name.strip() and isinstance(value, bool)}
            profile = payload.get("profile")
            if profile is not None:
                if isinstance(profile, str) and profile in _PROFILES:
                    self._profile_override = None if profile == self._config_profile else profile
                else:
                    logging.getLogger(__name__).warning("Ignoring invalid profile in %s", self._path)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("Ignoring %s: %s", self._path, exc)

    @property
    def revision(self) -> int:
        return self._revision

    def register_upstream_tools(self, names: Iterable[str], *, schemas: Iterable[dict[str, Any]] = ()) -> None:
        catalog = {name: {} for name in names if isinstance(name, str) and name.strip()}
        for schema in schemas:
            if schema["name"] in catalog:
                catalog[schema["name"]] = schema
        with self._lock:
            self._upstream = catalog
            self._revision += 1

    def _disabled(self) -> set[str]:
        return {name.strip() for name in self._config.disabled_tools if name.strip()}

    @property
    def _config_profile(self) -> str:
        return self._config.tool_profile

    @property
    def active_profile(self) -> str:
        return self._profile_override or self._config_profile

    def set_profile(self, profile: str) -> None:
        if not isinstance(profile, str) or profile not in _PROFILES:
            raise ValueError("Expected profile: full, dev or minimal")
        with self._lock:
            self._persist(None if profile == self._config_profile else profile, {})

    def update(self, tools: dict[str, bool] | None = None, *, reset: bool = False) -> None:
        with self._lock:
            if reset is True and tools is None:
                self._persist(None, {})
            elif reset is False and isinstance(tools, dict) and tools:
                known = (NATIVE_NAMES | self._upstream.keys() | self._disabled() | self._overrides.keys()
                         if self.proxy else TOOL_GROUP.keys())
                for name, value in tools.items():
                    if not isinstance(name, str) or name not in known or not isinstance(value, bool):
                        raise ValueError("Expected a known tool name and boolean value")
                self._persist(self._profile_override, self._overrides | tools)
            else:
                raise ValueError("Expected a non-empty tools map or reset: true")

    def _persist(self, profile: str | None, overrides: dict[str, bool]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self._path.parent,
                                             delete=False, suffix=".tmp") as stream:
                temp_path = Path(stream.name)
                json.dump({"version": 1, "profile": profile, "overrides": overrides}, stream, sort_keys=True)
            for attempt in range(5):
                try:
                    os.replace(temp_path, self._path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.015 * (attempt + 1))
            self._profile_override = profile
            self._overrides = overrides
            self._revision += 1
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def available(self, name: str) -> bool:
        return name in TOOL_GROUP and TOOL_GROUP[name] not in self._missing

    def _decision(self, name: str, *, upstream: bool = False) -> tuple[bool, str]:
        if not upstream and not self.available(name):
            return False, "missing_dep"
        if name in self._overrides:
            return self._overrides[name], "ui"
        if name in self._disabled():
            return False, "config"
        if not upstream:
            config = self._config
            if ((name in NATIVE_NAMES and not config.enabled)
                    or (name == "everything_search" and not config.everything.enabled)
                    or (name == "desktop_notify" and not config.desktop_notify.enabled)
                    or (name == "machine_profile" and not config.machine_profile.enabled)
                    or (TOOL_GROUP[name] == "gui" and not config.enable_gui_tools)
                    or (TOOL_GROUP[name] == "browser" and not config.enable_browser_tools)):
                return False, "config"
            if name not in _PROFILES[self.active_profile]:
                return False, "profile"
        return True, "default"

    def is_enabled(self, name: str) -> bool:
        with self._lock:
            return self._decision(name)[0]

    def is_upstream_enabled(self, name: str) -> bool:
        with self._lock:
            return self._decision(name, upstream=True)[0]

    def filter_schemas(self, schemas: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        with self._lock:
            return [schema for schema in schemas if self._decision(schema["name"])[0]]

    def snapshot(self, all_schemas: Iterable[dict[str, Any]]) -> dict[str, Any]:
        with self._lock:
            catalog = {schema["name"]: schema for schema in all_schemas}
            groups = dict(TOOL_GROUPS)
            if self.proxy:
                groups = {key: groups[key] for key in ("continuity", "system")}
                remote = self._upstream.keys() - NATIVE_NAMES
                groups["upstream"] = ("上游工具", tuple(sorted(remote)))
            profile = self.active_profile
            profile_overridden = profile != self._config_profile
            result = []
            total = enabled_count = enabled_bytes = total_bytes = 0
            warnings = []
            for group, (label, names) in groups.items():
                items = []
                upstream = group == "upstream"
                for name in names:
                    schema = (self._upstream if upstream else catalog).get(name, {})
                    size = len(json.dumps(schema, ensure_ascii=False, separators=(",", ":")).encode()) if schema else 0
                    hints = schema.get("annotations") or {}
                    if not isinstance(hints, dict):
                        hints = {}
                    enabled, source = self._decision(name, upstream=upstream)
                    reason = self._missing.get(group, "")
                    items.append({
                        "name": name, "group": group, "group_label": label,
                        "description": schema.get("description", ""), "schema_bytes": size,
                        "read_only": hints.get("readOnlyHint") is True,
                        "destructive": hints.get("destructiveHint") is True,
                        "enabled": enabled, "available": not reason, "unavailable_reason": reason,
                        "source": source, "hints": hints,
                    })
                    total += 1
                    total_bytes += size
                    if enabled:
                        enabled_count += 1
                        enabled_bytes += size
                if items:
                    result.append({"id": group, "label": label, "tools": items})
                if group in self._missing:
                    warnings.append(f"{label}：{self._missing[group]}")
            return {"tool_profile": profile, "config_tool_profile": self._config_profile,
                    "profile_overridden": profile_overridden, "groups": result, "summary": {
                "total": total, "enabled_count": enabled_count, "disabled_count": total - enabled_count,
                "schema_bytes_enabled": enabled_bytes, "schema_bytes_total": total_bytes,
                "has_overrides": bool(self._overrides) or profile_overridden,
                "tool_profile": profile, "warnings": warnings,
            }}
