"""多 Agent 协作模式编排：并行开发 / 接手开发 / 审查与迭代 / 委派协作 / 聚合与决策。

纯数据与状态机模块：不读写状态文件、不依赖 UI / Win32。
Engine 在锁内调用它维护 ``store.data["collab"]["runs"]``；中转层（MCP / HTTP / CLI）与
界面「协作模式」页通过它推进步骤。设计参考「多 AI Agent 协同开发的五种设计模式」：

  1. 并行开发 Parallel Development：拆成相对独立的子任务，多个 Agent 同时执行，最后整合。
     适用于多模块功能开发与可独立完成的修正；目的是提升效率；风险是整合冲突。
  2. 接手开发 Sequential Handoff：一个 Agent 完成阶段性工作后由下一个 Agent 接手。
     适用于阶段性交接、模型切换、额度不足时接续；目的是维持连续性；关键是 Context 交接。
  3. 审查与迭代 Review & Iteration：一个 Agent 产出，另一个 Agent 独立审查、测试与回馈。
     适用于 Code Review、测试、安全审查；目的是提升品质；关键是明确验收标准。
  4. 委派协作 Delegation：主 Agent 掌握整体任务，按需要派局部工作给子 Agent。
     适用于资料查询、专项分析、局部执行；目的是能力互补；关键是委派范围清楚。
  5. 聚合与决策 Ensemble & Evaluation：多个 Agent 对同一问题各自提出方案，再比较评估。
     适用于架构选型、复杂问题、重大技术决策；目的是提升决策品质；风险是资源重复消耗。

本模块只编排流程、记录步骤与交付摘要，不代替任何 Agent 在本机执行任务。
"""

from __future__ import annotations

import copy
from datetime import datetime

MODE_ORDER = ("parallel", "handoff", "review", "delegation", "ensemble")
MAX_NODES = 8
MIN_NODES = 2
MAX_ROUNDS = 5
DEFAULT_MAX_ROUNDS = 3
MAX_RUNS = 30
MAX_TASK_CHARS = 4000
MAX_OUTPUT_CHARS = 4000
MAX_TITLE_CHARS = 80

RUN_STATUS = {
    "draft": {"label": "待开始", "fg": "#475569", "bg": "#EEF2F7", "dot": "#94A3B8"},
    "running": {"label": "进行中", "fg": "#1E43B8", "bg": "#EAF0FF", "dot": "#2F5BEA"},
    "blocked": {"label": "待人工裁决", "fg": "#A85B05", "bg": "#FFF3DE", "dot": "#D97706"},
    "done": {"label": "已完成", "fg": "#0B7A3B", "bg": "#E4F6EB", "dot": "#12A150"},
    "cancelled": {"label": "已取消", "fg": "#475569", "bg": "#EEF2F7", "dot": "#94A3B8"},
}

STEP_STATUS = {
    "pending": {"label": "待执行", "fg": "#64748B", "bg": "#F1F5F9", "dot": "#CBD5E1"},
    "active": {"label": "进行中", "fg": "#1E43B8", "bg": "#EAF0FF", "dot": "#2F5BEA"},
    "done": {"label": "已完成", "fg": "#0B7A3B", "bg": "#E4F6EB", "dot": "#12A150"},
    "skipped": {"label": "已跳过", "fg": "#64748B", "bg": "#F1F5F9", "dot": "#CBD5E1"},
}

ROLE_LABELS = {
    "worker": "执行",
    "integrator": "整合",
    "stage": "阶段",
    "author": "产出",
    "reviewer": "审查",
    "lead-plan": "主 Agent · 分派",
    "lead-merge": "主 Agent · 汇总",
    "proposer": "提案",
    "evaluator": "评估",
}

MODES: dict[str, dict] = {
    "parallel": {
        "id": "parallel",
        "name": "并行开发",
        "en": "Parallel Development",
        "tag": "同题分工 · 同时开工 · 最后整合",
        "when": "多模块功能开发、可独立完成的修正",
        "goal": "提升效率",
        "key": "独立子任务 + 整合环节",
        "risk": "整合冲突",
        "roles": "多个执行 Agent 各自完成一块独立子任务，第 1 个 Agent 兼任整合",
        "node_roles": ["执行 Agent 1（兼任整合）", "执行 Agent 2", "执行 Agent 3 …（2–8 个）"],
        "min_nodes": 2,
        "max_nodes": MAX_NODES,
        "supports_judge": False,
        "steps_preview": ["每个执行 Agent 一步子任务（同时进行）", "全部完成后由第 1 个 Agent 整合交付"],
        "color": "#2F5BEA",
        "soft": "#EAF0FF",
        "text": "#1E43B8",
    },
    "handoff": {
        "id": "handoff",
        "name": "接手开发",
        "en": "Sequential Handoff",
        "tag": "阶段接力 · 写下交接上下文",
        "when": "阶段性交接、模型切换、额度不足时接续",
        "goal": "维持连续性",
        "key": "Context 交接",
        "risk": "交接信息丢失",
        "roles": "按顺序排列的多个 Agent，每个 Agent 完成一个阶段后交给下一个",
        "node_roles": ["阶段 1 执行 Agent", "阶段 2 接手 Agent", "阶段 3 …（按顺序）"],
        "min_nodes": 2,
        "max_nodes": MAX_NODES,
        "supports_judge": False,
        "steps_preview": ["阶段 1 → 阶段 2 → … 依次进行", "每一步都要写清交接摘要（目标 / 已完成 / 待办 / 注意事项）"],
        "color": "#6B4EE6",
        "soft": "#F0ECFF",
        "text": "#5336C7",
    },
    "review": {
        "id": "review",
        "name": "审查与迭代",
        "en": "Review & Iteration",
        "tag": "一个产出 · 另一个独立审查 · 不通过就退回",
        "when": "Code Review、测试、安全审查",
        "goal": "提升品质",
        "key": "明确验收标准",
        "risk": "审查标准模糊",
        "roles": "第 1 个 Agent 负责产出，第 2 个 Agent 独立审查；审查不通过自动进入下一轮修正",
        "node_roles": ["开发 Agent（产出与修正）", "审查 Agent（独立审查）"],
        "min_nodes": 2,
        "max_nodes": 2,
        "supports_judge": False,
        "steps_preview": ["开发 Agent 产出 → 审查 Agent 独立审查（pass / fail）", "fail 且未超过轮次上限 → 自动追加「修正 → 复审」下一轮", "用满轮次仍 fail → 标记「待人工裁决」"],
        "color": "#D97706",
        "soft": "#FFF3DE",
        "text": "#A85B05",
    },
    "delegation": {
        "id": "delegation",
        "name": "委派协作",
        "en": "Delegation",
        "tag": "主 Agent 掌握整体 · 派局部工作 · 汇总验收",
        "when": "资料查询、专项分析、局部执行",
        "goal": "能力互补",
        "key": "委派范围清楚",
        "risk": "范围越界",
        "roles": "第 1 个 Agent 是主 Agent（分派与汇总），其余是子 Agent（只做被委派的局部工作）",
        "node_roles": ["主 Agent（分派 + 汇总）", "子 Agent 1", "子 Agent 2 …（按需）"],
        "min_nodes": 2,
        "max_nodes": MAX_NODES,
        "supports_judge": False,
        "steps_preview": ["主 Agent 写下分派计划与委派范围", "全部子 Agent 同时执行局部任务", "主 Agent 汇总验收并交付"],
        "color": "#0E9F9A",
        "soft": "#E3F7F5",
        "text": "#0A7B77",
    },
    "ensemble": {
        "id": "ensemble",
        "name": "聚合与决策",
        "en": "Ensemble & Evaluation",
        "tag": "针对同一问题各自提案 · 比较评估 · 最终决策",
        "when": "架构选型、复杂问题、重大技术决策",
        "goal": "提升决策品质",
        "key": "同一问题 + 统一评估标准",
        "risk": "资源重复消耗",
        "roles": "多个提案 Agent 针对同一问题各自给方案，再由评估 Agent（或主 Agent / 用户）比较评估并决策",
        "node_roles": ["提案 Agent 1", "提案 Agent 2", "提案 Agent 3 …（2–8 个）"],
        "min_nodes": 2,
        "max_nodes": MAX_NODES,
        "supports_judge": True,
        "steps_preview": ["每个提案 Agent 各给一份独立方案（同时进行，互不参考）", "全部完成后由评估 Agent 或主 Agent / 用户比较评估", "给出最终决策与理由"],
        "color": "#C2417A",
        "soft": "#FDEBF3",
        "text": "#9C2B5E",
    },
}

# 人工裁决可接受的写法（blocked 状态下的 decision）
_RESOLVE_ACCEPT = {"accept", "pass", "ok", "approve", "通过", "接受"}
_RESOLVE_REJECT = {"reject", "fail", "reject_", "不通过", "退回", "拒绝"}


class CollabError(ValueError):
    """协作模式参数或状态转换不合法（由 Engine 转成 EngineError）。"""


def _now(now: str = "") -> str:
    return str(now or "").strip() or datetime.now().astimezone().isoformat(timespec="seconds")


def normalize_mode(mode) -> str:
    key = str(mode or "").strip().lower()
    if key not in MODES:
        raise CollabError("mode 只能是 " + " / ".join(MODE_ORDER))
    return key


def mode_meta(mode) -> dict:
    """单个模式的完整说明（含步骤蓝图预览），未知模式抛 CollabError。"""
    return copy.deepcopy(MODES[normalize_mode(mode)])


def mode_list() -> list[dict]:
    """五种协作模式的完整说明列表（顺序固定：并行 / 接手 / 审查 / 委派 / 聚合）。"""
    return [copy.deepcopy(MODES[key]) for key in MODE_ORDER]


def _node_label(node) -> str:
    if not isinstance(node, dict):
        return ""
    return str(node.get("label") or node.get("app_name") or node.get("id") or "Agent").strip() or "Agent"


def _default_title(task: str, meta: dict) -> str:
    first = ""
    for line in str(task or "").splitlines():
        line = line.strip()
        if line:
            first = line
            break
    if not first:
        return f"{meta['name']}任务"
    if len(first) > 26:
        first = first[:25] + "…"
    return first


def _new_step(sid: str, order: int, role: str, title: str, node, instruction: str, deps=None, round_no: int = 1) -> dict:
    return {
        "id": sid,
        "order": order,
        "role": role,
        "role_label": ROLE_LABELS.get(role, role),
        "title": title,
        "node_id": str(node.get("id") or "") if isinstance(node, dict) else "",
        "node_label": _node_label(node) if isinstance(node, dict) else "",
        "instruction": instruction,
        "status": "pending",
        "depends_on": list(deps or []),
        "round": int(round_no),
        "output": "",
        "decision": "",
        "note": "",
        "started_at": None,
        "completed_at": None,
    }


def build_run(
    run_id: str,
    mode: str,
    task: str,
    nodes: list[dict] | None,
    *,
    title: str = "",
    judge: dict | None = None,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    now: str = "",
) -> dict:
    """按模式生成一个「待开始」的协作任务及其步骤蓝图（不做节点存在性检查）。"""
    key = normalize_mode(mode)
    meta = MODES[key]
    task = str(task or "").strip()
    if not task:
        raise CollabError("任务描述（task）不能为空")
    if len(task) > MAX_TASK_CHARS:
        raise CollabError(f"任务描述不能超过 {MAX_TASK_CHARS} 个字符")
    nodes = [n for n in (nodes or []) if isinstance(n, dict) and n.get("id")]
    if len(nodes) < meta["min_nodes"]:
        raise CollabError(f"「{meta['name']}」至少需要 {meta['min_nodes']} 个画布节点")
    if len(nodes) > meta["max_nodes"]:
        raise CollabError(f"「{meta['name']}」最多支持 {meta['max_nodes']} 个画布节点")
    node_ids = [str(n.get("id")) for n in nodes]
    if len(set(node_ids)) != len(node_ids):
        raise CollabError("参与节点不能重复：同一角色需要不同 Agent 时请使用不同的画布节点")
    if judge is not None:
        if not meta.get("supports_judge"):
            raise CollabError(f"只有「聚合与决策」模式支持指定评估节点（judge_node_id），当前模式：{meta['name']}")
        if not isinstance(judge, dict) or not judge.get("id"):
            raise CollabError("评估节点无效")
        if str(judge.get("id")) in node_ids:
            raise CollabError("评估节点不能与提案节点相同（可留空，由主 Agent / 用户裁决）")
    try:
        rounds = int(max_rounds if max_rounds is not None else DEFAULT_MAX_ROUNDS)
    except (TypeError, ValueError) as exc:
        raise CollabError("max_rounds 必须是整数") from exc
    if key == "review":
        if rounds < 1 or rounds > MAX_ROUNDS:
            raise CollabError(f"max_rounds 必须在 1–{MAX_ROUNDS} 之间")
    else:
        rounds = 1 if key != "review" else rounds
    ts = _now(now)
    steps: list[dict] = []

    def add(role: str, ttl: str, node, instruction: str, deps=None, round_no: int = 1) -> dict:
        sid = f"s{len(steps) + 1}"
        st = _new_step(sid, len(steps) + 1, role, ttl, node, instruction, deps, round_no)
        steps.append(st)
        return st

    if key == "parallel":
        deps_workers = []
        for i, n in enumerate(nodes, start=1):
            st = add(
                "worker",
                f"子任务 {i} · {_node_label(n)}",
                n,
                "只处理分配给自己的独立子任务，不改动其他 Agent 负责的部分；完成后填写交付摘要（改动点、产出、遗留问题），供整合环节使用。",
            )
            deps_workers.append(st["id"])
        add(
            "integrator",
            f"整合交付 · {_node_label(nodes[0])}",
            nodes[0],
            "汇总全部并行子任务的交付，处理接口与冲突并整合成完整结果；如遇冲突请在交付摘要中说明取舍与合并方式。",
            deps_workers,
        )
    elif key == "handoff":
        prev = ""
        for i, n in enumerate(nodes, start=1):
            if i == 1:
                ins = "完成第一阶段工作，并在交付摘要中写清交接上下文：目标、已完成、待办、注意事项与关键产出。"
            else:
                ins = "先阅读上一阶段的交付与交接摘要，接手后续工作；完成后继续写清下一步需要知道的交接上下文。"
            st = add("stage", f"阶段 {i} · {_node_label(n)}", n, ins, [prev] if prev else None)
            prev = st["id"]
    elif key == "review":
        dev, reviewer = nodes[0], nodes[1]
        s1 = add(
            "author",
            f"产出 · {_node_label(dev)}",
            dev,
            "按任务要求完成产出，并在交付摘要中说明实现思路、自检结果与可验证方式，便于独立审查。",
        )
        add(
            "reviewer",
            f"独立审查 · {_node_label(reviewer)}",
            reviewer,
            "按验收标准独立审查、测试并给出回馈；完整完成时传 decision=pass（通过）或 decision=fail（退回修改），并在交付摘要中写明依据与修改要求。",
            [s1["id"]],
        )
    elif key == "delegation":
        lead, workers = nodes[0], nodes[1:]
        plan = add(
            "lead-plan",
            f"分派任务 · {_node_label(lead)}",
            lead,
            "掌握整体目标，把工作拆成清晰的委派范围：每个子 Agent 的交付物、边界与完成条件；在交付摘要中写下分派计划。",
        )
        deps_workers = []
        for i, n in enumerate(workers, start=1):
            st = add(
                "worker",
                f"委派子任务 {i} · {_node_label(n)}",
                n,
                "只完成主 Agent 委派的局部工作，遵守约定范围，不越界改动其他部分；完成后说明交付物与遗留事项。",
                [plan["id"]],
            )
            deps_workers.append(st["id"])
        add(
            "lead-merge",
            f"汇总结果 · {_node_label(lead)}",
            lead,
            "验收并汇总各子 Agent 的局部交付，处理不一致之处，形成最终结果。",
            deps_workers,
        )
    elif key == "ensemble":
        deps_props = []
        for i, n in enumerate(nodes, start=1):
            st = add(
                "proposer",
                f"方案 {i} · {_node_label(n)}",
                n,
                "针对同一问题独立提出一份完整方案（思路、取舍与风险），不要参考其他提案 Agent 的方案；完成后填写方案摘要。",
            )
            deps_props.append(st["id"])
        judge_label = _node_label(judge) if judge else "主 Agent / 用户"
        add(
            "evaluator",
            f"评估与决策 · {judge_label}",
            judge,
            "横向比较各方案的优缺点、风险与代价，说明评估标准，给出最终决策与理由（可把决策写入 decision）。",
            deps_props,
        )

    ttl = str(title or "").strip() or _default_title(task, meta)
    if len(ttl) > MAX_TITLE_CHARS:
        ttl = ttl[: MAX_TITLE_CHARS - 1] + "…"
    return {
        "id": str(run_id),
        "mode": key,
        "title": ttl,
        "task": task,
        "status": "draft",
        "created_at": ts,
        "updated_at": ts,
        "nodes": [
            {"node_id": str(n.get("id")), "label": _node_label(n), "letter": str(n.get("letter") or "")}
            for n in nodes
        ],
        "judge": (
            {"node_id": str(judge.get("id")), "label": _node_label(judge)}
            if isinstance(judge, dict) and judge.get("id")
            else None
        ),
        "max_rounds": int(rounds),
        "round": 1,
        "steps": steps,
        "result": None,
    }


def _deps_done(run: dict, step: dict) -> bool:
    by_id = {s["id"]: s for s in run.get("steps") or []}
    deps = step.get("depends_on") or []
    return all(str(by_id.get(d, {}).get("status")) == "done" for d in deps)


def activate_ready(run: dict, now: str = "") -> list[str]:
    """把依赖已全部完成的待执行步骤激活为进行中；返回本次激活的步骤 ID。"""
    ts = _now(now)
    activated: list[str] = []
    changed = True
    while changed:
        changed = False
        for step in run.get("steps") or []:
            if step.get("status") == "pending" and _deps_done(run, step):
                step["status"] = "active"
                step["started_at"] = step.get("started_at") or ts
                activated.append(step["id"])
                changed = True
    return activated


def _run_label(status) -> str:
    return str((RUN_STATUS.get(str(status)) or {}).get("label") or status or "")


def start_run(run: dict, now: str = "") -> dict:
    """待开始 → 进行中：激活所有无前置依赖的步骤（并行模式会同时激活多个）。"""
    if run.get("status") != "draft":
        raise CollabError(f"只有待开始的协作任务可以开始（当前状态：{_run_label(run.get('status'))}）")
    ts = _now(now)
    run["status"] = "running"
    run["updated_at"] = ts
    activated = activate_ready(run, ts)
    if not activated:
        run["status"] = "blocked"
        run["updated_at"] = ts
        raise CollabError("协作任务没有可开始的步骤")
    return {"activated": activated, "run_status": "running"}


def _node_from_run(run: dict, index: int) -> dict:
    nodes = run.get("nodes") or []
    if 0 <= index < len(nodes):
        n = nodes[index]
        return {"id": n.get("node_id", ""), "label": n.get("label", "")}
    return {"id": "", "label": ""}


def _append_step(run: dict, *, role: str, title: str, node: dict, instruction: str, deps=None, round_no: int = 1) -> dict:
    steps = run.setdefault("steps", [])
    sid = f"s{len(steps) + 1}"
    st = _new_step(sid, len(steps) + 1, role, title, node, instruction, deps, round_no)
    steps.append(st)
    return st


def _finish_if_all_done(run: dict, ts: str) -> None:
    if run.get("status") != "running":
        return
    steps = run.get("steps") or []
    if any(s.get("status") in ("pending", "active") for s in steps):
        return
    if not steps:
        return
    done_steps = [s for s in steps if s.get("status") == "done"]
    if not done_steps:
        return
    last = done_steps[-1]
    run["status"] = "done"
    run["updated_at"] = ts
    prev = run.get("result") or {}
    run["result"] = {
        "decision": prev.get("decision") or "completed",
        "summary": prev.get("summary") or last.get("output") or "",
        "note": prev.get("note") or f"全部步骤已完成（最后一步：{last.get('title', '')}）",
        "by": last.get("title", ""),
        "decided_at": ts,
    }


def complete_step(run: dict, step_id: str = "", output: str = "", decision: str = "", now: str = "") -> dict:
    """完成一个进行中的步骤；按模式自动推进、追加下一轮或标记待人工裁决。

    - review 的 reviewer 步骤必须 decision=pass / fail；fail 且未超过 max_rounds 自动追加下一轮。
    - ensemble 的 evaluator 步骤可写任意 decision 文本（最终选择）。
    - 处于 blocked（待人工裁决）的任务用 decision=accept / reject 裁决。
    """
    ts = _now(now)
    status = run.get("status")
    if status == "blocked":
        raw = str(decision or "").strip()
        low = raw.lower()
        if low in _RESOLVE_ACCEPT:
            verdict = "accepted"
        elif low in _RESOLVE_REJECT:
            verdict = "rejected"
        else:
            raise CollabError("任务处于待人工裁决状态：请传 decision=accept（接受交付）或 reject（判定不通过）")
        out = str(output or "").strip()[:MAX_OUTPUT_CHARS]
        prev = run.get("result") or {}
        run["status"] = "done"
        run["updated_at"] = ts
        run["result"] = {
            "decision": verdict,
            "summary": out or prev.get("summary") or "",
            "note": "人工裁决：接受交付" if verdict == "accepted" else "人工裁决：判定不通过",
            "by": "人工裁决",
            "decided_at": ts,
        }
        return {"step": None, "activated": [], "next_round": False, "blocked": False, "resolved": True, "run_status": "done"}
    if status != "running":
        raise CollabError(f"只有进行中的协作任务可以完成步骤（当前状态：{_run_label(status)}）")
    active = [s for s in run.get("steps") or [] if s.get("status") == "active"]
    sid = str(step_id or "").strip()
    if sid:
        step = next((s for s in run.get("steps") or [] if s.get("id") == sid), None)
        if step is None:
            raise CollabError(f"找不到步骤：{sid}")
        if step.get("status") != "active":
            st_label = (STEP_STATUS.get(str(step.get("status"))) or {}).get("label") or step.get("status")
            raise CollabError(f"步骤 {sid} 当前不是进行中状态（{st_label}）")
    else:
        if len(active) == 1:
            step = active[0]
        elif not active:
            raise CollabError("当前没有进行中的步骤")
        else:
            raise CollabError("有多个步骤同时进行中，请指定 step_id（" + "、".join(s["id"] for s in active) + "）")

    role = str(step.get("role") or "")
    out = str(output or "").strip()
    if len(out) > MAX_OUTPUT_CHARS:
        raise CollabError(f"交付摘要不能超过 {MAX_OUTPUT_CHARS} 个字符")
    raw_decision = str(decision or "").strip()
    dec = ""
    if role == "reviewer":
        low = raw_decision.lower()
        if low not in ("pass", "fail"):
            raise CollabError("审查步骤必须指定 decision=pass（通过）或 decision=fail（退回修改）")
        dec = low
    elif role == "evaluator":
        dec = raw_decision[:160]
    elif raw_decision:
        raise CollabError("只有审查（reviewer）与评估（evaluator）步骤接受 decision 参数")
    else:
        dec = ""

    step["status"] = "done"
    step["output"] = out
    step["decision"] = dec
    step["completed_at"] = ts
    run["updated_at"] = ts
    result: dict = {"step": step, "activated": [], "next_round": False, "blocked": False, "resolved": False, "run_status": "running"}

    if role == "reviewer" and dec == "fail":
        round_no = int(step.get("round") or 1)
        max_rounds = int(run.get("max_rounds") or DEFAULT_MAX_ROUNDS)
        if round_no < max_rounds:
            new_round = round_no + 1
            dev = _node_from_run(run, 0)
            reviewer = _node_from_run(run, 1)
            note_hint = f"审查意见：{out}" if out else "审查未通过，请按验收标准逐项修正"
            author_step = _append_step(
                run,
                role="author",
                title=f"修正产出（第 {new_round} 轮）· {dev['label']}",
                node=dev,
                instruction=f"根据上一轮审查意见逐项修正并说明处理结果。{note_hint[:180]}",
                deps=[],
                round_no=new_round,
            )
            _append_step(
                run,
                role="reviewer",
                title=f"复审（第 {new_round} 轮）· {reviewer['label']}",
                node=reviewer,
                instruction="按同一验收标准复查修正结果：传 decision=pass（通过）或 decision=fail（仍有问题，退回修改），并写明依据。",
                deps=[author_step["id"]],
                round_no=new_round,
            )
            run["round"] = new_round
            result["next_round"] = True
        else:
            run["status"] = "blocked"
            run["updated_at"] = ts
            run["result"] = {
                "decision": "blocked",
                "summary": out,
                "note": f"已用满 {max_rounds} 轮审查仍未通过，等待人工裁决（decision=accept 接受交付 / reject 判定不通过）",
                "by": step.get("title", ""),
                "decided_at": ts,
            }
            result["blocked"] = True
            result["run_status"] = "blocked"
            return result

    if run.get("status") == "running":
        result["activated"] = activate_ready(run, ts)
        if role == "reviewer" and dec == "pass":
            run["result"] = {"decision": "pass", "summary": out, "note": "审查通过", "by": step.get("title", ""), "decided_at": ts}
        elif role == "evaluator":
            run["result"] = {
                "decision": dec or "已评估",
                "summary": out,
                "note": "评估完成并给出最终决策",
                "by": step.get("title", ""),
                "decided_at": ts,
            }
        _finish_if_all_done(run, ts)
        result["run_status"] = run.get("status")
    return result


def cancel_run(run: dict, now: str = "") -> dict:
    if run.get("status") in ("done", "cancelled"):
        raise CollabError(f"已结束的协作任务不能取消（当前状态：{_run_label(run.get('status'))}）")
    ts = _now(now)
    for step in run.get("steps") or []:
        if step.get("status") in ("pending", "active"):
            step["status"] = "skipped"
    run["status"] = "cancelled"
    run["updated_at"] = ts
    run["result"] = {"decision": "cancelled", "summary": "", "note": "任务已取消", "by": "", "decided_at": ts}
    return run


def run_progress(run: dict) -> dict:
    steps = run.get("steps") or []
    total = sum(1 for s in steps if s.get("status") != "skipped")
    done = sum(1 for s in steps if s.get("status") == "done")
    active = [s["id"] for s in steps if s.get("status") == "active"]
    return {
        "done": done,
        "total": total,
        "active": active,
        "round": int(run.get("round") or 1),
        "max_rounds": int(run.get("max_rounds") or 1),
    }


def active_steps(run: dict) -> list[dict]:
    return [s for s in (run.get("steps") or []) if s.get("status") == "active"]


def next_hint(run: dict) -> str:
    """给调用者的一句「下一步怎么做」提示（界面与 MCP 返回共用）。"""
    status = run.get("status")
    if status == "draft":
        return "任务待开始：调用 start 或点击「开始」激活第一步。"
    if status == "done":
        res = run.get("result") or {}
        return f"任务已完成（{res.get('decision') or 'completed'}）。"
    if status == "cancelled":
        return "任务已取消。"
    if status == "blocked":
        return "已达最大审查轮次：请调用 complete 并传 decision=accept（接受交付）或 reject（判定不通过）。"
    active = active_steps(run)
    mode = str(run.get("mode") or "")
    parts = []
    for s in active:
        who = s.get("node_label") or "主 Agent / 用户"
        if s.get("role") == "reviewer":
            parts.append(f"{s['id']} {s['title']}（{who}；decision=pass / fail）")
        elif s.get("role") == "evaluator":
            parts.append(f"{s['id']} {s['title']}（{who}；可写 decision）")
        else:
            parts.append(f"{s['id']} {s['title']}（{who}）")
    prefix = "进行中" if mode else ""
    return f"{prefix}：等待完成 " + "；".join(parts) + "。用 complete 传 step_id 与 output 推进。"


def summarize(run: dict) -> dict:
    """列表视图用的轻量摘要。"""
    res = run.get("result") if isinstance(run.get("result"), dict) else {}
    return {
        "id": run.get("id"),
        "mode": run.get("mode"),
        "title": run.get("title"),
        "status": run.get("status"),
        "progress": run_progress(run),
        "active": [
            {"id": s.get("id"), "title": s.get("title"), "role": s.get("role"), "node_id": s.get("node_id"), "node_label": s.get("node_label")}
            for s in active_steps(run)
        ],
        "decision": res.get("decision"),
        "created_at": run.get("created_at"),
        "updated_at": run.get("updated_at"),
        "hint": next_hint(run),
    }


def normalize_runs(raw) -> list[dict]:
    """读取状态文件时清洗 runs：丢弃非对象项并补齐关键字段，容忍手工编辑过的旧状态。"""
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        run = copy.deepcopy(item)
        if run.get("mode") not in MODES:
            continue
        if run.get("status") not in RUN_STATUS:
            run["status"] = "draft"
        if not isinstance(run.get("steps"), list):
            run["steps"] = []
        for step in run["steps"]:
            if isinstance(step, dict) and step.get("status") not in STEP_STATUS:
                step["status"] = "pending"
        run.setdefault("nodes", [])
        run.setdefault("round", 1)
        run.setdefault("max_rounds", DEFAULT_MAX_ROUNDS)
        run.setdefault("result", None)
        out.append(run)
    return out[-MAX_RUNS:]


def trim_runs(runs: list[dict], limit: int = MAX_RUNS) -> list[dict]:
    """超出上限时优先丢弃最早结束（已完成 / 已取消）的任务，保留未结束的。"""
    if len(runs) <= limit:
        return runs
    finished = [r for r in runs if r.get("status") in ("done", "cancelled")]
    alive = [r for r in runs if r.get("status") not in ("done", "cancelled")]
    while len(runs) > limit and finished:
        drop = finished.pop(0)
        runs.remove(drop)
    while len(runs) > limit and alive:
        drop = alive.pop(0)
        runs.remove(drop)
    return runs
