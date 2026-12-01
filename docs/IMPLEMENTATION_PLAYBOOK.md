# DeskPilot 研发进展台账与施工交接手册（供新开「架构师对话」与「施工对话」直接接力）

> [!IMPORTANT]
> **双对话协同研发顶层契约（新开对话必读）**：
> 1. **架构师对话（Read-Only Principal Architect, Algorithm Analyst & QA Gatekeeper）**：
>    - **严格只读角色**：**绝不直接创建或修改工作区代码文件（`.cpp` / `.h` / `.py` / `.ps1` / `.toml` / `.cmd`）**（除非用户明确要求更新 `.md` 文档）；只负责只读审查源码/日志/测试、设计五层通用架构与算法、解答原理问题、输出可直接复制给施工对话执行的完整提示词，并在施工完成后做独立只读代码审查与自检核验。
> 2. **施工对话（Implementation Engineer）**：
>    - **严格按五层架构施工与汇报**：所有改动说明必须明确归属至 **桌面表现层 / 第 0 层（`Gateway & ASR`）/ 第 1 层（`Observer`）/ 第 2 层（`Planner & Scheduler`）/ 第 3 层（`Executor`）/ 第 4 层（`Verifier & Guardrails`）**；每次改完必须顺序跑通 `main --check` 与全量门禁并报告量化指标。
> 3. **阶段完工文档同步与 Git 版本铁律**：
>    - **每完成一个完整阶段并验收通过后，必须同步更新 `docs/ARCHITECTURE.md`、`docs/IMPLEMENTATION_PLAYBOOK.md` 与 `README.md`（严守 Gate 4 词条保护）**，再提交入库；
>    - 新功能统一在特性分支（`feat/*` / `fix/*`）开发，通过全量门禁与架构师复核后再 `--no-ff` 合并回 `main`、打里程碑 Tag 并推送至 `git@github.com:12YYY-DD/deskpilot.git`（推送前必查 `git ls-files` 确保 0 密钥文件）。
> 4. **全局共同红线**：
>    - **零显存常驻（`0 MB` GPU VRAM）**：严禁引入 PyTorch/CUDA 或 GPU 硬件渲染 UI 框架，原生截屏默认零显存 GDI，确保 RTX 4060 Laptop 8GB 显存 100% 留给游戏；
>    - **零密钥泄露**：严禁读取打印或暴露私有 `E:\deskpilot\config.toml` 中的 `app_id`、`app_secret`、`api_key`、`owner_open_id`；
>    - **安全合规红线**：严禁削弱或绕过 `HUMAN_HANDOFF_GATE`（登录/扫码/验证码/闭卷监考 0 点击停机）与 `RED_LIGHT`（发送/提交/删除/付款/高危命令红框审批卡 + `verify_before_commit_async`）；
>    - **去钩子通用化原则**：严禁针对单一网站或单一功能堆砌硬编码业务钩子，坚持以底层通用原语和视觉/记忆闭环解决常规操作。

---

## 一、宿主机环境常量与四条底层避坑铁律

### 1. 已实测锁定的工具链与仓库常量
- **项目工作区根目录**：`E:\deskpilot`
- **Git 远端仓库**：`git@github.com:12YYY-DD/deskpilot.git`（主分支 `main`，已发布标签 `v0.5.1-core`、`v0.6.0-desktop-app`）
- **C++20 编译器（MinGW-w64 GCC 13.1）**：`D:\QT\Tools\mingw1310_64\bin\g++.exe`
- **CMake**：`D:\QT\Tools\CMake_64\bin\cmake.exe`
- **Ninja 构建器**：`D:\QT\Tools\Ninja\ninja.exe`
- **Python 3.12 独立环境**：`E:\Anaconda\Anaconda3\envs\deskpilot\python.exe`（无黑框界面入口 `pythonw.exe`）

### 2. 四条必守底层避坑铁律
1. **MinGW 编译 `deskcore.dll` 静态链接运行时**：
   - `CMakeLists.txt` 保持 `-static-libgcc -static-libstdc++ -Wl,-Bstatic -lwinpthread -Wl,-Bdynamic`，导出纯 `extern "C" __declspec(dllexport)` C-ABI，确保 Python `ctypes` 加载时 **0 外部 MinGW DLL 依赖**。
2. **独显直连（MUX）零显存截屏与沙箱兜底**：
   - `deskcore_init()` 不预分配 D3D11/DXGI；`dxgi_capture.cpp` 默认优先走零显存的 `GDI BitBlt(SRCCOPY | CAPTUREBLT)` -> `PrintWindow(PW_RENDERFULLCONTENT)` 级联路径（宿主机与 `exebox` 沙箱 100% 通用，独显直连下严格 `0 MB` VRAM）；仅当显式设置 `DESKCORE_CAPTURE_BACKEND=dxgi` 时启用 DXGI，且默认跳过独立显卡（`VendorId == 0x10DE || DedicatedVideoMemory > 1GB`，除非显式设置 `DESKCORE_ALLOW_DGPU_DXGI=1`）。
3. **PowerShell 5.1 与中文编码规范**：
   - 宿主机默认 Shell 为 PowerShell 5.1（不支持 `&&`，串联请用 `; if ($LASTEXITCODE -eq 0) { ... }`）；
   - 调用 Python 请直接运行 `E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E ...`；
   - 子进程调用 `powershell.exe` 捕获 UTF-8 输出时，必须前置 `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8; ` 防止中文 Windows `CP936` 产生 `\ufffd` 乱码。
4. **`README.md` 门禁词条保护**：
   - `tests/test_phase4_blackboard_pipeline.py` Gate 4 会校验 `README.md` 包含以下关键配置词条：`im:message.p2p_msg:readonly`、`im.message.receive_v1`、`card.action.trigger`、`Start-DeskPilot.cmd`、`Run-Host-Check.cmd`、`Register-AutoStart.ps1`、`owner_open_id`、`从不`、`0 MB`，更新文档时务必保留。

---

## 二、当前真实工程目录结构与 `deskcore.dll` C-ABI 契约

### 1. 目录结构（截至 `v0.6.0-desktop-app` / 提交 `a82f0fd`）
```text
E:\deskpilot\
├── .gitignore                        # 严格忽略 config.toml、outputs/、jobs/、logs/、build/、deskpilot/_bin/、模型缓存
├── README.md                         # 快速上手、桌面控制中心、飞书开通 5 步清单、防锁屏设置、日常命令
├── config.example.toml               # 脱敏配置模板（默认 deepseek-v4-pro / deepseek-flash）
├── Start-DeskPilot.cmd               # 命令行快速启动入口（保留作排障/终端启动）
├── Run-Host-Check.cmd                # 宿主机真实桌面一键硬件自检
├── docs\
│   ├── ARCHITECTURE.md               # v4 五层架构全景、Phase 5/5.1 去钩子重构与 Phase 6 桌面控制台设计
│   └── IMPLEMENTATION_PLAYBOOK.md    # 本文件：双对话协作契约、已完成台账与后续待排期候选清单
├── scripts\
│   ├── Build-Native.ps1              # CMake + Ninja + MinGW 一键编译 -> deskpilot\_bin\deskcore.dll
│   ├── Install-DesktopShortcut.ps1   # 一键安装桌面（及可选开始菜单）DeskPilot.lnk 零黑框快捷方式
│   └── Register-AutoStart.ps1        # Windows Task Scheduler 登录时最高权限自启脚本
├── native\                           # 第 1 & 3 层：C++20 原生引擎 (deskcore.dll, ~1053.5 KB)
│   ├── CMakeLists.txt
│   ├── include\deskcore_api.h        # extern "C" C-ABI 导出声明（含 deskcore_get_volume）
│   └── src\
│       ├── deskcore_api.cpp          # 生命周期、COM 初始化（零启动期 DXGI 分配）与统一内存释放
│       ├── dxgi_capture.cpp          # 默认零显存 GDI BitBlt -> PrintWindow（可选 DXGI 过滤独显）、SIMD MAD、SoM、WIC
│       ├── uia_snapshot.cpp          # IUIAutomationCacheRequest 单缓存抓树 + ModalSlot + IoU 合并 + 遮挡裁剪
│       ├── win32_input.cpp           # SendInput(0x41475901) + CoreAudio get/set_volume + 文本/图片/CF_HDROP 原子粘贴
│       └── takeover_hook.cpp         # 独立消息泵 WH_MOUSE_LL / WH_KEYBOARD_LL 真人碰键鼠 <0.1ms 让权
├── deskpilot\                        # 桌面表现层 + 第 0 / 2 / 3 / 4 层：Python 3.12 异步编排层
│   ├── main.py                       # DeskPilotApp 守护进程、三域任务分发与 submit_local_command 本地直发
│   ├── config.py                     # 配置校验、outputs/ 四分区路径解析与 update_deepseek_models 安全回写
│   ├── telemetry.py                  # 横切只读观测总线 RuntimeEventBus（环形缓冲 500 条 + 敏感凭据脱敏）与用量统计
│   ├── core_bridge.py                # ctypes 绑定 deskcore.dll（含 get_volume & before->after set_volume）
│   ├── gateway_feishu.py             # 第 0 层：飞书 WebSocket 长连接、图文文件收发、卡片回调与本地审批唤醒
│   ├── asr_local.py                  # 第 0 层：faster-whisper CPU INT8 离线语音转写（含中文桌面热词）
│   ├── llm_deepseek.py               # 第 2 层：DeepSeek-V4/V4.1 单步原生多模态、UIA 防截断与热切换模型
│   ├── scheduler.py                  # 第 2 层：IntentSplitter、EventContextPool、ConversationHistory、非破坏性焦点检查
│   ├── domain_executors.py           # 第 3 层：SystemDomainExecutor（双预算重试）与 WebEdgeExecutor（事前定仓+空仓清理）
│   ├── stage_runner.py               # 第 2 & 3 & 4 层：单步看图+10x10网格+MAD告警、正交双手(replace覆盖)、受控 shell
│   ├── blackboard.py                 # 第 2 & 4 层：教务复杂任务五阶段流水线、多页滚屏采集与 ChatGPT 轮次集成
│   ├── guardrails.py                 # 第 4 层：HUMAN_HANDOFF_GATE、RED_LIGHT 与 verify_before_commit_async
│   ├── assets\
│   │   └── deskpilot.ico             # 多尺寸（16/32/48/256 px）应用图标
│   ├── ui\                           # Phase 6 零显存桌面控制中心（纯 CPU GDI，0 MB VRAM）
│   │   ├── __init__.py
│   │   ├── __main__.py               # `pythonw.exe -X utf8 -B -s -E -m deskpilot.ui` 入口
│   │   ├── app.py                    # Tkinter/ttk 五区控制台、单实例互斥、后台 asyncio 线程、飞书消息同步与本地直发
│   │   ├── balance.py                # DeepSeek `/user/balance` 异步查询与非官方中转 404 优雅降级
│   │   ├── icon.py                   # Pillow 多尺寸 ICO 生成器
│   │   └── tray.py                   # 纯 Win32 ctypes 64 位句柄安全系统托盘（双击唤醒 / 复位接管 / 退出）
│   └── adapters\
│       ├── app_launcher.py           # 软件域三级应用调动状态机（任务栏 -> 托盘 -> 目录直拉 -> 开始菜单托底）
│       ├── antigravity_ctl.py        # Antigravity 进程识窗、Playground 无项目新会话与专属产出目录绑定
│       ├── chatgpt_web.py            # Edge 独立新窗 ChatGPT 网页隔离委派（红灯审批、上传核验、OLE 剪贴板复制）
│       └── im_messenger.py           # 微信/QQ/飞书声明式 Profile、文字/图片/文件拟稿与双重写标题核验
├── outputs\                          # 专属运行期与产出归档根目录（.gitignore 忽略）
│   ├── deliverables\                 # 黑板成品与网页下载事前定仓归档（web_<ts>_<task_id>/）
│   ├── antigravity_tasks\            # Antigravity 独立任务专属产出目录
│   ├── captures\                     # 桌面与窗口截图、飞书图片附件归档
│   └── _blackboard_runs\             # 黑板内部运行工作区
└── tests\                            # 29 项全自动门禁套件
    ├── test_phase1_native.py           # 8 项原生引擎门禁
    ├── test_phase2_gateway_asr.py      # 5 项飞书网关与 CPU ASR 门禁
    ├── test_phase3_scheduler_guards.py # 5 项并发锁、红绿灯、高危 Shell 14/14 矩阵与三域拆分门禁
    ├── test_phase4_blackboard_pipeline.py # 5 项黑板全链路、合规停机、Phase 5/5.1 与 ChatGPT Web 隔离门禁
    └── test_phase6_desktop_ui.py       # 6 项事件总线脱敏、余额降级、模型回写、本地直发、快捷方式与零显存 UI 门禁
```

### 2. `deskcore_api.h` 当前导出接口概览
- `deskcore_init` / `deskcore_shutdown` / `deskcore_free_buffer`
- `deskcore_capture_screen` / `deskcore_wait_frame_settled` / `deskcore_uia_snapshot`
- `deskcore_list_windows` / `deskcore_focus_window`
- `deskcore_input_action`（含 `click`, `double_click`, `right_click`, `move`, `drag`, `scroll`, `key`, `hotkey`, `set_volume`）
- `deskcore_get_volume`（读取默认音频端点音量 0–100 与静音标志，无端点返回 `-7`）
- `deskcore_paste_text_atomic` / `deskcore_paste_image_atomic` / `deskcore_paste_files_atomic`（Win32 `CF_HDROP`）
- `deskcore_is_human_takeover` / `deskcore_reset_human_takeover`

---

## 三、已完成里程碑台账（截至 2026-12-01，`v0.6.0-desktop-app` / `a82f0fd`，29/29 门禁全绿）

1. **Phase 1–4 基础闭环**：C++20 `deskcore.dll`、飞书长连接与 CPU INT8 ASR、双轨调度锁与红绿灯护栏、学习通多页作业采集 + Antigravity 求解回填黑板流全部跑通并通过真机验证。
2. **v2.5 顶层三域分类 + 三级应用调动 + `outputs/` 四分区**：实装 `SystemDomainExecutor`、`WebEdgeExecutor`、软件域三级调动（含微信 `tray_locked`）及 `Antigravity Playground` 无项目隔离。
3. **Phase 5 彻底「去钩子减法重构」**：
   - 彻底净删旧媒体播放器 2 倍裁剪与标题栏计数钩子；实装每步单次 RPC 原生看图（C++ SoM + 10×10 比例网格 + `frame_mad < 0.8` 告警）；
   - 新增 64 位非破坏性 `_inspect_active_surface`（保护右键菜单与 `#32770` 另存为窗）+ `surface_hwnd` 句柄隔离；
   - 新增 `deskcore_get_volume` 前后读数轨迹与 `ConversationHistory(max_turns=8)`，真机实测「音量+亮度调整 -> 调回来」一次性还原；
   - 正交化左手全鼠标坐标与右手受控 `shell`（`CAP_BG` + 第 4 层红绿灯 14/14 审批矩阵）。
4. **Phase 5.1 网页另存为事前定仓 + 独显直连零显存 C++ 重构 + 系统规划器重试**：
   - `WebEdgeExecutor` 事前预建 `outputs/deliverables/web_<ts>_<task_id>/` 并自动清理空仓，`paste_text` 支持 `replace=True`（`Ctrl+A` 覆盖），`format_uia_elements_for_prompt` 优先保护尾部 `Edit / Button / ComboBox`，真机验证 Edge 另存为直存专属目录零污染；
   - 第 1 层 `deskcore_api.cpp` / `dxgi_capture.cpp` 移除启动期 DXGI 预分配并默认走零显存 `GDI BitBlt -> PrintWindow`（可选 DXGI 过滤独显），重编 `deskcore.dll`（`1053.5 KB`），独显直连下实测 `0 MB` GPU VRAM；
   - `SystemDomainExecutor._plan_next_primitive` 升级为 `(512, 2048)` 双预算重试。
5. **ChatGPT 网页隔离委派原型（`v0.5.1-core` 基线内含）**：
   - 新增 `deskpilot/adapters/chatgpt_web.py` 并接线至 `llm_deepseek.py`、`scheduler.py`、`main.py`、`blackboard.py` 与 `test_phase4_blackboard_pipeline.py`（模拟单测通过，待后续真机专项加固）。
6. **Git 工程化固化与 Phase 6 零显存桌面控制中心（`v0.6.0-desktop-app` / `a82f0fd`）**：
   - 绑定远端 `git@github.com:12YYY-DD/deskpilot.git`，推送基线标签 `v0.5.1-core`（`74af65e`）与正式发布标签 `v0.6.0-desktop-app`（`a82f0fd`），全仓 `0` 密钥泄露；
   - 落地 `deskpilot/telemetry.py`、`deskpilot/ui/`（纯 CPU GDI `tkinter`/`ttk` 零显存控制台、DeepSeek `/user/balance` 余额查询与降级、三档模型热切换、`Win32TrayIcon` 托盘、单实例互斥、本地直发与内嵌审批）以及 `scripts/Install-DesktopShortcut.ps1` 生成桌面 `DeskPilot.lnk`；
   - 新增 `tests/test_phase6_desktop_ui.py`（6/6 PASS），全量 **29/29** 门禁绿灯、`0 MB` GPU 显存。

---

## 四、后续待排期候选优化（Backlog，均需新开特性分支施工）

以下 3 项为此前架构审查记录的待优化项（不影响当前 `v0.6.0` 主干稳定运行，后续按需择期排期）：

1. **`complex_job` 默认委派路由策略确认（第 2 层 `deskpilot/blackboard.py` L622）**：
   - 当前 `use_chatgpt = self.chatgpt is not None and delegate_worker_fn is None and delegate_mode == "auto"` 会把未显式传 `delegate_mode` 的 `complex_job` 默认路由至网页 ChatGPT；后续需按用户偏好明确「点名 Antigravity 走 Antigravity、点名 ChatGPT/GPT 走 ChatGPT」的显式规则。
2. **`Antigravity` 目标仓库关键词防误判（第 2 & 3 层 `deskpilot/main.py` L524–L526）**：
   - `targets_repo` 当前包含裸子串 `"deskpilot"`，若任务正文含 `deskpilot_caption.txt` 等文件名会误跳过 `Playground`；建议收紧为明确指向项目仓库的短语（如 `"deskpilot项目"`、`"deskpilot仓库"`、`"e:\\deskpilot"`、`"当前项目"`、`"这个仓库"`、`"本仓库"`）。
3. **`chatgpt_web.py` 宿主机真机专项加固（第 3 层 `deskpilot/adapters/chatgpt_web.py`）**：
   - 将 `_select_file()` 的 `50 * 0.05s` 文件框轮询移出 `DesktopSeatLock` 持锁块以严守 `< 1s` 短切片锁红线；
   - 将 `_picker()` 改为独立 `ctypes.WinDLL("user32")` 并显式声明 `GetWindow`/`GetClassNameW` 64 位句柄签名；
   - 放宽 `_top_level_url()` 对无害 query 参数（如 `?model=...`）的真机容错并做宿主机 Edge 实测。

---

## 五、全量 29 项门禁一键验收命令（PowerShell 5.1）

```powershell
$py = "E:\Anaconda\Anaconda3\envs\deskpilot\python.exe"
& $py -X utf8 -B -s -E -m deskpilot.main --check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase1_native.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase2_gateway_asr.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase3_scheduler_guards.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase4_blackboard_pipeline.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase6_desktop_ui.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
```
