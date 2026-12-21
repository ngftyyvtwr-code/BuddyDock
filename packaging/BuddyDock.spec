# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：BuddyDock 安装版 / 便携版（onedir，无控制台窗口）。

资源定位见 core/paths.py：冻结后 assets 与 win 脚本位于 _internal（sys._MEIPASS）。
tkinterdnd2（tkdnd 二进制）与 customtkinter（主题/字体）由各自内置钩子自动收集。
"""

from pathlib import Path
import uiautomation as _uiautomation
from comtypes.client import GetModule

# 新虚拟环境尚未运行过 UIA，必须在 Analysis 扫描隐藏依赖前生成类型库。
GetModule("UIAutomationCore.dll")

ROOT = Path(SPECPATH).resolve().parent
_UIA_BIN = Path(_uiautomation.__file__).resolve().parent / "bin"

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[
        (str(ROOT / "assets"), "assets"),
        (str(ROOT / "win"), "win"),
        (str(_UIA_BIN), "uiautomation/bin"),
    ],
    hiddenimports=[
        "tkinterdnd2",
        "customtkinter",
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
    excludes=["tests", "PyInstaller", "pytest"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="BuddyDock",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "icon.ico"),
    version=str(ROOT / "packaging" / "version_info.txt"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="BuddyDock",
)
