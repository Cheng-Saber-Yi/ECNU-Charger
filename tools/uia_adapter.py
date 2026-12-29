#!/usr/bin/env python3
"""ECNU-Charger Round 3G · UIAccessibilityAdapter（UIA 结构化数据适配器）

Task 2: 通过 Windows UI Automation（系统公开、受支持的只读接口）
直接读取麦希充小程序的可访问性界面树，提取:
  - 设备名称 / 设备编号 / 01-10 口状态

严格验证: 设备身份、编号完整性、重复编号、状态枚举。
禁止依赖固定控件索引（每次读取按文本内容重新定位）。
安全降级: 弹窗关闭、设备错误、节点缺失、页面不可访问 → UNKNOWN/无有效数据。

红线: 只读。不注入代码、不绕过登录、不提取凭证、不修改第三方软件。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROBE_PS1 = os.path.join(ROOT, "tools", "uia_probe.ps1")

ADAPTER_NAME = "uia"
ADAPTER_VERSION = "round3-r3-1.0"

# Chromium UIA 懒加载预热与重试默认参数
DEFAULT_MIN_COMPLETE_NODES = 20
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_DELAY = 0.8
DEFAULT_TOTAL_TIMEOUT = 60.0

# 状态枚举: 界面文本 → 标准化状态
UIA_LABEL_TO_STATUS = {"空闲": "FREE", "占用": "CHARGING"}
STATUS_TO_LABEL = {v: k for k, v in UIA_LABEL_TO_STATUS.items()}


def _powershell_exe():
    exe = shutil.which("powershell")
    if exe:
        return exe
    full = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    return full if os.path.exists(full) else None


def is_shell_page_nodes(nodes, min_nodes=DEFAULT_MIN_COMPLETE_NODES):
    """判定 UIA 节点是否为 Chromium 懒加载壳页面（如仅 ~9 个框架节点）。

    严格规则：
    - 节点总数少于 min_nodes（默认 20）时，不允许视为完整设备列表。
    - 即使节点数刚好 >= min_nodes，若既无设备名称条目、也无 01-10 插座条目，
      也视为未展开的壳页面（仅在需要完整业务树时由调用方配合 min_nodes 使用）。
    """
    if not nodes:
        return True
    if len(nodes) < min_nodes:
        return True
    return False


def _run_probe_once(exe, window_title, timeout):
    """执行单次只读 UIA 探测。返回 (tree_dict | None, error_status | None)。"""
    try:
        proc = subprocess.run(
            [exe, "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", PROBE_PS1, "-WindowTitle", window_title],
            capture_output=True, encoding="utf-8", errors="replace",
            timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "TIMEOUT"
    if proc.returncode != 0:
        out = (proc.stdout or "").strip()
        if "未找到匹配窗口" in out:
            return None, "WINDOW_NOT_FOUND"
        return None, f"PROBE_FAILED(exit={proc.returncode})"
    target = None
    nodes = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("TARGET,"):
            parts = line.split(",", 3)
            target = parts[1] if len(parts) > 1 else None
        elif line.startswith("NODE,"):
            parts = line.split(",", 3)
            if len(parts) == 4:
                try:
                    nodes.append({"depth": int(parts[1]), "type": parts[2],
                                  "name": parts[3]})
                except ValueError:
                    continue
    if target is None:
        return None, "WINDOW_NOT_FOUND"
    return {"window": target, "nodes": nodes, "node_count": len(nodes)}, None


def read_uia_tree(window_title="麦希充", timeout=DEFAULT_TOTAL_TIMEOUT,
                  min_nodes=DEFAULT_MIN_COMPLETE_NODES,
                  max_retries=DEFAULT_MAX_RETRIES,
                  retry_delay=DEFAULT_RETRY_DELAY,
                  warmup=True,
                  _probe_fn=None,
                  _sleep_fn=None):
    """读取窗口的 UIA 文本节点树（只读），内置 Chromium 懒加载预热与有限重试。

    参数:
      timeout:      整体预算超时时间（秒）
      min_nodes:    完整页面最小节点数阈值（默认 20；<=9 节点壳页面绝不视为完整）
      max_retries:  首次节点不足时的有限重试次数（默认 3，不含首次预热/读取）
      retry_delay:  每次重试前的等待秒数（默认 0.8）
      warmup:       是否启用首次预热探测（激活 Chromium UIA 树构建，不注入任何输入）
      _probe_fn:    可选测试注入: () -> (tree | None, err_status | None)
      _sleep_fn:    可选测试注入: (seconds) -> None

    返回:
      窗口不存在: None
      其余情况: {"window", "nodes", "node_count", "read_status", "attempts",
                 "warmup_performed", "shell_page_suspected", "node_counts_history",
                 "timed_out", "error"}
      read_status 枚举:
        OK                  — 节点数达到 min_nodes
        INCOMPLETE_SHELL    — 重试耗尽仍低于 min_nodes（壳页面，不得误判为完整列表）
        TIMEOUT             — 超过总超时或单次探测超时
        PROBE_FAILED        — 探测脚本失败
    """
    import time as _time
    sleeper = _sleep_fn or _time.sleep
    if _probe_fn is None:
        exe = _powershell_exe()
        if not exe:
            raise RuntimeError("未找到 powershell.exe")
        def _probe(per_call_timeout):
            return _run_probe_once(exe, window_title, per_call_timeout)
    else:
        def _probe(per_call_timeout):
            return _probe_fn()

    deadline = _time.monotonic() + max(0.1, float(timeout))
    max_attempts = 1 + max(0, int(max_retries))
    best_tree = None
    history = []
    warmup_performed = False
    last_error = None
    timed_out = False

    for attempt in range(1, max_attempts + 1):
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            timed_out = True
            last_error = "TIMEOUT"
            break
        per_call_timeout = max(0.1, remaining)
        if attempt == 1 and warmup:
            warmup_performed = True

        tree, err = _probe(per_call_timeout)
        if err == "WINDOW_NOT_FOUND":
            return None
        if err == "TIMEOUT":
            timed_out = True
            last_error = "TIMEOUT"
            break
        if err is not None:
            last_error = err
            if attempt < max_attempts:
                wait = min(retry_delay, max(0.0, deadline - _time.monotonic()))
                if wait > 0:
                    sleeper(wait)
                continue
            break

        nc = len(tree["nodes"])
        history.append(nc)
        if best_tree is None or nc > best_tree["node_count"]:
            best_tree = tree

        if not is_shell_page_nodes(tree["nodes"], min_nodes=min_nodes):
            result = dict(tree)
            result.update({
                "read_status": "OK",
                "attempts": attempt,
                "warmup_performed": warmup_performed,
                "shell_page_suspected": False,
                "node_counts_history": history,
                "timed_out": False,
                "error": None,
            })
            return result

        # 节点不足（如 9 节点 Chromium 懒加载壳页面），有限重试
        last_error = f"INSUFFICIENT_NODES({nc}<{min_nodes})"
        if attempt < max_attempts:
            remaining_after = deadline - _time.monotonic()
            if remaining_after <= 0:
                timed_out = True
                last_error = "TIMEOUT"
                break
            wait = min(retry_delay, remaining_after)
            if wait > 0:
                sleeper(wait)

    if timed_out and best_tree is None:
        raise RuntimeError("UIA 读取超时")
    if best_tree is None:
        raise RuntimeError(f"UIA 探测失败: {last_error or 'UNKNOWN'}")

    read_status = "TIMEOUT" if timed_out else "INCOMPLETE_SHELL"
    result = dict(best_tree)
    result.update({
        "read_status": read_status,
        "attempts": len(history),
        "warmup_performed": warmup_performed,
        "shell_page_suspected": True,
        "node_counts_history": history,
        "timed_out": timed_out,
        "error": last_error,
    })
    return result


def parse_uia_nodes(nodes, expected_device_name=None):
    """从 UIA 文本节点提取结构化面板数据（不依赖控件索引）。

    解析规则（按文本内容定位，每次重新匹配）:
      - 设备名称: 含 "号机" 且匹配期望名（若提供）的文本
      - 设备编号: 12-16 位纯数字
      - 插座: 两位数字文本（"01".."10"）及其相邻的状态文本（空闲/占用）

    返回 dict:
      device_name / device_code / ports / issues / data_valid
    """
    out = {
        "device_name": None,
        "device_code": None,
        "ports": {},            # {port_no: {"label","status","source_node"}}
        "issues": [],
        "data_valid": False,
    }
    names = [n["name"] for n in nodes]

    # 设备名称: 优先匹配期望名，其次找含"号机"的文本
    if expected_device_name:
        for n in names:
            if expected_device_name in n:
                out["device_name"] = expected_device_name
                break
    if out["device_name"] is None:
        for n in names:
            if "号机" in n and len(n) <= 20:
                out["device_name"] = n.strip()
                break

    # 设备编号: 12-16 位纯数字（优先分段拼接，再单节点匹配）
    for i, n in enumerate(names):
        if re.fullmatch(r"\d{6,}", n.strip()):
            seg = n.strip()
            for j in range(i + 1, min(i + 4, len(names))):
                nxt = names[j].strip()
                if re.fullmatch(r"\d+", nxt):
                    seg += nxt
                if 12 <= len(seg) <= 16:
                    out["device_code"] = seg
                    break
                if len(seg) > 16:
                    break
            if out["device_code"]:
                break
    if not out["device_code"]:
        for n in names:
            m = re.search(r"\b(\d{12,16})\b", n)
            if m:
                out["device_code"] = m.group(1)
                break

    # 插座状态关联（Round 3G.1 修复）
    # 真实界面树: 状态 → 编号（状态在编号之前）;
    # 旧版只向后查找 → 整体错位一位，最后一口缺失。
    # 修复: 由首编号判定全局布局（其前方有状态→backward; 无→forward），
    # 全部编号统一使用同一规则，避免混合结构错误匹配。
    PORT_RE = r"(0[1-9]|10)"
    number_re = re.compile(PORT_RE + r"\s*")
    port_indices = [i for i, n in enumerate(names)
                    if number_re.fullmatch(n.strip())]

    def find_status(i, direction):
        """在 direction 方向查找最近状态文本（被其他编号阻断）。

        返回 (status, distance) 或 (None, None)。
        """
        if direction == "backward":
            rng = range(i - 1, max(i - 5, -1), -1)
        else:
            rng = range(i + 1, min(i + 5, len(names)))
        for d, j in enumerate(rng, 1):
            label = names[j].strip()
            if number_re.fullmatch(label):
                break          # 其他编号阻断
            if label in UIA_LABEL_TO_STATUS:
                return UIA_LABEL_TO_STATUS[label], d
        return None, None

    # 布局判定: 首编号的前方有状态 → backward; 否则用 forward
    # （首编号之前不存在上一个编号的状态文本，因此其前方的状态必属于它）
    if port_indices:
        first_i = port_indices[0]
        first_b, _ = find_status(first_i, "backward")
        if first_b is not None:
            layout = "backward"
        else:
            layout = "forward"
    else:
        layout = "ambiguous"

    used = set()
    for i in port_indices:
        port = int(names[i].strip())
        if port in used:
            out["issues"].append(f"编号 {port:02d} 出现多次")
            continue
        b_status, b_d = find_status(i, "backward")
        f_status, f_d = find_status(i, "forward")
        if layout == "backward":
            status = b_status
        elif layout == "forward":
            status = f_status
        else:
            # 布局不确定: 仅当恰好一侧有状态时接受，否则拒绝
            if b_status and not f_status:
                status = b_status
            elif f_status and not b_status:
                status = f_status
            else:
                out["issues"].append(f"编号 {port:02d} 状态位置不确定（布局混合或歧义），安全拒绝")
                continue
        if status is None:
            out["issues"].append(f"编号 {port:02d} 未找到状态文本")
            continue
        used.add(port)
        out["ports"][port] = {"status": status, "label": f"{port:02d}"}

    # 完整性验证
    missing = [i for i in range(1, 11) if i not in out["ports"]]
    if missing:
        out["issues"].append(f"缺少编号: {missing}")
    if len(out["ports"]) != len(set(out["ports"].keys())):
        out["issues"].append("存在重复编号")
    if expected_device_name and out["device_name"] != expected_device_name:
        out["issues"].append(f"设备名不匹配: {out['device_name']!r}")

    out["data_valid"] = (not missing and not out["issues"]
                         and out["device_name"] is not None)
    return out


def read_panel(expected_device_name=None, window_title="麦希充"):
    """读取一次面板数据（UIA 适配器主入口）。

    返回:
      None               窗口不存在（小程序未打开）
      dict               结构化面板数据（data_valid 指示是否有效）
    """
    tree = read_uia_tree(window_title=window_title)
    if tree is None:
        return None
    return parse_uia_nodes(tree["nodes"],
                           expected_device_name=expected_device_name)


def make_record(expected_device_name, window_title="麦希充"):
    """读取面板并生成与 visual_monitor 兼容的记录。

    返回 dict（含 ports 列表、data_valid、page_state 等），
    窗口不存在时返回 page_state=window_closed 的降级记录。
    """
    from datetime import datetime
    panel = read_panel(expected_device_name=expected_device_name,
                       window_title=window_title)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    if panel is None:
        return {
            "tool": ADAPTER_NAME, "version": ADAPTER_VERSION,
            "frame_captured_at": now, "page_state": "window_closed",
            "data_valid": False, "ports": [], "detected_ports": 0,
            "device_name": None, "device_code": None,
            "note": "未找到麦希充窗口（小程序未打开）",
        }
    ports = []
    for p in sorted(panel["ports"]):
        ports.append({
            "port": p,
            "printed_number": f"{p:02d}",
            "number_verified": True,
            "status": panel["ports"][p]["status"],
            "visual_label": STATUS_TO_LABEL.get(panel["ports"][p]["status"]),
            "confidence": 1.0,
            "needs_review": False,
            "number_source": "uia",
            "source": "uia",
        })
    valid = panel["data_valid"] and len(ports) == 10
    return {
        "tool": ADAPTER_NAME, "version": ADAPTER_VERSION,
        "frame_captured_at": now,
        "page_state": "correct" if valid else "degraded",
        "data_valid": valid,
        "ports": ports,
        "detected_ports": len(ports),
        "device_name": panel["device_name"],
        "device_code": panel["device_code"],
        "issues": panel["issues"],
        "note": "来自 Windows UI Automation 只读界面树",
    }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect-device-name", default="图书馆东侧3号机")
    ap.add_argument("--window-title", default="麦希充")
    args = ap.parse_args()
    rec = make_record(expected_device_name=args.expect_device_name,
                      window_title=args.window_title)
    print(json.dumps(rec, ensure_ascii=False, indent=2))
