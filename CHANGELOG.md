# Changelog

## v0.4.0 (2026-12-08)

### 新增：网页端长任务连续工作 & 边做边汇报引擎
- **持久化任务板与跨窗口交接工具**（新增 `task_begin`、`task_report`、`task_context`，内置工具扩充至 29 项，均免审批弹窗）：
  - 支持记录总目标、有序步骤清单（`pending` / `in_progress` / `done` / `blocked` / `skipped`）、实时焦点（`focus`）、阶段性中文进度汇报、已验证事实、已排除弯路与涉及文件；
  - 持久化至 `state/tasks/tasks_state.json` 并同步维护可读交接快照 `state/tasks/active_handoff.md`；
  - 新对话或断线重连后调用 `task_context(action="resume")`（或在 `machine_profile` 自动感知活跃任务提示）即可 3 秒恢复高密度现场工作记忆。
- **上下文瘦身与大输出自动落盘（Spillover）**：
  - 大对象切换紧凑 JSON 序列化以节省网页端上下文 token；
  - 单次工具返回超过 `redactor.inline_spillover_chars`（默认 `16,000` 字符）时，先经过出站密钥脱敏再自动落盘至 `state/spillover/`，仅向模型回传头尾精炼预览与落盘路径，支持按需 `file_read(start_line, end_line)` / `file_grep` 精准回查。
- **MCP 协议协作引导与双向“实时耳返”纠偏**：
  - 在 MCP `initialize` 响应下发 `instructions` 连续工作协作约束，并在控制台「接入与指令」提供一键复制的中文 Prompt；
  - 在桌面控制台底部输入框发送纠偏留言后，会在 Gemini 下一次调用任意 MCP 工具时自动附带 `_console_user_notes` 投递，并在时间线上实时更新送达状态。

### 新增：仿 Gemini 桌面端暗/亮双主题本地控制台
- **现代化桌面交互体验**：
  - 新增本机托管 Web 控制台（`/ui` + `/api/local/*` + `/api/local/events` SSE 实时流），启动时通过独立隔离 Profile 的 Edge/Chrome `--app` 无地址栏窗口打开（经典 Tk 日志窗保留在托盘备选菜单）；
  - 支持暗/亮双主题一键切换与零闪屏加载、星云径向光晕、可折叠历史任务侧栏、悬浮圆角大胶囊输入框、分段胶囊模式切换器、长任务步骤与实时汇报双栏工作台、实时活动过滤、可视化热授权目录管理（支持拉起 Windows 原生文件夹选择器）及 390px 窄屏响应式侧挂；
  - 同步升级 OAuth 2.1 授权页与根状态页，统一全产品暗/亮自适应视觉语言。
- **安全与审批联动**：
  - 本机控制台采用**三重防公网穿透锁**（拒绝 Cloudflare/代理转发头 + 强制本机 Host + 256-bit 内存随机令牌换 `HttpOnly` Cookie，并自动加入脱敏库），公网隧道访问 `/ui` 直接 `403`；
  - 升级 `ApprovalManager` 支持**控制台顶部审批卡片 ↔ 桌面置顶 Tk 审批窗双端抢答**，任意一端处理后另一端自动关闭。

### 测试与质量
- 新增 `tests/test_v04_continuity_and_console.py`，全量单元测试 **27 / 27 passed**。

---

## v0.3.1 (2026-12-04)

- 合并 PR #1（感谢 `@dayDReam-10`）：修正 `pyproject.toml` 中 `[project.urls]` 导致 `dependencies` 作用域错位的问题；
- 对齐 PEP 639 许可证声明（`setuptools>=77.0` + `license = "MIT"` + `license-files = ["LICENSE"]`），消除高版本 setuptools `InvalidConfigError`；
- 新增 `test_pyproject_packaging_metadata_valid` 打包元数据防回退单测。

---

## v0.3.0 (2026-12-03)

- 首个开源版本发布：100% 独立无上游依附 Windows MCP 桥接与安全守护完全体（OAuth 2.1 + PKCE、26 项内置工具、四档策略防火墙、会话目录热授权、出站密钥脱敏盾、Cloudflare Tunnel 直管、系统托盘与一键紧急熔断）。
