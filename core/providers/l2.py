"""L2 应用级隔离：调用提权 PowerShell 脚本完成建用户、复制副本、启动、停止、清理与登录态归档。"""

from __future__ import annotations

import os
from pathlib import Path

from ..apps import login_sources
from ..paths import resource_path
from ..winops import run_elevated_powershell

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 隔离槽位默认共享给客户端使用的宿主用户文件夹（位于宿主用户目录下）
DEFAULT_HOST_FOLDERS = ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music")


class L2Error(RuntimeError):
    pass


class L2Provider:
    def __init__(self, script_path: str | os.PathLike | None = None, work_root: str | os.PathLike | None = None):
        self.script = Path(script_path) if script_path else resource_path("win", "l2.ps1")
        root = work_root or os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "BuddyDock")
        self.work_root = Path(root)

    def _host_access_payload(self, slot=None) -> dict:
        """宿主用户目录与要授权给隔离用户的本机文件夹（可用 BUDDYDOCK_HOST_FOLDERS 追加）。"""
        if slot and not slot["l2"].get("share_host_folders", True):
            return {"hostProfile": "", "hostFolders": []}
        profile = os.environ.get("USERPROFILE") or str(Path.home())
        folders = list(DEFAULT_HOST_FOLDERS)
        extra = os.environ.get("BUDDYDOCK_HOST_FOLDERS") or ""
        for part in extra.split(";"):
            item = part.strip()
            if item and item not in folders:
                folders.append(item)
        return {"hostProfile": profile, "hostFolders": folders}

    def _login_payload(self, slot: dict) -> dict:
        app_id = slot.get("app_id") or (slot.get("source") or {}).get("app_id") or ""
        login_dir = (slot.get("login") or {}).get("dir") or str(self.work_root / "slots" / slot["id"] / "login")
        return {
            "appId": app_id,
            "loginDir": login_dir,
            "loginSources": login_sources(app_id),
        }

    def probe(self) -> dict:
        """提权探针：确认安装版能找到并成功执行提权脚本（会弹出一次 UAC）。"""
        payload = {"action": "probe", "userId": "probe", "userName": "BD_PROBE"}
        return run_elevated_powershell(self.script, payload)

    def provision(self, slot: dict, source: dict) -> dict:
        l2 = slot["l2"]
        payload = {
            "action": "provision",
            "slotId": slot["id"],
            "userName": l2["user"],
            "sourceRoot": source["root"],
            "exeRel": source["exe"],
            "slotRoot": str(self.work_root / "slots" / slot["id"]),
            "appDir": l2["install_dir"],
            "secretFile": l2["secret_file"],
            **self._login_payload(slot),
            **self._host_access_payload(slot),
        }
        return run_elevated_powershell(self.script, payload)

    def _hidden_agent_source(self) -> str:
        """隐藏桌面代理程序位置：安装态在安装目录内；源码态回退到构建产物目录。"""
        import sys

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

    def launch(self, slot: dict, hidden_desktop: bool = False, force_restart: bool = False) -> dict:
        l2 = slot["l2"]
        payload = {
            "action": "launch",
            "userId": slot.get("id", ""),
            "userName": l2["user"],
            "exePath": str(Path(l2["install_dir"]) / slot["source"]["exe"]),
            "workDir": l2["install_dir"],
            "secretFile": l2["secret_file"],
            **self._login_payload(slot),
            **self._host_access_payload(slot),
        }
        if hidden_desktop:
            payload.update(
                {
                    "hiddenDesktop": True,
                    "slotId": slot.get("id", ""),
                    "slotRoot": str(self.work_root / "slots" / slot["id"]),
                    "agentDir": str(self.work_root / "agents"),
                    "agentSource": self._hidden_agent_source(),
                    "agentInfoFile": str(self.work_root / "slots" / slot["id"] / "hidden-agent.json"),
                }
            )
        if force_restart:
            payload["forceRestart"] = True
        return run_elevated_powershell(self.script, payload)

    def relaunch_hidden(self, slot: dict) -> dict:
        """一次提权调用内完成停止旧进程 + 隐藏桌面启动，避免两次 UAC。"""
        return self.launch(slot, hidden_desktop=True, force_restart=True)

    def stop(self, slot: dict) -> dict:
        payload = {
            "action": "stop",
            "userId": slot.get("id", ""),
            "userName": slot["l2"]["user"],
            "pid": slot.get("pid"),
            **self._login_payload(slot),
        }
        return run_elevated_powershell(self.script, payload)

    def link_host_folders(self, user_names: list[str]) -> dict:
        """为已存在的隔离用户建立宿主六类目录映射（提权，可在槽位运行中直接生效）。"""
        users = [str(u).strip() for u in user_names if str(u).strip()]
        payload = {
            "action": "link",
            "userId": "link",
            "userName": users[0] if users else "",
            "userNames": users,
            **self._host_access_payload(),
        }
        return run_elevated_powershell(self.script, payload)

    def remove(self, slot: dict, purge_profile: bool = True) -> dict:
        l2 = slot["l2"]
        payload = {
            "action": "remove",
            "userId": slot.get("id", ""),
            "userName": l2["user"],
            "slotRoot": str(self.work_root / "slots" / slot["id"]),
            "secretFile": l2["secret_file"],
            "purgeProfile": bool(purge_profile),
            **self._login_payload(slot),
        }
        return run_elevated_powershell(self.script, payload)
