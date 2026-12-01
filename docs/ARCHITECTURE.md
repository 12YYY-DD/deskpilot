# DeskPilot：手机远程语音/图文操控电脑的多任务桌面 Agent 架构设计（v3 演进版）

> [!IMPORTANT]
> **全局不可违背的工程铁律**：
> 1. **独立仓库与本地 C++20 工具链**：项目位于 `E:\deskpilot`。本机具备 `D:\QT\Tools\CMake_64\bin\cmake.exe`、`D:\QT\Tools\Ninja\ninja.exe` 与 `D:\QT\Tools\mingw1310_64\bin\g++.exe`（GCC 13.1 C++20），底层引擎采用 **C++20 静态链接运行时 + `extern "C"` 纯 C-ABI 导出 `deskcore.dll`**，与 Anaconda Python 3.12 (`E:\Anaconda\Anaconda3\envs\deskpilot\python.exe`) `ctypes` 100% 二进制兼容，**0 外部 MinGW DLL 依赖**。
> 2. **`0 MB` GPU 显存常驻原则**：全程严禁在常驻环境引入 PyTorch/CUDA，本地语音转写采用 `faster-whisper` CPU `INT8`（约 `0.3-0.5s`），确保 RTX 4060 Laptop 8GB 显存 100% 留给大型 3D 游戏。
> 3. **红绿灯与合规安全红线**：
>    - **绿灯自动放行**：窗口聚焦、三级应用调动、浏览导航、截图归档、原子草稿粘贴（不按提交回车）、安全系统查询/音量调节；
>    - **红灯强制确认（`RED_LIGHT`）**：点击「发送 / 提交 / 删除 / 付款」、聊天/表单输入态回车（`Enter` / `Ctrl+Enter` / `Alt+S`）、高危系统 Shell 命令（关机/重启/删除/格式化/强杀进程），必须画红框推飞书交互卡片并**立即释放 `DesktopSeatLock`**，获批后经 `verify_before_commit_async` 二次核验标题与控件未漂移方可执行；
>    - **人工接管硬门禁（`HUMAN_HANDOFF_GATE`）**：遇到登录过期、扫码登录、滑块/图形验证码（CAPTCHA / Turnstile / reCAPTCHA / hCaptcha）、闭卷监考/限时测验，**严禁任何绕过或代考尝试**，立即以 `0` 点击停机并截图推送飞书交由真人处理。
> 4. **密钥与输出规范**：严禁读取打印或提交私有 `config.toml` 中的密钥；所有运行期与工具生成产物统一归口至 `E:\deskpilot\outputs\` 四大专属分区。

---

## 一、五层系统架构全景（Layers 0–4）

| 层级 | 核心源码模块 | 核心职责与已实测技术指标 |
| --- | --- | --- |
| **第 0 层：飞书网关与本地语音 (`Gateway & ASR`)** | `deskpilot/gateway_feishu.py`<br>`deskpilot/asr_local.py`<br>`deskpilot/config.py` | 独立守护线程 `lark.ws.Client` 长连接（免公网 IP）；主人 `owner_open_id` 强白名单与首次配对只读模式；PyAV 纯内存 `.opus` 解码 + `faster-whisper` CPU `INT8` 中文桌面热词转写（`0 MB` 显存）；交互卡片回调 `< 1 ms` 异步唤醒防 `200340` 超时；`outputs/` 四分区自动建仓 |
| **第 1 层：C++ 混合高速观察层 (`Observer`)** | `native/src/uia_snapshot.cpp`<br>`native/src/dxgi_capture.cpp` | `IUIAutomationCacheRequest` 单次跨进程批量抓树 + `ModalSlot` 单缓存就地提权（实测无遮挡 `~14.6 ms`、含模态遮挡 `~21.6 ms < 30 ms`）+ 父子 IoU 合并 + 透明阴影窗免疫 + Z-Order 遮挡裁剪；`DXGI Desktop Duplication`（含 `35 ms` 新帧等待预算与 `LastPresentTime == 0` 纯光标空帧跳过）-> `GDI BitBlt` -> `PrintWindow` 三级截屏 + SoM `[id]` 角标绘制 + SSE2 SIMD `MAD` 帧静止检测 |
| **第 2 层：分层规划与双轨并发调度 (`Planner & Scheduler`)** | `deskpilot/llm_deepseek.py`<br>`deskpilot/scheduler.py`<br>`deskpilot/blackboard.py`<br>`deskpilot/stage_runner.py` | DeepSeek-V4/V4.1 三档路由（`deepseek-v4-pro` 深度推理剥离 `reasoning_content` 且不传采样温度；`deepseek-flash` 自动注入 `thinking: disabled` 实现亚秒级 JSON 与原生多模态识图）；**顶层三域规范分类（`system` / `web` / `software`）+ 同域连续动作聚合 + `EventContextPool` 共享产物池**；`CAP_BG` 后台真并行池 + `DesktopSeatLock` 短切片焦点锁；复杂教务任务 `JobBlackboard` 与零 Token `DONE.json` 世代监听 |
| **第 3 层：原生执行与领域容器 (`Executor`)** | `native/src/win32_input.cpp`<br>`native/src/takeover_hook.cpp`<br>`deskpilot/domain_executors.py`<br>`deskpilot/adapters/*` | `SendInput` 注入魔数签名 `0x41475901` + 多媒体硬件虚拟键；`CF_UNICODETEXT` / `CF_DIB+PNG` / `CF_HDROP`（本地文件列表）全格式原子剪贴板事务（备份 -> 粘贴 -> 100% 还原）；CoreAudio 原生 `set_volume`；`WH_MOUSE_LL` / `WH_KEYBOARD_LL` 真人碰鼠标或双按 `Esc` `< 0.1 ms` 自动让权；`SystemDomainExecutor`、`WebEdgeExecutor`（绑定 `msedge.exe`）与软件域三级应用调动 `AppLauncher`、`IMMessenger`、`AntigravityController` |
| **第 4 层：结果验证与红绿灯护栏 (`Verifier & Guardrails`)** | `deskpilot/guardrails.py` | `HUMAN_HANDOFF_GATE` 零点击停机；`RED_LIGHT`（GUI 高危按钮、输入态提交快捷键、破坏性 PowerShell 命令如 `Restart-Computer` / `Remove-Item` / `taskkill`）红框预览审批卡 + `verify_before_commit_async` 防串台二次核验 |

---

## 二、已落地的四大核心子系统机制（v2.5 当前代码基线）

### 1. 顶层三域规范分类与跨事件共享缓存池（`system` / `web` / `software` + `EventContextPool`）
每条用户指令经 `IntentSplitter` 拆解为带强制领域标签 `domain` 的有序或并发 `SubTaskSpec` 队列，进度卡自动标注 `[系统]`、`[网页-Edge]`、`[软件]`：
- **`system`（电脑系统域 -> `SystemDomainExecutor`）**：负责音量、静音、屏幕亮度、蓝牙/Wi-Fi、电源/主题及系统设置，提供 `set_volume`、经第 4 层红绿灯审计且注入 UTF-8 编码头的 `powershell`（运行于 `CAP_BG`，`0 ms` 占用鼠标锁）、`open_ms_settings`（锁定 `SystemSettings.exe`）与 `open_quick_settings`（`Win+A` 锁定 `shellexperiencehost.exe`）。严禁误触普通用户软件窗口。
- **`web`（网页域 -> `WebEdgeExecutor`）**：默认 100% 绑定 `Microsoft Edge`（`msedge.exe`）及进程白名单 `allowed_processes=("msedge.exe",)`；**同域连续动作聚合铁律**将同一浏览器内连续完成的动作（如「去网页看视频并把视频下载到本地」）合并为单个 `web_task`；执行前后快照对比下载目录并在 `CAP_BG` 守候 `.crdownload` / `.part` / `.tmp` 转正，自动归档至 `outputs/deliverables/web_<ts>_<task_id>/` 并登记进 `EventContextPool`。
- **`software`（软件域 -> 原封保留三级应用调动与三大适配器）**：
  1. **`AppLauncher` 三级应用调动边界**：
     - **Tier 1A（任务栏观察恢复）**：扫描已运行窗口（含最小化），命中即原位 `SW_RESTORE` 聚焦（`0` 重启、`0` 开始菜单）；
     - **Tier 1B（托盘进程热键唤醒与防多开锁）**：进程在后台但无顶层窗时按配置发送唤醒热键（如微信 `Ctrl+Alt+W`、QQ `Ctrl+Alt+Z`）；对 `multi_instance_on_relaunch=True` 的微信若未登录锁在托盘则返回 `tray_locked`，绝不二次执行 `Weixin.exe` 顶出新扫码窗；
     - **Tier 2（本地目录与清单直拉）**：解析自定义别名、`BUILTIN_SYSTEM_APPS`、`COMMON_APP_INSTALL_PATHS`（含 `Antigravity.exe`、网易云、微信）、桌面/开始菜单快捷方式与 Steam `appmanifest_*.acf`；
     - **Tier 3（开始菜单单次搜索托底）**：仅当前两级均未命中时，单次执行 `Win+S` 搜索并只点击本地「应用」结果项（严格过滤「查看网页结果 / Bing」并按 `Esc` 收起菜单，最多执行 1 次）。
  2. **`AntigravityController` 无项目 `Playground` 协同**：按 `psutil` `antigravity.exe` 进程优先识窗，`uia_snapshot(hwnd, 300)` 防止侧边栏截断底部输入框（含 Electron AX 懒加载重试）；新独立任务默认点击左侧导航栏 `Playground` 开启无项目会话，自动分配 `outputs/antigravity_tasks/<ts>_<slug>/` 专属产出目录，并将上游 `EventContextPool` 归档文件的**纯绝对路径（无 `@` 前缀）**注入任务指令。
  3. **`IMMessenger` 声明式多 IM 防错发**：内置微信 4.x / QQ / 飞书 Profile，支持文字、图片（`CF_DIB+PNG`）及上游本地文件（`CF_HDROP` `paste_files_atomic`）拟稿，严守拟稿前与红灯审批后双重写标题防错发校验。
  4. **`BlackboardPipeline` 教务复杂长任务**：仅针对「学习通/超星/课程作业/实验报告/论文/逐一截图 + Antigravity 求解或回填」触发五阶段流水线（Stage 1 `Ctrl+Home` 复位 + `page_01~06.jpg` 自动滚屏多页采集 -> Stage 2 `Playground` 委派与 `DONE.json` 零 Token 监听 -> Stage 3 成品镜像至 `outputs/deliverables/<job_id>/` 并直传飞书审阅 -> Stage 4 预填草稿拦截红灯 -> Stage 5 红框终审提交）。

### 2. 专属产出归档目录树（`E:\deskpilot\outputs\`）
已在 `.gitignore` 中全局忽略，启动时由 `PathsConfig.ensure_output_dirs()` 自动建仓（旧 `jobs_dir = "jobs"` 配置自动重定向至 `outputs/_blackboard_runs`）：
- `outputs/deliverables/`：黑板最终成品与网页下载归档文件；
- `outputs/antigravity_tasks/`：Antigravity 独立无项目任务的专属产出目录；
- `outputs/captures/`：`截屏` 指令与 `capture_window` 动作的桌面/窗口截图归档；
- `outputs/_blackboard_runs/`：五阶段黑板流水线内部运行工作区。

---

## 三、Phase 5 架构升维：彻底「去钩子减法重构」规范（当前待施工目标）

### 1. 真机实测暴露的深层架构根因（2026-11-29 复盘）
在完成 v2.5 三域基线后的手机飞书真机实测中：
- 「把电脑音量调成 5，把屏幕亮度调成 60」与「去网页搜 Python 3.12 新特性并截图」均一次成功；
- **暴露出两类典型失效**：
  1. **连续对话说「调回来」假成功（嘴上汇报已恢复，硬件实际未动）**：
     - 根因：每条飞书新消息均创建空白上下文，上一轮执行轨迹与修改前原值（如 `volume: 42% -> 5%`, `brightness: 100 -> 60`）随批次结束被销毁；且系统命令缺少「同一条命令先读原值 -> 修改 -> 再读新值核验」的闭环准则。
  2. **「去搜一张风景照片下载到本地再传给 Antigravity 写文案」在 Edge 下载环节卡满 12 步**：
     - **元凶 A（焦点锁拍灭弹窗）**：`scheduler.py` 的 `acquire_desktop_seat` 每一步开头无条件调用 `focus_window(expected_hwnd)`，导致模型刚点出的右键菜单（「图像另存为」）或系统 `#32770`「另存为」保存对话框在下一步观察瞬间被 `SetForegroundWindow(edge_hwnd)` 当场关掉或压回后台！
     - **元凶 B（默认蒙眼运行）**：`StageRunner` 默认仅传纯文本 UIA 列表（前 80 项被浏览器标签栏与搜索筛选胶囊占满，网页正文图片被截断），且因顶栏交互按钮 `>= 5` 个导致 12 步内视觉调用次数为 `0`！
     - **元凶 C（右手/左手正交性缺失）**：`StageRunner` 中只有左键 `click_ratio` 支持 `(rx, ry)` 比例坐标，`right_click` 与 `double_click` 强依赖 `target_el is not None`，导致对无 `element_id` 的网页图片执行右键直接静默丢弃！

### 2. 核心设计哲学：做减法而非加钩子（Refactor by Subtraction）
**严禁**再按具体场景添加 `download_url`、`save_element_image`、专用亮度读取钩子或专用状态撤销栈！回归第一性原理，向人类与顶尖 Computer-Use Agent 看齐，只保留 **3 项底层通用机制**：

```mermaid
flowchart LR
    subgraph Eyes["1. 永远睁着的眼睛 (单次 RPC 原生看图)"]
        E1["实时窗口/活跃弹窗截图"]
        E2["C++ SoM [id] 框 + 10x10 (0.1-0.9) 坐标网格"]
        E3["相邻步灰度 MAD 帧差 (<0.8 无变化告警逼迫临场换招)"]
        E1 --> E2 --> E3
    end

    subgraph Memory["2. 不断片的连续短期记忆"]
        M1["ConversationHistory (最近 8 轮原话 + 动作真实输出 + 归档路径)"]
        M2["通用 before -> after 打印守则 (零专用撤销栈，看上轮输出自然调回)"]
        M1 --> M2
    end

    subgraph Hands["3. 不添乱的焦点 + 纯粹通用双手"]
        H0["非破坏性焦点检查: 前台已是自身/同进程菜单/#32770 另存为窗时绝不重刷焦点"]
        H1["左手 (正交化物理键鼠): click/right_click/double_click/scroll/drag 全支持 element_id 与 (rx,ry)"]
        H2["右手 (受第4层红绿灯守门的通用 Shell): UTF-8 PowerShell 查改验一体"]
        H0 --> H1 & H2
    end

    Eyes & Memory --> Brain["DeepSeek 单步多模态决策 (step_action 含 image_url + UIA)"] --> Hands
```

1. **打通每步单次 RPC 原生看图（砍掉所有盲猜视觉补丁）**：
   - 删除 `stage_runner.py` 中 `_MEDIA_PLAYER_PROCESSES`、`_build_media_inspection_image`、`_CAPTION_BUTTON_NAMES`、`client_interactive_cnt < 5` 等旧启发式补丁；
   - `DeepSeekClient.step_action` 原生接收 `image_bytes`，在单次请求中同时提交 `[UIA 列表 (110 项) + 带 C++ [id] 框与 0.1~0.9 坐标标尺网格的实时截图]`（远端不支持 `image_url` 时自动无感降级纯文本重试）；
   - 计算相邻步画面 `frame_mad`，若动作后 `MAD < 0.8` 且 UIA 未变，如实注入无变化提示，驱动模型临场换招。
2. **打通跨消息连续对话记忆（`ConversationHistory`）**：
   - 保留最近 `8` 轮「用户原话 + 各步真实输出（含 `volume: 42% -> 5%`、`brightness: 100 -> 60`）+ 归档文件路径」，同时注入 `IntentSplitter` 与各执行器，自然支持「调回来」「把刚才下的图发给某某」等一切跨轮指代。
3. **撤掉焦点干扰 + 正交化键鼠/Shell 双手**：
   - `acquire_desktop_seat` 先检查 `GetForegroundWindow()`：若前台已是 `expected_hwnd` 自身、同进程派生弹窗或系统 `#32770`「另存为/打开」对话框，绝不调用 `focus_window` 拍灭菜单，且直接对该活跃弹窗采样 UIA 与截图；
   - 左手全部鼠标动作（`click`、`right_click`、`double_click`、`scroll`、`drag`）统一支持 `element_id` 与 `(rx, ry)` 比例坐标；右手通用 `shell` 同时开放给系统域与 `StageRunner`（统一经 `guardrails.evaluate_action` 红绿灯审计）；`WebEdgeExecutor` 通用扫描 `Downloads / Pictures / Desktop` 新落盘文件自动归档。
