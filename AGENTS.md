# DeskPilot Agent Instructions（切换模型/新开对话必读）

任何接手或参与 `E:\deskpilot` 的模型与对话，请先阅读并严格遵守 [`docs/WORKFLOW.md`](docs/WORKFLOW.md)、[`交接/IMPLEMENTATION_PLAYBOOK.md`](交接/IMPLEMENTATION_PLAYBOOK.md) 与 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

## 顶层必守规则

1. **严禁在 C 盘生成项目文档**：所有计划、设计、交接等 `.md` 文件必须写入仓库 `E:\deskpilot\` 内，严禁写入 C 盘或 `.gemini` 临时目录。
2. **文档目录固定分工（随项目推进持续保持同步）**：
   - `E:\deskpilot\plan\`：所有阶段计划与演进路线图 `.md` 文档（当前最新规划见 [`plan/v2_expert_system_plan.md`](plan/v2_expert_system_plan.md)）；
   - `E:\deskpilot\交接\`：所有交接文档与里程碑台账（主文档 [`交接/IMPLEMENTATION_PLAYBOOK.md`](交接/IMPLEMENTATION_PLAYBOOK.md)）；
   - `E:\deskpilot\docs\`：架构设计 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) 与工作流规范 [`docs/WORKFLOW.md`](docs/WORKFLOW.md)；
   - `E:\deskpilot\CHANGELOG.md`：项目完整版本演进史与研发过程录（按每轮问题、技术栈、解决方案与量化结果持续追加）；
   - `E:\deskpilot\README.md`：项目总览（严守 Gate 4 保护的 9 个必检词条）。
3. **双对话职责边界**：
   - 架构师对话只读审计代码/遥测（`logs/ui_state_snapshot.json` 与 `logs/ui_events.jsonl`）、负责架构与施工指令编写，并维护上述 `.md` 文档，不直接改写代码/脚本/配置；
   - 施工对话在特性分支按五层架构实施代码改动与门禁回归，经架构师复核与真机验收后再合并 `main`。
4. **核心工程红线**：后端保持 `0 MB` GPU 显存；严禁读取或提交 `config.toml` 密钥及编译产物；严守 `HUMAN_HANDOFF_GATE`（0 点击硬停）与 `RED_LIGHT` 红框二次核验；PowerShell 5.1 严禁使用 `&&`。
