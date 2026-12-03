# DeskPilot v2.0：通用电子设备专家系统架构设计（v6 / `v2.0.0-alpha` 演进版）

> [!IMPORTANT]
> **全局不可违背的工程铁律**：
> 1. **独立仓库与本地 C++20 / Qt 6.9.3 工具链**：项目位于 `E:\deskpilot`（Git 远端 `git@github.com:12YYY-DD/deskpilot.git`）。原生内核采用 **C++20 静态链接运行时 + `extern "C"` 纯 C-ABI 导出 `deskcore.dll`**（~1053.5 KB，0 外部 MinGW DLL 依赖），与 Python 3.12 (`E:\Anaconda\Anaconda3\envs\deskpilot\python.exe`) `ctypes` 二进制兼容；桌面控制中心采用独立前后端解耦的 **C++20 Qt 6.9.3 原生客户端 `dist_qt\DeskPilot.exe`**（~543 KB）。
> 2. **后端 `0 MB` GPU 显存常驻原则**：后端守护进程严禁引入 PyTorch/CUDA；本地语音转写采用 `faster-whisper` CPU `INT8`，原生截屏默认采用纯 CPU `GDI BitBlt(SRCCOPY | CAPTUREBLT)` -> `PrintWindow`（启动不预分配 D3D11/DXGI 显存），局部 ROI 帧差 `compute_roi_mad` 采用纯 CPU Pillow，确保 RTX 4060 Laptop 8GB 显存（含独显直连 MUX 模式）100% 留给大型 3D 游戏。
> 3. **三档访问权限与安全合规底线**：
>    - **`strict`（严格护栏，默认）**：`HUMAN_HANDOFF_GATE`（真密码/验证码输入框、扫码、`请在手机上确认`、CAPTCHA、闭卷监考）100% 0 点击硬停机转人工；`RED_LIGHT`（发送/提交/删除/付款/聊天窗口提交快捷键/高危 Shell）必须画红框推飞书确认并立即释放 `DesktopSeatLock`，批准后经 `verify_before_commit_async` 二次核验未漂移方可执行；
>    - **`auto_approve`（智能免批）**：常规 UI 操作免弹红灯审批，仍保留 `HUMAN_HANDOFF_GATE` 与破坏性 `run_shell` 红灯确认；
>    - **`full_access`（完全访问）**：主人显式授权跳过审批弹窗与启发式界面拦截，一气呵成执行，**但物理真人键鼠接管锁 `core.is_human_takeover()`（`< 0.1 ms` 让权）在全部三档模式下始终强制生效**，且所有动作完整记入 `logs/v2_runs/<run_id>/trace.jsonl`。
> 4. **密钥与输出规范**：严禁读取打印或提交私有 `config.toml`；所有产物统一归口 `E:\deskpilot\outputs\`；本机 IPC 仅监听 `127.0.0.1` + 随机令牌鉴权，事件总线与只读诊断镜像（`logs/ui_state_snapshot.json`、`logs/ui_events.jsonl`）强制执行敏感凭据脱敏。

---

## 一、v2.0 前后端解耦与三支柱系统架构全景

```mermaid
flowchart TB
    subgraph Frontend["桌面表现层: 原生 C++20 Qt 6.9.3 客户端 (dist_qt/DeskPilot.exe)"]
        UI["MainWindow (Win11 浅色毛玻璃 + 专家思考/单步放行面板 + 三档权限下拉 + Fusion 浅色托盘)"]
        VM["AppController (Mediator) + ChatMessageModel / ChatBubbleDelegate"]
        NET["IpcClient (Qt6WebSockets) + DaemonManager (Win32 Job Object + --parent-pid)"]
        UI <--> VM <--> NET
    end

    subgraph IPC["本机回环 C/S 边界 (127.0.0.1 + 随机 Token + 协议 v1)"]
        WS["LocalIpcServer (并发指令分发 + agent_step/agent_control/set_step_mode/set_permission_mode)"]
        MIRROR["DiagnosticMirror (全脱敏只读 logs/ui_state_snapshot.json + ui_events.jsonl)"]
    end

    subgraph Backend["零显存专家系统后端 (Python 3.12 + C++20 deskcore.dll, 0 MB VRAM)"]
        L0["第 0 层 Gateway & ASR: 飞书长连接 + CPU INT8 ASR + 0-token 快捷指令"]
        L2["第 2 层 General Harness (deskpilot/harness/): 真多轮工具环 + 进展驱动暂停 + Live Steering 抢占 + 四维追踪"]
        L4["第 4 层 Tool Middleware (GuardrailMiddleware): 三档权限 + HUMAN_HANDOFF + RED_LIGHT + 物理接管锁"]
        L3["第 3 层 Control Objects (deskpilot/devices/): DeviceDriver 抽象 + WindowsDesktopDriver (12原子工具 + MSIX + local_mad)"]
        L1["第 1 层 Native Core (deskcore.dll): 0 MB GDI 抓图 + UIA 单缓存 + SendInput + 原子剪贴板 + 0.1ms 真人让权"]
        SELF["未来自我体系 (deskpilot/self_system/ - Phase 8B): Skill 经验库反思 + 脱敏轨迹/DPO 录制"]
    end

    NET <--> WS
    WS --> MIRROR
    WS <--> L0
    L0 <--> L2
    L2 --> L4 --> L3 --> L1
    SELF -.-> L2
```

| 层级 | 核心源码模块 | 核心职责与实测能力 |
| --- | --- | --- |
| **桌面表现层 (`Desktop Qt 6.9.3 Client`)** | `desktop_qt/src/core/IpcProtocol.h`<br>`desktop_qt/src/core/IpcClient.{h,cpp}`<br>`desktop_qt/src/core/DaemonManager.{h,cpp}`<br>`desktop_qt/src/viewmodels/AppController.{h,cpp}`<br>`desktop_qt/src/ui/MainWindow.{h,cpp}`<br>`desktop_qt/resources/styles/light_glass.qss` | 原生 C++20 Qt 6.9.3 Widgets 浅色毛玻璃客户端（`dist_qt\DeskPilot.exe` ~543 KB）；左栏集成 **专家运行与单步控制面板 (`AgentRunPanel`)**：实时状态胶囊、步数/无进展计数/模型档位、**三档访问权限下拉 (`PermModeCombo` 切完全访问变红框提醒)**、`自动` / `单步放行` 切换、实时思考与下一步动作预览、`▶ 单步放行` / `⏩ 继续` / `⏸ 暂停` / `⏹ 停止任务`；托盘菜单强制 `Fusion` 浅色 `QPalette`；点 `×` 瞬隐真退出 + Win32 Job Object 零孤儿回收；支持 `--start-minimized` 开机静默自启 |
| **第 0 层：飞书网关、离线语音与本机 IPC** | `deskpilot/gateway_feishu.py`<br>`deskpilot/asr_local.py`<br>`deskpilot/ipc_server.py`<br>`deskpilot/telemetry.py`<br>`deskpilot/config.py`<br>`deskpilot/main.py` | 独立线程 `lark.ws.Client` 长连接 + `owner_open_id` 强白名单；`faster-whisper` CPU `INT8` 语音转写（`0 MB` 显存）；`LocalIpcServer` 仅监听 `127.0.0.1` + 令牌鉴权 + `agent_step` 实时广播 + `agent_control` / `set_step_mode` / `set_permission_mode` 远程控制 + `0.25s` 有界停机；`DiagnosticMirror` 常驻输出全脱敏快照；`--parent-pid` 看门狗 + `logs/daemon.pid` 清理孤儿；`config.py` 无损定点回写模型、默认智能体与 `permission_mode` |
| **第 1 层：C++20 原生感知与执行内核** | `native/src/deskcore_api.cpp`<br>`native/src/dxgi_capture.cpp`<br>`native/src/uia_snapshot.cpp`<br>`native/src/win32_input.cpp`<br>`native/src/takeover_hook.cpp`<br>`deskpilot/core_bridge.py` | 静态链接 `deskcore.dll`（~1053.5 KB，0 MinGW 外部依赖）；零显存默认 `GDI BitBlt -> PrintWindow` 截屏、SIMD MAD、`IUIAutomationCacheRequest` 单缓存抓树（`< 30 ms`）、`SendInput(0x41475901)`、CoreAudio 音量读写、文本/图片/`CF_HDROP` 原子剪贴板、`WH_MOUSE_LL`/`WH_KEYBOARD_LL` `< 0.1 ms` 真人让权 |
| **第 2 层：通用 Computer-Use Harness** | `deskpilot/harness/agent_loop.py`<br>`deskpilot/harness/llm_client.py`<br>`deskpilot/harness/seat_lock.py`<br>`deskpilot/harness/memory.py` | **彻底取代旧 v1 规则机（净删 `-11,659` 行）**：真多轮 OpenAI `system -> user -> (assistant(tool_calls) -> tool)* -> user` 对话（最近 8 步，6500 字不截断，滑动 2 帧 1280px 原图）；快慢双档自动升级（日常 `deepseek-flash`，连卡 2 步或实时纠偏自动升 `deepseek-v4-pro` `max_tokens=4096`）；**进展驱动状态机**（安全上限 80 步、结合局部 `local_mad` 与光标导航键判效、连续 4 步无进展自动挂起 `paused_no_progress`）；**Live Steering 2.0 思考期抢占**与单步门控；四维诊断追踪自动落盘 `logs/v2_runs/<run_id>/` |
| **第 3 层：控制物件体系 (`Devices`)** | `deskpilot/devices/base.py`<br>`deskpilot/devices/app_catalog.py`<br>`deskpilot/devices/windows_desktop.py` | 统一抽象协议 `DeviceDriver`（统一 `0..1000` 归一化坐标系，未来可热插拔 Android ADB / Browser CDP）；`WindowsDesktopDriver` 提供 12 项正交原子工具（含 `read_text_file` 分页读长文件、`save_screenshot` DPI 感知高清落盘、基于 `Get-StartApps` 的 Windows MSIX/Store 应用 1 步秒开、以及纯 CPU Pillow `compute_roi_mad` 落点 `320x160` 局部 `local_mad`） |
| **第 4 层：工具级安全中间件 (`Guardrails`)** | `deskpilot/harness/guardrail_middleware.py`<br>`deskpilot/guardrails.py` | 统一拦截物理操作与 Shell 调用；支持 `strict` / `auto_approve` / `full_access` 三档实时热切；窗口标题级通信/提交表面判定（杜绝编辑器普通快捷键误弹红灯）；`HUMAN_HANDOFF_GATE` 0 点击硬停与 `RED_LIGHT` 红框二次防漂移核验；**全模式强制保留物理真人接管锁** |

---

## 二、核心机制设计要点（v2.0.0-alpha）

### 1. 真多轮工具对话 + 进展驱动状态机
- 彻底废弃 v1 的固定步数硬切与伪多轮拼接：每次构造严格合法的 `system -> user -> (assistant -> tool)* -> user` 消息序列，保留完整工具输出（`6500` 字）避免重读死循环，同时仅附带最近 2 帧视觉截图控制 Token 成本。
- 无进展判定融合多维信号：报错、重复调用签名、连续相同文本输出哈希、大动作全屏 `effect_mad < 0.5`，以及点击类动作的 `320x160` 局部 ROI `local_mad < 0.4`；对 `Ctrl+End` / `End` / 方向键等微观光标导航动作零误判停滞。
- 连续 2 步停滞自动升级 `deepseek-v4-pro` 深度推理破局；达 4 步不暴力杀任务，而是进入 `paused_no_progress` 挂起等待主人在 Qt 面板点「继续 / 单步放行 / 停止」或在飞书发一句话纠偏。

### 2. Live Steering 2.0 与单步可控性
- 任务运行中收到飞书或桌面端新消息，非阻塞写入 `_steering_queue` 并取消挂起审批；当前步 LLM 返回后立即检查信箱，若有新指令直接抢占丢弃过时计划并重置无进展计数转向（Phase 8A.4 将进一步升级为 `await_active` 0.05 秒飞行中直接取消在途 LLM 请求）。
- Qt6 面板支持 `自动` / `单步放行` 实时切换：单步模式下每次工具执行前发射 `agent_step` 展示思考与下一步参数并在不持锁状态下挂起，点「▶ 单步放行」才真正落键/点击。

### 3. 四维诊断追踪与专属归档分区
- `E:\deskpilot\logs\v2_runs\<run_id>\`（`.gitignore` 忽略）：自动落盘 `trace.jsonl`（含每步 `model_tier` / `tool` / `mapped_px` / `guardrail_verdict` / `effect_mad` / `local_mad` / `stagnant` / `steering_injected`）、每步原图 `step_XX.jpg`、红色十字准星点击落点图 `step_XX_click.jpg` 与运行汇总 `summary.json`。
- `E:\deskpilot\outputs\`（`.gitignore` 忽略）：`deliverables/<run_id>/`（每轮专属产出目录，核验存在后自动回传飞书）、`captures/`、`antigravity_tasks/`、`_blackboard_runs/`。
- `E:\deskpilot\logs\`（`.gitignore` 忽略）：`ui_state_snapshot.json`、`ui_events.jsonl`、`daemon.pid`。
