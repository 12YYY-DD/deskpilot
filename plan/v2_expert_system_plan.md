# DeskPilot v2.0 架构演进计划：面向电子设备的通用专家系统

> **文档状态**：`Phase 8A 启动中（Step 0 已完成封板，3 项关键决策已获主人拍板确认）`
> **最后更新**：2026-12-02（基于 `main` `cf91be6` / `v0.8.1-live-steer` 稳定基线）
> **归属目录**：`E:\deskpilot\plan\`（遵循 `docs/WORKFLOW.md`：所有计划文档统一存放于仓库 `plan/` 并随推进持续更新，绝不写入 C 盘）

> **北极星目标**：以极简、高可靠的 **Computer-Use Harness** 为依托，向上长出具备感知、反思与经验积累能力的**「自我体系（Self-System）」**，向下抽象出可扩展的**「控制物件体系（Device & Object Control System）」**，让 DeskPilot 像真人一样自然操作任意软件与电子设备，并在日常使用中自动沉淀经验、最终反哺微调属于自己的专属视觉小模型（`A -> B -> C` 数据飞轮）。

---

## 一、核心设计哲学：大刀阔斧做减法（拆什么 vs 留什么）

当前 `v0.8.1-live-steer` 已在 GitHub 固化为随时可 1 秒回退的稳定基线。v2.0 **不背历史包袱**，彻底把「易碎的规则状态机」和「稳定的 OS 物理基础设施」剥离开：

| 类别 | 具体模块 | v2.0 处理策略 | 架构理由 |
| --- | --- | --- | --- |
| **彻底推倒的旧算法逻辑（约减负 4,000+ 行）** | `im_messenger.py`（微信硬编码）<br>`domain_executors.py`（三域规则容器）<br>`stage_runner.py`（旧单行 JSON 环）<br>`scheduler.py` 10 意图路由树<br>`app_launcher.py` 免密/小窗状态机<br>`chatgpt_web.py` / `chatgpt_desktop.py` / `blackboard.py` | **在新分支直接退役** | 它们本质是在缺少统一视觉 Harness 时的手工脚本补丁；改为模型主导的通用 Tool-Calling 专家环后，不再为每个软件写 Python 状态机 |
| **直接复用的黄金物理底座与外壳（零重写）** | `native/` -> `deskcore.dll`（`0 MB` 显存 GDI 抓图、UIA、键鼠、原子剪贴板、真人 `<0.1ms` 让权、音频）<br>`gateway_feishu.py` + `asr_local.py`（飞书与离线语音）<br>`desktop_qt/` + `ipc_server.py` + `telemetry.py`（Qt6 毛玻璃客户端、Job Object 零孤儿托管、诊断镜像） | **100% 保留复用** | 这是操作系统的「眼睛、手脚、外壳与通信通道」，换任何模型大脑都必须依赖它们 |
| **下沉瘦身的安全刹车** | `guardrails.py`（红绿灯 + 真风控 0 点击硬停 + `verify_before_commit`）<br>`AppCatalog`（纯本地快捷启动表） | **瘦身为工具层中间件与原子工具** | 安全底线必须由确定性代码守门，绝不交给概率模型自由发挥 |

---

## 二、v2.0 三支柱系统全景架构

```mermaid
flowchart TB
    Owner["主人入口: 手机飞书 / Qt 6.9.3 客户端 (随时可发 Live Steering 实时插话或取消)"]

    subgraph Self["支柱一: 自我体系 (deskpilot/self_system/)"]
        Skill["程序性经验记忆 (memory/skills/*.md): 按场景自动召回操作技巧"]
        Reflect["任务后反思器: 成功路径提炼 + 纠偏教训自动更新 Skill"]
        Traj["脱敏轨迹录制器 (outputs/trajectories/): 产出 SFT 轨迹 + Live Steering DPO 偏好对"]
    end

    subgraph Harness["依托层: 通用 Computer-Use Harness (deskpilot/harness/)"]
        Loop["原生 Multi-Turn Tool-Calling 循环 (滑动保留最近 2 帧原图 + 统一 0..1000 坐标系)"]
        Tier["快慢双档认知路由: 日常 deepseek-flash -> 画面停滞/报错自动升 deepseek-v4-pro 深思考"]
        Steer["运行中实时插话信箱: 飞书新消息直接作为高优 User 纠偏注入下一轮循环"]
        Guard["工具级安全中间件 (GuardrailMiddleware): HUMAN_HANDOFF 0点击硬停 / RED_LIGHT 红框审批 / 真人让权"]
        Loop <--> Tier
        Steer --> Loop
        Loop --> Guard
    end

    subgraph Objects["支柱二: 控制物件体系 (deskpilot/devices/)"]
        Proto["统一设备驱动抽象协议 (DeviceDriver + ToolRegistry)"]
        Win["WindowsDesktopDriver (当前主力): 封装 deskcore.dll + AppCatalog + UTF-8 PowerShell"]
        Future["未来可扩展物件 (零改核心热插拔): AndroidADBDriver / BrowserCDPDriver / 其他设备节点"]
        Proto --> Win
        Proto -.-> Future
    end

    Owner <--> Steer
    Skill --> Loop
    Loop --> Reflect --> Skill
    Loop --> Traj
    Guard <--> Proto
```

---

## 三、三大核心模块的工程规格（细化到文件与工具协议）

### 1. 控制物件体系：`deskpilot/devices/`
定义统一抽象基类 `DeviceDriver`（所有设备对外暴露统一 `0..1000` 归一化空间坐标与标准工具表）。首期实现 `WindowsDesktopDriver`，提供 **11 项纯粹、正交、无业务硬编码的原子工具**：

| 工具名 | 参数摘要 | 核心行为与设计考量 |
| --- | --- | --- |
| `observe_screen` | `scope="full" \| "window"`, `target_hint=""`, `include_uia=True` | **彻底摘掉单窗眼罩**：可看全屏全景（自动发现新弹出窗口），也可置顶放大看指定窗口；同时返回精确 `0..1000` 坐标基准与精简 UIA 控件摘要（自动保护末尾 `Edit/Button`） |
| `mouse_click` | `x`, `y`, `button="left"\|"right"\|"double"`, `target_desc=""` | 按 `0..1000` 归一化坐标映射到当前视野真实像素执行点击；`target_desc` 供红绿灯护栏审计 |
| `mouse_drag` | `x1, y1, x2, y2` | `0..1000` 拖拽（滑块、框选、窗口移动） |
| `mouse_scroll` | `x, y, delta` | 指定位置滚轮翻页 |
| `keyboard_input` | `text`, `x=None, y=None`, `clear_first=False`, `press_enter=False` | 可选先点 `(x, y)` -> 可选 `Ctrl+A + BackSpace` 幂等清空 -> 原子剪贴板粘贴（天然解决残字与中文输入法问题） |
| `paste_files` | `paths[]`, `x=None, y=None`, `clear_first=False` | Win32 `CF_HDROP` 原子文件/图片粘贴（支持发图、上传作业、另存为） |
| `keyboard_hotkey` | `keys[]` | 组合键（如 `["ctrl", "f"]`、`["alt", "s"]`），依然禁按 `win` 唤起开始菜单 |
| `wait` | `seconds (0.2~10.0)`, `reason=""` | 释放 `DesktopSeatLock` 后等待加载/动画（模型看到「正在进入」自然调 `wait`，无需写登录小窗状态机） |
| `launch_or_focus_app` | `app_name` | 纯粹调用 `AppCatalog` / 任务栏还原 / 托盘唤醒，**不做登录判断**，唤醒后由模型看图决定下一步 |
| `run_shell` | `command`, `reason=""` | 右手 UTF-8 PowerShell，用于调音量/亮度、查文件、列目录等 1 步直达的确定性操作 |
| `delegate_agent` | `prompt`, `agent="default"\|"antigravity"\|"chatgpt_desktop"`, `files=[]` | 保留 Qt 界面一键热切默认智能体的能力，作为专家系统可调用的“外部专家”工具 |
| `finish` / `request_human_handoff` | `summary, files[]` / `reason` | 显式任务完结回报（附产出文件自动回传飞书）或主动请求人工介入 |

### 2. 依托层：`deskpilot/harness/`
* **`agent_loop.py`（核心专家循环，~350 行）**：
  1. **原生 `tools` / `tool_calls` 协议**：完全采用 OpenAI 兼容标准工具调用格式，今天直连 `deepseek-flash` / `deepseek-v4-pro`，明天无缝切换任何视觉模型或自训本地 vLLM / llama.cpp 端点。
  2. **滑动双帧视觉窗口（控 Token 成本）**：对话历史里只保留**最近 2 帧原图**，更早步骤自动折叠为 1 行「动作 + 结果」文本摘要，长任务跑 20 步也不会爆上下文。
  3. **快慢双档自动升级（Fast / Slow Cognition）**：
     - 常规步用 `deepseek-flash`（亚秒响应、低成本）；
     - 连续 2 步视觉帧差 `frame_mad < 0.8`、连续 2 次工具报错、或主人发来实时插话纠偏时，自动把当前步升级为 **`deepseek-v4-pro`（完整思考链）** 破局，破局后切回 `flash`。
  4. **运行中实时插话（Live Steering 2.0）**：
     - 运行期间收到主人飞书纠偏，立即取消挂起审批（如有）并把原话塞进下一轮 `messages`；收到「取消 / 停止」则立刻安全中止。
* **`guardrail_middleware.py`（工具级安全中间件，~200 行）**：
  - 统一拦截 `mouse_click`、`keyboard_input(press_enter=True)`、`keyboard_hotkey`、`run_shell`：
    1. **执行前合规扫描**：密码/验证码 `Edit`、扫码登录、`请在手机上确认`、滑块/图形验证码、闭卷监考 -> **0 点击硬停 + 截图推飞书**（免密「进入微信」「快速登录」正常放行）。
    2. **高危动作红框审批**：点击坐标命中发送/提交/删除/付款控件、聊天态 `Alt+S` / `Enter`、或高危 Shell 命令 -> 围绕目标坐标/控件画红框、释放 `DesktopSeatLock`、推飞书与 Qt 审批条，获批经 `verify_before_commit` 复核后执行。
    3. **真人让权互锁**：每次物理工具执行前检查 `deskcore.is_human_takeover()`，碰鼠标或双按 `Esc` 立即暂停让权。

### 3. 自我体系：`deskpilot/self_system/`
* **`skill_memory.py`（程序性技能经验库，`memory/skills/*.md`）**：
  - 每个软件/场景对应一份人类可读、随时可编辑的 Markdown 经验卡，任务前自动召回，任务后在经历重试破局或主人纠偏时自动反思沉淀 1-3 条可复用通用技巧。
* **`trajectory_recorder.py`（脱敏轨迹飞轮，`outputs/trajectories/`）**：
  - Qt6 客户端提供显式开关；记录 `(压缩截图, 0..1000 tool_call, tool_result, 最终成败)` 至 `trace.jsonl`，遇到 Live Steering 纠偏或红灯取消自动抽取 DPO 偏好对至 `dpo_pairs.jsonl`；命中 `HUMAN_HANDOFF_GATE` 或敏感进程黑名单时硬禁止落盘截图。

---

## 四、四步落地里程碑与进度追踪

| 阶段 | 状态 | 目标与交付物 | 验收靶子 |
| --- | --- | --- | --- |
| **Step 0 (`v0.8.2` 封板)** | `[x] 已完成 (cf91be6)` | 修完 Win11 深色模式下托盘右键菜单白底（`Fusion` + 浅色 `QPalette`）+ 推送文档与工作流规范至 `origin/main` | 托盘右键清晰白底深字，工作区 clean |
| **Phase 8A (`v2.0.0-alpha`)** | `[~] 施工启动中` | 切分支 `feat/v2-expert-harness`，彻底删除旧规则状态机，上线 `devices/` + `harness/` + 每步四维诊断追踪（`logs/v2_runs/`）+ `tests/test_v2_expert_harness.py` | **核心真机实验**：临时挑一个从未写过适配器的陌生 Windows 软件，下达有明确产物的任务、执行中途在飞书改一次要求，验收找入口/判生效/接纠偏/交真实产物，并定位真实短板（感知/决策/记忆/执行） |
| **Phase 8B (`v2.1.0-self-system`)** | `[ ] 待 8A 真机诊断后排期` | 上线 `self_system/skill_memory.py` + `trajectory_recorder.py` + Qt6 经验库/轨迹采集开关 | 陌生软件纠偏 1 次后自动沉淀 Skill，二次零纠偏一次通过，产出标准 SFT + DPO 数据 |
| **Phase 9 (`v2.2.0-own-model`)** | `[ ] 远期` | 用积累的 300-1,000 条个人脱敏轨迹 + DPO 对微调 `UI-TARS-1.5-7B` / `Qwen2.5-VL-7B`，并可扩展第二控制物件（如安卓 ADB） | 自训模型无缝接入 `[gui_model]`（云端 0 MB 或本地按需释放） |

---

## 五、已拍板的 3 项决策记录与真机诊断实验台账

1. **旧代码彻底清理**：在 `feat/v2-expert-harness` 上直接删除旧规则模块（`im_messenger.py`、`domain_executors.py`、`stage_runner.py`、`blackboard.py`、`scheduler.py` 及旧适配器），仅保留前后端核心处理逻辑与物理器官（`native/`、`desktop_qt/`、`gateway_feishu.py`、`asr_local.py`、`ipc_server.py`、`telemetry.py`、`config.py`、`core_bridge.py`、瘦身后的 `guardrails.py`）。
2. **首次核心目标与诊断验收标准**：先打造「能在 Windows 上独立完成陌生任务的操作者」，通过**临时选陌生软件 + 明确产物任务 + 中途改要求 + 交回真实产物**的真机实验，配合每步四维诊断记录（`观察/决策/记忆/执行生效 MAD`），精准暴露真实短板以指导下一批示范采集与自训学习。
3. **开工顺序**：Step 0 已完成（`fa8d4f2` + `cf91be6`），现进入 **Phase 8A.2 迭代**。
4. **真机诊断实验 #1 复盘（2026-12-02 `run_20261202_164541_ff0496`，Notion 读交接文档写总结）**：
   - **四维短板精准定位（不是任务太复杂，而是 3 个 Harness 机制短板）**：
     1. **伪多轮对话结构**：`_build_messages` 把历史拼成了连续 3 条 `user` 消息，缺少真实的 `assistant(tool_calls) -> tool(result)` 对话轮次，导致 `deepseek-flash` 失忆并在第 8-24 步连续 **18 次重复调用同一条 `run_shell`**（`Get-Content` 实际 `rc=0` 已成功，却因 1400 字无声截断让模型反复重读）；
     2. **进展检测盲区**：`run_shell` 的 `effect_mad=None` 永远不触发 `stagnant`，导致 18 次死循环中 `stagnant_steps=0`、`pro_calls=0`（`deepseek-v4-pro` 一次都未介入）；
     3. **控制机制演进**：按主人决策，废弃固定 25 步硬切，升级为**「有进展就继续、无进展即暂停（先升 `v4-pro` 破局，仍无进展自动暂停）」**，并给 Qt 6.9.3 客户端增加**实时思考过程预览、单步放行 / 自动切换、暂停 / 继续 / 随时停止当前任务**运行面板。
