"""隐藏桌面槽位客户端：通过本机回环 TCP + Token 与槽位内常驻代理通信。

L2 槽位开启「隐藏桌面（实验）」后，应用窗口创建在独立的 Win32 桌面
（BdAgentDesk-<slot_id>）里，主桌面进程看不到这些窗口；由槽位内以同一隔离
用户身份运行的代理进程负责解析窗口、UIA 快照、UIA 操作与离屏截图。

本模块只做协议与路由，不直接依赖 uiops / tkinter。
"""

from __future__ import annotations

import json
import socket
import time

DEFAULT_TIMEOUT = 25.0
MAX_RESPONSE_BYTES = 64 * 1024 * 1024


class HiddenDesktopError(RuntimeError):
    """隐藏桌面代理调用失败，属性与 uiops.UiOpsError 对齐便于桥接层转换。"""

    def __init__(self, code: str, message: str, status: int = 503):
        super().__init__(message)
        self.code = str(code or "hidden_desktop_error")
        self.message = str(message or "隐藏桌面代理调用失败")
        self.status = int(status or 503)


def slot_endpoint(slot: dict | None) -> dict | None:
    """从槽位记录取出隐藏桌面代理的连接信息；未开启/未运行时返回 None。"""
    if not isinstance(slot, dict):
        return None
    info = slot.get("hidden")
    if not isinstance(info, dict):
        return None
    try:
        port = int(info.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    token = str(info.get("token") or "").strip()
    if port <= 0 or not token:
        return None
    return {"host": "127.0.0.1", "port": port, "token": token}


def call(endpoint: dict | None, op: str, args: dict | None = None, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """调用隐藏桌面代理的单个操作，返回 result 字典；失败抛 HiddenDesktopError。"""
    if not isinstance(endpoint, dict) or not endpoint.get("port") or not endpoint.get("token"):
        raise HiddenDesktopError("unavailable", "该槽位没有运行中的隐藏桌面代理", 503)
    host = str(endpoint.get("host") or "127.0.0.1")
    try:
        port = int(endpoint["port"])
    except (TypeError, ValueError) as exc:
        raise HiddenDesktopError("unavailable", "隐藏桌面代理端口无效", 503) from exc
    request = {
        "token": str(endpoint["token"]),
        "id": int(time.time() * 1000) % 2147483647,
        "op": str(op or ""),
        "args": args if isinstance(args, dict) else {},
    }
    try:
        payload = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(payload)
            chunks = []
            total = 0
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > MAX_RESPONSE_BYTES:
                    raise HiddenDesktopError("agent_error", "隐藏桌面代理响应过大", 502)
                if b"\n" in chunk:
                    break
        raw = b"".join(chunks).split(b"\n", 1)[0].strip()
        if not raw:
            raise HiddenDesktopError("unavailable", "隐藏桌面代理没有返回内容（可能已退出）", 503)
        try:
            response = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise HiddenDesktopError("agent_error", "隐藏桌面代理返回了无法解析的内容", 502) from exc
    except HiddenDesktopError:
        raise
    except (OSError, socket.timeout) as exc:
        raise HiddenDesktopError("unavailable", f"无法连接隐藏桌面代理：{exc}", 503) from exc
    if not isinstance(response, dict):
        raise HiddenDesktopError("agent_error", "隐藏桌面代理响应格式错误", 502)
    if response.get("ok") is True:
        result = response.get("result")
        return result if isinstance(result, dict) else {"value": result}
    err = response.get("error") if isinstance(response.get("error"), dict) else {}
    raise HiddenDesktopError(
        str(err.get("code") or "agent_error"),
        str(err.get("message") or "隐藏桌面代理执行失败"),
        int(err.get("status") or 502),
    )


def list_windows_for_slots(slots: list[dict] | None, keyword: str = "", limit: int = 80) -> list[dict]:
    """并发/顺序查询运行中的隐藏桌面槽位窗口，返回带 hidden_desktop 标记的窗口列表。"""
    try:
        limit = max(1, min(200, int(limit)))
    except (TypeError, ValueError):
        limit = 80
    kw = (keyword or "").strip().lower()
    results: list[dict] = []
    for slot in slots or []:
        if not isinstance(slot, dict) or slot.get("status") != "running":
            continue
        ep = slot_endpoint(slot)
        if not ep:
            continue
        try:
            res = call(ep, "list_windows", {"keyword": keyword or "", "limit": limit}, timeout=4.0)
        except HiddenDesktopError:
            continue
        for win in res.get("windows") or []:
            if not isinstance(win, dict):
                continue
            item = dict(win)
            if kw:
                title = str(item.get("title") or "").lower()
                exe = str(item.get("exe") or "").lower()
                if kw not in title and kw not in exe:
                    continue
            item["slot_id"] = slot.get("id")
            item["slot_label"] = slot.get("label")
            item["hidden_desktop"] = True
            results.append(item)
            if len(results) >= limit:
                return results
    return results