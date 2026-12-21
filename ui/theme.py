"""视觉主题常量与字体工具。"""

from __future__ import annotations

import customtkinter as ctk

BG = "#F2F4F9"
SURFACE = "#FFFFFF"
SURFACE_ALT = "#F7F9FC"
BORDER = "#E4E9F1"
BORDER_STRONG = "#D5DDE9"
TEXT = "#0F172A"
TEXT2 = "#4B576B"
MUTED = "#8490A3"
ACCENT = "#2F5BEA"
ACCENT_HOVER = "#2247C4"
ACCENT_SOFT = "#EAF0FF"
ACCENT_TEXT = "#1E43B8"

SIDEBAR = "#0C1526"
SIDEBAR_ALT = "#13203A"
SIDEBAR_ACTIVE = "#1B2B46"
SIDEBAR_TEXT = "#9EACC5"
SIDEBAR_MUTED = "#66758F"

SUCCESS = "#12A150"
SUCCESS_FG = "#0B7A3B"
SUCCESS_BG = "#E4F6EB"
WARN = "#D97706"
WARN_FG = "#A85B05"
WARN_BG = "#FFF3DE"
DANGER = "#DC2626"
DANGER_FG = "#B91C1C"
DANGER_BG = "#FDECEC"
NEUTRAL_BG = "#EEF2F7"
NEUTRAL_FG = "#475569"

FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Cascadia Mono"
FONT_NUM = "Bahnschrift"


def font(size: int = 13, weight: str = "normal", family: str = FONT_UI) -> ctk.CTkFont:
    return ctk.CTkFont(family=family, size=size, weight=weight)


def mono(size: int = 11, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT_MONO, size=size, weight=weight)
