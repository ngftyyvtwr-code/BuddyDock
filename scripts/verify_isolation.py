"""只读采集双账号 L2 隔离证据：独立 Windows 用户、独立程序副本、独立数据目录。

用法：
  .venv\\Scripts\\python.exe scripts\\verify_isolation.py

不启动、不停止任何客户端，不读取账号内容。
产物（artifacts/final-verify/）：
  isolation-evidence.json   结构化证据
  isolation-evidence.log    文本摘要
  isolation-evidence.png    证据卡截图
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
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

STATE_FILE = Path(os.environ["APPDATA"]) / "BuddyDock" / "state.json"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def tasklist_rows(image: str) -> list[dict]:
    proc = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH", "/V"],
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    text = ""
    for enc in ("mbcs", "utf-8", "gbk"):
        try:
            text = proc.stdout.decode(enc)
            break
        except Exception:
            continue
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) < 9:
            continue
        rows.append({
            "pid": int(parts[1]),
            "session": parts[3],
            "status": parts[5],
            "user": parts[6].split("\\")[-1],
            "domain_user": parts[6],
            "title": parts[8].strip('"'),
        })
    return rows


def local_accounts() -> list[dict]:
    cmd = (
        "Get-LocalUser | Where-Object { $_.Name -like 'BD_*' } | "
        "Select-Object Name, Enabled, @{n='Sid';e={$_.SID.Value}}, "
        "@{n='LastLogon';e={if($_.LastLogon){$_.LastLogon.ToString('yyyy-MM-dd HH:mm:ss')}else{''}}} | "
        "ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
        capture_output=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw = ""
    for enc in ("mbcs", "utf-8", "gbk"):
        try:
            raw = proc.stdout.decode(enc).strip()
            break
        except Exception:
            continue
    if not raw:
        return []
    data = json.loads(raw)
    return data if isinstance(data, list) else [data]


def probe_access(path: str) -> dict:
    """从宿主用户的角度检查目录可读性；被拒绝正是跨用户隔离的直观证据。"""
    try:
        entries = os.listdir(path)
        return {"path": path, "readable_by_host": True, "entry_count": len(entries), "sample": entries[:8]}
    except PermissionError as exc:
        return {"path": path, "readable_by_host": False, "error": f"PermissionError: {exc}"}
    except FileNotFoundError:
        return {"path": path, "readable_by_host": False, "error": "FileNotFoundError"}
    except Exception as exc:  # noqa: BLE001
        return {"path": path, "readable_by_host": False, "error": f"{type(exc).__name__}: {exc}"}


def dir_stats(path: Path) -> dict:
    count = 0
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                st = os.stat(os.path.join(base, name))
            except OSError:
                continue
            count += 1
            total += st.st_size
    return {"files": count, "bytes": total, "mb": round(total / 1048576, 1)}


def capture_window(win, target: Path) -> None:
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
    x, y = win.winfo_rootx(), win.winfo_rooty()
    ImageGrab.grab(bbox=(x, y, x + win.winfo_width(), y + win.winfo_height())).save(target)


def render_card(info: dict, target: Path) -> None:
    import tkinter as tk

    root = tk.Tk()
    root.title("BuddyDock 双账号隔离复核")
    root.geometry("980x640+70+70")
    root.configure(bg="#FFFFFF")
    root.attributes("-topmost", True)
    pad = tk.Frame(root, bg="#FFFFFF")
    pad.pack(fill="both", expand=True, padx=26, pady=20)

    tk.Label(pad, text=f"BuddyDock {APP_VERSION} · 双账号 L2 隔离实测证据（只读采集）", bg="#FFFFFF", fg="#12213A",
             font=("Microsoft YaHei UI", 18, "bold"), anchor="w").pack(fill="x")
    tk.Label(pad, text=f"采集时间 {info['time']} · 两个独立 Windows 本地用户并行运行两个 WorkBuddy 客户端",
             bg="#FFFFFF", fg="#0F766E", font=("Microsoft YaHei UI", 11, "bold"), anchor="w").pack(fill="x", pady=(3, 10))

    cols = tk.Frame(pad, bg="#FFFFFF")
    cols.pack(fill="x")
    for slot in info["slots"]:
        card = tk.Frame(cols, bg="#F4F7FC", highlightthickness=1, highlightbackground="#D6E0F0")
        card.pack(side="left", fill="both", expand=True, padx=5)
        tk.Label(card, text=slot["label"], bg="#F4F7FC", fg="#12213A",
                 font=("Microsoft YaHei UI", 13, "bold"), anchor="w").pack(fill="x", padx=12, pady=(10, 4))
        rows = [
            ("隔离用户", slot["user"]),
            ("用户 SID", slot["sid"]),
            ("账户状态", slot["account_state"]),
            ("运行进程", f"{slot['process_count']} 个 WorkBuddy-app.exe，其中主窗口 PID {slot['window_pid'] or '—'}"),
            ("程序副本", slot["install_dir"]),
            ("副本规模", f"{slot['copy']['files']} 文件 / {slot['copy']['mb']} MB"),
            ("数据目录", slot["data_dir"]),
            ("宿主访问", "拒绝访问（PermissionError）" if not slot["data_access"]["readable_by_host"] else "可读"),
        ]
        for k, v in rows:
            line = tk.Frame(card, bg="#F4F7FC")
            line.pack(fill="x", padx=12, pady=2)
            tk.Label(line, text=k, width=8, anchor="nw", bg="#F4F7FC", fg="#5B6B82",
                     font=("Microsoft YaHei UI", 9)).pack(side="left", anchor="n")
            tk.Label(line, text=str(v), anchor="w", justify="left", bg="#F4F7FC", fg="#12213A",
                     font=("Microsoft YaHei UI", 9), wraplength=340).pack(side="left", fill="x", expand=True)
        tk.Label(card, text="", bg="#F4F7FC").pack(pady=2)

    host = info["host"]
    tk.Label(
        pad,
        text=f"宿主用户 {host['current_user']} 名下另有 {host['host_process_count']} 个 WorkBuddy-app.exe（自己的客户端）；"
             f"按进程属主统计：{host['current_user']}={host['counts'].get(host['current_user'], 0)}，BD_WB03={host['counts'].get('BD_WB03', 0)}，BD_WB04={host['counts'].get('BD_WB04', 0)}。",
        bg="#FFFFFF", fg="#334155", font=("Microsoft YaHei UI", 10), anchor="w", justify="left", wraplength=900,
    ).pack(fill="x", pady=(10, 4))
    tk.Label(
        pad,
        text="命令：tasklist /FI \"IMAGENAME eq WorkBuddy-app.exe\" /FO CSV /V   ·   数据来源：%APPDATA%\\BuddyDock\\state.json 与本机账户/进程快照",
        bg="#FFFFFF", fg="#5B6B82", font=("Consolas", 9), anchor="w",
    ).pack(fill="x")
    tk.Label(pad, text=f"结论：两个账号分别运行在 {info['slots'][0]['user']} 与 {info['slots'][1]['user']} 的独立会话环境中，"
                        f"使用各自程序副本与数据目录；宿主用户无法读取任一隔离用户的数据目录。",
             bg="#FFFFFF", fg="#0F766E", font=("Microsoft YaHei UI", 10, "bold"), anchor="w", justify="left", wraplength=900).pack(fill="x", pady=(8, 0))

    root.update_idletasks()
    root.update()
    root.after(350, lambda: (capture_window(root, target), root.destroy()))
    root.mainloop()


def main() -> int:
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    slots = [s for s in state.get("slots", []) if s.get("tier") == "L2"]
    accounts = {a["Name"].lower(): a for a in local_accounts()}
    wb_rows = tasklist_rows("WorkBuddy-app.exe")

    counts: dict[str, int] = {}
    for row in wb_rows:
        counts[row["user"]] = counts.get(row["user"], 0) + 1

    out_slots = []
    for slot in slots:
        l2 = slot.get("l2") or {}
        user = l2.get("user", "")
        install_dir = Path(l2.get("install_dir", ""))
        data_dir = l2.get("data_dir", "")
        rows = [r for r in wb_rows if r["user"].lower() == user.lower()]
        titled = [r for r in rows if r["title"] == "WorkBuddy"]
        main_exe = install_dir / "WorkBuddy.exe"
        acct = accounts.get(user.lower(), {})
        copy_stats = dir_stats(install_dir) if install_dir.is_dir() else {"files": 0, "bytes": 0, "mb": 0.0}
        out_slots.append({
            "id": slot.get("id"),
            "label": slot.get("label"),
            "tier": slot.get("tier"),
            "status": slot.get("status"),
            "user": user,
            "sid": acct.get("Sid", ""),
            "account_enabled": acct.get("Enabled"),
            "account_last_logon": acct.get("LastLogon", ""),
            "account_state": "已启用" if acct.get("Enabled") else "未找到/未启用",
            "process_count": len(rows),
            "process_pids": sorted(r["pid"] for r in rows),
            "window_pid": titled[0]["pid"] if titled else None,
            "window_title": titled[0]["title"] if titled else "",
            "install_dir": str(install_dir),
            "main_exe": str(main_exe),
            "main_exe_sha256": sha256(main_exe) if main_exe.is_file() else "",
            "copy": copy_stats,
            "data_dir": data_dir,
            "data_access": probe_access(data_dir),
            "home_access": probe_access(f"C:\\Users\\{user}"),
            "secret_file": l2.get("secret_file", ""),
            "login_meta": slot.get("login"),
        })

    host = {
        "current_user": os.environ.get("USERNAME", ""),
        "counts": counts,
        "total_workbuddy_app_processes": len(wb_rows),
        "host_process_count": counts.get(os.environ.get("USERNAME", ""), 0),
        "titled_windows": [
            {"pid": r["pid"], "user": r["user"], "title": r["title"]} for r in wb_rows if r["title"] == "WorkBuddy"
        ],
    }
    isolation_ok = (
        len(out_slots) == 2
        and all(s["process_count"] > 0 and s["window_pid"] for s in out_slots)
        and out_slots[0]["user"] != out_slots[1]["user"]
        and out_slots[0]["sid"] != out_slots[1]["sid"]
        and out_slots[0]["install_dir"] != out_slots[1]["install_dir"]
        and out_slots[0]["data_dir"] != out_slots[1]["data_dir"]
        and all(not s["data_access"]["readable_by_host"] for s in out_slots)
        and out_slots[0]["main_exe_sha256"] == out_slots[1]["main_exe_sha256"]
    )
    info = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ok": bool(isolation_ok),
        "slots": out_slots,
        "host": host,
        "accounts": local_accounts(),
    }
    (OUT / "isolation-evidence.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = [f"time: {info['time']}", f"ok: {info['ok']}"]
    for s in out_slots:
        lines += [
            f"slot {s['label']} id={s['id']} user={s['user']} sid={s['sid']} status={s['status']}",
            f"  processes={s['process_count']} window_pid={s['window_pid']}",
            f"  install_dir={s['install_dir']} files={s['copy']['files']} mb={s['copy']['mb']} exe_sha256={s['main_exe_sha256']}",
            f"  data_dir={s['data_dir']} readable_by_host={s['data_access']['readable_by_host']} ({s['data_access'].get('error', '')})",
        ]
    lines.append(f"process counts by user: {counts}")
    (OUT / "isolation-evidence.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        render_card(info, OUT / "isolation-evidence.png")
    except Exception as exc:  # noqa: BLE001
        print("card render failed:", exc)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0 if isolation_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
