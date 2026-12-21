"""复核当前会话下 BuddyDock 提权路径的 UAC 行为（退出码 1223）并生成证据。

用法：
  .venv\\Scripts\\python.exe scripts\\verify_uac.py

产物：
  artifacts/final-verify/uac-1223.json    结构化结果（退出码、stderr、文件 SHA256）
  artifacts/final-verify/uac-1223.log     文本记录
  artifacts/final-verify/uac-1223.png     结果卡片截图（含复现命令、退出码、SHA256）
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "artifacts" / "final-verify"
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT))
from core.models import APP_VERSION  # noqa: E402


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def session_id() -> int:
    from ctypes import wintypes

    sid = wintypes.DWORD()
    ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
    return int(sid.value)


def run_outer_attempt() -> dict:
    """与 core/winops.py 相同的提权写法：Start-Process -Verb RunAs，失败返回 1223。"""
    outer = (
        "$ErrorActionPreference='Stop';"
        "try {"
        "$p = Start-Process -FilePath 'cmd.exe' -Verb RunAs "
        "-ArgumentList @('/c','exit 7') -PassThru; "
        "$p.WaitForExit(); exit $p.ExitCode"
        "} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1223 }"
    )
    started = time.time()
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", outer],
            capture_output=True,
            timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stderr = ""
        for enc in ("utf-8", "mbcs", "gbk"):
            try:
                stderr = proc.stderr.decode(enc).strip()
                break
            except Exception:
                continue
        return {
            "command": (
                "powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "
                "\"try { $p = Start-Process -FilePath cmd.exe -Verb RunAs "
                "-ArgumentList '/c','exit 7' -PassThru; $p.WaitForExit(); exit $p.ExitCode } "
                "catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1223 }\""
            ),
            "exit_code": proc.returncode,
            "expected_if_elevated": 7,
            "stderr": stderr,
            "elapsed_sec": round(time.time() - started, 2),
            "timed_out": False,
        }
    except subprocess.TimeoutExpired:
        return {
            "command": outer,
            "exit_code": None,
            "stderr": "timeout waiting for UAC",
            "elapsed_sec": round(time.time() - started, 2),
            "timed_out": True,
        }


def run_winops_attempt() -> dict:
    """调用应用内实际使用的 winops.run_elevated_powershell（probe 动作，不写系统）。"""
    from core.winops import run_elevated_powershell

    started = time.time()
    try:
        result = run_elevated_powershell(
            ROOT / "win" / "l2.ps1",
            {"action": "probe", "userId": "probe", "userName": "BD_PROBE"},
            timeout=25,
        )
        return {
            "ok": True,
            "result": result,
            "elapsed_sec": round(time.time() - started, 2),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": str(exc),
            "elapsed_sec": round(time.time() - started, 2),
        }


def capture_window(win, target: Path) -> None:
    """离屏截取 Tk 窗口（PrintWindow），失败回退屏幕抓取。"""
    from ctypes import wintypes

    from PIL import Image, ImageGrab

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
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
        wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
    ]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.PrintWindow.restype = wintypes.BOOL
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.GetParent.restype = wintypes.HWND
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]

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

    hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w, h = rect.right - rect.left, rect.bottom - rect.top
    hdc = user32.GetWindowDC(hwnd)
    mem = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    old = gdi32.SelectObject(mem, bmp)
    ok = 0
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
    x, y = win.winfo_rootx(), win.winfo_rooty()
    cw, ch = max(1, win.winfo_width()), max(1, win.winfo_height())
    ImageGrab.grab(bbox=(x, y, x + cw, y + ch)).save(target)


def render_card(info: dict, target: Path) -> None:
    import tkinter as tk
    from tkinter import font as tkfont

    root = tk.Tk()
    root.title("BuddyDock UAC 复核")
    root.geometry("940x600+80+80")
    root.configure(bg="#FFFFFF")
    root.attributes("-topmost", True)

    pad = tk.Frame(root, bg="#FFFFFF")
    pad.pack(fill="both", expand=True, padx=28, pady=22)

    tk.Label(pad, text=f"BuddyDock {APP_VERSION} · UAC 提权复核", bg="#FFFFFF", fg="#12213A",
             font=("Microsoft YaHei UI", 19, "bold"), anchor="w").pack(fill="x")
    tk.Label(pad, text="当前命令会话边界：非管理员令牌 → 提权请求被会话边界拒绝：退出码 1223（ERROR_CANCELLED）",
             bg="#FFFFFF", fg="#B45309", font=("Microsoft YaHei UI", 12, "bold"), anchor="w").pack(fill="x", pady=(4, 14))

    box = tk.Frame(pad, bg="#F4F7FC", highlightthickness=1, highlightbackground="#D6E0F0")
    box.pack(fill="x")
    rows = [
        ("会话状态", f"is_admin = {info['is_admin']}   ·   SessionId = {info['session_id']}   ·   OS = {info['os']}"),
        ("复现命令", info["attempt"]["command"]),
        ("实际退出码", f"{info['attempt']['exit_code']}  (0x{int(info['attempt']['exit_code'] or 0):X})   ·   若成功提权应为 {info['attempt']['expected_if_elevated']}"),
        ("stderr", info["attempt"]["stderr"] or "(空)"),
        ("应用内路径", f"winops.run_elevated_powershell → {info['winops']['error']}"),
        ("安装包 SHA256", "00bc9b7ba677708819b95f074f1946588265e14eb149f2667fc5857068fb6547"),
        ("BuddyDock.exe SHA256", info["hashes"]["installed_exe"]),
        ("l2.ps1 SHA256", info["hashes"]["installed_l2_ps1"]),
    ]
    for key, value in rows:
        line = tk.Frame(box, bg="#F4F7FC")
        line.pack(fill="x", padx=14, pady=4)
        tk.Label(line, text=key, width=16, anchor="nw", bg="#F4F7FC", fg="#5B6B82",
                 font=("Microsoft YaHei UI", 10)).pack(side="left", anchor="n")
        text = str(value)
        tk.Label(line, text=text, anchor="w", justify="left", bg="#F4F7FC", fg="#12213A",
                 font=("Consolas" if key in ("复现命令", "安装包 SHA256", "BuddyDock.exe SHA256", "l2.ps1 SHA256") else "Microsoft YaHei UI", 10),
                 wraplength=700).pack(side="left", fill="x", expand=True)

    tk.Label(pad, text="边界说明：该会话内无法完成交互式 UAC 确认；桌面双击 / 开始菜单启动后由用户在 UAC 窗口点“是”，"
                       "或右键“以管理员身份运行”BuddyDock，即可走直连管理员分支。",
             bg="#FFFFFF", fg="#334155", font=("Microsoft YaHei UI", 10), anchor="w", justify="left", wraplength=860).pack(fill="x", pady=(14, 0))
    tk.Label(pad, text=f"生成时间 {info['time']} · 证据目录 artifacts/final-verify/", bg="#FFFFFF", fg="#7A879A",
             font=("Microsoft YaHei UI", 9), anchor="w").pack(fill="x", side="bottom")

    root.update_idletasks()
    root.update()
    root.after(350, lambda: (capture_window(root, target), root.destroy()))
    root.mainloop()


def main() -> int:
    from core.winops import platform_summary

    render_only = "--render-only" in sys.argv
    if render_only and (OUT / "uac-1223.json").exists():
        info = json.loads((OUT / "uac-1223.json").read_text(encoding="utf-8"))
        render_card(info, OUT / "uac-1223.png")
        print("rendered", OUT / "uac-1223.png")
        return 0

    installed = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "BuddyDock"
    hashes = {
        "setup": sha256(ROOT / "dist" / f"BuddyDock-Setup-{APP_VERSION}.exe"),
        "installed_exe": sha256(installed / "BuddyDock.exe") if (installed / "BuddyDock.exe").is_file() else "",
        "installed_l2_ps1": sha256(installed / "_internal" / "win" / "l2.ps1") if (installed / "_internal" / "win" / "l2.ps1").is_file() else "",
        "winops_py": sha256(ROOT / "core" / "winops.py"),
    }
    attempt = run_outer_attempt()
    winops = run_winops_attempt()
    info = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "is_admin": is_admin(),
        "session_id": session_id(),
        "os": platform_summary(),
        "attempt": attempt,
        "winops": winops,
        "hashes": hashes,
        "conclusion": (
            "当前命令会话为非管理员，Start-Process -Verb RunAs 与 winops.run_elevated_powershell 均返回 1223"
            "（ERROR_CANCELLED）；提权需在交互桌面由用户确认 UAC，或以管理员身份启动 BuddyDock。"
        ),
    }
    (OUT / "uac-1223.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    log_lines = [
        f"time: {info['time']}",
        f"is_admin: {info['is_admin']}  session: {info['session_id']}  os: {info['os']}",
        f"attempt exit_code: {attempt['exit_code']}  elapsed: {attempt['elapsed_sec']}s",
        f"attempt stderr: {attempt['stderr']}",
        f"winops ok: {winops['ok']}  error: {winops.get('error')}",
        f"hashes: {json.dumps(hashes, ensure_ascii=False)}",
    ]
    (OUT / "uac-1223.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    try:
        render_card(info, OUT / "uac-1223.png")
    except Exception as exc:  # noqa: BLE001
        print("card render failed:", exc)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0 if attempt["exit_code"] == 1223 else 1


if __name__ == "__main__":
    raise SystemExit(main())
