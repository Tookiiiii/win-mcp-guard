from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .browser_tools import browser_action, browser_navigation_url
from .config import AgentMode, PolicyConfig, PolicyEffect, PolicyRule
from .path_utils import (
    final_path,
    has_bad_windows_syntax,
    is_hardlink,
    is_under,
    lexical_under,
    path_has_forbidden,
)
from .tool_specs import ToolSpec


@dataclass(frozen=True)
class PolicyDecision:
    effect: PolicyEffect
    tool: str
    action: str
    resource: str
    reason: str
    risk: str = "safe"
    rule_id: str = "default"
    summary: str = ""

    @property
    def allowed(self) -> bool:
        return self.effect == "allow"

    @property
    def needs_approval(self) -> bool:
        return self.effect == "ask"

    def to_dict(self) -> dict[str, Any]:
        return {
            "effect": self.effect,
            "tool": self.tool,
            "action": self.action,
            "resource": self.resource,
            "reason": self.reason,
            "risk": self.risk,
            "rule_id": self.rule_id,
            "summary": self.summary,
        }


class PolicyEngine:
    def __init__(self, config: PolicyConfig, workspace: Path | None = None, *, mode: AgentMode = "guarded_workspace"):
        self.config = config
        self._workspace = Path(workspace or config.default_workspace).resolve(strict=False)
        self.mode: AgentMode = mode
        self._deny_res = [re.compile(p, re.IGNORECASE) for p in config.always_deny_command_patterns]
        self._ask_res = [re.compile(p, re.IGNORECASE) for p in config.ask_command_patterns]
        self.protected_roots: list[Path] = []
        self.spill_root: Path | None = None
        self._extra_forbidden = [Path(item).expanduser().resolve(strict=False) for item in config.extra_forbidden_paths]
        self._system_write_roots = [Path(item).expanduser().resolve(strict=False) for item in config.system_write_protected_roots]

    @property
    def workspace(self) -> Path:
        return self._workspace

    def set_mode(self, mode: AgentMode) -> None:
        self.mode = mode

    def _under_roots(self, path: Path, roots: list[Path]) -> bool:
        return any(lexical_under(path, root) for root in roots)

    def is_system_write_protected(self, *paths: Path) -> bool:
        return any(is_under(path, root) for path in paths for root in self._system_write_roots)

    def _target(self, raw: str | Path) -> Path:
        text = os.path.expandvars(os.path.expanduser(str(raw)))
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = self._workspace / candidate
        return candidate

    def check_path(
        self,
        raw: str | Path,
        *,
        action: str,
        allow_outside: bool = False,
        session_roots: list[Path] | None = None,
    ) -> PolicyDecision:
        tool = "read_file" if action == "read" else "write_file" if action == "edit" else "run_command"
        syntax = has_bad_windows_syntax(raw)
        if syntax:
            return PolicyDecision("deny", tool, action, str(raw), syntax, "high", "windows_path")
        target = self._target(raw)
        if action == "read" and self.spill_root is not None and is_under(target.resolve(strict=False), self.spill_root) and target.resolve(strict=False) != self.spill_root:
            try:
                resolved = final_path(target)
            except OSError as exc:
                return PolicyDecision("deny", tool, action, str(target), f"cannot resolve path: {exc}", "high", "path_resolve")
            if not is_hardlink(resolved) and is_under(resolved, self.spill_root):
                return PolicyDecision("allow", tool, action, str(resolved), "guard-generated spill output is readable", "safe", "spill_read")
        roots = [self._workspace, *(session_roots or [])]
        inside = self._under_roots(target, roots)
        if any(is_under(target, root) for root in self._extra_forbidden):
            return PolicyDecision("deny", tool, action, str(target), "path hits extra_forbidden_paths", "high", "extra_forbidden")
        if path_has_forbidden(target, self._workspace, self.config.forbidden_segments, self.config.forbidden_filenames):
            reason = path_has_forbidden(target, self._workspace, self.config.forbidden_segments, self.config.forbidden_filenames) or "forbidden path"
            return PolicyDecision("deny", tool, action, str(target), reason, "high", "forbidden_path")
        if action == "read" and not inside:
            try:
                resolved = final_path(target)
            except OSError as exc:
                return PolicyDecision("deny", tool, action, str(target), f"cannot resolve path: {exc}", "high", "path_resolve")
            if is_hardlink(resolved):
                return PolicyDecision("deny", tool, action, str(resolved), "hardlink aliases are not allowed", "high", "hardlink")
            reason = path_has_forbidden(resolved, self._workspace, self.config.forbidden_segments, self.config.forbidden_filenames)
            if reason:
                return PolicyDecision("deny", tool, action, str(resolved), reason, "high", "forbidden_path")
            return PolicyDecision("allow", tool, action, str(resolved), "whole-PC read is allowed", "safe", "whole_pc_read")
        if not inside:
            if action == "read" and self.mode == "turbo":
                try:
                    resolved = final_path(target)
                except OSError as exc:
                    return PolicyDecision("deny", tool, action, str(target), f"cannot resolve path: {exc}", "high", "path_resolve")
                if is_hardlink(resolved):
                    return PolicyDecision("deny", tool, action, str(resolved), "hardlink aliases are not allowed", "high", "hardlink")
                reason = path_has_forbidden(resolved, self._workspace, self.config.forbidden_segments, self.config.forbidden_filenames)
                if reason:
                    return PolicyDecision("deny", tool, action, str(resolved), reason, "high", "forbidden_path")
                return PolicyDecision("allow", tool, action, str(resolved), "turbo mode allows full-disk reads", "moderate", "turbo_read")
            if not allow_outside:
                return PolicyDecision("deny", tool, action, str(target), "path is outside the workspace", "high", "workspace")
            if self.mode == "strict_readonly":
                return PolicyDecision("deny", tool, action, str(target), "read-only mode", "high", "read_only")
            try:
                resolved = final_path(target)
            except OSError as exc:
                return PolicyDecision("deny", tool, action, str(target), f"cannot resolve path: {exc}", "high", "path_resolve")
            if is_hardlink(resolved):
                return PolicyDecision("deny", tool, action, str(resolved), "hardlink aliases are not allowed", "high", "hardlink")
            reason = path_has_forbidden(resolved, self._workspace, self.config.forbidden_segments, self.config.forbidden_filenames)
            if reason:
                return PolicyDecision("deny", tool, action, str(resolved), reason, "high", "forbidden_path")
            if action == "edit" and self.is_system_write_protected(target, resolved):
                return PolicyDecision("ask", tool, action, str(resolved), "target is inside a Windows system/program directory", "critical", "system_path_write_approval")
            if self.mode == "turbo":
                effect = "allow"
            elif self.mode == "approval_all":
                effect = "ask"
            elif action == "edit":
                effect = self.config.write_outside_workspace
            else:
                effect = self.config.shell_outside_workspace
            return PolicyDecision(effect, tool, action, str(resolved), "path is outside the workspace", "high", "workspace")
        if action == "edit" and self.mode == "strict_readonly":
            return PolicyDecision("deny", tool, action, str(target), "read-only mode", "high", "read_only")
        try:
            resolved = final_path(target)
        except OSError as exc:
            return PolicyDecision("deny", tool, action, str(target), f"cannot resolve path: {exc}", "high", "path_resolve")
        if not self._under_roots(resolved, roots):
            return PolicyDecision("deny", tool, action, str(resolved), "resolved path escapes the allowed roots", "high", "workspace")
        if is_hardlink(resolved):
            return PolicyDecision("deny", tool, action, str(resolved), "hardlink aliases are not allowed", "high", "hardlink")
        if any(is_under(resolved, root) for root in self._extra_forbidden):
            return PolicyDecision("deny", tool, action, str(resolved), "path hits extra_forbidden_paths", "high", "extra_forbidden")
        if path_has_forbidden(resolved, self._workspace, self.config.forbidden_segments, self.config.forbidden_filenames):
            return PolicyDecision("deny", tool, action, str(resolved), "resolved path is forbidden", "high", "forbidden_path")
        if action == "edit" and self.is_system_write_protected(target, resolved):
            return PolicyDecision("ask", tool, action, str(resolved), "target is inside a Windows system/program directory", "critical", "system_path_write_approval")
        if action == "edit" and self.mode == "approval_all":
            return PolicyDecision("ask", tool, action, str(resolved), "approval mode requires confirmation for every write", "high", "approval_mode")
        return PolicyDecision("allow", tool, action, str(resolved), "path is inside the allowed roots", "safe", "workspace")

    def set_protected_roots(self, roots: list[Path]) -> None:
        self.protected_roots = list(roots)

    def set_spill_root(self, root: Path) -> None:
        self.spill_root = root.resolve(strict=False)

    @staticmethod
    def _shell_path(raw: str, cwd: Path) -> Path | None:
        value = raw.strip().strip('"\'')
        if not value or value.startswith("-"):
            return None
        try:
            candidate = Path(value)
            if not candidate.is_absolute():
                candidate = cwd / candidate
            return candidate.resolve(strict=False)
        except (OSError, ValueError):
            return None

    def _protected_path(self, path: Path | None) -> Path | None:
        if path is None:
            return None
        for root in self.protected_roots:
            if path == root or is_under(path, root):
                return root
        return None

    def _forbidden_shell_reason(self, text: str) -> str | None:
        cwd = self._workspace
        for segment in re.split(r"\s*(?:;|&&|\|\||\r?\n)\s*", text):
            segment = segment.strip()
            if not segment:
                continue
            cd = re.match(r"^(?:cd|chdir|set-location|sl|push-location|pushd)\b\s*(?:(?:/d|-path)\s+)?(.+)$", segment, re.IGNORECASE)
            if cd:
                target = self._shell_path(cd.group(1), cwd)
                root = self._protected_path(target)
                if root is not None:
                    return f"command enters guard state/log path: {root}"
                if target is not None and target.exists() and target.is_dir():
                    cwd = target
                continue
            root = self._protected_path(cwd)
            if root is not None:
                return f"command runs inside guard state/log path: {root}"
            if re.search(r"(?i)\b(?:get-content|gc|type)\b[^|;\r\n]*[*?]", segment):
                return "wildcard content reads are not allowed; name the file explicitly"
            if re.search(r"(?i)\b(?:get-childitem|gci|dir|ls)\b[^\r\n]*\|[^\r\n]*\b(?:get-content|gc|type)\b", segment):
                return "piped wildcard content reads are not allowed; use grep_search"
            for token in re.findall(r'[^\s"\'`|&;<>]+', segment):
                resolved = self._shell_path(token, cwd)
                root = self._protected_path(resolved)
                if root is not None:
                    return f"command references guard state/log path: {root}"
        return None

    def _forbidden_text_reason(self, text: str) -> str | None:
        normalized = text.replace("\\", "/").lower()
        for root in self.protected_roots:
            root_text = str(root).replace("\\", "/").lower()
            if root_text and root_text in normalized:
                return f"command references guard state/log path: {root}"
            try:
                rel = root.relative_to(self._workspace).as_posix().lower()
            except ValueError:
                continue
            if rel and (rel + "/" in normalized or rel + "\\" in text.lower()):
                return f"command references guard state/log path: {root}"
        for token in re.findall(r'[^\s"\'`|&;<>]+', text):
            token = token.strip("()[]{},;")
            if not token or token.startswith("-") or "://" in token:
                continue
            if "\\" not in token and "/" not in token:
                continue
            try:
                candidate = Path(token)
                if not candidate.is_absolute():
                    candidate = self._workspace / candidate
                resolved = candidate.resolve(strict=False)
            except (OSError, ValueError):
                continue
            for root in self.protected_roots:
                if resolved == root or is_under(resolved, root):
                    return f"command references guard state/log path: {root}"
        for segment in self.config.forbidden_segments:
            part = str(segment).replace("\\", "/").strip("/").lower()
            if not part:
                continue
            if "/" in part:
                if part in normalized:
                    return f"command references forbidden path: {part}"
            elif re.search(r"(?<![\w.-])" + re.escape(part) + r"(?![\w.-])", normalized):
                return f"command references forbidden path: {part}"
        for name in self.config.forbidden_filenames:
            part = str(name).strip().lower()
            if part and re.search(r"(?<![\w.-])" + re.escape(part) + r"(?![\w.-])", normalized):
                return f"command references forbidden file: {part}"
        return None

    def _shell_decision(self, command: str) -> PolicyDecision:
        text = command.strip()
        if not text:
            return PolicyDecision("deny", "run_command", "shell", "", "empty command", "high", "shell_empty")
        forbidden = self._forbidden_shell_reason(text) or self._forbidden_text_reason(text)
        if forbidden:
            return PolicyDecision("deny", "run_command", "shell", text, forbidden, "high", "shell_forbidden")
        for pattern, regex in zip(self.config.always_deny_command_patterns, self._deny_res, strict=False):
            if regex.search(text):
                return PolicyDecision("deny", "run_command", "shell", text, f"blocked command pattern: {pattern}", "high", "shell_deny")
        if self.mode == "strict_readonly":
            return PolicyDecision("deny", "run_command", "shell", text, "read-only mode", "high", "read_only")
        if self.mode == "approval_all":
            return PolicyDecision("ask", "run_command", "shell", text, "approval mode requires confirmation for every command", "high", "approval_mode")
        if self.mode == "turbo":
            return PolicyDecision("allow", "run_command", "shell", text, "turbo mode allows the command", "moderate", "turbo_shell")
        for pattern, regex in zip(self.config.ask_command_patterns, self._ask_res, strict=False):
            if regex.search(text):
                return PolicyDecision("ask", "run_command", "shell", text, f"command needs approval: {pattern}", "high", "shell_ask")
        # Absolute paths outside the workspace in a command line are an approval boundary.
        for token in re.findall(r"(?:[A-Za-z]:\\[^\s\"']+|\\\\[^\s\"']+)", text):
            target = Path(token)
            if not is_under(target, self._workspace):
                return PolicyDecision(
                    self.config.shell_outside_workspace,
                    "run_command",
                    "shell",
                    text,
                    f"command references a path outside the workspace: {token}",
                    "high",
                    "shell_outside",
                )
        return PolicyDecision("allow", "run_command", "shell", text, "command is allowed", "moderate", "shell_allow")

    def _browser_decision(self, tool: str, args: dict[str, Any]) -> PolicyDecision:
        url = ""
        if tool == "browser_open" or (tool == "browser_act" and browser_action(args) == "goto"):
            try:
                url = browser_navigation_url(args)
            except ValueError as exc:
                return PolicyDecision("deny", tool, "browser", "", str(exc), "high", "browser_url")
        if self.mode == "strict_readonly":
            return PolicyDecision("deny", tool, "browser", url, "read-only mode", "high", "read_only")
        if self.mode == "approval_all":
            return PolicyDecision(
                "ask", tool, "browser", url, "approval_all mode requires confirmation for browser interaction",
                "moderate", "approval_all_browser",
            )
        return PolicyDecision("allow", tool, "browser", url, "browser interaction is allowed", "safe", "browser_interact_allowed")

    def _rule_decision(self, action: str, resource: str) -> PolicyEffect | None:
        effect: PolicyEffect | None = None
        denied = False
        for rule in self.config.rules:
            if rule.action != action:
                continue
            resource_norm = resource.replace("\\", "/").lower()
            pattern = rule.resource.replace("\\", "/").lower()
            matched = fnmatch.fnmatch(resource_norm, pattern) or pattern in resource_norm
            if not matched:
                continue
            if rule.effect == "deny":
                denied = True
            effect = rule.effect
        return "deny" if denied else effect

    def _combine(self, decisions: list[PolicyDecision], tool: str, action: str) -> PolicyDecision:
        if not decisions:
            return PolicyDecision("allow", tool, action, "", "no path arguments", "safe", "default")
        denied = [d for d in decisions if d.effect == "deny"]
        if denied:
            return denied[0]
        asked = [d for d in decisions if d.effect == "ask"]
        if asked:
            return asked[0]
        return decisions[0]

    def evaluate(
        self,
        tool: str,
        arguments: dict[str, Any] | None,
        spec: ToolSpec | None,
        *,
        session_roots: list[Path] | None = None,
    ) -> PolicyDecision:
        args = arguments or {}
        if spec is None or spec.name != tool:
            return PolicyDecision("deny", tool, "read", "", "tool is not registered", "high", "unknown_tool")
        if spec.action == "task":
            return PolicyDecision("allow", tool, "task", "", "task/console tool", "safe", "task")
        if spec.action == "browser":
            return self._browser_decision(tool, args)
        if spec.action == "edit":
            raw = args.get("Path")
            if not isinstance(raw, str) or not raw.strip():
                return PolicyDecision("deny", tool, "edit", "", "Path is required", "high", "args")
            decision = self.check_path(raw, action="edit", allow_outside=True, session_roots=session_roots)
            rule_effect = self._rule_decision("edit", decision.resource)
            if rule_effect == "deny" or (rule_effect and decision.rule_id != "system_path_write_approval"):
                decision = PolicyDecision(rule_effect, tool, "edit", decision.resource, "matched policy rule", decision.risk, "policy_rule")
            if self.mode == "approval_all" and decision.effect == "allow":
                decision = PolicyDecision("ask", tool, "edit", decision.resource, "approval mode requires confirmation for every write", "high", "approval_mode")
            allowed_roots = [self._workspace, *(session_roots or [])]
            if (
                self.mode == "guarded_workspace"
                and decision.effect == "allow"
                and self.config.write_outside_workspace == "ask"
                and not self._under_roots(self._target(raw), allowed_roots)
            ):
                decision = PolicyDecision("ask", tool, "edit", decision.resource, "write outside workspace requires approval", "high", "workspace_write")
            return decision
        if spec.action == "shell":
            if not isinstance(args.get("CommandLine"), str):
                return PolicyDecision("deny", tool, "shell", "", "CommandLine is required", "high", "args")
            decision = self._shell_decision(str(args["CommandLine"]))
            rule_effect = self._rule_decision("shell", decision.resource)
            if rule_effect:
                decision = PolicyDecision(rule_effect, tool, "shell", decision.resource, "matched policy rule", decision.risk, "policy_rule")
            return decision
        raw = args.get("Path") or args.get("Url") or args.get("url") or ""
        if spec.requires_approval:
            if self.mode == "strict_readonly":
                return PolicyDecision("deny", tool, "read", "", "read-only mode", "high", "read_only")
            if raw:
                decision = self.check_path(str(raw), action="read", allow_outside=False, session_roots=session_roots)
                if decision.effect == "deny":
                    return decision
            if self.mode == "turbo":
                return PolicyDecision("allow", tool, "read", str(raw), "turbo mode suppresses optional-tool approval", "moderate", "turbo_optional")
            return PolicyDecision("ask", tool, "read", str(raw), "high-risk capability requires approval", "high", "optional_ask")
        paths = self._read_paths(args)
        decisions = [self.check_path(p, action="read", session_roots=session_roots) for p in paths]
        decision = self._combine(decisions, tool, "read") if decisions else PolicyDecision("allow", tool, "read", "", "no path arguments", "safe", "read")
        rule_effect = self._rule_decision("read", decision.resource)
        if rule_effect:
            decision = PolicyDecision(rule_effect, tool, "read", decision.resource, "matched policy rule", decision.risk, "policy_rule")
        return decision

    def _read_paths(self, args: dict[str, Any]) -> list[str]:
        raw = args.get("Path")
        paths = args.get("Paths")
        result: list[str] = []
        if isinstance(raw, str) and raw.strip():
            result.append(raw)
        if isinstance(paths, list):
            result.extend(str(p) for p in paths if isinstance(p, str) and p.strip())
        return result
