# WinMCP Guard

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?logo=windows&logoColor=white)](https://www.microsoft.com/windows)
[![Protocol MCP](https://img.shields.io/badge/MCP-StreamableHTTP%20%2B%20OAuth%202.1-10B981)](https://modelcontextprotocol.io/)
[![License MIT](https://img.shields.io/badge/License-MIT-F59E0B)](LICENSE)

**一个 美妙绝伦、开箱即用的 Windows MCP 桥接与安全守护框架**-------将网页端的AI对话助手鞭策成可以在你电脑上工作的agent

且全程无反代,意味着封号的风险几乎没有

其内置 **OAuth 2.1 + PKCE 鉴权服务器**、**MCP StreamableHTTP 服务端**、**32 个原生 Windows Agent 工具（含代码骨架导航、长任务连续工作、控制台实时对讲与硬刹车引擎）**、**全盘策略防火墙与会话级目录热授权**、**仿 Gemini 桌面端暗/亮双主题本地控制台 + 双向联动 HITL 审批**、**极速出站密钥脱敏盾与智能日志压缩落盘（`spill:` 短句柄）**、**Cloudflare Tunnel 直管**与**系统托盘一键紧急熔断**。

无需依赖任何第三方 MCP 服务端，全部能力打包在一个零外部上游依附、MIT 协议开源的 Python 项目中（同时也保留可选的 `proxy` 模式，可作为前置安全防火墙挂载在其他 StreamableHTTP MCP 服务之前）。

需要注意的是,如果想方便地使用本项目,最好拥有一个自己的域名,否则每次使用都需要一次授权,还是挺麻烦的

---

## v0.6.0 极速宿主机外骨骼 & 官方 Gemini 桌面端深度协同

顺势将看屏视觉、公网搜索与轻度单目录整理放权给官方 Gemini Windows 桌面端（Window Sharing / Connected Local Folders），集中发力官方沙盒做不到的 5 项硬核宿主机能力：

- **常驻 PowerShell 会话池（10×–16× 提速）**：新增 `shell_pool.py` 维护热启动 `pwsh` / `powershell.exe` 常驻工作池（非 Windows 自动回退 `bash`），实测连续 20 条热命令低至 **~23 ms/条**（冷启动 PowerShell 5.1 约 370 ms/条）；保持单调用 `cwd`/环境变量/变量严格隔离、`run_shell(commands=[...])` 同批共享变量、超时精准杀树与自动补池。
- **常驻 Python 内核（`run_python(session=..., reset=...)`）**：新增 `py_kernel.py` 支持命名常驻会话，首次加载 `numpy`/`pandas`/`openpyxl` 后跨调用复用变量与导入库（实测二次调用低至 **~3 ms**，较冷启动提速 **50×+**）；采用 `os.dup(0/1)` FD 级协议隔离（C 扩展直写 fd 1/2 不污染协议）、支持类 Jupyter 末行表达式自动回显与空闲自动回收。
- **超轻量深层 UIA 定位 + 桌面宏批处理（`gui_state` / `gui_action`）**：
  - `gui_state` 默认 `screenshot=false`（省下公网回传大图流量，把看屏交给官方窗口共享，仍保留 `screenshot=true` 与 `image_format` 兼容其他客户端），遍历深度提至 **16 层**（最高 24 层）并自动跳过无名布局容器，直达 Electron/Chromium 深层交互控件；
  - `gui_action` 新增最多 20 步有序宏 `steps=[...]`（支持 `wait` 延时与 `stop_on_error`）以及 `return_state=true` 同轮附带精炼 UIA 终态，把 4–5 轮公网往返压缩到 **1 轮**。
- **Cloudflare 隧道假 IP / TUN 断链自愈 + 非 SSE GZip 压缩**：
  - `ProcessSupervisor` 新增后台增量日志看门狗，自动识别 Clash/TUN 切换遗留的 `198.18.x.x:7844` Fake-IP 僵死、`no free edge addresses left` 与进程异常退出，按指数退避自动重连（保留 `http2` 默认协议、绝不误杀正常 `context canceled`、紧急熔断时立即停止看门狗）；
  - 控制台接入页与系统托盘菜单均新增一键 **「重连隧道」**（本机独占 `POST /api/local/tunnel/reconnect`）；
  - 新增外科级 `_NonSseGZipMiddleware` 压缩 ≥1KB 的 JSON/HTML 响应，严格跳过 `text/event-stream` SSE 与 `HEAD`，保证保活心跳与实时流零缓冲。
- **柔化默认汇报催促 & 零新增硬依赖**：默认静默催促调软为 **8 次 / 45s 冷却**（可在 `tasks.*` 自由配置或关闭），与官方 Task 模式进度条和谐共处，同时 100% 保留 `console_say` 实时对讲、硬刹车急停、`task_context` 跨窗交接与全套本地安全防线。

## v0.5.0 性能与上下文大瘦身亮点

- **全链路异步化、主循环零阻塞**：脱敏引擎字面量预筛 + 去重复扫描（2MB 日志格式化从 **~662ms → ~25ms**，事件循环最大停顿从 **677ms → < 35ms**）；任务状态后台单线程异步落盘（满载汇报 **295ms → < 1ms**）；审计日志常驻写线程轮转与控制台 SSE 80ms 合并推送。
- **网页端上下文极限省 token**：
  - 新增 **`file_outline`** 代码骨架工具 + `file_read(symbol=...)` 先看结构再精准读函数；
  - `file_edit` / `file_patch` 默认返回紧凑行号统计与 ±2 行片段（告别动辄 8KB diff 刷屏）；
  - 截图自动缩放压缩为高质 JPEG（体积直降 **65%+**），`browser_snapshot` 默认不截图且正文 8,000 字可分页；
  - 超大输出按 token/字符双预算智能落盘（预览自动去 ANSI 乱码、折重复行/进度行/冗长栈帧，完整原文无损留存并用 `spill:<6位短码>` 秒查）；
  - `file_grep` 升级流式 `rg` 提前截断 + 按文件分组 + `files_only`，新增 `tool_profile`（`full`/`dev`/`minimal`）工具档位。
- **内存与遍历加速**：目录遍历非符号链接词法快路径（~960 项 `file_tree` **244ms → ~18ms**）；后台任务日志实时流式落盘至 `state/jobs/`（内存仅留 200 行，`job_tail` 支持 `grep`/`since_line` 与 `job:<id>` 短句柄）；Playwright 浏览器闲置 10 分钟自动回收内存。

## v0.4.x 核心特性回顾

- **真·实时双向对讲 & 硬刹车急停（v0.4.1 新增）**：
  - 彻底解决网页端后台循环“闷头跑不听话、发消息也不停、全程不说话”的痛点：
  - 新增第 30 项免审内置工具 **`console_say`**：让 AI 无需结束后台工具链即可直接在本地桌面控制台以 Gemini 气泡形式和你实时聊天、答疑或汇报；
  - **必回对话闸门（Reply-Gate）**：在控制台默认发话后，暂缓 AI 下一次执行类工具，强制它先用 `console_say` 正面回复，回复完自动解锁继续；
  - **硬刹车急停（Pause-Gate）**：点击顶栏/底部「暂停 AI」或直接输入包含“停下/暂停/别做了/stop”的消息，**立即锁定全部执行类工具**并要求 AI 停手回复（逼迫网页端结束循环在对话框与控制台双端开口），直到你点击「恢复执行」才解锁；
  - **4 步防沉默提醒（Nudge）**：AI 连续静默执行 4 次业务工具未汇报时自动温和催促，彻底治好哑巴毛病。
- **长任务连续工作 & 边做边汇报引擎**（补齐网页端与本地 Agent IDE 的核心体验差）：
  - 新增 `task_begin`、`task_report`、`task_context` 三个免审内置工具，持久化记录任务总目标、步骤清单、阶段性中文进度汇报、已验证事实、已排除弯路与涉及文件；
  - **跨窗口无损续传**：网页对话超时、上下文接近上限或新开窗口时，调一次 `task_context(action="resume")` 或粘贴控制台一键生成的交接单（`state/tasks/active_handoff.md`），3 秒恢复工作记忆；
  - **上下文瘦身与自动落盘（Spillover）**：大对象紧凑序列化，单次输出超过 `16,000` 字符先脱敏再自动落盘到 `state/spillover/`，只回传头尾精炼预览与路径供模型按需翻页，告别长任务几轮就撑爆窗口；
  - **MCP 协议级协作引导 + 双向实时“耳返”纠偏**：在 `initialize` 下发 `instructions`，同时支持在控制台底部输入框随时向后台干活的 Gemini 发送实时纠偏留言，随下一次任意工具返回自动送达（无需强行打断对话）。
- **仿 Gemini 桌面端暗/亮双主题现代化控制台**：
  - 由本机 FastAPI 直接托管并通过独立隔离 Profile 的 Edge/Chrome `--app` 无地址栏窗口启动，支持暗/亮双主题一键切换、星云径向光晕、左侧历史任务列表、实时 SSE 进度时间线、分段胶囊模式切换、热授权目录可视化管理与统一视觉的 OAuth 授权页；
  - **默认关窗即停 & 双端联动退出（v0.4.4 新增）**：关闭控制台窗口后自动停止本地服务、隧道与托盘（不再偷偷留后台，`F5` 刷新不误杀），侧栏底部也提供一键「退出」与「关窗自动停止 / 驻留托盘」切换开关；
  - **三重防公网穿透安全锁**：拒绝一切带 Cloudflare/代理转发头的请求、强制本机 Host + 256-bit 内存一次性会话令牌（并自动纳入脱敏库），公网隧道访问 `/ui` 直接 `403`；
  - **控制台 ↔ 桌面弹窗双端联动审批**：高危审批在控制台顶部与桌面置顶窗同步弹出，哪边先点算哪边，另一边自动关闭。

---

## 核心架构

```text
远程 AI 客户端（Gemini Web Task Mode / Custom Apps / ChatGPT / Claude）
        │  HTTPS（MCP StreamableHTTP + OAuth 2.1 PKCE）
        ▼
Cloudflare Tunnel（支持永久自定义域名 OR 免域名快捷隧道 *.trycloudflare.com）
        │
        ▼
┌─────────────────────────────────────────────────────────────────────────┐
│                     WinMCP Guard（独立完全体 v0.6）                      │
│                                                                         │
│  [1] 内置 OAuth 2.1 授权服务端（RFC 9728 / 8414 / 7591 / 7636 PKCE）     │
│      • 暗/亮自适应 PIN 授权页 + IP 爆破限流 + Refresh Token 轮换         │
│      • 鉴权优先闸门：未登录请求直接 401（绝不误弹桌面审批窗口）          │
│      • SSE 保活心跳（每 12s）：长耗时工具不触发 Cloudflare 524 超时      │
│                                                                         │
│  [2] 策略防火墙、会话目录热授权 & 双端联动 HITL 审批                     │
│      • 全盘只读 + 白名单目录可写 + 实时会话级临时目录热授权              │
│      • 永久 Windows 禁区（.ssh / 浏览器 Cookie / 密钥 / .env）           │
│      • 控制台审批卡片 ↔ 置顶 Tk 审批窗双端抢答 + 60s 超时自动拒绝        │
│                                                                         │
│  [3] 32 个原生内置 Windows Agent 工具（支持 full/dev/minimal 三档）     │
│      • 连续工作与实时对讲（4）：task_begin / task_report / task_context  │
│        / console_say 持久化步骤板、气泡实时对讲、硬刹车急停与跨窗交接单  │
│      • 文件与办公（11）：file_outline 代码骨架、文本/PDF/Word/Excel/PPT  │
│        原生直读（支持 symbol / 并发 paths / 行与字符分页）、紧凑编辑回执 │
│        / 原子补丁 / 删除 / 词法快路径目录树 / 流式 ripgrep / 压缩看图 /  │
│        git_checkpoint（大重构前无损 Git 快照）                           │
│      • 命令与脚本（7）：UTF-8 PowerShell（支持单会话批跑）、宿主机Python │
│        可控后台任务（日志实时落盘、grep/增量游标、job:<id>、清理）       │
│      • Windows 特色能力（3）：Everything 毫秒级全盘 IPC 搜索、           │
│        Windows Toast 桌面通知、本机环境画像（machine_profile）           │
│      • 桌面 GUI 操控（3）：UIAutomation 按控件名点击/设值、              │
│        中文输入法免疫粘贴（自动备份并还原用户剪贴板）、窗口截图          │
│      • 本地浏览器（4）：Playwright Chromium，支持独立隔离持久登录态      │
│        Profile 与自动提取可见交互元素 CSS 选择器                         │
│                                                                         │
│  [4] 极速出站密钥脱敏盾 + 智能日志压缩落盘（Spillover + spill: 短句柄）  │
│      • 字面量预筛 + 精确密钥池脱敏，杜绝私钥、JWT、云/AI Token 与 PIN 泄漏│
│      • 超字符/token 预算自动脱敏落盘并按工具策略生成精华预览与短句柄     │
│                                                                         │
│  [5] 仿 Gemini 桌面端本地控制台（Edge App 独立窗）+ 系统托盘熔断         │
│      • 三重防公网穿透锁（仅本机可访问，公网隧道访问 /ui 直接 403）       │
│      • 暗/亮双主题、SSE 实时进度与日志流、耳返纠偏、一键紧急熔断         │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 为什么做 WinMCP Guard？

- **独立完全体**：不依附外部上游 MCP 服务，不夹带未知黑盒依赖，所有鉴权、工具执行、审批、脱敏与隧道代码全部清晰可读、可控可审计。
- **为 Windows 中文日常开发与办公量身打造**：
  - 全链路强制 UTF-8（PowerShell / Python / 日志不乱码）；
  - `file_read` 零额外依赖即可直读 `.xlsx` 多工作表与 `.pptx` 幻灯片，加上 PDF / `.docx` 覆盖绝大多数办公文件；
  - `run_python` 自动绕开自身 `.venv` 和微软商店空壳，直接调用你宿主机已装满常用库的 Python；
  - `gui_action` 输入中文时自动走「备份剪贴板 → UTF-16 粘贴 → 还原剪贴板」，彻底告别中文输入法吞字乱码；
  - 浏览器 `profile` 与你日常主浏览器（Chrome / Edge）**100% 物理隔离**，既能保存工作后台登录态，又不碰主浏览器任何 Cookie 和密码。
- **顺手与安全兼得**：支持从极速无打扰的 **Turbo 模式** 到 **严格只读** 的 4 档策略热切换，无论切到哪一档，敏感禁区拦截、出站脱敏盾、一键紧急熔断永远在线。

---

## 60 秒快速上手（Windows）

### 1. 克隆并安装依赖

```powershell
git clone https://github.com/Tookiiiii/win-mcp-guard.git
cd win-mcp-guard
python -m venv .venv
.\.venv\Scripts\pip install -U pip

# 安装完整版（核心 + Windows GUI + Playwright + PDF/DOCX 支持）：
.\.venv\Scripts\pip install -e ".[all]"
.\.venv\Scripts\playwright install chromium
```

### 2. 一键初始化本地配置与随机 OAuth PIN

```powershell
.\.venv\Scripts\win-mcp-guard init
```

该命令会自动在本地生成以下文件（均已加入 `.gitignore`，**不会被 Git 提交**）：
- `config.local.yaml` — 安全策略、可写目录白名单、Cloudflare Tunnel 模式（默认 `quick` 免域名即开即用，也可改 `named` 接自己的域名）
- `profile.local.yaml` — 提供给 `machine_profile` 工具的非敏感工作区与工具链说明
- `secrets.local.json` — 自动生成的强随机 `oauth_admin_pin` 与 256-bit `oauth_jwt_secret`

### 3. 本地自检与弹窗预览

```powershell
# 全项体检（配置、OAuth、32 个内置工具、宿主机 Python、Everything 检索）
.\.venv\Scripts\win-mcp-guard check --config config.local.yaml

# 预览桌面高危审批弹窗（仅演示，不会执行任何操作）
.\.venv\Scripts\win-mcp-guard test-dialog

# 测试 Windows 桌面 Toast 通知
.\.venv\Scripts\win-mcp-guard test-toast
```

### 4. 启动托盘守护并接入 Gemini Web

直接双击项目根目录的 `启动WinMCPGuard.cmd`（停止请双击 `停止WinMCPGuard.cmd`），或在终端运行：

```powershell
.\.venv\Scripts\win-mcp-guard tray --config config.local.yaml
```

在弹出的 **本地桌面控制台** 中：
1. 点击 **「复制 MCP 地址」**（如免域名隧道 `https://xxxx.trycloudflare.com/mcp` 或你的自定义域名 `https://mcp.example.com/mcp`）；
2. 打开 **Gemini Web (`gemini.google.com`)** → **Settings → Connected Apps → Custom Apps → Add custom app**，粘贴 MCP 地址；
3. 跳转到 WinMCP Guard OAuth 授权页后，点击控制台的 **「复制 OAuth 管理员 PIN」** 粘贴确认即可完成配对；
4. （强烈推荐）在控制台「接入与指令」页点击 **「一键复制指令」**，粘贴到 Gemini 的 Saved Info 或 Gem 中，即可稳定开启**边做边汇报、长任务实时看板与跨窗口无损续传**！

---

## 32 个内置工具一览

控制台「权限与目录」页可一键切换 `tool_profile`（`full`/`dev`/`minimal`），再逐项或按组微调工具开关；切档会清除之前的单项覆写。禁用后立即拦截调用；网页端 Gemini 需重连或新开会话刷新可见列表。开关状态默认保存在 `state/tools_state.json`（随 `oauth.state_dir` 配置），优先于 `native_tools.tool_profile` 和 `native_tools.disabled_tools`，不改写 `config.local.yaml`。点击「恢复默认」即可清除覆写。

| 分类 | 工具列表 | 核心能力 |
|---|---|---|
| **连续工作与对讲（4）** | `task_begin` `task_report` `task_context` `console_say` | 持久化任务步骤板、SSE 80ms 合并实时进度与气泡对讲、硬刹车急停、跨对话无损交接快照（`resume`/`checkpoint`/`complete`） |
| **文件与办公（11）** | `file_outline` `file_read` `file_write` `file_edit` `file_patch` `file_delete` `file_list` `file_tree` `file_grep` `image_view` `git_checkpoint` | 代码骨架提取与 `symbol` 精准读取、原生直读文本/PDF/DOCX/XLSX/PPTX（支持并发批量 `paths`、行/字符分页与 `spill:`/`job:` 短句柄）、紧凑编辑回执与原子多文件补丁、流式 ripgrep 早停与分组、压缩看图、无损 Git 快照 |
| **命令与脚本（7）** | `run_shell` `run_python` `job_start` `job_list` `job_tail` `job_stop` `job_cleanup` | UTF-8 PowerShell（支持单会话 `commands` 顺序批跑）、自动路由宿主机 Python 解释器、日志实时落盘的后台任务（支持 `grep`/`since_line` 与 `job:<id>`）、已完成任务及日志清理 |
| **Windows 增强（3）** | `everything_search` `desktop_notify` `machine_profile` | Everything IPC 毫秒级全盘搜文件（自动过滤禁区）、Toast 桌面通知、自定义本机画像 |
| **桌面 GUI（3）** | `gui_list` `gui_state` `gui_action` | UIAutomation 窗口控件树、按控件名点击/设值、中文防输入法乱码粘贴、实时截屏 |
| **本地浏览器（4）** | `browser_open` `browser_snapshot` `browser_act` `browser_close` | Playwright Chromium，支持独立隔离持久 `profile`、页面截图、自动提取交互元素 CSS 选择器 |

> **后台任务历史策略**：后台任务结束并读完日志后，自动保留最近完成的 100 个任务；运行中的任务不计入历史上限。`job_cleanup(job_id="...")` 清理单个已完成任务，`job_cleanup()` 清理所有已完成任务并返回 `removed_count`。清理会移除任务记录及其日志，之后 `job_tail` 返回任务不存在；运行中的任务不能清理。

---

## 四档安全策略（实时监控台一键热切换）

| 策略模式 | 全盘只读（禁区外） | 日常写文件 / Shell / Python / GUI | 危及系统的操作（`C:\Windows`、`reg delete`、`iwr\|iex` 等） |
|---|---|---|---|
| **⚡ 极速 Turbo** (`turbo`) | 自动放行 | **自动放行（低摩擦流畅开发）** | **弹出桌面审批确认** |
| **🛡️ 白名单护栏** (`guarded_workspace`，默认) | 自动放行 | `writable_roots` 及临时热授权目录内放行；目录外弹窗（支持一键本会话放行） | **弹出桌面审批确认** |
| **🔒 严格只读** (`strict_readonly`) | 自动放行 | **全部拦截** | **全部拦截** |
| **✋ 全审批** (`approval_all`) | 自动放行 | **全部弹出桌面审批确认** | **弹出桌面审批确认** |

### 永不关闭的底层安全红线
1. **永久禁区（读写全禁）**：`.ssh`、`.cloudflared`、`.aws`、`.gnupg`、Chrome/Edge/Firefox `User Data` 与 Profiles、`.env`、`secrets.json`、`secrets.local.json`、`config.local.yaml`、`oauth_clients.json`、`oauth_refresh.json`、Windows 注册表 SAM/Config 等路径——无论任何模式、即使通过符号链接或 unified-diff 补丁或浏览器 `file://` 协议均强制拦截。
2. **出站密钥脱敏盾**：所有返回给远端 AI 的工具输出自动经过正则与精确密钥池双重脱敏，确保私钥、JWT、云/AI API Token 以及本机 OAuth PIN/密钥绝不流出本机。
3. **一键紧急熔断**：控制台左下角或托盘右键点击熔断，立即对所有 MCP 请求返回 `503`、清空全部会话临时目录热授权、终止所有运行中的后台任务并关闭 Cloudflare Tunnel 进程树。
4. **本地控制台三重防穿透锁**：桌面控制台（`/ui` 与 `/api/local/*`）拒绝一切含代理/Cloudflare 转发头的请求、校验本机 `Host` 与高熵内存一次性会话令牌（并自动纳入脱敏库），绝不向公网隧道暴露管理界面。

---

## Cloudflare Tunnel 模式说明

在 `config.local.yaml` 的 `tunnel.mode` 中可选三种接入方式：
- `quick`（默认）：**零域名开箱即用**，启动时自动拉起 Cloudflare Quick Tunnel 生成 `https://*.trycloudflare.com` 并自动同步给 OAuth 元数据；
- `named`：使用你自己的 Cloudflare 托管域名与本地 `cloudflared-config.yml`，固定长期 URL（如 `https://mcp.yourdomain.com/mcp`）；
- `none`：不托管隧道，自行使用 Nginx / Caddy / Tailscale Funnel 等反向代理转发到 `http://127.0.0.1:8765`。

> **安全免责声明**：赋予任何 AI Agent 本地终端或桌面操作能力都伴随真实的主机级安全风险（尤其是访问不可信网页时的 Prompt Injection 风险）。WinMCP Guard 提供了多层纵深防护（OAuth 2.1 + 策略防火墙 + 桌面 HITL 确认 + 出站脱敏 + 一键熔断），但任何用户态程序都不是硬件虚拟化边界。处理不可信外部任务时请保持护栏/审批模式，分析可疑样本请使用虚拟机或沙箱环境。

---

## 可选 Proxy 防火墙模式

如果你想把 WinMCP Guard 的策略防火墙、桌面审批弹窗、Everything 搜索和出站脱敏盾挂载到**其他** StreamableHTTP MCP 服务之前，只需在 `config.local.yaml` 中将 `server.mode` 改为 `"proxy"` 并填写 `server.upstream_url` 即可。

## 运行自动化测试

```powershell
.\.venv\Scripts\pip install -e ".[all,dev]"
.\.venv\Scripts\pytest -v
```

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
