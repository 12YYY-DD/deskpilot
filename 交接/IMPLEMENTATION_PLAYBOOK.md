# DeskPilot 研发进展台账与施工交接手册（供新开「架构师对话」与「施工对话」直接接力）

> [!IMPORTANT]
> **双对话协同研发与文档目录铁律（新开对话 / 切换模型必读，详规见 [`docs/WORKFLOW.md`](../docs/WORKFLOW.md) 与根目录 [`AGENTS.md`](../AGENTS.md)）**：
> 1. **严禁在 C 盘生成项目文档**：所有计划书、交接手册、架构文档与演进史必须落在仓库 `E:\deskpilot\` 内——计划类放 **`plan/`**，交接类放 **`交接/`**，架构与工作流规范放 **`docs/`**，版本演进过程录放根目录 **`CHANGELOG.md`**，并随项目推进持续保持同步。
> 2. **架构师对话（Read-Only Principal Architect, Algorithm Analyst & QA Gatekeeper）**：
>    - **严格只读代码**：**绝不直接创建或修改代码/脚本/配置文件（`.cpp` / `.h` / `.py` / `.ps1` / `.toml` / `.cmd`）**；负责只读审查源码/日志/测试、设计架构与算法、输出可直接复制给施工对话执行的提示词、独立门禁与真机遥测复核，并负责同步维护仓库内 `.md` 项目文档。
> 3. **施工对话（Implementation Engineer）**：
>    - **严格按架构分层施工与汇报**：改动说明归属至 **桌面表现层 / 第 0 层（`Gateway & ASR & IPC`）/ 第 1 层（`Observer`）/ 第 2 层（`Harness & Loop`）/ 第 3 层（`Devices & Executor`）/ 第 4 层（`Guardrails & Gates`）**；每次改完必跑 `main --check` 与门禁套件并报告量化指标。
> 4. **联合复核 + 四维真机诊断遥测联动工作流**：
>    - 施工对话提交后，用户通过手机飞书或本地 Qt 客户端真机验证；架构师直接读取全脱敏只读诊断镜像 [ui_state_snapshot.json](file:///E:/deskpilot/logs/ui_state_snapshot.json)、[ui_events.jsonl](file:///E:/deskpilot/logs/ui_events.jsonl) 与 v2.0 四维轨迹目录 `logs/v2_runs/<run_id>/`（含 `trace.jsonl`、`step_XX.jpg`、红十字落点图 `step_XX_click.jpg`、`summary.json`）完成闭环复核。
> 5. **阶段完工文档同步与 Git 版本铁律**：
>    - **每完成一个完整阶段并验收通过后，必须同步更新 `plan/`、`交接/IMPLEMENTATION_PLAYBOOK.md`、`docs/ARCHITECTURE.md`、`CHANGELOG.md` 与 `README.md`（严守 Gate 4 词条保护）**；
>    - 新功能统一在特性分支（`feat/*` / `fix/*`）开发，通过全量门禁、架构师复核与真机验证后再 `--no-ff` 合并回 `main`、打里程碑 Tag 并推送至 `git@github.com:12YYY-DD/deskpilot.git`（推送前必查 `git ls-files` 确保 0 密钥、0 构建产物）。
> 6. **无日志场景「证据先行 + 替身必然复现」铁律（详规见 `docs/WORKFLOW.md` 第三节）**：
>    - 遇到没有真机日志但可复现的潜在边界错误（如前台切窗/新弹窗漂移、虚报/漏交文件、畸形 JSON、批处理熔断等），严禁直接改生产代码；必须先逐行找源码证据（区分「已通过测试复现」与「读代码推测，尚未复现」），再用离线替身（模拟窗口/鼠标/模型）把偶发错误变成 100% 必然并纳入测试套件，先在旧代码上跑出红灯确认复现，再决定通用改法并转绿沉淀为永久回归用例。
> 7. **全局共同红线**：
>    - **后端零显存常驻（`0 MB` GPU VRAM）**：后端严禁引入 PyTorch/CUDA，原生截屏默认零显存 GDI，确保 RTX 4060 Laptop 8GB 显存 100% 留给游戏；
>    - **零密钥泄露**：严禁读取打印或暴露私有 `E:\deskpilot\config.toml` 中的 `app_id`、`app_secret`、`api_key`、`owner_open_id`；
>    - **安全合规红线**：默认 `strict` 模式下严禁削弱 `HUMAN_HANDOFF_GATE`（0 点击停机）与 `RED_LIGHT`（红框审批 + `verify_before_commit_async`）；`full_access` 模式下必须始终保持物理真人键鼠 `<0.1ms` 接管锁生效；
>    - **泛化去钩子原则**：每次真机暴露的问题必须提炼为通用机制解决一类问题，严禁堆砌一次性软件专属补丁。

---

## 一、宿主机环境常量与五条底层避坑铁律

### 1. 已实测锁定的工具链与仓库常量
- **项目工作区根目录**：`E:\deskpilot`
- **Git 远端仓库**：`git@github.com:12YYY-DD/deskpilot.git`（已发布标签 `v0.5.1-core`、`v0.6.0-desktop-app`、`v0.7.0-ipc-backend`、`v0.8.0-qt6-desktop`、`v0.8.1-live-steer`、`v2.0.0-alpha`、`v2.0.1-cua-turbo`、`v2.0.2-harness-hardened`）
- **C++20 编译器（MinGW-w64 GCC 13.1）**：`D:\QT\Tools\mingw1310_64\bin\g++.exe`
- **Qt 6.9.3 工具链（Widgets/WebSockets/Svg + windeployqt）**：`D:\QT\6.9.3\mingw_64`
- **CMake / Ninja**：`D:\QT\Tools\CMake_64\bin\cmake.exe`、`D:\QT\Tools\Ninja\ninja.exe`
- **Python 3.12 独立环境**：`E:\Anaconda\Anaconda3\envs\deskpilot\python.exe`（无黑框入口 `pythonw.exe`）
- **本机常用多模态与 MSIX 软件**：DeepSeek 原生多模态双档 `deepseek-flash` / `deepseek-v4-pro`；MSIX 商店应用如 `Notion`、`ChatGPT` 均已通过 `AppCatalog` 的 `Get-StartApps` 自动发现。

### 2. 五条必守底层避坑铁律
1. **MinGW 编译 `deskcore.dll` 静态链接运行时**：`native/CMakeLists.txt` 保持 `-static-libgcc -static-libstdc++ -Wl,-Bstatic -lwinpthread -Wl,-Bdynamic`，导出纯 C-ABI，**0 外部 MinGW DLL 依赖**。
2. **独显直连（MUX）零显存截屏与弹窗可见性保护**：`deskcore_init()` 不预分配 D3D11/DXGI；`dxgi_capture.cpp` 默认走零显存 `GDI BitBlt(SRCCOPY | CAPTUREBLT)` -> `PrintWindow`，禁止在底层全局自动切 `PrintWindow`。
3. **无孤儿进程与无黑框子进程铁律**：全部外部命令（`nvidia-smi`、`powershell.exe`、`explorer.exe`）必须携带 `CREATE_NO_WINDOW`；Qt `DaemonManager` 绑定 Win32 Job Object（`KILL_ON_JOB_CLOSE`）并传 `--parent-pid`，`MainWindow::closeEvent` 瞬隐撤窗 + 刷出 `service_stop` + `qApp->quit()`。
4. **PowerShell 5.1 与中文编码规范**：严禁使用 `&&`，串联用 `; if ($LASTEXITCODE -eq 0) { ... }`；调用 Python 用 `E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E ...`；读取中文输出前置 `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8;`。
5. **`README.md` 门禁词条保护**：`tests/test_v2_expert_harness.py` Gate 4 强制校验 `README.md` 包含以下 9 个词条：`im:message.p2p_msg:readonly`、`im.message.receive_v1`、`card.action.trigger`、`Start-DeskPilot.cmd`、`Run-Host-Check.cmd`、`Register-AutoStart.ps1`、`owner_open_id`、`从不`、`0 MB`。

---

## 二、当前真实工程目录结构（DeskPilot `v2.0.0-alpha`）

```text
E:\deskpilot\
├── .gitignore                        # 严格忽略 config.toml、outputs/、jobs/、logs/、desktop_qt/build/、dist_qt/、deskpilot/_bin/、模型缓存
├── AGENTS.md                         # 仓库根目录自动发现入口：切换模型/新开对话自动继承工作流铁律
├── CHANGELOG.md                      # 项目完整版本演进史与研发过程录（每轮问题、技术栈、方案与量化指标）
├── README.md                         # 快速上手、v2.0 通用专家系统与 Qt6 客户端指南（受 Gate 4 9 词条保护）
├── config.example.toml               # 脱敏配置模板（含 [agent].default_agent、permission_mode 与 DeepSeek 双档模型）
├── Start-DeskPilot.cmd               # 命令行快速启动入口（排障/纯终端模式保留）
├── Run-Host-Check.cmd                # 宿主机真实桌面一键硬件自检
├── plan\                             # 所有阶段计划与演进路线图（绝不写 C 盘）
│   └── v2_expert_system_plan.md      # DeskPilot v2.0 规划与 5 轮真机诊断台账（Phase 8A / 8A.4 / 8B / 9）
├── 交接\                             # 所有阶段交接文档与进展台账（绝不写 C 盘）
│   └── IMPLEMENTATION_PLAYBOOK.md    # 本文件：双对话交接、目录清单、里程碑与 26 项全量门禁命令
├── docs\
│   ├── WORKFLOW.md                   # 项目协同工作流、五分区文档治理铁律（禁写 C 盘）与红线规范
│   └── ARCHITECTURE.md               # v6 / DeskPilot v2.0 通用电子设备专家系统架构全景
├── scripts\
│   ├── Build-Native.ps1              # CMake + Ninja + MinGW 一键编译 -> deskpilot\_bin\deskcore.dll
│   ├── Build-DesktopQt.ps1           # CMake + Ninja + Qt 6.9.3 + windeployqt 一键编译部署 -> dist_qt\DeskPilot.exe
│   ├── Install-DesktopShortcut.ps1   # 一键安装桌面（及可选开始菜单）DeskPilot.lnk -> dist_qt\DeskPilot.exe
│   └── Register-AutoStart.ps1        # Windows Task Scheduler 登录自启（默认 DesktopClient -> DeskPilot.exe --start-minimized）
├── desktop_qt\                       # 桌面表现层：原生 C++20 Qt 6.9.3 Widgets 浅色毛玻璃客户端源码（~543 KB）
│   ├── CMakeLists.txt
│   ├── resources\
│   │   ├── resources.qrc
│   │   ├── styles\light_glass.qss    # 外置浅色毛玻璃 QSS（含 AgentRunPanel、PermModeCombo 红框、:checked/:disabled 态）
│   │   └── icons\*.svg
│   └── src\
│       ├── main.cpp                  # 单实例 QLocalServer、--start-minimized、--smoke-test
│       ├── core\
│       │   ├── IpcProtocol.h         # 协议 v1 强类型 DTO（含 AgentRuntimeState + permissionMode）
│       │   ├── IpcClient.{h,cpp}     # Qt6WebSockets 鉴权、指数退避重连与异步指令回调
│       │   └── DaemonManager.{h,cpp} # CREATE_NO_WINDOW 静默托管 + Win32 Job Object + --parent-pid 零孤儿管理
│       ├── viewmodels\
│       │   ├── AppController.{h,cpp} # Mediator 协调器（含 setStepMode / setPermissionMode / controlAgent / agent_step 消费）
│       │   └── ChatMessageModel.{h,cpp}
│       └── ui\
│           ├── WinBackdrop.{h,cpp}   # Win11 DWM Acrylic/Mica 浅色毛玻璃
│           ├── ChatBubbleDelegate.{h,cpp}
│           └── MainWindow.{h,cpp}    # 无边框标题栏、托盘 Fusion 白底菜单、专家思考与单步/三档权限运行面板
├── native\                           # 第 1 & 3 层：C++20 原生引擎 (deskcore.dll, ~1053.5 KB，黄金底座零重写)
│   ├── CMakeLists.txt
│   ├── include\deskcore_api.h        # extern "C" C-ABI 导出声明
│   └── src\
│       ├── deskcore_api.cpp          # 生命周期与 COM 初始化（零启动期 DXGI 分配）
│       ├── dxgi_capture.cpp          # 默认零显存 GDI BitBlt -> PrintWindow、SIMD MAD、SoM、WIC
│       ├── uia_snapshot.cpp          # IUIAutomationCacheRequest 单缓存抓树 + ModalSlot + IoU 合并 + 遮挡裁剪
│       ├── win32_input.cpp           # SendInput(0x41475901) + CoreAudio 音量 + 原子文本/图片/CF_HDROP 粘贴
│       └── takeover_hook.cpp         # 独立消息泵 WH_MOUSE_LL / WH_KEYBOARD_LL 真人碰键鼠 <0.1ms 让权
├── deskpilot\                        # 第 0 / 2 / 3 / 4 层：Python 3.12 通用专家系统后端（0 MB GPU VRAM）
│   ├── main.py                       # DeskPilotApp、0-token 快捷指令（含权限热切）、Live Steering 注入、看门狗与 daemon.pid
│   ├── config.py                     # Pydantic 配置校验、AgentConfig (default_agent + permission_mode) 无损定点回写
│   ├── telemetry.py                  # 横切只读观测总线 RuntimeEventBus（环形缓冲 500 条 + 凭据正则脱敏）
│   ├── ipc_server.py                 # 本机 127.0.0.1 WebSocket IPC（含 agent_control/set_step_mode/set_permission_mode 与诊断镜像）
│   ├── core_bridge.py                # ctypes 绑定 deskcore.dll
│   ├── gateway_feishu.py             # 第 0 层：飞书长连接、卡片审批回调与 cancel_pending_approvals
│   ├── asr_local.py                  # 第 0 层：faster-whisper CPU INT8 离线语音转写
│   ├── guardrails.py                 # 第 4 层底库：HUMAN_HANDOFF_GATE、RED_LIGHT 风险评估与红框截图二次核验
│   ├── devices\                      # 控制物件体系（第 3 层抽象）
│   │   ├── base.py                   # DeviceDriver 抽象基类、ObservationFrame、0..1000 坐标映射、compute_frame_mad / compute_roi_mad
│   │   ├── app_catalog.py            # Windows 快捷方式 + Steam + Get-StartApps MSIX 商店应用通用启动目录
│   │   └── windows_desktop.py        # WindowsDesktopDriver（12 项原子工具 + local_mad + save_screenshot + read_text_file）
│   ├── harness\                      # 通用 Computer-Use Harness（第 2 & 4 层核心）
│   │   ├── agent_loop.py             # ComputerUseAgent（真多轮工具对话、进展驱动暂停、Live Steering 抢占、单步门控与四维追踪）
│   │   ├── llm_client.py             # HarnessLLMClient（flash/pro 双档多模态 OpenAI Tool-Calling + 自动 JSON 降级）
│   │   ├── guardrail_middleware.py   # GuardrailMiddleware（三档访问权限 strict/auto_approve/full_access + 物理接管锁）
│   │   ├── seat_lock.py              # DesktopSeatScheduler 桌面坐席独占锁
│   │   └── memory.py                 # ConversationMemory(max_turns=8)
│   ├── assets\deskpilot.ico
│   └── ui\                           # 兼容旧 Tkinter 入口与共享 balance.py（DeepSeek `/user/balance` 查询）
├── outputs\                          # 专属产出归档根目录（.gitignore 忽略）
├── logs\                             # 脱敏只读诊断镜像（ui_state_snapshot.json / ui_events.jsonl / daemon.pid / v2_runs/）
└── tests\                            # 26 项全自动门禁套件（5 个测试文件）
    ├── test_phase1_native.py         # 8 项原生引擎门禁
    ├── test_phase2_gateway_asr.py    # 5 项飞书网关与 CPU ASR 门禁
    ├── test_phase6_desktop_ui.py     # 6 项事件总线脱敏、余额降级、模型回写与本地直发门禁
    ├── test_phase7b_qt_client.py     # 3 项 Qt6 部署/快捷方式、DeskPilot.exe 实测 IPC 冒烟+0 孤儿+看门狗与 0 VRAM 门禁
    └── test_v2_expert_harness.py     # 4 项 v2.0 专家系统综合门禁（12 工具/MSIX/ROI MAD + 三档权限 + 真多轮/单步/抢占 + 黄金底座/README9）
```

---

## 三、已完成里程碑台账（截至 2026-12-03，`v2.0.0-alpha` 验收达成，26/26 门禁全绿）

1. **v0.5.1-core（`74af65e`）**：C++20 静态零显存 `deskcore.dll`、飞书长连接 + CPU INT8 ASR、红绿灯护栏、去钩子减法重构。
2. **v0.6.0-desktop-app（`a82f0fd`）**：`RuntimeEventBus` 只读观测总线、DeepSeek 余额查询与模型无损热切、`DeskPilot.lnk`。
3. **v0.7.0-ipc-backend（`f9e512d`）**：本机 `127.0.0.1` WebSocket IPC 门面、`CREATE_NO_WINDOW` 根治 `nvidia-smi` 8 秒闪黑框、全脱敏诊断镜像。
4. **v0.8.0-qt6-desktop（`3eaf317`）**：原生 C++20 Qt 6.9.3 浅色毛玻璃客户端 `dist_qt/DeskPilot.exe`（DWM Acrylic + 外置 QSS + 单实例）。
5. **v0.8.1-live-steer（`f7810de`）**：四重零孤儿进程退出（Win32 Job Object + `--parent-pid` + `daemon.pid` + 0.25s 有界停机）、Qt6 开机静默自启、微信 28 秒真机闭环。
6. **Step 0（`fa8d4f2` + `cf91be6`）**：Win11 深色模式下托盘右键 `Fusion` 白底修复 + 仓库内五分区文档治理规范落地。
7. **Phase 8A / 8A.2 / 8A.3（`v2.0.0-alpha`，提交 `27d8a1b` -> `3fc5c80`）**：
   - 彻底退役旧 v1 规则状态机（净减负 `-11,659` 行），构建 `deskpilot/devices/`（12 原子工具 + MSIX `Get-StartApps` 秒开 + `save_screenshot` + `compute_roi_mad` 局部 `local_mad`）与 `deskpilot/harness/`（真多轮 `assistant->tool` 历史、进展驱动无进展暂停状态机、Live Steering 2.0 思考期抢占、三档访问权限 `strict/auto_approve/full_access`）；
   - Qt 6.9.3 客户端新增 **专家实时思考与单步控制面板（`AgentRunPanel`）** 与 **三档访问权限切换（`PermModeCombo`）**；
   - **连续 5 轮科学真机诊断闭环验收通过**（终验 `run_20261203_135413_96e2da`）：零适配器 1 步秒开 Notion、26 步完成读 1.5 万字交接文档 + 写总结 + 接住飞书中途改要求写入末尾 + 真实交付 Markdown 与高清截图、0 误审批、**`0 MB`** GPU 显存。

---

## 四、后续已拍板研发路线（按顺序推进）

1. **当前立即动作（发版收口）**：在施工对话复跑全量 26 项门禁 + 防泄密检查 -> `--no-ff` 合并 `feat/v2-expert-harness` 回 `main` -> 打标签 **`v2.0.0-alpha`** -> 推送 `origin/main` 与标签至 GitHub。
2. **下一阶段：Phase 8A.4（仿 OpenAI `openai-cua-sample-app` 架构升级）**：
   - `await_active` 0.05 秒飞行中即时打断 LLM（停止/中途插话零等待）；
   - 单回合多动作连发 + `crop_zoom` 局部无损放大镜（及可选受控持久化 `exec_desktop_py`）；
   - 退出/强停自动释放卡键 (`release_stuck_modifiers`)、子进程敏感环境变量剥离、`save_screenshot` 避开误截 DeskPilot 自身窗口。
3. **随后阶段：Phase 8B（自我体系与经验库反思）**：
   - `deskpilot/self_system/skill_memory.py`（`memory/skills/*.md` 场景自动召回 + 纠偏后反思沉淀）；
   - `deskpilot/self_system/trajectory_recorder.py`（`outputs/trajectories/` 全脱敏 SFT 轨迹与 DPO 纠偏对录制 + Qt6 开关）。
4. **远期阶段：Phase 9（个人数据飞轮与多设备扩展）**：微调开源 7B 视觉小模型（按需加载释放显存）+ 扩展 Android ADB / Browser CDP 控制物件。

---

## 五、全量 26 项门禁一键验收命令（PowerShell 5.1）

```powershell
$py = "E:\Anaconda\Anaconda3\envs\deskpilot\python.exe"
& $py -X utf8 -B -s -E -m deskpilot.main --check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase1_native.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase2_gateway_asr.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase6_desktop_ui.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_phase7b_qt_client.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $py -X utf8 -B -s -E tests\test_v2_expert_harness.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
```
