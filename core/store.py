"""JSON 状态持久化：原子写入、日志上限、损坏自恢复。"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path

from .models import APP_VERSION

MAX_LOGS = 400


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def clock() -> str:
    return datetime.now().strftime("%H:%M:%S")


def format_logs(logs) -> str:
    """把日志条目格式化为可导出的纯文本（每条一行）。"""
    lines = []
    for log in logs:
        ts = str(log.get("ts") or log.get("time") or "")
        level = str(log.get("level") or "info")
        message = str(log.get("message") or "")
        lines.append(f"[{ts}] [{level}] {message}")
    return ("\n".join(lines) + "\n") if lines else ""


def default_state(demo: bool = False) -> dict:
    return {
        "version": 1,
        "demo": demo,
        "settings": {
            "next_user_seq": 1,
            "templates": [],
            "default_template": None,
            "last_preset": "mixed",
            "hidden_desktop": False,
        },
        "slots": [],
        "canvas": {"nodes": []},
        "collab": {"runs": []},
        "logs": [],
        "demo_seeded": False,
        "meta": {"created_by": f"BuddyDock {APP_VERSION}"},
    }


class Store:
    """线程安全的简单 JSON 存储。引擎在 RLock 内调用，落盘原子替换。"""

    def __init__(self, path: str | os.PathLike, demo: bool = False, read_only: bool = False):
        self.path = Path(path)
        self.read_only = read_only
        self.demo = demo
        self._lock = threading.RLock()
        self.had_canvas = False
        self.had_state = self.path.exists()
        self.data = self._load()

    def _load(self) -> dict:
        base = default_state(self.demo)
        if not self.path.exists():
            return base
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("state root must be an object")
        except Exception:
            if self.read_only:
                return base
            # 宁可从干净状态开始，也不让界面因损坏文件无法启动
            try:
                backup = self.path.with_suffix(".corrupt.json")
                self.path.replace(backup)
            except OSError:
                pass
            return base
        self.had_canvas = isinstance(raw.get("canvas"), dict)
        merged = copy.deepcopy(base)
        merged.update(raw)
        merged["settings"] = {**base["settings"], **(raw.get("settings") or {})}
        if not isinstance(merged.get("slots"), list):
            merged["slots"] = []
        if not isinstance(merged.get("logs"), list):
            merged["logs"] = []
        canvas = raw.get("canvas")
        if not isinstance(canvas, dict) or not isinstance(canvas.get("nodes"), list):
            merged["canvas"] = {"nodes": []}
        collab = raw.get("collab")
        if not isinstance(collab, dict) or not isinstance(collab.get("runs"), list):
            merged["collab"] = {"runs": []}
        merged["demo"] = self.demo
        for node in merged["canvas"]["nodes"]:
            if isinstance(node, dict):
                node["ai_control"] = node.get("ai_control") is True
        return merged

    def _retain_grants(self, grant_node_id: str | None) -> None:
        """长连接可能保留急停前的副本。普通保存只能保留磁盘上仍有效的授权。"""
        nodes = self.data["canvas"]["nodes"]
        active = [n for n in nodes if isinstance(n, dict) and n.get("ai_control") is True
                  and (not grant_node_id or n.get("id") != grant_node_id)]
        if not active:
            return
        try:
            current = json.loads(self.path.read_text(encoding="utf-8"))
            allowed = {
                (n["id"], n["slot_id"]) for n in current["canvas"]["nodes"]
                if n.get("ai_control") is True
            }
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            allowed = set()
        for node in active:
            if (node.get("id"), node.get("slot_id")) not in allowed:
                node["ai_control"] = False

    def save(self, *, grant_node_id: str | None = None) -> None:
        if self.read_only:
            return
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._retain_grants(grant_node_id)
            payload = json.dumps(self.data, ensure_ascii=False, indent=2)
            # 不同中转进程不能共用一个暂存文件，否则可能覆盖或清理对方的写入。
            tmp = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="\n", delete=False,
                    dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp",
                ) as fh:
                    tmp = Path(fh.name)
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
                self.had_state = True
            except Exception:
                try:
                    if tmp is not None and tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise

    def reset(self) -> None:
        with self._lock:
            self.data = default_state(self.demo)
            self.save()
