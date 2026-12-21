"""隐藏桌面代理协议与客户端测试（不触碰真实隐藏桌面）。"""

from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import hidden_agent, hidden_desktop  # noqa: E402


class _FakeUiError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 404):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class HiddenAgentProtocolTests(unittest.TestCase):
    def setUp(self):
        self.token = "token-123"
        self.meta = {
            "slot_id": "slot1",
            "desktop": "BdAgentDesk-slot1",
            "agent_pid": 100,
            "app_pid": 200,
            "exe": r"C:\slot\app.exe",
            "workdir": r"C:\slot",
            "started_at": "2026-12-18T22:00:00+08:00",
            "port": 5555,
            "token": self.token,
        }

    def _req(self, op, args=None, token=None):
        return {"token": self.token if token is None else token, "id": 1, "op": op, "args": args or {}}

    def test_rejects_bad_token(self):
        res = hidden_agent.dispatch_request(self._req("ping", token="wrong"), self.token, self.meta)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "unauthorized")
        self.assertEqual(res["error"]["status"], 403)

    def test_ping_hides_token(self):
        res = hidden_agent.dispatch_request(self._req("ping"), self.token, self.meta)
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["app_pid"], 200)
        self.assertNotIn("token", res["result"])

    def test_unknown_op(self):
        res = hidden_agent.dispatch_request(self._req("bogus"), self.token, self.meta)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "unknown_op")

    def test_list_windows_dispatch(self):
        wins = [{"hwnd": 11, "pid": 200, "title": "隐藏窗口", "exe": r"C:\slot\app.exe"}]
        with mock.patch("core.winwindows.list_windows", return_value=wins) as lw:
            res = hidden_agent.dispatch_request(self._req("list_windows", {"keyword": "隐藏", "limit": 10}), self.token, self.meta)
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["count"], 1)
        self.assertEqual(res["result"]["windows"][0]["hwnd"], 11)
        lw.assert_called_once_with("隐藏", limit=10)

    def test_ui_ops_dispatch(self):
        with mock.patch("core.uiops.resolve_target", return_value={"hwnd": 11, "pid": 200, "exe": r"C:\slot\app.exe"}) as rt:
            res = hidden_agent.dispatch_request(self._req("resolve", {"pid": 200, "slot_root": r"C:\slot"}), self.token, self.meta)
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["hwnd"], 11)
        rt.assert_called_once_with(pid=200, slot_root=r"C:\slot")

        with mock.patch("core.uiops.snapshot", return_value={"window": {"hwnd": 11}, "elements": []}) as snap:
            res = hidden_agent.dispatch_request(self._req("snapshot", {"hwnd": 11, "_expected_pid": 200}), self.token, self.meta)
        self.assertTrue(res["ok"])
        self.assertIn("elements", res["result"])
        snap.assert_called_once_with(hwnd=11, _expected_pid=200)

        with mock.patch("core.uiops.act", return_value={"ok": True, "method": "uia"}) as act:
            res = hidden_agent.dispatch_request(self._req("act", {"hwnd": 11, "action": "invoke", "ref": "e1"}), self.token, self.meta)
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["method"], "uia")
        act.assert_called_once_with(hwnd=11, action="invoke", ref="e1")

    def test_ui_error_mapping(self):
        with mock.patch("core.uiops.resolve_target", side_effect=_FakeUiError("not_found", "窗口不存在", 404)):
            res = hidden_agent.dispatch_request(self._req("resolve", {"hwnd": 11}), self.token, self.meta)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], {"code": "not_found", "message": "窗口不存在", "status": 404})

    def test_invalid_request_shape(self):
        res = hidden_agent.dispatch_request(["not", "dict"], self.token, self.meta)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "invalid_request")

    def test_clean_env_buffer_drops_pyinstaller_vars(self):
        with mock.patch.dict(os.environ, {"_PYI_ARCHIVE_FILE": "x", "_MEIPASS2": "y", "BD_TEST_ENV": "1"}):
            buf = hidden_agent._clean_env_buffer()
        text = "".join(buf)
        self.assertNotIn("_PYI_ARCHIVE_FILE", text)
        self.assertNotIn("_MEIPASS2", text)
        self.assertIn("BD_TEST_ENV=1", text)

    def test_worker_command_line_includes_app_args(self):
        import argparse

        args = argparse.Namespace(
            slot="win-1",
            exe=r"C:\Apps\Demo.exe",
            workdir=r"C:\Apps",
            info=r"C:\Temp\hidden.json",
            desktop="BdAgentDesk-win-1",
            app_args='["--profile", "a b"]',
        )
        line = hidden_agent._worker_command_line(args)
        self.assertIn("--app-args", line)
        self.assertIn("a b", line)

    def test_host_hidden_split_command_line(self):
        from core import host_hidden

        if os.name != "nt":
            self.skipTest("Windows only")
        parts = host_hidden.split_command_line('"C:\\Program Files\\Demo\\demo.exe" --profile "A B" --flag')
        self.assertEqual(parts, [r"C:\Program Files\Demo\demo.exe", "--profile", "A B", "--flag"])


class HiddenDesktopClientTests(unittest.TestCase):
    def _start_server(self, token="tok-abc"):
        server = hidden_agent.HiddenAgentServer(("127.0.0.1", 0), hidden_agent._AgentRequestHandler)
        server.token = token
        server.meta = {"slot_id": "s", "agent_pid": 1, "app_pid": 2, "desktop": "BdAgentDesk-s", "exe": "app.exe", "workdir": "w", "started_at": "t", "port": server.server_address[1], "token": token}
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        endpoint = {"host": "127.0.0.1", "port": int(server.server_address[1]), "token": token}
        return server, thread, endpoint

    def _stop_server(self, server, thread):
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    def test_roundtrip_and_errors(self):
        server, thread, endpoint = self._start_server()
        try:
            res = hidden_desktop.call(endpoint, "ping")
            self.assertEqual(res["app_pid"], 2)
            with self.assertRaises(hidden_desktop.HiddenDesktopError) as ctx:
                hidden_desktop.call({**endpoint, "token": "bad"}, "ping")
            self.assertEqual(ctx.exception.code, "unauthorized")
            self.assertEqual(ctx.exception.status, 403)
        finally:
            self._stop_server(server, thread)
        with self.assertRaises(hidden_desktop.HiddenDesktopError) as ctx:
            hidden_desktop.call(endpoint, "ping", timeout=1.0)
        self.assertEqual(ctx.exception.code, "unavailable")
        self.assertEqual(ctx.exception.status, 503)

    def test_slot_endpoint(self):
        slot = {"hidden": {"port": 1234, "token": "abc", "desktop": "D"}}
        self.assertEqual(hidden_desktop.slot_endpoint(slot), {"host": "127.0.0.1", "port": 1234, "token": "abc"})
        self.assertIsNone(hidden_desktop.slot_endpoint({}))
        self.assertIsNone(hidden_desktop.slot_endpoint({"hidden": {"port": 0, "token": "x"}}))
        self.assertIsNone(hidden_desktop.slot_endpoint(None))

    def test_list_windows_for_slots_decorates_and_filters(self):
        slots = [
            {"id": "a1", "label": "隐藏槽位", "status": "running", "hidden": {"port": 1111, "token": "t"}},
            {"id": "b2", "label": "未开启", "status": "running"},
            {"id": "c3", "label": "已停止", "status": "ready", "hidden": {"port": 2222, "token": "t"}},
        ]
        wins = [{"hwnd": 5, "pid": 6, "title": "WorkBuddy 隐藏页", "exe": r"C:\slot\WorkBuddy.exe"}]
        with mock.patch("core.hidden_desktop.call", return_value={"count": 1, "windows": wins}) as call:
            out = hidden_desktop.list_windows_for_slots(slots, keyword="WorkBuddy", limit=10)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["slot_id"], "a1")
        self.assertEqual(out[0]["slot_label"], "隐藏槽位")
        self.assertIs(out[0]["hidden_desktop"], True)
        with mock.patch("core.hidden_desktop.call", return_value={"count": 1, "windows": wins}):
            self.assertEqual(hidden_desktop.list_windows_for_slots(slots, keyword="不存在"), [])


if __name__ == "__main__":
    unittest.main()