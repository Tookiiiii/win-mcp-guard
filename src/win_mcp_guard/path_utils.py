from __future__ import annotations

import ctypes
import os
from pathlib import Path
from typing import Iterable

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_SHARE_ALL = 0x00000007
_OPEN_EXISTING = 3
_FILE_READ_ATTRIBUTES = 0x00000080
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_MAX_PATH_BUFFER = 32768


def _is_windows() -> bool:
    return os.name == "nt"


def _strip_extended(path: str) -> str:
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def _has_drive_ads(path: str) -> bool:
    raw = str(path)
    drive = raw[:2]
    if len(raw) > 2 and drive[1:2] == ":" and raw[2:3] == ":":
        return True
    for index, char in enumerate(raw):
        if char == ":" and not (index == 1 and raw[1:2] == ":"):
            return True
    return False


def has_bad_windows_syntax(raw: str | Path) -> str | None:
    text = str(raw)
    if not text:
        return "path is empty"
    if text.startswith("\\\\?\\") or text.startswith("\\\\.\\"):
        return "device/extended paths are not allowed"
    if _has_drive_ads(text):
        return "alternate data streams are not allowed"
    for part in text.replace("/", "\\").split("\\"):
        if part in {"", ".", ".."}:
            continue
        if part != part.rstrip(" ."):
            return "Windows strips trailing spaces or dots from path components"
    return None


def _open_handle(path: Path) -> int:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    handle = create_file(
        str(path),
        _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        raise OSError(ctypes.get_last_error(), f"cannot open path: {path}")
    return int(handle)


def _final_path_from_handle(handle: int) -> Path:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_final = kernel32.GetFinalPathNameByHandleW
    get_final.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
    get_final.restype = ctypes.c_uint32
    buf = ctypes.create_unicode_buffer(_MAX_PATH_BUFFER)
    length = get_final(handle, buf, len(buf), 0)
    if length == 0:
        raise OSError(ctypes.get_last_error(), "GetFinalPathNameByHandleW failed")
    if length > len(buf):
        buf = ctypes.create_unicode_buffer(length + 1)
        length = get_final(handle, buf, len(buf), 0)
    return Path(_strip_extended(buf.value[:length]))


def _close_handle(handle: int) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle(ctypes.c_void_p(handle))


def final_path(path: Path) -> Path:
    """Resolve a path through the Windows handle table, including 8.3 and junctions."""
    if not _is_windows():
        return path.resolve(strict=False)
    target = Path(path)
    tail: list[str] = []
    probe = target
    while not probe.exists():
        if probe.parent == probe:
            break
        tail.append(probe.name)
        probe = probe.parent
    if not probe.exists():
        return target.resolve(strict=False)
    handle = _open_handle(probe)
    try:
        resolved = _final_path_from_handle(handle)
    finally:
        _close_handle(handle)
    for name in reversed(tail):
        resolved = resolved / name
    return resolved


def norm(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def is_under(path: str | Path, root: str | Path) -> bool:
    try:
        p = norm(path)
        r = norm(root)
        return os.path.commonpath([p, r]) == r
    except (ValueError, OSError):
        return False


def lexical_under(path: str | Path, root: str | Path) -> bool:
    raw_path = os.path.abspath(os.fspath(path))
    raw_root = os.path.abspath(os.fspath(root))
    return is_under(raw_path, raw_root)


def is_reparse_point(path: str | Path) -> bool:
    if not _is_windows():
        return Path(path).is_symlink()
    try:
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
        return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)
    except OSError:
        return False


def is_hardlink(path: str | Path) -> bool:
    try:
        return os.path.isfile(path) and os.lstat(path).st_nlink > 1
    except OSError:
        return False


def path_has_forbidden(path: Path, workspace: Path, segments: Iterable[str], filenames: Iterable[str]) -> str | None:
    lower_segments = [str(s).replace("\\", "/").strip("/").lower() for s in segments if str(s).strip()]
    lower_names = {str(s).strip().lower() for s in filenames if str(s).strip()}
    try:
        rel = path.relative_to(workspace)
    except ValueError:
        rel = path
    rel_text = str(rel).replace("\\", "/").lower()
    parts = [p for p in rel_text.split("/") if p]
    for segment in lower_segments:
        if "/" in segment:
            if segment in rel_text:
                return f"forbidden path segment: {segment}"
        elif segment in parts:
            return f"forbidden path segment: {segment}"
    for part in parts:
        if part == ".git" or part == ".env" or part.startswith(".env."):
            return f"forbidden filename: {part}"
        if part in lower_names:
            return f"forbidden filename: {part}"
    return None



