# DeskPilot — 手机远程语音/图文操控电脑的多任务桌面 Agent（v0.6.0）

DeskPilot 是一套运行在 Windows 个人电脑上的远程桌面协同代理：无需公网 IP 或内网穿透，通过**飞书 WebSocket 长连接**接收手机语音条、文字、图片与图文混排指令，在本地以 **`0 MB` GPU 显存常驻**完成离线中文语音转写、高速 C++20 桌面观察与安全操控；提供**零显存桌面控制中心（`DeskPilot.lnk` 无黑框运行 + 系统托盘常驻）**，双向同步飞书消息流、实时查看 DeepSeek 余额与模型调用，内置**「电脑系统 (`system`) / 网页 (`web` 绑定 Edge 事前定仓) / 软件 (`software` 三级调动)」顶层三域分类与跨轮连续记忆**，支持将独立或长程复杂任务委派给本机 **Antigravity（`Playground` 无项目隔离模式）** 或网页 **ChatGPT** 并统一归档至 `outputs/` 专属目录。

- 详细五层架构与零显存桌面控制台设计：见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- 双对话（架构师只读对话 + 施工对话）接力规范与最新里程碑台账：见 [`docs/IMPLEMENTATION_PLAYBOOK.md`](docs/IMPLEMENTATION_PLAYBOOK.md)

---

## 一、五层架构与零显存桌面控制台亮点

| 层级 | 模块位置 | 核心能力与指标 |
| --- | --- | --- |
| **桌面控制中心与观测总线 (`Desktop UI`)** | `deskpilot/telemetry.py`<br>`deskpilot/ui/*`<br>`scripts/Install-DesktopShortcut.ps1` | 纯 CPU GDI `tkinter`/`ttk` 零显存控制台（**`0 MB` GPU 显存**），桌面快捷方式 `DeskPilot.lnk` 零黑框启动 + Win32 单实例互斥 + 系统托盘常驻；双向同步飞书收发消息流、支持电脑端本地直发指令与内嵌红灯审批；链接 DeepSeek `/user/balance` 实时余额查询（非官方中转优雅降级）、三档模型热切换与 Token 统计；五层遥测与 `outputs/` 近期产物一键定位 |
| **第 0 层：飞书网关与本地语音 (`Gateway & ASR`)** | `deskpilot/gateway_feishu.py`<br>`deskpilot/asr_local.py`<br>`deskpilot/config.py` | 独立线程 `lark.ws.Client` 长连接（隔离事件循环）；主人 `owner_open_id` 强白名单 + 首次配对只读模式；PyAV 纯内存 `.opus` 解码（无需 `ffmpeg.exe`）+ `faster-whisper` 纯 CPU INT8 中文桌面热词转写（`~0.5s`，**`0 MB` GPU 显存**）；卡片回调 **`< 1 ms`** 唤醒主协程防飞书 `200340` 超时；`outputs/` 四分区自动建仓 |
| **第 1 层：混合高速观察层 (`Observer`)** | `native/src/uia_snapshot.cpp`<br>`native/src/dxgi_capture.cpp` | C++20 静态编译 `deskcore.dll`（纯 C-ABI，0 MinGW 动态依赖）；`IUIAutomationCacheRequest` 单缓存批量抓树（`~15–23 ms < 30 ms`）+ IoU 合并 + 透明阴影窗免疫 + 模态遮挡裁剪；默认零显存 `GDI BitBlt(CAPTUREBLT)` -> `PrintWindow`（独显直连 MUX 下严格 `0 MB` VRAM，支持显式开启 iGPU DXGI）+ SoM `[id]` 画框 + SSE2 SIMD MAD 动画静止器 |
| **第 2 层：分层规划与双轨调度 (`Planner & Scheduler`)** | `deskpilot/llm_deepseek.py`<br>`deskpilot/scheduler.py`<br>`deskpilot/blackboard.py`<br>`deskpilot/stage_runner.py` | DeepSeek-V4/V4.1 路由（`deepseek-v4-pro` 深度规划 / `deepseek-flash` 关闭思考链极速单步原生多模态看图 + 10×10 坐标网格 + 帧差无变化告警）；**三域规范分类 + `EventContextPool` 跨事件产物池 + `ConversationHistory(8 轮)` 跨轮记忆**；`CAP_BG` 并行池 + 非破坏性焦点检查（保护右键菜单与 `#32770` 另存为窗）；教务任务 `JobBlackboard` 与零 Token `DONE.json` 监听 |
| **第 3 层：原生执行与领域容器 (`Executor`)** | `native/src/win32_input.cpp`<br>`native/src/takeover_hook.cpp`<br>`deskpilot/domain_executors.py`<br>`deskpilot/adapters/*` | `SendInput` 携带魔数签名 `0x41475901` 与硬件多媒体键；文本 / 图片 / `CF_HDROP` 本地文件全格式原子剪贴板事务；CoreAudio `get_volume`/`set_volume` 回传真实前后音量轨迹；`WH_MOUSE_LL`/`WH_KEYBOARD_LL` 真人碰鼠标或双按 `Esc` `< 0.1 ms` 自动让权；左手全鼠标正交坐标与 `paste_text(replace=True)`；右手红绿灯受控 PowerShell；`WebEdgeExecutor` 事前定仓归档；软件域**三级应用调动**、微信/QQ/飞书防错发、Antigravity `Playground` 与 ChatGPT 网页隔离适配器 |
| **第 4 层：验证与红绿灯护栏 (`Verifier & Guardrails`)** | `deskpilot/guardrails.py` | 绿灯自动执行 / **红灯（发送/提交/删除/付款/输入态回车/高危系统 PowerShell 命令）画红框推飞书确认（桌面控制中心同步审批条）并立释焦点锁** + 审批后 `verify_before_commit` 二次防串台核验 / **登录过期、滑块图形验证码、监考闭卷考试 100% 零点击硬停机转人工** |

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
   - 填入 `[deepseek]` 的 `api_key`。
2. **先启动 DeskPilot**（双击桌面 `DeskPilot.lnk` 控制台，或双击仓库根目录 `Start-DeskPilot.cmd`），等待显示飞书 WebSocket 长连接客户端已启动。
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
2. 电脑端 `Start-DeskPilot.cmd` 控制台（或桌面控制台日志区）会立即拦截并醒目打印：
   ```text
   [DeskPilot 首次配对只读模式] 拦截到待绑定发送者消息
   发送者 open_id : ou_xxxxxxxxxxxxxxxxxxxxxxxx
   ```
3. 将该 `open_id` 填入 `config.toml` 的 `feishu.owner_open_id`，保存后重启 DeskPilot 即完成绑定！

---

## 三、Windows 笔记本「息屏不休眠、不弹锁屏密码」设置指南

Windows 锁屏界面（`Win+L`）与 UAC 弹窗运行在系统隔离的 **Secure Desktop**，操作系统会拒绝一切桌面自动化输入（DeskPilot 生产模式会显式报错 `-6` 提醒人工介入，绝不盲点）。为保证出门在外手机随时可远程操控，建议按以下 4 步设置电源与锁屏策略：

1. **接通电源时不睡眠**：`设置` -> `系统` -> `电源和电池` -> `屏幕和睡眠` -> 将「接通电源时，让设备进入睡眠状态」设为 **从不**（屏幕关闭时间可按需设为 5–15 分钟以省电护屏）。
2. **关闭自动锁屏/唤醒输密码**：
   - `设置` -> `账户` -> `登录选项` -> 「如果你已离开，Windows 应在何时要求你重新登录？」设为 **从不**；
   - 取消勾选屏幕保护程序的「在恢复时显示登录屏幕」。
3. **（可选）合盖不休眠**：打开 `控制面板` -> `硬件和声音` -> `电源选项` -> `选择关闭盖子的功能` -> 将「接通电源时关闭盖子」设为 **不采取任何操作**。
4. **最高权限自启防 UAC 黑屏**：使用下方 `Register-AutoStart.ps1` 注册计划任务，确保启动带管理员权限的游戏启动器（如米哈游启动器 / Steam 驱动更新）时不触发 UAC 拦截。

---

## 四、日常运行、专属产出区与开机自启

### 1. 专属产出归档目录 `E:\deskpilot\outputs\`
运行期间产出的全部文件统一归档在 `outputs\`（已在 `.gitignore` 中忽略，不污染代码树）：
- `outputs\deliverables\`：黑板任务成品与网页下载事前定仓归档文件（`web_<ts>_<task_id>\`）
- `outputs\antigravity_tasks\`：Antigravity 独立无项目对话专属产出目录
- `outputs\captures\`：桌面与窗口截图归档
- `outputs\_blackboard_runs\`：复杂任务黑板工作区

### 2. 日常桌面控制中心（推荐，无黑框、`0 MB` 显存）
- 安装桌面快捷方式（支持附加 `-StartMenu` 同时安装至开始菜单）：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Install-DesktopShortcut.ps1
  ```
- 安装完成后直接双击桌面 **`DeskPilot.lnk`** 启动；点右上角关闭自动缩至系统托盘继续后台值守，右键托盘可一键复位接管或彻底退出。

### 3. 宿主机真实桌面硬件自检（首次运行前建议执行）
直接双击仓库根目录的 **`Run-Host-Check.cmd`**，将自动验证：
- `deskcore.dll` 静态编译完整性与跨进程靶窗 8 项门禁；
- 真实桌面的 UIA 抓树耗时、零显存截屏（输出预览至 `logs\host_check_preview.jpg`）、`0 MB` GPU 显存核验；
- 5 秒真人触碰物理鼠标 / 点击 / 双按 `Esc` 实时让权检测。

### 4. 命令行启动、编译与全量自检
- 命令行终端启动（排障用）：**`Start-DeskPilot.cmd`**
- 非阻塞快速自检（PowerShell 5.1）：
  ```powershell
  E:\Anaconda\Anaconda3\envs\deskpilot\python.exe -X utf8 -B -s -E -m deskpilot.main --check
  ```
- 重新编译 C++20 原生内核：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Build-Native.ps1 -Clean
  ```

### 5. 注册 Windows 开机最高权限自启（需管理员 PowerShell）
```powershell
# 预览生成的 Task Scheduler XML（无需管理员权限，不改系统设置）
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action DryRun

# 安装开机自启任务（登录时 AtLogOn + InteractiveToken + HighestAvailable + 无 72 小时限制 + 崩溃自动重启）
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action Install

# 查询状态 / 卸载
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action Status
powershell -NoProfile -ExecutionPolicy Bypass -File E:\deskpilot\scripts\Register-AutoStart.ps1 -Action Uninstall
```

---

## 五、常用手机飞书语音/文字指令示例

- **0-Token 极速系统指令**：`截屏` / `任务状态` / `复位接管`
- **系统域跨轮记忆与精准回滚**：「把电脑音量调成 5，把屏幕亮度调成 60」-> 下一句直接说「调回来」，凭 `ConversationHistory` 真实前后读数原路还原。
- **系统域与三域串联**：「把电脑音量调成 8，然后去网页搜一张风景照片下载到本地，最后上传给 Antigravity 无项目新对话写文案」
  - 自动按 `[系统] -> [网页-Edge] -> [软件]` 排入事件队列，Edge 另存为直落 `outputs\deliverables\web_*` 专属仓，并通过 `EventContextPool` 把本地文件纯绝对路径传入 Antigravity `Playground` 新对话。
- **多任务并发执行**：「帮我先启动星铁更新，顺便给微信里的张三发句晚上八点开黑」
  - 游戏在 `CAP_BG` 后台更新就绪后截图报信；微信通过三级调动唤醒并粘贴草稿不按回车，画红框发飞书审批卡（桌面控制中心同步审批条），点击确认且二次核验聊天窗口标题未变后再发送。
- **跨软件长程黑板协同**：「去查看学习通信号与系统作业并逐一截图，让 Antigravity 开新对话解决后发我审阅」
  - 自动滚屏多页采集、委派独立新对话生成成品归档至 `outputs\deliverables\` 并直传手机飞书审阅返修。
