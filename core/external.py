import ctypes
from ctypes import wintypes
from core import uiops

def birth(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise OSError("无法读取目标进程")
    h = wintypes.HANDLE(handle)
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not kernel.GetProcessTimes(h, *(ctypes.byref(t) for t in times)):
            raise OSError("无法核实目标进程")
        return str(times[0].value)
    finally:
        kernel.CloseHandle(h)

def valid(target):
    try:
        return (birth(target["pid"]) == target["birth"] and
                uiops.checked_window(hwnd=target["hwnd"])["pid"] == target["pid"])
    except (OSError, KeyError, uiops.UiOpsError):
        return False

def targets(state):
    return [n["window"] for n in state.get("canvas", {}).get("nodes", []) if n.get("window")]
