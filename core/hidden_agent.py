"""L2 槽位隐藏桌面代理（实验）：在独立 Win32 桌面上启动应用并提供 UI 操作服务。

工作方式：
  1. 由 l2.ps1 以隔离用户身份在普通桌面启动本程序（父进程模式）；
  2. 创建/打开隐藏桌面（默认 BdAgentDesk-<slot_id>），再以 lpDesktop 指向该桌面
     重新启动自己（--worker），父进程立即退出；
  3. worker 在该隐藏桌面上启动目标应用，窗口不会出现在用户桌面也不抢前台；
  4. worker 监听 127.0.0.1 随机端口 + 随机 Token，提供 resolve / snapshot / act /
     list_windows 等操作，BuddyDock 主进程通过 core.hidden_desktop 调用。

注意：隐藏桌面不是活动输入桌面，真实键鼠注入（SendInput/拖拽）不可用；
invoke / set_value 等 UIA 控件模式与 PrintWindow 离屏截图可用。
"""

from __future__ import annotations

import argparse
import ctypes
import hmac
import json
import os
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

DESKTOP_ALL_ACCESS = 0x000F01FF
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
MAX_REQUEST_BYTES = 8 * 1024 * 1024


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _log(info_file: str, message: str) -> None:
    try:
        path = str(info_file) + ".log" if info_file else ""
        if not path:
            return
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"[{_now()}] {message}\n")
    except Exception:  # noqa: BLE001
        pass


def _uiops():
    from . import uiops

    return uiops


# ---------------------------------------------------------------------- Win32 隐藏桌面

def _win32_kernel():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    return kernel32


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


def _create_or_open_desktop(name: str) -> int:
    if os.name != "nt":
        raise RuntimeError("隐藏桌面仅支持 Windows")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.OpenDesktopW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenDesktopW.restype = wintypes.HANDLE
    handle = user32.CreateDesktopW(name, None, None, 0, DESKTOP_ALL_ACCESS, None)
    if not handle:
        handle = user32.OpenDesktopW(name, 0, False, DESKTOP_ALL_ACCESS)
    if not handle:
        raise RuntimeError(f"无法创建隐藏桌面 {name}（错误码 {ctypes.get_last_error()}）")
    return int(handle)


def _close_desktop(handle: int) -> None:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.restype = wintypes.BOOL
        user32.CloseDesktop(wintypes.HANDLE(handle))
    except Exception:  # noqa: BLE001
        pass


def _quote(value: str) -> str:
    return '"' + str(value).replace('"', '\\"') + '"'


def _worker_command_line(args: argparse.Namespace) -> str:
    if getattr(sys, "frozen", False):
        prefix = _quote(sys.executable)
    else:
        entry = Path(__file__).resolve().parent.parent / "hidden_agent.py"
        prefix = f"{_quote(sys.executable)} {_quote(str(entry))}"
    parts = [
        prefix,
        "--worker",
        "--slot",
        _quote(args.slot),
        "--exe",
        _quote(args.exe),
        "--workdir",
        _quote(args.workdir or ""),
        "--info",
        _quote(args.info),
        "--desktop",
        _quote(args.desktop),
    ]
    app_args = getattr(args, "app_args", "") or ""
    if app_args:
        parts.extend(["--app-args", _quote(app_args)])
    return " ".join(parts)


def _clean_env_buffer() -> ctypes.Array:
    """去掉 PyInstaller 单文件引导器注入的临时解包环境变量。

    被同一个单文件 exe 重新拉起时，如果继承 _PYI_ARCHIVE_FILE，新实例会复用旧
    引导器的 _MEI 临时目录；旧引导器随父进程退出清理该目录后，worker 就会崩溃。
    """
    items = []
    for key, value in os.environ.items():
        upper = key.upper()
        if upper.startswith("_PYI_") or upper == "_MEIPASS2":
            continue
        items.append((key, value))
    text = "\0".join(f"{k}={v}" for k, v in items) + "\0\0"
    return ctypes.create_unicode_buffer(text)


def spawn_worker_on_desktop(args: argparse.Namespace) -> int:
    """父进程：创建隐藏桌面并以该桌面重新启动 worker（同一用户）。"""
    desktop = str(args.desktop or "").strip()
    if not desktop:
        desktop = f"BdAgentDesk-{args.slot}"
    handle = _create_or_open_desktop(desktop)
    kernel32 = _win32_kernel()
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.BOOL,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(si)
    si.lpDesktop = desktop
    pi = _PROCESS_INFORMATION()
    comspec = os.environ.get("ComSpec") or r"C:\Windows\System32\cmd.exe"
    inner = _worker_command_line(args)
    cmdline = inner
    _log(
        args.info,
        f"父进程环境：user={os.environ.get('USERNAME')} temp={os.environ.get('TEMP')} exe={sys.executable} cwd={args.workdir} cmd={cmdline}",
    )
    buf = ctypes.create_unicode_buffer(cmdline)
    env_buf = _clean_env_buffer()
    app_name = sys.executable
    cwd = str(args.workdir) if args.workdir and Path(args.workdir).is_dir() else str(Path(sys.executable).resolve().parent)
    ok = kernel32.CreateProcessW(
        app_name,
        buf,
        None,
        None,
        False,
        CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT,
        ctypes.cast(env_buf, ctypes.c_void_p),
        cwd,
        ctypes.byref(si),
        ctypes.byref(pi),
    )
    err = ctypes.get_last_error()
    if not ok:
        _close_desktop(handle)
        _log(args.info, f"父进程拉起隐藏桌面 worker 失败：错误码 {err}；命令：{cmdline}")
        return 2
    _log(args.info, f"已在隐藏桌面 {desktop} 拉起 worker pid={pi.dwProcessId}")
    # 父进程保持存活并持有桌面句柄直到 worker 退出：桌面对象在最后一个句柄关闭时销毁，
    # 而 worker 的引导启动需要时间，提前关闭会让 worker 落到已销毁的桌面而静默退出。
    try:
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.WaitForSingleObject(pi.hProcess, 0xFFFFFFFF)
    except Exception:  # noqa: BLE001
        pass
    _close_desktop(handle)
    for handle_field in (pi.hProcess, pi.hThread):
        if handle_field:
            kernel32.CloseHandle(handle_field)
    return 0


# ---------------------------------------------------------------------- 协议分发

class _AgentError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def dispatch_request(req, token: str, meta: dict) -> dict:
    """处理单个 JSON 请求，返回 JSON 可序列化的响应字典。"""
    try:
        if not isinstance(req, dict):
            raise _AgentError("invalid_request", "请求必须是 JSON 对象", 400)
        given = str(req.get("token") or "")
        if not token or not hmac.compare_digest(given, str(token)):
            raise _AgentError("unauthorized", "隐藏桌面代理令牌无效", 403)
        op = str(req.get("op") or "").strip()
        args = req.get("args") if isinstance(req.get("args"), dict) else {}
        if op == "ping":
            info = {k: v for k, v in (meta or {}).items() if k != "token"}
            return {"ok": True, "result": info}
        if op == "list_windows":
            from . import winwindows

            kw = str(args.get("keyword") or "")
            try:
                limit = int(args.get("limit") or 80)
            except (TypeError, ValueError):
                limit = 80
            windows = winwindows.list_windows(kw, limit=limit)
            return {"ok": True, "result": {"count": len(windows), "windows": windows}}
        if op == "resolve":
            params = {k: args[k] for k in ("hwnd", "pid", "keyword", "slot_root") if args.get(k) not in (None, "")}
            info = _uiops().resolve_target(**params)
            return {"ok": True, "result": info}
        if op == "snapshot":
            payload = {k: v for k, v in args.items() if v is not None}
            result = _uiops().snapshot(**payload)
            return {"ok": True, "result": result}
        if op == "act":
            payload = {k: v for k, v in args.items() if v is not None}
            result = _uiops().act(**payload)
            return {"ok": True, "result": result}
        if op == "shutdown":
            threading.Timer(0.25, lambda: os._exit(0)).start()
            return {"ok": True, "result": {"bye": True}}
        raise _AgentError("unknown_op", f"未知操作：{op}", 404)
    except _AgentError as exc:
        return {"ok": False, "error": {"code": exc.code, "message": exc.message, "status": exc.status}}
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", None)
        message = getattr(exc, "message", None)
        status = getattr(exc, "status", None)
        if code and message:
            try:
                status_i = int(status or 400)
            except (TypeError, ValueError):
                status_i = 400
            return {"ok": False, "error": {"code": str(code), "message": str(message), "status": status_i}}
        return {
            "ok": False,
            "error": {"code": "agent_error", "message": str(exc) or exc.__class__.__name__, "status": 500},
        }


class _AgentRequestHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(60.0)
            chunks = []
            total = 0
            while True:
                data = self.request.recv(65536)
                if not data:
                    break
                chunks.append(data)
                total += len(data)
                if total > MAX_REQUEST_BYTES:
                    raise _AgentError("invalid_request", "请求过大", 413)
                if b"\n" in data:
                    break
            raw = b"".join(chunks).split(b"\n", 1)[0].strip()
            if not raw:
                return
            try:
                req = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                req = None
            response = dispatch_request(req, getattr(self.server, "token", ""), getattr(self.server, "meta", {}))
            payload = (json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8")
            self.request.sendall(payload)
        except Exception as exc:  # noqa: BLE001
            try:
                err = {"ok": False, "error": {"code": "agent_error", "message": str(exc), "status": 500}}
                self.request.sendall((json.dumps(err, ensure_ascii=False) + "\n").encode("utf-8"))
            except Exception:  # noqa: BLE001
                pass


class HiddenAgentServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _write_info(info_file: str, data: dict) -> None:
    path = Path(info_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


_APP_JOB_HANDLE = None


class _JobBasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_void_p),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobIoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimit),
        ("IoInfo", _JobIoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _attach_kill_on_close_job(proc: subprocess.Popen) -> None:
    """把目标应用放进 KILL_ON_JOB_CLOSE 作业对象：worker 退出时连同其子进程一起结束。

    很多桌面程序是「启动器 → 子进程」结构，直接结束 Popen 的进程会留下孤儿窗口；
    作业对象关闭时由系统结束整棵进程树，避免隐藏桌面里残留后台 app。
    """
    global _APP_JOB_HANDLE
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return
        info = _JobExtendedLimit()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(job)
            return
        handle = int(getattr(proc, "_handle", 0) or 0)
        if handle and not kernel32.AssignProcessToJobObject(job, handle):
            kernel32.CloseHandle(job)
            return
        _APP_JOB_HANDLE = job
    except Exception:  # noqa: BLE001
        pass


def run_worker(args: argparse.Namespace) -> int:
    """在隐藏桌面运行的 worker：启动目标程序并开始提供 UI 代理服务。"""
    info_file = str(args.info or "")
    exe = str(args.exe or "")
    _log(
        info_file,
        f"worker 启动：pid={os.getpid()} user={os.environ.get('USERNAME')} temp={os.environ.get('TEMP')} desktop={args.desktop} exe={exe}",
    )
    app_args: list[str] = []
    raw_app_args = getattr(args, "app_args", "") or ""
    if raw_app_args:
        try:
            parsed = json.loads(raw_app_args)
            if isinstance(parsed, list):
                app_args = [str(item) for item in parsed]
        except Exception:  # noqa: BLE001
            app_args = []
    try:
        kwargs = {
            "cwd": args.workdir or None,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        proc = subprocess.Popen([exe, *app_args], **kwargs)
        _attach_kill_on_close_job(proc)
    except Exception as exc:  # noqa: BLE001
        _log(info_file, f"启动目标程序失败：{exc}")
        try:
            _write_info(info_file, {"error": f"启动目标程序失败：{exc}"})
        except Exception:  # noqa: BLE001
            pass
        return 3

    token = secrets.token_hex(16)
    meta = {
        "slot_id": str(args.slot or ""),
        "desktop": str(args.desktop or ""),
        "agent_pid": os.getpid(),
        "app_pid": int(proc.pid),
        "exe": exe,
        "workdir": str(args.workdir or ""),
        "started_at": _now(),
    }
    server = HiddenAgentServer(("127.0.0.1", 0), _AgentRequestHandler)
    server.token = token
    server.meta = meta
    port = int(server.server_address[1])
    payload = dict(meta)
    payload.update({"port": port, "token": token})
    try:
        _write_info(info_file, payload)
    except Exception as exc:  # noqa: BLE001
        _log(info_file, f"写入连接信息失败：{exc}")
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
        return 4
    _log(info_file, f"隐藏桌面代理就绪：desktop={meta['desktop']} port={port} app_pid={proc.pid}")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
    return 0


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="BuddyDockHiddenAgent")
    parser.add_argument("--slot", default="")
    parser.add_argument("--exe", default="")
    parser.add_argument("--workdir", default="")
    parser.add_argument("--info", default="")
    parser.add_argument("--desktop", default="")
    parser.add_argument("--app-args", default="")
    parser.add_argument("--worker", action="store_true")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    if args.worker:
        if not args.exe:
            return 2
        return run_worker(args)
    return spawn_worker_on_desktop(args)


if __name__ == "__main__":
    raise SystemExit(main())