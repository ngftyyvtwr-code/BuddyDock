"""BuddyDock 桌面界面：双引擎隔离工作台（CustomTkinter + TkinterDnD）。"""

from __future__ import annotations

import copy
import json
import os
import queue
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path

import customtkinter as ctk
from PIL import Image
from tkinter import filedialog
from tkinter import font as tkfont
import tkinter as tk
from tkinterdnd2 import DND_FILES, TkinterDnD

_HERE = Path(__file__).resolve().parent.parent
if not getattr(sys, "frozen", False) and str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from core.paths import is_frozen, local_data_dir, resource_path, resource_root  # noqa: E402
from core.engine import Engine, EngineError  # noqa: E402
from core.models import (  # noqa: E402
    APP_NAME,
    APP_VERSION,
    HIDDEN_MODE_ALL,
    HIDDEN_MODE_CANVAS,
    HIDDEN_MODE_OFF,
    HIDDEN_MODES,
    ISOLATION_ROWS,
    STATUS_META,
    TIER_L2,
    TIER_L3,
    TIER_META,
    VALID_HIDDEN_MODES,
    hidden_mode_meta,
    matrix_stats,
    slot_color,
)
from core.store import format_logs, now_iso  # noqa: E402
from core import planner
from core import uiops
from core.bridge import (  # noqa: E402
    BridgeHttpServer,
    BridgeService,
    DEFAULT_HTTP_PORT,
    TOOL_NAMES,
    bridge_token_path,
    load_or_create_token,
    suggested_mcp_config,
)
from ui import theme as T  # noqa: E402
from ui.dialogs import ConfirmDialog, CreateWizard, SlotDetailDialog  # noqa: E402
from ui.widgets import apply_button_style, button, card, elide_end, elide_mid, flat_frame, label, pill  # noqa: E402

ROOT = resource_root()
ASSETS = resource_path("assets")
LOGO_PATH = ASSETS / "logo.png"
ICON_PATH = ASSETS / "icon.ico"

LOG_LEVELS = {
    "info": (T.NEUTRAL_BG, T.NEUTRAL_FG, "信息"),
    "success": (T.SUCCESS_BG, T.SUCCESS_FG, "完成"),
    "warn": (T.WARN_BG, T.WARN_FG, "注意"),
    "error": (T.DANGER_BG, T.DANGER_FG, "错误"),
}

NAV = [
    ("dashboard", "工作台"),
    ("canvas", "协作画布"),
    ("collab", "协作模式"),
    ("strategy", "隔离策略"),
    ("templates", "虚拟机模板"),
    ("logs", "运行日志"),
    ("settings", "设置"),
]

PAGE_META = {
    "dashboard": ("隔离工作台", "拖入一次，生成两个互不相通的客户端 · 应用级 L2 与系统级 L3 双引擎"),
    "canvas": ("协作画布", "直接连接已打开的窗口，或选择已安装 / 未运行的应用 · AI 操控默认关闭"),
    "collab": ("协作模式", "五种多 Agent 协作设计模式 · 把画布里的 Agent 编排成并行 / 接手 / 审查 / 委派 / 聚合流程"),
    "strategy": ("隔离策略", "看清每一层隔离边界，决定每个账号槽需要 L2 还是 L3"),
    "templates": ("虚拟机模板", "为系统级 L3 槽位准备并登记可克隆的 VirtualBox 模板"),
    "logs": ("运行日志", "所有创建、准备、启动、停止与清理操作都会留痕"),
    "settings": ("设置", "运行环境、数据位置与安全边界"),
}


def resolve_state_path(demo: bool) -> Path:
    override = os.environ.get("BUDDYDOCK_STATE_PATH")
    if override:
        return Path(override)
    if demo:
        if is_frozen():
            # 安装目录可能只读（Program Files），演示状态放到用户本机可写目录
            return local_data_dir() / "demo-data" / "state.json"
        return ROOT / "demo-data" / "state.json"
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "BuddyDock" / "state.json"


class DnDCTk(ctk.CTk, TkinterDnD.DnDWrapper):
    """让 CustomTkinter 根窗口支持原生文件拖放（tkdnd）。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.TkdndVersion = TkinterDnD._require(self)


class BuddyDockApp:
    def __init__(
        self,
        demo: bool = False,
        state_path: str | os.PathLike | None = None,
        demo_delay: float = 0.55,
        seed_demo: bool = True,
        geometry: str | None = None,
    ):
        ctk.set_appearance_mode("light")
        self.demo = demo
        self.engine = Engine(
            state_path or resolve_state_path(demo),
            demo=demo,
            demo_delay=demo_delay,
            seed_demo=seed_demo,
        )
        self.ui_queue: queue.Queue = queue.Queue()
        self._active_jobs = 0
        self._toast_after = None
        self._active_wizard = None
        self._active_dialog = None
        self._pending_wizard_source = None
        self._bridge_server: BridgeHttpServer | None = None
        self._built_views: set[str] = set()
        self._slot_cards = {}
        self._empty_slot = None
        self._recent_sig = None
        self._logs_sig = None
        self._canvas_sig = None
        self._settings_sig = None
        self._templates_sig = None
        self._canvas_parts = {}
        self._pending_canvas_ops = set()
        self._canvas_selected = None
        self._canvas_drag = None
        self._canvas_hit_nodes: list[tuple] = []
        self._canvas_hit_hub = None
        self._canvas_widget = None
        self._canvas_side = None
        self._canvas_mcp_pill_holder = None
        self._canvas_bridge_btn = None
        self._collab_mode = "parallel"
        self._collab_picked: list[str] = []
        self._collab_judge = ""
        self._collab_sig = None
        self._collab_cards: dict = {}
        self._collab_task_entry = None
        self._collab_title_entry = None
        self._collab_runs_box = None
        self.active_view = "dashboard"
        self.state = self.engine.snapshot()
        self._last_revision = self.state["revision"]
        # 首屏只读取状态文件里的配置（毫秒级），VirtualBox 检测放到后台线程
        self.env = self.engine.environment_info(detect_l3=self.demo)
        self._env_ready = not self.env["l3"].get("pending")
        self._nav_buttons: dict[str, dict] = {}
        self._env_rows: dict[str, dict] = {}

        self.root = DnDCTk()
        self.root.title(f"{APP_NAME} · 双引擎隔离工作台")
        self.root.configure(fg_color=T.BG)
        self.root.minsize(1120, 740)
        self._set_geometry(geometry or "1344x884")
        try:
            self.root.iconbitmap(str(ICON_PATH))
        except Exception:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._logo_img = ctk.CTkImage(light_image=Image.open(LOGO_PATH).convert("RGBA"), size=(40, 40))

        self._build_shell()
        self._build_dashboard()
        self._built_views.add("dashboard")
        # strategy / templates / logs / settings 在首次切换到对应页面时再构建，
        # 显著缩短窗口出现时间；dashboard 常驻首屏。
        self._refresh_env_ui()
        self._switch_view("dashboard")
        self._toast_host = None
        self._build_toast_host()
        self.root.after(120, self._poll)
        if not self._env_ready:
            self.root.after(140, lambda: self._refresh_environment(toast=False, initial=True))
        self._desk_switch_busy = False
        self._hidden_watch_running = False
        self.root.after(1800, self._start_canvas_hidden_migration)
        self.root.after(4000, self._poll_hidden_watch)

    # ------------------------------------------------------------------ 基础布局
    def _set_geometry(self, geometry: str):
        try:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            w, h = [int(x) for x in geometry.lower().split("x")]
            w = min(w, max(1000, sw - 60))
            h = min(h, max(680, sh - 90))
            x = max(10, (sw - w) // 2)
            y = max(10, (sh - h) // 2 - 18)
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            self.root.geometry(geometry)

    def _build_shell(self):
        self.root.grid_columnconfigure(0, minsize=236, weight=0)
        self.root.grid_columnconfigure(1, weight=1)
        self.root.grid_rowconfigure(0, weight=1)

        self.sidebar = ctk.CTkFrame(self.root, width=236, corner_radius=0, fg_color=T.SIDEBAR)
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_propagate(False)

        brand = flat_frame(self.sidebar)
        brand.pack(fill="x", padx=22, pady=(24, 8))
        ctk.CTkLabel(brand, image=self._logo_img, text="").pack(side="left")
        brand_text = flat_frame(brand)
        brand_text.pack(side="left", padx=(10, 0))
        label(brand_text, APP_NAME, 20, "bold", "#FFFFFF").pack(anchor="w")
        label(brand_text, "双引擎隔离工作台", 11, color=T.SIDEBAR_MUTED).pack(anchor="w", pady=(1, 0))

        nav = flat_frame(self.sidebar)
        nav.pack(fill="x", padx=14, pady=(20, 8))
        for idx, (key, text) in enumerate(NAV, start=1):
            frame = ctk.CTkFrame(nav, fg_color="transparent", corner_radius=10, height=42)
            frame.pack(fill="x", pady=3)
            frame.pack_propagate(False)
            number = ctk.CTkLabel(
                frame,
                text=f"0{idx}",
                width=30,
                font=T.mono(11, "bold"),
                text_color=T.SIDEBAR_MUTED,
                anchor="w",
            )
            number.pack(side="left", padx=(14, 4))
            lbl = ctk.CTkLabel(frame, text=text, font=T.font(13), text_color=T.SIDEBAR_TEXT, anchor="w")
            lbl.pack(side="left", fill="x", expand=True)
            for widget in (frame, number, lbl):
                widget.bind("<Button-1>", lambda _e, k=key: self._switch_view(k))
                widget.bind("<Enter>", lambda _e, k=key: self._nav_hover(k, True))
                widget.bind("<Leave>", lambda _e, k=key: self._nav_hover(k, False))
            self._nav_buttons[key] = {"frame": frame, "number": number, "label": lbl}

        # 底部引擎状态卡片
        status = ctk.CTkFrame(
            self.sidebar,
            fg_color="#111D32",
            corner_radius=12,
            border_width=1,
            border_color="#1C2C49",
        )
        status.pack(side="bottom", fill="x", padx=16, pady=(0, 14))
        st_inner = flat_frame(status)
        st_inner.pack(fill="x", padx=14, pady=12)
        st_head = flat_frame(st_inner)
        st_head.pack(fill="x", pady=(0, 6))
        label(st_head, "引擎状态", 11, "bold", T.SIDEBAR_MUTED).pack(side="left")
        self.side_mode_pill = label(st_head, "", 10, "bold", "#9BB5FF")
        self.side_mode_pill.pack(side="right")
        for key in ("l2", "l3", "admin"):
            row = flat_frame(st_inner)
            row.pack(fill="x", pady=3)
            dot = label(row, "●", 10, "normal", T.SIDEBAR_MUTED)
            dot.pack(side="left", padx=(0, 6))
            txt = label(row, "", 11, color=T.SIDEBAR_TEXT, anchor="w")
            txt.pack(side="left")
            self._env_rows[key] = {"dot": dot, "text": txt}
        label(st_inner, f"{APP_NAME} v{APP_VERSION}", 10, color=T.SIDEBAR_MUTED).pack(anchor="w", pady=(8, 0))

        # 主区域
        self.main = ctk.CTkFrame(self.root, fg_color=T.BG, corner_radius=0)
        self.main.grid(row=0, column=1, sticky="nsew")
        self.main.grid_rowconfigure(0, weight=0)
        self.main.grid_rowconfigure(1, weight=1)
        self.main.grid_columnconfigure(0, weight=1)

        header = flat_frame(self.main)
        header.grid(row=0, column=0, sticky="ew", padx=28, pady=(20, 8))
        header.grid_columnconfigure(0, weight=1)
        title_box = flat_frame(header)
        title_box.grid(row=0, column=0, sticky="w")
        self.title_lbl = ctk.CTkLabel(title_box, text="隔离工作台", font=T.font(25, "bold"), text_color=T.TEXT, anchor="w")
        self.title_lbl.pack(anchor="w")
        self.sub_lbl = ctk.CTkLabel(
            title_box,
            text="",
            font=T.font(12),
            text_color=T.TEXT2,
            anchor="w",
        )
        self.sub_lbl.pack(anchor="w", pady=(4, 0))
        self.header_chips = flat_frame(header)
        self.header_chips.grid(row=0, column=1, sticky="e")

        body = flat_frame(self.main)
        body.grid(row=1, column=0, sticky="nsew")
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=1)
        self.body = body
        self.views = {}
        for key, _text in NAV:
            if key in ("canvas", "logs"):
                frame = ctk.CTkFrame(body, fg_color=T.BG, corner_radius=0)
            else:
                frame = ctk.CTkScrollableFrame(
                    body,
                    fg_color=T.BG,
                    corner_radius=0,
                    border_width=0,
                    scrollbar_button_color="#D3DAE6",
                    scrollbar_button_hover_color="#B7C1D1",
                )
            frame.grid(row=0, column=0, sticky="nsew")
            self.views[key] = frame

    def _build_toast_host(self):
        self._toast_host = flat_frame(self.root)

    def _build_dashboard(self):
        view = self.views["dashboard"]
        wrap = flat_frame(view)
        wrap.pack(fill="x", padx=28, pady=(4, 24))
        self.dashboard_wrap = wrap

        # 拖放区
        outer = ctk.CTkFrame(
            wrap,
            fg_color=T.SURFACE,
            corner_radius=18,
            border_width=1,
            border_color="#D5E0F5",
        )
        outer.pack(fill="x", pady=(0, 20))
        self.drop_frame = outer
        inner = flat_frame(outer)
        inner.pack(fill="x", padx=24, pady=20)
        inner.grid_columnconfigure(0, weight=1)

        left = flat_frame(inner)
        left.grid(row=0, column=0, sticky="w")
        icon = ctk.CTkLabel(
            left,
            text="+",
            width=62,
            height=62,
            corner_radius=18,
            fg_color=T.ACCENT_SOFT,
            text_color=T.ACCENT,
            font=T.font(30, "bold"),
        )
        icon.pack(side="left")
        text_box = flat_frame(left)
        text_box.pack(side="left", padx=(16, 10))
        self.drop_title = ctk.CTkLabel(
            text_box,
            text="把软件拖到这里，自动生成两个隔离客户端",
            font=T.font(18, "bold"),
            text_color=T.TEXT,
            anchor="w",
        )
        self.drop_title.pack(anchor="w")
        self.drop_hint_lbl = ctk.CTkLabel(
            text_box,
            text="支持 WorkBuddy / Codex · 拖入安装目录、主程序 .exe 或快捷方式，为每个槽位选择 L2 或 L3",
            font=T.font(12),
            text_color=T.TEXT2,
            anchor="w",
        )
        self.drop_hint_lbl.pack(anchor="w", pady=(5, 0))
        chips = flat_frame(text_box)
        chips.pack(anchor="w", pady=(10, 0))
        pill(
            chips,
            "L2 应用级 · 独立用户 + 独立副本",
            T.ACCENT_SOFT,
            T.ACCENT_TEXT,
            padx=9,
            pady=3,
        ).pack(side="left")
        pill(
            chips,
            "L3 系统级 · 独立虚拟机",
            TIER_META[TIER_L3]["soft"],
            TIER_META[TIER_L3]["text"],
            padx=9,
            pady=3,
        ).pack(side="left", padx=(8, 0))

        right = flat_frame(inner)
        right.grid(row=0, column=1, sticky="e")
        button(right, "选择目录", self._pick_directory, kind="primary", width=184).pack(pady=(0, 8))
        button(right, "选择程序 / 快捷方式", self._pick_program, kind="secondary", width=184).pack(pady=(0, 8))
        button(right, "检测本机 Codex", self._detect_codex, kind="secondary", width=184).pack(pady=(0, 8))
        if self.demo:
            button(right, "用示例体验", self._demo_sample, kind="ghost", width=184, height=30).pack()
        else:
            label(right, "也可以直接把文件拖到本窗口", 10, color=T.MUTED).pack()

        self._register_drop_tree(outer)

        # 客户端区
        sec = flat_frame(wrap)
        sec.pack(fill="x", pady=(2, 8))
        label(sec, "隔离客户端", 15, "bold").pack(side="left")
        self.slots_count_lbl = label(sec, "", 11, color=T.MUTED)
        self.slots_count_lbl.pack(side="right", pady=(4, 0))

        self.slots_grid = flat_frame(wrap)
        self.slots_grid.pack(fill="x")
        self.slots_grid.grid_columnconfigure(0, weight=1, uniform="slot")
        self.slots_grid.grid_columnconfigure(1, weight=1, uniform="slot")

        # 下半区：隔离边界 + 最近动态
        lower = flat_frame(wrap)
        lower.pack(fill="x", pady=(14, 0))
        lower.grid_columnconfigure(0, weight=3, uniform="lower")
        lower.grid_columnconfigure(1, weight=2, uniform="lower")
        matrix_card = self._build_matrix_card(lower, detailed=False)
        matrix_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        recent_card = card(lower)
        recent_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        r_inner = flat_frame(recent_card)
        r_inner.pack(fill="both", expand=True, padx=20, pady=18)
        r_head = flat_frame(r_inner)
        r_head.pack(fill="x")
        label(r_head, "最近动态", 15, "bold").pack(side="left")
        button(r_head, "查看全部", lambda: self._switch_view("logs"), kind="ghost", width=68, height=28).pack(side="right")
        self.recent_body = flat_frame(r_inner)
        self.recent_body.pack(fill="both", expand=True, pady=(10, 0))

    def _build_matrix_card(self, parent, detailed: bool = False):
        c = card(parent)
        inner = flat_frame(c)
        inner.pack(fill="both", expand=True, padx=20, pady=18)
        head = flat_frame(inner)
        head.pack(fill="x", pady=(0, 10))
        label(head, "隔离边界矩阵", 15, "bold").pack(side="left")
        legend = flat_frame(head)
        legend.pack(side="right")
        pill(legend, "独立", T.SUCCESS_BG, T.SUCCESS_FG, padx=8, pady=2).pack(side="left")
        pill(legend, "共享", T.NEUTRAL_BG, T.NEUTRAL_FG, padx=8, pady=2).pack(side="left", padx=(6, 0))

        table = flat_frame(inner)
        table.pack(fill="x")
        cols = 4 if detailed else 3
        table.grid_columnconfigure(0, weight=3, uniform="tbl")
        table.grid_columnconfigure(1, weight=1, uniform="tbl")
        table.grid_columnconfigure(2, weight=1, uniform="tbl")
        if detailed:
            table.grid_columnconfigure(3, weight=4, uniform="tbl")
        headers = ["隔离项", "L2 应用级", "L3 系统级"] + (["说明"] if detailed else [])
        for idx, text in enumerate(headers):
            color = T.MUTED if idx == 0 else (TIER_META[TIER_L2]["color"] if idx == 1 else TIER_META[TIER_L3]["color"] if idx == 2 else T.MUTED)
            label(table, text, 11, "bold", color).grid(row=0, column=idx, sticky="w", pady=(0, 6))
        for r_i, row in enumerate(ISOLATION_ROWS, start=1):
            label(table, row["name"], 12, color=T.TEXT, anchor="w").grid(row=r_i, column=0, sticky="w", pady=5)
            for c_i, key in ((1, "l2"), (2, "l3")):
                isolated = row[key] == "isolated"
                fg, tc = (T.SUCCESS_BG, T.SUCCESS_FG) if isolated else (T.NEUTRAL_BG, T.NEUTRAL_FG)
                pill(table, "独立" if isolated else "共享", fg, tc, font=T.font(10, "bold"), padx=8, pady=2).grid(
                    row=r_i, column=c_i, sticky="w", pady=5
                )
            if detailed:
                label(
                    table,
                    row["note"],
                    11,
                    color=T.MUTED,
                    anchor="w",
                    justify="left",
                    wraplength=260,
                ).grid(row=r_i, column=3, sticky="w", pady=5, padx=(8, 0))
        return c

    def _build_strategy(self):
        view = self.views["strategy"]
        wrap = flat_frame(view)
        wrap.pack(fill="x", padx=28, pady=(4, 24))

        tiers = flat_frame(wrap)
        tiers.pack(fill="x")
        tiers.grid_columnconfigure(0, weight=1, uniform="tier")
        tiers.grid_columnconfigure(1, weight=1, uniform="tier")
        for idx, tier in enumerate((TIER_L2, TIER_L3)):
            c = self._build_tier_card(tiers, tier)
            c.grid(row=0, column=idx, sticky="nsew", padx=(0, 8) if idx == 0 else (8, 0))

        matrix = self._build_matrix_card(wrap, detailed=True)
        matrix.pack(fill="x", pady=(16, 0))

        callout = ctk.CTkFrame(wrap, fg_color="#EEF3FF", corner_radius=14, border_width=1, border_color="#D8E3FA")
        callout.pack(fill="x", pady=(16, 0))
        ci = flat_frame(callout)
        ci.pack(fill="x", padx=20, pady=16)
        label(ci, "如何选择", 13, "bold", T.ACCENT_TEXT).pack(anchor="w")
        label(
            ci,
            "日常双账号同机并行：两个槽位都用 L2，轻量、启动快、无需虚拟机。"
            "当目标软件按硬件或机器码限制同时实例，或需要隔离系统注册表、网络与硬件指纹时，把对应槽位改为 L3。",
            12,
            color=T.TEXT2,
            wraplength=940,
            justify="left",
            anchor="w",
        ).pack(anchor="w", pady=(6, 0))

    def _build_tier_card(self, parent, tier: str):
        meta = TIER_META[tier]
        c = card(parent)
        inner = flat_frame(c)
        inner.pack(fill="both", expand=True, padx=22, pady=20)
        head = flat_frame(inner)
        head.pack(fill="x")
        ctk.CTkLabel(
            head,
            text=tier,
            width=50,
            height=50,
            corner_radius=13,
            fg_color=meta["soft"],
            text_color=meta["color"],
            font=T.mono(17, "bold"),
        ).pack(side="left")
        htext = flat_frame(head)
        htext.pack(side="left", padx=(12, 0))
        label(htext, meta["name"], 18, "bold").pack(anchor="w")
        label(htext, meta["tech"], 12, color=meta["color"]).pack(anchor="w", pady=(3, 0))
        label(inner, meta["desc"], 12, color=T.TEXT2, wraplength=430, justify="left", anchor="w").pack(
            anchor="w", pady=(12, 14)
        )

        iso = [r["name"] for r in ISOLATION_ROWS if r[tier.lower()] == "isolated"]
        shared = [r["name"] for r in ISOLATION_ROWS if r[tier.lower()] == "shared"]
        label(inner, f"已隔离 · {len(iso)} 项", 11, "bold", T.MUTED).pack(anchor="w", pady=(0, 4))
        for item in iso:
            row = flat_frame(inner)
            row.pack(fill="x", pady=2)
            label(row, "✓", 12, "bold", meta["color"]).pack(side="left", padx=(0, 8))
            label(row, item, 12, color=T.TEXT).pack(side="left")
        if shared:
            label(inner, f"仍共享 · {len(shared)} 项", 11, "bold", T.MUTED).pack(anchor="w", pady=(10, 4))
            for item in shared:
                row = flat_frame(inner)
                row.pack(fill="x", pady=2)
                label(row, "·", 12, "bold", T.MUTED).pack(side="left", padx=(0, 8))
                label(row, item, 12, color=T.TEXT2).pack(side="left")

        if tier == TIER_L2:
            note = "适用  两个账号同机并行，优先轻量与启动速度\n成本  约一份程序副本的磁盘空间，无虚拟机开销\n前提  准备时管理员授权一次（UAC）"
        else:
            note = "适用  需要独立内核、注册表、网络或硬件指纹\n成本  每槽约 6 GB 内存 + 2 vCPU + 虚拟磁盘\n前提  VirtualBox 7.x 与含目标软件的关机模板"
        box = ctk.CTkFrame(inner, fg_color=meta["soft"], corner_radius=10, border_width=0)
        box.pack(fill="x", pady=(14, 0))
        label(box, note, 11, color=meta["text"], justify="left", anchor="w").pack(anchor="w", padx=14, pady=10)
        return c

    # ------------------------------------------------------------------ 导航
    def _nav_hover(self, key: str, enter: bool):
        if self.active_view == key:
            return
        self._nav_buttons[key]["frame"].configure(fg_color=T.SIDEBAR_ALT if enter else "transparent")

    def _paint_nav(self):
        for key, widgets in self._nav_buttons.items():
            active = key == self.active_view
            widgets["frame"].configure(fg_color=T.SIDEBAR_ACTIVE if active else "transparent")
            widgets["number"].configure(text_color="#7FA2FF" if active else T.SIDEBAR_MUTED)
            widgets["label"].configure(
                text_color="#FFFFFF" if active else T.SIDEBAR_TEXT,
                font=T.font(13, "bold" if active else "normal"),
            )

    def _switch_view(self, key: str):
        if key not in self.views:
            return
        if key not in self._built_views and key in ("dashboard", "strategy"):
            try:
                if key == "strategy":
                    self._build_strategy()
                self._built_views.add(key)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        if key == "canvas" and key not in self._built_views:
            try:
                self._build_canvas()
                self._built_views.add(key)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        if key == "collab" and key not in self._built_views:
            try:
                self._build_collab()
                self._built_views.add(key)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        self.active_view = key
        for k, frame in self.views.items():
            frame.grid_remove()
        self.views[key].grid(row=0, column=0, sticky="nsew")
        title, subtitle = PAGE_META[key]
        self.title_lbl.configure(text=title)
        self.sub_lbl.configure(text=subtitle)
        self._paint_nav()
        if key == "dashboard":
            self._render_dashboard_slots()
            self._render_recent_logs()
        elif key == "templates":
            self._render_templates()
        elif key == "logs":
            self._render_logs()
        elif key == "settings":
            self._render_settings()
        elif key == "canvas":
            self._refresh_canvas()
        elif key == "collab":
            self._render_collab(force=True)
        try:
            self.views[key]._parent_canvas.yview_moveto(0.0)
        except Exception:
            pass

    # ------------------------------------------------------------------ 拖放与来源
    def _register_drop_tree(self, widget):
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self._on_drop)
            widget.dnd_bind("<<DropEnter>>", self._on_drop_enter)
            widget.dnd_bind("<<DropLeave>>", self._on_drop_leave)
        except Exception:
            pass
        for child in widget.winfo_children():
            self._register_drop_tree(child)

    def _on_drop_enter(self, _event):
        self._set_drop_active(True)
        return "copy"

    def _on_drop_leave(self, _event):
        self._set_drop_active(False)
        return "copy"

    def _on_drop(self, event):
        self._set_drop_active(False)
        raw = getattr(event, "data", "") or ""
        try:
            paths = list(self.root.tk.splitlist(raw))
        except Exception:
            paths = [raw.strip("{}")]
        if not paths:
            self._toast("没有识别到拖入的路径", "warn")
            return "copy"
        self._handle_source(paths[0])
        return "copy"

    def _set_drop_active(self, active: bool):
        if not getattr(self, "drop_frame", None):
            return
        try:
            if active:
                self.drop_frame.configure(border_color=T.ACCENT, fg_color="#F4F8FF")
                self.drop_title.configure(text="松开鼠标，识别来源并创建隔离客户端", text_color=T.ACCENT_TEXT)
                self.drop_hint_lbl.configure(text="接下来选择每个槽位的隔离级别：L2 应用级 / L3 系统级")
            else:
                self.drop_frame.configure(border_color="#D5E0F5", fg_color=T.SURFACE)
                self.drop_title.configure(text="把软件拖到这里，自动生成两个隔离客户端", text_color=T.TEXT)
                self.drop_hint_lbl.configure(
                    text="支持 WorkBuddy / Codex · 拖入安装目录、主程序 .exe 或快捷方式，为每个槽位选择 L2 或 L3"
                )
        except Exception:
            pass

    def _pick_directory(self):
        path = filedialog.askdirectory(parent=self.root, title="选择已安装的软件目录（例如 WorkBuddy / Codex）")
        if path:
            self._handle_source(path)

    def _pick_program(self):
        path = filedialog.askopenfilename(
            parent=self.root,
            title="选择主程序或桌面快捷方式",
            filetypes=[("程序或快捷方式", "*.exe *.lnk"), ("所有文件", "*.*")],
        )
        if path:
            self._handle_source(path)

    def _demo_sample(self):
        self._handle_source(r"C:\Program Files\WorkBuddy")

    def _detect_codex(self):
        if self._active_wizard is not None:
            return
        self._run_async(
            "检测本机 Codex",
            lambda: self.engine.detect_source("codex"),
            on_done=self._open_wizard,
            on_error=lambda exc: self._toast(str(exc), "warn"),
        )

    def _handle_source(self, path: str):
        if self._active_wizard is not None:
            return
        self._run_async(
            "识别来源",
            lambda: self.engine.inspect(path),
            on_done=self._open_wizard,
            on_error=lambda exc: self._toast(f"无法识别来源：{exc}", "error"),
        )

    def _open_wizard(self, source: dict):
        if self._active_wizard is not None:
            return
        if not getattr(self, "_env_ready", True):
            # 运行环境还在后台检测，先记下来源，检测完成后自动打开向导
            self._pending_wizard_source = source
            self._toast("正在检测运行环境，完成后会自动打开生成向导", "info")
            return
        try:
            self._active_wizard = CreateWizard(self, source)
            self._active_wizard.bind(
                "<Destroy>",
                lambda e, w=self._active_wizard: self._on_wizard_destroyed(e, w),
                add="+",
            )
        except Exception as exc:  # noqa: BLE001
            self._active_wizard = None
            self._toast(f"无法打开生成向导：{exc}", "error")

    def _on_wizard_destroyed(self, event, wizard):
        if event.widget is wizard:
            if self._active_wizard is wizard:
                self._active_wizard = None

    def _create_from_wizard(self, source: dict, specs: list[dict], preset: str):
        try:
            ids = self.engine.create_slots(source, specs)
        except EngineError as exc:
            self._toast(str(exc), "error")
            return
        self._force_state_refresh()
        slots = {s["id"]: s for s in self.state["slots"]}
        pending = [sid for sid in ids if slots.get(sid, {}).get("status") == "provisioning"]
        waiting = [sid for sid in ids if slots.get(sid, {}).get("status") == "needs_setup"]
        if pending:
            self._run_async(
                "准备隔离环境",
                lambda: self._prepare_many(pending),
                on_done=self._on_created_prepared,
            )
        elif waiting:
            self._toast("已登记客户端；系统级槽位待配置，请在「虚拟机模板」登记模板", "warn")
        else:
            self._toast("已生成隔离客户端", "success")

    def _prepare_many(self, ids: list[str]) -> dict:
        ok = 0
        errors = []
        for sid in ids:
            try:
                self.engine.prepare_slot(sid)
                ok += 1
            except Exception as exc:  # noqa: BLE001
                errors.append((sid, str(exc)))
        return {"ok": ok, "errors": errors, "total": len(ids)}

    def _on_created_prepared(self, result: dict):
        if result["errors"]:
            _, first = result["errors"][0]
            self._toast(f"已生成 {result['total']} 个客户端，但 {len(result['errors'])} 个准备失败：{elide_end(first, 40)}", "warn")
        else:
            self._toast(f"已生成 {result['ok']} 个隔离客户端，隔离环境就绪", "success")

    # ------------------------------------------------------------------ 槽位卡片与操作
    def _render_dashboard_slots(self):
        grid = getattr(self, "slots_grid", None)
        if grid is None:
            return
        slots = self.state.get("slots", [])
        ids = {slot["id"] for slot in slots}
        members = {n.get("slot_id") for n in self._canvas_nodes()}
        for sid in self._slot_cards.keys() - ids:
            self._slot_cards.pop(sid)[1].destroy()
        l2n = sum(1 for s in slots if s["tier"] == TIER_L2)
        l3n = len(slots) - l2n
        count = f"{len(slots)} 个客户端 · L2 × {l2n} · L3 × {l3n}" if slots else "尚未创建客户端"
        if self.slots_count_lbl.cget("text") != count:
            self.slots_count_lbl.configure(text=count)
        if not slots:
            if self._empty_slot is not None:
                return
            self._empty_slot = empty = card(grid)
            empty.grid(row=0, column=0, columnspan=2, sticky="ew", padx=8, pady=4)
            holder = flat_frame(empty)
            holder.pack(fill="x", padx=24, pady=30)
            label(holder, "还没有隔离客户端", 15, "bold", anchor="w").pack(anchor="w")
            label(
                holder,
                "拖入 WorkBuddy 或 Codex 安装目录 / 桌面快捷方式，选择两个槽位各自的隔离级别即可生成；"
                "停止客户端时会自动加密保存该账号的登录信息。",
                12,
                color=T.TEXT2,
                anchor="w",
            ).pack(anchor="w", pady=(6, 0))
            return
        if self._empty_slot is not None:
            self._empty_slot.destroy()
            self._empty_slot = None
        for idx, slot in enumerate(slots):
            sid = slot["id"]
            toggle = self._slot_desktop_toggle(slot)
            # 仅结构或固定字段变化才重建。启停阶段就地更新按钮与状态。
            sig = (tuple(slot.get(k) for k in ("letter", "label", "tier", "app_name", "isolation_id",
                                               "l2", "l3", "login", "last_error")), sid in members)
            live = (slot["status"], toggle[0] if toggle else None)
            old = self._slot_cards.get(sid)
            if old and old[0] == sig:
                card_widget = old[1]
                if old[3] != live:
                    self._update_slot_actions(card_widget, slot, toggle)
                    self._slot_cards[sid] = (sig, card_widget, idx, live)
                if idx == old[2]:
                    continue
            else:
                card_widget = self._build_slot_card(grid, slot)
                if old:
                    old[1].destroy()
            self._slot_cards[sid] = (sig, card_widget, idx, live)
            card_widget.grid(
                row=idx // 2,
                column=idx % 2,
                sticky="nsew",
                padx=8,
                pady=8,
            )

    def _build_slot_card(self, parent, slot: dict):
        tier = TIER_META[slot["tier"]]
        color = slot_color(slot.get("letter", "A"))
        status = STATUS_META.get(slot["status"], STATUS_META["ready"])
        c = card(parent)
        inner = flat_frame(c)
        inner.pack(fill="both", expand=True, padx=20, pady=18)

        top = flat_frame(inner)
        top.pack(fill="x")
        ctk.CTkLabel(
            top,
            text=slot.get("letter", "A"),
            width=46,
            height=46,
            corner_radius=12,
            fg_color=color["soft"],
            text_color=color["text"],
            font=T.font(20, "bold"),
        ).pack(side="left")
        tbox = flat_frame(top)
        tbox.pack(side="left", padx=(12, 8), fill="x", expand=True)
        label(tbox, elide_end(slot["label"], 26), 16, "bold", anchor="w").pack(anchor="w")
        label(tbox, f"{tier['badge']} · {slot.get('app_name', '')}", 11, color=tier["color"], anchor="w").pack(
            anchor="w", pady=(3, 0)
        )
        c.status_pill = pill(top, f"● {status['label']}", status["bg"], status["fg"], padx=10, pady=4)
        c.status_pill.pack(side="right", anchor="n")

        if slot["tier"] == TIER_L2:
            desc = "独立 Windows 用户、独立程序副本与数据目录，轻量运行"
            login = slot.get("login") or {}
            login_text = (
                f"已加密保存 · {login.get('files', 0)} 项" if login.get("saved_at") else "关闭客户端时自动加密保存"
            )
            rows = [
                ("隔离用户", (slot.get("l2") or {}).get("user", "—")),
                ("程序副本", (slot.get("l2") or {}).get("install_dir", "—")),
                ("数据目录", (slot.get("l2") or {}).get("data_dir", "—")),
                ("登录态", login_text),
            ]
        else:
            desc = "独立 VirtualBox 虚拟机、独立磁盘与内核，完整系统边界"
            l3 = slot.get("l3") or {}
            rows = [
                ("虚拟机", l3.get("vm_name", "—")),
                ("系统模板", l3.get("template") or "尚未绑定"),
                ("虚拟磁盘", l3.get("vm_dir", "—")),
            ]
        label(inner, desc, 12, color=T.TEXT2, anchor="w").pack(anchor="w", pady=(12, 0))

        box = ctk.CTkFrame(inner, fg_color=T.SURFACE_ALT, corner_radius=10, border_width=1, border_color="#EDF1F7")
        box.pack(fill="x", pady=(12, 0))
        grid = flat_frame(box)
        grid.pack(fill="x", padx=12, pady=9)
        grid.grid_columnconfigure(1, weight=1)
        for i, (key, value) in enumerate(rows):
            label(grid, key, 11, color=T.MUTED, anchor="w").grid(row=i, column=0, sticky="w", padx=(0, 10), pady=3)
            ctk.CTkLabel(
                grid,
                text=elide_mid(value, 40),
                font=T.mono(11),
                text_color=T.TEXT,
                anchor="w",
            ).grid(row=i, column=1, sticky="w", pady=3)

        if slot.get("last_error"):
            label(
                inner,
                "最近错误：" + elide_end(slot["last_error"], 68),
                11,
                color=T.DANGER_FG,
                anchor="w",
                justify="left",
                wraplength=380,
            ).pack(anchor="w", pady=(8, 0))

        foot = flat_frame(inner)
        foot.pack(fill="x", pady=(12, 0))
        label(foot, f"隔离指纹  {slot['isolation_id']}", 10, color=T.MUTED).pack(side="left")

        actions = flat_frame(inner)
        actions.pack(fill="x", pady=(12, 0))
        c.actions_parent = inner
        c.desktop_button = None
        self._update_desktop_button(c, self._slot_desktop_toggle(slot))
        text, kind, command, enabled = self._primary_action(slot)
        btn = button(actions, text, command, kind=kind, height=36)
        btn.pack(side="left", fill="x", expand=True)
        if not enabled:
            btn.configure(state="disabled", fg_color="#D9E1ED", hover_color="#D9E1ED", text_color="#6C7C93")
        button(
            actions,
            "详情",
            lambda sid=slot["id"]: self._open_detail(sid),
            kind="secondary",
            height=36,
            width=62,
        ).pack(side="left", padx=(8, 0))
        if self._node_for_slot(slot["id"]) is not None:
            canvas_btn = button(
                actions,
                "画布中",
                lambda sid=slot["id"]: self._show_slot_on_canvas(sid),
                kind="secondary",
                height=36,
                width=66,
            )
        else:
            canvas_btn = button(
                actions,
                "加入画布",
                lambda sid=slot["id"]: self._add_slot_to_canvas(sid),
                kind="secondary",
                height=36,
                width=66,
            )
        canvas_btn.pack(side="left", padx=(2, 0))
        busy = slot["status"] in ("provisioning", "starting", "stopping")
        rm = button(
            actions,
            "移除",
            lambda sid=slot["id"]: self._confirm_remove(sid),
            kind="danger",
            height=36,
            width=58,
        )
        rm.pack(side="left", padx=(2, 0))
        if busy:
            rm.configure(state="disabled", text_color="#B7C2D3")
        c.primary_button, c.remove_button = btn, rm
        return c

    @staticmethod
    def _update_desktop_button(c, toggle):
        if toggle:
            text, cmd = toggle
            if c.desktop_button is None:
                c.desktop_button = button(c.actions_parent, text, cmd, kind="secondary", height=34)
            else:
                c.desktop_button.configure(text=text, command=cmd)
            c.desktop_button.pack(fill="x", pady=(10, 0))
        elif c.desktop_button is not None:
            c.desktop_button.pack_forget()

    def _update_slot_actions(self, c, slot, toggle):
        status = STATUS_META.get(slot["status"], STATUS_META["ready"])
        c.status_pill.configure(fg_color=status["bg"])
        c.status_pill._label.configure(text=f"● {status['label']}", text_color=status["fg"])
        text, kind, command, enabled = self._primary_action(slot)
        c.primary_button.configure(text=text, command=command)
        apply_button_style(c.primary_button, kind)
        if not enabled:
            c.primary_button.configure(state="disabled", fg_color="#D9E1ED",
                                       hover_color="#D9E1ED", text_color="#6C7C93")
        if slot["status"] in ("provisioning", "starting", "stopping"):
            c.remove_button.configure(state="disabled", text_color="#B7C2D3")
        else:
            apply_button_style(c.remove_button, "danger")
        self._update_desktop_button(c, toggle)

    def _slot_desktop_toggle(self, slot: dict):
        """运行中的 L2 槽位：在画布/全局隐藏规则下提供临时主桌面/隐藏桌面切换按钮。"""
        if slot.get("tier") != TIER_L2 or slot.get("status") != "running":
            return None
        sid = slot["id"]
        is_hidden = bool(slot.get("hidden"))
        in_canvas = self._node_for_slot(sid) is not None
        mode = self._hidden_mode()
        if is_hidden:
            return ("临时显示到主桌面", lambda: self._toggle_slot_desktop(sid, True))
        if mode == HIDDEN_MODE_ALL or (mode == HIDDEN_MODE_CANVAS and in_canvas):
            return ("切回隐藏桌面", lambda: self._toggle_slot_desktop(sid, False))
        return None

    def _hidden_mode(self) -> str:
        """当前隐藏桌面模式（来自最新状态快照）：off / canvas / all。"""
        settings = self.state.get("settings") or {}
        mode = str(settings.get("hidden_mode") or "").strip().lower()
        if mode in VALID_HIDDEN_MODES:
            return mode
        return HIDDEN_MODE_ALL if settings.get("hidden_desktop") is True else HIDDEN_MODE_CANVAS

    def _begin_desktop_switch(self) -> bool:
        if getattr(self, "_desk_switch_busy", False):
            self._toast("正在切换显示桌面，请稍候…", "info")
            return False
        self._desk_switch_busy = True
        return True

    def _end_desktop_switch(self):
        self._desk_switch_busy = False

    def _poll_hidden_watch(self):
        try:
            if (not self.demo and self._hidden_mode() != HIDDEN_MODE_OFF and not self._hidden_watch_running
                    and not self._desk_switch_busy and any(n.get("window") for n in self._canvas_nodes())):
                self._hidden_watch_running = True

                def worker():
                    try:
                        self.engine.rehide_visible_canvas_windows()
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        self._hidden_watch_running = False

                threading.Thread(target=worker, daemon=True, name="buddydock-hidden-watch").start()
        finally:
            try:
                self.root.after(2200, self._poll_hidden_watch)
            except Exception:  # noqa: BLE001
                pass

    def _toggle_slot_desktop(self, slot_id: str, visible: bool):
        if not self._begin_desktop_switch():
            return

        def done(slot):
            self._end_desktop_switch()
            if visible:
                self._toast(
                    f"已临时显示「{slot.get('label', '软件')}」到主桌面；停止后重新启动会恢复自动隐藏",
                    "success",
                )
            else:
                self._toast(f"已切回隐藏桌面「{slot.get('label', '软件')}」：窗口不显示也不抢前台", "success")

        def fail(exc):
            self._end_desktop_switch()
            self._toast(f"切换显示桌面失败：{exc}", "error")

        self._run_async(
            "切换显示桌面",
            lambda: self.engine.set_slot_desktop_visible(slot_id, visible),
            on_done=done,
            on_error=fail,
        )

    def _primary_action(self, slot: dict):
        st = slot["status"]
        sid = slot["id"]
        if st == "ready":
            return ("启动", "primary", lambda: self._launch_slot(sid), True)
        if st == "running":
            return ("停止", "dark", lambda: self._stop_slot(sid), True)
        if st in ("needs_setup", "error"):
            return ("准备隔离环境", "amber", lambda: self._prepare_slot(sid), True)
        return ("处理中…", "secondary", lambda: None, False)

    def _slot(self, slot_id: str):
        for slot in self.state.get("slots", []):
            if slot["id"] == slot_id:
                return slot
        return None

    def _launch_slot(self, slot_id: str):
        def done(slot):
            login = slot.get("login") or {}
            if login.get("last_error"):
                self._toast("已启动，但登录信息恢复失败，请查看运行日志", "warn")
                return
            restored = "，已恢复上次保存的登录信息" if login.get("restored_at") else ""
            self._toast(f"已启动「{slot['label']}」{restored}", "success")

        self._run_async(
            "启动客户端",
            lambda: self.engine.launch_slot(slot_id),
            on_done=done,
        )

    def _stop_slot(self, slot_id: str):
        def done(slot):
            login = slot.get("login") or {}
            if login.get("last_error"):
                self._toast("已停止，但登录信息保存失败，请查看运行日志", "warn")
            elif login.get("saved_at"):
                self._toast(f"已停止「{slot['label']}」，并加密保存登录信息（{login.get('files', 0)} 项）", "success")
            else:
                self._toast(f"已停止「{slot['label']}」", "success")

        self._run_async(
            "停止客户端",
            lambda: self.engine.stop_slot(slot_id),
            on_done=done,
        )

    def _prepare_slot(self, slot_id: str):
        slot = self._slot(slot_id)
        if slot is None:
            self._toast("客户端不存在", "warn")
            return
        if slot["tier"] == TIER_L3:
            env = self.env
            if env["l3"].get("pending"):
                self._toast("正在检测运行环境，请稍候再试", "info")
                return
            if not env["l3"]["available"]:
                self._toast("未检测到 VirtualBox，请先完成系统级隔离环境配置", "warn")
                self._switch_view("templates")
                return
            if not env["l3"]["templates"]:
                self._toast("请先在「虚拟机模板」登记可用的 L3 模板", "warn")
                self._switch_view("templates")
                return
        self._run_async(
            "准备隔离环境",
            lambda: self.engine.prepare_slot(slot_id),
            on_done=lambda s: self._toast(f"「{s['label']}」隔离环境已就绪", "success"),
        )

    def _open_detail(self, slot_id: str):
        slot = self._slot(slot_id)
        if slot is None:
            return
        try:
            self._active_dialog = SlotDetailDialog(self, slot)
        except Exception as exc:  # noqa: BLE001
            self._toast(f"无法打开详情：{exc}", "error")

    def _confirm_remove(self, slot_id: str):
        slot = self._slot(slot_id)
        if slot is None:
            return
        if slot["tier"] == TIER_L2:
            body = (
                "将停止该槽位的隔离进程，并删除专用 Windows 本地用户、程序副本、DPAPI 凭据与用户配置目录。"
                "其他槽位和官方安装目录不受影响。此操作不可撤销。"
            )
        else:
            body = "将关闭并删除该槽位克隆出的虚拟机，登记的系统级模板不受影响。此操作不可撤销。"
        try:
            self._active_dialog = ConfirmDialog(
                self,
                title="移除隔离客户端",
                heading=f"移除「{slot['label']}」？",
                body=body,
                confirm_text="确认移除",
                danger=True,
                on_confirm=lambda sid=slot_id: self._remove_slot(sid),
            )
        except Exception as exc:  # noqa: BLE001
            self._toast(f"无法打开确认窗口：{exc}", "error")

    def _remove_slot(self, slot_id: str):
        self._run_async(
            "移除客户端",
            lambda: self.engine.remove_slot(slot_id),
            on_done=lambda slot: self._toast(f"已移除「{slot['label']}」并清理隔离环境", "success"),
        )

    def _open_folder(self, path: str):
        if self.demo and not os.path.isdir(path):
            self._toast("演示模式：隔离目录为模拟路径，尚未实际创建", "warn")
            return
        if not path or not os.path.isdir(path):
            self._toast(f"目录尚未创建：{elide_mid(path, 50)}", "warn")
            return
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            self._toast(f"无法打开目录：{exc}", "error")

    # ------------------------------------------------------------------ 协作画布（自动 MCP 链接）
    def _canvas_nodes(self) -> list[dict]:
        canvas = self.state.get("canvas") or {}
        nodes = canvas.get("nodes") if isinstance(canvas, dict) else None
        return nodes if isinstance(nodes, list) else []

    def _slot_map(self) -> dict:
        from core import external, hidden_desktop
        result = {s["id"]: s for s in self.state.get("slots", [])}
        for w in external.targets(self.state):
            hidden_ready = bool(hidden_desktop.slot_endpoint(w)) and w.get("status") == "running"
            result[w["id"]] = w if (hidden_ready or external.valid(w)) else dict(w, status="已断开")
        return result

    def _node_for_slot(self, slot_id: str):
        for node in self._canvas_nodes():
            if node.get("slot_id") == slot_id:
                return node
        return None

    def _canvas_node(self, node_id: str):
        for node in self._canvas_nodes():
            if node.get("id") == node_id:
                return node
        return None

    def _build_canvas(self):
        view = self.views["canvas"]
        wrap = flat_frame(view)
        wrap.pack(fill="both", expand=True, padx=28, pady=(4, 20))

        top = card(wrap)
        top.pack(fill="x", pady=(0, 12))
        ti = flat_frame(top)
        ti.pack(fill="x", padx=20, pady=14)
        right = flat_frame(ti)
        right.pack(side="right", padx=(12, 0))
        left = flat_frame(ti)
        left.pack(side="left", fill="x", expand=True)
        row = flat_frame(left)
        row.pack(anchor="w")
        label(row, "MCP 自动联动画布", 15, "bold").pack(side="left")
        self._canvas_mcp_pill_holder = flat_frame(row)
        self._canvas_mcp_pill_holder.pack(side="left", padx=(10, 0))
        label(
            left,
            "加入画布会自动绑定 MCP 并启动本机中转。\n开启「允许 AI 操控」后，Agent 可点击和输入。",
            12,
            color=T.TEXT2,
            justify="left",
            anchor="w",
        ).pack(anchor="w", pady=(5, 0))
        button(right, "急停 AI 操控", self._disable_all_canvas_control, kind="danger", height=34, width=104).pack(side="left")
        button(right, "复制 MCP 配置", self._copy_mcp_config, kind="secondary", height=34, width=112).pack(side="left", padx=(8, 0))
        self._canvas_bridge_btn = button(
            right, "启动 HTTP 中转", self._canvas_toggle_bridge, kind="primary", height=34, width=122
        )
        self._canvas_bridge_btn.pack(side="left", padx=(8, 0))

        split = flat_frame(wrap)
        split.pack(fill="both", expand=True)
        split.grid_columnconfigure(0, weight=1)
        split.grid_columnconfigure(1, weight=0)
        split.grid_rowconfigure(0, weight=1)

        canvas_card = ctk.CTkFrame(
            split, fg_color=T.SURFACE, corner_radius=14, border_width=1, border_color=T.BORDER
        )
        canvas_card.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        canvas_card.grid_rowconfigure(0, weight=1)
        canvas_card.grid_columnconfigure(0, weight=1)
        self._canvas_widget = tk.Canvas(canvas_card, bg="#F7F9FC", highlightthickness=0, bd=0, height=480)
        self._node_font = tkfont.Font(root=self.root, family=T.FONT_UI, size=-13, weight="bold")
        self._canvas_widget.grid(row=0, column=0, sticky="nsew", padx=2, pady=2)
        self._canvas_widget.bind("<Configure>", lambda _e: self._draw_canvas())
        self._canvas_widget.bind("<Button-1>", self._on_canvas_click)
        self._canvas_widget.bind("<B1-Motion>", self._on_canvas_drag)
        self._canvas_widget.bind("<ButtonRelease-1>", self._on_canvas_release)
        self._canvas_widget.bind("<Motion>", self._on_canvas_motion)

        self._canvas_side = ctk.CTkScrollableFrame(
            split,
            width=292,
            fg_color=T.SURFACE,
            corner_radius=14,
            border_width=1,
            border_color=T.BORDER,
            scrollbar_button_color="#D3DAE6",
            scrollbar_button_hover_color="#B7C1D1",
        )
        self._canvas_side.grid(row=0, column=1, sticky="nsew")

    def _rr(self, canvas, x1, y1, x2, y2, r, **kwargs):
        r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
        points = [
            x1 + r, y1,
            x2 - r, y1,
            x2, y1,
            x2, y1 + r,
            x2, y2 - r,
            x2, y2,
            x2 - r, y2,
            x1 + r, y2,
            x1, y2,
            x1, y2 - r,
            x1, y1 + r,
            x1, y1,
        ]
        return canvas.create_polygon(points, smooth=True, splinesteps=16, **kwargs)

    def _draw_canvas(self):
        canvas = getattr(self, "_canvas_widget", None)
        if canvas is None:
            return
        try:
            canvas.delete("all")
            w = canvas.winfo_width()
            h = canvas.winfo_height()
        except Exception:  # noqa: BLE001
            return
        if w < 120 or h < 120:
            return
        self._canvas_parts.clear()
        for gx in range(0, w, 32):
            canvas.create_line(gx, 0, gx, h, fill="#EEF2F8")
        for gy in range(0, h, 32):
            canvas.create_line(0, gy, w, gy, fill="#EEF2F8")

        nodes = self._canvas_nodes()
        slot_map = self._slot_map()
        bridge_running = self._bridge_server is not None and self._bridge_server.running
        node_w, node_h = 200, 84
        hub_w, hub_h = 184, 68
        hub_cx, hub_cy = w * 0.5, h * 0.5
        hub_box = (hub_cx - hub_w / 2, hub_cy - hub_h / 2, hub_cx + hub_w / 2, hub_cy + hub_h / 2)
        self._canvas_hit_hub = hub_box
        self._canvas_hit_nodes = []

        positions: dict[str, tuple[float, float]] = {}
        for node in nodes:
            try:
                fx = float(node.get("x", 0.5))
                fy = float(node.get("y", 0.5))
            except (TypeError, ValueError):
                fx, fy = 0.5, 0.5
            drag = self._canvas_drag
            if drag and drag["node_id"] == node["id"] and drag["moved"]:
                fx, fy = drag["pos"]
            lo_x, lo_y = node_w / 2 + 10, node_h / 2 + 10
            hi_x = max(lo_x, w - node_w / 2 - 10)
            hi_y = max(lo_y, h - node_h / 2 - 10)
            positions[node["id"]] = (min(max(fx * w, lo_x), hi_x), min(max(fy * h, lo_y), hi_y))

        for node in nodes:
            cx, cy = positions[node["id"]]
            slot = slot_map.get(node.get("slot_id"))
            linked = bool((node.get("mcp") or {}).get("linked")) and (slot or {}).get("status") != "已断开" and slot is not None
            edge_color = "#58B98A" if linked else "#C3CEDF"
            part = len(self._canvas_parts)
            tag, badge = f"card{part}", f"edge{part}"
            line = canvas.create_line(hub_cx, hub_cy, cx, cy, fill=edge_color, width=2)
            self._canvas_parts[node["id"]] = (tag, badge, line, part)
            mx = hub_cx + (cx - hub_cx) * 0.56
            my = hub_cy + (cy - hub_cy) * 0.56
            self._rr(canvas, mx - 22, my - 9, mx + 22, my + 9, 8, tags=badge, fill=T.SUCCESS_BG if linked else T.NEUTRAL_BG, outline="")
            canvas.create_text(
                mx,
                my,
                text="MCP", tags=badge,
                font=("Microsoft YaHei UI", 8, "bold"),
                fill=T.SUCCESS_FG if linked else T.TEXT2,
            )

        hub_selected = self._canvas_selected == "hub"
        self._rr(
            canvas,
            hub_box[0],
            hub_box[1],
            hub_box[2],
            hub_box[3],
            16,
            fill="#0C1526",
            outline="#7FA2FF" if hub_selected else "#2F5BEA",
            width=2,
        )
        canvas.create_oval(hub_box[0] + 18, hub_box[1] + 17, hub_box[0] + 30, hub_box[1] + 29, fill="#34D399", outline="")
        canvas.create_text(
            hub_box[0] + 38,
            hub_box[1] + 23,
            text="MCP HUB",
            anchor="w",
            font=("Microsoft YaHei UI", 12, "bold"),
            fill="#FFFFFF",
        )
        canvas.create_text(
            hub_cx,
            hub_box[1] + 48,
            text="Bridge · HTTP 运行中" if bridge_running else "Bridge · stdio 就绪",
            font=("Microsoft YaHei UI", 9),
            fill="#9EACC5",
        )

        for node in nodes:
            cx, cy = positions[node["id"]]
            tag = self._canvas_parts[node["id"]][0]
            x1, y1, x2, y2 = cx - node_w / 2, cy - node_h / 2, cx + node_w / 2, cy + node_h / 2
            slot = slot_map.get(node.get("slot_id"))
            color = slot_color(node.get("letter", "A"))
            selected = self._canvas_selected == node["id"]
            linked = bool((node.get("mcp") or {}).get("linked")) and (slot or {}).get("status") != "已断开"
            border = T.ACCENT if selected else ("#C9E8D5" if slot and linked else "#DCE4F0")
            self._rr(canvas, x1, y1, x2, y2, 14, tags=tag, fill="#FFFFFF", outline=border, width=2 if selected else 1)
            self._rr(canvas, x1, y1 + 12, x1 + 5, y2 - 12, 2, tags=tag, fill=color["main"], outline="")
            self._rr(canvas, x1 + 14, y1 + 12, x1 + 46, y1 + 44, 9, tags=tag, fill=color["soft"], outline="")
            canvas.create_text(
                x1 + 30,
                y1 + 28,
                tags=tag,
                text=node.get("letter", "A"),
                font=("Microsoft YaHei UI", 14, "bold"),
                fill=color["text"],
            )
            title = str(node.get("label") or "未命名软件").replace("\n", " ")[:80]
            if self._node_font.measure(title) > 136:
                # 保留末尾账号标识。按实际字体宽度裁切，兼容中英文混排。
                for limit in range(min(len(title) - 1, 28), 1, -1):
                    short = elide_mid(title, limit)
                    if self._node_font.measure(short) <= 136:
                        title = short
                        break
            canvas.create_text(
                x1 + 54,
                y1 + 13,
                tags=tag,
                text=title,
                anchor="nw",
                font=self._node_font,
                fill=T.TEXT,
            )
            if slot:
                status_meta = STATUS_META.get(slot.get("status"), {"label": slot.get("status", "未知"), "fg": T.MUTED})
                meta_text = f"{node.get('tier', '')} · {status_meta['label']}"
                meta_color = status_meta["fg"]
            else:
                meta_text = f"{node.get('tier', '')} · 槽位已移除"
                meta_color = T.DANGER_FG
            canvas.create_text(
                x1 + 54,
                y1 + 37,
                tags=tag,
                text=meta_text,
                anchor="nw",
                font=("Microsoft YaHei UI", 9),
                fill=meta_color,
            )
            if linked and slot:
                pill_text, pill_bg, pill_fg = "● MCP 已连接", T.SUCCESS_BG, T.SUCCESS_FG
            elif not slot:
                pill_text, pill_bg, pill_fg = "● 槽位已移除", T.DANGER_BG, T.DANGER_FG
            else:
                pill_text, pill_bg, pill_fg = "● MCP 待连接", T.WARN_BG, T.WARN_FG
            self._rr(canvas, x1 + 14, y2 - 28, x1 + 111, y2 - 9, 9, tags=tag, fill=pill_bg, outline="")
            canvas.create_text(
                x1 + 62,
                y2 - 18,
                tags=tag,
                text=pill_text,
                font=("Microsoft YaHei UI", 8, "bold"),
                fill=pill_fg,
            )
            canvas.create_text(
                x2 - 10,
                y2 - 18,
                tags=tag,
                text=f"#{node.get('id', '')}",
                anchor="e",
                font=("Consolas", 8),
                fill=T.MUTED,
            )
            self._canvas_hit_nodes.append((node["id"], x1, y1, x2, y2))

    def _hit_canvas(self, x, y):
        hub = self._canvas_hit_hub
        if hub:
            x1, y1, x2, y2 = hub
            if x1 <= x <= x2 and y1 <= y <= y2:
                return "hub"
        for node_id, x1, y1, x2, y2 in reversed(self._canvas_hit_nodes):
            if x1 <= x <= x2 and y1 <= y <= y2:
                return node_id
        return None

    def _on_canvas_motion(self, event):
        hit = self._hit_canvas(event.x, event.y)
        cursor = "fleur" if hit and hit != "hub" else ("hand2" if hit == "hub" else "")
        if getattr(self, "_canvas_cursor", None) == cursor:
            return
        self._canvas_cursor = cursor
        try:
            self._canvas_widget.configure(cursor=cursor)
        except Exception:  # noqa: BLE001
            pass

    def _on_canvas_click(self, event):
        hit = self._hit_canvas(event.x, event.y)
        self._canvas_selected = hit
        self._canvas_drag = None
        if hit and hit != "hub":
            node = self._canvas_node(hit)
            if node is not None:
                self._canvas_drag = {
                    "node_id": hit,
                    "start_px": event.x,
                    "start_py": event.y,
                    "orig_x": float(node.get("x", 0.5)),
                    "orig_y": float(node.get("y", 0.5)),
                    "moved": False,
                }
        self._draw_canvas()
        self._render_canvas_side()

    def _on_canvas_drag(self, event):
        drag = self._canvas_drag
        if not drag or not self._canvas_widget:
            return
        drag["pointer"] = (event.x, event.y)
        if "frame" not in drag:
            drag["frame"] = self.root.after_idle(self._move_drag_preview)

    def _move_drag_preview(self):
        drag = self._canvas_drag
        if not drag:
            return
        drag.pop("frame", None)
        x, y = drag["pointer"]
        w = max(self._canvas_widget.winfo_width(), 200)
        h = max(self._canvas_widget.winfo_height(), 200)
        dx = (x - drag["start_px"]) / w
        dy = (y - drag["start_py"]) / h
        nx = round(min(0.97, max(0.03, drag["orig_x"] + dx)), 4)
        ny = round(min(0.97, max(0.03, drag["orig_y"] + dy)), 4)
        if not drag["moved"] and abs(x - drag["start_px"]) + abs(y - drag["start_py"]) <= 3:
            return
        parts = self._canvas_parts.get(drag["node_id"])
        if not parts:
            return
        drag.update(moved=True, pos=(nx, ny))
        # 只移动选中的卡片、连线和标记。保持其余图元、窗口检测结果及绘制次序。
        tag, badge, line, idx = parts
        nid, x1, y1, x2, y2 = self._canvas_hit_nodes[idx]
        cx = min(max(nx*w, 110), max(110, w-110))
        cy = min(max(ny*h, 52), max(52, h-52))
        dx, dy = cx - (x1+x2)/2, cy - (y1+y2)/2
        if not dx and not dy:
            return
        canvas = self._canvas_widget
        canvas.move(tag, dx, dy)
        canvas.move(badge, dx*0.56, dy*0.56)
        canvas.coords(line, w/2, h/2, cx, cy)
        self._canvas_hit_nodes[idx] = (nid, cx-100, cy-42, cx+100, cy+42)

    def _on_canvas_release(self, _event):
        drag = self._canvas_drag
        if drag and "frame" in drag:
            self.root.after_cancel(drag["frame"])
            self._move_drag_preview()
        self._canvas_drag = None
        if not drag or not drag["moved"] or not self._canvas_node(drag["node_id"]):
            return
        try:
            self.engine.move_canvas_node(drag["node_id"], *drag["pos"])
        except (OSError, EngineError) as exc:
            self._toast(str(exc), "error")
            self._draw_canvas()
            return
        self._force_state_refresh()

    def _select_canvas_node(self, node_id: str):
        self._canvas_selected = node_id
        self._draw_canvas()
        self._render_canvas_side()

    def _refresh_canvas_chrome(self):
        holder = getattr(self, "_canvas_mcp_pill_holder", None)
        running = bool(self._bridge_server and self._bridge_server.running)
        sig = (self._bridge_server.url if running else None, bool(self._canvas_nodes()))
        if sig == getattr(self, "_chrome_sig", None):
            return
        self._chrome_sig = sig
        if holder is not None:
            for child in holder.winfo_children():
                child.destroy()
            running = self._bridge_server is not None and self._bridge_server.running
            if running:
                pill(holder, f"HTTP 中转运行中 · {self._bridge_server.url}", T.SUCCESS_BG, T.SUCCESS_FG, padx=9, pady=3).pack(
                    side="left"
                )
            elif self._canvas_nodes():
                pill(holder, "MCP 已绑定 · HTTP 未启动", T.WARN_BG, T.WARN_FG, padx=9, pady=3).pack(side="left")
            else:
                pill(holder, "等待添加软件", T.NEUTRAL_BG, T.TEXT2, padx=9, pady=3).pack(side="left")
        btn = getattr(self, "_canvas_bridge_btn", None)
        if btn is not None:
            running = self._bridge_server is not None and self._bridge_server.running
            try:
                if running:
                    btn.configure(text="停止 HTTP 中转", fg_color="#111C31", hover_color="#1D2C46", text_color="#FFFFFF")
                else:
                    btn.configure(text="启动 HTTP 中转", fg_color=T.ACCENT, hover_color=T.ACCENT_HOVER, text_color="#FFFFFF")
            except Exception:  # noqa: BLE001
                pass

    def _refresh_canvas(self):
        if getattr(self, "_canvas_widget", None) is None:
            return
        self._canvas_sig = self._canvas_signature()
        self._refresh_canvas_chrome()
        self._draw_canvas()
        self._render_canvas_side()

    def _ensure_canvas_side(self, side):
        """侧栏骨架只构建一次，后续只就地更新文字/颜色，避免反复销毁重建 CTk 控件。"""
        if getattr(self, "_canvas_side_ref", None) is side:
            return
        self._canvas_side_ref = side
        self._side_rows_sig = None
        self._side_rows = {}
        self._side_rows_packed = True
        self._side_empty_packed = False
        self._side_avail_sig = None
        self._side_detail_shown = ""
        self._side_detail_sig = None
        self._side_detail_ctx = (None, None)

        self._side_connect_btn = button(side, "＋ 选择应用加入画布", self._choose_app, kind="primary", height=36)
        self._side_connect_btn.pack(fill="x", padx=14, pady=(14, 0))
        head = flat_frame(side)
        head.pack(fill="x", padx=16, pady=(16, 2))
        label(head, "画布概览", 13, "bold").pack(anchor="w")
        self._side_overview_lbl = label(side, "", 11, color=T.TEXT2, anchor="w")
        self._side_overview_lbl.pack(anchor="w", padx=16, pady=(0, 8))
        self._side_detail_holder = flat_frame(side)
        self._side_detail_holder.pack(fill="x")

        # 选中节点详情卡片：全部控件预先创建，切换选中时只改文字与显隐
        box = ctk.CTkFrame(
            self._side_detail_holder,
            fg_color="#F7F9FC",
            corner_radius=10,
            border_width=1,
            border_color="#E4E9F1",
        )
        self._side_detail_node_box = box
        inner = flat_frame(box)
        inner.pack(fill="x", padx=12, pady=10)
        self._side_detail_caption_lbl = label(inner, "已选软件", 10, "bold", T.MUTED, anchor="w")
        self._side_detail_name_lbl = label(inner, "", 14, "bold", anchor="w")
        self._side_detail_meta_lbl = label(inner, "", 10, color=T.TEXT2, anchor="w")
        self._side_detail_link_lbl = label(inner, "", 10, color=T.WARN_FG, anchor="w", justify="left", wraplength=238)
        self._side_detail_perm_row = flat_frame(inner)
        self._side_detail_perm_title = label(self._side_detail_perm_row, "AI 界面操控", 10, "bold", color=T.TEXT2)
        self._side_detail_perm_title.pack(side="left")
        self._side_detail_perm_state = label(self._side_detail_perm_row, "已关闭", 10, "bold", color=T.MUTED)
        self._side_detail_perm_state.pack(side="right")
        self._side_detail_perm_hint = label(inner, "", 10, color=T.TEXT2, anchor="w", justify="left", wraplength=238)
        self._side_detail_toggle_btn = button(inner, "允许 AI 操控", self._side_toggle_ai, kind="primary", height=30)
        self._side_detail_desk_btn = button(
            inner, "临时显示到主桌面", self._side_desktop_action, kind="secondary", height=30
        )
        self._side_desk_action = None
        self._side_detail_primary_btn = button(inner, "", self._side_primary_action, kind="secondary", height=32)
        self._side_detail_row2 = flat_frame(inner)
        self._side_detail_focus_btn = button(
            self._side_detail_row2, "聚焦窗口", self._side_focus_slot, kind="secondary", height=30, width=86
        )
        self._side_detail_focus_btn.pack(side="left", fill="x", expand=True)
        self._side_detail_copy_btn = button(
            self._side_detail_row2, "复制连接 ID", self._side_copy_slot_id, kind="secondary", height=30, width=86
        )
        self._side_detail_copy_btn.pack(side="left", padx=(6, 0), fill="x", expand=True)
        self._side_detail_remove_btn = button(inner, "移出画布", self._side_remove_selected, kind="danger", height=30)
        self._side_detail_pack_specs = [
            (self._side_detail_caption_lbl, {"anchor": "w"}),
            (self._side_detail_name_lbl, {"anchor": "w", "pady": (2, 0)}),
            (self._side_detail_meta_lbl, {"anchor": "w", "pady": (2, 0)}),
            (self._side_detail_link_lbl, {"anchor": "w", "pady": (6, 0)}),
            (self._side_detail_perm_row, {"fill": "x", "pady": (8, 0)}),
            (self._side_detail_perm_hint, {"anchor": "w", "pady": (2, 0)}),
            (self._side_detail_toggle_btn, {"fill": "x", "pady": (6, 0)}),
            (self._side_detail_desk_btn, {"fill": "x", "pady": (6, 0)}),
            (self._side_detail_primary_btn, {"fill": "x", "pady": (8, 0)}),
            (self._side_detail_row2, {"fill": "x", "pady": (6, 0)}),
            (self._side_detail_remove_btn, {"fill": "x", "pady": (6, 0)}),
        ]

        # MCP HUB 详情卡片（静态内容，预创建）
        hub_box = ctk.CTkFrame(self._side_detail_holder, fg_color="#0C1526", corner_radius=10)
        self._side_detail_hub_box = hub_box
        hub_inner = flat_frame(hub_box)
        hub_inner.pack(fill="x", padx=12, pady=10)
        label(hub_inner, "MCP HUB · BuddyDock Bridge", 12, "bold", "#FFFFFF").pack(anchor="w")
        label(hub_inner, "stdio: BuddyDockBridge.exe --mcp", 10, color="#9EACC5", anchor="w").pack(anchor="w", pady=(4, 0))
        label(hub_inner, f"HTTP: http://127.0.0.1:{DEFAULT_HTTP_PORT}", 10, color="#9EACC5", anchor="w").pack(
            anchor="w", pady=(2, 0)
        )
        label(hub_inner, f"工具: {len(TOOL_NAMES)} 个（画布 / 界面 / 协作）", 10, color="#9EACC5", anchor="w").pack(anchor="w", pady=(2, 0))

        sec = flat_frame(side)
        sec.pack(fill="x", padx=16, pady=(6, 4))
        self._side_sec_lbl = label(sec, "", 12, "bold")
        self._side_sec_lbl.pack(anchor="w")
        self._side_empty_lbl = label(
            side,
            "还没有软件。点击上方「选择应用加入画布」，可从运行中的窗口或已安装的应用里选择；加入时会自动生成 MCP 绑定并启动 HTTP 中转。",
            11,
            color=T.TEXT2,
            anchor="w",
            justify="left",
            wraplength=244,
        )
        self._side_rows_holder = flat_frame(side)
        self._side_rows_holder.pack(fill="x")

        sec2 = flat_frame(side)
        sec2.pack(fill="x", padx=16, pady=(12, 4))
        self._side_sec2_lbl = label(sec2, "", 12, "bold")
        self._side_sec2_lbl.pack(anchor="w")
        self._side_avail_empty_lbl = label(side, "", 11, color=T.MUTED, anchor="w", justify="left", wraplength=244)
        self._side_avail_holder = flat_frame(side)
        self._side_avail_holder.pack(fill="x")
        self._side_avail_note = label(side, "加入即自动链接 MCP", 10, color=T.SUCCESS_FG, anchor="w")

    def _rebuild_canvas_side_rows(self, nodes):
        holder = self._side_rows_holder
        for child in holder.winfo_children():
            child.destroy()
        self._side_rows = {}
        for node in nodes:
            row = ctk.CTkFrame(holder, fg_color="#F7F9FC", corner_radius=9, border_width=1, border_color="#EDF1F7")
            row.pack(fill="x", padx=12, pady=3)
            inner = flat_frame(row)
            inner.pack(fill="x", padx=10, pady=7)
            top = flat_frame(inner)
            top.pack(fill="x")
            name_lbl = label(top, elide_end(node.get("label") or "未命名软件", 16), 11, "bold", anchor="w")
            name_lbl.pack(side="left", fill="x", expand=True)
            button(
                top,
                "选中",
                lambda nid=node["id"]: self._select_canvas_node(nid),
                kind="ghost",
                height=24,
                width=42,
                font=T.font(10, "bold"),
            ).pack(side="right")
            sub_lbl = label(inner, "", 10, color=T.TEXT2, anchor="w")
            sub_lbl.pack(anchor="w", pady=(3, 0))
            self._side_rows[node["id"]] = {"row": row, "name": name_lbl, "sub": sub_lbl}

    def _rebuild_canvas_side_avail(self, available):
        holder = self._side_avail_holder
        for child in holder.winfo_children():
            child.destroy()
        for slot in available:
            row = ctk.CTkFrame(holder, fg_color="#FFFFFF", corner_radius=9, border_width=1, border_color="#EDF1F7")
            row.pack(fill="x", padx=12, pady=3)
            inner = flat_frame(row)
            inner.pack(fill="x", padx=10, pady=7)
            label(inner, elide_end(slot.get("label", ""), 18), 11, "bold", anchor="w").pack(anchor="w")
            sub = flat_frame(inner)
            sub.pack(fill="x", pady=(4, 0))
            st = STATUS_META.get(slot.get("status"), {"label": slot.get("status", "未知")})
            label(sub, f"{slot.get('tier', '')} · {st['label']}", 10, color=T.MUTED).pack(side="left")
            button(
                sub,
                "+ 加入画布",
                lambda sid=slot["id"]: self._add_slot_to_canvas(sid),
                kind="primary",
                height=26,
                width=84,
                font=T.font(10, "bold"),
            ).pack(side="right")

    def _update_canvas_side_detail(self, slot_map):
        selected = self._canvas_selected
        node = self._canvas_node(selected) if selected and selected != "hub" else None
        want = "hub" if selected == "hub" else ("node" if node is not None else "")
        hub_box = self._side_detail_hub_box
        box = self._side_detail_node_box
        if want == "":
            if self._side_detail_shown != "":
                hub_box.pack_forget()
                box.pack_forget()
                self._side_detail_shown = ""
            self._side_detail_ctx = (None, None)
            self._side_detail_sig = None
            return
        if want == "hub":
            if self._side_detail_shown != "hub":
                box.pack_forget()
                hub_box.pack(fill="x", padx=14, pady=(0, 10))
                self._side_detail_shown = "hub"
                self._side_detail_sig = None
            self._side_detail_ctx = (None, None)
            return

        slot = slot_map.get(node.get("slot_id"))
        self._side_detail_ctx = (node, slot)
        mcp = node.get("mcp") or {}
        valid_slot = bool(slot and slot.get("status") != "已断开")
        if slot:
            st = STATUS_META.get(slot.get("status"), {"label": slot.get("status", "未知")})
            meta_line = f"{node.get('tier', '')} · {st['label']} · {node.get('slot_id', '')}"
        else:
            meta_line = f"{node.get('tier', '')} · 槽位已移除 · {node.get('slot_id', '')}"
        linked = bool(mcp.get("linked")) and (slot or {}).get("status") != "已断开"
        link_text = f"MCP 链接：{'已连接' if linked else '待连接'} · {mcp.get('mcp_tool', 'buddydock_canvas')}"
        ai_enabled = bool(node.get("ai_control"))
        primary_info = None
        if valid_slot and not node.get("window"):
            p_text, p_kind, _p_cmd, p_enabled = self._primary_action(slot)
            primary_info = (p_text, p_kind, bool(p_enabled))
        desk_info = self._canvas_desktop_toggle(node, slot)
        sig = (
            node.get("id"),
            node.get("label"),
            meta_line,
            link_text,
            valid_slot,
            ai_enabled if valid_slot else None,
            node.get("window"),
            primary_info,
            desk_info[0] if desk_info else None,
        )
        if self._side_detail_shown == "node" and sig == self._side_detail_sig:
            return
        if self._side_detail_shown != "node":
            hub_box.pack_forget()
            box.pack(fill="x", padx=14, pady=(0, 10))
            self._side_detail_shown = "node"
        self._side_detail_sig = sig

        self._side_detail_name_lbl.configure(text=elide_end(node.get("label") or "未命名软件", 22))
        self._side_detail_meta_lbl.configure(text=meta_line)
        self._side_detail_link_lbl.configure(
            text=link_text,
            text_color=T.SUCCESS_FG if linked else T.WARN_FG,
        )
        visible = [
            self._side_detail_pack_specs[0],
            self._side_detail_pack_specs[1],
            self._side_detail_pack_specs[2],
            self._side_detail_pack_specs[3],
        ]
        if valid_slot:
            self._side_detail_perm_state.configure(
                text="已开启" if ai_enabled else "已关闭",
                text_color=T.SUCCESS_FG if ai_enabled else T.MUTED,
            )
            self._side_detail_perm_hint.configure(
                text=(
                    "Agent 可读取界面并点击/输入，动作写入审计日志"
                    if ai_enabled
                    else "Agent 仅可读取界面；开启后才能点击与输入"
                )
            )
            self._side_detail_toggle_btn.configure(text="关闭 AI 操控" if ai_enabled else "允许 AI 操控")
            apply_button_style(self._side_detail_toggle_btn, "secondary" if ai_enabled else "primary")
            visible.extend(self._side_detail_pack_specs[4:7])
            if desk_info is not None:
                self._side_desk_action = desk_info[1]
                self._side_detail_desk_btn.configure(text=desk_info[0])
                apply_button_style(self._side_detail_desk_btn, "secondary")
                visible.append(self._side_detail_pack_specs[7])
            else:
                self._side_desk_action = None
            if primary_info is not None:
                p_text, p_kind, p_enabled = primary_info
                pbtn = self._side_detail_primary_btn
                pbtn.configure(text=p_text)
                apply_button_style(pbtn, p_kind)
                if not p_enabled:
                    pbtn.configure(
                        state="disabled",
                        fg_color="#D9E1ED",
                        hover_color="#D9E1ED",
                        text_color="#6C7C93",
                    )
                visible.append(self._side_detail_pack_specs[8])
            visible.append(self._side_detail_pack_specs[9])
        visible.append(self._side_detail_pack_specs[10])
        for widget, _spec in self._side_detail_pack_specs:
            widget.pack_forget()
        for widget, spec in visible:
            widget.pack(**spec)

    def _side_detail_current(self):
        return getattr(self, "_side_detail_ctx", (None, None))

    def _canvas_desktop_toggle(self, node: dict, slot: dict | None):
        """画布选中节点时的临时主桌面/切回隐藏切换信息：(按钮文字, 回调)。"""
        if node is None:
            return None
        window = node.get("window")
        if window:
            if window.get("hidden_desktop") or window.get("hidden") or (slot or {}).get("hidden"):
                return (
                    "临时显示到主桌面",
                    lambda nid=node["id"]: self._toggle_window_desktop(nid, True),
                )
            if window.get("force_visible"):
                return (
                    "切回隐藏桌面",
                    lambda nid=node["id"]: self._toggle_window_desktop(nid, False),
                )
            return None
        if slot and slot.get("tier") == TIER_L2 and slot.get("status") == "running":
            return self._slot_desktop_toggle(slot)
        return None

    def _toggle_window_desktop(self, node_id: str, visible: bool):
        if not self._begin_desktop_switch():
            return

        def done(node):
            self._end_desktop_switch()
            if visible:
                self._toast(f"已临时显示「{node.get('label', '窗口')}」到主桌面", "success")
            else:
                self._toast(f"已将「{node.get('label', '窗口')}」切回隐藏桌面", "success")

        def fail(exc):
            self._end_desktop_switch()
            self._toast(f"切换显示桌面失败：{exc}", "error")

        self._run_async(
            "切换显示桌面",
            lambda: self.engine.set_window_desktop_visible(node_id, visible),
            on_done=done,
            on_error=fail,
        )

    def _side_desktop_action(self):
        action = getattr(self, "_side_desk_action", None)
        if callable(action):
            action()

    def _side_toggle_ai(self):
        node, _slot = self._side_detail_current()
        if node is None:
            return
        self._toggle_canvas_control(node["id"], not bool(node.get("ai_control")))

    def _side_primary_action(self):
        _node, slot = self._side_detail_current()
        if not slot or slot.get("status") == "已断开":
            return
        _text, _kind, command, enabled = self._primary_action(slot)
        if enabled and command is not None:
            command()

    def _side_focus_slot(self):
        _node, slot = self._side_detail_current()
        if slot:
            self._focus_slot_window(slot)

    def _side_copy_slot_id(self):
        _node, slot = self._side_detail_current()
        if slot:
            self._copy_slot_id(slot["id"])

    def _side_remove_selected(self):
        node, _slot = self._side_detail_current()
        if node is not None:
            self._remove_canvas_node(node["id"])

    def _render_canvas_side(self):
        side = getattr(self, "_canvas_side", None)
        if side is None:
            return
        self._ensure_canvas_side(side)
        nodes = self._canvas_nodes()
        slot_map = self._slot_map()
        linked_count = sum(
            1
            for n in nodes
            if (n.get("mcp") or {}).get("linked")
            and n.get("slot_id") in slot_map
            and slot_map[n["slot_id"]].get("status") != "已断开"
        )
        self._side_overview_lbl.configure(text=f"{len(nodes)} 个软件 · {linked_count} 个已自动链接 MCP")
        self._update_canvas_side_detail(slot_map)

        sec_text = f"画布中的软件（{len(nodes)}）"
        if self._side_sec_lbl.cget("text") != sec_text:
            self._side_sec_lbl.configure(text=sec_text)
        node_sig = tuple(n.get("id") for n in nodes)
        if node_sig != self._side_rows_sig:
            self._side_rows_sig = node_sig
            self._rebuild_canvas_side_rows(nodes)
        if nodes:
            if self._side_empty_packed:
                self._side_empty_lbl.pack_forget()
                self._side_empty_packed = False
            if not self._side_rows_packed:
                self._side_rows_holder.pack(fill="x")
                self._side_rows_packed = True
            for node in nodes:
                row_w = self._side_rows.get(node["id"])
                if not row_w:
                    continue
                slot = slot_map.get(node.get("slot_id"))
                selected = self._canvas_selected == node["id"]
                row_w["row"].configure(fg_color=T.ACCENT_SOFT if selected else "#F7F9FC")
                row_w["name"].configure(text=elide_end(node.get("label") or "未命名软件", 16))
                linked = (
                    bool((node.get("mcp") or {}).get("linked"))
                    and (slot or {}).get("status") != "已断开"
                    and slot is not None
                )
                if slot:
                    st = STATUS_META.get(slot.get("status"), {"label": slot.get("status", "未知")})
                    sub_text = f"{node.get('tier', '')} · {st['label']} · {'MCP 已连接' if linked else 'MCP 待连接'}"
                    if node.get("ai_control"):
                        sub_text += " · AI 可操控"
                    sub_color = T.SUCCESS_FG if linked else T.WARN_FG
                else:
                    sub_text = "槽位已移除 · MCP 已失效"
                    sub_color = T.DANGER_FG
                row_w["sub"].configure(text=sub_text, text_color=sub_color)
        else:
            if self._side_rows_packed:
                self._side_rows_holder.pack_forget()
                self._side_rows_packed = False
            if not self._side_empty_packed:
                self._side_empty_lbl.pack(anchor="w", padx=16, pady=(2, 8))
                self._side_empty_packed = True

        available = [s for s in self.state.get("slots", []) if self._node_for_slot(s["id"]) is None]
        sec2_text = f"工作台软件（{len(available)}）"
        if self._side_sec2_lbl.cget("text") != sec2_text:
            self._side_sec2_lbl.configure(text=sec2_text)
        avail_sig = tuple((s.get("id"), s.get("label"), s.get("tier"), s.get("status")) for s in available)
        if avail_sig != self._side_avail_sig:
            self._side_avail_sig = avail_sig
            self._rebuild_canvas_side_avail(available)
        if not available:
            if not self.state.get("slots"):
                hint = "可直接连接已打开的软件，无需创建隔离客户端。"
            else:
                hint = "所有隔离客户端都已在画布中。"
            self._side_avail_empty_lbl.configure(text=hint)
            self._side_avail_empty_lbl.pack(anchor="w", padx=16, pady=(2, 10))
            self._side_avail_holder.pack_forget()
            self._side_avail_note.pack_forget()
        else:
            self._side_avail_empty_lbl.pack_forget()
            self._side_avail_holder.pack(fill="x")
            self._side_avail_note.pack(anchor="w", padx=16, pady=(6, 10))

    def _toggle_canvas_control(self, node_id: str, enabled: bool):
        try:
            node = self.engine.set_canvas_control(node_id=node_id, enabled=bool(enabled))
        except EngineError as exc:
            self._toast(str(exc), "error")
            return
        self._force_state_refresh()
        label_text = node.get("label") or "该软件"
        if enabled:
            self._toast(f"已允许 AI 操控「{label_text}」：Agent 现在可以点击和输入（动作写入审计日志）", "success")
        else:
            self._toast(f"已关闭「{label_text}」的 AI 操控：Agent 仅可读取界面", "info")

    def _disable_all_canvas_control(self):
        try:
            count = self.engine.disable_all_ai_control()
        except EngineError as exc:
            self._toast(str(exc), "error")
            return
        self._force_state_refresh()
        if count:
            self._toast(f"已急停：关闭了 {count} 个软件的 AI 操控权限", "warn")
        else:
            self._toast("当前没有开启 AI 操控的软件", "info")

    def _canvas_toggle_bridge(self):
        if self._bridge_server is not None and self._bridge_server.running:
            self._stop_bridge_server()
        else:
            self._start_bridge_server()

    def _start_canvas_hidden_migration(self):
        """启动后把画布中已在运行的软件/直连窗口自动迁入隐藏桌面（隐藏桌面模式为「关闭」时跳过）。"""
        if getattr(self, "demo", False) or self._hidden_mode() == HIDDEN_MODE_OFF:
            return
        try:
            nodes = self._canvas_nodes()
        except Exception:  # noqa: BLE001
            return
        if not nodes:
            return

        def work():
            try:
                from core.winops import is_admin

                results = self.engine.ensure_all_canvas_hidden(auto_restart_l2=is_admin())
            except Exception as exc:  # noqa: BLE001
                results = [{"ok": False, "error": str(exc)}]
            try:
                self.root.after(0, lambda: self._after_canvas_hidden_migration(results))
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=work, daemon=True, name="canvas-hidden-migrate").start()

    def _after_canvas_hidden_migration(self, results):
        self._force_state_refresh()
        moved = [r for r in results if r.get("ok") and r.get("hidden_desktop")]
        errors = [r for r in results if not r.get("ok")]
        if moved:
            self._toast(f"已将画布中的 {len(moved)} 个软件/窗口自动迁入隐藏桌面", "success")
        elif errors:
            self._toast("部分画布软件未能自动迁入隐藏桌面，可在日志中查看原因", "warn")

    def _choose_app(self):
        from core import external
        from core.winwindows import list_windows

        dialog = ctk.CTkToplevel(self.root)
        dialog.title("选择应用加入画布")
        dialog.geometry("600x560")
        dialog.transient(self.root)
        label(dialog, "选择要加入画布的应用", 16, "bold").pack(anchor="w", padx=20, pady=(20, 6))
        hint = (
            "不要求软件已经打开：在上方切换「已安装的应用」可直接选择任意本机应用，由 BuddyDock 启动并加入画布；"
            "切到「运行中的窗口」可选择当前已打开的窗口。"
        )
        if self._hidden_mode() != HIDDEN_MODE_OFF:
            hint += "当前隐藏桌面模式会把加入画布的窗口迁入隐藏桌面（原窗口会被关闭）。"
        label(dialog, hint, 12, color=T.MUTED, justify="left", wraplength=556).pack(anchor="w", padx=20)
        bar = flat_frame(dialog)
        bar.pack(fill="x", padx=20, pady=12)
        query = ctk.CTkEntry(bar, placeholder_text="搜索软件名、窗口标题或程序路径")
        query.pack(side="left", fill="x", expand=True)
        body = ctk.CTkScrollableFrame(dialog)
        body.pack(fill="both", expand=True, padx=18, pady=(0, 16))
        apps_state = {"items": [], "loaded": False, "loading": False, "dirty": False}
        pending = {"after": None}
        tab_state = {"tab": "apps"}

        def on_tab(value):
            tab_state["tab"] = "windows" if str(value).startswith("运行中的窗口") else "apps"
            render()

        tab_var = tk.StringVar(value="已安装的应用")
        tabs = ctk.CTkSegmentedButton(
            dialog,
            values=["已安装的应用", "运行中的窗口"],
            variable=tab_var,
            command=on_tab,
            font=T.font(12, "bold"),
            height=34,
            corner_radius=9,
            fg_color="#E9EEF7",
            selected_color=T.ACCENT,
            selected_hover_color=T.ACCENT_HOVER,
            unselected_color="#E9EEF7",
            unselected_hover_color="#DDE5F2",
            text_color="#FFFFFF",
        )
        tabs.pack(anchor="w", padx=20, pady=(0, 8))

        def close_dialog():
            try:
                dialog.destroy()
            except Exception:  # noqa: BLE001
                pass

        def finish_connect(node, err):
            if err is not None:
                self._toast(str(err) or "加入画布失败", "warn")
                return
            self._finish_canvas_add(node, True)

        def connect(win):
            try:
                target = dict(win)
                # 进程创建时间在点击时才读取，列表刷新不必对每个窗口逐个查询
                target["birth"] = external.birth(target["pid"])
            except (EngineError, OSError) as e:
                self._toast(str(e) or "窗口已关闭，请刷新后重试", "warn")
                close_dialog()
                return
            close_dialog()

            def work():
                node = None
                err = None
                try:
                    node = self.engine.connect_window(target)
                except Exception as exc:  # noqa: BLE001
                    err = exc
                try:
                    self.root.after(0, lambda: finish_connect(node, err))
                except Exception:  # noqa: BLE001
                    pass

            threading.Thread(target=work, daemon=True, name="connect-window-hidden").start()

        def connect_app(app):
            close_dialog()
            self._toast(f"正在启动「{app.get('name') or Path(app['exe']).stem}」并加入画布…", "info")

            def work():
                node = None
                err = None
                try:
                    node = self.engine.connect_application(app["exe"], name=app.get("name") or "")
                except Exception as exc:  # noqa: BLE001
                    err = exc
                try:
                    self.root.after(0, lambda: finish_connect(node, err))
                except Exception:  # noqa: BLE001
                    pass

            threading.Thread(target=work, daemon=True, name="connect-application").start()

        def load_apps(force=False):
            if apps_state["loading"]:
                return
            apps_state["loading"] = True

            def work():
                try:
                    items = self.engine.installed_apps(refresh=force)
                except Exception:  # noqa: BLE001
                    items = []
                apps_state["items"] = items
                apps_state["loaded"] = True
                apps_state["loading"] = False
                # 工作线程不直接调用 Tk；由主线程的轮询定时器触发重绘
                apps_state["dirty"] = True

            threading.Thread(target=work, daemon=True, name="load-installed-apps").start()

        def poll_apps():
            try:
                if not dialog.winfo_exists():
                    return
                if apps_state["dirty"]:
                    apps_state["dirty"] = False
                    render()
                dialog.after(120, poll_apps)
            except Exception:  # noqa: BLE001
                pass

        def render(*_):
            pending["after"] = None
            try:
                if not dialog.winfo_exists():
                    return
                for child in body.winfo_children():
                    child.destroy()
                kw = query.get().strip()
                wins = [w for w in list_windows(kw, limit=300) if w["pid"] != os.getpid()]
                apps_count = len(apps_state["items"]) if apps_state["loaded"] else None
                apps_label = f"已安装的应用（{apps_count}）" if apps_count is not None else "已安装的应用"
                wins_label = f"运行中的窗口（{len(wins)}）"
                cur = "windows" if tab_state["tab"] == "windows" else "apps"
                try:
                    tabs.configure(values=[apps_label, wins_label])
                    tab_var.set(wins_label if cur == "windows" else apps_label)
                except Exception:  # noqa: BLE001
                    pass

                if cur == "windows":
                    label(body, f"运行中的窗口（{len(wins)}）", 12, "bold", anchor="w").pack(anchor="w", pady=(4, 2))
                    if wins:
                        for w in wins[:60]:
                            name = Path(w["exe"]).name or "窗口"
                            title = elide_end(w["title"], 28)
                            button(body, f"{name}  ·  {w['pid']}    {title}", lambda win=w: connect(win),
                                   kind="secondary", height=38).pack(fill="x", pady=3)
                        if len(wins) > 60:
                            label(body, f"仅显示前 60 个（共 {len(wins)} 个），继续输入可缩小范围。", 11, color=T.MUTED).pack(
                                pady=(2, 6)
                            )
                    else:
                        label(body, "没有匹配的运行中窗口；也可以切到上方「已安装的应用」直接选择。", 11, color=T.MUTED, anchor="w").pack(
                            anchor="w", pady=(0, 6)
                        )
                    return

                if not apps_state["loaded"]:
                    label(body, "正在读取本机已安装的应用（开始菜单、桌面快捷方式与卸载登记）…", 11, color=T.MUTED, anchor="w").pack(
                        anchor="w", pady=8
                    )
                    if not apps_state["loading"]:
                        load_apps()
                    return
                running_exes = set()
                for w in wins:
                    wexe = str(w.get("exe") or "").strip()
                    if wexe:
                        try:
                            running_exes.add(os.path.normcase(str(Path(wexe).resolve())))
                        except OSError:
                            running_exes.add(wexe.casefold())
                kw_l = kw.casefold()
                apps = []
                for app in apps_state["items"]:
                    try:
                        exe_norm = os.path.normcase(str(Path(app["exe"]).resolve()))
                    except OSError:
                        exe_norm = str(app.get("exe") or "").casefold()
                    if exe_norm in running_exes:
                        continue  # 正在运行的已在「运行中的窗口」页列出
                    if kw_l and kw_l not in app["name"].casefold() and kw_l not in app["exe"].casefold():
                        continue
                    apps.append(app)
                label(
                    body,
                    "点击应用即可由 BuddyDock 启动并加入画布，无需先打开（已运行的软件请到「运行中的窗口」页选择）：",
                    11,
                    color=T.MUTED,
                    anchor="w",
                    justify="left",
                    wraplength=530,
                ).pack(anchor="w", pady=(4, 6))
                if apps:
                    for app in apps[:80]:
                        exe_name = Path(app["exe"]).name
                        button(body, f"{app['name']}    {exe_name}", lambda a=app: connect_app(a),
                               kind="secondary", height=38).pack(fill="x", pady=3)
                    if len(apps) > 80:
                        label(body, f"仅显示前 80 个（共 {len(apps)} 个），继续输入可缩小范围。", 11, color=T.MUTED).pack(
                            pady=(2, 6)
                        )
                elif not apps_state["items"]:
                    label(body, "没有扫描到已安装的应用，可点右上方「刷新」重试，或切到「运行中的窗口」。", 11, color=T.MUTED, anchor="w").pack(
                        anchor="w", pady=6
                    )
                else:
                    label(body, "没有匹配的已安装应用，换个关键词或点「刷新」重新扫描。", 11, color=T.MUTED, anchor="w").pack(
                        anchor="w", pady=6
                    )
            except Exception:  # noqa: BLE001
                traceback.print_exc()

        def schedule(*_):
            # 输入时防抖，避免每敲一个字都重建整页按钮
            if pending["after"] is not None:
                try:
                    dialog.after_cancel(pending["after"])
                except Exception:  # noqa: BLE001
                    pass
            pending["after"] = dialog.after(220, render)

        def refresh():
            if pending["after"] is not None:
                try:
                    dialog.after_cancel(pending["after"])
                except Exception:  # noqa: BLE001
                    pass
                pending["after"] = None
            render()
            load_apps(force=True)

        button(bar, "刷新", refresh, kind="secondary", width=72).pack(side="right", padx=(8, 0))
        query.bind("<KeyRelease>", schedule)
        render()
        dialog.after(150, dialog.grab_set)
        dialog.after(150, poll_apps)

    # 兼容旧调用名
    _choose_window = _choose_app

    def _add_slot_to_canvas(self, slot_id: str, switch_view: bool = True):
        self._canvas_job(slot_id, "加入画布", lambda: self.engine.add_canvas_node(slot_id),
                         lambda node: self._finish_canvas_add(node, switch_view))

    def _canvas_job(self, key, title, fn, done):
        # 加入 / 移出可能等待外部进程。使用现有 UI 消息队列回传结果。
        if key in self._pending_canvas_ops:
            return
        self._pending_canvas_ops.add(key)

        def finish(result):
            self._pending_canvas_ops.discard(key)
            done(result)

        def fail(exc):
            self._pending_canvas_ops.discard(key)
            self._toast(f"{title}失败：{exc}", "error")

        self._run_async(title, fn, on_done=finish, on_error=fail)

    def _finish_canvas_add(self, node, switch_view):
        already = bool(node.get("already_present"))
        self._canvas_selected = node["id"]
        self._force_state_refresh()
        started = self._ensure_bridge_for_canvas()
        if switch_view and self.active_view != "canvas":
            self._switch_view("canvas")
        elif self.active_view == "canvas":
            self._refresh_canvas()
        if already:
            self._toast(f"「{node.get('label', '软件')}」已在画布中，MCP 链接已就绪", "info")
        elif started:
            self._toast(f"已把「{node.get('label', '软件')}」加入画布并自动链接 MCP（HTTP 中转已启动）", "success")
        else:
            self._toast(
                f"已把「{node.get('label', '软件')}」加入画布并生成 MCP 绑定；HTTP 端口 {DEFAULT_HTTP_PORT} 未启动，可点画布顶部按钮重试",
                "warn",
            )

    def _show_slot_on_canvas(self, slot_id: str):
        node = self._node_for_slot(slot_id)
        if node is None:
            self._add_slot_to_canvas(slot_id)
            return
        self._canvas_selected = node["id"]
        if self.active_view != "canvas":
            self._switch_view("canvas")
        else:
            self._refresh_canvas()

    def _remove_canvas_node(self, node_id: str):
        node = self._canvas_node(node_id)
        if node:
            self._canvas_job(node["slot_id"], "移出画布", lambda: self.engine.remove_canvas_node(node_id=node_id),
                             lambda removed: self._finish_canvas_remove(node_id, removed))

    def _finish_canvas_remove(self, node_id, removed):
        if self._canvas_selected == node_id:
            self._canvas_selected = None
        self._force_state_refresh()
        self._toast(f"已将「{removed.get('label') or removed.get('slot_id')}」移出画布", "info")

    def _copy_slot_id(self, slot_id: str):
        self._copy_to_clipboard(slot_id, f"已复制连接 ID：{slot_id}")

    def _focus_slot_window(self, slot: dict):
        if self.demo:
            self._toast("演示模式：已模拟聚焦该软件窗口", "info")
            return
        if slot.get("hidden") or (slot.get("window") or {}).get("hidden") or slot.get("hidden_desktop"):
            self._toast("该软件运行在隐藏桌面，窗口不会显示到前台；请用 Agent 的界面快照/操作工具后台控制", "info")
            return
        if slot.get("headless"):
            self._toast("该虚拟机正在后台无窗口（headless）运行，不会显示窗口", "info")
            return
        pid = slot.get("pid")
        if not pid:
            self._toast("该软件尚未启动，无法聚焦窗口", "warn")
            return
        try:
            from core.winwindows import find_slot_windows, focus_window

            if slot.get("hwnd"):
                from core import external
                if not external.valid(slot):
                    raise ValueError("窗口已失效，请移出后重新连接")
                focus_window(hwnd=slot["hwnd"])
            else:
                try:
                    focus_window(pid=int(pid))
                except LookupError:
                    # 启动器进程退出后记录的 PID 会失效，改用槽位安装目录定位真实窗口
                    wins = find_slot_windows(str((slot.get("l2") or {}).get("install_dir") or ""))
                    if not wins:
                        raise
                    focus_window(hwnd=int(wins[0]["hwnd"]))
        except Exception as exc:  # noqa: BLE001
            self._toast(f"无法聚焦窗口：{exc}", "warn")
            return
        self._toast(f"已聚焦「{slot.get('label', '软件')}」窗口", "success")

    # ------------------------------------------------------------------ 协作模式（五种多 Agent 协作编排）
    def _bind_collab_card(self, widget, key: str):
        widget.bind("<Button-1>", lambda _e: self._pick_collab_mode(key))
        for child in widget.winfo_children():
            self._bind_collab_card(child, key)

    def _build_collab(self):
        from core import collab as collab_mod

        view = self.views["collab"]
        wrap = flat_frame(view)
        wrap.pack(fill="x", padx=28, pady=(4, 24))

        head = flat_frame(wrap)
        head.pack(fill="x")
        label(head, "选择一种协作模式", 15, "bold").pack(side="left")
        label(
            head,
            "先定模式，再挑画布里的 Agent 节点；BuddyDock 只编排步骤与记录交付，不代替 Agent 执行任务",
            11,
            color=T.MUTED,
        ).pack(side="left", padx=(10, 4), pady=(4, 0))

        grid = flat_frame(wrap)
        grid.pack(fill="x", pady=(10, 0))
        for col in range(len(collab_mod.MODE_ORDER)):
            grid.grid_columnconfigure(col, weight=1, uniform="collab")
        self._collab_cards = {}
        last = len(collab_mod.MODE_ORDER) - 1
        for col, key in enumerate(collab_mod.MODE_ORDER):
            meta = collab_mod.MODES[key]
            c = ctk.CTkFrame(grid, fg_color=T.SURFACE, corner_radius=14, border_width=1, border_color=T.BORDER)
            c.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 5, 0 if col == last else 5))
            inner = flat_frame(c)
            inner.pack(fill="both", expand=True, padx=12, pady=11)
            ctk.CTkLabel(
                inner,
                text=meta["name"],
                height=24,
                corner_radius=8,
                fg_color=meta["soft"],
                text_color=meta["text"],
                font=T.font(12, "bold"),
            ).pack(anchor="w")
            label(inner, meta["en"], 9, color=T.MUTED).pack(anchor="w", pady=(5, 0))
            label(inner, meta["when"], 10, color=T.TEXT2, wraplength=160, justify="left", anchor="w").pack(anchor="w", pady=(6, 0))
            label(inner, f"目的  {meta['goal']}", 10, "bold", meta["text"], anchor="w").pack(anchor="w", pady=(5, 0))
            label(inner, f"关键  {meta['key']}", 10, color=T.TEXT2, wraplength=160, justify="left", anchor="w").pack(anchor="w", pady=(2, 0))
            label(inner, f"风险  {meta['risk']}", 10, color=T.MUTED, wraplength=160, justify="left", anchor="w").pack(anchor="w", pady=(2, 0))
            self._bind_collab_card(c, key)
            self._collab_cards[key] = c

        form = card(wrap)
        form.pack(fill="x", pady=(14, 0))
        fi = flat_frame(form)
        fi.pack(fill="x", padx=20, pady=16)
        top = flat_frame(fi)
        top.pack(fill="x")
        self._collab_mode_title = label(top, "", 15, "bold")
        self._collab_mode_title.pack(side="left")
        self._collab_mode_tag = label(top, "", 11, color=T.MUTED)
        self._collab_mode_tag.pack(side="left", padx=(10, 0), pady=(3, 0))
        self._collab_mode_desc = label(fi, "", 11, color=T.TEXT2, wraplength=980, justify="left", anchor="w")
        self._collab_mode_desc.pack(anchor="w", pady=(6, 0))

        label(fi, "任务描述", 11, "bold", T.MUTED).pack(anchor="w", pady=(12, 4))
        self._collab_task_entry = ctk.CTkEntry(
            fi,
            height=36,
            placeholder_text="例如：为登录页加入两步验证，先改后端接口，再改前端页面",
            font=T.font(12),
            fg_color=T.SURFACE_ALT,
            border_color=T.BORDER_STRONG,
            text_color=T.TEXT,
        )
        self._collab_task_entry.pack(fill="x")
        self._collab_title_entry = ctk.CTkEntry(
            fi,
            height=34,
            placeholder_text="任务标题（可选，留空自动取任务首行）",
            font=T.font(12),
            fg_color=T.SURFACE_ALT,
            border_color=T.BORDER_STRONG,
            text_color=T.TEXT,
        )
        self._collab_title_entry.pack(fill="x", pady=(8, 0))

        self._collab_pick_head = label(fi, "", 11, "bold", T.MUTED)
        self._collab_pick_head.pack(anchor="w", pady=(12, 4))
        self._collab_pick_box = flat_frame(fi)
        self._collab_pick_box.pack(fill="x")
        for col in range(3):
            self._collab_pick_box.grid_columnconfigure(col, weight=1)
        self._collab_judge_head = label(fi, "评估节点（可选 · 仅聚合与决策）", 11, "bold", T.MUTED)
        self._collab_judge_box = flat_frame(fi)
        for col in range(3):
            self._collab_judge_box.grid_columnconfigure(col, weight=1)

        actions = flat_frame(fi)
        actions.pack(fill="x", pady=(14, 0))
        self._collab_err = label(actions, "", 11, color=T.DANGER_FG)
        self._collab_err.pack(side="left")
        button(actions, "创建任务", lambda: self._collab_create(False), kind="secondary", height=36).pack(side="right")
        button(actions, "创建并开始", lambda: self._collab_create(True), kind="primary", height=36).pack(
            side="right", padx=(0, 8)
        )

        runs_head = flat_frame(wrap)
        runs_head.pack(fill="x", pady=(18, 8))
        self._collab_runs_title = label(runs_head, "协作任务", 15, "bold")
        self._collab_runs_title.pack(side="left")
        label(
            runs_head,
            "可同时在 MCP / HTTP / CLI 用 buddydock_collab 推进同一份任务",
            11,
            color=T.MUTED,
        ).pack(side="left", padx=(10, 0), pady=(4, 0))
        self._collab_runs_box = flat_frame(wrap)
        self._collab_runs_box.pack(fill="x")

        self._paint_collab_modes()
        self._render_collab(force=True)

    def _pick_collab_mode(self, key: str):
        from core import collab as collab_mod

        if key not in collab_mod.MODES:
            return
        if self._collab_mode != key:
            self._collab_mode = key
            # 不同模式的节点角色不同（开发/审查、主 Agent/子 Agent、提案/评估），切换时清空已选节点避免顺序错位
            self._collab_picked = []
            self._collab_judge = ""
        self._paint_collab_modes()
        self._render_collab_form()
        try:
            self._collab_err.configure(text="")
        except Exception:  # noqa: BLE001
            pass

    def _paint_collab_modes(self):
        from core import collab as collab_mod

        for key, widget in (self._collab_cards or {}).items():
            meta = collab_mod.MODES[key]
            active = key == self._collab_mode
            try:
                widget.configure(
                    border_width=2 if active else 1,
                    border_color=meta["color"] if active else T.BORDER,
                    fg_color=meta["soft"] if active else T.SURFACE,
                )
            except Exception:  # noqa: BLE001
                pass
        meta = collab_mod.MODES.get(self._collab_mode)
        if meta is None or getattr(self, "_collab_mode_title", None) is None:
            return
        self._collab_mode_title.configure(text=f"{meta['name']} · {meta['en']}", text_color=meta["text"])
        self._collab_mode_tag.configure(text=meta["tag"])
        self._collab_mode_desc.configure(
            text=(
                f"适用：{meta['when']}　｜　目的：{meta['goal']}　｜　关键：{meta['key']}　｜　风险：{meta['risk']}\n"
                f"{meta['roles']}。"
            )
        )

    def _render_collab_form(self):
        from core import collab as collab_mod

        box = getattr(self, "_collab_pick_box", None)
        if box is None or not box.winfo_exists():
            return
        meta = collab_mod.MODES[self._collab_mode]
        nodes = [n for n in self._canvas_nodes() if n.get("id")]
        labels = {n.get("id"): (n.get("label") or n.get("app_name") or n.get("id")) for n in nodes}
        self._collab_picked = [nid for nid in self._collab_picked if nid in labels]
        if self._collab_judge and (self._collab_judge not in labels or self._collab_judge in self._collab_picked):
            self._collab_judge = ""
        self._collab_pick_head.configure(
            text=f"参与 Agent · {meta['name']}（按角色顺序点击画布节点；再点已选标签可移除）"
        )
        for child in box.winfo_children():
            child.destroy()

        def make_chip(parent, text, fg, fg_text, border, cmd):
            outer = ctk.CTkFrame(
                parent, fg_color=fg, corner_radius=9, border_width=1 if border else 0, border_color=border or fg
            )
            lbl = ctk.CTkLabel(
                outer,
                text=text,
                font=T.font(11, "bold" if border is None else "normal"),
                text_color=fg_text,
                height=22,
                anchor="w",
            )
            lbl.pack(padx=10, pady=3, fill="x")
            for widget in (outer, lbl):
                widget.bind("<Button-1>", lambda _e, c=cmd: c())
            return outer

        if not nodes:
            label(
                box,
                "协作画布中还没有节点：请先到「协作画布」加入软件或连接窗口，再回来编排协作任务。",
                11,
                color=T.WARN_FG,
                anchor="w",
                wraplength=940,
                justify="left",
            ).grid(row=0, column=0, columnspan=3, sticky="w")
        else:
            idx = 0
            for pos, nid in enumerate(self._collab_picked):
                role = meta["node_roles"][pos] if pos < len(meta["node_roles"]) else f"成员 {pos + 1}"
                role_short = role.split("（")[0]
                chip = make_chip(
                    box,
                    f"{pos + 1}. {elide_end(labels[nid], 18)} · {role_short} ✕",
                    meta["color"],
                    "#FFFFFF",
                    None,
                    lambda n=nid: self._toggle_collab_node(n),
                )
                chip.grid(row=idx // 3, column=idx % 3, sticky="ew", padx=(0, 6), pady=3)
                idx += 1
            for n in nodes:
                nid = n.get("id")
                if nid in self._collab_picked:
                    continue
                if len(self._collab_picked) >= meta["max_nodes"]:
                    break
                status = str(n.get("slot_status") or "")
                suffix = "" if status in ("", "running") else f" · {STATUS_META.get(status, {}).get('label', status)}"
                chip = make_chip(
                    box,
                    f"＋ {elide_end(labels[nid], 22)}{suffix}",
                    T.SURFACE_ALT,
                    T.TEXT,
                    T.BORDER_STRONG,
                    lambda n=nid: self._toggle_collab_node(n),
                )
                chip.grid(row=idx // 3, column=idx % 3, sticky="ew", padx=(0, 6), pady=3)
                idx += 1
            if idx == 0:
                label(box, f"「{meta['name']}」需要 {meta['min_nodes']}–{meta['max_nodes']} 个节点，当前画布没有可用节点。", 11, color=T.WARN_FG, anchor="w").grid(row=0, column=0, columnspan=3, sticky="w")
            elif not self._collab_picked:
                label(box, f"请选择 {meta['min_nodes']}–{meta['max_nodes']} 个节点，顺序即角色：" + "、".join(meta["node_roles"]), 10, color=T.MUTED, anchor="w", wraplength=940, justify="left").grid(row=idx // 3 + 1, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # 评估节点（仅聚合与决策模式）
        jbox = self._collab_judge_box
        for child in jbox.winfo_children():
            child.destroy()
        if not meta.get("supports_judge"):
            self._collab_judge_head.pack_forget()
            jbox.pack_forget()
            self._collab_judge = ""
            return
        if not self._collab_judge_head.winfo_ismapped():
            self._collab_judge_head.pack(anchor="w", pady=(10, 4), after=self._collab_pick_box)
            jbox.pack(fill="x", after=self._collab_judge_head)
        choices = [(None, "主 Agent / 用户（不指定）")] + [
            (nid, labels[nid]) for nid in labels if nid not in self._collab_picked
        ]
        for idx, (nid, text) in enumerate(choices):
            active = (nid or "") == self._collab_judge
            chip = make_chip(
                jbox,
                ("● " if active else "○ ") + elide_end(text, 22),
                meta["color"] if active else T.SURFACE_ALT,
                "#FFFFFF" if active else T.TEXT,
                None if active else T.BORDER_STRONG,
                lambda n=nid: self._toggle_collab_judge(n),
            )
            chip.grid(row=idx // 3, column=idx % 3, sticky="ew", padx=(0, 6), pady=3)

    def _toggle_collab_node(self, node_id: str):
        from core import collab as collab_mod

        meta = collab_mod.MODES[self._collab_mode]
        if node_id in self._collab_picked:
            self._collab_picked.remove(node_id)
        else:
            if len(self._collab_picked) >= meta["max_nodes"]:
                self._toast(f"「{meta['name']}」最多支持 {meta['max_nodes']} 个节点", "warn")
                return
            self._collab_picked.append(node_id)
            if self._collab_judge == node_id:
                self._collab_judge = ""
        self._render_collab_form()

    def _toggle_collab_judge(self, node_id):
        self._collab_judge = "" if self._collab_judge == (node_id or "") else (node_id or "")
        self._render_collab_form()

    def _collab_create(self, auto_start: bool):
        from core import collab as collab_mod

        meta = collab_mod.MODES[self._collab_mode]
        task = (self._collab_task_entry.get() or "").strip() if self._collab_task_entry is not None else ""
        title = (self._collab_title_entry.get() or "").strip() if self._collab_title_entry is not None else ""
        message = ""
        if not task:
            message = "请先填写任务描述"
        elif len(self._collab_picked) < meta["min_nodes"]:
            message = f"「{meta['name']}」至少需要 {meta['min_nodes']} 个画布节点"
        elif self._collab_mode == "review" and len(self._collab_picked) > 2:
            message = "「审查与迭代」只需要 2 个节点：开发 Agent 与审查 Agent"
        if message:
            self._collab_err.configure(text=message)
            self._toast(message, "warn")
            return
        try:
            run = self.engine.collab_create(
                self._collab_mode,
                task,
                list(self._collab_picked),
                title=title,
                judge_node_id=self._collab_judge if meta.get("supports_judge") else "",
                auto_start=bool(auto_start),
            )
        except EngineError as exc:
            self._collab_err.configure(text=str(exc))
            self._toast(str(exc), "error")
            return
        self._collab_err.configure(text="")
        for entry in (self._collab_task_entry, self._collab_title_entry):
            if entry is not None:
                try:
                    entry.delete(0, "end")
                except Exception:  # noqa: BLE001
                    pass
        self._collab_picked = []
        self._collab_judge = ""
        self._toast(("协作任务已创建并开始：" if auto_start else "协作任务已创建：") + run.get("title", ""), "success")
        self._force_state_refresh()
        self._render_collab_form()

    def _collab_start(self, run_id: str):
        try:
            self.engine.collab_start(run_id)
        except EngineError as exc:
            self._toast(str(exc), "error")
            return
        self._toast("协作任务已开始", "success")
        self._force_state_refresh()

    def _collab_cancel(self, run_id: str):
        try:
            self.engine.collab_cancel(run_id)
        except EngineError as exc:
            self._toast(str(exc), "error")
            return
        self._toast("协作任务已取消", "info")
        self._force_state_refresh()

    def _collab_confirm_remove(self, run: dict):
        try:
            self._active_dialog = ConfirmDialog(
                self,
                title="删除协作任务",
                heading=f"删除「{run.get('title', '协作任务')}」？",
                body="将从协作任务列表移除该任务及其步骤记录；不会停止或影响任何画布节点、隔离槽位与已执行的软件。",
                confirm_text="删除任务",
                danger=True,
                on_confirm=lambda rid=run.get("id", ""): self._collab_remove(rid),
            )
        except Exception as exc:  # noqa: BLE001
            self._toast(f"无法打开确认窗口：{exc}", "error")

    def _collab_remove(self, run_id: str):
        try:
            self.engine.collab_remove(run_id)
        except EngineError as exc:
            self._toast(str(exc), "error")
            return
        self._toast("已删除协作任务", "success")
        self._force_state_refresh()

    def _collab_open_dialog(self, run: dict, step: dict | None, preset: str = ""):
        from ui.dialogs import CollabStepDialog

        def submit(output: str, decision: str):
            step_id = (step or {}).get("id", "")
            try:
                self.engine.collab_complete(run.get("id", ""), step_id=step_id, output=output, decision=decision)
            except EngineError as exc:
                self._toast(str(exc), "error")
                return
            self._toast("已提交并推进协作任务", "success")
            self._force_state_refresh()

        try:
            self._active_dialog = CollabStepDialog(self, run, step, submit, initial_decision=preset)
        except Exception as exc:  # noqa: BLE001
            self._toast(f"无法打开步骤窗口：{exc}", "error")

    def _render_collab(self, force: bool = False):
        box = getattr(self, "_collab_runs_box", None)
        if box is None or not box.winfo_exists():
            return
        sig = (self.state.get("collab"), self.state.get("canvas"), self.state.get("slots"))
        if not force and sig == self._collab_sig:
            return
        self._collab_sig = copy.deepcopy(sig)
        self._render_collab_form()
        for child in box.winfo_children():
            child.destroy()
        try:
            runs = self.engine.collab_items()
        except Exception as exc:  # noqa: BLE001
            label(box, f"读取协作任务失败：{exc}", 11, color=T.DANGER_FG).pack(anchor="w")
            return
        self._collab_runs_title.configure(text=f"协作任务 · {len(runs)}")
        if not runs:
            empty = card(box)
            empty.pack(fill="x")
            holder = flat_frame(empty)
            holder.pack(fill="x", padx=20, pady=18)
            label(holder, "还没有协作任务", 13, "bold").pack(anchor="w")
            label(
                holder,
                "在上方选一种模式、挑好画布节点并填写任务描述，点「创建并开始」；之后每一步由对应 Agent 完成，"
                "点「完成本步」提交交付摘要即可推进（审查模式由审查 Agent 选择通过或退回修改）。",
                11,
                color=T.TEXT2,
                wraplength=920,
                justify="left",
                anchor="w",
            ).pack(anchor="w", pady=(6, 0))
            return
        for run in runs:
            self._build_collab_run_card(box, run)

    def _build_collab_run_card(self, parent, run: dict):
        meta = run.get("mode_meta") or {}
        st = run.get("status_meta") or {}
        c = card(parent)
        c.pack(fill="x", pady=(0, 10))
        inner = flat_frame(c)
        inner.pack(fill="x", padx=18, pady=14)

        top = flat_frame(inner)
        top.pack(fill="x")
        pill(top, meta.get("name", "协作"), meta.get("soft", T.ACCENT_SOFT), meta.get("text", T.ACCENT_TEXT), padx=10, pady=4).pack(side="left")
        label(top, elide_end(run.get("title") or "未命名任务", 34), 14, "bold").pack(side="left", padx=(10, 0))
        pill(top, st.get("label", run.get("status", "")), st.get("bg", T.NEUTRAL_BG), st.get("fg", T.NEUTRAL_FG), padx=10, pady=4).pack(side="right")
        prog = run.get("progress") or {}
        label(top, f"{prog.get('done', 0)}/{prog.get('total', 0)} 步", 11, "bold", T.MUTED).pack(side="right", padx=(0, 8))
        if run.get("mode") == "review":
            label(top, f"第 {prog.get('round', 1)}/{prog.get('max_rounds', 1)} 轮", 11, color=T.MUTED).pack(side="right", padx=(0, 8))

        sub = flat_frame(inner)
        sub.pack(fill="x", pady=(6, 0))
        label(sub, f"{run.get('id', '')} · {meta.get('en', '')}", 10, color=T.MUTED).pack(side="left")

        task_text = elide_end((run.get("task") or "").replace("\n", " "), 92)
        label(inner, "任务  " + task_text, 11, color=T.TEXT2, anchor="w", wraplength=940, justify="left").pack(anchor="w", pady=(6, 8))

        for step in run.get("steps") or []:
            self._build_collab_step_row(inner, run, step)

        foot = flat_frame(inner)
        foot.pack(fill="x", pady=(9, 0))
        status = run.get("status")
        result = run.get("result") or {}
        if status == "done" and result:
            res_text = f"结果：{result.get('decision') or '完成'} · {result.get('note') or ''}"
            label(foot, elide_end(res_text, 56), 11, "bold", T.SUCCESS_FG).pack(side="left")
            if result.get("summary"):
                label(foot, "  交付  " + elide_mid(str(result.get("summary")), 48), 11, color=T.TEXT2).pack(side="left")
        elif status == "blocked":
            label(foot, "审查轮次已用满：请人工裁决是否接受当前交付", 11, "bold", T.WARN_FG).pack(side="left")
        elif status == "cancelled":
            label(foot, "任务已取消，步骤不再推进", 11, color=T.MUTED).pack(side="left")
        else:
            label(foot, elide_end(run.get("hint") or "", 58), 11, color=T.MUTED).pack(side="left")

        if status == "draft":
            button(foot, "开始", lambda rid=run["id"]: self._collab_start(rid), kind="primary", height=30, width=64, font=T.font(11, "bold")).pack(side="right")
        if status == "running":
            button(foot, "取消任务", lambda rid=run["id"]: self._collab_cancel(rid), kind="ghost", height=30, width=78, font=T.font(11)).pack(side="right")
        if status in ("done", "cancelled"):
            button(foot, "删除", lambda r=run: self._collab_confirm_remove(r), kind="danger", height=30, width=56, font=T.font(11, "bold")).pack(side="right", padx=(6, 0))
        if status == "blocked":
            button(foot, "人工裁决", lambda r=run: self._collab_open_dialog(r, None), kind="amber", height=30, width=88, font=T.font(11, "bold")).pack(side="right")
            button(foot, "删除", lambda r=run: self._collab_confirm_remove(r), kind="danger", height=30, width=56, font=T.font(11, "bold")).pack(side="right", padx=(6, 0))

    def _build_collab_step_row(self, parent, run: dict, step: dict):
        smeta = step.get("status_meta") or {}
        status = step.get("status")
        active = status == "active"
        row = ctk.CTkFrame(
            parent,
            fg_color="#F2F6FF" if active else "#FBFCFE",
            corner_radius=10,
            border_width=1,
            border_color="#C9D8F8" if active else "#EDF1F7",
        )
        row.pack(fill="x", pady=3)
        ri = flat_frame(row)
        ri.pack(fill="x", padx=12, pady=7)

        right = flat_frame(ri)
        right.pack(side="right", padx=(10, 0))
        if active:
            if step.get("role") == "reviewer":
                button(right, "通过", lambda r=run, s=step: self._collab_open_dialog(r, s, "pass"), kind="primary", height=26, width=54, font=T.font(10, "bold")).pack(side="left")
                button(right, "退回修改", lambda r=run, s=step: self._collab_open_dialog(r, s, "fail"), kind="amber", height=26, width=76, font=T.font(10, "bold")).pack(side="left", padx=(6, 0))
            else:
                button(right, "完成本步", lambda r=run, s=step: self._collab_open_dialog(r, s), kind="primary", height=26, width=76, font=T.font(10, "bold")).pack(side="left")
        else:
            pill(right, smeta.get("label", status or ""), smeta.get("bg", T.NEUTRAL_BG), smeta.get("fg", T.NEUTRAL_FG), padx=8, pady=2, font=T.font(10, "bold")).pack(side="left")

        left = flat_frame(ri)
        left.pack(side="left", fill="x", expand=True)
        line = flat_frame(left)
        line.pack(fill="x")
        glyph = {"done": "✓", "active": "●", "pending": "○", "skipped": "–"}.get(status, "○")
        glyph_color = "#12A150" if status == "done" else (smeta.get("dot") or T.MUTED)
        label(line, glyph, 11, "bold", glyph_color).pack(side="left", padx=(0, 6))
        label(line, step.get("title") or step.get("id", ""), 12, "bold" if active else "normal", T.TEXT if status in ("active", "done") else T.TEXT2).pack(side="left")
        who = step.get("node_label") or "主 Agent / 用户"
        tag = f"{step.get('role_label', '')} · {who}"
        if int(step.get("round") or 1) > 1:
            tag += f" · 第 {step.get('round')} 轮"
        if step.get("node_id") and not step.get("node_exists", True):
            tag += " · 节点已移出画布"
        label(line, tag, 10, color=T.MUTED).pack(side="left", padx=(10, 0))

        if active:
            label(left, step.get("instruction") or "", 10, color=T.TEXT2, anchor="w", wraplength=760, justify="left").pack(anchor="w", padx=(20, 0), pady=(4, 0))
        elif status == "done":
            bits = []
            if step.get("decision"):
                bits.append(f"结论 {step.get('decision')}")
            if step.get("output"):
                bits.append(f"交付 {elide_mid(step.get('output'), 84)}")
            if bits:
                label(left, " · ".join(bits), 10, color=T.TEXT2, anchor="w", wraplength=780, justify="left").pack(anchor="w", padx=(20, 0), pady=(3, 0))

    # ------------------------------------------------------------------ 最近动态 / 日志
    def _render_recent_logs(self):
        body = getattr(self, "recent_body", None)
        if body is None:
            return
        logs = self.state.get("logs", [])[-5:][::-1]
        if logs == self._recent_sig:
            return
        self._recent_sig = logs
        if not hasattr(self, "_recent_box"):
            self._recent_box = self._log_box(body, compact=True)
            self._recent_box.pack(fill="both", expand=True)
        self._fill_logs(self._recent_box, logs)

    @staticmethod
    def _log_box(parent, compact=False):
        box = ctk.CTkTextbox(parent, wrap="char", font=T.font(11 if compact else 13),
                             fg_color=T.SURFACE, text_color=T.TEXT2, height=180,
                             border_spacing=2 if compact else 14, corner_radius=12,
                             spacing1=4 if compact else 9, spacing3=4 if compact else 9)
        box.tag_config("time", foreground=T.MUTED)
        for name, (bg, fg, _) in LOG_LEVELS.items():
            box.tag_config(name, foreground=fg, background=bg)
        return box

    @staticmethod
    def _fill_logs(box, logs):
        box.configure(state="normal")
        box.delete("1.0", "end")
        if not logs:
            box.insert("end", "暂无操作记录", "time")
        for idx, log in enumerate(logs):
            if idx:
                box.insert("end", "\n")
            date = str(log.get("ts") or "")[5:10]
            stamp = str(log.get("time") or "")
            box.insert("end", (date + " " + stamp).strip() + "   ", "time")
            level = log.get("level", "info")
            if level not in LOG_LEVELS:
                level = "info"
            box.insert("end", " " + LOG_LEVELS[level][2] + " ", level)
            box.insert("end", "   " + str(log.get("message", "")), ())
        box.configure(state="disabled")
        box.yview_moveto(0)

    def _render_logs(self):
        logs = self.state.get("logs", [])
        sig = (len(logs), logs[-120:])
        if self._logs_sig == sig:
            return
        if not hasattr(self, "_logs_box"):
            wrap = flat_frame(self.views["logs"])
            wrap.pack(fill="both", expand=True, padx=28, pady=(4, 24))
            top = flat_frame(wrap)
            top.pack(fill="x", pady=(0, 10))
            self._log_count = label(top, "", 12, color=T.TEXT2)
            self._log_count.pack(side="left")
            button(top, "导出日志", self._export_logs, kind="secondary", height=30,
                   width=76, font=T.font(11, "bold")).pack(side="right")
            label(top, "日志同时写入状态文件", 11, color=T.MUTED).pack(side="right", padx=(0, 10))
            self._logs_box = self._log_box(wrap)
            self._logs_box.pack(fill="both", expand=True)
        self._log_count.configure(text=f"共 {len(logs)} 条运行记录 · 显示最近 {min(len(logs), 120)} 条")
        self._fill_logs(self._logs_box, sig[1][::-1])
        self._logs_sig = sig

    def _export_logs(self):
        logs = list(reversed(self.state.get("logs", [])))
        if not logs:
            self._toast("暂无日志可导出", "warn")
            return
        default_name = f"BuddyDock-日志-{datetime.now().strftime('%Y%m%d-%H%M%S')}.txt"
        path = filedialog.asksaveasfilename(
            parent=self.root,
            title="导出运行日志",
            initialfile=default_name,
            defaultextension=".txt",
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            Path(path).write_text(format_logs(logs), encoding="utf-8-sig")
        except Exception as exc:  # noqa: BLE001
            self._toast(f"日志导出失败：{exc}", "error")
            return
        self._toast(f"已导出 {len(logs)} 条日志", "success")

    # ------------------------------------------------------------------ 虚拟机模板页
    def _render_templates(self):
        if self._templates_sig == self.env["l3"]:
            return
        self._templates_sig = copy.deepcopy(self.env["l3"])
        view = self.views["templates"]
        for child in view.winfo_children():
            child.destroy()
        env = self.env
        l3 = env["l3"]
        templates = l3.get("templates") or []
        detected = l3.get("detected_vms") or []
        wrap = flat_frame(view)
        wrap.pack(fill="x", padx=28, pady=(4, 24))
        if l3.get("pending"):
            status_card = card(wrap)
            status_card.pack(fill="x")
            si = flat_frame(status_card)
            si.pack(fill="x", padx=22, pady=18)
            label(si, "正在检测 VirtualBox 系统级隔离环境…", 15, "bold").pack(anchor="w")
            label(
                si,
                "检测完成后会自动刷新本页；期间创建 L3 槽位会在检测完成后继续。",
                12,
                color=T.TEXT2,
                anchor="w",
            ).pack(anchor="w", pady=(6, 0))
            return

        # 引擎状态卡片
        status_card = card(wrap)
        status_card.pack(fill="x")
        si = flat_frame(status_card)
        si.pack(fill="x", padx=22, pady=18)
        left = flat_frame(si)
        left.pack(side="left", fill="x", expand=True)
        head = flat_frame(left)
        head.pack(fill="x")
        ctk.CTkLabel(
            head,
            text="L3",
            width=48,
            height=48,
            corner_radius=13,
            fg_color=TIER_META[TIER_L3]["soft"],
            text_color=TIER_META[TIER_L3]["color"],
            font=T.mono(16, "bold"),
        ).pack(side="left")
        hbox = flat_frame(head)
        hbox.pack(side="left", padx=(12, 0))
        label(hbox, "VirtualBox 系统级隔离", 16, "bold").pack(anchor="w")
        if l3["available"]:
            ver = l3.get("version") or ""
            sub = f"VBoxManage {ver}".strip()
            label(hbox, sub, 11, color=T.TEXT2).pack(anchor="w", pady=(3, 0))
        else:
            label(hbox, "尚未检测到 VirtualBox 运行时", 11, color=T.WARN_FG).pack(anchor="w", pady=(3, 0))
        if l3["available"]:
            pill(si, "引擎可用", T.SUCCESS_BG, T.SUCCESS_FG, padx=10, pady=4).pack(side="right", anchor="n")
        else:
            pill(si, "引擎未检测到", T.WARN_BG, T.WARN_FG, padx=10, pady=4).pack(side="right", anchor="n")
        if l3["available"]:
            label(left, f"程序路径  {l3.get('path', '—')}", 11, color=T.MUTED).pack(anchor="w", pady=(10, 0))
        else:
            label(
                left,
                (l3.get("error") or "未检测到 VirtualBox") + "。请安装 VirtualBox 7.x 并确保 VBoxManage 可用。",
                12,
                color=T.TEXT2,
                wraplength=860,
                justify="left",
                anchor="w",
            ).pack(anchor="w", pady=(10, 0))

        # 准备步骤
        steps_card = card(wrap)
        steps_card.pack(fill="x", pady=(14, 0))
        st = flat_frame(steps_card)
        st.pack(fill="x", padx=22, pady=18)
        label(st, "准备一个可克隆的系统级模板", 15, "bold").pack(anchor="w")
        steps = [
            ("01", "安装 VirtualBox 7.x（Windows 11 家庭版也可使用），确认 VBoxManage 可运行。"),
            ("02", "新建一台 Windows 虚拟机，安装并配置好目标软件（例如 WorkBuddy 或 Codex），完成必要的首次启动。"),
            ("03", "彻底关机该虚拟机，作为干净模板；不要把正在运行的虚拟机和常用机登记为模板。"),
            ("04", "在下方「登记已有虚拟机」中把它登记为 L3 模板；创建 L3 槽位时 BuddyDock 会克隆独立副本。"),
        ]
        for num, text in steps:
            row = flat_frame(st)
            row.pack(fill="x", pady=5)
            label(row, num, 11, "bold", TIER_META[TIER_L3]["color"]).pack(side="left", padx=(0, 10))
            label(row, text, 12, color=T.TEXT2, anchor="w", justify="left", wraplength=880).pack(side="left", fill="x", expand=True)
        label(
            st,
            "模板只被读取克隆，BuddyDock 不会修改模板本身；克隆出的虚拟机拥有独立磁盘、注册表与虚拟网卡。",
            11,
            color=T.MUTED,
            wraplength=880,
            justify="left",
            anchor="w",
        ).pack(anchor="w", pady=(8, 0))

        # 已登记模板
        tpl_card = card(wrap)
        tpl_card.pack(fill="x", pady=(14, 0))
        ti = flat_frame(tpl_card)
        ti.pack(fill="x", padx=22, pady=18)
        thead = flat_frame(ti)
        thead.pack(fill="x", pady=(0, 8))
        label(thead, f"已登记模板 · {len(templates)}", 15, "bold").pack(side="left")
        label(thead, "新 L3 槽位默认使用「默认模板」", 11, color=T.MUTED).pack(side="right")
        if not templates:
            empty = ctk.CTkFrame(ti, fg_color=T.SURFACE_ALT, corner_radius=10, border_width=1, border_color="#EDF1F7")
            empty.pack(fill="x")
            label(
                empty,
                "还没有登记任何系统级模板。按上方步骤准备一台关机状态的 VirtualBox 虚拟机后，在下方登记即可。",
                12,
                color=T.TEXT2,
                wraplength=860,
                justify="left",
                anchor="w",
            ).pack(anchor="w", padx=16, pady=14)
        for tpl in templates:
            row_frame = ctk.CTkFrame(ti, fg_color=T.SURFACE_ALT, corner_radius=10, border_width=1, border_color="#EDF1F7")
            row_frame.pack(fill="x", pady=4)
            row = flat_frame(row_frame)
            row.pack(fill="x", padx=14, pady=11)
            left_box = flat_frame(row)
            left_box.pack(side="left", fill="x", expand=True)
            label(left_box, tpl["name"], 13, "bold").pack(anchor="w")
            if tpl.get("note"):
                label(left_box, tpl["note"], 11, color=T.MUTED).pack(anchor="w", pady=(2, 0))
            right_box = flat_frame(row)
            right_box.pack(side="right")
            is_default = env["l3"].get("default_template") == tpl["name"]
            if is_default:
                pill(right_box, "默认模板", TIER_META[TIER_L3]["soft"], TIER_META[TIER_L3]["text"], padx=9, pady=3).pack(
                    side="left", padx=(0, 6)
                )
            else:
                button(
                    right_box,
                    "设为默认",
                    lambda name=tpl["name"]: self._set_default_template(name),
                    kind="secondary",
                    height=30,
                    width=78,
                ).pack(side="left", padx=(0, 6))
            button(
                right_box,
                "移除",
                lambda name=tpl["name"]: self._remove_template(name),
                kind="danger",
                height=30,
                width=52,
            ).pack(side="left")

        # 登记已有虚拟机
        if l3["available"] and not self.demo:
            candidates = [v for v in detected if v not in [t["name"] for t in templates]]
            add_card = card(wrap)
            add_card.pack(fill="x", pady=(14, 0))
            ai = flat_frame(add_card)
            ai.pack(fill="x", padx=22, pady=18)
            label(ai, "登记已有虚拟机为模板", 15, "bold").pack(anchor="w")
            label(
                ai,
                "从 VirtualBox 已注册的虚拟机中选择一台已关机、已安装目标软件的虚拟机。",
                11,
                color=T.MUTED,
            ).pack(anchor="w", pady=(3, 10))
            form = flat_frame(ai)
            form.pack(fill="x")
            self._tpl_var = tk.StringVar(value=candidates[0] if candidates else "暂无可用虚拟机")
            self._tpl_note_var = tk.StringVar(value="")
            combo = ctk.CTkOptionMenu(
                form,
                values=candidates if candidates else ["暂无可用虚拟机"],
                variable=self._tpl_var,
                width=270,
                height=36,
                corner_radius=9,
                fg_color="#EEF2F8",
                button_color="#DCE5F4",
                button_hover_color="#CBD8EE",
                text_color=T.TEXT,
                dropdown_fg_color=T.SURFACE,
                dropdown_text_color=T.TEXT,
                dropdown_hover_color=T.ACCENT_SOFT,
                font=T.font(12),
                dynamic_resizing=False,
                state="normal" if candidates else "disabled",
            )
            combo.pack(side="left")
            ctk.CTkEntry(
                form,
                textvariable=self._tpl_note_var,
                placeholder_text="备注（可选），例如：Windows 11 · WorkBuddy 预装",
                width=330,
                height=36,
                corner_radius=9,
                fg_color=T.SURFACE_ALT,
                border_color=T.BORDER_STRONG,
                font=T.font(12),
                text_color=T.TEXT,
            ).pack(side="left", padx=(10, 0))
            btn = button(
                form,
                "登记模板",
                lambda: self._register_template_clicked(candidates),
                kind="primary",
                height=36,
                width=96,
            )
            btn.pack(side="left", padx=(10, 0))
            if not candidates:
                btn.configure(state="disabled", fg_color="#C9D3E5", text_color="#FFFFFF")
                label(
                    ai,
                    "未发现尚未登记的 VirtualBox 虚拟机。请先创建一台已安装目标软件并关机的虚拟机。",
                    11,
                    color=T.WARN_FG,
                ).pack(anchor="w", pady=(8, 0))
        elif self.demo:
            note = ctk.CTkFrame(wrap, fg_color="#FFF8EA", corner_radius=12, border_width=1, border_color="#F6E3B8")
            note.pack(fill="x", pady=(14, 0))
            label(
                note,
                "演示模式已预置 1 个模板和 1 个 L3 槽位。真实模式下，这里会列出 VirtualBox 中已注册的虚拟机供登记。",
                12,
                color=T.WARN_FG,
                wraplength=880,
                justify="left",
                anchor="w",
            ).pack(anchor="w", padx=18, pady=13)

    def _register_template_clicked(self, candidates: list[str]):
        name = (self._tpl_var.get() if getattr(self, "_tpl_var", None) else "").strip()
        if not candidates or not name or name == "暂无可用虚拟机":
            self._toast("没有可登记为模板的虚拟机", "warn")
            return
        note = (self._tpl_note_var.get() if getattr(self, "_tpl_note_var", None) else "").strip()
        self._run_async(
            "登记模板",
            lambda: self.engine.register_template(name, note),
            on_done=lambda _res: self._on_template_changed(f"已登记模板「{name}」"),
        )

    def _remove_template(self, name: str):
        self._run_async(
            "移除模板",
            lambda: self.engine.remove_template(name),
            on_done=lambda _res: self._on_template_changed(f"已移除模板登记「{name}」"),
        )

    def _set_default_template(self, name: str):
        self._run_async(
            "设置默认模板",
            lambda: self.engine.set_default_template(name),
            on_done=lambda _res: self._on_template_changed(f"已将「{name}」设为默认模板"),
        )

    def _on_template_changed(self, message: str):
        self._force_state_refresh()
        self._refresh_environment(toast=False)
        self._toast(message, "success")

    # ------------------------------------------------------------------ 设置页
    def _set_plan_objective(self, objective: str):
        try:
            meta = self.engine.set_plan_objective(objective)
        except EngineError as exc:
            self._toast(str(exc), "error")
            return
        self._force_state_refresh()
        self._toast(f"智能方案目标已切换为「{meta['label']}」", "success")

    def _set_hidden_mode(self, mode: str):
        mode = str(mode or "").strip().lower()
        if mode not in VALID_HIDDEN_MODES:
            return
        try:
            self.engine.set_hidden_mode(mode)
        except EngineError as exc:
            self._toast(str(exc), "error")
            return
        self._force_state_refresh()
        if mode == HIDDEN_MODE_OFF:
            self._toast("隐藏桌面：关闭 —— 所有软件都在普通桌面显示，加入画布也不再自动隐藏", "info")
        elif mode == HIDDEN_MODE_CANVAS:
            self._toast("隐藏桌面：只隐藏画布内应用 —— 仅加入画布的软件/直连窗口自动迁入隐藏桌面，未加入画布的隔离槽位正常显示", "success")
        else:
            self._toast("隐藏桌面：全部隐藏（实验）—— 所有 L2 隔离槽位（含未加入画布）都运行在隐藏桌面", "success")

    def _set_hidden_desktop(self, enabled: bool):
        """兼容旧调用：True = 全部隐藏，False = 只隐藏画布内应用。"""
        self._set_hidden_mode(HIDDEN_MODE_ALL if enabled else HIDDEN_MODE_CANVAS)

    def _render_settings(self):
        settings = self.state.get("settings") or {}
        running = bool(self._bridge_server and self._bridge_server.running)
        sig = (self.env, running)
        cur_obj = planner.objective_meta(settings.get("plan_objective"))["id"]
        hidden_mode = self._hidden_mode()
        hidden_meta = hidden_mode_meta(hidden_mode)
        hint = f"当前模式：{hidden_meta['label']} · {hidden_meta['desc']}"
        if self._settings_sig == sig:
            self._objective_var.set(planner.OBJECTIVES[cur_obj]["label"])
            self._hidden_var.set(hidden_meta["label"])
            if self._hidden_hint.cget("text") != hint:
                self._hidden_hint.configure(text=hint)
            return
        self._settings_sig = copy.deepcopy(sig)
        view = self.views["settings"]
        for child in view.winfo_children():
            child.destroy()
        env = self.env
        wrap = flat_frame(view)
        wrap.pack(fill="x", padx=28, pady=(4, 24))

        # 运行环境
        c1 = card(wrap)
        c1.pack(fill="x")
        i1 = flat_frame(c1)
        i1.pack(fill="x", padx=22, pady=18)
        label(i1, "运行环境", 15, "bold").pack(anchor="w", pady=(0, 10))
        rows = [
            ("操作系统", env["os"]),
            ("运行模式", "演示模式 · 不创建真实用户或虚拟机" if env["demo"] else "本机模式 · 真实隔离"),
            (
                "管理员权限",
                "已授权"
                if env["admin"]
                else ("演示模式无需管理员权限" if env["demo"] else "未授权 · 准备 L2 时按需弹出 UAC"),
            ),
            (
                "程序版本",
                f"v{APP_VERSION} · " + ("安装版可执行文件" if is_frozen() else "源码运行"),
            ),
            ("状态文件", env["state_file"]),
            ("隔离根目录", env["work_root"]),
            ("L2 引擎", env["l2"]["provider"]),
        ]
        grid = flat_frame(i1)
        grid.pack(fill="x")
        grid.grid_columnconfigure(1, weight=1)
        for i, (k, v) in enumerate(rows):
            label(grid, k, 11, "bold", T.MUTED).grid(row=i, column=0, sticky="w", pady=5, padx=(0, 14))
            ctk.CTkLabel(grid, text=str(v), font=T.mono(11), text_color=T.TEXT, anchor="w", justify="left").grid(
                row=i, column=1, sticky="w", pady=5
            )
        foot = flat_frame(i1)
        foot.pack(fill="x", pady=(12, 0))
        button(foot, "打开数据目录", lambda: self._open_folder(env["data_dir"]), kind="secondary", height=34, width=112).pack(
            side="left"
        )
        if env["demo"]:
            button(foot, "重置演示数据", self._confirm_reset_demo, kind="danger", height=34, width=112).pack(
                side="left", padx=(8, 0)
            )

        # 隔离引擎
        c2 = card(wrap)
        c2.pack(fill="x", pady=(14, 0))
        i2 = flat_frame(c2)
        i2.pack(fill="x", padx=22, pady=18)
        label(i2, "隔离引擎", 15, "bold").pack(anchor="w", pady=(0, 10))
        for tier in (TIER_L2, TIER_L3):
            meta = TIER_META[tier]
            row_frame = ctk.CTkFrame(i2, fg_color=T.SURFACE_ALT, corner_radius=10, border_width=1, border_color="#EDF1F7")
            row_frame.pack(fill="x", pady=4)
            row = flat_frame(row_frame)
            row.pack(fill="x", padx=14, pady=10)
            ctk.CTkLabel(
                row,
                text=tier,
                width=36,
                height=32,
                corner_radius=8,
                fg_color=meta["soft"],
                text_color=meta["color"],
                font=T.mono(11, "bold"),
            ).pack(side="left")
            tbox = flat_frame(row)
            tbox.pack(side="left", padx=(12, 0), fill="x", expand=True)
            label(tbox, meta["name"], 13, "bold").pack(anchor="w")
            if tier == TIER_L2:
                sub = "Windows 本地用户 + 进程令牌 + 独立安装副本"
                status_text, status_fg = "就绪", T.SUCCESS_FG
                btn_text, cmd = None, None
            else:
                l3 = env["l3"]
                if l3.get("pending"):
                    sub = "正在检测 VirtualBox（VBoxManage）…"
                    status_text, status_fg = "检测中", T.TEXT2
                elif l3["available"]:
                    sub = f"VirtualBox {l3.get('version') or ''} · 已登记模板 {len(l3.get('templates') or [])} 个"
                    status_text = "就绪" if l3.get("templates") else "待登记模板"
                    status_fg = T.SUCCESS_FG if l3.get("templates") else T.WARN_FG
                else:
                    sub = "未检测到 VirtualBox（VBoxManage）"
                    status_text, status_fg = "待配置", T.WARN_FG
                btn_text, cmd = "管理模板", lambda: self._switch_view("templates")
            label(tbox, sub, 11, color=T.MUTED).pack(anchor="w", pady=(2, 0))
            if cmd:
                button(row, btn_text, cmd, kind="secondary", height=30, width=82).pack(side="right", padx=(8, 0))
            label(row, status_text, 11, "bold", status_fg).pack(side="right")

        # 智能方案
        cp = card(wrap)
        cp.pack(fill="x", pady=(14, 0))
        ip = flat_frame(cp)
        ip.pack(fill="x", padx=22, pady=18)
        label(ip, "智能方案", 15, "bold").pack(anchor="w")
        label(
            ip,
            "拖入软件时「智能推荐」会按此目标自动选择 L2/L3 与槽位数量；MCP 工具 buddydock_plan_auto 与 CLI plan 也使用它。",
            12,
            color=T.TEXT2,
            anchor="w",
            justify="left",
            wraplength=880,
        ).pack(anchor="w", pady=(6, 10))
        obj_label_to_id = {meta["label"]: key for key, meta in planner.OBJECTIVES.items()}
        self._objective_var = obj_var = tk.StringVar(value=planner.OBJECTIVES[cur_obj]["label"])
        ctk.CTkSegmentedButton(
            ip,
            values=list(obj_label_to_id.keys()),
            variable=obj_var,
            command=lambda value: self._set_plan_objective(obj_label_to_id.get(value, "balanced")),
            font=T.font(12, "bold"),
            height=34,
            corner_radius=9,
            fg_color="#E9EEF7",
            selected_color=T.ACCENT,
            selected_hover_color=T.ACCENT_HOVER,
            unselected_color="#E9EEF7",
            unselected_hover_color="#DDE5F2",
            text_color="#FFFFFF",
        ).pack(anchor="w", pady=(0, 8))
        label(
            ip,
            " · ".join(f"{meta['label']}：{meta['desc']}" for meta in planner.OBJECTIVES.values()),
            11,
            color=T.MUTED,
            anchor="w",
            justify="left",
            wraplength=880,
        ).pack(anchor="w")

        # 隐藏桌面（实验）
        ch = card(wrap)
        ch.pack(fill="x", pady=(14, 0))
        ih = flat_frame(ch)
        ih.pack(fill="x", padx=22, pady=18)
        label(ih, "隐藏桌面（实验）", 15, "bold").pack(anchor="w")
        label(
            ih,
            "画布与隔离软件的窗口可以迁入独立隐藏桌面：不显示窗口、不抢前台、不进任务栏，"
            "由隐藏桌面代理提供界面快照/操作与离屏截图；隐藏桌面模式下 L3 虚拟机改为后台无窗口（headless）启动。"
            "可选模式：关闭（不自动隐藏，画布照常可用）/ 只隐藏画布内应用（仅加入画布的软件与直连窗口自动迁入隐藏桌面，"
            "未加入画布的隔离槽位正常显示）/ 全部隐藏（所有 L2 槽位含未加入画布都迁入隐藏桌面）。"
            "模式只影响之后启动或加入的软件，已运行的请重启或点「临时显示到主桌面」/「切回隐藏桌面」；"
            "仅 UIA 控件模式（invoke / set_value 等）与离屏截图可靠，真实键鼠点击与拖拽不可用。",
            12,
            color=T.TEXT2,
            anchor="w",
            justify="left",
            wraplength=880,
        ).pack(anchor="w", pady=(6, 10))
        hidden_labels = {meta["label"]: mid for mid, meta in HIDDEN_MODES.items()}
        self._hidden_var = hidden_var = tk.StringVar(value=hidden_meta["label"])
        ctk.CTkSegmentedButton(
            ih,
            values=list(hidden_labels.keys()),
            variable=hidden_var,
            command=lambda value: self._set_hidden_mode(hidden_labels.get(value, HIDDEN_MODE_CANVAS)),
            font=T.font(12, "bold"),
            height=34,
            corner_radius=9,
            fg_color="#E9EEF7",
            selected_color=T.ACCENT,
            selected_hover_color=T.ACCENT_HOVER,
            unselected_color="#E9EEF7",
            unselected_hover_color="#DDE5F2",
            text_color="#FFFFFF",
        ).pack(anchor="w", pady=(0, 4))
        self._hidden_hint = label(ih, hint, 11, color=T.MUTED, anchor="w", justify="left", wraplength=880)
        self._hidden_hint.pack(anchor="w")

        # Agent 中转
        cb = card(wrap)
        cb.pack(fill="x", pady=(14, 0))
        ib = flat_frame(cb)
        ib.pack(fill="x", padx=22, pady=18)
        bridge_head = flat_frame(ib)
        bridge_head.pack(fill="x")
        label(bridge_head, "Agent 中转", 15, "bold").pack(side="left")
        bridge_running = self._bridge_server is not None and self._bridge_server.running
        if bridge_running:
            pill(bridge_head, "HTTP 运行中", T.SUCCESS_BG, T.SUCCESS_FG, padx=10, pady=4).pack(side="left", padx=(10, 0))
        else:
            pill(bridge_head, "HTTP 未启动", T.NEUTRAL_BG, T.TEXT2, padx=10, pady=4).pack(side="left", padx=(10, 0))
        label(
            ib,
            "让其他 AI Agent 通过 MCP stdio / 本机 HTTP / CLI 直接调用 BuddyDock 的隔离槽位与窗口能力，"
            "统一完成创建、准备、启动、停止与窗口聚焦。",
            12,
            color=T.TEXT2,
            anchor="w",
            justify="left",
            wraplength=880,
        ).pack(anchor="w", pady=(6, 10))
        mcp_cfg = suggested_mcp_config()["mcpServers"]["buddydock"]
        mcp_cmd = " ".join(
            [f'"{mcp_cfg["command"]}"'] + [f'"{a}"' if " " in str(a) else str(a) for a in mcp_cfg["args"]]
        )
        cli_parts = [mcp_cfg["command"]] + [a for a in mcp_cfg["args"] if a != "--mcp"] + ["status"]
        cli_cmd = " ".join(f'"{p}"' if " " in str(p) else str(p) for p in cli_parts)
        http_url = f"http://127.0.0.1:{DEFAULT_HTTP_PORT}"
        bridge_rows = [
            ("HTTP 地址", f"{http_url}  ·  " + ("运行中，Bearer Token 鉴权" if bridge_running else "未启动")),
            ("MCP 入口", mcp_cmd),
            ("访问 Token", str(bridge_token_path())),
            ("CLI 示例", cli_cmd),
        ]
        bgrid = flat_frame(ib)
        bgrid.pack(fill="x")
        bgrid.grid_columnconfigure(1, weight=1)
        for i, (k, v) in enumerate(bridge_rows):
            label(bgrid, k, 11, "bold", T.MUTED).grid(row=i, column=0, sticky="w", pady=4, padx=(0, 14))
            ctk.CTkLabel(
                bgrid, text=str(v), font=T.mono(11), text_color=T.TEXT, anchor="w", justify="left", wraplength=840
            ).grid(row=i, column=1, sticky="w", pady=4)
        bridge_btns = flat_frame(ib)
        bridge_btns.pack(fill="x", pady=(12, 0))
        if bridge_running:
            button(
                bridge_btns, "停止 HTTP 中转", self._stop_bridge_server, kind="danger", height=34, width=124
            ).pack(side="left")
        else:
            button(
                bridge_btns, "启动 HTTP 中转", self._start_bridge_server, kind="primary", height=34, width=124
            ).pack(side="left")
        button(
            bridge_btns, "复制 MCP 配置", self._copy_mcp_config, kind="secondary", height=34, width=118
        ).pack(side="left", padx=(8, 0))
        button(
            bridge_btns, "复制 CLI 示例", self._copy_bridge_cli, kind="secondary", height=34, width=112
        ).pack(side="left", padx=(8, 0))
        button(
            bridge_btns, "复制访问 Token", self._copy_bridge_token, kind="secondary", height=34, width=124
        ).pack(side="left", padx=(8, 0))

        # 安全与合规
        c3 = card(wrap)
        c3.pack(fill="x", pady=(14, 0))
        i3 = flat_frame(c3)
        i3.pack(fill="x", padx=22, pady=18)
        label(i3, "安全与合规边界", 15, "bold").pack(anchor="w", pady=(0, 8))
        notes = [
            "只复制或克隆你提供的软件，不修改官方客户端文件，不注入进程，不代理网络请求。",
            "新建 L2 槽位默认不映射宿主的桌面、文档等个人文件夹。已有槽位保留原有共享权限。新建 L3 克隆默认关闭剪贴板共享和拖放。",
            "停止 L2 客户端时会把该账号的登录凭据（WorkBuddy 的 auth 目录、Codex 的 ~/.codex/auth.json 等）"
            "用本机 DPAPI 加密归档到该槽位的 login 目录，下次启动自动恢复；移除槽位时会一并删除。",
            "L2 隔离用户密码随机生成并通过 DPAPI（Windows 数据保护接口）加密保存在本机，仅管理员与系统可解密；"
            "状态文件与界面不保存明文密码。",
            "移除 L2 槽位会删除对应的隔离用户、程序副本、登录态归档与凭据；移除 L3 槽位会删除克隆虚拟机，模板不受影响。",
        ]
        for text in notes:
            row = flat_frame(i3)
            row.pack(fill="x", pady=3)
            label(row, "·", 13, "bold", T.MUTED).pack(side="left", padx=(0, 8))
            label(row, text, 12, color=T.TEXT2, anchor="w", justify="left", wraplength=880).pack(side="left", fill="x", expand=True)

        # 关于
        c4 = card(wrap)
        c4.pack(fill="x", pady=(14, 0))
        i4 = flat_frame(c4)
        i4.pack(fill="x", padx=22, pady=16)
        label(i4, f"{APP_NAME} {APP_VERSION}", 14, "bold").pack(anchor="w")
        label(i4, "双引擎隔离工作台 · 应用级 L2 × 系统级 L3", 11, color=T.MUTED).pack(anchor="w", pady=(3, 0))

    def _start_bridge_server(self, silent: bool = False) -> bool:
        if self._bridge_server is not None and self._bridge_server.running:
            if not silent:
                self._toast("Agent 中转已在运行", "info")
            return True
        token = load_or_create_token()
        service = BridgeService(self.engine, read_only=False)
        server = BridgeHttpServer(service, host="127.0.0.1", port=DEFAULT_HTTP_PORT, token=token)
        try:
            server.start()
        except Exception as exc:  # noqa: BLE001
            if not silent:
                self._toast(f"启动 Agent 中转失败：{exc}", "error")
            return False
        self._bridge_server = server
        if self.active_view == "settings":
            self._render_settings()
        elif self.active_view == "canvas":
            self._refresh_canvas()
        if not silent:
            self._toast(f"Agent 中转已启动：{server.url}", "success")
        return True

    def _stop_bridge_server(self):
        server = self._bridge_server
        self._bridge_server = None
        if server is not None:
            try:
                server.stop()
            except Exception:  # noqa: BLE001
                pass
        if self.active_view == "settings":
            self._render_settings()
        elif self.active_view == "canvas":
            self._refresh_canvas()
        self._toast("Agent 中转已停止", "info")

    def _ensure_bridge_for_canvas(self) -> bool:
        """画布加入软件时自动确保 HTTP 中转在线；已在运行则直接复用。"""
        if self._bridge_server is not None and self._bridge_server.running:
            return True
        return self._start_bridge_server(silent=True)

    def _copy_to_clipboard(self, text: str, ok_message: str):
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
        except Exception as exc:  # noqa: BLE001
            self._toast(f"复制失败：{exc}", "error")
            return
        self._toast(ok_message, "success")

    def _copy_mcp_config(self):
        cfg = suggested_mcp_config()
        self._copy_to_clipboard(
            json.dumps(cfg, ensure_ascii=False, indent=2),
            "已复制 MCP 配置，粘贴到支持 MCP 的 Agent 客户端即可接入",
        )

    def _copy_bridge_cli(self):
        mcp_cfg = suggested_mcp_config()["mcpServers"]["buddydock"]
        parts = [mcp_cfg["command"]] + [a for a in mcp_cfg["args"] if a != "--mcp"] + ["status"]
        text = " ".join(f'"{p}"' if " " in str(p) else str(p) for p in parts)
        self._copy_to_clipboard(text, "已复制 CLI 示例命令")

    def _copy_bridge_token(self):
        token = self._bridge_server.token if self._bridge_server is not None else load_or_create_token()
        self._copy_to_clipboard(token, "已复制 HTTP 中转访问 Token")

    def _confirm_reset_demo(self):
        try:
            self._active_dialog = ConfirmDialog(
                self,
                title="重置演示数据",
                heading="重置演示数据？",
                body="将清空当前演示槽位与日志，并重新生成一组 L2 / L3 示例客户端；真实模式的状态文件不受影响。",
                confirm_text="重置演示",
                danger=True,
                on_confirm=self._reset_demo,
            )
        except Exception as exc:  # noqa: BLE001
            self._toast(f"无法打开确认窗口：{exc}", "error")

    def _reset_demo(self):
        def worker():
            self.engine.reset_demo()
            self.engine.environment_info(force=True)
            return True

        self._run_async(
            "重置演示数据",
            worker,
            on_done=lambda _res: self._on_reset_done(),
        )

    def _on_reset_done(self):
        self._force_state_refresh()
        self._refresh_environment(toast=False)
        self._toast("演示数据已重置", "success")

    # ------------------------------------------------------------------ 环境与刷新
    def _refresh_environment(self, toast: bool = False, initial: bool = False):
        def on_error(exc):
            self._toast(f"环境检测失败：{exc}", "error")
            if initial:
                self.env["l3"].pop("pending", None)
                self._env_ready = True
                self._refresh_env_ui()
                if self.active_view == "templates":
                    self._render_templates()
                elif self.active_view == "settings":
                    self._render_settings()
                self._flush_pending_wizard()

        self._run_async(
            "检测运行环境",
            lambda: self.engine.environment_info(force=True),
            on_done=lambda env: self._on_env_loaded(env, toast, initial=initial),
            on_error=on_error,
        )

    def _on_env_loaded(self, env: dict, toast: bool = False, initial: bool = False):
        self.env = env
        self._env_ready = True
        self._refresh_env_ui()
        if self.active_view == "templates":
            self._render_templates()
        elif self.active_view == "settings":
            self._render_settings()
        if toast:
            self._toast("运行环境已刷新", "success")
        self._flush_pending_wizard()

    def _flush_pending_wizard(self):
        source = self._pending_wizard_source
        if source is None or not self._env_ready:
            return
        self._pending_wizard_source = None
        self._open_wizard(source)

    def _refresh_env_ui(self):
        self._refresh_header_chips()
        if not getattr(self, "_env_rows", None):
            return
        # 侧栏
        rows = self._env_rows
        rows["l2"]["dot"].configure(text_color="#34D399")
        rows["l2"]["text"].configure(text="L2 应用级 · 已就绪")
        l3 = self.env["l3"]
        if self.demo:
            l3_text, l3_color = "L3 系统级 · 演示模拟", "#A78BFA"
        elif l3.get("pending"):
            l3_text, l3_color = "L3 系统级 · 检测中…", T.SIDEBAR_MUTED
        elif l3["available"] and l3.get("templates"):
            l3_text, l3_color = "L3 系统级 · 已就绪", "#34D399"
        elif l3["available"]:
            l3_text, l3_color = "L3 系统级 · 待登记模板", "#FBBF24"
        else:
            l3_text, l3_color = "L3 系统级 · 未检测到", "#FBBF24"
        rows["l3"]["dot"].configure(text_color=l3_color)
        rows["l3"]["text"].configure(text=l3_text)
        if self.demo:
            admin_text, admin_color = "演示模式 · 不写系统", T.SIDEBAR_MUTED
        elif self.env["admin"]:
            admin_text, admin_color = "管理员 · 已授权", "#34D399"
        else:
            admin_text, admin_color = "管理员 · 按需提权", "#FBBF24"
        rows["admin"]["dot"].configure(text_color=admin_color)
        rows["admin"]["text"].configure(text=admin_text)
        self.side_mode_pill.configure(text="DEMO" if self.demo else "LOCAL")

    def _refresh_header_chips(self):
        holder = getattr(self, "header_chips", None)
        if holder is None:
            return
        env = self.env["l3"]
        key = (env.get("pending"), env.get("available"), bool(env.get("templates")))
        if key == getattr(self, "_header_key", None):
            self._show_job_count()
            return
        self._header_key = key
        for child in holder.winfo_children():
            child.destroy()
        self._job_pill = pill(holder, "", T.ACCENT_SOFT, T.ACCENT_TEXT, padx=10, pady=4)
        self._env_pills = flat_frame(holder)
        self._env_pills.pack(side="left")
        self._show_job_count()
        holder = self._env_pills
        l3 = self.env["l3"]
        if self.demo:
            env_text, env_fg, env_bg = "L2 就绪 · L3 演示", TIER_META[TIER_L3]["text"], TIER_META[TIER_L3]["soft"]
            pill(holder, "演示模式", T.WARN_BG, T.WARN_FG, padx=10, pady=4).pack(side="left", padx=(8, 0))
        elif l3.get("pending"):
            env_text, env_fg, env_bg = "L2 就绪 · L3 检测中…", T.TEXT2, T.NEUTRAL_BG
        elif l3["available"] and l3.get("templates"):
            env_text, env_fg, env_bg = "L2 就绪 · L3 就绪", T.SUCCESS_FG, T.SUCCESS_BG
        elif l3["available"]:
            env_text, env_fg, env_bg = "L2 就绪 · L3 待登记模板", T.WARN_FG, T.WARN_BG
        else:
            env_text, env_fg, env_bg = "L2 就绪 · L3 未检测到", T.WARN_FG, T.WARN_BG
        pill(holder, env_text, env_bg, env_fg, padx=10, pady=4).pack(side="left", padx=(8, 0))
        button(
            holder,
            "刷新环境",
            lambda: self._refresh_environment(toast=True),
            kind="secondary",
            height=34,
            width=86,
            font=T.font(11, "bold"),
        ).pack(side="left", padx=(10, 0))

    def _show_job_count(self):
        if self._active_jobs:
            self._job_pill._label.configure(text=f"正在处理 {self._active_jobs} 项")
            self._job_pill.pack(side="left", before=self._env_pills, padx=(8, 0))
        else:
            self._job_pill.pack_forget()

    def _force_state_refresh(self):
        self.state = self.engine.snapshot()
        self._last_revision = self.state.get("revision", 0)
        self._refresh_for_revision()

    def _canvas_signature(self):
        settings = self.state.get("settings") or {}
        return (self.state.get("canvas"), self.state.get("slots"),
                settings.get("hidden_desktop"), settings.get("hidden_mode"))

    def _refresh_for_revision(self):
        # 每次快照独立；拖动预览不修改快照。仅同步可见页，其他页切入时按需更新。
        if self.active_view == "dashboard":
            self._render_dashboard_slots()
            self._render_recent_logs()
        elif self.active_view == "logs":
            self._render_logs()
        elif self.active_view == "canvas" and self._canvas_signature() != self._canvas_sig:
            self._refresh_canvas()
        elif self.active_view == "collab":
            self._render_collab()
        elif self.active_view == "settings":
            self._render_settings()

    def _run_async(self, label_text: str, fn, on_done=None, on_error=None):
        self._active_jobs += 1
        self._refresh_header_chips()

        def worker():
            try:
                result = fn()
                self.ui_queue.put(("done", on_done, result, label_text))
            except Exception as exc:  # noqa: BLE001
                self.ui_queue.put(("error", on_error, exc, label_text))

        threading.Thread(target=worker, daemon=True, name=f"buddydock-{label_text}").start()

    def _poll(self):
        try:
            while True:
                kind, callback, payload, label_text = self.ui_queue.get_nowait()
                self._active_jobs = max(0, self._active_jobs - 1)
                self._refresh_header_chips()
                try:
                    if kind == "done":
                        if callback:
                            callback(payload)
                    else:
                        if callback:
                            callback(payload)
                        else:
                            self._toast(f"{label_text}失败：{payload}", "error")
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
        except queue.Empty:
            pass
        try:
            import time
            if self.active_view == "canvas" and time.monotonic() > getattr(self, "_window_check", 0):
                self._window_check = time.monotonic() + 2
                offline = {s["id"] for s in self._slot_map().values() if s.get("status") == "已断开"}
                if offline != getattr(self, "_offline", set()):
                    self._offline = offline
                    self._refresh_canvas()
            # 先读轻量版本号，状态未变化时不深拷贝整个状态
            if self.engine.revision_id() != self._last_revision:
                snap = self.engine.try_snapshot()
                if snap is not None and snap.get("revision") != self._last_revision:
                    self.state = snap
                    self._last_revision = snap.get("revision")
                    self._refresh_for_revision()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        self.root.after(130, self._poll)

    # ------------------------------------------------------------------ 提示条与生命周期
    def _toast(self, message: str, kind: str = "info"):
        if getattr(self, "_toast_after", None):
            try:
                self.root.after_cancel(self._toast_after)
            except Exception:
                pass
        colors = {
            "info": ("#111C31", "#FFFFFF"),
            "success": (T.SUCCESS_FG, "#FFFFFF"),
            "warn": (T.WARN_FG, "#FFFFFF"),
            "error": (T.DANGER_FG, "#FFFFFF"),
        }
        fg, text_color = colors.get(kind, colors["info"])
        if getattr(self, "_toast_frame", None) is not None:
            try:
                self._toast_frame.destroy()
            except Exception:
                pass
        frame = ctk.CTkFrame(self.root, fg_color=fg, corner_radius=12, border_width=0)
        prefix = {"success": "完成 · ", "error": "失败 · ", "warn": "注意 · "}.get(kind, "")
        lbl = ctk.CTkLabel(
            frame,
            text=prefix + str(message),
            font=T.font(12, "bold"),
            text_color=text_color,
            wraplength=560,
            justify="left",
        )
        lbl.pack(padx=16, pady=9)
        frame.place(relx=0.588, rely=0.968, anchor="s")
        frame.lift()
        self._toast_frame = frame
        self._toast_after = self.root.after(3200, self._hide_toast)

    def _hide_toast(self):
        frame = getattr(self, "_toast_frame", None)
        if frame is not None:
            try:
                frame.destroy()
            except Exception:
                pass
        self._toast_frame = None
        self._toast_after = None

    def _on_close(self):
        server = self._bridge_server
        self._bridge_server = None
        if server is not None:
            try:
                server.stop()
            except Exception:  # noqa: BLE001
                pass
        uiops.shutdown()
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        # 某些 Windows 环境下 CustomTkinter 首次着色标题栏后窗口可能停留在 withdrawn，启动时显式恢复
        try:
            self.root.deiconify()
            self.root.lift()
        except Exception:
            pass
        self.root.mainloop()
