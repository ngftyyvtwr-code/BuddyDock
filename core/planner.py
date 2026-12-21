"""智能方案规划器：探测硬件与环境 → 生成候选隔离方案 → 按目标权重打分 → 给出推荐。

纯计算模块，不直接操作系统；由 Engine.plan_auto / apply_auto_plan 封装调用。
"""

from __future__ import annotations

import os
import shutil
import sys
from datetime import datetime

from .models import TIER_L2, TIER_L3, default_slot_label

MAX_SLOTS = 6

# 单槽估算参数（经验值，用于横向比较候选方案，不是精确预测）
L2_MEMORY_MB = 600
L2_ISOLATION = 62
L3_ISOLATION = 100
L2_SPEED = 90
L3_SPEED = 42
DEFAULT_L3_MEMORY_MB = 6144
DEFAULT_AVG_MEMORY_MB = 8192

OBJECTIVES: dict[str, dict] = {
    "balanced": {
        "label": "均衡",
        "desc": "隔离、启动速度与资源占用之间取平衡",
        "weights": {"isolation": 0.35, "speed": 0.25, "resource": 0.25, "reliability": 0.15},
    },
    "fast": {
        "label": "最快启动",
        "desc": "优先启动快、少等待",
        "weights": {"isolation": 0.15, "speed": 0.50, "resource": 0.25, "reliability": 0.10},
    },
    "isolation": {
        "label": "隔离最强",
        "desc": "优先更强的系统边界，愿意付出更多资源",
        "weights": {"isolation": 0.55, "speed": 0.10, "resource": 0.15, "reliability": 0.20},
    },
    "eco": {
        "label": "最省资源",
        "desc": "优先低内存占用、少开虚拟机",
        "weights": {"isolation": 0.15, "speed": 0.20, "resource": 0.50, "reliability": 0.15},
    },
}

DEFAULT_OBJECTIVE = "balanced"


def objective_meta(objective: str | None) -> dict:
    key = str(objective or DEFAULT_OBJECTIVE).strip().lower()
    if key not in OBJECTIVES:
        key = DEFAULT_OBJECTIVE
    meta = OBJECTIVES[key]
    return {"id": key, "label": meta["label"], "desc": meta["desc"], "weights": dict(meta["weights"])}


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def probe_hardware(work_root=None) -> dict:
    """读取 CPU 核数、物理内存与工作目录所在磁盘剩余空间（失败时返回保守默认值）。"""
    cpu = int(os.cpu_count() or 4)
    total_mb = 0
    avail_mb = 0
    if sys.platform == "win32":
        try:
            import ctypes

            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MemStatus()
            st.dwLength = ctypes.sizeof(_MemStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                total_mb = int(st.ullTotalPhys // (1024 * 1024))
                avail_mb = int(st.ullAvailPhys // (1024 * 1024))
        except Exception:  # noqa: BLE001
            pass
    elif os.path.exists("/proc/meminfo"):
        try:
            info = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 2 and parts[0].endswith(":"):
                        info[parts[0][:-1]] = int(parts[1])  # kB
            total_mb = int(info.get("MemTotal", 0) // 1024)
            avail_mb = int(info.get("MemAvailable", info.get("MemFree", 0)) // 1024)
        except Exception:  # noqa: BLE001
            pass

    disk_free_gb = 0.0
    try:
        anchor = ""
        if work_root:
            cur = os.path.abspath(str(work_root))
            while cur and not os.path.exists(cur):
                parent = os.path.dirname(cur)
                if parent == cur:
                    break
                cur = parent
            anchor = cur
        if not anchor:
            anchor = (os.environ.get("SystemDrive", "C:") + os.sep) if sys.platform == "win32" else "/"
        disk_free_gb = round(shutil.disk_usage(anchor).free / (1024 ** 3), 1)
    except Exception:  # noqa: BLE001
        pass

    return {
        "cpu_count": cpu,
        "memory_total_mb": total_mb,
        "memory_available_mb": avail_mb,
        "disk_free_gb": disk_free_gb,
    }


def _next_letters(existing_slots: list, count: int) -> list[str]:
    used = {str(s.get("letter") or "") for s in existing_slots if isinstance(s, dict)}
    letters = []
    for ch in "ABCDEFGHIJ":
        if ch not in used:
            letters.append(ch)
        if len(letters) >= count:
            break
    while len(letters) < count:
        letters.append("A")
    return letters


def _resource_score(mem_needed_mb: int, avail_mb: int) -> float:
    if avail_mb <= 0:
        return 70.0
    ratio = mem_needed_mb / float(avail_mb)
    if ratio <= 0.45:
        return 100.0
    if ratio <= 0.6:
        return 82.0
    if ratio <= 0.75:
        return 60.0
    if ratio <= 0.9:
        return 38.0
    return 12.0


def _make_specs(app_name: str, letters: list[str], tiers: list[str]) -> list[dict]:
    specs = []
    for letter, tier in zip(letters, tiers):
        label = default_slot_label(app_name, letter)
        if tier == TIER_L3:
            reason = "L3 系统级：独立虚拟机，内核/磁盘/网络完全隔离"
        else:
            reason = "L2 应用级：独立 Windows 用户 + 独立程序副本，轻量快速"
        specs.append({"label": label, "tier": tier, "reason": reason})
    return specs


def _build_candidate(
    cid: str,
    title: str,
    tiers: list[str],
    app_name: str,
    letters: list[str],
    objective: dict,
    hardware: dict,
    env_facts: dict,
) -> dict:
    n = len(tiers)
    l2_count = sum(1 for t in tiers if t == TIER_L2)
    l3_count = n - l2_count
    l3_mem = int(env_facts.get("l3_memory_mb") or DEFAULT_L3_MEMORY_MB)
    mem_needed = l2_count * L2_MEMORY_MB + l3_count * l3_mem
    avail_mb = int(hardware.get("memory_available_mb") or 0) or int(hardware.get("memory_total_mb") or 0) or DEFAULT_AVG_MEMORY_MB
    disk_free_gb = float(hardware.get("disk_free_gb") or 0)
    l3_ready = bool(env_facts.get("l3_available"))
    l3_template = env_facts.get("l3_template") or ""

    isolation = _clamp((l2_count * L2_ISOLATION + l3_count * L3_ISOLATION) / max(1, n))
    speed = _clamp((l2_count * L2_SPEED + l3_count * L3_SPEED) / max(1, n))
    resource = _resource_score(mem_needed, avail_mb)
    reliability = 100.0
    feasible = True
    warnings: list[str] = []

    ratio = mem_needed / float(max(1, avail_mb))
    if l3_count > 0:
        if not l3_ready:
            feasible = False
            reliability = 10.0
            warnings.append("未检测到可用的 VirtualBox 模板：L3 槽位会停在「待配置」，无法直接准备/启动")
        elif ratio > 0.9:
            reliability -= 35
            warnings.append("预计内存占用超过当前可用内存的 90%，同时运行可能卡顿")
        if l3_ready and disk_free_gb and disk_free_gb < l3_count * 20:
            reliability -= 20
            warnings.append(f"磁盘剩余 {disk_free_gb} GB，L3 虚拟机磁盘可能空间不足（建议每个 L3 预留 20 GB）")
    if ratio > 1.0:
        feasible = False
        reliability = min(reliability, 20.0)
        warnings.append(f"预计需要约 {mem_needed} MB 内存，超过当前可用内存 {avail_mb} MB")
    reliability = _clamp(reliability)

    weights = objective["weights"]
    score = round(
        isolation * weights["isolation"]
        + speed * weights["speed"]
        + resource * weights["resource"]
        + reliability * weights["reliability"],
        1,
    )

    reasons = []
    if l3_count == 0:
        reasons.append("全部使用 L2 应用级隔离：依赖少、启动快、内存占用低")
    elif l2_count == 0:
        reasons.append("全部使用 L3 系统级隔离：每槽独立系统边界，隔离最彻底")
    else:
        reasons.append(f"混合方案：{l2_count} 个 L2 轻量运行 + {l3_count} 个 L3 完整系统边界")
    reasons.append(f"预计内存占用约 {mem_needed} MB，当前可用 {avail_mb} MB")
    if l3_count > 0 and l3_ready and l3_template:
        reasons.append(f"L3 将克隆模板：{l3_template}")

    if n == 0:
        summary = "当前没有空余槽位"
    elif l3_count == 0:
        summary = f"{n} × L2 应用级"
    elif l2_count == 0:
        summary = f"{n} × L3 系统级"
    else:
        summary = f"{l2_count} × L2 + {l3_count} × L3"

    return {
        "id": cid,
        "title": title,
        "summary": summary,
        "specs": _make_specs(app_name, letters, tiers),
        "score": score,
        "scores": {
            "isolation": round(isolation, 1),
            "speed": round(speed, 1),
            "resource": round(resource, 1),
            "reliability": round(reliability, 1),
        },
        "feasible": feasible,
        "warnings": warnings,
        "reasons": reasons,
        "estimated_memory_mb": mem_needed,
    }


def build_plan(
    source: dict | None,
    accounts: int = 2,
    objective: str = DEFAULT_OBJECTIVE,
    env: dict | None = None,
    hardware: dict | None = None,
    existing_slots: list | None = None,
    l3_memory_mb: int | None = None,
) -> dict:
    """生成候选方案并返回按评分排序的结果（纯函数，便于单测）。"""
    obj = objective_meta(objective)
    env = env or {}
    hardware = hardware or {}
    existing_slots = list(existing_slots or [])
    app_name = str((source or {}).get("name") or "客户端")
    try:
        want = int(accounts)
    except (TypeError, ValueError):
        want = 2
    want = max(1, min(MAX_SLOTS, want))
    remaining = max(0, MAX_SLOTS - len(existing_slots))
    count = min(want, remaining)

    l3 = (env.get("l3") or {}) if isinstance(env, dict) else {}
    templates = list(l3.get("templates") or [])
    default_template = l3.get("default_template") or (templates[0]["name"] if templates else "")
    has_default = any(str(t.get("name")) == str(default_template) for t in templates if isinstance(t, dict))
    if not has_default and templates:
        default_template = templates[0]["name"]
    env_facts = {
        "demo": bool(env.get("demo")),
        "l3_available": bool(l3.get("available")) and bool(templates) and has_default,
        "l3_template": default_template,
        "l3_memory_mb": int(l3_memory_mb or DEFAULT_L3_MEMORY_MB),
    }

    letters = _next_letters(existing_slots, count) if count else []
    notes: list[str] = []
    if remaining <= 0:
        notes.append(f"已达 {MAX_SLOTS} 个槽位上限，请先移除不再使用的客户端")
    elif count < want:
        notes.append(f"最多只能再建 {remaining} 个槽位，已将数量从 {want} 调整为 {count}")
    if not env_facts["l3_available"]:
        notes.append("L3 系统级隔离当前不可用（缺少 VirtualBox 或模板），候选仅保留 L2 方案")

    candidates: list[dict] = []
    if count > 0:
        strategies = [("all_l2", "全部 L2 应用级", [TIER_L2] * count)]
        if env_facts["l3_available"]:
            mixed = [TIER_L3 if i % 2 == 1 else TIER_L2 for i in range(count)]
            strategies.append(("mixed", "混合 L2 + L3", mixed))
            strategies.append(("all_l3", "全部 L3 系统级", [TIER_L3] * count))
        for cid, title, tiers in strategies:
            cand = _build_candidate(cid, title, tiers, app_name, letters, obj, hardware, env_facts)
            candidates.append(cand)

    # 可行方案按评分从高到低；全部不可行时优先内存占用最小的方案（而不是评分最高但最吃内存的）
    candidates.sort(
        key=lambda c: (0, -c["score"], c["estimated_memory_mb"])
        if c["feasible"]
        else (1, c["estimated_memory_mb"], -c["score"])
    )
    recommended = candidates[0] if candidates else None
    if candidates and not any(c["feasible"] for c in candidates):
        avail_show = int(hardware.get("memory_available_mb") or hardware.get("memory_total_mb") or 0)
        notes.append(
            f"当前可用内存仅 {avail_show} MB，没有任何方案能保证同时运行；已推荐内存占用最小的方案，"
            "建议先关闭部分程序或减少客户端数量"
        )
    return {
        "objective": obj,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "input": {
            "app_name": app_name,
            "requested_accounts": want,
            "accounts": count,
            "existing_slots": len(existing_slots),
            "remaining_capacity": remaining,
            "max_slots": MAX_SLOTS,
        },
        "hardware": hardware,
        "environment": env_facts,
        "candidates": candidates,
        "recommended": recommended,
        "notes": notes,
    }


def summary_line(plan: dict) -> str:
    rec = plan.get("recommended")
    if not rec:
        return "智能方案：无可用方案"
    obj = plan.get("objective") or {}
    return f"智能方案推荐（{obj.get('label', '均衡')}）：{rec['summary']} · 评分 {rec['score']}"


__all__ = [
    "OBJECTIVES",
    "DEFAULT_OBJECTIVE",
    "objective_meta",
    "probe_hardware",
    "build_plan",
    "summary_line",
]