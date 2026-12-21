"""Agent 中转层：把 BuddyDock 的槽位/隔离/窗口能力暴露成统一工具。

提供三种入口（全部只依赖标准库）：
  1. MCP stdio server：`agent_bridge.py --mcp`，供 Claude / Codex / Cursor 等支持 MCP 的 Agent 直接接入；
  2. 本地 HTTP JSON API：`127.0.0.1:8765`，Bearer Token 保护，适合任意语言 Agent / 自动化脚本；
  3. CLI：`agent_bridge.py <命令>`，命令行快捷调用与调试。

所有工具都返回可 JSON 序列化的 dict；错误统一为 {"ok": false, "error": {"code", "message"}}。
"""

from __future__ import annotations

import copy
import hmac
import json
import os
import re
import socket
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .engine import Engine, EngineError
from .models import APP_NAME, APP_VERSION, DEFAULT_BRIDGE_PORT, TIER_L2, TIER_L3
from core import collab as collab_mod, external, hidden_desktop, uiops
from .paths import app_dir, is_frozen, local_data_dir, resource_root
from .winwindows import focus_window, list_windows, path_within

MAX_BODY_BYTES = 2 * 1024 * 1024
DEFAULT_HTTP_PORT = DEFAULT_BRIDGE_PORT


def _slot_install_dir(slot: dict | None) -> str:
    """L2 槽位的安装目录（槽位内客户端进程的可执行文件都位于该目录之下）。"""
    if not isinstance(slot, dict):
        return ""
    l2 = slot.get("l2")
    if not isinstance(l2, dict):
        return ""
    return str(l2.get("install_dir") or "").strip()


def _slot_matches_window(slot: dict | None, pid: int, exe: str = "") -> bool:
    """判断窗口是否属于该槽位：优先按进程 PID 匹配，PID 变化时按安装目录归属匹配。

    L2 槽位的启动器进程（如 WorkBuddy.exe）常常启动后即退出，槽位记录的 PID 会失效；
    真实窗口进程的可执行文件始终位于槽位的 install_dir 下，据此仍可可靠归属。
    直连窗口（window 节点）没有 l2.install_dir，只按 PID 匹配。
    """
    if not isinstance(slot, dict):
        return False
    try:
        slot_pid = int(slot.get("pid") or 0)
    except (TypeError, ValueError):
        slot_pid = 0
    if pid > 0 and slot_pid == pid:
        return True
    return path_within(exe, _slot_install_dir(slot))


def _redact_hidden(value):
    """递归去掉隐藏桌面代理的连接令牌，避免通过 MCP 工具结果泄露。"""
    if isinstance(value, dict):
        drop_token = "token" in value and "port" in value and ("desktop" in value or "agentPid" in value)
        return {
            k: _redact_hidden(v)
            for k, v in value.items()
            if not (drop_token and k == "token")
        }
    if isinstance(value, list):
        return [_redact_hidden(v) for v in value]
    return value


# ---------------------------------------------------------------------- 路径 / Token
def resolve_state_path(demo: bool) -> Path:
    override = os.environ.get("BUDDYDOCK_STATE_PATH")
    if override:
        return Path(override)
    if demo:
        if is_frozen():
            return local_data_dir() / "demo-data" / "state.json"
        return resource_root() / "demo-data" / "state.json"
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "BuddyDock" / "state.json"


def bridge_token_path() -> Path:
    return local_data_dir() / "bridge-token.txt"


def load_or_create_token(create: bool = True) -> str:
    env = os.environ.get("BUDDYDOCK_BRIDGE_TOKEN", "").strip()
    if env:
        return env
    path = bridge_token_path()
    try:
        if path.is_file():
            token = path.read_text(encoding="utf-8").strip()
            if len(token) >= 16:
                return token
    except OSError:
        pass
    if not create:
        return ""
    token = secrets.token_urlsafe(24)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token + "\n", encoding="utf-8")
    except OSError:
        pass
    return token


def bridge_executable() -> Path | None:
    """冻结版安装目录里的 BuddyDockBridge.exe（不存在则返回 None）。"""
    if is_frozen():
        candidate = app_dir() / "BuddyDockBridge.exe"
        if candidate.is_file():
            return candidate
    return None


def suggested_mcp_config() -> dict:
    exe = bridge_executable()
    if exe is not None:
        command, args = str(exe), ["--mcp"]
    elif is_frozen():
        command, args = str(Path(sys.executable)), ["--mcp"]
    else:
        command, args = sys.executable, [str(resource_root() / "agent_bridge.py"), "--mcp"]
    return {"mcpServers": {"buddydock": {"command": command, "args": args}}}


# ---------------------------------------------------------------------- 错误 / 工具定义
class BridgeError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


TOOL_SPECS: list[dict] = [
    {
        "name": "buddydock_status",
        "description": (
            "查看 BuddyDock 当前运行环境（是否管理员、L2/L3 引擎是否可用）、槽位概览与最近日志。"
            "第一次接入或操作前建议先调用它。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_logs": {"type": "boolean", "description": "是否附最近日志，默认 true"},
                "log_limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "日志条数上限，默认 10"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_list_slots",
        "description": "列出全部隔离槽位的完整信息（ID、名称、L2/L3、状态、PID、隔离用户或虚拟机、最近错误、登录态归档信息等）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "buddydock_get_slot",
        "description": "按 slot_id 获取单个隔离槽位的完整信息。",
        "inputSchema": {
            "type": "object",
            "properties": {"slot_id": {"type": "string", "description": "槽位 ID，可从 buddydock_list_slots 获取"}},
            "required": ["slot_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_inspect_source",
        "description": "识别一个软件来源路径（安装目录、.exe 或 .lnk 快捷方式），返回可直接用于创建槽位的来源对象。",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "安装目录 / 主程序 exe / 快捷方式路径"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_detect_source",
        "description": "自动检测本机已安装的目标 AI 软件（当前支持 app_id=codex），返回来源对象；WorkBuddy 可直接传安装目录给 buddydock_inspect_source。",
        "inputSchema": {
            "type": "object",
            "properties": {"app_id": {"type": "string", "enum": ["codex"], "description": "目标应用 ID，目前支持 codex"}},
            "required": ["app_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_create_slots",
        "description": (
            "创建 1–6 个隔离槽位（仅写入配置，不启动、不复制文件）。可传 path（先自动识别来源）或 source 对象，"
            "再传 specs=[{label, tier}]（tier 为 L2 或 L3）。auto_prepare=true 会立即依次准备（L2 可能弹出 UAC）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "软件安装目录 / exe / 快捷方式路径（与 source 二选一）"},
                "source": {"type": "object", "description": "buddydock_inspect_source / detect_source 返回的来源对象"},
                "specs": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 6,
                    "items": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string", "description": "客户端名称，留空自动命名"},
                            "tier": {"type": "string", "enum": ["L2", "L3"], "description": "隔离级别"},
                        },
                        "required": ["tier"],
                        "additionalProperties": False,
                    },
                },
                "auto_prepare": {"type": "boolean", "description": "创建后是否立即准备隔离环境，默认 false"},
            },
            "required": ["specs"],
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_plan_auto",
        "description": (
            "智能隔离方案：探测本机 CPU/内存/磁盘与 L3（VirtualBox 模板）可用性，生成候选方案"
            "（全部 L2 / 混合 L2+L3 / 全部 L3）并按目标权重打分排序，返回推荐方案、各维度得分、理由与警告。"
            "objective 可选 balanced（均衡）/ fast（最快启动）/ isolation（隔离最强）/ eco（最省资源），默认沿用设置。"
            "只探测不修改系统；传 apply=true 时按推荐方案调用 create_slots 创建槽位（可再传 auto_prepare=true 立即准备）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "软件安装目录 / exe / 快捷方式路径（与 source 二选一，apply=true 时可用）"},
                "source": {"type": "object", "description": "buddydock_inspect_source / detect_source 返回的来源对象"},
                "accounts": {"type": "integer", "minimum": 1, "maximum": 6, "description": "希望创建的账号/客户端数量，默认 2"},
                "objective": {
                    "type": "string",
                    "enum": ["balanced", "fast", "isolation", "eco"],
                    "description": "优化目标：均衡 / 最快启动 / 隔离最强 / 最省资源",
                },
                "apply": {"type": "boolean", "description": "是否按推荐方案创建槽位，默认 false（只返回方案）"},
                "auto_prepare": {"type": "boolean", "description": "apply=true 时是否立即准备隔离环境，默认 false"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_prepare_slot",
        "description": "准备槽位隔离环境（L2 创建独立用户并复制程序副本，可能需要管理员授权/UAC；L3 从模板克隆虚拟机）。",
        "inputSchema": {
            "type": "object",
            "properties": {"slot_id": {"type": "string"}},
            "required": ["slot_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_launch_slot",
        "description": "启动指定槽位里的 AI 软件客户端（独立账号环境），返回更新后的槽位信息与进程 PID。",
        "inputSchema": {
            "type": "object",
            "properties": {"slot_id": {"type": "string"}},
            "required": ["slot_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_stop_slot",
        "description": "停止指定槽位的客户端；L2 停止时会自动加密归档该账号的登录态，下次启动恢复。",
        "inputSchema": {
            "type": "object",
            "properties": {"slot_id": {"type": "string"}},
            "required": ["slot_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_remove_slot",
        "description": "移除槽位并清理隔离用户/程序副本/虚拟机/凭据/登录归档。属于破坏性操作，必须显式传 confirm=true。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string"},
                "confirm": {"type": "boolean", "description": "必须为 true 才会执行移除"},
                "purge_profile": {"type": "boolean", "description": "L2 是否同时删除 Windows 用户配置文件，默认 true"},
            },
            "required": ["slot_id", "confirm"],
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_logs",
        "description": "读取 BuddyDock 运行日志（可按级别、槽位过滤，支持 newest_first / oldest_first 排序）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 400, "description": "返回条数，默认 50"},
                "order": {"type": "string", "enum": ["newest_first", "oldest_first"], "description": "排序，默认 newest_first"},
                "level": {"type": "string", "description": "按级别过滤：info / success / warn / error"},
                "slot_id": {"type": "string", "description": "只返回该槽位的日志"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_templates",
        "description": "管理 L3 系统级隔离使用的 VirtualBox 模板：action=list 列出，add 登记（name, note），remove 移除（需 confirm=true），set_default 设为默认。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "remove", "set_default"], "description": "默认 list"},
                "name": {"type": "string", "description": "模板（VirtualBox 虚拟机）名称"},
                "note": {"type": "string", "description": "登记模板时的备注"},
                "confirm": {"type": "boolean", "description": "action=remove 时必须为 true"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_canvas",
        "description": (
            "管理协作画布：list 列出画布中的软件及自动绑定的 MCP 连接；add 把槽位加入画布并自动生成 MCP 绑定"
            "（slot_id，可选 x/y 为 0–1 的画布坐标）；remove 把软件移出画布（node_id 或 slot_id，仅移出画布、"
            "不删除槽位）；move 调整节点位置（node_id、x、y）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "remove", "move"], "description": "操作，默认 list"},
                "slot_id": {"type": "string", "description": "槽位 ID（add、remove 可用）"},
                "node_id": {"type": "string", "description": "画布节点 ID（remove、move 可用）"},
                "x": {"type": "number", "minimum": 0, "maximum": 1, "description": "画布横坐标比例 0–1"},
                "y": {"type": "number", "minimum": 0, "maximum": 1, "description": "画布纵坐标比例 0–1"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_collab",
        "description": (
            "多 Agent 协作模式编排（五种协作设计模式）："
            "parallel 并行开发（拆独立子任务同时执行，最后整合）/ "
            "handoff 接手开发（阶段接力，重点是 Context 交接）/ "
            "review 审查与迭代（一个产出、另一个独立审查，不通过退回修改）/ "
            "delegation 委派协作（主 Agent 分派局部工作给子 Agent 并汇总）/ "
            "ensemble 聚合与决策（多个 Agent 对同一问题各自提案，再比较评估做决策）。"
            "action=modes 查看五种模式说明、节点角色与步骤蓝图；list 列出全部协作任务；get 读取单个任务（run_id）；"
            "create 用 mode + task + node_ids（画布节点 ID，按角色顺序：review=[开发,审查]、delegation=[主Agent,子Agent…]、"
            "ensemble=提案 Agent… 可加 judge_node_id 指定评估节点；其余模式按执行/阶段顺序）创建任务，auto_start=true 立即开始；"
            "start 开始待开始的任务；complete 完成一个进行中的步骤（step_id 省略时取唯一进行中的步骤；output 填交付摘要；"
            "review 的审查步骤必须 decision=pass 或 fail，fail 未超过 max_rounds 时自动追加下一轮「修正 → 复审」；"
            "ensemble 的评估步骤可写 decision 作为最终选择；blocked 状态改用 decision=accept 或 reject 人工裁决）；"
            "cancel 取消任务；remove 删除已结束的任务（需 confirm=true）。"
            "本工具只编排流程与记录交付摘要，不会代替 Agent 在本机执行任务；节点需先加入协作画布。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["modes", "list", "get", "create", "start", "complete", "cancel", "remove"],
                    "description": "操作，默认 list",
                },
                "run_id": {"type": "string", "description": "协作任务 ID，如 cl-a1b2c3（get / start / complete / cancel / remove 需要）"},
                "mode": {
                    "type": "string",
                    "enum": list(collab_mod.MODE_ORDER),
                    "description": "协作模式：parallel / handoff / review / delegation / ensemble",
                },
                "task": {"type": "string", "description": "任务描述（create 必填，最多 4000 字）"},
                "title": {"type": "string", "description": "任务标题（可选，留空自动取任务首行）"},
                "node_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 8,
                    "description": "参与协作的画布节点 ID，按角色顺序排列（如 review：[开发节点, 审查节点]）",
                },
                "judge_node_id": {"type": "string", "description": "仅 ensemble：评估节点的画布 ID（可选，留空由主 Agent / 用户裁决）"},
                "max_rounds": {"type": "integer", "minimum": 1, "maximum": 5, "description": "仅 review：最多审查轮数，默认 3"},
                "auto_start": {"type": "boolean", "description": "create 后是否立即开始，默认 false"},
                "step_id": {"type": "string", "description": "complete 要完成的步骤 ID，如 s1；省略时取唯一进行中的步骤"},
                "output": {"type": "string", "description": "complete 的交付摘要 / 方案 / 审查意见 / 交接上下文"},
                "decision": {
                    "type": "string",
                    "description": "review 审查步骤：pass 或 fail；ensemble 评估步骤：最终决策文本；blocked 任务裁决：accept 或 reject",
                },
                "confirm": {"type": "boolean", "description": "action=remove 时必须为 true"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_list_windows",
        "description": "列出当前桌面可见窗口（hwnd、pid、标题、程序路径），可按关键词过滤；用于定位已启动的 WorkBuddy / Codex 窗口。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "按窗口标题或程序路径过滤，如 WorkBuddy、Codex"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "最多返回数量，默认 80"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_focus_window",
        "description": "把指定窗口恢复到前台（按 hwnd 或 pid），方便 Agent 随后对该窗口做界面操作。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer", "description": "窗口句柄（来自 buddydock_list_windows）"},
                "pid": {"type": "integer", "description": "进程 PID（与 hwnd 二选一）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_ui_snapshot",
        "description": (
            "读取目标软件窗口的界面：返回窗口信息、精简 UI Automation 控件树（ref 如 e12、role、name、value、"
            "相对窗口的 bounds/center、可用 actions）与窗口截图（MCP 直接返回 image 内容块，HTTP 返回 base64）。"
            "目标用 slot_id（隔离槽位，需已启动）或 hwnd/pid/keyword 指定。只读模式下 snapshot 仍可用；"
            "要执行点击/输入请用 buddydock_ui_act，且槽位需先在画布节点详情开启「允许 AI 操控」。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string", "description": "槽位 ID（与 hwnd/pid/keyword 四选一）"},
                "hwnd": {"type": "integer", "description": "窗口句柄（来自 buddydock_list_windows 或 snapshot）"},
                "pid": {"type": "integer", "description": "进程 PID"},
                "keyword": {"type": "string", "description": "按窗口标题或程序路径关键词查找"},
                "interactive_only": {
                    "type": "boolean",
                    "description": "只返回可交互控件与文本标签，默认 true；false 返回更完整的树",
                },
                "max_elements": {"type": "integer", "minimum": 1, "maximum": 200, "description": "最多返回控件数，默认 80"},
                "max_depth": {"type": "integer", "minimum": 1, "maximum": 8, "description": "控件树最大深度，默认 5"},
                "include_screenshot": {"type": "boolean", "description": "是否附带窗口截图，默认 true"},
                "max_width": {"type": "integer", "minimum": 200, "maximum": 3840, "description": "截图最大宽度，默认 1280"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "buddydock_ui_act",
        "description": (
            "直接操作目标软件窗口内的界面：action=invoke（按 ref 调用控件默认动作）/ click / double_click / right_click"
            "（ref 或窗口相对 x,y）/ set_value（ref + text，优先 ValuePattern，不支持时回退点击输入）/ "
            "type（text，可配 ref 或 x,y，replace=true 先全选）/ key（如 Ctrl+S、Enter）/ "
            "scroll（direction=up/down/left/right，amount 档数）/ drag（x,y,to_x,to_y 或 ref+to_x,to_y）/ wait（seconds）。"
            "ref 来自最近一次 buddydock_ui_snapshot（可传 snapshot_id 精确匹配）；x/y 为相对窗口左上角的物理像素，缩略图需换算。"
            "wait 可省略目标窗口。"
            "默认「借用前台」模式：为完成真实输入会短暂激活目标窗口，操作一结束立刻把前台还给原来的窗口、并把鼠标放回原位，"
            "因此不会把用户的窗口占到后面；invoke 与能直接写入的 set_value（ValuePattern）走 UIA 控件模式，全程零激活、不闪不占前台；"
            "input 里若需要长时间前台可传 foreground=true（全程保持前台），"
            "传 background=true 则改为纯消息投递（全程不激活，但 Chromium/Electron 与 Tk 等自绘界面通常收不到输入）。"
            "通过 slot_id 操作时必须在画布节点详情开启「允许 AI 操控」（默认关闭）；只读模式拒绝所有 ui_act；"
            "密码框不读取内容；UAC 安全桌面窗口直接拒绝。with_snapshot=true 可顺带返回操作后的新快照。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "string", "description": "槽位 ID（与 hwnd/pid/keyword 四选一）"},
                "hwnd": {"type": "integer", "description": "窗口句柄"},
                "pid": {"type": "integer", "description": "进程 PID"},
                "keyword": {"type": "string", "description": "按窗口标题或程序路径关键词查找"},
                "action": {
                    "type": "string",
                    "enum": list(uiops.ACTIONS),
                    "description": "动作类型",
                },
                "snapshot_id": {"type": "string", "description": "ref 所属的快照 ID（省略则用该窗口最近一次快照）"},
                "ref": {"type": "string", "description": "控件引用，如 e12（来自 buddydock_ui_snapshot）"},
                "x": {"type": "integer", "description": "窗口相对横坐标（像素）"},
                "y": {"type": "integer", "description": "窗口相对纵坐标（像素）"},
                "to_x": {"type": "integer", "description": "drag 目标横坐标（窗口相对）"},
                "to_y": {"type": "integer", "description": "drag 目标纵坐标（窗口相对）"},
                "text": {"type": "string", "description": "set_value / type 的文本"},
                "replace": {"type": "boolean", "description": "type 前是否 Ctrl+A 全选替换，默认 false"},
                "key": {"type": "string", "description": "按键组合，例如 Enter、Tab、Ctrl+S、Ctrl+Shift+S"},
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "description": "scroll 方向，默认 down"},
                "amount": {"type": "integer", "minimum": 1, "maximum": 40, "description": "scroll 滚轮档数，默认 3"},
                "seconds": {"type": "number", "minimum": 0, "maximum": 30, "description": "wait 秒数，默认 0.5"},
                "with_snapshot": {"type": "boolean", "description": "动作完成后是否附带新快照，默认 false"},
                "interactive_only": {"type": "boolean", "description": "with_snapshot 时的快照选项"},
                "max_elements": {"type": "integer", "minimum": 1, "maximum": 200, "description": "with_snapshot 时的控件上限"},
                "max_depth": {"type": "integer", "minimum": 1, "maximum": 8, "description": "with_snapshot 时的最大深度"},
                "include_screenshot": {"type": "boolean", "description": "with_snapshot 时是否附带截图，默认 true"},
                "max_width": {"type": "integer", "minimum": 200, "maximum": 3840, "description": "with_snapshot 时截图最大宽度"},
                "foreground": {
                    "type": "boolean",
                    "description": "是否让目标窗口全程保持前台再操作，默认 false（借用前台完成后立刻归还）",
                },
                "background": {
                    "type": "boolean",
                    "description": "纯消息投递、全程不激活目标窗口，默认 false；Chromium/Electron 与 Tk 界面通常收不到输入",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES = {spec["name"] for spec in TOOL_SPECS}
MUTATING_TOOLS = {
    "buddydock_create_slots",
    "buddydock_prepare_slot",
    "buddydock_launch_slot",
    "buddydock_stop_slot",
    "buddydock_remove_slot",
    "buddydock_focus_window",
    "buddydock_ui_act",
}


def _int_arg(args: dict, key: str, default: int, minimum: int, maximum: int) -> int:
    val = args.get(key, default)
    try:
        out = int(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise BridgeError("invalid_args", f"{key} 必须是整数") from exc
    return max(minimum, min(maximum, out))


def _str_arg(args: dict, key: str, required: bool = True, default: str = "") -> str:
    val = args.get(key, default)
    if val is None:
        val = default
    if not isinstance(val, str):
        raise BridgeError("invalid_args", f"{key} 必须是字符串")
    val = val.strip()
    if required and not val:
        raise BridgeError("invalid_args", f"缺少必填参数：{key}")
    return val


def _bool_arg(args: dict, key: str, default: bool = False) -> bool:
    val = args.get(key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


# ---------------------------------------------------------------------- 服务实现
class BridgeService:
    """把 Engine 能力包装成工具调用的服务对象（MCP / HTTP / CLI 共用）。"""

    def __init__(self, engine: Engine, read_only: bool = False):
        self.engine = engine
        self.read_only = bool(read_only)
        self._write_lock = threading.Lock()

    def list_tools(self) -> list[dict]:
        return copy.deepcopy(TOOL_SPECS)

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        if not isinstance(name, str) or name not in TOOL_NAMES:
            raise BridgeError("unknown_tool", f"未知工具：{name}", 404)
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise BridgeError("invalid_args", "arguments 必须是 JSON 对象")
        if self.read_only and self._is_mutating(name, arguments):
            if name == "buddydock_ui_act":
                self._audit_ui("denied", arguments, extra={"error_code": "read_only"})
            raise BridgeError("read_only", "Agent 中转当前为只读模式，不能执行修改类操作", 403)
        try:
            if self._is_mutating(name, arguments):
                with self._write_lock:
                    return self._dispatch(name, arguments)
            return self._dispatch(name, arguments)
        except BridgeError:
            raise
        except EngineError as exc:
            raise BridgeError("engine_error", str(exc), 409) from exc
        except uiops.UiOpsError as exc:
            raise BridgeError(exc.code, exc.message, exc.status) from exc
        except Exception as exc:  # noqa: BLE001
            raise BridgeError("internal_error", str(exc) or exc.__class__.__name__, 500) from exc

    @staticmethod
    def _is_mutating(name: str, arguments: dict) -> bool:
        if name in MUTATING_TOOLS:
            return True
        if name == "buddydock_templates":
            return str(arguments.get("action") or "list").lower() != "list"
        if name == "buddydock_canvas":
            return str(arguments.get("action") or "list").lower() != "list"
        if name == "buddydock_collab":
            return str(arguments.get("action") or "list").lower() not in ("list", "get", "modes")
        if name == "buddydock_plan_auto":
            return bool(arguments.get("apply"))
        return False

    def _slot_summary(self, slot: dict) -> dict:
        return {
            "id": slot.get("id"),
            "label": slot.get("label"),
            "letter": slot.get("letter"),
            "tier": slot.get("tier"),
            "status": slot.get("status"),
            "app_name": slot.get("app_name"),
            "pid": slot.get("pid"),
            "isolation": (slot.get("l2") or {}).get("user") or (slot.get("l3") or {}).get("vm_name"),
            "hidden_desktop": bool(slot.get("hidden")),
            "last_error": slot.get("last_error"),
        }

    def _find_slot(self, slot_id: str) -> dict:
        for slot in self.engine.snapshot().get("slots", []):
            if slot.get("id") == slot_id:
                return slot
        raise BridgeError("not_found", f"找不到槽位：{slot_id}", 404)

    def _required_slot_id(self, args: dict) -> str:
        sid = _str_arg(args, "slot_id")
        self._find_slot(sid)
        return sid

    def _canvas_payload(self) -> dict:
        snap = self.engine.snapshot()
        nodes = _redact_hidden(self.engine.canvas_items())
        return {
            "revision": snap.get("revision", 0),
            "count": len(nodes),
            "nodes": nodes,
            "mcp": {
                "server": "buddydock",
                "tool": "buddydock_canvas",
                "transport": "stdio+http",
                "command": "BuddyDockBridge.exe --mcp",
                "http_endpoint": f"http://127.0.0.1:{DEFAULT_HTTP_PORT}",
                "token_file": str(bridge_token_path()),
            },
        }

    def _collab_payload(self, run_id: str = "") -> dict:
        runs = self.engine.collab_items()
        out = {
            "revision": self.engine.snapshot().get("revision", 0),
            "modes": collab_mod.mode_list(),
            "count": len(runs),
            "runs": runs,
        }
        rid = str(run_id or "").strip()
        if rid:
            run = next((r for r in runs if r.get("id") == rid), None)
            if run is None:
                raise BridgeError("not_found", f"找不到协作任务：{rid}", 404)
            out["run"] = run
        return out

    def _templates_payload(self) -> dict:
        env = self.engine.environment_info()
        l3 = env.get("l3") or {}
        return {
            "templates": l3.get("templates") or [],
            "default_template": l3.get("default_template"),
            "available": bool(l3.get("available")),
            "detected_vms": l3.get("detected_vms") or [],
        }

    # ------------------------------------------------------------------ 通用界面自动化
    def _fresh_state(self, *, strict: bool = False) -> dict:
        """优先从状态文件读取最新槽位/画布权限，避免 MCP 长连接持有旧状态。"""
        path = getattr(getattr(self.engine, "store", None), "path", None)
        if path:
            try:
                raw = Path(path).read_text(encoding="utf-8")
                data = json.loads(raw)
                if isinstance(data, dict) and isinstance(data.get("slots"), list):
                    if not isinstance(data.get("canvas"), dict):
                        data["canvas"] = {"nodes": []}
                    return data
            except FileNotFoundError:
                if not self.engine.store.had_state:
                    return self.engine.snapshot()
            except (OSError, ValueError, RecursionError):
                pass
            if strict:
                raise BridgeError("permission_denied", "无法确认最新画布权限，已拒绝操作", 403)
        return self.engine.snapshot()

    def _ui_target_args(self, args: dict) -> tuple[dict, str, dict | None, list[str]]:
        state = self._fresh_state()
        slots = {s.get("id"): s for s in state.get("slots", []) + external.targets(state) if isinstance(s, dict)}
        given = []
        for key in ("slot_id", "hwnd", "pid", "keyword"):
            val = args.get(key)
            if val is None:
                continue
            if isinstance(val, str) and not val.strip():
                continue
            given.append(key)
        if len(given) != 1:
            raise BridgeError("invalid_args", "需要且只能指定 slot_id / hwnd / pid / keyword 之一")
        target_key = given[0]
        slot_id = ""
        slot = None
        if target_key == "slot_id":
            slot_id = _str_arg(args, "slot_id")
            slot = slots.get(slot_id)
            if slot is None:
                raise BridgeError("not_found", f"找不到槽位：{slot_id}", 404)
            status = str(slot.get("status") or "")
            pid_val = slot.get("pid")
            if status != "running" or pid_val in (None, "", 0):
                label = slot.get("label") or slot_id
                raise BridgeError(
                    "conflict",
                    f"槽位「{label}」当前状态为 {status or 'unknown'}，没有运行中的窗口；请先启动该软件",
                    409,
                )
            try:
                pid_i = int(pid_val)
            except (TypeError, ValueError, OverflowError) as exc:
                raise BridgeError("conflict", "槽位的进程 PID 无效，请重新启动该软件", 409) from exc
            if "hwnd" in slot:
                if self._hidden_endpoint(slot):
                    return {"hwnd": slot["hwnd"]}, slot_id, slot, given
                if not external.valid(slot):
                    raise BridgeError("conflict", "直连窗口已失效，请重新连接", 409)
                return {"hwnd": slot["hwnd"]}, slot_id, slot, given
            params = {"pid": pid_i}
            slot_root = _slot_install_dir(slot)
            if slot_root:
                params["slot_root"] = slot_root
            return params, slot_id, slot, given
        params: dict = {}
        if target_key == "hwnd":
            val = args.get("hwnd")
            try:
                params["hwnd"] = int(val)
            except (TypeError, ValueError, OverflowError) as exc:
                raise BridgeError("invalid_args", "hwnd 必须是整数") from exc
        elif target_key == "pid":
            val = args.get("pid")
            try:
                params["pid"] = int(val)
            except (TypeError, ValueError, OverflowError) as exc:
                raise BridgeError("invalid_args", "pid 必须是整数") from exc
        else:
            params["keyword"] = _str_arg(args, "keyword")
        return params, "", None, given

    # ------------------------------------------------------------------ 隐藏桌面代理
    @staticmethod
    def _hidden_endpoint(slot: dict | None) -> dict | None:
        return hidden_desktop.slot_endpoint(slot)

    def _hidden_slots(self) -> list[dict]:
        state = self._fresh_state()
        candidates = list(state.get("slots") or []) + external.targets(state)
        return [
            s for s in candidates
            if isinstance(s, dict) and s.get("status") == "running" and self._hidden_endpoint(s)
        ]

    def _hidden_resolve(self, slot: dict, params: dict) -> dict:
        ep = self._hidden_endpoint(slot)
        try:
            info = hidden_desktop.call(ep, "resolve", params, timeout=10.0)
        except hidden_desktop.HiddenDesktopError as exc:
            raise BridgeError(exc.code, exc.message, exc.status) from exc
        if not isinstance(info, dict) or not info.get("hwnd"):
            raise BridgeError("not_found", "隐藏桌面中没有找到目标窗口", 404)
        return info

    def _resolve_hidden_by_args(self, params: dict) -> tuple[dict, str, dict | None] | None:
        """主桌面找不到窗口时，在所有运行中的隐藏桌面槽位代理里按 hwnd/pid/keyword 查找。"""
        for slot in self._hidden_slots():
            try:
                info = hidden_desktop.call(self._hidden_endpoint(slot), "resolve", params, timeout=4.0)
            except hidden_desktop.HiddenDesktopError:
                continue
            if isinstance(info, dict) and info.get("hwnd"):
                info = dict(info)
                info["hidden_desktop"] = True
                return info, str(slot.get("id") or ""), slot
        return None

    def _hidden_window_owner(self, hwnd=None, pid=None) -> dict | None:
        query: dict = {}
        if hwnd is not None:
            query["hwnd"] = hwnd
        elif pid is not None:
            query["pid"] = pid
        else:
            return None
        for slot in self._hidden_slots():
            try:
                info = hidden_desktop.call(self._hidden_endpoint(slot), "resolve", query, timeout=2.0)
            except hidden_desktop.HiddenDesktopError:
                continue
            if isinstance(info, dict) and info.get("hwnd"):
                return slot
        return None

    def _resolve_ui_window(self, args: dict) -> tuple[dict, str, dict | None]:
        params, slot_id, slot, _given = self._ui_target_args(args)
        ep = self._hidden_endpoint(slot) if slot is not None else None
        if ep:
            info = self._hidden_resolve(slot, params)
            win_pid = int(info.get("pid") or 0)
            win_exe = str(info.get("exe") or "")
            if slot is not None and not _slot_matches_window(slot, win_pid, win_exe):
                raise BridgeError("conflict", "解析到的隐藏桌面窗口不属于该槽位，请重新启动该软件", 409)
            info = dict(info)
            info["hidden_desktop"] = True
            return info, slot_id, slot
        try:
            info = uiops.resolve_target(**params)
        except uiops.UiOpsError as exc:
            hidden = self._resolve_hidden_by_args(params)
            if hidden is not None:
                return hidden
            raise BridgeError(exc.code, exc.message, exc.status) from exc
        win_pid = int(info.get("pid") or 0)
        win_exe = str(info.get("exe") or "")
        if slot_id:
            if slot is not None and not _slot_matches_window(slot, win_pid, win_exe):
                raise BridgeError("conflict", "解析到的窗口不属于该槽位，请重新启动该软件", 409)
        else:
            state = self._fresh_state()
            matched = None
            for cand in state.get("slots", []) + external.targets(state):
                if _slot_matches_window(cand, win_pid, win_exe):
                    matched = cand
                    break
            if matched is not None:
                slot_id = str(matched.get("id") or "")
                slot = matched
        return info, slot_id, slot

    def _require_ui_control(self, slot_id: str, pid: int, hwnd=None, exe: str = "") -> None:
        state = self._fresh_state(strict=True)
        matches = [s for s in state["slots"] + external.targets(state)
                   if isinstance(s, dict) and _slot_matches_window(s, pid, exe)]
        if not slot_id and not matches and pid > 0:
            return  # 保持非受管窗口的直接操作能力
        if (pid <= 0 or len(matches) != 1 or not slot_id or matches[0].get("id") != slot_id
                or matches[0].get("status") != "running"):
            raise BridgeError("permission_denied", "窗口与运行中的槽位不再匹配，请重新定位", 403)
        slot = matches[0]
        if "hwnd" in slot and not hidden_desktop.slot_endpoint(slot) and (hwnd != slot["hwnd"] or not external.valid(slot)):
            raise BridgeError("permission_denied", "直连窗口已改变，请重新连接", 403)
        label = slot.get("label") or slot_id
        nodes = (state.get("canvas") or {}).get("nodes") or []
        bound = [n for n in nodes if isinstance(n, dict) and n.get("slot_id") == slot_id]
        node = bound[0] if len(bound) == 1 else None
        if node is None:
            raise BridgeError(
                "permission_denied",
                f"槽位「{label}」尚未加入协作画布，无法执行 AI 操控；请先在 BuddyDock 画布中加入该软件并开启「允许 AI 操控」",
                403,
            )
        if node.get("ai_control") is not True:
            raise BridgeError(
                "permission_denied",
                f"槽位「{label}」的「允许 AI 操控」未开启；请在 BuddyDock 画布节点详情中开启后再执行 ui_act",
                403,
            )

    def _audit_ui(self, status: str, args: dict, slot_id: str = "", info: dict | None = None, extra: dict | None = None) -> None:
        # 仅允许受限元数据。窗口标题、异常消息及按键都可能回显用户输入。
        action = str(args.get("action") or "").strip().lower()
        ref = args.get("ref")
        entry = {
            "tool": "buddydock_ui_act",
            "status": status,
            "action": action if action in uiops.ACTIONS else None,
            "slot_id": slot_id if re.fullmatch(r"[0-9a-f]{8}", slot_id) else None,
            "ref": ref if isinstance(ref, str) and re.fullmatch(r"e[0-9]{1,3}", ref) else None,
            "have_text": "text" in args,
            "text_length": len(args["text"]) if isinstance(args.get("text"), str) else None,
        }
        for field in ("x", "y", "amount"):
            if type(args.get(field)) is int:
                entry[field] = args[field]
        if info:
            entry.update(hwnd=info.get("hwnd"), pid=info.get("pid"))
        if extra:
            for field in ("method", "error_code"):
                if field in extra:
                    entry[field] = extra[field]
        uiops.append_audit(getattr(getattr(self.engine, "store", None), "path", None), entry)

    def _ui_snapshot(self, args: dict) -> dict:
        info, slot_id, slot = self._resolve_ui_window(args)
        payload = {
            k: args[k]
            for k in ("interactive_only", "max_elements", "max_depth", "include_screenshot", "max_width")
            if k in args and args[k] is not None
        }
        ep = self._hidden_endpoint(slot) if slot is not None else None
        if ep:
            try:
                result = hidden_desktop.call(
                    ep,
                    "snapshot",
                    {"hwnd": info["hwnd"], "_expected_pid": info["pid"], **payload},
                    timeout=30.0,
                )
            except hidden_desktop.HiddenDesktopError as exc:
                raise BridgeError(exc.code, exc.message, exc.status) from exc
            result = dict(result)
            result["slot_id"] = slot_id or None
            result["hidden_desktop"] = True
            return result
        try:
            result = uiops.snapshot(hwnd=info["hwnd"], _expected_pid=info["pid"], **payload)
        except uiops.UiOpsError as exc:
            raise BridgeError(exc.code, exc.message, exc.status) from exc
        result["slot_id"] = slot_id or None
        return result

    def _ui_act(self, args: dict) -> dict:
        slot_id = ""
        info: dict | None = None
        try:
            if str(args.get("action")).strip().lower() == "wait" and not any(
                args.get(k) is not None for k in ("slot_id", "hwnd", "pid", "keyword")
            ):
                result = uiops.act(action="wait", seconds=args.get("seconds", 0.5))
                result["slot_id"] = None
                self._audit_ui("ok", args, extra={"method": result["method"]})
                return result
            info, slot_id, _slot = self._resolve_ui_window(args)
            pid = int(info["pid"])
            exe = str(info.get("exe") or "")
            slot = _slot

            def authorize():
                self._require_ui_control(slot_id, pid, info["hwnd"], exe)

            authorize()
            payload = {
                k: args[k]
                for k in (
                    "action",
                    "snapshot_id",
                    "ref",
                    "x",
                    "y",
                    "to_x",
                    "to_y",
                    "text",
                    "replace",
                    "key",
                    "direction",
                    "amount",
                    "seconds",
                    "with_snapshot",
                    "interactive_only",
                    "max_elements",
                    "max_depth",
                    "include_screenshot",
                    "max_width",
                    "foreground",
                    "background",
                )
                if k in args and args[k] is not None
            }
            ep = self._hidden_endpoint(slot) if slot is not None else None
            if ep:
                try:
                    result = hidden_desktop.call(
                        ep,
                        "act",
                        {"hwnd": info["hwnd"], "_expected_pid": pid, **payload},
                        timeout=45.0,
                    )
                except hidden_desktop.HiddenDesktopError as exc:
                    raise BridgeError(exc.code, exc.message, exc.status) from exc
                result = dict(result)
                result["slot_id"] = slot_id or None
                result["hidden_desktop"] = True
                self._audit_ui(
                    "ok",
                    args,
                    slot_id=slot_id,
                    info=result.get("window") or info,
                    extra={"method": result.get("method")},
                )
                return result
            result = uiops.act(hwnd=info["hwnd"], _expected_pid=pid, _authorize=authorize, **payload)
            result["slot_id"] = slot_id or None
            self._audit_ui("ok", args, slot_id=slot_id, info=result.get("window") or info, extra={"method": result.get("method")})
            return result
        except (BridgeError, uiops.UiOpsError) as exc:
            status = "denied" if exc.code in ("permission_denied", "read_only") else "error"
            hint = slot_id or str(args.get("slot_id") or "").strip()
            self._audit_ui(status, args, hint, info, {"error_code": exc.code})
            if isinstance(exc, BridgeError):
                raise
            raise BridgeError(exc.code, exc.message, exc.status) from exc
        except Exception:
            self._audit_ui("error", args, slot_id, info, {"error_code": "internal_error"})
            raise

    def _dispatch(self, name: str, args: dict) -> dict:
        if name == "buddydock_status":
            snap = self.engine.snapshot()
            env = self.engine.environment_info()
            slots = snap.get("slots", [])
            counts: dict[str, int] = {}
            for slot in slots:
                st = str(slot.get("status") or "unknown")
                counts[st] = counts.get(st, 0) + 1
            l3 = env.get("l3") or {}
            out = {
                "app": APP_NAME,
                "version": APP_VERSION,
                "demo": bool(env.get("demo")),
                "read_only": self.read_only,
                "hidden_desktop": bool((snap.get("settings") or {}).get("hidden_desktop")),
                "hidden_mode": self.engine.hidden_mode(),
                "revision": snap.get("revision", 0),
                "state_file": env.get("state_file"),
                "data_dir": env.get("data_dir"),
                "work_root": env.get("work_root"),
                "admin": env.get("admin"),
                "l2": {
                    "ready": bool((env.get("l2") or {}).get("ready")),
                    "provider": (env.get("l2") or {}).get("provider"),
                },
                "l3": {
                    "available": bool(l3.get("available")),
                    "version": l3.get("version"),
                    "error": l3.get("error"),
                    "templates": l3.get("templates") or [],
                    "default_template": l3.get("default_template"),
                    "detected_vms": l3.get("detected_vms") or [],
                },
                "counts": counts,
                "slots": [self._slot_summary(s) for s in slots],
            }
            canvas_items = self.engine.canvas_items()
            out["canvas"] = {
                "count": len(canvas_items),
                "nodes": [
                    {
                        "id": n.get("id"),
                        "slot_id": n.get("slot_id"),
                        "label": n.get("label"),
                        "mcp_linked": bool((n.get("mcp") or {}).get("linked")),
                        "ai_control": bool(n.get("ai_control")),
                    }
                    for n in canvas_items
                ],
            }
            collab_runs = self.engine.collab_items()
            out["collab"] = {
                "count": len(collab_runs),
                "running": sum(1 for r in collab_runs if r.get("status") == "running"),
                "draft": sum(1 for r in collab_runs if r.get("status") == "draft"),
                "blocked": sum(1 for r in collab_runs if r.get("status") == "blocked"),
                "done": sum(1 for r in collab_runs if r.get("status") == "done"),
                "modes": list(collab_mod.MODE_ORDER),
            }
            if _bool_arg(args, "include_logs", True):
                limit = _int_arg(args, "log_limit", 10, 1, 200)
                recent = snap.get("logs", [])[-limit:]
                out["recent_logs"] = list(reversed(copy.deepcopy(recent)))
            return out

        if name == "buddydock_list_slots":
            snap = self.engine.snapshot()
            slots = _redact_hidden(copy.deepcopy(snap.get("slots", [])))
            return {"revision": snap.get("revision", 0), "count": len(slots), "slots": slots}

        if name == "buddydock_get_slot":
            slot_id = _str_arg(args, "slot_id")
            return {"slot": _redact_hidden(self._find_slot(slot_id))}

        if name == "buddydock_inspect_source":
            path = _str_arg(args, "path")
            return {"source": self.engine.inspect(path)}

        if name == "buddydock_detect_source":
            app_id = _str_arg(args, "app_id").lower()
            return {"source": self.engine.detect_source(app_id)}

        if name == "buddydock_create_slots":
            raw_specs = args.get("specs")
            if not isinstance(raw_specs, list) or not (1 <= len(raw_specs) <= 6):
                raise BridgeError("invalid_args", "specs 必须是包含 1–6 个槽位配置的数组")
            specs: list[dict] = []
            for index, raw in enumerate(raw_specs):
                if not isinstance(raw, dict):
                    raise BridgeError("invalid_args", f"specs[{index}] 必须是对象")
                tier = str(raw.get("tier") or "").strip().upper()
                if tier not in (TIER_L2, TIER_L3):
                    raise BridgeError("invalid_args", f"specs[{index}].tier 只能是 L2 或 L3")
                label = raw.get("label", "")
                if label is None:
                    label = ""
                if not isinstance(label, str):
                    raise BridgeError("invalid_args", f"specs[{index}].label 必须是字符串")
                specs.append({"label": label.strip(), "tier": tier})
            source = args.get("source")
            if source is not None and not isinstance(source, dict):
                raise BridgeError("invalid_args", "source 必须是来源对象")
            if not source:
                path = _str_arg(args, "path")
                source = self.engine.inspect(path)
            ids = self.engine.create_slots(source, specs)
            snap = self.engine.snapshot()
            created = [copy.deepcopy(s) for s in snap.get("slots", []) if s.get("id") in ids]
            result: dict = {"created_ids": ids, "slots": created}
            if _bool_arg(args, "auto_prepare", False):
                prepared = []
                errors: dict[str, str] = {}
                for sid in ids:
                    try:
                        prepared.append(self.engine.prepare_slot(sid))
                    except EngineError as exc:
                        errors[sid] = str(exc)
                result["prepared"] = prepared
                result["prepare_errors"] = errors
            return _redact_hidden(result)

        if name == "buddydock_plan_auto":
            from . import planner as _planner

            accounts = _int_arg(args, "accounts", 2, 1, 6)
            objective = _str_arg(args, "objective", required=False, default="").strip().lower() or None
            if objective is not None and objective not in _planner.OBJECTIVES:
                raise BridgeError("invalid_args", "objective 只能是 balanced / fast / isolation / eco")
            apply_now = _bool_arg(args, "apply", False)
            source = args.get("source")
            if source is not None and not isinstance(source, dict):
                raise BridgeError("invalid_args", "source 必须是来源对象")
            if not source and args.get("path"):
                source = self.engine.inspect(_str_arg(args, "path"))
            if not source:
                if apply_now:
                    raise BridgeError("invalid_args", "apply=true 需要提供 path 或 source")
                source = {"name": "客户端"}
            if apply_now:
                return _redact_hidden(self.engine.apply_auto_plan(
                    source,
                    accounts=accounts,
                    objective=objective,
                    auto_prepare=_bool_arg(args, "auto_prepare", False),
                ))
            return {"plan": self.engine.plan_auto(source, accounts=accounts, objective=objective)}

        if name == "buddydock_prepare_slot":
            slot_id = self._required_slot_id(args)
            return {"slot": _redact_hidden(self.engine.prepare_slot(slot_id))}

        if name == "buddydock_launch_slot":
            slot_id = self._required_slot_id(args)
            return {"slot": _redact_hidden(self.engine.launch_slot(slot_id))}

        if name == "buddydock_stop_slot":
            slot_id = self._required_slot_id(args)
            return {"slot": _redact_hidden(self.engine.stop_slot(slot_id))}

        if name == "buddydock_remove_slot":
            slot_id = self._required_slot_id(args)
            if args.get("confirm") is not True:
                raise BridgeError("confirmation_required", "移除槽位需要显式传入 confirm=true")
            purge = _bool_arg(args, "purge_profile", True)
            removed = self.engine.remove_slot(slot_id, purge_profile=purge)
            return {"removed": _redact_hidden(removed)}

        if name == "buddydock_logs":
            limit = _int_arg(args, "limit", 50, 1, 400)
            order = str(args.get("order") or "newest_first").lower()
            if order not in ("newest_first", "oldest_first"):
                raise BridgeError("invalid_args", "order 只能是 newest_first 或 oldest_first")
            level = str(args.get("level") or "").strip().lower()
            slot_id = str(args.get("slot_id") or "").strip()
            logs = list(self.engine.snapshot().get("logs", []))
            if level:
                logs = [l for l in logs if str(l.get("level") or "").lower() == level]
            if slot_id:
                logs = [l for l in logs if l.get("slot_id") == slot_id]
            total = len(logs)
            if order == "newest_first":
                sel = list(reversed(logs[-limit:]))
            else:
                sel = list(logs[:limit])
            return {"total": total, "count": len(sel), "order": order, "logs": copy.deepcopy(sel)}

        if name == "buddydock_templates":
            action = str(args.get("action") or "list").lower()
            if action == "list":
                return self._templates_payload()
            if action == "add":
                templ_name = _str_arg(args, "name")
                note = args.get("note", "")
                if note is None:
                    note = ""
                if not isinstance(note, str):
                    raise BridgeError("invalid_args", "note 必须是字符串")
                self.engine.register_template(templ_name, note)
                payload = self._templates_payload()
                payload["changed"] = "add"
                payload["name"] = templ_name
                return payload
            if action == "remove":
                if args.get("confirm") is not True:
                    raise BridgeError("confirmation_required", "移除模板需要显式传入 confirm=true")
                templ_name = _str_arg(args, "name")
                self.engine.remove_template(templ_name)
                payload = self._templates_payload()
                payload["changed"] = "remove"
                payload["name"] = templ_name
                return payload
            if action == "set_default":
                templ_name = _str_arg(args, "name")
                self.engine.set_default_template(templ_name)
                payload = self._templates_payload()
                payload["changed"] = "set_default"
                payload["name"] = templ_name
                return payload
            raise BridgeError("invalid_args", "action 只能是 list / add / remove / set_default")

        if name == "buddydock_canvas":
            action = str(args.get("action") or "list").lower()
            if action == "list":
                return self._canvas_payload()
            if action == "add":
                slot_id = self._required_slot_id(args)
                try:
                    node = self.engine.add_canvas_node(slot_id, x=args.get("x"), y=args.get("y"))
                except EngineError as exc:
                    if "找不到该隔离客户端" in str(exc):
                        raise BridgeError("not_found", str(exc), 404) from exc
                    raise BridgeError("invalid_args", str(exc)) from exc
                payload = self._canvas_payload()
                payload["node"] = next((n for n in payload["nodes"] if n.get("id") == node.get("id")), node)
                payload["added"] = not node.get("already_present", False)
                payload["already_present"] = bool(node.get("already_present", False))
                payload["changed"] = "add"
                payload["slot_id"] = slot_id
                return payload
            if action == "remove":
                node_id = _str_arg(args, "node_id", required=False)
                slot_id = _str_arg(args, "slot_id", required=False)
                if not node_id and not slot_id:
                    raise BridgeError("invalid_args", "remove 需要 node_id 或 slot_id")
                try:
                    removed = self.engine.remove_canvas_node(node_id=node_id, slot_id=slot_id)
                except EngineError as exc:
                    raise BridgeError("not_found", str(exc), 404) from exc
                payload = self._canvas_payload()
                payload["removed"] = _redact_hidden(removed)
                payload["changed"] = "remove"
                return payload
            if action == "move":
                node_id = _str_arg(args, "node_id")
                if args.get("x") is None or args.get("y") is None:
                    raise BridgeError("invalid_args", "move 需要提供 x 和 y（0–1）")
                try:
                    node = self.engine.move_canvas_node(node_id, args.get("x"), args.get("y"))
                except EngineError as exc:
                    msg = str(exc)
                    if "画布中没有" in msg:
                        raise BridgeError("not_found", msg, 404) from exc
                    raise BridgeError("invalid_args", msg) from exc
                payload = self._canvas_payload()
                payload["node"] = next((n for n in payload["nodes"] if n.get("id") == node.get("id")), node)
                payload["changed"] = "move"
                return payload
            raise BridgeError("invalid_args", "action 只能是 list / add / remove / move")

        if name == "buddydock_collab":
            action = str(args.get("action") or "list").lower()
            if action == "modes":
                modes = collab_mod.mode_list()
                return {"count": len(modes), "modes": modes}
            if action == "list":
                return self._collab_payload()
            if action == "get":
                run_id = _str_arg(args, "run_id")
                return self._collab_payload(run_id)
            if action == "create":
                mode = _str_arg(args, "mode")
                task = _str_arg(args, "task")
                raw_nodes = args.get("node_ids")
                if not isinstance(raw_nodes, list) or not (1 <= len(raw_nodes) <= collab_mod.MAX_NODES):
                    raise BridgeError("invalid_args", "node_ids 必须是包含 1–8 个画布节点 ID 的数组")
                node_ids = []
                for index, item in enumerate(raw_nodes):
                    if not isinstance(item, str) or not item.strip():
                        raise BridgeError("invalid_args", f"node_ids[{index}] 必须是非空字符串")
                    node_ids.append(item.strip())
                payload: dict = {
                    "mode": mode,
                    "task": task,
                    "node_ids": node_ids,
                    "auto_start": _bool_arg(args, "auto_start", False),
                }
                if args.get("title") is not None:
                    if not isinstance(args.get("title"), str):
                        raise BridgeError("invalid_args", "title 必须是字符串")
                    payload["title"] = args.get("title")
                if args.get("judge_node_id") not in (None, ""):
                    if not isinstance(args.get("judge_node_id"), str):
                        raise BridgeError("invalid_args", "judge_node_id 必须是字符串")
                    payload["judge_node_id"] = args.get("judge_node_id")
                if args.get("max_rounds") is not None:
                    rounds_val = _int_arg(args, "max_rounds", collab_mod.DEFAULT_MAX_ROUNDS, 1, collab_mod.MAX_ROUNDS)
                    if rounds_val != int(args.get("max_rounds")):
                        raise BridgeError("invalid_args", f"max_rounds 必须在 1–{collab_mod.MAX_ROUNDS} 之间")
                    payload["max_rounds"] = rounds_val
                run = self.engine.collab_create(**payload)
                out = self._collab_payload(run["id"])
                out["changed"] = "create"
                out["created"] = True
                return out
            if action == "start":
                run_id = _str_arg(args, "run_id")
                run = self.engine.collab_start(run_id)
                out = self._collab_payload(run["id"])
                out["changed"] = "start"
                out["run"] = next((r for r in out["runs"] if r.get("id") == run["id"]), run)
                return out
            if action == "complete":
                run_id = _str_arg(args, "run_id")
                output = args.get("output", "")
                if output is None:
                    output = ""
                if not isinstance(output, str):
                    raise BridgeError("invalid_args", "output 必须是字符串")
                decision = args.get("decision", "")
                if decision is None:
                    decision = ""
                if not isinstance(decision, str):
                    raise BridgeError("invalid_args", "decision 必须是字符串")
                step_id = _str_arg(args, "step_id", required=False)
                run = self.engine.collab_complete(run_id, step_id=step_id, output=output, decision=decision)
                out = self._collab_payload(run["id"])
                out["changed"] = "complete"
                out["run"] = next((r for r in out["runs"] if r.get("id") == run["id"]), run)
                out["step"] = run.get("step")
                out["activated"] = run.get("activated") or []
                out["next_round"] = bool(run.get("next_round"))
                out["resolved"] = bool(run.get("resolved"))
                return out
            if action == "cancel":
                run_id = _str_arg(args, "run_id")
                run = self.engine.collab_cancel(run_id)
                out = self._collab_payload(run["id"])
                out["changed"] = "cancel"
                out["run"] = next((r for r in out["runs"] if r.get("id") == run["id"]), run)
                return out
            if action == "remove":
                if args.get("confirm") is not True:
                    raise BridgeError("confirmation_required", "删除协作任务需要显式传入 confirm=true")
                run_id = _str_arg(args, "run_id")
                removed = self.engine.collab_remove(run_id)
                out = self._collab_payload()
                out["changed"] = "remove"
                out["removed"] = {"id": removed.get("id"), "title": removed.get("title"), "status": removed.get("status")}
                return out
            raise BridgeError("invalid_args", "action 只能是 modes / list / get / create / start / complete / cancel / remove")

        if name == "buddydock_list_windows":
            keyword = args.get("keyword", "")
            if keyword is None:
                keyword = ""
            if not isinstance(keyword, str):
                raise BridgeError("invalid_args", "keyword 必须是字符串")
            limit = _int_arg(args, "limit", 80, 1, 200)
            windows = list_windows(keyword, limit=limit)
            state = self._fresh_state()
            hidden_candidates = list(state.get("slots") or []) + external.targets(state)
            hidden_windows = hidden_desktop.list_windows_for_slots(hidden_candidates, keyword=keyword, limit=limit)
            if hidden_windows:
                windows = (list(windows) + hidden_windows)[:limit]
            return {"count": len(windows), "windows": windows}

        if name == "buddydock_focus_window":
            hwnd = args.get("hwnd")
            pid = args.get("pid")
            if hwnd is None and pid is None:
                raise BridgeError("invalid_args", "需要提供 hwnd 或 pid")
            try:
                if hwnd is not None:
                    hwnd = int(hwnd)
                if pid is not None:
                    pid = int(pid)
            except (TypeError, ValueError, OverflowError) as exc:
                raise BridgeError("invalid_args", "hwnd / pid 必须是整数") from exc
            try:
                if os.name == "nt":
                    hwnd = uiops.checked_window(hwnd=hwnd, pid=pid)["hwnd"]
                return focus_window(hwnd=hwnd, pid=pid)
            except ValueError as exc:
                raise BridgeError("invalid_args", str(exc)) from exc
            except (LookupError, uiops.UiOpsError) as exc:
                owner = self._hidden_window_owner(hwnd=hwnd, pid=pid)
                if owner is not None:
                    label = owner.get("label") or owner.get("id") or "槽位"
                    raise BridgeError(
                        "conflict",
                        f"窗口位于槽位「{label}」的隐藏桌面，不会显示到前台；请直接用 buddydock_ui_snapshot / buddydock_ui_act 后台操作",
                        409,
                    ) from exc
                if isinstance(exc, uiops.UiOpsError):
                    raise BridgeError(exc.code, exc.message, exc.status) from exc
                raise BridgeError("not_found", str(exc), 404) from exc

        if name == "buddydock_ui_snapshot":
            return self._ui_snapshot(args)

        if name == "buddydock_ui_act":
            return self._ui_act(args)

        raise BridgeError("unknown_tool", f"未知工具：{name}", 404)


# ---------------------------------------------------------------------- HTTP 中转
class _ThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _IPv6HTTPServer(_ThreadingHTTPServer):
    address_family = socket.AF_INET6


class _BridgeRequestHandler(BaseHTTPRequestHandler):
    server_version = f"BuddyDockBridge/{APP_VERSION}"

    def log_message(self, fmt, *args):  # noqa: A003
        if getattr(self.server, "verbose", False):
            sys.stderr.write("[buddydock-bridge] " + fmt % args + "\n")

    def _send_json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"ok": False, "error": {"code": code, "message": message}})

    def _authorized(self) -> bool:
        token = getattr(self.server, "token", "") or ""
        if not token:
            return True
        header = self.headers.get("Authorization", "") or ""
        provided = ""
        if header.lower().startswith("bearer "):
            provided = header[7:].strip()
        if not provided:
            provided = (self.headers.get("X-Bridge-Token", "") or "").strip()
        return bool(provided) and hmac.compare_digest(provided.encode(), token.encode())

    def _call(self, tool: str, arguments: dict) -> None:
        try:
            result = self.server.service.call_tool(tool, arguments)
        except BridgeError as exc:
            self._error(exc.status, exc.code, exc.message)
            return
        self._send_json(200, {"ok": True, "result": result})

    def _read_json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            raise BridgeError("payload_too_large", "请求体超过 2 MB 限制", 413)
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BridgeError("invalid_json", f"请求体不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise BridgeError("invalid_json", "请求体必须是 JSON 对象")
        return data

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        if path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "app": APP_NAME,
                    "version": APP_VERSION,
                    "component": "agent-bridge",
                    "auth_required": bool(getattr(self.server, "token", "")),
                },
            )
            return
        if not self._authorized():
            self._error(401, "unauthorized", "缺少或错误的 Bearer Token（见 bridge-token.txt）")
            return

        def q(name: str, default: str = "") -> str:
            vals = query.get(name)
            return vals[0] if vals else default

        if path == "/v1/tools":
            self._send_json(200, {"ok": True, "result": {"tools": self.server.service.list_tools()}})
            return
        if path == "/v1/status":
            args = {
                "include_logs": q("include_logs", "1").strip().lower() not in ("0", "false", "no", "off"),
                "log_limit": q("log_limit", "10"),
            }
            self._call("buddydock_status", args)
            return
        if path == "/v1/slots":
            self._call("buddydock_list_slots", {})
            return
        if path == "/v1/logs":
            args = {k: q(k) for k in ("limit", "order", "level", "slot_id") if q(k)}
            self._call("buddydock_logs", args)
            return
        if path == "/v1/templates":
            self._call("buddydock_templates", {"action": "list"})
            return
        if path == "/v1/canvas":
            self._call("buddydock_canvas", {"action": "list"})
            return
        if path == "/v1/collab":
            args: dict = {}
            action = q("action").strip().lower()
            if action in ("modes", "list", "get"):
                args["action"] = action
            if q("run_id"):
                args["run_id"] = q("run_id")
            self._call("buddydock_collab", args)
            return
        if path == "/v1/ui/snapshot":
            args = {k: q(k) for k in ("slot_id", "hwnd", "pid", "keyword", "max_elements", "max_depth", "max_width") if q(k)}
            for flag in ("include_screenshot", "interactive_only"):
                if q(flag) != "":
                    args[flag] = q(flag)
            self._call("buddydock_ui_snapshot", args)
            return
        self._error(404, "not_found", f"未知路径：{path}")

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if not self._authorized():
            self._error(401, "unauthorized", "缺少或错误的 Bearer Token（见 bridge-token.txt）")
            return
        try:
            body = self._read_json_body()
        except BridgeError as exc:
            self._error(exc.status, exc.code, exc.message)
            return
        if path == "/v1/call":
            tool = body.get("tool") or body.get("name")
            arguments = body.get("arguments", body.get("args", {}))
            if arguments is None:
                arguments = {}
            if not isinstance(tool, str) or not tool.strip():
                self._error(400, "invalid_args", "请求体需要 tool 字段")
                return
            self._call(tool.strip(), arguments)
            return
        if path.startswith("/v1/tools/"):
            tool = unquote(path[len("/v1/tools/"):]).strip()
            if not tool:
                self._error(400, "invalid_args", "缺少工具名")
                return
            self._call(tool, body)
            return
        self._error(404, "not_found", f"未知路径：{path}")


class BridgeHttpServer:
    """可嵌入 UI 进程或独立运行的本机 HTTP 中转服务。"""

    def __init__(
        self,
        service: BridgeService,
        host: str = "127.0.0.1",
        port: int = DEFAULT_HTTP_PORT,
        token: str = "",
        verbose: bool = False,
    ):
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise BridgeError("invalid_args", "HTTP 中转只允许绑定本机回环地址（127.0.0.1 / localhost / ::1）")
        self.service = service
        self.host = host
        self.port = int(port)
        self.token = token or ""
        self.verbose = bool(verbose)
        self._httpd: _ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    @property
    def running(self) -> bool:
        return self._httpd is not None

    def start(self) -> "BridgeHttpServer":
        if self._httpd is not None:
            return self
        try:
            server_type = _IPv6HTTPServer if self.host == "::1" else _ThreadingHTTPServer
            httpd = server_type((self.host, self.port), _BridgeRequestHandler)
        except OSError as exc:
            raise BridgeError("port_in_use", f"无法监听 {self.host}:{self.port}：{exc}", 409) from exc
        httpd.service = self.service
        httpd.token = self.token
        httpd.verbose = self.verbose
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        self._thread = threading.Thread(target=httpd.serve_forever, name="buddydock-bridge-http", daemon=True)
        self._thread.start()
        return self

    def wait(self) -> None:
        if self._thread is not None:
            self._thread.join()

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None


# ---------------------------------------------------------------------- MCP stdio
def _extract_inline_images(payload, is_error: bool = False):
    """把 payload 中的截图 base64 拆成 MCP image 内容块，避免 base64 重复进文本上下文。"""
    images: list[dict] = []

    def scrub(obj):
        if isinstance(obj, dict):
            shot = obj.get("screenshot")
            if isinstance(shot, dict) and isinstance(shot.get("base64"), str) and shot.get("base64"):
                data = shot.pop("base64")
                shot["inline"] = True
                images.append({"type": "image", "data": data, "mimeType": shot.get("mime") or "image/png"})
            for value in obj.values():
                scrub(value)
        elif isinstance(obj, list):
            for value in obj:
                scrub(value)

    clean = copy.deepcopy(payload) if not is_error else payload
    if not is_error:
        scrub(clean)
    return clean, images


def _mcp_tool_result(payload, is_error: bool = False) -> dict:
    clean, images = _extract_inline_images(payload, is_error)
    text = json.dumps(clean, ensure_ascii=False, indent=2)
    content: list[dict] = [{"type": "text", "text": text}]
    content.extend(images)
    result: dict = {"content": content, "isError": bool(is_error)}
    if isinstance(clean, dict) and not is_error:
        result["structuredContent"] = clean
    return result


def handle_mcp_message(service: BridgeService, message) -> dict | None:
    """处理单条 JSON-RPC 消息；通知类消息返回 None。"""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    method = message.get("method")
    mid = message.get("id")
    is_notification = "id" not in message
    if not isinstance(method, str):
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32600, "message": "Invalid Request"}}
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        proto = params.get("protocolVersion")
        if not isinstance(proto, str) or not proto.strip():
            proto = "2025-06-18"
        result = {
            "protocolVersion": proto,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "buddydock-bridge", "version": APP_VERSION},
            "instructions": (
                "BuddyDock Agent 中转：用统一工具管理 WorkBuddy / Codex 等 AI 软件的隔离槽位。"
                "先调用 buddydock_status 查看环境，再用 buddydock_list_slots 获取槽位；"
                "buddydock_create_slots 创建槽位（仅配置），buddydock_prepare_slot 准备隔离环境，"
                "buddydock_launch_slot 启动客户端，buddydock_stop_slot 停止并归档登录态；"
                "buddydock_ui_snapshot 读取窗口控件树与截图，buddydock_ui_act 执行点击/输入/按键等界面操作"
                "（槽位需在画布节点详情开启「允许 AI 操控」，默认关闭）；"
                "buddydock_collab 编排多 Agent 协作（modes 查看五种协作模式：并行开发 / 接手开发 / 审查与迭代 / 委派协作 / 聚合与决策；"
                "create 选模式与画布节点建任务，start 开始，complete 逐步提交交付摘要并推进流程）；移除槽位、模板或协作任务需要 confirm=true。"
            ),
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": service.list_tools()}
    elif method == "tools/call":
        if is_notification:
            return None
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        name = params.get("name")
        arguments = params.get("arguments", {})
        try:
            payload = service.call_tool(name, arguments)
            result = _mcp_tool_result(payload, False)
        except BridgeError as exc:
            result = _mcp_tool_result({"ok": False, "error": exc.to_dict()}, True)
        except Exception as exc:  # noqa: BLE001
            result = _mcp_tool_result(
                {"ok": False, "error": {"code": "internal_error", "message": str(exc)}}, True
            )
    else:
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    if is_notification:
        return None
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def run_mcp_stdio(service: BridgeService, stdin=None, stdout=None) -> int:
    """MCP stdio 传输：逐行读取 JSON-RPC，逐行输出 JSON-RPC。"""
    inp = stdin if stdin is not None else getattr(sys.stdin, "buffer", sys.stdin)
    out = stdout if stdout is not None else getattr(sys.stdout, "buffer", sys.stdout)
    if inp is None or out is None:
        return 1
    for raw in inp:
        if not raw:
            continue
        if isinstance(raw, bytes):
            text = raw.decode("utf-8", errors="replace").strip()
        else:
            text = str(raw).strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            response: dict | None = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        else:
            if isinstance(message, list):
                responses = [r for r in (handle_mcp_message(service, m) for m in message) if r is not None]
                response = responses  # type: ignore[assignment]
                if not response:
                    continue
            else:
                response = handle_mcp_message(service, message)
        if response is None:
            continue
        payload = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            out.write(payload)
        except TypeError:
            out.write(payload.decode("utf-8"))
        try:
            out.flush()
        except Exception:  # noqa: BLE001
            pass
    return 0


def create_engine(demo: bool = False, state_path: str | os.PathLike | None = None, *, read_only: bool = False) -> Engine:
    return Engine(
        state_path or resolve_state_path(demo),
        demo=demo,
        demo_delay=0.0 if not demo else 0.15,
        seed_demo=bool(demo),
        read_only=read_only,
    )
