# -*- coding: utf-8 -*-
"""reboot：内核池超阈值自动重启兜底（v1.29.25）。

要盯的三件事：
  1. 判定口径——阈值、时间窗、同日去重三条，任一不满足就不重启；
  2. 计划任务 XML——SYSTEM 身份 + 最高权限 + 含空格路径不被拆开；
  3. 失败路径——非管理员 / 取不到池数据时必须安静降级，绝不误重启。
"""
import time

import pytest

from memguard import reboot


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """状态与日志落到临时目录，绝不碰真实的 ProgramData。"""
    monkeypatch.setattr(reboot, "_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(reboot, "_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(reboot, "_LOG_FILE", str(tmp_path / "guard.log"))
    monkeypatch.setattr(reboot, "_task_cache", None)
    monkeypatch.setattr(reboot, "log", lambda msg: None)


def _state(**over):
    st = {"pool_total_gb": 1.0, "pool_paged_gb": 0.6, "pool_nonpaged_gb": 0.4,
          "avail_phys_gb": 8.0, "phys_total_gb": 16.0, "uptime_h": 1.0}
    st.update(over)
    return st


# ---------------------------------------------------------------- 时间窗

def test_in_window_normal_range():
    assert reboot._in_window(3, 3, 5) is True
    assert reboot._in_window(4, 3, 5) is True
    assert reboot._in_window(5, 3, 5) is False   # 闭开区间，右端不含
    assert reboot._in_window(2, 3, 5) is False


def test_in_window_across_midnight():
    """跨零点的窗口（23:00-05:00）两侧都算在窗内。"""
    assert reboot._in_window(23, 23, 5) is True
    assert reboot._in_window(2, 23, 5) is True
    assert reboot._in_window(5, 23, 5) is False
    assert reboot._in_window(12, 23, 5) is False


# ---------------------------------------------------------------- 判定口径

def test_below_threshold_does_not_reboot(monkeypatch):
    monkeypatch.setattr(reboot, "pool_state", lambda: _state(pool_total_gb=1.5))
    result = reboot.check_and_maybe_reboot(threshold_gb=6)
    assert result["reboot"] is False
    assert result["reason"] == "below_threshold"


def test_over_threshold_outside_window_does_not_reboot(monkeypatch):
    monkeypatch.setattr(reboot, "pool_state", lambda: _state(pool_total_gb=9.0))
    # 造一个一定在窗外的时间：窗口设成当前小时 +1 起的两小时
    hour = time.localtime().tm_hour
    result = reboot.check_and_maybe_reboot(threshold_gb=6,
                                           window_start=(hour + 2) % 24,
                                           window_end=(hour + 3) % 24)
    assert result["reboot"] is False
    assert result["reason"] == "outside_window"


def test_over_threshold_in_window_but_not_admin_does_not_reboot(monkeypatch):
    """池爆了、也在窗口内，但没有管理员权限——必须不重启。"""
    monkeypatch.setattr(reboot, "pool_state", lambda: _state(pool_total_gb=9.0))
    monkeypatch.setattr(reboot, "_is_admin", lambda: False)
    hour = time.localtime().tm_hour
    result = reboot.check_and_maybe_reboot(threshold_gb=6,
                                           window_start=hour,
                                           window_end=(hour + 1) % 24)
    assert result["reboot"] is False
    assert result["reason"] == "not_admin"


def test_already_rebooted_today_is_skipped(monkeypatch):
    """同一天已经因池超阈值重启过，不重复重启。"""
    monkeypatch.setattr(reboot, "pool_state", lambda: _state(pool_total_gb=9.0))
    monkeypatch.setattr(reboot, "_is_admin", lambda: True)
    monkeypatch.setattr(reboot, "_run_silent", lambda cmd: True)
    today = time.strftime("%Y-%m-%d")
    monkeypatch.setattr(reboot, "_read_state", lambda: {"lastRebootDate": today})
    hour = time.localtime().tm_hour
    result = reboot.check_and_maybe_reboot(threshold_gb=6,
                                           window_start=hour,
                                           window_end=(hour + 1) % 24)
    assert result["reboot"] is False
    assert result["reason"] == "already_rebooted_today"


def test_reboot_is_triggered_and_state_recorded(monkeypatch):
    """管理员 + 超阈值 + 在窗口内 → 触发重启，并把现场写进状态文件。"""
    monkeypatch.setattr(reboot, "pool_state", lambda: _state(pool_total_gb=9.0))
    monkeypatch.setattr(reboot, "_is_admin", lambda: True)
    calls = []

    def _fake_run(cmd):
        calls.append(cmd)
        return True

    monkeypatch.setattr(reboot, "_run_silent", _fake_run)
    hour = time.localtime().tm_hour
    result = reboot.check_and_maybe_reboot(threshold_gb=6,
                                           window_start=hour,
                                           window_end=(hour + 1) % 24)
    assert result["reboot"] is True
    assert result["reason"] == "triggered"
    assert any(cmd[0] == "shutdown" for cmd in calls)
    state = reboot._read_state()
    assert state["lastRebootDate"] == time.strftime("%Y-%m-%d")
    assert state["poolTotalGB"] == 9.0


def test_force_bypasses_threshold_and_window(monkeypatch):
    """force=True 时无视阈值与窗口——给手动演练用。"""
    monkeypatch.setattr(reboot, "pool_state", lambda: _state(pool_total_gb=1.0))
    monkeypatch.setattr(reboot, "_is_admin", lambda: False)
    result = reboot.check_and_maybe_reboot(force=True)
    # 非管理员仍然拦住（不能真去重启）
    assert result["reason"] == "not_admin"


# ---------------------------------------------------------------- 计划任务 XML

def test_task_xml_keeps_spaces_in_path():
    """含空格的 exe 路径必须完整保留——schtasks /TR 会按第一个空格拆开。"""
    xml = reboot._task_xml(r"D:\ai share\repo\mem-guard\dist\mem_guard.exe", 3)
    assert r"D:\ai share\repo\mem-guard\dist\mem_guard.exe" in xml
    assert "&amp;" not in xml  # 路径里没有 & 时不应被转义


def test_task_xml_escapes_special_chars():
    xml = reboot._task_xml(r"D:\a&b<c>\mem_guard.exe", 3)
    assert "D:\\a&amp;b&lt;c&gt;\\mem_guard.exe" in xml


def test_task_xml_uses_system_and_reboot_check_arg():
    """SYSTEM 身份 + --reboot-check 参数——计划任务调的就是这个入口。"""
    xml = reboot._task_xml(r"D:\x\mem_guard.exe", 4)
    assert "S-1-5-18" in xml
    assert "--reboot-check" in xml
    assert "T04:00:00" in xml


def test_task_xml_has_time_limit():
    """必须带 ExecutionTimeLimit，否则重启任务能一直挂着。"""
    xml = reboot._task_xml(r"D:\x\mem_guard.exe", 3)
    assert "ExecutionTimeLimit" in xml


def test_task_xml_logon_type_is_a_valid_schtasks_enum():
    """LogonType 必须是 schtasks 认的枚举值。

    v1.29.25 首装失败就栽在这儿：写成了 `ServiceAccount`——那是
    New-ScheduledTaskPrincipal 的参数名，任务 XML 里并不合法，
    schtasks 报 `The task XML contains a value which is incorrectly
    formatted or out of range` 并指向 LogonType 那一行。
    """
    xml = reboot._task_xml(r"D:\x\mem_guard.exe", 3)
    valid = {"Password", "S4U", "InteractiveToken", "InteractiveTokenOrPassword"}
    start = xml.index("<LogonType>") + len("<LogonType>")
    value = xml[start:xml.index("</LogonType>")]
    assert value in valid, "非法 LogonType: {0}".format(value)
    assert value != "ServiceAccount", "ServiceAccount 不是任务 XML 的合法枚举值"
