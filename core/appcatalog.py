"""已安装应用目录：汇总开始菜单 / 桌面快捷方式与注册表卸载信息。

画布「选择应用」不要求软件已经打开：这里把本机已安装、可以直接启动的图形程序列出来，
点击后由引擎启动并加入画布（是否迁入隐藏桌面取决于隐藏桌面模式）。
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

_CACHE: dict = {"at": 0.0, "items": []}
_LOCK = threading.Lock()
_CACHE_TTL = 120.0

_BAD_EXE_PREFIXES = (
    "unins",
    "uninstall",
    "setup",
    "install",
    "update",
    "updater",
    "upgrade",
    "crash",
    "report",
    "msiexec",
    "rundll32",
    "regsvr32",
    "cmd",
    "powershell",
    "pwsh",
    "conhost",
    "wscript",
    "cscript",
    "regedit",
    "remove",
)

_BAD_NAME_WORDS = (
    "uninstall",
    "卸载",
    "readme",
    "帮助",
    "help",
    "website",
    "官网",
    "documentation",
    "文档",
    "release notes",
    "更新日志",
    "redistributable",
    "运行库",
    "runtime",
    "shared framework",
    "asp.net",
    "software development kit",
    "windows sdk",
    "driver",
    "directx",
    "visual c++",
    "sdk",
    "safe mode",
    "安全模式",
)

_BAD_PATH_PARTS = (
    "\\package cache\\",
    "\\installshield installation information\\",
    "\\$recycle.bin\\",
    "\\windows kits\\",
)


def _norm(path: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(str(path)))
    except Exception:  # noqa: BLE001
        return str(path or "").casefold()


def _self_exes() -> set[str]:
    out: set[str] = set()
    try:
        out.add(_norm(sys.executable))
    except Exception:  # noqa: BLE001
        pass
    try:
        root = Path(__file__).resolve().parent.parent
        for name in ("BuddyDock.exe", "BuddyDockBridge.exe", "BdHiddenAgent.exe", "hidden_agent.exe"):
            out.add(_norm(str(root / name)))
            out.add(_norm(str(root / "win" / name)))
    except Exception:  # noqa: BLE001
        pass
    return out


def _accept_exe(exe: str, name: str, bad_self: set[str]) -> bool:
    exe = str(exe or "").strip().strip('"')
    if not exe or not exe.lower().endswith(".exe"):
        return False
    try:
        p = Path(exe)
        if not p.is_file():
            return False
    except OSError:
        return False
    norm = _norm(str(p))
    if norm in bad_self:
        return False
    base = p.name.lower()
    if "buddydock" in base or base in ("bdhiddenagent.exe", "hidden_agent.exe"):
        return False
    if any(base.startswith(prefix) for prefix in _BAD_EXE_PREFIXES):
        return False
    if "installer" in base or base.endswith("setup.exe") or "uninstall" in base:
        return False
    low = norm
    if "\\windows\\system32\\" in low or "\\windows\\syswow64\\" in low or "\\windowsapps\\" in low:
        return False
    if any(part in low for part in _BAD_PATH_PARTS):
        return False
    label = str(name or "").casefold()
    if any(word in label for word in _BAD_NAME_WORDS):
        return False
    return True


def _start_menu_roots() -> list[Path]:
    roots: list[Path] = []
    appdata = os.environ.get("APPDATA", "")
    programdata = os.environ.get("ProgramData", "")
    profile = os.environ.get("USERPROFILE", "")
    candidates = [
        Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" if appdata else None,
        Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" if programdata else None,
        Path(profile) / "Desktop" if profile else None,
    ]
    for c in candidates:
        if c is not None and c.is_dir():
            roots.append(c)
    return roots


def _shortcut_targets(paths: list[Path]) -> list[tuple[str, str]]:
    """用 WScript.Shell 解析 .lnk 指向的目标路径；COM 不可用时返回空列表。"""
    if not paths:
        return []
    comtypes = None
    shell = None
    out: list[tuple[str, str]] = []
    try:
        import comtypes
        import comtypes.client
        from comtypes.client import dynamic as com_dynamic

        comtypes.CoInitialize()
        shell = com_dynamic.Dispatch(comtypes.client.CreateObject("WScript.Shell"))
        for lnk in paths:
            try:
                sc = com_dynamic.Dispatch(shell.CreateShortcut(str(lnk)))
                target = str(sc.TargetPath or "").strip().strip('"')
                if target:
                    out.append((lnk.stem, os.path.expandvars(target)))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        return out
    finally:
        try:
            if comtypes is not None:
                comtypes.CoUninitialize()
        except Exception:  # noqa: BLE001
            pass
        del shell
    return out


def _registry_apps() -> list[tuple[str, str]]:
    if os.name != "nt":
        return []
    try:
        import winreg
    except ImportError:
        return []
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]

    def _value(key, field):
        try:
            val, _kind = winreg.QueryValueEx(key, field)
            return val
        except OSError:
            return None

    out: list[tuple[str, str]] = []
    for hive, sub in roots:
        try:
            root = winreg.OpenKey(hive, sub)
        except OSError:
            continue
        with root:
            index = 0
            while True:
                try:
                    key_name = winreg.EnumKey(root, index)
                except OSError:
                    break
                index += 1
                try:
                    child = winreg.OpenKey(root, key_name)
                except OSError:
                    continue
                with child:
                    try:
                        if _value(child, "SystemComponent") == 1:
                            continue
                        if _value(child, "ParentKeyName"):
                            continue
                        if str(_value(child, "ReleaseType") or "") in ("Security Update", "Update", "Hotfix"):
                            continue
                        display = str(_value(child, "DisplayName") or "").strip()
                        if not display:
                            continue
                        exe = ""
                        icon = str(_value(child, "DisplayIcon") or "").strip()
                        if icon:
                            head = icon.split(",")[0].strip().strip('"')
                            if head.lower().endswith(".exe"):
                                exe = os.path.expandvars(head)
                        if not exe:
                            loc = str(_value(child, "InstallLocation") or "").strip().strip('"')
                            if loc and Path(loc).is_dir():
                                try:
                                    cands = [
                                        p
                                        for p in Path(loc).glob("*.exe")
                                        if not any(p.name.lower().startswith(x) for x in _BAD_EXE_PREFIXES)
                                    ]
                                except OSError:
                                    cands = []
                                if len(cands) == 1:
                                    exe = str(cands[0])
                        if exe:
                            out.append((display, exe))
                    except Exception:  # noqa: BLE001
                        continue
    return out


def _collect() -> list[dict]:
    bad_self = _self_exes()
    seen: set[str] = set()
    items: list[dict] = []

    def add(name: str, exe: str, source: str) -> None:
        name = str(name or "").strip() or Path(exe).stem
        if not _accept_exe(exe, name, bad_self):
            return
        key = _norm(exe)
        if key in seen:
            return
        seen.add(key)
        items.append({"name": name, "exe": os.path.abspath(str(exe).strip().strip('"')), "source": source})

    lnk_paths: list[Path] = []
    for root_dir in _start_menu_roots():
        try:
            for p in root_dir.rglob("*.lnk"):
                lnk_paths.append(p)
        except OSError:
            continue
    # 快捷方式优先：名称通常更适合展示
    for name, exe in _shortcut_targets(lnk_paths):
        add(name, exe, "shortcut")
    for name, exe in _registry_apps():
        add(name, exe, "registry")
    items.sort(key=lambda a: (a["name"].casefold(), a["exe"].casefold()))
    return items


def installed_apps(refresh: bool = False) -> list[dict]:
    """返回已安装且可直接启动的应用列表（带 120 秒缓存）。"""
    now = time.time()
    with _LOCK:
        if not refresh and _CACHE["items"] and now - float(_CACHE["at"]) < _CACHE_TTL:
            return [dict(a) for a in _CACHE["items"]]
        try:
            items = _collect()
        except Exception:  # noqa: BLE001
            items = []
        if items or not _CACHE["items"]:
            _CACHE["items"] = items
            _CACHE["at"] = now
        return [dict(a) for a in _CACHE["items"]]


def list_installed_apps(keyword: str = "", *, refresh: bool = False, limit: int = 500) -> list[dict]:
    items = installed_apps(refresh=refresh)
    kw = str(keyword or "").strip().casefold()
    if kw:
        items = [a for a in items if kw in a["name"].casefold() or kw in a["exe"].casefold()]
    if limit and limit > 0:
        items = items[: int(limit)]
    return items