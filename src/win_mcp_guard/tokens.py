from __future__ import annotations

import re

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_DIGITS_RE = re.compile(r"\d+")
_JS_STACK_LINE_RE = re.compile(r"^\s+at\s+")
_PY_FRAME_LINE_RE = re.compile(r'^\s+File ".*", line \d+')


def _count_cjk(text: str) -> int:
    return sum(
        1
        for ch in text
        if ("\u2e80" <= ch <= "\u9fff") or ("\uac00" <= ch <= "\ud7af") or ("\u3040" <= ch <= "\u30ff")
    )


def estimate_tokens(text: str) -> int:
    """Fast heuristic token estimator: CJK ≈ 1 token/char; ASCII/other ≈ 1 token per 4 chars.

    For >200KB text, samples 20 evenly spaced 4KB slices and extrapolates to stay sub-millisecond.
    """
    n = len(text)
    if n == 0:
        return 0
    if n <= 200_000:
        cjk = _count_cjk(text)
        return cjk + max(0, n - cjk) // 4 + 1

    slices = 20
    slice_len = 4096
    step = max(slice_len, (n - slice_len) // slices)
    sampled_chars = 0
    sampled_cjk = 0
    pos = 0
    for _ in range(slices):
        chunk = text[pos : pos + slice_len]
        if not chunk:
            break
        sampled_chars += len(chunk)
        sampled_cjk += _count_cjk(chunk)
        pos += step
    if sampled_chars == 0:
        return n // 4 + 1
    cjk_ratio = sampled_cjk / sampled_chars
    est_cjk = int(n * cjk_ratio)
    return est_cjk + max(0, n - est_cjk) // 4 + 1


def compress_log(text: str) -> str:
    """Compress verbose terminal logs for inline preview (never mutates full disk spillover).

    - Strips ANSI color/control escape sequences.
    - Collapses consecutive identical lines.
    - Collapses consecutive numeric-progress lines (identical once digits -> '#').
    - Trims long Python tracebacks (header + last 3 frames + exception) and JS stacks (first 3 frames).
    """
    if not text:
        return text
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    raw_lines = cleaned.splitlines()
    if len(raw_lines) <= 8:
        return cleaned

    # Pass 1: compress long Python tracebacks & JS stacks
    stage1: list[str] = []
    i = 0
    total = len(raw_lines)
    while i < total:
        ln = raw_lines[i]
        if ln.startswith("Traceback (most recent call last):"):
            tb_block = [ln]
            j = i + 1
            while j < total and (raw_lines[j].startswith("  ") or raw_lines[j].startswith("\t") or not raw_lines[j].strip()):
                tb_block.append(raw_lines[j])
                j += 1
            if j < total:
                tb_block.append(raw_lines[j])
                j += 1
            frame_indices = [idx for idx, line in enumerate(tb_block) if _PY_FRAME_LINE_RE.match(line)]
            if len(frame_indices) > 3:
                keep_from = frame_indices[-3]
                omitted = len(frame_indices) - 3
                stage1.append(tb_block[0])
                stage1.append(f"  ... [已折叠 {omitted} 层中间栈帧] ...")
                stage1.extend(tb_block[keep_from:])
            else:
                stage1.extend(tb_block)
            i = j
            continue

        if _JS_STACK_LINE_RE.match(ln):
            js_frames = [ln]
            j = i + 1
            while j < total and _JS_STACK_LINE_RE.match(raw_lines[j]):
                js_frames.append(raw_lines[j])
                j += 1
            if len(js_frames) > 3:
                stage1.extend(js_frames[:3])
                stage1.append(f"    ... [已折叠 {len(js_frames) - 3} 行 JS 调用栈]")
            else:
                stage1.extend(js_frames)
            i = j
            continue

        stage1.append(ln)
        i += 1

    # Pass 2: collapse consecutive exact duplicates
    stage2: list[str] = []
    i = 0
    n1 = len(stage1)
    while i < n1:
        cur = stage1[i]
        run = 1
        while i + run < n1 and stage1[i + run] == cur:
            run += 1
        stage2.append(cur)
        if run > 2:
            stage2.append(f"[上一行重复 {run - 1} 次]")
        elif run == 2:
            stage2.append(cur)
        i += run

    # Pass 3: collapse >= 4 consecutive lines whose only difference is digits (progress bars / timestamps)
    out: list[str] = []
    i = 0
    n2 = len(stage2)
    while i < n2:
        skel = _DIGITS_RE.sub("#", stage2[i])
        run = 1
        while i + run < n2 and _DIGITS_RE.sub("#", stage2[i + run]) == skel:
            run += 1
        if run >= 4 and "#" in skel:
            out.append(stage2[i])
            out.append(f"[相似行 ×{run - 2}，已折叠]")
            out.append(stage2[i + run - 1])
        else:
            out.extend(stage2[i : i + run])
        i += run

    return "\n".join(out)
