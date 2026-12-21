# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：BuddyDockHiddenAgent（隐藏桌面代理，窗口程序 onedir）。

采用 onedir（目录模式）而不是单文件：单文件 onefile 在冻结态自启到隐藏桌面时，
内层引导子进程容易秒退；目录模式直接运行 exe，不再依赖临时解包与二次引导。
代理只依赖 core.uiops / core.winwindows，不依赖 Tk 与 engine；
内置 uiautomation 原生 DLL 与 comtypes 类型库。
"""

from pathlib import Path
import uiautomation as _uiautomation
from comtypes.client import GetModule

GetModule("UIAutomationCore.dll")

ROOT = Path(SPECPATH).resolve().parent
_UIA_BIN = Path(_uiautomation.__file__).resolve().parent / "bin"

a = Analysis(
    [str(ROOT / "hidden_agent.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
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
    [],
    exclude_binaries=True,
    name="BuddyDockHiddenAgent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=True,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "icon.ico"),
    version=str(ROOT / "packaging" / "version_info_hidden_agent.txt"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="BuddyDockHiddenAgent",
)