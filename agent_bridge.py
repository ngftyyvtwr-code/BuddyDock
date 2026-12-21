"""BuddyDock Agent 中转入口（MCP stdio / 本地 HTTP / CLI）。

示例：
  agent_bridge.py --mcp                                  # 作为 MCP stdio 服务器供其他 AI Agent 接入
  agent_bridge.py serve --port 8765                      # 启动本机 HTTP 中转（Bearer Token 鉴权）
  agent_bridge.py --demo status                          # 查看演示环境状态
  agent_bridge.py call buddydock_list_slots              # 直接调用任一工具（JSON 参数）
  agent_bridge.py --demo create "C:/Program Files/WorkBuddy" --spec "账号A=L2" --spec "账号B=L3"
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if not getattr(sys, "frozen", False) and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bridge import (  # noqa: E402
    BridgeError,
    BridgeHttpServer,
    BridgeService,
    DEFAULT_HTTP_PORT,
    bridge_token_path,
    create_engine,
    load_or_create_token,
    run_mcp_stdio,
)
from core.models import APP_VERSION  # noqa: E402
from core import uiops  # noqa: E402


def _fix_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)


def _parse_specs(args) -> list[dict]:
    specs = None
    if getattr(args, "specs_json", ""):
        try:
            specs = json.loads(args.specs_json)
        except json.JSONDecodeError as exc:
            raise BridgeError("invalid_args", f"--specs-json 不是合法 JSON：{exc}") from exc
        if not isinstance(specs, list):
            raise BridgeError("invalid_args", "--specs-json 必须是 JSON 数组")
        return specs
    specs = []
    for item in getattr(args, "spec", None) or []:
        text = str(item).strip()
        if "=" in text:
            label, tier = text.rsplit("=", 1)
        else:
            label, tier = "", text
        specs.append({"label": label.strip(), "tier": tier.strip().upper()})
    if not specs:
        raise BridgeError("invalid_args", "至少提供一个 --spec（例如 --spec \"账号A=L2\"）或 --specs-json")
    return specs


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="buddydock-bridge",
        description=f"BuddyDock {APP_VERSION} · Agent 中转：让其他 AI Agent 通过 MCP / HTTP / CLI 操作 AI 软件隔离槽位",
    )
    parser.add_argument("--demo", action="store_true", help="演示模式（不写系统，使用演示状态文件）")
    parser.add_argument("--state", default="", help="状态文件路径（默认 %%APPDATA%%\\BuddyDock\\state.json）")
    parser.add_argument("--read-only", action="store_true", help="只读模式：禁止创建/准备/启动/停止/移除/聚焦/ui_act 等修改操作（ui_snapshot 仍可用）")
    parser.add_argument("--mcp", action="store_true", help="以 MCP stdio 服务器运行（支持 MCP 的 AI Agent 直接接入）")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("tools", help="列出全部工具及其 JSON Schema")

    p_status = sub.add_parser("status", help="查看运行环境、槽位概览与最近日志")
    p_status.add_argument("--no-logs", action="store_true", help="不返回最近日志")
    p_status.add_argument("--log-limit", type=int, default=10, help="日志条数上限，默认 10")

    sub.add_parser("slots", help="列出全部隔离槽位")

    p_get = sub.add_parser("get", help="获取单个槽位")
    p_get.add_argument("slot_id")

    p_logs = sub.add_parser("logs", help="查看运行日志")
    p_logs.add_argument("--limit", type=int, default=50)
    p_logs.add_argument("--order", default="newest_first", choices=["newest_first", "oldest_first"])
    p_logs.add_argument("--level", default="")
    p_logs.add_argument("--slot-id", default="")

    p_inspect = sub.add_parser("inspect", help="识别软件来源路径")
    p_inspect.add_argument("path")

    p_detect = sub.add_parser("detect", help="自动检测本机安装的目标应用（当前支持 codex）")
    p_detect.add_argument("app_id", nargs="?", default="codex")

    p_create = sub.add_parser("create", help="创建 1–6 个隔离槽位（仅写配置）")
    p_create.add_argument("path", help="安装目录 / 主程序 exe / 快捷方式路径")
    p_create.add_argument("--spec", action="append", help="槽位规格，格式：名称=L2 或 名称=L3，可重复")
    p_create.add_argument("--specs-json", default="", help="槽位规格 JSON 数组，例如 '[{\"label\":\"账号A\",\"tier\":\"L2\"}]'")
    p_create.add_argument("--auto-prepare", action="store_true", help="创建后立即依次准备（L2 可能弹 UAC）")

    p_plan = sub.add_parser("plan", help="智能方案：探测硬件与 L3 能力，推荐最优隔离方案（--apply 可按推荐创建槽位）")
    p_plan.add_argument("path", nargs="?", default="", help="软件安装目录 / exe / 快捷方式路径")
    p_plan.add_argument("--app", default="", help="目标应用 ID（如 codex）；与 path 二选一")
    p_plan.add_argument("--accounts", type=int, default=2, help="希望创建的客户端数量，默认 2")
    p_plan.add_argument("--objective", default="", choices=["", "balanced", "fast", "isolation", "eco"], help="优化目标，默认沿用设置")
    p_plan.add_argument("--apply", action="store_true", help="按推荐方案创建槽位")
    p_plan.add_argument("--auto-prepare", action="store_true", help="创建后立即准备（可能弹 UAC）")

    for name, help_text in (
        ("prepare", "准备槽位隔离环境"),
        ("launch", "启动槽位里的 AI 软件客户端"),
        ("stop", "停止客户端并归档登录态"),
    ):
        p_cmd = sub.add_parser(name, help=help_text)
        p_cmd.add_argument("slot_id")

    p_remove = sub.add_parser("remove", help="移除槽位并清理隔离环境（需 --yes 确认）")
    p_remove.add_argument("slot_id")
    p_remove.add_argument("--yes", action="store_true", help="确认执行破坏性移除")
    p_remove.add_argument("--keep-profile", action="store_true", help="保留 Windows 用户配置文件（仅 L2）")

    p_tpl = sub.add_parser("templates", help="管理 L3 VirtualBox 模板")
    p_tpl.add_argument("action", choices=["list", "add", "remove", "set_default"])
    p_tpl.add_argument("name", nargs="?", default="")
    p_tpl.add_argument("--note", default="")
    p_tpl.add_argument("--yes", action="store_true", help="移除模板时确认")

    p_canvas = sub.add_parser("canvas", help="管理协作画布（list / add / remove / move，加入画布自动链接 MCP）")
    p_canvas.add_argument("action", nargs="?", default="list", choices=["list", "add", "remove", "move"])
    p_canvas.add_argument("target", nargs="?", default="", help="add: slot_id；remove: node_id 或 slot_id；move: node_id")
    p_canvas.add_argument("--node", default="", help="指定画布节点 ID")
    p_canvas.add_argument("--x", type=float, default=None, help="画布横坐标比例 0–1（move 用）")
    p_canvas.add_argument("--y", type=float, default=None, help="画布纵坐标比例 0–1（move 用）")

    p_collab = sub.add_parser("collab", help="多 Agent 协作模式：modes / list / get / create / start / complete / cancel / remove")
    p_collab.add_argument("action", nargs="?", default="list", choices=["modes", "list", "get", "create", "start", "complete", "cancel", "remove"])
    p_collab.add_argument("run_id", nargs="?", default="", help="协作任务 ID（cl-xxxxxx），也可用 --run")
    p_collab.add_argument("--run", default="", help="协作任务 ID")
    p_collab.add_argument("--mode", default="", choices=["", "parallel", "handoff", "review", "delegation", "ensemble"], help="协作模式（create 用）")
    p_collab.add_argument("--task", default="", help="任务描述（create 用）")
    p_collab.add_argument("--title", default="", help="任务标题（可选）")
    p_collab.add_argument("--node", action="append", default=[], help="参与协作的画布节点 ID，可重复并按角色顺序排列（create 用）")
    p_collab.add_argument("--judge", default="", help="仅 ensemble：评估节点的画布 ID（可选）")
    p_collab.add_argument("--rounds", type=int, default=None, help="仅 review：最多审查轮数，默认 3")
    p_collab.add_argument("--auto-start", action="store_true", help="create 后立即开始")
    p_collab.add_argument("--step", default="", help="complete 要完成的步骤 ID（省略取唯一进行中的步骤）")
    p_collab.add_argument("--output", default="", help="complete 的交付摘要 / 方案 / 审查意见 / 交接上下文")
    p_collab.add_argument("--decision", default="", help="review 审查：pass / fail；ensemble 评估：最终决策；blocked 裁决：accept / reject")
    p_collab.add_argument("--yes", action="store_true", help="remove 时确认删除")

    p_win = sub.add_parser("windows", help="列出当前桌面可见窗口")
    p_win.add_argument("--keyword", default="")
    p_win.add_argument("--limit", type=int, default=80)

    p_focus = sub.add_parser("focus", help="把指定窗口切到前台（--hwnd 或 --pid）")
    p_focus.add_argument("--hwnd", type=int, default=None)
    p_focus.add_argument("--pid", type=int, default=None)

    p_ui = sub.add_parser("ui", help="通用界面自动化：snapshot 读取控件树与截图 / act 点击、输入、按键等")
    p_ui.add_argument("mode", choices=["snapshot", "act"])
    p_ui.add_argument(
        "act_action",
        nargs="?",
        default=None,
        choices=uiops.ACTIONS,
        help="ui act 的动作名，例如 click / double_click / right_click / set_value / type / key / scroll / drag / invoke / wait",
    )
    p_ui.add_argument("--slot", "--slot-id", dest="slot_id", default="", help="目标槽位 ID（与 --hwnd/--pid/--keyword 四选一）")
    p_ui.add_argument("--hwnd", type=int, default=None)
    p_ui.add_argument("--pid", type=int, default=None)
    p_ui.add_argument("--keyword", default="")
    p_ui.add_argument("--max-elements", type=int, default=None)
    p_ui.add_argument("--max-depth", type=int, default=None)
    p_ui.add_argument("--max-width", type=int, default=None)
    p_ui.add_argument("--all-controls", action="store_true", help="snapshot 返回完整控件树（默认仅可交互控件与文本）")
    p_ui.add_argument("--no-screenshot", action="store_true", help="snapshot 不附带截图")
    p_ui.add_argument("--shot", default="", help="把截图保存为 PNG 文件，并从输出 JSON 中移除 base64")
    p_ui.add_argument("--snapshot-id", default="", help="ref 所属快照 ID（省略用该窗口最近一次快照）")
    p_ui.add_argument("--ref", default="", help="控件引用，如 e12")
    p_ui.add_argument("--x", type=int, default=None)
    p_ui.add_argument("--y", type=int, default=None)
    p_ui.add_argument("--to-x", type=int, default=None)
    p_ui.add_argument("--to-y", type=int, default=None)
    p_ui.add_argument("--text", default=None)
    p_ui.add_argument("--replace", action="store_true")
    p_ui.add_argument("--key", default="", help="按键组合，如 Enter、Tab、Ctrl+S")
    p_ui.add_argument("--direction", default=None, choices=["up", "down", "left", "right"])
    p_ui.add_argument("--amount", type=int, default=None)
    p_ui.add_argument("--seconds", type=float, default=None)
    p_ui.add_argument("--with-snapshot", action="store_true", help="动作完成后附带新快照")
    p_ui.add_argument(
        "--foreground",
        action="store_true",
        help="目标窗口全程保持前台再操作（默认借用前台，操作完立刻归还原窗口与鼠标位置）",
    )
    p_ui.add_argument(
        "--background",
        action="store_true",
        help="纯消息投递、全程不激活目标窗口（Chromium/Electron 与 Tk 界面通常收不到输入）",
    )

    p_call = sub.add_parser("call", help="通用调用：call <工具名> '<JSON 参数>'（参数传 - 从 stdin 读取）")
    p_call.add_argument("tool")
    p_call.add_argument("arguments", nargs="?", default="{}")

    p_serve = sub.add_parser("serve", help="启动本机 HTTP JSON 中转服务")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址，仅允许本机回环地址")
    p_serve.add_argument("--port", type=int, default=DEFAULT_HTTP_PORT, help="监听端口，默认 8765")
    p_serve.add_argument("--token", default="", help="指定访问 Token（默认读取/生成 bridge-token.txt）")
    p_serve.add_argument("--no-auth", action="store_true", help="关闭 Token 校验（仅限本机可信环境）")
    p_serve.add_argument("--verbose", action="store_true", help="把 HTTP 访问日志输出到 stderr")

    return parser


def main(argv=None) -> int:
    _fix_streams()
    parser = build_parser()
    args = parser.parse_args(argv)

    def make_service():
        engine = create_engine(args.demo, args.state or None, read_only=args.read_only)
        return BridgeService(engine, read_only=args.read_only)

    if args.mcp:
        return run_mcp_stdio(make_service())

    if not args.command:
        parser.print_help()
        return 2

    if args.command == "serve":
        token = ""
        if not args.no_auth:
            token = args.token.strip() or load_or_create_token()
        service = make_service()
        server = BridgeHttpServer(service, host=args.host, port=args.port, token=token, verbose=args.verbose)
        try:
            server.start()
        except BridgeError as exc:
            _emit({"ok": False, "error": exc.to_dict()})
            return 1
        info = {
            "listening": server.url,
            "auth_required": bool(token),
            "token": token or None,
            "token_file": str(bridge_token_path()) if token else None,
            "read_only": bool(args.read_only),
            "demo": bool(args.demo),
        }
        print(json.dumps(info, ensure_ascii=False), flush=True)
        try:
            server.wait()
        except KeyboardInterrupt:
            pass
        finally:
            server.stop()
        return 0

    try:
        service = make_service()
        cmd = args.command
        if cmd == "tools":
            result = {"tools": service.list_tools()}
        elif cmd == "call":
            raw = sys.stdin.read() if args.arguments == "-" else args.arguments
            try:
                arguments = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError as exc:
                raise BridgeError("invalid_args", f"参数不是合法 JSON：{exc}") from exc
            result = service.call_tool(args.tool, arguments)
        elif cmd == "status":
            result = service.call_tool(
                "buddydock_status",
                {"include_logs": not args.no_logs, "log_limit": args.log_limit},
            )
        elif cmd == "slots":
            result = service.call_tool("buddydock_list_slots", {})
        elif cmd == "get":
            result = service.call_tool("buddydock_get_slot", {"slot_id": args.slot_id})
        elif cmd == "logs":
            payload = {"limit": args.limit, "order": args.order}
            if args.level:
                payload["level"] = args.level
            if args.slot_id:
                payload["slot_id"] = args.slot_id
            result = service.call_tool("buddydock_logs", payload)
        elif cmd == "inspect":
            result = service.call_tool("buddydock_inspect_source", {"path": args.path})
        elif cmd == "detect":
            result = service.call_tool("buddydock_detect_source", {"app_id": args.app_id})
        elif cmd == "create":
            result = service.call_tool(
                "buddydock_create_slots",
                {
                    "path": args.path,
                    "specs": _parse_specs(args),
                    "auto_prepare": bool(args.auto_prepare),
                },
            )
        elif cmd == "plan":
            payload: dict = {
                "accounts": args.accounts,
                "apply": bool(args.apply),
                "auto_prepare": bool(args.auto_prepare),
            }
            if args.objective:
                payload["objective"] = args.objective
            if args.path:
                payload["path"] = args.path
            elif args.app:
                payload["source"] = service.call_tool("buddydock_detect_source", {"app_id": args.app})["source"]
            elif args.apply:
                raise BridgeError("invalid_args", "--apply 需要提供 path 或 --app")
            result = service.call_tool("buddydock_plan_auto", payload)
        elif cmd in ("prepare", "launch", "stop"):
            result = service.call_tool(f"buddydock_{cmd}_slot", {"slot_id": args.slot_id})
        elif cmd == "remove":
            result = service.call_tool(
                "buddydock_remove_slot",
                {
                    "slot_id": args.slot_id,
                    "confirm": bool(args.yes),
                    "purge_profile": not args.keep_profile,
                },
            )
        elif cmd == "templates":
            payload = {"action": args.action}
            if args.name:
                payload["name"] = args.name
            if args.action == "add":
                payload["note"] = args.note
            if args.action == "remove":
                payload["confirm"] = bool(args.yes)
            result = service.call_tool("buddydock_templates", payload)
        elif cmd == "canvas":
            payload = {"action": args.action}
            target = (args.target or "").strip()
            node_arg = (args.node or "").strip()
            if args.action == "add":
                payload["slot_id"] = target or node_arg
            elif args.action == "remove":
                if node_arg:
                    payload["node_id"] = node_arg
                elif target.startswith("cv-"):
                    payload["node_id"] = target
                elif target:
                    payload["slot_id"] = target
            elif args.action == "move":
                payload["node_id"] = node_arg or target
                if args.x is not None:
                    payload["x"] = args.x
                if args.y is not None:
                    payload["y"] = args.y
            result = service.call_tool("buddydock_canvas", payload)
        elif cmd == "collab":
            payload = {"action": args.action}
            run_id = (getattr(args, "run_id", "") or "").strip() or (getattr(args, "run", "") or "").strip()
            if args.action in ("get", "start", "complete", "cancel", "remove") and not run_id:
                raise BridgeError("invalid_args", f"collab {args.action} 需要 run_id（位置参数或 --run）")
            if run_id:
                payload["run_id"] = run_id
            if args.action == "create":
                if not args.mode:
                    raise BridgeError("invalid_args", "collab create 需要 --mode（parallel / handoff / review / delegation / ensemble）")
                if not args.task:
                    raise BridgeError("invalid_args", "collab create 需要 --task 任务描述")
                payload["mode"] = args.mode
                payload["task"] = args.task
                payload["node_ids"] = [n.strip() for n in (args.node or []) if n and n.strip()]
                if args.title:
                    payload["title"] = args.title
                if args.judge:
                    payload["judge_node_id"] = args.judge
                if args.rounds is not None:
                    payload["max_rounds"] = args.rounds
                payload["auto_start"] = bool(args.auto_start)
            elif args.action == "complete":
                if args.step:
                    payload["step_id"] = args.step
                if args.output:
                    payload["output"] = args.output
                if args.decision:
                    payload["decision"] = args.decision
            elif args.action == "remove":
                payload["confirm"] = bool(args.yes)
            result = service.call_tool("buddydock_collab", payload)
        elif cmd == "ui":
            payload: dict = {}
            if args.slot_id:
                payload["slot_id"] = args.slot_id
            if args.hwnd is not None:
                payload["hwnd"] = args.hwnd
            if args.pid is not None:
                payload["pid"] = args.pid
            if args.keyword:
                payload["keyword"] = args.keyword
            options = {k: getattr(args, k) for k in ("max_elements", "max_depth", "max_width")
                       if getattr(args, k) is not None}
            if args.all_controls:
                options["interactive_only"] = False
            if args.no_screenshot:
                options["include_screenshot"] = False
            if args.mode == "snapshot":
                result = service.call_tool("buddydock_ui_snapshot", {**payload, **options})
                if args.shot:
                    shot = result.get("screenshot")
                    if not isinstance(shot, dict) or not shot.get("base64"):
                        raise BridgeError("not_found", "本次快照没有截图数据（可能使用了 --no-screenshot 或截图失败）")
                    raw = base64.b64decode(shot["base64"])
                    out_path = Path(args.shot).expanduser()
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(raw)
                    shot.pop("base64", None)
                    shot["inline"] = False
                    shot["saved_to"] = str(out_path.resolve())
            else:
                if not args.act_action:
                    raise BridgeError("invalid_args", "ui act 需要动作名，例如：ui act click --ref e3")
                if args.shot and (args.no_screenshot or args.act_action == "wait"):
                    raise BridgeError("invalid_args", "--shot 需要可截图的动作且不能与 --no-screenshot 同用")
                if args.ref and not args.snapshot_id and not args.read_only:
                    # 引用编号取决于树过滤与深度，必须绑定这次补拍的快照。
                    pre = service.call_tool("buddydock_ui_snapshot", {
                        **payload, **options, "include_screenshot": False,
                    })
                    payload["snapshot_id"] = pre["snapshot_id"]
                payload["action"] = args.act_action
                for attr, key in (
                    ("snapshot_id", "snapshot_id"),
                    ("ref", "ref"),
                    ("x", "x"),
                    ("y", "y"),
                    ("to_x", "to_x"),
                    ("to_y", "to_y"),
                    ("key", "key"),
                    ("direction", "direction"),
                    ("amount", "amount"),
                    ("seconds", "seconds"),
                ):
                    val = getattr(args, attr, None)
                    if val not in (None, ""):
                        payload[key] = val
                if args.text is not None:
                    payload["text"] = args.text
                if args.replace:
                    payload["replace"] = True
                if args.foreground:
                    payload["foreground"] = True
                if args.background:
                    payload["background"] = True
                if args.with_snapshot or args.shot:
                    payload.update(options, with_snapshot=True)
                result = service.call_tool("buddydock_ui_act", payload)
                if args.shot:
                    shot = (result.get("snapshot") or {}).get("screenshot") if isinstance(result.get("snapshot"), dict) else None
                    if isinstance(shot, dict) and shot.get("base64"):
                        raw = base64.b64decode(shot["base64"])
                        out_path = Path(args.shot).expanduser()
                        out_path.parent.mkdir(parents=True, exist_ok=True)
                        out_path.write_bytes(raw)
                        shot.pop("base64", None)
                        shot["inline"] = False
                        shot["saved_to"] = str(out_path.resolve())
        elif cmd == "windows":
            result = service.call_tool("buddydock_list_windows", {"keyword": args.keyword, "limit": args.limit})
        elif cmd == "focus":
            payload = {}
            if args.hwnd is not None:
                payload["hwnd"] = args.hwnd
            if args.pid is not None:
                payload["pid"] = args.pid
            result = service.call_tool("buddydock_focus_window", payload)
        else:
            raise BridgeError("unknown_command", f"未知命令：{cmd}")
        _emit({"ok": True, "result": result})
        return 0
    except BridgeError as exc:
        _emit({"ok": False, "error": exc.to_dict()})
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": {"code": "internal_error", "message": str(exc)}})
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        uiops.shutdown()