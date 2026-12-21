"""Agent 中转层测试：工具服务、只读保护、MCP stdio、HTTP 中转、CLI 与窗口工具。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bridge import (  # noqa: E402
    BridgeError,
    BridgeHttpServer,
    BridgeService,
    TOOL_NAMES,
    handle_mcp_message,
    run_mcp_stdio,
    suggested_mcp_config,
)
from core.engine import Engine  # noqa: E402
from core.models import APP_VERSION  # noqa: E402


class BridgeServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        self.service = BridgeService(self.engine)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tools_list_and_unknown_tool(self):
        names = {t["name"] for t in self.service.list_tools()}
        self.assertEqual(names, TOOL_NAMES)
        self.assertIn("buddydock_status", names)
        self.assertIn("buddydock_launch_slot", names)
        self.assertIn("buddydock_list_windows", names)
        for spec in self.service.list_tools():
            self.assertEqual(spec["inputSchema"]["type"], "object")
            self.assertTrue(spec["description"])
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("not_a_tool", {})
        self.assertEqual(ctx.exception.code, "unknown_tool")

    def test_status_and_slots_on_empty_engine(self):
        res = self.service.call_tool("buddydock_status", {"include_logs": False})
        self.assertEqual(res["version"], APP_VERSION)
        self.assertEqual(res["counts"], {})
        self.assertEqual(res["slots"], [])
        self.assertTrue(res["demo"])
        self.assertNotIn("recent_logs", res)
        slots = self.service.call_tool("buddydock_list_slots", {})
        self.assertEqual(slots["count"], 0)
        self.assertEqual(slots["slots"], [])

    def test_full_lifecycle_through_tools(self):
        # 先登记 L3 演示模板，再通过工具完成 识别 → 创建 → 准备 → 启动 → 停止 → 日志 → 移除
        tpl = self.service.call_tool("buddydock_templates", {"action": "add", "name": "Win11-Test", "note": "测试模板"})
        self.assertEqual(tpl["default_template"], "Win11-Test")
        created = self.service.call_tool(
            "buddydock_create_slots",
            {
                "path": r"C:\Program Files\WorkBuddy",
                "specs": [{"label": "账号A", "tier": "L2"}, {"label": "账号B", "tier": "L3"}],
                "auto_prepare": True,
            },
        )
        self.assertEqual(len(created["created_ids"]), 2)
        self.assertEqual(len(created["prepared"]), 2)
        self.assertEqual(created["prepare_errors"], {})
        statuses = {s["tier"]: s["status"] for s in created["slots"]}
        self.assertEqual(statuses, {"L2": "provisioning", "L3": "provisioning"})
        l2_id, l3_id = created["created_ids"]

        slot = self.service.call_tool("buddydock_get_slot", {"slot_id": l2_id})["slot"]
        self.assertEqual(slot["status"], "ready")
        launched = self.service.call_tool("buddydock_launch_slot", {"slot_id": l2_id})["slot"]
        self.assertEqual(launched["status"], "running")
        self.assertIsInstance(launched["pid"], int)
        self.assertGreater(launched["pid"], 0)
        stopped = self.service.call_tool("buddydock_stop_slot", {"slot_id": l2_id})["slot"]
        self.assertEqual(stopped["status"], "ready")
        self.assertIsNone(stopped["pid"])

        logs = self.service.call_tool("buddydock_logs", {"limit": 5, "order": "newest_first"})
        self.assertGreaterEqual(logs["total"], 4)
        self.assertLessEqual(logs["count"], 5)
        self.assertTrue(any("客户端已启动" in item["message"] for item in self.service.call_tool("buddydock_logs", {"limit": 50})["logs"]))
        filtered = self.service.call_tool("buddydock_logs", {"limit": 50, "level": "success", "slot_id": l2_id})
        self.assertTrue(all(x.get("slot_id") == l2_id for x in filtered["logs"]))

        # 移除必须显式确认
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_remove_slot", {"slot_id": l3_id})
        self.assertEqual(ctx.exception.code, "confirmation_required")
        self.assertEqual(len(self.engine.snapshot()["slots"]), 2)
        removed = self.service.call_tool("buddydock_remove_slot", {"slot_id": l3_id, "confirm": True})
        self.assertEqual(removed["removed"]["id"], l3_id)
        self.assertEqual(len(self.engine.snapshot()["slots"]), 1)

    def test_invalid_arguments_are_structured_errors(self):
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_create_slots", {"path": "x", "specs": []})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_create_slots", {"path": "x", "specs": [{"tier": "L9"}]})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_get_slot", {"slot_id": "missing"})
        self.assertEqual(ctx.exception.code, "not_found")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_status", {"log_limit": "abc"})
        self.assertEqual(ctx.exception.code, "invalid_args")
        # 错误参数不应留下半成品槽位
        self.assertEqual(self.engine.snapshot()["slots"], [])

    def test_templates_management_and_read_only(self):
        read_only = BridgeService(self.engine, read_only=True)
        self.assertTrue(read_only.call_tool("buddydock_status", {"include_logs": False})["read_only"])
        self.assertEqual(read_only.call_tool("buddydock_templates", {"action": "list"})["templates"], [])
        with self.assertRaises(BridgeError) as ctx:
            read_only.call_tool("buddydock_templates", {"action": "add", "name": "X"})
        self.assertEqual(ctx.exception.code, "read_only")
        with self.assertRaises(BridgeError) as ctx:
            read_only.call_tool("buddydock_focus_window", {"hwnd": 0})
        self.assertEqual(ctx.exception.code, "read_only")

        added = self.service.call_tool("buddydock_templates", {"action": "add", "name": "Win11-A", "note": "a"})
        self.assertEqual(added["default_template"], "Win11-A")
        self.service.call_tool("buddydock_templates", {"action": "add", "name": "Win11-B"})
        changed = self.service.call_tool("buddydock_templates", {"action": "set_default", "name": "Win11-B"})
        self.assertEqual(changed["default_template"], "Win11-B")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_templates", {"action": "remove", "name": "Win11-A"})
        self.assertEqual(ctx.exception.code, "confirmation_required")
        removed = self.service.call_tool("buddydock_templates", {"action": "remove", "name": "Win11-A", "confirm": True})
        self.assertEqual([t["name"] for t in removed["templates"]], ["Win11-B"])

    def test_window_tools(self):
        res = self.service.call_tool("buddydock_list_windows", {"limit": 5})
        self.assertLessEqual(len(res["windows"]), 5)
        self.assertIsInstance(res["windows"], list)
        if os.name == "nt":
            with self.assertRaises(BridgeError) as ctx:
                self.service.call_tool("buddydock_focus_window", {"hwnd": 0})
            self.assertEqual(ctx.exception.code, "not_found")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_focus_window", {})
        self.assertEqual(ctx.exception.code, "invalid_args")

    def test_canvas_tool_lifecycle_and_read_only(self):
        self.assertIn("buddydock_canvas", TOOL_NAMES)
        empty = self.service.call_tool("buddydock_canvas", {"action": "list"})
        self.assertEqual(empty["count"], 0)
        self.assertEqual(empty["nodes"], [])
        self.assertEqual(empty["mcp"]["tool"], "buddydock_canvas")
        self.assertEqual(self.service.call_tool("buddydock_status", {"include_logs": False})["canvas"]["count"], 0)

        created = self.service.call_tool(
            "buddydock_create_slots",
            {"path": r"C:\Program Files\WorkBuddy", "specs": [{"label": "画布A", "tier": "L2"}, {"label": "画布B", "tier": "L2"}]},
        )
        slot_id = created["created_ids"][0]
        added = self.service.call_tool("buddydock_canvas", {"action": "add", "slot_id": slot_id, "x": 0.3, "y": 0.4})
        self.assertTrue(added["added"])
        self.assertFalse(added["already_present"])
        self.assertEqual(added["count"], 1)
        node = added["node"]
        self.assertTrue(node["mcp"]["linked"])
        self.assertEqual(node["mcp"]["mcp_tool"], "buddydock_canvas")
        self.assertEqual((node["x"], node["y"]), (0.3, 0.4))

        again = self.service.call_tool("buddydock_canvas", {"action": "add", "slot_id": slot_id})
        self.assertFalse(again["added"])
        self.assertTrue(again["already_present"])
        self.assertEqual(again["count"], 1)
        self.assertEqual(again["node"]["id"], node["id"])

        status = self.service.call_tool("buddydock_status", {"include_logs": False})
        self.assertEqual(status["canvas"]["count"], 1)
        self.assertEqual(status["canvas"]["nodes"][0]["mcp_linked"], True)
        self.assertEqual(status["canvas"]["nodes"][0]["id"], node["id"])

        moved = self.service.call_tool("buddydock_canvas", {"action": "move", "node_id": node["id"], "x": 0.6, "y": 0.7})
        self.assertEqual(moved["changed"], "move")
        self.assertEqual((moved["node"]["x"], moved["node"]["y"]), (0.6, 0.7))
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_canvas", {"action": "move", "node_id": node["id"], "x": 2, "y": 0.5})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_canvas", {"action": "move", "node_id": node["id"]})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_canvas", {"action": "add", "slot_id": "missing"})
        self.assertEqual(ctx.exception.code, "not_found")

        read_only = BridgeService(self.engine, read_only=True)
        self.assertEqual(read_only.call_tool("buddydock_canvas", {"action": "list"})["count"], 1)
        with self.assertRaises(BridgeError) as ctx:
            read_only.call_tool("buddydock_canvas", {"action": "add", "slot_id": slot_id})
        self.assertEqual(ctx.exception.code, "read_only")
        with self.assertRaises(BridgeError) as ctx:
            read_only.call_tool("buddydock_canvas", {"action": "remove", "node_id": node["id"]})
        self.assertEqual(ctx.exception.code, "read_only")

        removed = self.service.call_tool("buddydock_canvas", {"action": "remove", "node_id": node["id"]})
        self.assertEqual(removed["changed"], "remove")
        self.assertEqual(removed["count"], 0)
        self.assertEqual(len(self.engine.snapshot()["slots"]), 2)
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_canvas", {"action": "remove", "node_id": node["id"]})
        self.assertEqual(ctx.exception.code, "not_found")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_canvas", {"action": "remove"})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_canvas", {"action": "nope"})
        self.assertEqual(ctx.exception.code, "invalid_args")


    def test_ui_tools_permission_gate_audit_and_read_only(self):
        self.assertIn("buddydock_ui_snapshot", TOOL_NAMES)
        self.assertIn("buddydock_ui_act", TOOL_NAMES)
        created = self.service.call_tool(
            "buddydock_create_slots",
            {"path": r"C:\Program Files\WorkBuddy", "specs": [{"label": "界面A", "tier": "L2"}], "auto_prepare": True},
        )
        slot_id = created["created_ids"][0]
        launched = self.service.call_tool("buddydock_launch_slot", {"slot_id": slot_id})["slot"]
        pid = launched["pid"]
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        info = {"hwnd": 4321, "pid": pid, "title": "测试窗口"}
        fake_snap = {
            "snapshot_id": "snap-12345678",
            "window": {"hwnd": 4321, "pid": pid, "title": "测试窗口", "width": 320, "height": 200},
            "elements": [{"ref": "e1", "role": "ButtonControl", "name": "确定", "center": {"x": 10, "y": 10}, "actions": ["click"]}],
            "meta": {"truncated": False},
            "screenshot": {"mime": "image/png", "base64": png, "width": 320, "height": 200, "bytes": 68},
        }
        fake_act = {"ok": True, "action": "type", "method": "uia", "window": info}
        with mock.patch("core.bridge.uiops.resolve_target", return_value=info) as m_resolve, \
                mock.patch("core.bridge.uiops.snapshot", return_value=dict(fake_snap)) as m_snap, \
                mock.patch("core.bridge.uiops.act", return_value=dict(fake_act)) as m_act:
            # 快照只读，无需画布授权
            snap = self.service.call_tool("buddydock_ui_snapshot", {"slot_id": slot_id})
            self.assertEqual(snap["snapshot_id"], "snap-12345678")
            self.assertEqual(snap["slot_id"], slot_id)
            self.assertEqual(snap["screenshot"]["base64"], png)
            m_snap.assert_called_once()
            self.assertEqual(m_snap.call_args.kwargs["hwnd"], 4321)

            # 未加入画布 → 拒绝
            with self.assertRaises(BridgeError) as ctx:
                self.service.call_tool("buddydock_ui_act", {"slot_id": slot_id, "action": "click", "ref": "e1"})
            self.assertEqual(ctx.exception.code, "permission_denied")
            self.assertEqual(ctx.exception.status, 403)
            m_act.assert_not_called()

            # 加入画布但默认关闭 AI 操控 → 仍拒绝
            added = self.service.call_tool("buddydock_canvas", {"action": "add", "slot_id": slot_id})
            self.assertFalse(added["node"]["ai_control"])
            with self.assertRaises(BridgeError) as ctx:
                self.service.call_tool(
                    "buddydock_ui_act", {"slot_id": slot_id, "action": "type", "text": "机密口令", "replace": True}
                )
            self.assertEqual(ctx.exception.code, "permission_denied")

            # 开启后允许，写入审计日志且不记录输入原文
            self.engine.set_canvas_control(node_id=added["node"]["id"], enabled=True)
            result = self.service.call_tool(
                "buddydock_ui_act", {"slot_id": slot_id, "action": "type", "text": "机密口令", "replace": True}
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["slot_id"], slot_id)
            m_act.assert_called_once()
            audit_path = Path(self.tmp.name) / "ui-audit.jsonl"
            self.assertTrue(audit_path.is_file())
            raw = audit_path.read_text(encoding="utf-8")
            self.assertNotIn("机密口令", raw)
            entries = [json.loads(line) for line in raw.splitlines() if line.strip()]
            self.assertEqual([e["status"] for e in entries], ["denied", "denied", "ok"])
            self.assertEqual(entries[0]["slot_id"], slot_id)
            self.assertTrue(entries[-1]["have_text"])
            self.assertEqual(entries[-1]["text_length"], 4)
            self.assertEqual(entries[-1]["action"], "type")

            # 只读模式：快照允许，操控拒绝
            read_only = BridgeService(self.engine, read_only=True)
            self.assertEqual(read_only.call_tool("buddydock_ui_snapshot", {"slot_id": slot_id})["snapshot_id"], "snap-12345678")
            with self.assertRaises(BridgeError) as ctx:
                read_only.call_tool("buddydock_ui_act", {"slot_id": slot_id, "action": "click", "ref": "e1"})
            self.assertEqual(ctx.exception.code, "read_only")

            # 急停后立即拒绝
            self.assertEqual(self.engine.disable_all_ai_control(), 1)
            with self.assertRaises(BridgeError) as ctx:
                self.service.call_tool("buddydock_ui_act", {"slot_id": slot_id, "action": "click", "ref": "e1"})
            self.assertEqual(ctx.exception.code, "permission_denied")

            # MCP 返回把截图拆为 image block，结构化内容不再重复 base64
            call = handle_mcp_message(
                self.service,
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "buddydock_ui_snapshot", "arguments": {"slot_id": slot_id}},
                },
            )
            blocks = call["result"]["content"]
            self.assertFalse(call["result"]["isError"])
            self.assertTrue(any(b.get("type") == "image" and b.get("data") == png and b.get("mimeType") == "image/png" for b in blocks))
            structured = call["result"]["structuredContent"]
            self.assertTrue(structured["screenshot"]["inline"])
            self.assertNotIn("base64", structured["screenshot"])

        with mock.patch("core.bridge.uiops.resolve_target", return_value=info):
            with self.assertRaises(BridgeError) as ctx:
                self.service.call_tool("buddydock_ui_snapshot", {"slot_id": slot_id, "hwnd": 1})
            self.assertEqual(ctx.exception.code, "invalid_args")
            self.service.call_tool("buddydock_stop_slot", {"slot_id": slot_id})
            with self.assertRaises(BridgeError) as ctx:
                self.service.call_tool("buddydock_ui_snapshot", {"slot_id": slot_id})
            self.assertEqual(ctx.exception.code, "conflict")
        self.assertGreaterEqual(m_resolve.call_count, 1)

    def test_ui_slot_resolves_by_install_dir_after_pid_changes(self):
        """L2 启动器进程退出导致槽位 PID 失效时，按安装目录归属定位窗口并保持权限门。"""
        created = self.service.call_tool(
            "buddydock_create_slots",
            {"path": r"C:\Program Files\WorkBuddy", "specs": [{"label": "界面A", "tier": "L2"}], "auto_prepare": True},
        )
        slot_id = created["created_ids"][0]
        launched = self.service.call_tool("buddydock_launch_slot", {"slot_id": slot_id})["slot"]
        stale_pid = launched["pid"]
        install_dir = launched["l2"]["install_dir"]
        info = {
            "hwnd": 6001,
            "pid": int(stale_pid) + 777,
            "title": "WorkBuddy",
            "exe": install_dir + r"\versions\5.13.2\WorkBuddy-app.exe",
        }
        fake_snap = {"snapshot_id": "snap-00001111", "window": info, "elements": [], "meta": {"truncated": False}}
        fake_act = {"ok": True, "action": "click", "method": "mouse", "window": info}
        added = self.service.call_tool("buddydock_canvas", {"action": "add", "slot_id": slot_id})
        with mock.patch("core.bridge.uiops.resolve_target", return_value=info) as m_resolve, \
                mock.patch("core.bridge.uiops.snapshot", return_value=fake_snap), \
                mock.patch("core.bridge.uiops.act", return_value=fake_act) as m_act:
            snap = self.service.call_tool("buddydock_ui_snapshot", {"slot_id": slot_id})
            self.assertEqual(snap["slot_id"], slot_id)
            self.assertEqual(m_resolve.call_args.kwargs["slot_root"], install_dir)

            # 未开启 AI 操控时，即使直接传 hwnd 也会识别为该槽位窗口并拒绝
            with self.assertRaises(BridgeError) as ctx:
                self.service.call_tool("buddydock_ui_act", {"hwnd": 6001, "action": "click", "x": 1, "y": 2})
            self.assertEqual(ctx.exception.code, "permission_denied")
            m_act.assert_not_called()

            # 开启后 slot_id 与 hwnd 两种入口都可用，定位到真实窗口
            self.engine.set_canvas_control(node_id=added["node"]["id"], enabled=True)
            by_slot = self.service.call_tool("buddydock_ui_act", {"slot_id": slot_id, "action": "click", "x": 1, "y": 2})
            self.assertEqual(by_slot["slot_id"], slot_id)
            self.assertEqual(m_act.call_args.kwargs["hwnd"], 6001)
            by_hwnd = self.service.call_tool("buddydock_ui_act", {"hwnd": 6001, "action": "click", "x": 1, "y": 2})
            self.assertEqual(by_hwnd["slot_id"], slot_id)

    def test_ui_window_outside_slot_is_not_claimed_by_slot(self):
        """安装目录之外的同名软件窗口（例如本机直装版）不属于受管槽位，不会被误认。"""
        created = self.service.call_tool(
            "buddydock_create_slots",
            {"path": r"C:\Program Files\WorkBuddy", "specs": [{"label": "界面A", "tier": "L2"}], "auto_prepare": True},
        )
        slot_id = created["created_ids"][0]
        self.service.call_tool("buddydock_launch_slot", {"slot_id": slot_id})
        info = {"hwnd": 7001, "pid": 424242, "title": "WorkBuddy",
                "exe": r"C:\Program Files\WorkBuddy\versions\5.13.2\WorkBuddy-app.exe"}
        fake_snap = {"snapshot_id": "snap-00002222", "window": info, "elements": [], "meta": {"truncated": False}}
        with mock.patch("core.bridge.uiops.resolve_target", return_value=info), \
                mock.patch("core.bridge.uiops.snapshot", return_value=fake_snap):
            snap = self.service.call_tool("buddydock_ui_snapshot", {"hwnd": 7001})
        self.assertIsNone(snap["slot_id"])


class McpProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.tmp.name) / "state.json", demo=True, demo_delay=0, seed_demo=True)
        self.service = BridgeService(self.engine)

    def tearDown(self):
        self.tmp.cleanup()

    def test_initialize_list_and_call(self):
        init = handle_mcp_message(
            self.service,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init["result"]["serverInfo"]["version"], APP_VERSION)
        self.assertIn("tools", init["result"]["capabilities"])
        self.assertIsNone(handle_mcp_message(self.service, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        tools = handle_mcp_message(self.service, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual({t["name"] for t in tools["result"]["tools"]}, TOOL_NAMES)
        call = handle_mcp_message(
            self.service,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "buddydock_list_slots", "arguments": {}}},
        )
        result = call["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["count"], 2)
        bad = handle_mcp_message(
            self.service,
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "buddydock_nope", "arguments": {}}},
        )
        self.assertTrue(bad["result"]["isError"])
        self.assertIn("unknown_tool", bad["result"]["content"][0]["text"])
        missing = handle_mcp_message(self.service, {"jsonrpc": "2.0", "id": 5, "method": "foo/bar"})
        self.assertEqual(missing["error"]["code"], -32601)
        ping = handle_mcp_message(self.service, {"jsonrpc": "2.0", "id": 6, "method": "ping"})
        self.assertEqual(ping["result"], {})

    def test_stdio_roundtrip(self):
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "buddydock_status", "arguments": {"include_logs": False}}},
        ]
        raw_in = io.BytesIO(("\n".join(json.dumps(x) for x in lines) + "\n").encode("utf-8"))
        raw_out = io.BytesIO()
        code = run_mcp_stdio(self.service, stdin=raw_in, stdout=raw_out)
        self.assertEqual(code, 0)
        responses = [json.loads(line) for line in raw_out.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(responses), 2)  # 通知没有响应
        self.assertEqual(responses[0]["id"], 1)
        status = responses[1]["result"]["structuredContent"]
        self.assertEqual(status["counts"].get("ready"), 2)

    def test_suggested_mcp_config_shape(self):
        cfg = suggested_mcp_config()
        server = cfg["mcpServers"]["buddydock"]
        self.assertIn("command", server)
        self.assertIn("--mcp", server["args"])


class HttpBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.tmp.name) / "state.json", demo=True, demo_delay=0, seed_demo=True)
        self.service = BridgeService(self.engine)
        self.server = BridgeHttpServer(self.service, host="127.0.0.1", port=0, token="test-token-123456")
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"
        self.token = "test-token-123456"

    def tearDown(self):
        self.server.stop()
        self.tmp.cleanup()

    def _request(self, method: str, path: str, body: dict | None = None, token: str | None = None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token is not None:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            finally:
                exc.close()

    def test_health_no_auth(self):
        status, payload = self._request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["version"], APP_VERSION)
        self.assertTrue(payload["auth_required"])

    def test_auth_required_and_calls(self):
        status, payload = self._request("GET", "/v1/status")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "unauthorized")
        status, payload = self._request("GET", "/v1/status", token="wrong")
        self.assertEqual(status, 401)
        status, payload = self._request("GET", "/v1/status", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["version"], APP_VERSION)
        self.assertEqual(payload["result"]["counts"].get("ready"), 2)
        status, payload = self._request("GET", "/v1/slots", token=self.token)
        self.assertEqual(payload["result"]["count"], 2)
        status, payload = self._request("POST", "/v1/tools/buddydock_logs", {"limit": 2}, token=self.token)
        self.assertEqual(status, 200)
        self.assertLessEqual(payload["result"]["count"], 2)
        status, payload = self._request(
            "POST",
            "/v1/call",
            {"tool": "buddydock_get_slot", "arguments": {"slot_id": "missing"}},
            token=self.token,
        )
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "not_found")
        status, payload = self._request("POST", "/v1/call", {"tool": "buddydock_status"}, token=self.token)
        self.assertEqual(status, 200)
        self.assertIn("slots", payload["result"])

    def test_canvas_http_endpoint(self):
        status, payload = self._request("GET", "/v1/canvas")
        self.assertEqual(status, 401)
        status, payload = self._request("GET", "/v1/canvas", token=self.token)
        self.assertEqual(status, 200)
        result = payload["result"]
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["mcp"]["http_endpoint"], "http://127.0.0.1:8765")
        self.assertTrue(all(n["mcp"]["linked"] for n in result["nodes"]))
        node = result["nodes"][0]
        status, payload = self._request(
            "POST",
            "/v1/tools/buddydock_canvas",
            {"action": "move", "node_id": node["id"], "x": 0.5, "y": 0.5},
            token=self.token,
        )
        self.assertEqual(status, 200)
        self.assertEqual((payload["result"]["node"]["x"], payload["result"]["node"]["y"]), (0.5, 0.5))
        status, payload = self._request(
            "POST",
            "/v1/call",
            {"tool": "buddydock_canvas", "arguments": {"action": "remove", "node_id": node["id"]}},
            token=self.token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["count"], 1)

    def test_ui_snapshot_http_endpoint(self):
        status, _ = self._request("GET", "/v1/ui/snapshot")
        self.assertEqual(status, 401)
        slots = self.service.call_tool("buddydock_list_slots", {})["slots"]
        slot_id = slots[0]["id"]
        launched = self.service.call_tool("buddydock_launch_slot", {"slot_id": slot_id})["slot"]
        info = {"hwnd": 777, "pid": launched["pid"], "title": "HTTP 窗口"}
        fake_snap = {"snapshot_id": "snap-abcdef12", "window": info, "elements": [], "meta": {"truncated": False}}
        with mock.patch("core.bridge.uiops.resolve_target", return_value=info), \
                mock.patch("core.bridge.uiops.snapshot", return_value=fake_snap) as snap:
            status, payload = self._request(
                "GET", f"/v1/ui/snapshot?slot_id={slot_id}&include_screenshot=0&max_elements=20&interactive_only=false", token=self.token
            )
        self.assertEqual(status, 200)
        self.assertEqual(snap.call_args.kwargs["interactive_only"], "false")
        self.assertEqual(snap.call_args.kwargs["include_screenshot"], "0")
        self.assertEqual(payload["result"]["snapshot_id"], "snap-abcdef12")
        self.assertEqual(payload["result"]["slot_id"], slot_id)

    def test_ipv6_loopback_and_bad_token(self):
        import http.client
        import socket

        if not socket.has_ipv6:
            self.skipTest("无 IPv6 支持")
        server = BridgeHttpServer(self.service, host="::1", port=0, token=self.token)
        try:
            server.start()
        except BridgeError as exc:
            if getattr(exc.__cause__, "errno", None) in (99, 10049):
                self.skipTest("本机未启用 ::1")
            raise
        self.addCleanup(server.stop)
        self.assertEqual(server.url, f"http://[::1]:{server.port}")
        conn = http.client.HTTPConnection("::1", server.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/tools", headers={"Authorization": "Bearer \xff"})
        response = conn.getresponse()
        self.assertEqual(response.status, 401)
        self.assertEqual(json.loads(response.read())["error"]["code"], "unauthorized")

    def test_read_only_http(self):
        ro = BridgeHttpServer(BridgeService(self.engine, read_only=True), host="127.0.0.1", port=0, token="")
        ro.start()
        try:
            base = f"http://127.0.0.1:{ro.port}"
            req = urllib.request.Request(
                base + "/v1/tools/buddydock_remove_slot",
                data=json.dumps({"slot_id": "x", "confirm": True}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=10)
            try:
                self.assertEqual(ctx.exception.code, 403)
                payload = json.loads(ctx.exception.read().decode("utf-8"))
            finally:
                ctx.exception.close()
            self.assertEqual(payload["error"]["code"], "read_only")
        finally:
            ro.stop()


class CliTests(unittest.TestCase):
    def test_cli_status_and_call(self):
        import agent_bridge

        with tempfile.TemporaryDirectory() as td:
            state = str(Path(td) / "state.json")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = agent_bridge.main(["--demo", "--state", state, "status", "--no-logs"])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["result"]["version"], APP_VERSION)
            self.assertGreaterEqual(len(payload["result"]["slots"]), 2)

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                code2 = agent_bridge.main(["--demo", "--state", state, "call", "buddydock_logs", '{"limit": 1}'])
            self.assertEqual(code2, 0)
            payload2 = json.loads(buf2.getvalue())
            self.assertTrue(payload2["ok"])
            self.assertEqual(payload2["result"]["count"], 1)

            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                code3 = agent_bridge.main(["--demo", "--state", state, "remove", "nope"])
            self.assertEqual(code3, 1)
            payload3 = json.loads(buf3.getvalue())
            self.assertFalse(payload3["ok"])
            self.assertIn(payload3["error"]["code"], ("not_found", "confirmation_required"))

            # 画布 CLI：list / move / remove / add
            def run_cli(*argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = agent_bridge.main(["--demo", "--state", state, *argv])
                return rc, json.loads(out.getvalue())

            rc, listed = run_cli("canvas")
            self.assertEqual(rc, 0)
            self.assertTrue(listed["ok"])
            self.assertGreaterEqual(listed["result"]["count"], 2)
            first = listed["result"]["nodes"][0]
            rc, moved = run_cli("canvas", "move", first["id"], "--x", "0.45", "--y", "0.55")
            self.assertEqual(rc, 0)
            self.assertEqual((moved["result"]["node"]["x"], moved["result"]["node"]["y"]), (0.45, 0.55))
            rc, removed = run_cli("canvas", "remove", first["id"])
            self.assertEqual(rc, 0)
            self.assertEqual(removed["result"]["count"], listed["result"]["count"] - 1)
            rc, added = run_cli("canvas", "add", first["slot_id"])
            self.assertEqual(rc, 0)
            self.assertEqual(added["result"]["count"], listed["result"]["count"])
            self.assertEqual(added["result"]["node"]["slot_id"], first["slot_id"])
            rc, bad = run_cli("canvas", "remove", "cv-nope")
            self.assertEqual(rc, 1)
            self.assertEqual(bad["error"]["code"], "not_found")


class PlanAutoToolTests(unittest.TestCase):
    HW = {"cpu_count": 8, "memory_total_mb": 16000, "memory_available_mb": 12000, "disk_free_gb": 200.0}
    SOURCE = {
        "name": "WorkBuddy",
        "root": r"C:\Program Files\WorkBuddy",
        "exe": "WorkBuddy.exe",
        "kind": "directory",
        "raw_path": "x",
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        self.service = BridgeService(self.engine)

    def tearDown(self):
        self.tmp.cleanup()

    def test_plan_tool_schema_and_validation(self):
        spec = next(t for t in self.service.list_tools() if t["name"] == "buddydock_plan_auto")
        self.assertIn("objective", spec["inputSchema"]["properties"])
        with mock.patch("core.planner.probe_hardware", return_value=self.HW):
            res = self.service.call_tool("buddydock_plan_auto", {"accounts": 2, "objective": "fast"})
        plan = res["plan"]
        self.assertEqual(plan["objective"]["id"], "fast")
        self.assertIn("recommended", plan)
        self.assertTrue(plan["recommended"]["specs"])
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_plan_auto", {"objective": "bogus"})
        self.assertEqual(ctx.exception.code, "invalid_args")

    def test_plan_tool_apply_creates_slots(self):
        with mock.patch("core.planner.probe_hardware", return_value=self.HW):
            res = self.service.call_tool(
                "buddydock_plan_auto",
                {"source": self.SOURCE, "accounts": 2, "objective": "eco", "apply": True},
            )
        self.assertEqual(len(res["created_ids"]), 2)
        self.assertEqual([s["tier"] for s in res["slots"]], ["L2", "L2"])
        self.assertEqual([s["tier"] for s in res["plan"]["recommended"]["specs"]], ["L2", "L2"])

    def test_plan_tool_read_only_blocks_apply(self):
        ro_engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=False, read_only=True)
        ro = BridgeService(ro_engine, read_only=True)
        with mock.patch("core.planner.probe_hardware", return_value=self.HW):
            res = ro.call_tool("buddydock_plan_auto", {"accounts": 2})
            self.assertIn("plan", res)
            with self.assertRaises(BridgeError) as ctx:
                ro.call_tool("buddydock_plan_auto", {"source": self.SOURCE, "apply": True})
        self.assertEqual(ctx.exception.code, "read_only")


class HiddenDesktopBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self.engine = Engine(self.state_path, demo=True, demo_delay=0, seed_demo=False)
        self.service = BridgeService(self.engine)
        self.sid = "abcd1234"
        self.exe = r"C:\tmp\slot\WorkBuddy.exe"
        self.slot = {
            "id": self.sid,
            "label": "隐藏A",
            "status": "running",
            "pid": 777,
            "l2": {"user": "BD_WB01", "install_dir": r"C:\tmp\slot"},
            "hidden": {
                "desktop": f"BdAgentDesk-{self.sid}",
                "port": 9999,
                "token": "secret-token",
                "agentPid": 1,
                "appPid": 777,
            },
        }
        self.state = {
            "slots": [self.slot],
            "canvas": {"nodes": [{"id": "n1", "slot_id": self.sid, "ai_control": True}]},
        }
        self.ops = []

    def tearDown(self):
        self.tmp.cleanup()

    def _fresh(self, *args, **kwargs):
        return self.state

    def _fake_hidden_call(self, endpoint, op, args=None, timeout=None):
        self.ops.append((endpoint.get("token"), op, dict(args or {})))
        if op == "resolve":
            return {"hwnd": 100, "pid": 777, "exe": self.exe, "title": "WorkBuddy"}
        if op == "snapshot":
            return {"window": {"hwnd": 100, "pid": 777}, "elements": [{"ref": "e1"}], "screenshot": None}
        if op == "act":
            return {"ok": True, "method": "uia", "window": {"hwnd": 100, "pid": 777}}
        if op == "list_windows":
            return {"count": 1, "windows": [{"hwnd": 100, "pid": 777, "title": "隐藏WB", "exe": self.exe}]}
        raise AssertionError(f"unexpected op {op}")

    def test_ui_snapshot_routes_to_hidden_agent(self):
        with mock.patch.object(self.service, "_fresh_state", side_effect=self._fresh), \
                mock.patch("core.bridge.hidden_desktop.call", side_effect=self._fake_hidden_call):
            res = self.service.call_tool("buddydock_ui_snapshot", {"slot_id": self.sid})
        self.assertTrue(res["hidden_desktop"])
        self.assertEqual(res["slot_id"], self.sid)
        self.assertEqual([op for _tok, op, _args in self.ops], ["resolve", "snapshot"])
        self.assertTrue(all(tok == "secret-token" for tok, _op, _args in self.ops))
        snap_args = self.ops[1][2]
        self.assertEqual(snap_args["hwnd"], 100)
        self.assertEqual(snap_args["_expected_pid"], 777)

    def test_ui_act_routes_to_hidden_agent_after_authorize(self):
        with mock.patch.object(self.service, "_fresh_state", side_effect=self._fresh), \
                mock.patch("core.bridge.hidden_desktop.call", side_effect=self._fake_hidden_call):
            res = self.service.call_tool(
                "buddydock_ui_act",
                {"slot_id": self.sid, "action": "invoke", "snapshot_id": "s1", "ref": "e1"},
            )
        self.assertTrue(res["hidden_desktop"])
        self.assertEqual([op for _tok, op, _args in self.ops], ["resolve", "act"])
        act_args = self.ops[1][2]
        self.assertEqual(act_args["action"], "invoke")
        self.assertEqual(act_args["ref"], "e1")
        self.assertEqual(act_args["_expected_pid"], 777)

    def test_ui_act_denied_without_ai_control(self):
        self.state["canvas"]["nodes"] = [{"id": "n1", "slot_id": self.sid, "ai_control": False}]
        with mock.patch.object(self.service, "_fresh_state", side_effect=self._fresh), \
                mock.patch("core.bridge.hidden_desktop.call", side_effect=self._fake_hidden_call):
            with self.assertRaises(BridgeError) as ctx:
                self.service.call_tool("buddydock_ui_act", {"slot_id": self.sid, "action": "invoke", "ref": "e1"})
        self.assertEqual(ctx.exception.code, "permission_denied")
        self.assertNotIn("act", [op for _tok, op, _args in self.ops])

    def test_resolve_by_hwnd_falls_back_to_hidden_slot(self):
        from core.uiops import UiOpsError

        with mock.patch.object(self.service, "_fresh_state", side_effect=self._fresh), \
                mock.patch("core.bridge.uiops.resolve_target", side_effect=UiOpsError("not_found", "窗口不存在", 404)), \
                mock.patch("core.bridge.hidden_desktop.call", side_effect=self._fake_hidden_call):
            res = self.service.call_tool("buddydock_ui_snapshot", {"hwnd": 100})
        self.assertTrue(res["hidden_desktop"])
        self.assertEqual(res["slot_id"], self.sid)

    def test_list_windows_merges_hidden(self):
        main_wins = [{"hwnd": 1, "pid": 2, "title": "主桌面", "exe": "a.exe"}]
        with mock.patch.object(self.service, "_fresh_state", side_effect=self._fresh), \
                mock.patch("core.bridge.list_windows", return_value=main_wins), \
                mock.patch("core.bridge.hidden_desktop.call", side_effect=self._fake_hidden_call):
            res = self.service.call_tool("buddydock_list_windows", {"keyword": ""})
        self.assertEqual(res["count"], 2)
        hidden = [w for w in res["windows"] if w.get("hidden_desktop")]
        self.assertEqual(len(hidden), 1)
        self.assertEqual(hidden[0]["slot_id"], self.sid)
        self.assertEqual(hidden[0]["slot_label"], "隐藏A")

    def test_focus_window_rejects_hidden_with_conflict(self):
        from core.uiops import UiOpsError

        with mock.patch.object(self.service, "_fresh_state", side_effect=self._fresh), \
                mock.patch("core.bridge.uiops.checked_window", side_effect=UiOpsError("not_found", "窗口不存在", 404)), \
                mock.patch("core.bridge.hidden_desktop.call", side_effect=self._fake_hidden_call):
            with self.assertRaises(BridgeError) as ctx:
                self.service.call_tool("buddydock_focus_window", {"hwnd": 100})
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn("隐藏桌面", ctx.exception.message)

    def test_hidden_direct_window_snapshot_and_act_route_to_hidden_agent(self):
        win_target = {
            "id": "win-test01",
            "pid": 777,
            "hwnd": 100,
            "exe": self.exe,
            "birth": "123",
            "tier": "直连",
            "letter": "窗",
            "status": "running",
            "label": "直连隐藏",
            "app_name": "直连隐藏",
            "hidden": {
                "desktop": "BdAgentDesk-win-test01",
                "port": 9999,
                "token": "secret-token",
                "agentPid": 1,
                "appPid": 777,
                "host": True,
            },
            "hidden_desktop": True,
        }
        self.state = {
            "slots": [],
            "canvas": {"nodes": [{"id": "n2", "slot_id": "win-test01", "ai_control": True, "window": win_target}]},
        }
        with mock.patch.object(self.service, "_fresh_state", side_effect=self._fresh), \
                mock.patch("core.external.valid", return_value=False), \
                mock.patch("core.bridge.hidden_desktop.call", side_effect=self._fake_hidden_call):
            snap = self.service.call_tool("buddydock_ui_snapshot", {"slot_id": "win-test01"})
            act = self.service.call_tool(
                "buddydock_ui_act",
                {"slot_id": "win-test01", "action": "invoke", "snapshot_id": "s1", "ref": "e1"},
            )
        self.assertTrue(snap["hidden_desktop"])
        self.assertTrue(act["hidden_desktop"])
        self.assertEqual(snap["slot_id"], "win-test01")
        self.assertEqual([op for _tok, op, _args in self.ops], ["resolve", "snapshot", "resolve", "act"])
        self.assertTrue(all(tok == "secret-token" for tok, _op, _args in self.ops))

    def test_summary_and_redaction_do_not_leak_token(self):
        from core.bridge import _redact_hidden

        summary = self.service._slot_summary(self.slot)
        self.assertTrue(summary["hidden_desktop"])
        self.assertNotIn("secret-token", json.dumps(summary, ensure_ascii=False))
        redacted = _redact_hidden({"slot": self.slot})
        self.assertNotIn("secret-token", json.dumps(redacted, ensure_ascii=False))
        self.assertEqual(redacted["slot"]["hidden"]["port"], 9999)


if __name__ == "__main__":
    unittest.main()