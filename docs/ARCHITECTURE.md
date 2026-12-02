# DeskPilot：手机远程语音/图文操控电脑的多任务桌面 Agent 架构设计（v5 / v0.8.1 演进版）

> [!IMPORTANT]
> **全局不可违背的工程铁律**：
> 1. **独立仓库与本地 C++20 / Qt 6.9.3 工具链**：项目位于 `E:\deskpilot`（Git 远端 `git@github.com:12YYY-DD/deskpilot.git`）。本机具备 `D:\QT\Tools\CMake_64\bin\cmake.exe`、`D:\QT\Tools\Ninja\ninja.exe`、`D:\QT\Tools\mingw1310_64\bin\g++.exe`（GCC 13.1 C++20）以及 `D:\QT\6.9.3\mingw_64`（Qt 6.9.3 Widgets/WebSockets/Svg）。底层内核采用 **C++20 静态链接运行时 + `extern "C"` 纯 C-ABI 导出 `deskcore.dll`**，与 Anaconda Python 3.12 (`E:\Anaconda\Anaconda3\envs\deskpilot\python.exe`) `ctypes` 100% 二进制兼容，**0 外部 MinGW DLL 依赖**；桌面控制中心采用独立前后端解耦的 **C++20 Qt 6.9.3 原生客户端 `dist_qt\DeskPilot.exe`**。
> 2. **后端 `0 MB` GPU 显存常驻原则**：后端守护进程（第 0-4 层）全程严禁引入 PyTorch/CUDA；本地语音转写采用 `faster-whisper` CPU `INT8`，原生截屏默认采用纯 CPU `GDI BitBlt(SRCCOPY | CAPTUREBLT)` -> `PrintWindow`（启动不预分配 D3D11/DXGI 显存），确保 RTX 4060 Laptop 8GB 显存（含独显直连 MUX 模式）100% 留给大型 3D 游戏；前端 Qt 6.9.3 Widgets 客户端仅负责本机轻量交互与视觉呈现，与后端完全进程隔离、可按需关闭或驻留托盘。
> 3. **红绿灯与合规安全红线**：
>    - **绿灯自动放行**：窗口聚焦、三级应用调动、免密一键进入（仅限无密码/验证码输入框且无硬风控词时）、浏览导航、截图归档、声明式覆盖清空（`clear_input` / `paste_text(replace=True)`）、原子草稿粘贴（不按提交回车）、安全系统查询/音量调节；
>    - **红灯强制确认（`RED_LIGHT`）**：点击「发送 / 提交 / 删除 / 付款」、聊天/表单输入态回车（`Enter` / `Ctrl+Enter` / `Alt+S`）、高危系统 Shell 命令（关机/重启/删除/格式化/强杀进程）、ChatGPT 发送，必须画红框推飞书交互卡片（Qt 客户端同步弹出内嵌审批条，撤单/处理后通过 `approval_cleared` 即时收起）并**立即释放 `DesktopSeatLock`**，获批后经 `verify_before_commit_async` 二次核验未漂移方可执行；
>    - **人工接管硬门禁（`HUMAN_HANDOFF_GATE`）**：遇到硬风控词（登录过期、扫码登录、`请在手机上确认`、滑块/图形验证码 CAPTCHA / Turnstile / reCAPTCHA / hCaptcha、闭卷监考/限时测验）、密码/验证码 `Edit` 输入框、或无免密快捷入口时的单独账号切换界面，**严禁任何绕过或代考尝试**，立即以 `0` 点击停机并截图推送飞书交由真人处理。
> 4. **密钥与输出规范**：严禁读取打印或提交私有 `config.toml` 中的密钥；所有运行期与工具生成产物统一归口至 `E:\deskpilot\outputs\` 四大专属分区；本机 IPC 仅限 `127.0.0.1` + 每进程随机令牌鉴权，事件总线、只读诊断镜像（`logs/ui_state_snapshot.json`、`logs/ui_events.jsonl`）与日志处理器强制执行敏感键与 `Bearer` / `sk-` / `cli_` 正则脱敏。

---

## 一、前后端 C/S 解耦与五层系统架构全景（Desktop Qt Client + Layers 0-4）

```mermaid
flowchart TB
    subgraph Frontend["桌面表现层: 原生 C++20 Qt 6.9.3 客户端 (dist_qt/DeskPilot.exe)"]
        UI["MainWindow (Win11 浅色毛玻璃 + 外置 light_glass.qss + 后台托盘)"]
        VM["AppController (Mediator) + ChatMessageModel / ChatBubbleDelegate (Model-View)"]
        NET["IpcClient (Qt6WebSockets) + DaemonManager (Win32 Job Object + --parent-pid)"]
        UI <--> VM <--> NET
    end

    subgraph IPC["本机回环 C/S 边界 (127.0.0.1 + 随机 Token + 协议 v1)"]
        WS["LocalIpcServer (Command 并发分发 + Observer 增量推送)"]
        MIRROR["DiagnosticMirror (全脱敏只读 logs/ui_state_snapshot.json + ui_events.jsonl)"]
    end

    subgraph Backend["零显存后端守护进程 (Python 3.12 + C++20 deskcore.dll, 0 MB VRAM)"]
        L0["第 0 层 Gateway & ASR: 飞书长连接 + CPU INT8 ASR + Live Steering 撤单总线"]
        L1["第 1 层 Observer: C++20 UIA 单缓存 + GDI BitBlt->PrintWindow + SoM + SIMD MAD"]
        L2["第 2 层 Planner & Scheduler: DeepSeek 三档路由 + 三域分类 + ConversationHistory + CAP_BG"]
        L3["第 3 层 Executor: 左手键鼠(clear_input/replace) + 右手受控 Shell + IM/Launcher/Antigravity/ChatGPT 桌面端"]
        L4["第 4 层 Guardrails: 免密放行分层 + 过渡加载识别 + RED_LIGHT 红框审批 + HUMAN_HANDOFF 零点击硬停"]
    end

    NET <--> WS
    WS --> MIRROR
    WS <--> L0
    L0 <--> L2
    L2 <--> L1
    L2 <--> L3
    L3 <--> L4
```

| 层级 | 核心源码模块 | 核心职责与已实测技术指标 |
| --- | --- | --- |
| **桌面表现层 (`Desktop Qt 6.9.3 Client`)** | `desktop_qt/src/core/IpcProtocol.h`<br>`desktop_qt/src/core/IpcClient.{h,cpp}`<br>`desktop_qt/src/core/DaemonManager.{h,cpp}`<br>`desktop_qt/src/viewmodels/AppController.{h,cpp}`<br>`desktop_qt/src/viewmodels/ChatMessageModel.{h,cpp}`<br>`desktop_qt/src/ui/MainWindow.{h,cpp}`<br>`desktop_qt/src/ui/ChatBubbleDelegate.{h,cpp}`<br>`desktop_qt/src/ui/WinBackdrop.{h,cpp}`<br>`desktop_qt/resources/styles/light_glass.qss` | 原生 C++20 Qt 6.9.3 Widgets 客户端（`dist_qt\DeskPilot.exe` ~507 KB + `windeployqt` 独立部署），采用 **Mediator + Model-View + Observer + Command + Strategy QSS** 经典设计模式；Win11 DWM Acrylic/Mica 浅色毛玻璃与无边框自适应标题栏（`WinTrayBtn`「后台托盘」独立按钮）；点右上角 `×` 瞬隐撤窗（0 ms 卡顿感知）+ 刷出 `service_stop` + Win32 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）内核级零孤儿退出；支持 `--start-minimized` 开机静默托盘自启、飞书双向消息气泡、即时 `approval_cleared` 审批条、默认智能体（Antigravity / ChatGPT 桌面端）一键热切、DeepSeek 余额与三档模型配置、五层遥测与 `outputs/` 产物定位 |
| **第 0 层：飞书网关、本地语音与本机 IPC (`Gateway, ASR & IPC`)** | `deskpilot/gateway_feishu.py`<br>`deskpilot/asr_local.py`<br>`deskpilot/ipc_server.py`<br>`deskpilot/telemetry.py`<br>`deskpilot/config.py` | 独立守护线程 `lark.ws.Client` 长连接（免公网 IP）+ `owner_open_id` 强白名单；PyAV 纯内存 `.opus` 解码 + `faster-whisper` CPU `INT8`（`0 MB` 显存）；交互卡片回调 `< 1 ms` 异步唤醒并支持 `resolve_approval_local()` 与 `cancel_pending_approvals(reason)`（统一发射 `approval_cleared`）；`LocalIpcServer`（协议 `v1`，`127.0.0.1` + 令牌鉴权 + 异步并发指令分发 + 停机 `0.25s` 有界超时防互等）与全脱敏只读诊断镜像 `DiagnosticMirror`；`AgentConfig` + `update_default_agent` / `update_deepseek_models` 安全定点回写 `config.toml` |
| **第 1 层：C++ 混合高速观察层 (`Observer`)** | `native/src/deskcore_api.cpp`<br>`native/src/uia_snapshot.cpp`<br>`native/src/dxgi_capture.cpp` | `IUIAutomationCacheRequest` 单次跨进程批量抓树 + `ModalSlot`（无遮挡 `~15-19 ms`、含模态遮挡 `~19-23 ms < 30 ms`）+ IoU 合并 + 透明阴影窗免疫 + Z-Order 遮挡裁剪；**零显存默认截屏** `GDI BitBlt(SRCCOPY | CAPTUREBLT)` -> `PrintWindow`（`deskcore_init` 不预分配 D3D11/DXGI）+ SoM `[id]` 角标 + SSE2 SIMD `MAD` 帧静止检测 |
| **第 2 层：分层规划、实时改单与双轨调度 (`Planner & Scheduler`)** | `deskpilot/llm_deepseek.py`<br>`deskpilot/scheduler.py`<br>`deskpilot/blackboard.py`<br>`deskpilot/stage_runner.py`<br>`deskpilot/main.py` | DeepSeek-V4/V4.1 三档路由（`deepseek-v4-pro` / `deepseek-flash` 关闭思考链极速单步原生多模态看图 + 10x10 网格 + 帧差无变化告警）；**顶层三域分类 + `EventContextPool` + `ConversationHistory(8 轮，统一记录 `screenshot_path`)**；**Live Steering 实时撤单/改单**（纯撤单词即时取消、新修正指令先 `superseded` 静默撤回旧审批并等待历史落盘后再注入改单上下文）；**Control / Payload 严格分离**；定向窗口截屏区分全屏意图词、`strict_hint_only=True` 精准识窗并在截屏前持短片 `DesktopSeatLock` 置顶防遮挡；`--parent-pid` 看门狗 + `logs/daemon.pid` / `psutil` 单实例孤儿清理；智能体路由优先级（显式点名优先，泛指跟随 `[agent].default_agent`）与收紧的 `_should_target_deskpilot_repo()` 仓库防误判 |
| **第 3 层：原生执行与领域容器 (`Executor`)** | `native/src/win32_input.cpp`<br>`native/src/takeover_hook.cpp`<br>`deskpilot/domain_executors.py`<br>`deskpilot/adapters/*` | `SendInput(0x41475901)` + 硬件多媒体键；全格式原子剪贴板事务；CoreAudio `get_volume`/`set_volume`；`WH_MOUSE_LL`/`WH_KEYBOARD_LL` `< 0.1 ms` 自动让权；左手新增 `clear_input` 与 `paste_text(replace=True)` 幂等清空覆盖；右手红绿灯受控 `shell`；`SystemDomainExecutor`（双预算重试）、`WebEdgeExecutor`（绑定 `msedge.exe` + 事前定仓归档）；软件域 `AppLauncher`（三级应用调动 + 三层路径免密一键进入 + 冷启动 `0.60s` 白框复检 + 小窗到主窗句柄交接）、`IMMessenger`（声明式多 IM + 登录后小窗防抢跑句柄交接 + 搜人清残留 + 富文本双清草稿 + 缩略图渲染等待 + `superseded` 静默退出）、`AntigravityController`（`Playground` 隔离）、`ChatGPTDesktopController`（本机 MSIX `ChatGPT.exe` 主委派通道）与 `ChatGPTWebExecutor`（网页兜底） |
| **第 4 层：结果验证与红绿灯护栏 (`Verifier & Guardrails`)** | `deskpilot/guardrails.py` | 将合规门禁拆分为 `HARD_HANDOFF_KEYWORDS` + `CREDENTIAL_EDIT_KEYWORDS`（100% 零点击硬停）与 `ACCOUNT_SWITCH_ONLY_KEYWORDS`（仅无免密按钮并存时硬停），搭配 `find_passwordless_entry_button()` 与 `detect_transition_loading()` 过渡加载态识别；`RED_LIGHT` 红框预览审批卡 + `verify_before_commit_async` 防串台二次核验 |

---

## 二、核心子系统机制演进（v0.7.0 -> v0.8.1）

### 1. C/S 前后端分离与零孤儿进程生命周期（Phase 7A / 7B / 7C）
- **彻底解决早期 Tkinter 阻塞与闪黑框**：`main.py` 的 `_query_process_vram_mb()` 加入 `CREATE_NO_WINDOW` 根治每 8 秒闪现 `conhost.exe` 黑框；前端全面升级为原生 C++20 Qt 6.9.3 客户端 `DeskPilot.exe`，通过回环 WebSocket IPC 与无头后端解耦。
- **四重零孤儿关闭与防双连闭环**：
  1. `MainWindow::closeEvent` 先 `hide()` + 隐藏托盘 + `processEvents(30ms)` 零延迟撤掉画面，再刷出 `service_stop` 并触发 `qApp->quit()`（消除 `setQuitOnLastWindowClosed(false)` 假退出）；主动后台值守改由标题栏独立「后台托盘」按钮（`WinTrayBtn`）显式进入。
  2. `DaemonManager` 为子 `python.exe` 绑定 Win32 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`），无论正常退出、崩溃还是外部强杀，内核级连带回收后端与子进程。
  3. 后端 `main.py` 启用 `--parent-pid` Win32 `WaitForSingleObject` 看门狗，同时启动前通过 `logs/daemon.pid` + `psutil` 清理任何残留的 `--ipc-port` 或旧终端 `-m deskpilot.main` 孤儿实例，彻底杜绝双连飞书抢消息。
  4. `LocalIpcServer.stop()` 对 `ws.close()` 与 `wait_closed()` 均加 `0.25s` 有界超时，确保后端 `< 200 ms` 优雅清理 `daemon.pid` 退出。
- **原生客户端开机自启**：`scripts/Register-AutoStart.ps1` 默认切换为 `DesktopClient` 模式（`dist_qt\DeskPilot.exe --start-minimized`），开机以 `InteractiveToken + HighestAvailable + PT0S` 静默驻留系统托盘，彻底告别开机弹黑框终端。

### 2. 泛化免密进入、过渡小窗句柄交接与实时撤单改单（Phase 7C）
- **免密进入与真风控精准分层**：区分缓存态免密一键进入（如微信「进入微信」且下方并存「切换账号」、QQ「快速登录」）与真凭据/风控门禁（密码/验证码 `Edit` 框、`请在手机上确认`、扫码登录、CAPTCHA、监考）。点击免密入口后释放 `DesktopSeatLock` 进入非阻塞轮询，识别 `正在进入` / `正在登录` / `加载中` 过渡态；对小尺寸登录弹窗（`< 520x420`）严禁被昵称 `Text` 误判就绪，等待旧登录句柄销毁并交接至新主窗句柄（或同窗显著扩容/出现真实 `Edit` 输入框），若点击后弹出 `请在手机上确认` 则立即 0 点击转人工，超时仍卡小窗则安全返回 `loading_timeout`，绝不在加载小窗上搜索或画红框。
- **声明式幂等覆盖与 Control / Payload 严格分离**：`StageRunner` 新增 `clear_input` 与 `paste_text(replace=True, text="")` 纯清空语义；`IMMessenger` 拟稿前默认对输入区执行两轮稳健 `Ctrl+A + BackSpace` 清空富文本残留并在贴图后等待 `0.25s` 缩略图渲染；`main.py` 严禁将改单控制语（如「把汉字删了」「现在再发一次」）作为聊天正文回退粘贴。
- **全链路 Live Steering（实时撤单/改单）**：挂起红灯审批期间收到纯撤单词（`取消`/`算了`/`别发了`）立即作废审批并收起桌面审批条；收到新修正指令先以 `superseded` 静默撤回旧任务（不报超时告警）、短暂等待旧批次历史落盘后将撤回上下文注入拆解器直接按新意图执行。

### 3. 默认委派智能体切换与双智能体路由（Phase 7A / 7B）
- 新增 `[agent].default_agent`（`antigravity` | `chatgpt_desktop`）及 Qt 客户端右上角分段切换器，点击即通过 IPC 热切换并安全写回 `config.toml`（保留所有注释与密钥）。
- 统一路由优先级：显式点名 `Antigravity/AGY` 走 `AntigravityController`（`Playground` 无项目隔离，`_should_target_deskpilot_repo` 仅对明确仓库短语放行），显式点名 `ChatGPT/GPT` 走本机 `ChatGPTDesktopController`（MSIX `ChatGPT.exe`，`chatgpt_web.py` 保留作网页兜底），泛指「让智能体」或通用 `complex_job` 跟随 `default_agent`。

### 4. 专属产出归档与只读诊断目录
- `E:\deskpilot\outputs\`（`.gitignore` 忽略，`PathsConfig.ensure_output_dirs()` 自动建仓）：`deliverables/`、`antigravity_tasks/`、`captures/`、`_blackboard_runs/`。
- `E:\deskpilot\logs\`（`.gitignore` 忽略）：`ui_state_snapshot.json`（最新脱敏状态快照）、`ui_events.jsonl`（追加式脱敏事件流，供架构师只读联合验收真机执行链路）、`daemon.pid`（单实例运行锁文件）。
