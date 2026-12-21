"""路径定位：同时兼容源码运行与 PyInstaller 冻结后的可执行文件。

源码运行（开发 / 便携 .venv 包）：
  resource_root() -> 项目根目录；app_dir() -> 项目根目录。
PyInstaller 冻结（onedir 安装版或便携版）：
  resource_root() -> sys._MEIPASS（即 _internal 只读资源目录）；
  app_dir()       -> BuddyDock.exe 所在目录；
  local_data_dir()-> %LOCALAPPDATA%\\BuddyDock（可写，用于演示数据等）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    """当前是否运行在 PyInstaller 打包的可执行文件中。"""
    return bool(getattr(sys, "frozen", False))


def resource_root() -> Path:
    """只读资源根目录（assets、win 脚本）。"""
    if is_frozen():
        base = getattr(sys, "_MEIPASS", None)
        if base:
            return Path(base)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_path(*parts: str) -> Path:
    """只读资源路径，例如 resource_path("win", "l2.ps1")。"""
    return resource_root().joinpath(*parts)


def app_dir() -> Path:
    """程序所在目录：冻结后为 exe 所在目录，源码运行为项目根目录。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def local_data_dir() -> Path:
    """当前用户可写的本机数据目录（不随安装目录只读而失效）。"""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "BuddyDock"
