# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：BuddyDockBridge.exe（Agent 中转，控制台单文件）。

中转使用 core.engine 和 core.uiops，不依赖 Tk；
内置 win 脚本目录，保证 MCP / HTTP / CLI 直接触发的 L2 操作可用；
内置 uiautomation 原生 DLL、comtypes 类型库与 Pillow 截图模块，支持冻结版界面快照/操控。
"""

from pathlib import Path
import uiautomation as _uiautomation
from comtypes.client import GetModule

# 新虚拟环境尚未运行过 UIA，必须在 Analysis 扫描隐藏依赖前生成类型库。
GetModule("UIAutomationCore.dll")

ROOT = Path(SPECPATH).resolve().parent
_UIA_BIN = Path(_uiautomation.__file__).resolve().parent / "bin"

a = Analysis(
    [str(ROOT / "agent_bridge.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "win"), "win"),
        (str(_UIA_BIN), "uiautomation/bin"),
    ],
    hiddenimports=[
        "uiautomation",
        "comtypes",
        "comtypes.client",
        "comtypes.stream",
        "comtypes.gen.UIAutomationClient",
        "comtypes.gen.stdole",
        "comtypes.gen._00020430_0000_0000_C000_000000000046_0_2_0",
        "comtypes.gen._944DE083_8FB8_45CF_BCB7_C477ACB2F897_0_1_0",
        "PIL.Image",
        "PIL.ImageGrab",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tests", "PyInstaller", "pytest", "tkinter", "customtkinter", "tkinterdnd2"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="BuddyDockBridge",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "icon.ico"),
    version=str(ROOT / "packaging" / "version_info_bridge.txt"),
)