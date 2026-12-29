#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ECNU-Charger v1.2.0 — Lightweight Tkinter Graphical Setup & Configuration Wizard.

Pure Python standard library GUI (zero extra dependencies, zero telemetry, zero remote upload).
Steps:
  1. Mode selection (demo / private_live / campus_shared)
  2. Device CRUD & JSON/CSV import (1..N user-owned devices, honest capability flag)
  3. Safe Schema v5 DB initialization, upgrade check + WAL-safe backup, local write opt-in
  4. Network detection, DHCP drift, scrypt password & local TLS wizard (no manual JSON edits)
"""
from __future__ import annotations

import argparse
import json
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Dict, List, Optional

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import auth_tls_setup as ats  # noqa: E402
import db_bootstrap as dbb  # noqa: E402
import device_config_manager as dcm  # noqa: E402
import init_demo_db as demo_init  # noqa: E402
import public_ctl as pctl  # noqa: E402
import setup_env as senv  # noqa: E402


class DeviceEditorDialog(tk.Toplevel):
    """Modal dialog for adding or editing a single charging pile."""

    def __init__(self, parent: tk.Misc, initial: Optional[Dict[str, Any]] = None):
        super().__init__(parent)
        self.title("编辑设备" if initial else "添加设备")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: Optional[Dict[str, Any]] = None

        init = initial or {}
        self.vars = {
            "area_name": tk.StringVar(value=str(init.get("area_name") or "")),
            "group_label": tk.StringVar(value=str(init.get("group_label") or "")),
            "display_name": tk.StringVar(value=str(init.get("display_name") or init.get("device_name") or "")),
            "brand": tk.StringVar(value=str(init.get("brand") or "麦希充")),
            "model": tk.StringVar(value=str(init.get("model") or "")),
            "qr_code": tk.StringVar(value=str(init.get("qr_code") or "")),
            "port_count": tk.StringVar(value=str(init.get("port_count") or 10)),
            "physical_direction": tk.StringVar(value=str(init.get("physical_direction") or "front_view_right_to_left")),
            "physical_order_from_left": tk.StringVar(
                value="" if init.get("physical_order_from_left") is None else str(init.get("physical_order_from_left"))
            ),
        }
        self._show_code = tk.BooleanVar(value=False)

        pad = {"padx": 10, "pady": 4}
        frm = ttk.Frame(self, padding=12)
        frm.grid(row=0, column=0, sticky="nsew")

        rows = [
            ("所属区域 *", "area_name", "例如：东区车棚（自定义，不强制13台）"),
            ("所属车棚/分组 *", "group_label", "例如：第一排"),
            ("设备展示名称 *", "display_name", "例如：东区1号（注意区分是否带“机”字）"),
            ("型号", "model", "可留空自动生成"),
            ("插口数量 *", "port_count", "已验证采集为 10 口；其余为实验性建档"),
            ("正面左起顺序", "physical_order_from_left", "可选正整数（未知请留空，不强行推断）"),
        ]
        r = 0
        for lbl, key, tip in rows:
            ttk.Label(frm, text=lbl).grid(row=r, column=0, sticky="w", **pad)
            ttk.Entry(frm, textvariable=self.vars[key], width=32).grid(row=r, column=1, sticky="ew", **pad)
            ttk.Label(frm, text=tip, foreground="#64748B", font=("Microsoft YaHei UI", 8)).grid(row=r, column=2, sticky="w", **pad)
            r += 1

        ttk.Label(frm, text="品牌 *").grid(row=r, column=0, sticky="w", **pad)
        cb_brand = ttk.Combobox(frm, textvariable=self.vars["brand"], values=("麦希充", "电精灵", "其他（实验性）"), width=29)
        cb_brand.grid(row=r, column=1, sticky="ew", **pad)
        ttk.Label(frm, text="仅麦希充/电精灵 10口为已验证采集", foreground="#64748B", font=("Microsoft YaHei UI", 8)).grid(row=r, column=2, sticky="w", **pad)
        r += 1

        ttk.Label(frm, text="插口方向 *").grid(row=r, column=0, sticky="w", **pad)
        cb_dir = ttk.Combobox(
            frm, textvariable=self.vars["physical_direction"], state="readonly",
            values=("front_view_right_to_left", "front_view_left_to_right"), width=29,
        )
        cb_dir.grid(row=r, column=1, sticky="ew", **pad)
        ttk.Label(frm, text="右→左即正面显示 10→01（已验证默认）", foreground="#64748B", font=("Microsoft YaHei UI", 8)).grid(row=r, column=2, sticky="w", **pad)
        r += 1

        ttk.Label(frm, text="真实设备编码 *").grid(row=r, column=0, sticky="w", **pad)
        self.code_entry = ttk.Entry(frm, textvariable=self.vars["qr_code"], width=32, show="•")
        self.code_entry.grid(row=r, column=1, sticky="ew", **pad)
        ttk.Checkbutton(frm, text="显示编码", variable=self._show_code, command=self._toggle_code).grid(row=r, column=2, sticky="w", **pad)
        r += 1

        ttk.Label(
            frm,
            text="隐私提示：真实编码仅保存在本地 gitignore 目录（private/ 与 data/registry/），绝不上传 GitHub 或远程服务器。",
            foreground="#8F1D32",
        ).grid(row=r, column=0, columnspan=3, sticky="w", padx=10, pady=(6, 8))
        r += 1

        btns = ttk.Frame(frm)
        btns.grid(row=r, column=0, columnspan=3, sticky="e", padx=10, pady=4)
        ttk.Button(btns, text="取消", command=self.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="确定", command=self._on_ok).pack(side="right")

    def _toggle_code(self) -> None:
        self.code_entry.configure(show="" if self._show_code.get() else "•")

    def _on_ok(self) -> None:
        entry = {k: v.get().strip() for k, v in self.vars.items()}
        ok, errs, norm = dcm.validate_device_entry(entry, allow_demo_codes=False)
        if not ok:
            messagebox.showerror("设备配置有误", "\n".join(errs), parent=self)
            return
        self.result = norm
        self.destroy()


class SetupWizardApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("ECNU-Charger v1.2.0 — 独立部署配置向导（非官方工具）")
        self.geometry("1080x760")
        self.minsize(960, 660)

        self.deploy_cfg = dcm.load_local_deployment_config(ROOT)
        self.devices: List[Dict[str, Any]] = dcm.load_user_devices(ROOT)
        self.mode_var = tk.StringVar(value=str(self.deploy_cfg.get("mode") or "demo"))
        self.campus_name_var = tk.StringVar(value=str(self.deploy_cfg.get("campus_name") or "我的校区"))
        self.db_path_var = tk.StringVar(value=str(ROOT / (self.deploy_cfg.get("db_path") or "data/ecnu_charger.db")))
        self.write_auth_var = tk.BooleanVar(value=False)
        self.priv_port_var = tk.StringVar(value=str(self.deploy_cfg.get("private_port") or 8765))
        self.pub_port_var = tk.StringVar(value=str(self.deploy_cfg.get("public_port") or 8766))
        self.priv_remote_var = tk.BooleanVar(value=bool(self.deploy_cfg.get("private_remote_enabled", False)))
        self.pub_enabled_var = tk.BooleanVar(value=bool(self.deploy_cfg.get("public_enabled", False)))
        self.ssid_var = tk.StringVar(value=str(self.deploy_cfg.get("expected_ssid") or ""))
        self.cur_ip_var = tk.StringVar(value="未检测")
        self.allow_ips_var = tk.StringVar(value="")

        self._build_ui()
        self._refresh_device_tree()
        self._detect_network()

    def _build_ui(self) -> None:
        hdr = ttk.Frame(self, padding=(14, 10))
        hdr.pack(fill="x")
        ttk.Label(hdr, text="ECNU-Charger v1.2.0 图形化配置向导", font=("Microsoft YaHei UI", 14, "bold")).pack(anchor="w")
        ttk.Label(
            hdr,
            text="个人开发的非官方校园便民工具 · 不依赖 Antigravity / Clash Verge / AI API · 真实编码仅存本地",
            foreground="#64748B",
        ).pack(anchor="w")

        foot = ttk.Frame(self, padding=(12, 8))
        foot.pack(side="bottom", fill="x")
        ttk.Button(foot, text="上一步", command=self._prev_tab, width=12).pack(side="left")
        ttk.Button(foot, text="下一步", command=self._next_tab, width=12).pack(side="left", padx=8)
        ttk.Button(foot, text="保存全部配置并关闭", command=self._save_all_and_close, width=22).pack(side="right")

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(0, 4))

        self.tab_mode = ttk.Frame(self.nb, padding=16)
        self.tab_devs = ttk.Frame(self.nb, padding=12)
        self.tab_db = ttk.Frame(self.nb, padding=16)
        self.tab_net = ttk.Frame(self.nb, padding=16)
        self.nb.add(self.tab_mode, text=" 1. 使用模式 ")
        self.nb.add(self.tab_devs, text=" 2. 监测设备 ")
        self.nb.add(self.tab_db, text=" 3. 数据库初始化 ")
        self.nb.add(self.tab_net, text=" 4. 网络与安全 ")

        self._build_mode_tab()
        self._build_devices_tab()
        self._build_db_tab()
        self._build_net_tab()

    def _build_mode_tab(self) -> None:
        ttk.Label(self.tab_mode, text="请选择本机的部署使用模式：", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", pady=(0, 8))
        modes = [
            ("demo", "模拟演示模式（推荐首次体验）", "使用 100% 虚构数据（DEMO_SIMULATION），无需真实设备码、微信或校园网，仅监听 127.0.0.1。"),
            ("private_live", "私人真实监测模式", "监测你自己有权访问的 1..N 台充电桩；默认仅本机 127.0.0.1 访问，可选开启单 IP HTTPS + 口令认证。"),
            ("campus_shared", "校园网学生共享模式（独立端口，默认关闭）", "在私人监测基础上可选启用免登录只读脱敏共享端（8766）。\n扩大监听范围前须遵守学校网络管理规定并取得必要授权。"),
        ]
        for val, title, desc in modes:
            box = ttk.LabelFrame(self.tab_mode, text=title, padding=(12, 8))
            box.pack(fill="x", pady=5)
            ttk.Radiobutton(box, text=title, value=val, variable=self.mode_var, command=self._on_mode_changed).pack(anchor="w")
            ttk.Label(box, text=desc, foreground="#475569", justify="left").pack(anchor="w", padx=(24, 0), pady=(2, 0))

        row = ttk.Frame(self.tab_mode)
        row.pack(fill="x", pady=(14, 0))
        ttk.Label(row, text="校区/站点名称：").pack(side="left")
        ttk.Entry(row, textvariable=self.campus_name_var, width=30).pack(side="left", padx=6)

        ttk.Label(
            self.tab_mode,
            text="提示：多位同学独立部署时请合理分工，避免重复高频采集同一批设备；默认采集周期 300 秒（5 分钟）。",
            foreground="#B45309",
        ).pack(anchor="w", pady=(14, 0))

    def _build_devices_tab(self) -> None:
        bar = ttk.Frame(self.tab_devs)
        bar.pack(fill="x", pady=(0, 8))
        ttk.Button(bar, text="添加设备", command=self._add_device).pack(side="left")
        ttk.Button(bar, text="编辑选中", command=self._edit_device).pack(side="left", padx=5)
        ttk.Button(bar, text="删除选中", command=self._delete_device).pack(side="left")
        ttk.Button(bar, text="导入 JSON/CSV", command=self._import_devices).pack(side="left", padx=5)
        ttk.Button(bar, text="校验并保存注册表", command=self._save_registry).pack(side="right")

        tree_wrap = ttk.Frame(self.tab_devs)
        tree_wrap.pack(fill="both", expand=True)
        cols = ("area", "group", "name", "brand", "ports", "dir", "order", "code_masked", "cap")
        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=13)
        heads = [
            ("area", "区域", 100), ("group", "分组/车棚", 95), ("name", "展示名称", 130),
            ("brand", "品牌", 85), ("ports", "口数", 52), ("dir", "方向", 105),
            ("order", "顺序", 72), ("code_masked", "脱敏编码", 170), ("cap", "采集能力", 110),
        ]
        for k, txt, w in heads:
            self.tree.heading(k, text=txt)
            self.tree.column(k, width=w, minwidth=w, anchor="w")
        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        tree_wrap.rowconfigure(0, weight=1)
        tree_wrap.columnconfigure(0, weight=1)

        self.dev_summary_var = tk.StringVar(value="")
        ttk.Label(self.tab_devs, textvariable=self.dev_summary_var, foreground="#475569").pack(anchor="w", pady=(6, 0))

    def _build_db_tab(self) -> None:
        row = ttk.Frame(self.tab_db)
        row.pack(fill="x", pady=6)
        ttk.Label(row, text="目标数据库路径：").pack(side="left")
        ttk.Entry(row, textvariable=self.db_path_var, width=58).pack(side="left", padx=6, fill="x", expand=True)
        ttk.Button(row, text="浏览…", command=self._browse_db).pack(side="left")

        btns = ttk.Frame(self.tab_db)
        btns.pack(fill="x", pady=8)
        ttk.Button(btns, text="检查现有数据库", command=self._inspect_db).pack(side="left")
        ttk.Button(btns, text="新建 Schema v5 数据库", command=self._init_new_db).pack(side="left", padx=6)
        ttk.Button(btns, text="备份并检查升级", command=self._backup_upgrade_db).pack(side="left")
        ttk.Button(btns, text="生成模拟演示库", command=self._init_demo_db).pack(side="left", padx=6)

        self.db_status_txt = tk.Text(self.tab_db, height=9, wrap="word")
        self.db_status_txt.pack(fill="both", expand=True, pady=6)

        auth_box = ttk.LabelFrame(self.tab_db, text="本地真实监测写入授权（默认锁定，无需修改 Python 源码）", padding=10)
        auth_box.pack(fill="x", pady=(6, 0))
        ttk.Checkbutton(
            auth_box,
            text="我确认以上数据库为本人本地部署且仅录入本人有权访问的设备，\n同意启用本地写入授权（仅写入本地 gitignore 文件 private/prod_write_auth.json）。",
            variable=self.write_auth_var,
        ).pack(anchor="w")
        ttk.Button(auth_box, text="保存本地写入授权", command=self._save_write_auth).pack(anchor="e", pady=(6, 0))

    def _build_net_tab(self) -> None:
        info = ttk.LabelFrame(self.tab_net, text="自动检测结果（不自动修改防火墙、不开放公网）", padding=10)
        info.pack(fill="x", pady=(0, 8))
        r1 = ttk.Frame(info); r1.pack(fill="x", pady=2)
        ttk.Label(r1, text="当前 WLAN IPv4：").pack(side="left")
        ttk.Label(r1, textvariable=self.cur_ip_var, font=("Consolas", 10, "bold")).pack(side="left", padx=6)
        ttk.Label(r1, text="预期 SSID：").pack(side="left", padx=(16, 0))
        ttk.Entry(r1, textvariable=self.ssid_var, width=18).pack(side="left", padx=4)
        ttk.Button(r1, text="重新检测", command=self._detect_network).pack(side="right")

        r2 = ttk.Frame(info); r2.pack(fill="x", pady=4)
        ttk.Label(r2, text="私人管理端端口：").pack(side="left")
        ttk.Entry(r2, textvariable=self.priv_port_var, width=8).pack(side="left", padx=4)
        ttk.Checkbutton(r2, text="启用私人远程 HTTPS（需设口令与证书）", variable=self.priv_remote_var).pack(side="left", padx=10)

        r3 = ttk.Frame(info); r3.pack(fill="x", pady=4)
        ttk.Label(r3, text="学生共享端端口：").pack(side="left")
        ttk.Entry(r3, textvariable=self.pub_port_var, width=8).pack(side="left", padx=4)
        ttk.Checkbutton(r3, text="启用学生共享端（默认关闭，仅在获授权后开启）", variable=self.pub_enabled_var).pack(side="left", padx=10)

        r4 = ttk.Frame(info); r4.pack(fill="x", pady=4)
        ttk.Label(r4, text="私人远程允许的客户端单 IP（逗号分隔）：").pack(side="left")
        ttk.Entry(r4, textvariable=self.allow_ips_var, width=36).pack(side="left", padx=4)

        sec = ttk.LabelFrame(self.tab_net, text="口令与本地 HTTPS 证书向导（免手改 JSON）", padding=10)
        sec.pack(fill="x", pady=6)
        sb = ttk.Frame(sec); sb.pack(fill="x")
        ttk.Button(sb, text="设置 / 重置私人访问口令", command=self._setup_password).pack(side="left")
        ttk.Button(sb, text="修改访问口令", command=self._change_password).pack(side="left", padx=6)
        ttk.Button(sb, text="签发本地私有根 CA 与服务器证书", command=self._setup_tls).pack(side="left")
        ttk.Button(sb, text="生成最小权限防火墙命令", command=self._show_firewall_guide).pack(side="right")

        self.net_out = tk.Text(self.tab_net, height=9, wrap="word")
        self.net_out.pack(fill="both", expand=True, pady=(6, 0))

    def _on_mode_changed(self) -> None:
        m = self.mode_var.get()
        cur = Path(self.db_path_var.get().strip()).name.lower()
        if m == "demo" and cur == "ecnu_charger.db":
            self.db_path_var.set(str(ROOT / "data" / "demo_ecnu_charger.db"))
        elif m in ("private_live", "campus_shared") and cur.startswith("demo"):
            self.db_path_var.set(str(ROOT / "data" / "ecnu_charger.db"))

    def _prev_tab(self) -> None:
        i = self.nb.index(self.nb.select())
        if i > 0:
            self.nb.select(i - 1)

    def _next_tab(self) -> None:
        i = self.nb.index(self.nb.select())
        if i < len(self.nb.tabs()) - 1:
            self.nb.select(i + 1)

    def _refresh_device_tree(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        total_ports = 0
        verified_n = 0
        for idx, d in enumerate(self.devices):
            pc = int(d.get("port_count") or 10)
            total_ports += pc
            pdir = str(d.get("physical_direction") or "front_view_right_to_left")
            if "collection_capability_verified" in d:
                ver = bool(d.get("collection_capability_verified"))
            else:
                ver = dcm.is_collection_verified(d.get("brand") or "", pc, d.get("qr_code") or "", pdir)
            if ver:
                verified_n += 1
            pdir_lbl = "10→01" if pdir == "front_view_right_to_left" else "01→末尾"
            dname = d.get("device_name") or d.get("display_name") or ""
            self.tree.insert(
                "", "end", iid=str(idx),
                values=(
                    d.get("area_name") or "", d.get("group_label") or "",
                    dname, d.get("brand") or "", pc, pdir_lbl,
                    d.get("physical_order_from_left") if d.get("physical_order_from_left") not in (None, "") else "未指定",
                    dcm.mask_code(d.get("qr_code") or ""),
                    "已验证采集" if ver else "实验性建档",
                ),
            )
        self.dev_summary_var.set(f"当前共配置 {len(self.devices)} 台设备、{total_ports} 个插口（已验证采集能力：{verified_n} 台）。支持 1..N 台自定义配置。")

    def _add_device(self) -> None:
        dlg = DeviceEditorDialog(self)
        self.wait_window(dlg)
        if dlg.result:
            self.devices.append(dlg.result)
            self._refresh_device_tree()

    def _edit_device(self) -> None:
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选中一台设备。", parent=self)
            return
        idx = int(sel[0])
        dlg = DeviceEditorDialog(self, self.devices[idx])
        self.wait_window(dlg)
        if dlg.result:
            self.devices[idx] = dlg.result
            self._refresh_device_tree()

    def _delete_device(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        name = self.devices[idx].get("device_name") or ""
        if messagebox.askyesno("确认删除", f"确定移除设备「{name}」？", parent=self):
            self.devices.pop(idx)
            self._refresh_device_tree()

    def _import_devices(self) -> None:
        fp = filedialog.askopenfilename(title="导入设备配置", filetypes=[("JSON / CSV", "*.json *.csv"), ("All files", "*.*")], parent=self)
        if not fp:
            return
        try:
            raw = dcm.import_devices_from_file(Path(fp))
            ok, errs, norm = dcm.validate_device_list(raw, allow_demo_codes=False)
            if not ok:
                messagebox.showerror("导入校验失败", "\n".join(errs[:12]), parent=self)
                return
            self.devices = norm
            self._refresh_device_tree()
            messagebox.showinfo("导入成功", f"已校验并加载 {len(norm)} 台设备（点击“校验并保存注册表”写入本地）。", parent=self)
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc), parent=self)

    def _save_registry(self) -> bool:
        try:
            res = dcm.save_user_registry(self.devices, root=ROOT, campus_name=self.campus_name_var.get().strip() or "我的校区")
            messagebox.showinfo(
                "已保存本地注册表",
                f"设备数：{res['device_count']} 台 / {res['total_sockets']} 口\n"
                f"已验证采集：{res['verified_devices']} 台 · 实验性建档：{res['experimental_devices']} 台\n"
                "所有真实编码仅写入本地 gitignore 文件。",
                parent=self,
            )
            return True
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=self)
            return False

    def _browse_db(self) -> None:
        fp = filedialog.asksaveasfilename(title="选择或新建 SQLite 数据库", defaultextension=".db", filetypes=[("SQLite DB", "*.db")], parent=self)
        if fp:
            self.db_path_var.set(fp)

    def _log_db(self, text: str) -> None:
        self.db_status_txt.delete("1.0", "end")
        self.db_status_txt.insert("end", text)

    def _inspect_db(self) -> None:
        info = dbb.inspect_database(Path(self.db_path_var.get().strip()))
        self._log_db(json.dumps(info, ensure_ascii=False, indent=2))

    def _init_new_db(self) -> None:
        master = ROOT / "data" / "registry" / "device_identity_master.json"
        if not master.is_file() and self.devices:
            if not self._save_registry():
                return
        try:
            res = dbb.initialize_database_from_registry(master, Path(self.db_path_var.get().strip()), campus_name=self.campus_name_var.get().strip() or "我的校区")
            self._log_db("已安全创建 Schema v5 数据库（未覆盖任何已有库）：\n" + json.dumps(res, ensure_ascii=False, indent=2))
        except Exception as exc:
            messagebox.showerror("初始化失败", str(exc), parent=self)

    def _backup_upgrade_db(self) -> None:
        try:
            res = dbb.safe_upgrade_check_and_backup(Path(self.db_path_var.get().strip()), ROOT / "data" / "backups" / "wizard")
            self._log_db(json.dumps(res, ensure_ascii=False, indent=2))
        except Exception as exc:
            messagebox.showerror("备份/检查失败", str(exc), parent=self)

    def _init_demo_db(self) -> None:
        try:
            res = demo_init.init_demo_db(ROOT / "data" / "demo_ecnu_charger.db", force=False)
            self._log_db("模拟演示库就绪：\n" + json.dumps(res, ensure_ascii=False, indent=2))
        except Exception as exc:
            messagebox.showerror("演示库生成失败", str(exc), parent=self)

    def _save_write_auth(self) -> None:
        if not self.write_auth_var.get():
            messagebox.showwarning("未勾选确认", "请先勾选本地写入授权确认框。", parent=self)
            return
        try:
            p = dbb.write_local_prod_write_auth(Path(self.db_path_var.get().strip()), root=ROOT, user_confirmed=True)
            messagebox.showinfo("授权已保存", f"本地写入授权已保存至：\n{p}", parent=self)
        except Exception as exc:
            messagebox.showerror("授权失败", str(exc), parent=self)

    def _detect_network(self) -> None:
        net = pctl.detect_campus_network()
        ip = net.get("wlan_ipv4") or "未连接"
        self.cur_ip_var.set(ip)
        if not self.ssid_var.get() and net.get("ssid"):
            self.ssid_var.set(net["ssid"])
        ports = senv.detect_available_ports([int(self.priv_port_var.get() or 8765), int(self.pub_port_var.get() or 8766)])
        msg = [
            f"检测到 WLAN IPv4：{ip}   SSID：{net.get('ssid') or '未知'}   aTrust：{net.get('atrust_status')}",
            f"本机私人管理端链接：http://127.0.0.1:{self.priv_port_var.get()}/dashboard",
            f"本机学生共享端链接：http://127.0.0.1:{self.pub_port_var.get()}/public（默认关闭）",
            f"端口检测：{json.dumps(ports['status'], ensure_ascii=False)}",
            "提示：默认不开放任何非本机端口；如需校园网/aTrust 共享，请先确认符合学校网络管理要求。",
        ]
        self.net_out.delete("1.0", "end")
        self.net_out.insert("end", "\n".join(msg))

    def _setup_password(self) -> None:
        pw1 = simpledialog.askstring("设置访问口令", "请输入新访问口令（至少 10 位，仅保存加盐 scrypt 哈希）：", show="•", parent=self)
        if not pw1:
            return
        pw2 = simpledialog.askstring("确认访问口令", "请再次输入新访问口令：", show="•", parent=self)
        if pw1 != pw2:
            messagebox.showerror("不一致", "两次输入的口令不一致。", parent=self)
            return
        try:
            ats.write_auth_config(pw1, path=ROOT / "private" / "auth_config.json", username="owner")
            messagebox.showinfo("成功", "访问口令已安全写入 private/auth_config.json（无明文）。", parent=self)
        except Exception as exc:
            messagebox.showerror("失败", str(exc), parent=self)

    def _change_password(self) -> None:
        cur = simpledialog.askstring("当前口令", "请输入当前访问口令：", show="•", parent=self)
        if not cur:
            return
        nw = simpledialog.askstring("新口令", "请输入新口令（至少 10 位）：", show="•", parent=self)
        if not nw:
            return
        nw2 = simpledialog.askstring("确认新口令", "请再次输入新口令：", show="•", parent=self)
        if nw != nw2:
            messagebox.showerror("不一致", "两次输入的新口令不一致。", parent=self)
            return
        try:
            res = ats.change_passcode(cur, nw, path=ROOT / "private" / "auth_config.json")
            messagebox.showinfo("修改成功", f"口令已更新（版本 v{res['credential_version']}），运行中服务旧会话将立即失效。", parent=self)
        except Exception as exc:
            messagebox.showerror("修改失败", str(exc), parent=self)

    def _setup_tls(self) -> None:
        ip = self.cur_ip_var.get().strip()
        if not ip or ip == "未连接":
            messagebox.showerror("缺少 IPv4", "请先连接校园网并检测当前 IPv4。", parent=self)
            return
        try:
            info = ats.generate_local_ca_and_leaf([ip, "127.0.0.1"], tls_dir=ROOT / "private" / "tls")
            messagebox.showinfo("证书签发成功", f"证书已生成至 private/tls/。\n仅向本人个人设备传输 ecnu_local_ca.crt，严禁分享 .key 私钥。\n请勿要求普通同学安装个人 Root CA！", parent=self)
            self.net_out.insert("end", f"\n[TLS] 已生成 SAN=127.0.0.1,{ip} -> {info['server_cert']}")
        except Exception as exc:
            messagebox.showerror("证书签发失败", str(exc), parent=self)

    def _show_firewall_guide(self) -> None:
        ip = self.cur_ip_var.get().strip()
        pub_p = self.pub_port_var.get().strip() or "8766"
        priv_p = self.priv_port_var.get().strip() or "8765"
        py_exe = sys.executable
        guide = (
            "# 以下为最小权限单 IP 防火墙参考命令（本程序不会自动修改防火墙）：\n"
            f"# 1) 仅个人远程 HTTPS 访问 {priv_p}：\n"
            f'New-NetFirewallRule -DisplayName "ECNU-Charger Personal HTTPS" -Direction Inbound -Action Allow -Protocol TCP -LocalAddress "{ip}" -LocalPort {priv_p} -RemoteAddress "<你的手机IPv4>" -InterfaceAlias "WLAN" -Profile Public -Program "{py_exe}"\n\n'
            f"# 2) 获授权后仅限指定设备测试学生共享端 {pub_p}：\n"
            f'New-NetFirewallRule -DisplayName "ECNU-Charger Temp Public {pub_p}" -Direction Inbound -Action Allow -Protocol TCP -LocalAddress "{ip}" -LocalPort {pub_p} -RemoteAddress "<测试设备IPv4>" -InterfaceAlias "WLAN" -Profile Public -Program "{py_exe}"\n'
        )
        self.net_out.delete("1.0", "end")
        self.net_out.insert("end", guide)

    def _save_all_and_close(self) -> None:
        try:
            mode = self.mode_var.get()
            db_p = Path(self.db_path_var.get().strip())
            try:
                rel_db = db_p.resolve().relative_to(ROOT.resolve()).as_posix()
            except ValueError:
                rel_db = str(db_p)
            dcm.save_local_deployment_config(
                {
                    "mode": mode,
                    "campus_name": self.campus_name_var.get().strip() or "我的校区",
                    "db_path": "data/demo_ecnu_charger.db" if mode == "demo" else rel_db,
                    "private_port": int(self.priv_port_var.get() or 8765),
                    "private_remote_enabled": bool(self.priv_remote_var.get()),
                    "public_port": int(self.pub_port_var.get() or 8766),
                    "public_enabled": bool(self.pub_enabled_var.get()),
                    "expected_ssid": self.ssid_var.get().strip(),
                    "last_bound_ipv4": "" if self.cur_ip_var.get() == "未连接" else self.cur_ip_var.get(),
                },
                root=ROOT,
            )
            # Also save private/monitor_config.json safely if private remote mode toggled
            if self.priv_remote_var.get():
                allow_list = [x.strip() for x in self.allow_ips_var.get().split(",") if x.strip()]
                m_cfg = {
                    "mode": "remote",
                    "port": int(self.priv_port_var.get() or 8765),
                    "expected_ssid": self.ssid_var.get().strip(),
                    "last_bound_ipv4": "" if self.cur_ip_var.get() == "未连接" else self.cur_ip_var.get(),
                    "allow_client_ips": allow_list,
                    "auth_enabled": True,
                    "auth_config_path": "private/auth_config.json",
                    "tls_enabled": True,
                    "tls_cert_path": "private/tls/server.crt",
                    "tls_key_path": "private/tls/server.key",
                    "collector_interval_s": 300,
                    "auto_backup_every": 12,
                    "strict_stop_anomaly": True,
                }
                dcm._atomic_write_json(ROOT / "private" / "monitor_config.json", m_cfg)
            # Keep public dashboard disabled & loopback by default unless user explicitly approved later
            pub_cfg_path = ROOT / "private" / "public_dashboard_config.json"
            if not pub_cfg_path.is_file():
                dcm._atomic_write_json(
                    pub_cfg_path,
                    {
                        "enabled": bool(self.pub_enabled_var.get()),
                        "host": "127.0.0.1",
                        "port": int(self.pub_port_var.get() or 8766),
                        "allow_campus_bind": False,
                        "campus_network_approved": False,
                        "expected_ssid": self.ssid_var.get().strip(),
                        "last_bound_ipv4": "",
                        "allow_client_cidrs": [],
                        "db_path": "data/demo_ecnu_charger.db" if mode == "demo" else rel_db,
                        "snapshot_path": "",
                        "collector_status_path": "data/logs/r47_collector_status.json",
                        "stale_ttl_seconds": 420,
                        "cache_ttl_seconds": 5,
                        "ui_refresh_seconds": 30,
                        "collection_interval_seconds": 300,
                        "rate_limit_requests": 30,
                        "rate_limit_window_seconds": 10,
                        "max_concurrent_requests": 64,
                        "socket_timeout_seconds": 5,
                    },
                )
            messagebox.showinfo("配置完成", "本地配置已保存！\n接下来可双击 START_ECNU_CHARGER.bat 打开统一控制面板。", parent=self)
            self.destroy()
        except Exception as exc:
            messagebox.showerror("保存配置失败", str(exc), parent=self)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check-imports", action="store_true", help="Verify module imports without opening GUI.")
    args = ap.parse_args(argv)
    if args.check_imports:
        print("setup_wizard_gui imports OK")
        return 0
    app = SetupWizardApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
