"""宿主用户（非 L2）隐藏桌面：把直连窗口/本机软件自动迁入独立 Win32 桌面。

与 L2 槽位不同，这里由 BuddyDock 当前用户直接拉起 BuddyDockHiddenAgent.exe，
代理再在隐藏桌面中启动目标程序。目标窗口只在隐藏桌面内存在，不会显示到用户
当前桌面，也不会抢占前台；BuddyDock 通过同一套隐藏桌面协议做快照与操作。
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

from core import hidden_desktop
from core.winwindows import norm_win_path, path_within

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class HostHiddenError(RuntimeError):
    pass


def agent_source() -> str:
    """隐藏桌面代理程序位置：安装态在安装目录内；源码态回退到构建产物目录。"""
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve().parent / "BuddyDockHiddenAgent" / "BuddyDockHiddenAgent.exe")
    candidates = [
        PROJECT_ROOT / "build" / "pyinstaller" / "dist" / "BuddyDock" / "BuddyDockHiddenAgent" / "BuddyDockHiddenAgent.exe",
        PROJECT_ROOT / "build" / "pyinstaller" / "hidden" / "dist" / "BuddyDockHiddenAgent" / "BuddyDockHiddenAgent.exe",
    ]
    for item in candidates:
        if item.exists():
            return str(item)
    return str(candidates[0])


def hidden_data_root() -> Path:
    override = (os.environ.get("BUDDYDOCK_HIDDEN_ROOT") or "").strip()
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / "BuddyDock" / "hidden"


def _safe_key(key: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(key or "")).strip("-")
    return cleaned or secrets.token_hex(4)


def load_saved(key: str) -> dict | None:
    """读取磁盘上仍存活的隐藏桌面实例信息。

    用于清理画布节点元数据缺失/过期的遗留隐藏实例（例如旧版本只把节点记成主桌面可见，
    却没有真正结束隐藏桌面里的进程）。没有任何存活 PID 时返回 None。
    """
    safe = _safe_key(key)
    info_file = hidden_data_root() / safe / "hidden-agent.json"
    try:
        parsed = json.loads(info_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict) or not parsed.get("port") or not parsed.get("token"):
        return None
    try:
        port = int(parsed.get("port") or 0)
        agent_pid = int(parsed.get("agent_pid") or 0)
        app_pid = int(parsed.get("app_pid") or 0)
    except (TypeError, ValueError):
        return None
    if port <= 0:
        return None
    exe = str(parsed.get("exe") or "")
    app_alive = app_pid > 0 and _process_alive(app_pid)
    if app_alive and exe:
        actual = process_exe(app_pid)
        if actual and norm_win_path(actual) != norm_win_path(exe):
            app_alive = False
            app_pid = 0
    if not app_alive:
        app_pid = 0
    agent_alive = agent_pid > 0 and _process_alive(agent_pid)
    if not agent_alive and not app_pid:
        return None
    return {
        "desktop": str(parsed.get("desktop") or ""),
        "port": port,
        "token": str(parsed["token"]),
        "agentPid": agent_pid if agent_alive else 0,
        "appPid": app_pid,
        "windowPid": app_pid,
        "infoFile": str(info_file),
        "exe": exe,
        "workDir": str(parsed.get("workdir") or ""),
        "host": True,
    }


def _log_path_for(info_file: str) -> str:
    return str(info_file) + ".log"


def _tail(path: str, limit: int = 1200) -> str:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-limit:].strip()


def launch(
    key: str,
    exe: str,
    workdir: str | None = None,
    app_args: list[str] | None = None,
    desktop: str | None = None,
    timeout: float = 25.0,
) -> dict:
    """在当前用户下把 exe 启动到独立隐藏桌面，返回 hidden 连接信息。"""
    if os.name != "nt":
        raise HostHiddenError("隐藏桌面仅支持 Windows")
    if not exe or not Path(exe).is_file():
        raise HostHiddenError(f"找不到要启动的程序：{exe}")
    agent = agent_source()
    if not Path(agent).is_file():
        raise HostHiddenError(f"缺少隐藏桌面代理程序：{agent}")
    safe = _safe_key(key)
    desk = desktop or f"BdAgentDesk-{safe}"
    info_dir = hidden_data_root() / safe
    info_dir.mkdir(parents=True, exist_ok=True)
    info_file = str(info_dir / "hidden-agent.json")
    for suffix in ("", ".log", ".tmp", ".out"):
        try:
            Path(info_file + suffix).unlink()
        except OSError:
            pass
    wd = str(workdir or Path(exe).resolve().parent)
    cmd = [
        agent,
        "--slot",
        safe,
        "--exe",
        str(exe),
        "--workdir",
        wd,
        "--info",
        info_file,
        "--desktop",
        desk,
    ]
    if app_args:
        cmd.extend(["--app-args", json.dumps([str(x) for x in app_args], ensure_ascii=False)])
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(Path(agent).resolve().parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError as exc:
        raise HostHiddenError(f"无法启动隐藏桌面代理：{exc}") from exc
    deadline = time.time() + max(1.0, float(timeout))
    info: dict | None = None
    while time.time() < deadline:
        if Path(info_file).is_file():
            try:
                raw = Path(info_file).read_text(encoding="utf-8")
                parsed = json.loads(raw) if raw.strip() else None
            except (OSError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                if parsed.get("error"):
                    raise HostHiddenError(str(parsed.get("error")))
                if parsed.get("port") and parsed.get("token"):
                    info = parsed
                    break
        rc = proc.poll()
        if rc is not None:
            # 再给落盘留一点时间，避免刚好在退出前写完
            if Path(info_file).is_file():
                try:
                    parsed = json.loads(Path(info_file).read_text(encoding="utf-8"))
                    if isinstance(parsed, dict) and parsed.get("port") and parsed.get("token"):
                        info = parsed
                        break
                except Exception:  # noqa: BLE001
                    pass
            detail = _tail(_log_path_for(info_file))
            raise HostHiddenError(f"隐藏桌面代理提前退出（退出码 {rc}）{('：' + detail) if detail else ''}")
        time.sleep(0.08)
    if info is None:
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        detail = _tail(_log_path_for(info_file))
        raise HostHiddenError(f"启动隐藏桌面代理超时{('：' + detail) if detail else ''}")
    try:
        port = int(info.get("port") or 0)
        app_pid = int(info.get("app_pid") or 0)
        agent_pid = int(info.get("agent_pid") or 0)
    except (TypeError, ValueError) as exc:
        raise HostHiddenError("隐藏桌面代理返回的连接信息无效") from exc
    if port <= 0 or not info.get("token"):
        raise HostHiddenError("隐藏桌面代理没有返回有效端口")
    return {
        "desktop": str(info.get("desktop") or desk),
        "port": port,
        "token": str(info["token"]),
        "agentPid": agent_pid,
        "appPid": app_pid,
        "infoFile": info_file,
        "exe": str(info.get("exe") or exe),
        "workDir": str(info.get("workdir") or wd),
        "host": True,
    }


def stop(hidden: dict | None, *, kill_app: bool = True, timeout: float = 4.0) -> None:
    """停止隐藏桌面代理，并按需结束它启动的应用实例。"""
    if not isinstance(hidden, dict):
        return
    ep = hidden_desktop.slot_endpoint({"hidden": hidden})
    if ep:
        try:
            hidden_desktop.call(ep, "shutdown", timeout=2.0)
        except hidden_desktop.HiddenDesktopError:
            pass
    pids = {int(hidden.get("appPid") or 0), int(hidden.get("windowPid") or 0)}
    if kill_app:
        for pid in pids:
            if pid <= 0 or not _process_alive(pid):
                continue
            deadline = time.time() + max(0.2, timeout)
            while time.time() < deadline and _process_alive(pid):
                time.sleep(0.1)
            if _process_alive(pid):
                terminate_pid_tree(pid)
    agent_pid = int(hidden.get("agentPid") or 0)
    if agent_pid > 0:
        deadline = time.time() + 1.0
        while time.time() < deadline and _process_alive(agent_pid):
            time.sleep(0.08)
        if _process_alive(agent_pid):
            terminate_pid_tree(agent_pid)


# ---------------------------------------------------------------------- Win32 进程/窗口辅助

def process_exe(pid: int) -> str:
    """按 PID 查询进程可执行文件完整路径；失败返回空串。"""
    if pid <= 0 or os.name != "nt":
        return ""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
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
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(2048)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return ""


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return False


def terminate_pid(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
        if not handle:
            return False
        try:
            return bool(kernel32.TerminateProcess(handle, 1))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return False


def terminate_pid_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(int(pid)), "/T", "/F"],
                capture_output=True,
                timeout=10,
                creationflags=_CREATE_NO_WINDOW,
            )
            return
        except Exception:  # noqa: BLE001
            pass
    terminate_pid(pid)


def post_close(hwnd: int) -> None:
    if hwnd <= 0 or os.name != "nt":
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.PostMessageW(wintypes.HWND(int(hwnd)), 0x0010, 0, 0)  # WM_CLOSE
    except Exception:  # noqa: BLE001
        pass


def _has_visible_window(pid: int) -> bool:
    try:
        from core import winwindows

        return any(int(w.get("pid") or 0) == int(pid) for w in winwindows.list_windows(limit=500))
    except Exception:  # noqa: BLE001
        return False


def _has_hwnd_visible(hwnd: int) -> bool:
    if hwnd <= 0 or os.name != "nt":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        return bool(user32.IsWindow(int(hwnd))) and bool(user32.IsWindowVisible(int(hwnd)))
    except Exception:  # noqa: BLE001
        return False


def _window_class(hwnd: int) -> str:
    if hwnd <= 0 or os.name != "nt":
        return ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        buf = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(int(hwnd), buf, 256) > 0:
            return buf.value
    except Exception:  # noqa: BLE001
        pass
    return ""


def _visible_window_for_pid(pid: int, want_class: str = "") -> int:
    try:
        from core import winwindows

        for w in winwindows.list_windows(limit=500):
            if int(w.get("pid") or 0) != int(pid):
                continue
            h = int(w.get("hwnd") or 0)
            if h <= 0:
                continue
            if want_class and _window_class(h) != want_class:
                continue
            return h
    except Exception:  # noqa: BLE001
        pass
    return 0


def close_visible_target(hwnd: int, pid: int, timeout: float = 4.0) -> bool:
    """关闭主桌面旧窗口：先温和 WM_CLOSE；若出现未保存提示/拒绝退出则不强杀。

    返回 True 表示旧进程已退出；False 表示原窗口未关闭（可能弹出了保存确认），
    调用方应中止迁移，避免丢失用户未保存的内容。
    """
    if pid <= 0:
        return True
    pid = int(pid)
    # 某些单实例软件收到激活后会销毁并重建主窗口（旧 hwnd 失效）；改为定位当前可见主窗口
    target = int(hwnd or 0)
    orig_class = _window_class(target) if target else ""
    current = _visible_window_for_pid(pid, orig_class)
    if current:
        target = current
    sent: set[int] = set()
    if target > 0:
        post_close(target)
        sent.add(target)
    deadline = time.time() + max(0.4, float(timeout))
    while time.time() < deadline:
        if not _process_alive(pid):
            return True
        # 如果原主窗口已销毁、同一窗口类又出现了新主窗口（重启/重建），补发一次关闭
        newer = _visible_window_for_pid(pid, orig_class)
        if newer and newer not in sent:
            if target <= 0 or not _has_hwnd_visible(target):
                post_close(newer)
                sent.add(newer)
                target = newer
        time.sleep(0.12)
    if not _process_alive(pid):
        return True
    if _has_visible_window(pid):
        return False
    # 窗口已不可见但进程仍在（例如缩到托盘的后台进程），可以安全结束进程树
    terminate_pid_tree(pid)
    end = time.time() + 2.0
    while time.time() < end and _process_alive(pid):
        time.sleep(0.1)
    return not _process_alive(pid)


def query_process_command_line(pid: int) -> str:
    if pid <= 0 or os.name != "nt":
        return ""
    script = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' -ErrorAction SilentlyContinue;"
        "if ($p) { [Console]::Out.Write([string]$p.CommandLine) }"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            timeout=8,
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        return ""
    data = proc.stdout or b""
    for enc in ("utf-8-sig", "utf-8", "mbcs", "gbk"):
        try:
            text = data.decode(enc).strip()
            return text
        except Exception:  # noqa: BLE001
            continue
    return data.decode("utf-8", "ignore").strip()


def split_command_line(line: str) -> list[str]:
    if not line or os.name != "nt":
        return []
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
        shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        kernel32.LocalFree.restype = wintypes.HLOCAL
        argc = ctypes.c_int(0)
        argv = shell32.CommandLineToArgvW(str(line), ctypes.byref(argc))
        if not argv:
            return []
        try:
            return [str(argv[i]) for i in range(argc.value)]
        finally:
            kernel32.LocalFree(argv)
    except Exception:  # noqa: BLE001
        return []


def app_args_for_process(pid: int, exe: str) -> list[str]:
    """读取原进程命令行并提取启动参数（去掉程序路径本身）。"""
    parts = split_command_line(query_process_command_line(pid))
    if len(parts) <= 1:
        return []
    first = parts[0]
    if exe and (
        norm_win_path(first) == norm_win_path(exe)
        or Path(first).name.lower() == Path(exe).name.lower()
        or first.lower() == Path(exe).name.lower()
    ):
        return parts[1:]
    # 命令行首项一般就是可执行文件；即使路径形式上不同也去掉首项
    return parts[1:]


def process_birth(pid: int) -> str:
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ""
        try:
            times = [ctypes.c_ulonglong() for _ in range(4)]
            if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return ""
            return str(times[0].value)
        finally:
            kernel.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return ""


def wait_hidden_window(
    hidden: dict,
    *,
    exe: str = "",
    pid: int = 0,
    timeout: float = 8.0,
) -> dict | None:
    """等待隐藏桌面里出现属于目标程序/进程的可见窗口。"""
    ep = hidden_desktop.slot_endpoint({"hidden": hidden})
    if not ep:
        return None
    app_pid = int(pid or hidden.get("appPid") or 0)
    deadline = time.time() + max(0.5, float(timeout))
    while True:
        try:
            res = hidden_desktop.call(ep, "list_windows", {"limit": 200}, timeout=3.0)
            wins = [w for w in (res.get("windows") or []) if isinstance(w, dict)]
        except hidden_desktop.HiddenDesktopError:
            wins = []
        for win in wins:
            try:
                wpid = int(win.get("pid") or 0)
            except (TypeError, ValueError):
                wpid = 0
            if app_pid and wpid == app_pid:
                return dict(win)
        if exe:
            base = Path(exe).name.lower()
            parent = str(Path(exe).resolve().parent)
            for win in wins:
                wexe = str(win.get("exe") or "")
                if not wexe:
                    continue
                if Path(wexe).name.lower() == base or path_within(wexe, parent):
                    return dict(win)
        if time.time() >= deadline:
            return None
        time.sleep(0.25)


def launch_visible(key: str, exe: str, *, workdir: str = "", app_args: list[str] | None = None, timeout: float = 20.0) -> dict:
    """在主桌面以当前用户正常启动程序，并等待它的可见主窗口出现。

    返回 {pid, hwnd, title, exe, birth}；超时/无窗口会结束本次启动的进程并抛错。
    """
    if not exe or not Path(exe).is_file():
        raise HostHiddenError(f"找不到窗口对应的程序：{exe or '未知'}")
    from core import winwindows

    args = [str(a) for a in (app_args or [])]
    wd = workdir or str(Path(exe).resolve().parent)
    base = Path(exe).name.lower()
    parent = str(Path(exe).resolve().parent)
    before = set()
    try:
        for w in winwindows.list_windows(limit=500):
            wexe = str(w.get("exe") or "")
            if wexe and (Path(wexe).name.lower() == base or path_within(wexe, parent)):
                before.add(int(w.get("hwnd") or 0))
    except Exception:  # noqa: BLE001
        pass
    try:
        proc = subprocess.Popen(
            [exe, *args],
            cwd=wd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:  # noqa: BLE001
        raise HostHiddenError(f"在主桌面启动失败：{exc}") from exc
    deadline = time.time() + max(1.0, float(timeout))
    try:
        while time.time() < deadline:
            try:
                wins = winwindows.list_windows(limit=500)
            except Exception:  # noqa: BLE001
                wins = []
            for w in wins:
                h = int(w.get("hwnd") or 0)
                if not h or h in before:
                    continue
                wpid = int(w.get("pid") or 0)
                wexe = str(w.get("exe") or "")
                if wpid == int(proc.pid) or (wexe and (Path(wexe).name.lower() == base or path_within(wexe, parent))):
                    return {
                        "pid": wpid or int(proc.pid),
                        "hwnd": h,
                        "title": str(w.get("title") or ""),
                        "exe": wexe or exe,
                        "birth": process_birth(wpid or int(proc.pid)),
                    }
            time.sleep(0.25)
    except Exception:  # noqa: BLE001
        pass
    terminate_pid_tree(int(proc.pid))
    raise HostHiddenError("程序未能在主桌面创建窗口（可能启动失败或需要登录/管理员权限）")


def migrate_window(key: str, old_pid: int, old_hwnd: int, exe: str, *, timeout: float = 20.0) -> tuple[dict, dict]:
    """把主桌面上已运行的直连窗口迁入隐藏桌面：重启到隐藏桌面并关闭旧实例。

    返回 (hidden, hidden_window)。单实例软件第一次尝试可能被旧实例接管而失败，
    此时会先关闭旧实例再重试一次。
    """
    if not exe or not Path(exe).is_file():
        raise HostHiddenError(f"找不到窗口对应的程序：{exe or '未知'}")
    args = app_args_for_process(int(old_pid), exe)
    workdir = str(Path(exe).resolve().parent)
    hidden = launch(key, exe, workdir=workdir, app_args=args, timeout=25.0)
    win = wait_hidden_window(hidden, exe=exe, timeout=timeout)
    if win is not None:
        # 多实例或不在同一单实例锁下：隐藏实例已就绪，再关闭主桌面旧实例
        hidden["windowPid"] = int(win.get("pid") or 0)
        if _process_alive(int(old_pid)):
            if not close_visible_target(int(old_hwnd), int(old_pid), timeout=4.0):
                stop(hidden, kill_app=True)
                raise HostHiddenError("原窗口未关闭（可能有未保存内容或确认弹窗），已取消迁入隐藏桌面")
        return hidden, win
    # 可能被主桌面旧实例接管（单实例软件）：先停掉这次隐藏尝试，关闭旧实例后再启动
    stop(hidden, kill_app=True)
    if not close_visible_target(int(old_hwnd), int(old_pid), timeout=4.0):
        raise HostHiddenError("原窗口未关闭（可能有未保存内容或确认弹窗），已取消迁入隐藏桌面")
    deadline = time.time() + 3.0
    while time.time() < deadline and _process_alive(int(old_pid)):
        time.sleep(0.1)
    hidden = launch(key, exe, workdir=workdir, app_args=args, timeout=25.0)
    win = wait_hidden_window(hidden, exe=exe, timeout=max(timeout, 10.0))
    if win is None:
        stop(hidden, kill_app=True)
        raise HostHiddenError("程序未能在隐藏桌面创建窗口（可能拒绝后台启动、需要管理员权限或不是图形界面程序）")
    hidden["windowPid"] = int(win.get("pid") or 0)
    return hidden, win