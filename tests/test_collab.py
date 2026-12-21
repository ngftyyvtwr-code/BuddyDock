"""多 Agent 协作模式测试：五种模式状态机、校验、持久化，以及中转工具 / HTTP / 只读保护。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import collab  # noqa: E402
from core.bridge import (  # noqa: E402
    BridgeError,
    BridgeHttpServer,
    BridgeService,
    TOOL_NAMES,
    handle_mcp_message,
)
from core.engine import Engine, EngineError  # noqa: E402

SOURCE = {
    "name": "WorkBuddy",
    "root": r"C:\Program Files\WorkBuddy",
    "exe": "WorkBuddy.exe",
    "kind": "directory",
    "raw_path": "x",
}


class CollabBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        self.ids = self.engine.create_slots(
            SOURCE,
            [{"label": "开发 A", "tier": "L2"}, {"label": "审查 B", "tier": "L2"}, {"label": "第三 C", "tier": "L2"}],
        )
        self.engine.register_template("Win11-Base", "测试模板")
        for sid in self.ids:
            self.engine.prepare_slot(sid)
        self.nodes = [self.engine.add_canvas_node(sid)["id"] for sid in self.ids]

    def tearDown(self):
        self.tmp.cleanup()


class CollabModeMetaTests(unittest.TestCase):
    def test_five_modes_and_required_fields(self):
        modes = collab.mode_list()
        self.assertEqual([m["id"] for m in modes], list(collab.MODE_ORDER))
        self.assertEqual(
            [(m["id"], m["name"], m["en"]) for m in modes],
            [
                ("parallel", "并行开发", "Parallel Development"),
                ("handoff", "接手开发", "Sequential Handoff"),
                ("review", "审查与迭代", "Review & Iteration"),
                ("delegation", "委派协作", "Delegation"),
                ("ensemble", "聚合与决策", "Ensemble & Evaluation"),
            ],
        )
        for meta in modes:
            for key in ("tag", "when", "goal", "key", "risk", "roles", "node_roles", "steps_preview", "color", "soft", "text"):
                self.assertTrue(meta.get(key), f"{meta['id']} 缺少 {key}")
            self.assertGreaterEqual(meta["min_nodes"], 2)
            self.assertLessEqual(meta["max_nodes"], collab.MAX_NODES)
        # 图中给出的五个风险 / 关键点必须保留
        by_id = {m["id"]: m for m in modes}
        self.assertIn("整合冲突", by_id["parallel"]["risk"])
        self.assertIn("Context 交接", by_id["handoff"]["key"])
        self.assertIn("验收标准", by_id["review"]["key"])
        self.assertIn("委派范围", by_id["delegation"]["key"])
        self.assertIn("资源重复消耗", by_id["ensemble"]["risk"])
        self.assertTrue(by_id["ensemble"]["supports_judge"])
        self.assertFalse(by_id["parallel"]["supports_judge"])
        # 返回副本，修改不会污染模块常量
        modes[0]["name"] = "被改"
        self.assertEqual(collab.mode_list()[0]["name"], "并行开发")
        with self.assertRaises(collab.CollabError):
            collab.normalize_mode("nope")


class ParallelModeTests(CollabBase):
    def test_parallel_workers_then_integrator(self):
        run = self.engine.collab_create("parallel", "并行实现前后端两个模块", self.nodes[:3], auto_start=True)
        self.assertEqual(run["status"], "running")
        self.assertEqual([s["role"] for s in run["steps"]], ["worker", "worker", "worker", "integrator"])
        self.assertEqual([s["status"] for s in run["steps"]], ["active", "active", "active", "pending"])
        self.assertEqual(run["steps"][3]["node_id"], self.nodes[0])
        self.assertEqual(run["steps"][3]["depends_on"], ["s1", "s2", "s3"])
        rid = run["id"]
        # 多个步骤同时进行时必须指定 step_id
        with self.assertRaises(EngineError):
            self.engine.collab_complete(rid, output="只完成一个")
        self.engine.collab_complete(rid, "s1", output="模块 1 完成")
        mid = self.engine.collab_get(rid)
        self.assertEqual(mid["status"], "running")
        self.assertEqual(mid["steps"][3]["status"], "pending")
        with self.assertRaises(EngineError):
            self.engine.collab_complete(rid, "s4", output="前置未完成不能整合")
        self.engine.collab_complete(rid, "s2", output="模块 2 完成")
        mid2 = self.engine.collab_get(rid)
        self.assertEqual(mid2["steps"][3]["status"], "pending")
        self.engine.collab_complete(rid, "s3", output="模块 3 完成")
        after = self.engine.collab_get(rid)
        self.assertEqual(after["steps"][3]["status"], "active")
        self.assertEqual(after["progress"]["active"], ["s4"])
        done = self.engine.collab_complete(rid, "s4", output="已整合三方交付，冲突已按接口契约处理")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["result"]["decision"], "completed")
        self.assertIn("已整合", done["result"]["summary"])
        self.assertEqual(done["progress"]["done"], 4)
        with self.assertRaises(EngineError):
            self.engine.collab_complete(rid, "s4", output="重复完成")


class HandoffModeTests(CollabBase):
    def test_handoff_sequential(self):
        run = self.engine.collab_create("handoff", "先设计接口，再实现页面，最后补测试", self.nodes[:3], auto_start=True)
        self.assertEqual([s["status"] for s in run["steps"]], ["active", "pending", "pending"])
        self.assertEqual(run["steps"][1]["depends_on"], ["s1"])
        self.assertEqual(run["steps"][2]["depends_on"], ["s2"])
        rid = run["id"]
        self.engine.collab_complete(rid, output="阶段 1 完成：接口草案与字段约定已写入 docs/api.md；下一步实现页面。")
        mid = self.engine.collab_get(rid)
        self.assertEqual([s["status"] for s in mid["steps"]], ["done", "active", "pending"])
        self.assertIn("docs/api.md", mid["steps"][0]["output"])
        self.engine.collab_complete(rid, "s2", output="页面已对接接口；下一步只需补端到端测试。")
        mid2 = self.engine.collab_get(rid)
        self.assertEqual([s["status"] for s in mid2["steps"]], ["done", "done", "active"])
        done = self.engine.collab_complete(rid, "s3", output="端到端测试补齐并全部通过")
        self.assertEqual(done["status"], "done")


class ReviewModeTests(CollabBase):
    def test_review_pass(self):
        run = self.engine.collab_create("review", "审查登录模块输入校验", self.nodes[:2], auto_start=True)
        rid = run["id"]
        self.assertEqual([s["role"] for s in run["steps"]], ["author", "reviewer"])
        self.assertEqual(run["max_rounds"], 3)
        self.engine.collab_complete(rid, "s1", output="已实现校验并补单测")
        mid = self.engine.collab_get(rid)
        self.assertEqual(mid["steps"][1]["status"], "active")
        with self.assertRaises(EngineError):
            self.engine.collab_complete(rid, "s2", output="没写结论")  # 必须 decision=pass/fail
        done = self.engine.collab_complete(rid, "s2", output="符合验收标准", decision="pass")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["result"]["decision"], "pass")
        self.assertEqual(len(done["steps"]), 2)

    def test_review_fail_loops_then_blocked_and_manual_resolution(self):
        run = self.engine.collab_create("review", "审查支付回调签名校验", self.nodes[:2], max_rounds=2, auto_start=True)
        rid = run["id"]
        self.engine.collab_complete(rid, "s1", output="第 1 版实现")
        r1 = self.engine.collab_complete(rid, "s2", output="缺少时间戳校验", decision="fail")
        self.assertTrue(r1["next_round"])
        self.assertEqual(r1["status"], "running")
        self.assertEqual(len(r1["steps"]), 4)
        self.assertEqual([s["role"] for s in r1["steps"]], ["author", "reviewer", "author", "reviewer"])
        self.assertEqual([s["status"] for s in r1["steps"]], ["done", "done", "active", "pending"])
        self.assertEqual(r1["round"], 2)
        self.assertEqual(r1["steps"][2]["round"], 2)
        self.assertIn("缺少时间戳校验", r1["steps"][2]["instruction"])
        self.engine.collab_complete(rid, "s3", output="第 2 版实现：补上时间戳校验")
        r2 = self.engine.collab_complete(rid, "s4", output="仍有重放窗口问题", decision="fail")
        self.assertEqual(r2["status"], "blocked")
        self.assertEqual(r2["result"]["decision"], "blocked")
        self.assertEqual(len(r2["steps"]), 4)
        # 待人工裁决：必须传 accept / reject
        with self.assertRaises(EngineError):
            self.engine.collab_complete(rid, output="随便写", decision="maybe")
        accepted = self.engine.collab_complete(rid, output="风险可接受，按当前实现上线", decision="accept")
        self.assertEqual(accepted["status"], "done")
        self.assertEqual(accepted["result"]["decision"], "accepted")
        self.assertIn("人工裁决", accepted["result"]["note"])
        self.assertEqual(accepted["result"]["summary"], "风险可接受，按当前实现上线")

    def test_review_blocked_reject(self):
        run = self.engine.collab_create("review", "审查迁移脚本", self.nodes[:2], max_rounds=1, auto_start=True)
        rid = run["id"]
        self.engine.collab_complete(rid, "s1", output="迁移脚本 v1")
        blocked = self.engine.collab_complete(rid, "s2", output="不可回滚", decision="fail")
        self.assertEqual(blocked["status"], "blocked")
        rejected = self.engine.collab_complete(rid, decision="reject", output="打回重做")
        self.assertEqual(rejected["status"], "done")
        self.assertEqual(rejected["result"]["decision"], "rejected")


class DelegationModeTests(CollabBase):
    def test_delegation_plan_workers_merge(self):
        run = self.engine.collab_create("delegation", "调研并落地日志脱敏方案", self.nodes[:3], auto_start=True)
        rid = run["id"]
        self.assertEqual([s["role"] for s in run["steps"]], ["lead-plan", "worker", "worker", "lead-merge"])
        self.assertEqual([s["status"] for s in run["steps"]], ["active", "pending", "pending", "pending"])
        self.engine.collab_complete(rid, "s1", output="A 负责整理敏感字段清单，B 负责实现脱敏函数并补测")
        mid = self.engine.collab_get(rid)
        self.assertEqual([s["status"] for s in mid["steps"]], ["done", "active", "active", "pending"])
        self.engine.collab_complete(rid, "s2", output="敏感字段清单：手机号、邮箱、token")
        self.engine.collab_complete(rid, "s3", output="脱敏函数与 8 条测试已完成")
        mid2 = self.engine.collab_get(rid)
        self.assertEqual([s["status"] for s in mid2["steps"]], ["done", "done", "done", "active"])
        done = self.engine.collab_complete(rid, "s4", output="已汇总并合入主分支")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["steps"][3]["node_id"], self.nodes[0])


class EnsembleModeTests(CollabBase):
    def test_ensemble_with_judge_node(self):
        run = self.engine.collab_create(
            "ensemble", "选型：本地缓存用 SQLite 还是文件索引", self.nodes[:2], judge_node_id=self.nodes[2], auto_start=True
        )
        rid = run["id"]
        self.assertEqual([s["role"] for s in run["steps"]], ["proposer", "proposer", "evaluator"])
        self.assertEqual([s["status"] for s in run["steps"]], ["active", "active", "pending"])
        self.assertEqual(run["steps"][2]["node_id"], self.nodes[2])
        self.assertEqual(run["judge"]["node_id"], self.nodes[2])
        self.engine.collab_complete(rid, "s1", output="方案一：SQLite，事务可靠但依赖重")
        self.engine.collab_complete(rid, "s2", output="方案二：文件索引，实现简单但并发弱")
        mid = self.engine.collab_get(rid)
        self.assertEqual(mid["steps"][2]["status"], "active")
        done = self.engine.collab_complete(rid, "s3", output="并发写入是核心诉求，SQLite 更稳", decision="采用方案一")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["result"]["decision"], "采用方案一")
        self.assertIn("SQLite", done["result"]["summary"])

    def test_ensemble_without_judge_uses_human_placeholder(self):
        run = self.engine.collab_create("ensemble", "比较两种架构", self.nodes[:2], auto_start=True)
        self.assertIsNone(run["judge"])
        ev = run["steps"][2]
        self.assertEqual(ev["node_id"], "")
        self.assertEqual(ev["node_label"], "")
        self.assertIn("主 Agent / 用户", ev["title"])
        self.engine.collab_complete(run["id"], "s1", output="方案 A")
        self.engine.collab_complete(run["id"], "s2", output="方案 B")
        done = self.engine.collab_complete(run["id"], "s3", output="选 A，改动面更小")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["result"]["decision"], "已评估")
        view = self.engine.collab_get(run["id"])
        self.assertTrue(view["steps"][2]["node_exists"])

    def test_judge_must_be_distinct(self):
        with self.assertRaises(EngineError):
            self.engine.collab_create("ensemble", "x", self.nodes[:2], judge_node_id=self.nodes[0])
        with self.assertRaises(EngineError):
            self.engine.collab_create("parallel", "x", self.nodes[:2], judge_node_id=self.nodes[2])
        with self.assertRaises(EngineError):
            self.engine.collab_create("ensemble", "x", self.nodes[:2], judge_node_id="cv-missing")


class ValidationAndLifecycleTests(CollabBase):
    def test_create_validation_and_unknowns(self):
        with self.assertRaises(EngineError):
            self.engine.collab_create("unknown", "任务", self.nodes[:2])
        with self.assertRaises(EngineError):
            self.engine.collab_create("parallel", "", self.nodes[:2])
        with self.assertRaises(EngineError):
            self.engine.collab_create("parallel", "任务", [self.nodes[0]])  # 少于 2 个
        with self.assertRaises(EngineError):
            self.engine.collab_create("parallel", "任务", [self.nodes[0], self.nodes[0]])  # 重复
        with self.assertRaises(EngineError):
            self.engine.collab_create("review", "任务", self.nodes[:3])  # 审查只支持 2 个
        with self.assertRaises(EngineError):
            self.engine.collab_create("parallel", "任务", [self.nodes[0], "cv-nope"])
        with self.assertRaises(EngineError):
            self.engine.collab_create("parallel", "任务", [self.nodes[0], 123])
        with self.assertRaises(EngineError):
            self.engine.collab_create("review", "任务", self.nodes[:2], max_rounds=9)
        with self.assertRaises(EngineError):
            self.engine.collab_create("parallel", "任务", "not-a-list")
        self.assertEqual(self.engine.collab_items(), [])

    def test_draft_start_cancel_done_guards(self):
        run = self.engine.collab_create("parallel", "临时任务", self.nodes[:2], title="自定义标题")
        self.assertEqual(run["title"], "自定义标题")
        self.assertEqual(run["status"], "draft")
        rid = run["id"]
        with self.assertRaises(EngineError):
            self.engine.collab_complete(rid, output="未开始不能完成")
        started = self.engine.collab_start(rid)
        self.assertEqual(started["status"], "running")
        with self.assertRaises(EngineError):
            self.engine.collab_start(rid)  # 不能重复开始
        cancelled = self.engine.collab_cancel(rid)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertTrue(all(s["status"] in ("skipped",) for s in cancelled["steps"]))
        with self.assertRaises(EngineError):
            self.engine.collab_complete(rid, "s1", output="已取消不能完成")
        with self.assertRaises(EngineError):
            self.engine.collab_cancel(rid)

    def test_default_title_and_hints(self):
        run = self.engine.collab_create("handoff", "第一行任务\n第二行细节", self.nodes[:2])
        self.assertEqual(run["title"], "第一行任务")
        self.assertIn("start", run["hint"])
        started = self.engine.collab_start(run["id"])
        self.assertIn("s1", started["hint"])
        long_title = self.engine.collab_create("handoff", "x" * 40 + "\n细节", self.nodes[:2])["title"]
        self.assertLessEqual(len(long_title), 80)

    def test_cancel_finishes_and_remove(self):
        run = self.engine.collab_create("handoff", "要删除的任务", self.nodes[:2], auto_start=True)
        removed = self.engine.collab_remove(run["id"])
        self.assertEqual(removed["id"], run["id"])
        self.assertEqual(self.engine.collab_items(), [])
        with self.assertRaises(EngineError):
            self.engine.collab_remove(run["id"])
        with self.assertRaises(EngineError):
            self.engine.collab_get("cl-missing")
        # 取消后仍可删除；完成后不能取消
        r2 = self.engine.collab_create("handoff", "完成后删除", self.nodes[:2], auto_start=True)
        self.engine.collab_complete(r2["id"], "s1", output="a")
        self.assertEqual(self.engine.collab_complete(r2["id"], "s2", output="b")["status"], "done")
        with self.assertRaises(EngineError):
            self.engine.collab_cancel(r2["id"])
        self.engine.collab_remove(r2["id"])

    def test_persistence_and_node_liveness(self):
        run = self.engine.collab_create("review", "持久化测试", self.nodes[:2], auto_start=True)
        rid = run["id"]
        self.engine.collab_complete(rid, "s1", output="产出摘要")
        reopened = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        got = reopened.collab_get(rid)
        self.assertEqual(got["status"], "running")
        self.assertEqual(got["steps"][0]["output"], "产出摘要")
        self.assertEqual(got["steps"][1]["status"], "active")
        self.assertEqual(got["mode_meta"]["name"], "审查与迭代")
        self.assertTrue(all(s["node_exists"] for s in got["steps"]))
        # 移出画布后任务仍保留，视图标记节点不存在
        reopened.remove_canvas_node(node_id=self.nodes[1])
        after = reopened.collab_get(rid)
        self.assertFalse(after["steps"][1]["node_exists"])
        self.assertTrue(after["steps"][0]["node_exists"])
        # 移出的节点不影响继续记录交付
        done = reopened.collab_complete(rid, "s2", output="补审通过", decision="pass")
        self.assertEqual(done["status"], "done")

    def test_trim_keeps_unfinished_runs(self):
        runs = []
        base = self.engine.collab_create("handoff", "长期任务", self.nodes[:2], auto_start=True)
        for i in range(collab.MAX_RUNS + 5):
            r = self.engine.collab_create("handoff", f"短任务 {i}", self.nodes[:2])
            self.engine.collab_cancel(r["id"])
            runs.append(r["id"])
        items = self.engine.collab_items()
        self.assertLessEqual(len(items), collab.MAX_RUNS)
        ids = [r["id"] for r in items]
        self.assertIn(base["id"], ids)  # 未结束的保留
        self.assertIn(runs[-1], ids)  # 最新结束的保留
        self.assertNotIn(runs[0], ids)

    def test_old_state_without_collab_migrates(self):
        data = json.loads(self.state.read_text(encoding="utf-8"))
        data.pop("collab", None)
        self.state.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        reopened = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        reopened.collab_create("handoff", "迁移后的新任务", self.nodes[:2])
        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["collab"]["runs"]), 1)
        # 损坏的 collab 结构被清洗
        data = json.loads(self.state.read_text(encoding="utf-8"))
        data["collab"] = {"runs": [{"id": "cl-bad", "mode": "nope"}, "junk", {"id": "cl-ok", "mode": "parallel", "status": "weird", "steps": "bad"}]}
        self.state.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        again = Engine(self.state, demo=True, demo_delay=0, seed_demo=False)
        items = again.collab_items()
        self.assertEqual([r["id"] for r in items], ["cl-ok"])
        self.assertEqual(items[0]["status"], "draft")
        self.assertEqual(items[0]["steps"], [])

    def test_demo_seed_contains_collab_showcase(self):
        with tempfile.TemporaryDirectory() as td:
            engine = Engine(Path(td) / "state.json", demo=True, demo_delay=0, seed_demo=True)
            items = engine.collab_items()
            self.assertEqual(len(items), 2)
            self.assertEqual({i["mode"] for i in items}, {"parallel", "review"})
            by_mode = {i["mode"]: i for i in items}
            self.assertEqual(by_mode["parallel"]["status"], "running")
            self.assertEqual(by_mode["parallel"]["progress"]["active"], ["s1", "s2"])
            self.assertEqual(by_mode["review"]["status"], "done")
            self.assertEqual(by_mode["review"]["result"]["decision"], "pass")
            node_ids = {c["id"] for c in engine.canvas_items()}
            self.assertEqual({n["node_id"] for n in by_mode["parallel"]["nodes"]}, node_ids)
            self.assertTrue(all(s["node_exists"] for s in by_mode["parallel"]["steps"]))
            engine.reset_demo()
            items2 = engine.collab_items()
            self.assertEqual(len(items2), 2)
            self.assertEqual([i["mode"] for i in items2], ["parallel", "review"])


class CollabBridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.engine = Engine(self.state, demo=True, demo_delay=0, seed_demo=True)
        self.service = BridgeService(self.engine)
        self.nodes = [n["id"] for n in self.service.call_tool("buddydock_canvas", {})["nodes"]]

    def tearDown(self):
        self.tmp.cleanup()

    def test_tool_registered_and_status_summary(self):
        self.assertIn("buddydock_collab", TOOL_NAMES)
        spec = next(t for t in self.service.list_tools() if t["name"] == "buddydock_collab")
        self.assertEqual(
            spec["inputSchema"]["properties"]["action"]["enum"],
            ["modes", "list", "get", "create", "start", "complete", "cancel", "remove"],
        )
        status = self.service.call_tool("buddydock_status", {"include_logs": False})
        self.assertEqual(status["collab"]["count"], 2)
        self.assertEqual(status["collab"]["running"], 1)
        self.assertEqual(status["collab"]["done"], 1)
        self.assertEqual(status["collab"]["modes"], list(collab.MODE_ORDER))
        # 画布节点自动绑定的槽位工具包含协作工具
        canvas = self.service.call_tool("buddydock_canvas", {})
        self.assertTrue(all("buddydock_collab" in n["mcp"]["slot_tools"] for n in canvas["nodes"]))

    def test_modes_list_get(self):
        modes = self.service.call_tool("buddydock_collab", {"action": "modes"})
        self.assertEqual(modes["count"], 5)
        self.assertEqual(modes["modes"][3]["name"], "委派协作")
        listed = self.service.call_tool("buddydock_collab", {"action": "list"})
        self.assertEqual(listed["count"], 2)
        self.assertEqual(len(listed["modes"]), 5)
        run_id = listed["runs"][0]["id"]
        got = self.service.call_tool("buddydock_collab", {"action": "get", "run_id": run_id})
        self.assertEqual(got["run"]["id"], run_id)
        self.assertIn("status_meta", got["run"])
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_collab", {"action": "get", "run_id": "cl-missing"})
        self.assertEqual(ctx.exception.code, "not_found")
        self.assertEqual(ctx.exception.status, 404)

    def test_create_start_complete_cancel_remove_flow(self):
        created = self.service.call_tool(
            "buddydock_collab",
            {"action": "create", "mode": "ensemble", "task": "选型：用 A 还是 B", "node_ids": self.nodes, "title": "选型会"},
        )
        run = created["run"]
        self.assertEqual(run["status"], "draft")
        self.assertEqual(run["title"], "选型会")
        rid = run["id"]
        started = self.service.call_tool("buddydock_collab", {"action": "start", "run_id": rid})
        self.assertEqual(started["run"]["status"], "running")
        self.assertEqual(started["changed"], "start")
        step = self.service.call_tool(
            "buddydock_collab", {"action": "complete", "run_id": rid, "step_id": "s1", "output": "方案 A：更简单"}
        )
        self.assertEqual(step["changed"], "complete")
        self.assertEqual(step["step"]["status"], "done")
        self.assertEqual(step["run"]["status"], "running")
        self.service.call_tool("buddydock_collab", {"action": "complete", "run_id": rid, "step_id": "s2", "output": "方案 B：扩展强"})
        # 省略 step_id 时自动取唯一进行中的步骤
        done = self.service.call_tool(
            "buddydock_collab", {"action": "complete", "run_id": rid, "output": "选 A", "decision": "方案 A"}
        )
        self.assertEqual(done["run"]["status"], "done")
        self.assertEqual(done["run"]["result"]["decision"], "方案 A")
        # 删除必须 confirm=true
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_collab", {"action": "remove", "run_id": rid})
        self.assertEqual(ctx.exception.code, "confirmation_required")
        removed = self.service.call_tool("buddydock_collab", {"action": "remove", "run_id": rid, "confirm": True})
        self.assertEqual(removed["removed"]["id"], rid)
        self.assertEqual(removed["count"], 2)
        # 取消
        r2 = self.service.call_tool(
            "buddydock_collab", {"action": "create", "mode": "parallel", "task": "取消测试", "node_ids": self.nodes}
        )["run"]["id"]
        cancelled = self.service.call_tool("buddydock_collab", {"action": "cancel", "run_id": r2})
        self.assertEqual(cancelled["run"]["status"], "cancelled")

    def test_bridge_argument_validation(self):
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_collab", {"action": "create", "mode": "parallel", "task": "x", "node_ids": "cv-1"})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_collab", {"action": "create", "mode": "parallel", "task": "x", "node_ids": [""]})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_collab", {"action": "create", "mode": "parallel", "task": "x", "node_ids": self.nodes, "max_rounds": 99})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_collab", {"action": "create", "mode": "nope", "task": "x", "node_ids": self.nodes})
        self.assertEqual(ctx.exception.code, "engine_error")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_collab", {"action": "complete", "run_id": "cl-x", "output": 123})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_collab", {"action": "explode"})
        self.assertEqual(ctx.exception.code, "invalid_args")
        with self.assertRaises(BridgeError) as ctx:
            self.service.call_tool("buddydock_collab", {"action": "get"})
        self.assertEqual(ctx.exception.code, "invalid_args")

    def test_read_only_blocks_mutations_but_allows_reads(self):
        ro = BridgeService(self.engine, read_only=True)
        self.assertEqual(ro.call_tool("buddydock_collab", {"action": "list"})["count"], 2)
        self.assertEqual(ro.call_tool("buddydock_collab", {"action": "modes"})["count"], 5)
        run_id = ro.call_tool("buddydock_collab", {"action": "list"})["runs"][0]["id"]
        self.assertEqual(ro.call_tool("buddydock_collab", {"action": "get", "run_id": run_id})["run"]["id"], run_id)
        for payload in (
            {"action": "create", "mode": "parallel", "task": "x", "node_ids": self.nodes},
            {"action": "start", "run_id": run_id},
            {"action": "complete", "run_id": run_id, "output": "x"},
            {"action": "cancel", "run_id": run_id},
            {"action": "remove", "run_id": run_id, "confirm": True},
        ):
            with self.assertRaises(BridgeError) as ctx:
                ro.call_tool("buddydock_collab", payload)
            self.assertEqual(ctx.exception.code, "read_only", payload)
            self.assertEqual(ctx.exception.status, 403)

    def test_mcp_tools_call_collab(self):
        call = handle_mcp_message(
            self.service,
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "buddydock_collab",
                    "arguments": {"action": "create", "mode": "review", "task": "审查测试", "node_ids": self.nodes, "auto_start": True},
                },
            },
        )
        result = call["result"]
        self.assertFalse(result["isError"])
        run = result["structuredContent"]["run"]
        self.assertEqual(run["status"], "running")
        self.assertEqual(run["steps"][0]["status"], "active")


class CollabHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = Engine(Path(self.tmp.name) / "state.json", demo=True, demo_delay=0, seed_demo=True)
        self.service = BridgeService(self.engine)
        self.server = BridgeHttpServer(self.service, host="127.0.0.1", port=0, token="test-token-collab")
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"
        self.token = "test-token-collab"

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

    def test_http_collab_endpoints(self):
        status, payload = self._request("GET", "/v1/collab")
        self.assertEqual(status, 401)
        status, payload = self._request("GET", "/v1/collab", token=self.token)
        self.assertEqual(status, 200)
        result = payload["result"]
        self.assertEqual(result["count"], 2)
        self.assertEqual(len(result["modes"]), 5)
        run_id = result["runs"][0]["id"]
        status, payload = self._request("GET", f"/v1/collab?action=get&run_id={run_id}", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["run"]["id"], run_id)
        status, payload = self._request("GET", "/v1/collab?action=modes", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["count"], 5)
        # GET 只允许只读动作：写动作不会被 GET 路由执行
        status, payload = self._request("GET", "/v1/collab?action=create", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["count"], 2)
        # POST /v1/call 可以推进协作任务
        nodes = [n["id"] for n in self.service.call_tool("buddydock_canvas", {})["nodes"]]
        status, payload = self._request(
            "POST",
            "/v1/call",
            {"tool": "buddydock_collab", "arguments": {"action": "create", "mode": "handoff", "task": "HTTP 创建", "node_ids": nodes, "auto_start": True}},
            token=self.token,
        )
        self.assertEqual(status, 200)
        created = payload["result"]["run"]
        status, payload = self._request(
            "POST",
            "/v1/call",
            {"tool": "buddydock_collab", "arguments": {"action": "complete", "run_id": created["id"], "step_id": "s1", "output": "阶段 1"}},
            token=self.token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["run"]["steps"][1]["status"], "active")
        # POST /v1/tools/<tool> 也可以
        status, payload = self._request("POST", "/v1/tools/buddydock_collab", {"action": "cancel", "run_id": created["id"]}, token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["run"]["status"], "cancelled")

    def test_http_read_only_rejects_collab_mutation(self):
        ro_engine = Engine(Path(self.tmp.name) / "ro.json", demo=True, demo_delay=0, seed_demo=True)
        ro = BridgeService(ro_engine, read_only=True)
        nodes = [n["id"] for n in ro.call_tool("buddydock_canvas", {})["nodes"]]
        with self.assertRaises(BridgeError) as ctx:
            ro.call_tool("buddydock_collab", {"action": "create", "mode": "handoff", "task": "x", "node_ids": nodes})
        self.assertEqual(ctx.exception.code, "read_only")


class CollabCliTests(unittest.TestCase):
    def test_cli_collab_commands(self):
        import contextlib
        import io
        import os

        import agent_bridge

        with tempfile.TemporaryDirectory() as td:
            state = str(Path(td) / "state.json")
            old = os.environ.get("BUDDYDOCK_STATE_PATH")
            os.environ["BUDDYDOCK_STATE_PATH"] = state
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    code = agent_bridge.main(["--demo", "collab", "modes"])
                self.assertEqual(code, 0)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    agent_bridge.main(["--demo", "collab", "list"])
                listed = json.loads(buf.getvalue())
                self.assertTrue(listed["ok"])
                runs = listed["result"]["runs"]
                parallel = next(r for r in runs if r["mode"] == "parallel")
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    agent_bridge.main(["--demo", "collab", "complete", parallel["id"], "--step", "s1", "--output", "子任务 1 完成"])
                done = json.loads(buf.getvalue())
                self.assertTrue(done["ok"])
                self.assertEqual(done["result"]["step"]["status"], "done")
                # 缺少 run_id 时返回参数错误
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    code = agent_bridge.main(["--demo", "collab", "start"])
                out = json.loads(buf.getvalue())
                self.assertEqual(code, 1)
                self.assertEqual(out["error"]["code"], "invalid_args")
            finally:
                if old is None:
                    os.environ.pop("BUDDYDOCK_STATE_PATH", None)
                else:
                    os.environ["BUDDYDOCK_STATE_PATH"] = old


if __name__ == "__main__":
    unittest.main()
