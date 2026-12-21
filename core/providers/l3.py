"""L3 系统级隔离：VirtualBox 虚拟机模板克隆、启动、停止与删除。

不修改官方客户端；模板须由用户预先准备并安装目标软件。provider 允许注入 runner，
便于在没有 VirtualBox 的环境里对命令拼装做确定性单测。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_VM_RE = re.compile(r'^"([^"]+)"\s+\{([0-9a-fA-F-]+)\}')


class L3Error(RuntimeError):
    pass


def default_work_root() -> Path:
    return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "BuddyDock"


def find_vboxmanage() -> str | None:
    found = shutil.which("VBoxManage") or shutil.which("VBoxManage.exe")
    if found:
        return found
    candidates = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(Path(base) / "Oracle" / "VirtualBox" / "VBoxManage.exe")
    for item in candidates:
        if item.is_file():
            return str(item)
    return None


class VirtualBoxProvider:
    def __init__(
        self,
        work_root: str | os.PathLike | None = None,
        exe_path: str | None = None,
        runner=None,
    ):
        self.work_root = Path(work_root) if work_root else default_work_root()
        self._exe_override = exe_path
        self._runner = runner

    # ---------- 底层命令 ----------
    def _exe(self) -> str | None:
        return self._exe_override if self._exe_override is not None else find_vboxmanage()

    def _run(self, args: list[str], timeout: int = 180) -> tuple[int, str, str]:
        if self._runner is not None:
            return self._runner(args)
        exe = self._exe()
        if not exe or not Path(exe).is_file():
            raise L3Error("未检测到 VirtualBox（VBoxManage），请先安装 VirtualBox 7.x")
        try:
            proc = subprocess.run(
                [exe, *args],
                capture_output=True,
                timeout=timeout,
                creationflags=_CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            raise L3Error(f"VirtualBox 命令超时：{' '.join(args[:2])}") from exc
        except OSError as exc:
            raise L3Error(f"无法运行 VBoxManage：{exc}") from exc
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        return proc.returncode, out, err

    # ---------- 检测 ----------
    def detect(self) -> dict:
        if self._runner is not None:
            try:
                rc, out, err = self._run(["--version"], timeout=15)
            except L3Error as exc:
                return {"available": False, "path": self._exe_override or "VBoxManage (stub)", "version": "", "error": str(exc)}
            text = (out or "").strip()
            return {
                "available": rc == 0,
                "path": self._exe_override or "VBoxManage (stub)",
                "version": text.splitlines()[0] if rc == 0 and text else ("test" if rc == 0 else ""),
                "error": "" if rc == 0 else ((err or out).strip() or "VBoxManage 检测失败"),
            }
        exe = self._exe()
        if not exe or not Path(exe).is_file():
            return {"available": False, "path": "", "version": "", "error": "未检测到 VirtualBox（VBoxManage）"}
        try:
            rc, out, err = self._run(["--version"], timeout=15)
        except L3Error as exc:
            return {"available": False, "path": exe, "version": "", "error": str(exc)}
        if rc != 0:
            return {
                "available": False,
                "path": exe,
                "version": "",
                "error": (err or out).strip() or "VBoxManage 检测失败",
            }
        return {"available": True, "path": exe, "version": out.strip().splitlines()[0] if out.strip() else "未知版本", "error": ""}

    def list_vms(self) -> list[str]:
        rc, out, err = self._run(["list", "vms"], timeout=30)
        if rc != 0:
            raise L3Error((err or out).strip() or "读取虚拟机列表失败")
        names = []
        for line in out.splitlines():
            match = _VM_RE.match(line.strip())
            if match:
                names.append(match.group(1))
        return names

    # ---------- 生命周期 ----------
    def prepare(self, slot: dict, template: str) -> dict:
        l3 = slot["l3"]
        basefolder = str(self.work_root / "slots" / slot["id"] / "vm")
        Path(basefolder).mkdir(parents=True, exist_ok=True)
        vm_name = l3["vm_name"]
        rc, out, err = self._run(
            [
                "clonevm",
                template,
                "--name",
                vm_name,
                "--basefolder",
                basefolder,
                "--register",
                "--mode",
                "machine",
            ],
            timeout=300,
        )
        if rc != 0:
            raise L3Error(f"克隆虚拟机模板失败：{(err or out).strip() or 'VirtualBox 返回错误'}")
        rc, out, err = self._run(
            [
                "modifyvm",
                vm_name,
                "--memory",
                str(l3.get("memory_mb", 6144)),
                "--cpus",
                str(l3.get("cpus", 2)),
                "--clipboard-mode",
                "disabled",
                "--drag-and-drop",
                "disabled",
                "--nic1",
                "nat",
            ],
            timeout=60,
        )
        if rc != 0:
            # 配置失败则回收半成品 VM，避免留下占资源的孤立克隆
            try:
                self._run(["unregistervm", vm_name, "--delete"], timeout=60)
            except L3Error:
                pass
            raise L3Error(f"配置虚拟机失败：{(err or out).strip() or 'VirtualBox 返回错误'}")
        return {"vm_name": vm_name, "vm_dir": basefolder, "template": template, "pid": None}

    def launch(self, slot: dict, headless: bool = False) -> dict:
        vm_name = slot["l3"]["vm_name"]
        rc, out, err = self._run(["startvm", vm_name, "--type", "headless" if headless else "gui"], timeout=60)
        if rc != 0:
            raise L3Error(f"启动虚拟机失败：{(err or out).strip() or 'VirtualBox 返回错误'}")
        return {"pid": None, "result": out.strip(), "headless": bool(headless)}

    def machine_state(self, vm_name: str) -> str:
        rc, out, err = self._run(["showvminfo", vm_name, "--machinereadable"], timeout=10)
        match = re.search(r'^VMState="([^"]+)"', out, re.MULTILINE)
        if rc or not match:
            raise L3Error(f"无法确认虚拟机状态：{err.strip() or vm_name}")
        return match.group(1)

    def stop(self, slot: dict) -> dict:
        vm_name = slot["l3"]["vm_name"]
        if self.machine_state(vm_name) == "poweroff":
            return {"ok": True}
        rc, out, err = self._run(["controlvm", vm_name, "acpipowerbutton"], timeout=60)
        if rc != 0 and self.machine_state(vm_name) != "poweroff":
            raise L3Error(f"停止虚拟机失败：{(err or out).strip() or 'VirtualBox 返回错误'}")
        deadline = time.monotonic() + 45
        while True:
            state = self.machine_state(vm_name)
            if state == "poweroff":
                return {"ok": True}
            if state not in ("running", "stopping", "paused") or time.monotonic() >= deadline:
                raise L3Error(f"未确认正常关机（{state}），请在虚拟机内关机后重试。未强制断电。")
            time.sleep(1)

    def remove(self, slot: dict) -> dict:
        vm_name = slot["l3"]["vm_name"]
        try:
            self._run(["controlvm", vm_name, "poweroff"], timeout=30)
        except L3Error:
            pass
        rc, out, err = self._run(["unregistervm", vm_name, "--delete"], timeout=120)
        if rc != 0:
            text = (err or out).strip()
            if "could not find" not in text.lower() and "not find" not in text.lower():
                raise L3Error(f"删除虚拟机失败：{text or 'VirtualBox 返回错误'}")
        return {"ok": True}
