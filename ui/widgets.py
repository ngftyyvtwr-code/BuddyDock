"""小型通用控件与文本工具。"""

from __future__ import annotations

import customtkinter as ctk

from . import theme as T


def elide_mid(text: str, max_chars: int = 46) -> str:
    text = str(text or "")
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    head = (max_chars - 1) // 2
    tail = max_chars - 1 - head
    return text[:head] + "…" + text[-tail:]


def elide_end(text: str, max_chars: int = 36) -> str:
    text = str(text or "")
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1] + "…"


def pill(parent, text: str, fg: str, text_color: str, *, font=None, padx: int = 10, pady: int = 3, radius: int = 10):
    """圆角胶囊：外层做背景，内层文字决定尺寸。"""
    outer = ctk.CTkFrame(parent, fg_color=fg, corner_radius=radius, border_width=0)
    label = ctk.CTkLabel(
        outer,
        text=text,
        font=font or T.font(11, "bold"),
        text_color=text_color,
        height=18,
    )
    label.pack(padx=padx, pady=pady)
    outer._label = label  # type: ignore[attr-defined]
    return outer


def flat_frame(parent, **kwargs):
    kwargs.setdefault("fg_color", "transparent")
    kwargs.setdefault("border_width", 0)
    return ctk.CTkFrame(parent, **kwargs)


def card(parent, **kwargs):
    kwargs.setdefault("fg_color", T.SURFACE)
    kwargs.setdefault("corner_radius", 16)
    kwargs.setdefault("border_width", 1)
    kwargs.setdefault("border_color", T.BORDER)
    return ctk.CTkFrame(parent, **kwargs)


def label(parent, text: str, size: int = 13, weight: str = "normal", color: str = T.TEXT, **kwargs):
    kwargs.setdefault("fg_color", "transparent")
    return ctk.CTkLabel(parent, text=text, font=T.font(size, weight), text_color=color, **kwargs)


BUTTON_STYLES = {
    "primary": dict(fg_color=T.ACCENT, hover_color=T.ACCENT_HOVER, text_color="#FFFFFF", border_width=0),
    "secondary": dict(
        fg_color=T.SURFACE,
        hover_color="#F1F5FB",
        text_color=T.TEXT,
        border_width=1,
        border_color=T.BORDER_STRONG,
    ),
    "ghost": dict(fg_color="transparent", hover_color="#EEF2F8", text_color=T.TEXT2, border_width=0),
    "danger": dict(fg_color="transparent", hover_color=T.DANGER_BG, text_color=T.DANGER_FG, border_width=0),
    "dark": dict(fg_color="#111C31", hover_color="#1D2C46", text_color="#FFFFFF", border_width=0),
    "amber": dict(fg_color="#F59E0B", hover_color="#D98A06", text_color="#FFFFFF", border_width=0),
}


def apply_button_style(btn, kind: str):
    """就地切换按钮配色，供复用已有按钮时避免销毁重建控件。"""
    styles = BUTTON_STYLES[kind]
    btn.configure(state="normal", **styles)


def button(parent, text: str, command, *, kind: str = "primary", height: int = 38, **kwargs):
    styles = BUTTON_STYLES
    params = dict(
        corner_radius=10,
        height=height,
        font=T.font(12, "bold"),
        command=command,
    )
    params.update(styles[kind])
    params.update(kwargs)
    return ctk.CTkButton(parent, text=text, **params)
