"""安装并验证当前版本的 BuddyDock 可从开始菜单快捷方式与安装目录启动。

用法：
  .venv\\Scripts\\python.exe scripts\\verify_launch.py

产物（artifacts/final-verify/）：
  launch-verify.json    安装退出码、快捷方式目标、两次启动的 PID/窗口标题/进程路径/截图/崩溃日志状态
  launch-verify.log     文本记录
  launch-startmenu.png  从开始菜单快捷方式启动后的 BuddyDock 主窗口
  launch-installdir.png 从安装目录 BuddyDock.exe 启动后的 BuddyDock 主窗口
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "artifacts" / "final-verify"
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT))

from core.models import APP_VERSION  # noqa: E402

SETUP = ROOT / "dist" / f"BuddyDock-Setup-{APP_VERSION}.exe"
INSTALLED = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "BuddyDock"
EXE = INSTALLED / "BuddyDock.exe"
START_MENU_LNK = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "BuddyDock" / "BuddyDock.lnk"
DESKTOP_LNK = Path(os.environ["USERPROFILE"]) / "Desktop" / "BuddyDock.lnk"
CRASH_LOG = Path(os.environ["LOCALAPPDATA"]) / "BuddyDock" / "crash.log"
STATE_FILE = Path(os.environ["APPDATA"]) / "BuddyDock" / "state.json"

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.GetWindowDC.argtypes = [wintypes.HWND]
user32.GetWindowDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.GetDIBits.argtypes = [
    wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
    ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
]
gdi32.GetDIBits.restype = ctypes.c_int

kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def process_path(pid: int) -> str:
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


def window_title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def list_buddydock_windows() -> dict[int, tuple[int, str]]:
    """返回 {hwnd: (pid, title)}，仅可见且有标题的 BuddyDock 窗口。"""
    found: dict[int, tuple[int, str]] = {}

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        title = window_title(hwnd)
        if not title:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value and process_path(pid.value).lower().endswith("\\buddydock.exe"):
            found[int(hwnd)] = (int(pid.value), title)
        return True

    user32.EnumWindows(_cb, 0)
    return found


def list_pids() -> set[int]:
    return {pid for pid, _ in list_buddydock_windows().values()}


def wait_for_window(existing_pids: set[int], timeout: float = 30.0) -> tuple[int, int, str] | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for hwnd, (pid, title) in list_buddydock_windows().items():
            if pid not in existing_pids:
                return hwnd, pid, title
        time.sleep(0.4)
    return None


def capture_hwnd(hwnd: int, target: Path) -> None:
    from PIL import Image, ImageGrab

    class _BmiHeader(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BitmapInfo(ctypes.Structure):
        _fields_ = [("bmiHeader", _BmiHeader), ("bmiColors", wintypes.DWORD * 3)]

    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w <= 0 or h <= 0:
        raise RuntimeError(f"窗口尺寸无效：{w}x{h}")
    hdc = user32.GetWindowDC(hwnd)
    mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = gdi32.SelectObject(mem, bmp)
    ok = 0
    got = 0
    buf = ctypes.create_string_buffer(w * h * 4)
    try:
        ok = user32.PrintWindow(hwnd, mem, 2)
        info = _BitmapInfo()
        info.bmiHeader.biSize = ctypes.sizeof(_BmiHeader)
        info.bmiHeader.biWidth = w
        info.bmiHeader.biHeight = -h
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        got = gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(info), 0)
    finally:
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(hwnd, hdc)
    if ok and got:
        img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert("RGB")
        if img.getcolors(maxcolors=2) is None:
            img.save(target)
            return
    ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom)).save(target)


def close_app(hwnd: int, pid: int) -> dict:
    user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    deadline = time.time() + 10
    while time.time() < deadline:
        if not process_path(pid):
            return {"closed": True, "method": "WM_CLOSE"}
        time.sleep(0.3)
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
    time.sleep(0.5)
    return {"closed": not bool(process_path(pid)), "method": "taskkill /F"}


def do_launch(kind: str, launcher) -> dict:
    existing_pids = list_pids()
    existing_hwnds = set(list_buddydock_windows().keys())
    crash_before = CRASH_LOG.exists()
    started = time.time()
    launcher()
    found = wait_for_window(existing_pids, timeout=30)
    if not found:
        return {"kind": kind, "ok": False, "error": "30 秒内未出现 BuddyDock 主窗口", "elapsed_sec": round(time.time() - started, 1)}
    hwnd, pid, title = found
    time.sleep(1.2)  # 等首屏渲染完成
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    try:
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass
    time.sleep(0.8)
    shot = OUT / f"launch-{kind}.png"
    capture_hwnd(hwnd, shot)
    state_mtime = STATE_FILE.stat().st_mtime if STATE_FILE.exists() else None
    info = {
        "kind": kind,
        "ok": True,
        "pid": pid,
        "hwnd": hwnd,
        "title": title,
        "exe_path": process_path(pid),
        "screenshot": str(shot.relative_to(ROOT)),
        "screenshot_bytes": shot.stat().st_size,
        "crash_log_before": crash_before,
        "crash_log_after_launch": CRASH_LOG.exists(),
        "state_file_mtime": state_mtime,
        "elapsed_sec": round(time.time() - started, 1),
    }
    info["close"] = close_app(hwnd, pid)
    return info


def main() -> int:
    from core.winops import resolve_shortcut

    result: dict = {"time": time.strftime("%Y-%m-%d %H:%M:%S")}

    # 1) 安装（静默覆盖安装，记录退出码）
    if CRASH_LOG.exists():
        CRASH_LOG.unlink()
    started = time.time()
    setup_proc = subprocess.run(
        [str(SETUP), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-"],
        capture_output=True,
        timeout=300,
    )
    result["install"] = {
        "command": f'"{SETUP}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-',
        "exit_code": setup_proc.returncode,
        "elapsed_sec": round(time.time() - started, 1),
        "setup_sha256": sha256(SETUP),
        "exe_exists": EXE.is_file(),
        "exe_sha256": sha256(EXE) if EXE.is_file() else "",
        "exe_bytes": EXE.stat().st_size if EXE.is_file() else 0,
    }
    time.sleep(2)

    # 2) 快捷方式与安装内容
    result["shortcuts"] = {
        "start_menu_exists": START_MENU_LNK.is_file(),
        "start_menu_target": resolve_shortcut(START_MENU_LNK) if START_MENU_LNK.is_file() else "",
        "desktop_exists": DESKTOP_LNK.is_file(),
        "desktop_target": resolve_shortcut(DESKTOP_LNK) if DESKTOP_LNK.is_file() else "",
        "uninstaller_exists": (INSTALLED / "unins000.exe").is_file(),
    }
    internal = INSTALLED / "_internal"
    result["installed_layout"] = {
        "top_level": sorted(p.name for p in INSTALLED.iterdir()) if INSTALLED.is_dir() else [],
        "l2_ps1": (internal / "win" / "l2.ps1").is_file(),
        "login_vault_ps1": (internal / "win" / "login-vault.ps1").is_file(),
        "tkdnd": (internal / "tkinterdnd2" / "tkdnd").is_dir(),
        "assets_icon": (internal / "assets" / "icon.ico").is_file(),
    }

    # 3) 从开始菜单快捷方式启动（os.startfile 等价于双击 .lnk）
    result["startmenu"] = do_launch("startmenu", lambda: os.startfile(str(START_MENU_LNK)))
    time.sleep(1.5)

    # 4) 从安装目录可执行文件启动
    result["installdir"] = do_launch(
        "installdir",
        lambda: subprocess.Popen([str(EXE)], cwd=str(INSTALLED), close_fds=True),
    )
    time.sleep(1.0)
    result["crash_log_after_all"] = CRASH_LOG.exists()

    ok = (
        result["install"]["exit_code"] == 0
        and result["install"]["exe_exists"]
        and result["shortcuts"]["start_menu_target"].lower() == str(EXE).lower()
        and result["shortcuts"]["desktop_target"].lower() == str(EXE).lower()
        and result["startmenu"].get("ok")
        and result["installdir"].get("ok")
        and not result["crash_log_after_all"]
    )
    result["ok"] = bool(ok)

    (OUT / "launch-verify.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [
        f"time: {result['time']}",
        f"install exit={result['install']['exit_code']} elapsed={result['install']['elapsed_sec']}s exe_exists={result['install']['exe_exists']}",
        f"setup_sha256: {result['install']['setup_sha256']}",
        f"startmenu: {result['startmenu']}",
        f"installdir: {result['installdir']}",
        f"crash_log_after_all: {result['crash_log_after_all']}",
        f"ok: {result['ok']}",
    ]
    (OUT / "launch-verify.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
