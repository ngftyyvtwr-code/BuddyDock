"""Windows 本机能力：管理员检测、快捷方式解析、提权脚本调用。"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import platform
import subprocess
import tempfile
import time
from pathlib import Path

from .models import APP_NAME, APP_VERSION


class WinOpsError(RuntimeError):
    pass


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def resolve_shortcut(lnk_path: str | os.PathLike) -> str:
    """用 WScript.Shell 读取 .lnk 目标；结果写临时文件避免控制台编码问题。"""
    lnk = Path(lnk_path)
    if lnk.suffix.lower() != ".lnk":
        return str(lnk)
    with tempfile.TemporaryDirectory(prefix="buddydock-lnk-") as td:
        out = Path(td) / "target.txt"
        env = os.environ.copy()
        env["BD_LNK"] = str(lnk)
        env["BD_OUT"] = str(out)
        command = (
            "$ErrorActionPreference='Stop';"
            "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:BD_LNK);"
            "[IO.File]::WriteAllText($env:BD_OUT, $s.TargetPath, (New-Object Text.UTF8Encoding($false)))"
        )
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command],
                capture_output=True,
                env=env,
                timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:  # noqa: BLE001
            raise WinOpsError(f"无法解析快捷方式：{exc}") from exc
        if proc.returncode != 0 or not out.exists():
            detail = proc.stderr.decode("utf-8", "ignore").strip() or "目标为空"
            raise WinOpsError(f"无法解析快捷方式：{detail}")
        target = out.read_text(encoding="utf-8").strip()
        if not target:
            raise WinOpsError("快捷方式没有指向可执行文件")
        return target


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _decode_console(data: bytes) -> str:
    """解码 Windows 控制台输出（可能是 UTF-8 或本地代码页）。"""
    for enc in ("utf-8", "mbcs", "gbk"):
        try:
            return data.decode(enc).strip()
        except Exception:  # noqa: BLE001
            continue
    return data.decode("utf-8", "ignore").strip()


def run_elevated_powershell(script_path: str | os.PathLike, payload: dict, timeout: int = 900) -> dict:
    """运行需要管理员权限的 win/*.ps1：非管理员时触发一次 UAC，结果经 JSON 文件回传。"""
    script = Path(script_path).resolve()
    if not script.exists():
        raise WinOpsError(f"缺少提权脚本：{script}")
    with tempfile.TemporaryDirectory(prefix="buddydock-elev-") as td:
        payload_file = Path(td) / "payload.json"
        result_file = Path(td) / "result.json"
        payload_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        # 预创建空结果文件：提权进程覆写已有文件时会保留当前用户的 DACL，
        # 避免高完整性进程新建的文件导致非提权端读取时被拒绝（或被杀软短暂占用）。
        result_file.write_text("", encoding="utf-8")
        inner = (
            f"& {_ps_quote(str(script))} -PayloadFile {_ps_quote(str(payload_file))} "
            f"-ResultFile {_ps_quote(str(result_file))}; exit $LASTEXITCODE"
        )
        encoded = base64.b64encode(inner.encode("utf-16-le")).decode("ascii")
        if is_admin():
            try:
                proc = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
                    capture_output=True,
                    timeout=timeout,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired as exc:
                raise WinOpsError("管理员操作超时，未取得结果") from exc
        else:
            outer = (
                "$ErrorActionPreference='Stop';"
                "try {"
                f"$p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList "
                f"@('-NoProfile','-ExecutionPolicy','Bypass','-WindowStyle','Hidden','-EncodedCommand','{encoded}') "
                "-PassThru; $p.WaitForExit(); exit $p.ExitCode"
                "} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1223 }"
            )
            try:
                proc = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", outer],
                    capture_output=True,
                    timeout=timeout,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired as exc:
                raise WinOpsError("管理员操作超时，未取得结果") from exc
            if proc.returncode == 1223:
                detail = _decode_console(proc.stderr)
                lowered = detail.lower()
                if not detail or "取消" in detail or "cancel" in lowered:
                    raise WinOpsError("管理员授权已取消，未执行本机隔离操作")
                raise WinOpsError(f"无法请求管理员授权：{detail}")
        if not result_file.exists():
            err = _decode_console(proc.stderr)
            raise WinOpsError(f"管理员操作未返回结果（退出码 {proc.returncode}）{('：' + err) if err else ''}")
        raw = ""
        last_error: Exception | None = None
        for _ in range(12):
            try:
                raw = result_file.read_text(encoding="utf-8-sig")
                if raw.strip():
                    break
                last_error = ValueError("结果文件为空")
            except PermissionError as exc:
                last_error = exc
            time.sleep(0.25)
        if not raw.strip():
            detail = f"管理员操作结果读取失败：{last_error}" if last_error else "管理员操作结果为空"
            raise WinOpsError(detail)
        try:
            result = json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            raise WinOpsError(f"管理员操作结果无法解析：{exc}") from exc
        if not isinstance(result, dict) or not result.get("ok"):
            raise WinOpsError(str((result or {}).get("error") or "管理员操作失败"))
        return result


def platform_summary() -> str:
    """返回友好的系统描述，例如 Windows 11 家庭版。"""
    try:
        rel = platform.release()
        ver = platform.version()
        if platform.system() == "Windows":
            build = int(ver.split(".")[-1])
            name = "Windows 11" if build >= 22000 else "Windows 10"
            edition = ""
            try:
                import winreg

                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
                ) as key:
                    edition = str(winreg.QueryValueEx(key, "EditionID")[0])
                    display = str(winreg.QueryValueEx(key, "DisplayVersion")[0])
                mapping = {
                    "Core": "家庭版",
                    "CoreSingleLanguage": "家庭版",
                    "Professional": "专业版",
                    "Enterprise": "企业版",
                    "Education": "教育版",
                }
                edition_cn = mapping.get(edition, edition)
                return f"{name} {edition_cn}".strip() + (f" · {display}" if display else "")
            except Exception:  # noqa: BLE001
                return f"{name}（{rel} {ver}）"
        return f"{platform.system()} {rel}"
    except Exception:  # noqa: BLE001
        return "Windows"


def app_info() -> dict:
    return {
        "name": APP_NAME,
        "version": APP_VERSION,
        "admin": is_admin(),
        "os": platform_summary(),
    }
