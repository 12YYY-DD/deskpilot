# DeskPilot 项目协同工作流与文档治理规范（全模型 / 全对话通用铁律）

> [!IMPORTANT]
> **任何新开对话、切换模型或接手本项目的智能体（架构师对话 / 施工对话 / 子智能体）在动手前必须遵守本规范。**

---

## 一、文件落盘与目录治理铁律（严禁写入 C 盘！）

1. **严禁在 C 盘生成项目文档**：
   - 任何计划书、路线图、交接文档、架构设计、复核报告等项目 Markdown 文件，**一律写在仓库 `E:\deskpilot\` 内**，**严禁**写入 C 盘（包括 `%USERPROFILE%\.gemini\...` 脑区目录、桌面、临时目录等）。
2. **仓库文档四分区强制规范**：
   | 目录 / 文件 | 唯一职责 | 更新时机 |
   | --- | --- | --- |
   | `E:\deskpilot\plan\` | 存放所有阶段计划、演进路线图与待评审方案（如 `plan/v2_expert_system_plan.md`） | 方案设计、决策拍板、阶段启动或里程碑状态变化时**实时更新** |
   | `E:\deskpilot\交接\` | 存放所有阶段交接手册、研发进展台账、宿主机环境常量与门禁验收命令（主文件 `交接/IMPLEMENTATION_PLAYBOOK.md`） | **每完成一个完整阶段并验收通过后必须同步更新** |
   | `E:\deskpilot\docs\` | 存放当前有效系统架构设计（`docs/ARCHITECTURE.md`）与本工作流规范（`docs/WORKFLOW.md`） | 架构变更或协作流程演进时同步更新 |
   | `E:\deskpilot\CHANGELOG.md` | 存放项目全过程版本演进史（记录每一轮的问题、技术栈、解决方案与量化指标） | **每完成一个迭代轮次或里程碑发布后持续追加** |
   | `E:\deskpilot\README.md` | 面向使用者的快速上手与运行说明 | 阶段发布时同步更新，且**必须保留 Gate 4 保护的 9 个必检词条** |
   | `E:\deskpilot\AGENTS.md` | 仓库根目录自动发现入口，确保任何新切换的模型/对话自动继承本工作流 | 顶层规则变更时同步 |

---

## 二、双对话协同研发模式（架构师对话 + 施工对话）

### 1. 架构师对话（Read-Only Chief Architect & Gatekeeper）
- **职责边界**：
  - 只读审查源码、Git 历史、测试与实时诊断遥测；
  - 负责五层架构设计、算法取舍、输出可直接复制给施工对话执行的精准施工指令；
  - **严禁直接修改代码/脚本/配置文件（`.cpp` / `.h` / `.py` / `.ps1` / `.toml` / `.cmd`）**；
  - **允许且负责直接维护 `.md` 项目文档**（`plan/`、`交接/`、`docs/`、`CHANGELOG.md`、`README.md`、`AGENTS.md`）。
- **复核与放行职责**：
  - 施工对话汇报完成后，架构师先执行只读 Git 防泄密核查（0 密钥 / 0 编译产物）、逐行代码审查与独立门禁复测；
  - 通过后发起真机联动验收，直接读取本机只读脱敏诊断流 `logs/ui_state_snapshot.json` 与 `logs/ui_events.jsonl`（以及 `outputs/captures/` 与进程列表）完成终验，再放行合并 `main` 并同步 `plan/`、`交接/`、`docs/`、`CHANGELOG.md` 与 `README.md`。

### 2. 施工对话（Implementation Engineer）
- **职责边界**：
  - 在特性分支（`feat/*` / `fix/*`）上严格按架构师指令施工，不擅自合并 `main`；
  - 汇报改动时必须按 **桌面表现层 / 第 0-4 层架构** 归类，附带实测门禁通过率、GPU 显存读数（`0 MB`）及 `commit hash`；
  - 提交前必查 `git diff --cached --name-only`，合并推送前必查 `git ls-files`，严防密钥与编译产物入库。

---

## 三、全项目不可违背的工程红线

1. **后端零显存常驻（`0 MB` GPU VRAM）**：后端第 0-4 层严禁引入 PyTorch / CUDA 或启动期 D3D11/DXGI 显存预分配，确保 RTX 4060 8GB 显存留给游戏（未来 Phase 9 若做本地小模型须为显式按需加载 + 一键释放）。
2. **零密钥泄露**：严禁读取、打印或提交私有 `E:\deskpilot\config.toml`（含 `app_id`、`app_secret`、`api_key`、`owner_open_id`）；诊断日志强制脱敏。
3. **安全与合规红线**：
   - `HUMAN_HANDOFF_GATE`（真密码/验证码 `Edit`、扫码、`请在手机上确认`、CAPTCHA、闭卷监考）必须 **0 点击硬停机转人工**；
   - `RED_LIGHT`（发送/提交/删除/付款/输入态提交快捷键/高危 Shell）必须画红框推飞书确认并立即释放 `DesktopSeatLock`，批准后二次核验未漂移方可执行。
4. **泛化解决问题原则**：每次真机暴露的问题优先提炼为通用机制（解决一类问题），杜绝针对单一按钮或单次文案堆砌硬编码补丁。
5. **PowerShell 5.1 语法红线**：所有 `.ps1` 脚本与命令严禁使用 `&&`，串联请用 `; if ($LASTEXITCODE -eq 0) { ... }`；读取中文输出强制设置 UTF-8 编码。
6. **README Gate 4 保护词条**：更新 `README.md` 时必须保留：`im:message.p2p_msg:readonly`、`im.message.receive_v1`、`card.action.trigger`、`Start-DeskPilot.cmd`、`Run-Host-Check.cmd`、`Register-AutoStart.ps1`、`owner_open_id`、`从不`、`0 MB`。
