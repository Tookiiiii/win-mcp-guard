from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

from . import __version__
from .config import GuardConfig, UpdaterConfig
from .event_bus import EventBus

_SEMVER_RE = re.compile(
    r"^\s*v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?\s*$"
)
_TAG_IN_URL_RE = re.compile(r"/releases/tag/(v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)")

# Managed paths safe to replace during non-git ZIP archive updates.
# Strictly excludes all user-private files (*.local.*, state/, logs/, .venv/, cloudflared*).
_MANAGED_ARCHIVE_ROOTS = frozenset({
    "src",
    "scripts",
    "docs",
    "README.md",
    "CHANGELOG.md",
    "LICENSE",
    "pyproject.toml",
    "config.example.yaml",
    "profile.example.yaml",
    "安装WinMCPGuard.cmd",
    "启动WinMCPGuard.cmd",
    "停止WinMCPGuard.cmd",
})


def parse_semver(raw: str) -> tuple[int, int, int, int, str] | None:
    """Parse SemVer string into a comparable tuple where stable releases sort above pre-releases."""
    m = _SEMVER_RE.match(str(raw or ""))
    if not m:
        return None
    major = int(m.group("major"))
    minor = int(m.group("minor"))
    patch = int(m.group("patch"))
    pre = m.group("pre") or ""
    # Stable release gets 1, pre-release gets 0 so 0.7.0 > 0.7.0-rc.1
    stability = 0 if pre else 1
    return (major, minor, patch, stability, pre)


def is_newer_version(latest: str, current: str = __version__) -> bool:
    p_latest = parse_semver(latest)
    p_current = parse_semver(current)
    if p_latest is None or p_current is None:
        return False
    return p_latest > p_current


def normalize_tag(version_or_tag: str) -> str:
    clean = str(version_or_tag or "").strip()
    if not clean:
        return ""
    return clean if clean.startswith("v") else f"v{clean}"


def strip_v(version_or_tag: str) -> str:
    return str(version_or_tag or "").strip().lstrip("vV")


def detect_system_proxy_url() -> str | None:
    """Detect active HTTP(S) proxy from env vars or Windows Internet Settings (works without TUN!)."""
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = (os.environ.get(key) or "").strip()
        if val:
            if "://" not in val:
                val = f"http://{val}"
            return val
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        proxies = {}
    for scheme in ("https", "http", "all"):
        raw = str(proxies.get(scheme) or "").strip()
        if raw:
            if "://" not in raw:
                raw = f"http://{raw}"
            return raw
    return None


def _proxy_env() -> dict[str, str]:
    env = os.environ.copy()
    proxy = detect_system_proxy_url()
    if proxy:
        env.setdefault("HTTP_PROXY", proxy)
        env.setdefault("HTTPS_PROXY", proxy)
        env.setdefault("http_proxy", proxy)
        env.setdefault("https_proxy", proxy)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return env


def _hidden_popen_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _summarize_release_notes(body: str, *, max_lines: int = 4, max_chars: int = 240) -> str:
    lines: list[str] = []
    for raw in str(body or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("---"):
            continue
        clean = re.sub(r"[`*]+", "", line).lstrip("-• ").strip()
        if clean:
            lines.append(clean)
        if len(lines) >= max_lines:
            break
    summary = "；".join(lines)
    if len(summary) > max_chars:
        summary = summary[: max_chars - 1].rstrip() + "…"
    return summary


def _safe_extract_managed_zip(zip_bytes: bytes, dest_root: Path, backup_dir: Path) -> list[str]:
    """Extract only whitelisted managed source/script files from a GitHub source archive ZIP.

    Prevents Zip Slip, preserves all *.local.*, state/, logs/, .venv/ files, and backs up replaced files.
    """
    replaced: list[str] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if not infos:
            raise ValueError("Empty release archive")

        # GitHub archives wrap everything under a single top-level directory `<repo>-<tag>/...`
        first_parts = {Path(info.filename).parts[0] for info in infos if Path(info.filename).parts}
        strip_prefix = len(first_parts) == 1

        staged: list[tuple[Path, bytes, str]] = []
        dest_resolved = dest_root.resolve()
        for info in infos:
            parts = Path(info.filename).parts
            if strip_prefix:
                parts = parts[1:]
            if not parts:
                continue
            if any(part in ("..", "") or ":" in part for part in parts):
                raise ValueError(f"Unsafe archive entry path: {info.filename}")
            top = parts[0]
            if top not in _MANAGED_ARCHIVE_ROOTS:
                continue
            # Extra defense: never overwrite any *.local.* file even inside managed dirs
            if any(".local." in p.lower() for p in parts):
                continue
            target = (dest_root.joinpath(*parts)).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise ValueError(f"Archive path escapes repo root: {info.filename}") from exc
            staged.append((target, zf.read(info), "/".join(parts)))

        if not any(rel == "src/win_mcp_guard/__init__.py" for _, _, rel in staged):
            raise ValueError("Release archive does not contain src/win_mcp_guard/__init__.py")

        backup_dir.mkdir(parents=True, exist_ok=True)
        for target, data, rel in staged:
            if target.is_file():
                b_dst = backup_dir / rel
                b_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, b_dst)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            replaced.append(rel)
    return replaced


def _restore_backup(backup_dir: Path, dest_root: Path) -> None:
    if not backup_dir.is_dir():
        return
    for src in backup_dir.rglob("*"):
        if src.is_file():
            rel = src.relative_to(backup_dir)
            dst = dest_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def spawn_relaunch_helper(
    *,
    old_pid: int,
    relaunch_cmd: list[str],
    cwd: Path,
    healthz_url: str,
    rollback_meta: dict[str, Any] | None = None,
) -> bool:
    """Spawn a detached helper process that waits for old_pid to exit, launches the updated app,
    verifies /healthz, and rolls back automatically if the new version fails to boot.
    """
    helper_code = r"""
import json, os, shutil, subprocess, sys, time, urllib.request
from pathlib import Path

cfg = json.loads(sys.argv[1])
old_pid = int(cfg["old_pid"])
cmd = list(cfg["cmd"])
cwd = Path(cfg["cwd"])
healthz = str(cfg["healthz_url"])
rollback = cfg.get("rollback") or {}

def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        import ctypes.wintypes as wt
        SYNCHRONIZE = 0x00100000
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        k32.WaitForSingleObject.restype = wt.DWORD
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        h = k32.OpenProcess(SYNCHRONIZE, False, pid)
        if not h:
            return False
        try:
            res = k32.WaitForSingleObject(h, 0)
            return res == 0x00000102  # WAIT_TIMEOUT
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False

def kill_proc_tree(proc) -> None:
    try:
        if proc.poll() is None:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )
            else:
                proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()
                proc.wait(timeout=1.5)
    except Exception:
        pass

def wait_healthz(proc, timeout_s: float = 18.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with opener.open(healthz, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.3)
    return False

# 1. Wait for previous instance to release port cleanly
deadline = time.monotonic() + 10.0
while time.monotonic() < deadline and pid_alive(old_pid):
    time.sleep(0.2)
time.sleep(0.35)

# 2. Launch updated instance
kwargs = {}
if sys.platform == "win32":
    kwargs["creationflags"] = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
proc = subprocess.Popen(cmd, cwd=str(cwd), **kwargs)

# 3. Verify healthz; if new version crashes on boot, roll back and relaunch previous version
if not wait_healthz(proc, timeout_s=18.0):
    kill_proc_tree(proc)
    time.sleep(0.35)
    method = rollback.get("method")
    if method == "git" and rollback.get("old_head"):
        subprocess.run(["git", "reset", "--hard", str(rollback["old_head"])], cwd=str(cwd), check=False)
        subprocess.Popen(cmd, cwd=str(cwd), **kwargs)
    elif method == "archive" and rollback.get("backup_dir"):
        bdir = Path(rollback["backup_dir"])
        if bdir.is_dir():
            for src in bdir.rglob("*"):
                if src.is_file():
                    dst = cwd / src.relative_to(bdir)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
            subprocess.Popen(cmd, cwd=str(cwd), **kwargs)
"""
    payload = json.dumps(
        {
            "old_pid": old_pid,
            "cmd": relaunch_cmd,
            "cwd": str(cwd),
            "healthz_url": healthz_url,
            "rollback": rollback_meta or {},
        },
        ensure_ascii=False,
    )
    py_exe = sys.executable
    if sys.platform == "win32" and Path(py_exe).name.lower() == "python.exe":
        pyw = Path(py_exe).with_name("pythonw.exe")
        if pyw.is_file():
            py_exe = str(pyw)

    popen_kwargs: dict[str, Any] = {"cwd": str(cwd), "close_fds": True}
    if sys.platform == "win32":
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        CREATE_NO_WINDOW = 0x08000000
        popen_kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    else:
        popen_kwargs["start_new_session"] = True

    subprocess.Popen([py_exe, "-c", helper_code, payload], **popen_kwargs)
    return True


@dataclass
class ReleaseInfo:
    tag: str
    version: str
    title: str
    notes_summary: str
    html_url: str
    zipball_url: str
    published_at: str = ""


class UpdateManager:
    """Automatic GitHub release checker & safe one-click hot-updater (Git + ZIP archive modes)."""

    def __init__(
        self,
        config: GuardConfig,
        *,
        event_bus: EventBus,
        on_status_change: Callable[[], None] | None = None,
        current_version: str | None = None,
    ):
        self._config = config
        self._ucfg: UpdaterConfig = config.updater
        self._event_bus = event_bus
        self._on_status_change = on_status_change
        self._current_version = current_version or __version__
        self._repo_root = self._detect_repo_root(config.base_dir)

        self._lock = threading.RLock()
        self._state: str = "idle"  # idle | checking | up_to_date | available | updating | restarting | error
        self._latest: ReleaseInfo | None = None
        self._last_checked_at: float | None = None
        self._last_error: str = ""
        self._progress_message: str = ""
        self._dismissed_version: str = ""
        self._notified_version: str = ""

        self._stop_event = threading.Event()
        self._bg_thread: threading.Thread | None = None

    @staticmethod
    def _detect_repo_root(base_dir: Path) -> Path:
        base = base_dir.resolve()
        if (base / "src" / "win_mcp_guard" / "__init__.py").is_file():
            return base
        pkg_root = Path(__file__).resolve().parents[2]
        if (pkg_root / "src" / "win_mcp_guard" / "__init__.py").is_file():
            return pkg_root
        return base

    @property
    def repo_root(self) -> Path:
        return self._repo_root

    @property
    def install_method(self) -> str:
        if (self._repo_root / ".git").exists() and shutil.which("git"):
            return "git"
        if (self._repo_root / "src" / "win_mcp_guard" / "__init__.py").is_file():
            return "archive"
        return "external"

    @property
    def enabled(self) -> bool:
        return bool(self._ucfg.enabled)

    def _emit_status_change(self) -> None:
        if self._on_status_change is not None:
            try:
                self._on_status_change()
            except Exception:
                pass

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            latest = self._latest
            update_available = bool(
                latest is not None and is_newer_version(latest.version, self._current_version)
            )
            dismissed = bool(latest is not None and self._dismissed_version == latest.version)
            method = self.install_method
            return {
                "enabled": self.enabled,
                "auto_check": bool(self._ucfg.auto_check),
                "auto_apply": bool(self._ucfg.auto_apply),
                "repo": self._ucfg.repo,
                "current_version": self._current_version,
                "state": self._state,
                "update_available": update_available,
                "dismissed": dismissed,
                "can_apply": self.enabled and method in {"git", "archive"},
                "install_method": method,
                "latest_version": latest.version if latest else None,
                "latest_tag": latest.tag if latest else None,
                "release_title": latest.title if latest else "",
                "release_notes": latest.notes_summary if latest else "",
                "release_url": latest.html_url if latest else f"https://github.com/{self._ucfg.repo}/releases",
                "published_at": latest.published_at if latest else "",
                "last_checked_at": self._last_checked_at,
                "last_error": self._last_error,
                "progress_message": self._progress_message,
                "tunnel_mode": self._config.tunnel.mode,
            }

    def dismiss_current(self) -> dict[str, Any]:
        with self._lock:
            if self._latest is not None:
                self._dismissed_version = self._latest.version
        self._emit_status_change()
        return self.snapshot()

    def _fetch_latest_release(self) -> ReleaseInfo:
        repo = self._ucfg.repo.strip().strip("/")
        timeout = max(3.0, float(self._ucfg.timeout_s))
        proxy = detect_system_proxy_url()
        headers = {
            "User-Agent": f"WinMCP-Guard/{self._current_version}",
            "Accept": "application/vnd.github+json",
        }
        api_url = f"https://api.github.com/repos/{repo}/releases/latest"

        client_kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
        if proxy:
            client_kwargs["proxy"] = proxy

        with httpx.Client(**client_kwargs) as client:
            try:
                resp = client.get(api_url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    tag = str(data.get("tag_name") or "").strip()
                    ver = strip_v(tag)
                    if parse_semver(ver) is not None:
                        html_url = str(data.get("html_url") or f"https://github.com/{repo}/releases/tag/{tag}")
                        zip_url = f"https://github.com/{repo}/archive/refs/tags/{tag}.zip"
                        return ReleaseInfo(
                            tag=normalize_tag(tag),
                            version=ver,
                            title=str(data.get("name") or tag).strip(),
                            notes_summary=_summarize_release_notes(str(data.get("body") or "")),
                            html_url=html_url,
                            zipball_url=zip_url,
                            published_at=str(data.get("published_at") or ""),
                        )
            except httpx.HTTPError:
                pass

            # Fallback (immune to GitHub REST API anonymous rate limits): resolve 302 redirect on /releases/latest
            web_url = f"https://github.com/{repo}/releases/latest"
            r2 = client.get(
                web_url,
                headers={"User-Agent": headers["User-Agent"]},
                follow_redirects=False,
            )
            loc = str(r2.headers.get("location") or "")
            m = _TAG_IN_URL_RE.search(loc)
            if not m:
                # Follow redirect once and inspect final URL
                r3 = client.get(web_url, headers={"User-Agent": headers["User-Agent"]}, follow_redirects=True)
                m = _TAG_IN_URL_RE.search(str(r3.url))
            if not m:
                raise RuntimeError(f"无法解析 GitHub 最新版本号（HTTP {r2.status_code}）")
            tag = normalize_tag(m.group(1))
            ver = strip_v(tag)
            return ReleaseInfo(
                tag=tag,
                version=ver,
                title=f"WinMCP Guard {tag}",
                notes_summary="点击查看完整更新日志并一键热更新。",
                html_url=f"https://github.com/{repo}/releases/tag/{tag}",
                zipball_url=f"https://github.com/{repo}/archive/refs/tags/{tag}.zip",
            )

    def check_for_updates(self, *, force: bool = False, notify: bool = False) -> dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "detail": "Updater is disabled in config.", "update": self.snapshot()}

        with self._lock:
            if self._state in {"updating", "restarting"}:
                return {"ok": False, "detail": "Update is currently in progress.", "update": self.snapshot()}
            if (
                not force
                and self._last_checked_at is not None
                and (time.time() - self._last_checked_at) < 30.0
            ):
                return {"ok": True, "cached": True, "update": self.snapshot()}
            self._state = "checking"
            self._last_error = ""
            self._progress_message = "正在检查 GitHub 最新版本..."
        self._emit_status_change()

        try:
            rel = self._fetch_latest_release()
            newer = is_newer_version(rel.version, self._current_version)
            should_emit_discovery = False
            with self._lock:
                self._latest = rel
                self._last_checked_at = time.time()
                self._last_error = ""
                self._progress_message = ""
                if newer:
                    self._state = "available"
                    if self._dismissed_version and self._dismissed_version != rel.version:
                        self._dismissed_version = ""
                    if self._notified_version != rel.version:
                        self._notified_version = rel.version
                        should_emit_discovery = True
                else:
                    self._state = "up_to_date"

            if newer and should_emit_discovery:
                self._event_bus.emit(
                    kind="system",
                    tool="updater",
                    outcome="info",
                    risk="low",
                    summary=f"发现新版本 {rel.tag}（当前 v{self._current_version}），可在控制台一键热更新",
                    detail=rel.title,
                )
                if notify and self._ucfg.notify_toast:
                    try:
                        from .native_tools import send_windows_toast

                        send_windows_toast(
                            f"WinMCP Guard 发现新版本 {rel.tag}",
                            f"当前 v{self._current_version} → 可在桌面控制台点击「一键热更新」升级。",
                            level="info",
                        )
                    except Exception:
                        pass
            self._emit_status_change()
            return {"ok": True, "update": self.snapshot()}
        except Exception as exc:
            with self._lock:
                self._last_checked_at = time.time()
                self._last_error = str(exc)[:240]
                self._progress_message = ""
                self._state = "error" if self._latest is None else (
                    "available" if is_newer_version(self._latest.version, self._current_version) else "error"
                )
            self._emit_status_change()
            return {"ok": False, "detail": str(exc), "update": self.snapshot()}

    def _run_git(self, args: list[str], *, timeout_s: float = 45.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(self._repo_root),
            env=_proxy_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            **_hidden_popen_kwargs(),
        )

    @staticmethod
    def _detect_install_spec() -> str:
        """Infer the user's installed dependency profile so hot updates do not bloat office/minimal installs."""
        if importlib.util.find_spec("playwright") is not None:
            return ".[all]"
        if any(
            importlib.util.find_spec(mod) is not None
            for mod in ("pypdf", "docx", "uiautomation", "orjson")
        ):
            return ".[office]"
        return "."

    def _reinstall_deps_if_changed(self, old_pyproject_hash: str) -> tuple[bool, str]:
        new_hash = _file_sha256(self._repo_root / "pyproject.toml")
        if new_hash == old_pyproject_hash:
            return True, "依赖清单无变更，已跳过 pip/uv 安装"

        install_spec = self._detect_install_spec()
        self._set_progress(f"检测到依赖变更，正在增量同步 Python 依赖 ({install_spec})...")
        has_pip = importlib.util.find_spec("pip") is not None
        uv_bin = shutil.which("uv")

        attempts: list[list[str]] = []
        if has_pip:
            attempts.append([sys.executable, "-m", "pip", "install", "--no-build-isolation", "-e", install_spec])
            attempts.append([sys.executable, "-m", "pip", "install", "-e", install_spec])
        if uv_bin:
            attempts.append([uv_bin, "pip", "install", "--python", sys.executable, "-e", install_spec])

        if not attempts:
            return False, "依赖安装失败: 当前虚拟环境未找到 pip 或 uv"

        last_err = ""
        for cmd in attempts:
            r = subprocess.run(
                cmd,
                cwd=str(self._repo_root),
                env=_proxy_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300.0,
                **_hidden_popen_kwargs(),
            )
            if r.returncode == 0:
                return True, f"Python 依赖已同步 ({install_spec})"
            last_err = (r.stderr or r.stdout or "")[-300:].strip()
        return False, f"依赖安装失败: {last_err}"

    def _set_progress(self, msg: str) -> None:
        with self._lock:
            self._progress_message = msg
        self._emit_status_change()

    def _apply_via_git(self, target_tag: str) -> tuple[dict[str, Any], str]:
        # 1. Refuse to clobber dirty tracked source files (untracked private files are fine)
        st = self._run_git(["status", "--porcelain", "--untracked-files=no"])
        if st.returncode != 0:
            raise RuntimeError(f"git status 失败: {st.stderr.strip()}")
        if st.stdout.strip():
            raise RuntimeError(
                "检测到本地受跟踪源码有未提交修改，为防覆盖你的代码已取消热更新；请先提交或暂存修改后再试。"
            )

        head_r = self._run_git(["rev-parse", "HEAD"])
        old_head = head_r.stdout.strip() if head_r.returncode == 0 else ""
        branch_r = self._run_git(["rev-parse", "--abbrev-ref", "HEAD"])
        branch = branch_r.stdout.strip() if branch_r.returncode == 0 else ""
        old_py_hash = _file_sha256(self._repo_root / "pyproject.toml")

        self._set_progress(f"正在通过 Git 拉取 {target_tag}...")
        shallow_r = self._run_git(["rev-parse", "--is-shallow-repository"])
        is_shallow = shallow_r.returncode == 0 and shallow_r.stdout.strip().lower() == "true"
        fetch_args = ["fetch", "origin", "--tags", "--prune"]
        if is_shallow:
            fetch_args = ["fetch", "origin", "--unshallow", "--tags", "--prune"]
        fetch = self._run_git(fetch_args, timeout_s=60.0)
        if fetch.returncode != 0 and is_shallow:
            # Fallback to normal fetch if remote/git rejects --unshallow
            fetch = self._run_git(["fetch", "origin", "--tags", "--prune"], timeout_s=60.0)
        if fetch.returncode != 0:
            raise RuntimeError(f"git fetch 失败（请检查网络/系统代理）: {(fetch.stderr or fetch.stdout).strip()[:220]}")

        # Prefer fast-forwarding main to origin/main if target_tag is reachable from origin/main;
        # otherwise fast-forward directly to target_tag.
        ff_target = target_tag
        if branch in {"main", "master"}:
            chk_ref = self._run_git(["rev-parse", "--verify", f"origin/{branch}"])
            if chk_ref.returncode == 0:
                anc = self._run_git(["merge-base", "--is-ancestor", target_tag, f"origin/{branch}"])
                if anc.returncode == 0:
                    ff_target = f"origin/{branch}"

        merge = self._run_git(["merge", "--ff-only", ff_target])
        if merge.returncode != 0:
            raise RuntimeError(
                f"无法快进合并到 {ff_target}（本地分支可能已分叉），请手动 git pull：{merge.stderr.strip()[:180]}"
            )

        try:
            ok_deps, dep_msg = self._reinstall_deps_if_changed(old_py_hash)
        except Exception as exc:
            if old_head:
                self._run_git(["reset", "--hard", old_head])
            raise RuntimeError(f"依赖安装异常，已自动回滚代码: {exc}") from exc
        if not ok_deps:
            if old_head:
                self._run_git(["reset", "--hard", old_head])
            raise RuntimeError(dep_msg)

        return {"method": "git", "old_head": old_head}, dep_msg

    def _apply_via_archive(self, rel: ReleaseInfo) -> tuple[dict[str, Any], str]:
        old_py_hash = _file_sha256(self._repo_root / "pyproject.toml")
        backup_dir = (
            self._config.resolve_local_path(self._config.oauth.state_dir)
            / "update_backup"
            / f"v{self._current_version}_{int(time.time())}_{secrets.token_hex(3)}"
        )
        self._set_progress(f"正在下载 {rel.tag} 发布源码包...")

        proxy = detect_system_proxy_url()
        client_kwargs: dict[str, Any] = {"timeout": 60.0, "follow_redirects": True}
        if proxy:
            client_kwargs["proxy"] = proxy

        with httpx.Client(**client_kwargs) as client:
            resp = client.get(
                rel.zipball_url,
                headers={"User-Agent": f"WinMCP-Guard/{self._current_version}"},
            )
            if resp.status_code != 200:
                raise RuntimeError(f"下载源码包失败（HTTP {resp.status_code}）")
            zip_bytes = resp.content

        self._set_progress("正在备份旧文件并写入新版代码（保留全部本地私有配置）...")
        try:
            _safe_extract_managed_zip(zip_bytes, self._repo_root, backup_dir)
            ok_deps, dep_msg = self._reinstall_deps_if_changed(old_py_hash)
            if not ok_deps:
                _restore_backup(backup_dir, self._repo_root)
                raise RuntimeError(dep_msg)
        except Exception:
            if backup_dir.is_dir():
                _restore_backup(backup_dir, self._repo_root)
            raise

        return {"method": "archive", "backup_dir": str(backup_dir)}, dep_msg

    def apply_update(
        self,
        *,
        on_restart: Callable[[dict[str, Any], str], bool] | None = None,
        pending_approvals: int = 0,
    ) -> dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "detail": "自动更新已在配置中禁用。", "update": self.snapshot()}
        if pending_approvals > 0:
            return {
                "ok": False,
                "detail": f"当前有 {pending_approvals} 项待审批操作，请先处理后再执行热更新。",
                "update": self.snapshot(),
            }

        method = self.install_method
        if method not in {"git", "archive"}:
            return {
                "ok": False,
                "detail": "当前安装方式非源码目录（可能是只读全局 site-packages），请手动 pip/git 更新。",
                "update": self.snapshot(),
            }

        # Atomically claim update lock so two concurrent apply_update() calls can never overlap
        with self._lock:
            if self._state in {"updating", "restarting"}:
                return {"ok": False, "detail": "更新正在进行中，请稍候。", "update": self.snapshot()}
            self._state = "updating"
            self._last_error = ""
            latest = self._latest
            self._progress_message = (
                f"准备升级至 {latest.tag}..." if latest is not None else "正在获取最新版本信息..."
            )
        self._emit_status_change()

        if latest is None:
            try:
                latest = self._fetch_latest_release()
                with self._lock:
                    self._latest = latest
                    self._last_checked_at = time.time()
            except Exception as exc:
                with self._lock:
                    self._state = "error"
                    self._last_error = str(exc)[:240]
                    self._progress_message = ""
                self._emit_status_change()
                return {"ok": False, "detail": str(exc), "update": self.snapshot()}

        if latest is None or not is_newer_version(latest.version, self._current_version):
            with self._lock:
                self._state = "up_to_date"
                self._progress_message = ""
            self._emit_status_change()
            return {
                "ok": True,
                "already_latest": True,
                "detail": f"当前已是最新版本 v{self._current_version}。",
                "update": self.snapshot(),
            }

        with self._lock:
            self._progress_message = f"准备升级至 {latest.tag}..."
        self._emit_status_change()

        self._event_bus.emit(
            kind="system",
            tool="updater",
            outcome="info",
            risk="low",
            summary=f"开始热更新：v{self._current_version} → {latest.tag}（{method} 模式）",
        )

        try:
            if method == "git":
                rollback_meta, dep_msg = self._apply_via_git(latest.tag)
            else:
                rollback_meta, dep_msg = self._apply_via_archive(latest)

            restarting = False
            if on_restart is not None:
                with self._lock:
                    self._state = "restarting"
                    self._progress_message = f"已更新至 {latest.tag}，正在无缝重启并拉起新版控制台..."
                self._emit_status_change()
                self._event_bus.emit(
                    kind="system",
                    tool="updater",
                    outcome="approved",
                    risk="low",
                    summary=f"热更新完成（{latest.tag}，{dep_msg}），正在重启生效...",
                )
                restarting = bool(on_restart(rollback_meta, latest.tag))
            else:
                with self._lock:
                    self._state = "up_to_date"
                    self._progress_message = f"已更新至 {latest.tag}，请重启 WinMCP Guard 生效。"
                self._emit_status_change()

            return {
                "ok": True,
                "updated_to": latest.tag,
                "method": method,
                "deps_detail": dep_msg,
                "restarting": restarting,
                "update": self.snapshot(),
            }
        except Exception as exc:
            with self._lock:
                self._state = "error"
                self._last_error = str(exc)[:300]
                self._progress_message = ""
            self._event_bus.emit(
                kind="system",
                tool="updater",
                outcome="error",
                risk="medium",
                summary=f"热更新失败：{str(exc)[:140]}",
            )
            self._emit_status_change()
            return {"ok": False, "detail": str(exc), "update": self.snapshot()}

    def start_background_checker(
        self,
        *,
        initial_delay_s: float = 4.0,
        on_auto_apply: Callable[[], None] | None = None,
    ) -> None:
        if not self.enabled or not self._ucfg.auto_check:
            return
        with self._lock:
            if self._bg_thread is not None and self._bg_thread.is_alive():
                return
            self._stop_event.clear()

            def _loop() -> None:
                if self._stop_event.wait(timeout=max(0.1, float(initial_delay_s))):
                    return
                interval_s = max(300.0, float(self._ucfg.check_interval_hours) * 3600.0)
                while not self._stop_event.is_set():
                    res = self.check_for_updates(force=True, notify=True)
                    upd = res.get("update") or {}
                    if (
                        self._ucfg.auto_apply
                        and upd.get("update_available")
                        and self._config.tunnel.mode != "quick"
                        and on_auto_apply is not None
                    ):
                        try:
                            on_auto_apply()
                        except Exception:
                            pass
                    if self._stop_event.wait(timeout=interval_s):
                        break

            self._bg_thread = threading.Thread(target=_loop, name="wmg-update-checker", daemon=True)
            self._bg_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            th = self._bg_thread
            self._bg_thread = None
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)
