#!/usr/bin/env python3
"""ECNU-Charger Round 5.3 · 只读导航 dry-run 规划器 v2

闭环: 地图页 → 返回主页 → 重新进入设备地图 → 读取新控件树。

相对 5.2 版本的修复（依据真实 dry-run 失败分析）:

1. 窗口矩形有效性: 拒绝 Infinity/NaN/空边界/负尺寸;
   UIA 矩形无效时使用 Win32 GetWindowRect（物理像素）作为权威边界;
2. 窗口状态: 最小化 / 不可见为阻断项，非前台为警告;
3. 目标控件必须位于有效目标窗口范围内;
4. 命中测试按根窗口归属判定，命中其他进程窗口即拒绝;
5. 保存原始采集（raw capture）供页面识别调试;
6. 输出 blockers 列表 —— 任何阻断项存在时不给出可执行计划。

本工具只做规划与验证，绝不点击。真实环境未执行的操作标记 NOT_EXECUTED。
"""
import json
import math
import os
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

TOOLS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TOOLS)
DATA = os.path.join(ROOT, "data")
PROBE53 = os.path.join(TOOLS, "nav_probe53.ps1")

DRYRUN_NAME = "nav_dryrun"
DRYRUN_VERSION = "round3-r3-1.0"

# Chromium UIA 懒加载预热与重试默认值
DEFAULT_MIN_COMPLETE_NODES = 20
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_DELAY = 0.8
DEFAULT_PROBE_TIMEOUT = 60.0

# 窗口身份（来自真实采集证据）
WINDOW_TITLE = "麦希充"
EXPECTED_PROCESS = "WeChatAppEx"

# 导航目标: 按页面限定（只允许首页与设备地图之间的导航）
NAV_TARGETS = {
    "map": ["首页"],      # 地图页 → 主页
    "home": ["设备地图"],  # 主页 → 地图页
}


def _powershell_exe():
    import shutil
    exe = shutil.which("powershell")
    if exe:
        return exe
    full = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    return full if os.path.exists(full) else None


def _count_control_lines(out):
    """快速统计输出中的 CONTROL 行数量（用于懒加载壳页面判断）。"""
    if not out:
        return 0
    return sum(1 for line in out.splitlines() if line.startswith("CONTROL,"))


def run_probe(window_title=WINDOW_TITLE, hit_points=None,
              timeout=DEFAULT_PROBE_TIMEOUT):
    """运行增强探测脚本（Round 5.3: DPI 感知 + 三源窗口矩形）。"""
    exe = _powershell_exe()
    if not exe:
        raise RuntimeError("未找到 powershell.exe")
    args = [exe, "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", PROBE53, "-WindowTitle", window_title]
    if hit_points:
        args += ["-HitPoints", hit_points]
    try:
        proc = subprocess.run(args, capture_output=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, ""
    return proc.returncode, proc.stdout or ""


def run_probe_with_warmup(window_title=WINDOW_TITLE, hit_points=None,
                          min_nodes=DEFAULT_MIN_COMPLETE_NODES,
                          max_retries=DEFAULT_MAX_RETRIES,
                          retry_delay=DEFAULT_RETRY_DELAY,
                          total_timeout=DEFAULT_PROBE_TIMEOUT,
                          _probe_fn=None, _sleep_fn=None):
    """带 Chromium UIA 懒加载预热与有限重试的只读探测。

    返回 (rc, out, meta):
      meta = {
        "status": "OK" | "INCOMPLETE_SHELL" | "TIMEOUT" | "WINDOW_NOT_FOUND" | "PROBE_FAILED",
        "attempts": int,
        "warmup_performed": bool,
        "node_count": int,
        "node_counts_history": [int, ...],
        "shell_page_suspected": bool,
        "timed_out": bool,
      }
    """
    import time as _time
    sleeper = _sleep_fn or _time.sleep
    probe = _probe_fn or (
        lambda per_timeout: run_probe(
            window_title=window_title,
            hit_points=hit_points,
            timeout=per_timeout,
        )
    )
    deadline = _time.monotonic() + max(0.1, float(total_timeout))
    max_attempts = 1 + max(0, int(max_retries))
    best_rc, best_out, best_count = 1, "", -1
    history = []
    timed_out = False

    for attempt in range(1, max_attempts + 1):
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        rc, out = probe(max(0.1, remaining))
        if rc == 124:
            timed_out = True
            break
        if rc == 1 or "PROBE_FAILED,window_not_found" in (out or ""):
            return rc, out, {
                "status": "WINDOW_NOT_FOUND",
                "attempts": attempt,
                "warmup_performed": True,
                "node_count": 0,
                "node_counts_history": history,
                "shell_page_suspected": False,
                "timed_out": False,
            }
        if rc != 0:
            best_rc, best_out = rc, out
            if attempt < max_attempts:
                wait = min(retry_delay, max(0.0, deadline - _time.monotonic()))
                if wait > 0:
                    sleeper(wait)
                continue
            return rc, out, {
                "status": "PROBE_FAILED",
                "attempts": attempt,
                "warmup_performed": True,
                "node_count": 0,
                "node_counts_history": history,
                "shell_page_suspected": False,
                "timed_out": False,
            }

        cnt = _count_control_lines(out)
        history.append(cnt)
        if cnt > best_count:
            best_rc, best_out, best_count = rc, out, cnt

        if cnt >= min_nodes:
            return rc, out, {
                "status": "OK",
                "attempts": attempt,
                "warmup_performed": True,
                "node_count": cnt,
                "node_counts_history": history,
                "shell_page_suspected": False,
                "timed_out": False,
            }

        if attempt < max_attempts:
            remaining_after = deadline - _time.monotonic()
            if remaining_after <= 0:
                timed_out = True
                break
            wait = min(retry_delay, remaining_after)
            if wait > 0:
                sleeper(wait)

    if timed_out and best_count < 0:
        return 124, "", {
            "status": "TIMEOUT",
            "attempts": len(history),
            "warmup_performed": True,
            "node_count": 0,
            "node_counts_history": history,
            "shell_page_suspected": False,
            "timed_out": True,
        }
    return best_rc, best_out, {
        "status": "TIMEOUT" if timed_out else "INCOMPLETE_SHELL",
        "attempts": len(history),
        "warmup_performed": True,
        "node_count": max(0, best_count),
        "node_counts_history": history,
        "shell_page_suspected": best_count < min_nodes,
        "timed_out": timed_out,
    }


def parse_probe_output(out):
    """解析增强探测输出。"""
    page, summary, controls, hittests = None, {}, [], []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("PAGE,"):
            try:
                page = json.loads(line[5:])
            except json.JSONDecodeError:
                pass
        elif line.startswith("CONTROL,"):
            try:
                controls.append(json.loads(line[8:]))
            except json.JSONDecodeError:
                pass
        elif line.startswith("HITTEST,"):
            try:
                hittests.append(json.loads(line[8:]))
            except json.JSONDecodeError:
                pass
        elif line.startswith("SUMMARY,"):
            try:
                summary = json.loads(line[8:])
            except json.JSONDecodeError:
                pass
    return page, controls, summary, hittests


def valid_rect(rect):
    """校验矩形: 必须为有限数值、宽度高度为正。返回 bool。"""
    if not isinstance(rect, dict) or rect.get("invalid"):
        return False
    try:
        left, top = rect["left"], rect["top"]
        right, bottom = rect["right"], rect["bottom"]
    except (KeyError, TypeError):
        return False
    values = [left, top, right, bottom]
    for v in values:
        if v is None or isinstance(v, bool):
            return False
        if not isinstance(v, (int, float)):
            return False
        if isinstance(v, float) and (math.isinf(v) or math.isnan(v)):
            return False
    return right > left and bottom > top


def authoritative_window_rect(page):
    """返回权威窗口矩形: 优先 Win32 GetWindowRect，其次 DWM，最后 UIA。

    UIA 空矩形（Infinity/-Infinity，窗口最小化时的表现）视为无效。
    全部无效返回 None。
    """
    if page is None:
        return None
    for key in ("win32_rect", "dwm_rect", "uia_rect"):
        rect = page.get(key)
        if valid_rect(rect):
            return rect
    return None


def rect_center(rect):
    if not valid_rect(rect):
        return None
    return ((rect["left"] + rect["right"]) // 2,
            (rect["top"] + rect["bottom"]) // 2)


def rect_contains(outer, inner):
    """inner 矩形完全位于 outer 内部。"""
    return (outer["left"] <= inner["left"] and inner["right"] <= outer["right"]
            and outer["top"] <= inner["top"] and inner["bottom"] <= outer["bottom"])


def find_unique_controls(controls, name):
    """按名称查找控件，返回匹配列表。"""
    return [c for c in controls if c.get("name") == name]


def verify_window_identity(page):
    """验证窗口身份与状态。返回 (ok, blockers, warnings)。"""
    blockers, warnings = [], []
    if page is None:
        return False, ["PAGE 行缺失"], []
    if page.get("window") != WINDOW_TITLE:
        blockers.append(f"窗口标题不匹配: {page.get('window')!r}")
    if EXPECTED_PROCESS and page.get("process_name") != EXPECTED_PROCESS:
        blockers.append(f"进程不匹配: {page.get('process_name')!r}")
    if not page.get("native_handle"):
        blockers.append("原生句柄为零")
    win_rect = authoritative_window_rect(page)
    if win_rect is None:
        blockers.append("窗口边界无效（Infinity/NaN/空/负尺寸）")
    if page.get("is_minimized"):
        blockers.append("窗口处于最小化状态")
    if page.get("is_visible") is False:
        blockers.append("窗口不可见")
    if not page.get("is_foreground"):
        # Round 5.3 真实失败原因之一: BAT 终端抢占前台
        warnings.append("窗口不在前台（请在倒计时期间切换到麦希充）")
    return len(blockers) == 0, blockers, warnings


def build_plan(window_title=WINDOW_TITLE, save_raw=None):
    """构建 dry-run 点击计划（只读，不点击）。"""
    report = {
        "tool": DRYRUN_NAME, "version": DRYRUN_VERSION,
        "real_clicks_executed": 0, "status": "NOT_EXECUTED",
    }

    # 1. 采集控件树
    code, out = run_probe(window_title)
    if save_raw and out:
        with open(save_raw, "w", encoding="utf-8") as f:
            f.write(out)
    if code == 1 or "PROBE_FAILED,window_not_found" in out:
        report["error"] = "window_not_found"
        return report
    if code != 0:
        report["error"] = f"probe_failed exit={code}"
        report["probe_output"] = out[:2000]
        return report

    from uia_tree_parser import identify_page
    page, controls, summary, _ = parse_probe_output(out)
    report["probe_summary"] = summary
    report["raw_capture_saved"] = bool(save_raw)

    # 2. 窗口身份与状态验证（Round 5.3: 含矩形/最小化/前台）
    ok, blockers, warnings = verify_window_identity(page)
    report["window_identity"] = {
        "ok": ok, "blockers": blockers, "warnings": warnings,
        "page_info": page,
    }
    if warnings:
        report["window_warnings"] = warnings
    if not ok:
        report["error"] = "window_identity_failed"
        report["status"] = "DRY_RUN_BLOCKED"
        return report

    # 3. 页面识别
    ident = identify_page(controls)
    report["page_identification"] = ident
    if ident["page"] not in NAV_TARGETS:
        report["error"] = (
            "page_unknown" if ident["page"] == "unknown"
            else f"page_{ident['page']}")
        report["status"] = "DRY_RUN_BLOCKED"
        return report

    # 4. 导航目标定位与唯一性（目标控件必须在窗口范围内）
    win_rect = authoritative_window_rect(page)
    targets = NAV_TARGETS[ident["page"]]
    plan_items = []
    hit_points = []
    hard_blockers = []
    for name in targets:
        matches = find_unique_controls(controls, name)
        if not matches:
            report["error"] = f"nav_target_not_found:{name}"
            report["status"] = "DRY_RUN_BLOCKED"
            return report
        if len(matches) > 1:
            report["error"] = f"nav_target_not_unique:{name}:{len(matches)}"
            report["status"] = "DRY_RUN_BLOCKED"
            return report
        ctl = matches[0]
        item = {
            "control": name,
            "rect": ctl.get("rect"),
            "has_invoke": ctl.get("has_invoke"),
            "offscreen": ctl.get("offscreen"),
            "enabled": ctl.get("enabled"),
        }
        # Round 5.3: 矩形与范围校验
        if not valid_rect(ctl.get("rect")):
            hard_blockers.append(f"控件 {name} 边界无效")
            item["computed_click"] = None
        else:
            center = rect_center(ctl["rect"])
            item["computed_click"] = center
            if center:
                hit_points.append(center)
            if win_rect and not rect_contains(win_rect, ctl["rect"]):
                hard_blockers.append(f"控件 {name} 不在窗口范围内")
        if ctl.get("offscreen"):
            hard_blockers.append(f"控件 {name} 处于离屏状态")
        if not ctl.get("enabled"):
            hard_blockers.append(f"控件 {name} 不可用")
        plan_items.append(item)

    # 5. 命中测试验证
    hittests = []
    if hit_points:
        hp = ";".join(f"{x},{y}" for x, y in hit_points)
        code2, out2 = run_probe(window_title, hit_points=hp)
        if code2 == 0:
            _, _, _, hittests = parse_probe_output(out2)
    for i, item in enumerate(plan_items):
        if i < len(hittests):
            item["hit_test"] = hittests[i]
            item["click_point_unoccluded"] = (
                hittests[i].get("is_target_window") is True)
            if not item["click_point_unoccluded"]:
                hard_blockers.append(
                    f"点击点被其他窗口遮挡（命中 hwnd="
                    f"{hittests[i].get('hwnd')}）")

    report["plan"] = plan_items
    if hard_blockers:
        report["status"] = "DRY_RUN_BLOCKED"
        report["blockers"] = hard_blockers
    else:
        report["status"] = "DRY_RUN_PLANNED"
    report["note"] = ("点击计划已生成但未执行。"
                      "真实点击需另行确认（默认关闭自动导航）。")
    return report


def main():
    raw_path = os.path.join(DATA, "nav_dryrun_raw.txt")
    report = build_plan(save_raw=raw_path)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if "error" in report or report.get("status") == "DRY_RUN_BLOCKED":
        sys.exit(1)
    sys.exit(0)


if __name__ == "__main__":
    main()
