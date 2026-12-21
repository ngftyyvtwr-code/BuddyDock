"""模态对话框：拖入后生成向导、移除确认、槽位详情。"""

from __future__ import annotations

import tkinter as tk
from datetime import datetime
from pathlib import Path

import customtkinter as ctk

from core.models import STATUS_META, TIER_L2, TIER_L3, TIER_META, default_slot_label, slot_color
from core.paths import resource_path
from . import theme as T
from .widgets import button, card, elide_mid, flat_frame, label, pill

ICON_PATH = resource_path("assets", "icon.ico")


class BaseDialog(ctk.CTkToplevel):
    def __init__(self, app, title: str, width: int, height: int):
        super().__init__(app.root)
        self.app = app
        # 注意：不要用 _w/_h 命名，Tk 控件内部用 _w 保存窗口路径名
        self._dialog_w = width
        self._dialog_h = height
        self.title(title)
        self.configure(fg_color=T.BG)
        self.geometry(f"{width}x{height}")
        self.resizable(False, False)
        self.transient(app.root)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.bind("<Escape>", lambda _e: self.cancel())
        try:
            self.iconbitmap(str(ICON_PATH))
        except Exception:
            pass
        self.after(20, self._center)
        self.after(80, self.grab_set)

    def _center(self):
        try:
            self.update_idletasks()
            rx = self.app.root.winfo_rootx()
            ry = self.app.root.winfo_rooty()
            rw = self.app.root.winfo_width()
            rh = self.app.root.winfo_height()
            x = rx + max(0, (rw - self._dialog_w) // 2)
            y = ry + max(0, (rh - self._dialog_h) // 2)
            self.geometry(f"{self._dialog_w}x{self._dialog_h}+{x}+{y}")
            self.lift()
            self.focus_force()
        except Exception:
            pass

    def cancel(self):
        try:
            self.grab_release()
        except Exception:
            pass
        self.destroy()


class CreateWizard(BaseDialog):
    PRESETS = {
        "智能推荐": (TIER_L2, TIER_L2),
        "混合 L2 + L3": (TIER_L2, TIER_L3),
        "应用级 ×2": (TIER_L2, TIER_L2),
        "系统级 ×2": (TIER_L3, TIER_L3),
    }

    def __init__(self, app, source: dict):
        self.source = source
        self.env = app.env
        self._l3_ready = bool(self.env["l3"]["available"]) and bool(self.env["l3"]["templates"])
        self._plan = None
        try:
            self._plan = app.engine.plan_auto(source, accounts=2, record=False)
        except Exception:  # noqa: BLE001
            self._plan = None
        super().__init__(app, "生成隔离客户端 — BuddyDock", 760, 690)
        self._build_ui()

    def _build_ui(self):
        wrap = flat_frame(self)
        wrap.pack(fill="both", expand=True, padx=26, pady=22)

        label(wrap, "生成两个隔离客户端", 21, "bold", T.TEXT).pack(anchor="w")
        label(
            wrap,
            "同一份软件来源，生成两份互不相通的独立实例；为每个客户端选择隔离级别。",
            12,
            color=T.TEXT2,
        ).pack(anchor="w", pady=(4, 14))

        # 来源卡片
        src = card(wrap, corner_radius=14)
        src.pack(fill="x", pady=(0, 14))
        row = flat_frame(src)
        row.pack(fill="x", padx=16, pady=13)
        badge = ctk.CTkLabel(
            row,
            text=str(self.source.get("name", "A"))[:1].upper(),
            width=42,
            height=42,
            corner_radius=11,
            fg_color=T.ACCENT_SOFT,
            text_color=T.ACCENT_TEXT,
            font=T.font(18, "bold"),
        )
        badge.pack(side="left")
        info = flat_frame(row)
        info.pack(side="left", fill="x", expand=True, padx=(12, 8))
        title_row = flat_frame(info)
        title_row.pack(fill="x")
        label(title_row, f"已识别：{self.source.get('name', '应用')}", 14, "bold").pack(side="left")
        kind_map = {
            "directory": "安装目录",
            "program": "主程序",
            "shortcut": "快捷方式",
            "installer-resolved": "安装包定位",
            "demo": "演示来源",
        }
        pill(
            title_row,
            kind_map.get(self.source.get("kind"), "已识别"),
            T.SUCCESS_BG,
            T.SUCCESS_FG,
            padx=8,
            pady=2,
        ).pack(side="left", padx=(8, 0))
        label(info, elide_mid(self.source.get("root", ""), 64), 11, color=T.MUTED).pack(anchor="w", pady=(4, 0))
        label(src, "BuddyDock 不会自动运行拖入的程序，只按隔离级别复制或克隆它；支持 WorkBuddy 与 Codex。", 11, color=T.MUTED).pack(
            anchor="w", padx=16, pady=(0, 12)
        )

        # 预设
        preset_row = flat_frame(wrap)
        preset_row.pack(fill="x", pady=(0, 10))
        label(preset_row, "快速分配", 12, "bold", T.TEXT2).pack(side="left", padx=(0, 12))
        preset = (self.app.state.get("settings") or {}).get("last_preset") or "智能推荐"
        if preset not in self.PRESETS:
            preset = "智能推荐"
        self.preset_var = tk.StringVar(value=preset)
        self.preset_seg = ctk.CTkSegmentedButton(
            preset_row,
            values=list(self.PRESETS.keys()),
            variable=self.preset_var,
            command=self._apply_preset,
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
        self.preset_seg.pack(side="left")
        self.plan_hint = label(wrap, "", 11, color=T.TEXT2, anchor="w", justify="left", wraplength=680)
        self.plan_hint.pack(fill="x", pady=(0, 10))
        self._refresh_plan_hint(preset)

        # 两个槽位行
        self.rows = []
        tiers = self._preset_tiers(preset)
        for idx, letter in enumerate(("A", "B")):
            tier = tiers[idx]
            row_frame = card(wrap, corner_radius=14)
            row_frame.pack(fill="x", pady=(0, 10), ipady=2)
            inner = flat_frame(row_frame)
            inner.pack(fill="x", padx=16, pady=12)
            inner.grid_columnconfigure(1, weight=1)

            color = slot_color(letter)
            badge = ctk.CTkLabel(
                inner,
                text=letter,
                width=42,
                height=42,
                corner_radius=12,
                fg_color=color["soft"],
                text_color=color["text"],
                font=T.font(18, "bold"),
            )
            badge.grid(row=0, column=0, rowspan=2, sticky="nw", padx=(0, 12))

            label_var = tk.StringVar(value=default_slot_label(self.source.get("name", "应用"), letter))
            entry = ctk.CTkEntry(
                inner,
                textvariable=label_var,
                font=T.font(13, "bold"),
                height=36,
                corner_radius=9,
                fg_color=T.SURFACE_ALT,
                border_color=T.BORDER_STRONG,
                text_color=T.TEXT,
                placeholder_text="客户端名称",
            )
            entry.grid(row=0, column=1, sticky="ew", padx=(0, 12))

            tier_var = tk.StringVar(value="L2 应用级" if tier == TIER_L2 else "L3 系统级")
            seg = ctk.CTkSegmentedButton(
                inner,
                values=["L2 应用级", "L3 系统级"],
                variable=tier_var,
                font=T.font(11, "bold"),
                height=34,
                width=208,
                corner_radius=9,
                fg_color="#EDF1F7",
                selected_color=TIER_META[tier]["color"],
                selected_hover_color=TIER_META[tier]["color"],
                unselected_color="#EDF1F7",
                unselected_hover_color="#E1E8F3",
                text_color="#FFFFFF",
            )
            seg.grid(row=0, column=2, sticky="e")

            desc = label(inner, "", 12, color=T.TEXT2, anchor="w", justify="left")
            desc.grid(row=1, column=1, columnspan=2, sticky="w", pady=(6, 0))
            warn = label(inner, "", 11, color=T.WARN_FG, anchor="w", justify="left", wraplength=590)
            warn.grid(row=2, column=1, columnspan=2, sticky="w", pady=(4, 0))

            row_data = {
                "letter": letter,
                "tier": tier,
                "label_var": label_var,
                "tier_var": tier_var,
                "seg": seg,
                "desc": desc,
                "warn": warn,
            }
            seg.configure(command=lambda value, r=row_data: self._on_tier_change(r, value))
            self.rows.append(row_data)
            self._update_row(row_data)

        # 底部
        footer = flat_frame(wrap)
        footer.pack(fill="x", pady=(8, 0))
        if self.app.demo:
            note = "演示模式：流程与真实版一致，但不会创建 Windows 用户、复制程序或克隆虚拟机。"
        else:
            note = "准备 L2 时会弹出一次管理员授权（UAC）；L3 将通过 VirtualBox 从模板克隆独立虚拟机。"
        label(footer, note, 11, color=T.MUTED, wraplength=430, justify="left", anchor="w").pack(
            side="left", fill="x", expand=True
        )
        button(footer, "取消", self.cancel, kind="secondary", width=84).pack(side="right", padx=(8, 0))
        self.submit_btn = button(footer, "生成 2 个隔离客户端", self._submit, kind="primary", width=178)
        self.submit_btn.pack(side="right")

    def _preset_tiers(self, value: str):
        if value == "智能推荐":
            rec = (self._plan or {}).get("recommended") or {}
            specs = rec.get("specs") or []
            tiers = [s.get("tier") for s in specs[:2] if s.get("tier") in (TIER_L2, TIER_L3)]
            if len(tiers) == 2:
                return tuple(tiers)
            return (TIER_L2, TIER_L2)
        return self.PRESETS.get(value, (TIER_L2, TIER_L3))

    def _refresh_plan_hint(self, preset: str):
        hint = getattr(self, "plan_hint", None)
        if hint is None:
            return
        if preset != "智能推荐" or not self._plan:
            hint.configure(text="")
            return
        rec = self._plan.get("recommended") or {}
        obj = self._plan.get("objective") or {}
        if not rec:
            note = (self._plan.get("notes") or ["当前没有可推荐的新建方案"])[0]
            hint.configure(text=f"智能推荐：{note}", text_color=T.WARN_FG)
            return
        parts = [f"智能推荐（{obj.get('label', '均衡')} · 评分 {rec.get('score')}）：{rec.get('summary', '')}"]
        reasons = rec.get("reasons") or []
        if reasons:
            parts.append(reasons[0])
        warnings = rec.get("warnings") or []
        text = " · ".join(parts)
        if warnings:
            text += "  ⚠ " + warnings[0]
        hint.configure(text=text, text_color=T.WARN_FG if warnings else T.TEXT2)

    def _apply_preset(self, value: str):
        tiers = self._preset_tiers(value)
        self._refresh_plan_hint(value)
        for row, tier in zip(self.rows, tiers):
            row["tier"] = tier
            row["tier_var"].set("L2 应用级" if tier == TIER_L2 else "L3 系统级")
            self._update_row(row)

    def _on_tier_change(self, row: dict, value: str):
        row["tier"] = TIER_L2 if value.startswith("L2") else TIER_L3
        self._update_row(row)

    def _update_row(self, row: dict):
        tier = row["tier"]
        meta = TIER_META[tier]
        if tier == TIER_L2:
            row["desc"].configure(text="独立 Windows 用户 + 独立程序副本 + 独立登录态 · 轻量，推荐日常双开")
            row["warn"].configure(text="")
            row["seg"].configure(selected_color=meta["color"], selected_hover_color=meta["color"])
        else:
            row["desc"].configure(text="独立 VirtualBox 虚拟机 + 独立磁盘 / 注册表 / 网络 · 完整系统边界")
            if self._l3_ready:
                template = self.env["l3"]["templates"][0]["name"] if self.env["l3"]["templates"] else ""
                row["warn"].configure(text=f"将克隆默认模板：{template}")
            else:
                row["warn"].configure(
                    text="未检测到可用的 VirtualBox 模板：创建后将进入「待配置」，可在「虚拟机模板」登记模板后再准备。"
                )
            row["seg"].configure(selected_color=meta["color"], selected_hover_color=meta["color"])

    def _submit(self):
        specs = []
        for row in self.rows:
            name = row["label_var"].get().strip()
            if not name:
                self.app._toast("请填写客户端名称", "warn")
                return
            if len(name) > 40:
                self.app._toast("客户端名称不能超过 40 个字符", "warn")
                return
            specs.append({"label": name, "tier": row["tier"]})
        preset = self.preset_var.get()
        self.cancel()
        self.app._create_from_wizard(self.source, specs, preset)


class ConfirmDialog(BaseDialog):
    def __init__(self, app, *, title: str, heading: str, body: str, confirm_text: str, on_confirm, danger: bool = True):
        super().__init__(app, title, 500, 300)
        self._on_confirm = on_confirm
        wrap = flat_frame(self)
        wrap.pack(fill="both", expand=True, padx=26, pady=22)
        label(wrap, heading, 18, "bold").pack(anchor="w")
        label(wrap, body, 12, color=T.TEXT2, wraplength=440, justify="left", anchor="w").pack(
            anchor="w", pady=(10, 16), fill="x"
        )
        footer = flat_frame(wrap)
        footer.pack(side="bottom", fill="x")
        button(footer, "取消", self.cancel, kind="secondary", width=90).pack(side="right", padx=(8, 0))
        btn = button(footer, confirm_text, self._confirm, kind="primary", width=124)
        if danger:
            btn.configure(fg_color=T.DANGER, hover_color="#B91C1C")
        btn.pack(side="right")

    def _confirm(self):
        cb = self._on_confirm
        self.cancel()
        if cb:
            cb()


class SlotDetailDialog(BaseDialog):
    def __init__(self, app, slot: dict):
        super().__init__(app, f"客户端详情 — {slot['label']}", 660, 700)
        self.slot = slot
        self._build()

    def _build(self):
        slot = self.slot
        tier = TIER_META[slot["tier"]]
        status = STATUS_META.get(slot["status"], STATUS_META["ready"])
        wrap = flat_frame(self)
        wrap.pack(fill="both", expand=True, padx=24, pady=20)

        head = flat_frame(wrap)
        head.pack(fill="x")
        color = slot_color(slot.get("letter", "A"))
        ctk.CTkLabel(
            head,
            text=slot.get("letter", "A"),
            width=46,
            height=46,
            corner_radius=12,
            fg_color=color["soft"],
            text_color=color["text"],
            font=T.font(20, "bold"),
        ).pack(side="left")
        title_box = flat_frame(head)
        title_box.pack(side="left", padx=(12, 0), fill="x", expand=True)
        label(title_box, slot["label"], 17, "bold").pack(anchor="w")
        label(title_box, f"{tier['badge']} · 隔离指纹 {slot['isolation_id']}", 11, color=T.TEXT2).pack(
            anchor="w", pady=(3, 0)
        )
        pill(head, f"● {status['label']}", status["bg"], status["fg"], padx=10, pady=4).pack(side="right")

        body = card(wrap, corner_radius=14)
        body.pack(fill="both", expand=True, pady=(14, 12))
        rows = [
            ("软件来源", slot.get("source", {}).get("root", "—")),
            ("启动程序", slot.get("source", {}).get("exe", "—")),
            ("创建时间", _fmt_ts(slot.get("created_at"))),
            ("最近更新", _fmt_ts(slot.get("updated_at"))),
        ]
        if slot["tier"] == TIER_L2 and slot.get("l2"):
            l2 = slot["l2"]
            login = slot.get("login") or {}
            if login.get("saved_at"):
                login_text = f"已加密保存 {login.get('files', 0)} 项 · {_fmt_ts(login.get('saved_at'))}"
                if login.get("restored_at"):
                    login_text += f" · 最近恢复 {_fmt_ts(login.get('restored_at'))}"
            else:
                login_text = "尚未保存（停止客户端时自动加密归档，启动时自动恢复）"
            if login.get("last_error"):
                login_text += f" · 上次保存失败：{login['last_error']}"
            rows += [
                ("隔离用户", f"{slot.get('l2', {}).get('user', '—')}（独立本地 Windows 用户）"),
                ("程序副本", l2.get("install_dir", "—")),
                ("数据目录", l2.get("data_dir", "—")),
                ("登录态归档", login_text),
                ("凭据保护", "DPAPI 本机加密，仅管理员 / 系统可解密，状态文件不保存明文密码"),
            ]
        elif slot.get("l3"):
            l3 = slot["l3"]
            rows += [
                ("虚拟机", l3.get("vm_name", "—")),
                ("模板", l3.get("template") or "尚未绑定"),
                ("虚拟磁盘目录", l3.get("vm_dir", "—")),
                ("资源配额", f"{l3.get('memory_mb', 6144)} MB 内存 · {l3.get('cpus', 2)} 个 vCPU · NAT 网络"),
            ]
        if slot.get("last_error"):
            rows.append(("最近错误", slot["last_error"]))

        grid = flat_frame(body)
        grid.pack(fill="both", expand=True, padx=16, pady=14)
        grid.grid_columnconfigure(1, weight=1)
        for idx, (key, val) in enumerate(rows):
            label(grid, key, 11, "bold", T.MUTED).grid(row=idx, column=0, sticky="nw", pady=5, padx=(0, 12))
            ctk.CTkLabel(
                grid,
                text=str(val),
                font=T.mono(11),
                text_color=T.DANGER_FG if key == "最近错误" else T.TEXT,
                anchor="w",
                justify="left",
                wraplength=440,
            ).grid(row=idx, column=1, sticky="w", pady=5)

        footer = flat_frame(wrap)
        footer.pack(fill="x")
        target = ""
        if slot["tier"] == TIER_L2 and slot.get("l2"):
            target = slot["l2"].get("install_dir", "")
        elif slot.get("l3"):
            target = slot["l3"].get("vm_dir", "")
        if target:
            button(footer, "打开所在目录", lambda: self.app._open_folder(target), kind="secondary", width=118).pack(
                side="left"
            )
        button(footer, "关闭", self.cancel, kind="primary", width=84).pack(side="right")


class CollabStepDialog(BaseDialog):
    """完成协作步骤 / 人工裁决：填写交付摘要，审查步骤选择通过或退回修改。"""

    def __init__(self, app, run: dict, step: dict | None, on_submit, initial_decision: str = ""):
        self.run = run
        self.step = step
        self.on_submit = on_submit
        self.initial_decision = initial_decision or ""
        if step is None:
            title = "人工裁决 · 协作任务"
        else:
            title = "完成步骤 · " + str(step.get("title") or step.get("id") or "")
        super().__init__(app, title[:72], 600, 560)
        self._decision_var = None
        self._decision_entry = None
        self._output_box = None
        self._error = None
        self._build_ui()

    def _build_ui(self):
        run, step = self.run, self.step
        meta = run.get("mode_meta") or {}
        wrap = flat_frame(self)
        wrap.pack(fill="both", expand=True, padx=24, pady=20)
        head = flat_frame(wrap)
        head.pack(fill="x")
        pill(
            head,
            meta.get("name", "协作任务"),
            meta.get("soft", T.ACCENT_SOFT),
            meta.get("text", T.ACCENT_TEXT),
            padx=10,
            pady=4,
        ).pack(side="left")
        label(head, elide_end(run.get("title") or "", 28), 13, "bold").pack(side="left", padx=(10, 0))

        if step is not None:
            label(wrap, step.get("title") or step.get("id") or "", 16, "bold").pack(anchor="w", pady=(12, 4))
            who = step.get("node_label") or "主 Agent / 用户"
            sub = f"{step.get('role_label', '')} · {who}"
            if step.get("node_id") and not step.get("node_exists", True):
                sub += " · 节点已移出画布（仍可记录交付）"
            label(wrap, sub, 11, color=T.MUTED).pack(anchor="w")
            ins = ctk.CTkFrame(wrap, fg_color="#EEF3FF", corner_radius=10, border_width=1, border_color="#D8E3FA")
            ins.pack(fill="x", pady=(10, 0))
            label(
                ins,
                step.get("instruction") or "",
                11,
                color=T.ACCENT_TEXT,
                wraplength=520,
                justify="left",
                anchor="w",
            ).pack(anchor="w", padx=12, pady=9)
        else:
            label(wrap, "审查轮次已用满，请人工裁决", 16, "bold").pack(anchor="w", pady=(12, 4))
            label(
                wrap,
                "当前交付已无可继续的自动轮次：接受交付会把任务标记为已完成，判定不通过同样结束任务但不予接受；可在下方写明理由。",
                11,
                color=T.TEXT2,
                wraplength=530,
                justify="left",
                anchor="w",
            ).pack(anchor="w")
            res = run.get("result") or {}
            if res.get("summary"):
                ins = ctk.CTkFrame(wrap, fg_color="#FFF7E8", corner_radius=10, border_width=1, border_color="#F3DDB4")
                ins.pack(fill="x", pady=(10, 0))
                label(
                    ins,
                    "最后一轮交付：" + elide_mid(str(res.get("summary")), 170),
                    11,
                    color=T.WARN_FG,
                    wraplength=520,
                    justify="left",
                    anchor="w",
                ).pack(anchor="w", padx=12, pady=9)

        self._decision_var = tk.StringVar(value="")
        dec_row = flat_frame(wrap)
        dec_row.pack(fill="x", pady=(12, 0))
        if step is not None and step.get("role") == "reviewer":
            label(dec_row, "审查结论", 11, "bold", T.MUTED).pack(anchor="w", pady=(0, 4))
            self._decision_var.set("fail" if self.initial_decision == "fail" else "pass")
            for val, text in (("pass", "通过（验收标准全部满足）"), ("fail", "退回修改（进入下一轮或转人工裁决）")):
                ctk.CTkRadioButton(
                    dec_row,
                    text=text,
                    variable=self._decision_var,
                    value=val,
                    font=T.font(12),
                    text_color=T.TEXT,
                    fg_color=T.ACCENT,
                    hover_color=T.ACCENT_HOVER,
                    radiobutton_width=16,
                    radiobutton_height=16,
                ).pack(anchor="w", pady=2)
        elif step is not None and step.get("role") == "evaluator":
            label(dec_row, "最终决策（可选，例如：采用方案 2）", 11, "bold", T.MUTED).pack(anchor="w", pady=(0, 4))
            self._decision_entry = ctk.CTkEntry(
                dec_row,
                height=34,
                font=T.font(12),
                placeholder_text="最终选择的方案或结论",
                fg_color=T.SURFACE_ALT,
                border_color=T.BORDER_STRONG,
                text_color=T.TEXT,
            )
            self._decision_entry.pack(fill="x")
        elif step is None:
            label(dec_row, "裁决结果", 11, "bold", T.MUTED).pack(anchor="w", pady=(0, 4))
            self._decision_var.set("accept")
            for val, text in (("accept", "接受交付（任务完成，结果记为 accepted）"), ("reject", "判定不通过（任务结束，结果记为 rejected）")):
                ctk.CTkRadioButton(
                    dec_row,
                    text=text,
                    variable=self._decision_var,
                    value=val,
                    font=T.font(12),
                    text_color=T.TEXT,
                    fg_color=T.ACCENT,
                    hover_color=T.ACCENT_HOVER,
                    radiobutton_width=16,
                    radiobutton_height=16,
                ).pack(anchor="w", pady=2)

        label(wrap, "交付摘要 / 理由" if step is not None else "裁决理由", 11, "bold", T.MUTED).pack(anchor="w", pady=(12, 4))
        self._output_box = ctk.CTkTextbox(
            wrap,
            height=110,
            font=T.font(12),
            fg_color=T.SURFACE_ALT,
            border_width=1,
            border_color=T.BORDER_STRONG,
            text_color=T.TEXT,
            corner_radius=10,
        )
        self._output_box.pack(fill="x")
        self._error = label(wrap, "", 11, color=T.DANGER_FG, anchor="w")
        self._error.pack(anchor="w", pady=(6, 0))
        footer = flat_frame(wrap)
        footer.pack(side="bottom", fill="x")
        button(footer, "取消", self.cancel, kind="secondary", width=88).pack(side="right", padx=(8, 0))
        button(footer, "提交", self._submit, kind="primary", width=96).pack(side="right")

    def _submit(self):
        step = self.step
        try:
            output = self._output_box.get("1.0", "end").strip()
        except Exception:  # noqa: BLE001
            output = ""
        decision = ""
        try:
            if step is not None and step.get("role") == "reviewer":
                decision = self._decision_var.get() or "pass"
            elif step is not None and step.get("role") == "evaluator":
                decision = (self._decision_entry.get() or "").strip() if self._decision_entry is not None else ""
            elif step is None:
                decision = self._decision_var.get() or "accept"
        except Exception:  # noqa: BLE001
            decision = ""
        cb = self.on_submit
        self.cancel()
        if cb:
            cb(output, decision)


def _fmt_ts(value) -> str:
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(str(value))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(value)
