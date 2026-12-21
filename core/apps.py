"""目标应用配置：决定隔离用户名、数据目录与登录态归档范围。"""

from __future__ import annotations

APP_WORKBUDDY = "workbuddy"
APP_CODEX = "codex"
APP_GENERIC = "generic"

APP_PROFILES = {
    APP_WORKBUDDY: {
        "id": APP_WORKBUDDY,
        "name": "WorkBuddy",
        "user_prefix": "WB",
        "exe_names": ("WorkBuddy.exe", "WorkBuddy-app.exe"),
        "data_rel": ".workbuddy",
        # 相对隔离用户目录（C:\Users\<隔离用户>）的登录态文件/目录
        "login_sources": (
            ".workbuddy/auth",
            ".workbuddy/keyblob",
            ".workbuddy/login-device-nonce",
            ".workbuddy/device-id",
            ".workbuddy/device-id.machine",
            ".workbuddy/user-state.json",
        ),
        "aliases": ("workbuddy",),
    },
    APP_CODEX: {
        "id": APP_CODEX,
        "name": "Codex",
        "user_prefix": "CX",
        "exe_names": ("ChatGPT.exe", "Codex.exe", "codex.exe"),
        "data_rel": ".codex",
        # Codex 桌面端 / CLI 共用 ~/.codex/auth.json；桌面端另存一份 Chromium 登录 Cookie
        "login_sources": (
            ".codex/auth.json",
            "AppData/Roaming/Codex/Network",
        ),
        "aliases": ("codex", "chatgpt", "openai"),
    },
}

GENERIC_PROFILE = {
    "id": APP_GENERIC,
    "name": "应用",
    "user_prefix": "AP",
    "exe_names": (),
    "data_rel": "",
    "login_sources": (),
    "aliases": (),
}


def app_profile(app_id: str | None) -> dict:
    return APP_PROFILES.get(str(app_id or "").lower(), GENERIC_PROFILE)


def detect_app_id(root, exe_name: str) -> str:
    """按主程序名与安装路径推断目标应用（仅用于选择配置，不影响来源校验）。"""
    exe = str(exe_name or "").replace("/", "\\").rsplit("\\", 1)[-1].lower()
    for app_id, profile in APP_PROFILES.items():
        if any(exe == name.lower() for name in profile["exe_names"]):
            return app_id
    root_text = str(root or "").replace("/", "\\").lower()
    blob = f"{root_text} {exe}"
    if "workbuddy" in blob:
        return APP_WORKBUDDY
    if exe in ("chatgpt.exe", "codex.exe") or "codex" in blob or "openai.codex" in blob:
        return APP_CODEX
    if "chatgpt" in blob:
        return APP_CODEX
    return APP_GENERIC


def user_data_dir(user: str, app_id: str, app_name: str = "") -> str:
    """返回隔离用户下的默认数据目录（用于界面展示与登录归档定位）。"""
    profile = app_profile(app_id)
    if profile["data_rel"]:
        return rf"C:\Users\{user}\{profile['data_rel']}"
    name = (app_name or "App").strip() or "App"
    return rf"C:\Users\{user}\AppData\Roaming\{name}"


def login_sources(app_id: str) -> list[str]:
    return list(app_profile(app_id)["login_sources"])


def display_name(app_id: str) -> str:
    return app_profile(app_id)["name"]
