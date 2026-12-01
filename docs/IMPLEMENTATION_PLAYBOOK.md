# DeskPilot 研发进展台账与施工交接手册（供新开「架构师对话」与「施工对话」直接接力）

> [!IMPORTANT]
> **双对话协同研发顶层契约（新开对话必读）**：
> 1. **架构师对话（Read-Only Principal Architect, Algorithm Analyst & QA Gatekeeper）**：
>    - **严格只读角色**：**绝不直接创建或修改工作区代码文件（`.cpp` / `.h` / `.py` / `.ps1` / `.toml` / `.cmd`）**（除非用户明确要求更新 `.md` 文档）；只负责只读审查源码/日志/测试、设计五层通用架构与算法、解答原理问题、输出可直接复制给施工对话执行的完整提示词，并在施工完成后做独立只读代码审查与自检核验。
> 2. **施工对话（Implementation Engineer）**：
>    - **严格按五层架构施工与汇报**：所有改动说明必须明确归属至 **第 0 层（`Gateway & ASR`）/ 第 1 层（`Observer`）/ 第 2 层（`Planner & Scheduler`）/ 第 3 层（`Executor`）/ 第 4 层（`Verifier & Guardrails`）**；每次改完必须按顺序跑通 `main --check` 与 `Phase 1–4` 全量门禁并报告量化指标。
> 3. **全局共同红线**：
>    - **零显存常驻（`0 MB` GPU VRAM）**：严禁引入 PyTorch/CUDA，确保 RTX 4060 Laptop 8GB 显存 100% 留给游戏；
>    - **零密钥泄露**：严禁读取打印或暴露私有 `E:\deskpilot\config.toml` 中的 `app_id`、`app_secret`、`api_key`、`owner_open_id`；
>    - **安全合规红线**：严禁削弱或绕过 `HUMAN_HANDOFF_GATE`（登录/扫码/验证码/闭卷监考 0 点击停机）与 `RED_LIGHT`（发送/提交/删除/付款/高危命令红框审批卡 + `verify_before_commit_async`）；
>    - **去钩子通用化原则**：严禁针对单一网站或单一功能堆砌硬编码业务钩子，坚持以底层通用原语和视觉/记忆闭环解决常规操作。

---

## 一、宿主机环境常量与四条底层避坑铁律

### 1. 已实测锁定的工具链绝对路径
- **项目工作区根目录**：`E:\deskpilot`
- **C++20 编译器（MinGW-w64 GCC 13.1）**：`D:\QT\Tools\mingw1310_64\bin\g++.exe`
- **CMake**：`D:\QT\Tools\CMake_64\bin\cmake.exe`
- **Ninja 构建器**：`D:\QT\Tools\Ninja\ninja.exe`
- **Python 3.12 独立环境**：`E:\Anaconda\Anaconda3\envs\deskpilot\python.exe`

### 2. 四条必守底层避坑铁律
1. **MinGW 编译 `deskcore.dll` 静态链接运行时**：
   - `CMakeLists.txt` 保持 `-static-libgcc -static-libstdc++ -Wl,-Bstatic -lwinpthread -Wl,-Bdynamic`，导出纯 `extern "C" __declspec(dllexport)` C-ABI，确保 Python `ctypes` 加载时 **0 外部 MinGW DLL 依赖**。
2. **混合独显（Optimus）与沙箱截屏三级兜底**：
   - `dxgi_capture.cpp` 采用 `IDXGIOutputDuplication`（含 `35 ms` 新帧预算与跳过 `LastPresentTime == 0` 光标帧）-> `GDI BitBlt (CAPTUREBLT)` -> `PrintWindow` 无缝回退，宿主机与 `exebox` 沙箱单测 100% 通用。
3. **PowerShell 5.1 与中文编码规范**：
   - 宿主机默认 Shell 为 PowerShell 5.1（不支持 `&&`，串联请用 `; if ($LASTEXITCODE -eq 0) { ... }`）；
   - 调用 Python 请直接运行 `E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E ...`；
   - 子进程调用 `powershell.exe` 捕获 UTF-8 输出时，必须前置 `[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8; ` 防止中文 Windows `CP936` 产生 `\ufffd` 乱码。
4. **`README.md` 门禁词条保护**：
   - `tests/test_phase4_blackboard_pipeline.py` Gate 4 会校验 `README.md` 包含以下关键配置词条：`im:message.p2p_msg:readonly`、`im.message.receive_v1`、`card.action.trigger`、`Start-DeskPilot.cmd`、`Run-Host-Check.cmd`、`Register-AutoStart.ps1`、`owner_open_id`、`从不`、`0 MB`，更新文档时务必保留。

---

## 二、当前真实工程目录结构与 `deskcore.dll` C-ABI 契约

### 1. 目录结构（含 `outputs/` 专属四分区）
```text
E:\deskpilot\
├── .gitignore                  # 忽略 config.toml、outputs/、jobs/、logs/、build/、模型缓存等
├── README.md                   # 快速上手、飞书开通 5 步清单、防锁屏设置、日常命令
├── config.example.toml         # 脱敏配置模板（默认 deepseek-v4-pro / deepseek-flash）
├── Start-DeskPilot.cmd         # 宿主机日常启动入口
├── Run-Host-Check.cmd          # 宿主机真实桌面一键硬件自检
├── docs\
│   ├── ARCHITECTURE.md         # v3 五层架构全景与 Phase 5 去钩子减法重构设计
│   └── IMPLEMENTATION_PLAYBOOK.md # 本文件：双对话协作契约、已完成台账与待施工任务书
├── scripts\
│   ├── Build-Native.ps1        # CMake + Ninja + MinGW 一键编译 -> deskpilot\_bin\deskcore.dll
│   └── Register-AutoStart.ps1  # Windows Task Scheduler 登录时最高权限自启脚本
├── native\                     # 第 1 & 3 层：C++20 原生引擎 (deskcore.dll, ~1051 KB)
│   ├── CMakeLists.txt
│   ├── include\deskcore_api.h  # extern "C" C-ABI 导出声明
│   └── src\
│       ├── deskcore_api.cpp    # 生命周期、COM 初始化与统一内存释放
│       ├── dxgi_capture.cpp    # DXGI(35ms 新帧刷新) + GDI + PrintWindow、SIMD MAD、SoM 画框、WIC 编码
│       ├── uia_snapshot.cpp    # IUIAutomationCacheRequest 单缓存抓树 + ModalSlot + IoU 合并 + 遮挡裁剪
│       ├── win32_input.cpp     # SendInput(0x41475901 签名 + 多媒体键 + CoreAudio set_volume) + 文本/图片/CF_HDROP 文件原子粘贴
│       └── takeover_hook.cpp   # 独立消息泵 WH_MOUSE_LL / WH_KEYBOARD_LL 真人碰键鼠 <0.1ms 让权
├── deskpilot\                  # 第 0 / 2 / 3 / 4 层：Python 3.12 异步编排层
│   ├── main.py                 # DeskPilotApp 守护进程主入口与三域任务分发
│   ├── config.py               # 配置校验与 outputs/ 四分区路径解析
│   ├── core_bridge.py          # ctypes 绑定 deskcore.dll
│   ├── gateway_feishu.py       # 第 0 层：飞书 WebSocket 长连接、图文文件收发与毫秒级卡片回调
│   ├── asr_local.py            # 第 0 层：faster-whisper CPU INT8 离线语音转写（含中文桌面热词）
│   ├── llm_deepseek.py         # 第 2 层：DeepSeek-V4/V4.1 客户端（v4-pro / flash 关闭思考链）
│   ├── scheduler.py            # 第 2 层：三域 IntentSplitter、EventContextPool、CAP_BG + DesktopSeatLock
│   ├── domain_executors.py     # 第 3 层：SystemDomainExecutor 与 WebEdgeExecutor (绑定 msedge.exe)
│   ├── stage_runner.py         # 第 2 & 3 & 4 层：单阶段 ReAct 执行器与合规/红绿灯拦截
│   ├── blackboard.py           # 第 2 & 4 层：教务复杂任务五阶段流水线与多页自动滚屏采集
│   ├── guardrails.py           # 第 4 层：HUMAN_HANDOFF_GATE、RED_LIGHT 与 verify_before_commit_async
│   └── adapters\
│       ├── app_launcher.py     # 软件域三级应用调动状态机（任务栏 -> 托盘 -> 目录直拉 -> 开始菜单托底）
│       ├── antigravity_ctl.py  # Antigravity 进程识窗、Playground 无项目新会话与专属产出目录绑定
│       └── im_messenger.py     # 微信/QQ/飞书声明式 Profile、文字/图片/文件拟稿与双重写标题核验
├── outputs\                    # 专属运行期与产出归档根目录（.gitignore 忽略）
│   ├── deliverables\           # 黑板成品与网页下载文件归档
│   ├── antigravity_tasks\      # Antigravity 独立任务专属产出目录
│   ├── captures\               # 桌面与窗口截图归档
│   └── _blackboard_runs\       # 黑板内部运行工作区
└── tests\                      # 23 项全自动门禁套件
    ├── test_phase1_native.py           # 8 项原生引擎门禁
    ├── test_phase2_gateway_asr.py      # 5 项飞书网关与 CPU ASR 门禁
    ├── test_phase3_scheduler_guards.py # 5 项并发锁、红绿灯、三级调动与三域拆分门禁
    └── test_phase4_blackboard_pipeline.py # 5 项黑板全链路、合规停机与三域联动门禁
```

### 2. `deskcore_api.h` 当前导出接口概览
- `deskcore_init` / `deskcore_shutdown` / `deskcore_free_buffer`
- `deskcore_capture_screen` / `deskcore_wait_frame_settled` / `deskcore_uia_snapshot`
- `deskcore_list_windows` / `deskcore_focus_window`
- `deskcore_input_action`（含 `click`, `double_click`, `right_click`, `move`, `drag`, `scroll`, `key`, `hotkey`, `set_volume`）
- `deskcore_paste_text_atomic` / `deskcore_paste_image_atomic` / `deskcore_paste_files_atomic`（Win32 `CF_HDROP`）
- `deskcore_is_human_takeover` / `deskcore_reset_human_takeover`

---

## 三、已完成里程碑台账（截至 2026-11-29 10:30，23/23 门禁全绿）

1. **Phase 1–4 基础闭环**：C++20 `deskcore.dll`、飞书长连接与 CPU INT8 ASR、双轨调度锁与红绿灯护栏、学习通多页作业采集 + Antigravity 求解回填黑板流全部跑通并通过真机验证。
2. **DeepSeek-V4/V4.1 与硬件多媒体键升级**：默认模型升级为 `deepseek-v4-pro` + `deepseek-flash`（`thinking: disabled`），C++ 支持硬件多媒体虚拟键。
3. **软件域三级应用调动边界**：实装 `tier1_taskbar` -> `tier1_tray`（含微信 `tray_locked` 防二次扫码窗）-> `tier2_direct` -> `tier3_start_menu`（单次 `Win+S` 本地应用点击，屏蔽网页结果）。
4. **专属 `outputs/` 四分区归档 + Antigravity `Playground` 无项目隔离**：独立任务自动点击左侧 `Playground` 脱离代码仓库，所有生成物强制落入 `E:\deskpilot\outputs\`。
5. **v2.5 顶层三域分类（`system` / `web` / `software`）+ `EventContextPool`**：实装 `SystemDomainExecutor`（含 PowerShell UTF-8 编码修复与高危命令红灯拦截）、`WebEdgeExecutor`（绑定 `msedge.exe` 与 `.crdownload` 后台守候归档）及 `CF_HDROP` 本地文件粘贴。

---

## 四、Phase 5 当前待执行施工任务书：彻底「去钩子减法重构」

> **交接说明**：以下任务书尚未写入代码，供新开的**施工对话**直接执行，并由新开的**架构师对话**按此标准做只读审查验收。

### 施工目标与铁律
在 `E:\deskpilot` 中执行**「彻底去钩子减法重构（每步单次 RPC 原生看图 + 跨消息连续记忆 + 撤掉弹窗焦点干扰 + 正交化键鼠/Shell 双手）」**，用纯粹的「睁眼 + 连续记忆 + 键鼠/Shell 两只手」直接跑通真机曾卡壳的**「调回来」**与**「Edge 右键另存为图片传 Antigravity 写文案」**：
1. **做减法而非做加法**：严禁新增 `download_url`、`save_element_image`、专用亮度读取钩子或专用状态撤销栈！彻底删除 `stage_runner.py` 中旧的媒体播放器 2 倍裁剪特判（`_MEDIA_PLAYER_PROCESSES`、`_MEDIA_PROMPT_EXPLICIT_KWS`、`_VISUAL_STATE_GOAL_KWS`、`_build_media_inspection_image`）与标题栏按钮计数启发式（`_CAPTION_BUTTON_NAMES`、`client_interactive_cnt < 5`）；
2. 全程保持 `0 MB` 本机 GPU 显存占用，`deskcore.dll` 0 编译警告、0 外部 MinGW DLL，Gate 3a/3b `< 30 ms`；
3. 100% 保持 `HUMAN_HANDOFF_GATE`、`RED_LIGHT` 红框审批卡以及 `software` 域三级应用调动状态机不变；严禁打印私有 `config.toml` 密钥。

### 1. 第 1 层：撤掉拍灭菜单/`另存为`弹窗的焦点干扰 + 真实音量前后读数（`deskpilot/scheduler.py`, `native/src/win32_input.cpp`, `deskpilot/core_bridge.py`）
1. **撤掉 `acquire_desktop_seat` 的破坏性重复抢焦点（`deskpilot/scheduler.py`）**：
   - 新增轻量 Win32 前台窗口检查辅助函数 `_inspect_active_surface(expected_hwnd: int) -> tuple[int, bool]`（使用 `ctypes.windll.user32` 的 `GetForegroundWindow`、`GetWindow(..., GW_OWNER)`、`GetWindowThreadProcessId`、`GetClassNameW`）：
     - 若 `fg_hwnd == expected_hwnd`：目标窗口已在前台（可能正展开右键菜单 `#32768` 或浏览器上下文菜单），返回 `(expected_hwnd, False)`——**跳过 `focus_window` 调用**，防止 `SetForegroundWindow` 把刚点开的右键菜单拍灭；
     - 若 `fg_hwnd != 0` 且 `fg_hwnd != expected_hwnd`，但满足以下任一条件：① `GetWindow(fg_hwnd, GW_OWNER) == expected_hwnd`；② `fg_pid == expected_pid`（同进程派生弹窗）；③ `class_name == "#32770"`（Windows 标准「另存为 / 打开」文件对话框）：返回 `(fg_hwnd, False)`——**跳过 `focus_window(expected_hwnd)`**，且本步 `uia_snapshot` 直接针对该活跃弹窗 `fg_hwnd` 采样（同时跳过针对主窗标题的 `expected_title_substr` 误杀校验），让右键菜单和「另存为」保存框完整保留在最前！
     - 仅当前台漂移到无关外部窗口时，才返回 `(expected_hwnd, True)` 执行 `focus_window(expected_hwnd, wait_settled_ms)`。
   - 为 `acquire_desktop_seat` 增加参数 `uia_max_elements: int = 120`（默认从 `80` 提升至 `120`）。
2. **让现有 C++ `set_volume` 如实回传修改前后读数（`native/src/win32_input.cpp` & `deskpilot/core_bridge.py`）**：
   - 在现有 CoreAudio 逻辑中（或补充轻量 `deskcore_get_volume(int* out_level, int* out_muted)` 供 `DeskCore.set_volume` 调用前后读取）记录修改前后的真实音量百分比与静音状态，使 `DeskCore.set_volume(...)` 返回真实前后轨迹字符串（如 `"volume: 42% -> 5% (muted=False)"`；无音频端点时仍抛 `DeskCoreError(-7)`）。如修改了 C++，运行 `powershell -ExecutionPolicy Bypass -File scripts\Build-Native.ps1` 重编 `deskcore.dll`。

### 2. 第 2 层：每步单次 RPC 原生看图 + 跨消息连续对话记忆（`deskpilot/llm_deepseek.py`, `deskpilot/stage_runner.py`, `deskpilot/scheduler.py`, `deskpilot/main.py`）
1. **升级 `DeepSeekClient.step_action` 为原生单步多模态决策（`deskpilot/llm_deepseek.py`）**：
   - `format_uia_elements_for_prompt` 默认 `max_items` 提升至 `110`；
   - `step_action` 增加可选参数 `image_bytes: bytes | None = None`：当传入 `image_bytes` 且具备视觉 Key/客户端时，调用 `compress_image_to_jpeg_data_url(image_bytes, max_side=1360, quality=82)`，将最后一条 `user` 消息构造为 `[{"type": "text", "text": user_body}, {"type": "image_url", "image_url": {"url": data_url}}]`，在单次 `response_format={"type": "json_object"}` 请求中同时完成看图与动作决策（若远端不支持 `image_url` 报错，自动捕获并无感重试一次纯文本 `user_body`）；
   - 精简 `STEP_ACTION_SYSTEM_PROMPT`：仅保留左手键鼠（`click`, `right_click`, `double_click`, `set_slider`, `drag`, `scroll`, `paste_text`, `paste_files`, `key`, `hotkey`, `capture_window`, `wait`）+ 右手受控终端（`shell`）+ 控制流（`done`, `handoff`）；明确所有鼠标动作均支持 `element_id` 或截图上的 `0.1~0.9` 比例坐标 `rx, ry`；始终以实时截图真实几何画面为准，弹出右键菜单或「另存为」窗口时直接点击菜单项或按 `enter` 保存，画面无变化时严禁重复无效动作。
2. **重构 `StageRunner`（`deskpilot/stage_runner.py`）**：
   - 删除旧媒体播放器裁剪与标题栏计数钩子；新增 `_annotate_coordinate_grid(jpeg_bytes: bytes) -> bytes` 在截图上绘制轻量 `10x10`（`.1`~`.9`）比例网格与边缘刻度；
   - 每步针对 `snap.hwnd` 截取带前 30 个控件 C++ SoM `[id]` 框的画面并叠加坐标网格传入 `step_action(..., image_bytes=annotated_jpg)`；
   - 计算相邻步灰度均值差 `frame_mad`：若 `step_idx > 1 and prev_executed_input and frame_mad < 0.8 and cur_uia_sig == prev_uia_sig`，注入客观无变化告警驱动临场换招。
3. **新增跨消息连续对话记忆 `ConversationHistory`（`deskpilot/scheduler.py` & `deskpilot/main.py`）**：
   - 实现 `ConversationHistory(max_turns: int = 8)`，每轮 `submit_batch` 完成后调用 `add_turn(user_text, tracker.context_pool)` 保存用户原话与各步真实输出及归档文件路径；
   - 将 `self.history.format_history()` 同步注入 `splitter.split(..., recent_history=...)`（启发式拆解器同样将「调回来 / 恢复刚才 / 撤销刚才」归入 `system_task`）及各域执行器上下文。

### 3. 第 3 & 4 层：正交化「键鼠左手 + Shell 右手」与多目录落盘感知（`deskpilot/stage_runner.py`, `deskpilot/domain_executors.py`）
1. **左手鼠标坐标正交化（`deskpilot/stage_runner.py`）**：
   - 实现 `_resolve_action_xy(action, target_el, snap.rect)`，让 `click`、`click_ratio`、`double_click`、`right_click`、`scroll` 全部统一支持 `(rx, ry)` 比例坐标、`element_id` 中心点或 `(x, y)` 像素坐标；`drag` 同时支持 `(rx1, ry1, rx2, ry2)` 比例拖拽与像素拖拽。
2. **右手通用 `shell` 与 `before -> after` 准则（`deskpilot/domain_executors.py` & `deskpilot/stage_runner.py`）**：
   - `SYSTEM_PRIMITIVE_PLANNER_PROMPT` 明确通用准则：通过 PowerShell 修改任何系统状态时，在同一条命令中先读取打印当前值，修改后再读取打印新值（`before -> after`），确认改变后返回 `done: true`；遇到「调回来 / 恢复」时直接查阅最近对话历史中的原值原路设回（`max_steps=4`）；
   - 在 `StageRunner` 绿灯执行段接入 `elif atype == "shell":`（经 `guardrails.evaluate_action` 红绿灯审计通过后，在 `CAP_BG` 下零焦点锁运行 `_default_run_powershell` 并把输出写入 `local_history`）。
3. **多目录通用落盘感知（`WebEdgeExecutor`）**：
   - 默认非递归监测 `[Downloads, Pictures, Desktop]`（测试显式传 `downloads_dir` 时仅扫测试指定目录），兼容 Windows「图像另存为」记住上次保存目录的行为，新落盘完整文件自动归档至 `outputs/deliverables/web_<ts>_<task_id>/` 并写入 `EventContextPool`。

### 4. 测试同步与全量门禁验收命令
1. 更新 `test_phase3_scheduler_guards.py`（`MockOpenAIClient._create`）与 `test_phase4_blackboard_pipeline.py`（`ScriptedHomeworkLLMClient._create`）中纯 `inspect_image` 判断为 `isinstance(msgs[-1].get("content"), list) and not kwargs.get("response_format")`，并将旧双段式视觉测试同步升级为单步原生多模态 `step_action` 断言；
2. 新增门禁测试覆盖：① 第 1 轮改音量+亮度后，第 2 轮仅发 `"调回来"` 凭 `ConversationHistory` 准确还原两项原值；② Edge 页面无 `element_id` 图片执行 `right_click(rx, ry)` + 弹出 `#32770`「另存为」窗口焦点不拍灭 + 保存归档传给 Antigravity `Playground` 新对话；
3. 顺序执行全部自检与门禁，确保 23/23 全绿且 GPU 显存为 `0 MB`：
   ```powershell
   E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E -m deskpilot.main --check
   E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E tests\test_phase1_native.py
   E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E tests\test_phase2_gateway_asr.py
   E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E tests\test_phase3_scheduler_guards.py
   E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E tests\test_phase4_blackboard_pipeline.py
   ```
