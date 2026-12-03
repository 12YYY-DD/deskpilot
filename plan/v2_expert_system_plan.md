# DeskPilot v2.0 架构演进计划：面向电子设备的通用专家系统

> **文档状态**：`Phase 8A (v2.0.0-alpha) 已发布并推送 GitHub；Phase 8A.4 (v2.0.1-cua-turbo) 已完成审计待合入 main；下一步立即启动 Phase 8B（自我体系：经验库反思 + 脱敏轨迹/DPO 飞轮）`
> **最后更新**：2026-12-03（基于 `feat/v2-cua-turbo` `921b424`）
> **归属目录**：`E:\deskpilot\plan\`（遵循 `docs/WORKFLOW.md`：所有计划文档统一存放于仓库 `plan/` 并随推进持续更新，绝不写入 C 盘）

> **北极星目标**：以极简、高可靠的 **Computer-Use Harness** 为依托，向上长出具备感知、反思与经验积累能力的**「自我体系（Self-System）」**，向下抽象出可扩展的**「控制物件体系（Device & Object Control System）」**，让 DeskPilot 像真人一样自然操作任意软件与电子设备，并在日常使用中自动沉淀经验、最终反哺微调属于自己的专属视觉小模型（`A -> B -> C` 数据飞轮）。

---

## 一、核心设计哲学：大刀阔斧做减法（已落地净减负 -11,659 行）

`v0.8.1-live-steer` 已在 GitHub 固化为随时可 1 秒回退的稳定基线。v2.0 彻底把「易碎的规则状态机」和「稳定的 OS 物理基础设施」剥离开：

| 类别 | 具体模块 | v2.0 落地状态 | 架构理由 |
| --- | --- | --- | --- |
| **彻底退役的旧规则逻辑** | `deskpilot/adapters/*`、`domain_executors.py`、`stage_runner.py`、`blackboard.py`、`scheduler.py`、`llm_deepseek.py` 及 4 份旧规则测试 | **已彻底删除（净瘦身 -11,659 行）** | 改为模型主导的通用多模态 Tool-Calling 专家环后，不再为每个软件写 Python 状态机 |
| **直接复用的黄金物理底座与外壳** | `native/` -> `deskcore.dll`（`0 MB` 显存 GDI 抓图、UIA、键鼠、原子剪贴板、真人 `<0.1ms` 让权、音频）<br>`gateway_feishu.py` + `asr_local.py`（飞书与离线语音）<br>`desktop_qt/` + `ipc_server.py` + `telemetry.py`（Qt6 毛玻璃客户端、Job Object 零孤儿托管、诊断镜像） | **100% 保留并增量增强** | 这是操作系统的「眼睛、手脚、外壳与通信通道」，换任何模型大脑都必须依赖它们 |
| **工具级安全中间件与权限治理** | `guardrails.py` + `harness/guardrail_middleware.py` + `devices/app_catalog.py` | **已重构为三档访问权限中间件与 MSIX 通用目录** | 安全底线由确定性代码守门，同时提供 `strict` / `auto_approve` / `full_access` 交给主人自主控制 |

---

## 二、v2.0 三支柱系统全景架构

```mermaid
flowchart TB
    Owner["主人入口: 手机飞书 / Qt 6.9.3 客户端 (实时思考预览 + 单步放行 + 三档权限 + Live Steering)"]

    subgraph Self["支柱一: 自我体系 (deskpilot/self_system/ - Phase 8B)"]
        Skill["程序性经验记忆 (memory/skills/*.md): 按场景自动召回操作技巧"]
        Reflect["任务后反思器: 成功路径提炼 + 纠偏教训自动更新 Skill"]
        Traj["脱敏轨迹录制器 (outputs/trajectories/): 产出 SFT 轨迹 + Live Steering DPO 偏好对"]
    end

    subgraph Harness["依托层: 通用 Computer-Use Harness (deskpilot/harness/ - Phase 8A 已落地 / 8A.4 升级)"]
        Loop["真多轮 Tool-Calling 进展驱动循环 (最近 8 步 assistant->tool + 滑动 2 帧原图 + 局部 ROI local_mad)"]
        Tier["快慢双档认知路由: 日常 deepseek-flash -> 停滞/报错/实时插话自动升 deepseek-v4-pro"]
        Steer["Live Steering 2.0: 思考期抢占丢弃过时动作 (8A.4 升级 await_active 0.05s 飞行中秒断)"]
        Guard["工具级安全中间件 (GuardrailMiddleware): 三档访问权限 + 真人键鼠 0.1ms 物理让权铁锁"]
        Loop <--> Tier
        Steer --> Loop
        Loop --> Guard
    end

    subgraph Objects["支柱二: 控制物件体系 (deskpilot/devices/ - Phase 8A 已落地)"]
        Proto["统一设备驱动抽象协议 (DeviceDriver + 0..1000 归一化坐标系)"]
        Win["WindowsDesktopDriver: 12 项原子工具 + MSIX Get-StartApps 秒开 + save_screenshot + local_mad"]
        Future["未来可扩展物件 (零改核心热插拔): AndroidADBDriver / BrowserCDPDriver / 其他设备节点"]
        Proto --> Win
        Proto -.-> Future
    end

    Owner <--> Steer
    Skill -.-> Loop
    Loop -.-> Reflect -.-> Skill
    Loop -.-> Traj
    Guard <--> Proto
```

---

## 三、三大核心模块的工程规格

### 1. 控制物件体系：`deskpilot/devices/`（已落地 12 项设备原子工具 + 2 项元工具）
定义统一抽象基类 `DeviceDriver`（所有设备对外暴露统一 `0..1000` 归一化空间坐标与标准工具表）。当前 `WindowsDesktopDriver` 提供 **12 项纯粹、正交、无业务硬编码的原子工具**：

| 工具名 | 参数摘要 | 核心行为与实测亮点 |
| --- | --- | --- |
| `observe_screen` | `scope="full" \| "window"`, `target_hint=""`, `include_uia=True` | 看全屏全景或置顶指定窗口，返回精确 `0..1000` 坐标基准与 `format_uia_brief` `@(nx,ny)` 控件摘要 |
| `save_screenshot` | `path`, `scope="full" \| "window"`, `target_hint=""` | 直接复用 DPI 感知、`0 MB` 显存 `deskcore.dll` 保存完整无裁边 PNG/JPEG（8A.4 将补充排除自身 DeskPilot 窗口） |
| `mouse_click` | `x`, `y`, `button="left"\|"right"\|"double"`, `target_desc=""` | `0..1000` 坐标点击，同步回传全屏 `effect_mad` 与落点 `320x160` 局部 `local_mad`（攻克 1 像素光标盲区） |
| `mouse_drag` | `x1, y1, x2, y2` | `0..1000` 拖拽，同步回传 `effect_mad` 与 `local_mad` |
| `mouse_scroll` | `x, y, delta` | 关键字绑定 `core.scroll(delta=delta, x=px, y=py)`，实测 Notion 丝滑翻页 |
| `keyboard_input` | `text`, `x=None, y=None`, `clear_first=False`, `press_enter=False` | 可选定位点击 + 可选双清覆盖 + 原子中文剪贴板粘贴 + 可选回车 |
| `paste_files` | `paths[]`, `x=None, y=None`, `clear_first=False` | Win32 `CF_HDROP` 原子文件/图片粘贴 |
| `keyboard_hotkey` | `keys[]` | 组合键与单键（含 `allow_esc=True` 透传），禁按 `win` 唤起开始菜单 |
| `wait` | `seconds (0.2~10.0)`, `reason=""` | 释放 `DesktopSeatLock` 等待加载/动画，返回等待前后 `effect_mad` |
| `launch_or_focus_app` | `app_name` | 融合 `.lnk`、Steam、`Get-StartApps` MSIX (`shell:AppsFolder\...`)、内置程序与运行中进程，实测 1 步秒开 Notion |
| `read_text_file` | `path`, `offset=0`, `max_chars=3000` | 纯 Python UTF-8 分页读取（上限 6000，返回 `total_chars/next_offset/eof`），彻底告别 PowerShell 截断死循环 |
| `run_shell` | `command`, `reason=""` | UTF-8 PowerShell 5.1（超 3000 字显式提示截断并引导分页读取） |
| `finish` / `request_human_handoff` | `summary, deliverable_paths[]` / `reason` | 元工具：核验真实产出文件并自动回传飞书，或 0 点击请求人工介入 |

### 2. 依托层：`deskpilot/harness/`（Phase 8A 已落地 + Phase 8A.4 仿 OpenAI CUA 强化）
- **Phase 8A 已验收能力**：
  1. **真多轮 OpenAI Tool-Calling 对话**：最近 8 步严格满足 `system -> user -> (assistant(tool_calls) -> tool)* -> user`，单步结果保留 6500 字不二次截断，仅最新 2 帧附 `image_url`。
  2. **进展驱动状态机（取代固定 25 步硬切）**：安全上限 80 步；结合报错、重复签名、输出哈希、局部 `local_mad` 与光标导航键精准判效——连卡 2 步自动升 `deepseek-v4-pro` 破局，连卡 4 步挂起进入 `paused_no_progress` 等待主人指示。
  3. **Live Steering 2.0 + Qt6 实时单步面板**：思考后抢占丢弃过时计划；Qt6 客户端左栏新增 `AgentRunPanel`（实时思考/下一步、`自动`/`单步放行`、`▶ 单步放行`/`⏩ 继续`/`⏸ 暂停`/`⏹ 停止任务` 与三档权限 `PermModeCombo`）。
  4. **三档访问权限 (`GuardrailMiddleware`)**：`strict`（严格护栏，默认）/ `auto_approve`（智能免批）/ `full_access`（完全访问，跳过审批与启发式拦截）；全模式始终锁定物理真人键鼠 `<0.1ms` 接管锁。
- **Phase 8A.4（借鉴 OpenAI `openai-cua-sample-app/python-app/app` 架构升级，紧接 v2.0.0-alpha 后实施）**：
  1. **飞行中毫秒级中断 (`await_active`)**：用 `asyncio.wait((llm_task, interrupt_event.wait()), FIRST_COMPLETED)` 包装 `complete_with_tools()`，点击「停止」或中途发飞书纠偏时，**0.05 秒直接取消正在思考的 `v4-pro` 请求并立刻转向**，不再等待 30 秒超时。
  2. **单回合多动作批处理 + 局部放大镜 (`crop_zoom`) + 持久化执行工作区**：
     - 支持模型单回合连续下发多步 `tool_calls`（每步照常受护栏、物理接管锁与插话抢占守护），把「放光标 -> `Ctrl+End` -> 回车 -> 粘贴」从 4 轮 API 压到 1 轮；
     - 新增 `crop_zoom(x1, y1, x2, y2)` 原分辨率局部裁剪放大工具，看清小按钮与 1 像素光标；
     - 可选按需引入受控持久化 `exec_desktop_py`（仅暴露安全封装的 `desk.*` 与变量存储，让长文档内容跨轮不遗忘）。
  3. **退出防卡键与纵深安全收尾**：
     - 任务结束/强停时自动执行 `release_stuck_modifiers()`（释放 `Ctrl/Alt/Shift` 与鼠标按键，借鉴 `desktop/release_inputs.py`）；
     - `run_shell` 等子进程环境剥离敏感 API Key（借鉴 `child_environment()`）；
     - `save_screenshot(scope="window")` 与 `find_window_strict` 在用户未显式点名 `DeskPilot` 时自动跳过自身控制中心进程窗口，避免如 Notion 页标题含 `DeskPilot` 时误截自身窗口。

### 3. 自我体系：`deskpilot/self_system/`（Phase 8B，紧接 Phase 8A.4 实施）
- **`skill_memory.py`（程序性技能经验库，`memory/skills/*.md`）**：
  - 每个软件/场景对应一份人类可读、随时可编辑的 Markdown 经验卡；任务启动前按应用/意图自动召回相关 Skill 注入工作记忆；任务结束时（尤其是经历重试破局或主人中途纠偏后）自动反思沉淀 1-3 条可复用通用技巧。
- **`trajectory_recorder.py`（脱敏轨迹飞轮，`outputs/trajectories/`）**：
  - Qt6 客户端提供显式采集开关；记录 `(压缩截图, 0..1000 tool_call, tool_result, 最终成败)` 至 `trace.jsonl`，遇到 Live Steering 纠偏或红灯取消自动抽取 DPO 偏好对至 `dpo_pairs.jsonl`；命中 `HUMAN_HANDOFF_GATE` 或敏感进程黑名单时硬禁止落盘截图。

---

## 四、里程碑进度总表

| 阶段 | 状态 | 目标与交付物 | 验收靶子 |
| --- | --- | --- | --- |
| **Step 0 (`cf91be6`)** | `[x] 已完成` | Win11 深色托盘白底 `Fusion` 修复 + 仓库内五分区文档治理规范 | 托盘清晰白底深字，0 项 C 盘文档 |
| **Phase 8A (`v2.0.0-alpha`)** | `[x] 已合入 main 并推送 (7f1a2f7)` | 退役 v1 规则机（`-11,659` 行），上线 `devices/` (12 工具 + MSIX + `local_mad`) + `harness/` (真多轮、进展驱动、三档权限、Live Steering 抢占) + Qt6 单步与权限面板 | **已达成**：零适配器 Notion 任务 26 步完成、1 步秒开、中途改要求成功写入并交付真实产物（`run_20261203_135413_96e2da`） |
| **Phase 8A.4 (`v2.0.1-cua-turbo`)** | `[x] 审计 PASS，待合入 main (921b424)` | 吸收 OpenAI CUA 精华：`await_active` `<0.1s` 飞行中秒断 LLM + 单回合多动作批处理（最多 5 条 + 1:1 配对）+ 第 13 工具 `crop_zoom` 放大镜 + 魔数签名 `release_stuck_modifiers` + 子进程凭据剥离 + `find_window_strict` 防撞自身窗 | 5s 阻塞 LLM `<0.5s` 秒断停止/转向；单回合多动作严格配对；无卡键 0 事件且绝不自触发接管锁 |
| **Phase 8B (`v2.1.0-self-system`)** | `[~] 下一立即启动` | 上线 `self_system/skill_memory.py` + `trajectory_recorder.py` + Qt6 经验库/轨迹采集开关 | 陌生软件纠偏 1 次自动沉淀 Skill，二次零纠偏一次通过，产出标准 SFT + DPO 数据 |
| **Phase 9 (`v2.2.0-own-model`)** | `[ ] 远期` | 用积累的 300-1,000 条个人脱敏轨迹 + DPO 对微调 `UI-TARS-1.5-7B` / `Qwen2.5-VL-7B`，并扩展第二控制物件（安卓 ADB / 浏览器 CDP） | 自训模型无缝接入（云端 0 MB 或本地按需释放显存） |

---

## 五、真机诊断实验全量台账（Phase 8A 演进实证）

| 实验轮次 | Run ID | 任务与条件 | 结果与量化指标 | 四维定位到的真实短板 -> 通用修复 |
| --- | --- | --- | --- | --- |
| **实验 #1** | `run_20261202_164541_ff0496` | Notion 读交接文档写总结 | 25 步触顶失败（`pro=0`，18 次重复 `Get-Content`） | 伪多轮消息 + `run_shell` 无声截断 + `effect_mad=None` 漏检 -> **Phase 8A.2**：真多轮 `assistant->tool`、`read_text_file`、进展驱动暂停与 Qt6 单步面板 (`679ca4d` / `77cde87`) |
| **实验 #2** | `run_20261202_182554_10bb31` | Notion 读交接文档写总结 | **首次全自主完成（79 步）**，真实交付 `.md` 与截图 | `"发送快捷键"` 致 6 次误审批 + 缺 MSIX 扫描绕 33 步 + PowerShell 截屏 DPI 裁边 -> **Phase 8A.3**：三档权限、修快捷键误报、`Get-StartApps`、`save_screenshot` (`8c85b0f`) |
| **实验 #3** | `run_20261202_190534_af9431` | Notion + `full_access` + 中途发飞书加内容 | 1 步秒开 Notion、0 误审批；第 9 步停滞暂停 | 32s LLM 思考期纠偏竞态吞单 + `core.scroll(px,py,delta)` 参数倒置 + `Escape` 缺 `allow_esc` -> 热修 `c930acf` |
| **实验 #4** | `run_20261203_132806_e82167` | Notion + `full_access` + 中途发飞书加内容 | 1 步秒开、滚轮丝滑、中途插话精准抢占、高清截图无裁边；第 14 步光标误判停滞 | 1 像素光标在 2560x1600 全屏 `effect_mad=0.02` 盲区 -> 局部 ROI `compute_roi_mad` (`local_mad`) 与导航键判据 (`3fc5c80`) |
| **实验 #5** | `run_20261203_135413_96e2da` | Notion + `full_access` + 中途发飞书加内容 | **全链路真机终验 PASS！26 步（`flash=22 / pro=4`），`steering_count=1`，0 误审批，`0 MB` 显存** | `local_mad=5.33` 捕获微变化，成功追加写入 Notion 与 `.md` 并回传飞书（顺带发现 `save_screenshot` 标题撞名自身窗口，纳入 8A.4 一并优化） |
