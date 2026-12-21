"""BuddyDock 启动入口。

用法：
  python main.py                # 本机模式（真实隔离，按需提权）
  python main.py --demo        # 演示模式（不写系统，仅体验流程与界面）
  python main.py --state PATH  # 自定义状态文件位置（调试用）
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if not getattr(sys, "frozen", False) and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="BuddyDock · 双引擎隔离工作台")
    parser.add_argument("--demo", action="store_true", help="演示模式：不创建真实用户、不复制程序、不启动虚拟机")
    parser.add_argument("--state", default="", help="状态文件路径（默认写入 %%APPDATA%%\\BuddyDock\\state.json）")
    parser.add_argument("--geometry", default="", help="窗口尺寸，例如 1344x884")
    parser.add_argument("--no-seed", action="store_true", help="演示模式不自动预置示例槽位")
    parser.add_argument("--smoke", action="store_true", help="启动后自动截屏并退出（自检用）")
    parser.add_argument("--probe-elevated", action="store_true", help="提权探针：验证安装版能否调用 L2 脚本（弹出 UAC）")
    parser.add_argument("--probe-out", default="", help="探针结果输出文件（默认写入 %%LOCALAPPDATA%%\\BuddyDock\\probe.json）")
    return parser.parse_args(argv)


def _crash_log_path() -> Path:
    """崩溃日志路径（安装版放在用户可写目录）。"""
    try:
        from core.paths import local_data_dir

        d = local_data_dir()
        d.mkdir(parents=True, exist_ok=True)
        return d / "crash.log"
    except Exception:
        return Path(os.environ.get("TEMP", ".")) / "buddydock-crash.log"


def handle_crash(exc: BaseException) -> int:
    """未捕获异常：写崩溃日志 + 弹窗提示，避免无窗口版本静默退出。"""
    import traceback

    text = traceback.format_exc()
    log_path = _crash_log_path()
    try:
        log_path.write_text(text, encoding="utf-8")
    except Exception:
        pass
    try:
        import ctypes

        silent = "--smoke" in sys.argv or bool(os.environ.get("BUDDYDOCK_SMOKE_DIR"))
        if not silent:
            ctypes.windll.user32.MessageBoxW(
                None,
                f"BuddyDock 启动失败：\n\n{exc}\n\n详细信息已写入：\n{log_path}",
                "BuddyDock",
                0x10,
            )
    except Exception:
        pass
    return 1


def rotate_crash_log() -> None:
    """启动时把上一次的崩溃日志改名保留，避免旧日志被误认为本次崩溃。"""
    path = _crash_log_path()
    try:
        if path.is_file():
            prev = path.with_name("crash.previous.log")
            path.replace(prev)
    except Exception:
        pass


def _run_elevated_probe(out_path: str = "") -> int:
    """运行一次提权探针，验证安装版能定位并执行 L2 脚本；结果落盘便于校验。"""
    import json

    from core.paths import local_data_dir
    from core.providers.l2 import L2Provider

    target = Path(out_path) if out_path else local_data_dir() / "probe.json"
    payload = {"ok": False, "error": "未执行"}
    try:
        provider = L2Provider()
        payload = {"ok": True, "script": str(provider.script), "result": provider.probe()}
    except Exception as exc:  # noqa: BLE001
        payload = {"ok": False, "error": str(exc)}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("ok") else 1


def main(argv=None) -> int:
    args = parse_args(argv)
    rotate_crash_log()
    if args.probe_elevated:
        return _run_elevated_probe(args.probe_out)
    if args.demo:
        os.environ.setdefault("BUDDYDOCK_DEMO", "1")
    from ui.app import BuddyDockApp

    app = BuddyDockApp(
        demo=args.demo,
        state_path=args.state or None,
        seed_demo=not args.no_seed,
        geometry=args.geometry or None,
    )
    if args.smoke:
        _smoke(app)
        try:
            app.root.deiconify()
            app.root.lift()
        except Exception:
            pass
        app.root.mainloop()
        return 0
    app.run()
    return 0


def _capture_window(win, target):
    """离屏截取指定 Tk 窗口（PrintWindow），不依赖窗口是否在最前；失败时回退为屏幕抓取。"""
    import ctypes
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

    hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w <= 0 or h <= 0:
        raise RuntimeError("窗口尺寸无效，无法抓图")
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
        info.bmiHeader.biCompression = 0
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
    # 回退：直接从屏幕抓取窗口所在区域
    x, y = win.winfo_rootx(), win.winfo_rooty()
    cw, ch = max(1, win.winfo_width()), max(1, win.winfo_height())
    ImageGrab.grab(bbox=(x, y, x + cw, y + ch)).save(target)


def _smoke(app: BuddyDockApp):
    """自检：逐页切换、打开向导/详情、保存截图后退出。"""
    from ui.dialogs import CreateWizard, SlotDetailDialog
    from core.paths import is_frozen, local_data_dir

    default_dir = local_data_dir() / "smoke" if is_frozen() else ROOT / "artifacts"
    out_dir = Path(os.environ.get("BUDDYDOCK_SMOKE_DIR", str(default_dir)))
    out_dir.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []

    # 冻结/安装后资源是否齐全（图标、L2 提权脚本与登录归档脚本）
    from core.paths import resource_path

    for rel in ("assets/icon.ico", "assets/logo.png", "win/l2.ps1", "win/login-vault.ps1"):
        if not resource_path(*rel.split("/")).is_file():
            errors.append(f"缺少资源 {rel}")
    try:
        from core.providers.l2 import L2Provider

        script = L2Provider().script
        if not script.is_file():
            errors.append(f"提权脚本不可用：{script}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"提权脚本检查失败：{exc}")

    def bring(win):
        try:
            win.deiconify()
        except Exception:
            pass
        try:
            win.lift()
            win.attributes("-topmost", True)
            win.update()
            win.focus_force()
            win.update()
        except Exception:
            pass

    def shot(name: str, win=None):
        win = win or app.root
        try:
            bring(win)
            _capture_window(win, out_dir / name)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"截图 {name} 失败: {exc}")

    def step(fn, delay=450):
        app.root.after(delay, fn)

    pages = [
        ("canvas", "02-canvas.png"),
        ("collab", "03-collab.png"),
        ("strategy", "04-strategy.png"),
        ("templates", "05-templates.png"),
        ("logs", "06-logs.png"),
        ("settings", "07-settings.png"),
    ]

    def visit_page(index: int = 0):
        if index >= len(pages):
            open_wizard()
            return
        key, name = pages[index]
        app._switch_view(key)

        def capture():
            shot(name)
            visit_page(index + 1)

        step(capture, 700)

    def seq_pages():
        shot("01-dashboard.png")
        # 画布截图前确保 HTTP 中转已启动，展示“加入画布 → 自动链接 MCP”的完整体验
        try:
            app._ensure_bridge_for_canvas()
            nodes = (app.engine.snapshot().get("canvas") or {}).get("nodes") or []
            if nodes:
                app._canvas_selected = nodes[0]["id"]
        except Exception:  # noqa: BLE001
            pass
        visit_page()

    def open_wizard():
        try:
            src = app.engine.inspect(r"C://Program Files//WorkBuddy")
            wiz = CreateWizard(app, src)
            app.root.after(700, lambda: finish_wizard(wiz))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"打开向导失败: {exc}")
            open_detail()

    def finish_wizard(wiz):
        shot("08-wizard.png", wiz)
        wiz.cancel()
        step(open_detail, 400)

    def open_detail():
        try:
            slots = app.state.get("slots") or []
            if not slots:
                errors.append("没有槽位可供打开详情")
                finish()
                return
            dlg = SlotDetailDialog(app, slots[0])
            app.root.after(700, lambda: finish_detail(dlg))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"打开详情失败: {exc}")
            finish()

    def finish_detail(dlg):
        shot("09-detail.png", dlg)
        dlg.cancel()
        step(finish, 350)

    def finish():
        summary = "\n".join(errors) if errors else "SMOKE_OK"
        print(summary)
        # 无控制台窗口的安装版无法回显 stdout，自检结果同时落盘供校验
        try:
            (out_dir / "smoke-result.txt").write_text(summary, encoding="utf-8")
        except Exception:
            pass
        try:
            app._on_close()
        except Exception:
            pass

    # 运行环境（VirtualBox 检测）在后台线程加载；等它就绪后再开始逐页截图
    def start_when_ready(attempt: int = 0):
        if getattr(app, "_env_ready", True) or attempt >= 100:
            seq_pages()
        else:
            app.root.after(100, lambda: start_when_ready(attempt + 1))

    app.root.after(900, start_when_ready)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        raise SystemExit(handle_crash(exc))
