# WinMCP Guard

[![Version v1.0.0](https://img.shields.io/badge/Version-v1.0.0-06B6D4)](CHANGELOG.md)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?logo=windows&logoColor=white)](https://www.microsoft.com/windows)
[![Protocol MCP](https://img.shields.io/badge/MCP-StreamableHTTP%20%2B%20OAuth%202.1-10B981)](https://modelcontextprotocol.io/)
[![License MIT](https://img.shields.io/badge/License-MIT-F59E0B)](LICENSE)

> **让官方 Gemini（网页端 / Windows 桌面端）直接变成操作你整台 Windows 电脑的极速本地 Agent。**
>
> **不是反代、不碰第三方中转、不魔改客户端**——走的是 Google 官方原生的 **Custom MCP Connector + OAuth 2.1** 标准协议，把你自己的 Windows 电脑封装成一个带安全护栏的私人 MCP 服务，**几乎零封号风险**。

[核心优势](#-为什么选-winmcp-guard) · [性能对比](#-实测性能有多快) · [保姆级图文安装与接入教程](#-保姆级图文教程从安装到接通-gemini) · [固定域名配置](#-进阶配置自己的固定域名一劳永逸免重连) · [32 项工具一览](#-32-个内置工具一览) · [安全策略](#-四档安全策略本地控制台一键热切) · [常见问题](#-常见问题-faq)

---

## 💡 10 秒看懂它是干嘛的

很多人第一眼容易误以为这是“用某个 Agent 去调 Gemini 网页接口”——**恰恰相反**：

```text
官方 Gemini 网页端 / 官方 Gemini Windows 桌面端
        │   （Google 原生 Custom MCP + OAuth 2.1，无任何反代）
        ▼
Cloudflare Tunnel（免费免域名临时地址 OR 你自己的固定域名）
        │
        ▼
你本机运行的 WinMCP Guard（独立 Python 服务 + 桌面控制台 + 安全防火墙）
        │
        ▼
直接读写文件 / 毫秒级全盘搜 / 常驻 Shell & Python / UIA 操控软件 / 本地浏览器
```

只要你本来就在用 **Gemini 网页端** 或 **官方 Gemini Windows 桌面端**，接上 WinMCP Guard 之后，你就能直接在 Gemini 对话框里让它：
- 毫秒级搜遍整台电脑、读 PDF / Word / Excel / PPT、按代码骨架精准读改大项目；
- 跑热启动 PowerShell 命令、用常驻 Python 内核处理本地数据、挂后台任务查日志；
- 配合官方桌面端的 **Window Sharing（窗口共享）** 实时看懂屏幕，再由 WinMCP Guard 精准点按控件、无乱码输入中文、操控本地软件；
- 在独立桌面控制台里实时看进度、随时插话对讲、一键硬刹车叫停、跨窗口 3 秒无损续传长任务。

---

## ✨ 为什么选 WinMCP Guard

### 1. 极速性能——部分本地能力比官方快 20 倍以上
不是“能用就行”的玩具脚本，整个链路从底到顶按高性能 Agent 标准重写：
- **常驻 PowerShell 会话池**：省去每次冷启动 PowerShell 的 ~370 ms 开销，连续热命令低至 **~17 ms/条**，单调用自动还原 `cwd` 与环境变量，批跑支持同会话共享变量。
- **常驻 Python 内核（`run_python(session="main")`）**：首次导入 `numpy` / `pandas` / `openpyxl` 后跨调用复用变量与库，二次调用低至 **~2.4 ms**（较冷启动提速 **50×+**）。
- **Everything IPC 毫秒级全盘检索**：直连本地 Everything 内存索引，默认过滤 `.venv` / `__pycache__` / `node_modules` / `.git` 噪点，全盘搜代码仅 **~33 ms**。
- **为网页端上下文极限省 Token**：自带 `file_outline` 代码骨架导航、紧凑编辑回执、大输出自动脱敏压缩落盘（`spill:<6位短码>` 按需回查）、非 SSE GZip 压缩（`tools/list` 体积直降近 **80%**）。

### 2. 为“个人本机自用”精准拿捏安全与性能的平衡
市面上不少“跟 AI 许愿”生成的同类工具，用起来磨磨唧唧——要么堆砌了一堆过度严苛、一步一弹窗的企业级校验拖慢速度，要么干脆毫无防护直接裸奔。

**WinMCP Guard 的设计思路非常务实**：个人内网穿透自用并不面临公网多租户攻击，没必要为了防空气把体验拖垮。我们把**真正致命的底层红线守死**，其余冗余摩擦全部让渡给速度与爽感：
- **永远在线的硬红线**：`.ssh` / 浏览器 Cookie / `.env` / 密钥文件物理禁区（任何模式读写全禁）、出站自动密钥脱敏盾、本地控制台三重防公网穿透锁（公网访问 `/ui` 直接 `403`）、托盘/控制台一键紧急熔断。
- **零打扰的日常体验**：审批权完全收归本地 WinMCP Guard 策略防火墙与桌面弹窗（支持一键热切 **⚡ 极速 Turbo** / **🛡️ 白名单护栏** / **✋ 全审批** / **🔒 严格只读**），Gemini 云端侧设为 `Allow` 之后全程**告别一步一确认**。

### 3. 顺势放权，与官方 Gemini Windows 桌面端深度合体
谷歌给官方 Gemini Windows 桌面端带来了原生 **Window Sharing（窗口共享 / 实时看屏）** 和本地文件夹联动后，很多同类工具直接撞车停更。WinMCP Guard 选择**大大方方放权、与官方更新联动互补**：
- **官方负责看屏与轻交互**：实时看懂你的桌面画面、网页搜索与日常对话；
- **WinMCP Guard 负责高速执行与深层操控**：整机常驻 Shell/Python、Everything 全盘检索、16 层深层 UIA 控件定位 + 20 步单轮宏批处理（默认不传截图省流量，把看屏交给官方）、中文输入法免疫粘贴（自动备份还原剪贴板）、原生读 Office/PDF、隔离持久浏览器；
- **独立桌面控制台补齐长任务与实时互动**：仿 Gemini 桌面端暗/亮双主题、实时双向气泡对讲（`console_say`）、硬刹车急停、长任务步骤板、跨对话无损交接，以及**后台自动检测 + 一键原地热更新重启**（自动走系统代理、兼顾 `git` 与 ZIP 解压安装，100% 保留本地私有配置并支持启动失败自动回滚）。

### 4. 坦诚说明唯一小缺点（有没有域名怎么选）
| 隧道方式 | 是否需要域名 | 体验特点 | 适合谁 |
|---|---|---|---|
| **Quick Tunnel（默认）** | **不需要（免费）** | 开箱即用，自动生成 `https://xxxx.trycloudflare.com/mcp`；缺点是**每次重启软件临时地址会变**，需要在 Gemini 里重新粘贴并输一次 PIN 授权 | 先尝鲜体验、没有个人域名的用户 |
| **Named Tunnel（推荐长期用）** | 需要一个托管在 Cloudflare 的域名 | 固定专属地址（如 `https://mcp.your-domain.com/mcp`），**绑定一次长期免重连**，还带 Fake-IP / TUN 断链自愈 | 打算天天主力使用的小伙伴 |

---

## ⚡ 实测性能有多快

| 能力维度 | 常见冷启动 / 默认实现 | WinMCP Guard v0.6.0 实测 | 提升效果 |
|---|---|---|---|
| 连续 20 条 PowerShell 命令 | ~370 ms/条（冷启动） | **~17.2 ms/条**（常驻会话池） | **15×–20×+ 提速** |
| Python 导入库后连续运算 | 300–600 ms/次 | **~2.4 ms/次**（常驻 Python 内核） | **50×+ 提速** |
| 全盘文件检索 | 秒级递归扫盘 | **~33 ms**（Everything IPC + 去噪） | **数量级提速** |
| 2MB 大日志脱敏与格式化 | ~662 ms（阻塞主循环） | **~25 ms**（事件循环零阻塞） | **26× 提速** |
| ~960 项目录树扫描 | ~244 ms | **~18 ms**（非链接词法快路径） | **13× 提速** |
| 桌面连续多步点击/填表 | 4–5 轮公网往返 | **1 轮宏批处理**（最多 20 步 + 终态回传） | **大幅减少公网往返** |

---

## 📖 保姆级图文教程：从安装到接通 Gemini

> **全程大约 5 分钟**。Gemini **网页端**与**官方 Windows 桌面端**操作路径完全一致、账号互通，接好一次两边都能直接用！

### 方式 A：真·一键安装（推荐，最快 30 秒搞定！）

不用手动敲一堆命令，支持两种零门槛方式任选其一：

1. **一行 PowerShell 在线安装**（打开任意 PowerShell 粘贴回车即可，自动拉取源码、自动检测并补齐 Python / `cloudflared`、自动继承系统代理无需 TUN）：
   ```powershell
   irm https://raw.githubusercontent.com/Tookiiiii/win-mcp-guard/main/scripts/Install-WinMCPGuard.ps1 | iex
   ```
2. **或者下载本仓库 ZIP 解压后，直接双击根目录的 `安装WinMCPGuard.cmd`**。

安装向导只问一个核心选择，剩下的全部自动办妥：
- **`[1] 极速办公版`（默认推荐，~30 秒装完）**：装齐核心服务 + **Office/PDF 原生解析（Word 表格/Excel 日期公式/PPT 表格与备注）** + Windows UIA 桌面操控 + `orjson` 性能加速，跳过 ~200MB 的 Playwright 浏览器；
- **`[2] 全功能版`**：在办公版基础上额外安装 Playwright 独立浏览器；
- 自动完成 `win-mcp-guard init`、生成 `Desktop\workspace` 默认工作区、创建桌面快捷方式并自动拉起控制台！

---

### 方式 B：手动命令行安装（适合开发者自定义）

#### 第一步：准备本机依赖

1. **必备环境**：
   - **Windows 10 / 11**
   - **Python 3.11+**（[官网下载](https://www.python.org/downloads/)，安装时勾选 `Add Python to PATH`）
   - **`cloudflared`**（用于把本机安全映射到 HTTPS 供 Gemini 连接），在 PowerShell 中一行安装：
     ```powershell
     winget install --id Cloudflare.cloudflared -e
     ```
2. **强烈推荐（可选，装了体验直接起飞）**：
   - **Everything**（全盘毫秒搜）：`winget install voidtools.Everything`
   - **ripgrep**（代码极速搜索）：`winget install BurntSushi.ripgrep.MSVC`
   - **官方 Gemini Windows 桌面端**（开启 Window Sharing 实时看屏与本工具合体）

#### 第二步：克隆安装并一键初始化

打开 PowerShell，依次执行：

```powershell
# 1. 克隆仓库并进入目录
git clone https://github.com/Tookiiiii/win-mcp-guard.git
cd win-mcp-guard

# 2. 创建独立虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\pip install -U pip
# 极速办公版（推荐，不含 Playwright 浏览器）：
.\.venv\Scripts\pip install -e ".[office]"
# 若需要本地浏览器自动化，改为安装全功能版：
# .\.venv\Scripts\pip install -e ".[all]"
# .\.venv\Scripts\playwright install chromium

# 3. 一键初始化本地配置与随机 OAuth PIN（均已 gitignore，绝不上传）
.\.venv\Scripts\win-mcp-guard init
```

初始化完成后，项目根目录会自动生成 3 个本地私有文件：
- `config.local.yaml` — 安全策略、可写目录 `writable_roots`、隧道模式（默认 `quick` 免域名即开即用）
- `profile.local.yaml` — 告诉 AI 你常用的工作目录与本机环境画像（可按需修改）
- `secrets.local.json` — 自动生成的强随机 `oauth_admin_pin` 与 256-bit JWT 密钥

> 可选：跑一次本地体检确认一切就绪：
> ```powershell
> .\.venv\Scripts\win-mcp-guard check --config config.local.yaml
> ```

---

### 第三步：启动 WinMCP Guard

直接双击项目根目录的 **`启动WinMCPGuard.cmd`**（或者在终端运行 `.\.venv\Scripts\win-mcp-guard tray --config config.local.yaml`）。

几秒后会自动弹出 **WinMCP Guard 独立桌面控制台**，右下角托盘也会亮起一颗 **青色四芒星** 图标：
- 默认**关窗即停**：点右上角 `×` 关掉控制台窗口后会自动停止服务和隧道，不会偷偷驻留后台（左下角随时可切换「驻留托盘」）；
- 也可以随时双击 **`停止WinMCPGuard.cmd`** 或在左下角点「退出」彻底结束。

---

### 第四步：把 WinMCP Guard 接入 Gemini 并配好免弹窗权限

打开 **Gemini 网页端（`gemini.google.com`）** 或 **官方 Gemini Windows 桌面端**，按下面 9 步对照红框点就行：

#### 4.1 打开 Gemini 设置
点击左侧边栏最左下角账号旁边的 **⚙️ 设置（齿轮）图标**：

<p align="left">
  <img src="docs/images/guide/01-open-settings.png" alt="第 1 步：点击 Gemini 左下角设置图标" width="340" />
</p>

#### 4.2 进入 `Personal Intelligence`
在弹出的设置菜单中，点击 **`Personal Intelligence`**：

<p align="left">
  <img src="docs/images/guide/02-personal-intelligence.png" alt="第 2 步：在设置菜单中点击 Personal Intelligence" width="260" />
</p>

#### 4.3 点击 `Connected apps`
进入 Personal Intelligence 页面后，点击 **`Connected apps`**：

<p align="left">
  <img src="docs/images/guide/03-connected-apps.png" alt="第 3 步：点击 Connected apps" width="660" />
</p>

> 💡 **顺便记住这个页面**：紧挨在 `Connected apps` 下方的 **`Instructions for Gemini`**，就是等会儿粘贴「全局协作指令」的地方！

#### 4.4 关键一步！点左上角 `← Connectors`
很多小伙伴卡在这里找不到添加入口——默认进来的只是 Google 自家套件详情页，点击左上角的 **`← Connectors`** 返回完整的连接器广场：

<p align="left">
  <img src="docs/images/guide/04-back-to-connectors.png" alt="第 4 步：点击左上角返回 Connectors 页面" width="760" />
</p>

#### 4.5 点击右上角 `+ Custom`
进入 Connectors 连接器广场后，点击右上角的 **`+ Custom`** 按钮：

<p align="left">
  <img src="docs/images/guide/05-click-custom.png" alt="第 5 步：点击右上角 + Custom 添加自定义 MCP" width="640" />
</p>

#### 4.6 从本地控制台复制 MCP 地址
切回刚刚启动的 **WinMCP Guard 桌面控制台**：
1. 左侧菜单点击 **「接入与指令」**；
2. 点击红框处的 **「复制地址」** 拿到你的 `MCP StreamableHTTP 接入地址`（Quick Tunnel 模式下会自动显示为 `https://xxxx.trycloudflare.com/mcp`，自有域名模式则显示为 `https://mcp.your-domain.com/mcp`）；
3. 顺便留意下面一行的 **「安全复制 PIN」**，下一步授权页面要粘它！

<p align="left">
  <img src="docs/images/guide/06-copy-mcp-url.png" alt="第 6 步：在 WinMCP Guard 控制台复制 MCP 接入地址" width="780" />
</p>

#### 4.7 粘贴地址并完成 OAuth PIN 授权
回到 Gemini 弹出的 **`Connect to an MCP server`** 窗口：
1. 把刚才复制的 URL 粘贴进 **`MCP server URL`** 输入框；
2. 点击右下角 **`Next`**；
3. 页面会自动跳转到 **WinMCP Guard 的 OAuth 2.1 授权确认页**，回控制台点一下 **「安全复制 PIN」**，粘贴进去点击确认批准，即完成安全配对！

<p align="left">
  <img src="docs/images/guide/07-connect-mcp-modal.png" alt="第 7 步：粘贴 MCP 地址并点击 Next 完成 OAuth 授权" width="700" />
</p>

#### 4.8 找到已接入的 `Win Mcp Guard`
配对成功后会自动回到 Connectors 页面，**一直往下滑到页面最底部的 `Custom apps`**，点击 **`Win Mcp Guard`**：

<p align="left">
  <img src="docs/images/guide/08-find-custom-apps.png" alt="第 8 步：在页面底部 Custom apps 中找到 Win Mcp Guard" width="640" />
</p>

#### 4.9 把权限设为 `Allow`（告别云端一步一确认！）
进入 `Win Mcp Guard` 详情页后，点击 **`Read only (32)`** 右侧下拉菜单，将其切换为 **`Allow`（Run this action without asking）**：

<p align="left">
  <img src="docs/images/guide/09-set-permissions-allow.png" alt="第 9 步：将权限设为 Allow 告别重复弹窗" width="700" />
</p>

> 🤔 **为什么全部 32 项工具都在 `Read only` 下面？**
> 这是刻意做的体验优化：如果把审批留在 Gemini 云端，即使点过允许，网页端还是会隔三差五弹手动确认框打断节奏。WinMCP Guard 把**真正的读写分级、目录白名单、禁区拦截与桌面确认弹窗全权收归本机**——云端这里放心选 `Allow`，安全由你本机控制台的 4 档策略独家把关！

#### 4.10 （强烈推荐）粘贴全局协作指令，解锁完全体体验
最后再花 10 秒：
1. 回到本地 **WinMCP Guard 控制台 →「接入与指令」**，点击右下蓝色按钮 **「一键复制指令」**；
2. 打开 Gemini 的 **⚙️ 设置 → `Personal Intelligence` → `Instructions for Gemini`**（就是第 4.3 步图里 `Connected apps` 正下方那一项），粘贴保存。

> ⚠️ **避坑提示**：请务必贴在 **`Instructions for Gemini`（全局指令）**，**不要**做成单独的 Gemini Skill，否则切换话题时容易触发不到连接器或出现“MCP 工具列表为空”。如果在多轮对话中某一句 Gemini 没主动挂工具，直接在句首带上 `@Win Mcp Guard` 即可唤起！

贴完之后，Gemini 会自动学会：
- 读大文件前先用 `file_outline` 看结构、再精准读符号，不撑爆上下文；
- 多条短命令自动合并批量跑，大文件处理自动切常驻 Python 内核提速；
- 长任务主动在本地控制台边做边汇报、实时响应你的插话纠偏与急刹车叫停！

---

### 第五步：直接开玩！

现在回到任意 Gemini 对话框（输入 `@Win Mcp Guard` 或直接对话）就能上手：
- **日常高效办公 / 写代码**：
  > `@Win Mcp Guard 帮我搜一下电脑里最近的 xxx 报告，提取里面的表格数据用 Python 做个汇总`
- **配合官方 Gemini 桌面端 Window Sharing（实时看屏 + 本地动手）**：
  > 在官方 Gemini 桌面端共享你的 IDE / 软件窗口，让它实时盯着画面，同时调用 WinMCP Guard 毫秒级改代码、跑脚本或按 UIA 控件名精准操作桌面软件。
- **实时对讲 & 硬刹车**：
  > Gemini 正在后台连续干活时，随时在 **WinMCP Guard 桌面控制台** 底部输入框插话纠偏，或者点顶栏 **「暂停 AI」** 一键硬刹车让它立刻停手并回复！

---

## 🌐 进阶：配置自己的固定域名（一劳永逸免重连）

如果你有一个托管在 Cloudflare 的域名，配置一次 Named Tunnel 就能永久固定地址（不再每次重启换 URL 重新授权）：

<details>
<summary><b>点击展开：4 步配置固定域名（Cloudflare Named Tunnel）</b></summary>

1. 登录 Cloudflare 并创建一条隧道：
   ```powershell
   cloudflared tunnel login
   cloudflared tunnel create win-mcp-guard
   ```
2. 给隧道绑定一个子域名（例如 `mcp.your-domain.com`）：
   ```powershell
   cloudflared tunnel route dns win-mcp-guard mcp.your-domain.com
   ```
3. 在项目根目录新建 `cloudflared-config.local.yml`（已加入 `.gitignore`）：
   ```yaml
   tunnel: <上一步生成的 Tunnel UUID>
   credentials-file: C:\Users\<你的用户名>\.cloudflared\<Tunnel UUID>.json
   ingress:
     - hostname: mcp.your-domain.com
       service: http://127.0.0.1:8765
     - service: http_status:404
   ```
4. 修改项目根目录的 `config.local.yaml`：
   ```yaml
   server:
     public_base_url: "https://mcp.your-domain.com"
   tunnel:
     mode: "named"
     cloudflared_config: "cloudflared-config.local.yml"
   ```
重启 `启动WinMCPGuard.cmd`，控制台就会固定显示 `https://mcp.your-domain.com/mcp`，在 Gemini 里绑定一次以后永久免重连！

</details>

---

## 🧰 32 个内置工具一览

在控制台 **「权限与目录」** 页支持一键切换三档工具预设（**`full` 完整 / `dev` 开发 / `minimal` 精简**），也可以按组或逐项实时热开关单个工具（状态持久化在 `state/tools_state.json`，不改写 `config.local.yaml`，随时可点「恢复默认」）。

| 分类 | 工具列表 | 核心能力 |
|---|---|---|
| **连续工作与实时对讲（4）** | `task_begin` `task_report` `task_context` `console_say` | 持久化任务步骤板、SSE 80ms 合并实时进度与气泡对讲、硬刹车急停、跨窗口无损交接快照（`resume` / `checkpoint` / `complete`） |
| **文件与办公（11）** | `file_outline` `file_read` `file_write` `file_edit` `file_patch` `file_delete` `file_list` `file_tree` `file_grep` `image_view` `git_checkpoint` | 代码骨架与 `symbol` 精准读取、原生直读文本 / PDF / DOCX / XLSX / PPTX（并发批量 `paths`、分页与 `spill:`/`job:` 短句柄）、紧凑编辑回执与原子多文件补丁、流式 `ripgrep` 早停与分组、压缩看图、大重构前无损 Git 快照 |
| **命令与脚本（7）** | `run_shell` `run_python` `job_start` `job_list` `job_tail` `job_stop` `job_cleanup` | 常驻 PowerShell 会话池（支持单会话 `commands` 批跑）、常驻 Python 内核（`session="main"` 自动路由宿主机 Python 复用库与变量）、日志实时落盘的后台长任务（支持 `grep`/`since_line` 与清理） |
| **Windows 特色增强（3）** | `everything_search` `desktop_notify` `machine_profile` | Everything IPC 毫秒级全盘搜索（默认过滤缓存噪点并剔除禁区）、异步 Windows Toast 通知、自定义本机环境画像 |
| **桌面 GUI 操控（3）** | `gui_list` `gui_state` `gui_action` | 16 层深层 UIA 控件树（默认无图省流量，可按需截图）、按控件名点击/设值、最多 20 步单轮宏批处理、中文输入法免疫粘贴（自动备份并还原剪贴板） |
| **本地隔离浏览器（4）** | `browser_open` `browser_snapshot` `browser_act` `browser_close` | Playwright Chromium，独立隔离持久登录态 `profile`（不碰日常主浏览器 Cookie/密码）、正文分页提取与交互元素 CSS 选择器生成、闲置 10 分钟自动回收内存 |

---

## 🛡️ 四档安全策略（本地控制台一键热切）

在桌面控制台底部或托盘菜单可随时一键热切安全模式，无需重启服务：

| 策略模式 | 全盘只读（禁区外） | 日常写文件 / Shell / Python / GUI | 危及系统的操作（`C:\Windows`、`reg delete`、`iwr\|iex` 等） |
|---|---|---|---|
| **⚡ 极速 Turbo** (`turbo`) | 自动放行 | **自动放行（低摩擦流畅爽用）** | **弹出桌面审批确认** |
| **🛡️ 白名单护栏** (`guarded_workspace`，默认) | 自动放行 | `writable_roots` 及会话临时热授权目录内放行；目录外弹窗（支持一键本会话放行） | **弹出桌面审批确认** |
| **🔒 严格只读** (`strict_readonly`) | 自动放行 | **全部拦截** | **全部拦截** |
| **✋ 全审批** (`approval_all`) | 自动放行 | **全部弹出桌面审批确认** | **全部弹出桌面审批确认** |

### 永不关闭的 4 条底层红线
1. **永久物理禁区（任何模式读写全禁）**：`.ssh`、`.cloudflared`、`.aws`、`.gnupg`、Chrome / Edge / Firefox `User Data` 与 Profiles、`.env`、`secrets*.json`、`config.local.yaml`、`oauth_*.json`、Windows 注册表 SAM/Config 等路径——即便通过符号链接、补丁或浏览器 `file://` 也强制拦截。
2. **极速出站密钥脱敏盾**：所有返回给远端 AI 的输出自动经过正则字面量预筛 + 精确密钥池双重脱敏，私钥、JWT、云/AI API Token 与本机 OAuth PIN 绝不流出电脑。
3. **本机控制台三重防公网穿透锁**：管理页面（`/ui` 与 `/api/local/*`）拒绝一切含代理/Cloudflare 转发头的请求、校验本机 `Host` 与高熵一次性内存令牌，公网隧道访问直接 `403`。
4. **一键紧急熔断**：控制台左下角或托盘右键点击 **「熔断」**，立即对所有 MCP 请求返回 `503`、清空所有临时目录授权、强杀运行中的后台任务并关闭隧道进程树。

> **安全免责声明**：赋予任何 AI Agent 本地执行权限都伴随真实的主机级风险（尤其是浏览不可信外部网页时的 Prompt Injection 风险）。处理不可信外部任务时请切回护栏/全审批模式，分析可疑样本请使用虚拟机或沙箱环境。

---

## ❓ 常见问题 FAQ

<details>
<summary><b>1. 这是反代吗？用久了会不会导致 Google 账号被封？</b></summary>

**不是反代。** WinMCP Guard 完全遵循 Google 官方在 Gemini 中开放的 **Custom Connected Apps（MCP StreamableHTTP + OAuth 2.1）** 规范，和你在 Gemini 里接入 GitHub / Notion / Canva 等官方 MCP 插件走的是同一套正牌通道，只是服务端跑在你自己的电脑上。
</details>

<details>
<summary><b>2. 网页端和官方 Gemini Windows 桌面端都能用吗？</b></summary>

**都可以，而且互通！** 只要在网页端或官方桌面端任意一侧按上面的步骤接好一次，同一 Google 账号登录两端都会自动同步这个连接器。最推荐搭配 **官方 Gemini Windows 桌面端** 一起用，开启官方原生 Window Sharing（窗口共享）后能实现“官方实时看屏 + WinMCP Guard 极速动手”的完全体协作。
</details>

<details>
<summary><b>3. 控制台提示「公网隧道未就绪」/ 显示 <code>127.0.0.1</code> / 遇到 <code>Error 1015 (429)</code> 怎么办？</b></summary>

这说明免域名临时隧道（Cloudflare Quick Tunnel）当前没有拿到公网 `https://xxxx.trycloudflare.com` 地址（**切勿把 `http://127.0.0.1:8765/mcp` 填进 Gemini，云端连不上你的本机回环地址**）。请按控制台顶部诊断横幅提示对应处理：
1. **提示未检测到 `cloudflared.exe`**：在 PowerShell 运行 `winget install --id Cloudflare.cloudflared -e` 后，点控制台里的 **「重连隧道」** 即可（v0.9.5 起会自动探测 WinGet / Scoop / Chocolatey 路径，无需重启电脑）。
2. **提示 `Error 1015 / 429 Too Many Requests`**：Cloudflare 免费临时隧道接口会对国内直连出口或共享 IP 触发限流。**v1.0.0 起改由 Python 自动走 Windows 系统代理代申临时凭据再让 `cloudflared` 免 TUN 直连边缘节点**（绕过 `cloudflared` 原生客户端无视 `HTTPS_PROXY` 的缺陷）；如果开启系统代理后依然提示 1015：
   - **不要连续狂点「重连隧道」**（连点会延长限流冷却）；
   - **换一个干净出口 IP 立竿见影**：切换一个冷门代理节点、开关 TUN 或临时切手机热点，再点一次「重连隧道」；
   - **一劳永逸**：按上方教程绑定自己的域名走 **Named Tunnel**，彻底绕开 `trycloudflare.com` 限流且永不换地址。
</details>

<details>
<summary><b>4. 我电脑开着 Clash / 代理，切换 TUN 模式后隧道断了连不上怎么办？</b></summary>

WinMCP Guard 内置了 **Cloudflare 隧道 Fake-IP / TUN 断链看门狗**：
- **自有固定域名（`named` 模式）**：检测到 `198.18.x.x` 假 IP 僵死或边沿断链会自动按指数退避无缝重连，URL 不变；
- **免域名临时隧道（`quick` 模式）**：为防止网络抖动时静默换掉 `*.trycloudflare.com` 随机地址导致 Gemini 失联，默认**只做告警不擅自换域名**；确认已断开时在控制台「接入与指令」页或系统托盘右键点 **「重连隧道」**，把新生成的地址更新到 Gemini 即可。
</details>

<details>
<summary><b>5. 控制台关闭后还会偷偷占后台吗？</b></summary>

**不会。** 默认开启「关窗自动停止服务」——直接关掉控制台窗口，2.5 秒后就会自动停掉本地服务、隧道和托盘（按 `F5` 刷新不会误杀）。如果你希望关窗后继续在后台挂着，点一下控制台左下角的切换开关改为「驻留托盘」即可。
</details>

<details>
<summary><b>6. 怎么把某个项目文件夹临时放行给 AI 写入？</b></summary>

在 **白名单护栏** 模式下，你无需修改配置文件或重启服务：既可以在控制台 **「权限与目录」** 页直接选文件夹热授权，也可以等 AI 首次尝试写入弹出审批框时，一键点「本次会话允许写入该目录」。如果信任当前任务，直接在左下角切成 **⚡ 极速 Turbo** 模式更省心。
</details>

<details>
<summary><b>7. 以后出了新版本怎么升级？需要重新配 config.local.yaml 吗？</b></summary>

**不需要重新配置！** v0.7.0 起内置了 **自动检测 + 一键热更新**：
- 启动后会自动在后台检测 GitHub 最新版本（自动走 Windows 系统代理，不开 TUN 也能检测）；
- 发现新版后，桌面控制台顶部会浮现 **「发现新版本 · 一键热更新」** 横幅（也可以在「接入与指令」页或系统托盘随时手动点「检查更新」，或在终端运行 `.\.venv\Scripts\win-mcp-guard update`）；
- 点击一键更新后会自动拉取新版代码并无缝重启弹出新版控制台，**100% 保留你的 `config.local.yaml`、`secrets.local.json`、`state/` 等全部本地私有文件**（固定域名模式全程免重连；如新版启动异常还会自动回滚）。
</details>

<details>
<summary><b>8. 支持作为前置防火墙代理其他 MCP 服务吗？</b></summary>

支持。在 `config.local.yaml` 中将 `server.mode` 改为 `"proxy"` 并填写 `server.upstream_url`，即可把 WinMCP Guard 的策略防火墙、桌面审批弹窗、Everything 搜索与出站脱敏盾挂载到任意其他 StreamableHTTP MCP 服务之前。
</details>

---

## 📋 版本演进摘要

<details>
<summary><b>点击查看主要版本亮点（完整记录见 CHANGELOG.md）</b></summary>

- **v1.0.0**：首个正式稳定版！彻底攻克国内新用户开箱全链路——改由 Python 自动经 Windows 系统代理代申 Quick Tunnel 凭据（绕过 `cloudflared` 原生无视 `HTTPS_PROXY` 导致的必中 `1015/429` 限流，**不开 TUN 秒连边缘**，临时凭据入禁区入脱敏盾并随停机销毁）；一键安装脚本第 4 步升级「默认源 → 阿里云 → 中科大 → 清华 → 官方 PyPI」自动换源与清代理回退，退出还原终端代理环境变量，并修复 PowerShell `Invoke-Native` stdout 污染退出码问题。
- **v0.9.6**：修复一行 PowerShell 在线安装（`irm ... | iex`）在 Windows PowerShell 5.1 与 PowerShell 7 下因 UTF-8 BOM 导致的语法必炸问题；重写 `Install-WinMCPGuard.ps1` 为无 BOM 纯 ASCII 防弹版、隔离 `iex` 作用域消除 `$PROFILE` 撞名与出错闪退关窗，并为 `git clone`/`winget`/`venv`/`pip`/`init` 补全 stderr 安全包装。
- **v0.9.5**：公网隧道诊断与容错全面升级——控制台未拿到公网地址时不再静默显示/复制 `127.0.0.1`，改为显眼顶部横幅 + 地址栏诊断卡片精准透出 `Error 1015 / 429` 限流、缺失 `cloudflared` 与网络原因；补全 WinGet / Scoop / Chocolatey 路径自动发现；Quick Tunnel 撞限流或断连时自动在直连与 Windows 系统代理间双路重试，并修复启动失败后看门狗每 60 秒重复告警。
- **v0.8.0**：Office / PDF 办公解析全线增强（Word 表格原序与合并单元格去重 + 零依赖回退、Excel 日期样式与公式回显、PPT 表格行列还原与演讲者备注、PDF 加密与扫描件检测）、新增 `安装WinMCPGuard.cmd` + `irm | iex` 真·一键安装与 `[office]` 极速办公档位、`tools_builtin.py` 无痛拆分为 7 个无循环依赖子模块、统一 `supervisor.py` 关停强杀兜底。
- **v0.7.1**：修复稀疏 Excel 空白单元格列错位、修复重排 PPT 幻灯片读取顺序错误、加固受限 Windows 下 `ShellPool`/`PyKernel` 超时 `Popen.kill()` 兜底清理、消除防抖测试异步竞态。
- **v0.7.0**：新增后台自动版本检测（自动穿透系统代理 + API 限流 302 降级）与原地一键热更新重启（支持 `git` 快进与 ZIP 源码双模式、跳过无变更依赖安装、100% 保留本地私有配置、启动失败自动回滚）。
- **v0.6.1**：防止 Quick Tunnel 看门狗静默更换随机域名导致对话中断、`win-mcp-guard init` 自动填充用户真实桌面工作区路径、重写 9 步高清图文教程与避坑指南。
- **v0.6.0**：常驻 PowerShell 会话池（10×–16× 提速）、常驻 Python 内核（50×+ 提速）、16 层无图深层 UIA + 20 步单轮宏批处理、Cloudflare 隧道 Fake-IP/TUN 断链自愈与一键重连、非 SSE GZip 响应压缩、面向官方 Gemini 桌面端 Window Sharing 协同优化。
- **v0.5.2**：云端免重复审批弹窗（审批权独家收归本地）、Everything 检索默认过滤源码缓存噪点、编辑写回完整保留原编码与纯净 CRLF、修复跨会话催促计数。
- **v0.5.1**：控制台运行时工具热开关、三档预设一键切换与全站交互微动效（PR #5，感谢 `@pjx1314`）。
- **v0.5.0**：脱敏与输出管线 20× 提速且彻底移出事件循环、任务与审计日志异步落盘、`file_outline` 代码骨架与紧凑编辑回执、截图压缩瘦身 65%+、流式 `ripgrep` 早停、智能日志压缩落盘与 `spill:`/`job:` 短句柄。
- **v0.4.x**：仿 Gemini 桌面端暗/亮双主题本地控制台、真·双向实时对讲 `console_say` 与硬刹车急停、长任务步骤板与跨窗口无损交接、默认关窗即停与双端联动退出、后台任务历史有界治理（PR #3，感谢 `@dayDReam-10`）。
- **v0.3.x**：独立完全体开源首版（OAuth 2.1 + PKCE、四档防火墙、会话目录热授权、出站脱敏盾、Cloudflare Tunnel 与系统托盘一键熔断）。

</details>

---

## 🧪 运行自动化测试 & 欢迎贡献

```powershell
.\.venv\Scripts\pip install -e ".[all,dev]"
.\.venv\Scripts\pytest -v
```

如果觉得好用，欢迎点一个 **Star ⭐** 支持一下！遇到 Bug、兼容性问题或有更好的架构点子，非常欢迎直接提 **Issue** 或 **PR**。

## 📄 开源协议

本项目基于 [MIT License](LICENSE) 开源。
