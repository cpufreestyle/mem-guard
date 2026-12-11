# -*- coding: utf-8 -*-
"""menu / tray：托盘菜单可构建；菜单必须始终读写「当前」配置（热重载后不被旧字典覆盖）。

背景：监控线程热重载时会把 guard.cfg 整体替换成新字典，而菜单闭包是在构建时
捕获 cfg 引用的。若继续用旧引用，勾选菜单时会把构造时那份配置整份写回
mem_guard.json，静默覆盖用户刚改的值。这里断言读写都落在 guard.cfg 上。
"""
import json
import threading

import pystray

from memguard import adapters, config, menu
from memguard.config import normalize_config
from memguard.menu import build_menu
from memguard.tray import Guard


class _FakeGuard:
    """只提供 build_menu 需要的属性：不起线程、不连 pystray 后端、不碰真实配置。"""

    def __init__(self, cfg=None):
        self.cfg = normalize_config(cfg or {})
        self.state = {
            "phys_pct": 50.0, "commit_pct": 50.0,
            "used_phys": 8 * 1024 ** 3, "total_phys": 16 * 1024 ** 3,
            "avail_commit": 16 * 1024 ** 3,
        }
        self.advice_count = 3
        self.advice_apply_count = 1
        self.history = []
        self.leaks = []
        self.proc_history = []
        self.icon = None
        self.stop = threading.Event()

    def refresh(self):
        pass


def _walk_items(menu_tree):
    """深度优先摊平整棵树（v1.27.0 起菜单分了组，按一级查找会找不到项）。"""
    for item in menu_tree.items:
        yield item
        sub = getattr(item, "submenu", None)
        if sub:
            yield from _walk_items(sub)


def _find_item(menu_tree, label):
    """按文案取菜单项（递归；v1.27.0 起低频项都收进了父项）。

    动态文案菜单项会先求值，这里只取静态文案项。
    """
    for item in _walk_items(menu_tree):
        if item.text == label:
            return item
    raise AssertionError(f"菜单里找不到「{label}」")


def _find_item_by_text(menu_tree, needle):
    """按文案片段取菜单项：动态文案项会先求值，故只能按包含关系找（递归）。"""
    for item in _walk_items(menu_tree):
        if needle in str(item.text):
            return item
    raise AssertionError(f"菜单里找不到含「{needle}」的菜单项")


def test_build_menu_returns_menu():
    assert isinstance(build_menu(Guard()), pystray.Menu)


def test_guard_exposes_advice_count():
    guard = Guard()
    assert isinstance(guard.advice_count, int)
    assert isinstance(guard._advice_at, float)


def test_menu_toggle_writes_current_config(monkeypatch):
    """勾选菜单只提交本次变更，合并结果立刻回填 guard.cfg。

    菜单不再把内存里的整份配置写回（那份可能是热重载前的旧快照），改为提交增量，
    由 config.update_config 以磁盘当前配置为基准合并——否则一次勾选就会把用户
    刚手改的字段覆盖回旧值。
    """
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"phys_threshold": 92, "commit_threshold": 95})
    menu_tree = build_menu(guard)
    # 模拟监控线程热重载：guard.cfg 被整体替换成新字典
    guard.cfg = normalize_config({"phys_threshold": 80, "commit_threshold": 88, "cooldown": 600})

    item = _find_item(menu_tree, "启动时清理")
    item(guard.icon)   # MenuItem.__call__ 即托盘点击时的回调

    assert merged == [{"clean_on_start": True}], "只提交本次勾选，不带旧快照里的其它字段"
    assert guard.cfg["clean_on_start"] is True, "合并结果要立刻回填，勾选态实时生效"


def test_menu_toggle_escalate_writes_current_config(monkeypatch):
    """「清理未达标自动升档」勾选只提交增量 escalate_clean，并即时回填（读写当前配置）。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"escalate_clean": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "清理未达标自动升档")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"escalate_clean": False}], "只提交本次勾选，不带旧快照里的其它字段"
    assert guard.cfg["escalate_clean"] is False, "合并结果要立刻回填，勾选态实时生效"


def test_menu_toggle_level_adapt_writes_current_config(monkeypatch):
    """「保守档不给力自动改激进」勾选只提交增量 auto_level_adapt，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"auto_level_adapt": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "保守档不给力自动改激进")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"auto_level_adapt": False}], "只提交本次勾选，不带旧快照里的其它字段"
    assert guard.cfg["auto_level_adapt"] is False, "合并结果要立刻回填，勾选态实时生效"


def test_menu_toggle_target_clean_writes_current_config(monkeypatch):
    """「定向清理内存大户」勾选只提交增量 target_clean，并即时回填（读写当前配置）。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"target_clean": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "定向清理内存大户")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"target_clean": False}], "只提交本次勾选，不带旧快照里的其它字段"
    assert guard.cfg["target_clean"] is False, "合并结果要立刻回填，勾选态实时生效"


def test_menu_checked_reads_live_config(monkeypatch):
    """勾选态与子菜单单选态都读当前配置，而不是菜单构建那一刻的值。"""
    guard = _FakeGuard()
    menu_tree = build_menu(guard)

    toggle = _find_item(menu_tree, "自动清理")
    conservative = next(i for i in _find_item(menu_tree, "清理力度").submenu.items
                        if i.text.startswith("保守"))
    assert toggle.checked is True
    assert conservative.checked is True

    # 外部改了配置（热重载会走到这一步）：菜单勾选态应随之变化
    guard.cfg = normalize_config({"auto_clean": False, "clean_level": "aggressive"})
    assert toggle.checked is False
    assert conservative.checked is False


def test_menu_toggle_persists_without_clobbering(monkeypatch, tmp_path):
    """端到端：手改配置被热重载后，再点菜单勾选，手改的字段必须保住。"""
    cfg_file = tmp_path / "mem_guard.json"
    cfg_file.write_text(json.dumps({"phys_threshold": 88, "cooldown": 300}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(cfg_file))

    guard = _FakeGuard()
    # 用户手改配置 -> 监控线程热重载成新字典
    cfg_file.write_text(json.dumps({"phys_threshold": 92, "cooldown": 900}), encoding="utf-8")
    guard.cfg = config.load_config()

    menu_tree = build_menu(guard)
    _find_item(menu_tree, "启动时清理")(guard.icon)

    on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert on_disk["phys_threshold"] == 92, "手改的阈值不能被勾选写回覆盖"
    assert on_disk["cooldown"] == 900
    assert on_disk["clean_on_start"] is True, "勾选本身要生效"
    assert guard.cfg["clean_on_start"] is True


# ---------------------------------------------------------------- 更新菜单（v1.5.0）

def test_update_menu_items_present_with_live_checked_state():
    """更新三件套必须出现在菜单里，勾选态读当前配置。"""
    guard = _FakeGuard()
    menu_tree = build_menu(guard)
    assert _find_item(menu_tree, "立即更新到最新版")
    assert _find_item(menu_tree, "自动更新（后台检查）").checked is True
    assert _find_item(menu_tree, "下载后自动安装").checked is False

    # 配置被热重载后，勾选态要跟着变
    guard.cfg = normalize_config({"auto_update": False, "auto_install": True})
    assert _find_item(menu_tree, "自动更新（后台检查）").checked is False
    assert _find_item(menu_tree, "下载后自动安装").checked is True


def test_update_toggles_submit_increment_only(monkeypatch):
    """两个更新开关都只提交自己的增量，合并结果立刻回填 guard.cfg。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))
    guard = _FakeGuard()
    menu_tree = build_menu(guard)

    _find_item(menu_tree, "自动更新（后台检查）")(guard.icon)
    assert merged == [{"auto_update": False}]
    assert guard.cfg["auto_update"] is False

    _find_item(menu_tree, "下载后自动安装")(guard.icon)
    assert merged[-1] == {"auto_install": True}
    assert guard.cfg["auto_install"] is True


class _RecordingIcon:
    def __init__(self):
        self.notes = []

    def notify(self, msg, title=None):
        self.notes.append(msg)


class _InlineThreading:
    """把后台线程改成当场跑完，方便同步断言安装结果。"""

    def Thread(self, target=None, **kw):
        target()
        return _NoopThread()


class _NoopThread:
    def start(self):
        pass


def test_update_now_only_notifies_on_failure(monkeypatch):
    """立即更新：成功走安装（进程随后重启）不再打扰，失败才气泡告知。"""
    monkeypatch.setattr(menu, "threading", _InlineThreading())
    guard = _FakeGuard()
    guard.icon = _RecordingIcon()
    menu_tree = build_menu(guard)
    item = _find_item(menu_tree, "立即更新到最新版")

    monkeypatch.setattr(menu, "install_latest",
                        lambda cfg: {"ok": True, "action": "installed"})
    item(guard.icon)
    assert guard.icon.notes == [], "安装成功不该再弹气泡"

    monkeypatch.setattr(menu, "install_latest",
                        lambda cfg: {"ok": False, "msg": "下载失败：网络不通"})
    item(guard.icon)
    assert guard.icon.notes == ["下载失败：网络不通"]


def test_update_now_reads_live_config(monkeypatch):
    """安装读的是当前配置（auto_install 等），不是菜单构建那一刻的快照。"""
    monkeypatch.setattr(menu, "threading", _InlineThreading())
    seen = []
    monkeypatch.setattr(menu, "install_latest",
                        lambda cfg: seen.append(cfg) or {"ok": True})
    guard = _FakeGuard({"auto_install": True})
    menu_tree = build_menu(guard)
    guard.cfg = normalize_config({"reboot_guard": False, "auto_install": False})   # 模拟热重载

    _find_item(menu_tree, "立即更新到最新版")(guard.icon)
    assert seen and seen[0]["auto_install"] is False


# ---------- v1.29.28：内核池自动重启开关与任务实态对账 ----------

def _reboot_toggle_env(monkeypatch, cfg_reboot, task_installed):
    """公共桩：记录 update_config 增量、装/卸调用与勾选态实探结果。"""
    from memguard import reboot
    merged, calls = [], []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))
    monkeypatch.setattr(menu, "log", lambda *a, **k: None)
    monkeypatch.setattr(reboot, "_invalidate_cache", lambda: calls.append("invalidate"),
                        raising=True)
    monkeypatch.setattr(reboot, "reboot_task_installed",
                        lambda: (calls.append("probe") or task_installed))
    monkeypatch.setattr(reboot, "install_reboot_task",
                        lambda hour: (calls.append(("install", hour)) or True))
    monkeypatch.setattr(reboot, "remove_reboot_task",
                        lambda: (calls.append("remove") or True))
    guard = _FakeGuard({"reboot_guard": cfg_reboot})
    guard.icon = _RecordingIcon()
    item = _find_item(build_menu(guard), "内核池超阈值自动重启")
    return guard, merged, calls, item


def test_reboot_toggle_states(monkeypatch):
    """实态对账分流（12-11 真机剧本＝第 ② 组：配置停在 True 而任务从未装上）。"""
    # ① 正常开：config False + 任务不在 → install，配置落 True
    guard, merged, calls, item = _reboot_toggle_env(monkeypatch, False, False)
    item(guard.icon)
    assert ("install", 3) in calls and "remove" not in calls
    assert merged == [{"reboot_guard": True}]
    assert guard.cfg["reboot_guard"] is True
    assert any("已开启" in n for n in guard.icon.notes)

    # ② 假勾选（真机剧本）：config True + 任务不在 → want=关，但任务本就不在：
    #    必须静默对齐成 False——绝不执行卸载、绝不弹「失败」哑谜；连点第二下
    #    （config 已回 False）即走 ① 正常安装。
    guard, merged, calls, item = _reboot_toggle_env(monkeypatch, True, False)
    item(guard.icon)
    assert "invalidate" in calls and "probe" in calls, "点击必须现场对账而非吃缓存"
    assert "remove" not in calls, "任务本就不在时不许执行卸载"
    assert merged == [{"reboot_guard": False}]
    assert guard.cfg["reboot_guard"] is False
    item(guard.icon)
    assert calls.count(("install", 3)) == 1
    assert merged[-1] == {"reboot_guard": True}

    # ③ 假阴性补账：config False + 任务已在（例如任务由别的实例装好）→
    #    want=开且任务已在，只把配置对齐成 True，不重装。
    guard, merged, calls, item = _reboot_toggle_env(monkeypatch, False, True)
    item(guard.icon)
    assert ("install", 3) not in calls and "remove" not in calls
    assert merged == [{"reboot_guard": True}]

    # ④ 正常关：config True + 任务在 → remove，配置落 False
    guard, merged, calls, item = _reboot_toggle_env(monkeypatch, True, True)
    item(guard.icon)
    assert "remove" in calls and ("install", 3) not in calls
    assert merged == [{"reboot_guard": False}]
    assert guard.cfg["reboot_guard"] is False

    # ⑤ 卸载失败话术：config True + 任务在，remove 返回 False → 配置仍落 False，
    #    气泡必须说「任务卸载失败」而不是粉饰成已关闭。
    from memguard import reboot
    guard, merged, calls, item = _reboot_toggle_env(monkeypatch, True, True)
    monkeypatch.setattr(reboot, "remove_reboot_task", lambda: False)
    item(guard.icon)
    assert merged == [{"reboot_guard": False}]
    assert any("任务卸载失败" in n for n in guard.icon.notes)


def test_stats_line_shows_escalation_count():
    """统计行：有升档次数时追加「（升档 N 次）」，一次都没升档时不出现该字样。"""
    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024, "escalated": 3}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "累计清理 5 次" in line
    assert "（升档 3 次）" in line

    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "升档" not in line


def test_stats_line_shows_targeted_count():
    """统计行：有定向清理次数时追加「（定向 N 次）」，没定向过时不出现该字样。"""
    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024, "targeted": 2}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "累计清理 5 次" in line
    assert "（定向 2 次）" in line

    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "定向" not in line


# ---------------------------------------------------------------- 立即清理回显（v1.5.1）

class _FakeIcon:
    """只提供 on_clean_now 需要的 notify()，不起真实气泡。"""

    def __init__(self):
        self.messages = []

    def notify(self, text, title=None):
        self.messages.append((title, text))


def test_clean_now_notify_marks_escalation(monkeypatch):
    """手动清理若补了激进一次，通知要标「（自动升档）」：与托盘自动清理、--once 同口径。"""
    def _fake_do_clean(reason="手动", growth_rows=None):
        return {
            "ok": True,
            "freed": 3 * 1024 ** 3,
            "level": "aggressive",
            "escalated": True,
            "detail": "-",
            "stats": {"count": 12},
            "before": {"avail_phys": 4 * 1024 ** 3, "commit_pct": 70.0},
            "after": {"avail_phys": 7 * 1024 ** 3, "commit_pct": 60.0},
        }

    monkeypatch.setattr(menu, "do_clean", _fake_do_clean)
    monkeypatch.setattr(menu, "top_processes_list", lambda n=15: [])

    icon = _FakeIcon()
    guard = _FakeGuard()
    _find_item(build_menu(guard), "立即清理")(icon)

    _, body = icon.messages[0]
    assert "自动升档" in body
    assert "激进" in body
    assert "定向清理大户" not in body, "没定向过的结果不能出现定向字样（老结果没这个键）"


def test_clean_now_notify_marks_targeted(monkeypatch):
    """手动清理精确清过大户：通知要单列「定向清理大户」段，与托盘自动清理同口径。"""
    def _fake_do_clean(reason="手动", growth_rows=None):
        return {
            "ok": True,
            "freed": 3 * 1024 ** 3,
            "level": "conservative",
            "escalated": False,
            "targeted": [("big.exe", 2 * 1024 ** 3, 4242)],
            "detail": "-",
            "stats": {"count": 12},
            "before": {"avail_phys": 4 * 1024 ** 3, "commit_pct": 70.0},
            "after": {"avail_phys": 7 * 1024 ** 3, "commit_pct": 60.0},
        }

    monkeypatch.setattr(menu, "do_clean", _fake_do_clean)
    monkeypatch.setattr(menu, "top_processes_list", lambda n=15: [])

    icon = _FakeIcon()
    guard = _FakeGuard()
    _find_item(build_menu(guard), "立即清理")(icon)

    _, body = icon.messages[0]
    assert "定向清理大户" in body
    assert "big.exe" in body
    assert "自动升档" not in body


# ------------------------------------------------ 一键应用优化建议（v1.6.0 增量）

def test_menu_one_click_apply_writes_increment_and_logs(monkeypatch):
    """托盘一键应用：逐条增量写配置、即时回填、只记日志不弹气泡。"""
    merged, logged = [], []
    monkeypatch.setattr(menu, "log", logged.append)
    monkeypatch.setattr(menu, "top_processes_list", lambda n=15: [])
    monkeypatch.setattr(menu, "analyze",
                        lambda cfg, mem=None, top=None, leaks=None, history=None: [
        {"title": "自动清理已关闭",
         "action": {"label": "开启自动清理", "changes": dict(auto_clean=True)}},
        {"title": "预警未开启",
         "action": {"label": "开启预警(15%)", "changes": dict(warn_margin=15)}},
        {"title": "未以管理员身份运行"},
    ])

    guard = _FakeGuard({"auto_clean": False, "warn_margin": 0})
    guard.advice_apply_count = 2

    def _fake_update(changes):
        merged.append(dict(changes))
        guard.cfg.update(changes)
        return dict(guard.cfg)

    monkeypatch.setattr(menu, "update_config", _fake_update)

    item = _find_item_by_text(build_menu(guard), "一键应用优化建议")
    assert item.enabled is True, "有可应用项时菜单项必须可点"
    item(guard.icon)

    assert merged == [dict(auto_clean=True), dict(warn_margin=15)], "只提交本次改动"
    assert guard.cfg["auto_clean"] is True and guard.cfg["warn_margin"] == 15, "要即时回填"
    assert guard.advice_apply_count == 0, "可应用计数清零，菜单项翻成「0 项」并置灰"
    assert guard.advice_count == 1, "总数只扣掉本次落地的那几条，精确值交给后台刷新"
    assert any("优化建议一键应用 | " in m and "开启自动清理" in m for m in logged)


def test_menu_apply_advice_disabled_without_actionable_items(monkeypatch):
    """建议全是提示级（没带 action）时一键应用项应置灰：点了没反应比没有更糟。"""
    monkeypatch.setattr(menu, "analyze", lambda cfg, mem=None, top=None: [
        {"title": "未以管理员身份运行"}, {"title": "内存充裕"}])

    guard = _FakeGuard()
    guard.advice_apply_count = 0
    item = _find_item_by_text(build_menu(guard), "一键应用优化建议")

    assert "0 项" in str(item.text)
    assert item.enabled is False


def test_menu_apply_advice_skips_failing_single_action(monkeypatch):
    """单条写配置失败只跳过该条：其余建议照样落地，绝不一损俱损。"""
    merged, logged = [], []
    monkeypatch.setattr(menu, "log", logged.append)
    monkeypatch.setattr(menu, "top_processes_list", lambda n=15: [])
    monkeypatch.setattr(menu, "analyze",
                        lambda cfg, mem=None, top=None, leaks=None, history=None: [
        {"title": "自动清理已关闭",
         "action": {"label": "开启自动清理", "changes": dict(auto_clean=True)}},
        {"title": "预警未开启",
         "action": {"label": "开启预警(15%)", "changes": dict(warn_margin=15)}},
    ])

    guard = _FakeGuard({"auto_clean": False, "warn_margin": 0})
    guard.advice_apply_count = 2

    def _fake_update(changes):
        if "warn_margin" in changes:
            raise OSError("disk gone")
        merged.append(dict(changes))
        guard.cfg.update(changes)
        return dict(guard.cfg)

    monkeypatch.setattr(menu, "update_config", _fake_update)

    item = _find_item_by_text(build_menu(guard), "一键应用优化建议")
    item(guard.icon)

    assert merged == [dict(auto_clean=True)], "失败那条被跳过，成功那条照写"
    assert guard.advice_apply_count == 1, "计数只减成功的条数"
    assert any("优化建议一键应用 | " in m for m in logged)


def test_menu_apply_advice_feeds_proc_history(monkeypatch):
    """一键应用要把 proc_history 喂给 analyze：覆盖面自调优（v1.15.0）才有据可依。

    托盘计数（_refresh_advice）本来就带 history；一键应用若不带，菜单上说有几条建
    议、点开却看不到，且 advice_apply_count 扣不完、菜单项永远置不了灰。
    """
    seen = {}
    monkeypatch.setattr(menu, "log", lambda m: None)
    monkeypatch.setattr(menu, "top_processes_list", lambda n=15: [])

    def _analyze(cfg, mem=None, top=None, leaks=None, history=None):
        seen["history"] = history
        return []

    monkeypatch.setattr(menu, "analyze", _analyze)
    monkeypatch.setattr(menu, "update_config", lambda ch: dict(ch))

    guard = _FakeGuard()
    guard.advice_apply_count = 0
    hist = [(0.0, {1: ("chrome.exe", 1024)})]
    guard.proc_history = hist

    item = _find_item_by_text(build_menu(guard), "一键应用优化建议")
    item(guard.icon)

    assert seen.get("history") is hist, "proc_history 必须原样喂进 analyze"


def test_menu_advice_window_gets_cfg_and_history(monkeypatch):
    """建议窗口要拿到「实时配置 + 采样」两个 callable：旧快照会让刷新读过期结论。"""
    seen = {}
    monkeypatch.setattr(menu, "show_advice_window",
                        lambda cfg, history=None: seen.update(
                            cfg=cfg, history=history))

    guard = _FakeGuard()
    item = _find_item_by_text(build_menu(guard), "优化建议")
    item(guard.icon)

    assert callable(seen["cfg"]) and seen["cfg"]() is guard.cfg
    assert callable(seen["history"]) and seen["history"]() is guard.proc_history


def test_menu_toggle_predict_clean_writes_current_config(monkeypatch):
    """「趋势预防式清理」勾选只提交增量 predict_clean，并即时回填（v1.8.0）。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"predict_clean": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "趋势预防式清理")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"predict_clean": False}], "只提交本次勾选，不带旧快照里的其它字段"
    assert guard.cfg["predict_clean"] is False, "合并结果要立刻回填，勾选态实时生效"


def test_stats_line_shows_preventive_count():
    """统计行：有预防次数时追加「（预防 N 次）」，没预防过时不出现该字样。"""
    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024, "preventive": 2}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "累计清理 5 次" in line
    assert "（预防 2 次）" in line

    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "预防" not in line


def test_stats_line_shows_short_relief_count():
    """统计行：有效果偏短次数时追加「（短效 N 次）」，没短效过时不出现该字样。"""
    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024, "short_relief": 2}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "累计清理 5 次" in line
    assert "（短效 2 次）" in line

    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "短效" not in line

# ------------------------------------------------ 后台进程工作集清理菜单项（v1.11.0）


def test_menu_toggle_bg_trim_writes_current_config(monkeypatch):
    """「后台进程工作集清理」勾选只提交增量 bg_trim，并即时回填（读写当前配置）。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"bg_trim": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "后台进程工作集清理")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"bg_trim": False}], "只提交本次勾选，不带旧快照里的其它字段"
    assert guard.cfg["bg_trim"] is False, "合并结果要立刻回填，勾选态实时生效"


def test_stats_line_shows_bg_trim_count():
    """统计行：有后台工作集清理次数时追加「（后台 N 次）」，没清理过时不出现该字样。"""
    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024, "bg_trimmed": 2}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "累计清理 5 次" in line
    assert "（后台 2 次）" in line

    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "后台" not in line

# ------------------------------------ 持续压力粘滞激进 + 阶段自学习菜单项（v1.12.0）

def test_menu_toggle_low_mem_leap_writes_current_config(monkeypatch):
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"low_mem_leap": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "低内存智能两级跃迁")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"low_mem_leap": False}]
    assert guard.cfg["low_mem_leap"] is False


def test_stats_line_shows_low_mem_leap_count():
    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024, "low_mem_leap": 3}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "累计清理 5 次" in line
    assert "（跃迁 3 次）" in line

    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                if isinstance(i.text, str) and "累计清理" in i.text)
    assert "跃迁" not in line


def test_menu_toggle_sticky_writes_current_config(monkeypatch):
    """「持续高压粘滞激进」勾选只提交增量 sticky_aggressive，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"sticky_aggressive": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "持续高压粘滞激进")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"sticky_aggressive": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["sticky_aggressive"] is False

def test_menu_toggle_stage_learn_writes_current_config(monkeypatch):
    """「阶段自学习」勾选只提交增量 stage_learn，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"stage_learn": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "阶段自学习(跳过无效阶段)")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"stage_learn": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["stage_learn"] is False

def test_menu_toggle_stage_deepen_writes_current_config(monkeypatch):
    """「定向清理加深」勾选只提交增量 stage_deepen，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"stage_deepen": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "定向清理加深(不达标前再撒宽一轮)")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"stage_deepen": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["stage_deepen"] is False

def test_stats_line_shows_deepen_count():
    """统计行：有定向加深次数时追加「（加深 N 次）」，没走过时不出现该字样。"""
    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024, "deepen": 2}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                 if isinstance(i.text, str) and "累计清理" in i.text)
    assert "累计清理 5 次" in line
    assert "（加深 2 次）" in line

    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                 if isinstance(i.text, str) and "累计清理" in i.text)
    assert "加深" not in line

def test_stats_line_shows_sticky_count():
    """统计行：有粘滞激进次数时追加「（粘滞 N 次）」，没走过时不出现该字样。"""
    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024, "sticky": 2}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                 if isinstance(i.text, str) and "累计清理" in i.text)
    assert "累计清理 5 次" in line
    assert "（粘滞 2 次）" in line

    guard = _FakeGuard({"stats": {"count": 5, "freed": 1024}})
    line = next(i.text for i in _walk_items(build_menu(guard))
                 if isinstance(i.text, str) and "累计清理" in i.text)
    assert "粘滞" not in line

def test_menu_toggle_target_top_adapt_writes_current_config(monkeypatch):
    """「定向覆盖面自适应」勾选只提交增量 target_top_adapt，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"target_top_adapt": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "定向覆盖面自适应(大户数不足时+1)")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"target_top_adapt": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["target_top_adapt"] is False


def test_menu_toggle_headroom_adapt_writes_current_config(monkeypatch):
    """「清理提前量自适应」勾选只提交增量 headroom_adapt，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"headroom_adapt": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "清理提前量自适应(效果偏短时阈值提前)")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"headroom_adapt": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["headroom_adapt"] is False


def test_menu_toggle_min_avail_adapt_writes_current_config(monkeypatch):
    """「低内存下限自适应」勾选只提交增量 min_avail_adapt，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"min_avail_adapt": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "低内存下限自适应(可用内存偏低时抬高)")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"min_avail_adapt": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["min_avail_adapt"] is False


def test_menu_toggle_min_mb_adapt_writes_current_config(monkeypatch):
    """「定向大户下限自适应」勾选只提交增量 min_mb_adapt，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"min_mb_adapt": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "定向大户下限自适应(榜上够不着下限时减半)")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"min_mb_adapt": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["min_mb_adapt"] is False


def test_menu_toggle_deepen_rounds_adapt_writes_current_config(monkeypatch):
    """「加深轮数自适应」勾选只提交增量 deepen_rounds_adapt，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"deepen_rounds_adapt": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "加深轮数自适应(加深卡住时+1轮)")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"deepen_rounds_adapt": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["deepen_rounds_adapt"] is False


def test_menu_toggle_predict_window_adapt_writes_current_config(monkeypatch):
    """「预防窗口自适应」勾选只提交增量 predict_window_adapt，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"predict_window_adapt": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "预防窗口自适应(没防住时加宽窗口)")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"predict_window_adapt": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["predict_window_adapt"] is False


def test_menu_toggle_threshold_adapt_writes_current_config(monkeypatch):
    """「触发线自适应」勾选只提交增量 threshold_adapt，并即时回填。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                         lambda changes: merged.append(dict(changes)) or dict(changes))

    guard = _FakeGuard({"threshold_adapt": True})
    menu_tree = build_menu(guard)

    item = _find_item(menu_tree, "触发线自适应(短效反复且温和手段用尽时提前)")
    assert item.checked is True
    item(guard.icon)

    assert merged == [{"threshold_adapt": False}], "只提交本次勾选，不带旧快照"
    assert guard.cfg["threshold_adapt"] is False



# ------------------------------------- 自适应注册表菜单项 + 复位闩（v1.23.0）

def test_all_adapter_toggles_present_and_labelled_from_registry():
    """8 条自适应开关必须都在菜单里，文案与注册表逐字一致。"""
    labels = {i.text for i in _walk_items(build_menu(_FakeGuard()))}
    for a in adapters.ADAPTERS:
        assert a.label in labels, a.label


def test_reset_adapters_item_says_when_there_is_nothing_to_do():
    item = _find_item_by_text(build_menu(_FakeGuard()), "复位自适应闩")
    assert "全部复位" in item.text, "一条都没触发过时要让用户知道没事可做"


def test_reset_adapters_submits_latch_patch_only(monkeypatch):
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))
    guard = _FakeGuard({"level_adapt_done": True, "threshold_adapt_done": 2})
    _find_item_by_text(build_menu(guard), "复位自适应闩")(guard.icon)
    assert merged and set(merged[0]) == set(adapters.ADAPTER_LATCHES)
    assert merged[0]["level_adapt_done"] is False
    assert merged[0]["threshold_adapt_done"] == 0
    assert guard.cfg["threshold_adapt_done"] == 0, "合并结果要立刻回填"


def test_reset_adapters_keeps_user_tuned_values(monkeypatch, tmp_path):
    """复位只抹闩：用户手改的阈值 / 大户数必须原样活着。"""
    cfg_file = tmp_path / "mem_guard.json"
    cfg_file.write_text(json.dumps({"phys_threshold": 92, "target_clean_top": 7,
                                    "threshold_adapt_done": 2}), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(cfg_file))
    guard = _FakeGuard()
    guard.cfg = config.load_config()
    _find_item_by_text(build_menu(guard), "复位自适应闩")(guard.icon)
    on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert on_disk["phys_threshold"] == 92
    assert on_disk["target_clean_top"] == 7
    assert on_disk["threshold_adapt_done"] == 0


def test_reset_adapters_works_on_a_real_guard(monkeypatch, tmp_path):
    """复位在真实 Guard 上也要成立，不能只在 _FakeGuard 上灵。

    update_config 是以磁盘配置为基准合并的，所以这条必须真的写盘再载入；只改
    内存字典的话，测到的就不是用户机器上会发生的事。前面几条用 _FakeGuard，
    若两者行为分歧，以前没有任何测试会发现。
    """
    cfg_file = tmp_path / "mem_guard.json"
    cfg_file.write_text(json.dumps({
        "phys_threshold": 92, "cooldown": 900, "target_clean_top": 7,
        "clean_level": "aggressive", "min_mb_adapt": False,
        "level_adapt_done": True, "threshold_adapt_done": 2,
    }), encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", str(cfg_file))

    guard = Guard()
    guard.cfg = config.load_config()
    _find_item_by_text(build_menu(guard), "复位自适应闩")(guard.icon)

    after = guard.cfg
    assert after["level_adapt_done"] is False and after["threshold_adapt_done"] == 0
    # 手改的值与开关一个都不许动
    assert after["phys_threshold"] == 92 and after["cooldown"] == 900
    assert after["target_clean_top"] == 7 and after["clean_level"] == "aggressive"
    assert after["min_mb_adapt"] is False
    on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert on_disk["level_adapt_done"] is False, "复位要落盘，不然重启后又触发"

    # 连点两次必须幂等：第二次本来就是无事可做，不许再写一次盘
    sentinel = cfg_file.read_bytes()
    mtime_ns = cfg_file.stat().st_mtime_ns
    _find_item_by_text(build_menu(guard), "复位自适应闩")(guard.icon)
    assert cfg_file.read_bytes() == sentinel, "第二次复位不该再写盘"
    assert cfg_file.stat().st_mtime_ns == mtime_ns, "连点也不该刷新 mtime"
    assert "全部复位" in _find_item_by_text(
        build_menu(guard), "复位自适应闩").text, "复位完菜单要显示无事可做"


def test_reset_adapters_is_a_noop_when_nothing_fired(monkeypatch):
    calls = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: calls.append(dict(changes)) or dict(changes))
    _find_item_by_text(build_menu(_FakeGuard()), "复位自适应闩")(None)
    assert calls == [], "什么都没触发过就不该写盘"


def test_verify_sha256_toggle_writes_current_config(monkeypatch):
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))
    guard = _FakeGuard({"verify_update_sha256": True})
    item = _find_item(build_menu(guard), "更新包 sha256 校验")
    assert item.checked is True
    item(guard.icon)
    assert merged == [{"verify_update_sha256": False}]
    assert guard.cfg["verify_update_sha256"] is False

    guard.cfg = normalize_config({"verify_update_sha256": False})
    item = _find_item(build_menu(guard), "更新包 sha256 校验")
    assert item.checked is False
    item(guard.icon)
    assert merged[-1] == {"verify_update_sha256": True}


def test_v24_toggles_present_and_write_increments(monkeypatch):
    """v1.24.0 三个新开关都要在菜单里，且只提交自己那一键。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))
    guard = _FakeGuard()
    tree = build_menu(guard)
    for label, key in (
        ("全局热键（一键清理/概览/自动清理）", "hotkey_enabled"),
        ("全屏应用时暂停自动清理", "fs_pause"),
        ("保护前台进程（不清空工作集）", "fs_protect"),
    ):
        item = _find_item(tree, label)
        assert item.checked is True, label
        item(guard.icon)
        assert merged[-1] == {key: False}, label
        assert guard.cfg[key] is False, "合并结果要立刻回填"


def test_v24_menu_shows_effective_hotkey_bindings():
    """键位摘要要跟着配置变：关掉总开关就明说关掉了，别让人猜。"""
    texts = [str(i.text) for i in _walk_items(build_menu(_FakeGuard()))]
    assert any("Ctrl+Alt+M" in t and "立即清理" in t for t in texts), texts
    off = _FakeGuard({"hotkey_enabled": False})
    assert "全局热键：已关闭" in [str(i.text) for i in _walk_items(build_menu(off))]


# -- v1.27.0 分组收纳 / v1.29.6 初级·高级两档：菜单只改形状，一个配置键都没删 --
# 断言的是「形状」而不是「条数」：低频项必须待在指定父项里、日常项必须留在根菜单。
# 谁哪天把这些项挪回根菜单（或者挪错父项、删掉某项），这里立刻红。

SEPARATOR = "- - - -"

GROUPED = {
    "触发与阶梯": ["定时清理", "低内存触发", "启动时清理", "清理未达标自动升档",
                   "定向清理内存大户", "后台进程工作集清理", "低内存智能两级跃迁",
                   "开机/唤醒防抖保护", "内核池超阈值自动重启"],
    "自适应与进阶": [a.label for a in adapters.ADAPTERS]
                   + ["复位自适应闩", "持续高压粘滞激进", "阶段自学习(跳过无效阶段)",
                      "定向清理加深(不达标前再撒宽一轮)", "趋势预防式清理"],
    "热键与前台": ["全局热键（一键清理/概览/自动清理）", "快捷键设置",
                   "全屏应用时暂停自动清理", "保护前台进程（不清空工作集）",
                   "鼠标悬停显示说明", "外观主题（"],
    "结束进程": ["关闭进程功能", "结束进程前弹确认框", "结束进程（内存占用 Top8）"],
    "更新设置": ["立即更新到最新版", "自动更新（后台检查）", "下载后自动安装",
                 "更新包 sha256 校验"],
}

# v1.29.6 「菜单分初级和高级功能」：调参 / 诊断收进「高级功能」，根菜单只留初级。
# 这四个父项 + 导出诊断必须待在高级功能里；「结束进程」是日常动作，留在根菜单。
ADVANCED = ["触发与阶梯", "自适应与进阶", "热键与前台", "更新设置", "导出诊断"]
ADVANCED_PARENTS = ["触发与阶梯", "自适应与进阶", "热键与前台", "更新设置"]

GUIDES = {
    "高级功能": "调参才用得上：触发 / 自适应 / 热键 / 更新 / 诊断；"
              "日常清理在根菜单就够了",
    "触发与阶梯": "什么时候动手、动手按什么顺序；动手线在「清理阈值」与「清理冷却」里",
    "自适应与进阶": "自适应 = MemGuard 自己改配置（会落盘）；下面每条都能单独关掉",
    "结束进程": "六层保护：总开关 / 确认框 / 工作集下限 / 系统进程 / 自身进程 / 确认真退出；"
              "「受保护」的行不给点",
    "更新设置": "更新 = 后台查 Release + 下载；下面三项决定要不要自动装、装前验不验 sha256",
}

DAILY_AT_ROOT = ["内存概览（左键）", "立即清理", "内存占用 Top10", "内存趋势",
                 "自动清理", "清理阈值", "清理力度", "清理冷却", "清理区域",
                 "结束进程", "高级功能", "开机自启", "打开日志", "退出"]


def _root_labels(menu_tree):
    """根级可见项文案（分隔线不算项）。"""
    return [str(i.text) for i in menu_tree.items if str(i.text) != SEPARATOR]


def _parent_map(menu_tree):
    """{项文案: 父项文案或 None}；同名项只记第一次出现（父项归属看的是首次遍历）。"""
    out = {}

    def walk(items, owner):
        for item in items:
            label = str(item.text)
            if label == SEPARATOR:
                continue
            out.setdefault(label, owner)
            sub = getattr(item, "submenu", None)
            if sub:
                walk(sub, label)

    walk(menu_tree.items, None)
    return out


def _parent_of(menu_tree, label):
    """取某项的父项文案；动态文案项（如「复位自适应闩（…）」）按前缀匹配。"""
    owners = _parent_map(menu_tree)
    if label in owners:
        return owners[label]
    for text, owner in owners.items():
        if text.startswith(label):
            return owner
    raise AssertionError(f"菜单里找不到「{label}」")


def test_root_menu_is_short_after_grouping():
    """根菜单 = 初级功能：只放日常项 + 「结束进程」+「高级功能」，不超过 24 项。"""
    tree = build_menu(_FakeGuard())
    roots = _root_labels(tree)
    assert len(roots) <= 24, f"根菜单 {len(roots)} 项：{roots}"
    assert "高级功能" in roots, "调参入口丢了，高级项就没地方去了"
    for parent, members in GROUPED.items():
        leaked = [m for m in members if m in roots]
        assert not leaked, f"这些项还占着根菜单：{leaked}"
    for parent in ADVANCED_PARENTS:
        assert parent not in roots, f"「{parent}」属于高级功能，不该占着根菜单"
        assert _parent_of(tree, parent) == "高级功能", \
            f"「{parent}」应在「高级功能」里，实际在「{_parent_of(tree, parent)}」"
    assert _parent_of(tree, "结束进程") is None, "结束进程是日常动作，要留在根菜单"


def test_advanced_parent_collects_tuning_and_diagnostics():
    """「高级功能」只收调参四组 + 导出诊断：多收一项日常项就是给日常操作加一层。"""
    tree = build_menu(_FakeGuard())
    subs = [str(i.text) for i in _find_item(tree, "高级功能").submenu.items
            if str(i.text) != SEPARATOR]
    assert subs[0] == GUIDES["高级功能"], "高级功能首行是引导行，不是可点项"
    for label in ADVANCED:
        assert label in subs, f"「{label}」没在高级功能里：{subs}"
    assert _parent_of(tree, "导出诊断") == "高级功能"
    assert "导出诊断" not in _root_labels(tree)


def test_grouped_items_sit_under_their_parent():
    tree = build_menu(_FakeGuard())
    for parent, members in GROUPED.items():
        for member in members:
            assert _parent_of(tree, member) == parent,                 f"「{member}」应在「{parent}」里，实际在「{_parent_of(tree, member)}」"


def test_each_group_opens_with_its_one_line_guide():
    """父项自己划不出说明窗，所以该说的一句话放在组内第一条不可点的说明行上。"""
    tree = build_menu(_FakeGuard())
    for parent, guide in GUIDES.items():
        first = _find_item(tree, parent).submenu.items[0]
        assert str(first.text) == guide, f"「{parent}」首行文案变了：{first.text}"
        assert first.enabled is False, f"「{parent}」首行必须不可点"


def test_daily_controls_stay_at_root():
    """日常要动的项不能被收进任何父项——整合只挪低频项，不藏常用项。"""
    tree = build_menu(_FakeGuard())
    roots = _root_labels(tree)
    for label in DAILY_AT_ROOT:
        assert label in roots, f"「{label}」被收进了父项，日常操作要多点一层"
        assert _parent_of(tree, label) is None, f"「{label}」不再是根级项"


# ----------------------------------------------------------- 检查更新

def test_check_update_installs_directly_and_never_opens_a_browser(monkeypatch):
    """用户点「检查更新」就是要更新：发现新版直接下载安装，不打开 GitHub 下载页。"""
    import inspect
    assert "webbrowser" not in inspect.getsource(menu), \
        "菜单里不该再留打开浏览器的口子"

    monkeypatch.setattr(menu, "threading", _InlineThreading())
    guard = _FakeGuard()
    guard.icon = _RecordingIcon()
    monkeypatch.setattr(menu, "fetch_latest_release", lambda timeout=8, cfg=None: {
        "ok": True, "tag": "v9.9.9", "url": "https://example/release",
        "newer": True, "assets": []})
    calls = []
    monkeypatch.setattr(
        menu, "install_latest",
        lambda cfg, on_ready=None, release=None, progress=None:
        calls.append(release["tag"]) or {"ok": False, "msg": "下载失败"})

    item = _find_item(build_menu(guard), "检查更新（v" + config.__version__ + "）")
    item(guard.icon)
    assert calls == ["v9.9.9"], "检查到新版必须直接走下载安装"
    assert any("正在后台下载并安装" in n for n in guard.icon.notes)
    assert any("下载失败" in n for n in guard.icon.notes), "失败原因要回到用户眼前"


def test_check_update_already_latest_stays_quiet(monkeypatch):
    """已是最新版本时不下载、不安装，只回一句状态，并弹窗提示（防气泡被静音）。"""
    boxes = []
    monkeypatch.setattr(menu, "message_box", lambda t, m: boxes.append((t, m)))
    monkeypatch.setattr(menu, "threading", _InlineThreading())
    guard = _FakeGuard()
    guard.icon = _RecordingIcon()
    monkeypatch.setattr(menu, "fetch_latest_release", lambda timeout=8, cfg=None: {
        "ok": True, "tag": "v1.0.0", "url": "https://example/release",
        "newer": False, "assets": []})
    calls = []
    monkeypatch.setattr(menu, "install_latest",
                        lambda *a, **k: calls.append(1) or {"ok": True})
    item = _find_item(build_menu(guard), "检查更新（v" + config.__version__ + "）")
    item(guard.icon)
    assert calls == []
    assert any("已是最新版本" in n for n in guard.icon.notes)
    assert any("已是最新版本" in m for t, m in boxes), "弹窗必须给到用户眼前"


def test_check_update_failure_shows_popup(monkeypatch):
    """检查更新失败时弹窗提示具体原因。"""
    boxes = []
    monkeypatch.setattr(menu, "message_box", lambda t, m: boxes.append((t, m)))
    monkeypatch.setattr(menu, "threading", _InlineThreading())
    guard = _FakeGuard()
    guard.icon = _RecordingIcon()
    monkeypatch.setattr(menu, "fetch_latest_release", lambda timeout=8, cfg=None: {
        "ok": False, "msg": "网络超时"})
    item = _find_item(build_menu(guard), "检查更新（v" + config.__version__ + "）")
    item(guard.icon)
    assert any("网络超时" in m for t, m in boxes)


def test_check_update_wires_progress_and_resets_it_on_failure(monkeypatch):
    """v1.29.7：下载进度接到托盘那份回调上；失败后悬停提示要恢复原样。"""
    monkeypatch.setattr(menu, "threading", _InlineThreading())
    guard = _FakeGuard()
    guard.icon = _RecordingIcon()
    guard.update_progress = {"done": 1, "total": 2}
    seen = []
    guard._on_update_progress = seen.append
    monkeypatch.setattr(menu, "fetch_latest_release", lambda timeout=8, cfg=None: {
        "ok": True, "tag": "v9.9.9", "url": "https://example/release",
        "newer": True, "assets": []})

    def fake_install(cfg, on_ready=None, release=None, progress=None):
        assert progress == guard._on_update_progress, "进度必须接到托盘那份回调"
        progress({"done": 3, "total": 6})
        return {"ok": False, "msg": "下载失败"}

    monkeypatch.setattr(menu, "install_latest", fake_install)
    menu.run_check_update(guard)
    assert seen and seen[0]["done"] == 3
    assert guard.update_progress is None, "失败后不能把「正在下载」永远挂在悬停提示上"


def test_update_menu_shows_which_proxy_updates_use():
    """代理写在配置里，菜单只负责显示口径：写死就显示它，留空就说自动探测。"""
    tree = build_menu(_FakeGuard({"update_proxy": "http://127.0.0.1:7897"}))
    assert "http://127.0.0.1:7897" in str(
        _find_item_by_text(tree, "更新代理：").text)

    auto = build_menu(_FakeGuard())
    assert "自动探测" in str(_find_item_by_text(auto, "更新代理：").text)


# ------------------------------------------------ 极简模式与高级模式切换（v1.29.11）

def test_simple_mode_config_defaults_to_false():
    """simple_mode 默认必须为 False，保证兼容性与现有高级模式体验。"""
    assert config.DEFAULT_CONFIG["simple_mode"] is False
    assert normalize_config({})["simple_mode"] is False
    assert normalize_config({"simple_mode": True})["simple_mode"] is True
    assert normalize_config({"simple_mode": "yes"})["simple_mode"] is True


def test_simple_mode_menu_items_and_structure():
    """极简模式下根菜单仅保留 6 个核心项，隐藏所有高阶调参和子菜单。"""
    guard = _FakeGuard({"simple_mode": True})
    tree = build_menu(guard)
    roots = _root_labels(tree)
    assert len(roots) == 6, f"极简模式应只有 6 项，实际 {len(roots)} 项: {roots}"

    # 包含的 6 项
    assert any("物理内存" in r and "提交内存" in r for r in roots)
    assert "立即清理" in roots
    assert "内存概览（左键）" in roots
    assert "自动清理" in roots
    assert "模式：极简 (点击切换高级)" in roots
    assert "退出" in roots

    # 不包含高级调参、子菜单和无关项
    assert "高级功能" not in roots
    assert "清理阈值" not in roots
    assert "清理力度" not in roots
    assert "清理冷却" not in roots
    assert "清理区域" not in roots
    assert "结束进程" not in roots
    assert "内存占用 Top10" not in roots
    assert "内存趋势" not in roots
    assert "开机自启" not in roots
    assert "打开日志" not in roots
    assert not any("优化建议" in r for r in roots)


def test_toggle_simple_mode_from_simple_to_advanced(monkeypatch):
    """极简模式下点击切换，配置写入 simple_mode=False 并即时重建高级菜单。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))

    class _MockIcon:
        def __init__(self):
            self.menu = None

    guard = _FakeGuard({"simple_mode": True})
    icon = _MockIcon()
    guard.icon = icon

    tree = build_menu(guard)
    icon.menu = tree
    item = _find_item(tree, "模式：极简 (点击切换高级)")
    item(icon)

    assert merged == [{"simple_mode": False}]
    assert guard.cfg["simple_mode"] is False
    # icon.menu 已被替换为高级菜单
    assert icon.menu is not None
    new_roots = _root_labels(icon.menu)
    assert "高级功能" in new_roots
    assert "模式：高级 (点击切换极简)" in new_roots


def test_toggle_simple_mode_from_advanced_to_simple(monkeypatch):
    """高级模式下点击切换，配置写入 simple_mode=True 并即时重建极简菜单。"""
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))

    class _MockIcon:
        def __init__(self):
            self.menu = None

    guard = _FakeGuard({"simple_mode": False})
    icon = _MockIcon()
    guard.icon = icon

    tree = build_menu(guard)
    icon.menu = tree
    item = _find_item(tree, "模式：高级 (点击切换极简)")
    item(icon)

    assert merged == [{"simple_mode": True}]
    assert guard.cfg["simple_mode"] is True
    # icon.menu 已被替换为极简菜单
    assert icon.menu is not None
    new_roots = _root_labels(icon.menu)
    assert len(new_roots) == 6
    assert "模式：极简 (点击切换高级)" in new_roots


def test_simple_mode_actions(monkeypatch):
    """极简模式下立即清理、内存概览、自动清理、退出等基础动作正常运转。"""
    cleaned = []
    monkeypatch.setattr(menu, "do_clean", lambda reason, growth_rows=None: cleaned.append(reason) or {
        "ok": True, "freed": 1024, "level": "conservative", "detail": "-",
        "before": {"avail_phys": 1024, "commit_pct": 50}, "after": {"avail_phys": 2048, "commit_pct": 45}
    })
    monkeypatch.setattr(menu, "top_processes_list", lambda n=15: [])

    overview_opened = []
    guard = _FakeGuard({"simple_mode": True, "auto_clean": True})
    guard.open_overview = lambda: overview_opened.append(True)

    class _ActionIcon:
        def __init__(self):
            self.stopped = False
            self.notifications = []
        def notify(self, body, title=None):
            self.notifications.append((title, body))
        def stop(self):
            self.stopped = True

    icon = _ActionIcon()
    guard.icon = icon
    tree = build_menu(guard)

    # 1. 立即清理
    _find_item(tree, "立即清理")(icon)
    assert cleaned == ["手动"]
    assert len(icon.notifications) == 1

    # 2. 内存概览
    _find_item(tree, "内存概览（左键）")(icon)
    assert overview_opened == [True]

    # 3. 自动清理切换
    merged = []
    monkeypatch.setattr(menu, "update_config",
                        lambda changes: merged.append(dict(changes)) or dict(changes))
    _find_item(tree, "自动清理")(icon)
    assert merged == [{"auto_clean": False}]
    assert guard.cfg["auto_clean"] is False

    # 4. 退出
    _find_item(tree, "退出")(icon)
    assert guard.stop.is_set()
    assert icon.stopped is True


def test_guard_refresh_menu_updates_icon_menu():
    """Guard.refresh_menu() 能够根据当前 guard 状态刷新 icon.menu。"""
    class _MockIcon:
        def __init__(self):
            self.menu = None

    guard = Guard()
    guard.icon = _MockIcon()
    assert guard.icon.menu is None
    guard.refresh_menu()
    assert guard.icon.menu is not None
    assert isinstance(guard.icon.menu, pystray.Menu)
