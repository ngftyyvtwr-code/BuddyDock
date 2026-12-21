"""通用 Windows 界面自动化：UI Automation 控件树 + 窗口截图 + 鼠标/键盘动作。

设计要点：
- 所有 UIAutomation/COM 对象都在一个后台 STA 线程里创建和使用，外部（UI 内嵌 HTTP /
  MCP stdio / CLI）通过队列串行提交任务，避免 COM 跨线程问题；
- 控件引用（ref，如 e12）只在对应 snapshot_id 内有效，快照缓存保留最近 8 份；
- 坐标统一为「相对目标窗口左上角的屏幕物理像素」，与 PrintWindow 截图一致；
- 密码框永不读取 value；UAC / 安全桌面窗口直接拒绝；
- 本模块只负责界面读取与动作执行，权限开关、只读模式与审计由 core.bridge 负责。
"""

from __future__ import annotations

import base64
import ctypes
import io
import math
import json
import os
import queue
import secrets
import sys
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Any

from .winwindows import find_slot_windows, focus_window, list_windows, norm_win_path

SNAPSHOT_CACHE_SIZE = 8
SNAPSHOT_TIME_BUDGET = 4.0
MAX_ELEMENTS_DEFAULT = 80
MAX_DEPTH_DEFAULT = 5
MAX_SCREENSHOT_WIDTH_DEFAULT = 1280

ACTIONS = ("invoke", "click", "double_click", "right_click", "set_value", "type", "key", "scroll", "drag", "wait")

ACTIONABLE_ROLES = {
    "Button",
    "CheckBox",
    "ComboBox",
    "Edit",
    "Hyperlink",
    "ListItem",
    "MenuItem",
    "RadioButton",
    "Slider",
    "Spinner",
    "SplitButton",
    "TabItem",
    "TreeItem",
    "DataItem",
    "Document",
}
BUTTONISH_ROLES = {"Button", "Hyperlink", "MenuItem", "SplitButton", "CheckBox"}
TEXT_ROLES = {"Text", "Document", "Edit"}
SKIP_TEXT_PARENTS = {"Button", "MenuItem", "CheckBox", "RadioButton", "TabItem", "SplitButton"}


class UiOpsError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ---------------------------------------------------------------------- 基础 Win32 封装
def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


_win32_configured = False


def _win():
    global _win32_configured
    if os.name != "nt":
        raise UiOpsError("unavailable", "界面自动化仅支持 Windows", 503)
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    if not _win32_configured:
        user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int]
        user32.SendInput.restype = ctypes.c_uint
        user32.mouse_event.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_size_t]
        user32.mouse_event.restype = None
        user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        user32.SetCursorPos.restype = ctypes.c_int
        user32.keybd_event.argtypes = [ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint32, ctypes.c_size_t]
        user32.keybd_event.restype = None
        _win32_configured = True
    return user32, kernel32


def _force_foreground(hwnd: int) -> bool:
    """把窗口强制切到前台。Windows 前台锁会拦截后台进程的 SetForegroundWindow，
    这里使用 AttachThreadInput + 轻点 Alt 的组合解除限制，并重试几次。"""
    from ctypes import wintypes

    user32, kernel32 = _win()
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    if not user32.IsWindow(int(hwnd)):
        return False
    hwnd = int(hwnd)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    for attempt in range(3):
        if int(user32.GetForegroundWindow() or 0) == hwnd:
            return True
        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)
            else:
                user32.ShowWindow(hwnd, 5)
        except Exception:  # noqa: BLE001
            pass
        try:
            fg = int(user32.GetForegroundWindow() or 0)
            target_tid = int(user32.GetWindowThreadProcessId(hwnd, None) or 0)
            fg_tid = int(user32.GetWindowThreadProcessId(fg, None) or 0) if fg else 0
            cur_tid = int(kernel32.GetCurrentThreadId())
            attached = []
            for tid in {fg_tid, target_tid}:
                if tid and tid != cur_tid:
                    if user32.AttachThreadInput(cur_tid, tid, True):
                        attached.append(tid)
            try:
                if attempt > 0:
                    # 模拟一次 Alt 轻点，绕过 Windows 的前台窗口锁定
                    user32.keybd_event(0x12, 0, 0, 0)
                    user32.keybd_event(0x12, 0, 2, 0)
                    time.sleep(0.03)
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                for tid in attached:
                    user32.AttachThreadInput(cur_tid, tid, False)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.12)
        if int(user32.GetForegroundWindow() or 0) == hwnd:
            return True
    return int(user32.GetForegroundWindow() or 0) == hwnd


def _set_dpi_awareness() -> None:
    """尽量让本进程使用 Per-Monitor V2 DPI 感知，保证截图与鼠标坐标一致。"""
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        fn = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if fn is not None:
            fn.argtypes = [ctypes.c_void_p]
            fn.restype = ctypes.c_bool
            if fn(ctypes.c_void_p(-4)):
                return
    except Exception:  # noqa: BLE001
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        pass


def _proc_exe(pid: int) -> str:
    if os.name != "nt" or pid <= 0:
        return ""
    try:
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            return ""
        try:
            size = ctypes.c_uint32(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        pass
    return ""


def _window_meta(hwnd: int) -> dict:
    """读取窗口基础信息（纯 Win32，不依赖 UIA）。"""
    user32, kernel32 = _win()
    from ctypes import wintypes

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    if not hwnd or not user32.IsWindow(int(hwnd)):
        raise UiOpsError("not_found", "窗口不存在或已关闭", 404)
    hwnd = int(hwnd)

    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    pid_dw = wintypes.DWORD(0)
    tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw))
    pid = int(pid_dw.value)
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    desktop = user32.GetThreadDesktop(tid) if tid else None
    name = ctypes.create_unicode_buffer(256)
    needed = wintypes.DWORD()
    if not desktop or not user32.GetUserObjectInformationW(
        desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed)  # UOI_NAME
    ) or name.value.lower() in {"winlogon", "disconnect", "screen-saver"}:
        raise UiOpsError("permission_denied", "无法确认安全的目标桌面，已拒绝访问", 403)
    # GetThreadDesktop 返回的句柄由系统管理。
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    if user32.GetAncestor(hwnd, 2) != hwnd:
        raise UiOpsError("invalid_args", "请指定顶层窗口句柄，子控件请使用 ref")

    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    length = max(0, int(user32.GetWindowTextLengthW(hwnd)))
    title = ""
    if length > 0:
        buf = ctypes.create_unicode_buffer(min(length, 512) + 1)
        user32.GetWindowTextW(hwnd, buf, len(buf))
        title = buf.value.strip()

    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    cbuf = ctypes.create_unicode_buffer(256)
    class_name = ""
    if user32.GetClassNameW(hwnd, cbuf, len(cbuf)):
        class_name = cbuf.value

    RECT, POINT = wintypes.RECT, wintypes.POINT

    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    rect = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)

    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    crect = RECT()
    user32.GetClientRect(hwnd, ctypes.byref(crect))
    origin = POINT(0, 0)
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.ClientToScreen(hwnd, ctypes.byref(origin))
    client_rect = {
        "left": int(origin.x),
        "top": int(origin.y),
        "right": int(origin.x + (crect.right - crect.left)),
        "bottom": int(origin.y + (crect.bottom - crect.top)),
        "width": int(crect.right - crect.left),
        "height": int(crect.bottom - crect.top),
    }

    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND

    return {
        "hwnd": hwnd,
        "pid": pid,
        "title": title,
        "exe": _proc_exe(pid),
        "class_name": class_name,
        "rect": {
            "left": int(rect.left),
            "top": int(rect.top),
            "right": int(rect.right),
            "bottom": int(rect.bottom),
            "width": width,
            "height": height,
        },
        "client_rect": client_rect,
        "minimized": bool(user32.IsIconic(hwnd)),
        "maximized": bool(user32.IsZoomed(hwnd)),
        "visible": bool(user32.IsWindowVisible(hwnd)),
        "active": int(user32.GetForegroundWindow() or 0) == hwnd,
    }


def _check_not_secure(info: dict) -> None:
    exe_name = str(info.get("exe") or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    title = str(info.get("title") or "")
    if exe_name in {"consent.exe", "credentialui.exe", "credentialuibroker.exe", "logonui.exe", "lockapp.exe", "winlogon.exe"}:
        raise UiOpsError("permission_denied", "检测到 UAC / 安全桌面窗口，BuddyDock 不会自动操作该窗口", 403)
    if "用户账户控制" in title or "用户帐户控制" in title or "user account control" in title.lower():
        raise UiOpsError("permission_denied", "检测到 UAC 窗口，BuddyDock 不会自动操作该窗口", 403)


def _pick_window_for_pid(pid: int, slot_root: str = "") -> dict:
    """按 PID 找主窗口；指定 slot_root（L2 槽位安装目录）时改用目录归属定位。

    L2 槽位里的 Electron/CEF 类客户端（WorkBuddy、豆包等）由启动器进程拉起后，
    启动器很快退出，槽位记录的 PID 随之失效；真实窗口进程的可执行文件始终位于
    槽位的安装目录下，因此按目录匹配比 PID 更可靠。
    """
    if norm_win_path(slot_root):
        wins = find_slot_windows(slot_root)
        if not wins:
            raise UiOpsError(
                "not_found",
                f"未找到位于槽位目录 {slot_root} 下的可见顶层窗口（客户端可能尚未启动完成或已退出，请稍后重试）",
                404,
            )
    else:
        wins = [w for w in list_windows(limit=500) if int(w.get("pid") or 0) == int(pid)]
        if not wins:
            raise UiOpsError("not_found", f"未找到进程 {pid} 的可见顶层窗口（可能尚未启动完成或已最小化到托盘）", 404)
    scored = []
    for w in wins:
        try:
            meta = _window_meta(int(w["hwnd"]))
            area = max(0, meta["rect"]["width"]) * max(0, meta["rect"]["height"])
            scored.append((0 if meta["minimized"] else 1, area, len(meta.get("title") or ""), int(w["hwnd"])))
        except UiOpsError:
            continue
    if not scored:
        raise UiOpsError("not_found", f"进程 {pid} 的窗口已关闭", 404)
    scored.sort(reverse=True)
    best = next((w for w in wins if int(w["hwnd"]) == scored[0][3]), wins[0])
    return {"hwnd": scored[0][3], "pid": int(best.get("pid") or pid), "title": best.get("title", ""), "exe": best.get("exe", "")}


def _resolve_window(hwnd=None, pid=None, keyword=None, slot_root=None) -> dict:
    if hwnd is not None:
        try:
            hwnd_i = int(hwnd)
        except (TypeError, ValueError, OverflowError) as exc:
            raise UiOpsError("invalid_args", "hwnd 必须是整数") from exc
        info = _window_meta(hwnd_i)
    elif pid is not None:
        try:
            pid_i = int(pid)
        except (TypeError, ValueError, OverflowError) as exc:
            raise UiOpsError("invalid_args", "pid 必须是整数") from exc
        picked = _pick_window_for_pid(pid_i, slot_root=str(slot_root or ""))
        info = _window_meta(int(picked["hwnd"]))
        if not norm_win_path(slot_root) and info["pid"] != pid_i:
            raise UiOpsError("conflict", "定位期间窗口进程已改变", 409)
    elif keyword is not None and str(keyword).strip():
        kw = str(keyword).strip()
        wins = list_windows(kw, limit=50)
        if not wins:
            raise UiOpsError("not_found", f"未找到标题或程序匹配「{kw}」的可见窗口", 404)
        exact = [w for w in wins if str(w.get("title") or "").lower() == kw.lower()]
        chosen = exact[0] if exact else wins[0]
        info = _window_meta(int(chosen["hwnd"]))
    else:
        raise UiOpsError("invalid_args", "需要指定 slot_id、hwnd、pid 或 keyword 之一")
    _check_not_secure(info)
    if not info.get("pid"):
        raise UiOpsError("permission_denied", "无法验证目标窗口进程", 403)
    return info


def checked_window(hwnd=None, pid=None) -> dict:
    """为独立聚焦工具复用 Win32 目标和安全窗口检查，无需启动 COM。"""
    return _resolve_window(hwnd=hwnd, pid=pid)


def _focus_for_action(hwnd: int) -> dict:
    """把窗口恢复到前台（必要时从最小化恢复），返回刷新后的窗口信息。"""
    user32, kernel32 = _win()
    from ctypes import wintypes

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    if not user32.IsWindow(hwnd):
        raise UiOpsError("not_found", "窗口已关闭", 404)
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        time.sleep(0.12)
    elif not _window_meta(hwnd).get("visible"):
        user32.ShowWindow(hwnd, 5)  # SW_SHOW
        time.sleep(0.08)
    try:
        focus_window(hwnd=hwnd)
    except Exception:  # noqa: BLE001
        pass
    _force_foreground(hwnd)
    time.sleep(0.1)
    info = _window_meta(hwnd)
    return info


# ---------------------------------------------------------------- 后台操作（不抢前台）
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
_MOUSE_BUTTONS = {
    "left": (WM_LBUTTONDOWN, WM_LBUTTONUP, 0x0001),
    "right": (WM_RBUTTONDOWN, WM_RBUTTONUP, 0x0002),
}


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("hwndActive", ctypes.c_void_p),
        ("hwndFocus", ctypes.c_void_p),
        ("hwndCapture", ctypes.c_void_p),
        ("hwndMenuOwner", ctypes.c_void_p),
        ("hwndMoveSize", ctypes.c_void_p),
        ("hwndCaret", ctypes.c_void_p),
        ("rcCaretLeft", ctypes.c_long),
        ("rcCaretTop", ctypes.c_long),
        ("rcCaretRight", ctypes.c_long),
        ("rcCaretBottom", ctypes.c_long),
    ]


def _bg_api():
    """初始化后台投递消息所需的 Win32 函数签名（不激活窗口）。"""
    from ctypes import wintypes

    user32, _kernel32 = _win()
    user32.PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user32.ScreenToClient.restype = wintypes.BOOL
    user32.ChildWindowFromPointEx.argtypes = [wintypes.HWND, wintypes.POINT, ctypes.c_uint]
    user32.ChildWindowFromPointEx.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.c_void_p]
    user32.GetGUIThreadInfo.restype = wintypes.BOOL
    user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
    user32.MapVirtualKeyW.restype = ctypes.c_uint
    return user32


def _prepare_window_no_activate(hwnd: int) -> dict:
    """确认窗口可操作但不切到前台：最小化时用 SW_SHOWNOACTIVATE 还原，不夺焦点。"""
    from ctypes import wintypes

    user32, _kernel32 = _win()
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    if not user32.IsWindow(int(hwnd)):
        raise UiOpsError("not_found", "窗口已关闭", 404)
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    if user32.IsIconic(int(hwnd)):
        user32.ShowWindow(int(hwnd), 4)  # SW_SHOWNOACTIVATE
        time.sleep(0.15)
    info = _window_meta(hwnd)
    if info.get("minimized"):
        raise UiOpsError(
            "ui_error",
            "窗口处于最小化状态，后台操作需要窗口可见：请先手动还原该窗口，或改用 foreground=true",
            409,
        )
    return info


def _capture_foreground() -> dict:
    """记录当前前台窗口与真实鼠标位置，供「借用前台」结束后归还。"""
    from ctypes import wintypes

    user32, _kernel32 = _win()
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    hwnd = int(user32.GetForegroundWindow() or 0)
    pt = wintypes.POINT()
    cursor = None
    if user32.GetCursorPos(ctypes.byref(pt)):
        cursor = (int(pt.x), int(pt.y))
    return {"hwnd": hwnd, "cursor": cursor}


def _give_back_foreground(state: dict) -> bool:
    """把前台还给借用前的窗口、鼠标放回原位；用户期间已切走则不做任何事。"""
    if not state:
        return False
    from ctypes import wintypes

    user32, _kernel32 = _win()
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL

    target = int(state.get("target") or 0)
    if target and int(user32.GetForegroundWindow() or 0) != target:
        # 期间用户已经切到别的窗口，不再改动前台，避免二次打扰。
        return False
    cursor = state.get("cursor")
    if cursor:
        try:
            user32.SetCursorPos(int(cursor[0]), int(cursor[1]))
        except Exception:  # noqa: BLE001
            pass
    previous = int(state.get("hwnd") or 0)
    if previous and previous != target and user32.IsWindow(previous):
        try:
            _force_foreground(previous)
            return True
        except Exception:  # noqa: BLE001
            return False
    return False


def _bg_point(hwnd: int, sx: int, sy: int) -> tuple[int, int, int]:
    """屏幕坐标 → 目标窗口最深子窗口的客户区坐标（纯坐标换算，不激活窗口）。"""
    from ctypes import wintypes

    user32 = _bg_api()
    target = int(hwnd)
    for _ in range(8):
        local = wintypes.POINT(int(sx), int(sy))
        if not user32.ScreenToClient(target, ctypes.byref(local)):
            break
        # CWP_SKIPINVISIBLE | CWP_SKIPTRANSPARENT
        child = user32.ChildWindowFromPointEx(target, local, 0x0001 | 0x0004)
        if not child or int(child) == target:
            break
        target = int(child)
    pt = wintypes.POINT(int(sx), int(sy))
    user32.ScreenToClient(target, ctypes.byref(pt))
    return target, int(pt.x), int(pt.y)


def _bg_lparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _bg_click(hwnd: int, sx: int, sy: int, check, button: str = "left", double: bool = False) -> int:
    """向目标窗口投递鼠标消息完成点击，不移动真实鼠标、不激活窗口。返回实际接收消息的子窗口句柄。"""
    user32 = _bg_api()
    target, cx, cy = _bg_point(hwnd, sx, sy)
    down, up, flag = _MOUSE_BUTTONS.get(button, _MOUSE_BUTTONS["left"])
    lparam = _bg_lparam(cx, cy)
    user32.PostMessageW(target, WM_MOUSEMOVE, 0, lparam)
    time.sleep(0.02)
    for _ in range(2 if double else 1):
        check()
        user32.PostMessageW(target, down, flag, lparam)
        time.sleep(0.03)
        user32.PostMessageW(target, up, 0, lparam)
        time.sleep(0.07 if double else 0.04)
    return target


def _bg_drag(hwnd: int, x1: int, y1: int, x2: int, y2: int, check) -> int:
    user32 = _bg_api()
    target, cx1, cy1 = _bg_point(hwnd, x1, y1)
    _t2, cx2, cy2 = _bg_point(hwnd, x2, y2)
    user32.PostMessageW(target, WM_MOUSEMOVE, 0, _bg_lparam(cx1, cy1))
    time.sleep(0.03)
    check()
    user32.PostMessageW(target, WM_LBUTTONDOWN, 0x0001, _bg_lparam(cx1, cy1))
    time.sleep(0.05)
    steps = 12
    for i in range(1, steps + 1):
        check()
        px = int(round(cx1 + (cx2 - cx1) * i / steps))
        py = int(round(cy1 + (cy2 - cy1) * i / steps))
        user32.PostMessageW(target, WM_MOUSEMOVE, 0x0001, _bg_lparam(px, py))
        time.sleep(0.018)
    time.sleep(0.03)
    user32.PostMessageW(target, WM_LBUTTONUP, 0, _bg_lparam(cx2, cy2))
    return target


def _bg_scroll(hwnd: int, sx: int, sy: int, direction: str, amount: int, check) -> int:
    user32 = _bg_api()
    target, _cx, _cy = _bg_point(hwnd, sx, sy)
    vertical = direction in ("up", "down")
    step = 120 if direction in ("up", "right") else -120
    wparam = (step & 0xFFFF) << 16
    lparam = _bg_lparam(int(sx), int(sy))
    msg = WM_MOUSEWHEEL if vertical else WM_MOUSEHWHEEL
    for _ in range(max(1, amount)):
        check()
        user32.PostMessageW(target, msg, wparam, lparam)
        time.sleep(0.05)
    return target


def _bg_focus_hwnd(hwnd: int) -> int:
    """目标窗口所在线程当前的键盘焦点窗口（不是前台窗口）。"""
    user32 = _bg_api()
    tid = int(user32.GetWindowThreadProcessId(int(hwnd), None) or 0)
    if tid:
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if user32.GetGUIThreadInfo(tid, ctypes.byref(info)) and info.hwndFocus:
            return int(info.hwndFocus)
    return int(hwnd)


def _bg_key_lparam(user32, vk: int, up: bool = False) -> int:
    try:
        scan = int(user32.MapVirtualKeyW(int(vk), 0) or 0) & 0xFF
    except (TypeError, ValueError):
        scan = 0
    lp = 1 | (scan << 16)
    if vk in _EXTENDED_VKS:
        lp |= 1 << 24
    if up:
        lp |= (1 << 30) | (1 << 31)
    return lp


def _bg_key(hwnd: int, spec: str) -> str:
    """投递按键消息（不抢前台）。组合键的修饰键状态由目标窗口自行处理，个别应用可能不识别。"""
    user32 = _bg_api()
    mods, vk = _parse_key_combo(spec)
    target = _bg_focus_hwnd(hwnd)
    for mod in mods:
        user32.PostMessageW(target, WM_KEYDOWN, mod, _bg_key_lparam(user32, mod))
        time.sleep(0.012)
    user32.PostMessageW(target, WM_KEYDOWN, vk, _bg_key_lparam(user32, vk))
    time.sleep(0.02)
    user32.PostMessageW(target, WM_KEYUP, vk, _bg_key_lparam(user32, vk, True))
    for mod in reversed(mods):
        time.sleep(0.012)
        user32.PostMessageW(target, WM_KEYUP, mod, _bg_key_lparam(user32, mod, True))
    return spec


def _bg_type(hwnd: int, text: str, check) -> None:
    """用 WM_CHAR 投递文本，不抢前台、不移动鼠标。"""
    user32 = _bg_api()
    target = _bg_focus_hwnd(hwnd)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    data = text.encode("utf-16-le")
    for i in range(0, len(data), 2):
        check()
        unit = int.from_bytes(data[i : i + 2], "little")
        if unit == 0x0A:
            user32.PostMessageW(target, WM_KEYDOWN, 0x0D, _bg_key_lparam(user32, 0x0D))
            user32.PostMessageW(target, WM_CHAR, 0x0D, 1)
            user32.PostMessageW(target, WM_KEYUP, 0x0D, _bg_key_lparam(user32, 0x0D, True))
            continue
        user32.PostMessageW(target, WM_CHAR, unit, 1)
        time.sleep(0.004)


# ---------------------------------------------------------------------- 截图
def _capture_window_image(hwnd: int, info: dict, max_width: int):
    """PrintWindow 离屏截图，失败/黑屏时回退屏幕抓取；返回 (PIL.Image, method)。"""
    from ctypes import wintypes

    from PIL import Image, ImageGrab

    user32, _kernel32 = _win()
    gdi32 = ctypes.windll.gdi32
    rect = info["rect"]
    w, h = int(rect["width"]), int(rect["height"])
    if w <= 0 or h <= 0 or w * h > 40_000_000:
        raise UiOpsError("ui_error", "窗口尺寸无效，无法截图")

    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.PrintWindow.restype = wintypes.BOOL
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]

    class _BmiHeader(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BitmapInfo(ctypes.Structure):
        _fields_ = [("bmiHeader", _BmiHeader), ("bmiColors", wintypes.DWORD * 3)]

    img = None
    method = ""
    hdc = mem = bmp = old = None
    try:
        try:
            hdc = user32.GetWindowDC(int(hwnd))
            if not hdc:
                raise OSError("GetWindowDC")
            mem = gdi32.CreateCompatibleDC(hdc)
            bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
            if not mem or not bmp:
                raise OSError("CreateCompatibleBitmap")
            old = gdi32.SelectObject(mem, bmp)
            if not old:
                raise OSError("SelectObject")
            buf = ctypes.create_string_buffer(w * h * 4)
            ok = user32.PrintWindow(int(hwnd), mem, 2)  # PW_RENDERFULLCONTENT
            gdi32.SelectObject(mem, old)
            old = None
            bmi = _BitmapInfo()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BmiHeader)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0
            got = gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bmi), 0)
        finally:
            if old:
                gdi32.SelectObject(mem, old)
            if bmp:
                gdi32.DeleteObject(bmp)
            if mem:
                gdi32.DeleteDC(mem)
            if hdc:
                user32.ReleaseDC(int(hwnd), hdc)
        if ok and got == h:
            candidate = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert("RGB")
            lo, hi = candidate.convert("L").getextrema()
            if hi > 0:
                img = candidate
                method = "printwindow"
    except Exception:  # noqa: BLE001
        img = None

    if img is None:
        current = _window_meta(hwnd)
        _check_not_secure(current)
        if not current["active"] or current["pid"] != info["pid"] or current["rect"] != rect:
            raise UiOpsError("ui_error", "窗口未在前台或位置已变，已跳过屏幕抓取")
        try:
            bbox = (int(rect["left"]), int(rect["top"]), int(rect["right"]), int(rect["bottom"]))
            img = ImageGrab.grab(bbox=bbox, all_screens=True)
            method = "screen"
        except Exception as exc:  # noqa: BLE001
            raise UiOpsError("ui_error", f"窗口截图失败：{exc}") from exc

    scale = 1.0
    if img.width > max_width > 0:
        new_w = int(max_width)
        new_h = max(1, int(round(img.height * new_w / img.width)))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        scale = round(new_w / max(1, w), 4)

    out = io.BytesIO()
    img.save(out, format="PNG")
    raw = out.getvalue()
    return {
        "mime": "image/png",
        "base64": base64.b64encode(raw).decode("ascii"),
        "width": img.width,
        "height": img.height,
        "source_width": w,
        "source_height": h,
        "scale": scale,
        "bytes": len(raw),
        "method": method,
    }


# ---------------------------------------------------------------------- 输入注入
class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _INPUTUNION)]


INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_EXTENDEDKEY = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000

_VK = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "meta": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "del": 0x2E,
    "delete": 0x2E,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "insert": 0x2D,
    "ins": 0x2D,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}
_EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B}


def _send_key_vk(vk: int, down: bool) -> None:
    user32, _ = _win()
    flags = (0 if down else KEYEVENTF_KEYUP) | (KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0)
    inp = _INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=_KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)))
    if user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT)) != 1:
        raise UiOpsError("ui_error", "系统拒绝按键输入，请检查窗口权限")


def _press_vk(vk: int) -> None:
    _send_key_vk(vk, True)
    time.sleep(0.015)
    _send_key_vk(vk, False)
    time.sleep(0.02)


def _type_unicode(text: str, check) -> None:
    user32, _ = _win()
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    data = text.encode("utf-16-le")
    for i in range(0, len(data), 2):
        check()
        unit = int.from_bytes(data[i : i + 2], "little")
        if unit in (0x0A, 0x0D):
            _press_vk(0x0D)
            continue
        down = _INPUT(
            type=INPUT_KEYBOARD,
            u=_INPUTUNION(ki=_KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)),
        )
        up = _INPUT(
            type=INPUT_KEYBOARD,
            u=_INPUTUNION(
                ki=_KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
            ),
        )
        for event in (down, up):
            if user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT)) != 1:
                raise UiOpsError("ui_error", "系统拒绝文本输入，请检查窗口权限")
        time.sleep(0.004)


def _parse_key_combo(spec: str) -> tuple[list[int], int]:
    parts = [p.strip().lower() for p in spec.split("+")]
    mods = []
    for part in parts[:-1]:
        vk = _VK.get(part)
        if vk not in (0x10, 0x11, 0x12, 0x5B) or vk in mods:
            raise UiOpsError("invalid_args", "修饰键仅支持不重复的 Ctrl、Shift、Alt 和 Win")
        mods.append(vk)
    key = parts[-1]
    vk = _VK.get(key)
    if vk is None:
        if len(key) != 1 or not key.isascii() or not key.isalnum():
            raise UiOpsError("invalid_args", "未知按键，请使用英文字母、数字或命名按键")
        vk = ord(key.upper())
    return mods, vk


def _send_key_combo(spec: str) -> str:
    mods, vk = _parse_key_combo(spec)
    with ExitStack() as releases:
        for mod in mods:
            _send_key_vk(mod, True)
            releases.callback(_send_key_vk, mod, False)
            time.sleep(0.01)
        _press_vk(vk)
    return spec


def _check_pointer(hwnd: int, x: int, y: int) -> None:
    from ctypes import wintypes

    user32, _ = _win()
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    pos = wintypes.POINT()
    if not user32.GetCursorPos(ctypes.byref(pos)) or (pos.x, pos.y) != (x, y):
        raise UiOpsError("conflict", "鼠标位置已改变，取消操作", 409)
    hit = user32.WindowFromPoint(pos)
    if not hit or user32.GetAncestor(hit, 2) != hwnd:  # GA_ROOT
        raise UiOpsError("conflict", "鼠标位置被其他窗口遮挡，取消操作", 409)


def _click_at(x: int, y: int, check, button: str = "left", double: bool = False) -> None:
    user32, _ = _win()
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    if button == "right":
        down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    else:
        down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
    for _ in range(2 if double else 1):
        check(x, y)
        user32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(up, 0, 0, 0, 0)
        if double:
            time.sleep(0.07)
        else:
            time.sleep(0.04)


def _drag_mouse(x1: int, y1: int, x2: int, y2: int, check) -> None:
    user32, _ = _win()
    user32.SetCursorPos(int(x1), int(y1))
    time.sleep(0.05)
    check(x1, y1)
    user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    try:
        time.sleep(0.05)
        steps = 16
        for i in range(1, steps + 1):
            px = int(round(x1 + (x2 - x1) * i / steps))
            py = int(round(y1 + (y2 - y1) * i / steps))
            check()
            if not user32.SetCursorPos(px, py):
                raise UiOpsError("ui_error", "无法移动鼠标")
            time.sleep(0.018)
        time.sleep(0.05)
    finally:
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def _scroll_at(x: int, y: int, direction: str, amount: int, check) -> None:
    user32, _ = _win()
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.03)
    direction = direction.lower()
    if direction in ("up", "down"):
        flag = MOUSEEVENTF_WHEEL
        delta = (120 if direction == "up" else -120) * amount
    elif direction in ("left", "right"):
        flag = MOUSEEVENTF_HWHEEL
        delta = (120 if direction == "right" else -120) * amount
    else:
        raise UiOpsError("invalid_args", "direction 只能是 up / down / left / right")
    for _ in range(amount):
        check(x, y)
        step = 120 if delta > 0 else -120
        user32.mouse_event(flag, 0, 0, step, 0)
        time.sleep(0.05)


def _int_arg(args: dict, key: str, default: int | None = None, minimum: int | None = None, maximum: int | None = None) -> int:
    val = args.get(key, default)
    if val is None:
        raise UiOpsError("invalid_args", f"缺少必填参数：{key}")
    try:
        num = int(round(float(val)))
    except (TypeError, ValueError, OverflowError) as exc:
        raise UiOpsError("invalid_args", f"{key} 必须是整数") from exc
    if minimum is not None:
        num = max(minimum, num)
    if maximum is not None:
        num = min(maximum, num)
    return num


def _bool_arg(args: dict, key: str, default: bool = False) -> bool:
    val = args.get(key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def _str_arg(args: dict, key: str, required: bool = False, default: str = "") -> str:
    val = args.get(key, default)
    if val is None:
        val = default
    if not isinstance(val, str):
        raise UiOpsError("invalid_args", f"{key} 必须是字符串")
    val = val.strip() if key != "text" else val
    if required and not val:
        raise UiOpsError("invalid_args", f"缺少必填参数：{key}")
    return val


def _clip(value: Any, limit: int = 160) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ↵ ")
    if len(text) > limit:
        return text[: max(0, limit - 1)] + "…"
    return text


# ---------------------------------------------------------------------- 后台自动化线程
class _Job:
    __slots__ = ("method", "args", "done", "result", "error", "deadline")

    def __init__(self, method: str, args: dict, timeout: float):
        self.deadline = time.monotonic() + timeout
        self.method = method
        self.args = args
        self.done = threading.Event()
        self.result = None
        self.error: BaseException | None = None


class _UiWorker:
    def __init__(self):
        self._queue: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self._start_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._start_error: str = ""
        self.auto = None
        self.snapshots: OrderedDict[str, dict] = OrderedDict()
        self._borrowed: dict | None = None

    # ------------------------------------------------ 借用前台（用完立刻归还）
    def _borrow_foreground(self, hwnd: int) -> dict:
        """短暂借用前台完成一次真实输入：记下原前台窗口与鼠标位置，操作结束后归还。"""
        state = _capture_foreground()
        state["target"] = int(hwnd)
        self._borrowed = state
        try:
            return _focus_for_action(hwnd)
        except Exception:
            self._return_foreground()
            raise

    def _return_foreground(self) -> bool:
        state = self._borrowed
        self._borrowed = None
        if not state:
            return False
        try:
            return _give_back_foreground(state)
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------ 生命周期
    def ensure_started(self) -> None:
        with self._start_lock:
            if self._stopping.is_set():
                raise UiOpsError("unavailable", "界面自动化正在关闭", 503)
            if self._thread is None or not self._thread.is_alive():
                self._ready.clear()
                self._start_error = ""
                self._thread = threading.Thread(target=self._run, name="buddydock-uiops", daemon=True)
                self._thread.start()
        # 并发首调都要等待 COM 初始化结果。
        if not self._ready.wait(15):
            raise UiOpsError("timeout", "界面自动化组件启动超时", 503)
        if self._start_error:
            raise UiOpsError("unavailable", self._start_error, 503)

    def submit(self, method: str, args: dict, timeout: float = 30.0):
        self.ensure_started()
        job = _Job(method, args, timeout)
        with self._start_lock:
            self._check_pending(job)
            self._queue.put(job)
        if not job.done.wait(timeout):
            raise UiOpsError("timeout", f"界面操作超时（>{timeout:.0f}s）", 504)
        if job.error is not None:
            raise job.error
        return job.result

    def _check_pending(self, job: _Job) -> None:
        if self._stopping.is_set():
            raise UiOpsError("unavailable", "界面自动化正在关闭", 503)
        if time.monotonic() >= job.deadline:
            raise UiOpsError("timeout", "界面操作已超时，取消后续动作", 504)

    def stop(self, timeout: float) -> None:
        with self._start_lock:
            self._stopping.set()
            self._queue.put(None)
        if self._thread is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        try:
            _set_dpi_awareness()
            if sys.platform != "win32":
                raise UiOpsError("unavailable", "界面自动化仅支持 Windows", 503)
            try:
                import uiautomation as auto
            except Exception as exc:  # noqa: BLE001
                raise UiOpsError("unavailable", f"uiAutomation 组件加载失败：{exc}", 503) from exc
            initializer = auto.UIAutomationInitializerInThread()
            self.auto = auto
        except Exception as exc:  # noqa: BLE001
            self._start_error = str(exc)
            self._ready.set()
            return
        self._ready.set()

        try:
            self._serve_jobs()
        finally:
            self.snapshots.clear()
            self.auto = None
            initializer.Uninitialize()

    def _serve_jobs(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            try:
                self._check_pending(job)
                if job.method == "resolve":
                    job.result = _resolve_window(
                        hwnd=job.args.get("hwnd"),
                        pid=job.args.get("pid"),
                        keyword=job.args.get("keyword"),
                        slot_root=job.args.get("slot_root"),
                    )
                elif job.method == "snapshot":
                    job.result = self._snapshot(job.args)
                elif job.method == "act":
                    job.result = self._act(job.args, job)
                else:
                    raise UiOpsError("invalid_args", f"未知操作：{job.method}")
            except BaseException as exc:  # noqa: BLE001
                # 不把含 COM 控件的工作线程栈传递到调用线程。
                exc.__context__ = exc.__cause__ = None
                job.error = exc.with_traceback(None)
            finally:
                # 借用前台的作业无论成功失败，都立刻把前台和鼠标还给用户。
                self._return_foreground()
                job.done.set()
                del job

    # ------------------------------------------------ 快照
    def _safe(self, fn, default=None):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return default

    def _role(self, ctrl) -> str:
        raw = self._safe(lambda: ctrl.ControlTypeName, "") or ""
        if raw.endswith("Control"):
            raw = raw[: -len("Control")]
        return raw or "Unknown"

    def _snapshot(self, args: dict) -> dict:
        info = _resolve_window(
            hwnd=args.get("hwnd"),
            pid=args.get("pid"),
            keyword=args.get("keyword"),
        )
        hwnd = int(info["hwnd"])
        if info["pid"] != args.get("_expected_pid", info["pid"]):
            raise UiOpsError("conflict", "窗口进程已改变，请重新定位", 409)
        max_elements = max(1, min(200, _int_arg(args, "max_elements", MAX_ELEMENTS_DEFAULT)))
        max_depth = max(1, min(8, _int_arg(args, "max_depth", MAX_DEPTH_DEFAULT)))
        interactive_only = _bool_arg(args, "interactive_only", True)
        include_screenshot = _bool_arg(args, "include_screenshot", True)
        max_width = max(200, min(3840, _int_arg(args, "max_width", MAX_SCREENSHOT_WIDTH_DEFAULT)))

        auto = self.auto
        wr = info["rect"]
        win_w, win_h = int(wr["width"]), int(wr["height"])
        elements: list[dict] = []
        refs: dict[str, Any] = {}
        meta = {"truncated": False, "stop_reason": "", "nodes_seen": 0, "uia_error": ""}
        started = time.perf_counter()

        root = None
        try:
            root = auto.ControlFromHandle(hwnd)
        except Exception as exc:  # noqa: BLE001
            meta["uia_error"] = f"无法获取 UI Automation 根控件：{exc}"
        if root is None and not meta["uia_error"]:
            meta["uia_error"] = "该窗口未暴露 UI Automation 控件树，可使用截图坐标操作"

        def stop_now() -> bool:
            if meta["truncated"] and meta["stop_reason"] != "children_truncated":
                return True
            if time.perf_counter() - started > SNAPSHOT_TIME_BUDGET:
                meta["truncated"] = True
                meta["stop_reason"] = "time_budget"
                return True
            if meta["nodes_seen"] >= 900:
                meta["truncated"] = True
                meta["stop_reason"] = "node_budget"
                return True
            return False

        def describe(ctrl, depth: int, parent_role: str) -> tuple[bool, dict | None, str]:
            role = self._role(ctrl)
            try:
                bounds = ctrl.BoundingRectangle
                left, top, right, bottom = int(bounds.left), int(bounds.top), int(bounds.right), int(bounds.bottom)
            except Exception:  # noqa: BLE001
                return False, None, role
            if right <= left or bottom <= top:
                return False, None, role
            # 转换成相对窗口左上角
            rx1, ry1, rx2, ry2 = left - wr["left"], top - wr["top"], right - wr["left"], bottom - wr["top"]
            if rx2 <= 0 or ry2 <= 0 or rx1 >= win_w or ry1 >= win_h:
                return False, None, role
            offscreen = bool(self._safe(lambda: ctrl.IsOffscreen, False))
            if offscreen:
                return False, None, role
            # 先确认密码属性，提供程序异常时禁止探测名称和值。
            is_password = self._safe(lambda: ctrl.IsPassword) not in (False, 0)
            name = "" if is_password else _clip(self._safe(lambda: ctrl.Name, "") or "", 120)
            if name and all(0xE000 <= ord(ch) <= 0xF8FF for ch in name.strip()):
                name = ""  # 图标字体字符（如 Segoe MDL2 图标），无语义
            is_actionable = role in ACTIONABLE_ROLES
            is_text = role in TEXT_ROLES or role in ("Label", "Text")
            include = False
            if interactive_only:
                if is_actionable:
                    if role == "Document" and not is_password:
                        value_probe = self._safe(lambda: ctrl.GetPattern(auto.PatternId.ValuePattern))
                        has_value = bool(value_probe and self._safe(lambda: value_probe.Value, ""))
                        include = bool(name or has_value or self._safe(lambda: ctrl.HasKeyboardFocus, False))
                    else:
                        include = True
                elif is_text and name and parent_role not in SKIP_TEXT_PARENTS:
                    include = True
                elif role == "Pane" and name and len(name) <= 80 and self._safe(lambda: ctrl.IsKeyboardFocusable, False):
                    include = True
            else:
                if name or is_actionable:
                    include = True
            if not include:
                return False, None, role

            automation_id = _clip(self._safe(lambda: ctrl.AutomationId, "") or "", 80)
            class_name = _clip(self._safe(lambda: ctrl.ClassName, "") or "", 80)
            enabled = bool(self._safe(lambda: ctrl.IsEnabled, True))
            focused = bool(self._safe(lambda: ctrl.HasKeyboardFocus, False))
            value = ""
            has_value_pattern = False
            if not is_password:
                vp = self._safe(lambda: ctrl.GetPattern(auto.PatternId.ValuePattern))
                if vp is not None:
                    has_value_pattern = True
                    value = self._safe(lambda: vp.Value, "") or ""
                if not value and role in ("Edit", "Document", "ComboBox"):
                    lp = self._safe(lambda: ctrl.GetLegacyIAccessiblePattern())
                    if lp is not None:
                        value = self._safe(lambda: lp.Value, "") or ""
                value = _clip(value, 240)
            actions = ["click"]
            if role in ("Edit", "Document", "ComboBox") or self._safe(lambda: ctrl.IsKeyboardFocusable, False):
                actions.append("type")
            if has_value_pattern and not is_password:
                actions.append("set_value")
            if role == "Edit" and is_password:
                actions.append("set_value")  # 密码框允许写入，但不读取
            if role in BUTTONISH_ROLES:
                inv = self._safe(lambda: ctrl.GetPattern(auto.PatternId.InvokePattern))
                if inv is not None:
                    actions.append("invoke")
            cx = (rx1 + rx2) // 2
            cy = (ry1 + ry2) // 2
            payload = {
                "role": role,
                "name": name,
                "value": None if is_password else value,
                "automation_id": automation_id,
                "class_name": class_name,
                "bounds": [rx1, ry1, rx2, ry2],
                "center": [cx, cy],
                "depth": depth,
                "enabled": enabled,
                "focused": focused,
                "password": is_password,
                "actions": actions,
            }
            if not (0 <= cx < win_w and 0 <= cy < win_h):
                payload["actions"] = [a for a in actions if a == "invoke"]
                payload["in_window"] = False
            else:
                payload["in_window"] = True
            return True, payload, role

        def walk(ctrl, depth: int, parent_role: str) -> None:
            if stop_now():
                return
            if depth > max_depth:
                return
            children = self._safe(lambda: ctrl.GetChildren(), None)
            if not children:
                return
            if len(children) > 80:
                meta["truncated"] = True
                meta["stop_reason"] = meta["stop_reason"] or "children_truncated"
                children = children[:80]
            for child in children:
                if meta["truncated"] and meta["stop_reason"] in ("max_elements", "time_budget", "node_budget"):
                    return
                if time.perf_counter() - started > SNAPSHOT_TIME_BUDGET:
                    meta["truncated"] = True
                    meta["stop_reason"] = "time_budget"
                    return
                meta["nodes_seen"] += 1
                if meta["nodes_seen"] > 900:
                    meta["truncated"] = True
                    meta["stop_reason"] = "node_budget"
                    return
                try:
                    include, payload, role = describe(child, depth, parent_role)
                except Exception:  # noqa: BLE001
                    include, payload, role = False, None, "Unknown"
                if include and payload is not None:
                    if len(elements) >= max_elements:
                        meta["truncated"] = True
                        meta["stop_reason"] = "max_elements"
                        return
                    ref = f"e{len(elements) + 1}"
                    payload = {"ref": ref, **payload}
                    elements.append(payload)
                    refs[ref] = child
                if depth < max_depth and not (payload and payload["password"]):
                    walk(child, depth + 1, role)

        if root is not None:
            try:
                walk(root, 0, "Window")
            except Exception as exc:  # noqa: BLE001
                meta["uia_error"] = f"遍历控件树时出错：{exc}"

        shot = None
        shot_error = ""
        if include_screenshot:
            try:
                if info.get("minimized"):
                    shot_error = "窗口处于最小化状态，无法截图；请先调用 buddydock_focus_window 或直接执行 ui_act 自动恢复"
                else:
                    shot = _capture_window_image(hwnd, info, max_width)
            except Exception as exc:  # noqa: BLE001
                shot_error = str(exc)

        focused_ref = next((el["ref"] for el in elements if el.get("focused")), None)
        snapshot_id = "snap-" + secrets.token_hex(4)
        self.snapshots[snapshot_id] = {
            "snapshot_id": snapshot_id,
            "hwnd": hwnd,
            "pid": int(info["pid"]),
            "created": time.time(),
            "created_at": _now_iso(),
            "elements": refs,
            "meta": {el["ref"]: {"role": el["role"], "name": el["name"]} for el in elements},
        }
        while len(self.snapshots) > SNAPSHOT_CACHE_SIZE:
            self.snapshots.popitem(last=False)

        out = {
            "snapshot_id": snapshot_id,
            "captured_at": _now_iso(),
            "window": info,
            "coordinate_system": "x/y 为相对窗口左上角的物理像素，缩略图坐标需按 source_width/width、source_height/height 还原",
            "element_count": len(elements),
            "truncated": bool(meta["truncated"]),
            "stop_reason": meta["stop_reason"] or None,
            "elements": elements,
            "focused_ref": focused_ref,
            "screenshot": shot,
        }
        if meta["uia_error"]:
            out["uia_error"] = meta["uia_error"]
        if shot_error:
            out["screenshot_error"] = shot_error
        return out

    # ------------------------------------------------ 动作
    def _resolve_ref(self, hwnd: int, pid: int, args: dict):
        ref = _str_arg(args, "ref", required=False)
        if not ref:
            return None, None, ref
        snap_id = _str_arg(args, "snapshot_id", required=False)
        snap = None
        if snap_id:
            snap = self.snapshots.get(snap_id)
            if snap is None:
                raise UiOpsError("stale_ref", f"快照不存在或已过期：{snap_id}，请重新调用 buddydock_ui_snapshot", 400)
            if int(snap["hwnd"]) != int(hwnd):
                raise UiOpsError("stale_ref", "snapshot_id 对应的窗口与当前目标窗口不一致，请重新快照", 400)
        else:
            for cand in reversed(self.snapshots.values()):
                if int(cand["hwnd"]) == int(hwnd):
                    snap = cand
                    break
            if snap is None:
                raise UiOpsError("stale_ref", "还没有该窗口的控件快照，请先调用 buddydock_ui_snapshot 获取 ref", 400)
        if snap["pid"] != pid:
            raise UiOpsError("stale_ref", "窗口进程已改变，请重新快照", 400)
        ctrl = snap["elements"].get(ref)
        if ctrl is None:
            raise UiOpsError("stale_ref", f"控件 ref={ref} 不在快照 {snap['snapshot_id']} 中，请重新快照", 400)
        # 验证控件仍可访问
        try:
            _ = ctrl.BoundingRectangle
        except Exception as exc:  # noqa: BLE001
            raise UiOpsError("stale_ref", f"控件 ref={ref} 已失效，请重新调用 buddydock_ui_snapshot", 400) from exc
        return ctrl, snap, ref

    def _coord(self, args: dict, key: str, info: dict, required: bool = False):
        if key not in args or args.get(key) is None:
            if required:
                raise UiOpsError("invalid_args", f"缺少必填参数：{key}")
            return None
        val = _int_arg(args, key, None)
        wr = info["rect"]
        if not (0 <= val < int(wr["width"])) and key in ("x", "to_x", "x2"):
            raise UiOpsError("invalid_args", f"{key}={val} 超出窗口宽度 {wr['width']}")
        if not (0 <= val < int(wr["height"])) and key in ("y", "to_y", "y2"):
            raise UiOpsError("invalid_args", f"{key}={val} 超出窗口高度 {wr['height']}")
        return val

    def _screen_point_for_ref(self, ctrl, info: dict) -> tuple[int, int, list[int]]:
        try:
            bounds = ctrl.BoundingRectangle
            left, top, right, bottom = int(bounds.left), int(bounds.top), int(bounds.right), int(bounds.bottom)
        except Exception as exc:  # noqa: BLE001
            raise UiOpsError("stale_ref", "控件已失效，请重新快照", 400) from exc
        if right <= left or bottom <= top:
            raise UiOpsError("ui_error", "控件当前没有可见区域（可能被折叠或滚动出视野），请重新快照或先滚动")
        cx, cy = (left + right) // 2, (top + bottom) // 2
        wr = info["rect"]
        rel = [cx - wr["left"], cy - wr["top"], right - left, bottom - top]
        if not (0 <= rel[0] < wr["width"] and 0 <= rel[1] < wr["height"]):
            raise UiOpsError("ui_error", "控件不在窗口可见区域内，请先滚动或重新快照")
        return cx, cy, rel

    def _act(self, args: dict, job: _Job) -> dict:
        action = _str_arg(args, "action", required=True).lower()
        if action not in ACTIONS:
            raise UiOpsError("invalid_args", f"action 只能是 {' / '.join(ACTIONS)}")

        # wait 不需要窗口
        if action == "wait":
            seconds = args.get("seconds", 0.5)
            try:
                seconds = float(seconds)
            except (TypeError, ValueError, OverflowError) as exc:
                raise UiOpsError("invalid_args", "seconds 必须是数字") from exc
            if not math.isfinite(seconds):
                raise UiOpsError("invalid_args", "seconds 必须是有限数字")
            seconds = max(0.0, min(30.0, seconds))
            deadline = time.monotonic() + seconds
            while True:
                self._check_pending(job)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._stopping.wait(min(remaining, 0.1))
            return {
                "action": "wait",
                "method": "sleep",
                "seconds": round(seconds, 3),
                "executed_at": _now_iso(),
            }

        info = _resolve_window(
            hwnd=args.get("hwnd"),
            pid=args.get("pid"),
            keyword=args.get("keyword"),
        )
        hwnd = int(info["hwnd"])
        pid = info["pid"]
        if pid != args.get("_expected_pid", pid):
            raise UiOpsError("conflict", "目标窗口进程已改变，取消操作", 409)
        authorize = args.get("_authorize")
        self._check_pending(job)
        if authorize:
            authorize()
        ref = _str_arg(args, "ref", required=False)
        ctrl = None
        snap_id = ""
        ref_meta = None
        if ref:
            ctrl, snap, ref = self._resolve_ref(hwnd, pid, args)
            snap_id = snap["snapshot_id"]
            ref_meta = snap["meta"].get(ref)

        if action in ("invoke", "set_value") and not ref:
            raise UiOpsError("invalid_args", f"action={action} 需要提供 ref（来自 buddydock_ui_snapshot）")
        if action in ("click", "double_click", "right_click") and not ref:
            if args.get("x") is None or args.get("y") is None:
                raise UiOpsError("invalid_args", f"action={action} 需要 ref 或 x/y（窗口相对坐标）")
        if action in ("type", "set_value"):
            text = args.get("text")
            if not isinstance(text, str) or "\x00" in text:
                raise UiOpsError("invalid_args", f"action={action} 需要不含 NUL 的字符串参数 text")
        if action == "key":
            _parse_key_combo(_str_arg(args, "key", required=True))
        if action == "drag":
            if ref:
                if args.get("to_x") is None or args.get("to_y") is None:
                    raise UiOpsError("invalid_args", "action=drag 需要 to_x / to_y（窗口相对坐标）")
            elif any(args.get(k) is None for k in ("x", "y", "to_x", "to_y")):
                raise UiOpsError("invalid_args", "action=drag 需要 x / y / to_x / to_y（窗口相对坐标）或 ref + to_x / to_y")
        if action == "scroll":
            direction = str(args.get("direction") or "down").strip().lower()
            if direction not in ("up", "down", "left", "right"):
                raise UiOpsError("invalid_args", "direction 只能是 up / down / left / right")

        if not ref and action in ("type", "scroll") and (args.get("x") is None) != (args.get("y") is None):
            raise UiOpsError("invalid_args", "x 和 y 必须成对提供")
        for key in ("x", "y", "to_x", "to_y", "amount", "max_elements", "max_depth", "max_width"):
            if args.get(key) is not None:
                _int_arg(args, key)
        self._check_pending(job)
        if authorize:
            authorize()
        #      四种前台策略：
        #   foreground=true    → 老行为：把窗口拉到前台并一直保持（会占领前台）
        #   background=true    → 纯消息投递：全程不激活窗口，但 Chromium/Tk 等自绘界面收不到
        #   invoke / set_value 且控件支持 UIA 模式 → 零激活：由无障碍提供者直接执行，不借前台、不动鼠标
        #   默认（其余情况）    → 借用前台：短暂激活完成输入，操作结束立刻把前台还给原窗口、鼠标放回原位
        keep_foreground = _bool_arg(args, "foreground", False)
        pure_background = _bool_arg(args, "background", False) and not keep_foreground
        background = pure_background
        borrowed = False
        # 只有「控件模式」能真正不经过输入队列：InvokePattern / LegacyIAccessible 默认动作 /
        # 可写的 ValuePattern。命中时无需激活窗口，连 0.3 秒的闪烁都不会有。
        uia_direct = False
        if not keep_foreground and not pure_background and ctrl is not None:
            auto = self.auto
            if action == "invoke":
                inv = self._safe(lambda: ctrl.GetPattern(auto.PatternId.InvokePattern))
                lp = None if inv is not None else self._safe(lambda: ctrl.GetLegacyIAccessiblePattern())
                uia_direct = inv is not None or lp is not None
            elif action == "set_value":
                # 有 ValuePattern 就走控件写入（只读时随后会直接报错），都不需要激活窗口
                vp = self._safe(lambda: ctrl.GetPattern(auto.PatternId.ValuePattern))
                uia_direct = vp is not None
        if uia_direct:
            # 秒回原 info（_resolve_window 的 _window_meta 结果），不做任何激活。
            _check_not_secure(info)
        elif keep_foreground:
            info = _focus_for_action(hwnd)
            _check_not_secure(info)
            if info["pid"] != pid or not info.get("active"):
                raise UiOpsError("conflict", "未取得目标窗口前台焦点，取消操作", 409)
        elif background:
            info = _prepare_window_no_activate(hwnd)
            _check_not_secure(info)
            if info["pid"] != pid:
                raise UiOpsError("conflict", "目标窗口进程已改变，取消操作", 409)
        else:
            borrowed = True
            info = self._borrow_foreground(hwnd)
            _check_not_secure(info)
            if info["pid"] != pid or not info.get("active"):
                raise UiOpsError("conflict", "未取得目标窗口前台焦点，取消操作", 409)

        # 长输入、拖动和滚轮每步检查焦点与超时，限频复核磁盘权限。
        next_review = 0.0

        from ctypes import wintypes

        user32, _ = _win()

        def check(x=None, y=None, *, force=False):
            nonlocal next_review
            self._check_pending(job)
            if authorize and (force or x is not None or time.monotonic() >= next_review):
                authorize()
                next_review = time.monotonic() + 0.05
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value != pid:
                raise UiOpsError("conflict", "目标窗口已改变，已中止操作", 409)
            if not background and not uia_direct:
                if user32.GetForegroundWindow() != hwnd:
                    raise UiOpsError("conflict", "目标窗口或前台焦点已改变，已中止操作", 409)
                if x is not None:
                    _check_pointer(hwnd, x, y)
            self._check_pending(job)

        check()
        wr = info["rect"]
        win_w, win_h = int(wr["width"]), int(wr["height"])
        if win_w <= 0 or win_h <= 0:
            raise UiOpsError("ui_error", "目标窗口尺寸无效，无法操作")

        result: dict = {
            "action": action,
            "window": info,
            "executed_at": _now_iso(),
            "foreground": "kept" if keep_foreground else ("uia" if uia_direct else ("message" if background else "borrowed")),
        }
        if ref:
            result["ref"] = ref
            if snap_id:
                result["snapshot_id"] = snap_id
            if ref_meta:
                result["target"] = {
                    "type": "ref",
                    "ref": ref,
                    "role": ref_meta.get("role"),
                    "name": ref_meta.get("name"),
                }
        elif args.get("x") is not None and args.get("y") is not None:
            result["target"] = {"type": "coords", "x": _int_arg(args, "x"), "y": _int_arg(args, "y")}

        def point_from_target(require: bool = True) -> tuple[int, int]:
            if ctrl is not None:
                cx, cy, rel = self._screen_point_for_ref(ctrl, info)
                result["screen_point"] = [cx, cy]
                result["relative_point"] = [rel[0], rel[1]]
                return cx, cy
            x = self._coord(args, "x", info, required=require)
            y = self._coord(args, "y", info, required=require)
            if x is None or y is None:
                raise UiOpsError("invalid_args", "需要 ref 或 x/y（窗口相对坐标）")
            sx, sy = int(wr["left"]) + x, int(wr["top"]) + y
            result["screen_point"] = [sx, sy]
            result["relative_point"] = [x, y]
            return sx, sy

        if action == "invoke":
            auto = self.auto
            inv = self._safe(lambda: ctrl.GetPattern(auto.PatternId.InvokePattern))
            method = ""
            ok = False
            if inv is not None:
                check(force=True)
                method = "invoke_pattern"
                try:
                    ok = bool(inv.Invoke(waitTime=0.2))
                except Exception as exc:  # noqa: BLE001
                    raise UiOpsError("ui_error", f"调用 InvokePattern 失败：{exc}") from exc
            else:
                lp = self._safe(lambda: ctrl.GetLegacyIAccessiblePattern())
                if lp is not None:
                    check(force=True)
                    method = "legacy_default_action"
                    try:
                        ok = bool(lp.DoDefaultAction())
                    except Exception as exc:  # noqa: BLE001
                        raise UiOpsError("ui_error", f"调用默认动作失败：{exc}") from exc
            if not method:
                raise UiOpsError("unsupported", "该控件不支持 invoke，请改用 action=click（可带 ref 或 x/y）")
            if not ok:
                raise UiOpsError("ui_error", "invoke 未能执行（控件可能已禁用或已失效），请重新快照后重试")
            result["method"] = method

        elif action in ("click", "double_click", "right_click"):
            sx, sy = point_from_target(require=True)
            button = "right" if action == "right_click" else "left"
            if background:
                result["target_hwnd"] = _bg_click(hwnd, sx, sy, check, button=button, double=(action == "double_click"))
                result["method"] = "bg_message_click"
            else:
                _click_at(sx, sy, check, button=button, double=(action == "double_click"))
                result["method"] = "mouse"

        elif action == "set_value":
            text = args.get("text")
            auto = self.auto
            vp = self._safe(lambda: ctrl.GetPattern(auto.PatternId.ValuePattern))
            method = ""
            if vp is not None:
                read_only = bool(self._safe(lambda: vp.IsReadOnly, True))
                if read_only:
                    raise UiOpsError("ui_error", "控件为只读，不能 set_value")
                check(force=True)
                try:
                    ok = vp.SetValue(text)
                except Exception as exc:  # noqa: BLE001
                    raise UiOpsError("ui_error", f"ValuePattern.SetValue 失败：{exc}") from exc
                if not ok:
                    raise UiOpsError("ui_error", "ValuePattern.SetValue 返回失败")
                method = "value_pattern"
            else:
                # 回退：点击聚焦 → Ctrl+A → Unicode 输入
                sx, sy = point_from_target(require=True)
                if background:
                    _bg_click(hwnd, sx, sy, check, button="left")
                    time.sleep(0.06)
                    check(force=True)
                    _bg_key(hwnd, "Ctrl+A")
                    time.sleep(0.03)
                    check()
                    if text:
                        _bg_type(hwnd, text, check)
                    else:
                        _bg_key(hwnd, "Delete")
                    method = "bg_message_type"
                else:
                    _click_at(sx, sy, check, button="left")
                    time.sleep(0.06)
                    check(force=True)
                    _send_key_combo("Ctrl+A")
                    time.sleep(0.03)
                    check()
                    if text:
                        _type_unicode(text, check)
                    else:
                        _press_vk(0x2E)  # Delete
                    method = "click_type"
            result["method"] = method
            result["text_length"] = len(text)

        elif action == "type":
            text = args.get("text")
            do_replace = _bool_arg(args, "replace", False)
            clicked_point = None
            if ctrl is not None:
                sx, sy = point_from_target(require=True)
                clicked_point = (sx, sy)
                if background:
                    _bg_click(hwnd, sx, sy, check, button="left")
                else:
                    _click_at(sx, sy, check, button="left")
                time.sleep(0.06)
            elif args.get("x") is not None and args.get("y") is not None:
                sx = int(wr["left"]) + self._coord(args, "x", info, required=True)
                sy = int(wr["top"]) + self._coord(args, "y", info, required=True)
                clicked_point = (sx, sy)
                if background:
                    _bg_click(hwnd, sx, sy, check, button="left")
                else:
                    _click_at(sx, sy, check, button="left")
                time.sleep(0.06)
            method = "unicode_input"
            done = False
            if do_replace:
                check(force=True)
                # 优先用 ValuePattern 原子替换，避免部分控件（如 WinForms TextBox）不响应合成的 Ctrl+A
                target_ctrl = ctrl
                if target_ctrl is None and clicked_point is not None and self.auto is not None:
                    check(*clicked_point)
                    try:
                        target_ctrl = self.auto.ControlFromPoint(int(clicked_point[0]), int(clicked_point[1]))
                    except Exception:  # noqa: BLE001
                        target_ctrl = None
                if target_ctrl is not None:
                    auto = self.auto
                    vp = self._safe(lambda: target_ctrl.GetPattern(auto.PatternId.ValuePattern))
                    if vp is not None:
                        ro = bool(self._safe(lambda: vp.IsReadOnly, True))
                        if ro:
                            raise UiOpsError("ui_error", "控件为只读，不能替换")
                        check(force=True)
                        if not self._safe(lambda: vp.SetValue(text), False):
                            raise UiOpsError("ui_error", "ValuePattern.SetValue 未能完成替换")
                        method = "value_pattern"
                        done = True
                if not done:
                    check(force=True)
                    if background:
                        _bg_key(hwnd, "Ctrl+A")
                    else:
                        _send_key_combo("Ctrl+A")
                    time.sleep(0.03)
                    if not text:
                        check()
                        if background:
                            _bg_key(hwnd, "Delete")
                        else:
                            _press_vk(0x2E)
            if not done and text:
                check(force=True)
                if background:
                    _bg_type(hwnd, text, check)
                else:
                    _type_unicode(text, check)
            if background and method == "unicode_input":
                method = "bg_message_type"
            result["method"] = method
            result["text_length"] = len(text)
            result["replaced"] = do_replace

        elif action == "key":
            key_spec = _str_arg(args, "key", required=True)
            key_text = _bg_key(hwnd, key_spec) if background else _send_key_combo(key_spec)
            result["key"] = key_text
            result["method"] = "bg_message_key" if background else "keyboard"

        elif action == "scroll":
            direction = str(args.get("direction") or "down").strip().lower()
            amount = max(1, min(40, _int_arg(args, "amount", 3)))
            if ctrl is not None or (args.get("x") is not None and args.get("y") is not None):
                sx, sy = point_from_target(require=False)
            else:
                sx, sy = int(wr["left"]) + win_w // 2, int(wr["top"]) + win_h // 2
                result["screen_point"] = [sx, sy]
            if background:
                result["target_hwnd"] = _bg_scroll(hwnd, sx, sy, direction, amount, check)
                result["method"] = "bg_message_wheel"
            else:
                _scroll_at(sx, sy, direction, amount, check)
                result["method"] = "mouse_wheel"
            result["direction"] = direction
            result["amount"] = amount

        elif action == "drag":
            if ctrl is not None:
                x1, y1, _ = self._screen_point_for_ref(ctrl, info)
            else:
                x1 = int(wr["left"]) + self._coord(args, "x", info, required=True)
                y1 = int(wr["top"]) + self._coord(args, "y", info, required=True)
            tx = self._coord(args, "to_x", info, required=True)
            ty = self._coord(args, "to_y", info, required=True)
            x2, y2 = int(wr["left"]) + tx, int(wr["top"]) + ty
            if background:
                result["target_hwnd"] = _bg_drag(hwnd, x1, y1, x2, y2, check)
                result["method"] = "bg_message_drag"
            else:
                _drag_mouse(x1, y1, x2, y2, check)
                result["method"] = "mouse_drag"
            result["from_screen"] = [x1, y1]
            result["to_relative"] = [tx, ty]

        time.sleep(0.12)
        if _bool_arg(args, "with_snapshot", False):
            sub = {
                "hwnd": hwnd,
                "_expected_pid": pid,
                "interactive_only": args.get("interactive_only", True),
                "max_elements": args.get("max_elements", MAX_ELEMENTS_DEFAULT),
                "max_depth": args.get("max_depth", MAX_DEPTH_DEFAULT),
                "include_screenshot": args.get("include_screenshot", True),
                "max_width": args.get("max_width", MAX_SCREENSHOT_WIDTH_DEFAULT),
            }
            try:
                result["snapshot"] = self._snapshot(sub)
            except UiOpsError as exc:
                # 动作可能已经关闭窗口。保留动作成功，避免调用者误判并重复执行。
                result["snapshot_error"] = {"code": exc.code, "message": exc.message}
        return result


_worker: _UiWorker | None = None
_worker_lock = threading.Lock()


def _get_worker() -> _UiWorker:
    global _worker
    with _worker_lock:
        if _worker is None or (_worker._stopping.is_set() and not (_worker._thread and _worker._thread.is_alive())):
            _worker = _UiWorker()
        return _worker


# ---------------------------------------------------------------------- 对外接口
def resolve_target(hwnd=None, pid=None, keyword=None, slot_root=None) -> dict:
    """解析目标窗口并返回窗口信息（只读）。slot_root 为槽位安装目录（L2 槽位按目录归属定位窗口）。"""
    return _get_worker().submit(
        "resolve",
        {"hwnd": hwnd, "pid": pid, "keyword": keyword, "slot_root": slot_root},
        timeout=15.0,
    )


def snapshot(**args) -> dict:
    """捕获窗口控件树与截图。支持 hwnd / pid / keyword。"""
    return _get_worker().submit("snapshot", dict(args), timeout=20.0)


def act(**args) -> dict:
    """执行一个界面动作。支持 action=... 以及 hwnd / pid / keyword。"""
    timeout = 35.0 if str(args.get("action")).strip().lower() == "wait" else 25.0
    return _get_worker().submit("act", dict(args), timeout=timeout)


def audit_log_path(state_path: str | os.PathLike | None) -> Path:
    base = Path(state_path).parent if state_path else Path(os.environ.get("APPDATA") or str(Path.home())) / "BuddyDock"
    return base / "ui-audit.jsonl"


def append_audit(state_path: str | os.PathLike | None, entry: dict) -> None:
    """把一次界面操作追加到独立的 JSONL 审计日志（不修改状态文件）。"""
    try:
        path = audit_log_path(state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": _now_iso(), **entry}
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def shutdown(timeout: float = 2.0) -> None:
    """停止后台线程（仅供测试/退出清理使用）。"""
    global _worker
    with _worker_lock:
        worker = _worker
        if worker is None:
            return
        worker.stop(timeout)
        if worker._thread is None or not worker._thread.is_alive():
            _worker = None
