from __future__ import annotations

from . import __version__


def render_console_html() -> str:
    """Render the Gemini-Desktop-inspired dark/light local control console (zero external CDN deps)."""
    return _CONSOLE_HTML.replace("__WMG_VERSION__", __version__)


_CONSOLE_HTML = r"""<!doctype html>
<html lang="zh-CN" data-theme="dark">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <link rel="icon" type="image/png" sizes="256x256" href="/ui/icon.png?v=__WMG_VERSION__" />
  <link rel="icon" type="image/x-icon" href="/favicon.ico?v=__WMG_VERSION__" />
  <link rel="manifest" href="/ui/manifest.json" />
  <title>WinMCP Guard</title>
  <script>
    (function () {
      try {
        var saved = localStorage.getItem("wmg_theme");
        var theme = saved === "light" || saved === "dark"
          ? saved
          : (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
        document.documentElement.setAttribute("data-theme", theme);
      } catch (_) {}
    })();
  </script>
  <style>
    :root {
      --font-sans: "Segoe UI Variable Text", "Segoe UI", "PingFang SC", "Microsoft YaHei UI", system-ui, -apple-system, sans-serif;
      --font-mono: "Cascadia Code", "JetBrains Mono", "Consolas", monospace;

      --text-heading: 18px;
      --text-body: 14px;
      --text-sm: 13px;

      --bg-sidebar: #1e1f20;
      --bg-canvas: #0e0f12;
      --bg-surface: #1b1c20;
      --bg-surface-elevated: #22242a;
      --bg-hover: rgba(255, 255, 255, 0.06);
      --bg-active-pill: #2b2d33;
      --bg-segment: rgba(255, 255, 255, 0.05);
      --bg-segment-active: #2e313a;
      --bg-input: #1e1f24;
      --bg-code: #141519;

      --border-subtle: rgba(255, 255, 255, 0.08);
      --border-strong: rgba(255, 255, 255, 0.14);

      --text-primary: #e8eaed;
      --text-secondary: #a2a8b0;
      --text-muted: #808690;

      --accent: #8ab4f8;
      --accent-soft: rgba(138, 180, 248, 0.14);
      --accent-contrast: #0b1324;

      --status-ok: #34d399;
      --status-ok-soft: rgba(52, 211, 153, 0.14);
      --status-warn: #fbbf24;
      --status-warn-soft: rgba(251, 191, 36, 0.14);
      --status-danger: #f87171;
      --status-danger-soft: rgba(248, 113, 113, 0.14);
      --status-info: #93c5fd;

      --nebula-primary: rgba(34, 70, 178, 0.34);
      --nebula-secondary: rgba(18, 35, 92, 0.18);
      --shadow-capsule: 0 12px 40px rgba(0, 0, 0, 0.42), 0 1px 0 rgba(255, 255, 255, 0.05) inset;
      --shadow-popover: 0 14px 36px rgba(0, 0, 0, 0.48);

      --scrollbar-thumb: rgba(255, 255, 255, 0.14);
      --scrollbar-thumb-hover: rgba(255, 255, 255, 0.28);

      --sidebar-width: 260px;
      --ease-out: cubic-bezier(0.22, 1, 0.36, 1);
      color-scheme: dark;
    }

    html[data-theme="light"] {
      color-scheme: light;
      --bg-sidebar: #f6f7f9;
      --bg-canvas: #ffffff;
      --bg-surface: #ffffff;
      --bg-surface-elevated: #f8fafd;
      --bg-hover: rgba(15, 23, 42, 0.05);
      --bg-active-pill: #e9eef6;
      --bg-segment: rgba(15, 23, 42, 0.05);
      --bg-segment-active: #ffffff;
      --bg-input: #ffffff;
      --bg-code: #f5f7fa;

      --border-subtle: rgba(15, 23, 42, 0.08);
      --border-strong: rgba(15, 23, 42, 0.15);

      --text-primary: #1f1f1f;
      --text-secondary: #52575e;
      --text-muted: #686e76;

      --accent: #1a73e8;
      --accent-soft: rgba(26, 115, 232, 0.1);
      --accent-contrast: #ffffff;

      --status-ok: #0f8a5f;
      --status-ok-soft: rgba(15, 138, 95, 0.1);
      --status-warn: #b4690e;
      --status-warn-soft: rgba(180, 105, 14, 0.11);
      --status-danger: #c62828;
      --status-danger-soft: rgba(198, 40, 40, 0.1);
      --status-info: #1a73e8;

      --nebula-primary: rgba(173, 211, 255, 0.46);
      --nebula-secondary: rgba(210, 232, 255, 0.24);
      --shadow-capsule: 0 10px 32px rgba(24, 68, 148, 0.08), 0 1px 3px rgba(15, 23, 42, 0.05);
      --shadow-popover: 0 12px 32px rgba(15, 23, 42, 0.12);

      --scrollbar-thumb: rgba(15, 23, 42, 0.16);
      --scrollbar-thumb-hover: rgba(15, 23, 42, 0.30);
    }

    *, *::before, *::after {
      box-sizing: border-box;
      scrollbar-width: thin;
      scrollbar-color: var(--scrollbar-thumb) transparent;
    }

    ::-webkit-scrollbar {
      width: 6px;
      height: 6px;
    }

    ::-webkit-scrollbar-track {
      background: transparent;
    }

    ::-webkit-scrollbar-thumb {
      background: var(--scrollbar-thumb);
      border-radius: 999px;
    }

    ::-webkit-scrollbar-thumb:hover {
      background: var(--scrollbar-thumb-hover);
    }

    ::-webkit-scrollbar-button {
      display: none;
      width: 0;
      height: 0;
    }

    ::-webkit-scrollbar-corner {
      background: transparent;
    }

    html, body {
      margin: 0;
      padding: 0;
      height: 100%;
      width: 100%;
      overflow: hidden;
      font-family: var(--font-sans);
      font-size: var(--text-body);
      line-height: 1.55;
      color: var(--text-primary);
      background: var(--bg-canvas);
      -webkit-font-smoothing: antialiased;
      text-rendering: optimizeLegibility;
    }

    button, input, textarea {
      font-family: inherit;
      font-size: inherit;
      color: inherit;
    }

    button {
      border: none;
      background: transparent;
      cursor: pointer;
    }

    button:focus-visible, input:focus-visible, textarea:focus-visible {
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }

    .tabular, .topbar-status-text, .tool-tag, .toast-msg, .activity-detail, .step-note {
      font-variant-numeric: tabular-nums;
    }

    /* ---------- App Shell ---------- */

    .app-shell {
      display: flex;
      height: 100vh;
      width: 100vw;
      overflow: hidden;
      background: var(--bg-canvas);
    }

    .sidebar-backdrop {
      opacity: 0;
      visibility: hidden;
      pointer-events: none;
      touch-action: none;
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.48);
      z-index: 30;
    }

    .sidebar {
      width: var(--sidebar-width);
      flex: 0 0 var(--sidebar-width);
      min-width: 0;
      height: 100%;
      padding: 0;
      overflow: hidden;
      position: relative;
      background: var(--bg-sidebar);
      border-right-color: var(--border-subtle);
      z-index: 40;
    }

    .sidebar::after {
      content: "";
      position: absolute;
      inset: 0 0 0 auto;
      border-right: 1px solid;
      border-right-color: inherit;
      pointer-events: none;
    }

    .sidebar-inner {
      width: var(--sidebar-width);
      min-width: var(--sidebar-width);
      height: 100%;
      overflow-y: auto;
      overflow-x: hidden;
      overscroll-behavior: contain;
      display: flex;
      flex-direction: column;
      padding: 14px 12px 12px;
    }

    @media (width > 760px) {
      .sidebar-collapsed .sidebar {
        width: 0;
        flex-basis: 0;
        border-right-color: transparent;
      }
      .sidebar-collapsed .sidebar-inner { opacity: 0; }
      .app-shell:not(.sidebar-collapsed) .expand-sidebar-btn {
        width: 0;
        margin-right: -8px;
        opacity: 0;
        pointer-events: none;
      }
    }

    @media (width > 760px) and (prefers-reduced-motion: no-preference) {
      .app-shell .sidebar {
        transition: flex-basis 260ms, width 260ms, border-right-color 260ms, background-color 180ms;
        transition-timing-function: cubic-bezier(0.22, 1, 0.36, 1);
      }
      .sidebar-collapsed .sidebar {
        transition-duration: 190ms;
        transition-timing-function: cubic-bezier(0.4, 0, 0.2, 1);
      }
      .sidebar-inner { transition: opacity 190ms ease-out 30ms; }
      .sidebar-entering .sidebar-inner {
        animation: sidebar-in 260ms cubic-bezier(0.22, 1, 0.36, 1);
      }
      @keyframes sidebar-in {
        from { transform: translateX(-16px); }
        to { transform: translateX(0); }
      }
      .sidebar-collapsed .sidebar-inner {
        transform: translateX(-12px);
        transition: transform 130ms ease-in, opacity 130ms ease-in;
      }
      .app-shell .expand-sidebar-btn {
        transition: width 190ms var(--ease-out), margin-right 190ms var(--ease-out),
          opacity 150ms ease-out 30ms, transform 190ms var(--ease-out), background-color 160ms, color 160ms;
      }
      .app-shell:not(.sidebar-collapsed) .expand-sidebar-btn {
        transform: scale(0.8);
        transition-delay: 0s;
      }
    }

    .sidebar-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 4px 6px 14px;
      gap: 8px;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }

    .brand-mark {
      width: 24px;
      height: 24px;
      flex: 0 0 24px;
    }

    .brand-name {
      font-size: 16px;
      font-weight: 600;
      letter-spacing: -0.02em;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .sidebar-top-actions {
      display: flex;
      align-items: center;
      gap: 2px;
      flex-shrink: 0;
    }

    .icon-btn {
      width: 34px;
      height: 34px;
      border-radius: 999px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      color: var(--text-secondary);
      transition: background-color 160ms var(--ease-out), color 160ms var(--ease-out);
    }

    .icon-btn:hover {
      background: var(--bg-hover);
      color: var(--text-primary);
    }

    .icon-btn svg {
      width: 18px;
      height: 18px;
    }

    .nav-list {
      display: flex;
      flex-direction: column;
      gap: 2px;
      margin-bottom: 16px;
    }

    .nav-item {
      position: relative;
      width: 100%;
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 9px 12px;
      border-radius: 999px;
      font-size: var(--text-body);
      font-weight: 400;
      color: var(--text-secondary);
      text-align: left;
      transition: background-color 160ms var(--ease-out), color 160ms var(--ease-out);
    }

    .nav-item::before {
      content: "";
      position: absolute;
      left: 3px;
      width: 3px;
      height: 18px;
      border-radius: 3px;
      background: currentColor;
      opacity: 0;
    }
    .nav-item.active::before { opacity: 1; color: var(--accent); }

    .nav-item svg {
      width: 18px;
      height: 18px;
      flex-shrink: 0;
    }

    .nav-item:hover {
      background: var(--bg-hover);
      color: var(--text-primary);
    }

    .nav-item.active {
      background: var(--bg-active-pill);
      color: var(--text-primary);
      font-weight: 500;
    }

    .nav-item-count {
      margin-left: auto;
      font-size: var(--text-sm);
      color: var(--text-muted);
      font-variant-numeric: tabular-nums;
    }

    .sidebar-section-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 8px 12px 6px;
      font-size: var(--text-sm);
      font-weight: 500;
      color: var(--text-muted);
    }

    .task-history {
      flex: 1;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 2px;
      padding-right: 2px;
      margin-bottom: 10px;
    }

    .task-history-empty {
      padding: 10px 12px;
      font-size: var(--text-sm);
      color: var(--text-muted);
    }

    .sidebar-section-actions {
      display: flex;
      align-items: center;
      gap: 2px;
    }

    .task-row-wrap {
      position: relative;
      display: flex;
      align-items: center;
      border-radius: 12px;
      transition: background-color 150ms var(--ease-out);
    }

    .task-row-wrap:hover {
      background: var(--bg-hover);
    }

    .task-row-wrap.active {
      background: var(--bg-active-pill);
    }

    .task-row {
      flex: 1;
      min-width: 0;
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 8px 10px 8px 12px;
      border-radius: 12px;
      color: var(--text-secondary);
      text-align: left;
      transition: color 150ms var(--ease-out);
    }

    .task-row-wrap:hover .task-row,
    .task-row-wrap.active .task-row {
      color: var(--text-primary);
    }

    .task-row-wrap.active .task-row {
      font-weight: 500;
    }

    .task-del-btn {
      width: 26px;
      height: 26px;
      margin-right: 4px;
      border-radius: 999px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      color: var(--text-muted);
      opacity: 0;
      flex-shrink: 0;
      transition: opacity 140ms var(--ease-out), background-color 140ms var(--ease-out), color 140ms var(--ease-out);
    }

    .task-row-wrap:hover .task-del-btn,
    .task-row-wrap:focus-within .task-del-btn {
      opacity: 1;
    }

    .task-del-btn:hover {
      background: var(--status-danger-soft);
      color: var(--status-danger);
    }

    .task-del-btn svg {
      width: 14px;
      height: 14px;
    }

    .status-dot {
      width: 7px;
      height: 7px;
      border-radius: 999px;
      flex-shrink: 0;
      background: var(--text-muted);
    }

    .status-dot.active { background: var(--accent); }
    .status-dot.completed { background: var(--status-ok); }
    .status-dot.paused { background: var(--text-muted); }
    .status-dot.killed { background: var(--status-danger); }
    .status-dot.pending { background: var(--status-warn); }

    .task-row-title {
      flex: 1;
      min-width: 0;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      font-size: var(--text-body);
    }

    .task-row-meta {
      font-size: var(--text-sm);
      color: var(--text-muted);
      flex-shrink: 0;
      font-variant-numeric: tabular-nums;
    }

    .sidebar-close-pref {
      padding: 4px 4px 6px;
    }

    .close-pref-btn {
      width: 100%;
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 6px 10px;
      border-radius: 10px;
      font-size: 12px;
      color: var(--text-muted);
      background: transparent;
      text-align: left;
      transition: background-color 150ms var(--ease-out), color 150ms var(--ease-out);
    }

    .close-pref-btn:hover {
      background: var(--bg-hover);
      color: var(--text-secondary);
    }

    .close-pref-dot {
      width: 6px;
      height: 6px;
      border-radius: 999px;
      background: var(--text-muted);
      flex-shrink: 0;
      transition: background-color 150ms var(--ease-out);
    }

    .close-pref-btn.active .close-pref-dot {
      background: var(--status-ok);
    }

    .sidebar-footer {
      border-top: 1px solid var(--border-subtle);
      padding: 10px 6px 2px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }

    .footer-actions {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-shrink: 0;
    }

    .quit-pill {
      padding: 6px 10px;
      border-radius: 999px;
      font-size: var(--text-sm);
      font-weight: 500;
      color: var(--text-secondary);
      background: var(--bg-surface-elevated);
      border: 1px solid var(--border-subtle);
      display: inline-flex;
      align-items: center;
      flex-shrink: 0;
      transition: background-color 160ms var(--ease-out), color 160ms var(--ease-out), border-color 160ms var(--ease-out);
    }

    .quit-pill:hover {
      background: var(--status-danger-soft);
      color: var(--status-danger);
      border-color: var(--status-danger);
    }

    .guard-identity {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }

    .guard-avatar {
      width: 30px;
      height: 30px;
      border-radius: 999px;
      background: var(--accent-soft);
      color: var(--accent);
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }

    .guard-avatar.killed {
      background: var(--status-danger-soft);
      color: var(--status-danger);
    }

    .guard-meta {
      min-width: 0;
    }

    .guard-title {
      font-size: var(--text-body);
      font-weight: 500;
      line-height: 1.25;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .guard-sub {
      font-size: var(--text-sm);
      color: var(--text-muted);
      line-height: 1.25;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .kill-pill {
      padding: 6px 12px;
      border-radius: 999px;
      font-size: var(--text-sm);
      font-weight: 500;
      color: var(--status-danger);
      background: var(--status-danger-soft);
      flex-shrink: 0;
      transition: background-color 160ms var(--ease-out), color 160ms var(--ease-out);
    }

    .kill-pill:hover {
      background: var(--status-danger);
      color: #ffffff;
    }

    .kill-pill.resume {
      color: var(--status-ok);
      background: var(--status-ok-soft);
    }

    .kill-pill.resume:hover {
      background: var(--status-ok);
      color: #ffffff;
    }

    /* ---------- Main Stage ---------- */

    .main-stage {
      flex: 1;
      min-width: 0;
      height: 100%;
      position: relative;
      display: flex;
      flex-direction: column;
      overflow: hidden;
      background: var(--bg-canvas);
      isolation: isolate;
    }

    .main-stage::before {
      content: "";
      position: absolute;
      inset: 0;
      pointer-events: none;
      z-index: -1;
      background:
        radial-gradient(ellipse 62% 52% at 50% 42%, var(--nebula-primary), var(--nebula-secondary) 52%, transparent 78%);
      transition: opacity 240ms var(--ease-out);
    }

    .stage-topbar {
      height: 54px;
      flex: 0 0 54px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 0 20px;
      gap: 12px;
    }

    .topbar-left {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
    }

    .expand-sidebar-btn {
      flex-shrink: 0;
      overflow: hidden;
    }

    .expand-sidebar-btn svg { flex-shrink: 0; }

    .topbar-status-text {
      font-size: var(--text-sm);
      color: var(--text-secondary);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .topbar-right {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-shrink: 0;
    }

    .ghost-action {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: var(--text-sm);
      color: var(--text-secondary);
      transition: background-color 160ms var(--ease-out), color 160ms var(--ease-out);
    }

    .ghost-action:hover {
      background: var(--bg-hover);
      color: var(--text-primary);
    }

    .ghost-action svg {
      width: 15px;
      height: 15px;
    }

    .ghost-action.pause-active {
      background: var(--status-warn-soft);
      color: var(--status-warn);
      font-weight: 500;
    }

    /* ---------- AI Pause Gate Banner ---------- */

    .pause-banner {
      display: none;
      padding: 0 24px 8px;
    }

    .pause-banner.open {
      display: block;
    }

    .pause-banner-inner {
      max-width: 1040px;
      margin: 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      flex-wrap: wrap;
      padding: 12px 18px;
      border-radius: 18px;
      background: var(--status-warn-soft);
      border: 1px solid var(--status-warn);
    }

    .pause-banner-copy {
      min-width: 0;
      flex: 1;
    }

    .pause-banner-title {
      font-size: var(--text-body);
      font-weight: 600;
      color: var(--text-primary);
    }

    .pause-banner-sub {
      font-size: var(--text-sm);
      color: var(--text-secondary);
      margin-top: 2px;
      word-break: break-word;
    }

    /* ---------- Tunnel Status Alert Banner ---------- */

    .tunnel-banner {
      display: none;
      padding: 0 24px 8px;
    }

    .tunnel-banner.open {
      display: block;
    }

    .tunnel-banner-inner {
      max-width: 1040px;
      margin: 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      flex-wrap: wrap;
      padding: 12px 18px;
      border-radius: 18px;
      background: var(--status-danger-soft);
      border: 1px solid var(--status-danger);
    }

    .tunnel-banner.is-warn .tunnel-banner-inner {
      background: var(--status-warn-soft);
      border-color: var(--status-warn);
    }

    .tunnel-banner-copy {
      min-width: 0;
      flex: 1;
    }

    .tunnel-banner-title {
      font-size: var(--text-body);
      font-weight: 600;
      color: var(--text-primary);
    }

    .tunnel-banner-sub {
      font-size: var(--text-sm);
      color: var(--text-secondary);
      margin-top: 3px;
      line-height: 1.5;
      word-break: break-word;
    }

    .tunnel-banner-actions {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      flex-shrink: 0;
    }

    .kv-value.is-starting {
      color: var(--status-warn);
    }

    .kv-value.is-error {
      color: var(--status-danger);
      font-weight: 600;
    }

    .tunnel-inline-alert {
      margin-top: 10px;
      padding: 12px 14px;
      border-radius: 14px;
      background: var(--status-danger-soft);
      border: 1px solid var(--status-danger);
      font-size: var(--text-sm);
      line-height: 1.55;
      color: var(--text-primary);
    }

    .tunnel-inline-alert.is-warn {
      background: var(--status-warn-soft);
      border-color: var(--status-warn);
    }

    .tunnel-inline-alert-title {
      font-weight: 600;
      margin-bottom: 3px;
    }

    .tunnel-inline-alert-hint {
      color: var(--text-secondary);
      word-break: break-word;
    }

    .tunnel-inline-alert-raw {
      margin-top: 6px;
      font-family: var(--font-mono);
      font-size: 12px;
      color: var(--text-muted);
      word-break: break-all;
    }

    /* ---------- Auto-Update Banner ---------- */

    .update-banner {
      display: none;
      padding: 0 24px 8px;
    }

    .update-banner.open {
      display: block;
    }

    .update-banner-inner {
      max-width: 1040px;
      margin: 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      flex-wrap: wrap;
      padding: 12px 18px;
      border-radius: 18px;
      background: var(--accent-soft);
      border: 1px solid var(--accent);
    }

    .update-banner-copy {
      min-width: 0;
      flex: 1;
    }

    .update-banner-title {
      font-size: var(--text-body);
      font-weight: 600;
      color: var(--text-primary);
    }

    .update-banner-sub {
      font-size: var(--text-sm);
      color: var(--text-secondary);
      margin-top: 2px;
      word-break: break-word;
    }

    .update-banner-actions {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      flex-shrink: 0;
    }

    a.btn-secondary {
      display: inline-flex;
      align-items: center;
      text-decoration: none;
    }

    /* ---------- Synced Approval Banner ---------- */

    .approval-tray {
      padding: 0 24px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    .approval-tray:empty {
      display: none;
    }

    .approval-card {
      max-width: 920px;
      width: 100%;
      margin: 0 auto 8px;
      background: var(--bg-surface);
      border: 1px solid var(--status-warn);
      border-radius: 20px;
      padding: 16px 20px;
      box-shadow: var(--shadow-capsule);
    }

    .approval-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 6px;
    }

    .approval-title {
      font-size: var(--text-body);
      font-weight: 600;
      color: var(--text-primary);
    }

    .approval-timer {
      font-size: var(--text-sm);
      font-weight: 600;
      color: var(--status-warn);
      font-variant-numeric: tabular-nums;
    }

    .approval-reason {
      font-size: var(--text-sm);
      color: var(--text-secondary);
      margin: 0 0 10px;
    }

    .approval-code {
      font-family: var(--font-mono);
      font-size: var(--text-sm);
      background: var(--bg-code);
      border: 1px solid var(--border-subtle);
      border-radius: 12px;
      padding: 10px 12px;
      max-height: 150px;
      overflow: auto;
      white-space: pre-wrap;
      word-break: break-word;
      margin: 0 0 12px;
    }

    .approval-actions {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }

    .btn-primary {
      padding: 8px 16px;
      border-radius: 999px;
      background: var(--accent);
      color: var(--accent-contrast);
      font-size: var(--text-sm);
      font-weight: 500;
      transition: opacity 160ms var(--ease-out), transform 160ms var(--ease-out);
    }

    .btn-primary:hover {
      opacity: 0.92;
    }

    .btn-secondary {
      padding: 8px 14px;
      border-radius: 999px;
      background: var(--bg-active-pill);
      color: var(--text-primary);
      font-size: var(--text-sm);
      font-weight: 500;
      transition: background-color 160ms var(--ease-out);
    }

    .btn-secondary:hover {
      background: var(--bg-hover);
    }

    .btn-danger {
      padding: 8px 14px;
      border-radius: 999px;
      background: var(--status-danger-soft);
      color: var(--status-danger);
      font-size: var(--text-sm);
      font-weight: 500;
      transition: background-color 160ms var(--ease-out), color 160ms var(--ease-out);
    }

    .btn-danger:hover {
      background: var(--status-danger);
      color: #ffffff;
    }

    /* ---------- View Container ---------- */

    .stage-body {
      flex: 1;
      min-height: 0;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
    }

    .view-panel {
      display: none;
      flex: 1;
      min-height: 0;
      flex-direction: column;
    }

    .view-panel.active {
      display: flex;
    }

    /* ---------- Idle / Start View (Gemini Desktop Signature Composition) ---------- */

    .idle-stage {
      flex: 1;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      padding: 24px 24px 64px;
      width: 100%;
    }

    .idle-heading {
      margin: 0 0 28px;
      font-size: clamp(1.75rem, 2.8vw, 2.25rem);
      font-weight: 400;
      letter-spacing: -0.025em;
      color: var(--text-primary);
      text-align: center;
    }

    .capsule-composer {
      width: 100%;
      max-width: 680px;
      background: var(--bg-input);
      border: 1px solid var(--border-subtle);
      border-radius: 26px;
      padding: 16px 18px 12px;
      box-shadow: var(--shadow-capsule);
      transition: border-color 180ms var(--ease-out), box-shadow 180ms var(--ease-out);
    }

    .capsule-composer:focus-within {
      border-color: var(--accent);
      box-shadow: 0 0 0 3px var(--accent-soft), var(--shadow-capsule);
    }

    .capsule-textarea {
      width: 100%;
      border: none;
      background: transparent;
      resize: none;
      outline: none;
      font-size: var(--text-body);
      line-height: 1.55;
      color: var(--text-primary);
      min-height: 44px;
      max-height: 160px;
    }

    .capsule-textarea:focus, .capsule-textarea:focus-visible {
      outline: none;
    }

    .capsule-textarea::placeholder {
      color: var(--text-muted);
    }

    .capsule-toolbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-top: 8px;
    }

    .capsule-tools-left, .capsule-tools-right {
      display: flex;
      align-items: center;
      gap: 6px;
    }

    .capsule-chip-btn {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 6px 12px;
      border-radius: 999px;
      background: var(--bg-hover);
      color: var(--text-secondary);
      font-size: var(--text-sm);
      transition: background-color 160ms var(--ease-out), color 160ms var(--ease-out);
    }

    .capsule-chip-btn:hover {
      background: var(--bg-active-pill);
      color: var(--text-primary);
    }

    .capsule-chip-btn svg {
      width: 15px;
      height: 15px;
    }

    .send-circle {
      width: 36px;
      height: 36px;
      border-radius: 999px;
      background: var(--accent);
      color: var(--accent-contrast);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      transition: opacity 160ms var(--ease-out), transform 160ms var(--ease-out);
    }

    .send-circle:enabled:hover {
      opacity: 0.9;
    }

    .send-circle svg {
      width: 17px;
      height: 17px;
    }

    /* Segmented Control (Mode Switcher styled like Gemini Chat | Task toggle) */
    .segmented-control {
      display: inline-flex;
      align-items: center;
      padding: 4px;
      border-radius: 999px;
      background: var(--bg-segment);
      border: 1px solid var(--border-subtle);
      gap: 2px;
      flex-wrap: wrap;
      justify-content: center;
    }

    .idle-mode-wrap {
      margin-top: 18px;
    }

    .seg-btn {
      padding: 6px 14px;
      border-radius: 999px;
      font-size: var(--text-sm);
      font-weight: 500;
      color: var(--text-secondary);
      transition: background-color 160ms var(--ease-out), color 160ms var(--ease-out), box-shadow 160ms var(--ease-out);
    }

    .seg-btn:hover {
      color: var(--text-primary);
    }

    .segmented-control, .mode-mini-seg { position: relative; isolation: isolate; }
    .seg-indicator {
      position: absolute;
      top: 0;
      left: 0;
      z-index: -1;
      pointer-events: none;
      border-radius: 999px;
      background: var(--bg-segment-active);
      box-shadow: 0 2px 8px rgba(0, 0, 0, 0.14);
    }
    .seg-btn.active { color: var(--text-primary); }

    .idle-suggestions {
      margin-top: 30px;
      width: 100%;
      max-width: 440px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }

    .suggestion-row {
      width: 100%;
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 10px 14px;
      border-radius: 14px;
      color: var(--text-secondary);
      font-size: var(--text-body);
      text-align: left;
      transition: background-color 160ms var(--ease-out), color 160ms var(--ease-out);
    }

    .suggestion-row:hover {
      background: var(--bg-hover);
      color: var(--text-primary);
    }

    .suggestion-row svg {
      width: 18px;
      height: 18px;
      flex-shrink: 0;
      color: var(--text-muted);
    }

    /* ---------- Active Task Live Workspace ---------- */

    .task-workspace {
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      width: 100%;
      max-width: 1040px;
      margin: 0 auto;
      padding: 4px 28px 18px;
    }

    .task-header {
      padding: 8px 0 18px;
      border-bottom: 1px solid var(--border-subtle);
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 16px;
    }

    .task-header-main {
      min-width: 0;
      flex: 1;
    }

    .task-title {
      margin: 0 0 6px;
      font-size: clamp(1.35rem, 2vw, 1.65rem);
      font-weight: 500;
      letter-spacing: -0.02em;
      color: var(--text-primary);
    }

    .task-focus-line {
      margin: 0;
      font-size: var(--text-body);
      color: var(--text-secondary);
      max-width: 65ch;
    }

    .task-header-actions {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-shrink: 0;
    }

    .progress-track {
      margin-top: 12px;
      height: 3px;
      width: 100%;
      max-width: 420px;
      border-radius: 999px;
      background: var(--border-subtle);
      overflow: hidden;
    }

    .progress-fill {
      height: 100%;
      border-radius: 999px;
      background: var(--accent);
      transition: width 240ms var(--ease-out), background-color 240ms var(--ease-out);
    }

    .progress-fill.completed {
      background: var(--status-ok);
    }

    .task-columns {
      flex: 1;
      min-height: 0;
      display: grid;
      grid-template-columns: minmax(260px, 0.9fr) minmax(320px, 1.45fr);
      gap: 32px;
      padding: 20px 0 16px;
      overflow: hidden;
    }

    .task-col {
      min-height: 0;
      overflow-y: auto;
      padding-right: 6px;
    }

    .col-heading {
      margin: 0 0 12px;
      font-size: var(--text-heading);
      font-weight: 500;
      letter-spacing: -0.015em;
      color: var(--text-primary);
      display: flex;
      align-items: baseline;
      justify-content: space-between;
    }

    .col-heading-meta {
      font-size: var(--text-sm);
      font-weight: 400;
      color: var(--text-muted);
      font-variant-numeric: tabular-nums;
    }

    .step-list {
      list-style: none;
      margin: 0 0 22px;
      padding: 0;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    .step-item {
      display: flex;
      align-items: flex-start;
      gap: 10px;
      font-size: var(--text-body);
      color: var(--text-primary);
    }

    .step-item.done {
      color: var(--text-secondary);
    }

    .step-marker {
      width: 18px;
      height: 18px;
      margin-top: 2px;
      flex-shrink: 0;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      color: var(--text-muted);
    }

    .step-item.done .step-marker { color: var(--status-ok); }
    .step-item.in_progress .step-marker { color: var(--accent); }
    .step-item.blocked .step-marker { color: var(--status-warn); }

    .step-note {
      display: block;
      font-size: var(--text-sm);
      color: var(--text-muted);
      margin-top: 2px;
    }

    .memory-group {
      border-top: 1px solid var(--border-subtle);
      padding-top: 14px;
      margin-top: 14px;
    }

    .memory-heading {
      margin: 0 0 8px;
      font-size: var(--text-body);
      font-weight: 500;
      color: var(--text-secondary);
    }

    .memory-list {
      margin: 0;
      padding-left: 18px;
      display: flex;
      flex-direction: column;
      gap: 6px;
      font-size: var(--text-body);
      color: var(--text-primary);
    }

    .memory-list.mono {
      font-family: var(--font-mono);
      font-size: var(--text-sm);
      word-break: break-all;
    }

    /* Live Timeline & Conversational Bubbles */
    .timeline {
      display: flex;
      flex-direction: column;
      gap: 14px;
    }

    .timeline-entry {
      padding-left: 14px;
      border-left: 2px solid var(--border-strong);
      content-visibility: auto;
    }

    .timeline-entry.kind-blocker {
      border-left-color: var(--status-warn);
    }

    .timeline-entry.kind-complete {
      border-left-color: var(--status-ok);
    }

    .timeline-entry.kind-system {
      border-left-color: var(--status-warn);
    }

    .chat-bubble-row {
      display: flex;
      flex-direction: column;
      content-visibility: auto;
    }

    .chat-bubble-row.user {
      align-items: flex-end;
    }

    .chat-bubble-row.ai {
      align-items: flex-start;
    }

    .chat-bubble {
      max-width: 90%;
      padding: 12px 16px;
      border-radius: 20px;
      font-size: var(--text-body);
      line-height: 1.6;
      white-space: pre-wrap;
      word-break: break-word;
    }

    .chat-bubble-row.user .chat-bubble {
      background: var(--accent-soft);
      border: 1px solid var(--border-subtle);
      color: var(--text-primary);
      border-bottom-right-radius: 6px;
    }

    .chat-bubble-row.ai .chat-bubble {
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
      color: var(--text-primary);
      border-bottom-left-radius: 6px;
      box-shadow: 0 2px 10px rgba(0, 0, 0, 0.08);
    }

    .chat-bubble-meta {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: var(--text-sm);
      color: var(--text-muted);
      margin-bottom: 5px;
    }

    .ai-spark-mini {
      width: 15px;
      height: 15px;
      flex-shrink: 0;
    }

    .mode-mini-seg {
      display: inline-flex;
      padding: 2px;
      border-radius: 999px;
      background: var(--bg-segment);
      border: 1px solid var(--border-subtle);
      gap: 2px;
    }

    .mode-mini-btn {
      padding: 4px 10px;
      border-radius: 999px;
      font-size: var(--text-sm);
      color: var(--text-secondary);
      transition: background-color 150ms var(--ease-out), color 150ms var(--ease-out);
    }

    .mode-mini-btn.active {
      color: var(--text-primary);
    }

    .timeline-meta {
      display: flex;
      align-items: center;
      gap: 10px;
      font-size: var(--text-sm);
      color: var(--text-muted);
      margin-bottom: 3px;
    }

    .timeline-phase {
      color: var(--text-secondary);
      font-weight: 500;
    }

    .timeline-delivery {
      color: var(--status-ok);
    }

    .timeline-delivery.queued {
      color: var(--status-warn);
    }

    .timeline-msg {
      margin: 0;
      font-size: var(--text-body);
      color: var(--text-primary);
      white-space: pre-wrap;
      word-break: break-word;
      max-width: 65ch;
    }

    .steering-dock {
      padding-top: 10px;
      display: flex;
      justify-content: center;
    }

    .steering-dock .capsule-composer {
      max-width: 100%;
    }

    /* ---------- Secondary Views (Activity, Access, Connect) ---------- */

    .content-sheet {
      width: 100%;
      max-width: 960px;
      margin: 0 auto;
      padding: 8px 28px 40px;
      display: flex;
      flex-direction: column;
      gap: 24px;
    }

    .sheet-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 14px;
      padding-bottom: 14px;
      border-bottom: 1px solid var(--border-subtle);
    }

    .sheet-title {
      margin: 0;
      font-size: clamp(1.35rem, 2vw, 1.65rem);
      font-weight: 500;
      letter-spacing: -0.02em;
    }

    .sheet-sub {
      margin: 4px 0 0;
      font-size: var(--text-body);
      color: var(--text-secondary);
    }

    .stats-inline {
      display: flex;
      align-items: center;
      gap: 18px;
      flex-wrap: wrap;
      font-size: var(--text-sm);
      color: var(--text-secondary);
      font-variant-numeric: tabular-nums;
    }

    .stat-val {
      color: var(--text-primary);
      font-weight: 600;
      margin-left: 4px;
    }

    .activity-list {
      display: flex;
      flex-direction: column;
    }

    .activity-row {
      display: grid;
      grid-template-columns: 74px 140px 84px 1fr;
      gap: 12px;
      padding: 11px 8px;
      border-bottom: 1px solid var(--border-subtle);
      align-items: baseline;
      content-visibility: auto;
    }

    .activity-time {
      font-family: var(--font-mono);
      font-size: var(--text-sm);
      color: var(--text-muted);
      font-variant-numeric: tabular-nums;
    }

    .activity-tool {
      font-family: var(--font-mono);
      font-size: var(--text-sm);
      color: var(--text-primary);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .activity-outcome {
      font-size: var(--text-sm);
      font-weight: 500;
      color: var(--text-secondary);
    }

    .activity-outcome.allow, .activity-outcome.approved { color: var(--status-ok); }
    .activity-outcome.denied, .activity-outcome.deny, .activity-outcome.error { color: var(--status-danger); }
    .activity-outcome.pending, .activity-outcome.timeout { color: var(--status-warn); }
    .activity-outcome.redacted { color: var(--accent); }

    .activity-summary {
      font-size: var(--text-body);
      color: var(--text-primary);
      word-break: break-word;
    }

    .activity-detail {
      display: block;
      font-size: var(--text-sm);
      color: var(--text-muted);
      margin-top: 2px;
      word-break: break-word;
    }

    .section-block {
      display: flex;
      flex-direction: column;
      gap: 12px;
      padding-bottom: 22px;
      border-bottom: 1px solid var(--border-subtle);
    }

    .section-block:last-child {
      border-bottom: none;
    }

    .section-h2 {
      margin: 0;
      font-size: var(--text-heading);
      font-weight: 500;
      letter-spacing: -0.015em;
    }

    .section-desc {
      margin: 0;
      font-size: var(--text-body);
      color: var(--text-secondary);
      max-width: 65ch;
    }

    .tool-group-wrap {
      position: relative;
      border: 1px solid var(--border-strong);
      border-radius: 16px;
      background: var(--bg-surface);
      margin-top: 12px;
      overflow-wrap: anywhere;
    }

    #toolsSummary, .tool-group-count {
      padding: 3px 9px;
      border-radius: 999px;
      background-color: var(--bg-active-pill);
      color: var(--text-secondary);
      font-size: var(--text-sm);
      font-variant-numeric: tabular-nums;
    }

    #toolsSummary { margin-inline-end: auto; }
    #toolsSummary:empty { visibility: hidden; }
    .tool-group-count { white-space: nowrap; }
    .tool-group-summary {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      min-height: 54px;
      padding: 10px 14px;
      padding-inline-end: 76px;
      list-style: none;
      cursor: pointer;
      border-radius: 15px;
    }
    .tool-group-summary::-webkit-details-marker { display: none; }
    .tool-group-title { font-weight: 600; flex: 0 1 auto; }
    .tool-chevron { flex: none; rotate: -90deg; color: var(--text-secondary); }
    details[open] .tool-chevron { rotate: 0deg; }
    details.tool-group::details-content {
      interpolate-size: allow-keywords;
      overflow: clip;
      contain: layout;
    }
    details.tool-group:not([open])::details-content { block-size: 0; }

    .tool-row {
      display: flex;
      align-items: center;
      gap: 16px;
      padding: 10px 12px 10px 16px;
      border-top: 1px solid var(--border-subtle);
    }

    .tool-row:last-child { border-radius: 0 0 15px 15px; }
    .tool-row:hover { background-color: var(--bg-hover); border-color: var(--border-strong); }
    .tool-info { flex: 1; min-width: 0; }
    .tool-row[data-enabled="false"] .tool-info code { opacity: .72; }
    .tool-info code { font: 600 var(--text-body) var(--font-mono); transition: opacity 160ms ease-out; }
    .tool-info p {
      margin: 4px 0 0;
      font-size: var(--text-sm);
      color: var(--text-secondary);
    }

    .tool-tag {
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 12px;
      color: var(--text-secondary);
      background: var(--bg-active-pill);
    }

    .tool-tag.source { color: var(--accent); background: var(--accent-soft); }
    html[data-theme="light"] .tool-tag.source { color: #1557b0; background: #edf5ff; }
    .tool-tag.danger { color: var(--status-danger); background: var(--status-danger-soft); }
    #toolsWarnings:not(:empty) {
      padding: 10px 14px;
      border-radius: 12px;
      background: var(--status-warn-soft);
      color: var(--status-warn);
      white-space: pre-line;
    }
    html[data-theme="light"] #toolsWarnings:not(:empty) { color: #8a4b08; }

    #toolControls :is(.tool-row, summary, .tool-track, .tool-thumb, .tool-tag) {
      transition: background-color 160ms ease-out, border-color 160ms ease-out,
                  color 160ms ease-out, box-shadow 160ms ease-out;
    }
    #toolControls .inline-form > button { display: inline-flex; align-items: center; gap: 6px; min-height: 44px; }
    #toolControls :is(button, summary):focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; }
    #toolControls :is(button, summary):focus:not(:focus-visible) { outline: none; }
    .tool-group-summary:hover { color: var(--accent); background-color: var(--bg-hover); }
    .tool-group-switch {
      position: absolute;
      inset-inline-end: 12px;
      inset-block-start: 5px;
    }
    .tool-switch, .tool-group-switch {
      display: grid;
      place-items: center;
      padding: 0;
      width: 46px;
      height: 44px;
      flex: none;
      border-radius: 12px;
    }
    .tool-track {
      display: block;
      width: 42px;
      height: 24px;
      padding: 3px;
      border-radius: 999px;
      background: var(--text-muted);
    }

    .tool-thumb {
      display: grid;
      place-items: center;
      width: 18px;
      height: 18px;
      border-radius: 50%;
      background: var(--bg-surface);
      box-shadow: 0 1px 3px rgba(0,0,0,.22);
      translate: 0;
    }
    [aria-checked="true"] .tool-track { background-color: var(--accent); }
    [aria-checked="true"] .tool-thumb { translate: 18px; }
    [aria-checked="mixed"] .tool-track {
      background-color: var(--status-info);
      background-color: color-mix(in srgb, var(--accent) 48%, var(--text-muted));
    }
    [aria-checked="mixed"] .tool-thumb { translate: 9px; }
    [aria-checked="mixed"] .tool-thumb::after {
      content: "";
      width: 10px;
      height: 2px;
      border-radius: 2px;
      background-color: var(--accent);
    }
    #toolControls button:is(:disabled, [aria-disabled="true"]) { cursor: not-allowed; }
    #toolControls .inline-form > button:is(:disabled, [aria-disabled="true"]) { opacity: .6; }
    #toolControls .inline-form > button:enabled:not([aria-disabled="true"]):hover,
    #toolControls button:enabled:hover .tool-track { box-shadow: 0 0 0 4px var(--accent-soft); }
    #toolControls button.is-pending { cursor: progress; }
    #toolControls button.is-pending .tool-track, #toolControls .inline-form > button.is-pending {
      box-shadow: 0 0 0 2px var(--bg-surface), 0 0 0 4px var(--accent-soft);
    }
    .tool-row.is-pending { border-color: var(--accent-soft); }

    @media (prefers-reduced-motion: no-preference) {
      details.tool-group::details-content {
        transition: block-size, content-visibility, display;
        transition-duration: 240ms;
        transition-timing-function: cubic-bezier(0.22, 1, 0.36, 1);
        transition-behavior: allow-discrete;
      }
      .tool-chevron { transition: rotate 220ms var(--ease-out); }
      #toolControls .tool-thumb {
        transition: translate 280ms ease-out, scale 150ms ease-out, background-color 160ms ease-out;
        transition-timing-function: ease-out;
        transition-timing-function: linear(0, 0.42 14%, 1.07 38%, 0.98 62%, 1.01 82%, 1), ease-out, ease-out;
      }
      #toolControls button:enabled:active .tool-thumb { scale: 1.08 .91; }
      @keyframes tool-count-flash {
        35% { background-color: var(--accent-soft); color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); }
      }
      #toolControls .count-flash { animation: tool-count-flash 320ms ease-out forwards; }
    }

    .dir-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }

    .dir-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 10px 14px;
      border-radius: 14px;
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
    }

    .dir-path {
      font-family: var(--font-mono);
      font-size: var(--text-sm);
      word-break: break-all;
      color: var(--text-primary);
    }

    .inline-form {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }

    .text-input {
      flex: 1;
      min-width: 240px;
      padding: 9px 14px;
      border-radius: 999px;
      background: var(--bg-surface);
      border: 1px solid var(--border-strong);
      color: var(--text-primary);
      font-size: var(--text-body);
    }

    .code-surface {
      background: var(--bg-code);
      border: 1px solid var(--border-subtle);
      border-radius: 16px;
      padding: 14px 16px;
      font-family: var(--font-mono);
      font-size: var(--text-sm);
      line-height: 1.6;
      white-space: pre-wrap;
      word-break: break-word;
      color: var(--text-primary);
      max-height: 280px;
      overflow: auto;
      margin: 0;
    }

    .code-editor {
      width: 100%;
      min-height: 200px;
      max-height: 360px;
      resize: vertical;
      background: var(--bg-code);
      border: 1px solid var(--border-subtle);
      border-radius: 16px;
      padding: 14px 16px;
      font-family: var(--font-mono);
      font-size: var(--text-sm);
      line-height: 1.65;
      color: var(--text-primary);
      transition: border-color 160ms var(--ease-out);
    }

    .code-editor:focus {
      outline: none;
      border-color: var(--accent);
    }

    .prompt-actions {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }

    .prompt-status-note {
      font-size: var(--text-sm);
      color: var(--text-muted);
    }

    .kv-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
      padding: 12px 16px;
      border-radius: 16px;
      background: var(--bg-surface);
      border: 1px solid var(--border-subtle);
    }

    .kv-label {
      font-size: var(--text-sm);
      color: var(--text-muted);
      margin-bottom: 2px;
    }

    .kv-value {
      font-family: var(--font-mono);
      font-size: var(--text-body);
      color: var(--text-primary);
      word-break: break-all;
    }

    /* ---------- Modal for New Task ---------- */

    .modal-backdrop {
      display: none;
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.56);
      z-index: 80;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }

    .modal-backdrop.open {
      display: flex;
    }

    .modal-dialog {
      width: 100%;
      max-width: 540px;
      background: var(--bg-surface);
      border: 1px solid var(--border-strong);
      border-radius: 24px;
      padding: 22px 24px;
      box-shadow: var(--shadow-popover);
      display: flex;
      flex-direction: column;
      gap: 14px;
    }

    .modal-title {
      margin: 0;
      font-size: var(--text-heading);
      font-weight: 500;
    }

    .field-label {
      display: block;
      font-size: var(--text-sm);
      color: var(--text-secondary);
      margin-bottom: 6px;
    }

    .modal-input, .modal-textarea {
      width: 100%;
      padding: 10px 14px;
      border-radius: 14px;
      background: var(--bg-code);
      border: 1px solid var(--border-subtle);
      color: var(--text-primary);
      font-size: var(--text-body);
    }

    .modal-textarea {
      min-height: 92px;
      resize: vertical;
    }

    .modal-footer {
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      margin-top: 4px;
    }

    /* ---------- Toast Feedback ---------- */

    .toast-host {
      position: fixed;
      top: 64px;
      right: 24px;
      z-index: 90;
      display: flex;
      flex-direction: column;
      align-items: flex-end;
      gap: 8px;
      pointer-events: none;
    }

    .toast-msg {
      background: var(--bg-surface-elevated);
      color: var(--text-primary);
      border: 1px solid var(--border-strong);
      border-radius: 999px;
      padding: 9px 16px;
      font-size: var(--text-sm);
      box-shadow: var(--shadow-popover);
    }

    button:not(.tool-switch, .tool-group-switch) {
      transition: color 150ms, background-color 150ms, border-color 150ms, box-shadow 150ms,
                  opacity 150ms, scale 150ms var(--ease-out);
    }
    button:focus:not(:focus-visible) { outline: none; }
    button:focus-visible { outline-offset: 3px; }
    .task-row:focus-visible { outline-offset: -2px; }
    button.copy-button:where(:not(.suggestion-row)) { display: inline-flex; align-items: center; gap: 6px; }
    .copy-icons { display: grid; flex: none; }
    .copy-icons svg { grid-area: 1 / 1; transition: opacity 150ms; }
    :where(.copy-icons) svg { width: 16px; height: 16px; }
    .copy-check, [data-copied] .copy-icons svg:first-child { opacity: 0; }
    [data-copied] .copy-check { opacity: 1; color: inherit; }
    button[data-copied] { color: var(--status-ok); background: var(--status-ok-soft); }
    html[data-theme="light"] button[data-copied] { color: #096343; }
    button[data-failed] { color: var(--status-danger); background: var(--status-danger-soft); }
    .theme-switching, .theme-switching :where(body, .app-shell, .main-stage, .tool-group-wrap,
        .chat-bubble, .kv-row, .dir-row, .code-editor, .code-surface, .capsule-composer, .text-input,
        .segmented-control, .mode-mini-seg, .section-desc, .sheet-sub, .topbar-status-text, .task-title,
        .task-focus-line, .col-heading, .timeline-msg, .activity-summary, .approval-card, .modal-dialog) {
      transition: background-color 180ms, color 180ms, border-color 180ms, box-shadow 180ms;
    }

    @media (prefers-reduced-motion: no-preference) {
      button:enabled:not([aria-disabled="true"], .tool-switch, .tool-group-switch):active { scale: 0.97; }
      .nav-item::before { scale: 1 0; transition: scale 180ms var(--ease-out), opacity 150ms; }
      .nav-item.active::before { scale: 1 1; }
      .seg-indicator[data-ready] {
        transition: transform 280ms, width 280ms;
        transition-timing-function: cubic-bezier(0.22, 1, 0.36, 1);
        transition-timing-function: linear(0, .45 14%, .85 30%, 1.025 52%, .997 78%, 1);
      }
      .view-panel.active, .pause-banner.open, .update-banner.open, .approval-tray:not(:empty) {
        transition: opacity 180ms var(--ease-out), translate 180ms var(--ease-out);
      }
      .pause-banner[data-closing], .update-banner[data-closing], .approval-tray[data-closing] {
        opacity: 0;
        translate: 0 -5px;
      }
      :is(.pause-banner, .update-banner, .approval-tray)[data-discrete][data-closing] {
        display: none;
        transition-property: opacity, translate, display;
        transition-behavior: allow-discrete;
      }
      .modal-backdrop {
        transition: opacity 180ms ease-out;
      }
      .modal-backdrop[data-discrete][data-closing] {
        display: none;
        transition: opacity 140ms ease-out, display 140ms;
        transition-behavior: allow-discrete;
      }
      .toast-msg, .modal-dialog {
        transition: opacity 180ms ease-out, translate 220ms var(--ease-out), scale 220ms var(--ease-out);
      }
      .toast-msg[data-closing], .modal-backdrop[data-closing], .modal-backdrop[data-closing] .modal-dialog {
        opacity: 0;
        transition-duration: 140ms;
      }
      .toast-msg[data-closing], .modal-backdrop[data-closing] .modal-dialog { translate: 0 4px; scale: .98; }
      @starting-style {
        .view-panel.active { opacity: 0; translate: 0 6px; }
        .pause-banner.open, .update-banner.open, .approval-tray:not(:empty) { opacity: 0; translate: 0 -5px; }
        .toast-msg { opacity: 0; translate: 0 10px; scale: 0.97; }
        .modal-backdrop.open { opacity: 0; }
        .modal-backdrop.open .modal-dialog { opacity: 0; translate: 0 8px; scale: 0.96; }
      }
      #themeIcon { transition: rotate 240ms var(--ease-out), scale 240ms var(--ease-out); }
      html[data-theme="light"] #themeIcon { rotate: -24deg; scale: .92; }
      .copy-icons svg { transition: opacity 150ms, scale 220ms cubic-bezier(.2, 1.45, .4, 1); }
      .copy-check, [data-copied] .copy-icons svg:first-child { scale: .65; }
      [data-copied] .copy-check { scale: 1; }
    }

    /* ---------- Responsive ---------- */

    @media (max-width: 900px) {
      .task-columns {
        grid-template-columns: 1fr;
        overflow-y: auto;
      }
      .task-col {
        overflow: visible;
      }
      .activity-row {
        grid-template-columns: 64px 1fr;
        gap: 4px 10px;
      }
      .activity-outcome {
        grid-column: 1;
      }
      .activity-summary {
        grid-column: 2;
      }
    }

    @media (max-width: 760px) {
      .sidebar {
        --sidebar-width: 272px;
        position: fixed;
        top: 0;
        left: 0;
        bottom: 0;
        transform: translateX(-100%);
        visibility: hidden;
        box-shadow: 6px 0 28px rgba(0, 0, 0, 0.2);
      }
      .app-shell.mobile-drawer-open .sidebar {
        transform: translateX(0);
        visibility: visible;
      }
      .app-shell.mobile-drawer-open .sidebar-backdrop {
        opacity: 1;
        visibility: visible;
        pointer-events: auto;
      }
      .mobile-drawer-open :is(.stage-body, .task-columns, .task-col) {
        overflow: hidden;
      }
      @media (prefers-reduced-motion: no-preference) {
        .sidebar {
          transition: transform 180ms cubic-bezier(0.4, 0, 0.2, 1), visibility 0s 180ms,
            box-shadow 180ms ease-in, background-color 180ms;
          box-shadow: none;
        }
        .mobile-drawer-open .sidebar {
          transition: transform 260ms cubic-bezier(0.22, 1, 0.36, 1), box-shadow 260ms ease-out, background-color 180ms;
          box-shadow: 6px 0 28px rgba(0, 0, 0, 0.2);
        }
        .sidebar-backdrop { transition: opacity 170ms ease-in, visibility 0s 170ms; }
        .mobile-drawer-open .sidebar-backdrop { transition: opacity 240ms ease-out; }
      }
      .stage-topbar {
        padding: 0 14px;
      }
      .idle-stage {
        padding: 16px 16px 40px;
      }
      .task-workspace, .content-sheet {
        padding: 8px 16px 24px;
      }
      .task-header {
        flex-direction: column;
      }
    }

    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after {
        transition: none !important;
        animation: none !important;
      }
    }
  </style>
</head>
<body>
  <div class="app-shell" id="appShell">
    <div class="sidebar-backdrop" id="sidebarBackdrop"></div>

    <aside class="sidebar" id="sidebar" aria-label="主导航">
      <div class="sidebar-inner">
      <div class="sidebar-top">
        <div class="brand">
          <svg class="brand-mark" viewBox="0 0 28 28" fill="none" aria-hidden="true">
            <defs>
              <linearGradient id="wmgSpark" x1="2" y1="2" x2="26" y2="26" gradientUnits="userSpaceOnUse">
                <stop offset="0%" stop-color="#06B6D4" />
                <stop offset="52%" stop-color="#22D3EE" />
                <stop offset="100%" stop-color="#2DD4BF" />
              </linearGradient>
            </defs>
            <path d="M14 1.8C15.2 9.4 18.6 12.8 26.2 14C18.6 15.2 15.2 18.6 14 26.2C12.8 18.6 9.4 15.2 1.8 14C9.4 12.8 12.8 9.4 14 1.8Z" fill="url(#wmgSpark)" />
          </svg>
          <span class="brand-name">WinMCP Guard</span>
        </div>
        <div class="sidebar-top-actions">
          <button class="icon-btn" id="themeToggleBtn" title="切换暗色与亮色主题" aria-label="切换暗色与亮色主题">
            <svg id="themeIcon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
              <circle cx="12" cy="12" r="4"></circle>
              <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"></path>
            </svg>
          </button>
          <button class="icon-btn" id="collapseSidebarBtn" title="收起侧栏" aria-label="收起侧栏" aria-controls="sidebar" aria-expanded="true">
            <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
              <rect x="3" y="4" width="18" height="16" rx="3"></rect>
              <path d="M9 4v16M16.5 9l-3 3 3 3"></path>
            </svg>
          </button>
        </div>
      </div>

      <nav class="nav-list">
        <button class="nav-item active" data-view="workspace" id="navWorkspace" aria-current="page">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 20h9"></path>
            <path d="M16.5 3.5a2.12 2.12 0 1 1 3 3L7 19l-4 1 1-4Z"></path>
          </svg>
          <span>工作台</span>
        </button>
        <button class="nav-item" data-view="activity" id="navActivity">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
            <path d="M3 12h4l3-7 4 14 3-7h4"></path>
          </svg>
          <span>实时日志</span>
          <span class="nav-item-count" id="navEventCount">0</span>
        </button>
        <button class="nav-item" data-view="access" id="navAccess">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"></path>
          </svg>
          <span>权限与目录</span>
        </button>
        <button class="nav-item" data-view="connect" id="navConnect">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
            <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"></path>
            <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"></path>
          </svg>
          <span>接入与指令</span>
        </button>
      </nav>

      <div class="sidebar-section-head">
        <span>长任务记录</span>
        <div class="sidebar-section-actions">
          <button class="icon-btn" id="clearCompletedTasksBtn" title="清空已完成记录" aria-label="清空已完成记录" style="width:26px;height:26px;">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" style="width:15px;height:15px;">
              <path d="M3 6h18"></path>
              <path d="M8 6V4h8v2"></path>
              <path d="M19 6l-1 14H6L5 6"></path>
            </svg>
          </button>
          <button class="icon-btn" id="newTaskSidebarBtn" title="新建长任务" aria-label="新建长任务" style="width:26px;height:26px;">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round">
              <path d="M12 5v14M5 12h14"></path>
            </svg>
          </button>
        </div>
      </div>

      <div class="task-history" id="taskHistoryList">
        <div class="task-history-empty">暂无进行中的长任务</div>
      </div>

      <div class="sidebar-close-pref" id="closeBehaviorWrap" style="display:none;">
        <button class="close-pref-btn active" id="closeBehaviorBtn" type="button" title="点击切换：关闭此窗口时自动停止服务，或驻留右下角托盘">
          <span class="close-pref-dot" id="closeBehaviorDot"></span>
          <span id="closeBehaviorText">关窗自动停止服务</span>
        </button>
      </div>

      <div class="sidebar-footer">
        <div class="guard-identity">
          <div class="guard-avatar" id="guardAvatar">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10Z"></path>
            </svg>
          </div>
          <div class="guard-meta">
            <div class="guard-title">本地守护 v__WMG_VERSION__</div>
            <div class="guard-sub" id="sidebarModeLabel">连接中...</div>
          </div>
        </div>
        <div class="footer-actions">
          <button class="kill-pill" id="killSwitchBtn" type="button">熔断</button>
          <button class="quit-pill" id="shutdownAppBtn" type="button" title="彻底停止 WinMCP Guard、隧道与托盘并关闭窗口" style="display:none;">退出</button>
        </div>
      </div>
      </div>
    </aside>

    <main class="main-stage">
      <header class="stage-topbar">
        <div class="topbar-left">
          <button class="icon-btn expand-sidebar-btn" id="expandSidebarBtn" title="展开侧栏" aria-label="展开侧栏" aria-controls="sidebar" aria-expanded="true" inert>
            <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
              <rect x="3" y="4" width="18" height="16" rx="3"></rect>
              <path d="M9 4v16M13.5 9l3 3-3 3"></path>
            </svg>
          </button>
          <span class="status-dot active" id="topbarDot"></span>
          <span class="topbar-status-text" id="topbarStatus">正在同步本机守护状态...</span>
        </div>
        <div class="topbar-right">
          <button class="ghost-action" id="topbarPauseBtn" type="button">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
              <rect x="6" y="5" width="4" height="14" rx="1"></rect>
              <rect x="14" y="5" width="4" height="14" rx="1"></rect>
            </svg>
            <span id="topbarPauseText">暂停 AI</span>
          </button>
          <button class="ghost-action" id="quickCopyMcpBtn" type="button">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
              <rect x="9" y="9" width="13" height="13" rx="2"></rect>
              <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>
            </svg>
            <span>复制 MCP 地址</span>
          </button>
          <button class="ghost-action" id="quickNewTaskBtn" type="button">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
              <path d="M12 5v14M5 12h14"></path>
            </svg>
            <span>新任务</span>
          </button>
        </div>
      </header>

      <div class="pause-banner" id="pauseBanner" role="status">
        <div class="pause-banner-inner">
          <div class="pause-banner-copy">
            <div class="pause-banner-title">已踩下急刹车：AI 执行类工具已锁定</div>
            <div class="pause-banner-sub" id="pauseBannerReason">Gemini 已被要求停手并通过控制台或网页框直接回复你。</div>
          </div>
          <button class="btn-primary" id="resumeAiBtn" type="button">恢复执行</button>
        </div>
      </div>

      <div class="tunnel-banner" id="tunnelBanner" role="alert">
        <div class="tunnel-banner-inner">
          <div class="tunnel-banner-copy">
            <div class="tunnel-banner-title" id="tunnelBannerTitle">公网隧道未就绪</div>
            <div class="tunnel-banner-sub" id="tunnelBannerSub"></div>
          </div>
          <div class="tunnel-banner-actions">
            <button class="ghost-action" id="tunnelBannerActivityBtn" type="button">查看日志</button>
            <button class="btn-secondary" id="tunnelBannerReconnectBtn" type="button">重连隧道</button>
          </div>
        </div>
      </div>

      <div class="update-banner" id="updateBanner" role="status">
        <div class="update-banner-inner">
          <div class="update-banner-copy">
            <div class="update-banner-title" id="updateBannerTitle">发现新版本</div>
            <div class="update-banner-sub" id="updateBannerSub">点击「一键热更新」原地拉取新版并无缝重启控制台。</div>
          </div>
          <div class="update-banner-actions">
            <a class="btn-secondary" id="updateReleaseLink" href="#" target="_blank" rel="noopener noreferrer">查看日志</a>
            <button class="ghost-action" id="dismissUpdateBtn" type="button">暂不更新</button>
            <button class="btn-primary" id="applyUpdateBtn" type="button">一键热更新</button>
          </div>
        </div>
      </div>

      <div class="approval-tray" id="approvalTray"></div>

      <div class="stage-body">
        <!-- View 1: Workspace (Idle Gemini Hero OR Live Task Continuity Board) -->
        <section class="view-panel active" id="viewWorkspace">
          <div class="idle-stage" id="idleStage">
            <h1 class="idle-heading">今天想交给 Gemini 做什么？</h1>

            <div class="capsule-composer">
              <textarea
                id="idleInput"
                class="capsule-textarea"
                rows="2"
                placeholder="对 Gemini 说话（自动要求回复；输入“停下来…”会立即叫停执行工具）..."
              ></textarea>
              <div class="capsule-toolbar">
                <div class="capsule-tools-left">
                  <button class="capsule-chip-btn" id="openNewTaskModalBtn" type="button">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
                      <path d="M12 5v14M5 12h14"></path>
                    </svg>
                    <span>规划步骤</span>
                  </button>
                  <button class="capsule-chip-btn" id="idlePickDirBtn" type="button">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
                      <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path>
                    </svg>
                    <span>放行目录</span>
                  </button>
                </div>
                <div class="capsule-tools-right">
                  <button class="send-circle" id="idleSendBtn" type="button" title="建立任务并排队通知 Gemini" aria-label="发送">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                      <path d="M12 19V5"></path>
                      <path d="m5 12 7-7 7 7"></path>
                    </svg>
                  </button>
                </div>
              </div>
            </div>

            <div class="idle-mode-wrap">
              <div class="segmented-control" role="group" aria-label="安全护栏模式" id="idleModeSegment">
                <button class="seg-btn" data-mode="turbo" type="button">极速 Turbo</button>
                <button class="seg-btn" data-mode="guarded_workspace" type="button">白名单护栏</button>
                <button class="seg-btn" data-mode="strict_readonly" type="button">仅只读</button>
                <button class="seg-btn" data-mode="approval_all" type="button">全审批</button>
              </div>
            </div>

            <div class="idle-suggestions">
              <button class="suggestion-row" id="sugCopyPromptBtn" type="button">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
                  <path d="M14 2v6h6M16 13H8M16 17H8"></path>
                </svg>
                <span>复制网页端 Gemini 连续工作与边做边汇报指令</span>
              </button>
              <button class="suggestion-row" id="sugCopyPinBtn" type="button">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
                  <rect x="3" y="11" width="18" height="11" rx="2"></rect>
                  <path d="M7 11V7a5 5 0 0 1 10 0v4"></path>
                </svg>
                <span>复制 OAuth 管理员 PIN 用于绑定网页端</span>
              </button>
              <button class="suggestion-row" id="sugOpenActivityBtn" type="button">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M3 12h4l3-7 4 14 3-7h4"></path>
                </svg>
                <span>查看全部本机工具调用与脱敏记录</span>
              </button>
            </div>
          </div>

          <div class="task-workspace" id="taskWorkspace" style="display:none;">
            <div class="task-header">
              <div class="task-header-main">
                <h1 class="task-title" id="activeTaskTitle"></h1>
                <p class="task-focus-line" id="activeTaskFocus"></p>
                <div class="progress-track">
                  <div class="progress-fill" id="activeTaskProgressBar" style="width:0%"></div>
                </div>
              </div>
              <div class="task-header-actions">
                <button class="btn-secondary" id="copyHandoffBtn" type="button">复制换窗交接单</button>
                <button class="btn-secondary" id="completeTaskBtn" type="button">标记完成</button>
                <button class="ghost-action" id="backToIdleBtn" type="button">新建</button>
              </div>
            </div>

            <div class="task-columns">
              <div class="task-col">
                <h2 class="col-heading">
                  <span>执行步骤</span>
                  <span class="col-heading-meta" id="stepProgressText">0 / 0</span>
                </h2>
                <ul class="step-list" id="activeStepList"></ul>

                <div class="memory-group" id="factsGroup" style="display:none;">
                  <h3 class="memory-heading">已验证事实</h3>
                  <ul class="memory-list" id="activeFactsList"></ul>
                </div>

                <div class="memory-group" id="ruledOutGroup" style="display:none;">
                  <h3 class="memory-heading">已排除弯路</h3>
                  <ul class="memory-list" id="activeRuledOutList"></ul>
                </div>

                <div class="memory-group" id="filesGroup" style="display:none;">
                  <h3 class="memory-heading">涉及文件</h3>
                  <ul class="memory-list mono" id="activeFilesList"></ul>
                </div>
              </div>

              <div class="task-col">
                <h2 class="col-heading">
                  <span>实时对话与汇报</span>
                  <span class="col-heading-meta" id="toolCallsMeta">0 次调用</span>
                </h2>
                <div class="timeline" id="activeTimeline"></div>
              </div>
            </div>

            <div class="steering-dock">
              <div class="capsule-composer">
                <textarea
                  id="steeringInput"
                  class="capsule-textarea"
                  rows="1"
                  placeholder="给 Gemini 发话（默认要求先回复气泡；说“停下来…”将立刻锁定执行工具）..."
                ></textarea>
                <div class="capsule-toolbar">
                  <div class="capsule-tools-left">
                    <div class="mode-mini-seg" id="chatModeSegment" role="group" aria-label="发话模式">
                      <button class="mode-mini-btn active" data-chat-mode="auto" type="button">必回对话</button>
                      <button class="mode-mini-btn" data-chat-mode="whisper" type="button">静默附带</button>
                    </div>
                    <button class="capsule-chip-btn" id="dockPauseBtn" type="button">暂停 AI</button>
                    <span class="topbar-status-text" id="pendingNotesHint"></span>
                  </div>
                  <div class="capsule-tools-right">
                    <button class="send-circle" id="steeringSendBtn" type="button" title="发送给 Gemini" aria-label="发送给 Gemini">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                        <path d="M12 19V5"></path>
                        <path d="m5 12 7-7 7 7"></path>
                      </svg>
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </section>

        <!-- View 2: Activity Stream -->
        <section class="view-panel" id="viewActivity">
          <div class="content-sheet">
            <div class="sheet-header">
              <div>
                <h1 class="sheet-title">实时安全与工具活动</h1>
                <div class="stats-inline" id="activityStats"></div>
              </div>
              <div class="segmented-control" id="activityFilterSegment">
                <button class="seg-btn active" data-filter="all" type="button">全部</button>
                <button class="seg-btn" data-filter="task" type="button">任务汇报</button>
                <button class="seg-btn" data-filter="allow" type="button">放行</button>
                <button class="seg-btn" data-filter="denied" type="button">拦截审批</button>
                <button class="seg-btn" data-filter="redacted" type="button">脱敏</button>
              </div>
            </div>
            <div class="activity-list" id="activityList"></div>
          </div>
        </section>

        <!-- View 3: Access & Directories -->
        <section class="view-panel" id="viewAccess">
          <div class="content-sheet">
            <div class="sheet-header">
              <div>
                <h1 class="sheet-title">安全模式与目录权限</h1>
                <p class="sheet-sub" id="accessModeExplain"></p>
              </div>
            </div>

            <div class="section-block">
              <h2 class="section-h2">实时切换护栏模式</h2>
              <div>
                <div class="segmented-control" id="accessModeSegment" role="group" aria-label="安全护栏模式">
                  <button class="seg-btn" data-mode="turbo" type="button">极速 Turbo</button>
                  <button class="seg-btn" data-mode="guarded_workspace" type="button">白名单护栏</button>
                  <button class="seg-btn" data-mode="strict_readonly" type="button">仅只读</button>
                  <button class="seg-btn" data-mode="approval_all" type="button">全审批</button>
                </div>
              </div>
              <p class="section-desc">敏感禁区（密钥、浏览器配置、系统凭据与毁灭性命令）在所有模式下均永久拦截，即使极速模式也绝不放行。</p>
            </div>

            <div class="section-block">
              <h2 class="section-h2">本会话临时热授权目录</h2>
              <p class="section-desc">无需重启服务即可临时放行写入指定项目文件夹，退出或点击熔断后自动清空。</p>
              <div class="inline-form">
                <input class="text-input" id="addDirInput" type="text" placeholder="输入目录绝对路径，例如 D:\Projects\demo" />
                <button class="btn-primary" id="addDirSubmitBtn" type="button">添加放行</button>
                <button class="btn-secondary" id="pickDirBtn" type="button">选择文件夹</button>
                <button class="ghost-action" id="clearDirsBtn" type="button">清空全部</button>
              </div>
              <div class="dir-list" id="sessionDirsList"></div>
            </div>

            <div class="section-block">
              <h2 class="section-h2">永久白名单目录</h2>
              <p class="section-desc">来自本地配置文件，启动时自动生效。</p>
              <div class="dir-list" id="permanentDirsList"></div>
            </div>

            <section class="section-block" id="toolControls" aria-labelledby="toolsTitle">
              <div class="inline-form">
                <h2 class="section-h2" id="toolsTitle">工具开关</h2>
                <div class="segmented-control" id="toolsProfile" role="group" aria-label="工具预设档位">
                  <button class="seg-btn" type="button" data-tool-profile="full" aria-pressed="false" title="完整 (full)：全部可用工具" disabled>完整</button>
                  <button class="seg-btn" type="button" data-tool-profile="dev" aria-pressed="false" title="开发 (dev)：精简档加目录、补丁、Git、后台任务和 Everything" disabled>开发</button>
                  <button class="seg-btn" type="button" data-tool-profile="minimal" aria-pressed="false" title="精简 (minimal)：基础文件操作、命令脚本和任务协作" disabled>精简</button>
                </div>
                <span id="toolsSummary" role="status"></span>
                <button class="btn-secondary" id="enableAllToolsBtn" type="button" disabled>
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m2 12 5 5L17 7m-5 9 2 2 8-9"/></svg>
                  全部启用
                </button>
                <button class="ghost-action" id="resetToolsBtn" type="button" aria-disabled="true">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 5v6h6M3 11a9 9 0 1 1 2 7"/></svg>
                  恢复默认
                </button>
              </div>
              <p class="section-desc">切换预设会清除所有单项覆写，包括上游工具。禁用后立即拦截调用；网页端 Gemini 需重连或新开会话刷新可见列表。</p>
              <div id="toolsWarnings" role="status"></div>
              <div id="toolGroups"></div>
              <template id="toolGroupTemplate">
                <div class="tool-group-wrap">
                  <button class="tool-group-switch" type="button" role="checkbox"></button>
                  <details class="tool-group" open>
                    <summary class="tool-group-summary">
                      <svg class="tool-chevron" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
                      <span class="tool-group-title"></span>
                      <span class="tool-group-count"></span>
                    </summary>
                  </details>
                </div>
              </template>
            </section>
          </div>
        </section>

        <!-- View 4: Connect & Continuity Prompts -->
        <section class="view-panel" id="viewConnect">
          <div class="content-sheet">
            <div class="sheet-header">
              <div>
                <h1 class="sheet-title">接入信息与跨窗口续传指令</h1>
                <p class="sheet-sub">将下方协作提示词放进 Gemini 的 Saved Info 或 Gem，即可稳定触发边做边汇报与跨窗口无损接班。</p>
              </div>
            </div>

            <div class="section-block">
              <h2 class="section-h2">连接端点</h2>
              <div class="kv-row">
                <div>
                  <div class="kv-label">MCP StreamableHTTP 接入地址</div>
                  <div class="kv-value" id="connectMcpUrl"></div>
                </div>
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                  <button class="btn-secondary" id="connectReconnectTunnelBtn" type="button" style="display:none;">重连隧道</button>
                  <button class="btn-secondary" id="connectCopyMcpBtn" type="button">复制地址</button>
                </div>
              </div>
              <div class="tunnel-inline-alert" id="connectTunnelAlert" style="display:none;">
                <div class="tunnel-inline-alert-title" id="connectTunnelAlertTitle"></div>
                <div class="tunnel-inline-alert-hint" id="connectTunnelAlertHint"></div>
                <div class="tunnel-inline-alert-raw" id="connectTunnelAlertRaw"></div>
              </div>
              <div class="kv-row">
                <div>
                  <div class="kv-label">OAuth 管理员 PIN（按需复制，不在界面明文常驻）</div>
                  <div class="kv-value">••••••••••••</div>
                </div>
                <button class="btn-secondary" id="connectCopyPinBtn" type="button">安全复制 PIN</button>
              </div>
              <div class="kv-row">
                <div>
                  <div class="kv-label">上下文瘦身阈值与工具数</div>
                  <div class="kv-value tabular" id="connectSpillMeta"></div>
                </div>
              </div>
              <div class="kv-row" id="connectUpdateRow">
                <div>
                  <div class="kv-label">版本与在线热更新</div>
                  <div class="kv-value tabular" id="connectUpdateMeta">正在检查版本状态...</div>
                </div>
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                  <button class="btn-secondary" id="connectCheckUpdateBtn" type="button">检查更新</button>
                  <button class="btn-primary" id="connectApplyUpdateBtn" type="button" style="display:none;">一键热更新</button>
                </div>
              </div>
            </div>

            <div class="section-block">
              <h2 class="section-h2">自定义隧道与永久域名</h2>
              <p class="section-desc">在此切换隧道模式并保存自定义公网基础网址（写入本地配置文件，重启 WinMCP Guard 后生效）。若填写完整 /mcp 地址，保存时会自动规范化为基础域名。</p>
              <div class="kv-row" style="align-items:flex-start;flex-direction:column;gap:10px;">
                <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;width:100%;">
                  <label for="tunnelModeSelect" class="kv-label" style="min-width:96px;">隧道模式</label>
                  <select id="tunnelModeSelect" class="btn-secondary" style="padding:6px 10px;">
                    <option value="quick">quick（免域名临时隧道 *.trycloudflare.com）</option>
                    <option value="named">named（自有固定域名 / cloudflared 配置）</option>
                    <option value="none">none（自备反向代理 / 永久中继地址）</option>
                  </select>
                </div>
                <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;width:100%;">
                  <label for="tunnelPublicUrlInput" class="kv-label" style="min-width:96px;">自定义公网网址</label>
                  <input id="tunnelPublicUrlInput" type="url" placeholder="https://your-domain.example.com" style="flex:1;min-width:240px;padding:7px 10px;border-radius:8px;border:1px solid var(--border);background:var(--bg-elevated);color:var(--text-primary);" />
                </div>
                <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;width:100%;" id="tunnelCfConfigRow">
                  <label for="tunnelCfConfigInput" class="kv-label" style="min-width:96px;">隧道配置文件</label>
                  <input id="tunnelCfConfigInput" type="text" placeholder="可选：cloudflared-config.yml 路径（仅 named 模式）" style="flex:1;min-width:240px;padding:7px 10px;border-radius:8px;border:1px solid var(--border);background:var(--bg-elevated);color:var(--text-primary);" />
                </div>
                <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;width:100%;">
                  <span class="section-desc" id="tunnelConfigStatus" style="margin:0;"></span>
                  <button class="btn-primary" id="saveTunnelConfigBtn" type="button">保存隧道配置</button>
                </div>
              </div>
            </div>

            <div class="section-block">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
                <div>
                  <h2 class="section-h2">网页端 Gemini 全局协作指令</h2>
                  <span class="prompt-status-note" id="promptStatusNote">支持自由删改并添加个人全局规则，保存后自动同步进 MCP 协议指令。</span>
                </div>
                <div class="prompt-actions">
                  <button class="ghost-action" id="resetPromptBtn" type="button">恢复默认</button>
                  <button class="btn-secondary" id="savePromptBtn" type="button">保存指令</button>
                  <button class="btn-primary" id="copySystemPromptBtn" type="button">一键复制指令</button>
                </div>
              </div>
              <textarea class="code-editor" id="geminiPromptEditor" rows="9" spellcheck="false"></textarea>
            </div>

            <div class="section-block">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;">
                <h2 class="section-h2">当前活跃任务交接单（换新窗口直接粘贴）</h2>
                <button class="btn-secondary" id="connectCopyHandoffBtn" type="button">复制交接单</button>
              </div>
              <pre class="code-surface" id="handoffPromptCode">当前尚无活跃长任务。</pre>
            </div>
          </div>
        </section>
      </div>
    </main>
  </div>

  <!-- Modal: Create Long Task -->
  <div class="modal-backdrop" id="newTaskModal" role="dialog" aria-modal="true" aria-labelledby="newTaskModalTitle">
    <div class="modal-dialog">
      <h2 class="modal-title" id="newTaskModalTitle">新建长任务计划</h2>
      <div>
        <label class="field-label" for="modalTaskTitle">任务名称</label>
        <input class="modal-input" id="modalTaskTitle" type="text" placeholder="例如：优化项目登录鉴权并补全单测" />
      </div>
      <div>
        <label class="field-label" for="modalTaskGoal">目标与完成标准</label>
        <textarea class="modal-textarea" id="modalTaskGoal" placeholder="描述清楚目标和验收口径，Gemini 接入后会直接读取"></textarea>
      </div>
      <div>
        <label class="field-label" for="modalTaskSteps">初始步骤（可选，每行一步）</label>
        <textarea class="modal-textarea" id="modalTaskSteps" placeholder="排查当前认证链路&#10;实现刷新令牌轮换&#10;运行全量测试验收"></textarea>
      </div>
      <div class="modal-footer">
        <button class="btn-secondary" id="modalCancelBtn" type="button">取消</button>
        <button class="btn-primary" id="modalCreateBtn" type="button">创建任务</button>
      </div>
    </div>
  </div>

  <div class="toast-host" id="toastHost" role="log" aria-live="polite" aria-relevant="additions"></div>

  <script>
    (() => {
      const MODE_LABELS = {
        turbo: "极速 Turbo",
        guarded_workspace: "白名单护栏",
        strict_readonly: "仅只读",
        approval_all: "全审批",
      };
      const MODE_DESCRIPTIONS = {
        turbo: "极速开发模式：自由读写与执行常规开发命令，仅拦截敏感禁区与系统破坏操作。",
        guarded_workspace: "白名单护栏模式：全盘只读放行，仅白名单与热授权目录允许写入，高危操作弹窗确认。",
        strict_readonly: "严格只读模式：禁止全部文件写入、删除、命令执行与桌面操作。",
        approval_all: "全审批模式：所有非只读操作均需人工桌面或控制台确认后放行。",
      };

      const state = {
        guard: null,
        control: { ai_paused: false, pause_reason: "", unreplied_count: 0, unreported_streak: 0 },
        activeTask: null,
        tasks: [],
        pendingNotes: [],
        events: [],
        prompts: { gemini_system_prompt: "", is_custom_prompt: false, active_handoff_prompt: "" },
        promptDirty: false,
        currentView: "workspace",
        forceIdle: false,
        activityFilter: "all",
        chatMode: "auto",
        sse: null,
        shuttingDown: false,
      };

      const $ = (id) => document.getElementById(id);

      function esc(text) {
        return String(text == null ? "" : text)
          .replace(/&/g, "&amp;")
          .replace(/</g, "&lt;")
          .replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;");
      }

      function canTransitionDisplay() {
        if (!window.CSS?.supports("transition-behavior", "allow-discrete")) return false;
        const probe = document.createElement("div");
        probe.style.cssText = "position:fixed;visibility:hidden;transition:display 1s allow-discrete";
        document.body.append(probe);
        try {
          void probe.offsetWidth;
          probe.style.display = "none";
          return getComputedStyle(probe).display !== "none";
        } finally {
          probe.remove();
        }
      }

      async function playExit(el) {
        el.setAttribute("data-closing", "");
        const animations = el.getAnimations?.({ subtree: true }) || [];
        if (!animations.length) return;
        let timer;
        const timeout = new Promise(resolve => { timer = setTimeout(resolve, 300); });
        await Promise.race([Promise.allSettled(animations.map(animation => animation.finished)), timeout]);
        clearTimeout(timer);
      }

      const bannerExits = new WeakMap();
      async function setBannerVisible(el, visible) {
        if (visible) {
          bannerExits.delete(el);
          el.removeAttribute("data-closing");
          el.inert = false;
          el.classList.add("open");
          return;
        }
        if (!el.classList.contains("open") || bannerExits.has(el)) return;
        el.inert = true;
        const exit = playExit(el);
        bannerExits.set(el, exit);
        await exit;
        if (bannerExits.get(el) !== exit) return;
        bannerExits.delete(el);
        el.classList.remove("open");
        if (el === $("approvalTray")) el.replaceChildren();
        el.removeAttribute("data-closing");
        el.inert = false;
      }

      function toast(msg) {
        const host = $("toastHost");
        const el = document.createElement("div");
        el.className = "toast-msg";
        el.textContent = msg;
        host.appendChild(el);
        setTimeout(async () => {
          await playExit(el);
          el.remove();
        }, 2200);
      }

      async function api(path, options = {}) {
        const res = await fetch(path, {
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", ...(options.headers || {}) },
          ...options,
        });
        if (!res.ok) {
          let detail = "请求失败 (" + res.status + ")";
          try {
            const j = await res.json();
            if (j && j.detail) detail = j.detail;
          } catch (_) {}
          throw new Error(detail);
        }
        return res.json();
      }

      const copyTimers = new WeakMap();
      function copyFeedback(button, success, message) {
        const attribute = success ? "data-copied" : "data-failed";
        const repeated = button.hasAttribute(attribute);
        clearTimeout(copyTimers.get(button));
        const reset = () => {
          button.removeAttribute("data-copied");
          button.removeAttribute("data-failed");
          copyTimers.delete(button);
        };
        reset();
        button.setAttribute(attribute, "");
        const icons = button.querySelector(".copy-icons");
        icons.getAnimations?.().forEach(animation => animation.cancel());
        if (repeated && matchMedia("(prefers-reduced-motion: no-preference)").matches) {
          icons.animate?.([{ scale: .8 }, { scale: 1.08 }, { scale: 1 }], { duration: 220, easing: "ease-out" });
        }
        copyTimers.set(button, setTimeout(reset, 1800));
        toast(message);
      }

      async function copyText(text) {
        try {
          await navigator.clipboard.writeText(text);
        } catch (_) {
          const previous = document.activeElement;
          const ta = document.createElement("textarea");
          ta.value = text;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          try {
            ta.select();
            if (!document.execCommand("copy")) throw new Error("复制失败");
          } finally {
            ta.remove();
            previous?.focus({ preventScroll: true });
          }
        }
      }

      function bindCopy(ids, label, readText) {
        for (const id of ids) {
          const button = $(id);
          button.classList.add("copy-button");
          const icons = document.createElement("span");
          icons.className = "copy-icons";
          icons.setAttribute("aria-hidden", "true");
          icons.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="8" y="8" width="13" height="13" rx="2"/><path d="M5 15H3V3h12v2"/></svg>' +
            '<svg class="copy-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m4 12 5 5L20 6"/></svg>';
          const original = button.querySelector("svg");
          if (original) icons.firstElementChild.replaceWith(original);
          button.prepend(icons);
          let latest = 0;
          button.addEventListener("click", async () => {
            const attempt = ++latest;
            try {
              const text = await readText();
              if (attempt !== latest) return;
              if (text && typeof text === "object" && text.error) {
                return copyFeedback(button, false, text.error);
              }
              if (!text) return copyFeedback(button, false, "没有可复制的内容");
              await copyText(text);
              if (attempt === latest) copyFeedback(button, true, "已复制" + label);
            } catch (_) {
              if (attempt === latest) copyFeedback(button, false, "复制" + label + "失败，请重试");
            }
          });
        }
      }

      function updateThemeIcon() {
        const theme = document.documentElement.getAttribute("data-theme") || "dark";
        const icon = $("themeIcon");
        if (theme === "dark") {
          icon.innerHTML =
            '<circle cx="12" cy="12" r="4"></circle>' +
            '<path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"></path>';
        } else {
          icon.innerHTML = '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path>';
        }
      }

      function alignSegment(segment, animate = false) {
        const indicator = segment.querySelector(".seg-indicator");
        const active = segment.querySelector("button.active");
        if (!active?.offsetWidth) {
          indicator.removeAttribute("data-ready");
          indicator.hidden = true;
          return;
        }
        const { offsetLeft, offsetTop, offsetWidth, offsetHeight } = active;
        indicator.toggleAttribute("data-ready", animate && !indicator.hidden);
        indicator.hidden = false;
        indicator.style.width = offsetWidth + "px";
        indicator.style.height = offsetHeight + "px";
        indicator.style.transform = `translateX(${offsetLeft}px) translateY(${offsetTop}px)`;
      }

      const segments = document.querySelectorAll(".segmented-control, .mode-mini-seg");
      const segmentObserver = window.ResizeObserver && new ResizeObserver(entries => {
        for (const entry of entries) alignSegment(entry.target);
      });
      for (const segment of segments) {
        const indicator = document.createElement("span");
        indicator.className = "seg-indicator";
        indicator.setAttribute("aria-hidden", "true");
        indicator.hidden = true;
        segment.prepend(indicator);
        segmentObserver?.observe(segment);
        alignSegment(segment);
      }
      if (!segmentObserver) window.addEventListener("resize", () => segments.forEach(segment => alignSegment(segment)));

      function selectSegment(segment, key, value) {
        if (segment.dataset.selected === value) return;
        segment.dataset.selected = value;
        for (const button of segment.querySelectorAll("button")) {
          const selected = button.dataset[key] === value;
          button.classList.toggle("active", selected);
          button.setAttribute("aria-pressed", String(selected));
        }
        alignSegment(segment, true);
      }
      selectSegment($("chatModeSegment"), "chatMode", state.chatMode);
      selectSegment($("activityFilterSegment"), "filter", state.activityFilter);

      function setView(viewName) {
        state.currentView = viewName;
        document.querySelectorAll(".nav-item").forEach((btn) => {
          btn.classList.toggle("active", btn.dataset.view === viewName);
          if (btn.dataset.view === viewName) btn.setAttribute("aria-current", "page");
          else btn.removeAttribute("aria-current");
        });
        const map = {
          workspace: "viewWorkspace",
          activity: "viewActivity",
          access: "viewAccess",
          connect: "viewConnect",
        };
        const target = $(map[viewName] || "viewWorkspace");
        document.querySelectorAll(".view-panel").forEach(panel => panel.classList.toggle("active", panel === target));
        target.querySelectorAll(".segmented-control, .mode-mini-seg").forEach(segment => alignSegment(segment));
        if (viewName === "access") refreshTools();
        closeDrawer();
      }

      function renderGuardChrome() {
        const g = state.guard;
        if (!g) return;

        const modeName = MODE_LABELS[g.policy_mode] || g.policy_mode;
        $("sidebarModeLabel").textContent = g.is_killed ? "已紧急熔断" : (state.control.ai_paused ? "已暂停 AI" : modeName);
        $("accessModeExplain").textContent = MODE_DESCRIPTIONS[g.policy_mode] || "";

        const tun = g.tunnel || null;
        const tunnelManaged = !!(tun && tun.managed);
        const tunnelState = tun ? tun.state : "disabled";
        const tunnelReady = !tunnelManaged || !!tun.ready;

        const dot = $("topbarDot");
        const avatar = $("guardAvatar");
        dot.className = "status-dot " + (
          g.is_killed
            ? "killed"
            : ((g.pending_approvals.length || state.control.ai_paused || (tunnelManaged && (tunnelState === "error" || tunnelState === "degraded")))
                ? "pending"
                : "active")
        );
        avatar.classList.toggle("killed", !!g.is_killed);

        if (g.is_killed) {
          $("topbarStatus").textContent = "已紧急熔断，所有远端请求已阻断";
        } else if (state.control.ai_paused) {
          $("topbarStatus").textContent = "已暂停 AI 执行工具，等待你恢复";
        } else if (g.pending_approvals.length > 0) {
          $("topbarStatus").textContent = "等待人工确认（" + g.pending_approvals.length + " 项高危操作）";
        } else if (tunnelManaged && tunnelState === "error") {
          $("topbarStatus").textContent = "公网隧道未就绪 · 请查看上方诊断提示";
        } else if (tunnelManaged && tunnelState === "starting") {
          $("topbarStatus").textContent = "正在连接 Cloudflare 公网隧道...";
        } else {
          $("topbarStatus").textContent = modeName + " · " + g.tool_count + " 项内置工具就绪";
        }

        const isPaused = !!state.control.ai_paused;
        setBannerVisible($("pauseBanner"), isPaused);
        if (isPaused) {
          $("pauseBannerReason").textContent = state.control.pause_reason
            ? "叫停说明：" + state.control.pause_reason + "（已锁定执行工具，等待 Gemini 回复及你点击恢复）"
            : "Gemini 已被要求停手并通过控制台或网页框直接回复你。";
        }
        $("topbarPauseBtn").classList.toggle("pause-active", isPaused);
        $("topbarPauseText").textContent = isPaused ? "恢复 AI" : "暂停 AI";
        $("dockPauseBtn").textContent = isPaused ? "恢复执行" : "暂停 AI";

        const killBtn = $("killSwitchBtn");
        killBtn.textContent = g.is_killed ? "恢复" : "熔断";
        killBtn.classList.toggle("resume", !!g.is_killed);

        const canShutdown = !!g.can_shutdown;
        $("shutdownAppBtn").style.display = canShutdown ? "inline-flex" : "none";
        $("closeBehaviorWrap").style.display = canShutdown ? "block" : "none";
        const exitOnClose = g.exit_on_console_close !== false;
        $("closeBehaviorBtn").classList.toggle("active", exitOnClose);
        $("closeBehaviorText").textContent = exitOnClose ? "关窗自动停止服务" : "关窗最小化到托盘";

        selectSegment($("idleModeSegment"), "mode", g.policy_mode);
        selectSegment($("accessModeSegment"), "mode", g.policy_mode);

        const mcpUrlEl = $("connectMcpUrl");
        const tunnelBanner = $("tunnelBanner");
        const connectAlert = $("connectTunnelAlert");
        const showTunnelBanner = !g.is_killed && tunnelManaged && (tunnelState === "error" || tunnelState === "degraded");
        if (tunnelBanner) {
          tunnelBanner.classList.toggle("is-warn", tunnelState === "degraded");
          setBannerVisible(tunnelBanner, showTunnelBanner);
          if (showTunnelBanner) {
            $("tunnelBannerTitle").textContent =
              (tunnelState === "degraded" ? "公网隧道波动：" : "公网隧道未就绪：") + (tun.headline || "连接异常");
            $("tunnelBannerSub").textContent = tun.hint || tun.detail || "请检查网络/代理或点击「重连隧道」。";
            const bannerReBtn = $("tunnelBannerReconnectBtn");
            if (bannerReBtn) bannerReBtn.style.display = g.can_reconnect_tunnel ? "inline-flex" : "none";
          }
        }

        if (mcpUrlEl) {
          mcpUrlEl.classList.remove("is-starting", "is-error");
          if (tunnelManaged && !tunnelReady) {
            if (tunnelState === "starting") {
              mcpUrlEl.textContent = "正在申请 Cloudflare 公网 HTTPS 地址，请稍候几秒...";
              mcpUrlEl.classList.add("is-starting");
            } else {
              mcpUrlEl.textContent = "公网隧道未就绪（切勿把 127.0.0.1 填入 Gemini，请先看下方提示）";
              mcpUrlEl.classList.add("is-error");
            }
          } else {
            mcpUrlEl.textContent = g.public_mcp_url || g.mcp_url || g.listen;
          }
        }

        if (connectAlert) {
          const showInlineAlert = tunnelManaged && (tunnelState === "error" || tunnelState === "degraded");
          connectAlert.style.display = showInlineAlert ? "block" : "none";
          connectAlert.classList.toggle("is-warn", tunnelState === "degraded");
          if (showInlineAlert) {
            $("connectTunnelAlertTitle").textContent = tun.headline || "公网隧道未就绪";
            $("connectTunnelAlertHint").textContent = tun.hint || "请切换网络/代理后点击「重连隧道」。";
            const rawEl = $("connectTunnelAlertRaw");
            const rawText = [tun.detail, tun.err_log ? ("日志文件: " + tun.err_log) : ""].filter(Boolean).join(" | ");
            rawEl.textContent = rawText;
            rawEl.style.display = rawText ? "block" : "none";
          }
        }

        const reconnectTunnelBtn = $("connectReconnectTunnelBtn");
        if (reconnectTunnelBtn) {
          reconnectTunnelBtn.style.display = g.can_reconnect_tunnel ? "inline-flex" : "none";
        }
        $("connectSpillMeta").textContent =
          "单次超过 " + g.inline_spillover_chars + " 字符自动落盘瘦身 · 共 " + g.tool_count + " 项工具";
        const editor = $("geminiPromptEditor");
        if (editor && !state.promptDirty && document.activeElement !== editor) {
          editor.value = state.prompts.gemini_system_prompt || "";
        }
        $("promptStatusNote").textContent = state.promptDirty
          ? "有未保存修改，点击「保存指令」立即生效并同步进 MCP 协议。"
          : (state.prompts.is_custom_prompt
              ? "已启用你的自定义全局指令（已持久化并注入 MCP 协议）。"
              : "当前使用默认指令，可直接删改并添加自己的全局偏好。");
        $("handoffPromptCode").textContent = state.prompts.active_handoff_prompt || "当前尚无活跃长任务。";

        $("pickDirBtn").style.display = g.can_pick_directory ? "inline-flex" : "none";
        $("idlePickDirBtn").style.display = g.can_pick_directory ? "inline-flex" : "none";

        renderUpdateUi();
        renderDirectories();
        renderApprovals();
      }

      function renderUpdateUi() {
        const g = state.guard;
        const u = g && g.update;
        const banner = $("updateBanner");
        const meta = $("connectUpdateMeta");
        const checkBtn = $("connectCheckUpdateBtn");
        const connectApplyBtn = $("connectApplyUpdateBtn");
        const bannerApplyBtn = $("applyUpdateBtn");
        const dismissBtn = $("dismissUpdateBtn");
        const relLink = $("updateReleaseLink");
        if (!u || !banner) return;

        const busy = u.state === "updating" || u.state === "restarting";
        const showBanner = busy || (!!u.update_available && !u.dismissed);
        setBannerVisible(banner, showBanner);

        if (showBanner) {
          if (u.state === "restarting") {
            $("updateBannerTitle").textContent = "更新完成，正在无缝重启 WinMCP Guard...";
            $("updateBannerSub").textContent = u.progress_message || "正在重启服务并自动打开新版控制台，请稍候 2-3 秒。";
          } else if (u.state === "updating") {
            $("updateBannerTitle").textContent = "正在热更新至 " + (u.latest_tag || "最新版本") + "...";
            $("updateBannerSub").textContent = u.progress_message || "正在原地拉取新版本代码并校验依赖...";
          } else {
            $("updateBannerTitle").textContent =
              "发现新版本 " + (u.latest_tag || "") + "（当前 v" + (u.current_version || g.version) + "）";
            const parts = [];
            if (u.release_notes) parts.push(u.release_notes);
            else if (u.release_title) parts.push(u.release_title);
            if (u.tunnel_mode === "quick") {
              parts.push("提示：Quick Tunnel 重启后会刷新临时地址，需将新地址更新到 Gemini。");
            }
            $("updateBannerSub").textContent = parts.join(" · ") || "点击「一键热更新」即可原地升级并重启。";
          }
          if (relLink && u.release_url) relLink.href = u.release_url;
          if (bannerApplyBtn) {
            bannerApplyBtn.disabled = busy || !u.can_apply;
            bannerApplyBtn.textContent = busy ? (u.state === "restarting" ? "重启中..." : "更新中...") : "一键热更新";
          }
          if (dismissBtn) dismissBtn.style.display = busy ? "none" : "inline-flex";
        }

        if (meta) {
          const baseVer = "当前 v" + (u.current_version || g.version);
          if (!u.enabled) {
            meta.textContent = baseVer + " · 已在配置中关闭自动更新";
          } else if (u.state === "checking") {
            meta.textContent = baseVer + " · 正在检查 GitHub 最新版本...";
          } else if (busy) {
            meta.textContent = baseVer + " · " + (u.progress_message || "正在执行热更新...");
          } else if (u.update_available) {
            meta.textContent = baseVer + " → 发现新版本 " + (u.latest_tag || "") + "（" + u.install_method + " 模式）";
          } else if (u.state === "error") {
            meta.textContent = baseVer + " · 上次检查/更新失败：" + (u.last_error || "网络异常");
          } else if (u.last_checked_at) {
            meta.textContent = baseVer + " · 已是最新版本（" + u.install_method + " 模式）";
          } else {
            meta.textContent = baseVer + " · 启动后台检测就绪";
          }
        }
        if (checkBtn) {
          checkBtn.disabled = !u.enabled || busy || u.state === "checking";
          checkBtn.textContent = u.state === "checking" ? "检查中..." : "检查更新";
        }
        if (connectApplyBtn) {
          connectApplyBtn.style.display = (u.update_available || busy) ? "inline-flex" : "none";
          connectApplyBtn.disabled = busy || !u.can_apply;
          connectApplyBtn.textContent = busy ? "更新中..." : ("升级至 " + (u.latest_tag || "新版"));
        }
      }

      let approvalCountdownTimer = null;
      let approvalSnapshotAtMs = 0;

      function updateApprovalCountdowns() {
        const tray = $("approvalTray");
        if (!tray) return;
        const nodes = tray.querySelectorAll(".approval-timer[data-base-remaining]");
        if (!nodes.length) {
          if (approvalCountdownTimer) {
            clearInterval(approvalCountdownTimer);
            approvalCountdownTimer = null;
          }
          return;
        }
        const elapsed = Math.floor((Date.now() - approvalSnapshotAtMs) / 1000);
        nodes.forEach((node) => {
          const base = Number(node.dataset.baseRemaining || 0);
          const rem = Math.max(0, base - elapsed);
          node.textContent = "倒计时 " + rem + "s";
        });
      }

      function renderApprovals() {
        const tray = $("approvalTray");
        const list = (state.guard && state.guard.pending_approvals) || [];
        setBannerVisible(tray, list.length > 0);
        if (!list.length) {
          if (approvalCountdownTimer) {
            clearInterval(approvalCountdownTimer);
            approvalCountdownTimer = null;
          }
          return;
        }
        approvalSnapshotAtMs = Date.now();
        tray.innerHTML = list.map((req) => {
          const dirBtn = req.grant_dir_candidate && req.risk !== "critical"
            ? '<button class="btn-secondary" data-apr-id="' + esc(req.request_id) + '" data-outcome="allow_dir_session" type="button">本会话放行目录</button>'
            : (req.allow_session_option && req.risk !== "critical"
                ? '<button class="btn-secondary" data-apr-id="' + esc(req.request_id) + '" data-outcome="allow_session" type="button">本会话放行此类</button>'
                : "");
          return (
            '<div class="approval-card">' +
              '<div class="approval-head">' +
                '<div class="approval-title">待审批操作：' + esc(req.tool_name) + '</div>' +
                '<div class="approval-timer" data-base-remaining="' + esc(req.remaining_s) + '">倒计时 ' + esc(req.remaining_s) + 's</div>' +
              '</div>' +
              '<p class="approval-reason">' + esc(req.reason) + '</p>' +
              '<pre class="approval-code">' + esc(req.arguments_preview) + '</pre>' +
              '<div class="approval-actions">' +
                '<button class="btn-primary" data-apr-id="' + esc(req.request_id) + '" data-outcome="allow_once" type="button">放行本次</button>' +
                dirBtn +
                '<button class="btn-danger" data-apr-id="' + esc(req.request_id) + '" data-outcome="deny" type="button">拒绝</button>' +
              '</div>' +
            '</div>'
          );
        }).join("");
        if (!approvalCountdownTimer) {
          approvalCountdownTimer = setInterval(updateApprovalCountdowns, 1000);
        }
      }

      function renderTaskSidebar() {
        const container = $("taskHistoryList");
        if (!state.tasks.length) {
          container.innerHTML = '<div class="task-history-empty">暂无进行中的长任务</div>';
          return;
        }
        const activeId = state.activeTask && !state.forceIdle ? state.activeTask.task_id : null;
        container.innerHTML = state.tasks.map((t) => {
          const isCur = t.task_id === activeId;
          const prog = t.status === "completed"
            ? "✓"
            : (t.progress && t.progress.total ? (t.progress.done + "/" + t.progress.total) : "");
          return (
            '<div class="task-row-wrap' + (isCur ? " active" : "") + '">' +
              '<button class="task-row" data-task-id="' + esc(t.task_id) + '" type="button">' +
                '<span class="status-dot ' + esc(t.status) + '"></span>' +
                '<span class="task-row-title">' + esc(t.title) + '</span>' +
                (prog ? '<span class="task-row-meta">' + esc(prog) + '</span>' : "") +
              '</button>' +
              '<button class="task-del-btn" data-delete-task="' + esc(t.task_id) + '" title="删除这条任务记录" aria-label="删除任务" type="button">' +
                '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M18 6 6 18M6 6l12 12"></path></svg>' +
              '</button>' +
            '</div>'
          );
        }).join("");
      }

      function stepIconSvg(status) {
        if (status === "done") {
          return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"></circle><path d="m8.5 12.5 2.4 2.4 4.8-5.2"></path></svg>';
        }
        if (status === "in_progress") {
          return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2"><circle cx="12" cy="12" r="9" stroke-opacity="0.3"></circle><path d="M12 3a9 9 0 0 1 9 9" stroke-linecap="round"></path></svg>';
        }
        if (status === "blocked") {
          return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"><circle cx="12" cy="12" r="9"></circle><path d="M12 8v5M12 16h.01"></path></svg>';
        }
        return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="8"></circle></svg>';
      }

      function formatClock(ts) {
        const d = new Date((ts || 0) * 1000);
        const pad = (n) => String(n).padStart(2, "0");
        return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
      }

      function renderWorkspace() {
        const task = state.activeTask;
        const showTask = !!(task && !state.forceIdle);
        const changed = ($("taskWorkspace").style.display === "flex") !== showTask;
        $("idleStage").style.display = showTask ? "none" : "flex";
        $("taskWorkspace").style.display = showTask ? "flex" : "none";
        if (changed) alignSegment($(showTask ? "chatModeSegment" : "idleModeSegment"));
        if (!showTask) return;

        $("activeTaskTitle").textContent = task.title;
        $("activeTaskFocus").textContent = task.focus || task.goal || "等待 Gemini 汇报最新进展";

        const prog = task.progress || { done: 0, total: 0, percent: 0 };
        const isDone = task.status === "completed";
        const bar = $("activeTaskProgressBar");
        bar.style.width = (isDone ? 100 : Math.min(100, Math.max(0, prog.percent || 0))) + "%";
        bar.classList.toggle("completed", isDone);
        $("stepProgressText").textContent = isDone ? "已完成" : (prog.total ? (prog.done + " / " + prog.total) : "进行中");
        $("toolCallsMeta").textContent = (task.tool_calls_count || 0) + " 次工具调用";
        $("completeTaskBtn").style.display = task.status === "completed" ? "none" : "inline-flex";

        const steps = task.steps || [];
        if (!steps.length) {
          $("activeStepList").innerHTML = '<li class="step-item"><span class="step-note">Gemini 尚未拆分具体步骤，调 task_begin 或 task_report 后会实时显示。</span></li>';
        } else {
          $("activeStepList").innerHTML = steps.map((s) => (
            '<li class="step-item ' + esc(s.status) + '">' +
              '<span class="step-marker">' + stepIconSvg(s.status) + '</span>' +
              '<div><span>' + esc(s.title) + '</span>' +
                (s.note ? '<span class="step-note">' + esc(s.note) + '</span>' : "") +
              '</div>' +
            '</li>'
          )).join("");
        }

        const fillList = (groupId, listId, items) => {
          const grp = $(groupId);
          const ul = $(listId);
          if (!items || !items.length) {
            grp.style.display = "none";
            return;
          }
          grp.style.display = "block";
          ul.innerHTML = items.map((x) => "<li>" + esc(x) + "</li>").join("");
        };
        fillList("factsGroup", "activeFactsList", task.key_facts);
        fillList("ruledOutGroup", "activeRuledOutList", task.ruled_out);
        fillList("filesGroup", "activeFilesList", task.touched_files);

        const entries = (task.entries || []).slice();
        const timelineEl = $("activeTimeline");
        if (!entries.length) {
          timelineEl.innerHTML = '<p class="section-desc">尚无阶段汇报或对话，等待 Gemini 开始推送进度。</p>';
        } else {
          timelineEl.innerHTML = entries.map((e) => {
            if (e.kind === "user_note") {
              let statusHtml = "";
              if (e.delivered_via_tool === "console_say") {
                statusHtml = '<span class="timeline-delivery">Gemini 已回复</span>';
              } else if (e.delivered) {
                statusHtml = e.delivered_via_tool === "等待回复"
                  ? '<span class="timeline-delivery queued">已拦截，等待 Gemini 回复</span>'
                  : '<span class="timeline-delivery">已送达（' + esc(e.delivered_via_tool || "工具") + '）</span>';
              } else {
                statusHtml = '<span class="timeline-delivery queued">等待下次工具调用触发</span>';
              }
              return (
                '<div class="chat-bubble-row user">' +
                  '<div class="chat-bubble-meta">' +
                    '<span>' + esc(e.phase || "你") + '</span>' +
                    statusHtml +
                    '<span class="tabular">' + esc(formatClock(e.timestamp)) + '</span>' +
                  '</div>' +
                  '<div class="chat-bubble">' + esc(e.message) + '</div>' +
                '</div>'
              );
            }
            if (e.kind === "ai_reply") {
              return (
                '<div class="chat-bubble-row ai">' +
                  '<div class="chat-bubble-meta">' +
                    '<svg class="ai-spark-mini" viewBox="0 0 28 28" fill="none" aria-hidden="true">' +
                      '<path d="M14 1.8C15.2 9.4 18.6 12.8 26.2 14C18.6 15.2 15.2 18.6 14 26.2C12.8 18.6 9.4 15.2 1.8 14C9.4 12.8 12.8 9.4 14 1.8Z" fill="#22D3EE" />' +
                    '</svg>' +
                    '<span class="timeline-phase">Gemini</span>' +
                    '<span class="tabular">' + esc(formatClock(e.timestamp)) + '</span>' +
                  '</div>' +
                  '<div class="chat-bubble">' + esc(e.message) + '</div>' +
                '</div>'
              );
            }
            return (
              '<article class="timeline-entry kind-' + esc(e.kind) + '">' +
                '<div class="timeline-meta">' +
                  '<span class="tabular">' + esc(formatClock(e.timestamp)) + '</span>' +
                  '<span class="timeline-phase">' + esc(e.phase || e.kind) + '</span>' +
                '</div>' +
                '<p class="timeline-msg">' + esc(e.message) + '</p>' +
              '</article>'
            );
          }).join("");
          const scrollHost = timelineEl.parentElement;
          if (scrollHost) {
            requestAnimationFrame(() => {
              scrollHost.scrollTop = scrollHost.scrollHeight;
            });
          }
        }

        const pendingCount = state.pendingNotes.length;
        $("pendingNotesHint").textContent = pendingCount
          ? (pendingCount + " 条消息待 Gemini 回复或接收")
          : "";
      }

      function renderActivity() {
        $("navEventCount").textContent = String(state.events.length);
        const counts = (state.guard && state.guard.counts) || {};
        $("activityStats").innerHTML =
          '<span>放行<strong class="stat-val">' + (counts.allow || 0) + '</strong></span>' +
          '<span>批准<strong class="stat-val">' + (counts.approved || 0) + '</strong></span>' +
          '<span>拦截<strong class="stat-val">' + (counts.denied || 0) + '</strong></span>' +
          '<span>脱敏<strong class="stat-val">' + (counts.redacted || 0) + '</strong></span>' +
          '<span>汇报<strong class="stat-val">' + (counts.task || 0) + '</strong></span>';

        const filter = state.activityFilter;
        const rows = state.events.slice().reverse().filter((ev) => {
          if (filter === "all") return true;
          if (filter === "task") return ev.kind === "task";
          if (filter === "allow") return ev.outcome === "allow" || ev.outcome === "approved";
          if (filter === "denied") return ["denied", "deny", "timeout", "pending", "error"].includes(ev.outcome) || ev.kind === "approval";
          if (filter === "redacted") return ev.outcome === "redacted" || ev.kind === "redaction";
          return true;
        });

        const list = $("activityList");
        if (!rows.length) {
          list.innerHTML = '<p class="section-desc" style="padding:16px 4px;">当前筛选下暂无活动记录。</p>';
          return;
        }
        list.innerHTML = rows.slice(0, 140).map((ev) => (
          '<div class="activity-row">' +
            '<span class="activity-time">' + esc(ev.time_str || formatClock(ev.timestamp)) + '</span>' +
            '<span class="activity-tool">' + esc(ev.tool) + '</span>' +
            '<span class="activity-outcome ' + esc(ev.outcome) + '">' + esc(ev.outcome) + '</span>' +
            '<div class="activity-summary">' +
              esc(ev.summary) +
              (ev.detail ? '<span class="activity-detail">' + esc(ev.detail) + '</span>' : "") +
            '</div>' +
          '</div>'
        )).join("");
      }

      function renderDirectories() {
        const g = state.guard;
        if (!g) return;
        const sessionList = $("sessionDirsList");
        const permList = $("permanentDirsList");

        if (!g.session_writable_roots.length) {
          sessionList.innerHTML = '<p class="section-desc">暂无本会话临时放行目录。</p>';
        } else {
          sessionList.innerHTML = g.session_writable_roots.map((p) => (
            '<div class="dir-row">' +
              '<span class="dir-path">' + esc(p) + '</span>' +
              '<button class="ghost-action" data-remove-dir="' + esc(p) + '" type="button">移除</button>' +
            '</div>'
          )).join("");
        }

        if (!g.writable_roots.length) {
          permList.innerHTML = '<p class="section-desc">未配置永久白名单目录。</p>';
        } else {
          permList.innerHTML = g.writable_roots.map((p) => (
            '<div class="dir-row"><span class="dir-path">' + esc(p) + '</span></div>'
          )).join("");
        }
      }

      const toolSources = new Map([
        ["profile", "Profile 关闭"], ["config", "配置禁用"], ["ui", "UI 覆写"], ["missing_dep", "缺依赖"],
      ]);
      const toolList = value => Array.isArray(value) ? value.filter(Boolean) : [];
      const schemaSize = bytes => ((Number(bytes) || 0) / 1024).toFixed(1) + " KB";

      function toolElement(tag, className, text = "") {
        const element = document.createElement(tag);
        element.className = className;
        element.textContent = text;
        return element;
      }

      function setToolText(element, text) {
        if (element.textContent !== text) element.textContent = text;
      }

      function updateToolCount(element, text) {
        if (element.textContent === text) return;
        if (element.textContent && matchMedia("(prefers-reduced-motion: no-preference)").matches) {
          const pulse = element.getAnimations?.().find(animation => animation.animationName === "tool-count-flash");
          if (pulse) {
            pulse.currentTime = 0;
            pulse.play();
          } else element.classList.add("count-flash");
        }
        element.textContent = text;
      }

      function addToolTrack(button) {
        const track = toolElement("span", "tool-track");
        track.setAttribute("aria-hidden", "true");
        track.append(toolElement("span", "tool-thumb"));
        button.append(track);
      }

      function updateToolSwitch(button, checked, pending) {
        button.setAttribute("aria-checked", checked);
        button.dataset.state = checked;
        button.classList.toggle("is-pending", pending);
        button.setAttribute("aria-busy", String(pending));
      }

      function toolRow(name) {
        const row = toolElement("div", "tool-row");
        const info = toolElement("div", "tool-info");
        const tags = toolElement("div", "inline-form");
        const size = toolElement("span", "tool-tag");
        const readOnly = toolElement("span", "tool-tag", "只读");
        const danger = toolElement("span", "tool-tag danger", "高危");
        const source = toolElement("span", "tool-tag source");
        const description = toolElement("p", "");
        const hints = toolElement("p", "");
        tags.append(toolElement("code", "", name), size, readOnly, danger, source);
        info.append(tags, description, hints);
        const toggle = toolElement("button", "tool-switch");
        toggle.type = "button";
        toggle.setAttribute("role", "switch");
        toggle.setAttribute("aria-label", name);
        addToolTrack(toggle);
        toggle.onclick = () => refreshTools({ name, enabled: toggle.dataset.state !== "true" }, toggle);
        row.append(info, toggle);
        return { row, size, readOnly, danger, source, description, hints, toggle };
      }

      function updateToolRow(view, tool) {
        const pending = pendingTools.has(tool.name);
        const enabled = tool.available === true && (pendingTools.get(tool.name) ?? !!tool.enabled);
        view.row.dataset.enabled = String(enabled);
        view.row.classList.toggle("is-pending", pending);
        updateToolSwitch(view.toggle, String(enabled), pending);
        view.toggle.disabled = tool.available !== true;
        view.toggle.title = tool.unavailable_reason || tool.name;
        setToolText(view.size, schemaSize(tool.schema_bytes));
        view.readOnly.hidden = !tool.read_only;
        view.danger.hidden = !tool.destructive;
        setToolText(view.source, toolSources.get(tool.source) || "");
        view.source.hidden = !view.source.textContent;
        setToolText(view.description, tool.description || "");
        view.description.hidden = !tool.description;
        const hints = tool.hints || {};
        const notes = Array.isArray(hints) ? toolList(hints) : Object.entries(hints)
          .filter(([key, value]) => !["readOnlyHint", "destructiveHint"].includes(key) && value != null)
          .map(([key, value]) => `${key}: ${value}`);
        if (tool.unavailable_reason) notes.push(tool.unavailable_reason);
        setToolText(view.hints, notes.join(" · "));
        view.hints.hidden = !notes.length;
        return enabled;
      }

      function createToolGroup() {
        const wrap = $("toolGroupTemplate").content.firstElementChild.cloneNode(true);
        const toggle = wrap.querySelector(".tool-group-switch");
        addToolTrack(toggle);
        return { wrap, toggle, details: wrap.querySelector("details.tool-group"), rows: new Map(),
          title: wrap.querySelector(".tool-group-title"), count: wrap.querySelector(".tool-group-count") };
      }

      function bindToolBatch(button, names, enabled) {
        button.disabled = !names.length;
        button.onclick = () => refreshTools({ tools: Object.fromEntries(names.map(name => [name, enabled])) }, button);
      }

      let toolSnapshot;
      let toolGroups = new Map();
      const pendingTools = new Map();
      let toolQueue = Promise.resolve();
      let pendingProfile = null;
      const profileButtons = $("toolsProfile").querySelectorAll("[data-tool-profile]");
      for (const button of profileButtons) {
        button.onclick = () => refreshTools({ profile: button.dataset.toolProfile }, button);
      }

      function profileBusy() {
        return !!pendingProfile || pendingTools.size > 0 || $("resetToolsBtn").classList.contains("is-pending");
      }

      function renderToolControls(data) {
        const summary = data?.summary || {};
        const groups = toolList(data?.groups);
        selectSegment($("toolsProfile"), "toolProfile", pendingProfile ?? data.tool_profile);
        const busy = profileBusy();
        for (const button of profileButtons) button.disabled = busy;
        setToolText($("toolsWarnings"), toolList(summary.warnings).join("\n"));
        const reset = $("resetToolsBtn");
        reset.setAttribute("aria-disabled", String(!summary.has_overrides));
        reset.title = summary.has_overrides ? "清除所有 UI 覆写，恢复配置默认值" : "当前没有 UI 覆写";
        reset.onclick = () => summary.has_overrides ? refreshTools({ reset: true }, reset) : toast(reset.title);

        const host = $("toolGroups");
        const nextGroups = new Map();
        const allNames = [];
        let enabledCount = summary.enabled_count ?? 0;
        let enabledBytes = summary.schema_bytes_enabled ?? 0;
        for (const group of groups) {
          const tools = toolList(group.tools).filter(tool => tool.name);
          if (!tools.length) continue;
          const label = group.label || group.id || "其他";
          const key = group.id || label;
          const view = toolGroups.get(key) || createToolGroup();
          nextGroups.set(key, view);
          setToolText(view.title, label);
          const rows = new Map();
          const names = [];
          let count = 0;
          for (const tool of tools) {
            const entry = view.rows.get(tool.name) || toolRow(tool.name);
            if (!view.rows.has(tool.name)) view.details.append(entry.row);
            rows.set(tool.name, entry);
            const enabled = updateToolRow(entry, tool);
            if (tool.available === true) names.push(tool.name);
            if (enabled) count++;
            const delta = Number(enabled) - Number(!!tool.enabled);
            enabledCount += delta;
            enabledBytes += delta * (tool.schema_bytes || 0);
          }
          for (const [name, entry] of view.rows) if (!rows.has(name)) entry.row.remove();
          view.rows = rows;
          allNames.push(...names);
          const checked = !count ? "false" : count === names.length ? "true" : "mixed";
          view.wrap.dataset.state = checked;
          updateToolCount(view.count, `${count} / ${names.length}`);
          updateToolSwitch(view.toggle, checked, view.toggle.classList.contains("is-pending"));
          view.toggle.title = `${checked === "true" ? "全部关闭" : "全部开启"}「${label}」`;
          view.toggle.setAttribute("aria-label", view.toggle.title);
          bindToolBatch(view.toggle, names, checked !== "true");
          if (!toolGroups.has(key)) host.append(view.wrap);
        }
        for (const [key, view] of toolGroups) if (!nextGroups.has(key)) view.wrap.remove();
        toolGroups = nextGroups;
        bindToolBatch($("enableAllToolsBtn"), allNames, true);
        updateToolCount($("toolsSummary"), `已启用 ${enabledCount} / ${summary.total ?? 0} 项 · ` +
          `Schema 约 ${schemaSize(enabledBytes)} / ${schemaSize(summary.schema_bytes_total)}`);
      }

      async function refreshTools(payload, button) {
        const changes = payload?.name ? { [payload.name]: payload.enabled } : payload?.tools || {};
        const names = Object.keys(changes);
        if (button && (payload.reset || payload.profile ? profileBusy() :
            pendingProfile || $("resetToolsBtn").classList.contains("is-pending") || names.some(name => pendingTools.has(name)))) return;
        toolQueue = toolQueue.then(() => submitTools(payload, button, names))
          .catch(err => console.error("工具开关同步失败", err));
        if (button) {
          try {
            if (payload.profile) pendingProfile = payload.profile;
            for (const name of names) pendingTools.set(name, changes[name]);
            button.classList.add("is-pending");
            button.setAttribute("aria-busy", "true");
            renderToolControls(toolSnapshot);
          } catch (err) {
            console.error("工具开关预览失败", err);
          }
        }
        return toolQueue;
      }

      async function submitTools(payload, button, names) {
        let saved = false;
        try {
          if (payload) {
            try {
              toolSnapshot = await api("/api/local/tools", { method: "POST", body: JSON.stringify(payload) });
              saved = true;
            } catch (err) {
              toast("更新工具开关失败：" + err.message);
            }
          }
          if (!saved) toolSnapshot = await api("/api/local/tools");
        } catch (err) {
          toast("加载工具开关失败：" + err.message);
        } finally {
          if (payload?.profile) pendingProfile = null;
          for (const name of names) pendingTools.delete(name);
          button?.classList.remove("is-pending");
          button?.setAttribute("aria-busy", "false");
          if (saved) {
            refreshToolState().catch(err => console.error("刷新协作指令失败", err));
            toast("工具开关已保存");
          }
          if (toolSnapshot) renderToolControls(toolSnapshot);
        }
      }

      let toolStateRefresh = Promise.resolve();
      function refreshToolState() {
        toolStateRefresh = toolStateRefresh.catch(() => {}).then(async () => {
          await loadInitialState();
        });
        return toolStateRefresh;
      }

      function renderAll() {
        renderGuardChrome();
        renderTaskSidebar();
        renderWorkspace();
        renderActivity();
      }

      async function loadInitialState() {
        try {
          const data = await api("/api/local/state");
          state.guard = data.guard;
          if (data.control) state.control = data.control;
          state.activeTask = data.active_task;
          state.tasks = data.tasks || [];
          state.pendingNotes = data.pending_notes || [];
          state.events = data.events || [];
          state.prompts = data.prompts || state.prompts;
          renderAll();
        } catch (err) {
          toast("加载状态失败：" + err.message);
        }
      }

      function connectSse() {
        if (state.sse) {
          try { state.sse.close(); } catch (_) {}
        }
        const es = new EventSource("/api/local/events");
        state.sse = es;

        es.addEventListener("hello", (e) => {
          try {
            const data = JSON.parse(e.data);
            if (data.guard) {
              state.guard = data.guard;
              renderGuardChrome();
            }
          } catch (_) {}
        });

        es.addEventListener("guard_status", (e) => {
          try {
            const data = JSON.parse(e.data);
            if (data.guard) {
              state.guard = data.guard;
              renderGuardChrome();
            }
          } catch (_) {}
        });

        es.addEventListener("audit_event", (e) => {
          try {
            const data = JSON.parse(e.data);
            if (data.event) {
              state.events.push(data.event);
              if (state.events.length > 300) state.events = state.events.slice(-300);
            }
            if (data.counts && state.guard) {
              state.guard.counts = data.counts;
            }
            renderActivity();
          } catch (_) {}
        });

        es.addEventListener("task_state", (e) => {
          try {
            const data = JSON.parse(e.data);
            if (data.control) state.control = data.control;
            if ("active_task" in data) state.activeTask = data.active_task;
            if (Array.isArray(data.tasks)) state.tasks = data.tasks;
            if (Array.isArray(data.pending_notes)) state.pendingNotes = data.pending_notes;
            if (typeof data.active_handoff_prompt === "string") {
              state.prompts.active_handoff_prompt = data.active_handoff_prompt;
              $("handoffPromptCode").textContent = data.active_handoff_prompt || "当前尚无活跃长任务。";
            }
            if (typeof data.gemini_system_prompt === "string") {
              state.prompts.gemini_system_prompt = data.gemini_system_prompt;
              state.prompts.is_custom_prompt = !!data.is_custom_prompt;
            }
            if (state.activeTask && (data.change === "task_updated" || data.change === "ai_replied")) {
              state.forceIdle = false;
            }
            renderGuardChrome();
            renderTaskSidebar();
            renderWorkspace();
          } catch (_) {}
        });

        es.addEventListener("server_shutdown", () => {
          state.shuttingDown = true;
          try { es.close(); } catch (_) {}
          const isRestarting = state.guard?.update?.state === "restarting";
          $("topbarStatus").textContent = isRestarting
            ? "热更新完成，正在拉起新版 WinMCP Guard..."
            : "WinMCP Guard 已停止运行";
          $("sidebarModeLabel").textContent = isRestarting ? "重启升级中" : "已停止";
          setTimeout(() => {
            try { window.close(); } catch (_) {}
          }, isRestarting ? 260 : 120);
        });

        es.onerror = () => {
          es.close();
          if (state.shuttingDown) return;
          setTimeout(connectSse, 3000);
        };
      }

      /* ---------- Event Wiring ---------- */

      let themeTimer;
      $("themeToggleBtn").addEventListener("click", () => {
        const root = document.documentElement;
        const next = root.dataset.theme === "dark" ? "light" : "dark";
        clearTimeout(themeTimer);
        root.classList.add("theme-switching");
        root.dataset.theme = next;
        updateThemeIcon();
        try { localStorage.setItem("wmg_theme", next); } catch (_) {}
        themeTimer = setTimeout(() => root.classList.remove("theme-switching"), 180);
      });

      const collapseBtn = $("collapseSidebarBtn");
      const expandBtn = $("expandSidebarBtn");
      const shell = $("appShell");
      const sidebar = $("sidebar");
      const mainStage = shell.querySelector(".main-stage");
      const narrowScreen = matchMedia("(max-width: 760px)");
      const sidebarMotion = matchMedia("(prefers-reduced-motion: no-preference)");
      const measureSegments = () => segments.forEach(segment => alignSegment(segment));

      function syncSidebar(expanded, transferFocus) {
        const drawer = narrowScreen.matches && expanded;
        shell.classList.toggle("mobile-drawer-open", drawer);
        sidebar.inert = !expanded;
        mainStage.inert = drawer;
        expandBtn.inert = expanded;
        for (const button of [collapseBtn, expandBtn]) {
          button.setAttribute("aria-expanded", String(expanded));
        }
        if (drawer) {
          sidebar.setAttribute("role", "dialog");
          sidebar.setAttribute("aria-modal", "true");
        } else {
          sidebar.removeAttribute("role");
          sidebar.removeAttribute("aria-modal");
        }
        if (transferFocus && !shell.inert) {
          (expanded ? collapseBtn : expandBtn).focus({ preventScroll: true });
        }
      }

      function toggleSidebar(expanded) {
        if (!narrowScreen.matches) {
          shell.classList.toggle("sidebar-collapsed", !expanded);
          shell.classList.toggle("sidebar-entering", expanded && sidebarMotion.matches);
          if (!sidebarMotion.matches) requestAnimationFrame(measureSegments);
        }
        syncSidebar(expanded, true);
      }

      function closeDrawer() {
        if (shell.classList.contains("mobile-drawer-open")) syncSidebar(false, true);
      }

      function syncViewport() {
        const expanded = !narrowScreen.matches && !shell.classList.contains("sidebar-collapsed");
        const transferFocus = expanded ? document.activeElement === expandBtn : sidebar.contains(document.activeElement);
        shell.classList.remove("sidebar-entering");
        syncSidebar(expanded, transferFocus);
        requestAnimationFrame(measureSegments);
      }

      sidebar.addEventListener("transitionend", event => {
        if (event.target === sidebar && event.propertyName === "flex-basis") measureSegments();
      });
      sidebarMotion.addEventListener("change", () => {
        shell.classList.remove("sidebar-entering");
        requestAnimationFrame(measureSegments);
      });
      narrowScreen.addEventListener("change", syncViewport);
      syncViewport();
      collapseBtn.addEventListener("click", () => toggleSidebar(false));
      expandBtn.addEventListener("click", () => toggleSidebar(true));
      $("sidebarBackdrop").addEventListener("click", closeDrawer);

      document.querySelectorAll(".nav-item").forEach((btn) => {
        btn.addEventListener("click", () => {
          if (btn.dataset.view === "workspace" && !state.activeTask) {
            state.forceIdle = true;
          }
          setView(btn.dataset.view);
          renderWorkspace();
        });
      });

      $("backToIdleBtn").addEventListener("click", () => {
        state.forceIdle = true;
        renderTaskSidebar();
        renderWorkspace();
        $("idleInput").focus();
      });

      async function setMode(mode) {
        try {
          const res = await api("/api/local/mode", { method: "POST", body: JSON.stringify({ mode }) });
          state.guard = res.guard;
          renderGuardChrome();
          toast("已切换为 " + (MODE_LABELS[mode] || mode));
        } catch (err) {
          toast(err.message);
        }
      }

      document.querySelectorAll("#idleModeSegment .seg-btn, #accessModeSegment .seg-btn").forEach((btn) => {
        btn.addEventListener("click", () => setMode(btn.dataset.mode));
      });

      $("chatModeSegment").addEventListener("click", (e) => {
        const btn = e.target.closest("[data-chat-mode]");
        if (!btn) return;
        state.chatMode = btn.dataset.chatMode;
        selectSegment($("chatModeSegment"), "chatMode", state.chatMode);
      });

      async function togglePauseAi(forcePaused) {
        const target = typeof forcePaused === "boolean" ? forcePaused : !state.control.ai_paused;
        try {
          const res = await api("/api/local/pause", {
            method: "POST",
            body: JSON.stringify({ paused: target }),
          });
          if (res.control) state.control = res.control;
          if (res.active_task) state.activeTask = res.active_task;
          renderAll();
          toast(target ? "已踩下急刹车，锁定 AI 执行类工具" : "已恢复 AI 执行权限");
        } catch (err) {
          toast(err.message);
        }
      }

      $("topbarPauseBtn").addEventListener("click", () => togglePauseAi());
      $("dockPauseBtn").addEventListener("click", () => togglePauseAi());
      $("resumeAiBtn").addEventListener("click", () => togglePauseAi(false));

      $("killSwitchBtn").addEventListener("click", async () => {
        if (!state.guard) return;
        const engage = !state.guard.is_killed;
        try {
          const res = await api("/api/local/kill-switch", {
            method: "POST",
            body: JSON.stringify({ engage }),
          });
          state.guard = res.guard;
          renderGuardChrome();
          toast(engage ? "已紧急熔断所有远端连接" : "已恢复本机守护服务");
        } catch (err) {
          toast(err.message);
        }
      });

      bindCopy(["quickCopyMcpBtn", "connectCopyMcpBtn"], " MCP 地址", () => {
        const g = state.guard;
        const tun = g && g.tunnel;
        if (tun && tun.managed && !tun.ready) {
          const reason = tun.state === "starting"
            ? "公网隧道正在启动，请稍等几秒拿到 https 地址后再复制"
            : ("公网隧道未就绪（" + (tun.headline || "连接失败") + "），不能用 127.0.0.1 接入 Gemini；请先按提示处理后点「重连隧道」");
          setView("connect");
          return { error: reason };
        }
        return g?.public_mcp_url || g?.mcp_url || "";
      });

      let reconnectingTunnel = false;
      async function triggerReconnectTunnel() {
        if (reconnectingTunnel) return;
        reconnectingTunnel = true;
        const btns = [$("connectReconnectTunnelBtn"), $("tunnelBannerReconnectBtn")].filter(Boolean);
        for (const b of btns) {
          b.disabled = true;
          b.dataset.prevLabel = b.textContent;
          b.textContent = "重连中...";
        }
        try {
          const res = await api("/api/local/tunnel/reconnect", { method: "POST", body: "{}" });
          if (res.guard) state.guard = res.guard;
          renderGuardChrome();
          toast(res.ok ? ("隧道已重连：" + (res.mcp_url || state.guard?.public_mcp_url || state.guard?.mcp_url || "")) : (res.detail || "隧道重连失败，请查看诊断提示"));
        } catch (err) {
          toast(err.message);
        } finally {
          reconnectingTunnel = false;
          for (const b of btns) {
            b.disabled = false;
            b.textContent = b.dataset.prevLabel || "重连隧道";
          }
        }
      }
      if ($("connectReconnectTunnelBtn")) {
        $("connectReconnectTunnelBtn").addEventListener("click", triggerReconnectTunnel);
      }
      if ($("tunnelBannerReconnectBtn")) {
        $("tunnelBannerReconnectBtn").addEventListener("click", triggerReconnectTunnel);
      }
      if ($("tunnelBannerActivityBtn")) {
        $("tunnelBannerActivityBtn").addEventListener("click", () => setView("activity"));
      }

      function syncTunnelModeInputs() {
        const modeEl = $("tunnelModeSelect");
        const urlEl = $("tunnelPublicUrlInput");
        const cfRow = $("tunnelCfConfigRow");
        if (!modeEl) return;
        const mode = modeEl.value;
        if (urlEl) {
          urlEl.disabled = mode === "quick";
          if (mode === "quick") urlEl.placeholder = "quick 模式下自动获取临时域名，无需填写";
          else urlEl.placeholder = "https://your-domain.example.com";
        }
        if (cfRow) cfRow.style.display = mode === "named" ? "flex" : "none";
      }

      async function loadTunnelConfig() {
        const modeEl = $("tunnelModeSelect");
        if (!modeEl) return;
        try {
          const res = await api("/api/local/tunnel/config");
          const cfg = res && res.tunnel_config;
          if (!cfg) return;
          modeEl.value = cfg.mode || "quick";
          if ($("tunnelPublicUrlInput")) $("tunnelPublicUrlInput").value = cfg.public_base_url || "";
          if ($("tunnelCfConfigInput")) $("tunnelCfConfigInput").value = cfg.cloudflared_config || "";
          if ($("tunnelConfigStatus")) $("tunnelConfigStatus").textContent = "当前配置来源：" + (cfg.config_file || "config.local.yaml");
          syncTunnelModeInputs();
        } catch (err) {
          if ($("tunnelConfigStatus")) $("tunnelConfigStatus").textContent = "读取配置失败：" + (err.message || err);
        }
      }

      if ($("tunnelModeSelect")) {
        $("tunnelModeSelect").addEventListener("change", syncTunnelModeInputs);
        loadTunnelConfig();
      }
      if ($("saveTunnelConfigBtn")) {
        $("saveTunnelConfigBtn").addEventListener("click", async () => {
          const btn = $("saveTunnelConfigBtn");
          const statusEl = $("tunnelConfigStatus");
          btn.disabled = true;
          btn.textContent = "保存中...";
          try {
            const payload = {
              mode: $("tunnelModeSelect") ? $("tunnelModeSelect").value : "quick",
              public_base_url: $("tunnelPublicUrlInput") ? $("tunnelPublicUrlInput").value.trim() : "",
              cloudflared_config: $("tunnelCfConfigInput") ? $("tunnelCfConfigInput").value.trim() : "",
            };
            const res = await api("/api/local/tunnel/config", { method: "POST", body: JSON.stringify(payload) });
            const saved = res && res.tunnel_config;
            if (saved) {
              if ($("tunnelPublicUrlInput")) $("tunnelPublicUrlInput").value = saved.public_base_url || "";
              if (statusEl) statusEl.textContent = "已保存到 " + (saved.config_file || "config.local.yaml") + "，重启 WinMCP Guard 后生效。";
            }
            toast("已保存自定义隧道配置，重启服务后生效");
          } catch (err) {
            if (statusEl) statusEl.textContent = "保存失败：" + (err.message || err);
            toast(err.message || "保存失败");
          } finally {
            btn.disabled = false;
            btn.textContent = "保存隧道配置";
          }
        });
      }

      async function handleCheckUpdate() {
        const btn = $("connectCheckUpdateBtn");
        if (btn) { btn.disabled = true; btn.textContent = "检查中..."; }
        try {
          const res = await api("/api/local/update/check", { method: "POST", body: "{}" });
          if (res.guard) state.guard = res.guard;
          renderGuardChrome();
          const u = res.update || state.guard?.update;
          if (!res.ok) {
            toast("检查更新失败：" + (res.detail || u?.last_error || "请检查网络/代理"));
          } else if (u?.update_available) {
            toast("发现新版本 " + u.latest_tag + "，可点击「一键热更新」升级！");
          } else {
            toast("当前已是最新版本 v" + (u?.current_version || state.guard?.version || ""));
          }
        } catch (err) {
          toast(err.message);
        } finally {
          renderUpdateUi();
        }
      }

      async function handleApplyUpdate() {
        const u = state.guard?.update;
        if (u && u.tunnel_mode === "quick") {
          const ok = window.confirm(
            "你当前使用的是免域名临时隧道（Quick Tunnel），热更新重启后会生成新的 *.trycloudflare.com 地址，重启后需要在 Gemini 连接器里同步更新 URL。\n\n确认立即热更新并重启吗？"
          );
          if (!ok) return;
        }
        try {
          toast("开始热更新，请勿关闭电源...");
          const res = await api("/api/local/update/apply", { method: "POST", body: "{}" });
          if (res.guard) state.guard = res.guard;
          renderGuardChrome();
          if (!res.ok) {
            toast("热更新未完成：" + (res.detail || "请查看实时日志"));
          } else if (res.already_latest) {
            toast(res.detail || "当前已是最新版本");
          } else if (res.restarting) {
            toast("已升级至 " + (res.updated_to || "新版") + "，正在无缝重启并弹出新版控制台...");
          } else {
            toast("已升级至 " + (res.updated_to || "新版") + "，请重启 WinMCP Guard 生效");
          }
        } catch (err) {
          toast(err.message);
          renderUpdateUi();
        }
      }

      $("connectCheckUpdateBtn")?.addEventListener("click", handleCheckUpdate);
      $("connectApplyUpdateBtn")?.addEventListener("click", handleApplyUpdate);
      $("applyUpdateBtn")?.addEventListener("click", handleApplyUpdate);
      $("dismissUpdateBtn")?.addEventListener("click", async () => {
        try {
          const res = await api("/api/local/update/dismiss", { method: "POST", body: "{}" });
          if (res.guard) state.guard = res.guard;
          renderGuardChrome();
        } catch (err) {
          toast(err.message);
        }
      });
      bindCopy(["connectCopyPinBtn", "sugCopyPinBtn"], " OAuth 管理员 PIN", async () => {
        const res = await api("/api/local/secrets/pin", { method: "POST", body: "{}" });
        return res.pin;
      });
      bindCopy(["sugCopyPromptBtn", "copySystemPromptBtn"], " Gemini 全局协作指令",
        () => $("geminiPromptEditor").value || state.prompts.gemini_system_prompt);
      bindCopy(["copyHandoffBtn", "connectCopyHandoffBtn"], "换窗交接单", () => state.prompts.active_handoff_prompt);
      $("geminiPromptEditor").addEventListener("input", () => {
        state.promptDirty = true;
        $("promptStatusNote").textContent = "有未保存修改，点击「保存指令」立即生效并同步进 MCP 协议。";
      });
      $("savePromptBtn").addEventListener("click", async () => {
        const text = $("geminiPromptEditor").value;
        try {
          const res = await api("/api/local/instructions", {
            method: "POST",
            body: JSON.stringify({ text }),
          });
          state.prompts.gemini_system_prompt = res.gemini_system_prompt;
          state.prompts.is_custom_prompt = !!res.is_custom_prompt;
          state.promptDirty = false;
          $("geminiPromptEditor").value = res.gemini_system_prompt;
          renderGuardChrome();
          toast("已保存自定义全局指令并同步到 MCP 协议");
        } catch (err) {
          toast(err.message);
        }
      });
      $("resetPromptBtn").addEventListener("click", async () => {
        try {
          const res = await api("/api/local/instructions", {
            method: "POST",
            body: JSON.stringify({ reset: true }),
          });
          state.prompts.gemini_system_prompt = res.gemini_system_prompt;
          state.prompts.is_custom_prompt = false;
          state.promptDirty = false;
          $("geminiPromptEditor").value = res.gemini_system_prompt;
          renderGuardChrome();
          toast("已恢复默认全局指令");
        } catch (err) {
          toast(err.message);
        }
      });
      $("sugOpenActivityBtn").addEventListener("click", () => setView("activity"));

      async function sendIdleMessage() {
        const ta = $("idleInput");
        const text = ta.value.trim();
        if (!text) return;
        ta.value = "";
        try {
          const res = await api("/api/local/steering", {
            method: "POST",
            body: JSON.stringify({ text, mode: "auto", create_task_if_empty: true }),
          });
          if (res.control) state.control = res.control;
          if (res.active_task) {
            state.activeTask = res.active_task;
            state.forceIdle = false;
          }
          toast(
            res.note && res.note.mode === "pause"
              ? "已识别叫停指令：锁定执行工具，等待 Gemini 回复"
              : "已发送对话：Gemini 执行下一步前将先回复你"
          );
          await loadInitialState();
        } catch (err) {
          toast(err.message);
        }
      }

      $("idleSendBtn").addEventListener("click", sendIdleMessage);
      $("idleInput").addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          sendIdleMessage();
        }
      });

      async function sendSteeringNote() {
        const ta = $("steeringInput");
        const text = ta.value.trim();
        if (!text) return;
        ta.value = "";
        try {
          const res = await api("/api/local/steering", {
            method: "POST",
            body: JSON.stringify({
              text,
              mode: state.chatMode,
              task_id: state.activeTask ? state.activeTask.task_id : null,
            }),
          });
          if (res.control) state.control = res.control;
          toast(
            res.note && res.note.mode === "pause"
              ? "已触发急刹车并锁住执行工具，等待 Gemini 回复"
              : (res.note && res.note.mode === "reply"
                  ? "已发送必回对话：Gemini 下次工具调用前会先回复"
                  : "已静默入队，将在下次工具返回时附带")
          );
        } catch (err) {
          toast(err.message);
        }
      }

      $("steeringSendBtn").addEventListener("click", sendSteeringNote);
      $("steeringInput").addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
          e.preventDefault();
          sendSteeringNote();
        }
      });

      $("taskHistoryList").addEventListener("click", async (e) => {
        const delBtn = e.target.closest("[data-delete-task]");
        if (delBtn) {
          e.stopPropagation();
          const delId = delBtn.dataset.deleteTask;
          try {
            const res = await api("/api/local/tasks/" + encodeURIComponent(delId), { method: "DELETE" });
            state.activeTask = res.active_task || null;
            state.tasks = res.tasks || [];
            state.prompts.active_handoff_prompt = res.active_handoff_prompt || "";
            if (!state.activeTask) state.forceIdle = true;
            renderAll();
            toast("已删除任务记录");
          } catch (err) {
            toast(err.message);
          }
          return;
        }
        const btn = e.target.closest("[data-task-id]");
        if (!btn) return;
        const tid = btn.dataset.taskId;
        try {
          const res = await api("/api/local/tasks/" + encodeURIComponent(tid) + "/select", { method: "POST", body: "{}" });
          state.activeTask = res.active_task;
          state.prompts.active_handoff_prompt = res.handoff_prompt || "";
          state.forceIdle = false;
          setView("workspace");
          renderAll();
        } catch (err) {
          toast(err.message);
        }
      });

      $("clearCompletedTasksBtn").addEventListener("click", async () => {
        try {
          const res = await api("/api/local/tasks?status=completed", { method: "DELETE" });
          state.activeTask = res.active_task || null;
          state.tasks = res.tasks || [];
          state.prompts.active_handoff_prompt = res.active_handoff_prompt || "";
          if (!state.activeTask) state.forceIdle = true;
          renderAll();
          toast(res.removed ? ("已清理 " + res.removed + " 条已完成任务") : "没有可清理的已完成任务");
        } catch (err) {
          toast(err.message);
        }
      });

      $("completeTaskBtn").addEventListener("click", async () => {
        if (!state.activeTask) return;
        try {
          await api("/api/local/tasks/" + encodeURIComponent(state.activeTask.task_id) + "/complete", {
            method: "POST",
            body: JSON.stringify({ summary: "由用户在控制台手动标记完成" }),
          });
          toast("任务已标记完成");
        } catch (err) {
          toast(err.message);
        }
      });

      // Modal for structured new task
      const modal = $("newTaskModal");
      modal.toggleAttribute("data-discrete", canTransitionDisplay());
      for (const banner of [$("pauseBanner"), $("tunnelBanner"), $("approvalTray")]) {
        banner.toggleAttribute("data-discrete", modal.hasAttribute("data-discrete"));
      }
      let previousFocus;
      let modalGen = 0;
      let creatingTask = false;
      const openModal = event => {
        ++modalGen;
        previousFocus = event.currentTarget;
        modal.inert = false;
        modal.removeAttribute("data-closing");
        modal.classList.add("open");
        $("appShell").inert = true;
        $("modalTaskTitle").focus();
      };
      const closeModal = async () => {
        if (!modal.classList.contains("open") || modal.hasAttribute("data-closing")) return;
        const gen = ++modalGen;
        modal.inert = true;
        await playExit(modal);
        if (gen !== modalGen) return;
        modal.classList.remove("open");
        modal.removeAttribute("data-closing");
        modal.inert = false;
        $("appShell").inert = false;
        const target = [previousFocus, expandBtn, $("steeringInput"), $("idleInput"), document.querySelector(".nav-item.active")]
          .find(el => el && el.isConnected && !el.closest("[inert]") && el.offsetParent !== null && !el.disabled);
        target?.focus({ preventScroll: true });
      };
      document.addEventListener("keydown", event => {
        if (event.key !== "Escape" || event.isComposing || event.repeat || event.defaultPrevented) return;
        if (modal.classList.contains("open")) closeModal();
        else closeDrawer();
      });

      $("openNewTaskModalBtn").addEventListener("click", openModal);
      $("newTaskSidebarBtn").addEventListener("click", openModal);
      $("quickNewTaskBtn").addEventListener("click", openModal);
      $("modalCancelBtn").addEventListener("click", closeModal);
      $("newTaskModal").addEventListener("click", (e) => {
        if (e.target === $("newTaskModal")) closeModal();
      });

      const createBtn = $("modalCreateBtn");
      createBtn.addEventListener("click", async () => {
        if (creatingTask || modal.inert || !modal.classList.contains("open")) return;
        const title = $("modalTaskTitle").value.trim();
        const goal = $("modalTaskGoal").value.trim();
        const steps = $("modalTaskSteps").value.trim();
        if (!title) {
          toast("请先填写任务名称");
          return;
        }
        const gen = modalGen;
        creatingTask = true;
        createBtn.disabled = true;
        try {
          const res = await api("/api/local/tasks", {
            method: "POST",
            body: JSON.stringify({ title, goal, steps }),
          });
          state.activeTask = res.task;
          state.prompts.active_handoff_prompt = res.handoff_prompt || "";
          state.forceIdle = false;
          if (gen === modalGen) {
            $("modalTaskTitle").value = "";
            $("modalTaskGoal").value = "";
            $("modalTaskSteps").value = "";
            setView("workspace");
            renderWorkspace();
            closeModal();
          }
          await loadInitialState();
          toast("已创建长任务");
        } catch (err) {
          toast(err.message);
        } finally {
          creatingTask = false;
          createBtn.disabled = false;
        }
      });

      // Activity Filter
      $("activityFilterSegment").addEventListener("click", (e) => {
        const btn = e.target.closest("[data-filter]");
        if (!btn) return;
        state.activityFilter = btn.dataset.filter;
        selectSegment($("activityFilterSegment"), "filter", state.activityFilter);
        renderActivity();
      });

      // Directory management
      async function pickNativeDir() {
        try {
          const res = await api("/api/local/directories", { method: "POST", body: JSON.stringify({ pick: true }) });
          if (res.ok && res.added) {
            state.guard = res.guard;
            renderGuardChrome();
            toast("已临时放行目录：" + res.added);
          }
        } catch (err) {
          toast(err.message);
        }
      }

      $("pickDirBtn").addEventListener("click", pickNativeDir);
      $("idlePickDirBtn").addEventListener("click", pickNativeDir);

      $("addDirSubmitBtn").addEventListener("click", async () => {
        const input = $("addDirInput");
        const path = input.value.trim();
        if (!path) return;
        try {
          const res = await api("/api/local/directories", { method: "POST", body: JSON.stringify({ path }) });
          input.value = "";
          state.guard = res.guard;
          renderGuardChrome();
          toast("已临时放行目录");
        } catch (err) {
          toast(err.message);
        }
      });

      $("clearDirsBtn").addEventListener("click", async () => {
        try {
          const res = await api("/api/local/directories", { method: "DELETE" });
          state.guard = res.guard;
          renderGuardChrome();
          toast("已清空临时可写目录");
        } catch (err) {
          toast(err.message);
        }
      });

      $("sessionDirsList").addEventListener("click", async (e) => {
        const btn = e.target.closest("[data-remove-dir]");
        if (!btn) return;
        const p = btn.dataset.removeDir;
        try {
          const res = await api("/api/local/directories?path=" + encodeURIComponent(p), { method: "DELETE" });
          state.guard = res.guard;
          renderGuardChrome();
          toast("已移除临时目录");
        } catch (err) {
          toast(err.message);
        }
      });

      // Synced Approval Clicks
      $("approvalTray").addEventListener("click", async (e) => {
        const btn = e.target.closest("[data-apr-id]");
        if (!btn) return;
        const reqId = btn.dataset.aprId;
        const outcome = btn.dataset.outcome;
        try {
          await api("/api/local/approvals/" + encodeURIComponent(reqId), {
            method: "POST",
            body: JSON.stringify({ outcome }),
          });
          toast(outcome === "deny" ? "已拒绝该操作" : "已批准该操作");
          await loadInitialState();
        } catch (err) {
          toast(err.message);
        }
      });

      $("closeBehaviorBtn").addEventListener("click", async () => {
        const cur = state.guard ? state.guard.exit_on_console_close !== false : true;
        const next = !cur;
        try {
          const res = await api("/api/local/preferences", {
            method: "POST",
            body: JSON.stringify({ exit_on_console_close: next }),
          });
          if (res.guard) state.guard = res.guard;
          renderGuardChrome();
          toast(next ? "已开启：关闭此窗口将自动停止全部服务" : "已切换：关闭此窗口后驻留右下角托盘继续运行");
        } catch (err) {
          toast(err.message);
        }
      });

      $("shutdownAppBtn").addEventListener("click", async () => {
        state.shuttingDown = true;
        if (state.sse) {
          try { state.sse.close(); } catch (_) {}
        }
        try {
          await api("/api/local/shutdown", { method: "POST", body: JSON.stringify({}) });
          $("topbarStatus").textContent = "正在停止 WinMCP Guard 与隧道...";
          toast("已停止 WinMCP Guard 服务");
          setTimeout(() => {
            try { window.close(); } catch (_) {}
          }, 180);
        } catch (err) {
          state.shuttingDown = false;
          toast(err.message);
          connectSse();
        }
      });

      window.addEventListener("pagehide", () => {
        if (state.shuttingDown) return;
        if (state.sse) {
          try { state.sse.close(); } catch (_) {}
        }
        try {
          navigator.sendBeacon("/api/local/console-closed", new Blob(["{}"], { type: "application/json" }));
        } catch (_) {}
      });

      updateThemeIcon();
      loadInitialState();
      connectSse();
    })();
  </script>
</body>
</html>
"""
