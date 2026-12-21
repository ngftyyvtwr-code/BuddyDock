"""GUI 自动化边界测试。所有注入均替换为测试对象。"""
import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import agent_bridge
from core import uiops as u
from core.apps import detect_app_id
from core.bridge import BridgeError, BridgeService, TOOL_NAMES, handle_mcp_message
from core.engine import CANVAS_SLOT_TOOLS, Engine, EngineError
from core.inspector import friendly_name


INFO = dict(hwnd=32, pid=77, title="测试", active=True,
            rect=dict(left=0, top=0, width=300, height=200))
ACT = "buddydock_ui_act"
_PREPARE = u._prepare_window_no_activate


class UiWorkerTests(unittest.TestCase):
    def setUp(self):
        self.worker = u._UiWorker()
        self.worker.auto = mock.Mock()
        self.ctrl = mock.Mock(ControlTypeName="EditControl", Name="输入", IsPassword=False,
                              BoundingRectangle=SimpleNamespace(left=2, top=2, right=40, bottom=40),
                              IsOffscreen=False)
        self.ctrl.GetChildren.return_value = []
        self.root = self.worker.auto.ControlFromHandle.return_value
        self.root.GetChildren.return_value = [self.ctrl]
        self.user = mock.Mock()
        self.user.GetForegroundWindow.return_value = INFO["hwnd"]

        def _thread_of(hwnd, pid):
            if pid is not None:
                pid._obj.value = INFO["pid"]
            return 1

        self.user.GetWindowThreadProcessId.side_effect = _thread_of
        self.enterContext(mock.patch.object(u, "_win", return_value=(self.user, None)))
        self.enterContext(mock.patch.object(u, "_resolve_window", return_value=INFO))
        self.focus = self.enterContext(mock.patch.object(u, "_focus_for_action", return_value=INFO))
        self.prepare = self.enterContext(mock.patch.object(u, "_prepare_window_no_activate", return_value=INFO))
        self.enterContext(mock.patch.object(u, "_bg_point", return_value=(32, 10, 10)))
        self.enterContext(mock.patch.object(u, "_bg_focus_hwnd", return_value=32))
        self.enterContext(mock.patch.object(u, "_click_at"))
        self.capture = self.enterContext(
            mock.patch.object(u, "_capture_foreground", return_value={"hwnd": 99, "cursor": (7, 8)}))
        self.giveback = self.enterContext(mock.patch.object(u, "_give_back_foreground", return_value=True))
        self.enterContext(mock.patch.object(u.time, "sleep"))

    def snapshot(self, **kwargs):
        return self.worker._snapshot({"hwnd": 32, "include_screenshot": False, **kwargs})

    def act(self, **kwargs):
        """前台模式（foreground=true）的操作入口，保留原有焦点安全断言。"""
        args = dict({"action": "type", "hwnd": 32, "text": "中文", "foreground": True}, **kwargs)
        return self.worker._act(args, u._Job("act", args, 5))

    def bg_act(self, **kwargs):
        """纯消息投递模式（background=true）的操作入口：不激活窗口、不使用 SendInput。"""
        args = dict({"action": "type", "hwnd": 32, "text": "中文", "background": True}, **kwargs)
        return self.worker._act(args, u._Job("act", args, 5))

    def borrow_act(self, **kwargs):
        """默认「借用前台」模式的操作入口：真实输入 + 结束后归还原窗口与鼠标。"""
        args = dict({"action": "type", "hwnd": 32, "text": "中文"}, **kwargs)
        return self.worker._act(args, u._Job("act", args, 5))

    def test_default_mode_borrows_foreground_then_gives_it_back(self):
        result = self.borrow_act(action="click", x=5, y=6)
        self.assertEqual(result["foreground"], "borrowed")
        self.assertEqual(result["method"], "mouse")
        self.capture.assert_called_once()
        self.focus.assert_called()  # 借用时确实激活了目标窗口
        self.assertTrue(self.worker._return_foreground())  # 立刻归还
        self.giveback.assert_called_once_with({"hwnd": 99, "cursor": (7, 8), "target": 32})
        # 归还后状态清空，重复调用不再打扰前台
        self.assertFalse(self.worker._return_foreground())
        self.assertEqual(self.giveback.call_count, 1)

    def test_borrow_failure_still_returns_foreground(self):
        self.focus.side_effect = u.UiOpsError("conflict", "不可用", 409)
        with self.assertRaises(u.UiOpsError):
            self.borrow_act(action="click", x=5, y=6)
        self.giveback.assert_called_once()  # 失败也要归还前台

    def test_foreground_true_keeps_front(self):
        result = self.act(action="click", x=5, y=6)
        self.assertEqual(result["foreground"], "kept")
        self.capture.assert_not_called()
        self.assertFalse(self.worker._return_foreground())

    def test_invoke_runs_uia_pattern_without_borrowing_foreground(self):
        self.snapshot()
        inv = self.ctrl.GetPattern.return_value
        inv.Invoke.return_value = True
        result = self.borrow_act(action="invoke", ref="e1")
        self.assertEqual(result["foreground"], "uia")
        self.assertEqual(result["method"], "invoke_pattern")
        inv.Invoke.assert_called_once()
        self.focus.assert_not_called()
        self.capture.assert_not_called()
        self.giveback.assert_not_called()
        self.user.SetForegroundWindow.assert_not_called()
        self.user.SetCursorPos.assert_not_called()

    def test_set_value_uses_value_pattern_without_borrowing_foreground(self):
        self.snapshot()
        vp = self.ctrl.GetPattern.return_value
        vp.IsReadOnly = False
        vp.SetValue.return_value = True
        result = self.borrow_act(action="set_value", ref="e1", text="新值")
        self.assertEqual(result["foreground"], "uia")
        self.assertEqual(result["method"], "value_pattern")
        vp.SetValue.assert_called_once_with("新值")
        self.focus.assert_not_called()
        self.capture.assert_not_called()
        self.giveback.assert_not_called()

    def test_readonly_set_value_refuses_without_activating(self):
        self.snapshot()
        vp = self.ctrl.GetPattern.return_value
        vp.IsReadOnly = True
        with self.assertRaises(u.UiOpsError) as ctx:
            self.borrow_act(action="set_value", ref="e1", text="新值")
        self.assertIn("只读", str(ctx.exception))
        self.capture.assert_not_called()
        self.focus.assert_not_called()
        vp.SetValue.assert_not_called()

    def test_set_value_without_pattern_borrows_and_clicks(self):
        self.snapshot()
        # GetPattern 返回 None 时才回退到点击输入
        self.ctrl.GetPattern.side_effect = [None, None]
        with mock.patch.object(u, "_send_key_combo") as combo, mock.patch.object(u, "_type_unicode") as typed:
            result = self.borrow_act(action="set_value", ref="e1", text="新值")
        self.assertEqual(result["foreground"], "borrowed")
        self.assertEqual(result["method"], "click_type")
        self.capture.assert_called_once()
        self.focus.assert_called()
        combo.assert_called_once_with("Ctrl+A")
        typed.assert_called_once()

    def test_default_background_click_never_steals_foreground(self):
        result = self.bg_act(action="click", x=5, y=6)
        self.assertEqual(result["method"], "bg_message_click")
        self.prepare.assert_called()
        self.focus.assert_not_called()
        self.user.PostMessageW.assert_any_call(32, u.WM_LBUTTONDOWN, 0x0001, (10 << 16) | 10)
        self.user.PostMessageW.assert_any_call(32, u.WM_LBUTTONUP, 0, (10 << 16) | 10)
        self.user.SetForegroundWindow.assert_not_called()
        self.user.SendInput.assert_not_called()
        self.user.mouse_event.assert_not_called()
        self.user.SetCursorPos.assert_not_called()

    def test_default_background_type_and_key_post_messages(self):
        result = self.bg_act()
        self.assertEqual(result["method"], "bg_message_type")
        self.user.PostMessageW.assert_any_call(32, u.WM_CHAR, ord("中"), 1)
        self.user.SendInput.assert_not_called()
        key = self.bg_act(action="key", key="Enter")
        self.assertEqual(key["method"], "bg_message_key")
        self.user.PostMessageW.assert_any_call(32, u.WM_KEYDOWN, 0x0D, mock.ANY)

    def test_background_scroll_uses_wheel_message(self):
        result = self.bg_act(action="scroll", direction="down", amount=2)
        self.assertEqual(result["method"], "bg_message_wheel")
        self.user.PostMessageW.assert_any_call(32, u.WM_MOUSEWHEEL, mock.ANY, mock.ANY)
        self.user.mouse_event.assert_not_called()

    def test_minimized_window_refuses_background_action(self):
        with mock.patch.object(u, "_window_meta", return_value=dict(INFO, minimized=True)):
            with self.assertRaises(u.UiOpsError) as ctx:
                _PREPARE(32)
        self.assertEqual(ctx.exception.status, 409)
        self.user.SetForegroundWindow.assert_not_called()
        self.focus.assert_not_called()

    def test_password_document_never_probes_values_or_descendants(self):
        self.ctrl.ControlTypeName = "DocumentControl"
        self.ctrl.IsPassword = True
        for interactive in (True, False):
            element = self.snapshot(interactive_only=interactive)["elements"][0]
            self.assertIsNone(element["value"])
            self.assertEqual(element["name"], "")
        self.ctrl.GetPattern.assert_not_called()
        self.ctrl.GetLegacyIAccessiblePattern.assert_not_called()
        self.ctrl.GetChildren.assert_not_called()

    def test_unknown_password_state_masks_value(self):
        type(self.ctrl).IsPassword = mock.PropertyMock(side_effect=OSError)
        self.assertIsNone(self.snapshot()["elements"][0]["value"])
        self.ctrl.GetPattern.assert_not_called()

    def test_wide_tree_keeps_descendants_and_honors_limit(self):
        container = mock.Mock(ControlTypeName="GroupControl", IsOffscreen=False, IsPassword=False,
                              BoundingRectangle=self.ctrl.BoundingRectangle)
        container.GetChildren.return_value = [self.ctrl]
        self.root.GetChildren.return_value = [container] * 81
        snap = self.snapshot(max_elements=2)
        self.assertEqual([e["role"] for e in snap["elements"]], ["Edit", "Edit"])
        self.assertEqual(snap["stop_reason"], "max_elements")

    def test_ref_eviction_and_pid_reuse(self):
        snap_id = self.snapshot()["snapshot_id"]
        args = dict(snapshot_id=snap_id, ref="e1")
        with self.assertRaises(u.UiOpsError) as err:
            self.worker._resolve_ref(32, 78, args)
        self.assertEqual(err.exception.code, "stale_ref")
        for _ in range(8):
            self.snapshot()
        self.assertEqual(len(self.worker.snapshots), 8)
        with self.assertRaises(u.UiOpsError):
            self.act(**args)
        self.focus.assert_not_called()

    def test_failed_or_readonly_replace_does_not_inject(self):
        self.snapshot()
        vp = self.ctrl.GetPattern.return_value
        vp.SetValue.return_value = False
        for vp.IsReadOnly in (True, False):
            with self.assertRaises(u.UiOpsError):
                self.act(ref="e1", replace=True)
        vp.SetValue.assert_called_once_with("中文")
        self.user.SendInput.assert_not_called()

    def test_empty_replace_fallback_deletes_selection(self):
        with mock.patch.object(u, "_press_vk") as press, mock.patch.object(u, "_send_key_combo") as combo:
            args = dict(action="type", text="", replace=True, hwnd=32, foreground=True)
            self.worker._act(args, u._Job("act", args, 5))
            combo.assert_called_once_with("Ctrl+A")
            press.assert_called_once_with(0x2E)

    def test_failed_focus_and_mid_text_focus_loss(self):
        self.focus.return_value = dict(INFO, active=False)
        with self.assertRaises(u.UiOpsError):
            self.act()
        self.user.SendInput.assert_not_called()
        self.focus.return_value = INFO
        self.user.GetForegroundWindow.side_effect = [32, 32, 32, 99]
        self.user.SendInput.return_value = 1
        with self.assertRaises(u.UiOpsError):
            self.act()
        self.assertEqual(self.user.SendInput.call_count, 2)  # 仅首字的按下和释放

    def test_reused_handle_and_partial_coords_rejected_before_focus(self):
        for args in ({"_expected_pid": 90}, {"x": 3}, {"y": 2}, {"x": "inf", "y": 2}):
            with self.assertRaises(u.UiOpsError):
                self.act(**args)
        self.focus.assert_not_called()

    def test_sendinput_failure_and_drag_release(self):
        self.user.SendInput.return_value = 0
        with self.assertRaises(u.UiOpsError):
            self.act()
        with self.assertRaises(u.UiOpsError):
            u._drag_mouse(1, 2, 3, 4, mock.Mock(side_effect=[None, u.UiOpsError("conflict", "中止")]))
        self.assertEqual([c.args[0] for c in self.user.mouse_event.call_args_list],
                         [u.MOUSEEVENTF_LEFTDOWN, u.MOUSEEVENTF_LEFTUP])

    def test_key_validation_and_modifier_cleanup(self):
        for key in ("A+Enter", "Ctrl+Ctrl+V", "Ctrl++S", "ß"):
            args = dict(action="key", key=key, hwnd=32)
            with self.assertRaises(u.UiOpsError):
                self.worker._act(args, u._Job("act", args, 5))
        self.focus.assert_not_called()
        with mock.patch.object(u, "_send_key_vk", side_effect=[None, None, OSError, None, None]) as send:
            with self.assertRaises(OSError):
                u._send_key_combo("Ctrl+Shift+S")
        self.assertEqual(send.call_args_list[-2:], [mock.call(0x10, False), mock.call(0x11, False)])

    def test_post_action_closed_window_does_not_report_action_failure(self):
        args = dict(action="click", x=1, y=2, hwnd=32, with_snapshot=True, foreground=True)
        with mock.patch.object(self.worker, "_snapshot", side_effect=u.UiOpsError("not_found", "窗口已关闭")):
            result = self.worker._act(args, u._Job("act", args, 5))
        self.assertEqual(result["method"], "mouse")
        self.assertEqual(result["snapshot_error"]["code"], "not_found")

    def test_pointer_occluded(self):
        def position(point):
            point._obj.x = point._obj.y = 20
            return True
        self.user.GetCursorPos.side_effect = position
        self.user.GetAncestor.return_value = 98
        with self.assertRaises(u.UiOpsError):
            u._check_pointer(32, 20, 20)

    def test_gdi_partial_failure_closes_both_dcs(self):
        gdi = mock.Mock()
        self.user.GetWindowDC.return_value = 11
        gdi.CreateCompatibleDC.return_value = 12
        gdi.CreateCompatibleBitmap.return_value = 0
        with mock.patch.object(u.ctypes, "windll", SimpleNamespace(gdi32=gdi), create=True), \
                mock.patch.object(u, "_window_meta", return_value=dict(INFO, active=False)), \
                mock.patch("PIL.ImageGrab.grab") as grab:
            with self.assertRaises(u.UiOpsError):
                u._capture_window_image(32, INFO, 200)
            grab.assert_not_called()
        self.user.ReleaseDC.assert_called_once_with(32, 11)
        gdi.DeleteDC.assert_called_once_with(12)
        gdi.DeleteObject.assert_not_called()

    def test_secure_windows(self):
        for target in ({"exe": "Consent.EXE"}, {"exe": "CredentialUIBroker.exe"}, {"exe": "LogonUI.exe"},
                       {"exe": "lockapp.exe"}, {"title": "用户帐户控制"}, {"title": "User Account Control"}):
            with self.assertRaises(u.UiOpsError) as ctx:
                u._check_not_secure(target)
            self.assertEqual(ctx.exception.status, 403)

    def test_expired_job_skipped_and_initializer_released_on_worker(self):
        tid = []
        auto = mock.Mock()
        auto.UIAutomationInitializerInThread.return_value.Uninitialize.side_effect = lambda: tid.append(threading.get_ident())
        expired = u._Job("act", {}, -1)
        self.worker._queue.put(expired)
        with mock.patch.dict(sys.modules, uiautomation=auto), mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(u, "_set_dpi_awareness"), mock.patch.object(self.worker, "_act") as act:
            try:
                self.worker.ensure_started()
                self.assertTrue(expired.done.wait(2))
                self.assertEqual(expired.error.code, "timeout")
                act.assert_not_called()
            finally:
                self.worker.stop(2)
            self.assertEqual(tid, [self.worker._thread.ident])
            self.assertFalse(self.worker._thread.is_alive())
            with self.assertRaises(u.UiOpsError):
                self.worker.submit("act", {})


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.json"
        self.engine = Engine(self.path, demo=True)
        self.bridge = BridgeService(self.engine)
        node = self.engine.canvas_items()[0]
        self.slot = node["slot_id"]
        self.pid = self.engine.launch_slot(self.slot)["pid"]
        self.info = dict(INFO, pid=self.pid, title="不应写入审计")
        self.resolve = self.enterContext(mock.patch.object(u, "resolve_target", return_value=self.info))
        self.send = self.enterContext(mock.patch.object(u, "act", return_value={"method": "keyboard"}))

    def test_packaging_includes_automation_dependencies(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("BuddyDock", "BuddyDockBridge"):
            spec = (root / "packaging" / (name + ".spec")).read_text(encoding="utf-8")
            self.assertLess(spec.index('GetModule("UIAutomationCore.dll")'), spec.index("a = Analysis("))
            for entry in ("uiautomation/bin", "comtypes.gen.UIAutomationClient", "comtypes.gen.stdole",
                          "PIL.ImageGrab", "PIL.Image", "win"):
                self.assertIn(f'"{entry}"', spec)

    def test_tool_counts_and_identity(self):
        self.assertEqual(len(TOOL_NAMES), 19)
        self.assertEqual(len(set(CANVAS_SLOT_TOOLS)), 12)
        self.assertTrue(set(CANVAS_SLOT_TOOLS) <= TOOL_NAMES)
        actions = next(t for t in self.bridge.list_tools() if t["name"] == ACT)["inputSchema"]["properties"]
        self.assertEqual(actions["action"]["enum"], list(u.ACTIONS))
        self.assertEqual(friendly_name(Path("WorkBuddy"), "ChatGPT.exe"), "Codex")
        self.assertEqual(detect_app_id("Codex", "WorkBuddy-app.exe"), "workbuddy")

    def test_all_target_forms_and_strict_boolean(self):
        data = self.engine.snapshot()
        data["canvas"]["nodes"][0]["ai_control"] = "false"
        self.path.write_text(json.dumps(data), encoding="utf-8")
        for target in ({"pid": self.pid}, {"hwnd": 32}, {"keyword": "测试"}, {"slot_id": self.slot}):
            with self.assertRaises(BridgeError) as err:
                self.bridge.call_tool(ACT, dict(action="key", key="Enter", **target))
            self.assertEqual(err.exception.status, 403)
        self.send.assert_not_called()
        self.assertFalse(Engine(self.path, demo=True).canvas_items()[0]["ai_control"])

    def test_revoke_during_resolution_and_after_enqueue(self):
        def revoke(**kwargs):
            self.engine.disable_all_ai_control()
            return self.info
        self.engine.set_canvas_control(slot_id=self.slot, enabled=True)
        self.resolve.side_effect = revoke
        args = dict(action="key", key="Enter", slot_id=self.slot)
        with self.assertRaises(BridgeError):
            self.bridge.call_tool(ACT, args)
        self.send.assert_not_called()
        self.resolve.side_effect = None
        self.engine.set_canvas_control(slot_id=self.slot, enabled=True)
        def dequeue(**kwargs):
            revoke()
            kwargs["_authorize"]()
        self.send.side_effect = dequeue
        with self.assertRaises(BridgeError) as err:
            self.bridge.call_tool(ACT, args)
        self.assertEqual(err.exception.status, 403)

    def test_stale_writer_cannot_restore_revoked_grant(self):
        node = self.engine.set_canvas_control(slot_id=self.slot, enabled=True)
        stale = Engine(self.path, demo=True)
        self.engine.disable_all_ai_control()
        stale.move_canvas_node(node["id"], 0.45, 0.5)
        self.assertFalse(Engine(self.path, demo=True).canvas_items()[0]["ai_control"])

    def test_emergency_stop_save_failure_is_visible_and_retryable(self):
        self.engine.set_canvas_control(slot_id=self.slot, enabled=True)
        before = self.engine.snapshot()
        with mock.patch("core.store.os.replace", side_effect=PermissionError):
            with self.assertRaises(EngineError):
                self.engine.disable_all_ai_control()
        self.assertEqual(self.engine.snapshot(), before)
        self.assertEqual(self.engine.disable_all_ai_control(), 1)
        self.assertFalse(Engine(self.path, demo=True).canvas_items()[0]["ai_control"])

    def test_save_failure_leaves_other_writers_temp_files_intact(self):
        original = self.path.read_bytes()
        other = self.path.with_suffix(".json.tmp")
        other.write_bytes(b"another writer")
        with mock.patch("core.store.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.engine.store.save()
        self.assertEqual(other.read_bytes(), b"another writer")
        self.assertEqual(original, self.path.read_bytes())
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [other])

    def test_invalid_state_and_changed_pid_fail_closed(self):
        self.engine.set_canvas_control(slot_id=self.slot, enabled=True)
        self.resolve.return_value = INFO
        with self.assertRaises(BridgeError):
            self.bridge.call_tool(ACT, dict(action="click", slot_id=self.slot, x=1, y=2))
        self.resolve.return_value = self.info
        self.path.write_text("{", encoding="utf-8")
        with self.assertRaises(BridgeError):
            self.bridge.call_tool(ACT, dict(action="click", hwnd=32, x=1, y=2))
        self.send.assert_not_called()

    def test_audit_redaction_on_all_paths(self):
        self.engine.set_canvas_control(slot_id=self.slot, enabled=True)
        secret = self.info["title"]
        args = dict(action="type", hwnd=32, text=secret, key=secret, ref=secret, x=secret, direction=secret)
        self.bridge.call_tool(ACT, args)
        for exc in (u.UiOpsError("ui_error", secret), RuntimeError(secret)):
            self.send.side_effect = exc
            with self.assertRaises(BridgeError):
                self.bridge.call_tool(ACT, args)
        with self.assertRaises(BridgeError):
            BridgeService(self.engine, read_only=True).call_tool(ACT, args)
        raw = u.audit_log_path(self.path).read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertEqual([json.loads(s)["status"] for s in raw.splitlines()], ["ok", "error", "error", "denied"])

    def test_mcp_notification_does_not_mutate_and_nested_image(self):
        msg = dict(jsonrpc="2.0", method="tools/call", params=dict(name=ACT, arguments=dict(action="wait")))
        self.assertIsNone(handle_mcp_message(self.bridge, msg))
        self.send.assert_not_called()
        self.send.return_value = {"method": "sleep", "snapshot": {"screenshot": {"base64": "Zg=="}}}
        result = handle_mcp_message(self.bridge, dict(msg, id=5))["result"]
        self.assertEqual(result["content"][1]["data"], "Zg==")
        self.assertNotIn("Zg==", json.dumps(result["structuredContent"]))
        self.assertIn("base64", self.send.return_value["snapshot"]["screenshot"])
        self.resolve.assert_not_called()

    def cli(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = agent_bridge.main(["--state", str(self.path), *argv])
        return rc, json.loads(buf.getvalue())

    def test_readonly_startup_does_not_recover_or_rename(self):
        for raw in ('{"slots":[{"id":"x","status":"starting"}]}', '{'):
            self.path.write_text(raw, encoding="utf-8")
            self.assertEqual(self.cli("--read-only", "slots")[0], 0)
            self.assertEqual(self.path.read_text(encoding="utf-8"), raw)
            self.assertFalse(self.path.with_suffix(".corrupt.json").exists())

    def test_cli_pre_snapshot_bound_and_readonly_skips_it(self):
        self.engine.set_canvas_control(slot_id=self.slot, enabled=True)
        args = ("ui", "act", "click", "--hwnd", "32", "--ref", "e1", "--all-controls", "--max-depth", "7")
        with mock.patch.object(u, "snapshot", return_value={"snapshot_id": "snap-test"}) as snap:
            self.assertEqual(self.cli("--read-only", *args)[0], 1)
            snap.assert_not_called()
            self.assertEqual(self.cli(*args)[0], 0)
            self.assertEqual(self.send.call_args.kwargs["snapshot_id"], "snap-test")
            self.assertFalse(snap.call_args.kwargs["interactive_only"])
            self.assertEqual(snap.call_args.kwargs["max_depth"], 7)
            snap.side_effect = u.UiOpsError("stale_ref", "测试")
            self.assertEqual(self.cli(*args)[1]["error"]["code"], "stale_ref")
            self.send.assert_called_once()


class SlotWindowFallbackTests(unittest.TestCase):
    """L2 槽位 PID 失效后按安装目录定位窗口的边界测试。"""

    ROOT = r"C:\ProgramData\BuddyDock\slots\c5d19136\app"

    def test_path_helpers_ignore_case_and_boundaries(self):
        from core.winwindows import norm_win_path, path_within

        self.assertTrue(path_within(self.ROOT + r"\versions\5.13.2\WorkBuddy-app.exe", self.ROOT))
        self.assertTrue(path_within("c:/programdata/buddydock/slots/c5d19136/app/app.exe", self.ROOT + "\\"))
        self.assertFalse(path_within(r"C:\ProgramData\BuddyDock\slots\c5d191362\app\app.exe", self.ROOT))
        self.assertFalse(path_within(r"C:\Program Files\WorkBuddy\WorkBuddy-app.exe", self.ROOT))
        self.assertFalse(path_within("", self.ROOT))
        self.assertEqual(norm_win_path(self.ROOT + "\\"), self.ROOT.lower())

    def test_stale_pid_resolves_window_under_slot_root(self):
        win = {"hwnd": 11, "pid": 9001, "title": "WorkBuddy",
               "exe": self.ROOT + r"\versions\5.13.2\WorkBuddy-app.exe"}
        meta = {"hwnd": 11, "pid": 9001, "title": "WorkBuddy", "exe": win["exe"],
                "minimized": False, "rect": {"width": 800, "height": 600}}
        with mock.patch.object(u, "find_slot_windows", return_value=[win]) as find, \
                mock.patch.object(u, "list_windows") as list_w, \
                mock.patch.object(u, "_window_meta", return_value=meta):
            info = u._resolve_window(pid=70440, slot_root=self.ROOT)
        find.assert_called_once_with(self.ROOT)
        list_w.assert_not_called()
        self.assertEqual((info["hwnd"], info["pid"]), (11, 9001))

    def test_slot_root_without_window_does_not_fall_back_to_stale_pid(self):
        other = {"hwnd": 12, "pid": 70440, "title": "其他", "exe": r"C:\Program Files\Other\app.exe"}
        with mock.patch.object(u, "find_slot_windows", return_value=[]), \
                mock.patch.object(u, "list_windows", return_value=[other]):
            with self.assertRaises(u.UiOpsError) as ctx:
                u._resolve_window(pid=70440, slot_root=self.ROOT)
        self.assertEqual(ctx.exception.code, "not_found")

    def test_pid_only_path_keeps_existing_behaviour(self):
        win = {"hwnd": 12, "pid": 70440, "title": "其他", "exe": r"C:\Program Files\Other\app.exe"}
        meta = {"hwnd": 12, "pid": 70440, "title": "其他", "exe": win["exe"],
                "minimized": False, "rect": {"width": 300, "height": 200}}
        with mock.patch.object(u, "find_slot_windows") as find, \
                mock.patch.object(u, "list_windows", return_value=[win]), \
                mock.patch.object(u, "_window_meta", return_value=meta):
            info = u._resolve_window(pid=70440)
        find.assert_not_called()
        self.assertEqual(info["hwnd"], 12)
