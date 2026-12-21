# BuddyDock · 双引擎隔离工作台

把一份已经安装好的 Windows 软件（默认支持 **WorkBuddy** 与 **Codex**）拖进 BuddyDock，生成 **两个互不相通的隔离客户端**：一个走 **L2 应用级完全隔离**，一个走 **L3 系统级完全隔离**，让两个账号能在同一台电脑上同时在线、各自登录、互不覆盖数据。客户端关闭时会自动加密保存该账号的登录信息，下次启动自动恢复。

> 只复制 / 克隆你自己提供的软件，不修改官方客户端文件，不注入进程，不代理网络，不共享或合并账号额度。使用前请确认符合目标软件的服务条款。

## 1.7.0 新增：五种多 Agent 协作模式（把画布里的 Agent 编排成流程）

把「多 AI Agent 协同开发的五种设计模式」做进 BuddyDock：**流程编排与交付记录**——BuddyDock 只负责按模式生成步骤、分派给协作画布里的隔离 Agent、记录每一步的交付摘要与结论，**不会代替 Agent 在本机执行任务，也不会自动截图或点击**。

| 模式 | 定位 | 参与节点 | 自动生成的步骤顺序 | 适用场景 / 关键 |
|---|---|---|---|---|
| **并行开发** Parallel Development | 同题分工 · 同时开工 · 最后整合 | 2–8 个执行 Agent | 每个节点一个「执行」→ 首个节点追加「整合」（依赖全部执行） | 多模块功能开发、可独立完成的修正 / 关键：独立子任务 + 整合环节 / 风险：整合冲突 |
| **接手开发** Sequential Handoff | 阶段性交接 · 模型切换 · 额度不足时续接 | 2–8 个阶段 Agent | 按节点顺序串成「阶段 1 → 阶段 2 → …」链，上一步完成才激活下一步 | 长任务中途换人 / 关键：Context 交接 / 风险：交接信息丢失 |
| **审查与迭代** Review & Iteration | 生成 → 审查 → 修正 → 复审 | 恰好 2 个（产出 + 审查） | 1 号「产出」→ 2 号「审查」；审查退回时自动追加下一轮「修正 → 复审」，最多 `max_rounds`（1–5，默认 3）轮 | Code Review、测试、安全审查 / 关键：明确验收标准 / 风险：审查标准模糊 |
| **委派协作** Delegation | 主 Agent 规划分派 → 专项执行 → 汇总 | 2–8 个（首节点为主 Agent） | 首节点「主 Agent · 分派」→ 其余节点「执行」并行 → 首节点「主 Agent · 汇总」（依赖全部执行） | 资料查询、专项分析、常规执行 / 关键：委派范围清楚 / 风险：范围蔓延 |
| **聚合与决策** Ensemble & Evaluation | 多方案独立产出 → 单一决策者评估 | 2–8 个提案 Agent + 可选评估节点 | 每个节点一个「提案」（并行）→ 「评估」（依赖全部提案），评估者由 `judge_node_id` 指定或留空表示主 Agent/用户 | 架构选型、复杂问题、重大技术决策 / 关键：同一问题 + 统一评估标准 / 风险：资源重复消耗 |

- **协作任务状态机**：`draft`（草稿）→ `running`（进行中）→ `done`（已完成）/ `blocked`（等待人工裁决）/ `cancelled`（已取消）；步骤状态 `pending → active → done / skipped`，依赖全部完成的步骤才会被激活。
- **审查失败自动迭代，用满轮次转人工**：审查步骤 `decision=fail` 且未用满轮次时自动追加下一轮「修正（产出节点）→ 复审（审查节点）」；用满 `max_rounds` 仍不通过则任务进入 `blocked` 等待人工裁决（`accept` 接受交付 / `reject` 判定不通过），裁决后任务才进入 `done`。
- **人工裁决**：`blocked` 任务可在界面、MCP、HTTP 或 CLI 提交 `decision=accept/reject` 交付人工结论；`done` / `cancelled` 任务不可再推进，未结束任务可随时取消（未完成步骤标为 `skipped`）。
- **新中转工具（共 19 个）**：`buddydock_collab`，`action` 支持 `modes`（五种模式定义）/ `list` / `get` / `create`（`mode/task/node_ids`，可选 `title/judge_node_id/max_rounds/auto_start`）/ `start` / `complete`（`run_id/step_id/output/decision`）/ `cancel` / `remove`（需 `confirm=true`）。`buddydock_status` 增加协作摘要（`count/running/draft/blocked/done/modes`）；`buddydock_canvas` 的 `slot_tools` 加入 `buddydock_collab`；HTTP 新增 `GET /v1/collab?action=&run_id=`；CLI 新增 `collab [modes|list|get|create|start|complete|cancel|remove]` 子命令；MCP `initialize` 说明同步更新。
- **只读与安全边界**：`--read-only` 下允许 `modes/list/get`，拒绝 `create/start/complete/cancel/remove`（HTTP 403）；`remove` 未带 `confirm=true` 返回 `confirmation_required`；节点必须已加入协作画布，移出画布后对应步骤标记 `node_exists=false`（历史记录保留）。
- **新界面「协作模式」页（侧边栏 03）**：顶部五张模式卡片横排（名称、英文名、定位、目标、关键、风险，按模式着色）；下方为创建表单（模式说明、任务描述、标题、按角色顺序点选画布中的 Agent、聚合与决策的评估节点单选、创建并开始 / 创建任务）；再下方是协作任务列表（状态胶囊、进度、审查轮次、步骤行与交付摘要、当前提示、结果与裁决提示），进行中的步骤行内直接「完成本步」（审查步骤为「通过 / 退回修改」），`blocked` 任务提供「人工裁决」。步骤交付对话框支持填写交付摘要、审查结论（通过/退回修改）、评估决策与人工裁决。
- **状态兼容与演示种子**：旧 `state.json` 缺少 `collab` 字段时自动补 `{"runs": []}` 并清洗非法数据；演示种子自动放入 1 个「并行开发 · 进行中」与 1 个「审查与迭代 · 已完成（审查通过）」示例任务；`reset_demo` 一并重置。

## 1.6.0 新增：通用 GUI 自动化（让其他 AI Agent 直接操作任意软件界面）

- **两个新中转工具（1.6.0 时增至 17 个）**：`buddydock_ui_snapshot` 读取任意目标窗口的 UI Automation 控件树并截图（返回 `snapshot_id`、窗口信息、`e1…` 控件引用、相对窗口坐标与 PNG 截图）；`buddydock_ui_act` 通过控件引用 `ref` 或窗口相对坐标 `x/y` 执行点击、双击、右键、`invoke`、`set_value`、`type`（支持 Unicode 中文与 `replace`）、`key`（如 `Enter`、`Ctrl+S`）、`scroll`、`drag`、`wait`，并可 `with_snapshot=true` 附带新快照。
- **目标窗口四选一**：`slot_id`（运行中的隔离槽位，按槽位 PID 定位窗口）、`hwnd`、`pid` 或 `keyword`；Agent 可先 `buddydock_list_windows` 找窗口，再直接读取和操控。
- **画布授权 + 急停**：画布节点新增「AI 界面操控」开关（`ai_control`，**默认关闭**）；受管槽位必须已加入协作画布且开启开关，`buddydock_ui_act` 才允许执行；未开启时仍可只读快照。画布顶部新增「急停 AI 操控」一键关闭所有节点的操控权限。
- **安全边界**：`buddydock_ui_snapshot` 在 `--read-only` 下可用，`buddydock_ui_act` 在只读模式被拒绝；密码框永不读取 `value`（返回 `null`），UAC / 安全桌面窗口（consent.exe、credentialui、logonui、lockapp 等）直接拒绝；`ref` 只在所属 `snapshot_id` 内有效，过期返回 `stale_ref`。
- **审计日志**：每次 `buddydock_ui_act`（成功、拒绝、失败）追加写入状态文件同目录的 `ui-audit.jsonl`，记录动作类型、可确认的槽位与 hwnd/pid、规范 ref、整数坐标、方法或错误码及 `text_length`/`have_text`。**不记录输入原文、键名、窗口标题或错误消息**。只读模式拒绝动作也会尝试写审计，状态文件保持只读。
- **三个入口全部支持**：MCP `tools/call` 支持两个 UI 工具，截图自动拆为 MCP `image` 内容块（`mimeType=image/png`，文本/结构化内容不重复塞 base64）；HTTP 新增 `GET /v1/ui/snapshot`，`POST /v1/call` 可调用 `buddydock_ui_act`；CLI 新增 `ui snapshot` / `ui act`（`--shot` 可把截图存为 PNG；CLI `ui act --ref` 未提供快照 ID 时按相同过滤选项补拍并绑定新快照）。
- **界面更新**：协作画布右侧已选节点显示「AI 界面操控 已开启/已关闭」、说明与「允许 AI 操控 / 关闭 AI 操控」按钮；节点列表标注「AI 可操控」；顶部新增红色「急停 AI 操控」。
- **打包**：中转程序与主程序均已打入 `uiautomation 2.0.29`（UIAutomationClient 原生 DLL）、`comtypes 1.5.0` 类型库与 Pillow 截图模块，冻结版实测可快照与操控真实窗口。

## 1.5.0 新增：协作画布 + 自动 MCP 链接

- **协作画布（侧边栏 02）**：把隔离槽位以软件节点卡片的形式加入浅色点阵画布，画布中央为 **MCP HUB**，每个加入画布的软件节点通过绿色 MCP 连线自动指向 BuddyDock 中转。节点可拖动并持久化坐标；点击节点可启动 / 停止、聚焦窗口、复制槽位 ID 或移出画布（移出只移除画布节点，保留槽位与隔离环境）。
- **加入画布即自动生成 MCP 绑定**：每个画布节点保存独立 ID（`cv-xxxxxx`）与 `mcp` 对象：`server=buddydock`、`transport=stdio+http`、`command=BuddyDockBridge.exe --mcp`、`http_endpoint=http://127.0.0.1:8765`、`mcp_tool=buddydock_canvas`、`resource_uri=buddydock://canvas/<节点ID>`、对应 `slot_id` 与 9 个槽位常用工具清单；不保存 Token 明文。重复加入会幂等返回原节点并自动补全丢失的绑定。
- **自动启动本机 HTTP 中转**：从工作台卡片点「加入画布」、或在画布右侧「+ 加入画布」时，会自动启动本机 HTTP 中转（若尚未运行），让外部 AI Agent 立即通过 `http://127.0.0.1:8765` 和 MCP stdio 发现并操作画布中的软件；画布顶部提供运行状态、复制 MCP 配置与启停按钮。
- **中转能力扩展（当时 15 个工具，1.6.0 增至 17 个，1.7.0 增至 19 个）**：新增 `buddydock_canvas` 工具（`action=list/add/remove/move`）；`buddydock_status` 增加画布摘要；HTTP 新增 `GET /v1/canvas`；CLI 新增 `canvas [list|add|remove|move]` 子命令。
- **状态联动与兼容**：移除槽位时同步清理其画布节点；演示种子会把示例槽位加入画布并链接 MCP；旧 1.4.0 演示状态首次打开 1.5.0 时自动迁移前两个槽位；用户手动清空画布后不会再次自动加回。

## 1.4.0：Agent 中转

- **三种统一入口**：新增独立中转程序 `BuddyDockBridge.exe`（源码为 `agent_bridge.py`），提供 **MCP stdio**、**本机 HTTP JSON API** 与 **命令行 CLI** 三种方式，外部 AI Agent 不需要了解 Windows 权限、隔离用户或 VirtualBox 细节，就能直接操作 BuddyDock。
- **中转工具（1.4.0 起 14 个，1.5.0 扩展为 15 个，1.6.0 扩展为 17 个，1.7.0 扩展为 19 个）**：状态概览、槽位列表/详情、识别来源、检测本机 Codex、创建/准备/启动/停止/移除槽位、查看日志、管理 L3 模板、枚举桌面窗口与聚焦窗口，以及 1.5.0 新增的协作画布管理（`buddydock_status` … `buddydock_canvas`）。
- **MCP 即插即用**：支持 MCP 的 Agent 客户端只需把 `BuddyDockBridge.exe --mcp` 配成 stdio server，即可通过 `tools/list` / `tools/call` 使用全部能力；设置页提供「复制 MCP 配置」。
- **本机 HTTP 中转**：默认监听 `127.0.0.1:8765`，除 `/health` 外均需 `Authorization: Bearer <token>`（Token 存放于 `%LOCALAPPDATA%\BuddyDock\bridge-token.txt`，可用环境变量 `BUDDYDOCK_BRIDGE_TOKEN` 或 `--token` 覆盖）；界面「设置 → Agent 中转」可一键启动/停止并复制 Token。
- **更安全的默认边界**：HTTP 只允许绑定本机回环地址；`--read-only` 全局只读模式会拒绝创建/准备/启动/停止/移除/聚焦/模板修改；移除槽位或模板仍需显式 `confirm=true`；修改类调用在服务内串行执行，避免并发操作同一状态。
- **窗口联动**：Agent 可枚举当前桌面可见窗口并按关键字过滤，按 `hwnd` 或 `pid` 将目标窗口切到前台，方便在多个隔离客户端之间切换。

## 1.3.0 优化亮点

- **启动更快**：首屏只构建工作台，隔离策略 / 虚拟机模板 / 运行日志 / 设置改为首次点开时按需构建；VirtualBox 环境检测从阻塞启动改为后台线程，检测期间界面先显示「检测中…」并自动刷新（源码实测真实模式窗口初始化约 2.9s → 0.5s，演示模式约 2.3s → 1.2s）。
- **轮询与重绘更省**：界面每 130ms 只读轻量版本号，状态未变化时不再深拷贝整个状态；状态变化时用签名比对，只重绘发生变化的槽位卡片或日志区，追加日志不再连带重建全部卡片。
- **L2 准备更快**：程序副本改用 `robocopy /MT:16` 多线程复制；`icacls` 改为仅在槽位根目录授予 `(OI)(CI)M` 可继承权限，不再对数千个文件逐个 `/T` 处理（已实测子文件自动继承，无需逐文件授权）。
- **异常退出可自动恢复**：启动时检查 `provisioning` / `starting` / `stopping` 等中断状态并恢复到可继续操作的状态（如准备中→可重试、启动中→可启动、停止中→运行中可再次停止），不再出现槽位永久卡在「处理中…」的情况。
- **创建槽位原子化**：多槽位创建先整体校验级别与名称，落库过程中任何异常都会回滚内存状态，不会留下半成品槽位或跳号。
- **日志导出**：运行日志页新增「导出日志」按钮，可把全部日志导出为 UTF-8 文本文件；状态文件写入增加 `fsync` 持久化。
- **版本与构建更可维护**：`core.models.APP_VERSION` 作为唯一版本来源，安装程序版本资源、Inno Setup 与 `win/l2.ps1` 探针由单元测试校验一致；构建报告自动写入 `dist\BUILD-REPORT-<版本>.json`；冒烟截图改为逐页串行，截图与页面名称一一对应。

## 快速开始

### 1. 安装版（推荐，1.2.0 起为真正的 Windows 软件）

下载 `dist\BuddyDock-Setup-1.7.0.exe` 双击安装：

- 安装位置：`%LOCALAPPDATA%\Programs\BuddyDock`（**每用户安装，不需要管理员权限**，不需要预装 Python）；
- 桌面与开始菜单各生成一个 `BuddyDock` 快捷方式，程序带图标与版本信息（文件属性 → 详细信息 → 产品版本 `1.7.0`）；安装目录同时包含独立中转程序 `BuddyDockBridge.exe`（版本 `1.7.0`）；
- 卸载：`开始菜单 → BuddyDock → 卸载 BuddyDock`，或「设置 → 应用」卸载；卸载只删程序，保留 `%APPDATA%\BuddyDock` 里的槽位记录，需要时手动删除即可；
- 运行本身不需要管理员，只有「准备 / 启动 / 停止 / 移除 L2 槽位」时才会弹出一次 UAC。

### 2. 便携版（免安装）

解压 `dist\BuddyDock-Portable-1.7.0-win64.zip`，双击 `BuddyDock\BuddyDock.exe` 即可，绿色无痕（状态仍写在 `%APPDATA%\BuddyDock`）；同一目录下的 `BuddyDockBridge.exe` 是 Agent 中转程序。

### 3. 源码运行（开发用）

```bat
:: 演示模式：完整界面与流程，但不写系统（不建用户、不复制文件、不建虚拟机）
start-demo.bat

:: 本机模式：真实隔离，准备 L2 槽位时会弹出一次管理员授权（UAC）
start.bat
```

或从命令行启动：

```bat
.venv\Scripts\python.exe main.py --demo
.venv\Scripts\python.exe main.py
```

环境准备（仅首次）：

```bat
py -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

当前环境已装好 `.venv`。运行要求：Windows 10/11、Python 3.11+；使用 L3 还需安装 VirtualBox 7.x（`VBoxManage` 可用，Windows 11 家庭版也可用）。

### 4. 自己重新构建安装包

```bat
.venv\Scripts\python.exe scripts\build_windows.py
```

会依次产出：`build\pyinstaller\dist\BuddyDock\BuddyDock.exe`（PyInstaller onedir）→ `BuddyDockBridge.exe`（onefile 控制台中转程序，复制进同目录）→ 冻结版冒烟与中转冒烟 → `dist\BuddyDock-Portable-<版本>-win64.zip` → `dist\BuddyDock-Setup-<版本>.exe`（Inno Setup），并写出 `dist\BUILD-REPORT-<版本>.json`。构建安装包需要 `ISCC.exe`（Inno Setup 6/7，可放在 `tools\inno\`，或用系统 PATH 里的版本）。

## 支持的目标应用

| 应用 | 来源识别方式 | L2 隔离用户 | 独立数据目录 | 关闭时保存的登录信息 |
|---|---|---|---|---|
| WorkBuddy | 安装目录、`WorkBuddy.exe`、桌面快捷方式 | `BD_WBxx` | `C:\Users\<用户>\.workbuddy` | `.workbuddy\auth`、`keyblob`、`login-device-nonce`、`device-id*`、`user-state.json` |
| Codex | 点「检测本机 Codex」自动定位；或拖入 Codex 应用目录 / `ChatGPT.exe` / `codex.exe` | `BD_CXxx` | `C:\Users\<用户>\.codex`（桌面端另有 `AppData\Roaming\Codex`） | `.codex\auth.json`、`AppData\Roaming\Codex\Network`（Cookie） |

Codex 检测优先识别 Microsoft Store 版桌面应用（`OpenAI.Codex` MSIX 包中的 `app\ChatGPT.exe`），其次识别独立安装的 `codex.exe` CLI。通用应用的目录结构仍按原有逻辑处理。

### 登录信息如何保存与恢复

1. 点击「停止」时，BuddyDock 先结束该隔离用户的全部进程，再从该用户的配置目录收集上表所列登录文件。
2. 文件被打包压缩并用 **本机 DPAPI（`LocalMachine`）加密**，写入 `C:\ProgramData\BuddyDock\slots\<槽位ID>\login\login.bin`，同时写 `manifest.json`（仅记录时间、数量与来源，不含明文）；目录 ACL 收紧为仅 SYSTEM 与 Administrators。
3. 下次启动前自动解密恢复**缺失**的文件；如果当前用户目录里的登录文件仍在（例如刚重新登录过），以实时文件为准，不覆盖。
4. 若停止时一个登录文件都没有（尚未登录或已主动退出），旧的登录归档会被清空，避免下次启动把已退出的账号自动恢复。
5. 移除 L2 槽位会连同登录归档一起删除；L3 槽位的登录态随虚拟机磁盘保存，正常关机即可保留。

## 两种隔离级别

| 维度 | L2 应用级完全隔离 | L3 系统级完全隔离 |
|---|---|---|
| 核心机制 | 独立 Windows 本地用户 + 独立程序副本 + 独立数据目录 | 独立 VirtualBox 虚拟机（从模板克隆） |
| 账号登录态 / 会话 | 独立 | 独立 |
| 配置、缓存、个人数据 | 独立（`C:\Users\BD_WBxx\.workbuddy`） | 独立（各自虚拟磁盘） |
| 安装目录与程序文件 | 每槽独立副本（`C:\ProgramData\BuddyDock\slots\<id>\app`） | 位于各自虚拟磁盘 |
| 日志、插件、升级 | 互不影响 | 互不影响 |
| 进程与激活管道 | 独立进程树、独立启动器路径 | 完全独立 |
| 系统注册表 / 后台服务 | 共享宿主 | 独立 |
| 网络栈 / 外设 / 硬件指纹 | 共享宿主 | 独立（NAT 虚拟网卡） |
| 额外成本 | 约一份程序副本的磁盘空间，启动快 | 每槽约 6 GB 内存 + 2 vCPU + 虚拟磁盘 |
| 适用场景 | 日常双账号同机并行，轻量首选 | 软件按硬件 / 机器码限制多实例，或需要隔离注册表、网络、内核 |

拖入后可在「生成两个隔离客户端」向导里用预设 **混合 L2 + L3 / 应用级 ×2 / 系统级 ×2**，也可以逐槽单独切换级别并改名。

## 使用流程

1. 把 WorkBuddy 安装目录（如 `C:\Program Files\WorkBuddy`）或 Codex 应用目录拖到窗口；也可以点「检测本机 Codex」自动定位 Store 版 Codex，或点「选择目录 / 选择程序 / 快捷方式」。
2. 在弹出的向导里为 A、B 两个槽位选择隔离级别与名称，点击「生成 2 个隔离客户端」。
3. L2 槽位会请求一次管理员授权，自动创建隔离用户、生成随机强密码（DPAPI 加密保存）并复制程序副本；L3 槽位需要先在「虚拟机模板」页登记一台已关机、已装好目标软件的 VirtualBox 模板。
4. 在客户端卡片上点「启动」，在弹出的官方客户端窗口里分别登录两个账号。
5. 点「停止」结束客户端时，登录信息会自动加密归档；下次「启动」自动恢复缺失的登录文件。卡片支持 启动 / 停止 / 详情 / 移除；移除会二次确认，并清理对应隔离用户、程序副本、凭据、登录归档与配置目录（L3 删除克隆虚拟机，模板不受影响）。

## Agent 中转（1.4.0 新增，1.5.0 画布增强，1.6.0 界面操控）

安装版中转程序位于 `%LOCALAPPDATA%\Programs\BuddyDock\BuddyDockBridge.exe`；源码运行为 `.venv\Scripts\python.exe agent_bridge.py`。它和桌面程序读写同一份状态（默认 `%APPDATA%\BuddyDock\state.json`），让其他 AI Agent 不必重复实现提权、隔离用户、进程与虚拟化管理，只需调用中转工具。

### 1. MCP 接入（支持 MCP 的 Agent 客户端）

BuddyDock「设置 → Agent 中转 → 复制 MCP 配置」或「协作画布 → 复制 MCP 配置」会生成可直接粘贴的配置，格式如下：

```json
{
  "mcpServers": {
    "buddydock": {
      "command": "C:\\Users\\<用户名>\\AppData\\Local\\Programs\\BuddyDock\\BuddyDockBridge.exe",
      "args": ["--mcp"]
    }
  }
}
```

源码运行时会自动使用当前 Python 解释器与 `agent_bridge.py --mcp`。可选全局参数放在 `--mcp` 之前：`--demo`（演示模式）、`--state <文件>`（指定状态文件）、`--read-only`（只读）。MCP 使用换行分隔的 JSON-RPC 2.0 stdio，支持 `initialize`、`ping`、`tools/list`、`tools/call`。

用 MCP / HTTP 发现画布中的软件：每个画布节点的 `mcp` 绑定会给出 `resource_uri`（`buddydock://canvas/<节点ID>`）、`mcp_tool`（`buddydock_canvas`）与可用 `slot_tools`；Agent 可先调用 `buddydock_canvas`（`action=list`）或 `GET /v1/canvas` 读取画布节点，再用 `buddydock_get_slot` / `buddydock_launch_slot` 等工具操作对应槽位。

### 2. 本机 HTTP JSON API

推荐在桌面程序「设置 → Agent 中转 → 启动 HTTP 中转」启动，或在「协作画布」中加入软件时自动启动（与界面共用同一个引擎，操作结果会实时显示在界面上）；也可以独立启动：

```bat
"%LOCALAPPDATA%\Programs\BuddyDock\BuddyDockBridge.exe" serve --port 8765
:: 只读模式（拒绝所有修改类操作）
"%LOCALAPPDATA%\Programs\BuddyDock\BuddyDockBridge.exe" --read-only serve --port 8765
```

- 默认监听 `127.0.0.1:8765`，只允许本机回环地址；`--port 0` 可用于测试（实际端口看启动输出）。
- 访问 Token 默认读取/生成于 `%LOCALAPPDATA%\BuddyDock\bridge-token.txt`；可用环境变量 `BUDDYDOCK_BRIDGE_TOKEN` 或 `serve --token <值>` 覆盖，`--no-auth` 仅用于本机可信环境。
- 除 `GET /health` 外，所有请求需带 `Authorization: Bearer <token>`（也支持 `X-Bridge-Token` 请求头）。

| 方法与路径 | 作用 |
|---|---|
| `GET /health` | 免鉴权健康检查，返回服务版本与是否需要鉴权 |
| `GET /v1/tools` | 列出全部工具及 JSON Schema |
| `GET /v1/status?include_logs=1&log_limit=10` | 环境、槽位概览与最近日志 |
| `GET /v1/slots` | 槽位列表 |
| `GET /v1/canvas` | 协作画布节点、自动 MCP 绑定与画布级 MCP 接入摘要 |
| `GET /v1/collab?action=list&run_id=` | 协作模式定义（`action=modes`）与协作任务列表/详情 |
| `GET /v1/ui/snapshot?slot_id=&include_screenshot=1&max_elements=80` | 读取目标窗口控件树与截图（也支持 `hwnd` / `pid` / `keyword`；Token 鉴权同其他接口） |
| `GET /v1/logs?limit=50&order=newest_first&level=&slot_id=` | 运行日志（可按级别、槽位过滤） |
| `GET /v1/templates` | L3 模板列表 |
| `POST /v1/call` | 通用调用，请求体 `{"tool":"buddydock_list_slots","arguments":{}}` |
| `POST /v1/tools/<工具名>` | 请求体直接作为该工具参数 |

调用示例（先设置 Token 环境变量 `BUDDYDOCK_TOKEN` 为 Token 文件内容）：

```bat
curl -H "Authorization: Bearer %BUDDYDOCK_TOKEN%" "http://127.0.0.1:8765/v1/status?include_logs=0"
curl -X POST -H "Authorization: Bearer %BUDDYDOCK_TOKEN%" -H "Content-Type: application/json" -d "{\"tool\":\"buddydock_list_slots\",\"arguments\":{}}" http://127.0.0.1:8765/v1/call
```

成功返回 `{"ok": true, "result": ...}`，失败返回 `{"ok": false, "error": {"code": "...", "message": "..."}}`；常见状态码：`400` 参数错误、`401` 未授权、`403` 只读模式拒绝、`404` 未知工具/路径、`409` 引擎状态冲突（如槽位尚未准备）。

### 3. 命令行 CLI

全局参数（`--demo` / `--state` / `--read-only`）放在子命令之前；成功或失败都输出统一 JSON（`{"ok": true, "result": ...}` 或 `{"ok": false, "error": {...}}`）。

```bat
set BD="%LOCALAPPDATA%\Programs\BuddyDock\BuddyDockBridge.exe"
%BD% tools
%BD% status --no-logs
%BD% slots
%BD% get <slot_id>
%BD% canvas list
%BD% canvas add <slot_id>
%BD% canvas move <node_id> --x 0.5 --y 0.5
%BD% canvas remove <node_id 或 slot_id>
%BD% collab modes
%BD% collab list
%BD% collab create --mode review --task "审查登录模块" --node <cv-1> --node <cv-2> --auto-start
%BD% collab complete <run_id> --step s2 --decision fail --output "缺少输入校验"
%BD% collab cancel <run_id>
%BD% collab remove <run_id> --yes
%BD% ui snapshot --slot <slot_id> --shot snapshot.png
%BD% ui snapshot --keyword WorkBuddy --no-screenshot
%BD% ui act click --slot <slot_id> --ref e3
%BD% ui act set_value --slot <slot_id> --ref e2 --text "你好"
%BD% ui act type --slot <slot_id> --x 252 --y 99 --replace --text "中文输入"
%BD% ui act key --slot <slot_id> --key Enter
%BD% logs --limit 20
%BD% inspect "C:\Program Files\WorkBuddy"
%BD% detect codex
%BD% create "C:\Program Files\WorkBuddy" --spec "账号A=L2" --spec "账号B=L2" --auto-prepare
%BD% prepare <slot_id>
%BD% launch <slot_id>
%BD% stop <slot_id>
%BD% remove <slot_id> --yes
%BD% templates list
%BD% windows --keyword WorkBuddy
%BD% focus --hwnd <hwnd>
%BD% call buddydock_status "{}"
```

`remove` 与模板移除需要确认参数（CLI 为 `--yes`）；真实 L2 的准备/启动/停止/移除仍可能触发 Windows UAC 提示。

#### 界面操作注意事项

- 画布授权和急停按受管槽位 PID 生效，使用窗口句柄或关键词定位同一 PID 也要授权。**未匹配槽位的普通桌面窗口仍可直接操作**。需要禁止整个中转执行动作时，使用 `--read-only`。只读仍可获取截图，请保护访问令牌。
- 长输入、滚动和拖动会检查目标焦点、超时与授权。急停无法撤销已经发送的事件或强行中断正在执行的系统调用。若提示权限保存失败，原授权可能仍有效，应停止相关中转并重试。
- `GET /v1/ui/snapshot` 同时接受 `interactive_only=false` 和 `include_screenshot=0`。使用顶层窗口句柄，子控件用 `ref`。坐标是相对窗口左上角的物理像素。若截图经过缩放，横纵坐标分别乘以 `source_width / width` 和 `source_height / height` 后再取整。控件的 `center` 已是物理像素。
- 快照缓存仅在同一个中转进程内有效，保留最近 8 份。CLI 单次启动时应省略 `--snapshot-id`，沿用上次查询的 `--all-controls`、深度和元素上限。界面变化可能导致编号变化，需要严格绑定时请用同一个 HTTP 或 MCP 服务和显式快照 ID。
- `ui act wait --seconds 1` 可省略目标窗口。其他动作的 `--shot 文件.png` 会自动请求操作后快照。若动作使窗口关闭，结果可含 `snapshot_error`，动作已执行，请勿据此自动重试。截图失败时查看 `screenshot_error`。
- `key` 支持英文字母、数字和 Enter、Tab、F1–F12 等命名键，修饰键支持 Ctrl、Alt、Shift、Win 及其别名。其他字符请用 `type`。替换遇到只读控件或 ValuePattern 明确失败时会报错。

### 4. 中转工具清单（19 个）

| 工具 | 作用 | 修改类 |
|---|---|---|
| `buddydock_status` | 环境、版本、槽位概览与最近日志 | 否 |
| `buddydock_list_slots` | 全部槽位列表 | 否 |
| `buddydock_get_slot` | 单个槽位详情 | 否 |
| `buddydock_inspect_source` | 识别安装目录 / exe / 快捷方式对应的目标应用 | 否 |
| `buddydock_detect_source` | 自动检测本机安装的应用（当前支持 `codex`） | 否 |
| `buddydock_create_slots` | 创建 1–6 个槽位（仅写配置，`auto_prepare` 可立即准备） | 是 |
| `buddydock_prepare_slot` | 准备槽位隔离环境（L2 建用户/复制副本，L3 克隆虚拟机） | 是 |
| `buddydock_launch_slot` | 启动槽位中的 AI 软件客户端 | 是 |
| `buddydock_stop_slot` | 停止客户端并归档登录态 | 是 |
| `buddydock_remove_slot` | 移除槽位并清理隔离环境（需 `confirm=true`） | 是 |
| `buddydock_logs` | 查询运行日志 | 否 |
| `buddydock_templates` | 列出 / 登记 / 移除 / 设为默认 L3 模板（修改需 `confirm` 或参数） | 条件 |
| `buddydock_list_windows` | 枚举当前桌面可见顶层窗口（可按关键字过滤） | 否 |
| `buddydock_focus_window` | 按 `hwnd` 或 `pid` 将窗口切到前台 | 是 |
| `buddydock_canvas` | 管理协作画布：`list` 查看、`add` 加入并自动链接 MCP、`move` 更新坐标、`remove` 移出画布（保留槽位） | 条件 |
| `buddydock_ui_snapshot` | 读取目标窗口的 UIA 控件树+截图（`slot_id`/`hwnd`/`pid`/`keyword` 四选一；支持仅可交互控件过滤、元素/深度/截图宽度上限） | 否 |
| `buddydock_ui_act` | 对目标窗口执行界面动作：`invoke`/`click`/`double_click`/`right_click`/`set_value`/`type`/`key`/`scroll`/`drag`/`wait`；受管槽位需在画布中开启「允许 AI 操控」 | 是 |
| `buddydock_collab` | 五种协作模式：`modes` 模式定义、`list`/`get` 查看、`create` 创建任务（自动或手动开始）、`start` 开始、`complete` 完成步骤（审查 `decision=pass/fail`）、`cancel` 取消、`remove` 删除（需 `confirm=true`） | 条件 |

注意事项：

- HTTP 中转服务与桌面程序共享引擎时界面会实时刷新；如果独立启动中转进程，同时又在桌面程序里手动修改槽位，两者不会自动合并内存状态，建议同一时间只由一个入口执行修改类操作。
- 默认端口 `8765` 被占用时，可改用其他端口（如 `--port 8766`），并在 Agent 配置里同步修改。
- 画布加入软件会自动尝试启动 `127.0.0.1:8765` HTTP 中转；若端口被占用或启动失败，界面会提示，MCP 绑定仍会保留，可改用 MCP stdio 或手动指定端口。
- 中转只封装 BuddyDock 已有能力，不绕过隔离边界，也不修改官方客户端或共享账号额度。

## 界面

- **工作台**：拖放区、「检测本机 Codex」入口、两个隔离客户端卡片（状态、隔离用户、程序副本、数据目录、登录态、隔离指纹，操作区含「加入画布 / 画布中」按钮）、隔离边界矩阵、最近动态。
- **协作模式（侧边栏 03）**：五种多 Agent 协作模式卡片、创建表单（任务描述、标题、按角色点选画布 Agent、评估节点）、协作任务列表（状态、进度、审查轮次、步骤行内「完成本步 / 通过 / 退回修改 / 人工裁决」、交付摘要折叠展示、结果与裁决提示）。
- **协作画布**：浅色点阵画布 + 中央 MCP HUB + 软件节点卡片（槽位字母徽章、名称、级别与状态、绿色「MCP 已连接」标签、节点 ID）；节点可拖动并持久化坐标；右侧提供画布概览、已选节点详情（含「AI 界面操控」开关与「允许 / 关闭 AI 操控」按钮）、画布中的软件与可加入的软件；顶部显示 HTTP 中转运行状态，并提供「急停 AI 操控」「复制 MCP 配置」与启停按钮。
- **隔离策略**：L2 / L3 能力对照与逐项隔离矩阵。
- **虚拟机模板**：VirtualBox 检测结果、模板准备步骤、已登记模板管理（设为默认 / 移除）、从已有关机虚拟机登记模板。
- **运行日志**：所有创建、准备、启动、停止、登录态保存/恢复、清理操作记录（同时写入状态文件），支持一键导出文本日志。
- **设置**：运行环境、隔离引擎、Agent 中转（HTTP 启停、MCP 配置 / CLI 示例 / 访问 Token 一键复制）、登录态归档与安全合规边界说明。

界面截图见 `artifacts/smoke-1.7.0/` 与冻结版 `artifacts/exe-smoke/`：工作台、协作画布（自动 MCP 链接）、协作模式（五模式卡片 + 创建表单 + 任务列表）、隔离策略、虚拟机模板、运行日志、设置（含 Agent 中转卡片）、生成向导、客户端详情。

## 项目结构

```
main.py                 启动入口（--demo / --state / --smoke / --probe-elevated）
agent_bridge.py         Agent 中转入口：CLI 子命令 / MCP stdio（--mcp）/ 本机 HTTP（serve）
start.bat               本机模式启动脚本
start-demo.bat          演示模式启动脚本
requirements.txt        依赖：customtkinter、tkinterdnd2、pillow、uiautomation、comtypes
core/
  apps.py               目标应用配置：WorkBuddy / Codex 的用户名前缀、数据目录、登录凭据来源
  paths.py              资源与数据路径：兼容源码运行与 PyInstaller 冻结（_MEIPASS / exe 目录）
  models.py             等级、状态、隔离矩阵、配色等纯数据
  store.py              JSON 状态持久化（原子写入、上限 400 条日志、损坏备份）
  engine.py             槽位状态机 + 协作画布 + 协作任务：创建 / 准备 / 启动 / 停止 / 登录态记录 / 移除 / 模板管理 / 画布节点与自动 MCP 绑定 / 协作任务流程编排
  collab.py             五种多 Agent 协作模式定义与流程状态机（纯数据：模式元数据、步骤生成、依赖激活、审查迭代、人工裁决、取消与进度）
  inspector.py          来源识别：目录、exe、.lnk 快捷方式、Codex MSIX/CLI 定位
  winops.py             管理员检测、快捷方式解析、提权 PowerShell 调用
  winwindows.py         桌面窗口枚举与前台聚焦（纯 ctypes，供中转窗口工具使用）
  uiops.py              通用界面自动化：后台 STA 线程、UIA 控件树、PrintWindow 截图、鼠标/键盘输入、安全窗口拦截与审计
  bridge.py             Agent 中转核心：19 个工具定义与校验、BridgeService、HTTP 服务与 Token、MCP stdio、画布 / UI / 协作工具
  providers/
    demo.py             演示后端（模拟延迟与进程号）
    l2.py               L2 提供者：调用 win/l2.ps1，并传递登录态归档参数
    l3.py               L3 提供者：VBoxManage 克隆 / 启动 / 停止 / 删除
win/l2.ps1              L2 提权脚本：建隔离用户、DPAPI 存密、复制副本、启动 / 停止 / 移除 / 提权探针
win/login-vault.ps1     登录态归档：收集登录文件 → 压缩 → DPAPI 加密；启动时按需恢复
ui/                     CustomTkinter 界面（app / dialogs / widgets / theme）
packaging/
  BuddyDock.spec        PyInstaller 打包配置（onedir、无控制台窗口、内置图标与版本资源）
  BuddyDockBridge.spec  Agent 中转程序打包配置（onefile 控制台、入口 agent_bridge.py）
  BuddyDock.iss         Inno Setup 安装程序脚本（每用户安装、快捷方式、卸载项）
  version_info.txt      BuddyDock.exe 的 Windows 版本资源
  version_info_bridge.txt BuddyDockBridge.exe 的 Windows 版本资源
scripts/build_windows.py 构建脚本：主程序 → 中转程序 → 冻结版与中转冒烟 → 便携包 → 安装程序 → 报告
tests/test_core.py      53 项核心单元测试（含版本一致性、中断状态恢复、创建原子性、协作画布、自动 MCP 绑定与 AI 操控开关/急停）
tests/test_bridge.py    Agent 中转测试（工具生命周期、MCP、HTTP 鉴权/只读、CLI、窗口工具、画布工具、UI 权限门/审计/只读/HTTP/MCP 图片块）
tests/test_collab.py    协作模式测试（五种模式步骤生成与推进、审查迭代与人工裁决、状态机守卫、桥接/HTTP/CLI/只读、兼容迁移与演示种子）
scripts/make_assets.py  生成应用图标与 logo
tests/test_uiops.py     GUI 自动化边界、权限竞态、线程清理、跨入口契约与打包依赖测试
scripts/test_login_vault.ps1 登录态归档 PowerShell 自测（无需管理员权限）
scripts/verify_uac.py   复现当前会话 UAC 1223 并生成证据 JSON / 日志 / 截图
scripts/verify_launch.py 安装 BuddyDock 并验证开始菜单与安装目录两种启动方式
scripts/verify_isolation.py 只读采集双账号 L2 隔离证据
scripts/run_as_admin.bat 以管理员身份启动已安装 BuddyDock 的辅助脚本
scripts/build_windows.py 一条命令构建 exe → 便携包 → 安装程序
packaging/              PyInstaller spec、Inno Setup iss、Windows 版本资源
artifacts/              本地测试产物目录（冒烟截图、安装/隔离复核证据等，由脚本运行时生成，不随仓库提交）
```

## L2 实现细节（`win/l2.ps1`）

- **provision**：权限校验后，创建随机密码的本地用户（如 `BD_WB01`，密码 24 位、含大小写/数字/符号），密码用 `ProtectedData.Protect(LocalMachine)` 加密写入 `C:\ProgramData\BuddyDock\secrets\<槽位ID>.bin`，并用 `icacls` 收紧为仅 SYSTEM 与 Administrators；用 `robocopy /MT:16` 多线程完整复制来源安装目录到 `C:\ProgramData\BuddyDock\slots\<槽位ID>\app`；仅在槽位根目录给隔离用户授予 `(OI)(CI)M` 可继承修改权限（子目录与文件自动继承，无需 `/T` 逐文件处理）；任一步失败会回滚用户、目录与凭据。
- **launch**：以管理员权限解密凭据，通过 `Start-Process -Credential` 以隔离用户身份启动副本内的主程序，返回 PID。
- **stop**：结束属于该隔离用户的全部进程。
- **remove**：结束进程 → 删除本地用户 → 可选删除用户配置文件（`Win32_UserProfile`）→ 删除槽位目录与凭据。

状态文件默认位于 `%APPDATA%\BuddyDock\state.json`，**不保存明文密码**；界面与日志也不显示密码。

## L3 实现细节（`core/providers/l3.py`）

- 在「虚拟机模板」登记一台已关机、已装好目标软件的 VirtualBox 虚拟机（登记只写配置，不改虚拟机）。
- 为 L3 槽位准备时执行 `VBoxManage clonevm <模板> --name BD-L3-<id> --basefolder <槽位虚拟机目录> --register --mode machine`，再 `modifyvm` 设置内存（默认 6144 MB）、vCPU（默认 2）、双向剪贴板、NAT 网卡；配置失败会自动回收半成品克隆。
- 启动 `startvm --type gui`，停止 `controlvm acpipowerbutton`，移除 `controlvm poweroff` + `unregistervm --delete`。

## 已验证与待验证

**已验证（本机实测）**

- 单元测试 47 项全部通过：`python -m unittest discover -s tests`（在原有 41 项基础上新增版本一致性、中断状态恢复、创建原子性、日志导出格式化、L2 脚本优化与版本号轻量读取测试）。
- 登录态归档 PowerShell 自测通过：`powershell -ExecutionPolicy Bypass -File scripts/test_login_vault.ps1` 输出 `LOGIN_VAULT_OK`（验证 DPAPI 加密后不含明文、恢复缺失文件、实时文件优先不被覆盖、退出后清空旧快照）。
- 演示模式界面冒烟通过：`python main.py --demo --smoke` 输出 `SMOKE_OK`，7 张截图均非空白且尺寸正确（工作台 / 隔离策略 / 虚拟机模板 / 运行日志 / 设置 / 生成向导 / 客户端详情）；工作台已显示「检测本机 Codex」与登录态行。
- 演示模式交互通过：启动 → 运行中 → 停止（保存登录态）→ 准备就绪；拖动生成 2 个新槽位；移除槽位。
- 本机模式界面可启动；本机检测到 VirtualBox 7.2.24r175303（`VBoxManage` 可用）；`detect_source("codex")` 成功定位 Store 版 Codex 包（`OpenAI.Codex_26.1215.2850.0...\app\ChatGPT.exe`）。
- `win/l2.ps1` 与 `win/login-vault.ps1` 均通过 PowerShell 语法解析；PowerShell 5.1 使用 UTF-8 BOM 保存。
- **Codex 真实 L2 实测通过**（2026-12-18，使用独立临时状态文件，日志见 `artifacts/real-test/codex-test.log` 与 `codex-cleanup.log`，测试槽位/用户/副本已清理）：
  - 识别并准备：从 Store 版 `OpenAI.Codex` 识别 `ChatGPT.exe`，创建隔离用户 `BD_CX01`，把 1.67 GB 的 `app` 目录复制到 `C:\ProgramData\BuddyDock\slots\1e715d11\app`，状态 `ready`；
  - 启动：成功拉起 5 个进程（`ChatGPT.exe` 主进程 + crashpad/network/node 子进程 + 内置 `codex.exe app-server`），全部来自隔离副本；
  - 隔离验证：管理员只读检查 `C:\Users\BD_CX01` 确认应用数据落在隔离用户自己的 `.codex`、`AppData\Roaming\Codex\web`、`AppData\Local\Codex\Logs`，未写入宿主用户目录 `C:\Users\<宿主用户>`；
  - 停止：全部进程退出（`PROCESSES_AFTER_STOP 0`），未登录状态下正确返回 `login.files = 0`；
  - 清理：`remove` 成功删除 `BD_CX01` 用户、用户配置文件、槽位目录与 DPAPI 凭据。
- **WorkBuddy 真实 L2 全流程实测通过**（2026-12-18，日志见 `artifacts/real-test/`）：
  - 清理 2 个旧失败槽位（`BD_WB01` / `BD_WB02`）：成功，耗时 7.9s / 7.0s，隔离用户已删除；
  - 新建并准备 2 个槽位（`BD_WB03` / `BD_WB04`）：成功，耗时 27.8s / 29.2s，副本、凭据、用户均已生成；
  - 启动 2 个隔离客户端：成功（2.2s / 2.6s），各产生 5 个 `WorkBuddy-app.exe` 进程，归属用户分别为 `BD_WB03` / `BD_WB04`；
  - 停止 2 个隔离客户端：成功（3.6s / 2.5s），进程全部退出；最终两个槽位状态均为 `ready`、`last_error` 为空。

- **真实软件交付（1.2.0）已构建并在本机实测**：
  - 新增 `core/paths.py` 统一资源定位：源码运行时指向项目目录，PyInstaller 冻结后指向 `_internal`（`sys._MEIPASS`），演示状态改写到 `%LOCALAPPDATA%\BuddyDock\demo-data`（安装目录只读也能用）。
  - PyInstaller onedir 打包为 `BuddyDock.exe`（3.22 MB，无控制台窗口，内置应用图标与 Windows 版本资源）；`tkinterdnd2` 的 tkdnd 二进制、`customtkinter` 主题与字体已随包收集。
  - 冻结版冒烟：`BuddyDock.exe --demo --smoke` 输出 `SMOKE_OK`，7 张截图全部正常（`artifacts/exe-smoke/`）。
  - Inno Setup 7 编译出安装程序 `dist\BuddyDock-Setup-1.2.0.exe`（15.83 MB，SHA256 `00bc9b7ba677708819b95f074f1946588265e14eb149f2667fc5857068fb6547`）。
  - 安装实测通过（每用户安装，无需管理员）：安装到 `%LOCALAPPDATA%\Programs\BuddyDock`，桌面 + 开始菜单快捷方式、卸载注册项（`DisplayVersion 1.2.0`）、`unins000.exe` 全部就位；exe 属性面板产品版本 `1.2.0`。
  - 安装后的程序再次冒烟通过：`SMOKE_OK` + 7 张截图（`artifacts/smoke-installed/`）；本机模式启动窗口正常（`BuddyDock · 双引擎隔离工作台`），无崩溃日志。
  - 安装目录内的 L2 脚本可直接执行并返回结构化结果（`{"probe":"buddydock-l2-probe","script":"...\\BuddyDock\\_internal\\win\\l2.ps1","ok":true}`），证明打包后的脚本编码与加载路径正确。
  - 便携版 `dist\BuddyDock-Portable-1.2.0-win64.zip`（20.18 MB，95 个文件，SHA256 `25567d900590b15d5a373cae87345ff2a2a8e1d612f60e125d40f39604b9554f`）。
  - 安装版新增崩溃兜底：启动异常会写入 `%LOCALAPPDATA%\BuddyDock\crash.log` 并弹窗提示（自检模式只写日志不弹窗）；启动时旧日志自动改名保留。
  - **收尾复核（2026-12-18 15:35–15:36，证据目录 `artifacts/final-verify/`）**：
    - `scripts/verify_launch.py`：静默安装 `BuddyDock-Setup-1.2.0.exe` 退出码 0（3.6s）；开始菜单与桌面快捷方式均指向 `%LOCALAPPDATA%\Programs\BuddyDock\BuddyDock.exe`；从开始菜单快捷方式（PID 39948）和安装目录（PID 34392）分别启动成功，窗口标题 `BuddyDock · 双引擎隔离工作台`，截图 `launch-startmenu.png` / `launch-installdir.png`，两次启动后均无 `crash.log`。
    - `scripts/verify_isolation.py`：两个 L2 槽位并行运行，`WorkBuddy-app.exe` 按属主统计为 `宿主用户=9`（宿主自己的客户端）、`BD_WB03=8`（含标题为 WorkBuddy 的主窗口 PID 66824）、`BD_WB04=8`（主窗口 PID 15460）；两账户 SID 不同（`...-1007` / `...-1008`）；程序副本分别位于 `C:\ProgramData\BuddyDock\slots\c5d19136\app` 与 `...\2db1557a\app`（各 7874 个文件 / 1371.5 MB，主程序 SHA256 同为 `c9c054c9…`）；数据目录 `C:\Users\BD_WB03\.workbuddy` 与 `C:\Users\BD_WB04\.workbuddy` 从宿主用户访问均返回 `PermissionError 拒绝访问`；证据卡 `isolation-evidence.png`。

- **优化版 BuddyDock 1.3.0 已构建并实测（2026-12-18）**：
  - 启动优化：真实模式窗口初始化 2.873s → 0.477s（VirtualBox 检测转后台，约 1s 后自动补齐）；演示模式首屏 2.253s → 1.151s；首屏仅构建工作台，其余页面首次点开时构建。
  - 交互优化：状态轮询先比版本号再决定是否深拷贝；槽位与日志按签名增量重绘；日志页「导出日志」按钮截图见 `artifacts/smoke-1.3.0/04-logs.png`。
  - 稳定性：新增启动中断状态恢复、创建槽位整体校验与回滚、状态写入 `fsync`；`win/l2.ps1` 通过 PowerShell 语法解析，`test_login_vault.ps1` 输出 `LOGIN_VAULT_OK`。
  - 单元测试 47 项全部通过。
  - 冻结版构建与冒烟：`BuddyDock.exe`（3.23 MB）`--demo --smoke` 输出 `SMOKE_OK`（9.6s，7 张截图尺寸正常，截图与页面一一对应）；便携版 `dist\BuddyDock-Portable-1.3.0-win64.zip`（20.18 MB，95 个文件，SHA256 `93f3d80be4b0854fb97b5febfc03c6637b378efe512f8342d73507b5f5f695ef`）；安装程序 `dist\BuddyDock-Setup-1.3.0.exe`（15.83 MB，SHA256 `299bd757ffe53f92018ad70681c5055b6d3538bb2de2a46267d374a717cd5171`）；构建报告 `dist\BUILD-REPORT-1.3.0.json`。
  - 安装实测：静默安装退出码 0，`DisplayVersion=1.3.0`、`FileVersion=1.3.0.0`、`ProductVersion=1.3.0`，开始菜单与安装目录两种方式启动成功（`artifacts/final-verify/launch-*.png`）；安装版 `--demo --smoke` 输出 `SMOKE_OK`（`artifacts/smoke-installed-1.3.0/`）；只读隔离复核 `verify_isolation.py` 返回 `ok: true`；本机两个真实 L2 槽位保持 `running` 未被改动。

- **Agent 中转版 BuddyDock 1.4.0 已构建并实测（2026-12-18）**：
  - 单元测试 60 项全部通过（原 47 项 + `tests/test_bridge.py` 13 项），覆盖工具清单与参数校验、槽位完整生命周期、只读模式、模板管理、窗口工具、MCP stdio 握手与调用、HTTP `/health` / 鉴权 / `/v1/call` / 只读 403、CLI 调用与移除确认。
  - 源码冒烟：`main.py --demo --smoke` 输出 `SMOKE_OK`，设置页新增「Agent 中转」卡片（`artifacts/smoke-1.4.0/05-settings.png`）。
  - 界面内中转联调：演示模式下从设置页启动 HTTP 中转，`/v1/status` 返回 `version=1.4.0` 与环境概览，停止后服务正常关闭。
  - 冻结版构建与冒烟：主程序 `BuddyDock.exe` 与中转程序 `BuddyDockBridge.exe`（10,154,331 字节，SHA256 `d16f37c8f901d2ec21498adc3d845cd3dcccf3698bd02ca4fe5e13ef153c1c16`）；冻结版主程序 `--demo --smoke` 输出 `SMOKE_OK`（11.8s）；冻结版中转程序 CLI 冒烟与 MCP 握手（`tools=14`、`serverInfo.version=1.4.0`）通过。构建报告 `dist\BUILD-REPORT-1.4.0.json`。
  - 便携版 `dist\BuddyDock-Portable-1.4.0-win64.zip`（31,255,731 字节，96 个文件，SHA256 `f42fc395b23dd00c3b207c8a60fc8cc0e27e2023bcdfe890c8d47bd1aaf0efc9`）；安装程序 `dist\BuddyDock-Setup-1.4.0.exe`（26,487,954 字节，SHA256 `3c47d3bf151d22035481f48f33394d56f6d959c90b53123cf7d92f02b455a3b2`）。
  - 安装实测：静默安装退出码 0，卸载注册项 `DisplayVersion=1.4.0`；`BuddyDock.exe` 与 `BuddyDockBridge.exe` 均为 `FileVersion=1.4.0.0`、`ProductVersion=1.4.0`；安装版 `--demo --smoke` 输出 `SMOKE_OK`（`artifacts/smoke-installed-1.4.0/`）。
  - 安装版中转实测：对真实状态只读执行 `status` / `slots` 返回 `ok=true`、`version=1.4.0`、槽位 A/B 记录为 `running`；`--mcp` 握手 `server=buddydock-bridge`、`version=1.4.0`；独立 `serve --port 18765`（使用真实状态文件副本且 `--read-only`）验证 `/health` 正常、无 Token 返回 401、带 Token 的 `/v1/status` 与 `POST /v1/call` 正常、修改类 `buddydock_stop_slot` 返回 403 `read_only`。未修改真实状态文件。
  - 启动与隔离复核：`scripts/verify_launch.py` `ok=true`（静默安装、开始菜单与安装目录两种启动方式均正常），`scripts/verify_isolation.py` `ok=true`（证据 `artifacts/final-verify-1.4.0/`）。

- **多 Agent 协作模式版 BuddyDock 1.7.0 已构建并实测（2026-12-20）**：
  - 单元测试 202 项全部通过（`unittest discover -s tests`，含新增 `tests/test_collab.py` 覆盖五种模式的步骤生成与依赖推进、审查失败自动追加「修正 → 复审」、用满轮次转 `blocked` 与人工 `accept/reject` 裁决、并行/接手/委派/聚合的完整流转、`draft/blocked/done/cancelled` 守卫、参数校验、只读取舍、`remove` 确认、旧状态迁移与损坏清洗、演示种子、`buddydock_collab` 的 MCP / HTTP `GET /v1/collab` / `POST /v1/call` / `POST /v1/tools/<name>` / CLI `collab` 全入口）。
  - 冻结版中转实测（便携版 `BuddyDockBridge.exe`，每次使用独立临时状态文件）：`status` 返回 `version=1.7.0`、`collab={count:2, running:1, done:1, modes:5}`、`canvas.count=2`、工具 19 个；`collab modes` 返回五种模式（并行开发 / 接手开发 / 审查与迭代 / 委派协作 / 聚合与决策）；审查模式实测 `author` 完成 → `reviewer` 退回自动生成第 2 轮「修正 → 复审」→ 再次退回用满 2 轮转 `blocked` → `decision=accept` 人工裁决进入 `done`；并行草稿 → `start` → `cancel` 全部步骤 `skipped`；接手模式串行链、委派模式「分派 → 执行 → 汇总」、聚合模式「提案 → 评估（`decision=采用方案 B`）」全部通过；作者步骤误传 `decision`、多步同时进行未指定 `step_id`、已完成任务再次推进均返回 `engine_error`；`remove` 不带 `--yes` 返回 `confirmation_required`；`--read-only` 下 `create` 返回 `read_only`；MCP 握手 `server=buddydock-bridge`、`version=1.7.0`、`tools=19`（含 `buddydock_collab`），`tools/call` 调用 `modes` / `list` 返回 `isError=false`。
  - 冻结版 HTTP 实测（`serve --port 18767`，独立临时状态）：`/health` 200；`/v1/collab` 无 Token 401；`GET /v1/collab?action=modes` 返回 5 种模式、`list` 返回 2 个种子任务、`get&run_id=` 返回任务详情、`GET /v1/collab?action=create` 被忽略为列表查询；`POST /v1/tools/buddydock_collab` 创建并行任务并取消；不带 `confirm` 的 `remove` 返回 400 `confirmation_required`；`POST /v1/call` 带 `confirm=true` 删除成功。
  - 构建冒烟：冻结版主程序 `--demo --smoke` 输出 `SMOKE_OK`（28.0s，9 张截图均正常，含新增 `03-collab.png`）；另以隔离状态重跑冻结版冒烟（39.3s，`SMOKE_OK`）保存于 `artifacts/smoke-1.7.0/`（`03-collab.png` 显示五张模式卡片、表单与 2 个演示种子任务；`artifacts/exe-smoke/` 为构建脚本原生产物）。构建报告 `dist\BUILD-REPORT-1.7.0.json`。
  - 交付物：便携版 `dist\BuddyDock-Portable-1.7.0-win64.zip`（57,137,456 字节，SHA256 `816998f405fd91026916a87356c59fae4e740576447b421ec6d3dbe6051ad536`）；安装程序 `dist\BuddyDock-Setup-1.7.0.exe`（43,359,001 字节，SHA256 `88ff5732549f7e5a1812248d15069d33b5ba330a16f77fde86a60f53f19c994b`，文件版本 1.7.0.0 / 产品版本 1.7.0）；冻结版 `BuddyDock.exe` 4,316,038 字节、`BuddyDockBridge.exe` 17,585,013 字节（SHA256 `063fe01c7a8dba38d86a9beeb04c84acd4b3dd9d7d513213145b5f5feb091b1f`）、`BuddyDockHiddenAgent.exe` 3,411,997 字节，三者版本资源均为 1.7.0.0 / 1.7.0。
  - 安装实测：静默安装（`/DIR=%LOCALAPPDATA%\Programs\BuddyDock-1.7.0 /NOCLOSEAPPLICATIONS`）退出码 0（7.4s）。**安装器会沿用卸载注册项中已有的安装目录**（本机此前指向 `Programs\BuddyDock-1.6.6`，且该目录的 1.6.6 实例正在运行，直接安装会因文件占用回滚）；因此 1.7.0 并行安装到独立目录，正在运行的 1.6.6 未受影响、文件时间戳未变，卸载注册项 `DisplayVersion=1.7.0`、`InstallLocation=BuddyDock-1.7.0`，开始菜单快捷方式已指向 1.7.0。安装版三个 exe 均为 `FileVersion=1.7.0.0`、`ProductVersion=1.7.0`；安装版中转 `status` 返回 `1.7.0` 与 `collab count=2`；安装版 `BuddyDock.exe --demo --smoke` 输出 `SMOKE_OK`（44.1s，9 张截图，`artifacts/smoke-installed-1.7.0/`）。真实状态文件 `%APPDATA%\BuddyDock\state.json` 全程未被修改（SHA256 保持 `f63787ebddceba57…`）。
  - 版本号升级：`core/models.py` `APP_VERSION=1.7.0`，三个 `packaging/version_info*.txt`（`filevers/prodvers=(1,7,0,0)` 与字符串版本）、`packaging/BuddyDock.iss`、`win/l2.ps1` 探针版本同步；构建脚本冻结版冒烟新增断言：`status.collab` 种子计数（`count=2, running=1, done=1`）、MCP 工具清单含 `buddydock_collab` 且数量为 19，并把主程序冒烟状态隔离到临时目录（避免沿用旧演示状态）。
- **通用 GUI 自动化版 BuddyDock 1.6.0 已构建并实测（2026-12-18）**：
  - 单元测试 70 项全部通过（`tests/test_core.py` 53 项 + `tests/test_bridge.py` 17 项），新增：画布节点 `ai_control` 默认关闭 / 开启持久化 / 全量急停；`buddydock_ui_snapshot` / `buddydock_ui_act` 工具定义与 17 工具清单；未加入画布 / 未开启开关的 403 权限门；只读模式拒绝 `ui_act` 但允许 `ui_snapshot`；审计 JSONL 记录但不含输入原文；MCP 截图拆分 `image` 块且结构化内容无 base64；HTTP `GET /v1/ui/snapshot` 鉴权与查询。
  - 真实窗口端到端测试（`artifacts/test-1.6.0/`，WinForms 目标窗口 `BuddyDock UI目标测试`，含输入框/按钮/复选框/结果标签/日志框）：快照返回 10 个控件（含 `txtInput`、`btnSubmit`、`chkEnable`、`lblResult`、`txtLog`）与 520×360 PNG 截图；`set_value`（ValuePattern）、`invoke`（InvokePattern）、`click`（鼠标）、`type --replace`（ValuePattern 原子替换中文）、`type`（Unicode 输入）、`key`（Delete 等）均成功并真实改变控件值（`结果：你好 BuddyDock 1.6`、`已提交:…`）；坐标点击按钮与复选框生效；HTTP 无 Token 401、带 Token 快照 200、`POST /v1/call` `set_value` 写入 `HTTP 写入测试 42`、`stale_ref` 400、未开启开关槽位 `permission_denied` 403；MCP `tools/call` 返回 `text` + `image` 两个内容块，`structuredContent` 不含 base64；`ui-audit.jsonl` 完整记录 ok/denied/error 且不含输入原文。
  - 冻结版与安装版实测：冻结版 `BuddyDockBridge.exe`（17,436,252 字节，SHA256 `907138a7f6f9fe2e6d56faa7a1abdabbb0964d2f6bd8ac886a32ce6313c16833`）真实窗口快照 10 个控件并截图、`ui act type --ref --replace` 写入 `冻结版写入OK 1.6`、MCP 返回 `text+image`；安装版 `BuddyDockBridge.exe` 同样快照成功；安装版 `BuddyDock.exe`（4,124,615 字节，SHA256 `f9189a77692ec7e49de129fa683a34598f6addf00a2a6a036f9f4bbe21018969`）`--demo --smoke` 输出 `SMOKE_OK`，8 张截图正常（`artifacts/smoke-installed-1.6.0/`）；启动安装版 BuddyDock 后通过安装版中转 `ui snapshot --pid` 截取真实主窗口（截图 266 KB）。
  - 构建冒烟：冻结版主程序 `--demo --smoke` 输出 `SMOKE_OK`（14.0s，8 张截图均正常，`artifacts/smoke-1.6.0/02-canvas.png` 展示「急停 AI 操控」与「AI 界面操控 已关闭 / 允许 AI 操控」）；冻结版中转 CLI status / MCP 握手通过（`tools=17`，含 `buddydock_ui_snapshot`、`buddydock_ui_act`、`serverInfo.version=1.6.0`）。构建报告 `dist\BUILD-REPORT-1.6.0.json`。
  - 便携版 `dist\BuddyDock-Portable-1.6.0-win64.zip`（39,275,043 字节，SHA256 `f0731f55a3962a2cceb4a932cf95ae275b2d900576fa46f914c9be7805367d92`）；安装程序 `dist\BuddyDock-Setup-1.6.0.exe`（34,436,485 字节，SHA256 `dc125caebc88a1b2b2b05a05ce916cb88ac72175964b446833a194ed039565fc`）。
  - 安装与复核：静默安装后 `BuddyDock.exe` / `BuddyDockBridge.exe` 均为 `FileVersion=1.6.0.0`、`ProductVersion=1.6.0`；`scripts/verify_launch.py` `ok=true`（开始菜单与安装目录两种方式启动正常，无 `crash.log`）；`scripts/verify_isolation.py` `ok=true`（证据 `artifacts/final-verify-1.6.0/`）；真实状态文件 `%APPDATA%\BuddyDock\state.json` 全程未被修改（SHA256 保持 `6a957f331741712cbdf0b8e0828844269c3ab3fe9b82f61d001551fccc0e53ea`）。
  - 说明：本次实测目标为 WinForms 真实窗口与 BuddyDock 自身的 CustomTkinter 窗口；CustomTkinter 内部控件不自带 UIA 控件信息（快照可拿到窗口外框与整窗截图，内部操作可用截图像素坐标点击），标准 Win32 / WinForms / WPF / Chromium 类应用可获取完整控件树。
- **协作画布版 BuddyDock 1.5.0 已构建并实测（2026-12-18）**：
  - 单元测试 67 项全部通过（`tests/test_core.py` 52 项 + `tests/test_bridge.py` 15 项），新增画布节点加入/重复加入幂等补全/坐标移动与持久化/移出画布保留槽位/移除槽位同步清理/旧 1.4.0 演示状态自动迁移/清空后不自动加回，以及 `buddydock_canvas` 工具、`status.canvas`、`GET /v1/canvas` 与 `canvas` CLI 子命令测试。
  - 源码冒烟：`main.py --demo --smoke` 输出 `SMOKE_OK`，8 张截图（新增 `02-canvas.png`）；另执行画布交互流程脚本验证选中节点 / 选中 HUB / 新增槽位加入画布自动生成 MCP 绑定并启动 HTTP 中转 / 拖拽持久化 / 移出画布 / 工作台「画布中」跳转，输出 `UI_CANVAS_FLOW_OK`。
  - 冻结版构建与冒烟：主程序 `BuddyDock.exe`（3,530,260 字节，SHA256 `6ec3884350e07e5efce32b1a93f08dce0e9556ad7e2ad43fb0f13376ba6cfb54`）与中转程序 `BuddyDockBridge.exe`（10,164,702 字节，SHA256 `192a70d0a38e4ba43c624521a7806529cb964ede67130a4a0a596b6eca59da2a`）；冻结版主程序 `--demo --smoke` 输出 `SMOKE_OK`（13.0s，8 张截图均正常）；冻结版中转程序 CLI 冒烟（`status` 返回画布 2 个节点且均已链接 MCP）与 MCP 握手（`tools=15`、含 `buddydock_canvas`、`serverInfo.version=1.5.0`）通过。构建报告 `dist\BUILD-REPORT-1.5.0.json`。
  - 便携版 `dist\BuddyDock-Portable-1.6.0-win64.zip`（31,290,938 字节，96 个文件，SHA256 `44922929e7a374aed0fc6432beb41c80e41da9a332322428f74b6c7f2a4dba97`）；安装程序 `dist\BuddyDock-Setup-1.6.0.exe`（26,527,965 字节，SHA256 `253d96ceec0270ee2d5178be38919ffd5d43ec9b2a93ad00a405597384b45300`）。
  - 安装实测：静默安装退出码 0（5.9s），卸载注册项 `DisplayVersion=1.5.0`；`BuddyDock.exe` 与 `BuddyDockBridge.exe` 均为 `FileVersion=1.5.0.0`、`ProductVersion=1.5.0`；安装版 `--demo --smoke` 输出 `SMOKE_OK`，8 张截图正常（`artifacts/smoke-installed-1.5.0/`）。
  - 安装版中转实测（使用真实状态文件副本且 `--read-only`）：`status` 返回 `version=1.5.0`、`read_only=true`、槽位 A/B 记录 `running`、画布 `count=0`；`--mcp` 握手 `server=buddydock-bridge`、`version=1.5.0`、`tools=15`，`buddydock_canvas list` 正常；独立 `serve --port 18765` 验证 `/health` 正常、`/v1/canvas` 无 Token 返回 401、带 Token 返回 200（`mcp.tool=buddydock_canvas`）、`/v1/status` 返回 `1.5.0`、只读模式修改类调用返回 403 `read_only`（`artifacts/final-verify-1.5.0/installed-bridge-verify.json`）。未修改真实状态文件。
  - 画布界面截图：`artifacts/smoke-1.5.0/02-canvas.png`（MCP HUB、两个演示软件节点均显示「MCP 已连接」、顶部 HTTP 中转运行中）；冻结版截图在 `artifacts/exe-smoke/`。
  - 启动与隔离复核：`scripts/verify_launch.py` `ok=true`（静默安装、开始菜单与安装目录两种启动方式均正常，无 `crash.log`），`scripts/verify_isolation.py` `ok=true`（证据 `artifacts/final-verify-1.5.0/`）。

**修复记录（真实测试发现并已修复）**

- 提权结果文件改为先由普通权限预创建，避免高完整性进程新建文件后普通权限读不到（`Permission denied`）。
- 外层提权等待由 `Start-Process -Wait` 改为 `WaitForExit()`，避免 `launch` 被已启动客户端的长驻子进程拖住而卡死。
- 提权失败时输出真实异常信息，不再把“拒绝访问”等错误一律显示为“管理员授权已取消”。
- L2 启动参数增加 `-LoadUserProfile`，确保以隔离用户身份启动时加载其完整用户配置与 `%USERPROFILE%` / `%APPDATA%` 环境；真实 Codex 测试确认数据写入隔离用户目录。
- 命令工具沙箱内直接触发 `Start-Process -Verb RunAs` 会返回“拒绝访问”；真实 Codex 复测改为由桌面（`explorer.exe`）启动批处理，UAC 弹窗由用户点“是”后通过。

**尚未验证（需要人工交互或额外环境）**

- **当前命令会话内的 UAC 提权（退出码 1223）**：2026-12-18 15:35 复核（`scripts/verify_uac.py`，证据 `artifacts/final-verify/uac-1223.json`、`.log`、`.png`）：当前会话 `is_admin=False`、Session 8，`Start-Process -Verb RunAs` 在 0.29s 内返回退出码 `1223`（`0x4C7`），stderr 为“由于出现以下错误，无法运行此命令: 拒绝访问。”，`winops.run_elevated_powershell` 同样得到 1223；这是当前命令会话令牌边界，不是安装版缺陷。替代方式：①从桌面/开始菜单双击 BuddyDock，准备 L2 槽位时在桌面 UAC 窗口点“是”；②双击 `scripts\run_as_admin.bat`，或右键 BuddyDock 快捷方式选“以管理员身份运行”，程序取得管理员令牌后 `winops.is_admin()` 返回真，直接走不弹 UAC 的管理员分支。此前 `artifacts/real-test/run.log`（BD_WB03/04 的创建与准备）与 `launch.log` 已证明经桌面确认 UAC 的路径可用。
- **Codex 真实账号登录后的归档/恢复**：真实启动与隔离已验证，但本次测试未扫码登录账号，因此只验到“未登录时 `login.files = 0`”；带真实 `auth.json` 的保存与恢复由 `win/login-vault.ps1` 的 PowerShell 自测覆盖（`LOGIN_VAULT_OK`），仍需在真实登录后点一次「停止 / 启动」确认 Codex 保持登录。
- 两个 WorkBuddy / Codex 窗口分别登录不同账号后的并行稳定性（登录态、长时间不掉线/不串号）：需要真实账号扫码/登录，未在自动化测试中执行。
- 真实 L3 克隆与启动：本机 VirtualBox 已有虚拟机 `NetPenTest`，BuddyDock 不会自动登记或改动它。要启用 L3，请先准备一台 **已关机、已装好目标软件（WorkBuddy 或 Codex）并完成首次启动** 的虚拟机，再在「虚拟机模板」页登记并生成 L3 槽位实测。

## 已知限制

- 同一时间一个 L2 槽位对应一个隔离 Windows 用户；隔离用户无法交互式登录桌面，启动的窗口通过 `Start-Process -Credential` 在当前会话显示，若遇到窗口不可见或登录态异常，属于待验证的兼容性项。
- Codex 桌面端为 Store / MSIX 打包应用（`OpenAI.Codex`，约 1.67 GB）；L2 采用“复制 `app` 目录后以隔离用户运行 `ChatGPT.exe`”的方式。若该副本依赖 MSIX 包身份/后台服务而无法独立启动，需要改用“为每个隔离用户注册 MSIX 包后激活”的方案，该兼容性待真实提权测试确认。
- 复制整份安装目录会占额外磁盘；更新时每个副本需独立升级（官方自动更新可能在副本内触发）。
- L2 不隔离系统级注册表、网络与硬件指纹；需要这些边界时请用 L3。
- 仅面向用户自有的软件与账号，不用于绕过配额、风控或设备限制。
