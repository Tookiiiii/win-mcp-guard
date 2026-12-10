from __future__ import annotations

import sys


def main() -> int:
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as exc:  # pragma: no cover - depends on the Windows Tk install
        print(f"directory picker unavailable: {exc}", file=sys.stderr)
        return 1
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        selected = filedialog.askdirectory(title="选择 WinMCP Guard 本会话可写目录")
    finally:
        root.destroy()
    if selected:
        print(selected)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
