# DeskPilot：手机远程语音/图文操控电脑的多任务桌面 Agent 架构设计（v4 / v0.6.0 演进版）

> [!IMPORTANT]
> **全局不可违背的工程铁律**：
> 1. **独立仓库与本地 C++20 工具链**：项目位于 `E:\deskpilot`（Git 远端 `git@github.com:12YYY-DD/deskpilot.git`）。本机具备 `D:\QT\Tools\CMake_64\bin\cmake.exe`、`D:\QT\Tools\Ninja\ninja.exe` 与 `D:\QT\Tools\mingw1310_64\bin\g++.exe`（GCC 13.1 C++20），底层引擎采用 **C++20 静态链接运行时 + `extern "C"` 纯 C-ABI 导出 `deskcore.dll`**，与 Anaconda Python 3.12 (`E:\Anaconda\Anaconda3\envs\deskpilot\python.exe`) `ctypes` 100% 二进制兼容，**0 外部 MinGW DLL 依赖**。
> 2. **`0 MB` GPU 显存常驻原则**：全程严禁在常驻环境引入 PyTorch/CUDA 或 GPU 硬件渲染桌面框架（如 Electron/WebView2/QtWebEngine）；本地语音转写采用 `faster-whisper` CPU `INT8`，原生截屏默认采用纯 CPU `GDI BitBlt(SRCCOPY | CAPTUREBLT)` -> `PrintWindow`（启动不预分配 D3D11/DXGI 显存），桌面控制中心采用纯 CPU GDI `tkinter`/`ttk`，确保 RTX 4060 Laptop 8GB 显存（含独显直连 MUX 模式）100% 留给大型 3D 游戏。
> 3. **红绿灯与合规安全红线**：
>    - **绿灯自动放行**：窗口聚焦、三级应用调动、浏览导航、截图归档、原子草稿粘贴（不按提交回车）、安全系统查询/音量调节；
>    - **红灯强制确认（`RED_LIGHT`）**：点击「发送 / 提交 / 删除 / 付款」、聊天/表单输入态回车（`Enter` / `Ctrl+Enter` / `Alt+S`）、高危系统 Shell 命令（关机/重启/删除/格式化/强杀进程）、ChatGPT 网页发送，必须画红框推飞书交互卡片（桌面控制中心同步弹出内嵌审批条）并**立即释放 `DesktopSeatLock`**，获批后经 `verify_before_commit_async` 或附件/文本签名二次核验未漂移方可执行；
>    - **人工接管硬门禁（`HUMAN_HANDOFF_GATE`）**：遇到登录过期、扫码登录、滑块/图形验证码（CAPTCHA / Turnstile / reCAPTCHA / hCaptcha）、闭卷监考/限时测验，**严禁任何绕过或代考尝试**，立即以 `0` 点击停机并截图推送飞书交由真人处理。
> 4. **密钥与输出规范**：严禁读取打印或提交私有 `config.toml` 中的密钥；所有运行期与工具生成产物统一归口至 `E:\deskpilot\outputs\` 四大专属分区；桌面事件总线与日志处理器强制执行敏感键与 `Bearer` / `sk-` / `cli_` 正则脱敏。

---

## 一、五层系统架构与桌面表现层全景（Layers 0–4 + Desktop UI）

| 层级 | 核心源码模块 | 核心职责与已实测技术指标 |
| --- | --- | --- |
| **桌面表现层与观测总线 (`Desktop UI & Telemetry`)** | `deskpilot/telemetry.py`<br>`deskpilot/ui/app.py`<br>`deskpilot/ui/balance.py`<br>`deskpilot/ui/tray.py`<br>`deskpilot/ui/icon.py` | 纯 CPU GDI `tkinter`/`ttk` 零显存桌面控制中心（`pythonw.exe -m deskpilot.ui`，桌面快捷方式 `DeskPilot.lnk`，无黑框）；Win32 单实例互斥锁 + 系统托盘常驻；`RuntimeEventBus` 双向同步飞书消息流、内嵌审批条与本地直发入口；异步查询 DeepSeek `/user/balance` 余额（中转 404 优雅降级）、三档模型热切换（安全定点回写 `config.toml`）与 Token 统计；五层遥测 + `0 MB` VRAM 徽章 + `outputs/` 近期产物定位 |
| **第 0 层：飞书网关与本地语音 (`Gateway & ASR`)** | `deskpilot/gateway_feishu.py`<br>`deskpilot/asr_local.py`<br>`deskpilot/config.py` | 独立守护线程 `lark.ws.Client` 长连接（免公网 IP）；主人 `owner_open_id` 强白名单与首次配对只读模式；PyAV 纯内存 `.opus` 解码 + `faster-whisper` CPU `INT8` 中文桌面热词转写（`0 MB` 显存）；交互卡片回调 `< 1 ms` 异步唤醒防 `200340` 超时，并支持 `resolve_approval_local()` 与桌面端联动；`outputs/` 四分区自动建仓 |
| **第 1 层：C++ 混合高速观察层 (`Observer`)** | `native/src/deskcore_api.cpp`<br>`native/src/uia_snapshot.cpp`<br>`native/src/dxgi_capture.cpp` | `IUIAutomationCacheRequest` 单次跨进程批量抓树 + `ModalSlot` 单缓存就地提权（实测无遮挡 `~15-19 ms`、含模态遮挡 `~19-23 ms < 30 ms`）+ 父子 IoU 合并 + 透明阴影窗免疫 + Z-Order 遮挡裁剪；**零显存默认截屏路径** `GDI BitBlt(SRCCOPY | CAPTUREBLT)` -> `PrintWindow`（`deskcore_init` 不预分配 D3D11/DXGI，仅当显式设置 `DESKCORE_CAPTURE_BACKEND=dxgi` 且过滤独显后才启用 DXGI）+ SoM `[id]` 角标绘制 + SSE2 SIMD `MAD` 帧静止检测 |
| **第 2 层：分层规划与双轨并发调度 (`Planner & Scheduler`)** | `deskpilot/llm_deepseek.py`<br>`deskpilot/scheduler.py`<br>`deskpilot/blackboard.py`<br>`deskpilot/stage_runner.py` | DeepSeek-V4/V4.1 三档路由（`deepseek-v4-pro` 剥离 `reasoning_content` 且不传温度；`deepseek-flash` 自动注入 `thinking: disabled` 实现亚秒级单次 RPC 多模态 JSON 决策，远端不支持 `image_url` 时无感纯文本重试）；**顶层三域分类（`system` / `web` / `software`）+ 同域连续动作聚合 + `EventContextPool` 共享产物池 + `ConversationHistory(max_turns=8)` 跨轮记忆**；`CAP_BG` 并行池 + 非破坏性 `_inspect_active_surface` 焦点检查（保护右键菜单与 `#32770` 另存为窗）；UIA 尾部关键交互控件防列表截断；`JobBlackboard` 与零 Token `DONE.json` 监听 |
| **第 3 层：原生执行与领域容器 (`Executor`)** | `native/src/win32_input.cpp`<br>`native/src/takeover_hook.cpp`<br>`deskpilot/domain_executors.py`<br>`deskpilot/adapters/*` | `SendInput` 注入魔数签名 `0x41475901` + 多媒体硬件虚拟键；`CF_UNICODETEXT` / `CF_DIB+PNG` / `CF_HDROP` 全格式原子剪贴板事务；CoreAudio `deskcore_get_volume` + `set_volume` 如实回传 `before -> after` 真实音量轨迹；`WH_MOUSE_LL` / `WH_KEYBOARD_LL` `< 0.1 ms` 自动让权；左手全鼠标动作正交支持 `element_id` / `(rx, ry)` / `(x, y)` 且 `paste_text` 支持 `replace=True`（`Ctrl+A` 覆盖）；右手受控 `shell`（`CAP_BG` UTF-8 PowerShell）；`SystemDomainExecutor`（查改验一体 + `(512, 2048)` 规划重试）、`WebEdgeExecutor`（绑定 `msedge.exe` + 事前预建 `outputs/deliverables/web_*` 专属落盘仓 + 空仓清理）、软件域 `AppLauncher`、`IMMessenger`、`AntigravityController`、`ChatGPTWebExecutor` |
| **第 4 层：结果验证与红绿灯护栏 (`Verifier & Guardrails`)** | `deskpilot/guardrails.py` | `HUMAN_HANDOFF_GATE` 零点击停机；`RED_LIGHT`（GUI 高危按钮、输入态提交快捷键、破坏性 PowerShell 命令 14/14 审批矩阵、ChatGPT 发送红灯审批）红框预览审批卡 + `verify_before_commit_async` 防串台二次核验 |

---

## 二、已落地的五大核心子系统机制（v0.6.0 当前代码基线）

### 1. 去钩子单步原生多模态 + 跨轮记忆 + 正交化双手（Phase 5 & 5.1）
彻底贯彻「做减法而非加业务钩子（Refactor by Subtraction）」，已完全删除旧媒体播放器裁剪与标题栏计数补丁，仅保留 3 项通用机制：

```mermaid
flowchart LR
    subgraph Eyes["1. 永远睁着的眼睛 (单次 RPC 原生看图)"]
        E1["活跃表面/弹窗实时 GDI 零显存截图"]
        E2["C++ SoM [id] 框 + 10x10 (0.1-0.9) 坐标网格"]
        E3["相邻步灰度 MAD 帧差 (<0.8 无变化告警逼迫换招)"]
        E1 --> E2 --> E3
    end

    subgraph Memory["2. 不断片的连续短期记忆"]
        M1["ConversationHistory (最近 8 轮原话 + 真实输出 + 归档路径)"]
        M2["通用 before -> after 轨迹 (零专用撤销栈，看历史自然调回)"]
        M1 --> M2
    end

    subgraph Hands["3. 不添乱的焦点 + 纯粹通用双手"]
        H0["64位非破坏性焦点检查: 前台为自身/派生弹窗/#32770 时绝不重刷焦点"]
        H1["左手 (正交键鼠): click/right_click/double_click/scroll/drag/paste_text(replace)"]
        H2["右手 (红绿灯守门 Shell): CAP_BG UTF-8 PowerShell 查改验一体"]
        H0 --> H1 & H2
    end

    Eyes & Memory --> Brain["DeepSeek 单步多模态决策 (step_action 含 image_url + 防截断 UIA)"] --> Hands
```

- **网页「另存为」事前定仓闭环（Phase 5.1）**：`WebEdgeExecutor` 在运行前预建 `outputs/deliverables/web_<ts>_<task_id>/` 并纳入监测首位，明确指导模型在 `#32770`「另存为」框中使用 `paste_text(..., replace=True)` 覆盖写入该专属目录完整绝对路径，杜绝污染用户随机旧文件夹；纯浏览无下载时自动清理空目录；UIA 格式化在超出上限时优先保留 `Edit / ComboBox / Button / MenuItem / SplitButton`，防止大目录文件列表挤掉底部「文件名:」与「保存(S)」。
- **系统域高可靠闭环**：`deskcore_get_volume` + `set_volume` 回传真实 `before -> after`；`SystemDomainExecutor._plan_next_primitive` 具备 `(512, 2048)` 双预算重试校验，防止「调回来」跨轮恢复时 JSON 截断。

### 2. 顶层三域规范分类与跨事件共享缓存池（`system` / `web` / `software` + `EventContextPool`）
- **`system`（`SystemDomainExecutor`）**：`set_volume`、红绿灯审计 `powershell`（`CAP_BG`）、`open_ms_settings`、`open_quick_settings`；`max_steps=4`。
- **`web`（`WebEdgeExecutor`）**：绑定 `msedge.exe` 白名单，同域连续网页动作聚合为单个 `web_task`，监测 `[export_dir, Downloads, Pictures, Desktop]` 转正落盘并写入 `EventContextPool`。
- **`software`（本地软件与外部智能体适配器）**：
  1. **`AppLauncher` 三级应用调动边界**：Tier 1A 任务栏观察恢复 -> Tier 1B 托盘热键唤醒与微信防多开锁（`tray_locked`）-> Tier 2 本地目录/清单直拉 -> Tier 3 开始菜单单次搜索托底（仅点本地「应用」）。
  2. **`AntigravityController` 无项目 `Playground` 协同**：按 `antigravity.exe` 进程识窗，`uia_snapshot(hwnd, 300)` 防侧边栏截断；新独立任务自动进入 `Playground` 并分配 `outputs/antigravity_tasks/<ts>_<slug>/` 专属目录，传入上游文件纯绝对路径（无 `@` 前缀）。
  3. **`ChatGPTWebExecutor` 隔离网页委派（`deskpilot/adapters/chatgpt_web.py`）**：通过 `msedge.exe --new-window https://chatgpt.com/` 启动独立新窗，拒绝项目上下文与未登录页面，支持 `#32770` 文件上传与 `.webp` 转码预览核验，发送前强制经第 4 层红灯审批与附件/正文防漂移复核，生成完成后用 OLE 剪贴板复制全文并还原原剪贴板。
  4. **`IMMessenger` 声明式多 IM 防错发**：内置微信 4.x / QQ / 飞书 Profile，支持文字、图片（`CF_DIB+PNG`）与本地文件（`CF_HDROP`）拟稿，双重写标题核验防串台。
  5. **`BlackboardPipeline` 教务复杂长任务**：Stage 1 多页自动滚屏采集 -> Stage 2 委派与零 Token `DONE.json` 监听 -> Stage 3 成品镜像至 `outputs/deliverables/<job_id>/` 并推飞书审阅返修 -> Stage 4 预填草稿拦截红灯 -> Stage 5 红框终审提交。

### 3. 零显存桌面控制中心与观测总线（Phase 6）
- **完全解耦无头核心**：第 0–4 层通过可选 `RuntimeEventBus`（`deskpilot/telemetry.py`）向外广播事件，无 UI 模式下零开销。
- **零黑框日常软件体验**：通过 `scripts/Install-DesktopShortcut.ps1` 在桌面安装 `DeskPilot.lnk`（`pythonw.exe -X utf8 -B -s -E -m deskpilot.ui` + 多尺寸 `deskpilot.ico`），支持单实例互斥唤醒、关闭最小化到 Win32 系统托盘、飞书消息流双向同步、电脑端本地直发指令（`DeskPilotApp.submit_local_command`）、内嵌红灯审批按钮、DeepSeek 账户实时余额与三档模型热切换、五层运行遥测与 `0 MB` GPU 显存实时监控。

### 4. 专属产出归档目录树（`E:\deskpilot\outputs\`）
已在 `.gitignore` 中全局忽略，启动时由 `PathsConfig.ensure_output_dirs()` 自动建仓：
- `outputs/deliverables/`：黑板最终成品与网页下载事前定仓归档文件（`web_<ts>_<task_id>/`）；
- `outputs/antigravity_tasks/`：Antigravity 独立无项目任务的专属产出目录；
- `outputs/captures/`：`截屏` 指令、`capture_window` 截图及飞书附件临时图片归档；
- `outputs/_blackboard_runs/`：五阶段黑板流水线内部运行工作区。
