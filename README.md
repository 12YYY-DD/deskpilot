# DeskPilot — 通用电子设备专家系统与远程桌面协同 Agent（v2.0.0-alpha）

DeskPilot 是一套运行在 Windows 个人电脑上的**通用电子设备操作专家系统**：无需公网 IP 或内网穿透，通过**飞书 WebSocket 长连接**接收手机语音条、文字与图片指令，在本地以后端 **`0 MB` GPU 显存常驻**运行离线中文语音转写、C++20 原生桌面观察与多模态 Tool-Calling 专家循环——**无需为陌生软件编写专属适配器**，即可自主查找入口（含 Windows MSIX 商店应用 1 步秒开）、操作界面、通过全屏 `effect_mad` 与局部 `local_mad` 判断操作是否生效、实时接住中途改要求（Live Steering 2.0），并将真实产出文件自动核验回传。

前端采用前后端 C/S 解耦的**原生 C++20 Qt 6.9.3 浅色毛玻璃桌面控制中心（`dist_qt\DeskPilot.exe`、`DeskPilot.lnk` + Win32 Job Object 零孤儿托管 + 开机静默托盘自启）**，内置**专家实时思考预览、自动 / 单步放行门控、暂停 / 继续 / 即时停止**以及**三档访问权限切换（严格护栏 / 智能免批 / 完全访问）**。

- 详细架构设计（v2.0 三支柱与 C/S 协议）：见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- 项目双对话协同工作流与文档目录治理规范（严禁写 C 盘）：见 [`docs/WORKFLOW.md`](docs/WORKFLOW.md) 与 [`AGENTS.md`](AGENTS.md)
- 演进路线图与真机诊断实验台账：见 [`plan/v2_expert_system_plan.md`](plan/v2_expert_system_plan.md)
- 完整版本演进史与每轮问题/技术栈/方案记录：见 [`CHANGELOG.md`](CHANGELOG.md)
- 阶段交接手册与全量 26 项门禁命令：见 [`交接/IMPLEMENTATION_PLAYBOOK.md`](交接/IMPLEMENTATION_PLAYBOOK.md)

---

## 一、v2.0 核心架构与桌面控制台亮点

| 层级 | 模块位置 | 核心能力与指标 |
| --- | --- | --- |
| **桌面表现层 (`Desktop Qt 6.9.3 Client`)** | `desktop_qt/src/*`<br>`desktop_qt/resources/styles/light_glass.qss`<br>`scripts/Build-DesktopQt.ps1`<br>`scripts/Install-DesktopShortcut.ps1` | 原生 C++20 Qt 6.9.3 Widgets 浅色毛玻璃客户端（`dist_qt\DeskPilot.exe`，Win11 DWM Acrylic/Mica + 外置 QSS + Fusion 浅色托盘菜单）；左栏集成 **专家运行与单步控制面板**（实时思考摘要与下一步动作预览、`自动`/`单步放行` 切换、`▶ 单步放行`/`⏩ 继续`/`⏸ 暂停`/`⏹ 停止任务`、**三档访问权限下拉框**）；Win32 Job Object（`KILL_ON_JOB_CLOSE`）零孤儿退出；点右上角 `×` 瞬隐真退出，支持 `--start-minimized` 开机静默托盘自启、飞书双向消息同步、DeepSeek 余额与双档模型热更新 |
| **第 0 层：飞书网关、离线语音与本机 IPC** | `deskpilot/gateway_feishu.py`<br>`deskpilot/asr_local.py`<br>`deskpilot/ipc_server.py`<br>`deskpilot/telemetry.py`<br>`deskpilot/config.py` | 独立线程 `lark.ws.Client` 长连接 + 主人 `owner_open_id` 强白名单；PyAV 纯内存 `.opus` 解码 + `faster-whisper` 纯 CPU INT8 离线语音转写（**`0 MB` GPU 显存**）；卡片回调 `< 1 ms` 异步唤醒；`LocalIpcServer` 仅监听 `127.0.0.1` + 每进程随机令牌鉴权 + 并发分发 + 全脱敏只读诊断镜像（`logs/ui_state_snapshot.json` 与 `logs/ui_events.jsonl`）；`--parent-pid` 看门狗 + `logs/daemon.pid` 防双连 |
| **第 1 层：C++20 原生高速引擎 (`Observer & Core`)** | `native/src/uia_snapshot.cpp`<br>`native/src/dxgi_capture.cpp`<br>`native/src/win32_input.cpp`<br>`native/src/takeover_hook.cpp` | 静态编译 `deskcore.dll`（纯 C-ABI，0 外部 MinGW DLL 依赖）；`IUIAutomationCacheRequest` 单缓存抓树（`< 30 ms`）+ 默认零显存 `GDI BitBlt(CAPTUREBLT)` -> `PrintWindow`（独显直连 MUX 下严格 `0 MB` VRAM）；`SendInput(0x41475901)` + 文本/图片/`CF_HDROP` 原子剪贴板 + CoreAudio 音量 + `WH_MOUSE_LL`/`WH_KEYBOARD_LL` `< 0.1 ms` 真人碰键鼠让权 |
| **第 2 层：通用 Computer-Use Harness (`deskpilot/harness/`)** | `deskpilot/harness/agent_loop.py`<br>`deskpilot/harness/llm_client.py`<br>`deskpilot/harness/seat_lock.py`<br>`deskpilot/harness/memory.py` | 彻底退役旧 v1 规则状态机（净减负 `-11,659` 行）；原生 OpenAI 真多轮 `assistant(tool_calls) -> tool` 对话（滑动保留最近 2 帧原图 + 6500 字工具输出零二次截断）；快慢双档自动路由（日常 `deepseek-flash` -> 连卡 2 步或实时纠偏自动升 `deepseek-v4-pro` 破局）；**进展驱动无进展暂停状态机**（安全上限 80 步，连卡 4 步自动暂停待命）；**Live Steering 2.0 中途改单抢占**；每轮自动落盘四维诊断轨迹 `logs/v2_runs/<run_id>/` |
| **第 3 层：控制物件体系 (`deskpilot/devices/`)** | `deskpilot/devices/base.py`<br>`deskpilot/devices/app_catalog.py`<br>`deskpilot/devices/windows_desktop.py` | 统一抽象 `DeviceDriver`（统一 `0..1000` 归一化坐标系）；`WindowsDesktopDriver` 提供 12 项正交原子工具（含 `read_text_file` 分页读长文件、`save_screenshot` DPI 感知无裁边高清截屏、基于 `Get-StartApps` 的 Windows MSIX/Store 应用 1 步秒开、以及纯 CPU Pillow `compute_roi_mad` 局部 `local_mad` 攻克 1 像素光标盲区） |
| **第 4 层：工具级安全中间件 (`Guardrails`)** | `deskpilot/harness/guardrail_middleware.py`<br>`deskpilot/guardrails.py` | 支持三档访问权限实时热切：**`🛡️ 严格护栏`**（默认：真凭据/扫码/验证码/监考 `HUMAN_HANDOFF_GATE` 0 点击硬停 + 高危发送/删除/Shell `RED_LIGHT` 红框审批与二次防漂移核验）、**`⚡ 智能免批`**（常规 UI 免批，保留合规硬停与高危 Shell 审批）、**`🔓 完全访问`**（跳过全部审批与启发式拦截直接执行）；**全部三档模式均强制保留物理真人键鼠 `< 0.1 ms` 接管锁** |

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
   - 填入 `[deepseek]` 的 `api_key`（推荐使用支持原生多模态 Tool-Calling 的 `deepseek-flash` + `deepseek-v4-pro`）；
   - 可选在 `[agent]` 配置 `permission_mode = "strict"`（或 `"auto_approve"` / `"full_access"`，亦可在 Qt 面板随时热切）。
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

### 1. 专属产出归档目录 `E:\deskpilot\outputs\` 与四维诊断 `E:\deskpilot\logs\`
- `outputs\deliverables\<run_id>\`：每轮专家任务专属产出目录（完成后自动核验并回传飞书）
- `outputs\captures\`：快捷截屏与入站图片归档
- `logs\v2_runs\<run_id>\`：每步四维诊断日志（`trace.jsonl`、`step_XX.jpg`、红十字点击图 `step_XX_click.jpg`、`summary.json`）

### 2. 日常原生 Qt 6.9.3 桌面控制中心（推荐，无黑框、后端 `0 MB` 显存）
- 编译并一键打包独立运行目录 `dist_qt\DeskPilot.exe`：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Build-DesktopQt.ps1
  ```
- 安装桌面快捷方式（指向 `dist_qt\DeskPilot.exe`，支持附加 `-StartMenu` 同时安装至开始菜单）：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Install-DesktopShortcut.ps1
  ```
- 双击桌面 **`DeskPilot.lnk`** 启动；点击右上角 `×` **零延迟隐藏窗口并彻底退出前后端**（0 残留后台进程）；如需后台值守请点击标题栏「后台托盘」按钮，右键托盘菜单采用清晰白底 `Fusion` 样式。

### 3. 宿主机真实桌面硬件自检（首次运行前建议执行）
直接双击仓库根目录的 **`Run-Host-Check.cmd`**，将自动验证 `deskcore.dll` 静态编译完整性、UIA 抓树耗时、`0 MB` GPU 显存截屏及 5 秒真人碰键鼠实时让权。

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
# 预览生成的 Task Scheduler XML（默认 DesktopClient 模式 -> dist_qt\DeskPilot.exe --start-minimized）
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action DryRun

# 安装开机自启任务（登录时 AtLogOn + InteractiveToken + HighestAvailable + PT0S 无 72 小时限制 + 崩溃自动重启）
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action Install

# 查询状态 / 卸载
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action Status
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action Uninstall
```

---

## 五、常用手机飞书与桌面端指令示例

- **0-Token 极速系统指令**：`截屏` / `任务状态` / `复位接管` / `取消` / `严格护栏` / `智能免批` / `完全访问`
- **陌生软件端到端任务 + 中途实时改要求（Live Steering 2.0）**：
  - 「帮我读取 `E:\deskpilot\交接\IMPLEMENTATION_PLAYBOOK.md` 的内容，然后打开 Notion 新建一篇页面写一份简明阶段总结，写完后在产出目录留存一份总结的 md 备份和 Notion 页面截图发我」
  - 执行中途随时追加一句：「正文末尾再加一条『下一步将演进为 v2.0 通用专家系统』」-> 自动抢占过时步骤、升 `deepseek-v4-pro` 转向写入并交回真实文件。
- **单步观察与精细调试**：在 Qt6 运行面板点选 **`单步放行`**，即可在每一步点击/输入前预览模型思考与目标参数，按 **`▶ 单步放行`** 逐步确认或随时点击 **`⏹ 停止任务`**。
