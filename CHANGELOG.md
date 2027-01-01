# Changelog

## v1.0.0 (2027-01-01)

### 首个正式稳定版：免 TUN 代理代申 Quick Tunnel 与开箱安装全链路零阻滞

- **彻底根治国内 Quick Tunnel 必中 `Error 1015 / 429`（`supervisor.py` / `config.py` / `scripts/Stop-WinMCPGuard.ps1`）**：
  - 实锤定位上游 `cloudflared.exe` 的 Quick Tunnel 客户端在 Go 源码中未启用 `http.ProxyFromEnvironment`，导致无视 `HTTPS_PROXY`/`HTTP_PROXY` 环境变量、在国内系统代理模式下仍强制走直连出口 100% 触发 Cloudflare 1015 限流；
  - `ProcessSupervisor.start_tunnel()` 在 `quick` 模式下改为先由 Python `httpx` 自动走 Windows 系统代理（失败再回退直连）向 `api.trycloudflare.com` 申领临时隧道凭据，再以 `--config <quick_tunnel_config.yml> run` 驱动 `cloudflared` **免 TUN 直连 Cloudflare 边缘节点**，开启普通系统代理即可 1.5–10 秒稳定出公网地址；
  - 临时凭据 `state/secrets.quick_tunnel.json` 纳入 `config.py` 永久物理禁区（`default_forbidden_segments` + `default_forbidden_filenames`）并实时注册进出站脱敏盾，`stop_cloudflared()` 停机自动销毁；`Stop-WinMCPGuard.ps1` 同步支持清理 `quick_tunnel_config.yml` 孤儿进程；
  - 双路均确认触发 `429 / 1015` 时直接短路并呈现中文排障指引，不再重复拉起 `cloudflared` 延长限流冷却。
- **一键安装脚本第 4 步自动换源 & 修复退出码判定（`scripts/Install-WinMCPGuard.ps1`）**：
  - 第 4 步新增 `Install-PythonDepsWithFallback`：默认源失败时自动屏蔽残留代理（`NO_PROXY=*`）依次回退 **阿里云 → 中科大 → 清华 → 官方 PyPI**（同时覆写 `PIP_INDEX_URL`/`PIP_TRUSTED_HOST`/`UV_INDEX_URL` 覆盖失效的本地 `pip.ini` 与 PEP 517 构建隔离）；
  - 向导全程包裹 `try / finally` 自动还原用户终端的代理环境变量，消除切换代理/TUN 时的环境变量残留；
  - 修复 `Invoke-Native` 未将子进程 stdout 重定向至 `Out-Host` 导致 `pip` / `win-mcp-guard init` 正常输出污染 PowerShell 返回值数组、进而把 `exit 0` 误判为失败的问题。
- **v1.0.0 里程碑验证**：
  - 自动化测试全绿（202 passed, 1 skipped）；
  - 清空白板环境全链路实测（无 `uv`、独立 `PIP_CACHE_DIR`、宿主机失效清华源、无 TUN）：真实 PS 5.1 `irm | iex` 安装 `office` 版 → Quick Tunnel 免 TUN 在线 → 公网 HTTPS 跑通 OAuth 2.1 + PKCE + PIN → MCP SSE `tools/list` / `file_write` / `file_read` / `run_shell` → 实测禁区拦截 `secrets.quick_tunnel.json` 与公网 `/ui` 403。

## v0.9.6 (2026-12-31)

### 彻底修复 `irm ... | iex` 一行在线安装报错

- **修复全版本 PowerShell `irm | iex` 必炸语法错（`scripts/Install-WinMCPGuard.ps1`）**：
  - 根因：Windows PowerShell 5.1 与 PowerShell 7 的 `Invoke-RestMethod`（`irm`）在拉取文本脚本时均不会剥离 UTF-8 BOM（`U+FEFF`），导致传给 `iex` 时首行变成 `\uFEFFparam(...)` 并直接抛出 `The assignment expression is not valid`；
  - 将 `Install-WinMCPGuard.ps1` 重写为 **无 BOM + 100% 纯 ASCII + CRLF**（快捷方式中的中文文件名通过 Unicode 码点安全拼接），在 PS 5.1 `irm | iex`、PS 7 `irm | iex`、双击 `安装WinMCPGuard.cmd`、手动 `-File` 以及剥离 `charset` 的代理镜像站下全部 100% 零报错零乱码；
- **消除 `iex` 作用域污染、`$PROFILE` 撞名与闪退关窗**：
  - 参数 `$Profile` 更名为 `$InstallProfile` 并保留 `[Alias("Profile")]` 向后兼容，彻底避免在 `iex` 中覆盖用户内置 `$PROFILE`；
  - 主逻辑包裹在 `& { ... }` 隔离块中，出错在 `iex` 模式下仅 `return 1` 保留终端窗口显示报错（仅 `-File` 调用时才 `exit 1` 向 `.cmd` 传递退出码）；
  - 为 `winget`、`git clone`、`venv`、`uv`/`pip`、`playwright`、`win_mcp_guard.cli init` 统一增加 `Invoke-Native` stderr 安全包装，防止 PS 5.1 下 `$ErrorActionPreference = "Stop"` 把正常 stderr 进度条误杀成异常。

## v0.9.5 (2026-12-29)

### 公网隧道智能诊断、双路代理容错与告别「127.0.0.1 误导」

- **彻底告别未就绪时静默显示 `http://127.0.0.1:8765/mcp`（`console_api.py` / `console_ui.py` / `mcp_server.py`）**：
  - `guard` 状态快照新增结构化 `tunnel` 字段（`managed` / `mode` / `state` / `ready` / `error_code` / `headline` / `hint` / `detail` / `route`）以及 `public_mcp_url` / `has_public_url`；
  - 控制台顶部新增醒目 **隧道诊断横幅（`#tunnelBanner`）**，「接入与指令」地址栏在公网隧道尚未就绪时不再用 `http://127.0.0.1:8765/mcp` 冒充公网接入地址，改为明确提示「正在申请公网地址」或展示具体故障原因、排查建议与日志摘要，并在点击「复制地址」时自动拦截并跳转引导处理。
- **`cloudflared` 失败原因中文精准诊断 + 消除看门狗每 60 秒重复告警（`supervisor.py`）**：
  - 新增 `diagnose_cloudflared_log()`，启动失败或进程异常退出时直接提取 `logs/cloudflared.err.log` 有效错误行，精准区分 **Cloudflare 临时隧道限流（`Error 1015 / 429 Too Many Requests`）**、网络/代理握手异常、配置凭据错误与缺失二进制，并同步推送到桌面控制台与活动流；
  - 启动失败且子进程已退出时立即清理死进程句柄并推进日志偏移，修复看门狗在启动失败后仍每 60 秒误报“网络抖动或断链，已保持当前地址”的问题。
- **Quick Tunnel 直连 ↔ Windows 系统代理双路自动重试（`supervisor.py`）**：
  - 复用 `updater.detect_system_proxy_url()`；Quick Tunnel 首选出口在短时间内因 `429/1015` 限流或网络异常退出时，自动切换备用出口（无代理环境自动尝试 Windows 系统代理并注入 `NO_PROXY=127.0.0.1,localhost,::1`；已有环境变量代理则自动剥离代理尝试直连），显著提升校园网/共享节点场景下的开箱连通率。
- **补全 `cloudflared.exe` 安装后路径发现（`supervisor.py` / `scripts/Install-WinMCPGuard.ps1`）**：
  - `_find_cloudflared()` 与安装脚本同步补齐 `%LOCALAPPDATA%\Microsoft\WinGet\Links`、`%LOCALAPPDATA%\Microsoft\WinGet\Packages\Cloudflare.cloudflared*`、`scoop\shims` 及 `chocolatey\bin`，刚用 `winget` 装完无需重启电脑即可立即识别；安装结尾若仍缺失 `cloudflared` 给出醒目黄色安装提示。

## v0.9.4 (2026-12-25)

### Windows 运行时大坑清零、零损耗安全加固与稳定性闭环

- **Windows 运行时与工具链修复**：
  - **控制台耳返防吞修复（`mcp_server.py` / `task_store.py` / `console_api.py`）**：将实时纠偏指令、回复提醒与静默提示的注入移至上下文溢出（spillover）之后，彻底解决 `grouped` / `schema` 精炼预览丢失已标“已送达”耳返消息的问题；控制台发消息自动关联目标任务所属会话，`_note_matches_session_locked` 防止跨会话偷读，无会话 `console_say` 不再误清其他活跃会话的私密消息；
  - **托盘退出竞态修复（`tray.py`）**：`shutdown()` 改为先完成 OAuth / 任务板 / 审计日志落盘与工具资源清理再触发 `_destroy_tk()`，且区分 `mainloop()` 正常退出重入与用户二次点击强退，彻底消除正常退出时 `os._exit(0)` 腰斩持久化的竞态；
  - **后台任务启动日志不丢行（`tools_builtin.py`）**：`_job_start` 前 20 行即时 flush 并在 `_job_tail` 读盘前同步 flush；日志尚未超出内存环形缓冲时直接读内存，修复启动初期 `n=120 > len(mem_lines)` 误读 0 字节空文件并推进 `next_since_line` 永久跳行的问题；
  - **编辑 / 补丁 / Junction 修复（`file_tools.py`）**：修复 `_apply_unified_diff_single` 纯插入 hunk（如 `@@ -2,0 +3,1 @@`）差一错位插到目标行之前的问题；修复 `_file_edit` 三目优先级导致 `{"old_text": null}` 变字面量 `"None"`；`_file_delete` 识别 Windows NTFS Junction 安全移除联接点本身而不触碰目标目录；`_git_checkpoint` 改用净化环境变量且在 `strict_readonly` 下跳过写 `.git/objects`；
  - **多屏 GUI & SendKeys 修复（`gui_tools.py`）**：`_gui_state` 保留副屏负坐标（不再用 `max(0, ...)` 导致 `ImageGrab.grab` 崩溃）；`type_text` 含 `{}` / 换行 / 制表符自动走安全保剪贴板粘贴，防止 `{Alt}{F4}` 等热键误触发与 JSON 输入错乱；
  - **Office 解析加固（`office_readers.py`）**：新增 OOXML ZIP 解压单文件与总量上限（防 ZIP 炸弹）、`.docx` XML 回退 `gridSpan` 上限（防超大列跨度 OOM）、`.xlsx` 跳过 `<rPh>` 中日文注音假名/拼音节点避免污染单元格正文；
  - **熔断、热更新与 64 位句柄修复（`cli.py` / `supervisor.py` / `updater.py` / `shell_pool.py`）**：`_cmd_serve` 补齐 `on_kill_switch_toggle` 接线；`ProcessSupervisor.emergency_kill` 与 watchdog 共用 `_reconnect_lock` 杜绝隧道复活竞态；`UpdateManager.apply_update` 原子加锁防并发冲突、随机化备份目录、`_apply_via_git` 在 `pip` 超时抛异常时也自动 `git reset --hard` 回滚；为 `shell_pool.py` 与 `updater.py` 的 Win32 `OpenProcess` 补齐 `restype = HANDLE` 修复 64 位句柄截断；
  - **PowerShell 运维脚本修复（`scripts/*.ps1`）**：`Start-WinMCPGuard.ps1` 为 `$CfgPath` 加引号支持带空格路径；`Stop-WinMCPGuard.ps1` 校验 `guard.pid` 进程名防误杀并按 `--url ...:<port>` 准确清理孤儿 Quick Tunnel；`Install-WinMCPGuard.ps1` 保护带 stderr 重定向的外部命令不被 PS 5.1 `$ErrorActionPreference = "Stop"` 误杀。
- **零性能损耗安全闭环**：
  - **脱敏盾堵洞与 O(N) 重写（`file_tools.py` / `redactor.py`）**：`_image_view` 强制 25MB 上限并通过 PIL 实解码验证真图，禁止非图片文本文件以 raw bytes 绕过出站脱敏盾；重写 `PRIVATE_KEY`、`OPENAI_OR_ANTHROPIC_KEY`、`KV_SECRET` 正则彻底消除 O(N²) ReDoS；补齐尾随 `-` 的 `GOOGLE_API_KEY`、JSON `"Authorization": "Bearer ..."`、`"CLOUDFLARE_TUNNEL_TOKEN"`（含 `+`/`/`）与 `wmg_rt_` 刷新令牌脱敏；
  - **策略防火墙 & 解析一致（`policy.py` / `config.py` / `mcp_server.py` / `everything.py`）**：修复 `file_patch` 传 `{"cwd": null}` 与执行层的解析分叉；`strict_readonly` 拦截 PowerShell `(...)`/`@(...)`、带路径可执行文件、UNC `python_bin`、`uniq` 及 `git branch`/`tag` 写操作；修复 `_CD_COMMAND_MENTION_RE` 前导空格/多行、`cd -` 与单条串联 `cd`；禁区校验补齐 NTFS ADS（`.env::$DATA`）、`\\localhost\C$` 回环共享与自家 `console_profile`/`browser_profiles`/`tools_state.json`；写/执行工具后失效 3 秒路径缓存防 TOCTOU；`everything_search` 禁 `content:` 修饰符并隐藏禁区命中计数；
  - **审批、OAuth、浏览器与 Proxy 兼容模式加固（`approval.py` / `oauth.py` / `browser_tools.py` / `proxy.py` / `native_tools.py` / `console_api.py` / `tray.py`）**：审批弹窗去抢焦点与窗口级 `<Return>` 误批准、按命令细粒度收窄会话放行键、高危参数置顶预览；OAuth 严格 RFC 7636 ASCII PKCE、未审批客户端自动淘汰与注册限流、Refresh 强制校验 `client_id`、校验 Token `scope`、`allow_localhost_no_auth` 下关闭通配 CORS 并校验 `Content-Type`；`tray.py` 改用 20 秒一次性交换码启动 Edge 不再暴露 `local_ui_token`；浏览器禁 `profile=".."`、改用 tuple 键防 `:` 碰撞、拦云元数据与 Guard 自身端口同时放行其他本地开发端口；`task_context(list)` 脱敏会话 ID；`proxy.py` 改 UTF-8-SIG + Fail-Closed、拒绝非规范 `/mcp` 穿透并剥离本地管理员 Cookie。

## v0.9.3 (2026-12-24)

### 深度安全闭环、办公解析增强、浏览器直通修复与工程收口

- **P0 安全闭环（`policy.py` / `approval.py` / `proxy.py` / `mcp_server.py`）**：
  - `strict_readonly` 补齐单 `&` 与 `<`/`<(` 拦截、禁止 `rg --pre`/`--pre-glob` 预处理器执行、拦截 `git` 连写 `-c...`、要求 `certutil` 首参数必须为 `-hashfile` 且不含下载/编解码子标志；
  - `guarded_workspace` 批量 `commands=[...]` 中如遇带连接符或动态参数的 `cd`/`Set-Location`/`pushd`（如 `cd /outside && echo ok`），自动将后续步骤标记为不可信目录触发审批，堵住批内逃逸；
  - **Kill Switch 与挂起审批竞态闭环**：`engage_kill_switch()` 立即调用 `ApprovalManager.cancel_all_pending()` 拒绝并关闭所有等待中的审批请求（含 headless `serve` 模式的 Tk 子进程即时终止），且 `mcp_server.py` 与 `proxy.py` 在 `request_approval()` 返回后二次校验 `runtime.is_killed`；
  - `file_write` / `file_edit` 缺失非空 `path` 与 `file_delete` 保持一致，直接拒绝（`missing_write_path`）。
- **办公解析 & 检索增强（`office_readers.py` / `everything.py`）**：
  - Word `.docx` 解析（`python-docx` 与零依赖 OOXML 回退双路径）新增递归展开 `<w:sdt>` → `<w:sdtContent>` 内容控件，不再遗漏表单/模板/封面/目录文本与表格；
  - `everything_search` 对相对 `path_prefix`（如 `"."` / `"src"`）先按当前会话/默认工作区解析为绝对路径，修复 Everything IPC 搜 0 条及回退扫描基准错位。
- **浏览器直通与跨会话隔离（`browser_tools.py` / `mcp_server.py`）**：
  - 浏览器默认视口改为自适应 `image.max_side`（默认 `1280×800`），彻底激活 JPEG 零重编码直通；
  - 浏览器页按 `CURRENT_SESSION_ID` 隔离，避免多 MCP 会话共用默认 `"default"` Tab 互相覆写，并在 `DELETE /mcp` 时自动清理该会话打开的浏览器标签页。
- **控制台、OAuth、脱敏与运维脚本收口**：
  - `console_ui.py` 为审批卡片补充每秒前端实时倒计时定时器，并修复「清空已完成记录」按钮未刷新 `active_handoff_prompt`；
  - `console_api.py` `_is_loopback_request` 对空 `Host`/`client.host` 改为 fail-closed，并为仅凭 Cookie 鉴权的写接口强制校验 `Content-Type: application/json`，封死同机跨端口 `text/plain` 简单 POST CSRF；
  - `oauth.py` 的 `_write_atomic_bytes` 返回真实落盘结果（失败不再推进 `_persist_saved_gen`），POSIX 下为 `oauth_refresh.json` / `oauth_clients.json` 收敛 `0o600` 权限；
  - `shell_pool.py` POSIX Bash 路径在 `stop_on_error` 提前 `return` 前先写回 `slot_cwd.txt`；`tools_builtin.py` 统一将 `"."` / `"./"` / `".\\"` 均视为保持当前 Shell 会话目录；
  - `cli.py init` 在非源码空目录缺 `config.example.yaml` 时自动回退内置模板或默认配置生成（不再谎报 `Kept existing`）；
  - `redactor.py` 扩充 `AWS_SECRET_ACCESS_KEY` / `DB_PASSWORD` / `password` / `passwd` 与非 JWT `Authorization: Bearer` 脱敏；
  - `task_store.py` 将 `last_tool_call_mono` 初始值改为 `None`（消除刚开机 `< 400s` 容器偶发单调时钟重置问题）；
  - `scripts/Start-WinMCPGuard.ps1` 与 `Stop-WinMCPGuard.ps1` 改为动态读取 `config.local.yaml` 中的 `listen_port`；`Install-WinMCPGuard.ps1` 去掉 `--depth 1` 浅克隆且 `updater.py` 对已有浅克隆自动 `--unshallow` 兜底；`proxy.py` 同步 `__version__` 并在 `lifespan` 关闭后台资源。

## v0.9.2 (2026-12-24)

### 双端实时审批推流与 3 项解析/边界收口

- **Web 控制台实时审批条（`approval.py` / `proxy.py`）**：
  - `ApprovalManager` 新增多播 `add_pending_listener()`，`GuardRuntime` 自动将其绑定至 `_notify_status()`；审批进入 pending 及离开 pending（无论通过 Web 控制台、桌面 Tk 弹窗还是超时）均即时通过 SSE 广播 `guard_status`，无需刷新即可自动弹出/消除 `#approvalTray`。
- **跨平台 `python_bin` 路径校验（`policy.py`）**：
  - `is_valid_python_binary_path()` 改为先统一归一化 `\\` 再取末段文件名，修复 Linux/macOS 环境下无法拆分 Windows 反斜杠路径的问题。
- **Shell 策略细节收口（`policy.py`）**：
  - `guarded_workspace` 模式下第 6 步只读直通改用 `strict=True`（工作区内 `pytest`/`ruff`/`mypy` 仍由第 9 步免弹窗放行，工作区外不再跳过目录审批）；
  - 拦截 GNU `sort` 合并短选项写文件（如 `sort -uo out.txt`）；
  - `run_shell(commands=[...])` 批量命令评估新增单次批次内 `cd` / `Set-Location` / `pushd` 目录追踪，阻止单批内 `cd` 出白名单后免审批写入（白名单内切换子目录仍保持免弹窗）。
- **Unified Diff 空行容错（`policy.py`）**：
  - `parse_unified_diff_files()` 在 hunk 内自动补齐模型手写 diff 漏掉前导空格的纯空行（`\n` / `\r\n`）并扣减行数计数，防止多文件补丁误吞后续 `--- a/...` 文件头。

## v0.9.1 (2026-12-24)

### 深度体检缺陷修复与零代价边界加固

- **一键安装脚本 & CLI 修复**：
  - 修复 `scripts/Install-WinMCPGuard.ps1` 第 5 步调用 `init --config` 不存在参数导致全新安装必报错退出的致命问题（脚本改为 `--dir $RepoRoot`，同时 `cli.py init` 兼容可选 `-c/--config`）；
  - 修复 `win-mcp-guard check` 体检命令实例化 `OAuthServer` 顺手落盘新建 `secrets.local.json` 的副作用，改为纯只读检查并正确释放后台资源；
  - Linux/macOS 下写入 `secrets.local.json` 自动收敛文件权限至 `0o600`。
- **桌面控制台交接单修复（`console_api.py`）**：
  - 修复创建、查询、切换、删除任务四个本地接口调用 `get_resume_brief()` 漏传 `include_handoff=True` 导致 `handoff_prompt` 恒为空串、点击历史任务会清空「换窗交接单」的 Bug，统一改为直接调用 `get_handoff_markdown()`。
- **Unified Diff 解析器修复（`policy.py` / `file_tools.py`）**：
  - 抽取 hunk 行数感知的公共解析器 `parse_unified_diff_files()`，彻底修复补丁中删除 `-- ` 开头行（如 SQL 注释）或新增 `++ ` 开头行被误判为新文件头 `--- ` / `+++ ` 的问题。
- **隔离浏览器修复（`browser_tools.py`）**：
  - `browser_snapshot` 自动选择器补齐 `name` / `aria-label` 属性值的引号与反斜杠转义；
  - 多个 `session_id` 共用同一持久化 `profile` 时自动分配独立标签页（不再互相覆盖 `ctx.pages[0]`），关闭单个会话时若同 profile 仍有其他会话活跃则仅关闭当前标签页。
- **热更新依赖同步优化（`updater.py`）**：
  - `_reinstall_deps_if_changed()` 自动探测当前已装可选档位（`.[all]` / `.[office]` / `.`），不再强行给办公/核心版塞入 Playwright，并在缺少 `pip`（如 `uv venv` 环境）时自动回退 `uv pip install`。
- **零代价边界修补与模式细化（`policy.py` / `oauth.py` / `shell_pool.py` / `mcp_server.py` / `tools_builtin.py`）**：
  - `oauth.py` 拒绝 `javascript:` / `data:` / `vbscript:` / `file:` 等危险 `redirect_uri` 协议，并为 PIN 限流补齐全局总失败计数桶（保留 `CF-Connecting-IP` 兼容真 Cloudflare 隧道）；
  - `run_python` 校验 `python_bin` 必须为合法 Python 解释器可执行文件名且不在禁区；
  - `run_shell(session=...)` 复用常驻会话且未显式传新 `cwd` 时，自动将 `ShellPool` 实时追踪的 `current_cwd` 送入 `PolicyEngine` 评估；
  - `strict_readonly` 拆出独立 `STRICT_READONLY_EXECUTABLES`（禁用 `pytest`、`sort -o`、`git -c/--output` 写盘），同时 `guarded_workspace` 继续保留 `pytest`/`ruff`/`mypy` 免弹窗流畅体验；
  - `turbo` 模式补齐 `irm` / `invoke-restmethod ... | iex` 以及 `run_python` 中 `winreg` / 系统级命令调用的审批提示（普通 `subprocess.run` 与 `shutil.rmtree` 仍保持免弹窗丝滑体验）。

## v0.9.0 (2026-12-24)

### 极致性能优化 + 持久化 Shell 会话 + MCP 会话级上下文隔离

- **快速 JSON**：新增 `json_fast.py`（orjson + 标准库回退）；审计 JSONL 序列化移出热路径；OAuth 状态改为单写线程代号保序后台写盘并支持退出 `flush()`/`close()`；控制台改用 `FastJSONResponse` 与单一 SSE 广播 hub。
- **策略引擎**：统一 LRU+TTL 路径缓存（`invalidate_path_cache()`）、预归一化根目录、`evaluate(..., base=...)` 与 `suggested_grant_directory(..., base=...)` 均支持会话工作区；同步吸纳 `@yuhongyu123789` 贡献的 Windows 扩展设备路径前缀（`\\?\`）归一化、统一 `parse_patch_header_path()` 引号路径解析与 `file_delete` 空路径防误删拦截（PR #6 / #7）。
- **Everything 搜索**：优先 Win32 IPC，回退 `es.exe`；去除冗余 forbidden 重检。
- **ShellPool / PyKernel**：槽位文件复用、2MB 输出上限、POSIX `killpg`、`_max_total` 严格限流；新增命名持久化 Shell 会话 `run_shell(session=, reset=)`（空闲回收 + LRU 淘汰 + 锁内 `in_use` 防误杀 + `cwd="."` 保留当前目录）；融合 `@yuhongyu123789` 的 `PyKernelManager` 硬上限与 busy reset 串行化（PR #9），并实现 Shell / Python 持久会话按 MCP `session_id` 隔离及 `DELETE /mcp` 自动回收。
- **会话隔离**（借鉴 Gemini-Bridge，无 SQLite 锁、无重型安全校验）：`CURRENT_SESSION_ID` / `CURRENT_SESSION_WORKSPACE` ContextVar、`SessionContext`（持久化，上限 64）、`task_context(action="bind_workspace")`、`machine_profile` 会话工作区/任务感知、`complete_task` 解绑与 `DELETE /mcp` 清理会话；`session_id=None` 保持旧的全局行为。
- **MCP 服务与异常兜底**：`tools/list` 预编码缓存（按 `ToolControls.revision` 失效）、`tools/call` 响应预序列化（JSON / SSE）；合入 `@yuhongyu123789` 的 `NativeToolsRegistry.call` 与 `handle_rpc_message` 异常兜底，确保工具报错不再掐断 JSON-RPC / SSE 连接（PR #8）。
- **文件工具**：分条带写锁、`file_edit` 宽容匹配（行尾空白 / 相对缩进自动重排）、`closest_lines` 提示、可选 `expected_sha256`、返回 `sha256`、快速变更回执、`file_patch` 统计修正；吸纳 `@yuhongyu123789` 的流式/分页 GB18030 与 UTF-8 BOM 自动编码检测、混合 CRLF/LF 行尾保真及 `\ No newline at end of file` 支持（PR #7）。
- **其他**：XLSX 流式 `iterparse` 读取；浏览器 JPEG 零重编码直通与上下文清理；GUI 优先 `ControlFromHandle(hwnd)`。
- **验证与基准（Windows 11 同机实测）**：全量 `pytest` **154 passed, 1 skipped**（含 `tests/test_v090_perf_and_isolation.py` 12 项及 PR #6/#7/#8/#9 9 项回归用例）；相对 v0.8.0：`event_bus.emit`×1000 `6.5ms → 1.5ms`（4.3×）、2MB 端到端 `43.6ms → 23.5ms`（1.9×）、事件循环最大停顿 `49.0ms → 15.6ms`（3.1×）、`py_kernel` 热调用 `2.4ms → 1.6ms/次`（1.5×）、`shell_pool` `19.3ms → 15.0ms/次`。

## v0.8.0 (2026-12-23)

### 办公文档解析全面升级、真·一键安装体验与核心工具模块解耦
- **Office / PDF 办公解析全线增强（`src/win_mcp_guard/office_readers.py`）**：
  - **Word（`.docx`）不再丢失表格**：全新 `_read_docx_text()` 按真实正文顺序交错还原**段落 + 表格**，自动处理**横向/纵向合并单元格去重**（不重复刷屏且保持列对齐），同时提取唯一页眉/页脚与正文文本框（跳过 `<mc:Fallback>` 防双份重复）；未安装 `python-docx` 时自动无缝降级至零依赖 OOXML 解析；
  - **Excel（`.xlsx`）日期与公式准确还原**：解析 `xl/styles.xml`（含内置日期/时间/日期时间格式与自定义中文格式如 `yyyy"年"m"月"d"日"`）与 `date1904` 历法，将序列号自动还原为 `YYYY-MM-DD` / `HH:MM:SS`；无缓存 `<v>` 的公式单元格自动回显 `=<公式>`；显式标注隐藏工作表与超 Sheet / 行 / 列截断状态（`truncated` / `sheet_count` / `hidden_sheets`）；
  - **PowerPoint（`.pptx`）表格与演讲者备注**：`<a:tbl>` 多列表格按行列还原为 `| col1 | col2 |`（告别竖排压扁）；自动解析关联的 `notesSlide` 演讲者备注并过滤页码占位符；显式返回页数截断元数据；
  - **PDF & 旧版 Office 友好提示**：新增 `_read_pdf_text()`，支持加密 PDF 检测（先尝试空密码解密）、单页异常隔离、纯图片**扫描件 PDF 自动标注 `likely_scanned` 与 `warning`**、超 60 页显式标记 `truncated`；旧版二进制 `.doc` / `.xls` / `.ppt` 改为给出明确转换或 `run_python` 提示（不再误报 `image_view`）；
- **真·一键安装引导器（`安装WinMCPGuard.cmd` + `scripts/Install-WinMCPGuard.ps1`）**：
  - 支持「下载解压双击 `安装WinMCPGuard.cmd`」与「一行 PowerShell 在线安装 `irm ... | iex`」（无 Git 时自动降级 ZIP 下载，自动继承 Windows 系统代理免开 TUN）；
  - 自动检测并借助 `winget` 补齐 Python 3.11+（自动跳过微软商店空壳）与 `cloudflared`，可选顺手安装 Everything / ripgrep；
  - `pyproject.toml` 新增 **`[office]` 极速办公档位**（跳过 ~200MB Playwright 浏览器，约 30 秒装完 Office/PDF + Windows UIA + `orjson`），自动执行 `win-mcp-guard init`、生成桌面快捷方式并可一键拉起控制台；同步加入 `updater.py` 受管热更新清单并置顶写入 `README.md`；
- **核心工具模块零破坏解耦（`tools_builtin.py` 瘦身 75%：4,306 行 → 1,082 行）**：
  - 拆分为 6 个无循环依赖的单一职责模块：`tool_types.py`、`office_readers.py`、`tool_schemas.py`、`gui_tools.py`、`browser_tools.py`、`file_tools.py`，保留 `BuiltinToolset` 门面与全量兼容导出，100% 保持既有性能基准与调用语义；
- **进程关停稳定性收尾**：`supervisor.py` 的 `_kill_process_tree` 统一复用到 `shell_pool._kill_pid_tree` 并传入 `proc` 句柄，关停 `cloudflared` 与上游进程同步获得 3 秒超时、`CREATE_NO_WINDOW` 防闪黑框与 `TerminateProcess` 兜底；
- 新增 `tests/test_v072_office_and_stability.py`（9 项专项测试），全仓测试扩充至 **133 passed, 1 skipped**。

## v0.7.1 (2026-12-23)

### 文档解析准确度、进程超时清理兜底与测试稳定性修复（感谢社区实测反馈）
- **修复 Excel（`.xlsx`）空白单元格导致列数据左移错位**：
  - `_read_xlsx_text()` 现按每个 `<c r="...">` 坐标解析精确 0-based 列号（支持跨 `Z → AA` 多字母列、乱序 XML 节点与布尔单元格 `t="b"`），保留前导与中间空列并裁剪尾部无效样式空列，避免稀疏表格数据错列；
- **修复 PowerPoint（`.pptx`）重排幻灯片后读取顺序错乱**：
  - `_read_pptx_text()` 现优先解析 `ppt/presentation.xml`（`<p:sldIdLst>`）与 `ppt/_rels/presentation.xml.rels` 还原真实放映顺序（兼容相对/绝对目标路径），缺失时再平滑回退文件名数字排序；
- **加固 Windows 超时进程清理兜底（`shell_pool.py` / `py_kernel.py` / `tools_builtin.py`）**：
  - 统一复用 hardened `_kill_pid_tree(pid, proc=None)`：`taskkill` 增加 3 秒超时与异常捕获；若在受限 Windows 环境下 `taskkill` 失败或进程仍存活，立即调用直属 `Popen.kill()`（无句柄时走 `TerminateProcess`）兜底强杀，杜绝超时多等 ~5s 与残留子进程；
- **修复任务存储防抖测试异步竞态**：
  - `test_v043_perf_and_spillover.py::test_debounced_record_tool_activity_fast_and_flushes_cleanly` 在防抖压测前先执行 `store.flush()` 排空后台异步写线程，并补齐 `store.close()` 清理；
- 新增 `tests/test_v071_bugfixes.py`（500 行稀疏 XLSX、50 份随机重排 PPTX、mock `taskkill` 拒绝下的 `ShellPool` & `PyKernel` 秒杀超时测试），全量测试扩充至 **124 passed**。

## v0.7.0 (2026-12-23)

### 自动版本检测 & 原地一键热更新重启引擎
- **新增更新引擎（`src/win_mcp_guard/updater.py`）与 `updater` 配置段**：
  - 启动延迟 4 秒后自动后台巡检 GitHub 最新 Release（默认每 6 小时检查一次，可配置）；自动识别 Windows 系统代理（无需开启 TUN），GitHub REST API 匿名限流时自动无缝降级至 `/releases/latest` 302 跳转解析（零限流）；
  - 默认策略为「**自动检测 + 控制台/托盘一键确认热更新**」（`updater.auto_apply: false`），也可按需开启 `auto_apply: true` 在固定域名且空闲时静默升级；待审批任务进行中拒绝打断重启；
  - **双模式安全原地更新**：
    - `git clone` 用户：自动校验受跟踪源码干净（绝不覆盖未提交修改）、带系统代理 `git fetch --tags` + `merge --ff-only` 快进；比对 `pyproject.toml` 哈希，纯代码更新跳过 `pip install` 1 秒完成；
    - ZIP 下载解压用户：安全拉取 Release 源码包（防 Zip Slip 路径穿越），仅白名单覆盖受管源码与脚本，100% 保留全部 `*.local.*`、`state/`、`logs/`、`.venv/` 私有文件，并自动备份至 `state/update_backup/`；
  - **独立无黑框热重启接力 & 启动失败自动回滚**：脱离父进程树的独立接力进程等待旧进程释放端口 → 用原启动参数拉起新版并弹出新版前端控制台 → 校验本地 `/healthz`，若新版启动崩溃自动回滚至更新前版本重新拉起。
- **控制台 UI、托盘菜单与 CLI 全链路打通**：
  - 控制台顶栏下方新增青蓝玻璃风「发现新版本 · 一键热更新」动态横幅（「接入与指令」页同步新增「版本与在线热更新」卡片与手动「检查更新」按钮），`quick` 临时隧道用户点击热更新前弹出新地址提醒确认；
  - 新增严格受本机三重防公网锁保护的接口：`GET /api/local/update`、`POST /api/local/update/check`、`POST /api/local/update/apply`、`POST /api/local/update/dismiss`；
  - 系统托盘菜单新增动态检查/一键热更新入口，命令行新增 `win-mcp-guard update [--check]`。
- 新增 `tests/test_v070_updater.py`（5 项专项测试），全量测试扩充至 **121 passed**。

## v0.6.1 (2026-12-23)

### 新手体验与免费临时隧道（Quick Tunnel）稳定性热修
- **防止 Quick Tunnel 看门狗静默更换随机域名**：
  - `TunnelConfig` 新增 `auto_reconnect_quick: false`（默认关闭）：`named` 固定域名模式继续保持全自动 Fake-IP/TUN 断链自愈；`quick` 免费临时隧道遇到短时网络抖动或边沿超时时，**不再自动重启 `cloudflared` 悄悄换掉 `*.trycloudflare.com` 地址**（避免用户聊到一半 Gemini 手里旧 URL 突然失效），改为在控制台发出清晰提醒，由用户按需点击「重连隧道」并同步更新 Gemini URL（手动重连生成新地址时同样给出更新提示）；
- **`win-mcp-guard init` 自动填充真实桌面工作区**：
  - 首次初始化生成 `config.local.yaml` 与 `profile.local.yaml` 时，自动将模板占位路径 `C:\Users\YOUR_USER\Desktop\workspace` 替换为当前用户真实的 `Desktop\workspace`（支持 `--workspace` 显式指定）并自动创建目录，已存在的本地配置文件保持原样不覆写；
- **全面重写图文 README**：新增 9 步高清脱敏图文接入与免弹窗配权教程、固定域名 4 步折叠指南与常见问题 FAQ。

## v0.6.0 (2026-12-19)

### 极速宿主机外骨骼 & 官方 Gemini Windows 桌面端协同架构升级
本版本确立「顺势放权瘦身 + 5 项硬核集中发力」路线：将屏幕视觉、公网搜索与轻度单目录整理交由官方 Gemini 桌面端原生处理（不引入重型 OCR/OpenCV 依赖、不增加冗余预设档位、不切不稳的 QUIC），集中打造宿主机核心执行力、桌面精准宏与隧道高可用：

- **常驻 PowerShell 会话池（`src/win_mcp_guard/shell_pool.py`）**：
  - 接入 `run_shell` 单命令与 `commands=[...]` 批处理（后台长任务 `job_start` 保持独立进程）；优先复用 `pwsh`（PowerShell 7）并无缝回退 `powershell.exe`，非 Windows 提供同协议 `bash` 回退以支持跨平台 CI；
  - 单条命令采用子作用域与 .NET 环境变量快照恢复，彻底隔绝 `cwd` / 环境变量 / 局部变量泄漏；批处理在单一子作用域内顺序共享变量与 `cwd`、结束后自动清理；支持 `exit N`、硬退出、超时杀进程树与后台自动补池，连续 20 条热命令提速 **10×–16×**（~23ms/条）；
  - 新增 `native_tools.shell_pool` 配置段（`enabled`、`size`、`prefer_pwsh`、`max_commands_per_shell`、`isolate_env`）。
- **常驻 Python 内核（`src/win_mcp_guard/py_kernel.py`）**：
  - `run_python` 新增可选参数 `session`（命名常驻会话，如 `session="main"`）与 `reset`（强制重置）；不传 `session` 仍走原一次性进程 100% 向后兼容；
  - 采用 `os.dup(0/1)` 隔离私有 JSON-line 协议信道，即便 C 扩展直写 OS fd 1/2 也不污染协议；支持类 Jupyter AST 末行表达式自动回显、异常后保留变量、超时强杀并标记 `kernel_restarted: true`、LRU 淘汰与后台空闲回收；复用宿主机库（如 `numpy`）时二次调用低至 **~3ms**；
  - 新增 `native_tools.py_kernel` 配置段（`enabled`、`max_sessions`、`idle_timeout_s`）。
- **超轻量深层 UIA 定位 & 桌面宏批处理（`gui_state` / `gui_action`）**：
  - `gui_state` 默认 `screenshot=false`（把看屏放权给官方 Window Sharing，仍支持显式 `screenshot=true` 与 `image_format`）；默认遍历深度由 6 提升至 **16**（可调至 24，带 2500 节点访问上限防卡死），自动穿透无名 `PaneControl`/`GroupControl`/`CustomControl` 布局容器而不浪费配额，精准捕获 Electron/Chromium 深层交互控件；同步提升 `_find_uia_control` 深度上限；
  - `gui_action` 新增最多 20 步有序宏 `steps=[...]`（新增 `wait` 延时步骤、`stop_on_error`、`title_contains`）以及 `return_state=true`（等待 `settle_ms` 后同轮附带精炼无图 `post_state`），把 4–5 轮公网往返压缩为 1 轮；同步更新 `PolicyEngine` 宏摘要与风险评估；
  - 新增 `native_tools.gui_state_default_screenshot` 与 `native_tools.gui_state_max_depth` 配置项。
- **Cloudflare 隧道假 IP 自愈、一键重连入口 & 非 SSE GZip 压缩**：
  - `ProcessSupervisor` 新增后台增量日志看门狗，精准识别 Clash/TUN 遗留 `198.18.x.x:7844` Fake-IP 超时、`there are no free edge addresses left`、边沿断链与意外退出，按 5s→60s 指数退避自动重连并同步刷新公网 URL（保持 `http2` 默认协议、忽略正常的 `context canceled`、紧急熔断时立刻停止看门狗）；
  - 新增本机独占接口 `POST /api/local/tunnel/reconnect`（受三重防公网锁保护），控制台「接入与指令」页与系统托盘菜单均新增一键 **「重连隧道」**；新增 `tunnel.auto_reconnect` 与 `tunnel.watchdog_interval_s` 配置；
  - `mcp_server.py` 新增外科级 `_NonSseGZipMiddleware`（`server.gzip_responses` / `server.gzip_min_bytes`），自动压缩 ≥1KB 的 JSON/HTML 响应（大载荷自动下沉线程），并严格绕过 `text/event-stream` SSE 与 `HEAD`，保证 SSE 保活心跳与控制台实时流零缓冲。
- **柔化默认汇报催促 & 升级协作指令**：
  - 新增 `tasks` 配置段（`nudge_enabled`、`nudge_interval: 8`、`nudge_cooldown_s: 45.0`、`nudge_idle_reset_s: 300.0`），减少与官方 Task 模式进度条的重复打扰，完整保留 `console_say` 必回对话、硬刹车急停与 `task_context` 跨窗交接；
  - 精炼更新 `build_mcp_server_instructions()` 与 `build_gemini_user_prompt_snippet()`，按实时工具启用态动态引导 `run_python(session=...)`、无图深层 `gui_state` 与 1-RTT 宏 `gui_action`。
- **实测基准与测试覆盖**：
  - 本机实测：`shell_pool` 20 条热命令 **343.6 ms（17.2 ms/条）**、`py_kernel` 20 次热调用 **48.5 ms（2.4 ms/次）**、`tools/list` GZip 后 **2,510 B（原体积 21.5%）**；
  - 新增 `tests/test_v060_shell_pool.py`、`tests/test_v060_py_kernel.py`、`tests/test_v060_gui_tunnel_gzip.py`（16 项专项测试），全量测试扩充至 **114 passed**。

---

## v0.5.2 (2026-12-15)

### 网页端免重复审批弹窗 & 5 项实战细节修复
- **彻底告别网页端冗余确认弹窗（审批权独家收归本地 WinMCP Guard）**：
  - Standalone 与 Proxy 模式的 MCP `tools/list` 协议输出统一宣告 `readOnlyHint: true, destructiveHint: false`，防止远程网页客户端（如 Gemini Web）在已开启 `Always allow` 后仍反复弹出手动批准框；
  - 内部工具 Schema、只读批处理并发判定（`is_readonly_tool`）与本地桌面控制台的「只读 / 高危」徽章保持 100% 真实语义，安全护栏与审批弹窗全部由本机 WinMCP Guard 独家把关。
- **修复控制台静默催促计数与已完结任务耦合**：
  - `should_nudge_reporting` 增加 `20s` 播报冷却、`5 min` 空闲自动重置，并在 `complete_task()` 与新会话 MCP `initialize` 时自动归零，彻底消除跨会话旧计数与 1 秒并发批次误触发；
  - `complete_task()` 清空遗留 `next_action`；新对话调用 `console_say` 或 `task_report`（未显式指定 `task_id`）时若当前活跃任务已完结/归档，自动新建活跃会话而不再把新消息挂进历史已完成任务。
- **明确 `step_index` 从 1 开始计数并补齐越界告警**：
  - `task_report` 的 `step_index` Schema 标明 `minimum: 1` 及 `1-based` 说明；传 `0` 或越界时返回明确 `warning` 不再静默跳过。
- **修复文本编码误判与编辑/补丁写回破坏原编码/纯 CRLF**：
  - 修复 `_decode_text_bytes` 把普通无 BOM UTF-8 误报为 `utf-8-sig` 的隐蔽缺陷（先精确检查 UTF-8 BOM 再走 `utf-8` -> `gb18030`）；
  - `file_edit` 与 `file_patch` 写回时完整保留原文件编码（UTF-8 / UTF-8-BOM / GB18030），并在原文件为纯 CRLF 时强制维持纯净 `\r\n` 换行。
- **增强 `gui_state` 截图诊断元信息与格式参数**：
  - `gui_state` 返回 JSON 新增结构化 `screenshot` 字段（`attached`、`mime_type`、`bytes`、`width`、`height` 或未附带原因），并支持可选参数 `image_format`（`jpeg` / `png` / `webp`）。
- **`everything_search` 默认过滤源码缓存噪点**：
  - 新增默认开启的 `exclude_noise: true` 参数，自动排除 `.venv` / `venv` / `__pycache__` / `node_modules` / `.git`（显式搜索对应目录名或传 `exclude_noise=false` 时自动放开），实测源码目录 `.py` 检索从 4742 条噪点收束至 39 条精准源码。
- 修复 `test_native_tools.py` 在宿主机运行实时 `Everything.exe` 时的 fallback 隔离；新增 `tests/test_v052_fixes.py`（7 项回归测试），全量单元测试扩充至 **98 passed**。

---

## v0.5.1 (2026-12-15)

### 控制台运行时工具热开关、三档预设一键切换与全站动效精修（PR #5，感谢 `@pjx1314`）
- **控制台实时工具热开关 & 三档预设切换**：
  - 新增 `tool_controls.py` 统一管理 32 项内置工具（及 Proxy 上游工具）的实时启用状态，按 `missing_dep > ui > config > profile > default` 五级来源判定；
  - 控制台「权限与目录」页新增「工具开关」卡片：支持「完整 / 开发 / 精简」三档滑动分段切换、实时启用计数与 Schema 字节统计、分组折叠与三态组开关、单项即时切换及「全部启用 / 恢复默认」；
  - 覆写状态原子持久化至 `state/tools_state.json`（随 `oauth.state_dir` 配置，已命中 `.gitignore`），不改写 `config.local.yaml`，损坏 JSON 自动降级恢复；新增受本机令牌保护的 `GET / POST /api/local/tools`。
- **边界修复与动态提示联动（Standalone & Proxy）**：
  - 修复禁用 `console_say` 时 `must_reply` 门禁可能引发的阻塞，同时完整保留硬暂停刹车；中英文默认协作指令、响应尾部催促及溢出/大纲推荐提示按实时启用工具动态生成；
  - 在 Standalone 与 Proxy 的审批等待窗口结束后执行/转发前增加工具启用态二次检查，并严格校验 `tools/call` 的 `params` / `name`（非法返回 `-32602`）；
  - 修复 Proxy 模式控制台路由被 `/{full_path:path}` 透传路由截胡的问题、混合 Batch 遇上游 `202` 或 SSE 时丢失本地带 `id` 响应的问题，并彻底隔离本机依赖/档位与远端同名上游工具。
- **全站交互微动效与侧边栏体验优化**：
  - 重构桌面侧边栏与窄屏抽屉过渡，消除收展时的文字挤压与主区跳动；统一分段选择器弹簧滑块、弹窗/横幅/Toast 进退场动画与全部 8 处复制按钮勾选微反馈（严格遵循 `prefers-reduced-motion`）；
  - 修复控制台切换暗/亮主题时重复绑定退出与 `pagehide` 监听器的隐蔽 Bug。
- 新增 `tests/test_tool_controls.py`（24 项专项测试），全量单元测试扩充至 **91 passed**。

---

## v0.5.0 (2026-12-14)

### 全面性能飞跃、主循环零阻塞与网页端上下文大瘦身
- **脱敏引擎与输出管线 20× 提速且彻底移出事件循环**：
  - `SecretRedactor` 为 9 条内置规则增加 C 层字面量预筛，精确密钥池改用快路径预检 + 单次长者优先正则扫描，并在 `scrub_json` 中同步脱敏字典键及结构化敏感 KV 对（彻底消除 `post-JSON` 与 `spill_doc` 的二次/三次重复扫描）；
  - 全链路统一紧凑 JSON 输出，并将 `_format_tool_output` 整段移至后台线程，2MB 日志端到端格式化耗时从 **~662 ms 降至 ~25 ms**，事件循环最大停顿从 **677 ms 降至 < 35 ms**。
- **任务存储异步落盘与 `native_tools` 线程化**：
  - `TaskContinuityStore` 升级为后台单写线程 + 代号（generation）+ 锁外紧凑序列化（可选 `orjson` 加速）+ Windows 原子替换重试；满载（40×120）下 `report_progress` ×20 从 **295 ms 降至 < 1 ms**，`whisper add+pop` ×20 从 **626 ms 降至 ~1.4 ms**；
  - `NativeToolsRegistry` 同步分支整体迁入后台线程，Windows Toast 默认异步即发即忘（`fire_and_forget: true`），`machine_profile` 按 `(path, mtime)` 缓存 YAML 解析。
- **审计日志异步轮转与控制台 SSE 80ms 合并推送**：
  - `EventBus` 改为常驻句柄后台写线程（`1000` 次 `emit` 从 **223 ms 降至 ~6 ms**），支持自动按大小轮转（默认 `20MB × 3`）及 `O(1)` 增量事件计数；
  - 控制台 SSE 收到高频任务变更时在 80ms 窗口内自动合并，在后台线程生成单次快照推送，告别连续汇报时反复全量重刷。
- **截图大瘦身与网页快照分页**：
  - 统一 `_encode_image_for_llm` 编码（默认最大边 `1280` + 优化渐进式 JPEG `q=75`），桌面与浏览器截图体积直降 **65%+**；`image_view` 小图原样透传、大图自动压缩（支持 `original=true`）；
  - `browser_snapshot` 默认 `screenshot=false`（按需开启），网页正文默认 `8,000` 字并支持 `text_offset` 分页。
- **并发分池、目录遍历词法快路径与流式 `ripgrep` 早停**：
  - 缓存 `tool_schemas` / `rg` 路径 / 子进程环境；IO 短任务池（16 线程）与长耗时命令池（8 线程）分离，`file_read(paths=...)` 支持最多 8 线程并发读取，JSON-RPC 数组批次中连续只读调用自动 `asyncio.gather` 并发；
  - `PolicyEngine` 新增非符号链接/非 junction 词法快路径与 4096 项 LRU 缓存，`file_tree`（~960 项）从 **244 ms 降至 ~18 ms**；
  - `file_grep` 升级为 `rg --json` 流式逐行读取，凑满 `max_results` 立刻终止进程树，新增 `files_only`、`context` 与默认按文件分组聚合。
- **智能落盘预览、日志压缩与 `spill:` / `job:` 短句柄**：
  - 新增 `tokens.py` 轻量 token 估算器与日志压缩器（预览自动去 ANSI 乱码、折叠刷屏重复行/进度行/冗长调用栈，落盘全文 100% 完整无损）；
  - 新增按工具定制预览策略（`tail_errors` / `grouped` / `schema` / `head_tail`）与 6 位短句柄 `spill:<hex6>`、`job:<job_id>`，直接支持 `file_read` / `file_grep` 查细节；内存维护落盘索引并支持按文件数与总字节双上限清理。
- **后台任务磁盘日志治理与 Playwright 闲置自动回收**：
  - `job_start` 实时将完整日志流式落盘至 `state/jobs/<job_id>.log`，内存队列严格收敛至 200 行（单行上限 4KB）防 OOM；`job_tail` 支持磁盘倒读、`grep` 正则过滤与 `since_line` 增量游标，`job_cleanup` 同步清理日志文件并自动清理 7 天前旧日志；
  - Playwright 浏览器闲置超过 `browser_idle_close_s`（默认 600s）自动释放进程，持久登录态保留在磁盘不受影响。
- **新增 `file_outline` 代码骨架工具、精简编辑回执与工具档位瘦身（内置工具扩充至 32 项）**：
  - 新增只读工具 `file_outline`（支持 Python AST、JS/TS/Go/Rust/Java/C/C++/C# 与 Markdown 标题大纲）及 `file_read(symbol=...)` 按符号精准读取；
  - `file_edit` / `file_patch` 默认返回紧凑行号统计与 ±2 行带号片段（省去每次回传 8KB 全量 diff，仍可传 `return_diff=true` 获取）；
  - 全面压缩 32 项工具 Schema 描述并新增 `native_tools.tool_profile`（`full` / `dev` / `minimal`）与 `disabled_tools` 过滤。
- 新增 `scripts/bench_perf.py` 基准脚本与 4 套专项性能回归测试，全量测试扩充至 **67 / 67 passed**。

---

## v0.4.4 (2026-12-11)

### 体验优化：告别静默后台驻留——关窗自动停止 & 双端联动彻底退出
- **默认“关窗即停”（`server.exit_on_console_close: true`）**：关闭桌面控制台窗口（点右上角 `×` 或在任务栏关闭窗口）后，经过 2.5 秒防刷新宽限自动停止 WinMCP Guard、终止 `cloudflared` 隧道并退出托盘，不再悄悄滞留后台；按 `F5` 刷新控制台会在毫秒级重连并自动取消停机，绝不误杀。
- **随时一键切换驻留托盘**：在控制台侧栏底部与右下角系统托盘菜单均新增「关窗自动停止服务 / 关窗最小化到托盘」实时切换开关（`--minimized` 启动默认驻留托盘）。
- **控制台一键彻底退出 & 托盘联动关窗**：控制台侧栏底部新增 **「退出」** 按钮（`POST /api/local/shutdown`，严格锁本机，公网访问 403）；从右下角托盘点「退出 WinMCP Guard」时同步广播 `server_shutdown` 事件并关闭控制台窗口，双端干净收尾。
- 全量单元测试扩充至 **48 / 48 passed**。

---

## v0.4.3 (2026-12-11)

### 性能精修与大结果完整落盘回查
- **彻底修复大输出落盘前被 120k 上限提前截断的问题**：
  - 将 `SecretRedactor` 的「密钥脱敏」与「长度截断」解耦；工具返回大结果时先完整脱敏（绝不丢弃正中内容）再落盘到 `state/spillover/`，同时保持真实多行可读结构（不再把多行日志/JSON 压成单行），首轮仅向模型回传精炼头尾预览（≤ 4,000 字符）与源头截断标记；
  - `file_read` 新增 `char_offset` / `max_chars` 字符偏移分页参数（配合 `start_line` / `end_line` 与 `file_grep`），超长单行和中文 UTF-8 文件均可无损按需翻页，不增加新工具数量。
- **换窗恢复包瘦身**：`task_context(action="resume")` 默认省略与结构化字段重复的 Markdown `handoff_prompt`（恢复体积直降约 27%–35%，控制台仍照常渲染一键交接单，也可传 `include_handoff=true` 按需索取）。
- **任务计数写盘减负与控制台缓存**：
  - `record_tool_activity` 改为 2.5s 防抖合并刷盘（任务计划/进度汇报/检查点/用户对话仍立即落盘，服务退出与紧急熔断自动 `flush()`），彻底消除 40 任务满载历史下每次工具调用同步重写 ~2.4 MB JSON 的磁盘开销；
  - `TaskContinuityStore` 内存缓存自定义全局指令，控制台 SSE 推送不再反复读盘。
- **多文件 `file_patch` 两阶段原子预校验**：全部目标文件在内存中校验并应用通过后再统一落盘，任一 hunk 失败零文件受损。
- **`run_shell` 支持单会话顺序批跑 `commands: [...]`**：最多 20 条短命令共用一次 PowerShell 启动（UTF-8 BOM 安全执行、保留状态顺序、默认遇错即停并列出 `not_executed`），策略引擎对批量命令逐条最严审查（`deny > approve > allow`），零绕过可能。
- 全量单元测试扩充至 **45 / 45 passed**，并拆分单测中的合成假密钥字面量避免 GitHub Secret Scanning 误报。

---

## v0.4.2 (2026-12-10)

### 新增与改进：后台任务历史有界保留与清理工具
- **合并 PR #3（感谢 `@dayDReam-10`）**：
  - 后台任务（`job_start`）结束并读完日志后，自动仅保留最近完成的 **100 个**任务并按完成时间淘汰更早记录；运行中任务不受上限限制，彻底避免长期运行下内存与 `job_list` 无限膨胀；
  - 修复极短命后台任务在 `self._jobs` 注册前 `_drain` 线程已结束导致的记录竞态；
  - 新增第 31 项内置工具 **`job_cleanup`**（归类于 `shell_lifecycle`，四档策略均放行）：支持按 `job_id` 清理单个已完成任务，或省略/传空 `job_id` 一次性清理全部已完成任务（运行中与尚未排干日志的任务拒绝误删）；
  - 补充 `job_cleanup` 空字符串参数归一化兜底与对应测试，全量单元测试扩充至 **39 / 39 passed**。

---

## v0.4.1 (2026-12-09)

### 新增：真·双向实时对讲、硬刹车急停与防沉默催促
- **新增免审对讲工具 `console_say`**（内置工具扩充至 30 项）：AI 可随时在本地桌面控制台以 Gemini 气泡形式直接向用户说话、答疑、确认细节或响应插话，无需等到网页端整轮循环结束。
- **必回对话闸门（Reply-Gate）**：控制台默认以「必回对话」模式发消息；下次 AI 尝试调用业务执行工具时先暂缓一次，强制其先用 `console_say` 正面回应用户后自动解锁放行（仍保留「静默附带」非阻断模式可选）。
- **硬刹车急停（Pause-Gate）**：支持在控制台顶栏/底部一键「暂停 AI / 恢复执行」，并自动识别“停下来/暂停/别做了/stop”等叫停意图立即锁定全部执行类工具（文件/命令/Python/GUI/浏览器），迫使网页端 AI 立刻停手并在控制台与网页主框开口回应，直至用户手动点击恢复。
- **4 步防沉默提醒（Nudge）**：AI 连续静默执行 4 次业务工具未汇报或说话时，自动在返回中附带 1 行轻量提醒，引导其主动同步进展。
- **速度与省轮次优化**：
  - 普通「必回对话」遇到超大 `file_write`/`file_patch`（≥ 2000 字符）时先放行落盘，在紧接着的下一步再触发回复闸门，避免打断长文本生成重算；
  - `file_read` 正式支持 `paths: [...]` 单次批量读取最多 20 个文件（逐条严格过禁区校验）；
  - 精简 30 项工具 JSON Schema 体积并在默认协议中强约束“大文件用 `run_python` 原地处理、少往返”。
- **控制台体验与青色四芒星视觉精修**：
  - 右侧升级为上旧下新的 Gemini 风格双向聊天气泡流 + 顶部急刹车横幅与一键恢复按钮；
  - 左侧任务记录支持悬停单条 `×` 删除与一键「清空已完成」；
  - 全站升级暗/亮主题透明轨道纤细滚动条（彻底告别原生白条）；
  - 「网页端 Gemini 全局协作指令」改为可直接编辑、保存并实时注入 MCP `initialize.instructions`（支持一键恢复默认）；
  - 全套换装超采样**青色四芒星**图标（`/favicon.ico` + `/ui/icon.png` + Web Manifest + 控制台品牌标 + AI 气泡星 + OAuth 页 + 四态系统托盘图标）；
  - 修复托盘点击「退出 WinMCP Guard」时因 `pystray` 回调与 SSE 长连接互等导致的进程滞留问题，并补齐 `Stop-WinMCPGuard.ps1` 对 `cloudflared-config.local.yml` 的清理；
  - 全量单元测试扩充至 **31 / 31 passed**。

---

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
