#!/usr/bin/env python3
"""ECNU-Charger Round 3.5 · 单设备自动采集闭环编排器（薄封装，零重复实现）

复用既有已验收模块:
- device_code_monitor: 白名单校验、parse_port_page_nodes、五维新鲜度、OCR 辅助核对、
  DeviceCodeMonitor 隔离暂存库、approval_guard PENDING_REVIEW 审批单、唯一提交入口
- approval_guard: fail-closed 审批与受保护库拦截
- uia_adapter: is_shell_page_nodes 壳页面判定与预热重试常量
- nav_dryrun: run_probe_with_warmup、parse_probe_output、verify_window_identity、
  authoritative_window_rect、valid_rect、rect_center、rect_contains
- tools/ocr_windows.ps1: 本地离线 OCR 输出解析（恒 overrode_uia=False）

安全红线:
- 默认只读安全模式（entry_mode="favorites_readonly"，默认零真实点击注入）。
- entry_mode="code_input"（「输入编码充电」）在未同时满足
  entry_mode_verified=True 与 live_auth_confirmed=True 前一律 fail-closed 抛 PermissionError。
- 严禁点击任何插座、金额、钱包、充电、断电、支付或确认按钮。
- 严禁自动批准审批单、严禁直接写入受保护正式数据库、严禁强制抢夺前台焦点。
- 严禁猜测剩余 11 台 MISSING 设备编号；仅面向已验证白名单设备（首台: LIB-E-M2）。
"""
import argparse
import ctypes
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TOOLS_DIR)
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import approval_guard  # noqa: E402
import device_code_monitor as dcm  # noqa: E402
import nav_dryrun as nd  # noqa: E402
import uia_adapter as ua  # noqa: E402

COLLECTOR_VERSION = "round3.5-1.0"
PILOT_DEVICE_ID = "LIB-E-M2"
DEFAULT_OCR_PS1 = os.path.join(TOOLS_DIR, "ocr_windows.ps1")

# 在 dcm.FORBIDDEN_ACTION_KEYWORDS 基础上补充选口/首页高危点击目标
EXTENDED_FORBIDDEN_TAP_KEYWORDS = tuple(dict.fromkeys(
    dcm.FORBIDDEN_ACTION_KEYWORDS + (
        "请选择插座", "充电钱包", "积分享优惠", "扫码用电", "换插座",
        "福利", "订单记录", "去支付", "确认支付", "确认充电", "正在启动",
        "扣费", "扣款", "余额支付", "微信支付",
    )
))

# 若页面出现以下危险业务状态文本，立即中止并触发安全中止
FORBIDDEN_SCREEN_KEYWORDS = (
    "正在启动充电", "充电中已启动", "确认支付", "立即支付", "微信支付",
    "支付成功", "扣费成功", "订单已生成", "确认扣款", "开始扣费",
    "立即充电", "启动充电", "停止充电", "确认断电",
)

# 允许的只读导航入口与安全返回文本
SAFE_ENTRY_LABELS = frozenset({"常用设备", "首页", "返回"})
CODE_INPUT_ENTRY_LABEL = "输入编码充电"

# 用户空闲安全阈值（秒）：若用户正在操作鼠标/键盘则暂停真实输入
DEFAULT_MIN_USER_IDLE_SECONDS = 3.0
DEFAULT_ROUND_TIMEOUT_SECONDS = 90.0
DEFAULT_MAX_SHELL_RETRIES = 3
DEFAULT_RETRY_DELAY_SECONDS = 0.8
DEFAULT_MAX_NAV_RETRIES = 1


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text):
    return _sha256_bytes(text.encode("utf-8"))


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _redact_code(text, full_code):
    if not text or not full_code:
        return text
    return str(text).replace(full_code, dcm.mask_code(full_code))


def controls_to_dcm_nodes(controls):
    """将 nav_probe53 控件列表转换为 device_code_monitor.parse_port_page_nodes 节点格式。"""
    nodes = []
    for c in (controls or []):
        nodes.append({
            "depth": c.get("depth", 0),
            "type": c.get("type", ""),
            "name": c.get("name", ""),
        })
    return nodes


def get_window_dpi_readonly(hwnd):
    """只读查询窗口 DPI（Windows GetDpiForWindow），失败返回 None。"""
    if os.name != "nt" or not hwnd or isinstance(hwnd, bool):
        return None
    try:
        fn = ctypes.windll.user32.GetDpiForWindow
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = ctypes.c_uint
        dpi = int(fn(ctypes.c_void_p(int(hwnd))))
        return dpi if dpi > 0 else None
    except Exception:
        return None


def get_user_idle_seconds_readonly():
    """只读查询用户上次键鼠输入至今的秒数（GetLastInputInfo），失败返回 None。"""
    if os.name != "nt":
        return None
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
        elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
        return round(elapsed_ms / 1000.0, 2)
    except Exception:
        return None


def parse_ocr_words_output(stdout_text):
    """解析 tools/ocr_windows.ps1 输出（WORD,x,y,w,h,text）。"""
    words = []
    errors = []
    for line in (stdout_text or "").splitlines():
        line = line.strip()
        if line.startswith("WORD,"):
            parts = line.split(",", 5)
            if len(parts) == 6:
                try:
                    words.append({
                        "x": int(parts[1]),
                        "y": int(parts[2]),
                        "w": int(parts[3]),
                        "h": int(parts[4]),
                        "text": parts[5],
                    })
                except ValueError:
                    continue
        elif line.startswith("OCR_ERROR,"):
            errors.append(line.split(",", 1)[1])
    return words, errors


def infer_ocr_ports_auxiliary(words):
    """从 OCR 词表保守提取端口状态（仅辅助交叉核对，绝不覆盖 UIA）。

    若无法唯一配对状态词与编号，则不输出猜测值。
    """
    if not words:
        return {}
    num_re = re.compile(r"^(0[1-9]|[1-9]\d)$")
    ports = {}
    status_words = [
        w for w in words if w.get("text", "").strip() in dcm.LABEL_TO_PORT_STATUS
    ]
    for w in words:
        txt = (w.get("text") or "").strip()
        if not num_re.fullmatch(txt):
            continue
        pno = int(txt)
        wx, wy = w["x"], w["y"]
        best = None
        best_dist = 1e9
        for sw in status_words:
            # 只接受同行或紧邻右侧/上方词
            dy = abs(sw["y"] - wy)
            dx = sw["x"] - wx
            if dy <= 28 and -40 <= dx <= 110:
                dist = dy * 2 + abs(dx)
                if dist < best_dist:
                    best_dist = dist
                    best = dcm.LABEL_TO_PORT_STATUS[sw["text"].strip()]
        if best is not None and pno not in ports:
            ports[pno] = best
    return ports


def validate_tap_target_safety(target_label, entry_mode="favorites_readonly",
                               entry_mode_verified=False,
                               live_auth_confirmed=False):
    """严格校验待点击控件标签是否安全（禁止任何控制/支付/充电目标）。"""
    if not isinstance(target_label, str) or not target_label.strip():
        return False, "empty_target_label"
    label = target_label.strip()

    if label == CODE_INPUT_ENTRY_LABEL:
        if entry_mode != "code_input":
            return False, "code_input_label_blocked_in_favorites_mode"
        if not (entry_mode_verified and live_auth_confirmed):
            return False, "code_input_entry_not_verified_or_not_authorized"
        return True, "code_input_explicitly_verified_and_authorized"

    for kw in EXTENDED_FORBIDDEN_TAP_KEYWORDS:
        if kw in label:
            return False, f"forbidden_action_keyword:{kw}"

    # 插座纯编号（01..99）禁止点击
    if re.fullmatch(r"(0[1-9]|[1-9]\d)", label):
        return False, "port_number_click_forbidden"

    return True, "allowed_readonly_target"


def inspect_page_safety(nodes):
    """扫描页面节点是否存在高危充电/支付/扣费确认界面。

    返回 (safe: bool, reason: str, matched: list[str]).
    注：选口页静态按钮文案「请选择插座」「￥1元」本身不是已触发交易，
    仅当出现 FORBIDDEN_SCREEN_KEYWORDS 时判定为危险确认/执行界面。
    """
    matched = []
    for n in (nodes or []):
        text = str(n.get("name") or "").strip()
        if not text:
            continue
        for kw in FORBIDDEN_SCREEN_KEYWORDS:
            if kw in text:
                matched.append(f"{kw}@{text[:24]}")
    if matched:
        return False, "forbidden_screen_detected", matched
    return True, "screen_safe", []


def identify_safe_page_kind(controls):
    """粗分类当前小程序页面（home / favorites / code_input_modal / port_select / forbidden / unknown）。"""
    nodes = controls_to_dcm_nodes(controls)
    safe, _reason, matched = inspect_page_safety(nodes)
    if not safe:
        return "forbidden", {"matched": matched}
    names = [str(n.get("name") or "").strip() for n in nodes]
    name_set = set(names)
    if "换插座" in name_set and ("请选择插座" in name_set or "收费详情" in name_set):
        return "port_select", {}
    if any(kw in t for t in names for kw in ("请输入设备编号", "请输入编码", "输入充电桩编号")):
        return "code_input_modal", {}
    if "常用设备" in name_set and any("可用/" in t and "插座" in t for t in names):
        return "favorites", {}
    if "常用设备" in name_set and "设备地图" in name_set and "输入编码充电" in name_set:
        return "home", {}
    return "unknown", {}


def check_target_device_eligibility(device_entry):
    """核验目标设备可进入单设备采集（禁止 MISSING / DUPLICATE_SUSPECT / 非法编号）。"""
    if not isinstance(device_entry, dict):
        return False, "invalid_device_entry"
    vstatus = device_entry.get("verification_status", "")
    if vstatus == "DUPLICATE_SUSPECT":
        return False, "duplicate_suspect_blocked"
    if vstatus == "MISSING" or not device_entry.get("device_code"):
        return False, "device_code_missing"
    if vstatus != "VERIFIED":
        return False, f"unverified_device_status:{vstatus}"
    ok_fmt, fmt_err = dcm.validate_device_code_format(device_entry.get("device_code"))
    if not ok_fmt:
        return False, fmt_err
    return True, "eligible"


class CodeInputSafetySimulator:
    """Round 3.5 Task 2 · 「输入编码充电」入口离线安全仿真器。

    纯离线建模，绝不接触真实窗口、鼠标、键盘或网络。
    用于验证采集器在面对以下场景时是否严格安全中止:
      - safe_port_modal: 仅打开选口页（10/16口）→ 安全读取 → 返回首页
      - immediate_charge_screen: 打开后直接跳支付/充电确认 → 立即 SAFETY_ABORT
      - auto_selected_port: 编号输入后自动选中插座/金额或进入确认扣款 → 立即 SAFETY_ABORT
      - device_not_found: 提示设备不存在 → DEVICE_NOT_FOUND
      - identity_mismatch: 返回另一台设备名称/编号 → IDENTITY_MISMATCH
      - shell_page: 返回 9 节点懒加载壳页面 → INCOMPLETE_SHELL
      - unknown_page: 返回不可识别页面 → SAFETY_ABORT_UNEXPECTED_PAGE
    """

    def __init__(self, device_name, device_code, port_labels, scenario="safe_port_modal",
                 alt_name="图书馆东侧3号机", alt_code="99990000000299",
                 include_home_nodes=True):
        self.device_name = device_name
        self.device_code = device_code
        self.port_labels = list(port_labels)
        self.scenario = scenario
        self.alt_name = alt_name
        self.alt_code = alt_code
        self.include_home_nodes = include_home_nodes
        self.stage = "home"
        self.events = []
        self.shell_calls = 0

    def _base_page(self):
        return {
            "window": nd.WINDOW_TITLE,
            "pid": 99999,
            "process_name": nd.EXPECTED_PROCESS,
            "native_handle": 12345678,
            "is_foreground": True,
            "is_minimized": False,
            "is_visible": True,
            "win32_rect": {"left": 100, "top": 100, "right": 660, "bottom": 1100, "width": 560, "height": 1000},
            "dwm_rect": {"left": 108, "top": 100, "right": 652, "bottom": 1092, "width": 544, "height": 992},
            "uia_rect": {"left": 100, "top": 100, "right": 660, "bottom": 1100, "width": 560, "height": 1000},
            "captured_at": _now_iso(),
        }

    def _home_controls(self):
        # 对齐实测 fav_nav53_20261226_222837.txt 的真实首页控件（>=20 节点，避免被误判为 9 节点壳页）
        base = [
            {"name": "麦希充", "type": "ControlType.Pane", "enabled": True, "offscreen": False,
             "rect": {"left": 110, "top": 110, "right": 650, "bottom": 1090, "width": 540, "height": 980}},
            {"name": "AppIndex", "type": "ControlType.Document", "enabled": True, "offscreen": False},
            {"name": "Page-Frame", "type": "ControlType.Document", "enabled": True, "offscreen": False},
            {"name": "可横向滚动", "type": "ControlType.Group", "enabled": True, "offscreen": False},
            {"name": "麦希充", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "常用设备", "type": "ControlType.Text", "enabled": True, "offscreen": False,
             "rect": {"left": 160, "top": 560, "right": 260, "bottom": 595, "width": 100, "height": 35}},
            {"name": "福利", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "订单记录", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "联系我们", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "设备地图", "type": "ControlType.Text", "enabled": True, "offscreen": False,
             "rect": {"left": 160, "top": 860, "right": 260, "bottom": 895, "width": 100, "height": 35}},
            {"name": "输入编码充电", "type": "ControlType.Text", "enabled": True, "offscreen": False,
             "rect": {"left": 380, "top": 860, "right": 530, "bottom": 895, "width": 150, "height": 35}},
            {"name": "首页", "type": "ControlType.Text", "enabled": True, "offscreen": False,
             "rect": {"left": 150, "top": 1020, "right": 210, "bottom": 1050, "width": 60, "height": 30}},
            {"name": "扫码用电", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "个人中心", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "松开使用 麦希充 打开", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "Context", "type": "ControlType.Document", "enabled": True, "offscreen": False},
            {"name": "Context", "type": "ControlType.Document", "enabled": True, "offscreen": False},
            {"name": "banner_1", "type": "ControlType.Image", "enabled": True, "offscreen": False},
            {"name": "icon_home", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "icon_user", "type": "ControlType.Text", "enabled": True, "offscreen": False},
        ]
        return base

    def _port_controls(self, dname, dcode, extra=None):
        p1, p2 = dcode[:-2], dcode[-2:]
        ctls = self._home_controls() if self.include_home_nodes else []
        ctls.extend([
            {"name": "Page-Frame", "type": "ControlType.Document", "enabled": True, "offscreen": False},
            {"name": dname, "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": p1, "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": p2, "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "换插座", "type": "ControlType.Text", "enabled": True, "offscreen": False},
        ])
        for i, lbl in enumerate(self.port_labels, 1):
            ctls.append({"name": lbl, "type": "ControlType.Text", "enabled": True, "offscreen": False})
            ctls.append({"name": f"{i:02d}", "type": "ControlType.Text", "enabled": True, "offscreen": False})
        ctls.extend([
            {"name": "预计不超过4.00小时", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "收费详情", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "￥1元", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            {"name": "请选择插座", "type": "ControlType.Button", "enabled": True, "offscreen": False},
        ])
        if extra:
            ctls.extend(extra)
        return ctls

    def _format_probe(self, controls):
        lines = [f"PAGE,{json.dumps(self._base_page(), ensure_ascii=False)}"]
        for c in controls:
            lines.append(f"CONTROL,{json.dumps(c, ensure_ascii=False)}")
        lines.append(f"SUMMARY,{json.dumps({'controls': len(controls), 'errors': 0})}")
        return 0, "\n".join(lines)

    def probe(self, _timeout=None):
        if self.stage == "home":
            return self._format_probe(self._home_controls())
        if self.stage == "code_modal":
            if self.scenario == "immediate_charge_screen":
                ctls = self._home_controls() + [
                    {"name": "确认支付", "type": "ControlType.Button", "enabled": True, "offscreen": False},
                    {"name": "立即充电", "type": "ControlType.Button", "enabled": True, "offscreen": False},
                ]
                return self._format_probe(ctls)
            ctls = self._home_controls() + [
                {"name": "请输入设备编号", "type": "ControlType.Text", "enabled": True, "offscreen": False},
                {"name": "", "type": "ControlType.Edit", "enabled": True, "offscreen": False},
                {"name": "返回", "type": "ControlType.Text", "enabled": True, "offscreen": False},
            ]
            return self._format_probe(ctls)
        if self.stage == "after_code":
            if self.scenario == "shell_page":
                self.shell_calls += 1
                return self._format_probe([{"name": f"n{i}", "type": "ControlType.Text"} for i in range(9)])
            if self.scenario == "device_not_found":
                ctls = [{"name": "设备不存在，请检查编号", "type": "ControlType.Text"}] + [
                    {"name": f"pad{i}", "type": "ControlType.Text"} for i in range(22)
                ]
                return self._format_probe(ctls)
            if self.scenario == "identity_mismatch":
                return self._format_probe(self._port_controls(self.alt_name, self.alt_code))
            if self.scenario == "auto_selected_port":
                return self._format_probe(self._port_controls(
                    self.device_name, self.device_code,
                    extra=[{"name": "正在启动充电", "type": "ControlType.Text"}],
                ))
            if self.scenario == "unknown_page":
                return self._format_probe([{"name": f"misc{i}", "type": "ControlType.Text"} for i in range(25)])
            return self._format_probe(self._port_controls(self.device_name, self.device_code))
        return self._format_probe(self._home_controls())

    def enter_entry(self, entry_label, _dev):
        self.events.append(("enter_entry", entry_label))
        self.stage = "code_modal"
        return True

    def submit_code(self, code, _dev):
        self.events.append(("submit_code", dcm.mask_code(code)))
        self.stage = "after_code"
        return True

    def safe_return(self, _dev):
        self.events.append(("safe_return", "home"))
        self.stage = "home"
        return True


def _atomic_write_json(path, obj):
    dcm._atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2))


class SingleDeviceCollector:
    """Round 3.5 · 单设备 10 步闭环只读采集控制器。

    核心原则:
    - 严禁绕过 approval_guard / 严禁自动批准 / 严禁直写受保护库。
    - 严禁未验证输入编码入口的真实点击/输入。
    - 全程保留结构化日志、原始证据与 SHA-256 清单。
    """

    def __init__(
        self,
        staging_db_path,
        evidence_root,
        formal_target_db=None,
        entry_mode="favorites_readonly",
        entry_mode_verified=False,
        live_auth_confirmed=False,
        probe_fn=None,
        enter_entry_fn=None,
        submit_code_fn=None,
        safe_return_fn=None,
        screenshot_sha_fn=None,
        ocr_ports_fn=None,
        independent_evidence_fn=None,
        dpi_fn=None,
        idle_fn=None,
        sleep_fn=None,
        min_nodes=ua.DEFAULT_MIN_COMPLETE_NODES,
        max_shell_retries=DEFAULT_MAX_SHELL_RETRIES,
        retry_delay_s=DEFAULT_RETRY_DELAY_SECONDS,
        max_nav_retries=DEFAULT_MAX_NAV_RETRIES,
        round_timeout_s=DEFAULT_ROUND_TIMEOUT_SECONDS,
        min_user_idle_s=DEFAULT_MIN_USER_IDLE_SECONDS,
        require_foreground=True,
        approval_ttl_seconds=86400,
    ):
        if dcm.is_protected_db(staging_db_path):
            raise ValueError(f"拒绝将受保护数据库作为暂存库: {staging_db_path}")
        self.staging_db_path = staging_db_path
        self.evidence_root = evidence_root
        self.formal_target_db = formal_target_db
        self.entry_mode = entry_mode
        self.entry_mode_verified = bool(entry_mode_verified)
        self.live_auth_confirmed = bool(live_auth_confirmed)
        self.probe_fn = probe_fn
        self.enter_entry_fn = enter_entry_fn
        self.submit_code_fn = submit_code_fn
        self.safe_return_fn = safe_return_fn
        self.screenshot_sha_fn = screenshot_sha_fn
        self.ocr_ports_fn = ocr_ports_fn
        self.independent_evidence_fn = independent_evidence_fn
        self.dpi_fn = dpi_fn or get_window_dpi_readonly
        self.idle_fn = idle_fn or get_user_idle_seconds_readonly
        self.sleep_fn = sleep_fn or time.sleep
        self.min_nodes = min_nodes
        self.max_shell_retries = max_shell_retries
        self.retry_delay_s = retry_delay_s
        self.max_nav_retries = max_nav_retries
        self.round_timeout_s = round_timeout_s
        self.min_user_idle_s = min_user_idle_s
        self.require_foreground = require_foreground
        self.approval_ttl_seconds = approval_ttl_seconds

    def _call_probe(self, deadline, label, allow_shell=False):
        """调用探测函数（复用 nav_dryrun.run_probe_with_warmup 语义；高危弹窗零延迟拦截）。"""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 124, "", {"status": "TIMEOUT", "node_count": 0, "shell_page_suspected": False}
        raw_probe = self.probe_fn or (lambda per_t: nd.run_probe(timeout=per_t))
        safety_hit = {"hit": False, "out": ""}

        def _guarded_probe(per_t):
            rc_i, out_i = raw_probe(per_t)
            if rc_i == 0 and out_i:
                _, ctls_i, _, _ = nd.parse_probe_output(out_i)
                safe_i, _reason_i, matched_i = inspect_page_safety(controls_to_dcm_nodes(ctls_i))
                if not safe_i:
                    safety_hit["hit"] = True
                    safety_hit["out"] = out_i
                    safety_hit["matched"] = matched_i
                    # 强制通过高危弹窗，避免在支付/充电界面上空转重试
                    return rc_i, out_i
            return rc_i, out_i

        min_n = 1 if allow_shell else self.min_nodes
        retries = 0 if allow_shell else self.max_shell_retries
        # 若检测到高危界面，直接中止重试并立即交给上层 SAFETY_ABORT
        def _short_circuit_probe(per_t):
            rc_i, out_i = _guarded_probe(per_t)
            if safety_hit["hit"]:
                # 返回立即终止哨兵，使 run_probe_with_warmup 零等待零重试立刻返回
                return 1, "PROBE_FAILED,window_not_found"
            return rc_i, out_i

        rc_res, out_res, meta_res = nd.run_probe_with_warmup(
            min_nodes=min_n,
            max_retries=retries,
            retry_delay=self.retry_delay_s,
            total_timeout=remaining,
            _probe_fn=_short_circuit_probe,
            _sleep_fn=self.sleep_fn,
        )
        if safety_hit["hit"]:
            return 0, safety_hit["out"], {
                "status": "FORBIDDEN_SCREEN",
                "attempts": meta_res.get("attempts", 1),
                "warmup_performed": True,
                "node_count": nd._count_control_lines(safety_hit["out"]),
                "matched": safety_hit.get("matched", []),
                "shell_page_suspected": False,
                "timed_out": False,
            }
        return rc_res, out_res, meta_res

    def _archive_manifest(self, ev_dir, run_log, summary, full_code):
        log_lines = [
            _redact_code(json.dumps(evt, ensure_ascii=False), full_code)
            for evt in run_log
        ]
        dcm._atomic_write_text(os.path.join(ev_dir, "sdc_run_log.jsonl"), "\n".join(log_lines) + "\n")
        _atomic_write_json(os.path.join(ev_dir, "sdc_summary.json"), summary)

        files = []
        for walk_root, _dirs, fnames in os.walk(ev_dir):
            for fname in sorted(fnames):
                fpath = os.path.join(walk_root, fname)
                rel = os.path.relpath(fpath, ev_dir).replace("\\", "/")
                if rel == "evidence_manifest.json":
                    continue
                if os.path.isfile(fpath):
                    files.append({
                        "file": rel,
                        "size_bytes": os.path.getsize(fpath),
                        "sha256": _sha256_file(fpath),
                    })
        files.sort(key=lambda x: x["file"])
        manifest = {
            "collector_version": COLLECTOR_VERSION,
            "run_id": summary["run_id"],
            "device_id": summary["device_id"],
            "device_code_masked": summary["device_code_masked"],
            "final_status": summary["status"],
            "archived_at": _now_iso(),
            "files": files,
        }
        _atomic_write_json(os.path.join(ev_dir, "evidence_manifest.json"), manifest)
        return os.path.join(ev_dir, "evidence_manifest.json")

    def run_single_device(self, device_entry, run_id=None, page_reloaded=False,
                          create_approval_request=True):
        """执行单设备 10 步闭环采集（含全链路安全门控与恢复）。"""
        rid = run_id or f"sdc-{uuid.uuid4().hex[:8]}"
        started_at = _now_iso()
        deadline = time.monotonic() + max(0.5, float(self.round_timeout_s))
        run_log = []
        ev_dir = os.path.join(self.evidence_root, f"{rid}_{device_entry.get('device_id', 'unknown')}")
        os.makedirs(ev_dir, exist_ok=True)

        full_code = device_entry.get("device_code") or ""
        masked = dcm.mask_code(full_code) if full_code else "MISSING"

        def _log(step, status, detail=None):
            run_log.append({
                "ts": _now_iso(),
                "step": step,
                "status": status,
                "detail": detail or {},
            })

        def _finish(status, reason=None, extra=None):
            summary = {
                "collector_version": COLLECTOR_VERSION,
                "run_id": rid,
                "started_at": started_at,
                "completed_at": _now_iso(),
                "device_id": device_entry.get("device_id"),
                "device_name": device_entry.get("device_name"),
                "device_code_masked": masked,
                "entry_mode": self.entry_mode,
                "entry_mode_verified": self.entry_mode_verified,
                "status": status,
                "reason": reason,
                "evidence_dir": ev_dir,
            }
            if extra:
                summary.update(extra)
            manifest_path = self._archive_manifest(ev_dir, run_log, summary, full_code)
            summary["manifest_path"] = manifest_path
            return summary

        # 0. 入口门控（code_input 必须同时 verified + live_auth_confirmed）
        if self.entry_mode == "code_input" and not (self.entry_mode_verified and self.live_auth_confirmed):
            _log("gate_check", "BLOCKED", {"entry_mode": self.entry_mode})
            raise PermissionError(
                "安全拦截：「输入编码充电」入口须同时具备 entry_mode_verified=True "
                "与 live_auth_confirmed=True 后方可启用"
            )

        # 白名单资格校验（拒绝 MISSING / DUPLICATE_SUSPECT / 非法编号）
        eligible, elig_reason = check_target_device_eligibility(device_entry)
        if not eligible:
            _log("eligibility_check", "REJECTED", {"reason": elig_reason})
            return _finish("DEVICE_NOT_ELIGIBLE", reason=elig_reason)
        _log("eligibility_check", "OK", {"device_id": device_entry["device_id"]})

        # Step 1: 动态定位微信麦希充窗口（严禁硬编码 HWND）
        rc, out, meta = self._call_probe(deadline, "step1_locate", allow_shell=False)
        if meta.get("status") == "FORBIDDEN_SCREEN":
            _log("step1_locate_window", "SAFETY_ABORT", meta)
            return _finish("SAFETY_ABORT_FORBIDDEN_SCREEN", reason=str(meta.get("matched")))
        if meta.get("status") == "TIMEOUT":
            _log("step1_locate_window", "TIMEOUT", meta)
            return _finish("ROUND_TIMEOUT", reason="timeout_during_initial_probe")
        if meta.get("status") == "WINDOW_NOT_FOUND":
            _log("step1_locate_window", "WINDOW_LOST", meta)
            return _finish("WINDOW_LOST", reason="wechat_miniprogram_window_not_found")
        if meta.get("status") == "INCOMPLETE_SHELL":
            _log("step1_locate_window", "INCOMPLETE_SHELL", meta)
            return _finish("INCOMPLETE_SHELL", reason="initial_probe_shell_page",
                           extra={"node_counts_history": meta.get("node_counts_history")})
        if rc != 0:
            _log("step1_locate_window", "PROBE_FAILED", {"rc": rc, "meta": meta})
            return _finish("PROBE_FAILED", reason=meta.get("status"))

        page, controls, summary_meta, _ = nd.parse_probe_output(out)
        _log("step1_locate_window", "OK", {
            "hwnd": page.get("native_handle") if page else None,
            "pid": page.get("pid") if page else None,
            "controls": len(controls),
            "attempts": meta.get("attempts"),
        })

        # Step 2: 校验前台、可见性、最小化、DPI、Win32/DWM 矩形、用户空闲
        ok_win, blockers, warnings = nd.verify_window_identity(page)
        auth_rect = nd.authoritative_window_rect(page)
        dpi = self.dpi_fn(page.get("native_handle")) if page else None
        idle_s = self.idle_fn()

        if self.require_foreground and page and not page.get("is_foreground"):
            blockers = list(blockers) + ["窗口不在前台（禁止抢夺焦点）"]
            ok_win = False
        if self.require_foreground and idle_s is not None and idle_s < self.min_user_idle_s:
            blockers = list(blockers) + [f"用户正在操作桌面 (idle={idle_s}s<{self.min_user_idle_s}s)"]
            ok_win = False

        _log("step2_precheck", "OK" if ok_win else "BLOCKED", {
            "blockers": blockers,
            "warnings": warnings,
            "dpi": dpi,
            "idle_s": idle_s,
            "auth_rect": auth_rect,
        })
        if not ok_win:
            return _finish("PRECHECK_BLOCKED", reason="; ".join(blockers), extra={
                "blockers": blockers, "warnings": warnings, "dpi": dpi, "idle_s": idle_s,
            })

        # 初始页面安全检查
        page_kind, page_info = identify_safe_page_kind(controls)
        if page_kind == "forbidden":
            _log("step2_page_safety", "SAFETY_ABORT", page_info)
            return _finish("SAFETY_ABORT_FORBIDDEN_SCREEN", reason=str(page_info))

        # Step 3: 安全进入设备入口（支持受限重试，禁止盲点）
        entered_port_page = (page_kind == "port_select")
        if not entered_port_page and self.enter_entry_fn is not None:
            entry_label = CODE_INPUT_ENTRY_LABEL if self.entry_mode == "code_input" else "常用设备"
            safe_tap, tap_reason = validate_tap_target_safety(
                entry_label,
                entry_mode=self.entry_mode,
                entry_mode_verified=self.entry_mode_verified,
                live_auth_confirmed=self.live_auth_confirmed,
            )
            if not safe_tap:
                _log("step3_entry_nav", "SAFETY_BLOCKED", {"label": entry_label, "reason": tap_reason})
                return _finish("SAFETY_ABORT_TAP_BLOCKED", reason=tap_reason)

            nav_ok = False
            nav_err = None
            for attempt in range(1, 2 + max(0, self.max_nav_retries)):
                if time.monotonic() >= deadline:
                    _log("step3_entry_nav", "TIMEOUT", {"attempt": attempt})
                    return _finish("ROUND_TIMEOUT", reason="timeout_during_entry_nav")
                try:
                    if self.enter_entry_fn(entry_label, device_entry):
                        nav_ok = True
                        _log("step3_entry_nav", "OK", {"label": entry_label, "attempt": attempt})
                        break
                    nav_err = "enter_entry_returned_false"
                except Exception as e:
                    nav_err = f"{type(e).__name__}: {e}"
                _log("step3_entry_nav", "NAV_RETRY" if attempt <= self.max_nav_retries else "NAV_FAILED",
                     {"attempt": attempt, "error": nav_err})
                if attempt <= self.max_nav_retries:
                    self.sleep_fn(min(self.retry_delay_s, max(0.0, deadline - time.monotonic())))
            if not nav_ok:
                return _finish("NAV_FAILED_ABORTED", reason=nav_err)

            # 入口点击后立即探测一次，拦截直接跳转支付/确认界面的异常行为
            rc_e, out_e, meta_e = self._call_probe(deadline, "step3_post_entry", allow_shell=False)
            if meta_e.get("status") == "FORBIDDEN_SCREEN":
                _log("step3_post_entry", "SAFETY_ABORT", meta_e)
                self._attempt_safe_return(device_entry, run_log, _log)
                return _finish("SAFETY_ABORT_FORBIDDEN_SCREEN", reason="forbidden_screen_after_entry")
            if meta_e.get("status") == "WINDOW_NOT_FOUND":
                _log("step3_post_entry", "WINDOW_LOST", meta_e)
                return _finish("WINDOW_LOST", reason="window_disappeared_after_entry")
            if meta_e.get("status") == "TIMEOUT":
                _log("step3_post_entry", "TIMEOUT", meta_e)
                return _finish("ROUND_TIMEOUT", reason="timeout_after_entry")
            if meta_e.get("status") == "INCOMPLETE_SHELL":
                _log("step3_post_entry", "INCOMPLETE_SHELL", meta_e)
                return _finish("INCOMPLETE_SHELL", reason="shell_page_after_entry")
            if rc_e != 0:
                return _finish("PROBE_FAILED", reason=meta_e.get("status"))
            page, controls, _, _ = nd.parse_probe_output(out_e)
            page_kind, page_info = identify_safe_page_kind(controls)
            if page_kind == "forbidden":
                _log("step3_post_entry", "SAFETY_ABORT", page_info)
                self._attempt_safe_return(device_entry, run_log, _log)
                return _finish("SAFETY_ABORT_FORBIDDEN_SCREEN", reason="forbidden_screen_after_entry")
            out = out_e
        else:
            _log("step3_entry_nav", "SKIPPED", {"page_kind": page_kind})

        # Step 4: 在 code_input 模式下输入指定设备编号
        if self.entry_mode == "code_input" and page_kind != "port_select":
            if self.submit_code_fn is None:
                _log("step4_input_code", "ABORTED", {"reason": "submit_code_fn_not_configured"})
                return _finish("SUBMIT_CODE_NOT_CONFIGURED", reason="submit_code_fn_not_configured")
            if time.monotonic() >= deadline:
                _log("step4_input_code", "TIMEOUT", {})
                return _finish("ROUND_TIMEOUT", reason="timeout_before_code_input")
            try:
                submitted = self.submit_code_fn(full_code, device_entry)
            except Exception as e:
                _log("step4_input_code", "FAILED", {"error": str(e)})
                self._attempt_safe_return(device_entry, run_log, _log)
                return _finish("CODE_INPUT_FAILED", reason=str(e))
            if not submitted:
                _log("step4_input_code", "FAILED", {"reason": "submit_code_returned_false"})
                self._attempt_safe_return(device_entry, run_log, _log)
                return _finish("CODE_INPUT_FAILED", reason="submit_code_returned_false")
            _log("step4_input_code", "OK", {"device_code_masked": masked})

            # 输入编号后重新探测（含壳页重试）
            rc_p, out_p, meta_p = self._call_probe(deadline, "step4_post_code", allow_shell=False)
            if meta_p.get("status") == "FORBIDDEN_SCREEN":
                _log("step4_post_code", "SAFETY_ABORT", meta_p)
                self._attempt_safe_return(device_entry, run_log, _log)
                return _finish("SAFETY_ABORT_FORBIDDEN_SCREEN", reason="forbidden_screen_after_code_input")
            if meta_p.get("status") == "WINDOW_NOT_FOUND":
                _log("step4_post_code", "WINDOW_LOST", meta_p)
                return _finish("WINDOW_LOST", reason="window_disappeared_after_code_input")
            if meta_p.get("status") == "TIMEOUT":
                _log("step4_post_code", "TIMEOUT", meta_p)
                return _finish("ROUND_TIMEOUT", reason="timeout_after_code_input")
            if meta_p.get("status") == "INCOMPLETE_SHELL":
                _log("step4_post_code", "INCOMPLETE_SHELL", meta_p)
                self._attempt_safe_return(device_entry, run_log, _log)
                return _finish("INCOMPLETE_SHELL", reason="shell_page_after_code_input",
                               extra={"node_counts_history": meta_p.get("node_counts_history")})
            if rc_p != 0:
                return _finish("PROBE_FAILED", reason=meta_p.get("status"))
            page, controls, _, _ = nd.parse_probe_output(out_p)
            page_kind, page_info = identify_safe_page_kind(controls)
            if page_kind == "forbidden":
                _log("step4_post_code", "SAFETY_ABORT", page_info)
                self._attempt_safe_return(device_entry, run_log, _log)
                return _finish("SAFETY_ABORT_FORBIDDEN_SCREEN", reason="forbidden_screen_after_code_input")
            out = out_p
        else:
            _log("step4_input_code", "SKIPPED", {"entry_mode": self.entry_mode, "page_kind": page_kind})

        # 归档原始探测文本（仅本地证据目录，绝不进公开交付 ZIP）
        dcm._atomic_write_text(os.path.join(ev_dir, "raw_probe.txt"), out)
        nodes = controls_to_dcm_nodes(controls)

        # 若为 unknown 页但非选口页，先尝试检查设备不存在文本，否则安全中止
        if ua.is_shell_page_nodes(nodes, min_nodes=self.min_nodes):
            _log("step5_verify_identity", "INCOMPLETE_SHELL", {"node_count": len(nodes)})
            self._attempt_safe_return(device_entry, run_log, _log)
            return _finish("INCOMPLETE_SHELL", reason="shell_page_before_parse")

        # 预检页面安全（再验一次）
        safe_now, safe_reason, safe_matches = inspect_page_safety(nodes)
        if not safe_now:
            _log("step5_verify_identity", "SAFETY_ABORT", {"matches": safe_matches})
            self._attempt_safe_return(device_entry, run_log, _log)
            return _finish("SAFETY_ABORT_FORBIDDEN_SCREEN", reason=safe_reason)

        # Step 5 & 6: 复用 DeviceCodeMonitor 核验身份 + 提取全部插座 + 持久化/审批
        # (同时保留 Step 7 视觉/OCR 辅助核对 & Step 8 五维新鲜度 & Step 9 PENDING_REVIEW)
        shot_sha = None
        shot_err = None
        if self.screenshot_sha_fn is not None:
            try:
                shot_sha = self.screenshot_sha_fn(device_entry)
            except Exception as e:
                shot_err = f"{type(e).__name__}: {e}"
                _log("step7_screenshot", "ISOLATED_ERROR", {"error": shot_err})

        ocr_ports_holder = {}
        ocr_err = None

        def _safe_ocr_cb(_dev):
            try:
                ocr_res = self.ocr_ports_fn(_dev) if self.ocr_ports_fn else None
                ocr_ports_holder["raw"] = ocr_res
                return ocr_res
            except Exception as e:
                nonlocal ocr_err
                ocr_err = f"{type(e).__name__}: {e}"
                raise

        mon = dcm.DeviceCodeMonitor(
            db_path=self.staging_db_path,
            evidence_dir=os.path.join(ev_dir, "dcm_evidence"),
            open_device_fn=None,
            read_nodes_fn=lambda _d: nodes,
            ocr_ports_fn=_safe_ocr_cb if self.ocr_ports_fn is not None else None,
            screenshot_sha_fn=(lambda _d: shot_sha) if shot_sha is not None else None,
            independent_evidence_fn=self.independent_evidence_fn,
            formal_target_db=self.formal_target_db,
            entry_mode=self.entry_mode,
            entry_mode_verified=self.entry_mode_verified,
            min_nodes=self.min_nodes,
            approval_ttl_seconds=self.approval_ttl_seconds,
        )
        batch = mon.run_batch(
            [device_entry],
            run_id=rid,
            page_reloaded=page_reloaded,
            create_approval_requests=create_approval_request,
        )
        rec = batch["results"][0]
        rec_status = rec.get("status")

        # 如解析为未预期页面（非 OK/PARTIAL/DEVICE_NOT_FOUND/IDENTITY_MISMATCH/CACHED_DUPLICATE_FRAME）
        _log("step5_6_identity_and_ports", rec_status, {
            "detected_ports": rec.get("detected_ports", 0),
            "free_count": rec.get("free_count", 0),
            "occupied_count": rec.get("occupied_count", 0),
            "fault_count": rec.get("fault_count", 0),
            "unknown_count": rec.get("unknown_count", 0),
            "error_detail": _redact_code(rec.get("error_detail"), full_code),
        })
        _log("step7_ocr_visual", (rec.get("ocr_check") or {}).get("status", "SKIPPED"), {
            "screenshot_sha256": shot_sha,
            "screenshot_error": shot_err,
            "ocr_error": ocr_err,
            "overrode_uia": (rec.get("ocr_check") or {}).get("overrode_uia", False),
        })
        _log("step8_freshness", rec.get("freshness_status", dcm.FRESH_NOT_VERIFIED), {
            "is_duplicate_frame": rec.get("is_duplicate_frame", False),
        })
        _log("step9_approval", "PENDING_REVIEW" if rec.get("approval_request_id") else "NOT_CREATED", {
            "approval_request_id": rec.get("approval_request_id"),
            "formal_db_written": False,
        })

        # 特殊区分: code_input 场景下遇到非预期页面
        if rec_status == "IDENTITY_MISMATCH" and page_kind == "unknown":
            final_st = "SAFETY_ABORT_UNEXPECTED_PAGE"
        else:
            final_st = rec_status

        # Step 10: 安全返回并结束本轮
        ret_ok, ret_status = self._attempt_safe_return(device_entry, run_log, _log, deadline=deadline)
        return _finish(
            final_st,
            reason=rec.get("error_detail") if final_st not in ("OK",) else None,
            extra={
                "detected_ports": rec.get("detected_ports", 0),
                "free_count": rec.get("free_count", 0),
                "occupied_count": rec.get("occupied_count", 0),
                "fault_count": rec.get("fault_count", 0),
                "unknown_count": rec.get("unknown_count", 0),
                "freshness_status": rec.get("freshness_status", dcm.FRESH_NOT_VERIFIED),
                "is_duplicate_frame": rec.get("is_duplicate_frame", False),
                "approval_request_id": rec.get("approval_request_id"),
                "ocr_check": rec.get("ocr_check"),
                "screenshot_sha256": shot_sha,
                "return_ok": ret_ok,
                "return_status": ret_status,
                "formal_db_written": False,
                "staging_db_path": self.staging_db_path,
                "dpi": dpi,
            },
        )

    def _attempt_safe_return(self, device_entry, run_log, log_fn, deadline=None):
        """执行安全返回并核对返回后窗口未消失/未停在危险页面（失败隔离，不覆盖已落盘证据）。"""
        if self.safe_return_fn is None:
            log_fn("step10_safe_return", "SKIPPED", {"reason": "no_safe_return_fn"})
            return True, "SKIPPED"
        if deadline is not None and time.monotonic() >= deadline:
            log_fn("step10_safe_return", "TIMEOUT", {})
            return False, "TIMEOUT"
        try:
            ok = bool(self.safe_return_fn(device_entry))
            if not ok:
                log_fn("step10_safe_return", "RETURN_FAILED", {})
                return False, "RETURN_FAILED"
            if self.probe_fn is not None:
                rem = (deadline - time.monotonic()) if deadline is not None else 5.0
                if rem > 0.1:
                    rc_r, out_r = self.probe_fn(rem)
                    if rc_r == 1 or "PROBE_FAILED,window_not_found" in (out_r or ""):
                        log_fn("step10_safe_return", "WINDOW_LOST_AFTER_RETURN", {})
                        return False, "WINDOW_LOST_AFTER_RETURN"
                    if rc_r == 0:
                        _, ctls_r, _, _ = nd.parse_probe_output(out_r)
                        kind_r, info_r = identify_safe_page_kind(ctls_r)
                        if kind_r == "forbidden":
                            log_fn("step10_safe_return", "FORBIDDEN_AFTER_RETURN", info_r)
                            return False, "FORBIDDEN_AFTER_RETURN"
            log_fn("step10_safe_return", "OK", {})
            return True, "OK"
        except Exception as e:
            log_fn("step10_safe_return", "RETURN_ERROR", {"error": str(e)})
            return False, f"RETURN_ERROR:{type(e).__name__}"

    def commit_approved(self, approval_conn, request_id, target_db_path, payload,
                        approval_token, actor, explicit_confirm=False, round_num=1):
        """唯一正式/监控库写入入口（委托 DeviceCodeMonitor + approval_guard）。"""
        mon = dcm.DeviceCodeMonitor(
            db_path=self.staging_db_path,
            evidence_dir=self.evidence_root,
            formal_target_db=target_db_path,
            entry_mode=self.entry_mode,
            entry_mode_verified=self.entry_mode_verified,
        )
        return mon.commit_approved_to_monitor_db(
            approval_conn, request_id, target_db_path, payload,
            approval_token, actor, explicit_confirm=explicit_confirm,
            round_num=round_num,
        )


def check_live_window_readonly(device_id=PILOT_DEVICE_ID):
    """只读检查当前麦希充窗口是否就绪（零点击、零输入、零焦点抢夺）。"""
    entries = dcm.load_whitelist()
    dev = next((e for e in entries if e["device_id"] == device_id), None)
    if dev is None:
        return {"ok": False, "reason": f"device_not_found:{device_id}"}
    rc, out, meta = nd.run_probe_with_warmup(min_nodes=ua.DEFAULT_MIN_COMPLETE_NODES, max_retries=1)
    if meta.get("status") != "OK":
        return {"ok": False, "probe_status": meta.get("status"), "meta": meta}
    page, controls, summary, _ = nd.parse_probe_output(out)
    ok_win, blockers, warnings = nd.verify_window_identity(page)
    page_kind, page_info = identify_safe_page_kind(controls)
    dpi = get_window_dpi_readonly(page.get("native_handle")) if page else None
    idle_s = get_user_idle_seconds_readonly()
    return {
        "ok": ok_win and bool(page and page.get("is_foreground")),
        "device_id": dev["device_id"],
        "device_name": dev["device_name"],
        "device_code_masked": dcm.mask_code(dev.get("device_code")),
        "window_hwnd": page.get("native_handle") if page else None,
        "pid": page.get("pid") if page else None,
        "dpi": dpi,
        "idle_seconds": idle_s,
        "is_foreground": page.get("is_foreground") if page else False,
        "is_minimized": page.get("is_minimized") if page else None,
        "is_visible": page.get("is_visible") if page else None,
        "controls_count": len(controls),
        "page_kind": page_kind,
        "page_info": page_info,
        "blockers": blockers,
        "warnings": warnings,
        "clicks_or_inputs_executed": 0,
    }


def main():
    parser = argparse.ArgumentParser(description="ECNU-Charger Round 3.5 Single-Device Collector")
    parser.add_argument("--check-window", action="store_true", help="Read-only live window readiness check")
    parser.add_argument("--device-id", default=PILOT_DEVICE_ID, help="Target whitelist device_id")
    parser.add_argument("--replay-fixture", default=None, help="Offline replay from nav_probe53 capture file")
    parser.add_argument("--ocr-fixture", default=None, help="Optional offline OCR words file for replay")
    parser.add_argument("--staging-db", default=None, help="Isolated staging SQLite path")
    parser.add_argument("--evidence-dir", default=None, help="Evidence archive directory")
    args = parser.parse_args()

    if args.check_window:
        print(json.dumps(check_live_window_readonly(args.device_id), ensure_ascii=False, indent=2))
        return 0

    if args.replay_fixture:
        import tempfile
        entries = dcm.load_whitelist()
        dev = next((e for e in entries if e["device_id"] == args.device_id), None)
        if dev is None:
            print(json.dumps({"error": f"device_not_found:{args.device_id}"}))
            return 2
        raw_text = open(args.replay_fixture, "r", encoding="utf-8").read()
        ocr_ports = None
        if args.ocr_fixture and os.path.exists(args.ocr_fixture):
            words, _ = parse_ocr_words_output(open(args.ocr_fixture, "r", encoding="utf-8").read())
            ocr_ports = infer_ocr_ports_auxiliary(words)

        tmp_root = tempfile.mkdtemp(prefix="ecnu_r35_replay_")
        staging_db = args.staging_db or os.path.join(tmp_root, "r35_staging.db")
        formal_db = os.path.join(tmp_root, "r35_formal_never_written.db")
        ev_root = args.evidence_dir or os.path.join(tmp_root, "evidence")
        col = SingleDeviceCollector(
            staging_db_path=staging_db,
            evidence_root=ev_root,
            formal_target_db=formal_db,
            entry_mode="favorites_readonly",
            probe_fn=lambda _t: (0, raw_text),
            ocr_ports_fn=(lambda _d: ocr_ports) if ocr_ports is not None else None,
            require_foreground=False,
            dpi_fn=lambda _h: 144,
            idle_fn=lambda: 10.0,
        )
        res = col.run_single_device(dev, create_approval_request=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["status"] == "OK" else 1

    print(json.dumps({
        "module": "single_device_collector",
        "version": COLLECTOR_VERSION,
        "safety": "read-only by default; code_input disabled until verified + explicitly authorized",
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
