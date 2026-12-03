# DeskPilot 版本演进史与研发过程录（CHANGELOG）

> 本文档完整记录 **DeskPilot** 从零显存底层引擎、桌面控制中心、原生 Qt6 客户端、真机纠偏闭环，到推倒旧规则机重构为 **v2.0 通用电子设备专家系统** 的全过程。
> 每一轮均按 **「背景与遇到的真实问题 -> 核心技术栈 -> 架构决策与解决方案 -> 量化结果」** 归档，随版本演进持续追加（遵循 [`docs/WORKFLOW.md`](docs/WORKFLOW.md) 文档治理规范）。

---

## 全景演进路线图

```mermaid
flowchart LR
    V05["v0.5.1-core<br/>Phase 1-5.1<br/>零显存原生引擎 + 五层底座"] --> V06["v0.6.0-desktop-app<br/>Phase 6<br/>遥测总线 + 控制中心初版"]
    V06 --> V07["v0.7.0-ipc-backend<br/>Phase 7A<br/>C/S 本机 IPC + 多智能体"]
    V07 --> V08["v0.8.0-qt6-desktop<br/>Phase 7B<br/>原生 C++20 Qt6 毛玻璃客户端"]
    V08 --> V081["v0.8.1-live-steer<br/>Phase 7C<br/>Live Steering + 零孤儿退出"]
    V081 --> S0["Step 0<br/>托盘浅色修复 + 文档治理铁律"]
    S0 --> V20A["v2.0-alpha (Phase 8A)<br/>推倒规则机 (-1.16万行)<br/>DeviceDriver + 通用 Harness"]
    V20A --> V20A2["v2.0-alpha (Phase 8A.2)<br/>进展驱动状态机 + 真多轮工具<br/>Qt6 思考与单步放行面板"]
    V20A2 --> V20A3["v2.0.0-alpha (Phase 8A.3 终验)<br/>三档权限 + MSIX秒开 + local_mad<br/>Notion中途改单 26步闭环 PASS"]
    V20A3 --> V201["v2.0.1-cua-turbo (Phase 8A.4)<br/>仿 OpenAI CUA: 0.05s秒断LLM<br/>多动作批处理 + crop_zoom + 防卡键"]
    V201 --> V202["v2.0.2-harness-hardened<br/>5类TDD边界加固: 交付契约 + JSON防吞<br/>批处理熔断 + LLM瞬态重试"]
    V202 --> V203["v2.0.3-drift-guard<br/>证据先行替身TDD铁律 + 点击前窗口漂移0点击拦截"]
```

---

## Round 1 | `v0.5.1-core`（Phase 1 至 Phase 5.1）：零显存原生引擎、五层底座与去钩子重构

- **时间**：2026-11-28 至 2026-12-01
- **Git 里程碑**：Tag `v0.5.1-core`（提交 `74af65e`，基线 38 文件，+21,364 行）
- **核心技术栈**：
  - **原生引擎层**：C++20、CMake + Ninja、MinGW-w64 GCC 13.1（静态链接 `libgcc` / `libstdc++` / `winpthread`）、Win32 GDI `BitBlt` / `PrintWindow`、Windows UI Automation (`IUIAutomationCacheRequest`)、Win32 `SendInput` + CoreAudio + 剪贴板 `CF_HDROP`、全局低级键鼠钩子 `WH_MOUSE_LL` / `WH_KEYBOARD_LL`、WIC JPEG 编码。
  - **后端编排层**：Python 3.12 (`asyncio`)、`ctypes` C-ABI 绑定、飞书开放平台 WebSocket 长连接 (`lark-oapi`)、`faster-whisper` (CPU INT8 离线语音识别)、DeepSeek 原生多模态 API。
- **本轮遇到的真实问题**：
  1. **独显直连（MUX）显存被截屏偷吃**：宿主机为 RTX 4060 Laptop 8GB，早期方案若引入 PyTorch/CUDA 或在 `deskcore_init()` 预分配 D3D11/DXGI 显存，后台常驻即占用数百 MB 显存，抢占游戏显存。
  2. **MinGW 产出的 DLL 外部依赖脆弱**：动态链接 MinGW 运行时会导致脱离编译环境即报缺失 `libstdc++-6.dll` 等错误。
  3. **多轮视觉定位成本高且脆弱**：早期依赖复杂局部规则与多次 RPC，无法可靠判断操作后画面是否真的发生变化，且在多窗口场景下容易误操作已切走的焦点窗口。
  4. **真人抢占与高危操作安全风险**：自动化执行期间真人突然动鼠标键盘容易与脚本打架；遇到登录、验证码、监考页面或微信/网页发送确认按钮时必须有绝对兜底。
- **架构决策与解决方案**：
  1. **确立 0 MB GPU 显存铁律**：`deskcore_init()` 零启动期 DXGI 分配，`dxgi_capture.cpp` 默认改走纯 CPU 零显存 `GDI BitBlt(SRCCOPY | CAPTUREBLT) -> PrintWindow`；本地语音识别采用 `faster-whisper` CPU INT8，彻底禁绝 PyTorch/CUDA 依赖。
  2. **纯 C-ABI 静态单文件 DLL**：`native/CMakeLists.txt` 强制静态链接运行时并导出 `extern "C" __declspec(dllexport)`，将 `deskcore.dll`（~1053.5 KB）打磨为 0 外部 MinGW DLL 依赖的物理器官。
  3. **双轨五层架构 + 人类让权与红绿灯护栏**：
     - 独立消息泵低级钩子 `takeover_hook.cpp` 实现真人触碰键鼠 `< 0.1ms` 立即让权；
     - 第 4 层护栏区分 `HUMAN_HANDOFF_GATE`（凭据/验证码/监考 0 点击硬停）与 `RED_LIGHT`（发送/删除/高危命令画红框推飞书确认并立即释放坐席锁）。
  4. **Phase 5 / 5.1 去钩子减法**：改用单次多模态 RPC + 10x10 网格 + SIMD MAD 帧差校验；引入 `deskcore_get_volume`、64 位非破坏性焦点核查与 `WebEdgeExecutor` 事前定仓。
- **量化成果**：
  - 后端 GPU 显存严格 **`0 MB`**；
  - Phase 1–4 核心门禁全部通过，完成学习通多页采集与桌面闭环真机验证。

---

## Round 2 | `v0.6.0-desktop-app`（Phase 6）：只读观测总线与零显存桌面控制中心初版

- **时间**：2026-12-01
- **Git 里程碑**：Tag `v0.6.0-desktop-app`（提交 `48ee723` -> `a82f0fd`，14 文件，+2,674 / -28 行）
- **核心技术栈**：
  - Python `RuntimeEventBus`（环形缓冲 500 条 + 凭据正则脱敏）、Tkinter 轻量原型窗口、`urllib` 查询 DeepSeek `/user/balance`、PowerShell 快捷方式脚本 (`Install-DesktopShortcut.ps1`)、多尺寸 `deskpilot.ico`。
- **本轮遇到的真实问题**：
  1. **后台运行像黑盒**：纯命令行运行 `deskpilot.main` 时，用户无法在桌面端直观看到飞书消息流、模型调用耗时/Token 消耗、余额状态，也不能在桌面直接下发指令或审批。
  2. **配置修改易破坏敏感字段**：手动改模型名容易误改 `config.toml` 的注释或覆盖密钥。
  3. **第三方中转 API 余额接口不统一**：部分兼容中转站点没有 `/user/balance` 接口，会直接返回 404 导致报错。
- **架构决策与解决方案**：
  1. **横切只读观测总线 (`deskpilot/telemetry.py`)**：所有层统一向 `RuntimeEventBus` 发射结构化事件，自动脱敏 `sk-*`、飞书密钥与 `owner_open_id`，统计 `flash` / `reasoner` 调用次数与 Token。
  2. **无损定点回写 (`update_deepseek_models`)**：改写 `config.toml` 时按行定点替换模型名，100% 保留原有注释与密钥字段。
  3. **余额查询优雅降级 (`deskpilot/ui/balance.py`)**：识别官方接口 JSON 与中转站 404，降级为 `supported=False` 而不抛异常。
  4. **本地直发共用流水线 (`submit_local_command`)**：桌面输入框与手机飞书进入同一条编排管线，实现双向状态同步。
- **量化成果**：
  - `tests/test_phase6_desktop_ui.py` **6/6 PASS**，生成桌面快捷方式 `DeskPilot.lnk`，保持 **`0 MB`** 显存。

---

## Round 3 | `v0.7.0-ipc-backend`（Phase 7A）：前后端 C/S 解耦、本机 IPC 与零闪黑框治理

- **时间**：2026-12-01
- **Git 里程碑**：Tag `v0.7.0-ipc-backend`（提交 `b342527` -> `3b25617` -> `f9e512d`，16 文件，+2,068 / -292 行）
- **核心技术栈**：
  - 本机回环 WebSocket 服务 (`websockets`, `127.0.0.1` + 随机 Token 鉴权、协议 `v1` Command Pattern)、Win32 `CREATE_NO_WINDOW` 标志、只读诊断镜像 (`logs/ui_state_snapshot.json` 与 `logs/ui_events.jsonl`)、MSIX 本机 ChatGPT 桌面端 (`ChatGPT.exe`) 路由。
- **本轮遇到的真实问题**：
  1. **每 8 秒疯狂闪烁黑框**：在无控制台的 `pythonw.exe` 模式下定时调用 `nvidia-smi` 检查显存，Windows 每 8 秒弹出又关闭一个 cmd 黑窗，严重干扰日常使用。
  2. **UI 与后端强耦合且难以诊断**：Python Tkinter 与异步后端揉在一个进程里，不仅界面粗糙，而且无法支撑独立高性能原生桌面客户端，也缺少可供外部架构师离线审计的实时遥测快照。
  3. **长耗时 IPC 指令阻塞控制通道**：同步等待指令执行会卡死同连接上的 `get_snapshot` / 审批按钮回调。
  4. **多智能体路由误判**：提示词里出现普通文件名时，旧正则误将其当成操作 DeskPilot 自身代码库。
- **架构决策与解决方案**：
  1. **根治闪黑框**：在 `_query_process_vram_mb()` 与全部子进程调用强制注入 `subprocess.CREATE_NO_WINDOW`（`0x08000000`）。
  2. **本机 C/S WebSocket IPC 门面 (`deskpilot/ipc_server.py`)**：仅监听 `127.0.0.1`、强制 Token 校验（错误 Token 拒绝 `4001`）、所有命令改用 `asyncio.create_task` 异步并发分发。
  3. **常驻全脱敏只读诊断镜像 (`DiagnosticMirror`)**：实时刷盘 `logs/ui_state_snapshot.json` 与 `logs/ui_events.jsonl`，打通「真机运行 -> 架构师只读遥测审计」的高效排障闭环。
  4. **统一智能体切换配置**：新增 `[agent].default_agent` 与 `ChatGPTDesktopController`，收紧仓库判定条件消除误触发。
- **量化成果**：
  - `tests/test_phase7a_ipc_agent.py` **5/5 PASS**，0 闪框、0 密钥泄露、**`0 MB`** 显存。

---

## Round 4 | `v0.8.0-qt6-desktop`（Phase 7B）：原生 C++20 Qt 6.9.3 浅色毛玻璃桌面客户端

- **时间**：2026-12-01
- **Git 里程碑**：Tag `v0.8.0-qt6-desktop`（提交 `6e1900e` -> `3eaf317`，34 文件，+2,936 / -21 行）
- **核心技术栈**：
  - **前端客户端**：C++20、Qt 6.9.3 (`Widgets` / `WebSockets` / `Svg` / `Network`)、CMake + Ninja + MinGW-w64 GCC 13.1、`windeployqt` 独立打包、Win11 DWM Acrylic / Mica API (`WinBackdrop`)、外置可热改 `light_glass.qss` 皮肤、9 枚 SVG 矢量图标。
  - **客户端架构**：`IpcProtocol` (DTO) -> `IpcClient` (指数退避重连) -> `DaemonManager` (静默托管后端) -> `AppController` (Mediator) -> `ChatMessageModel` / `ChatBubbleDelegate` / `MainWindow`。
- **本轮遇到的真实问题**：
  1. **Tkinter 桌面端观感粗糙且响应受 Python GIL 限制**：与 Win11 原生现代视觉风格格格不入，也不便做系统托盘、无边框缩放与复杂实时交互控件。
  2. **多开冲突与托盘唤醒**：重复双击快捷方式容易拉起多份客户端互相抢占配置与后端。
- **架构决策与解决方案**：
  1. **独立原生 Qt6 客户端 (`desktop_qt/` -> `dist_qt/DeskPilot.exe`)**：完全通过 Phase 7A 的本机 WebSocket IPC 与后端通信，实现前后端彻底解耦。
  2. **Win11 原生质感与单实例**：封装 `WinBackdrop` 实现浅色半透明毛玻璃与无边框 8 向拖拽缩放；通过 `QLocalServer` 保证全局单实例，二次启动自动唤醒已有窗口。
  3. **一键编译部署脚本**：新增 `scripts/Build-DesktopQt.ps1` 自动执行 CMake/Ninja 编译、`windeployqt` 依赖拷贝与资源外置，并将 `DeskPilot.lnk` 正式切换指向 `dist_qt\DeskPilot.exe`。
- **量化成果**：
  - `tests/test_phase7b_qt_client.py` **3/3 PASS**；编译 0 告警，`DeskPilot.exe` 独立可运行，后端仍维持 **`0 MB`** 显存。

---

## Round 5 | `v0.8.1-live-steer`（Phase 7C）：真机高压打磨、Live Steering、零孤儿退出与开机自启

- **时间**：2026-12-01 至 2026-12-02
- **Git 里程碑**：Tag `v0.8.1-live-steer`（提交 `90ae445` -> `3f82051` -> `35676e2` -> `23612b2` -> `cfae13a` -> `9a3416f` -> `f7810de`，多次真机闭环迭代）
- **核心技术栈**：
  - Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)、`--parent-pid` 看门狗、`daemon.pid` + `psutil` 孤儿清理、Windows Task Scheduler (`Register-AutoStart.ps1`)、多层安全门禁 (`guardrails.py`)、Qt6 审批清除与瞬隐退出事件链。
- **本轮遇到的真实问题（全部来自微信/飞书真机实测）**：
  1. **免密登录界面被过度拦截**：微信记住账号后的「进入微信」免密按钮被当成密码登录直接 0 点击硬停；点击「进入微信」后弹出「正在进入」小过渡窗，旧逻辑又把小窗昵称当成主窗提前抢跑。
  2. **中途改单与审批条残留**：主人在任务等待审批时发新指令改主意，旧审批卡片未取消、Qt 顶部红色审批条滞留、新旧草稿文本拼在一起导致错发。
  3. **被遮挡窗口截图抓错画面**：微信盖在 DeskPilot 上方时，按窗口矩形截屏抓到的其实是微信像素。
  4. **假退出与孤儿后端进程幽灵残留**：点击窗口右上角 `×` 只是最小化到托盘；真退出时 `AppController` 过早断开 WebSocket 导致 `service_stop` 没发出，`QProcess::terminate()` 对无窗口 `pythonw.exe` 无效，`ipc_server.stop()` 偶发卡死 `wait_closed()`，留下孤儿 Python 进程继续连着飞书。
- **架构决策与解决方案**：
  1. **风控分层与过渡窗句柄交接**：将登录场景细分为 `HARD_HANDOFF` / `CREDENTIAL_EDIT` / `ACCOUNT_SWITCH_ONLY`；免密点击后立即释放坐席锁并轮询等待真实主窗 HWND 交接，过滤过渡加载态。
  2. **实时改单 (Live Steering) 与幂等覆写**：新增 `cancel_pending_approvals` + `approval_cleared` 事件跨端秒收审批条；输入动作全面支持 `clear_input` / `replace=True` 幂等覆写与草稿双清；将「控制指令」与「消息正文」彻底拆分。
  3. **防遮挡定向截屏（不动底层 GDI）**：严禁在底层 `dxgi_capture.cpp` 全局自动切 `PrintWindow`（避免隐藏右键菜单/`#32770` 弹窗并破坏 Qt 毛玻璃），改由第 2 层短暂持有 `DesktopSeatLock` 置顶目标窗后再抓图。
  4. **四重零孤儿进程闭环 + 瞬隐真退出**：
     - Qt `DaemonManager` 绑定 Win32 Job Object（父进程崩溃/退出由内核强杀子进程）；
     - 后端新增 `--parent-pid` 看门狗与 `logs/daemon.pid` 启动期清理旧孤儿；
     - 独立出「后台托盘」按钮 (`WinTrayBtn`)，点 `×` 时 `closeEvent` 立即 `hide()` -> 刷出 `service_stop` -> `qApp->quit()`，`ipc_server.stop()` 设 `0.25s` 有界超时；
     - 升级 `Register-AutoStart.ps1` 默认自启 `dist_qt\DeskPilot.exe --start-minimized`。
- **量化成果**：
  - 飞书一句指令 **28 秒** 全链路真机完成微信免密进主窗 -> DeskPilot 无遮挡置顶截屏 -> 红框审批 -> `Alt+S` 发图回执；
  - 退出后 **0 孤儿残留进程**，全量 **43/43 门禁 PASS**，**`0 MB`** 显存。

---

## Round 6 | Step 0（Win11 深色托盘修复与文档治理铁律确立）

- **时间**：2026-12-02 14:24 至 15:19
- **Git 里程碑**：提交 `fa8d4f2` + `cf91be6`（已合入 `main`）
- **核心技术栈**：Qt6 `QStyleFactory::create("Fusion")` + 显式浅色 `QPalette`、仓库级 `AGENTS.md` 规范自动发现机制。
- **本轮遇到的真实问题**：
  1. **Win11 深色模式下托盘右键菜单黑底深字看不清**：Qt 6.9.3 的 `windows11` 风格强制把托盘弹窗菜单渲染为系统暗色背景，与浅色 QSS 深色文字冲突。
  2. **跨对话/切换模型文档漂移**：前期部分计划书曾落在 C 盘 `.gemini` 临时脑区，切换模型或新开对话后容易找不到最新规划与交接文档。
- **架构决策与解决方案**：
  1. 为托盘 `QMenu` 强制挂载 `Fusion` 风格与浅色 `QPalette`，不受系统深浅主题干扰。
  2. 确立全仓库文档治理铁律并写入根目录 [`AGENTS.md`](AGENTS.md) 与 [`docs/WORKFLOW.md`](docs/WORKFLOW.md)：**严禁在 C 盘生成任何项目文档**，固定 `plan/`（路线规划）、`交接/`（交接台账）、`docs/`（架构与工作流）、`CHANGELOG.md`（版本演进史）与 `README.md` 五分区，确保任何新模型无缝继承。

---

## Round 7 | `v2.0.0-alpha`（Phase 8A + 8A.1 精修）：推倒旧规则机，重构为通用电子设备专家系统

- **时间**：2026-12-02 15:41 至 15:56
- **Git 里程碑**：分支 `feat/v2-expert-harness`，提交 `27d8a1b` + 精修 `3d7ded4`（净减负 **`-11,659` 行**！）
- **核心技术栈**：
  - **控制物件抽象层 (`deskpilot/devices/`)**：`DeviceDriver` 抽象接口、`WindowsDesktopDriver`（10+ 原子工具、`0..1000` 归一化坐标、`effect_mad` 动作前后帧差、UIA 控件坐标注入）、`app_catalog.py` 动态扫描已安装应用。
  - **通用 Computer-Use Harness (`deskpilot/harness/`)**：`HarnessLLMClient`（OpenAI 原生多模态 `tools` + `image_url`，`deepseek-flash` 快思考 / `deepseek-v4-pro` 慢思考升级双档）、`ComputerUseAgent`（置顶工作记忆锚点、滑动双帧视觉窗口、Live Steering 2.0 异步信箱、四维诊断落盘 `logs/v2_runs/<run_id>/`）、`GuardrailMiddleware`（工具级第 4 层安全中间件）、`DesktopSeatScheduler`、`ConversationMemory`。
- **本轮遇到的真实问题与战略拐点**：
  1. **旧 v1 规则状态机进入维护死胡同**：给微信、学习通、ChatGPT、Antigravity 分别写专属适配器（`adapters/`、`stage_runner.py`、`blackboard.py`、`domain_executors.py` 等超 1.4 万行规则），每换一个陌生软件（如 Notion、剪映、Excel）就彻底失灵，无法泛化。
  2. **缺少可定位短板的诊断体系**：任务失败时难以分辨究竟是「看不懂画面（视觉定位）、选错动作（策略）、记不住要求（记忆），还是点击没点生效（执行）」。
  3. **Phase 8A 初版提交后架构师审计又捕获 5 项隐患**：首步提示词未附 UIA 归一化坐标、`run_shell` 结果在 220 字即被截断、`v4-pro` `max_tokens=1024` 容易截断思考链、后台任务无异常兜底、记事本按回车误触聊天红灯。
- **架构决策与解决方案**：
  1. **保留黄金底座，彻底退役 v1 规则引擎**：完整保留 `deskcore.dll`、`desktop_qt/`、`gateway_feishu.py`、`asr_local.py`、`ipc_server.py`、`telemetry.py`、`config.py`、`guardrails.py`；果断删除 15 个旧规则文件与旧规则测试，代码库净瘦身 **11,659 行**。
  2. **转向「控制物件 + 通用多模态 Harness + 自我体系」三支柱**：模型直接看 1280px 截图 + UIA 归一化坐标 `@(nx, ny)`，自主组合鼠标/键盘/窗口/Shell/等待/交付原子工具，无需为任何陌生软件写专属适配器。
  3. **四维诊断落盘**：每次任务自动落盘 `logs/v2_runs/<run_id>/`（含 `trace.jsonl`、`step_XX.jpg`、红色十字准星落点图 `step_XX_click.jpg`、`summary.json`）。
  4. **精修提交 `3d7ded4` 一次性闭环 5 项审计问题**：首步注入 `format_uia_brief`、`pro` 放宽至 `4096` tokens、后台协程异常主动推送飞书告警、基于窗口特征 `_is_messaging_or_submit_surface` 区分普通编辑器回车与通信/提交窗红灯。
- **量化成果**：
  - 新增统一门禁 `tests/test_v2_expert_harness.py`（4/4 PASS），叠加原有底层门禁全部通过，后端 **`0 MB`** 显存。

---

## Round 8 | `v2.0.0-alpha`（Phase 8A.2 + 边界精修）：实验 #1 四维复盘、进展驱动状态机与 Qt6 单步控制面板

- **时间**：2026-12-02 16:45 至 18:05
- **Git 里程碑**：分支 `feat/v2-expert-harness`，提交 `679ca4d` + 精修 `77cde87`（待真机实验 #2 验收后合并 `main`）
- **核心技术栈**：
  - OpenAI 规范真多轮 `assistant(tool_calls) -> tool(tool_call_id)` 对话历史、纯 Python 分页读文件工具 `read_text_file`、三类无进展通用检测器与异步门控状态机 (`asyncio.Event`)、Qt 6.9.3 实时思考与单步控制面板 (`AgentRunPanel` + `agent_step` / `agent_control` / `set_step_mode` IPC 扩展)。
- **本轮遇到的真实问题（真机陌生软件诊断实验 #1：`run_20261202_164541_ff0496`，任务为读取交接文档去 Notion 写总结）**：
  1. **实验 #1 在第 25 步触顶失败，四维 Trace 1 分钟精准锁定 3 个 Harness 机制短板**：
     - **伪多轮对话导致模型失忆死循环**：`_build_messages()` 之前把历史拼成连续 3 条 `user` 消息，缺少真实 `assistant(tool_calls) -> tool` 轮次，且 `run_shell` 读 6006 字交接文档虽 `rc=0` 成功却被 1400 字静默截断，导致 `deepseek-flash` 从第 8 步到第 24 步连续 **18 次重复执行同一条 `Get-Content`**；
     - **进展检测盲区**：`run_shell` 的 `effect_mad=None` 永不计入停滞，18 次死循环里 `stagnant_steps=0`、`pro_calls=0`（`deepseek-v4-pro` 一次都没被唤醒破局）；
     - **固定 25 步一刀切 + 缺少实时可视化控制**：复杂真实任务不该靠死步数截断，且桌面端看不到模型每一步的思考与下一步计划，也无法单步放行或随时中止。
  2. **Phase 8A.2 首稿 (`679ca4d`) 经架构师逐行审计又捕获 4 项高危边界问题**：
     - 第 2–9 步消息序列出现 `system -> assistant` 缺少开场 `user`（DeepSeek API 400 风险）；
     - `res.summary[:3400]` 把 `run_shell` 3500 字之后的截断提示和 `read_text_file` 默认 4000 字尾部一并二次切掉；
     - LLM 思考期间点击「停止任务」在 `auto` 模式下返回后仍会多执行一步工具；
     - `light_glass.qss` 缺失按钮 `:checked` 与 `:disabled` 样式。
- **架构决策与解决方案**：
  1. **真多轮工具对话 + 严格角色交替**：最近 8 步严格构造 `system -> user -> (assistant(tool_calls) -> tool)* -> user`，仅最新 2 帧携带图片，每步保留最多 `6500` 字彻底消除二次静默截断。
  2. **新增 `read_text_file` 原子工具**：纯 Python UTF-8 分页读取（默认 `3000` 字，返回 `total_chars` / `next_offset` / `eof`），`run_shell` 超 `3000` 字附显式截断提示引导分页读取。
  3. **废弃固定 25 步，升级为「进展驱动状态机」**：安全上限提至 `80` 步；统一检测重复调用签名、连续相同文本输出哈希、`effect_mad < 0.8` 与报错——重复即在 `tool` 返回追加警示，连卡 2 步自动升级 `deepseek-v4-pro` 破局，连续 4 步无进展自动挂起为 `paused_no_progress` 等待主人纠偏/单步/继续/停止。
  4. **Qt 6.9.3 新增「专家运行与单步控制面板」(`AgentRunPanel`)**：实时渲染运行状态胶囊、步数/无进展计数/模型档位、思考摘要与下一步动作预览；支持 `自动` / `单步放行` 实时切换（含清晰蓝底选中态与灰态禁用反馈）及 `▶ 单步放行` / `⏩ 继续` / `⏸ 暂停` / `⏹ 停止任务`（点击停止后即使 LLM 正在思考也保证 0 额外工具执行）。
- **量化成果**：
  - 全量门禁复测通过（`--check`、`test_v2_expert_harness.py` 4/4、`test_phase7b_qt_client.py` 3/3、`test_phase6_desktop_ui.py` 6/6），`DeskPilot.exe`（533.9 KB）0 告警部署，0 密钥/构建产物入库，**`0 MB`** GPU 显存。

---

## Round 9 | `v2.0.0-alpha`（Phase 8A.3 终验闭环）：三档访问权限、MSIX 秒开、竞态抢占与局部 ROI `local_mad`

- **时间**：2026-12-02 18:25 至 2026-12-03 14:05
- **Git 里程碑**：分支 `feat/v2-expert-harness`，提交 `8c85b0f` -> `c930acf` -> `3fc5c80`（准备 `--no-ff` 合并 `main` 并发布 Tag `v2.0.0-alpha`）
- **核心技术栈**：
  - 三档访问权限治理（`strict` / `auto_approve` / `full_access` + `config.toml` 无损定点回写 + Qt6 顶栏 `PermModeCombo` 红框高亮 + 飞书 0-token 快捷切换）、Windows MSIX/Store 通用扫描（静默 `Get-StartApps` + `explorer.exe shell:AppsFolder\...`）、DPI 感知原生高清截屏工具 `save_screenshot`、纯 CPU Pillow 局部 ROI 帧差 `compute_roi_mad`（`local_mad`）与导航快捷键精准进展判据。
- **本轮遇到的真实问题（连续 4 轮真机科学诊断实验 #2 至 #5）**：
  1. **实验 #2（`run_20261202_182554_10bb31`，79 步首次自主跑通 Notion 并交付产物）暴露 3 个痛点**：
     - **6 次莫名红灯审批**：`guardrail_middleware.py` 将快捷键说明写死为 `"发送快捷键 ..."`，护栏命中 `"发送"` 二字，把 `Escape`、`Ctrl+A` 全判红灯审批；
     - **找 Notion 绕了 33 步**：本机 Notion 为微软商店 MSIX/Appx 应用，`AppCatalog` 未扫描 `Get-StartApps`；
     - **截图右边缘裁切 1/3**：缺少专用截图工具，模型手写的 `.NET PrimaryScreen.Bounds` 未做 DPI 感知。
  2. **实验 #3（`run_20261202_190534_af9431`，1 步秒开 Notion + 0 误审批）暴露 3 个深层 Bug**：
     - **中途改单竞态吞单**：纠偏消息在 Step 9 调用 `v4-pro`（耗时 32s）后 0.1s 到达，返回后未检查 `_steering_queue` 非空而执行过时滚轮，触发 `paused_no_progress` 时 `_gate_event.clear()` 清掉了唤醒信号；
     - **滚轮传参位置倒置**：`windows_desktop.py` 将 `(px, py, delta)` 位置传入 `core.scroll(delta, x, y)`，鼠标飞到屏幕外负坐标还反向滚动；
     - **单按 `Escape` 拒收**：未透传 `allow_esc=True` 被 `deskcore.dll` 拦下。
  3. **实验 #4（`run_20261203_132806_e82167`，1 步秒开 + 滚轮丝滑 + 插话成功抢占）暴露 1 个通用视觉盲区**：
     - **1 像素文字光标盲区**：第 11–12 步点击正文并按 `Ctrl+End` 其实已把光标 `|` 放到文末 `原则|`，但 1 像素宽光标在 2560x1600 全屏下 `effect_mad` 仅 `0.02 < 0.8`，被误判无进展，诱使模型怀疑自己原地反复点击并触发自动暂停。
- **架构决策与解决方案**：
  1. **三档访问权限模式 + 彻底修复快捷键误报 (`8c85b0f`)**：将 `"发送快捷键"` 改为 `"触发快捷键"` 并收紧聊天窗口标题识别；落地 `strict` / `auto_approve` / `full_access` 三档权限（`full_access` 跳过红灯弹窗与启发式拦截，**始终保留物理真人键鼠 `<0.1ms` 接管锁**），Qt6 客户端（543.1 KB）新增醒目 `PermModeCombo` 下拉切换。
  2. **控制物件补强 (`8c85b0f` + `c930acf`)**：`AppCatalog` 接入静默 `Get-StartApps` 缓存实现全 Windows MSIX 应用 1 步秒开；新增第 12 项原子工具 `save_screenshot`（真实 PNG 转码、全屏无裁边）；修正 `core.scroll(delta=delta, x=px, y=py)` 与 `Escape allow_esc=True`。
  3. **Live Steering 2.0 竞态抢占 (`c930acf`)**：LLM 返回后立即检查 `_steering_queue` 丢弃过时计划；进入 `paused_no_progress` 与 `_wait_for_gate` 清事件前双重防挂起保护。
  4. **局部 ROI 帧差 `local_mad` + 光标/导航进展判据 (`3fc5c80`)**：纯 CPU Pillow 计算落点周围 `320x160` 区域 `local_mad`（0 MB 显存），非重复 `Ctrl+End` 等导航键与 `local_mad >= 0.4` 的点击不再误判停滞，并补齐通用编辑器定位即输入提示词规范。
- **量化成果（真机实验 #5 终验：`run_20261203_135413_96e2da`）**：
  - **陌生软件（零适配器）+ 中途改要求 + 真实产物全链路 PASS**：总步数由 79 步压缩至 **26 步**（`flash=22 / pro=4`），Step 4 **1 步秒开 Notion**，Step 13 `local_mad=5.33`（全屏 `0.27`）精准捕获光标定位，Step 20 成功写入中途要求「下一步将演进为 v2.0 通用专家系统」，真实交付 Markdown 备份与高清截图；
  - 全量 5 大门禁套件（26/26 项）全部 PASS，`0` 密钥/编译产物入库，后端严格维持 **`0 MB`** GPU 显存。

---

## Round 10 | `v2.0.1-cua-turbo`（Phase 8A.4）：借鉴 OpenAI CUA (`openai-cua-sample-app`) 五项核心机制升级

- **时间**：2026-12-03 14:15 至 14:38
- **Git 里程碑**：基线 `v2.0.0-alpha`（`7f1a2f7`，已合入 `main` 并推送 GitHub）；特性分支 `feat/v2-cua-turbo` 提交 `6626561` + 精修 `921b424`（准备 `--no-ff` 合并 `main` 并发布 Tag `v2.0.1-cua-turbo`）
- **核心技术栈**：
  - 并发竞态中断 `await_active` (`asyncio.wait(..., FIRST_COMPLETED)`)、单回合多工具批处理（`MAX_TOOL_CALLS_PER_TURN = 5` + 严格 1:1 `tool_call_id` 占位配对）、纯 CPU Pillow 局部无损放大镜 `crop_zoom`、带魔数签名 `0x41475901` 与 `GetAsyncKeyState` 过滤的 `release_stuck_modifiers()`、`build_sanitized_child_env()` 子进程凭据隔离、`find_window_strict()` 自身窗口防撞名过滤。
- **本轮针对的真实痛点（来自实验 #5 观察与源码对标 OpenAI `openai-cua-sample-app/python-app/app`）**：
  1. **思考期中断延迟高**：`deepseek-v4-pro` 单次推理可达 10–30 秒，此前点「停止」或发 Live Steering 必须等当前 HTTP 请求返回才生效；
  2. **单回合只能执行 1 个动作**：放光标 + `Ctrl+End` + 写入被迫拆成 3–4 轮 API 往返；
  3. **小字与细光标模糊**：1280px 缩放全屏图缺少局部原分辨率放大能力；
  4. **纵深安全与窗名撞车**：强停时潜在卡键风险、子进程继承敏感环境变量、以及实验 #5 Step 24 中 Notion 页面标题含 `DeskPilot` 导致 `save_screenshot(scope="window")` 误截了自身 Qt 控制中心；
  5. **首稿审计额外捕获 1 项物理钩子陷阱**：初版 `release_stuck_modifiers()` 未给 `SendInput` 写入 `DESKCORE_MAGIC_EXTRA_INFO (0x41475901)` 且无条件派发 `LWin` 抬键，会导致 `deskcore.dll` 的 `takeover_hook` 在每次任务结束时自触发真人接管锁。
- **架构决策与解决方案**：
  1. **`await_active` 0.05 秒飞行中秒断 LLM (`6626561`)**：`request_stop()` 与 `inject_steering()` 置位 `_interrupt_event`，立即取消在途 LLM 协程，实测 5 秒阻塞调用在 `< 0.5s` 内秒断停止或立刻转向；
  2. **单回合多动作批处理 + 第 13 项原子工具 `crop_zoom` (`6626561`)**：单回合支持最多 5 条连续动作，中途被停止/纠偏/拦截自动为未执行 `tc.id` 补齐占位 `role="tool"` 保持协议 100% 合法；`crop_zoom(x1,y1,x2,y2)` 原分辨率裁剪放大后自动附带下轮观察；
  3. **带魔数签名按需放键 + 子进程环境隔离 + 防撞自身窗 (`6626561` + `921b424`)**：`release_stuck_modifiers()` 仅对 `(GetAsyncKeyState(vk) & 0x8000) != 0` 的按下键派发带 `0x41475901` 魔数与 `KEYEVENTF_EXTENDEDKEY` 的抬起事件（无卡键发 0 事件，永不自触发接管锁）；`run_powershell_utf8()` 剥离全部敏感环境变量；`find_window_strict()` 非显式点名时自动排除 `"DeskPilot 桌面控制中心"`。
- **量化成果**：
  - 全量 26 项门禁（`--check` + 5 套测试）全部 PASS，13 项设备原子工具完备，0 密钥/构建产物入库，后端严格维持 **`0 MB`** GPU 显存。

---

## Round 11 | `v2.0.2-harness-hardened`：Phase 8B 前 5 类 TDD 边界故障加固

- **时间**：2026-12-03 15:30 至 15:48
- **Git 里程碑**：基线 `v2.0.1-cua-turbo`（`cb97e81`，已合入 `main` 并推送 GitHub）；特性分支 `fix/v2-harness-hardening` 提交 `795e58f`（准备 `--no-ff` 合并 `main` 并发布 Tag `v2.0.2-harness-hardened`）
- **核心技术栈**：
  - TDD 失败案例驱动加固（`Red -> Fix -> Green`）、双条件交付意图推断 `_goal_expects_deliverables()` 与磁盘实况交叉核验、强类型 `LLMToolCall.parse_error` 拦截、单回合批处理失败熔断（`set -e` 语义 + 1:1 `tool_call_id` 占位配对）、`_create_with_retry()` 有界指数退避瞬态重试。
- **本轮针对的 5 类隐蔽边界漏洞（防止未来 Phase 8B 录进假成功经验与污染轨迹）**：
  1. **虚报不存在文件或 0 字节空文件**：模型调用 `finish(deliverable_paths=["不存在.md"])` 或落盘 0 字节空文件、或错传单字符串路径时，旧代码静默跳过直接报 `finished`；
  2. **必交文件任务传空列表 `deliverable_paths=[]` 溜过校验**：用户明确要求保存/导出/截图发我，模型却传 `[]`，旧代码因不感知任务交付契约而直接放行；
  3. **工具参数 JSON 截断被静默吞成 `{}`**：`llm_client.py` 遇 `JSONDecodeError` 回退 `{}`，曾造成真机 `keyboard_input {}` 假成功，甚至可能让畸形 `finish` 绕过交付校验；
  4. **多动作批处理前序失败仍盲目续跑**：同批次 `[run_shell(失败), finish()]` 遇到第 1 条报错仍可能继续执行后续动作；
  5. **LLM 单次网络抖动导致整单崩溃**：跑了 20 步的任务遇一次 `TimeoutError`/`429`/`502` 即全盘作废。
- **架构决策与解决方案**：
  1. **交付契约校验 (`agent_loop.py`)**：新增 `_goal_expects_deliverables(goal, steerings)`（需同时命中保存/导出/发我动词与文件/截图/报告/扩展名名词，只读文件/查时间/纯文字及最新 steering 取消交付均 0 误伤）+ `require_deliverables` 显式参数；拦截不存在路径、0 字节文件与漏填必交文件，并区分「产出目录为空」与「已产出文件忘了填入路径」明确写回 `role="tool"` 让模型自修；
  2. **非法 JSON 零容忍 (`llm_client.py` + `agent_loop.py`)**：`LLMToolCall.parse_error` 捕获所有 `JSONDecodeError` 与非 `dict` 参数，执行任何工具前强制拦截并要求模型重发合法 JSON；
  3. **批处理失败即刻熔断 (`agent_loop.py`)**：同批次任一工具解析失败、`finish` 被拒或 `not res.ok`，立刻熔断后续动作并补齐剩余 `tool_call_id`；
  4. **瞬态重试 (`llm_client.py`)**：`_create_with_retry()` 默认最多 2 次指数退避重试超时/连接/429/5xx，400/401/403 立即抛出，`CancelledError` 立即透传保持 `await_active` 秒断。
- **量化成果**：
  - TDD `3i`–`3o` 全套失败案例先复现旧缺陷再全部转绿，全量 6 套 26 项门禁 **100% PASS**，0 密钥/构建产物入库，后端 **`0 MB`** 显存。

---

## Round 12 | `v2.0.3-drift-guard`：确立「证据先行 + 替身必然复现」工作流铁律与窗口漂移防盲点加固

- **时间**：2026-12-03 15:53 至 16:40
- **Git 里程碑**：工作流铁律固化 `97941b1`（`main`）；特性分支 `fix/v2-window-drift-guard` 提交 `6db10fa`（准备 `--no-ff` 合并 `main` 并发布 Tag `v2.0.3-drift-guard`）
- **核心技术栈**：
  - 离线替身 Fault-Injection TDD（`_DriftMockCore` 纯内存模拟窗口切换与模态弹窗，0 真实 API、0 真实桌面点击）、`ObservationFrame` 截屏前台指纹（`foreground_hwnd` / `foreground_title`）、坐席锁内点击前实时前景句柄核验 + 锁外全屏画面刷新与批处理熔断、`verify_before_commit_async` `expected_title_substr` 防漂移补齐。
- **本轮针对的真实风险（严格先查源码证据 -> 再用替身红灯复现）**：
  1. **工作流制度化需求**：无真机日志场景下发现潜在边界漏洞时，严禁凭函数名猜或直接改生产代码；必须将「先找源码证据（区分已复现与读代码推测）-> 离线替身必然复现红灯 -> 再决定通用改法并转绿沉淀」固化为团队永久铁律；
  2. **截图到点击间的前台窗口漂移盲点（Stale-Observation Blind Click）**：源码逐行追踪证实，`observe_screen(scope="full")` 未记录前台 `hwnd`、`execute_tool("mouse_click")` 硬编码 `expected_hwnd=0` 零检查直接 `core.click(px, py)`，且红灯审批后的 `verify_before_commit_async` 仅传 `original_window_title` 导致 3 个标题/按钮校验分支全部跳过；旧代码跑离线替身 `3p` 当场复现红灯 `got core.clicks=[(500, 500, 'left')]`。
- **架构决策与解决方案**：
  1. **工作流铁律全仓库落盘 (`97941b1`)**：将四步 Fault-Injection TDD 规范写入 `docs/WORKFLOW.md`、`AGENTS.md` 与 `交接/IMPLEMENTATION_PLAYBOOK.md`；
  2. **设备层点击前实时前台漂移拦截 (`6db10fa`)**：
     - `ObservationFrame` 记录截屏瞬间真实 `foreground_hwnd` / `foreground_title`；
     - `mouse_click`、`mouse_drag`、带坐标 `(x, y)` 的 `keyboard_input` 在进入 `acquire_desktop_seat` 后、下发鼠标前实时比对当前前台 `hwnd`；若切到 B 窗口或弹出新模态对话框则 **0 点击中止**，退锁后立即刷新最新全屏画面返回 `ok=False` 触发批处理熔断交回模型重算；
  3. **红灯后置校验补齐 (`6db10fa`)**：`guardrail_middleware.py` 调用 `verify_before_commit_async` 补传 `expected_title_substr=obs.window_title`（非 `"桌面全屏"` 时）。
- **量化成果**：
  - 离线替身 `3p`（A->B 切窗、A 弹新对话框、A 未漂移正例）严格先红灯复现再全部转绿（漂移时 `len(core.clicks) == 0`），全量 6 套 26 项门禁 **100% PASS**，`SECURITY_OK`，后端 **`0 MB`** GPU 显存。

---

## 下一阶段预告（详见 [`plan/v2_expert_system_plan.md`](plan/v2_expert_system_plan.md)）

- **Phase 8B（自我体系与经验库反思，立即启动）**：上线 `deskpilot/self_system/skill_memory.py`（`memory/skills/*.md` 场景自动召回 + 纠偏/破局后自动反思沉淀）、`deskpilot/self_system/trajectory_recorder.py`（`outputs/trajectories/` 全脱敏 SFT 黄金轨迹 + Live Steering DPO 偏好对录制 + 硬隐私闸门），以及 Qt6 客户端「经验库 / 轨迹采集」显式开关与只读遥测展示。
- **Phase 9（数据飞轮与多设备扩展）**：基于个人真实操作轨迹蒸馏微调本地开源 7B 视觉小模型（按需加载 + 一键释放显存），并复用 `DeviceDriver` 抽象向 Android ADB / 浏览器 CDP 扩展。
