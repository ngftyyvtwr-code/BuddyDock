"""BuddyDock 隔离引擎：槽位状态机、日志、L2/L3 提供者调度与演示后端。"""

from __future__ import annotations

import copy
import math
import os
import secrets
import threading
import time
from pathlib import Path

from . import collab as collab_mod
from . import hidden_desktop, host_hidden, planner, winwindows
from .apps import APP_CODEX, APP_WORKBUDDY, app_profile, detect_app_id, login_sources, user_data_dir
from .inspector import inspect_source, locate_codex_install
from .models import (
    DEFAULT_BRIDGE_PORT,
    DEFAULT_HIDDEN_MODE,
    HIDDEN_MODE_ALL,
    HIDDEN_MODE_CANVAS,
    HIDDEN_MODE_OFF,
    TIER_L2,
    TIER_L3,
    VALID_HIDDEN_MODES,
    VALID_TIERS,
    default_slot_label,
    hidden_mode_meta,
    slot_color,
    TIER_META,
)
from .providers.demo import DemoBackend
from .providers.l2 import L2Provider
from .providers.l3 import L3Error, VirtualBoxProvider, default_work_root
from .store import MAX_LOGS, Store, clock, now_iso
from .winops import is_admin, platform_summary

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORK_ROOT_DEFAULT = default_work_root()

CANVAS_AUTO_POSITIONS = [
    (0.22, 0.26),
    (0.78, 0.26),
    (0.22, 0.74),
    (0.78, 0.74),
    (0.50, 0.15),
    (0.50, 0.85),
    (0.14, 0.50),
    (0.86, 0.50),
]
CANVAS_SLOT_TOOLS = [
    "buddydock_list_slots",
    "buddydock_get_slot",
    "buddydock_prepare_slot",
    "buddydock_launch_slot",
    "buddydock_stop_slot",
    "buddydock_remove_slot",
    "buddydock_list_windows",
    "buddydock_focus_window",
    "buddydock_canvas",
    "buddydock_ui_snapshot",
    "buddydock_ui_act",
    "buddydock_collab",
]


def _canvas_coord(value, name: str) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise EngineError(f"{name} 必须是 0–1 之间的数字") from exc
    if not math.isfinite(num) or num < 0 or num > 1:
        raise EngineError(f"{name} 必须是 0–1 之间的数字")
    return round(min(0.97, max(0.03, num)), 4)


def _canvas_mcp_binding(node_id: str, slot: dict) -> dict:
    """画布节点加入时自动生成的 MCP 绑定（不保存 Token 明文）。"""
    return {
        "linked": True,
        "server": "buddydock",
        "transport": "stdio+http",
        "command": "BuddyDockBridge.exe --mcp",
        "http_endpoint": f"http://127.0.0.1:{DEFAULT_BRIDGE_PORT}",
        "mcp_tool": "buddydock_canvas",
        "resource_uri": f"buddydock://canvas/{node_id}",
        "slot_id": slot["id"],
        "slot_tools": list(CANVAS_SLOT_TOOLS),
        "linked_at": now_iso(),
    }


class EngineError(RuntimeError):
    pass


class Engine:
    def __init__(
        self,
        store_path: str | os.PathLike,
        demo: bool = False,
        demo_delay: float = 0.0,
        seed_demo: bool = True,
        l2_provider=None,
        l3_provider=None,
        demo_backend=None,
        work_root: str | os.PathLike | None = None,
        read_only: bool = False,
    ):
        self.demo = demo
        self.store = Store(store_path, demo=demo, read_only=read_only)
        self.lock = threading.RLock()
        self._desktop_switch_lock = threading.Lock()
        self.revision = 0
        self.demo_delay = demo_delay
        self.work_root = Path(work_root) if work_root else WORK_ROOT_DEFAULT
        self._l2_provider = l2_provider
        self._l3_provider = l3_provider
        self._demo_backend = demo_backend or DemoBackend(demo_delay)
        self._env_cache: dict | None = None
        self._env_generation = 0
        self.inspector = None  # 可注入测试替身；默认使用真实 inspect_source
        # 上次运行中途退出可能留下 provisioning / starting / stopping 状态；
        # 启动时统一恢复为可继续操作的状态，避免槽位被永久卡死。
        if not read_only:
            self._recover_interrupted_locked()
            self._init_collab_locked()
        if demo and seed_demo and not self.store.data.get("demo_seeded"):
            self._seed_demo()
        if demo and seed_demo and not self.store.had_canvas and not self._canvas_locked()["nodes"]:
            # 兼容 1.4.0 及更早的演示状态：首次打开 1.5.0 时自动把已有演示槽位加入画布并链接 MCP
            for slot in list(self.store.data.get("slots", []))[:2]:
                try:
                    self.add_canvas_node(slot["id"])
                except EngineError:
                    pass

    # ------------------------------------------------------------------ 基础设施
    def _log_locked(self, level: str, message: str, slot_id: str | None = None) -> None:
        text = ("演示 · " + message) if self.demo else message
        self.store.data.setdefault("logs", []).append(
            {
                "ts": now_iso(),
                "time": clock(),
                "level": level,
                "slot_id": slot_id,
                "message": text,
            }
        )
        logs = self.store.data["logs"]
        if len(logs) > MAX_LOGS:
            self.store.data["logs"] = logs[-MAX_LOGS:]

    def _persist_locked(self) -> None:
        self.revision += 1
        self.store.save()

    def snapshot(self) -> dict:
        with self.lock:
            state = copy.deepcopy(self.store.data)
            state["revision"] = self.revision
            return state

    def try_snapshot(self) -> dict | None:
        """UI 轮询遇到后台保存时跳过本轮，不在事件线程等待锁。"""
        if not self.lock.acquire(blocking=False):
            return None
        try:
            return self.snapshot()
        finally:
            self.lock.release()

    def _slot_locked(self, slot_id: str) -> dict:
        for slot in self.store.data["slots"]:
            if slot["id"] == slot_id:
                return slot
        raise EngineError("找不到该隔离客户端（可能已被移除）")

    def revision_id(self) -> int:
        """轻量读取当前状态版本号（界面轮询用，避免每次深拷贝整个状态）。"""
        return self.revision

    def _recover_interrupted_locked(self) -> int:
        """把上次进程意外退出时遗留的中间状态恢复为可继续操作的状态。"""
        changed = 0
        now = now_iso()
        for slot in self.store.data.get("slots", []):
            status = slot.get("status")
            slot_id = slot.get("id")
            if status == "provisioning":
                if slot.get("tier") == TIER_L3 and not (slot.get("l3") or {}).get("template"):
                    slot["status"] = "needs_setup"
                    slot["last_error"] = None
                else:
                    slot["status"] = "error"
                    slot["last_error"] = "上次准备过程被中断，请重新准备隔离环境"
                slot["updated_at"] = now
                self._log_locked("warn", "检测到上次准备过程被意外中断，已恢复为可重试状态", slot_id)
                changed += 1
            elif status == "starting":
                slot["status"] = "ready"
                slot["pid"] = None
                slot["last_error"] = "上次启动过程被中断，可重新启动"
                slot["updated_at"] = now
                self._log_locked("warn", "检测到上次启动过程被意外中断，已恢复为可启动状态", slot_id)
                changed += 1
            elif status == "stopping":
                slot["status"] = "running"
                slot["last_error"] = "上次停止过程被中断，请再次点击停止"
                slot["updated_at"] = now
                self._log_locked("warn", "检测到上次停止过程被意外中断，已恢复为运行中状态，请再次停止", slot_id)
                changed += 1
        if changed:
            self.store.save()
        return changed

    # ------------------------------------------------------------------ 协作画布 / MCP 自动绑定
    def _canvas_locked(self) -> dict:
        canvas = self.store.data.get("canvas")
        if not isinstance(canvas, dict):
            canvas = {"nodes": []}
            self.store.data["canvas"] = canvas
        if not isinstance(canvas.get("nodes"), list):
            canvas["nodes"] = []
        return canvas

    def _canvas_node_locked(self, node_id: str = "", slot_id: str = "") -> dict | None:
        nodes = self._canvas_locked()["nodes"]
        if node_id:
            for node in nodes:
                if node.get("id") == node_id:
                    return node
            return None
        if slot_id:
            for node in nodes:
                if node.get("slot_id") == slot_id:
                    return node
        return None

    def canvas_items(self) -> list[dict]:
        """画布节点 + 对应槽位的实时状态，供 UI 与中转工具共用。"""
        with self.lock:
            nodes = copy.deepcopy(self._canvas_locked()["nodes"])
            slots = {s["id"]: s for s in self.store.data.get("slots", [])}
            out = []
            for item in nodes:
                item.setdefault("ai_control", False)
                slot = item.get("window") or slots.get(item.get("slot_id"))
                if slot:
                    for key in ("label", "letter", "app_name", "tier"):
                        item[key] = slot.get(key, item.get(key))
                    item["slot_found"] = True
                    item["slot_status"] = slot.get("status")
                    item["slot_pid"] = slot.get("pid")
                    item["slot_error"] = slot.get("last_error")
                else:
                    item["slot_found"] = False
                    item["slot_status"] = "missing"
                    item["slot_pid"] = None
                    item["slot_error"] = "对应槽位已被移除"
                mcp = item.get("mcp") if isinstance(item.get("mcp"), dict) else {}
                if not mcp.get("linked") and slot:
                    item["mcp"] = _canvas_mcp_binding(item.get("id", ""), slot)
                elif mcp.get("linked"):
                    # 1.5.0 旧节点：在返回视图中补全新增的 UI 自动化工具
                    tools = list(mcp.get("slot_tools") or [])
                    missing = [t for t in CANVAS_SLOT_TOOLS if t not in tools]
                    if missing:
                        mcp["slot_tools"] = tools + missing
                        item["mcp"] = mcp
                if item.get("window"):
                    from core import external
                    item["mcp"]["slot_tools"] = CANVAS_SLOT_TOOLS[6:]
                    hidden_ready = bool(hidden_desktop.slot_endpoint(slot)) and slot.get("status") == "running"
                    if not hidden_ready and not external.valid(slot):
                        item.update(slot_status="offline", slot_pid=None, ai_control=False)
                        item["mcp"]["linked"] = False
                    item["hidden_desktop"] = hidden_ready
                else:
                    slot_obj = slots.get(item.get("slot_id"))
                    item["hidden_desktop"] = bool(
                        slot_obj and (hidden_desktop.slot_endpoint(slot_obj) or slot_obj.get("headless"))
                    )
                out.append(item)
            return out

    def connect_window(self, win):
        """连接运行中的窗口：自动把该程序迁入隐藏桌面后再加入画布。"""
        from core import external

        with self.lock:
            pid = int(win["pid"])
            for slot in self.store.data["slots"]:
                if slot.get("pid") == pid:
                    return self.add_canvas_node(slot["id"])
            exe = str(win.get("exe") or "").strip()
            name = Path(exe).stem or "窗口"
            target = dict(
                id="win-" + secrets.token_hex(4),
                pid=pid,
                hwnd=int(win["hwnd"]),
                birth=win.get("birth"),
                tier="直连",
                letter="窗",
                status="running",
                label=name,
                app_name=name,
                exe=exe,
                title=str(win.get("title") or ""),
            )
            if not external.valid(target):
                raise EngineError("窗口已关闭或不可访问，请刷新后重试")
            if not exe:
                raise EngineError("无法读取窗口所属程序路径，不能自动迁入隐藏桌面")
            for old in external.targets(self.store.data):
                if old["pid"] == pid:
                    if old["hwnd"] == target["hwnd"] and old["birth"] == target["birth"]:
                        node = self._canvas_node_locked(slot_id=old["id"])
                        if node is not None:
                            out = self.migrate_canvas_node_to_hidden(node["id"], auto_restart_l2=True)
                            out["already_present"] = True
                            return out
                    raise EngineError("此进程已有连接，请先移出原窗口再连接")
            old_pid, old_hwnd, key = pid, int(win["hwnd"]), target["id"]

        # 迁移过程会重启目标程序，放在锁外避免界面状态刷新被长时间阻塞
        hide = self.hidden_mode() != HIDDEN_MODE_OFF
        if not self.demo and hide:
            hidden, hidden_win = host_hidden.migrate_window(key, old_pid, old_hwnd, exe, timeout=20.0)
            target.update(
                pid=int(hidden_win.get("pid") or hidden.get("appPid") or 0),
                hwnd=int(hidden_win.get("hwnd") or 0),
                birth=host_hidden.process_birth(int(hidden_win.get("pid") or hidden.get("appPid") or 0)),
                exe=str(hidden_win.get("exe") or exe),
                title=str(hidden_win.get("title") or target.get("title") or ""),
                hidden=hidden,
                hidden_desktop=True,
                status="running",
            )
        else:
            target["hidden_desktop"] = False
            if not self.demo:
                # 隐藏桌面为「关闭」：不重启、不迁移，直接连接主桌面上的原窗口；之后仍可手动切到隐藏桌面
                target["force_visible"] = True

        with self.lock:
            # 迁移期间可能已有重复连接，避免重复节点
            for old in external.targets(self.store.data):
                if old.get("id") == key:
                    node = self._canvas_node_locked(slot_id=old["id"])
                    if node is not None:
                        out = copy.deepcopy(node)
                        out["already_present"] = True
                        return out
            return self.add_canvas_node(target["id"], window=target, _skip_hidden_migrate=True)

    @staticmethod
    def _wait_hidden_any_window(hidden: dict, timeout: float = 5.0) -> dict | None:
        """等待隐藏桌面里出现任意可见窗口（启动器型应用会另起进程与实际窗口）。"""
        ep = hidden_desktop.slot_endpoint({"hidden": hidden})
        if not ep:
            return None
        deadline = time.time() + max(0.5, float(timeout))
        while True:
            try:
                res = hidden_desktop.call(ep, "list_windows", {"limit": 100}, timeout=2.0) or {}
                wins = [w for w in res.get("windows") or [] if isinstance(w, dict)]
            except hidden_desktop.HiddenDesktopError:
                wins = []
            if wins:
                return dict(wins[0])
            if time.time() >= deadline:
                return None
            time.sleep(0.25)

    def installed_apps(self, keyword: str = "", *, refresh: bool = False) -> list[dict]:
        """已安装且可直接启动的应用列表（不要求正在运行），供画布「选择应用」。"""
        from . import appcatalog

        return appcatalog.list_installed_apps(keyword=keyword, refresh=refresh)

    def connect_application(
        self, exe: str, name: str = "", workdir: str = "", app_args: list[str] | None = None
    ) -> dict:
        """把未运行的应用启动并加入协作画布，不要求软件窗口已经打开。

        隐藏桌面模式为「只隐藏画布内应用 / 全部隐藏」时直接启动到隐藏桌面；为「关闭」时在主桌面启动。
        如果同路径程序当前已有可见窗口，则复用 connect_window 的窗口连接 / 迁移逻辑。
        """
        exe_path = str(exe or "").strip().strip('"')
        if not exe_path or not exe_path.lower().endswith(".exe") or not Path(exe_path).is_file():
            raise EngineError("找不到要加入画布的程序文件：" + (exe_path or "未提供"))
        exe_path = str(Path(exe_path).resolve())
        target_norm = os.path.normcase(exe_path)
        if self.demo:
            raise EngineError("演示模式不会启动本机应用，请在真实模式下选择已安装的应用")
        existing_id = ""
        with self.lock:
            for node in self._canvas_locked()["nodes"]:
                w = node.get("window") or {}
                wexe = str(w.get("exe") or "").strip()
                if wexe and os.path.normcase(wexe) == target_norm:
                    existing_id = str(node.get("id") or "")
                    break
        if existing_id:
            # 已在画布：隐藏模式正常确保实例存活；关闭模式直接返回原节点，长耗时操作放在锁外
            if self.hidden_mode() == HIDDEN_MODE_OFF:
                with self.lock:
                    existing = self._canvas_node_locked(node_id=existing_id)
                out = copy.deepcopy(existing) if existing is not None else None
            else:
                out = self.migrate_canvas_node_to_hidden(existing_id, auto_restart_l2=True)
            if out is None:
                raise EngineError("该应用的画布节点已不存在，请重新选择")
            out["already_present"] = True
            return out
        # 程序已在主桌面运行：直接连接并迁移该窗口
        try:
            running = winwindows.list_windows(limit=500)
        except Exception:  # noqa: BLE001
            running = []
        for win in running:
            wexe = str(win.get("exe") or "").strip()
            if wexe and os.path.normcase(wexe) == target_norm:
                try:
                    item = dict(win)
                    item["birth"] = host_hidden.process_birth(int(item["pid"]))
                    return self.connect_window(item)
                except Exception:  # noqa: BLE001
                    continue
        key = "win-" + secrets.token_hex(4)
        label = str(name or "").strip() or Path(exe_path).stem
        wd = str(workdir or "").strip() or str(Path(exe_path).resolve().parent)
        args = [str(a) for a in (app_args or [])]
        mode = self.hidden_mode()
        target: dict
        if mode != HIDDEN_MODE_OFF:
            try:
                hidden = host_hidden.launch(key, exe_path, workdir=wd, app_args=args or None, timeout=25.0)
            except Exception as exc:  # noqa: BLE001
                raise EngineError(f"启动应用「{label}」失败：{exc}") from exc
            win = host_hidden.wait_hidden_window(hidden, exe=exe_path, timeout=18.0)
            if win is None:
                win = self._wait_hidden_any_window(hidden, timeout=5.0)
            if win is None:
                host_hidden.stop(hidden, kill_app=True)
                raise EngineError(f"「{label}」未能在隐藏桌面创建窗口（可能启动失败、需要登录或需要管理员权限）")
            new_pid = int(win.get("pid") or hidden.get("appPid") or 0)
            hidden["windowPid"] = new_pid
            target = dict(
                id=key,
                pid=new_pid,
                hwnd=int(win.get("hwnd") or 0),
                birth=host_hidden.process_birth(new_pid),
                tier="直连",
                letter="窗",
                status="running",
                label=label,
                app_name=label,
                exe=str(win.get("exe") or exe_path),
                title=str(win.get("title") or ""),
                hidden=hidden,
                hidden_desktop=True,
            )
        else:
            try:
                info = host_hidden.launch_visible(key, exe_path, workdir=wd, app_args=args or None, timeout=25.0)
            except Exception as exc:  # noqa: BLE001
                raise EngineError(f"启动应用「{label}」失败：{exc}") from exc
            new_pid = int(info.get("pid") or 0)
            target = dict(
                id=key,
                pid=new_pid,
                hwnd=int(info.get("hwnd") or 0),
                birth=str(info.get("birth") or host_hidden.process_birth(new_pid)),
                tier="直连",
                letter="窗",
                status="running",
                label=label,
                app_name=label,
                exe=str(info.get("exe") or exe_path),
                title=str(info.get("title") or ""),
                hidden_desktop=False,
                force_visible=True,
            )
        with self.lock:
            node = self.add_canvas_node(key, window=target, _skip_hidden_migrate=True)
            if mode != HIDDEN_MODE_OFF:
                self._log_locked("info", f"已启动「{label}」并在隐藏桌面加入画布（进程 {new_pid}）", key)
            else:
                self._log_locked("info", f"已在主桌面启动「{label}」并加入画布（进程 {new_pid}）", key)
            self._persist_locked()
            return node

    def add_canvas_node(self, slot_id: str, x=None, y=None, *, window=None, _skip_hidden_migrate: bool = False) -> dict:
        """把槽位或窗口加入协作画布，并自动生成 MCP 绑定；画布内对象自动迁入隐藏桌面。"""
        already = False
        node_id = ""
        with self.lock:
            slot = window or self._slot_locked(slot_id)
            canvas = self._canvas_locked()
            nodes = canvas["nodes"]
            existing = self._canvas_node_locked(slot_id=slot_id)
            if existing is not None:
                already = True
                changed = False
                if existing.get("ai_control") is None:
                    existing["ai_control"] = False
                    changed = True
                if not (isinstance(existing.get("mcp"), dict) and existing["mcp"].get("linked")):
                    existing["mcp"] = _canvas_mcp_binding(existing.get("id", ""), slot)
                    existing["updated_at"] = now_iso()
                    self._log_locked("success", f"已为画布中的「{slot['label']}」自动补全 MCP 链接", slot_id)
                    changed = True
                else:
                    tools = list(existing["mcp"].get("slot_tools") or [])
                    missing = [t for t in CANVAS_SLOT_TOOLS if t not in tools]
                    if missing:
                        existing["mcp"]["slot_tools"] = tools + missing
                        existing["updated_at"] = now_iso()
                        changed = True
                if changed:
                    self._persist_locked()
                node_id = existing["id"]
            else:
                x_val = None if x is None else _canvas_coord(x, "x")
                y_val = None if y is None else _canvas_coord(y, "y")
                if x_val is None or y_val is None:
                    auto_x, auto_y = CANVAS_AUTO_POSITIONS[len(nodes) % len(CANVAS_AUTO_POSITIONS)]
                    for cand_x, cand_y in CANVAS_AUTO_POSITIONS:
                        if all(
                            abs(float(n.get("x", 0.5)) - cand_x) > 0.06 or abs(float(n.get("y", 0.5)) - cand_y) > 0.06
                            for n in nodes
                        ):
                            auto_x, auto_y = cand_x, cand_y
                            break
                    x_val = auto_x if x_val is None else x_val
                    y_val = auto_y if y_val is None else y_val
                existing_ids = {n.get("id") for n in nodes}
                node_id = "cv-" + secrets.token_hex(3)
                while node_id in existing_ids:
                    node_id = "cv-" + secrets.token_hex(3)
                now = now_iso()
                node = {
                    "id": node_id,
                    "slot_id": slot_id,
                    "label": slot.get("label", ""),
                    "letter": slot.get("letter", "A"),
                    "app_name": slot.get("app_name", ""),
                    "tier": slot.get("tier"),
                    "x": x_val,
                    "y": y_val,
                    "mcp": _canvas_mcp_binding(node_id, slot),
                    "ai_control": False,
                    "added_at": now,
                    "updated_at": now,
                }
                if window:
                    node["window"] = window
                    node["mcp"]["slot_tools"] = CANVAS_SLOT_TOOLS[6:]
                    node["hidden_desktop"] = bool(hidden_desktop.slot_endpoint(window))
                else:
                    node["hidden_desktop"] = bool(hidden_desktop.slot_endpoint(slot))
                nodes.append(node)
                self._log_locked("success", f"已将「{slot['label']}」加入协作画布，并自动链接 MCP 中转（buddydock_canvas）", slot_id)
                self._persist_locked()

        out = None
        if not _skip_hidden_migrate and not self.demo and self.hidden_mode() != HIDDEN_MODE_OFF:
            try:
                out = self.migrate_canvas_node_to_hidden(node_id, auto_restart_l2=True)
            except EngineError as exc:
                with self.lock:
                    self._log_locked("warn", f"自动迁入隐藏桌面未完成：{exc}", slot_id)
                    self._persist_locked()
                out = None
        if out is None:
            with self.lock:
                out = copy.deepcopy(self._canvas_node_locked(node_id=node_id))
        out["already_present"] = already
        return out

    def migrate_canvas_node_to_hidden(self, node_id: str, *, auto_restart_l2: bool = True) -> dict:
        """确保画布节点在隐藏桌面运行：直连窗口重启到隐藏桌面，L2 槽位重启为隐藏启动，L3 改无窗口。

        隐藏桌面模式为「关闭」时不做任何迁移，画布节点保持在普通桌面。
        """
        with self.lock:
            node = self._canvas_node_locked(node_id=node_id)
            if node is None:
                raise EngineError("画布中没有该软件")
            if self.demo:
                return copy.deepcopy(node)
            if self.hidden_mode() == HIDDEN_MODE_OFF:
                return copy.deepcopy(node)
            window = copy.deepcopy(node.get("window")) if node.get("window") else None
            slot_id = str(node.get("slot_id") or "")
            slot = None
            if window is None:
                slot = next((s for s in self.store.data.get("slots", []) if s.get("id") == slot_id), None)
                if slot is None:
                    return copy.deepcopy(node)
                slot = copy.deepcopy(slot)

        if window is not None:
            key = str(window.get("id") or slot_id or node_id)
            hidden_ep = hidden_desktop.slot_endpoint(window)
            if hidden_ep and window.get("status") == "running":
                alive = False
                try:
                    res = hidden_desktop.call(hidden_ep, "list_windows", {"limit": 200}, timeout=1.5) or {}
                    target_pid = int(window.get("pid") or 0)
                    exe_l = str(window.get("exe") or "").strip().lower()
                    for w in res.get("windows") or []:
                        if target_pid and int(w.get("pid") or 0) == target_pid:
                            alive = True
                            break
                        if exe_l and str(w.get("exe") or "").strip().lower() == exe_l:
                            alive = True
                            break
                except Exception:  # noqa: BLE001
                    alive = False
                if alive:
                    with self.lock:
                        fresh = self._canvas_node_locked(node_id=node_id)
                        if fresh is not None:
                            fresh["hidden_desktop"] = True
                            return copy.deepcopy(fresh)
                    return copy.deepcopy(node)
                # 代理已退出或应用窗口已关闭：按保存的程序路径在隐藏桌面重新拉起
                exe = str(window.get("exe") or "").strip()
                if not exe or not Path(exe).is_file():
                    raise EngineError("隐藏桌面实例已退出，且无法定位程序路径，请重新连接该窗口")
                old_hidden = window.get("hidden")
                if isinstance(old_hidden, dict):
                    host_hidden.stop(old_hidden, kill_app=True, timeout=1.0)
                hidden = host_hidden.launch(key, exe, workdir=os.path.dirname(exe), timeout=25.0)
                hidden_win = host_hidden.wait_hidden_window(hidden, exe=exe, timeout=20.0)
                if hidden_win is None:
                    host_hidden.stop(hidden, kill_app=True)
                    raise EngineError("隐藏桌面实例已退出，自动重启失败（程序未能在隐藏桌面创建窗口）")
                hidden["windowPid"] = int(hidden_win.get("pid") or 0)
                new_pid = int(hidden_win.get("pid") or hidden.get("appPid") or 0)
                with self.lock:
                    fresh = self._canvas_node_locked(node_id=node_id)
                    if fresh is None:
                        host_hidden.stop(hidden, kill_app=True)
                        raise EngineError("画布节点已被移除，已停止隐藏桌面实例")
                    target = fresh.setdefault("window", {})
                    target.update(
                        pid=new_pid,
                        hwnd=int(hidden_win.get("hwnd") or 0),
                        birth=host_hidden.process_birth(new_pid),
                        exe=str(hidden_win.get("exe") or exe),
                        title=str(hidden_win.get("title") or target.get("title") or ""),
                        hidden=hidden,
                        hidden_desktop=True,
                        status="running",
                    )
                    target.pop("hidden_migration_error", None)
                    fresh["hidden_desktop"] = True
                    fresh["updated_at"] = now_iso()
                    self._log_locked(
                        "success",
                        f"已重新启动隐藏桌面实例「{fresh.get('label') or fresh.get('slot_id') or ''}」（进程 {new_pid}）",
                        fresh.get("slot_id"),
                    )
                    self._persist_locked()
                    return copy.deepcopy(fresh)
            old_pid = int(window.get("pid") or 0)
            old_hwnd = int(window.get("hwnd") or 0)
            exe = str(window.get("exe") or "").strip()
            if not host_hidden._process_alive(old_pid):
                raise EngineError("原窗口已关闭，跳过迁入隐藏桌面")
            stored_birth = str(window.get("birth") or "").strip()
            if stored_birth:
                actual_birth = host_hidden.process_birth(old_pid)
                if actual_birth and actual_birth != stored_birth:
                    raise EngineError("原窗口已关闭，跳过迁入隐藏桌面")
            if not exe:
                # 1.6.0 及更早的直连节点未保存程序路径，按存活 PID 回填
                exe = host_hidden.process_exe(old_pid)
                if exe:
                    with self.lock:
                        fresh = self._canvas_node_locked(node_id=node_id)
                        if fresh is not None and fresh.get("window"):
                            fresh["window"]["exe"] = exe
            if not exe or not Path(exe).is_file():
                raise EngineError("无法定位窗口对应的程序路径，不能迁入隐藏桌面")
            if "\\$recycle.bin\\" in exe.lower():
                raise EngineError("程序文件位于回收站，无法自动重启，已跳过（请恢复程序后重新添加窗口）")
            try:
                live_windows = winwindows.list_windows(limit=500)
                has_target = any(
                    int(w.get("pid") or 0) == old_pid or (old_hwnd and int(w.get("hwnd") or 0) == old_hwnd)
                    for w in live_windows
                )
            except Exception:  # noqa: BLE001
                has_target = True
            if not has_target:
                raise EngineError("原窗口已关闭，跳过迁入隐藏桌面")
            hidden, hidden_win = host_hidden.migrate_window(key, old_pid, old_hwnd, exe, timeout=20.0)
            new_pid = int(hidden_win.get("pid") or hidden.get("appPid") or 0)
            with self.lock:
                fresh = self._canvas_node_locked(node_id=node_id)
                if fresh is None:
                    host_hidden.stop(hidden, kill_app=True)
                    raise EngineError("画布节点已被移除，已停止隐藏桌面实例")
                target = fresh.setdefault("window", {})
                target.update(
                    pid=new_pid,
                    hwnd=int(hidden_win.get("hwnd") or 0),
                    birth=host_hidden.process_birth(new_pid),
                    exe=str(hidden_win.get("exe") or exe),
                    title=str(hidden_win.get("title") or target.get("title") or ""),
                    hidden=hidden,
                    hidden_desktop=True,
                    status="running",
                )
                target.pop("hidden_migration_error", None)
                fresh["hidden_desktop"] = True
                fresh["updated_at"] = now_iso()
                self._log_locked(
                    "success",
                    f"已将窗口「{fresh.get('label') or fresh.get('slot_id') or ''}」自动迁入隐藏桌面（进程 {new_pid}），主桌面不再显示也不抢前台",
                    fresh.get("slot_id"),
                )
                self._persist_locked()
                return copy.deepcopy(fresh)

        assert slot is not None
        sid = slot["id"]
        tier = slot.get("tier")
        if tier == TIER_L2:
            if slot.get("status") == "running" and not hidden_desktop.slot_endpoint(slot):
                if not auto_restart_l2:
                    raise EngineError("槽位正在主桌面运行，重启该槽位后会自动进入隐藏桌面")
                provider = self._l2()
                if hasattr(provider, "relaunch_hidden"):
                    with self.lock:
                        live = self._slot_locked(sid)
                        live["status"] = "starting"
                        live["last_error"] = None
                        live["updated_at"] = now_iso()
                        self._log_locked("info", f"正在把「{live['label']}」重启到隐藏桌面", sid)
                        self._persist_locked()
                    try:
                        res = provider.relaunch_hidden(slot) or {}
                    except Exception as exc:  # noqa: BLE001
                        msg = str(exc) or "重启到隐藏桌面失败"
                        with self.lock:
                            live = self._slot_locked(sid)
                            live["status"] = "ready"
                            live["pid"] = None
                            live.pop("hidden", None)
                            live["last_error"] = msg
                            live["updated_at"] = now_iso()
                            self._log_locked("error", f"重启到隐藏桌面失败：{msg}", sid)
                            self._persist_locked()
                        raise EngineError(msg) from exc
                    with self.lock:
                        live = self._slot_locked(sid)
                        live["status"] = "running"
                        live["pid"] = res.get("pid")
                        live["last_error"] = None
                        live["updated_at"] = now_iso()
                        hidden_info = res.get("hidden") if isinstance(res.get("hidden"), dict) else None
                        if hidden_info:
                            live["hidden"] = hidden_info
                            self._log_locked(
                                "success",
                                f"已将「{live['label']}」自动迁入隐藏桌面（进程 {live.get('pid')}，桌面 {hidden_info.get('desktop')}）",
                                sid,
                            )
                        else:
                            live.pop("hidden", None)
                            self._log_locked("warn", "重启完成，但隐藏桌面代理未返回连接信息", sid)
                        self._persist_locked()
                else:
                    self.stop_slot(sid)
                    self.launch_slot(sid)
        elif tier == TIER_L3:
            if slot.get("status") == "running" and not slot.get("headless"):
                if not auto_restart_l2:
                    raise EngineError("虚拟机正在有窗口运行，重启该槽位后会自动切换为后台无窗口")
                self.stop_slot(sid)
                self.launch_slot(sid)
        with self.lock:
            fresh = self._canvas_node_locked(node_id=node_id)
            if fresh is not None:
                fresh_slot = next((s for s in self.store.data.get("slots", []) if s.get("id") == sid), {})
                fresh["hidden_desktop"] = bool(
                    hidden_desktop.slot_endpoint(fresh_slot) or fresh_slot.get("headless")
                )
                fresh["updated_at"] = now_iso()
                self._persist_locked()
                return copy.deepcopy(fresh)
            return copy.deepcopy(node)

    def ensure_all_canvas_hidden(self, *, auto_restart_l2: bool = True) -> list[dict]:
        """把当前画布中的所有节点逐一确保迁入隐藏桌面，返回每个节点的结果摘要。"""
        if self.demo or self.hidden_mode() == HIDDEN_MODE_OFF:
            return []
        with self.lock:
            node_ids = [str(n.get("id") or "") for n in self._canvas_locked().get("nodes", []) if n.get("id")]
        results: list[dict] = []
        for node_id in node_ids:
            with self.lock:
                existing = self._canvas_node_locked(node_id=node_id)
                if existing and (existing.get("window") or {}).get("hidden_migration_error"):
                    results.append({"node_id": node_id, "ok": True, "hidden_desktop": False, "skipped": True})
                    continue
            try:
                node = self.migrate_canvas_node_to_hidden(node_id, auto_restart_l2=auto_restart_l2)
                results.append({"node_id": node_id, "ok": True, "hidden_desktop": bool(node.get("hidden_desktop"))})
            except Exception as exc:  # noqa: BLE001
                msg = str(exc) or exc.__class__.__name__
                with self.lock:
                    node = self._canvas_node_locked(node_id=node_id)
                    slot_id = node.get("slot_id") if node else None
                    if node and node.get("window") and "已关闭" not in msg:
                        # 记录失败原因，避免每次启动重复尝试关闭（例如应用有未保存确认框）
                        node["window"]["hidden_migration_error"] = msg
                    if "已关闭" not in msg:
                        self._log_locked("warn", f"自动迁入隐藏桌面未完成：{msg}", slot_id)
                        self._persist_locked()
                results.append({"node_id": node_id, "ok": False, "error": msg})
        return results

    def move_canvas_node(self, node_id: str, x, y) -> dict:
        with self.lock:
            node = self._canvas_node_locked(node_id=node_id)
            if node is None:
                raise EngineError("画布中没有该软件")
            nx = _canvas_coord(x, "x")
            ny = _canvas_coord(y, "y")
            if node.get("x") == nx and node.get("y") == ny:
                return copy.deepcopy(node)
            node["x"] = nx
            node["y"] = ny
            node["updated_at"] = now_iso()
            self._persist_locked()
            return copy.deepcopy(node)

    def _save_controls_locked(self, previous_nodes: list, previous_logs: list, grant_node_id=None) -> None:
        try:
            self.store.save(grant_node_id=grant_node_id)
        except OSError as exc:
            # 中转以磁盘权限为准。保留原开关和日志，让用户看到真实状态并可重试急停。
            self._canvas_locked()["nodes"] = previous_nodes
            self.store.data["logs"] = previous_logs
            raise EngineError(f"AI 操控权限未能保存，原权限可能仍有效，请立即重试：{exc}") from exc
        self.revision += 1

    def set_canvas_control(self, node_id: str = "", slot_id: str = "", enabled: bool = False) -> dict:
        """开启/关闭画布节点的「允许 AI 操控」开关（默认关闭）。"""
        if not node_id and not slot_id:
            raise EngineError("需要 node_id 或 slot_id")
        with self.lock:
            node = self._canvas_node_locked(node_id=node_id, slot_id=slot_id)
            if node is None:
                raise EngineError("画布中没有该软件")
            if not isinstance(enabled, bool):
                raise EngineError("AI 操控开关必须是布尔值")
            if enabled and node.get("window") and not hidden_desktop.slot_endpoint(node["window"]):
                from core import external
                if not external.valid(node["window"]):
                    raise EngineError("窗口已失效，请移出后重新连接")
            flag = enabled
            if bool(node.get("ai_control")) != flag:
                previous_nodes = copy.deepcopy(self._canvas_locked()["nodes"])
                previous_logs = list(self.store.data["logs"])
                node["ai_control"] = flag
                node["updated_at"] = now_iso()
                label = node.get("label") or node.get("slot_id") or ""
                self._log_locked(
                    "warn" if flag else "info",
                    f"已{'允许' if flag else '关闭'} AI 操控「{label}」（界面点击/输入权限）",
                    node.get("slot_id"),
                )
                self._save_controls_locked(previous_nodes, previous_logs, node["id"] if flag else None)
            else:
                node.setdefault("ai_control", flag)
            return copy.deepcopy(node)

    def disable_all_ai_control(self) -> int:
        """急停：关闭所有画布节点的 AI 操控权限，返回被关闭的数量。"""
        with self.lock:
            nodes = self._canvas_locked()["nodes"]
            previous_nodes = copy.deepcopy(nodes)
            previous_logs = list(self.store.data["logs"])
            changed = 0
            for node in nodes:
                if bool(node.get("ai_control")):
                    node["ai_control"] = False
                    node["updated_at"] = now_iso()
                    changed += 1
            if changed:
                self._log_locked("warn", f"已急停：关闭了 {changed} 个画布软件的 AI 操控权限")
                self._save_controls_locked(previous_nodes, previous_logs)
            return changed

    def remove_canvas_node(self, node_id: str = "", slot_id: str = "") -> dict:
        """只把软件移出画布，不停止也不删除槽位与隔离环境。"""
        if not node_id and not slot_id:
            raise EngineError("需要 node_id 或 slot_id")
        with self.lock:
            canvas = self._canvas_locked()
            node = self._canvas_node_locked(node_id=node_id, slot_id=slot_id)
            if node is None:
                raise EngineError("画布中没有该软件")
            canvas["nodes"] = [n for n in canvas["nodes"] if n is not node]
            label = node.get("label") or node.get("slot_id") or ""
            window = node.get("window")
            if window:
                hidden_to_stop = hidden_desktop.slot_endpoint(window) and window.get("hidden")
                if not hidden_to_stop:
                    # 旧版本切换「临时显示到主桌面」时可能没真正结束隐藏桌面实例，
                    # 节点元数据里已没有 hidden 端点；按窗口 key 去磁盘查找仍存活的隐藏实例并清理，
                    # 否则单实例应用（如 Codex/Qoder）会继续把新启动请求转交给隐藏桌面里的旧进程。
                    saved_key = str(window.get("id") or node.get("slot_id") or "")
                    if saved_key:
                        try:
                            hidden_to_stop = host_hidden.load_saved(saved_key)
                        except Exception:  # noqa: BLE001
                            hidden_to_stop = None
                if hidden_to_stop:
                    try:
                        host_hidden.stop(hidden_to_stop, kill_app=True)
                        self._log_locked("info", f"已关闭隐藏桌面中的直连窗口实例「{label}」", node.get("slot_id"))
                    except Exception as exc:  # noqa: BLE001
                        self._log_locked("warn", f"关闭隐藏桌面直连窗口失败：{exc}", node.get("slot_id"))
            self._log_locked("info", f"已将「{label}」移出协作画布（槽位与隔离环境保留）", node.get("slot_id"))
            self._persist_locked()
            return copy.deepcopy(node)

    # ------------------------------------------------------------------ 多 Agent 协作模式（五种协作编排）
    def _collab_locked(self) -> dict:
        collab = self.store.data.get("collab")
        if not isinstance(collab, dict):
            collab = {"runs": []}
            self.store.data["collab"] = collab
        runs = collab_mod.normalize_runs(collab.get("runs"))
        if collab.get("runs") != runs:
            collab["runs"] = runs
        return collab

    def _init_collab_locked(self) -> None:
        """启动时补齐旧状态缺失的 collab 结构（只在确有变化时落盘）。"""
        before = copy.deepcopy(self.store.data.get("collab"))
        self._collab_locked()
        if self.store.data.get("collab") != before:
            self._persist_locked()

    def _collab_run_locked(self, run_id: str) -> dict:
        rid = str(run_id or "").strip()
        if not rid:
            raise EngineError("需要 run_id")
        for run in self._collab_locked()["runs"]:
            if run.get("id") == rid:
                return run
        raise EngineError("找不到该协作任务（可能已被移除）")

    def _collab_view_locked(self, run: dict) -> dict:
        """给界面与中转工具用的协作任务视图：附带模式说明、进度、步骤状态与节点存活情况。"""
        out = copy.deepcopy(run)
        out["mode_meta"] = collab_mod.mode_meta(out.get("mode"))
        out["status_meta"] = collab_mod.RUN_STATUS.get(out.get("status"), collab_mod.RUN_STATUS["draft"])
        out["progress"] = collab_mod.run_progress(out)
        out["hint"] = collab_mod.next_hint(out)
        nodes = {n.get("id"): n for n in self._canvas_locked()["nodes"]}
        slots = {s.get("id"): s for s in self.store.data.get("slots", [])}
        for step in out.get("steps", []):
            nid = step.get("node_id") or ""
            step["role_label"] = collab_mod.ROLE_LABELS.get(step.get("role"), step.get("role"))
            step["status_meta"] = collab_mod.STEP_STATUS.get(step.get("status"), collab_mod.STEP_STATUS["pending"])
            if not nid:
                # 空节点 = 由主 Agent / 用户裁决（聚合与决策模式未指定评估节点时）
                step["node_exists"] = True
                step["node_status"] = None
                continue
            node = nodes.get(nid)
            step["node_exists"] = node is not None
            slot = (node.get("window") or slots.get(node.get("slot_id"))) if node else None
            step["node_status"] = slot.get("status") if slot else None
        return out

    def collab_modes(self) -> list[dict]:
        """五种多 Agent 协作模式（并行 / 接手 / 审查迭代 / 委派 / 聚合决策）的说明与步骤蓝图。"""
        return collab_mod.mode_list()

    def collab_items(self) -> list[dict]:
        with self.lock:
            return [self._collab_view_locked(r) for r in self._collab_locked()["runs"]]

    def collab_get(self, run_id: str) -> dict:
        with self.lock:
            return self._collab_view_locked(self._collab_run_locked(run_id))

    def collab_create(
        self,
        mode: str,
        task: str,
        node_ids,
        *,
        title: str = "",
        judge_node_id: str = "",
        max_rounds: int = collab_mod.DEFAULT_MAX_ROUNDS,
        auto_start: bool = False,
    ) -> dict:
        """用画布节点创建协作任务：只编排步骤与记录交付，不代替 Agent 执行任务。"""
        if not isinstance(node_ids, (list, tuple)):
            raise EngineError("node_ids 必须是画布节点 ID 数组")
        cleaned: list[str] = []
        for item in node_ids:
            nid = str(item or "").strip() if isinstance(item, str) else ""
            if not nid:
                raise EngineError("node_ids 的每一项都必须是非空的画布节点 ID")
            cleaned.append(nid)
        try:
            key = collab_mod.normalize_mode(mode)
            with self.lock:
                nodes_by_id = {n.get("id"): n for n in self._canvas_locked()["nodes"]}
                nodes = []
                for nid in cleaned:
                    node = nodes_by_id.get(nid)
                    if node is None:
                        raise EngineError(f"画布中没有该节点：{nid}（请先把对应软件加入协作画布）")
                    nodes.append(
                        {
                            "id": nid,
                            "label": node.get("label") or node.get("app_name") or nid,
                            "letter": node.get("letter") or "",
                            "app_name": node.get("app_name") or "",
                        }
                    )
                judge = None
                judge_id = str(judge_node_id or "").strip()
                if judge_id:
                    jnode = nodes_by_id.get(judge_id)
                    if jnode is None:
                        raise EngineError(f"画布中没有评估节点：{judge_id}")
                    judge = {"id": judge_id, "label": jnode.get("label") or jnode.get("app_name") or judge_id}
                collab = self._collab_locked()
                existing = {r.get("id") for r in collab["runs"]}
                run_id = "cl-" + secrets.token_hex(3)
                while run_id in existing:
                    run_id = "cl-" + secrets.token_hex(3)
                run = collab_mod.build_run(
                    run_id, key, task, nodes, title=title, judge=judge, max_rounds=max_rounds
                )
                collab["runs"].append(run)
                collab_mod.trim_runs(collab["runs"])
                self._log_locked(
                    "success",
                    f"已创建协作任务「{run['title']}」（{collab_mod.MODES[key]['name']} · {len(nodes)} 个节点）",
                )
                if auto_start:
                    info = collab_mod.start_run(run)
                    self._log_locked(
                        "info", f"协作任务「{run['title']}」已开始：{len(info['activated'])} 个步骤进行中"
                    )
                self._persist_locked()
                return self._collab_view_locked(run)
        except collab_mod.CollabError as exc:
            raise EngineError(str(exc)) from exc

    def collab_start(self, run_id: str) -> dict:
        try:
            with self.lock:
                run = self._collab_run_locked(run_id)
                info = collab_mod.start_run(run)
                self._log_locked(
                    "info", f"协作任务「{run.get('title')}」已开始：{len(info['activated'])} 个步骤进行中"
                )
                self._persist_locked()
                return self._collab_view_locked(run)
        except collab_mod.CollabError as exc:
            raise EngineError(str(exc)) from exc

    def collab_complete(self, run_id: str, step_id: str = "", output: str = "", decision: str = "") -> dict:
        try:
            with self.lock:
                run = self._collab_run_locked(run_id)
                res = collab_mod.complete_step(run, step_id=step_id, output=output, decision=decision)
                step = res.get("step")
                title = run.get("title") or ""
                result = run.get("result") or {}
                if res.get("resolved"):
                    accepted = result.get("decision") == "accepted"
                    self._log_locked(
                        "success" if accepted else "warn",
                        f"协作任务「{title}」已人工裁决：{result.get('note') or ''}",
                    )
                elif res.get("blocked"):
                    self._log_locked(
                        "warn",
                        f"协作任务「{title}」已用满 {run.get('max_rounds')} 轮审查仍未通过，等待人工裁决",
                    )
                elif step is not None:
                    step_title = step.get("title") or step.get("id")
                    if res.get("next_round"):
                        self._log_locked(
                            "warn",
                            f"协作任务「{title}」审查未通过（{step_title}），进入第 {run.get('round')} 轮修正",
                        )
                    elif res.get("run_status") == "done":
                        self._log_locked("success", f"协作任务「{title}」已完成（{step_title}）")
                    else:
                        extra = (
                            f"，新进行 {'、'.join(res.get('activated') or [])}"
                            if res.get("activated")
                            else ""
                        )
                        self._log_locked("info", f"已完成协作步骤「{step_title}」{extra}")
                self._persist_locked()
                out = self._collab_view_locked(run)
                sid = step.get("id") if step else ""
                out["step"] = next((s for s in out.get("steps", []) if s.get("id") == sid), None) if sid else None
                out["activated"] = list(res.get("activated") or [])
                out["next_round"] = bool(res.get("next_round"))
                out["resolved"] = bool(res.get("resolved"))
                return out
        except collab_mod.CollabError as exc:
            raise EngineError(str(exc)) from exc

    def collab_cancel(self, run_id: str) -> dict:
        try:
            with self.lock:
                run = self._collab_run_locked(run_id)
                collab_mod.cancel_run(run)
                self._log_locked("info", f"协作任务「{run.get('title')}」已取消")
                self._persist_locked()
                return self._collab_view_locked(run)
        except collab_mod.CollabError as exc:
            raise EngineError(str(exc)) from exc

    def collab_remove(self, run_id: str) -> dict:
        with self.lock:
            collab = self._collab_locked()
            run = self._collab_run_locked(run_id)
            collab["runs"] = [r for r in collab["runs"] if r is not run]
            self._log_locked("info", f"已删除协作任务「{run.get('title')}」")
            self._persist_locked()
            return copy.deepcopy(run)

    # ------------------------------------------------------------------ 环境与提供者
    def _l2(self) -> L2Provider:
        if self._l2_provider is None:
            self._l2_provider = L2Provider(work_root=self.work_root)
        return self._l2_provider

    def _l3(self) -> VirtualBoxProvider:
        if self._l3_provider is None:
            self._l3_provider = VirtualBoxProvider(work_root=self.work_root)
        return self._l3_provider

    def environment_info(self, force: bool = False, detect_l3: bool = True) -> dict:
        """运行环境信息。

        detect_l3=False 时只读取状态文件里的模板配置，不调用 VBoxManage（毫秒级返回），
        供界面首屏立即渲染；完整检测随后在后台线程执行并刷新界面。
        """
        with self.lock:
            if detect_l3 and self._env_cache is not None and not force:
                return copy.deepcopy(self._env_cache)
            settings = self.store.data["settings"]
            templates = copy.deepcopy(settings.get("templates") or [])
            info = {
                "demo": self.demo,
                "os": "Windows（演示环境）" if self.demo else platform_summary(),
                "admin": True if self.demo else is_admin(),
                "data_dir": str(self.store.path.parent),
                "state_file": str(self.store.path),
                "work_root": str(self.store.data.get("work_root") or self.work_root),
                "l2": {
                    "ready": True,
                    "provider": "演示后端" if self.demo else "Windows 本地用户与进程令牌",
                },
                "l3": {
                    "available": False,
                    "path": "",
                    "version": "",
                    "error": "",
                    "templates": templates,
                    "default_template": settings.get("default_template"),
                    "detected_vms": [],
                },
            }
            if detect_l3:
                self._env_generation += 1
                generation = self._env_generation
                if not self.demo:
                    provider = self._l3()
        # VBoxManage 可能耗时数秒。后台探测时释放状态锁，保持 UI 轮询可用。
        if self.demo:
            info["l3"].update(available=True, path="VirtualBox（演示模拟器）",
                              version="demo", detected_vms=["Win11-WorkBuddy-Base"])
        elif detect_l3:
            detected = provider.detect()
            info["l3"].update({k: detected[k] for k in ("available", "path", "version", "error")})
            if detected["available"]:
                try:
                    info["l3"]["detected_vms"] = provider.list_vms()
                except L3Error:
                    pass
        else:
            info["l3"]["pending"] = True
        if detect_l3:
            with self.lock:
                if generation == self._env_generation:
                    self._env_cache = copy.deepcopy(info)
                else:
                    settings = self.store.data["settings"]
                    info["l3"]["templates"] = copy.deepcopy(settings.get("templates") or [])
                    info["l3"]["default_template"] = settings.get("default_template")
        return info

    def _invalidate_env_locked(self) -> None:
        self._env_generation += 1
        self._env_cache = None

    def _l3_ready_locked(self, template: str | None) -> bool:
        if not template:
            return False
        if self.demo:
            return True
        env = self.environment_info()
        return bool(env["l3"]["available"])

    # ------------------------------------------------------------------ 来源识别
    def inspect(self, path: str) -> dict:
        if not str(path or "").strip():
            raise EngineError("请拖入安装目录、主程序或快捷方式")
        if self.demo:
            low = str(path).lower()
            if "codex" in low or "chatgpt" in low:
                return {
                    "name": "Codex",
                    "root": r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1215.2850.0_x64__2p2nqsd0c76g0\app",
                    "exe": "ChatGPT.exe",
                    "kind": "msix",
                    "raw_path": str(path),
                    "app_id": APP_CODEX,
                    "launch_kind": "desktop",
                }
            name = Path(str(path).strip().strip('"')).name or "WorkBuddy"
            if name.lower().endswith((".exe", ".lnk")):
                name = "WorkBuddy"
            elif "workbuddy" not in name.lower():
                name = "WorkBuddy（演示）"
            return {
                "name": "WorkBuddy",
                "root": r"C:\Program Files\WorkBuddy",
                "exe": "WorkBuddy.exe",
                "kind": "demo",
                "raw_path": str(path),
                "demo_label": name,
                "app_id": APP_WORKBUDDY,
                "launch_kind": "desktop",
            }
        fn = self.inspector or inspect_source
        try:
            return fn(path)
        except Exception as exc:  # SourceError / WinOpsError
            raise EngineError(str(exc)) from exc

    def detect_source(self, app_id: str) -> dict:
        """检测本机已安装的目标应用，返回可直接交给 create_slots 的来源信息。"""
        app_id = (app_id or "").strip().lower()
        if app_id != APP_CODEX:
            raise EngineError("目前仅支持检测本机 Codex 安装")
        if self.demo:
            return self.inspect("codex")
        try:
            src = locate_codex_install()
        except Exception as exc:  # noqa: BLE001
            raise EngineError(f"检测本机 Codex 失败：{exc}") from exc
        if not src:
            raise EngineError(
                "未检测到本机 Codex。请先安装 Codex 桌面应用（Microsoft Store）或 Codex CLI，"
                "或直接把 Codex 安装目录 / codex.exe 拖入窗口。"
            )
        return src

    # ------------------------------------------------------------------ 智能方案
    def plan_objective(self) -> str:
        with self.lock:
            raw = self.store.data["settings"].get("plan_objective")
        return planner.objective_meta(raw)["id"]

    def set_plan_objective(self, objective: str) -> dict:
        key = str(objective or "").strip().lower()
        if key not in planner.OBJECTIVES:
            raise EngineError("未知的智能方案目标：" + str(objective))
        meta = planner.objective_meta(key)
        with self.lock:
            self.store.data["settings"]["plan_objective"] = key
            self._log_locked("info", f"智能方案目标已设为「{meta['label']}」：{meta['desc']}")
            self._persist_locked()
        return meta

    def hidden_mode(self) -> str:
        """当前隐藏桌面模式：off / canvas（只隐藏画布内应用）/ all。

        兼容旧状态：只有 hidden_desktop 布尔值时，true 视为 all，false / 缺省视为 canvas。
        """
        with self.lock:
            settings = self.store.data.get("settings") or {}
            mode = str(settings.get("hidden_mode") or "").strip().lower()
            if mode in VALID_HIDDEN_MODES:
                return mode
            return HIDDEN_MODE_ALL if settings.get("hidden_desktop") is True else DEFAULT_HIDDEN_MODE

    def hidden_desktop_enabled(self) -> bool:
        """兼容旧接口：只有「全部隐藏」模式才视为开启全局隐藏。"""
        return self.hidden_mode() == HIDDEN_MODE_ALL

    def set_hidden_mode(self, mode: str) -> dict:
        """设置隐藏桌面模式：off / canvas / all。影响之后启动或加入画布的软件，已运行的不强制切换。"""
        value = str(mode or "").strip().lower()
        if value not in VALID_HIDDEN_MODES:
            raise EngineError("未知的隐藏桌面模式：" + str(mode))
        meta = hidden_mode_meta(value)
        with self.lock:
            settings = self.store.data.setdefault("settings", {})
            settings["hidden_mode"] = value
            # 同步旧布尔字段，兼容旧版本与只认 hidden_desktop 的调用方
            settings["hidden_desktop"] = value == HIDDEN_MODE_ALL
            if value == HIDDEN_MODE_OFF:
                self._log_locked(
                    "info",
                    "隐藏桌面模式已设为「关闭」：之后启动或加入画布的软件都留在主桌面显示，不再自动迁入隐藏桌面；已隐藏的软件需「临时显示到主桌面」或重启生效",
                )
            elif value == HIDDEN_MODE_CANVAS:
                self._log_locked(
                    "info",
                    "隐藏桌面模式已设为「只隐藏画布内应用」：只有加入画布的软件/直连窗口会自动迁入隐藏桌面，未加入画布的隔离槽位在主桌面显示",
                )
            else:
                self._log_locked(
                    "info",
                    "隐藏桌面模式已设为「全部隐藏（实验）」：之后启动的 L2 槽位（含未加入画布）都会运行在隐藏桌面（仅 UIA 控件方式可靠，真实键鼠/拖拽不可用）",
                )
            self._persist_locked()
        return {"hidden_mode": value, "hidden_desktop": value == HIDDEN_MODE_ALL}

    def set_hidden_desktop(self, enabled: bool) -> dict:
        """兼容旧接口：开启=全部隐藏，关闭=只隐藏画布内应用。"""
        value = HIDDEN_MODE_ALL if bool(enabled) else HIDDEN_MODE_CANVAS
        self.set_hidden_mode(value)
        return {"hidden_desktop": bool(enabled)}

    def plan_auto(
        self,
        source: dict | None = None,
        accounts: int = 2,
        objective: str | None = None,
        record: bool = True,
    ) -> dict:
        """探测硬件与环境，生成候选隔离方案并按目标权重评分，返回推荐方案（不创建槽位）。"""
        with self.lock:
            settings = self.store.data["settings"]
            obj = planner.objective_meta(objective or settings.get("plan_objective") or planner.DEFAULT_OBJECTIVE)["id"]
            env = self.environment_info()
            existing = copy.deepcopy(self.store.data.get("slots") or [])
            l3_mem = settings.get("l3_memory_mb")
            work_root = self.store.data.get("work_root") or self.work_root
        hardware = planner.probe_hardware(work_root)
        plan = planner.build_plan(
            source,
            accounts=accounts,
            objective=obj,
            env=env,
            hardware=hardware,
            existing_slots=existing,
            l3_memory_mb=l3_mem,
        )
        if record:
            with self.lock:
                self.store.data["settings"]["plan_objective"] = obj
                rec = plan.get("recommended") or {}
                self.store.data["settings"]["last_plan"] = {
                    "created_at": plan.get("created_at"),
                    "objective": obj,
                    "recommended": rec.get("id"),
                    "summary": planner.summary_line(plan),
                    "scores": rec.get("scores"),
                }
                self._log_locked("info", planner.summary_line(plan))
                self._persist_locked()
        return plan

    def apply_auto_plan(
        self,
        source: dict | None,
        accounts: int = 2,
        objective: str | None = None,
        auto_prepare: bool = False,
    ) -> dict:
        """按智能方案推荐创建槽位（不删除、不修改已有槽位），可选立即准备。"""
        if not source or not source.get("exe") or not source.get("root"):
            raise EngineError("按智能方案创建需要完整的软件来源信息")
        plan = self.plan_auto(source, accounts=accounts, objective=objective)
        rec = plan.get("recommended")
        if not rec:
            note = (plan.get("notes") or ["没有可用的隔离方案"])[0]
            raise EngineError(note)
        specs = [{"label": s["label"], "tier": s["tier"]} for s in rec.get("specs") or []]
        ids = self.create_slots(source, specs)
        result: dict = {"plan": plan, "created_ids": ids, "slots": []}
        if auto_prepare:
            prepared = []
            errors: dict[str, str] = {}
            for sid in ids:
                try:
                    prepared.append(self.prepare_slot(sid))
                except EngineError as exc:
                    errors[sid] = str(exc)
            result["prepared"] = prepared
            result["prepare_errors"] = errors
        snap = self.snapshot()
        result["slots"] = [copy.deepcopy(s) for s in snap.get("slots", []) if s.get("id") in ids]
        return result

    # ------------------------------------------------------------------ 演示种子
    def _seed_demo(self) -> None:
        template_name = "Win11-WorkBuddy-Base"
        now = now_iso()
        with self.lock:
            settings = self.store.data["settings"]
            settings["templates"] = [
                {
                    "name": template_name,
                    "note": "Windows 11 · 预装 WorkBuddy · 2 vCPU / 6 GB",
                    "created_at": now,
                }
            ]
            settings["default_template"] = template_name
            settings["next_user_seq"] = 1
            self.store.data["slots"] = []
            self.store.data["logs"] = []
            specs = [
                ("WorkBuddy · 账号 A", TIER_L2),
                ("WorkBuddy · 账号 B", TIER_L3),
            ]
            ids = self._create_slots_locked(
                {
                    "name": "WorkBuddy",
                    "root": r"C:\Program Files\WorkBuddy",
                    "exe": "WorkBuddy.exe",
                    "kind": "directory",
                    "raw_path": r"C:\Program Files\WorkBuddy",
                },
                [{"label": label, "tier": tier} for label, tier in specs],
            )
            for slot in self.store.data["slots"]:
                if slot["id"] in ids:
                    slot["status"] = "ready"
                    slot["updated_at"] = now
            for slot in self.store.data["slots"]:
                if slot["id"] in ids:
                    self.add_canvas_node(slot["id"])
            # 演示协作任务：一条进行中的并行开发 + 一条已通过审查的审查与迭代
            self.store.data["collab"] = {"runs": []}
            nodes = self._canvas_locked()["nodes"]
            if len(nodes) >= 2:
                node_a, node_b = nodes[0]["id"], nodes[1]["id"]
                self.collab_create(
                    "parallel",
                    "并行实现「导出 PDF」：账号 A 负责导出引擎与排版，账号 B 负责入口与进度反馈，最后合并验收。",
                    [node_a, node_b],
                    title="导出 PDF · 端到端并行实现",
                    auto_start=True,
                )
                review = self.collab_create(
                    "review",
                    "按验收标准审查登录模块的输入校验与错误提示，列出问题与修改要求。",
                    [node_a, node_b],
                    title="登录模块输入校验 · 审查与加固",
                    auto_start=True,
                )
                steps = review.get("steps") or []
                if len(steps) >= 2:
                    self.collab_complete(
                        review["id"], steps[0]["id"], output="已补齐输入校验与错误提示，并补充 12 条单元测试，自检通过。"
                    )
                    self.collab_complete(
                        review["id"],
                        steps[1]["id"],
                        output="按验收标准逐项核对：边界输入与错误提示均符合，未发现阻断问题。",
                        decision="pass",
                    )
            self._log_locked("success", "演示环境已就绪：已生成 1 个 L2 应用级槽位与 1 个 L3 系统级槽位，并自动加入协作画布")
            self.store.data["demo_seeded"] = True
            self._persist_locked()

    def reset_demo(self) -> None:
        if not self.demo:
            raise EngineError("只有演示模式可以重置演示数据")
        self.store.reset()
        self._invalidate_env_locked()
        self._seed_demo()

    # ------------------------------------------------------------------ 创建
    def _next_letter_locked(self) -> str:
        used = {s.get("letter") for s in self.store.data["slots"]}
        for letter in "ABCDEF":
            if letter not in used:
                return letter
        return "A"

    def _next_user_locked(self, prefix: str = "WB") -> str:
        settings = self.store.data["settings"]
        prefix = "".join(ch for ch in str(prefix or "WB").upper() if ch.isalnum())[:4] or "WB"
        # 兼容旧状态文件：WorkBuddy 沿用 next_user_seq，其他应用使用独立序号
        key = "next_user_seq" if prefix == "WB" else f"next_user_seq_{prefix}"
        seq = int(settings.get(key) or 1)
        existing = {
            (s.get("l2") or {}).get("user")
            for s in self.store.data["slots"]
            if s.get("l2")
        }
        while True:
            name = f"BD_{prefix}{seq:02d}"
            seq += 1
            if name not in existing:
                settings[key] = seq
                return name

    def _create_slots_locked(self, source: dict, specs: list[dict]) -> list[str]:
        settings = self.store.data["settings"]
        templates = settings.get("templates") or []
        default_template = settings.get("default_template") or (templates[0]["name"] if templates else None)
        base = Path(self.store.data.get("work_root") or self.work_root)
        ids = []
        for spec in specs:
            tier = spec.get("tier")
            if tier not in VALID_TIERS:
                raise EngineError("隔离级别只能是 L2 或 L3")
            label = (spec.get("label") or "").strip()
            letter = self._next_letter_locked()
            if not label:
                label = default_slot_label(source.get("name") or "客户端", letter)
            if len(label) > 40:
                raise EngineError("客户端名称不能超过 40 个字符")
            sid = secrets.token_hex(4)
            while any(s["id"] == sid for s in self.store.data["slots"]):
                sid = secrets.token_hex(4)
            now = now_iso()
            app_id = str(source.get("app_id") or "").lower()
            if not app_id:
                app_id = detect_app_id(source.get("root") or "", source.get("exe") or "")
            profile = app_profile(app_id)
            if profile["id"] == "generic":
                app_id = ""
            src = {
                "name": source.get("name") or "应用",
                "root": source.get("root") or "",
                "exe": source.get("exe") or "",
                "kind": source.get("kind") or "directory",
                "raw_path": source.get("raw_path") or "",
                "app_id": app_id,
                "launch_kind": source.get("launch_kind") or "desktop",
            }
            slot = {
                "id": sid,
                "label": label,
                "letter": letter,
                "tier": tier,
                "status": "provisioning",
                "app_name": src["name"],
                "app_id": app_id,
                "source": src,
                "isolation_id": f"BD-{sid[:4].upper()}-{sid[4:].upper()}",
                "created_at": now,
                "updated_at": now,
                "pid": None,
                "last_error": None,
                "login": {
                    "saved_at": None,
                    "files": 0,
                    "dir": str(base / "slots" / sid / "login"),
                    "encrypted": True,
                    "sources": login_sources(app_id),
                },
                "l2": None,
                "l3": None,
            }
            if tier == TIER_L2:
                user = self._next_user_locked(profile["user_prefix"] if profile["id"] != "generic" else "AP")
                data_dir = user_data_dir(user, app_id, src["name"])
                slot["l2"] = {
                    "user": user,
                    "share_host_folders": False,
                    "install_dir": str(base / "slots" / sid / "app"),
                    "data_dir": data_dir,
                    "secret_file": str(base / "secrets" / f"{sid}.bin"),
                    "provider": "demo" if self.demo else "windows-user",
                }
                slot["status"] = "provisioning"
            else:
                template = default_template if any(t["name"] == default_template for t in templates) else (
                    templates[0]["name"] if templates else None
                )
                slot["l3"] = {
                    "provider": "virtualbox",
                    "template": template,
                    "vm_name": f"BD-L3-{sid[:6]}",
                    "vm_dir": str(base / "slots" / sid / "vm"),
                    "memory_mb": int(settings.get("l3_memory_mb") or 6144),
                    "cpus": int(settings.get("l3_cpus") or 2),
                }
                slot["status"] = "provisioning" if self._l3_ready_locked(template) else "needs_setup"
            self.store.data["slots"].append(slot)
            ids.append(sid)
            self._log_locked(
                "info",
                f"登记隔离客户端「{label}」· {TIER_META[tier]['short']}",
                sid,
            )
        return ids

    def create_slots(self, source: dict, specs: list[dict]) -> list[str]:
        with self.lock:
            if not specs or len(specs) > 6:
                raise EngineError("一次可创建 1–6 个隔离客户端")
            if not source or not source.get("exe") or not source.get("root"):
                raise EngineError("来源信息不完整，请重新拖入软件")
            # 先完成全部校验再落库：任何一个槽位参数不合法都不会留下半成品
            for spec in specs:
                if spec.get("tier") not in VALID_TIERS:
                    raise EngineError("隔离级别只能是 L2 或 L3")
                if len((spec.get("label") or "").strip()) > 40:
                    raise EngineError("客户端名称不能超过 40 个字符")
            backup = copy.deepcopy(self.store.data)
            try:
                ids = self._create_slots_locked(source, specs)
            except Exception:
                self.store.data = backup
                raise
            pending = [
                s for s in self.store.data["slots"] if s["id"] in ids and s["status"] == "needs_setup"
            ]
            if pending:
                self._log_locked(
                    "warn",
                    "系统级槽位待配置：请先在「虚拟机模板」登记可用的 VirtualBox 模板，再准备虚拟机",
                    pending[0]["id"],
                )
            self._persist_locked()
            return ids

    # ------------------------------------------------------------------ 准备
    def prepare_slot(self, slot_id: str) -> dict:
        with self.lock:
            slot = self._slot_locked(slot_id)
            if slot["status"] in ("ready", "running"):
                return copy.deepcopy(slot)
            tier = slot["tier"]
            if tier == TIER_L3:
                template = (slot.get("l3") or {}).get("template")
                if not template:
                    templates = self.store.data["settings"].get("templates") or []
                    template = self.store.data["settings"].get("default_template") or (
                        templates[0]["name"] if templates else None
                    )
                    if template:
                        slot["l3"]["template"] = template
                if not template:
                    raise EngineError("尚未登记 L3 虚拟机模板，无法准备系统级隔离环境")
            slot["status"] = "provisioning"
            slot["last_error"] = None
            slot["updated_at"] = now_iso()
            if tier == TIER_L2:
                self._log_locked("info", f"开始准备应用级隔离：创建独立用户 {slot['l2']['user']} 并复制程序副本", slot_id)
            else:
                self._log_locked("info", f"开始准备系统级隔离：从模板 {slot['l3']['template']} 克隆虚拟机 {slot['l3']['vm_name']}", slot_id)
            self._persist_locked()

        result = {}
        try:
            if self.demo:
                result = self._demo_backend.prepare(slot)
            elif tier == TIER_L2:
                result = self._l2().provision(slot, slot["source"])
            else:
                template = slot["l3"]["template"]
                result = self._l3().prepare(slot, template)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc) or "隔离环境准备失败"
            with self.lock:
                slot = self._slot_locked(slot_id)
                slot["status"] = "error"
                slot["last_error"] = msg
                slot["updated_at"] = now_iso()
                self._log_locked("error", f"准备失败：{msg}", slot_id)
                self._persist_locked()
            raise EngineError(msg) from exc

        with self.lock:
            slot = self._slot_locked(slot_id)
            if tier == TIER_L3 and result.get("vm_dir"):
                slot["l3"]["vm_dir"] = result["vm_dir"]
            slot["status"] = "ready"
            slot["pid"] = None
            slot["last_error"] = None
            slot["updated_at"] = now_iso()
            if self.demo:
                message = "演示：隔离环境已就绪"
            elif tier == TIER_L2:
                message = f"应用级隔离就绪：用户 {slot['l2']['user']} 与独立副本已创建"
            else:
                message = f"系统级隔离就绪：虚拟机 {slot['l3']['vm_name']} 已克隆并配置完成"
            self._log_locked("success", message, slot_id)
            if (tier == TIER_L2 and not self.demo and result.get("hostAccess") is False
                    and slot["l2"].get("share_host_folders", True)):
                self._log_locked("warn", "未能授权访问本机文件（桌面 / 文档 / 下载等），隔离客户端可能打不开你的文件", slot_id)
            self._persist_locked()
            return copy.deepcopy(slot)

    # ------------------------------------------------------------------ 启动 / 停止
    def launch_slot(self, slot_id: str) -> dict:
        with self.lock:
            slot = self._slot_locked(slot_id)
            if slot["status"] == "needs_setup":
                raise EngineError("隔离环境尚未完成配置，请先准备虚拟机模板")
            if slot["status"] == "error":
                raise EngineError("上次准备失败，请先重新准备隔离环境")
            if slot["status"] != "ready":
                raise EngineError("客户端当前不在可启动状态")
            slot["status"] = "starting"
            hidden_mode = self.hidden_mode()
            in_canvas = self._canvas_node_locked(slot_id=slot_id) is not None
            force_visible = slot["tier"] == TIER_L2 and bool(slot.get("force_visible"))
            hidden_wanted = (
                hidden_mode == HIDDEN_MODE_ALL or (hidden_mode == HIDDEN_MODE_CANVAS and in_canvas)
            ) and not force_visible
            l3_headless = bool(in_canvas and hidden_mode != HIDDEN_MODE_OFF)
            slot["last_error"] = None
            slot["updated_at"] = now_iso()
            self._log_locked("info", f"正在启动「{slot['label']}」", slot_id)
            self._persist_locked()

        pid = None
        res: dict = {}
        try:
            if self.demo:
                res = self._demo_backend.launch(slot) or {}
                pid = res.get("pid")
            elif slot["tier"] == TIER_L2:
                # 画布中的软件始终自动进入隐藏桌面；仅显式“临时显示到主桌面”的槽位例外
                res = self._l2().launch(slot, hidden_desktop=hidden_wanted) or {}
                pid = res.get("pid")
            else:
                res = self._l3().launch(slot, headless=l3_headless) or {}
                pid = None
        except Exception as exc:  # noqa: BLE001
            msg = str(exc) or "启动失败"
            with self.lock:
                slot = self._slot_locked(slot_id)
                slot["status"] = "ready"
                slot["last_error"] = msg
                slot["pid"] = None
                slot.pop("hidden", None)
                slot.pop("headless", None)
                slot["updated_at"] = now_iso()
                self._log_locked("error", f"启动失败：{msg}", slot_id)
                self._persist_locked()
            raise EngineError(msg) from exc

        with self.lock:
            slot = self._slot_locked(slot_id)
            slot["status"] = "running"
            slot["pid"] = pid
            slot["last_error"] = None
            slot["updated_at"] = now_iso()
            if slot["tier"] == TIER_L2:
                hidden_info = res.get("hidden") if hidden_wanted and isinstance(res.get("hidden"), dict) else None
                if hidden_info:
                    slot["hidden"] = hidden_info
                    self._log_locked(
                        "success",
                        f"客户端已在隐藏桌面启动（进程 {pid if pid is not None else '—'}，桌面 {hidden_info.get('desktop')}）：窗口不会出现在屏幕；请用界面快照/操作工具后台控制",
                        slot_id,
                    )
                else:
                    slot.pop("hidden", None)
                self._log_locked("success", f"客户端已启动（进程 {pid if pid is not None else '—'}）", slot_id)
                login = slot.setdefault("login", {})
                login.pop("restored_at", None)
                login["last_error"] = res.get("loginRestoreError") or None
                if res.get("loginRestored") and not login["last_error"]:
                    login["restored_at"] = now_iso()
                    login["last_error"] = None
                    count = int(res.get("loginRestored") or 0)
                    self._log_locked("info", f"已恢复上次关闭时保存的登录信息（{count} 项）", slot_id)
                if res.get("loginRestoreError"):
                    self._log_locked("warn", f"登录信息恢复失败：{res['loginRestoreError']}", slot_id)
                if res.get("hostAccess") is False and slot["l2"].get("share_host_folders", True):
                    self._log_locked("warn", "未能授权访问本机文件（桌面 / 文档 / 下载等），隔离客户端可能打不开你的文件", slot_id)
            else:
                slot["headless"] = l3_headless
                if l3_headless:
                    self._log_locked("success", f"虚拟机 {slot['l3']['vm_name']} 已在后台无窗口（headless）启动，不会弹出窗口", slot_id)
                else:
                    self._log_locked("success", f"虚拟机 {slot['l3']['vm_name']} 已启动", slot_id)
            self._persist_locked()
            return copy.deepcopy(slot)

    def stop_slot(self, slot_id: str) -> dict:
        with self.lock:
            slot = self._slot_locked(slot_id)
            if slot["status"] != "running":
                raise EngineError("客户端未在运行")
            slot["status"] = "stopping"
            slot["updated_at"] = now_iso()
            self._log_locked("info", f"正在停止「{slot['label']}」", slot_id)
            self._persist_locked()

        res: dict = {}
        try:
            if self.demo:
                res = self._demo_backend.stop(slot) or {}
            elif slot["tier"] == TIER_L2:
                res = self._l2().stop(slot) or {}
            else:
                res = self._l3().stop(slot) or {}
        except Exception as exc:  # noqa: BLE001
            msg = str(exc) or "停止失败"
            with self.lock:
                slot = self._slot_locked(slot_id)
                slot["status"] = "running"
                slot["last_error"] = msg
                slot["updated_at"] = now_iso()
                self._log_locked("error", f"停止失败：{msg}", slot_id)
                self._persist_locked()
            raise EngineError(msg) from exc

        with self.lock:
            slot = self._slot_locked(slot_id)
            slot["status"] = "ready"
            slot["pid"] = None
            slot.pop("hidden", None)
            slot.pop("headless", None)
            slot.pop("force_visible", None)
            slot["last_error"] = None
            slot["updated_at"] = now_iso()
            self._log_locked("success", "客户端已停止，隔离环境保留", slot_id)
            if slot["tier"] == TIER_L2 and "loginSaved" in res:
                files = int(res.get("loginSaved") or 0)
                login = slot.setdefault("login", {})
                login.pop("restored_at", None)
                if res.get("loginError"):
                    login["last_error"] = str(res["loginError"])
                    self._log_locked("warn", f"登录信息保存失败：{res['loginError']}", slot_id)
                else:
                    login["last_error"] = None
                    login["files"] = files
                    login["saved_at"] = now_iso() if files else None
                if files and not login["last_error"]:
                    self._log_locked("success", f"已加密保存登录信息（{files} 项），下次启动会自动恢复", slot_id)
                elif not login["last_error"]:
                    self._log_locked("info", "本次停止未发现登录信息（尚未登录或已退出登录）", slot_id)
            elif slot["tier"] == TIER_L3:
                self._log_locked("info", "虚拟机已正常关机，登录态保留在虚拟磁盘中", slot_id)
            self._persist_locked()
            return copy.deepcopy(slot)

    def set_slot_desktop_visible(self, slot_id: str, visible: bool) -> dict:
        """串行化显示桌面切换，避免连续点击触发并发迁移。"""
        if not self._desktop_switch_lock.acquire(blocking=False):
            raise EngineError("正在切换显示桌面，请稍候再试")
        try:
            return self._set_slot_desktop_visible_impl(slot_id, visible)
        finally:
            self._desktop_switch_lock.release()

    def _set_slot_desktop_visible_impl(self, slot_id: str, visible: bool) -> dict:
        """临时把运行中的 L2 槽位切到主桌面显示，或切回隐藏桌面（一次提权重启）。

        该切换只对当前这次运行生效：stop_slot 会清除 force_visible，之后重新启动仍遵循
        “画布内自动隐藏”的正常规则。
        """
        visible = bool(visible)
        with self.lock:
            slot = self._slot_locked(slot_id)
            if slot.get("tier") != TIER_L2:
                raise EngineError("只有 L2 槽位支持在主桌面与隐藏桌面之间切换")
            if slot["status"] != "running":
                raise EngineError("客户端未在运行，无法切换显示桌面")
            is_hidden = bool(hidden_desktop.slot_endpoint(slot))
            if visible and not is_hidden:
                return copy.deepcopy(slot)
            if not visible and is_hidden:
                return copy.deepcopy(slot)
            snapshot = copy.deepcopy(slot)
            previous = {
                "pid": slot.get("pid"),
                "hidden": copy.deepcopy(slot.get("hidden")),
                "force_visible": bool(slot.get("force_visible")),
            }
            slot["status"] = "starting"
            slot["last_error"] = None
            slot["updated_at"] = now_iso()
            self._log_locked(
                "info",
                f"正在把「{slot['label']}」{'临时显示到主桌面' if visible else '切回隐藏桌面'}（重启客户端）",
                slot_id,
            )
            self._persist_locked()

        try:
            if visible:
                res = self._l2().launch(snapshot, hidden_desktop=False, force_restart=True) or {}
            else:
                res = self._l2().launch(snapshot, hidden_desktop=True, force_restart=True) or {}
        except Exception as exc:  # noqa: BLE001
            msg = str(exc) or "切换显示桌面失败"
            with self.lock:
                slot = self._slot_locked(slot_id)
                if "授权已取消" in msg or "取消" in msg:
                    # UAC 被取消时旧实例仍在运行，恢复原状态
                    slot["status"] = "running"
                    slot["pid"] = previous["pid"]
                    if previous["hidden"]:
                        slot["hidden"] = previous["hidden"]
                    else:
                        slot.pop("hidden", None)
                    if previous["force_visible"]:
                        slot["force_visible"] = True
                    else:
                        slot.pop("force_visible", None)
                else:
                    slot["status"] = "ready"
                    slot["pid"] = None
                    slot.pop("hidden", None)
                    slot.pop("force_visible", None)
                slot["last_error"] = msg
                slot["updated_at"] = now_iso()
                self._log_locked("error", f"切换显示桌面失败：{msg}", slot_id)
                self._persist_locked()
            raise EngineError(msg) from exc

        with self.lock:
            slot = self._slot_locked(slot_id)
            slot["status"] = "running"
            slot["pid"] = res.get("pid")
            slot["last_error"] = None
            slot["updated_at"] = now_iso()
            if visible:
                slot.pop("hidden", None)
                slot["force_visible"] = True
                self._log_locked(
                    "success",
                    f"「{slot['label']}」已临时显示到主桌面（进程 {slot.get('pid') if slot.get('pid') is not None else '—'}）；停止后重新启动会恢复自动隐藏",
                    slot_id,
                )
            else:
                hidden_info = res.get("hidden") if isinstance(res.get("hidden"), dict) else None
                if hidden_info:
                    slot["hidden"] = hidden_info
                else:
                    slot.pop("hidden", None)
                slot.pop("force_visible", None)
                self._log_locked(
                    "success",
                    f"「{slot['label']}」已切回隐藏桌面（进程 {slot.get('pid') if slot.get('pid') is not None else '—'}）：窗口不会显示到前台",
                    slot_id,
                )
            if res.get("loginRestored"):
                login = slot.setdefault("login", {})
                login["restored_at"] = now_iso()
                login["last_error"] = None
            self._persist_locked()
            return copy.deepcopy(slot)

    def set_window_desktop_visible(self, node_id: str, visible: bool) -> dict:
        """串行化显示桌面切换，避免连续点击触发并发迁移。"""
        if not self._desktop_switch_lock.acquire(blocking=False):
            raise EngineError("正在切换显示桌面，请稍候再试")
        try:
            return self._set_window_desktop_visible_impl(node_id, visible)
        finally:
            self._desktop_switch_lock.release()

    def rehide_visible_canvas_windows(self) -> list[str]:
        """监视器调用：隐藏直连节点被主桌面重新打开时自动收回去。

        「关闭」模式不做任何隐藏，直接跳过。
        """
        if self.demo or self.hidden_mode() == HIDDEN_MODE_OFF or not self._desktop_switch_lock.acquire(blocking=False):
            return []
        try:
            with self.lock:
                nodes = [
                    copy.deepcopy(n)
                    for n in self._canvas_locked()["nodes"]
                    if isinstance(n.get("window"), dict)
                ]
            entries = []
            for node in nodes:
                w = node["window"]
                if not (w.get("hidden_desktop") or w.get("hidden")):
                    continue
                if w.get("force_visible") or w.get("hidden_migration_error"):
                    continue
                if w.get("status") != "running":
                    continue
                exe = str(w.get("exe") or "").strip()
                if not exe or not Path(exe).is_file():
                    continue
                entries.append((node, w, exe))
            if not entries:
                return []
            try:
                wins = winwindows.list_windows(limit=500)
            except Exception:  # noqa: BLE001
                wins = []
            changed: list[str] = []
            for node, w, exe in entries:
                target_exe = os.path.normcase(str(Path(exe).resolve()))
                matches = [
                    win for win in wins
                    if str(win.get("exe") or "")
                    and os.path.normcase(str(Path(str(win.get("exe"))).resolve())) == target_exe
                ]
                if not matches:
                    continue
                ep = hidden_desktop.slot_endpoint(w)
                live_windows: list = []
                if ep:
                    try:
                        res = hidden_desktop.call(ep, "list_windows", {"limit": 50}, timeout=1.2) or {}
                        live_windows = res.get("windows") or []
                    except Exception:  # noqa: BLE001
                        live_windows = []
                if live_windows:
                    for win in matches:
                        host_hidden.close_visible_target(
                            int(win.get("hwnd") or 0), int(win.get("pid") or 0), timeout=2.0
                        )
                    with self.lock:
                        fresh = self._canvas_node_locked(node_id=node["id"])
                        if fresh is not None:
                            self._log_locked(
                                "info",
                                f"检测到「{fresh.get('label') or node['id']}」在主桌面重复打开，已关闭主桌面窗口（隐藏桌面实例保持运行）",
                                fresh.get("slot_id"),
                            )
                            self._persist_locked()
                    continue
                key = str(w.get("id") or node.get("slot_id") or node["id"])
                old_hidden = w.get("hidden") if isinstance(w.get("hidden"), dict) else None
                try:
                    if old_hidden:
                        host_hidden.stop(old_hidden, kill_app=True, timeout=1.5)
                    for win in matches:
                        host_hidden.terminate_pid_tree(int(win.get("pid") or 0))
                    time.sleep(0.8)
                    new_hidden = host_hidden.launch(key, exe, workdir=os.path.dirname(exe), timeout=25.0)
                    hwin = host_hidden.wait_hidden_window(new_hidden, exe=exe, timeout=20.0)
                    if not hwin:
                        host_hidden.stop(new_hidden, kill_app=True)
                        continue
                    new_hidden["windowPid"] = int(hwin.get("pid") or 0)
                    new_pid = int(hwin.get("pid") or new_hidden.get("appPid") or 0)
                except Exception:  # noqa: BLE001
                    continue
                with self.lock:
                    fresh = self._canvas_node_locked(node_id=node["id"])
                    if fresh is None:
                        host_hidden.stop(new_hidden, kill_app=True)
                        continue
                    target = fresh.setdefault("window", {})
                    target.update(
                        pid=new_pid,
                        hwnd=int(hwin.get("hwnd") or 0),
                        birth=host_hidden.process_birth(new_pid),
                        exe=str(hwin.get("exe") or exe),
                        title=str(hwin.get("title") or target.get("title") or ""),
                        hidden=new_hidden,
                        hidden_desktop=True,
                        status="running",
                    )
                    target.pop("force_visible", None)
                    target.pop("hidden_migration_error", None)
                    fresh["hidden_desktop"] = True
                    fresh["updated_at"] = now_iso()
                    self._log_locked(
                        "success",
                        f"检测到「{fresh.get('label') or node['id']}」在主桌面重新出现，已自动迁回隐藏桌面（进程 {new_pid}）",
                        fresh.get("slot_id"),
                    )
                    self._persist_locked()
                    changed.append(node["id"])
            return changed
        finally:
            self._desktop_switch_lock.release()

    def _set_window_desktop_visible_impl(self, node_id: str, visible: bool) -> dict:
        """把画布中的隐藏直连窗口临时显示到主桌面，或切回隐藏桌面。"""
        visible = bool(visible)
        with self.lock:
            node = self._canvas_node_locked(node_id=node_id)
            if node is None:
                raise EngineError("画布中没有该软件")
            window = node.get("window")
            if not window:
                raise EngineError("该节点不是直连窗口，不能切换显示桌面")
            key = str(window.get("id") or window.get("slot_id") or node_id)
            exe = str(window.get("exe") or "").strip()
            hidden_info = window.get("hidden")
            is_hidden = bool(hidden_desktop.slot_endpoint(window)) and window.get("status") == "running"
            if visible and not is_hidden:
                return copy.deepcopy(node)
            if not visible and is_hidden:
                return copy.deepcopy(node)
            snapshot = copy.deepcopy(window)
        if not exe or not Path(exe).is_file():
            raise EngineError("无法定位窗口对应的程序路径，不能切换显示桌面")

        if visible:
            workdir = str((hidden_info or {}).get("workDir") or Path(exe).resolve().parent)
            if isinstance(hidden_info, dict):
                host_hidden.stop(hidden_info, kill_app=True, timeout=2.0)
            try:
                info = host_hidden.launch_visible(key, exe, workdir=workdir, app_args=[], timeout=25.0)
            except Exception as exc:  # noqa: BLE001
                msg = str(exc) or "无法显示到主桌面"
                with self.lock:
                    live = self._canvas_node_locked(node_id=node_id)
                    if live is not None:
                        self._log_locked("error", f"临时显示到主桌面失败：{msg}", live.get("slot_id"))
                        self._persist_locked()
                raise EngineError(msg) from exc
            new_pid = int(info.get("pid") or 0)
            with self.lock:
                fresh = self._canvas_node_locked(node_id=node_id)
                if fresh is None:
                    host_hidden.terminate_pid_tree(new_pid)
                    raise EngineError("画布节点已被移除，已关闭主桌面实例")
                target = fresh.setdefault("window", {})
                target.update(
                    pid=new_pid,
                    hwnd=int(info.get("hwnd") or 0),
                    birth=str(info.get("birth") or host_hidden.process_birth(new_pid)),
                    exe=str(info.get("exe") or exe),
                    title=str(info.get("title") or target.get("title") or ""),
                    status="running",
                    hidden_desktop=False,
                    force_visible=True,
                )
                target.pop("hidden", None)
                target.pop("hidden_migration_error", None)
                fresh["hidden_desktop"] = False
                fresh["updated_at"] = now_iso()
                self._log_locked(
                    "success",
                    f"已把窗口「{fresh.get('label') or fresh.get('slot_id') or ''}」临时显示到主桌面（进程 {new_pid}）",
                    fresh.get("slot_id"),
                )
                self._persist_locked()
                return copy.deepcopy(fresh)

        # 切回隐藏桌面：迁移当前主桌面窗口
        old_pid = int(snapshot.get("pid") or 0)
        old_hwnd = int(snapshot.get("hwnd") or 0)
        try:
            hidden, hidden_win = host_hidden.migrate_window(key, old_pid, old_hwnd, exe, timeout=25.0)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc) or "切回隐藏桌面失败"
            with self.lock:
                live = self._canvas_node_locked(node_id=node_id)
                if live is not None:
                    self._log_locked("error", f"切回隐藏桌面失败：{msg}", live.get("slot_id"))
                    self._persist_locked()
            raise EngineError(msg) from exc
        new_pid = int(hidden_win.get("pid") or hidden.get("appPid") or 0)
        with self.lock:
            fresh = self._canvas_node_locked(node_id=node_id)
            if fresh is None:
                host_hidden.stop(hidden, kill_app=True)
                raise EngineError("画布节点已被移除，已停止隐藏桌面实例")
            target = fresh.setdefault("window", {})
            target.update(
                pid=new_pid,
                hwnd=int(hidden_win.get("hwnd") or 0),
                birth=host_hidden.process_birth(new_pid),
                exe=str(hidden_win.get("exe") or exe),
                title=str(hidden_win.get("title") or target.get("title") or ""),
                hidden=hidden,
                hidden_desktop=True,
                status="running",
            )
            target.pop("force_visible", None)
            target.pop("hidden_migration_error", None)
            fresh["hidden_desktop"] = True
            fresh["updated_at"] = now_iso()
            self._log_locked(
                "success",
                f"已将窗口「{fresh.get('label') or fresh.get('slot_id') or ''}」切回隐藏桌面（进程 {new_pid}）",
                fresh.get("slot_id"),
            )
            self._persist_locked()
            return copy.deepcopy(fresh)

    # ------------------------------------------------------------------ 移除
    def remove_slot(self, slot_id: str, purge_profile: bool = True) -> dict:
        with self.lock:
            slot = self._slot_locked(slot_id)
            if slot["status"] in ("provisioning", "starting", "stopping"):
                raise EngineError("任务正在进行中，请等待完成后再移除")
            snapshot = copy.deepcopy(slot)
        try:
            if self.demo:
                self._demo_backend.remove(slot)
            elif slot["tier"] == TIER_L2:
                self._l2().remove(slot, purge_profile=purge_profile)
            else:
                self._l3().remove(slot)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc) or "移除失败"
            with self.lock:
                slot = self._slot_locked(slot_id)
                slot["last_error"] = msg
                slot["updated_at"] = now_iso()
                self._log_locked("error", f"移除失败：{msg}", slot_id)
                self._persist_locked()
            raise EngineError(msg) from exc

        with self.lock:
            self.store.data["slots"] = [s for s in self.store.data["slots"] if s["id"] != slot_id]
            canvas = self._canvas_locked()
            canvas["nodes"] = [n for n in canvas["nodes"] if n.get("slot_id") != slot_id]
            self._log_locked(
                "success",
                f"已移除「{snapshot['label']}」，隔离用户 / 副本 / 虚拟机已清理",
            )
            self._persist_locked()
            return snapshot

    # ------------------------------------------------------------------ 模板管理
    def register_template(self, name: str, note: str = "") -> None:
        name = (name or "").strip()
        if not name:
            raise EngineError("模板名称不能为空")
        with self.lock:
            templates = self.store.data["settings"].setdefault("templates", [])
            if any(t["name"] == name for t in templates):
                raise EngineError("该模板已经登记")
            if not self.demo:
                try:
                    vms = self._l3().list_vms()
                except L3Error as exc:
                    raise EngineError(str(exc)) from exc
                if name not in vms:
                    raise EngineError("VirtualBox 中没有找到同名虚拟机，请确认它已注册并保持关机状态")
            templates.append({"name": name, "note": (note or "").strip() or "自定义系统级隔离模板", "created_at": now_iso()})
            settings = self.store.data["settings"]
            if not settings.get("default_template"):
                settings["default_template"] = name
            self._invalidate_env_locked()
            self._log_locked("success", f"已登记 L3 虚拟机模板「{name}」")
            self._persist_locked()

    def remove_template(self, name: str) -> None:
        with self.lock:
            templates = self.store.data["settings"].get("templates") or []
            if any(s.get("tier") == TIER_L3 and (s.get("l3") or {}).get("template") == name for s in self.store.data["slots"]):
                raise EngineError("该模板仍被系统级槽位引用，无法移除")
            remaining = [t for t in templates if t["name"] != name]
            if len(remaining) == len(templates):
                raise EngineError("模板不存在")
            self.store.data["settings"]["templates"] = remaining
            if self.store.data["settings"].get("default_template") == name:
                self.store.data["settings"]["default_template"] = remaining[0]["name"] if remaining else None
            self._invalidate_env_locked()
            self._log_locked("info", f"已移除模板登记「{name}」")
            self._persist_locked()

    def set_default_template(self, name: str) -> None:
        with self.lock:
            templates = self.store.data["settings"].get("templates") or []
            if not any(t["name"] == name for t in templates):
                raise EngineError("模板不存在")
            self.store.data["settings"]["default_template"] = name
            self._invalidate_env_locked()
            self._log_locked("info", f"已设默认模板「{name}」")
            self._persist_locked()
