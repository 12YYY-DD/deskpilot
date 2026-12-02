# DeskPilot — 手机远程语音/图文操控电脑的多任务桌面 Agent（v0.8.1）

DeskPilot 是一套运行在 Windows 个人电脑上的远程桌面协同代理：无需公网 IP 或内网穿透，通过**飞书 WebSocket 长连接**接收手机语音条、文字、图片与图文混排指令，在本地以后端 **`0 MB` GPU 显存常驻**完成离线中文语音转写、高速 C++20 桌面观察与安全操控；采用**前后端 C/S 解耦架构**，前端提供**原生 C++20 Qt 6.9.3 浅色毛玻璃桌面控制中心（`dist_qt\DeskPilot.exe`、`DeskPilot.lnk` 桌面快捷方式 + Win32 Job Object 零孤儿托管 + 开机静默托盘自启）**，双向同步飞书消息流、一键热切默认委派智能体（**Antigravity / ChatGPT 桌面端**）、实时查看 DeepSeek 余额与模型调用，支持**免密一键进入与登录后主窗句柄交接、声明式覆盖清空、实时撤单/改单（Live Steering）**，并将全部运行产出统一归档至 `outputs/` 专属目录。

- 详细五层架构、C/S 本机 IPC 协议与 Qt 6.9.3 客户端设计：见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- 项目双对话协同工作流与文档目录治理规范（严禁写 C 盘）：见 [`docs/WORKFLOW.md`](docs/WORKFLOW.md) 与 [`AGENTS.md`](AGENTS.md)
- 演进计划与路线图目录：见 [`plan/v2_expert_system_plan.md`](plan/v2_expert_system_plan.md)
- 阶段交接手册与最新里程碑台账：见 [`交接/IMPLEMENTATION_PLAYBOOK.md`](交接/IMPLEMENTATION_PLAYBOOK.md)

---

## 一、五层架构与原生 Qt 6.9.3 桌面控制台亮点

| 层级 | 模块位置 | 核心能力与指标 |
| --- | --- | --- |
| **桌面表现层 (`Desktop Qt 6.9.3 Client`)** | `desktop_qt/src/*`<br>`desktop_qt/resources/styles/light_glass.qss`<br>`scripts/Build-DesktopQt.ps1`<br>`scripts/Install-DesktopShortcut.ps1` | 原生 C++20 Qt 6.9.3 Widgets 浅色毛玻璃桌面客户端（`dist_qt\DeskPilot.exe`，Win11 DWM Acrylic/Mica + 外置 QSS 换肤 + SVG 矢量图标）；`DaemonManager` 静默无黑框托管后端 + Win32 Job Object（`KILL_ON_JOB_CLOSE`）零孤儿生命周期；点右上角 `×` 瞬隐真退出并连带停机，标题栏「后台托盘」按需常驻；支持 `--start-minimized` 开机静默驻留托盘、飞书消息双向同步、内嵌即时审批条（响应 `approval_cleared`）、**Antigravity / ChatGPT 桌面端**默认智能体热切换、DeepSeek `/user/balance` 实时余额与三档模型热更新 |
| **第 0 层：飞书网关、本地语音与本机 IPC (`Gateway, ASR & IPC`)** | `deskpilot/gateway_feishu.py`<br>`deskpilot/asr_local.py`<br>`deskpilot/ipc_server.py`<br>`deskpilot/telemetry.py`<br>`deskpilot/config.py` | 独立线程 `lark.ws.Client` 长连接 + 主人 `owner_open_id` 强白名单；PyAV 纯内存 `.opus` 解码 + `faster-whisper` 纯 CPU INT8 中文桌面热词转写（**`0 MB` GPU 显存**）；卡片回调 **`< 1 ms`** 唤醒主协程防 `200340` 超时，支持 `cancel_pending_approvals` 实时撤单/改单并发射 `approval_cleared`；`LocalIpcServer` 严格仅监听 `127.0.0.1` + 每进程随机令牌鉴权 + 异步并发指令分发 + 自动输出全脱敏只读诊断镜像（`logs/ui_state_snapshot.json` 与 `logs/ui_events.jsonl`）；`--parent-pid` 看门狗 + `logs/daemon.pid` 单实例防双连 |
| **第 1 层：混合高速观察层 (`Observer`)** | `native/src/uia_snapshot.cpp`<br>`native/src/dxgi_capture.cpp` | C++20 静态编译 `deskcore.dll`（纯 C-ABI，0 MinGW 动态依赖）；`IUIAutomationCacheRequest` 单缓存批量抓树（`~15-23 ms < 30 ms`）+ IoU 合并 + 透明阴影窗免疫 + 模态遮挡裁剪；默认零显存 `GDI BitBlt(CAPTUREBLT)` -> `PrintWindow`（独显直连 MUX 下严格 `0 MB` VRAM，支持显式开启 iGPU DXGI）+ SoM `[id]` 画框 + SSE2 SIMD MAD 动画静止器 |
| **第 2 层：分层规划、实时改单与双轨调度 (`Planner & Scheduler`)** | `deskpilot/llm_deepseek.py`<br>`deskpilot/scheduler.py`<br>`deskpilot/blackboard.py`<br>`deskpilot/stage_runner.py`<br>`deskpilot/main.py` | DeepSeek-V4/V4.1 路由（`deepseek-v4-pro` 深度规划 / `deepseek-flash` 关闭思考链极速单步原生多模态看图 + 10x10 坐标网格 + 帧差无变化告警）；**三域规范分类 + `EventContextPool` + `ConversationHistory(8 轮，含统一媒体 `screenshot_path`)**；**实时撤单/改单（Live Steering）**自动静默撤回挂起红灯审批并将上下文注入改单拆解；**Control / Payload 严格分离**杜绝控制语泄露为聊天正文；定向窗口截屏前短片 `DesktopSeatLock` 置顶防遮挡；`CAP_BG` 并行池 + 非破坏性焦点检查 + 零 Token `DONE.json` 黑板监听 |
| **第 3 层：原生执行与领域容器 (`Executor`)** | `native/src/win32_input.cpp`<br>`native/src/takeover_hook.cpp`<br>`deskpilot/domain_executors.py`<br>`deskpilot/adapters/*` | `SendInput` 魔数签名 `0x41475901` 与硬件多媒体键；文本/图片/`CF_HDROP` 本地文件全格式原子剪贴板事务；CoreAudio `get_volume`/`set_volume` 回传真实前后轨迹；`WH_MOUSE_LL`/`WH_KEYBOARD_LL` `< 0.1 ms` 自动让权；左手新增 `clear_input` 与 `paste_text(replace=True)` 幂等清空覆盖；右手红绿灯受控 PowerShell；`WebEdgeExecutor` 事前定仓归档；软件域**三级应用调动 + 登录后过渡小窗到主窗句柄交接（防小窗抢跑）**、微信/QQ/飞书防错发与草稿双清、**Antigravity `Playground`** 与 **ChatGPT Windows 桌面端（`ChatGPT.exe`）**双智能体适配器 |
| **第 4 层：验证与红绿灯护栏 (`Verifier & Guardrails`)** | `deskpilot/guardrails.py` | 绿灯自动执行 / **红灯（发送/提交/删除/付款/输入态回车/高危系统 PowerShell 命令）画红框推飞书确认（Qt 桌面控制中心同步审批条，撤单/处理后即时收起）并立释焦点锁** + 审批后 `verify_before_commit_async` 二次防串台核验 / **免密一键进入（如「进入微信」「快速登录」）与真风控（密码/验证码输入框、`请在手机上确认`、扫码登录、滑块图形验证码、闭卷监考）精准分层，真风控 100% 零点击硬停机转人工** |

---

## 二、5 分钟飞书企业自建应用开通清单

### 第 1 步：创建应用并开启机器人能力
1. 打开 [飞书开放平台](https://open.feishu.cn/app) -> 点击 **创建企业自建应用**（名称填 `DeskPilot`）。
2. 在左侧 **凭证与基础信息** 复制 `App ID` 和 `App Secret`。
3. 在左侧 **添加应用能力** -> 开启 **机器人**。

### 第 2 步：一键批量导入应用权限
进入左侧 **权限管理** -> 点击 **批量导入/导出权限** -> 粘贴以下 JSON 并确认开通：

```json
{
  "scopes": {
    "tenant": [
      "im:message",
      "im:message.p2p_msg:readonly",
      "im:message:send_as_bot",
      "im:resource"
    ],
    "user": []
  }
}
```

### 第 3 步：准备本地配置文件并启动进程（关键避坑！）
1. 复制模板 `config.example.toml` 为 `config.toml`（已在 `.gitignore` 中严格忽略，不会被提交）：
   - 填入 `[feishu]` 的 `app_id` 与 `app_secret`；
   - **`owner_open_id` 先留空**（首次启动自动进入「配对只读模式」）；
   - 填入 `[deepseek]` 的 `api_key`；
   - 可选在 `[agent]` 配置 `default_agent = "antigravity"` 或 `"chatgpt_desktop"`（亦可在桌面客户端右上角一键热切换并自动写回）。
2. **先启动 DeskPilot**（双击桌面 `DeskPilot.lnk` 原生 Qt 桌面控制中心，或双击仓库根目录 `Start-DeskPilot.cmd`），等待显示飞书 WebSocket 长连接客户端已启动。
   > **避坑提示**：飞书开放平台要求**本地必须先建立长连接**，在网页后台点击「使用长连接接收事件 -> 保存」才会校验通过！

### 第 4 步：配置长连接事件与交互卡片回调
1. 进入左侧 **事件与回调** -> **事件配置**：
   - 订阅方式选择 **使用长连接接收事件** -> 点击 **保存**；
   - 点击 **添加事件** -> 勾选 `im.message.receive_v1`（接收消息 v2.0）。
2. 切换到 **回调配置** 标签页：
   - 订阅方式选择 **使用长连接接收回调** -> 点击 **保存**；
   - 点击 **添加回调** -> 勾选 `card.action.trigger`（卡片回传交互）。
3. 进入 **版本管理与发布** -> 创建版本（如 `1.0.0`）并发布（个人团队可直接免审生效）。

### 第 5 步：首次配对绑定主人 `open_id`
1. 在手机飞书搜索机器人 `DeskPilot`，给它发一句任意消息（例如 `你好`）。
2. 电脑端 `Start-DeskPilot.cmd` 控制台（或桌面控制中心消息流）会立即拦截并醒目打印：
   ```text
   [DeskPilot 首次配对只读模式] 拦截到待绑定发送者消息
   发送者 open_id : ou_xxxxxxxxxxxxxxxxxxxxxxxx
   ```
3. 将该 `open_id` 填入 `config.toml` 的 `feishu.owner_open_id`，保存后重启 DeskPilot 即完成绑定！

---

## 三、Windows 笔记本「息屏不休眠、不弹锁屏密码」设置指南

Windows 锁屏界面（`Win+L`）与 UAC 弹窗运行在系统隔离的 **Secure Desktop**，操作系统会拒绝一切桌面自动化输入（DeskPilot 生产模式会显式报错 `-6` 提醒人工介入，绝不盲点）。为保证出门在外手机随时可远程操控，建议按以下 4 步设置电源与锁屏策略：

1. **接通电源时不睡眠**：`设置` -> `系统` -> `电源和电池` -> `屏幕和睡眠` -> 将「接通电源时，让设备进入睡眠状态」设为 **从不**（屏幕关闭时间可按需设为 5-15 分钟以省电护屏）。
2. **关闭自动锁屏/唤醒输密码**：
   - `设置` -> `账户` -> `登录选项` -> 「如果你已离开，Windows 应在何时要求你重新登录？」设为 **从不**；
   - 取消勾选屏幕保护程序的「在恢复时显示登录屏幕」。
3. **（可选）合盖不休眠**：打开 `控制面板` -> `硬件和声音` -> `电源选项` -> `选择关闭盖子的功能` -> 将「接通电源时关闭盖子」设为 **不采取任何操作**。
4. **最高权限自启防 UAC 黑屏**：使用下方 `Register-AutoStart.ps1` 注册计划任务，开机以最高权限静默驻留托盘启动原生 Qt 客户端，避免游戏启动器触发 UAC 拦截且无任何黑框终端。

---

## 四、日常运行、编译部署、专属产出区与开机自启

### 1. 专属产出归档目录 `E:\deskpilot\outputs\`
运行期间产出的全部文件统一归档在 `outputs\`（已在 `.gitignore` 中忽略，不污染代码树）：
- `outputs\deliverables\`：黑板任务成品与网页下载事前定仓归档文件（`web_<ts>_<task_id>\`）
- `outputs\antigravity_tasks\`：Antigravity 独立无项目对话专属产出目录
- `outputs\captures\`：桌面与窗口截图归档
- `outputs\_blackboard_runs\`：复杂任务黑板工作区

### 2. 日常原生 Qt 6.9.3 桌面控制中心（推荐，无黑框、后端 `0 MB` 显存）
- 编译并一键打包独立运行目录 `dist_qt\DeskPilot.exe`：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Build-DesktopQt.ps1
  ```
- 安装桌面快捷方式（指向 `dist_qt\DeskPilot.exe`，支持附加 `-StartMenu` 同时安装至开始菜单）：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Install-DesktopShortcut.ps1
  ```
- 双击桌面 **`DeskPilot.lnk`** 启动；点击右上角 `×` **零延迟隐藏窗口并彻底退出前后端**（0 残留后台进程）；如需后台值守请点击标题栏「后台托盘」按钮，双击托盘图标或桌面快捷方式可随时唤回主界面。

### 3. 宿主机真实桌面硬件自检（首次运行前建议执行）
直接双击仓库根目录的 **`Run-Host-Check.cmd`**，将自动验证：
- `deskcore.dll` 静态编译完整性与跨进程靶窗 8 项门禁；
- 真实桌面的 UIA 抓树耗时、零显存截屏（输出预览至 `logs\host_check_preview.jpg`）、`0 MB` GPU 显存核验；
- 5 秒真人触碰物理鼠标 / 点击 / 双按 `Esc` 实时让权检测。

### 4. 命令行排障启动、原生内核编译与全量自检
- 命令行终端启动（排障用）：**`Start-DeskPilot.cmd`**
- 非阻塞快速自检（PowerShell 5.1）：
  ```powershell
  E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E -m deskpilot.main --check
  ```
- 重新编译 C++20 原生内核 `deskcore.dll`：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Build-Native.ps1 -Clean
  ```

### 5. 注册 Windows 开机最高权限自启（默认静默托盘启动 Qt 客户端，需管理员 PowerShell）
```powershell
# 预览生成的 Task Scheduler XML（无需管理员权限，默认 DesktopClient 模式 -> dist_qt\DeskPilot.exe --start-minimized）
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action DryRun

# 安装开机自启任务（登录时 AtLogOn + InteractiveToken + HighestAvailable + PT0S 无 72 小时限制 + 崩溃自动重启）
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action Install

# 如需纯命令行无界面守护模式，可显式附加 -Mode HeadlessDaemon
# 查询状态 / 卸载
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action Status
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action Uninstall
```

---

## 五、常用手机飞书语音/文字指令示例

- **0-Token 极速系统指令**：`截屏` / `任务状态` / `复位接管` / `取消`（有挂起红灯审批时立即撤单并收起桌面审批条）
- **微信免密进入 + 无遮挡定向截屏 + 实时改单**：
  - 「打开微信给准备寿司吧截一张 DeskPilot 的图片发给他」-> 自动点击免密「进入微信」并等待主窗句柄交接、自动置顶抓取无遮挡 DeskPilot 窗口、纯图草稿推红框确认卡（零文字泄露）。
  - 审批等待期间直接说「把汉字删了」或「取消」-> 触发 Live Steering 立即静默撤回旧待审任务并按最新干净意图重拟草稿。
- **双智能体一键切换委派**：
  - 在 Qt 桌面控制中心右上角一键切换默认智能体（`Antigravity` / `ChatGPT 桌面端`）；明确点名谁就走谁，泛指「让智能体帮忙处理」自动走当前默认智能体。
- **系统域跨轮记忆与精准回滚**：「把电脑音量调成 5，把屏幕亮度调成 60」-> 下一句直接说「调回来」，凭 `ConversationHistory` 真实前后读数原路还原。
- **三域串联与长程黑板协同**：「把电脑音量调成 8，然后去网页搜一张风景照片下载到本地，最后上传给智能体写文案」-> Edge 另存为直落 `outputs\deliverables\web_*` 专属仓，并通过 `EventContextPool` 将纯绝对路径传入智能体新会话。
