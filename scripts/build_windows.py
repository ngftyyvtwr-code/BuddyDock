"""构建 BuddyDock Windows 真实软件交付物。

产物（dist/ 下）：
  BuddyDock-Setup-<ver>.exe              安装程序（Inno Setup，每用户安装，无需管理员）
  BuddyDock-Portable-<ver>-win64.zip     便携版压缩包（解压双击 BuddyDock.exe）
  BuddyDock-Portable-<ver>-win64/        便携版解压目录

步骤：PyInstaller onedir 打包 → 冻结版演示冒烟自检 → 压缩便携版 → 编译安装程序 → 汇总哈希。

用法：
  .venv\\Scripts\\python.exe scripts\\build_windows.py [--skip-smoke] [--skip-installer]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.models import APP_VERSION  # noqa: E402
from core.bridge import TOOL_NAMES  # noqa: E402

BUILD_DIR = ROOT / "build" / "pyinstaller"
DIST_DIR = ROOT / "dist"
PACKAGING = ROOT / "packaging"
SMOKE_DIR = ROOT / "artifacts" / "exe-smoke"
EXPECTED_SHOTS = [
    "01-dashboard.png",
    "02-canvas.png",
    "03-collab.png",
    "04-strategy.png",
    "05-templates.png",
    "06-logs.png",
    "07-settings.png",
    "08-wizard.png",
    "09-detail.png",
]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_bom(path: Path) -> None:
    """Inno Setup / PowerShell 5.1 读取中文脚本需要 UTF-8 BOM。"""
    data = path.read_bytes()
    if not data.startswith(b"\xef\xbb\xbf"):
        path.write_bytes(b"\xef\xbb\xbf" + data)


def _run(cmd: list[str], timeout: int | None = None) -> subprocess.CompletedProcess:
    print(">>", " ".join(str(x) for x in cmd[:8]), "..." if len(cmd) > 8 else "")
    return subprocess.run(cmd, cwd=str(ROOT), timeout=timeout)


def build_exe() -> Path:
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    proc = _run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--distpath",
            str(BUILD_DIR / "dist"),
            "--workpath",
            str(BUILD_DIR / "work"),
            str(PACKAGING / "BuddyDock.spec"),
        ],
        timeout=900,
    )
    exe = BUILD_DIR / "dist" / "BuddyDock" / "BuddyDock.exe"
    if proc.returncode != 0 or not exe.is_file():
        raise SystemExit(f"PyInstaller 构建失败（exit={proc.returncode}）")
    print(f"exe ready: {exe} ({exe.stat().st_size / 1024 / 1024:.2f} MB)")
    build_bridge_exe()
    build_hidden_agent_exe()
    return exe


def build_bridge_exe() -> Path:
    """构建 Agent 中转控制台程序并放进主程序目录，随安装版 / 便携版一起分发。"""
    bridge_build = BUILD_DIR / "bridge"
    if bridge_build.exists():
        shutil.rmtree(bridge_build)
    proc = _run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--distpath",
            str(bridge_build / "dist"),
            "--workpath",
            str(bridge_build / "work"),
            str(PACKAGING / "BuddyDockBridge.spec"),
        ],
        timeout=900,
    )
    built = bridge_build / "dist" / "BuddyDockBridge.exe"
    if proc.returncode != 0 or not built.is_file():
        raise SystemExit(f"PyInstaller 构建 Agent 中转失败（exit={proc.returncode}）")
    dest = BUILD_DIR / "dist" / "BuddyDock" / "BuddyDockBridge.exe"
    shutil.copy2(built, dest)
    print(f"bridge exe ready: {dest} ({dest.stat().st_size / 1024 / 1024:.2f} MB)")
    return dest


def build_hidden_agent_exe() -> Path:
    """构建隐藏桌面代理（目录模式）并放进主程序目录，随安装版 / 便携版一起分发。"""
    agent_build = BUILD_DIR / "hidden"
    if agent_build.exists():
        shutil.rmtree(agent_build)
    proc = _run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--distpath",
            str(agent_build / "dist"),
            "--workpath",
            str(agent_build / "work"),
            str(PACKAGING / "BuddyDockHiddenAgent.spec"),
        ],
        timeout=900,
    )
    built_dir = agent_build / "dist" / "BuddyDockHiddenAgent"
    built = built_dir / "BuddyDockHiddenAgent.exe"
    if proc.returncode != 0 or not built.is_file():
        raise SystemExit(f"PyInstaller 构建隐藏桌面代理失败（exit={proc.returncode}）")
    dest_dir = BUILD_DIR / "dist" / "BuddyDock" / "BuddyDockHiddenAgent"
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    shutil.copytree(built_dir, dest_dir)
    dest = dest_dir / "BuddyDockHiddenAgent.exe"
    print(f"hidden agent dir ready: {dest_dir} (exe {dest.stat().st_size / 1024 / 1024:.2f} MB)")
    return dest


def run_bridge_smoke(bridge_exe: Path) -> dict:
    """验证冻结版 Agent 中转：CLI status 与 MCP stdio 握手 / tools/list。"""
    started = time.time()
    with tempfile.TemporaryDirectory() as td:
        state = os.path.join(td, "state.json")
        cli_ok = False
        cli_result: dict = {}
        try:
            proc = subprocess.run(
                [str(bridge_exe), "--demo", "--state", state, "status", "--no-logs"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            cli_result = json.loads(proc.stdout)
            cli_res = cli_result.get("result") or {}
            canvas = cli_res.get("canvas") or {}
            collab = cli_res.get("collab") or {}
            cli_ok = (
                proc.returncode == 0
                and cli_result.get("ok") is True
                and canvas.get("count") == 2
                and all(item.get("mcp_linked") for item in canvas.get("nodes", []))
                and collab.get("count") == 2
                and collab.get("running") == 1
                and collab.get("done") == 1
            )
        except Exception as exc:  # noqa: BLE001
            cli_result = {"error": str(exc)}
        mcp_ok = False
        tool_count = 0
        mcp_error = ""
        try:
            lines = [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            ]
            proc2 = subprocess.run(
                [str(bridge_exe), "--demo", "--state", state, "--mcp"],
                input="\n".join(lines) + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            responses = [json.loads(line) for line in proc2.stdout.splitlines() if line.strip()]
            if len(responses) >= 2:
                server_info = responses[0].get("result", {}).get("serverInfo", {})
                tools = responses[1].get("result", {}).get("tools", [])
                tool_count = len(tools)
                tool_names = {t.get("name") for t in tools}
                mcp_ok = (
                    server_info.get("version") == APP_VERSION
                    and "buddydock_status" in tool_names
                    and "buddydock_canvas" in tool_names
                    and "buddydock_ui_snapshot" in tool_names
                    and "buddydock_ui_act" in tool_names
                    and "buddydock_collab" in tool_names
                    and tool_count == len(TOOL_NAMES)
                )
            else:
                mcp_error = f"stdout={proc2.stdout[:300]!r} stderr={proc2.stderr[:300]!r}"
        except Exception as exc:  # noqa: BLE001
            mcp_error = str(exc)
        report = {
            "ok": bool(cli_ok and mcp_ok),
            "cli_ok": cli_ok,
            "mcp_ok": mcp_ok,
            "tools": tool_count,
            "elapsed": round(time.time() - started, 1),
            "size": bridge_exe.stat().st_size,
            "sha256": sha256(bridge_exe),
        }
        if mcp_error:
            report["mcp_error"] = mcp_error
        print("bridge smoke:", json.dumps(report, ensure_ascii=False))
        if not report["ok"]:
            raise SystemExit("Agent 中转冻结版冒烟未通过")
        return report


def run_smoke(exe: Path) -> dict:
    """以 --demo --smoke 运行冻结版，核对内置资源、界面与 8 张截图。

    窗口刚显示时偶发 DWM 截图拿到紧缩区域（某一页截图异常小），失败时清空目录重跑，
    最多 3 次，避免把瞬时的桌面捕获抖动当成产品问题。
    """
    report: dict = {}
    for attempt in range(1, 4):
        if SMOKE_DIR.exists():
            shutil.rmtree(SMOKE_DIR)
        SMOKE_DIR.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["BUDDYDOCK_SMOKE_DIR"] = str(SMOKE_DIR)
        # 隔离状态文件：每次冒烟都从全新演示种子开始（不读取本机已有的演示状态）
        state_dir = Path(tempfile.mkdtemp(prefix="buddydock-smoke-state-"))
        env["BUDDYDOCK_STATE_PATH"] = str(state_dir / "state.json")
        started = time.time()
        proc = subprocess.run(
            [str(exe), "--demo", "--smoke"],
            cwd=str(exe.parent),
            env=env,
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        shutil.rmtree(state_dir, ignore_errors=True)
        result_file = SMOKE_DIR / "smoke-result.txt"
        result = result_file.read_text(encoding="utf-8").strip() if result_file.exists() else ""
        shots = {
            name: (SMOKE_DIR / name).stat().st_size if (SMOKE_DIR / name).exists() else 0
            for name in EXPECTED_SHOTS
        }
        ok = proc.returncode == 0 and result == "SMOKE_OK" and all(size > 15000 for size in shots.values())
        report = {
            "ok": ok,
            "attempt": attempt,
            "exit": proc.returncode,
            "elapsed": round(time.time() - started, 1),
            "result": result or "<missing smoke-result.txt>",
            "shots": shots,
        }
        if ok:
            break
        crash = Path(os.environ.get("LOCALAPPDATA", "")) / "BuddyDock" / "crash.log"
        if crash.is_file():
            report["crash_log"] = crash.read_text(encoding="utf-8", errors="replace")[-4000:]
        print("smoke retry:", json.dumps(report, ensure_ascii=False))
        time.sleep(1.5)
    print("smoke:", json.dumps(report, ensure_ascii=False))
    if not report.get("ok"):
        raise SystemExit("冻结版冒烟自检未通过")
    return report


def make_portable(version: str) -> tuple[Path, Path]:
    folder = DIST_DIR / f"BuddyDock-Portable-{version}-win64"
    if folder.exists():
        shutil.rmtree(folder)
    shutil.copytree(BUILD_DIR / "dist" / "BuddyDock", folder / "BuddyDock")
    zip_path = DIST_DIR / f"BuddyDock-Portable-{version}-win64.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file in sorted(folder.rglob("*")):
            if file.is_file():
                zf.write(file, (Path(folder.name) / file.relative_to(folder)).as_posix())
    count = sum(1 for f in folder.rglob("*") if f.is_file())
    print(f"portable: {zip_path.name} {zip_path.stat().st_size / 1024 / 1024:.2f} MB, {count} files")
    return folder, zip_path


def find_iscc() -> Path | None:
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    candidates = [
        ROOT / "tools" / "inno" / "ISCC.exe",
        Path(pf) / "Inno Setup 7" / "ISCC.exe",
        Path(pf86) / "Inno Setup 7" / "ISCC.exe",
        Path(pf) / "Inno Setup 6" / "ISCC.exe",
        Path(pf86) / "Inno Setup 6" / "ISCC.exe",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


def build_installer(version: str) -> Path:
    iscc = find_iscc()
    if not iscc:
        raise SystemExit("未找到 ISCC.exe（Inno Setup 7 / 6）")
    iss = PACKAGING / "BuddyDock.iss"
    ensure_bom(iss)
    proc = _run([str(iscc), "/Qp", f"/DMyAppVersion={version}", str(iss)], timeout=600)
    setup = DIST_DIR / f"BuddyDock-Setup-{version}.exe"
    if proc.returncode != 0 or not setup.is_file():
        raise SystemExit(f"Inno Setup 编译失败（exit={proc.returncode}）")
    print(f"installer: {setup.name} {setup.stat().st_size / 1024 / 1024:.2f} MB")
    return setup


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-smoke", action="store_true")
    parser.add_argument("--skip-installer", action="store_true")
    args = parser.parse_args(argv)

    version = APP_VERSION
    print(f"== BuddyDock {version} build ==")
    DIST_DIR.mkdir(exist_ok=True)
    exe = build_exe()
    report: dict = {"version": version}
    if not args.skip_smoke:
        report["smoke"] = run_smoke(exe)
        report["bridge"] = run_bridge_smoke(exe.parent / "BuddyDockBridge.exe")
    _folder, zip_path = make_portable(version)
    report["portable_zip"] = {"path": str(zip_path), "size": zip_path.stat().st_size, "sha256": sha256(zip_path)}
    if not args.skip_installer:
        setup = build_installer(version)
        report["installer"] = {"path": str(setup), "size": setup.stat().st_size, "sha256": sha256(setup)}
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    (DIST_DIR / f"BUILD-REPORT-{version}.json").write_text(payload, encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
