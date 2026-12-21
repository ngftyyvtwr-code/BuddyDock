"""当前桌面可见窗口的只读枚举与聚焦（纯 ctypes，无第三方依赖）。

供 Agent 中转的窗口工具使用：其他 AI Agent 可以通过 BuddyDock 找到某个
WorkBuddy / Codex 客户端窗口并切到前台，再交给自己的界面操作能力。
"""

from __future__ import annotations

import ntpath
import os
from ctypes import wintypes


def norm_win_path(value: str) -> str:
    """规范化 Windows 路径用于目录归属比较（统一斜杠、去尾斜杠、忽略大小写）。"""
    text = str(value or "").strip().strip('"').strip()
    if not text:
        return ""
    return ntpath.normpath(text.replace("/", "\\")).rstrip("\\").lower()


def path_within(path: str, root: str) -> bool:
    """判断 path 是否等于 root 或位于 root 目录之下（Windows 路径，忽略大小写）。"""
    target = norm_win_path(path)
    base = norm_win_path(root)
    if not target or not base:
        return False
    return target == base or target.startswith(base + "\\")


def find_slot_windows(install_dir: str) -> list[dict]:
    """枚举可执行文件位于槽位安装目录下的可见顶层窗口。

    用于 L2 槽位：启动器进程（如 WorkBuddy.exe）常常注册后即退出并把界面交给
    安装目录里的另一个真实进程，此时槽位记录的 PID 已经失效，需要按安装目录定位。
    """
    root = norm_win_path(install_dir)
    if not root:
        return []
    return [w for w in list_windows(limit=500) if path_within(str(w.get("exe") or ""), root)]


def _api():
    import ctypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    return ctypes, user32, kernel32


def list_windows(keyword: str = "", limit: int = 80) -> list[dict]:
    """返回当前桌面可见的顶层窗口（标题非空），按关键词过滤标题或程序路径。"""
    if os.name != "nt":
        return []
    ctypes, user32, kernel32 = _api()
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        limit = max(1, min(500, int(limit)))
    except (TypeError, ValueError):
        limit = 80

    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [EnumProc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    results: list[dict] = []
    kw = (keyword or "").strip().lower()

    def _callback(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            exe = ""
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if handle:
                try:
                    size = wintypes.DWORD(1024)
                    pbuf = ctypes.create_unicode_buffer(size.value)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, pbuf, ctypes.byref(size)):
                        exe = pbuf.value
                finally:
                    kernel32.CloseHandle(handle)
            if kw:
                exe_base = os.path.basename(exe).lower() if exe else ""
                if kw not in title.lower() and kw not in exe.lower() and kw not in exe_base:
                    return True
            results.append({"hwnd": int(hwnd), "pid": int(pid.value), "title": title, "exe": exe})
        except Exception:  # noqa: BLE001
            pass
        return True

    user32.EnumWindows(EnumProc(_callback), 0)
    results.sort(key=lambda item: (item["exe"].lower(), item["title"].lower()))
    return results[:limit]


def focus_window(hwnd: int | None = None, pid: int | None = None) -> dict:
    """把指定窗口（hwnd 或 pid）恢复到前台；返回窗口信息与是否成功取得前台。"""
    if os.name != "nt":
        raise LookupError("仅 Windows 支持窗口聚焦")
    ctypes, user32, _kernel32 = _api()
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    title = ""
    if hwnd is None:
        if pid is None:
            raise ValueError("需要提供 hwnd 或 pid")
        matches = [w for w in list_windows(limit=500) if int(w["pid"]) == int(pid)]
        if not matches:
            raise LookupError(f"未找到进程 {pid} 的可见窗口")
        hwnd = int(matches[0]["hwnd"])
    else:
        try:
            hwnd = int(hwnd)
        except (TypeError, ValueError) as exc:
            raise ValueError("hwnd 必须是整数") from exc
    if hwnd <= 0 or not user32.IsWindow(hwnd):
        raise LookupError("窗口不存在或已关闭")
    length = user32.GetWindowTextLengthW(hwnd)
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    else:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    focused = int(user32.GetForegroundWindow() or 0) == hwnd
    return {"hwnd": hwnd, "title": title, "focused": focused}