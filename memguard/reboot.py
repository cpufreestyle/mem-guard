# -*- coding: utf-8 -*-
"""内核池超阈值时的定时重启兜底（v1.29.25）。

为什么需要它：内核分页池 / 非分页池由驱动分配，用户态清工作集动不了它，
只有重启能回收。真机实测（15.86GB 物理）：连续运行 45 天后池涨到 8.85GB，
物理可用只剩 3.45GB；重启后回落到 1.70GB，一次回收 7.15GB。本模块把这套
判断做成程序内置的自动兜底，用户不用记得手动重启。

口径：
  - **不按固定周期重启**，按内核池阈值触发——内存健康时完全不打扰；
  - 只在时间窗内执行（默认 03:00-05:00 低峰），窗外只记日志；
  - 同一「超阈值事件」只触发一次（按日期去重），不反复重启；
  - 重启前先记录现场（池值 + Top 进程），便于事后归因；
  - 计划任务以 SYSTEM 身份自注册，MemGuard 自己是管理员时可直接装。

依赖：标准库 + config/winapi，不额外引第三方包。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time

from .config import log
from .winapi import get_kernel_pool

REBOOT_TASK = "MemGuard-RebootGuard"

# 状态与日志：放 ProgramData，跨用户可见
_STATE_DIR = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "MemGuard")
_STATE_FILE = os.path.join(_STATE_DIR, "reboot_guard_state.json")
_LOG_FILE = os.path.join(_STATE_DIR, "reboot_guard.log")

_CREATE_NO_WINDOW = 0x08000000

# 池合计（GB）超过这个值才考虑重启
DEFAULT_THRESHOLD_GB = 6

# 重启时间窗（24 小时制，闭开区间）
DEFAULT_WINDOW_START = 3
DEFAULT_WINDOW_END = 5

_task_cache = None


def _run_silent(cmd):
    """静默运行外部命令（不弹控制台），返回是否成功。"""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                           creationflags=_CREATE_NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def _is_admin():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _run_capture(cmd):
    """运行外部命令并返回 (returncode, 输出文本)；异常时返回 (-1, repr)。

    安装计划任务时用：schtasks 失败的原话要写进日志——XML 格式错与
    权限不足都只表现为「安装失败」，只有原话能区分二者。
    """
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                           creationflags=_CREATE_NO_WINDOW)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except Exception as e:
        return -1, repr(e)


def _mem_snapshot():
    """(物理总量, 可用量) 字节；取不到返回 (0, 0)。"""
    try:
        import ctypes
        from ctypes import wintypes

        class _MS(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_size_t),
                ("ullAvailPhys", ctypes.c_size_t),
                ("ullTotalPageFile", ctypes.c_size_t),
                ("ullAvailPageFile", ctypes.c_size_t),
                ("ullTotalVirtual", ctypes.c_size_t),
                ("ullAvailVirtual", ctypes.c_size_t),
                ("ullAvailExtendedVirtual", ctypes.c_size_t),
            ]

        ms = _MS()
        ms.dwLength = ctypes.sizeof(_MS)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            return ms.ullTotalPhys, ms.ullAvailPhys
    except Exception:
        pass
    return 0, 0


def pool_state():
    """当前内核池与整机内存快照（取不到时键值为 0）。"""
    pool = get_kernel_pool()
    total = pool["kernel_total"]
    phys_total, avail_phys = _mem_snapshot()
    try:
        import ctypes
        uptime_h = ctypes.windll.kernel32.GetTickCount64() / 1000.0 / 3600.0
    except Exception:
        uptime_h = 0.0
    gb = 1024 ** 3
    return {
        "pool_total_gb": round(total / gb, 2),
        "pool_paged_gb": round(pool["kernel_paged"] / gb, 2),
        "pool_nonpaged_gb": round(pool["kernel_nonpaged"] / gb, 2),
        "avail_phys_gb": round(avail_phys / gb, 2),
        "phys_total_gb": round(phys_total / gb, 2),
        "uptime_h": round(uptime_h, 1),
    }


def _read_state():
    try:
        if os.path.exists(_STATE_FILE):
            with open(_STATE_FILE, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _write_state(state):
    try:
        if not os.path.isdir(_STATE_DIR):
            os.makedirs(_STATE_DIR, exist_ok=True)
        with open(_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
    except Exception:
        pass


def _guard_log(message):
    log(message)
    try:
        if not os.path.isdir(_STATE_DIR):
            os.makedirs(_STATE_DIR, exist_ok=True)
        with open(_LOG_FILE, "a", encoding="utf-8") as f:
            f.write("[{0}] {1}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except Exception:
        pass


def reboot_task_installed():
    """重启兜底计划任务是否已注册（菜单勾选态用，带缓存避免每次展开都起子进程）。"""
    global _task_cache
    if _task_cache is not None:
        return _task_cache
    _task_cache = _run_silent(["schtasks", "/Query", "/TN", REBOOT_TASK])
    return _task_cache


def _invalidate_cache():
    global _task_cache
    _task_cache = None


def _task_xml(exe, hour):
    """生成每日定点执行的自检任务 XML（SYSTEM 身份、最高权限）。

    与 autostart._task_xml 同一口径：XML 导入完整保留含空格的路径，
    不用 schtasks /TR（它会按第一个空格把路径拆开，任务根本起不来）。

    LogonType 的取值踩过坑：任务 XML 里的合法枚举是
    `Password` / `S4U` / `InteractiveToken` / `InteractiveTokenOrPassword`，
    **没有 `ServiceAccount`**（那是 New-ScheduledTaskPrincipal 的参数名）。
    写成 ServiceAccount 时 schtasks 报
    `The task XML contains a value which is incorrectly formatted or out of range`
    且指向 LogonType 那一行——非管理员下还会被误看成「权限问题」。
    这里用 `S4U`：SYSTEM 账户无需存密码、运行时不弹 UAC、允许开机即跑。
    """
    safe = exe.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        '  <RegistrationInfo><Description>MemGuard kernel-pool reboot guard</Description></RegistrationInfo>\n'
        '  <Triggers><CalendarTrigger><StartBoundary>2026-01-01T{0:02d}:00:00</StartBoundary>'
        '<Enabled>true</Enabled><ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>'
        '</CalendarTrigger></Triggers>\n'
        '  <Principals><Principal id="Author"><UserId>S-1-5-18</UserId>'
        '<LogonType>S4U</LogonType><RunLevel>HighestAvailable</RunLevel></Principal></Principals>\n'
        '  <Settings>\n'
        '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n'
        '    <Enabled>true</Enabled>\n'
        '    <StartWhenAvailable>true</StartWhenAvailable>\n'
        '    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>\n'
        '  </Settings>\n'
        '  <Actions Context="Author"><Exec><Command>' + safe + '</Command>'
        '<Arguments>--reboot-check</Arguments></Exec></Actions>\n'
        '</Task>\n'
    ).format(hour)


def install_reboot_task(hour=DEFAULT_WINDOW_START):
    """注册每日定点自检任务。需管理员权限（SYSTEM 身份才能真正重启）。"""
    if not _is_admin():
        _guard_log("需要管理员权限才能安装重启兜底任务")
        return False
    if getattr(sys, "frozen", False):
        exe = os.path.abspath(sys.executable)
    else:
        exe = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "mem_guard.py"))
    fd, xml_file = tempfile.mkstemp(prefix="memguard_reboot_", suffix=".xml")
    try:
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(_task_xml(exe, hour))
        rc, out = _run_capture(["schtasks", "/Create", "/TN", REBOOT_TASK,
                                 "/XML", xml_file, "/F"])
        ok = rc == 0
        if ok:
            _invalidate_cache()
            _guard_log("已安装重启兜底任务 {0}（每日 {1}:00 自检，SYSTEM 身份）".format(
                REBOOT_TASK, hour))
        else:
            # 把 schtasks 的原话写进日志：XML 格式错与权限不足都是
            # "安装失败"，但只有原话能区分二者（v1.29.25 首装就栽在
            # LogonType 写成 ServiceAccount 上，schtasks 报的是格式错）。
            _guard_log("安装重启兜底任务失败：{0}".format(out or "schtasks 返回 {0}".format(rc)))
        return ok
    except Exception as e:
        _guard_log("安装重启兜底任务异常：{0!r}".format(e))
        return False
    finally:
        try:
            os.remove(xml_file)
        except OSError:
            pass


def remove_reboot_task():
    """删除重启兜底任务。"""
    ok = _run_silent(["schtasks", "/Delete", "/TN", REBOOT_TASK, "/F"])
    if ok:
        _invalidate_cache()
        _guard_log("已卸载重启兜底任务 {0}".format(REBOOT_TASK))
    return ok


def _in_window(now_hour, start, end):
    if start <= end:
        return start <= now_hour < end
    # 跨零点的窗口（如 23:00-05:00）
    return now_hour >= start or now_hour < end


def check_and_maybe_reboot(threshold_gb=DEFAULT_THRESHOLD_GB,
                           window_start=DEFAULT_WINDOW_START,
                           window_end=DEFAULT_WINDOW_END,
                           force=False):
    """自检入口：池超阈值且在时间窗内则重启，否则只记日志。

    返回判定结果字典，便于调用方与测试断言。
    """
    st = pool_state()
    now_hour = time.localtime().tm_hour
    today = time.strftime("%Y-%m-%d")
    state = _read_state()
    in_window = _in_window(now_hour, window_start, window_end)
    over = st["pool_total_gb"] >= threshold_gb

    _guard_log("池 {0}GB（分页 {1} / 非分页 {2}），可用 {3}GB，已运行 {4}h".format(
        st["pool_total_gb"], st["pool_paged_gb"], st["pool_nonpaged_gb"],
        st["avail_phys_gb"], st["uptime_h"]))

    if not force:
        if not over:
            _guard_log("池未达阈值（{0}GB < {1}GB），不重启。".format(
                st["pool_total_gb"], threshold_gb))
            return {"reboot": False, "reason": "below_threshold", "state": st}
        if not in_window:
            _guard_log("当前 {0} 点不在重启窗口 [{1},{2})，本轮不重启。".format(
                now_hour, window_start, window_end))
            return {"reboot": False, "reason": "outside_window", "state": st}
        if state.get("lastRebootDate") == today:
            _guard_log("今天已因池超阈值重启过一次，不重复重启。")
            return {"reboot": False, "reason": "already_rebooted_today", "state": st}

    if not _is_admin():
        _guard_log("需要管理员权限才能重启，已跳过。")
        return {"reboot": False, "reason": "not_admin", "state": st}

    # 重启前留现场，便于事后归因
    try:
        import psutil
        procs = sorted(psutil.process_iter(["name", "memory_info"]),
                       key=lambda p: (p.info["memory_info"].rss
                                      if p.info.get("memory_info") else 0),
                       reverse=True)[:10]
        top = "  ".join("{0}={1:.0f}MB".format(
            (p.info.get("name") or "?"),
            (p.info["memory_info"].rss / 1024 ** 2 if p.info.get("memory_info") else 0))
            for p in procs)
        _guard_log("重启前 Top10：{0}".format(top))
    except Exception:
        pass

    _write_state({
        "lastRebootDate": today,
        "lastRebootTime": time.strftime("%Y-%m-%d %H:%M:%S"),
        "poolTotalGB": st["pool_total_gb"],
        "poolPagedGB": st["pool_paged_gb"],
        "poolNonpagedGB": st["pool_nonpaged_gb"],
        "thresholdGB": threshold_gb,
        "uptimeHoursAtReboot": st["uptime_h"],
    })

    reason = "MemGuard: kernel pool {0}GB over threshold".format(st["pool_total_gb"])
    _guard_log("触发重启：30 秒后重启（shutdown /r /t 30），原因：{0}".format(reason))
    ok = _run_silent(["shutdown", "/r", "/t", "30", "/c", reason])
    if not ok:
        _guard_log("触发重启失败：shutdown.exe 返回非零")
    return {"reboot": ok, "reason": "triggered", "state": st}
