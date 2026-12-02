# DeskPilot 研发进展台账与施工交接手册（供新开「架构师对话」与「施工对话」直接接力）

> [!IMPORTANT]
> **双对话协同研发与文档目录铁律（新开对话 / 切换模型必读，详规见 [`docs/WORKFLOW.md`](../docs/WORKFLOW.md) 与根目录 [`AGENTS.md`](../AGENTS.md)）**：
> 1. **严禁在 C 盘生成项目文档**：所有计划书、交接手册与架构文档必须落在仓库 `E:\deskpilot\` 内——计划类一律放入 **`plan/`**（如 `plan/v2_expert_system_plan.md`），交接类一律放入 **`交接/`**（本文件），架构与工作流规范放 **`docs/`**，并随项目推进持续保持同步。
> 2. **架构师对话（Read-Only Principal Architect, Algorithm Analyst & QA Gatekeeper）**：
>    - **严格只读代码**：**绝不直接创建或修改代码/脚本/配置文件（`.cpp` / `.h` / `.py` / `.ps1` / `.toml` / `.cmd`）**；负责只读审查源码/日志/测试、设计五层通用架构与算法、输出可直接复制给施工对话执行的提示词、独立门禁与真机遥测复核，并负责同步维护仓库内 `.md` 项目文档。
> 3. **施工对话（Implementation Engineer）**：
>    - **严格按五层架构施工与汇报**：所有改动说明必须明确归属至 **桌面表现层 / 第 0 层（`Gateway & ASR & IPC`）/ 第 1 层（`Observer`）/ 第 2 层（`Planner & Scheduler`）/ 第 3 层（`Executor`）/ 第 4 层（`Verifier & Guardrails`）**；每次改完必须顺序跑通 `main --check` 与相关门禁并报告量化指标。
> 4. **联合复核 + 真机诊断遥测联动工作流**：
>    - 施工对话完成提交后，用户可直接通过手机飞书或本地 Qt 客户端执行真机测试；架构师对话直接读取后端持续生成的全脱敏只读诊断镜像 [ui_state_snapshot.json](file:///E:/deskpilot/logs/ui_state_snapshot.json) 与 [ui_events.jsonl](file:///E:/deskpilot/logs/ui_events.jsonl)（配合 `outputs/captures/` 与进程核查），一次性完成代码审查与真机验证。
> 5. **阶段完工文档同步与 Git 版本铁律**：
>    - **每完成一个完整阶段并验收通过后，必须同步更新 `plan/`、`交接/IMPLEMENTATION_PLAYBOOK.md`、`docs/ARCHITECTURE.md`、`docs/WORKFLOW.md` 与 `README.md`（严守 Gate 4 词条保护）**；
>    - 新功能统一在特性分支（`feat/*` / `fix/*`）开发，通过全量门禁、架构师复核与真机验证后再 `--no-ff` 合并回 `main`、打里程碑 Tag 并推送至 `git@github.com:12YYY-DD/deskpilot.git`（推送前必查 `git ls-files` 确保 0 密钥、0 构建产物）。
> 6. **全局共同红线**：
>    - **后端零显存常驻（`0 MB` GPU VRAM）**：后端第 0-4 层严禁引入 PyTorch/CUDA，原生截屏默认零显存 GDI，确保 RTX 4060 Laptop 8GB 显存 100% 留给游戏；前端为独立解耦的原生 C++20 Qt 6.9.3 Widgets 客户端 `DeskPilot.exe`；
>    - **零密钥泄露**：严禁读取打印或暴露私有 `E:\deskpilot\config.toml` 中的 `app_id`、`app_secret`、`api_key`、`owner_open_id`；
>    - **安全合规红线**：严禁削弱或绕过 `HUMAN_HANDOFF_GATE`（真凭据/扫码/手机确认/验证码/闭卷监考 0 点击停机）与 `RED_LIGHT`（发送/提交/删除/付款/高危命令红框审批卡 + `verify_before_commit_async`）；
>    - **泛化去钩子原则**：每次暴露出的真机问题必须提炼为通用机制解决一类问题，严禁堆砌一次性硬编码补丁。

---

## 一、宿主机环境常量与五条底层避坑铁律

### 1. 已实测锁定的工具链与仓库常量
- **项目工作区根目录**：`E:\deskpilot`
- **Git 远端仓库**：`git@github.com:12YYY-DD/deskpilot.git`（主分支 `main`，已发布标签 `v0.5.1-core`、`v0.6.0-desktop-app`、`v0.7.0-ipc-backend`、`v0.8.0-qt6-desktop`、`v0.8.1-live-steer`）
- **C++20 编译器（MinGW-w64 GCC 13.1）**：`D:\QT\Tools\mingw1310_64\bin\g++.exe`
- **Qt 6.9.3 工具链（Widgets/WebSockets/Svg + windeployqt）**：`D:\QT\6.9.3\mingw_64`
- **CMake**：`D:\QT\Tools\CMake_64\bin\cmake.exe`
- **Ninja 构建器**：`D:\QT\Tools\Ninja\ninja.exe`
- **Python 3.12 独立环境**：`E:\Anaconda\Anaconda3\envs\deskpilot\python.exe`（无黑框入口 `pythonw.exe`）
- **本机 ChatGPT Windows 桌面端**：MSIX 包 `OpenAI.Codex_2p2nqsd0c76g0!App`（进程 `ChatGPT.exe`）

### 2. 五条必守底层避坑铁律
1. **MinGW 编译 `deskcore.dll` 静态链接运行时**：
   - `native/CMakeLists.txt` 保持 `-static-libgcc -static-libstdc++ -Wl,-Bstatic -lwinpthread -Wl,-Bdynamic`，导出纯 `extern "C" __declspec(dllexport)` C-ABI，确保 **0 外部 MinGW DLL 依赖**。
2. **独显直连（MUX）零显存截屏与弹窗可见性保护**：
   - `deskcore_init()` 不预分配 D3D11/DXGI；`dxgi_capture.cpp` 默认走零显存 `GDI BitBlt(SRCCOPY | CAPTUREBLT)` -> `PrintWindow`，**禁止在底层 `deskcore_capture_screen` 全局因 Z-Order 重叠自动切 `PrintWindow`**（否则会隐藏右键菜单、下拉框与 `#32770` 另存为弹窗并破坏 Qt 毛玻璃）；指定窗口防遮挡截屏由第 2 层短片 `DesktopSeatLock` 置顶后再抓图保证。
3. **无孤儿进程与无黑框子进程铁律**：
   - 任何从无控制台进程调用的外部命令（如 `nvidia-smi`、PowerShell）必须携带 `CREATE_NO_WINDOW`；
   - Qt 托管后端必须绑定 Win32 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）并传 `--parent-pid`，`MainWindow::closeEvent` 必须先 `hide()` 再刷出 `service_stop` 并显式调用 `qApp->quit()`（因 `setQuitOnLastWindowClosed(false)`）。
4. **PowerShell 5.1 与中文编码规范**：
   - 宿主机默认 Shell 为 PowerShell 5.1（严禁在 `.ps1` 中使用 `&&`，串联请用 `; if ($LASTEXITCODE -eq 0) { ... }`）；
   - 调用 Python 请直接运行 `E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E ...`；
   - 子进程调用 `powershell.exe` 捕获 UTF-8 输出时前置 `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8; `。
5. **`README.md` 门禁词条保护**：
   - `tests/test_phase4_blackboard_pipeline.py` Gate 4 会校验 `README.md` 包含以下词条：`im:message.p2p_msg:readonly`、`im.message.receive_v1`、`card.action.trigger`、`Start-DeskPilot.cmd`、`Run-Host-Check.cmd`、`Register-AutoStart.ps1`、`owner_open_id`、`从不`、`0 MB`。

---

## 二、当前真实工程目录结构与 `deskcore.dll` C-ABI 契约

### 1. 目录结构（截至 `v0.8.1-live-steer` / 提交 `f7810de`）
```text
E:\deskpilot\
├── .gitignore                        # 严格忽略 config.toml、outputs/、jobs/、logs/、desktop_qt/build/、dist_qt/、deskpilot/_bin/、模型缓存
├── AGENTS.md                         # 仓库根目录自动发现入口：切换模型/新开对话自动继承工作流铁律
├── README.md                         # 快速上手、原生 Qt6 客户端、飞书开通 5 步清单、防锁屏、开机自启与日常命令
├── config.example.toml               # 脱敏配置模板（含 [agent].default_agent 与三档 DeepSeek 模型）
├── Start-DeskPilot.cmd               # 命令行快速启动入口（排障/纯终端模式保留）
├── Run-Host-Check.cmd                # 宿主机真实桌面一键硬件自检
├── plan\                             # 所有阶段计划、演进路线图与待评审方案（持续更新，绝不写 C 盘）
│   └── v2_expert_system_plan.md      # DeskPilot v2.0 电子设备专家系统演进计划（Phase 8A / 8B / 9）
├── 交接\                             # 所有阶段交接文档与进展台账（每完整阶段同步更新，绝不写 C 盘）
│   └── IMPLEMENTATION_PLAYBOOK.md    # 本文件：双对话交接、里程碑台账、全量 43 项门禁与 Backlog
├── docs\
│   ├── WORKFLOW.md                   # 项目协同工作流、目录治理铁律（禁写 C 盘）与红线规范
│   └── ARCHITECTURE.md               # v5 前后端 C/S 解耦与五层架构全景（含 Phase 7A/7B/7C 全部机制）
├── scripts\
│   ├── Build-Native.ps1              # CMake + Ninja + MinGW 一键编译 -> deskpilot\_bin\deskcore.dll
│   ├── Build-DesktopQt.ps1           # CMake + Ninja + Qt 6.9.3 + windeployqt 一键编译部署 -> dist_qt\DeskPilot.exe
│   ├── Install-DesktopShortcut.ps1   # 一键安装桌面（及可选开始菜单）DeskPilot.lnk -> dist_qt\DeskPilot.exe
│   └── Register-AutoStart.ps1        # Windows Task Scheduler 登录自启（默认 DesktopClient -> DeskPilot.exe --start-minimized）
├── desktop_qt\                       # 桌面表现层：原生 C++20 Qt 6.9.3 Widgets 浅色毛玻璃客户端源码
│   ├── CMakeLists.txt
│   ├── resources\
│   │   ├── resources.qrc             # 嵌入式图标与默认 QSS 资源
│   │   ├── styles\light_glass.qss    # 外置可热改浅色毛玻璃 QSS 皮肤（含自适应 WinTrayBtn）
│   │   └── icons\*.svg               # 9 枚矢量图标（logo、tray、agent、send、status 等）
│   └── src\
│       ├── main.cpp                  # 单实例 QLocalServer、--start-minimized、--smoke-test、aboutToQuit 兜底
│       ├── core\
│       │   ├── IpcProtocol.h         # 协议 v1 强类型 DTO
│       │   ├── IpcClient.{h,cpp}     # Qt6WebSockets 鉴权、指数退避重连与异步指令回调
│       │   └── DaemonManager.{h,cpp} # CREATE_NO_WINDOW 静默托管 + Win32 Job Object + --parent-pid 零孤儿管理
│       ├── viewmodels\
│       │   ├── AppController.{h,cpp} # Mediator 协调器、approval_cleared 即时清横幅、刷帧停机
│       │   └── ChatMessageModel.{h,cpp} # QAbstractListModel 飞书双向消息数据模型
│       └── ui\
│           ├── WinBackdrop.{h,cpp}   # Win11 DWM Acrylic/Mica 浅色毛玻璃与阴影圆角适配
│           ├── ChatBubbleDelegate.{h,cpp} # 自定义消息气泡绘制委托
│           └── MainWindow.{h,cpp}    # 无边框标题栏、独立「后台托盘」按钮、点 × 瞬隐真退出、审批条、智能体切换与遥测面板
├── native\                           # 第 1 & 3 层：C++20 原生引擎 (deskcore.dll, ~1053.5 KB)
│   ├── CMakeLists.txt
│   ├── include\deskcore_api.h        # extern "C" C-ABI 导出声明（含 deskcore_get_volume）
│   └── src\
│       ├── deskcore_api.cpp          # 生命周期、COM 初始化（零启动期 DXGI 分配）与统一内存释放
│       ├── dxgi_capture.cpp          # 默认零显存 GDI BitBlt -> PrintWindow（可选 DXGI 过滤独显）、SIMD MAD、SoM、WIC
│       ├── uia_snapshot.cpp          # IUIAutomationCacheRequest 单缓存抓树 + ModalSlot + IoU 合并 + 遮挡裁剪
│       ├── win32_input.cpp           # SendInput(0x41475901) + CoreAudio get/set_volume + 文本/图片/CF_HDROP 原子粘贴
│       └── takeover_hook.cpp         # 独立消息泵 WH_MOUSE_LL / WH_KEYBOARD_LL 真人碰键鼠 <0.1ms 让权
├── deskpilot\                        # 第 0 / 2 / 3 / 4 层：Python 3.12 异步编排后端（0 MB GPU VRAM）
│   ├── main.py                       # DeskPilotApp、三域分发、Live Steering、定向置顶截屏、--parent-pid 看门狗、daemon.pid 单实例
│   ├── config.py                     # 配置校验、AgentConfig、update_default_agent / update_deepseek_models 安全定点回写
│   ├── telemetry.py                  # 横切只读观测总线 RuntimeEventBus（环形缓冲 500 条 + 敏感凭据脱敏）与用量统计
│   ├── ipc_server.py                 # 本机 127.0.0.1 WebSocket IPC 门面（并发分发 + 0.25s 有界停机 + DiagnosticMirror）
│   ├── core_bridge.py                # ctypes 绑定 deskcore.dll
│   ├── gateway_feishu.py             # 第 0 层：飞书长连接、cancel_pending_approvals、approval_cleared 事件与本地审批唤醒
│   ├── asr_local.py                  # 第 0 层：faster-whisper CPU INT8 离线语音转写
│   ├── llm_deepseek.py               # 第 2 层：DeepSeek-V4/V4.1 单步原生多模态、输入覆盖铁律与 Control/Payload 拆分提示
│   ├── scheduler.py                  # 第 2 层：IntentSplitter、EventContextPool、ConversationHistory（含 screenshot_path）、superseded 状态
│   ├── domain_executors.py           # 第 3 层：SystemDomainExecutor（双预算重试 + superseded 静默）与 WebEdgeExecutor（事前定仓）
│   ├── stage_runner.py               # 第 2 & 3 & 4 层：clear_input、replace=True 清空覆盖、免密点击、过渡态等待、deskpilot 别名
│   ├── blackboard.py                 # 第 2 & 4 层：教务复杂任务五阶段流水线与默认智能体委派路由
│   ├── guardrails.py                 # 第 4 层：HARD/ACCOUNT_SWITCH/CREDENTIAL 分层门禁、find_passwordless_entry_button、detect_transition_loading
│   ├── assets\deskpilot.ico          # 多尺寸应用图标
│   ├── ui\                           # 兼容层：旧 Tkinter 入口与共享 balance.py（DeepSeek `/user/balance` 查询）
│   └── adapters\
│       ├── app_launcher.py           # 软件域三级调动 + 三层路径免密进入 + 冷启动 0.60s 复检 + 小窗到主窗句柄交接
│       ├── antigravity_ctl.py        # Antigravity 进程识窗、Playground 无项目新会话与专属产出目录绑定
│       ├── chatgpt_desktop.py        # 本机 ChatGPT Windows 桌面端（ChatGPT.exe）原生 UIA/剪贴板委派适配器
│       ├── chatgpt_web.py            # Edge 独立新窗 ChatGPT 网页兜底适配器
│       └── im_messenger.py           # 微信/QQ/飞书声明式 Profile、免密后小窗防抢跑句柄交接、草稿双清与防错发
├── outputs\                          # 专属运行期与产出归档根目录（.gitignore 忽略）
├── logs\                             # 运行期只读脱敏诊断镜像（ui_state_snapshot.json / ui_events.jsonl / daemon.pid，.gitignore 忽略）
└── tests\                            # 43 项全自动门禁套件
    ├── test_phase1_native.py            # 8 项原生引擎门禁
    ├── test_phase2_gateway_asr.py       # 5 项飞书网关与 CPU ASR 门禁
    ├── test_phase3_scheduler_guards.py  # 5 项并发锁、红绿灯、免密/风控双断言、高危 Shell 14/14 矩阵与三域拆分门禁
    ├── test_phase4_blackboard_pipeline.py # 5 项黑板全链路、合规停机、Phase 5/5.1 与 DesktopClient AutoStart XML 门禁
    ├── test_phase6_desktop_ui.py        # 6 项事件总线脱敏、余额降级、模型回写与本地直发门禁
    ├── test_phase7a_ipc_agent.py        # 5 项零闪框 nvidia-smi、AgentConfig、路由防误判、ChatGPT 桌面端与 IPC 鉴权镜像门禁
    ├── test_phase7b_qt_client.py        # 3 项 Qt6 部署/快捷方式、DeskPilot.exe 实测 IPC 冒烟+0 孤儿+看门狗、Git 卫生与 0 VRAM 门禁
    └── test_phase7c_general_steer.py    # 6 项免密/凭据分层、clear_input/replace、Control/Payload、置顶截屏、Live Steering 与小窗句柄交接门禁
```

### 2. `deskcore_api.h` 当前导出接口概览
- `deskcore_init` / `deskcore_shutdown` / `deskcore_free_buffer`
- `deskcore_capture_screen` / `deskcore_wait_frame_settled` / `deskcore_uia_snapshot`
- `deskcore_list_windows` / `deskcore_focus_window`
- `deskcore_input_action`（含 `click`, `double_click`, `right_click`, `move`, `drag`, `scroll`, `key`, `hotkey`, `set_volume`）
- `deskcore_get_volume`（读取默认音频端点音量 0-100 与静音标志，无端点返回 `-7`）
- `deskcore_paste_text_atomic` / `deskcore_paste_image_atomic` / `deskcore_paste_files_atomic`（Win32 `CF_HDROP`）
- `deskcore_is_human_takeover` / `deskcore_reset_human_takeover`

---

## 三、已完成里程碑台账（截至 2026-12-02，`v0.8.1-live-steer` / `f7810de`，43/43 门禁全绿）

1. **Phase 1-4 基础闭环**：C++20 `deskcore.dll`、飞书长连接与 CPU INT8 ASR、双轨调度锁与红绿灯护栏、学习通多页作业采集 + Antigravity 求解回填黑板流全部跑通并通过真机验证。
2. **Phase 5 & 5.1 去钩子减法重构 + 零显存 C++ 重构（`v0.5.1-core` / `74af65e`）**：单次 RPC 原生多模态看图 + 10x10 网格 + MAD 帧差告警、64 位非破坏性焦点检查、`deskcore_get_volume` + `ConversationHistory(8)`、`WebEdgeExecutor` 事前定仓、`deskcore.dll` 默认 GDI 零显存截屏（`0 MB` VRAM）。
3. **Phase 6 观测总线与桌面控制中心初版（`v0.6.0-desktop-app` / `a82f0fd`）**：落地 `RuntimeEventBus`、DeepSeek 余额与模型热切、`DeskPilot.lnk` 快捷方式及 Git 工程化固化。
4. **Phase 7A C/S 本机 IPC 后端 + 智能体切换 + 零闪黑框（`v0.7.0-ipc-backend` / `f9e512d`）**：
   - `_query_process_vram_mb()` 加入 `CREATE_NO_WINDOW` 彻底根治 `nvidia-smi` 每 8 秒闪黑框；
   - 新增 `LocalIpcServer`（`127.0.0.1` WebSocket 协议 `v1` + 并发分发 + 脱敏只读诊断镜像 `logs/ui_state_snapshot.json` 与 `ui_events.jsonl`）；
   - 新增 `[agent].default_agent`、`ChatGPTDesktopController`（本机 `ChatGPT.exe`），统一双智能体路由优先级并收紧 `_should_target_deskpilot_repo()` 消除文件名误判；`tests/test_phase7a_ipc_agent.py` 5/5 PASS。
5. **Phase 7B 原生 C++20 Qt 6.9.3 浅色毛玻璃客户端（`v0.8.0-qt6-desktop` / `3eaf317`）**：
   - 构建独立 C++20 Qt 6.9.3 Widgets 客户端 `desktop_qt/` -> `dist_qt/DeskPilot.exe`（Win11 DWM Acrylic/Mica 浅色毛玻璃 + 外置 `light_glass.qss` + 9 枚 SVG 图标），切换 `DeskPilot.lnk` 指向 `dist_qt\DeskPilot.exe`；`tests/test_phase7b_qt_client.py` 3/3 PASS。
6. **Phase 7C 泛化免密进入、窗口句柄交接、实时改单、零孤儿退出与 Qt6 开机自启（`v0.8.1-live-steer` / `f7810de`）**：
   - **免密与风控分层 + 过渡窗句柄交接**：`guardrails.py` 拆分 `HARD_HANDOFF` / `CREDENTIAL_EDIT` / `ACCOUNT_SWITCH_ONLY` 与 `detect_transition_loading`；`IMMessenger` / `AppLauncher` / `StageRunner` 实现点击免密入口后释放坐席锁轮询等待新主窗句柄交接，并修复小窗昵称 `Text` 抢跑缺陷；
   - **幂等覆盖、Control/Payload 分离与 Live Steering**：新增 `clear_input` / `paste_text(replace=True)`、IM 草稿双清与 `0.25s` 缩略图渲染等待、`cancel_pending_approvals` + `approval_cleared` 跨端收起审批条、`ConversationHistory` 统一记录 `screenshot_path` 及置顶无遮挡定向截屏；
   - **零孤儿退出与开机自启升级**：`DaemonManager` 绑定 Win32 Job Object + `--parent-pid` 看门狗 + `daemon.pid`/`psutil` 清理孤儿、`MainWindow::closeEvent` 瞬隐真退出 + 自适应 `WinTrayBtn`「后台托盘」、`ipc_server.stop()` `0.25s` 有界停机、`Register-AutoStart.ps1` 升级为默认 `DesktopClient`（`dist_qt\DeskPilot.exe --start-minimized`）并已在宿主机刷新 `DeskPilot-Agent` 计划任务；
   - **真机实测验证**：飞书一句指令 28 秒闭环完成微信免密进主窗、DeskPilot 无遮挡置顶截屏、纯图审批与 `Alt+S` 发图回执，退出后 0 残留进程、`0 MB` GPU VRAM；`tests/test_phase7c_general_steer.py` **6/6 PASS**，全量 **43/43 门禁绿灯**。

---

## 四、当前在研规划与后续 Backlog

1. **近期收尾（Step 0）**：修复 Win11 深色系统主题下托盘右键 `QMenu` 黑底蓝字（`Fusion` 样式 + 浅色 `QPalette`）并推送本次文档规范升级至 `origin/main`。
2. **下一大阶段主线（详见 [`plan/v2_expert_system_plan.md`](../plan/v2_expert_system_plan.md)）**：
   - **Phase 8A**：推倒旧规则状态机，构建「控制物件体系（`deskpilot/devices/`）+ 通用多模态 Tool-Calling Harness（`deskpilot/harness/`）」；
   - **Phase 8B**：上线「自我体系（`memory/skills/*.md` 经验库反思 + `outputs/trajectories/` 脱敏轨迹与 DPO 纠偏对录制）」；
   - **Phase 9**：基于自有个人轨迹微调开源 7B 视觉小模型（路线 C），并可扩展多设备控制物件。

---

## 五、全量 43 项门禁一键验收命令（PowerShell 5.1）

```powershell
$py = "E:\Anaconda\Anaconda3\envs\deskpilot\python.exe"
& $py -X utf8 -B -s -E -m deskpilot.main --check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase1_native.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase2_gateway_asr.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase3_scheduler_guards.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase4_blackboard_pipeline.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase6_desktop_ui.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase7a_ipc_agent.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase7b_qt_client.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase7c_general_steer.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
```
