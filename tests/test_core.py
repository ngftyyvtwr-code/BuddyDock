"""核心引擎、来源识别、提供者命令拼装的确定性单元测试（不修改真实系统）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import paths as app_paths  # noqa: E402
from core.apps import (  # noqa: E402
    APP_CODEX,
    APP_WORKBUDDY,
    detect_app_id,
    login_sources,
    user_data_dir,
)
from core.engine import Engine, EngineError  # noqa: E402
from core.inspector import SourceError, inspect_source  # noqa: E402
from core.models import APP_VERSION, ISOLATION_ROWS, TIER_L2, TIER_L3, TIER_META, matrix_stats  # noqa: E402
from core.providers.l2 import L2Provider  # noqa: E402
from core.providers.l3 import L3Error, VirtualBoxProvider  # noqa: E402
from core.store import Store, format_logs  # noqa: E402
from core import winops  # noqa: E402
from core.winops import WinOpsError, resolve_shortcut, run_elevated_powershell  # noqa: E402


class FakeL2:
    def __init__(self):
        self.calls = []
        self.hidden_flags = []
        self.restart_flags = []

    def provision(self, slot, source):
        self.calls.append(("provision", slot["l2"]["user"], source["exe"]))
        return {"ok": True}

    def launch(self, slot, hidden_desktop=False, force_restart=False):
        self.calls.append(("launch", slot["l2"]["user"]))
        self.hidden_flags.append(bool(hidden_desktop))
        self.restart_flags.append(bool(force_restart))
        res = {"ok": True, "pid": 4321}
        if hidden_desktop:
            res["hidden"] = {
                "desktop": f"BdAgentDesk-{slot['id']}",
                "port": 12345,
                "token": "hidden-token",
                "agentPid": 4320,
                "appPid": 4321,
                "infoFile": "hidden-agent.json",
                "exe": "app.exe",
                "workDir": "work",
            }
        return res

    def stop(self, slot):
        self.calls.append(("stop", slot["l2"]["user"]))
        return {"ok": True}

    def remove(self, slot, purge_profile=True):
        self.calls.append(("remove", slot["l2"]["user"], purge_profile))
        return {"ok": True}


class FakeVBoxRunner:
    def __init__(self, fail_on=None):
        self.calls = []
        self.fail_on = fail_on or set()
        self.vms = ["Win11-WorkBuddy-Base", "Other-VM"]

    def __call__(self, args):
        self.calls.append(list(args))
        cmd = args[0] if args else ""
        if cmd in self.fail_on:
            return 1, "", f"simulated {cmd} failure"
        if cmd == "--version":
            return 0, "7.2.4r170995\n", ""
        if cmd == "showvminfo":
            stopped = any(c[0] == "controlvm" and c[1] == args[1] for c in self.calls)
            return 0, ('VMState="poweroff"' if stopped else 'VMState="running"'), ""
        if cmd == "list":
            out = "\n".join(f'"{n}" {{11111111-2222-3333-4444-{i:012d}}}' for i, n in enumerate(self.vms))
            return 0, out + "\n", ""
        return 0, "", ""


def make_app_source(base: Path) -> Path:
    root = base / "WorkBuddy"
    root.mkdir(parents=True, exist_ok=True)
    (root / "WorkBuddy.exe").write_bytes(b"MZ")
    (root / "resources").mkdir(exist_ok=True)
    (root / "resources" / "app.asar").write_bytes(b"fake")
    return root


class SourceInspectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = make_app_source(self.base)

    def tearDown(self):
        self.tmp.cleanup()

    def test_directory_detection(self):
        info = inspect_source(self.root)
        self.assertEqual(info["name"], "WorkBuddy")
        self.assertEqual(info["exe"], "WorkBuddy.exe")
        self.assertEqual(info["kind"], "directory")
        self.assertEqual(Path(info["root"]), self.root.resolve())

    def test_program_detection(self):
        info = inspect_source(self.root / "WorkBuddy.exe")
        self.assertEqual(info["kind"], "program")
        self.assertEqual(info["name"], "WorkBuddy")

    def test_shortcut_injected_target(self):
        fake_lnk = self.base / "fake.lnk"
        fake_lnk.write_bytes(b"")
        info = inspect_source(fake_lnk, resolve_lnk=lambda p: str(self.root / "WorkBuddy.exe"))
        self.assertEqual(info["kind"], "shortcut")
        self.assertEqual(info["exe"], "WorkBuddy.exe")

    def test_real_shortcut_roundtrip(self):
        lnk = self.base / "WorkBuddy 快捷方式.lnk"
        env = os.environ.copy()
        env["BD_TEST_LNK"] = str(lnk)
        env["BD_TEST_TARGET"] = str(self.root / "WorkBuddy.exe")
        cmd = (
            "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:BD_TEST_LNK);"
            "$s.TargetPath=$env:BD_TEST_TARGET; $s.Save()"
        )
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
                capture_output=True,
                env=env,
                timeout=25,
            )
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"PowerShell 不可用：{exc}")
        if proc.returncode != 0 or not lnk.exists():
            self.skipTest("当前环境无法创建快捷方式测试样本")
        try:
            target = resolve_shortcut(lnk)
            info = inspect_source(lnk)
        except Exception as exc:  # noqa: BLE001
            self.fail(f"快捷方式解析失败：{exc}")
        self.assertEqual(Path(target).resolve(), (self.root / "WorkBuddy.exe").resolve())
        self.assertEqual(info["kind"], "shortcut")

    def test_missing_path_and_bad_dir(self):
        with self.assertRaises(SourceError):
            inspect_source(self.base / "not-exist")
        empty = self.base / "Empty"
        empty.mkdir()
        with self.assertRaises(SourceError):
            inspect_source(empty)

    def test_installer_without_installed_product(self):
        setup = self.base / "ZzzNoSuchApp-Setup.exe"
        setup.write_bytes(b"MZ")
        with self.assertRaises(SourceError) as ctx:
            inspect_source(setup)
        self.assertIn("安装包", str(ctx.exception))

    def test_rejects_reserved_root_name(self):
        fake = self.base / "Windows"
        fake.mkdir()
        (fake / "WorkBuddy.exe").write_bytes(b"MZ")
        with self.assertRaises(SourceError):
            inspect_source(fake)


class MatrixTests(unittest.TestCase):
    def test_matrix_stats(self):
        stats = matrix_stats()
        self.assertEqual(stats["total"], 8)
        self.assertEqual(stats["l2"], 5)
        self.assertEqual(stats["l3"], 8)
        self.assertEqual(len(ISOLATION_ROWS), 8)


class StoreTests(unittest.TestCase):
    def test_corrupt_state_recovered(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text("{broken", encoding="utf-8")
            store = Store(path)
            self.assertEqual(store.data["slots"], [])
            self.assertTrue((Path(td) / "state.corrupt.json").exists())

    def test_atomic_save_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            store = Store(path, demo=True)
            store.data["slots"].append({"id": "abc", "label": "测试"})
            store.save()
            loaded = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["slots"][0]["label"], "测试")


class DemoEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_seeded_dashboard_flow(self):
        engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=True)
        snap = engine.snapshot()
        self.assertEqual(len(snap["slots"]), 2)
        self.assertEqual([s["tier"] for s in snap["slots"]], ["L2", "L3"])
        self.assertTrue(all(s["status"] == "ready" for s in snap["slots"]))
        self.assertTrue(all(s["isolation_id"].startswith("BD-") for s in snap["slots"]))
        self.assertNotEqual(snap["slots"][0]["l2"]["install_dir"], snap["slots"][1]["l3"]["vm_dir"])
        launched = engine.launch_slot(snap["slots"][0]["id"])
        self.assertEqual(launched["status"], "running")
        self.assertIsNotNone(launched["pid"])
        stopped = engine.stop_slot(snap["slots"][0]["id"])
        self.assertEqual(stopped["status"], "ready")
        self.assertIsNone(stopped["pid"])
        with self.assertRaises(EngineError):
            engine.stop_slot(snap["slots"][0]["id"])

    def test_create_prepare_remove_cycle(self):
        engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        engine.register_template("Win11-Base", "测试模板")
        source = {"name": "WorkBuddy", "root": r"C:\Program Files\WorkBuddy", "exe": "WorkBuddy.exe", "kind": "directory", "raw_path": "x"}
        ids = engine.create_slots(source, [{"label": "主账号", "tier": "L2"}, {"label": "副账号", "tier": "L3"}])
        self.assertEqual(len(ids), 2)
        snap = engine.snapshot()
        tiers = {s["id"]: s["tier"] for s in snap["slots"]}
        self.assertEqual(tiers[ids[0]], "L2")
        self.assertEqual(tiers[ids[1]], "L3")
        for sid in ids:
            slot = engine.prepare_slot(sid)
            self.assertEqual(slot["status"], "ready")
        engine.launch_slot(ids[1])
        self.assertEqual(engine.snapshot()["slots"][1]["status"], "running")
        removed = engine.remove_slot(ids[0])
        self.assertEqual(removed["id"], ids[0])
        self.assertEqual(len(engine.snapshot()["slots"]), 1)
        self.assertTrue(any("演示 · " in l["message"] for l in engine.snapshot()["logs"]))

    def test_l3_needs_template_then_ready(self):
        engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        source = {"name": "WorkBuddy", "root": r"C:\Program Files\WorkBuddy", "exe": "WorkBuddy.exe", "kind": "directory", "raw_path": "x"}
        ids = engine.create_slots(source, [{"tier": "L3"}, {"tier": "L3"}])
        snap = engine.snapshot()
        self.assertTrue(all(s["status"] == "needs_setup" for s in snap["slots"]))
        with self.assertRaises(EngineError):
            engine.launch_slot(ids[0])
        with self.assertRaises(EngineError):
            engine.prepare_slot(ids[0])
        engine.register_template("Win11-Base", "测试模板")
        # 新槽位自动选用默认模板；旧槽位保持待配置，需要显式重新准备（演示模式直接可用）
        slot = engine.prepare_slot(ids[0])
        self.assertEqual(slot["status"], "ready")
        engine.launch_slot(ids[0])
        self.assertEqual(engine.snapshot()["slots"][0]["status"], "running")

    def test_validation_and_persistence(self):
        engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        source = {"name": "WorkBuddy", "root": r"C:\Program Files\WorkBuddy", "exe": "WorkBuddy.exe", "kind": "directory", "raw_path": "x"}
        with self.assertRaises(EngineError):
            engine.create_slots(source, [{"tier": "L9"}])
        with self.assertRaises(EngineError):
            engine.create_slots(source, [{"tier": "L2"}] * 7)
        ids = engine.create_slots(source, [{"label": "A", "tier": "L2"}])
        engine2 = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        self.assertEqual(engine2.snapshot()["slots"][0]["id"], ids[0])
        self.assertEqual(engine2.snapshot()["settings"]["next_user_seq"], 2)

    def test_reset_demo(self):
        engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=True)
        engine.remove_slot(engine.snapshot()["slots"][0]["id"])
        self.assertEqual(len(engine.snapshot()["slots"]), 1)
        engine.reset_demo()
        self.assertEqual(len(engine.snapshot()["slots"]), 2)


class CanvasEngineTests(unittest.TestCase):
    """协作画布与自动 MCP 绑定：加入/重复加入/移动/移出、槽位联动与旧状态迁移。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.source = {
            "name": "WorkBuddy",
            "root": r"C:\Program Files\WorkBuddy",
            "exe": "WorkBuddy.exe",
            "kind": "directory",
            "raw_path": "x",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _engine_with_slots(self):
        engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        ids = engine.create_slots(self.source, [{"label": "账号A", "tier": "L2"}, {"label": "账号B", "tier": "L3"}])
        engine.register_template("Win11-Base", "测试模板")
        for sid in ids:
            engine.prepare_slot(sid)
        return engine, ids

    def test_seeded_demo_canvas_nodes_have_mcp_bindings(self):
        engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=True)
        snap = engine.snapshot()
        nodes = snap["canvas"]["nodes"]
        self.assertEqual(len(nodes), 2)
        self.assertEqual({n["slot_id"] for n in nodes}, {s["id"] for s in snap["slots"]})
        self.assertEqual(len({n["id"] for n in nodes}), 2)
        for node in nodes:
            self.assertRegex(node["id"], r"^cv-[0-9a-f]{6}$")
            self.assertTrue(0 <= node["x"] <= 1 and 0 <= node["y"] <= 1)
            mcp = node["mcp"]
            self.assertTrue(mcp["linked"])
            self.assertEqual(mcp["server"], "buddydock")
            self.assertEqual(mcp["transport"], "stdio+http")
            self.assertEqual(mcp["command"], "BuddyDockBridge.exe --mcp")
            self.assertEqual(mcp["mcp_tool"], "buddydock_canvas")
            self.assertEqual(mcp["resource_uri"], f"buddydock://canvas/{node['id']}")
            self.assertEqual(mcp["slot_id"], node["slot_id"])
            self.assertIn("buddydock_canvas", mcp["slot_tools"])
            self.assertIn("buddydock_launch_slot", mcp["slot_tools"])
            self.assertNotIn("token", json.dumps(mcp).lower())
        items = engine.canvas_items()
        self.assertTrue(all(i["slot_found"] and i["mcp"]["linked"] for i in items))

    def test_add_duplicate_move_remove_and_persistence(self):
        engine, ids = self._engine_with_slots()
        self.assertEqual(engine.snapshot()["canvas"]["nodes"], [])
        node = engine.add_canvas_node(ids[0], x=0.3, y=0.4)
        self.assertFalse(node["already_present"])
        self.assertEqual((node["x"], node["y"]), (0.3, 0.4))
        self.assertTrue(node["mcp"]["linked"])
        again = engine.add_canvas_node(ids[0])
        self.assertTrue(again["already_present"])
        self.assertEqual(again["id"], node["id"])
        self.assertEqual(len(engine.snapshot()["canvas"]["nodes"]), 1)

        second = engine.add_canvas_node(ids[1])
        self.assertFalse(second["already_present"])
        self.assertNotEqual(second["id"], node["id"])
        self.assertNotEqual((second["x"], second["y"]), (node["x"], node["y"]))

        moved = engine.move_canvas_node(second["id"], 0.3333, 0.6666)
        self.assertEqual((moved["x"], moved["y"]), (0.3333, 0.6666))
        with self.assertRaises(EngineError):
            engine.move_canvas_node(second["id"], 1.5, 0.2)
        with self.assertRaises(EngineError):
            engine.move_canvas_node("cv-missing", 0.2, 0.2)
        with self.assertRaises(EngineError):
            engine.add_canvas_node("no-such-slot")

        # 持久化：新实例读回相同节点与坐标
        reopened = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        nodes = reopened.snapshot()["canvas"]["nodes"]
        self.assertEqual(len(nodes), 2)
        self.assertEqual((nodes[1]["x"], nodes[1]["y"]), (0.3333, 0.6666))

        # 移出画布只移除节点，槽位保留
        removed = engine.remove_canvas_node(node_id=node["id"])
        self.assertEqual(removed["id"], node["id"])
        self.assertEqual(len(engine.snapshot()["slots"]), 2)
        self.assertEqual(len(engine.snapshot()["canvas"]["nodes"]), 1)
        removed2 = engine.remove_canvas_node(slot_id=ids[1])
        self.assertEqual(removed2["slot_id"], ids[1])
        self.assertEqual(engine.snapshot()["canvas"]["nodes"], [])
        with self.assertRaises(EngineError):
            engine.remove_canvas_node(node_id=node["id"])

    def test_remove_slot_also_cleans_canvas_node(self):
        engine, ids = self._engine_with_slots()
        engine.add_canvas_node(ids[0])
        engine.add_canvas_node(ids[1])
        engine.remove_slot(ids[0])
        nodes = engine.snapshot()["canvas"]["nodes"]
        self.assertEqual([n["slot_id"] for n in nodes], [ids[1]])
        self.assertEqual(len(engine.snapshot()["slots"]), 1)

    def test_mcp_binding_backfilled_for_existing_node(self):
        engine, ids = self._engine_with_slots()
        node = engine.add_canvas_node(ids[0])
        data = json.loads(self.state.read_text(encoding="utf-8"))
        data["canvas"]["nodes"][0]["mcp"] = {"linked": False}
        self.state.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        engine2 = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        items = engine2.canvas_items()
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["mcp"]["linked"])
        refreshed = engine2.add_canvas_node(ids[0])
        self.assertTrue(refreshed["already_present"])
        self.assertTrue(refreshed["mcp"]["linked"])
        self.assertEqual(refreshed["id"], node["id"])

    def test_ai_control_defaults_off_and_toggles_with_emergency_stop(self):
        engine, ids = self._engine_with_slots()
        node = engine.add_canvas_node(ids[0])
        self.assertFalse(node["ai_control"])
        self.assertIn("buddydock_ui_snapshot", node["mcp"]["slot_tools"])
        self.assertIn("buddydock_ui_act", node["mcp"]["slot_tools"])

        enabled = engine.set_canvas_control(node_id=node["id"], enabled=True)
        self.assertTrue(enabled["ai_control"])
        second = engine.add_canvas_node(ids[1])
        second_on = engine.set_canvas_control(slot_id=ids[1], enabled=True)
        self.assertTrue(second_on["ai_control"])
        self.assertEqual(second_on["id"], second["id"])
        reopened = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        self.assertTrue(all(n["ai_control"] for n in reopened.snapshot()["canvas"]["nodes"]))
        self.assertTrue(any("允许 AI 操控" in item["message"] for item in reopened.snapshot()["logs"]))

        count = reopened.disable_all_ai_control()
        self.assertEqual(count, 2)
        self.assertEqual(reopened.disable_all_ai_control(), 0)
        self.assertTrue(all(not n["ai_control"] for n in reopened.snapshot()["canvas"]["nodes"]))
        self.assertTrue(any("急停" in item["message"] for item in reopened.snapshot()["logs"]))
        with self.assertRaises(EngineError):
            reopened.set_canvas_control(node_id="cv-missing", enabled=True)

    def test_legacy_demo_state_auto_migrates_and_stays_empty(self):
        engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=True)
        data = json.loads(self.state.read_text(encoding="utf-8"))
        data.pop("canvas", None)
        self.state.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        migrated = Engine(self.state, demo=True, demo_delay=0, seed_demo=True)
        nodes = migrated.snapshot()["canvas"]["nodes"]
        self.assertEqual(len(nodes), 2)
        self.assertTrue(all(n["mcp"]["linked"] for n in nodes))

        # 用户手动清空画布后（画布结构存在但为空），重启不应自动加回
        for node in list(nodes):
            migrated.remove_canvas_node(node_id=node["id"])
        self.assertEqual(migrated.snapshot()["canvas"]["nodes"], [])
        reopened = Engine(self.state, demo=True, demo_delay=0, seed_demo=True)
        self.assertEqual(reopened.snapshot()["canvas"]["nodes"], [])


class InjectedRealEngineTests(unittest.TestCase):
    """用假后端驱动真实 L2/L3 调度路径，验证状态机与命令拼装，不触碰本机账户/虚拟机。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.source = {"name": "WorkBuddy", "root": r"C:\Program Files\WorkBuddy", "exe": "WorkBuddy.exe", "kind": "directory", "raw_path": "x"}

    def tearDown(self):
        self.tmp.cleanup()

    def test_l2_lifecycle_with_fake_provider(self):
        fake_l2 = FakeL2()
        engine = Engine(self.state, demo=False, l2_provider=fake_l2, seed_demo=False)
        ids = engine.create_slots(self.source, [{"label": "L2-1", "tier": "L2"}])
        slot = engine.prepare_slot(ids[0])
        self.assertEqual(slot["status"], "ready")
        self.assertTrue(slot["l2"]["user"].startswith("BD_WB"))
        launched = engine.launch_slot(ids[0])
        self.assertEqual(launched["pid"], 4321)
        engine.stop_slot(ids[0])
        engine.remove_slot(ids[0], purge_profile=True)
        self.assertEqual(
            fake_l2.calls,
            [("provision", "BD_WB01", "WorkBuddy.exe"), ("launch", "BD_WB01"), ("stop", "BD_WB01"), ("remove", "BD_WB01", True)],
        )
        self.assertEqual(engine.snapshot()["slots"], [])

    def test_hidden_desktop_setting_controls_launch_and_stop(self):
        fake_l2 = FakeL2()
        engine = Engine(self.state, demo=False, l2_provider=fake_l2, seed_demo=False)
        ids = engine.create_slots(self.source, [{"label": "L2-H", "tier": "L2"}])
        engine.prepare_slot(ids[0])
        self.assertFalse(engine.hidden_desktop_enabled())
        launched = engine.launch_slot(ids[0])
        self.assertEqual(fake_l2.hidden_flags, [False])
        self.assertNotIn("hidden", launched)
        engine.stop_slot(ids[0])
        self.assertFalse(engine.hidden_desktop_enabled())
        self.assertEqual(engine.set_hidden_desktop(True), {"hidden_desktop": True})
        self.assertTrue(engine.hidden_desktop_enabled())
        launched_hidden = engine.launch_slot(ids[0])
        self.assertEqual(fake_l2.hidden_flags, [False, True])
        self.assertEqual(launched_hidden["hidden"]["port"], 12345)
        self.assertEqual(launched_hidden["hidden"]["desktop"], f"BdAgentDesk-{ids[0]}")
        stopped = engine.stop_slot(ids[0])
        self.assertNotIn("hidden", stopped)
        self.assertNotIn("hidden", engine.snapshot()["slots"][0])
        engine.set_hidden_desktop(False)
        launched_plain = engine.launch_slot(ids[0])
        self.assertEqual(fake_l2.hidden_flags, [False, True, False])
        self.assertNotIn("hidden", launched_plain)
        engine.stop_slot(ids[0])

    def test_canvas_slot_always_launches_hidden_even_when_setting_off(self):
        fake_l2 = FakeL2()
        engine = Engine(self.state, demo=False, l2_provider=fake_l2, seed_demo=False)
        ids = engine.create_slots(self.source, [{"label": "画布隐藏", "tier": "L2"}])
        engine.prepare_slot(ids[0])
        self.assertFalse(engine.hidden_desktop_enabled())
        node = engine.add_canvas_node(ids[0])
        self.assertEqual(node["id"], engine.snapshot()["canvas"]["nodes"][0]["id"])
        launched = engine.launch_slot(ids[0])
        self.assertEqual(fake_l2.hidden_flags, [True])
        self.assertIn("hidden", launched)
        self.assertEqual(launched["hidden"]["port"], 12345)
        engine.stop_slot(ids[0])

    def test_slot_temporary_visible_toggle_and_restore_hidden(self):
        fake_l2 = FakeL2()
        engine = Engine(self.state, demo=False, l2_provider=fake_l2, seed_demo=False)
        ids = engine.create_slots(self.source, [{"label": "桌面切换", "tier": "L2"}])
        engine.prepare_slot(ids[0])
        engine.add_canvas_node(ids[0])
        launched = engine.launch_slot(ids[0])
        self.assertIn("hidden", launched)

        shown = engine.set_slot_desktop_visible(ids[0], True)
        self.assertEqual(fake_l2.hidden_flags[-1], False)
        self.assertEqual(fake_l2.restart_flags[-1], True)
        self.assertNotIn("hidden", shown)
        self.assertTrue(shown.get("force_visible"))
        self.assertEqual(shown["status"], "running")

        hidden_again = engine.set_slot_desktop_visible(ids[0], False)
        self.assertEqual(fake_l2.hidden_flags[-1], True)
        self.assertEqual(fake_l2.restart_flags[-1], True)
        self.assertIn("hidden", hidden_again)
        self.assertNotIn("force_visible", hidden_again)

        # 停止后重新启动：临时可见标记清除，重新遵循画布内自动隐藏
        engine.set_slot_desktop_visible(ids[0], True)
        engine.stop_slot(ids[0])
        self.assertNotIn("force_visible", engine.snapshot()["slots"][0])
        relaunched = engine.launch_slot(ids[0])
        self.assertEqual(fake_l2.hidden_flags[-1], True)
        self.assertIn("hidden", relaunched)

    def test_slot_toggle_cancel_restores_previous_state(self):
        class CancelL2(FakeL2):
            def launch(self, slot, hidden_desktop=False, force_restart=False):
                if force_restart:
                    raise RuntimeError("管理员授权已取消，未执行本机隔离操作")
                return super().launch(slot, hidden_desktop=hidden_desktop, force_restart=force_restart)

        fake = CancelL2()
        engine = Engine(self.state, demo=False, l2_provider=fake, seed_demo=False)
        ids = engine.create_slots(self.source, [{"label": "取消测试", "tier": "L2"}])
        engine.prepare_slot(ids[0])
        engine.add_canvas_node(ids[0])
        engine.launch_slot(ids[0])
        with self.assertRaises(EngineError):
            engine.set_slot_desktop_visible(ids[0], True)
        slot = engine.snapshot()["slots"][0]
        self.assertEqual(slot["status"], "running")
        self.assertIn("hidden", slot)
        self.assertEqual(slot.get("pid"), 4321)

    def test_add_canvas_restarts_running_l2_slot_into_hidden(self):
        fake_l2 = FakeL2()
        engine = Engine(self.state, demo=False, l2_provider=fake_l2, seed_demo=False)
        ids = engine.create_slots(self.source, [{"label": "运行中", "tier": "L2"}])
        engine.prepare_slot(ids[0])
        engine.launch_slot(ids[0])
        self.assertEqual(fake_l2.hidden_flags, [False])
        self.assertNotIn("hidden", engine.snapshot()["slots"][0])
        node = engine.add_canvas_node(ids[0])
        self.assertEqual(fake_l2.hidden_flags, [False, True])
        self.assertTrue(node.get("hidden_desktop"))
        slot = engine.snapshot()["slots"][0]
        self.assertEqual(slot["status"], "running")
        self.assertIn("hidden", slot)
        self.assertEqual(slot["hidden"]["port"], 12345)

    def test_connect_window_auto_migrates_to_hidden_desktop(self):
        from core import host_hidden

        exe = r"C:\Apps\Demo\Demo.exe"
        hidden = {
            "desktop": "BdAgentDesk-win-abcd1234",
            "port": 23456,
            "token": "host-secret",
            "agentPid": 700,
            "appPid": 701,
            "infoFile": "hidden-agent.json",
            "exe": exe,
            "workDir": r"C:\Apps\Demo",
            "host": True,
        }
        hidden_win = {"hwnd": 456, "pid": 702, "title": "Demo Window", "exe": exe}
        engine = Engine(self.state, demo=False, seed_demo=False, work_root=Path(self.tmp.name) / "work")
        with mock.patch("core.external.valid", return_value=True), \
                mock.patch("core.host_hidden._process_alive", return_value=True), \
                mock.patch("core.host_hidden.migrate_window", return_value=(hidden, hidden_win)) as migrate, \
                mock.patch("core.host_hidden.process_birth", return_value="999"):
            node = engine.connect_window({"pid": 111, "hwnd": 222, "exe": exe, "title": "Demo Window", "birth": "1"})
        self.assertTrue(node.get("hidden_desktop"))
        target = node["window"]
        self.assertEqual(target["pid"], 702)
        self.assertEqual(target["hwnd"], 456)
        self.assertEqual(target["hidden"]["port"], 23456)
        self.assertEqual(target["hidden"]["token"], "host-secret")
        self.assertEqual(migrate.call_count, 1)
        # 再次确保不会重复迁移
        with mock.patch("core.host_hidden.migrate_window") as again:
            items = engine.canvas_items()
            self.assertTrue(items[0]["hidden_desktop"])
            self.assertEqual(again.call_count, 0)

    def test_canvas_direct_window_toggle_visible_and_hidden(self):
        exe = Path(self.tmp.name) / "Demo.exe"
        exe.write_bytes(b"MZ")
        hidden = {
            "desktop": "BdAgentDesk-win-test",
            "port": 22222,
            "token": "secret",
            "agentPid": 500,
            "appPid": 501,
            "infoFile": "hidden-agent.json",
            "exe": str(exe),
            "workDir": str(exe.parent),
            "host": True,
            "windowPid": 501,
        }
        window = {
            "id": "win-test",
            "pid": 501,
            "hwnd": 600,
            "birth": "b0",
            "tier": "直连",
            "letter": "窗",
            "status": "running",
            "label": "Demo",
            "app_name": "Demo",
            "exe": str(exe),
            "title": "Demo",
            "hidden": hidden,
            "hidden_desktop": True,
        }
        engine = Engine(self.state, demo=False, seed_demo=False, work_root=Path(self.tmp.name) / "work")
        node = engine.add_canvas_node("win-test", window=window, _skip_hidden_migrate=True)
        self.assertTrue(node["hidden_desktop"])
        shown_info = {"pid": 700, "hwnd": 800, "title": "Demo", "exe": str(exe), "birth": "b700"}
        with mock.patch("core.host_hidden.stop") as stop_mock, \
                mock.patch("core.host_hidden.launch_visible", return_value=shown_info) as launch_visible:
            shown = engine.set_window_desktop_visible(node["id"], True)
        self.assertEqual(stop_mock.call_count, 1)
        self.assertEqual(launch_visible.call_count, 1)
        self.assertFalse(shown["hidden_desktop"])
        self.assertTrue(shown["window"].get("force_visible"))
        self.assertEqual(shown["window"]["pid"], 700)
        self.assertNotIn("hidden", shown["window"])

        hidden2 = dict(hidden, windowPid=900)
        hwin2 = {"pid": 900, "hwnd": 901, "title": "Demo", "exe": str(exe)}
        with mock.patch("core.host_hidden.migrate_window", return_value=(hidden2, hwin2)) as migrate, \
                mock.patch("core.host_hidden.process_birth", return_value="b900"):
            back = engine.set_window_desktop_visible(node["id"], False)
        self.assertEqual(migrate.call_count, 1)
        self.assertTrue(back["hidden_desktop"])
        self.assertTrue(back["window"].get("hidden_desktop"))
        self.assertNotIn("force_visible", back["window"])
        self.assertEqual(back["window"]["pid"], 900)

    def test_l3_launch_is_headless_when_slot_in_canvas(self):
        vbox = VirtualBoxProvider(runner=FakeVBoxRunner())
        engine = Engine(self.state, demo=False, l3_provider=vbox, work_root=Path(self.tmp.name) / "work")
        engine.register_template("Win11-WorkBuddy-Base")
        ids = engine.create_slots(self.source, [{"tier": "L3"}])
        engine.prepare_slot(ids[0])
        engine.add_canvas_node(ids[0])
        launched = engine.launch_slot(ids[0])
        self.assertTrue(launched.get("headless"))
        flat = [" ".join(c) for c in vbox._runner.calls]
        self.assertTrue(any("startvm" in c and "--type headless" in c for c in flat), flat)
        engine.stop_slot(ids[0])

    def test_l2_failure_marks_error_and_can_retry(self):
        class FlakyL2(FakeL2):
            fail = True

            def provision(self, slot, source):
                self.calls.append(("provision", slot["l2"]["user"]))
                if self.fail:
                    raise RuntimeError("模拟提权失败")
                return {"ok": True}

        fake = FlakyL2()
        engine = Engine(self.state, demo=False, l2_provider=fake)
        ids = engine.create_slots(self.source, [{"tier": "L2"}])
        with self.assertRaises(EngineError):
            engine.prepare_slot(ids[0])
        self.assertEqual(engine.snapshot()["slots"][0]["status"], "error")
        with self.assertRaises(EngineError):
            engine.launch_slot(ids[0])
        fake.fail = False
        self.assertEqual(engine.prepare_slot(ids[0])["status"], "ready")

    def test_l3_with_fake_vbox_runner(self):
        runner = FakeVBoxRunner()
        vbox = VirtualBoxProvider(work_root=Path(self.tmp.name) / "work", runner=runner)
        engine = Engine(self.state, demo=False, l3_provider=vbox, work_root=Path(self.tmp.name) / "work")
        engine.register_template("Win11-WorkBuddy-Base", "预装模板")
        with self.assertRaises(EngineError):
            engine.register_template("NotRegisteredVM")
        ids = engine.create_slots(self.source, [{"label": "L3-1", "tier": "L3"}])
        slot = engine.prepare_slot(ids[0])
        self.assertEqual(slot["status"], "ready")
        vm_name = slot["l3"]["vm_name"]
        launch = engine.launch_slot(ids[0])
        self.assertEqual(launch["status"], "running")
        engine.stop_slot(ids[0])
        engine.remove_slot(ids[0])
        flat = [" ".join(c) for c in runner.calls]
        self.assertTrue(any(f"clonevm Win11-WorkBuddy-Base --name {vm_name}" in c for c in flat), flat)
        self.assertTrue(any(f"modifyvm {vm_name}" in c and "--memory 6144" in c and "--cpus 2" in c for c in flat), flat)
        self.assertTrue(any(f"startvm {vm_name} --type gui" in c for c in flat), flat)
        self.assertTrue(any(f"controlvm {vm_name} acpipowerbutton" in c for c in flat), flat)
        self.assertTrue(any(f"unregistervm {vm_name} --delete" in c for c in flat), flat)
        self.assertEqual(engine.snapshot()["slots"], [])

    def test_l3_requires_available_template(self):
        runner = FakeVBoxRunner()
        vbox = VirtualBoxProvider(work_root=Path(self.tmp.name) / "work", runner=runner)
        engine = Engine(self.state, demo=False, l3_provider=vbox, work_root=Path(self.tmp.name) / "work")
        ids = engine.create_slots(self.source, [{"tier": "L3"}])
        self.assertEqual(engine.snapshot()["slots"][0]["status"], "needs_setup")
        with self.assertRaises(EngineError):
            engine.prepare_slot(ids[0])

    def test_l3_clone_failure_cleans_up_and_errors(self):
        runner = FakeVBoxRunner(fail_on={"clonevm"})
        vbox = VirtualBoxProvider(work_root=Path(self.tmp.name) / "work", runner=runner)
        vbox.detect = lambda: {"available": True, "path": "stub", "version": "test", "error": ""}
        engine = Engine(self.state, demo=False, l3_provider=vbox, work_root=Path(self.tmp.name) / "work")
        engine.register_template("Win11-WorkBuddy-Base", "预装模板")
        ids = engine.create_slots(self.source, [{"tier": "L3"}])
        with self.assertRaises(EngineError):
            engine.prepare_slot(ids[0])
        self.assertEqual(engine.snapshot()["slots"][0]["status"], "error")


class VBoxProviderTests(unittest.TestCase):
    def test_detect_and_list(self):
        runner = FakeVBoxRunner()
        provider = VirtualBoxProvider(work_root=Path(tempfile.gettempdir()) / "buddydock-test-unused", runner=runner)
        det = provider.detect()
        self.assertTrue(det["available"])
        self.assertEqual(det["version"], "7.2.4r170995")
        self.assertEqual(provider.list_vms(), ["Win11-WorkBuddy-Base", "Other-VM"])

    def test_modify_failure_rolls_back_clone(self):
        runner = FakeVBoxRunner(fail_on={"modifyvm"})
        provider = VirtualBoxProvider(work_root=Path(tempfile.gettempdir()) / "buddydock-test-unused", runner=runner)
        slot = {"id": "abcdef12", "l3": {"vm_name": "BD-L3-abc123", "memory_mb": 4096, "cpus": 2}}
        with self.assertRaises(L3Error):
            provider.prepare(slot, "Win11-WorkBuddy-Base")
        flat = [" ".join(c) for c in runner.calls]
        self.assertTrue(any("unregistervm BD-L3-abc123 --delete" in c for c in flat), flat)


class TierMetaTests(unittest.TestCase):
    def test_required_display_keys_exist(self):
        # 界面层会直接读取这些键；缺键会在启动时抛 KeyError
        required = ("name", "tech", "badge", "short", "color", "soft", "text", "desc", "engine")
        for tier in (TIER_L2, TIER_L3):
            for key in required:
                self.assertIn(key, TIER_META[tier], f"{tier} 缺少展示字段 {key}")
                self.assertTrue(str(TIER_META[tier][key]).strip())

    def test_colors_are_hex(self):
        import re

        for tier in (TIER_L2, TIER_L3):
            for key in ("color", "soft", "text"):
                self.assertRegex(TIER_META[tier][key], r"^#[0-9A-Fa-f]{6}$")


class WinOpsTests(unittest.TestCase):
    """覆盖提权脚本结果回传：结果文件必须预创建，避免高完整性进程新建文件后普通权限读不到。"""

    FAKE_SCRIPT = r"""
param([string]$PayloadFile, [string]$ResultFile)
$p = Get-Content -LiteralPath $PayloadFile -Raw -Encoding UTF8 | ConvertFrom-Json
$pre = (Get-Item -LiteralPath $ResultFile).Length -ge 0
if ($p.mode -eq 'fail') {
    $data = @{ ok = $false; error = '模拟脚本失败' } | ConvertTo-Json -Compress
} else {
    $data = @{ ok = $true; value = $p.value; precreated = $pre } | ConvertTo-Json -Compress
}
[IO.File]::WriteAllText($ResultFile, $data, (New-Object System.Text.UTF8Encoding($false)))
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.script = Path(self.tmp.name) / "fake.ps1"
        self.script.write_text(self.FAKE_SCRIPT.strip(), encoding="utf-8-sig")
        self._orig_admin = winops.is_admin
        winops.is_admin = lambda: True

    def tearDown(self):
        winops.is_admin = self._orig_admin
        self.tmp.cleanup()

    def test_result_file_precreated_and_readable(self):
        result = run_elevated_powershell(self.script, {"value": "hello"}, timeout=30)
        self.assertTrue(result["ok"])
        self.assertEqual(result["value"], "hello")
        self.assertTrue(result["precreated"])

    def test_script_error_message_propagates(self):
        with self.assertRaises(WinOpsError) as ctx:
            run_elevated_powershell(self.script, {"mode": "fail"}, timeout=30)
        self.assertIn("模拟脚本失败", str(ctx.exception))


class CodexSupportTests(unittest.TestCase):
    """Codex 桌面端（MSIX/复制副本）、CLI 与登录态归档配置。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.desktop = self.base / "app"
        (self.desktop / "resources").mkdir(parents=True)
        (self.desktop / "ChatGPT.exe").write_bytes(b"MZ")
        (self.desktop / "Codex.exe").write_bytes(b"MZ")
        (self.desktop / "resources" / "codex.exe").write_bytes(b"MZ")
        self.cli_root = self.base / "bin"
        self.cli_root.mkdir()
        (self.cli_root / "codex.exe").write_bytes(b"MZ")

    def tearDown(self):
        self.tmp.cleanup()

    def test_profiles(self):
        self.assertEqual(detect_app_id(r"C:\Program Files\WorkBuddy", "WorkBuddy.exe"), APP_WORKBUDDY)
        self.assertEqual(detect_app_id(str(self.desktop), "ChatGPT.exe"), APP_CODEX)
        self.assertEqual(user_data_dir("BD_CX01", APP_CODEX), r"C:\Users\BD_CX01\.codex")
        self.assertEqual(user_data_dir("BD_WB01", APP_WORKBUDDY), r"C:\Users\BD_WB01\.workbuddy")
        self.assertIn(".codex/auth.json", login_sources(APP_CODEX))
        self.assertIn(".workbuddy/auth", login_sources(APP_WORKBUDDY))

    def test_desktop_source_detection(self):
        info = inspect_source(self.desktop)
        self.assertEqual(info["name"], "Codex")
        self.assertEqual(info["exe"], "ChatGPT.exe")
        self.assertEqual(info["app_id"], APP_CODEX)
        self.assertEqual(info["launch_kind"], "desktop")

    def test_cli_source_detection(self):
        info = inspect_source(self.cli_root / "codex.exe")
        self.assertEqual(info["name"], "Codex")
        self.assertEqual(info["exe"], "codex.exe")
        self.assertEqual(info["app_id"], APP_CODEX)
        self.assertEqual(info["launch_kind"], "cli")

    def test_msix_package_root_normalized_to_app(self):
        pkg = self.base / "OpenAI.Codex_26.1215.2850.0_x64__2p2nqsd0c76g0"
        (pkg / "app").mkdir(parents=True)
        (pkg / "AppxManifest.xml").write_text("<Package/>", encoding="utf-8")
        (pkg / "app" / "ChatGPT.exe").write_bytes(b"MZ")
        (pkg / "app" / "resources").mkdir()
        (pkg / "app" / "resources" / "codex.exe").write_bytes(b"MZ")
        info = inspect_source(pkg)
        self.assertEqual(info["root"], str((pkg / "app").resolve()))
        self.assertEqual(info["exe"], "ChatGPT.exe")
        self.assertEqual(info["app_id"], APP_CODEX)

    def test_l2_provider_login_payload_for_codex(self):
        provider = L2Provider(work_root=self.base / "work")
        slot = {
            "id": "abcd1234",
            "app_id": APP_CODEX,
            "l2": {"user": "BD_CX01"},
            "login": {"dir": str(self.base / "work" / "slots" / "abcd1234" / "login")},
        }
        payload = provider._login_payload(slot)
        self.assertEqual(payload["appId"], APP_CODEX)
        self.assertIn(".codex/auth.json", payload["loginSources"])
        self.assertTrue(payload["loginDir"].endswith("login"))
        self.assertEqual(slot["l2"]["user"], "BD_CX01")

    def test_engine_creates_codex_slot_with_codex_user_and_data_dir(self):
        fake = FakeL2()
        state = self.base / "state.json"
        engine = Engine(state, demo=False, l2_provider=fake, work_root=self.base / "work")
        src = {
            "name": "Codex",
            "root": str(self.desktop),
            "exe": "ChatGPT.exe",
            "kind": "directory",
            "raw_path": str(self.desktop),
            "app_id": APP_CODEX,
            "launch_kind": "desktop",
        }
        ids = engine.create_slots(src, [{"label": "Codex 主号", "tier": "L2"}])
        slot = engine.snapshot()["slots"][0]
        self.assertEqual(slot["l2"]["user"], "BD_CX01")
        self.assertEqual(slot["l2"]["data_dir"], r"C:\Users\BD_CX01\.codex")
        self.assertTrue(slot["login"]["dir"].endswith("login"))
        self.assertIn(".codex/auth.json", slot["login"]["sources"])
        self.assertEqual(engine.prepare_slot(ids[0])["status"], "ready")
        # 第二个 Codex 槽位使用独立序号
        ids2 = engine.create_slots(src, [{"tier": "L2"}])
        self.assertEqual(engine.snapshot()["slots"][1]["l2"]["user"], "BD_CX02")

    def test_demo_detect_codex_source(self):
        state = self.base / "state.json"
        engine = Engine(state, demo=True, seed_demo=False)
        src = engine.detect_source("codex")
        self.assertEqual(src["name"], "Codex")
        self.assertEqual(src["app_id"], APP_CODEX)
        self.assertEqual(src["exe"], "ChatGPT.exe")
        ids = engine.create_slots(src, [{"tier": "L2"}])
        slot = engine.snapshot()["slots"][0]
        self.assertEqual(slot["l2"]["user"], "BD_CX01")
        self.assertEqual(slot["login"]["files"], 0)
        engine.prepare_slot(ids[0])
        engine.launch_slot(ids[0])
        stopped = engine.stop_slot(ids[0])
        self.assertEqual(stopped["login"]["files"], 1)
        self.assertTrue(stopped["login"]["saved_at"])
        relaunched = engine.launch_slot(ids[0])
        self.assertTrue(relaunched["login"]["restored_at"])
        self.assertTrue(any("已加密保存登录信息" in l["message"] for l in engine.snapshot()["logs"]))


class LoginPersistenceTests(unittest.TestCase):
    """L2 stop 归档登录态、launch 恢复登录态的引擎状态机（假提供者）。"""

    class LoginFakeL2(FakeL2):
        def launch(self, slot, hidden_desktop=False):
            self.calls.append(("launch", slot["l2"]["user"], slot["id"]))
            self.hidden_flags.append(bool(hidden_desktop))
            restored = 2 if (slot.get("login") or {}).get("files") else 0
            return {"ok": True, "pid": 9876, "loginRestored": restored}

        def stop(self, slot):
            self.calls.append(("stop", slot["l2"]["user"], slot["id"]))
            return {"ok": True, "loginSaved": 3}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.fake = self.LoginFakeL2()
        self.engine = Engine(
            self.base / "state.json", demo=False, l2_provider=self.fake, work_root=self.base / "work"
        )
        self.source = {
            "name": "Codex",
            "root": str(self.base / "app"),
            "exe": "ChatGPT.exe",
            "app_id": APP_CODEX,
            "launch_kind": "desktop",
        }
        self.ids = self.engine.create_slots(self.source, [{"tier": "L2"}])

    def tearDown(self):
        self.tmp.cleanup()

    def test_stop_saves_and_launch_restores_login(self):
        self.engine.prepare_slot(self.ids[0])
        self.engine.launch_slot(self.ids[0])
        self.assertNotIn("restored_at", self.engine.snapshot()["slots"][0]["login"])
        stopped = self.engine.stop_slot(self.ids[0])
        self.assertEqual(stopped["login"]["files"], 3)
        self.assertTrue(stopped["login"]["saved_at"])
        relaunched = self.engine.launch_slot(self.ids[0])
        self.assertTrue(relaunched["login"]["restored_at"])
        logs = [l["message"] for l in self.engine.snapshot()["logs"]]
        self.assertTrue(any("已加密保存登录信息（3 项）" in m for m in logs), logs)
        self.assertTrue(any("已恢复上次关闭时保存的登录信息" in m for m in logs), logs)

    def test_stop_without_login_clears_saved_state(self):
        class NoLoginL2(self.LoginFakeL2):
            def stop(self, slot):
                self.calls.append(("stop", slot["l2"]["user"], slot["id"]))
                return {"ok": True, "loginSaved": 0}

        fake = NoLoginL2()
        engine = Engine(self.base / "state2.json", demo=False, l2_provider=fake, work_root=self.base / "work")
        ids = engine.create_slots(self.source, [{"tier": "L2"}])
        engine.prepare_slot(ids[0])
        engine.launch_slot(ids[0])
        stopped = engine.stop_slot(ids[0])
        self.assertIsNone(stopped["login"]["saved_at"])
        self.assertEqual(stopped["login"]["files"], 0)

    def test_l2_script_contains_login_actions(self):
        text = (ROOT / "win" / "l2.ps1").read_text(encoding="utf-8-sig")
        vault = (ROOT / "win" / "login-vault.ps1").read_text(encoding="utf-8-sig")
        for marker in ("Save-LoginState", "Restore-LoginState", "loginSaved", "loginRestored", "login-vault.ps1"):
            self.assertIn(marker, text)
        for marker in ("Save-LoginState", "Restore-LoginState", "DataProtectionScope]::LocalMachine", "Compress-Archive", "Expand-Archive"):
            self.assertIn(marker, vault)

    def test_l2_script_supports_elevated_probe(self):
        text = (ROOT / "win" / "l2.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("'probe'", text)
        self.assertIn("buddydock-l2-probe", text)
        self.assertTrue(hasattr(L2Provider, "probe"))


class FrozenPathTests(unittest.TestCase):
    """打包后（PyInstaller 冻结）资源路径与源码运行时保持一致。"""

    def test_source_mode_points_to_project(self):
        self.assertFalse(app_paths.is_frozen())
        self.assertEqual(app_paths.resource_root(), ROOT)
        self.assertEqual(app_paths.app_dir(), ROOT)
        for rel in (("win", "l2.ps1"), ("win", "login-vault.ps1"), ("assets", "icon.ico"), ("assets", "logo.png")):
            self.assertTrue(app_paths.resource_path(*rel).is_file(), rel)

    def test_l2_provider_default_script_uses_resource_path(self):
        provider = L2Provider()
        self.assertEqual(provider.script, ROOT / "win" / "l2.ps1")
        self.assertTrue(provider.script.is_file())

    def test_frozen_mode_uses_meipass_and_exe_dir(self):
        with tempfile.TemporaryDirectory() as td:
            meipass = Path(td) / "_internal"
            (meipass / "win").mkdir(parents=True)
            (meipass / "win" / "l2.ps1").write_text("#", encoding="utf-8")
            exe_dir = Path(td) / "Programs" / "BuddyDock"
            exe = exe_dir / "BuddyDock.exe"
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
                sys, "_MEIPASS", str(meipass), create=True
            ), mock.patch.object(sys, "executable", str(exe)), mock.patch.dict(
                os.environ, {"LOCALAPPDATA": str(Path(td) / "local")}
            ):
                self.assertTrue(app_paths.is_frozen())
                self.assertEqual(app_paths.resource_root(), meipass)
                self.assertEqual(app_paths.resource_path("win", "l2.ps1"), meipass / "win" / "l2.ps1")
                self.assertEqual(app_paths.app_dir(), exe_dir)
                provider = L2Provider()
                self.assertEqual(provider.script, meipass / "win" / "l2.ps1")
                self.assertEqual(app_paths.local_data_dir(), Path(td) / "local" / "BuddyDock")

    def test_packaging_assets_exist(self):
        spec = (ROOT / "packaging" / "BuddyDock.spec").read_text(encoding="utf-8")
        self.assertIn('"assets"', spec)
        self.assertIn('"win"', spec)
        self.assertIn("console=False", spec)
        self.assertTrue((ROOT / "packaging" / "BuddyDock.iss").is_file())
        self.assertTrue((ROOT / "packaging" / "version_info.txt").is_file())
        iscc = (ROOT / "packaging" / "BuddyDock.iss").read_text(encoding="utf-8-sig")
        self.assertIn("PrivilegesRequired=lowest", iscc)
        self.assertIn("BuddyDock.exe", iscc)


class VersionConsistencyTests(unittest.TestCase):
    """版本号唯一事实来源为 core.models.APP_VERSION，打包文件与脚本必须一致。"""

    def test_version_sources_match(self):
        major, minor, patch = APP_VERSION.split(".")
        vi = (ROOT / "packaging" / "version_info.txt").read_text(encoding="utf-8-sig")
        self.assertIn(f"filevers=({major}, {minor}, {patch}, 0)", vi)
        self.assertIn(f"prodvers=({major}, {minor}, {patch}, 0)", vi)
        self.assertIn(f"StringStruct('FileVersion', '{APP_VERSION}.0')", vi)
        self.assertIn(f"StringStruct('ProductVersion', '{APP_VERSION}')", vi)
        bvi = (ROOT / "packaging" / "version_info_bridge.txt").read_text(encoding="utf-8-sig")
        self.assertIn(f"filevers=({major}, {minor}, {patch}, 0)", bvi)
        self.assertIn(f"StringStruct('FileVersion', '{APP_VERSION}.0')", bvi)
        self.assertIn(f"StringStruct('ProductVersion', '{APP_VERSION}')", bvi)
        self.assertIn("OriginalFilename', 'BuddyDockBridge.exe'", bvi)
        iss = (ROOT / "packaging" / "BuddyDock.iss").read_text(encoding="utf-8-sig")
        self.assertIn(f'#define MyAppVersion "{APP_VERSION}"', iss)
        self.assertIn("VersionInfoVersion={#MyAppVersion}.0", iss)
        ps = (ROOT / "win" / "l2.ps1").read_text(encoding="utf-8-sig")
        self.assertIn(f"version = '{APP_VERSION}'", ps)


class InterruptedStateRecoveryTests(unittest.TestCase):
    """上次进程意外退出留下的中间状态，启动时必须恢复为可继续操作的状态。"""

    @staticmethod
    def _slot(sid, letter, status, tier="L2", template="tpl"):
        slot = {
            "id": sid,
            "label": sid,
            "letter": letter,
            "tier": tier,
            "status": status,
            "app_name": "WorkBuddy",
            "app_id": "workbuddy",
            "source": {},
            "isolation_id": f"BD-{sid.upper()}",
            "created_at": "",
            "updated_at": "",
            "pid": None,
            "last_error": None,
            "login": {},
            "l2": None,
            "l3": None,
        }
        if tier == "L2":
            slot["l2"] = {"user": f"BD_WB0{letter}", "install_dir": "x", "data_dir": "y", "secret_file": "z"}
        else:
            slot["l3"] = {
                "vm_name": f"BD-L3-{sid}",
                "template": template,
                "vm_dir": "v",
                "memory_mb": 6144,
                "cpus": 2,
            }
        return slot

    def test_recovers_stuck_states_and_keeps_healthy_slots(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            slots = [
                self._slot("a1", "A", "provisioning"),
                self._slot("b2", "B", "starting"),
                self._slot("c3", "C", "stopping"),
                self._slot("d4", "D", "running"),
                self._slot("e5", "E", "provisioning", tier="L3", template=None),
                self._slot("f6", "F", "provisioning", tier="L3", template="Win11-Base"),
            ]
            state.write_text(json.dumps({"version": 1, "slots": slots, "logs": []}, ensure_ascii=False), encoding="utf-8")
            engine = Engine(state, demo=False, seed_demo=False)
            by = {s["id"]: s for s in engine.snapshot()["slots"]}
            self.assertEqual(by["a1"]["status"], "error")
            self.assertIn("中断", by["a1"]["last_error"])
            self.assertEqual(by["b2"]["status"], "ready")
            self.assertIsNone(by["b2"]["pid"])
            self.assertIn("中断", by["b2"]["last_error"])
            self.assertEqual(by["c3"]["status"], "running")
            self.assertIn("中断", by["c3"]["last_error"])
            self.assertEqual(by["d4"]["status"], "running")
            self.assertIsNone(by["d4"]["last_error"])
            self.assertEqual(by["e5"]["status"], "needs_setup")
            self.assertEqual(by["f6"]["status"], "error")
            saved = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual({s["id"]: s["status"] for s in saved["slots"]}["b2"], "ready")
            logs = engine.snapshot()["logs"]
            self.assertEqual(sum(1 for item in logs if "意外中断" in item["message"]), 5)
            # 第二次启动不再重复恢复或重复记日志
            engine2 = Engine(state, demo=False, seed_demo=False)
            self.assertEqual(len(engine2.snapshot()["logs"]), len(logs))


class CreateAtomicityTests(unittest.TestCase):
    """多槽位创建先整体校验，任一槽位参数不合法都不能留下半成品。"""

    def test_invalid_spec_does_not_leave_partial_slot(self):
        with tempfile.TemporaryDirectory() as td:
            engine = Engine(Path(td) / "state.json", demo=True, demo_delay=0, seed_demo=False)
            source = {
                "name": "WorkBuddy",
                "root": r"C:\Program Files\WorkBuddy",
                "exe": "WorkBuddy.exe",
                "kind": "directory",
                "raw_path": "x",
            }
            with self.assertRaises(EngineError):
                engine.create_slots(source, [{"label": "正常", "tier": "L2"}, {"label": "非法", "tier": "L9"}])
            self.assertEqual(engine.snapshot()["slots"], [])
            self.assertEqual(engine.snapshot()["settings"]["next_user_seq"], 1)
            with self.assertRaises(EngineError):
                engine.create_slots(source, [{"label": "x" * 41, "tier": "L2"}])
            self.assertEqual(engine.snapshot()["slots"], [])
            ids = engine.create_slots(source, [{"label": "正常", "tier": "L2"}])
            self.assertEqual(len(ids), 1)
            self.assertEqual(engine.snapshot()["slots"][0]["l2"]["user"], "BD_WB01")


class PlannerTests(unittest.TestCase):
    """智能方案规划器：纯函数打分与引擎落地。"""

    def setUp(self):
        from core import planner

        self.planner = planner

    @staticmethod
    def _env(l3_available=True, templates=("Win11-Base",)):
        return {
            "demo": False,
            "l3": {
                "available": l3_available,
                "templates": [{"name": t, "note": ""} for t in templates],
                "default_template": templates[0] if templates else None,
            },
        }

    @staticmethod
    def _hw(avail_mb=16000, disk=200.0, cpu=8):
        return {
            "cpu_count": cpu,
            "memory_total_mb": avail_mb + 4000,
            "memory_available_mb": avail_mb,
            "disk_free_gb": disk,
        }

    def test_without_l3_only_l2_candidate(self):
        plan = self.planner.build_plan(
            {"name": "WorkBuddy"}, accounts=2, objective="balanced", env=self._env(False, ()), hardware=self._hw()
        )
        self.assertEqual([c["id"] for c in plan["candidates"]], ["all_l2"])
        rec = plan["recommended"]
        self.assertTrue(rec["feasible"])
        self.assertEqual([s["tier"] for s in rec["specs"]], ["L2", "L2"])
        self.assertEqual([s["label"] for s in rec["specs"]], ["WorkBuddy · 账号 A", "WorkBuddy · 账号 B"])
        self.assertTrue(any("VirtualBox" in n for n in plan["notes"]))

    def test_objective_changes_recommendation(self):
        env, hw = self._env(True), self._hw(32000)
        iso = self.planner.build_plan({"name": "WorkBuddy"}, accounts=2, objective="isolation", env=env, hardware=hw)
        eco = self.planner.build_plan({"name": "WorkBuddy"}, accounts=2, objective="eco", env=env, hardware=hw)
        fast = self.planner.build_plan({"name": "WorkBuddy"}, accounts=2, objective="fast", env=env, hardware=hw)
        self.assertEqual([s["tier"] for s in iso["recommended"]["specs"]], ["L3", "L3"])
        self.assertEqual([s["tier"] for s in eco["recommended"]["specs"]], ["L2", "L2"])
        self.assertEqual([s["tier"] for s in fast["recommended"]["specs"]], ["L2", "L2"])
        scores = [c["score"] for c in iso["candidates"] if c["feasible"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_low_memory_penalizes_l3(self):
        plan = self.planner.build_plan(
            {"name": "WorkBuddy"}, accounts=2, objective="balanced", env=self._env(True), hardware=self._hw(avail_mb=4500)
        )
        self.assertEqual([s["tier"] for s in plan["recommended"]["specs"]], ["L2", "L2"])
        all_l3 = next(c for c in plan["candidates"] if c["id"] == "all_l3")
        self.assertFalse(all_l3["feasible"])
        self.assertTrue(all_l3["warnings"])
        mixed = next(c for c in plan["candidates"] if c["id"] == "mixed")
        self.assertTrue(mixed["warnings"])

    def test_all_infeasible_prefers_smallest_memory(self):
        plan = self.planner.build_plan(
            {"name": "WorkBuddy"}, accounts=2, objective="balanced", env=self._env(True), hardware=self._hw(avail_mb=500)
        )
        self.assertFalse(any(c["feasible"] for c in plan["candidates"]))
        # 全部不可行时优先内存占用最小的 all_l2，而不是评分更高的 all_l3
        self.assertEqual(plan["recommended"]["id"], "all_l2")
        self.assertTrue(any("可用内存仅 500 MB" in n for n in plan["notes"]))

    def test_slot_capacity_capped_to_six(self):
        existing = [{"letter": c} for c in "ABCDE"]
        plan = self.planner.build_plan(
            {"name": "Codex"},
            accounts=3,
            objective="balanced",
            env=self._env(False, ()),
            hardware=self._hw(),
            existing_slots=existing,
        )
        self.assertEqual(plan["input"]["accounts"], 1)
        self.assertEqual([s["label"] for s in plan["recommended"]["specs"]], ["Codex · 账号 F"])
        full = self.planner.build_plan(
            {"name": "Codex"},
            accounts=2,
            objective="balanced",
            env=self._env(False, ()),
            hardware=self._hw(),
            existing_slots=existing + [{"letter": "F"}],
        )
        self.assertIsNone(full["recommended"])
        self.assertTrue(full["notes"])

    def test_engine_plan_auto_and_apply_in_demo(self):
        hw = {"cpu_count": 8, "memory_total_mb": 36000, "memory_available_mb": 32000, "disk_free_gb": 200.0}
        with tempfile.TemporaryDirectory() as td:
            engine = Engine(Path(td) / "state.json", demo=True, demo_delay=0, seed_demo=True)
            source = {
                "name": "WorkBuddy",
                "root": r"C:\Program Files\WorkBuddy",
                "exe": "WorkBuddy.exe",
                "kind": "directory",
                "raw_path": "x",
            }
            with mock.patch("core.planner.probe_hardware", return_value=hw):
                plan = engine.plan_auto(source, accounts=2, objective="eco")
                self.assertEqual(plan["objective"]["id"], "eco")
                self.assertEqual(plan["recommended"]["summary"], "2 × L2 应用级")
                self.assertEqual(engine.snapshot()["settings"]["plan_objective"], "eco")
                out = engine.apply_auto_plan(source, accounts=2, objective="isolation", auto_prepare=True)
            self.assertEqual(len(out["created_ids"]), 2)
            self.assertEqual([s["tier"] for s in out["slots"]], ["L3", "L3"])
            self.assertEqual(len(out.get("prepared") or []), 2)
            self.assertEqual(len(engine.snapshot()["slots"]), 4)


class LogAndScriptOptimizationTests(unittest.TestCase):
    def test_format_logs_for_export(self):
        text = format_logs(
            [
                {"ts": "2026-12-18T10:00:00+08:00", "level": "info", "message": "第一行"},
                {"time": "10:00:01", "message": "第二行"},
            ]
        )
        self.assertEqual(text, "[2026-12-18T10:00:00+08:00] [info] 第一行\n[10:00:01] [info] 第二行\n")
        self.assertEqual(format_logs([]), "")

    def test_engine_revision_id_tracks_revision(self):
        with tempfile.TemporaryDirectory() as td:
            engine = Engine(Path(td) / "state.json", demo=True, demo_delay=0, seed_demo=False)
            before = engine.revision_id()
            source = {
                "name": "WorkBuddy",
                "root": r"C:\Program Files\WorkBuddy",
                "exe": "WorkBuddy.exe",
                "kind": "directory",
                "raw_path": "x",
            }
            engine.create_slots(source, [{"label": "A", "tier": "L2"}])
            self.assertGreater(engine.revision_id(), before)

    def test_l2_script_copy_and_acl_optimized(self):
        text = (ROOT / "win" / "l2.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("/MT:16", text)
        self.assertNotIn("/T /C /Q", text)

    def test_l2_script_grants_host_files_access(self):
        text = (ROOT / "win" / "l2.ps1").read_text(encoding="utf-8-sig")
        for marker in ("Grant-HostFilesAccess", "hostProfile", "hostFolders", "hostAccess", "(OI)(CI)M", "(RX)", "icacls.exe", "Ensure-HostFolderJunctions", "New-Item -ItemType Junction", "'link'", "hostLinks"):
            self.assertIn(marker, text)
        # 准备和启动流程都要调用授权，避免只对新槽位生效
        self.assertGreaterEqual(text.count("Grant-HostFilesAccess -UserName"), 2)
        # 启动流程要在进程起来后建立目录映射，并支持对运行中的槽位补建
        self.assertIn("Ensure-HostFolderJunctions -UserName $userName", text)
        self.assertGreaterEqual(text.count("Ensure-HostFolderJunctions -UserName"), 2)

    def test_l2_provider_link_host_folders_payload(self):
        provider = L2Provider()
        with mock.patch.dict(os.environ, {"USERPROFILE": r"C:\Users\hostuser"}):
            with mock.patch("core.providers.l2.run_elevated_powershell", return_value={"ok": True, "reports": {}}) as run:
                provider.link_host_folders(["BD_WB03", " BD_AP01 ", ""])
        payload = run.call_args.args[1]
        self.assertEqual(payload["action"], "link")
        self.assertEqual(payload["userNames"], ["BD_WB03", "BD_AP01"])
        self.assertEqual(payload["userName"], "BD_WB03")
        self.assertEqual(payload["hostProfile"], r"C:\Users\hostuser")
        self.assertIn("Desktop", payload["hostFolders"])

    def test_l2_provider_payload_includes_host_folders(self):
        slot = {
            "id": "s1",
            "app_id": APP_WORKBUDDY,
            "label": "A",
            "l2": {
                "user": "BD_WB01",
                "install_dir": r"C:\ProgramData\BuddyDock\slots\s1\app",
                "secret_file": r"C:\ProgramData\BuddyDock\secrets\s1.bin",
            },
            "source": {"root": r"C:\Program Files\WorkBuddy", "exe": "WorkBuddy.exe"},
        }
        provider = L2Provider()
        with mock.patch.dict(os.environ, {"USERPROFILE": r"C:\Users\hostuser", "BUDDYDOCK_HOST_FOLDERS": r"D:\Shared; Desktop"}):
            with mock.patch("core.providers.l2.run_elevated_powershell", return_value={"ok": True}) as run:
                provider.provision(slot, slot["source"])
                provider.launch(slot)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            payload = call.args[1]
            self.assertEqual(payload["hostProfile"], r"C:\Users\hostuser")
            folders = payload["hostFolders"]
            for expected in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"):
                self.assertIn(expected, folders)
            self.assertIn(r"D:\Shared", folders)
            self.assertEqual(folders.count("Desktop"), 1)

    def test_l2_script_supports_hidden_desktop(self):
        script = (ROOT / "win" / "l2.ps1").read_text(encoding="utf-8")
        for marker in ("hiddenDesktop", "BuddyDockHiddenAgent", "BdAgentDesk", "hidden-agent.json", "app_pid", "info.token"):
            self.assertIn(marker, script)

    def test_l2_provider_launch_hidden_payload(self):
        slot = {
            "id": "s1",
            "app_id": APP_WORKBUDDY,
            "label": "A",
            "l2": {
                "user": "BD_WB01",
                "install_dir": r"C:\ProgramData\BuddyDock\slots\s1\app",
                "secret_file": r"C:\ProgramData\BuddyDock\secrets\s1.bin",
            },
            "source": {"root": r"C:\Program Files\WorkBuddy", "exe": "WorkBuddy.exe"},
        }
        provider = L2Provider()
        with mock.patch("core.providers.l2.run_elevated_powershell", return_value={"ok": True}) as run:
            provider.launch(slot)
            provider.launch(slot, hidden_desktop=True)
        plain_payload = run.call_args_list[0].args[1]
        hidden_payload = run.call_args_list[1].args[1]
        self.assertNotIn("hiddenDesktop", plain_payload)
        self.assertIs(hidden_payload["hiddenDesktop"], True)
        self.assertEqual(hidden_payload["slotId"], "s1")
        self.assertTrue(hidden_payload["agentSource"].endswith("BuddyDockHiddenAgent.exe"))
        self.assertEqual(hidden_payload["agentDir"], str(provider.work_root / "agents"))
        self.assertEqual(
            hidden_payload["agentInfoFile"],
            str(provider.work_root / "slots" / "s1" / "hidden-agent.json"),
        )


class HiddenModeAndAppConnectTests(unittest.TestCase):
    """隐藏桌面三种模式（关闭 / 只隐藏画布内应用 / 全部隐藏）与未运行应用直接加入画布。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state.json"
        self.source = {
            "name": "WorkBuddy",
            "root": r"C:\Program Files\WorkBuddy",
            "exe": "WorkBuddy.exe",
            "kind": "directory",
            "raw_path": "x",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_hidden_mode_off_canvas_all(self):
        fake = FakeL2()
        engine = Engine(self.state, demo=False, l2_provider=fake, seed_demo=False)
        self.assertEqual(engine.hidden_mode(), "canvas")
        ids = engine.create_slots(self.source, [{"label": "A", "tier": "L2"}, {"label": "B", "tier": "L2"}])
        a, b = ids
        for sid in ids:
            engine.prepare_slot(sid)
        # 只隐藏画布内应用：画布中的 A 隐藏，未加入画布的 B 在主桌面显示
        node = engine.add_canvas_node(a)
        self.assertEqual(node["label"], "A")
        engine.launch_slot(b)
        self.assertEqual(fake.hidden_flags[-1], False)
        launched_a = engine.launch_slot(a)
        self.assertEqual(fake.hidden_flags[-1], True)
        self.assertIn("hidden", launched_a)
        engine.stop_slot(a)
        engine.stop_slot(b)
        # 全部隐藏：未加入画布的 B 也进隐藏桌面
        self.assertEqual(engine.set_hidden_mode("all"), {"hidden_mode": "all", "hidden_desktop": True})
        self.assertTrue(engine.hidden_desktop_enabled())
        engine.launch_slot(b)
        self.assertEqual(fake.hidden_flags[-1], True)
        engine.stop_slot(b)
        # 关闭：画布内的 A 也在主桌面启动
        self.assertEqual(engine.set_hidden_mode("off"), {"hidden_mode": "off", "hidden_desktop": False})
        self.assertEqual(engine.hidden_mode(), "off")
        self.assertFalse(engine.hidden_desktop_enabled())
        launched_plain = engine.launch_slot(a)
        self.assertEqual(fake.hidden_flags[-1], False)
        self.assertNotIn("hidden", launched_plain)
        engine.stop_slot(a)
        with self.assertRaises(EngineError):
            engine.set_hidden_mode("bogus")

    def test_off_mode_does_not_migrate_canvas_nodes(self):
        fake = FakeL2()
        engine = Engine(self.state, demo=False, l2_provider=fake, seed_demo=False)
        engine.set_hidden_mode("off")
        ids = engine.create_slots(self.source, [{"label": "C", "tier": "L2"}])
        engine.prepare_slot(ids[0])
        engine.launch_slot(ids[0])
        self.assertEqual(fake.hidden_flags, [False])
        node = engine.add_canvas_node(ids[0])
        self.assertEqual(fake.hidden_flags, [False])
        self.assertFalse(node.get("hidden_desktop"))
        self.assertEqual(engine.ensure_all_canvas_hidden(), [])
        self.assertEqual(engine.rehide_visible_canvas_windows(), [])

    def test_legacy_flag_maps_to_modes_and_old_setter_still_works(self):
        engine = Engine(self.state, demo=False, l2_provider=FakeL2(), seed_demo=False)
        with engine.lock:
            engine.store.data["settings"]["hidden_desktop"] = True
            engine.store.data["settings"].pop("hidden_mode", None)
            engine._persist_locked()
        self.assertEqual(engine.hidden_mode(), "all")
        engine.set_hidden_desktop(False)
        self.assertEqual(engine.hidden_mode(), "canvas")
        self.assertEqual(engine.set_hidden_desktop(True), {"hidden_desktop": True})
        self.assertEqual(engine.hidden_mode(), "all")

    def test_connect_application_launches_into_hidden_desktop(self):
        engine = Engine(self.state, demo=False, l2_provider=FakeL2(), seed_demo=False)
        exe = (self.base / "DemoApp.exe").resolve()
        exe.write_bytes(b"MZ")
        fake_hidden = {
            "desktop": "BdAgentDesk-win-demo",
            "port": 1234,
            "token": "t",
            "agentPid": 11,
            "appPid": 22,
            "infoFile": "i",
            "exe": str(exe),
            "workDir": str(self.base),
        }
        win = {"pid": 22, "hwnd": 99, "title": "DemoApp", "exe": str(exe)}
        with mock.patch("core.engine.winwindows.list_windows", return_value=[]), \
             mock.patch("core.engine.host_hidden.launch", return_value=dict(fake_hidden)) as launch, \
             mock.patch("core.engine.host_hidden.wait_hidden_window", return_value=win), \
             mock.patch("core.engine.host_hidden.process_birth", return_value="123"):
            node = engine.connect_application(str(exe), name="演示应用")
        launch.assert_called_once()
        self.assertEqual(node["label"], "演示应用")
        self.assertTrue(node["window"]["hidden_desktop"])
        self.assertTrue(node["window"]["hidden"]["desktop"].startswith("BdAgentDesk-"))
        self.assertTrue(node["hidden_desktop"])
        self.assertIn(node["id"], [n["id"] for n in engine.snapshot()["canvas"]["nodes"]])
        # 重复选择：已在画布，不重复启动
        with mock.patch("core.engine.winwindows.list_windows", return_value=[]), \
             mock.patch("core.engine.host_hidden.launch") as launch2, \
             mock.patch("core.engine.hidden_desktop.slot_endpoint", return_value={"host": "127.0.0.1", "port": 1234, "token": "t"}), \
             mock.patch("core.engine.hidden_desktop.call", return_value={"windows": [{"pid": 22, "exe": str(exe), "hwnd": 99}]}):
            again = engine.connect_application(str(exe), name="演示应用")
        launch2.assert_not_called()
        self.assertTrue(again.get("already_present"))

    def test_connect_application_visible_when_hidden_mode_off(self):
        engine = Engine(self.state, demo=False, l2_provider=FakeL2(), seed_demo=False)
        engine.set_hidden_mode("off")
        exe = (self.base / "VisibleApp.exe").resolve()
        exe.write_bytes(b"MZ")
        info = {"pid": 55, "hwnd": 77, "title": "Visible", "exe": str(exe), "birth": "9"}
        with mock.patch("core.engine.winwindows.list_windows", return_value=[]), \
             mock.patch("core.engine.host_hidden.launch_visible", return_value=info) as lv, \
             mock.patch("core.engine.host_hidden.launch") as lh:
            node = engine.connect_application(str(exe), name="可见应用")
        lv.assert_called_once()
        lh.assert_not_called()
        self.assertFalse(node["window"]["hidden_desktop"])
        self.assertTrue(node["window"].get("force_visible"))
        self.assertEqual(node["window"]["pid"], 55)

    def test_connect_application_rejects_missing_exe(self):
        engine = Engine(self.state, demo=False, l2_provider=FakeL2(), seed_demo=False)
        with self.assertRaises(EngineError):
            engine.connect_application(str(self.base / "nope.exe"))
        demo = Engine(self.base / "demo.json", demo=True, demo_delay=0, seed_demo=False)
        exe = self.base / "SomeApp.exe"
        exe.write_bytes(b"MZ")
        with self.assertRaises(EngineError):
            demo.connect_application(str(exe))

    def test_remove_canvas_node_cleans_legacy_hidden_instance(self):
        engine = Engine(self.state, demo=False, l2_provider=FakeL2(), seed_demo=False)
        exe = (self.base / "Codex.exe").resolve()
        exe.write_bytes(b"MZ")
        window = {
            "id": "win-legacyhidden",
            "pid": 700,
            "hwnd": 800,
            "birth": "b700",
            "tier": "直连",
            "letter": "窗",
            "status": "running",
            "label": "Codex",
            "app_name": "Codex",
            "exe": str(exe),
            "title": "Codex",
            "hidden_desktop": False,
            "force_visible": True,
        }
        node = engine.add_canvas_node("win-legacyhidden", window=window, _skip_hidden_migrate=True)
        fake_saved = {
            "desktop": "BdAgentDesk-win-legacyhidden",
            "port": 22334,
            "token": "tk",
            "agentPid": 11,
            "appPid": 22,
            "windowPid": 22,
            "infoFile": "x",
            "exe": str(exe),
            "workDir": str(exe.parent),
            "host": True,
        }
        # 元数据里已无 hidden 端点，但磁盘上仍留有存活的隐藏桌面实例：移出画布时必须清理
        with mock.patch("core.engine.hidden_desktop.slot_endpoint", return_value=None), \
             mock.patch("core.engine.host_hidden.load_saved", return_value=fake_saved) as load, \
             mock.patch("core.engine.host_hidden.stop") as stop:
            removed = engine.remove_canvas_node(node_id=node["id"])
        self.assertEqual(removed["id"], node["id"])
        load.assert_called_once_with("win-legacyhidden")
        stop.assert_called_once_with(fake_saved, kill_app=True)
        self.assertEqual(engine.snapshot()["canvas"]["nodes"], [])
        self.assertTrue(
            any("已关闭隐藏桌面中的直连窗口实例「Codex」" in it["message"] for it in engine.snapshot()["logs"])
        )
        # 普通主桌面可见节点（磁盘上没有遗留隐藏实例）：移出画布不误杀正在运行的进程
        node2 = engine.add_canvas_node("win-cleanvisible", window=dict(window, id="win-cleanvisible"), _skip_hidden_migrate=True)
        with mock.patch("core.engine.hidden_desktop.slot_endpoint", return_value=None), \
             mock.patch("core.engine.host_hidden.load_saved", return_value=None), \
             mock.patch("core.engine.host_hidden.stop") as stop2:
            engine.remove_canvas_node(node_id=node2["id"])
        stop2.assert_not_called()

    def test_installed_apps_catalog(self):
        from core import appcatalog

        apps = appcatalog.list_installed_apps(refresh=True)
        self.assertIsInstance(apps, list)
        if os.name == "nt":
            self.assertTrue(all(a["exe"].lower().endswith(".exe") for a in apps))
            self.assertTrue(all(Path(a["exe"]).is_file() for a in apps[:10]))
            self.assertTrue(all(a["name"] for a in apps[:10]))
            # 目录里不应出现 BuddyDock 自身
            self.assertFalse(any("buddydock" in a["exe"].lower() for a in apps))


if __name__ == "__main__":
    unittest.main()
