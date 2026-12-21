"""拖入来源识别：安装目录、主程序、桌面快捷方式。绝不自动执行拖入的程序。"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

from .apps import APP_CODEX, APP_GENERIC, detect_app_id, display_name
from .winops import WinOpsError, resolve_shortcut


class SourceError(ValueError):
    pass


_RESERVED_ROOTS = {
    "windows",
    "system32",
    "users",
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
}
_INSTALLER_RE = re.compile(r"(?i)(setup|install|uninstall|unins\d*|update|updater|redist|dxsetup)")
_BAD_EXE_RE = re.compile(
    r"(?i)(unins|uninstall|updater|^update|setup|install|crash|reporter|elevate|create|squirrel|"
    r"vc_redist|dxsetup|vcredist|dotnet|helper|service|launcher|proxy|command-runner|sandbox)"
)


def _looks_like_shortcut(name: str) -> bool:
    return name.lower().endswith(".lnk")


def _pick_exe(root: Path) -> str:
    preferred = ["WorkBuddy.exe", "WorkBuddy-app.exe"]
    for item in preferred:
        if (root / item).is_file():
            return item
    # Codex 桌面端（MSIX 包目录或复制后的副本）：ChatGPT.exe 为主程序，resources/codex.exe 为内置 CLI
    if (root / "ChatGPT.exe").is_file() and (
        (root / "resources" / "codex.exe").is_file() or "codex" in str(root).lower()
    ):
        return "ChatGPT.exe"
    for item in ("Codex.exe", "codex.exe"):
        if (root / item).is_file():
            return item
    candidates = []
    try:
        entries = list(root.iterdir())
    except OSError as exc:
        raise SourceError(f"无法读取目录：{exc}") from exc
    for entry in entries:
        if not entry.is_file() or entry.suffix.lower() != ".exe":
            continue
        if _BAD_EXE_RE.search(entry.name):
            continue
        candidates.append(entry.name)
    if not candidates:
        raise SourceError("目录中没有找到可识别的启动程序（.exe）")
    candidates.sort(key=lambda n: (len(n), n.lower()))
    return candidates[0]


def _installed_candidates(product: str) -> list[Path]:
    product = (product or "").strip()
    if not product:
        return []
    roots = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        val = os.environ.get(env_key)
        if val:
            roots.append(Path(val))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "Programs")
    out = []
    for base in roots:
        try:
            for child in base.iterdir():
                if child.is_dir() and child.name.lower() == product.lower():
                    out.append(child)
        except OSError:
            continue
    return out


def _guess_product_from_installer(filename: str) -> str:
    stem = Path(filename).stem
    for sep in ("-", "_", " "):
        stem = stem.split(sep)[0]
    for suffix in ("Setup", "Installer", "Install"):
        if stem.lower().endswith(suffix.lower()):
            stem = stem[: -len(suffix)]
    return stem.strip()


def friendly_name(root: Path, exe_name: str) -> str:
    app_id = detect_app_id(root, exe_name)
    if app_id != APP_GENERIC:
        return display_name(app_id)
    name = root.name.strip()
    return name or Path(exe_name).stem


def _normalize_root(root: Path) -> Path:
    """拖入 Codex MSIX 包根目录（含 AppxManifest.xml 与 app\\ChatGPT.exe）时，自动下钻到 app 目录。"""
    try:
        if (root / "app" / "ChatGPT.exe").is_file() and (root / "AppxManifest.xml").is_file():
            return root / "app"
    except OSError:
        pass
    return root


def inspect_source(path: str | os.PathLike, resolve_lnk=None) -> dict:
    """识别拖入路径，返回 {name, root, exe, kind, raw_path}。不修改任何文件。"""
    raw = Path(str(path).strip().strip('"'))
    if not str(raw):
        raise SourceError("拖入的路径为空")
    if not raw.exists():
        raise SourceError(f"路径不存在：{raw}")
    kind = "directory"
    root = raw
    exe_name = ""
    if raw.suffix.lower() == ".lnk":
        resolver = resolve_lnk or resolve_shortcut
        try:
            target = Path(resolver(raw))
        except WinOpsError as exc:
            raise SourceError(str(exc)) from exc
        if not target.exists():
            raise SourceError(f"快捷方式指向的程序不存在：{target}")
        if target.is_dir():
            root = _normalize_root(target)
            kind = "shortcut"
            exe_name = _pick_exe(root)
        else:
            if target.suffix.lower() != ".exe":
                raise SourceError("快捷方式没有指向 .exe 程序")
            root = target.parent
            exe_name = target.name
            kind = "shortcut"
    elif raw.is_dir():
        root = _normalize_root(raw)
        exe_name = _pick_exe(root)
        kind = "directory"
    elif raw.is_file():
        if raw.suffix.lower() != ".exe":
            raise SourceError("请拖入安装目录、主程序 .exe 或桌面快捷方式；安装包请先安装")
        if _INSTALLER_RE.search(raw.name) and not (raw.parent / "resources").exists():
            product = _guess_product_from_installer(raw.name)
            installed = _installed_candidates(product)
            if not installed:
                raise SourceError(
                    "检测到安装包而不是已安装程序。请先完成安装，或直接拖入安装目录 / 桌面快捷方式；"
                    "系统级 L3 请把软件预装在虚拟机模板里"
                )
            root = installed[0]
            exe_name = _pick_exe(root)
            kind = "installer-resolved"
        else:
            root = raw.parent
            exe_name = raw.name
            kind = "program"
    else:
        raise SourceError("不支持的拖入类型")

    try:
        root = root.resolve()
    except OSError:
        pass
    root = _normalize_root(root)
    if root.parent == root or root.name.lower() in _RESERVED_ROOTS:
        raise SourceError("不能把系统目录或磁盘根目录作为隔离来源")
    if not (root / exe_name).is_file():
        raise SourceError(f"启动程序不存在：{root / exe_name}")
    app_id = detect_app_id(root, exe_name)
    launch_kind = "cli" if exe_name.lower() == "codex.exe" else "desktop"
    return {
        "name": friendly_name(root, exe_name),
        "root": str(root),
        "exe": exe_name,
        "kind": kind,
        "raw_path": str(raw),
        "app_id": app_id,
        "launch_kind": launch_kind,
    }


def locate_codex_install() -> dict | None:
    """检测本机已安装的 Codex（优先桌面应用 MSIX，其次独立 CLI）。不修改系统。"""
    local = os.environ.get("LOCALAPPDATA", "")
    # 1) Windows Store / MSIX 桌面应用：Get-AppxPackage 查询当前用户已注册的最高版本
    install_root = ""
    try:
        with tempfile.TemporaryDirectory(prefix="buddydock-codex-") as td:
            out = Path(td) / "install.txt"
            env = os.environ.copy()
            env["BD_OUT"] = str(out)
            command = (
                "$ErrorActionPreference='Stop';"
                "$p = Get-AppxPackage -Name OpenAI.Codex -ErrorAction SilentlyContinue |"
                " Sort-Object Version -Descending | Select-Object -First 1;"
                "if ($p) { [IO.File]::WriteAllText($env:BD_OUT, [string]$p.InstallLocation, "
                "(New-Object Text.UTF8Encoding($false))) }"
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command],
                capture_output=True,
                env=env,
                timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and out.exists():
                install_root = out.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        install_root = ""
    if install_root:
        app_dir = Path(install_root) / "app"
        if (app_dir / "ChatGPT.exe").is_file():
            return {
                "name": "Codex",
                "root": str(app_dir),
                "exe": "ChatGPT.exe",
                "kind": "msix",
                "raw_path": str(app_dir),
                "app_id": APP_CODEX,
                "launch_kind": "desktop",
            }

    # 2) 独立安装的 Codex CLI
    cli_roots = []
    if local:
        cli_roots += [
            Path(local) / "Programs" / "OpenAI" / "Codex" / "bin",
            Path(local) / "Programs" / "OpenAI" / "Codex",
        ]
    for root in cli_roots:
        exe = root / "codex.exe"
        if exe.is_file():
            try:
                resolved = root.resolve()
            except OSError:
                resolved = root
            return {
                "name": "Codex",
                "root": str(resolved),
                "exe": "codex.exe",
                "kind": "cli",
                "raw_path": str(exe),
                "app_id": APP_CODEX,
                "launch_kind": "cli",
            }
    return None


def locate_workbuddy_install() -> dict | None:
    """检测本机默认安装位置的 WorkBuddy（用于一键体验/快捷入口）。"""
    candidates = []
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        val = os.environ.get(key)
        if val:
            candidates.append(Path(val) / "WorkBuddy")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Programs" / "WorkBuddy")
    for root in candidates:
        if (root / "WorkBuddy.exe").is_file() or (root / "WorkBuddy-app.exe").is_file():
            try:
                return inspect_source(root)
            except SourceError:
                continue
    return None
