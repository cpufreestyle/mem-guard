# -*- coding: utf-8 -*-
"""
清理编排与统计：do_clean 编排各清理动作并汇总结果；另含 Top 进程统计。

依赖：
    - config：档位、配置读取、日志、格式化
    - winapi：内存读取、管理员判断
    - privileges：特权启用与用后恢复
    - actions：单个清理动作
"""
from __future__ import annotations

import gc
import os
import time

import psutil

from . import foreground as fg
from .actions import (
    clear_system_file_cache,
    empty_background_working_sets,
    empty_process_working_sets,
    empty_selected_working_sets,
    flush_modified_list,
    purge_low_priority_standby,
    purge_standby_list,
    purge_working_sets,
    terminate_process_with_reason,
)
from .config import (CLEAN_BLACKLIST_STEMS, CLEAN_LEVELS, _CONFIG_LOCK, _norm_proc_name, gb,
                     load_config, log, name_in_blacklist, PROCESS_KILL_PROTECT_STEMS,
                     PROCESS_KILL_CORE_STEMS, PROCESS_KILL_VMHOST_STEMS, save_config)
from .privileges import clean_privileges
from .winapi import (get_mem, is_admin, process_working_sets, trim_own_working_set,
                     visible_window_pids)

# 快路径句柄被拒的进程数超过该上限就不再用 psutil 补齐（见 top_processes_list）
_FILL_MAX = 24

# 趋势预防式清理（v1.8.0）：按历史采样拟合斜率，预判多久后触及阈值
_PREDICT_MIN_SAMPLES = 6      # 至少这么多个采样点才谈「趋势」，刚启动的噪声不作数
_PREDICT_MIN_SPAN = 60.0      # 采样至少要覆盖这么长时间(秒)，否则一分钟的抖动也叫趋势
_PREDICT_MAX_SAMPLES = 60     # 最多回看这么多个点（默认 10s 间隔约等于 10 分钟）
_PREDICT_MIN_SLOPE = 0.02     # 最小有效斜率(%/秒，即 1.2%/分钟)：低于它视为平稳

# 泄漏进程增长感知（v1.11.0）：按历史采样拟合每个进程的 RSS 上升斜率
_LEAK_MIN_SAMPLES = 5        # 至少这么多采样点才拟合，避免进程刚启动的毛刺
_LEAK_MIN_SPAN = 300.0       # 采样至少要覆盖这么长时间(秒)，五分钟内的抖动不算泄漏
_LEAK_MIN_SLOPE = 128 * 1024  # 每秒至少涨这么多字节(≈7.5MB/分钟)才算异常
_LEAK_MIN_GROWTH = 64 * 1024 ** 2  # 且净增长至少这么多(64MB)：排除高位平台期的正常占用
_LEAK_MAX_ROWS = 5           # 最多报这么多个，别把通知/建议列表刷满
GROWTH_MAX_SAMPLES = 40      # Guard.proc_history 采样上限（默认 10s 间隔≈6.5 分钟），tray 共用

# 定向加深（v1.13.0）：定向清理确实释放到了东西、但压力没完全按住时，把同一张网撒宽
# 一轮再清一次——大户数翻倍、大户下限减半，且只挑上一轮还没碰过的进程。仍不达标才
# 轮到后台级与升档全清：能用小幅加深按住，就不必把每个进程的工作集都清空。
# v1.14.0 起可多轮：stage_deepen_rounds 给轮数上限（默认 1 轮，即 v1.13.0 行为），
# 每轮在上一轮的基础上再翻一倍候选、再减一版下限，仍只挑还没碰过的进程。加深是
# 度量式的补刀，不是加码竞赛：真按住或没清动就停，绝不为撒宽而撒宽。
_DEEPEN_TOP_FACTOR = 2      # 加深轮的候选数倍率（在 target_clean_top 之上翻倍）
_DEEPEN_MIN_MB_DIV = 2      # 加深轮的大户下限除数（下限越宽，纳入的中等进程越多）
_DEEPEN_MIN_MB_FLOOR = 1024 ** 2   # 加深后的大户下限(字节)：别为加深清到几百 KB 的进程
_DEEPEN_MAX_ROUNDS = 3      # 加深轮数上限：normalize 把 stage_deepen_rounds clamp 到这里

# 降压余量（v1.14.0）：判定「仍受压」时先把两条百分比阈值让出 target_headroom_pct
# 那么多，清到留有余量才算按住——贴着 85% 线办事，前台一波小高峰就又把 Guard 叫起来，
# 反而更打扰。min_avail_mb 是绝对量，让不出「百分之几」，原样不动。
_HEADROOM_MAX = 20          # 降压余量上限(百分点)：余量再大等于永久激进化，别给

# 清理提前量自调优（v1.16.0）：贴线清理救火不如提前——效果连续偏短说明阈值贴常态
# 占用太近，每回都是顶到线才被叫起来。把余量按这一步加上几个百分点，清理发生在压力
# 顶上来之前；整个生命周期最多加一次，由 tray 落 headroom_adapt_done 闩。
_HEADROOM_STEP = 5           # 提前量自调优每次加的点数：刚好越过「小幅抖动」的量级

# 低内存下限自调优（v1.17.0）：绝对下限是唯一没有「提前」维度的触发输入——压力由它
# 触发时，仍然是顶到 min_avail_mb 这条线才被叫起来。连番短效说明这条线本身偏低，
# 把它抬高这一步 MB：清理发生得更早更温和，而不是等可用内存见底才救火。整个生命周期
# 最多抬高一次，由 tray 落 min_avail_adapt_done 闩；抬升不许越过总物理内存的四分之一，
# 否则变成「永远在清」，那种机器该由用户自己定夺。
_MINAVAIL_STEP = 256         # 低内存下限自调优每次抬高的 MB 数：够越过「小幅抖动」的量级
_MINAVAIL_MAX = 8192         # 低内存下限上限(MB)：再高就与机器实际容量脱节了

# 定向覆盖面自调优（v1.15.0）：大户榜长期钉在同几个进程时，说明单次大户数偏小——
# 每轮都在清同一批，旁边新长出来的中等进程一直轮不到。集中度 = 长期在榜名字占据的
# 位次数 / 实际总位次数（按各采样真实取到的名字数求和，别拿 top*份数 凑数）。
_FOCUS_MIN_SAMPLES = 5      # 至少这么多份采样才谈「长期在榜」，刚启动的噪声不作数
_FOCUS_MIN_SPAN = 300.0     # 采样至少要覆盖这么长时间(秒)，五分钟内的抖动不算长期
_CRITICAL_LOW_MEM_MB = 1536  # 低内存智能两级跃迁默认危机红线 (1.5GB)，小内存机型按总内存 1/4 收窄
_FOCUS_RATIO = 0.8          # 集中度达到这么多就认为覆盖面偏窄，该把单次大户数 +1

# 定向大户下限自调优（v1.19.0）：榜上有人却够不着下限——target_clean_min_mb 定得偏高时，
# 长期在榜进程的 rss 怎么也过不了这条线，每轮定向清理都挑不中它们，只剩后台撒宽在兜底。
# 把大户下限除以这一档，清理重新够得着；整个生命周期最多降一次，由 tray 落
# min_mb_adapt_done 闩。下限不许跌破兜底值：再低就跟普通进程没差别，定向就没意义了。
_MINMB_DIV = 2              # 大户下限自调优每次的除数：下限偏高多半是翻倍量级，减半就够回落
_MINMB_FLOOR_MB = 128       # 大户下限兜底(MB)：与 config 对 target_clean_min_mb 的钳制下限一致

# 预防窗口自调优（v1.21.0）：预防式清理是「还没触阈就按斜率提前清」，它的价值全押在
# 「提前得够早」上。若预防式清理之后压力仍很快复发（距上次清理不足
# effect_min_relief_sec，见 tray._note_relief 的 eta 判定），说明这条上升曲线比
# predict_window_min 预判的更陡——把预测窗口放宽这一步分钟，预防式清理就能在更早的
# 斜率上报警、提前动手。整个生命周期最多放宽到 _PREDICT_WINDOW_MAX，由 tray 落
# predict_window_adapt_done 闩。
_PREDICT_WINDOW_STEP = 5    # 预防窗口自调优每次放宽的分钟数：刚好越过「差一点没防住」的量级
_PREDICT_WINDOW_MAX = 30    # 预防窗口上限(分钟)：config 对 predict_window_min 的钳制上限是 60，取一半更稳

# 触发阈值自适应（v1.22.0）：两条触发线（phys/commit_threshold）本身从不自适应——
# 线内的温和阶梯（提前量/加深/覆盖面/大户下限/低内存下限/预测窗口）挨个试过，
# 清理仍顶到线才被叫起、清完没多久又超，说明线本身画得偏高。把两条线各降这一档
# 百分点，清理发生在压力顶上来之前；整个生命周期最多降 _THRESHOLD_MAX_DROPS 次，
# 由 tray 落 threshold_adapt_done 闩。各自兜底下限不许跌破：再低就变成
# 「永远在清」，那类机器交给用户自己定夺。
_THRESHOLD_STEP = 5          # 触发阈值自调优每次下调的百分点：与提前量步长同档，改动可感知但不突兀
_THRESHOLD_MAX_DROPS = 2     # 整个生命周期最多下调几次：两次还压不住就该上激进档或用户介入
_THRESHOLD_PHYS_FLOOR = 60   # 物理阈值兜底下限(%)：低于它就成常态清理，失去「阈值」意义
_THRESHOLD_COMMIT_FLOOR = 65 # 提交阈值兜底下限(%)：同上，提交线本就比物理线宽松一档


def _status(rc: int) -> str:
    """把 NTSTATUS 渲染为可读文案。"""
    return "成功" if rc == 0 else f"失败(0x{rc & 0xffffffff:X})"


# 清理后等系统把回收的页计入可用物理内存：最多等一个窗口；连续 _RECLAIM_SETTLE 秒
# 没有回升就提前收尾——那说明这次清理没释放出可用内存，再等也不会变（旧实现会
# 把整个窗口等满，手动清理时能明显感觉到托盘卡住）。
_RECLAIM_WINDOW = 1.5
_RECLAIM_SAMPLE = 0.15
_RECLAIM_SETTLE = 0.45


def _wait_avail_rise(before: dict) -> dict:
    """轮询等待可用物理内存回升，返回最后一次采样。

    一回升就返回（和"干等"相比反馈最快）；迟迟不回升则最多多等 _RECLAIM_SETTLE 秒，
    不会把整个窗口等满。
    """
    deadline = time.time() + _RECLAIM_WINDOW
    flat_since = time.time()
    after = get_mem()
    while time.time() < deadline:
        if after["avail_phys"] > before["avail_phys"]:
            return after
        if time.time() - flat_since >= _RECLAIM_SETTLE:
            break
        time.sleep(_RECLAIM_SAMPLE)
        after = get_mem()
    return after


def _gain(after: dict) -> tuple:
    """结算一个阶梯阶段的收益：等一次回补，返回 (最新采样, 本级释放字节数)。

    传进来的 after 必须是**动手之前**那次采样——基线取在动手之后就等于拿最终采样
    减它自己，本级收益恒为 0（升档一级曾长期如此）。四个阶段共用这一处口径，
    「哪一级真的清出了东西」才可比；返回的最新采样供下一级与升档判断继续用。
    """
    new = _wait_avail_rise(after)
    return new, max(new["avail_phys"] - after["avail_phys"], 0)


def _bump_stats(freed: int, escalated: bool = False, targeted: bool = False,
                preventive: bool = False, short_relief: bool = False,
                bg_trimmed: bool = False, sticky: bool = False,
                deepen_rounds: int = 0, low_mem: bool = False,
                deepen_capped: bool = False,
                predictive_missed: bool = False,
                fg_protected: bool = False,
                process_killed: bool = False,
                low_mem_leap: bool = False) -> dict:
    """累计清理次数与释放量并落盘（对标 Mem Reduct 的统计），返回写入口径。

    在 _CONFIG_LOCK 内重新读盘再改：do_clean 开头读的那份配置可能已被菜单勾选
    或用户手改覆盖掉，直接写回会把别人的改动一起回滚。

    escalated=True 时同步累计「自动升档次数」，用于统计行展示保守清理不达
    标后补激进清理的触发频次（normalize_config 只持久化非 0 值）。
    targeted=True 时同步累计「定向清理次数」，用于统计行展示保守清理后
    精确清大户的触发频次。
    preventive=True 时同步累计「趋势预防式清理次数」：v1.8.0 起按上升斜率
    提前清理的触发频次（normalize_config 只持久化非 0 值）。
    short_relief=True 时同步累计「清理效果偏短次数」：v1.9.0 起距上次自动清理
    不足 effect_min_relief_sec 说明上次清理没 hold 住、压力很快复发（口径同上）。
    bg_trimmed=True 时同步累计「后台进程工作集清理次数」：v1.11.0 起清空后台
    进程工作集的触发频次，供统计行与通知展示（normalize_config 只持久化非 0 值）。
    sticky=True 时同步累计「粘滞激进次数」：v1.12.0 起持续高压时按激进执行的
    触发频次，供统计行与通知展示（normalize_config 同样只持久化非 0 值）。
    deepen_rounds=N 时同步累计 N 次「定向加深」：v1.13.0 起定向清理释放到了东西但
    压力没完全按住、把挑选网撒宽再清的触发频次；v1.14.0 起加深可多轮，按实际跑过
    的轮数累加（一次加深 2 轮就 +2），口径同上。
    low_mem=True 时同步累计「低内存下限触发次数」：v1.17.0 起可用物理内存低于
    min_avail_mb 这一绝对下限而触发清理的频次，作为抬高该下限的证据（口径同上）。
    deepen_capped=True 时同步累计「加深被轮数上限卡住次数」：v1.20.0 起加深把
    stage_deepen_rounds 跑满、最后一轮仍在释放、加深级收尾时压力仍没按住，说明
    温和阶梯被轮数卡住，作为抬高轮数上限的证据（口径同上）。
    predictive_missed=True 时同步累计「预防式清理没防住次数」：v1.21.0 起预防式清理
    后压力仍很快复发（距上次清理比当时预测的触阈时间还短，见 tray._note_relief），
    作为放宽预测窗口的证据（口径同上）。
    fg_protected=True 时同步累计「前台进程被保护次数」：v1.24.0 起激进档（含升档 /
    粘滞）按 fs_protect 跳过前台进程工作集的清理频次（口径同上）。
    process_killed=True 时同步累计「结束进程次数」：v1.25.0 起手动结束进程的
    触发频次，独立于 count/freed（杀进程不写内存清理账本），口径同上（非 0 才落键）。
    """

    with _CONFIG_LOCK:
        cfg = load_config()
        st = cfg.get("stats") or {}
        st["count"] = int(st.get("count", 0)) + 1
        st["freed"] = int(st.get("freed", 0)) + max(freed, 0)
        if escalated:
            st["escalated"] = int(st.get("escalated", 0)) + 1
        if targeted:
            st["targeted"] = int(st.get("targeted", 0)) + 1
        if preventive:
            st["preventive"] = int(st.get("preventive", 0)) + 1
        if short_relief:
            st["short_relief"] = int(st.get("short_relief", 0)) + 1
        if bg_trimmed:
            st["bg_trimmed"] = int(st.get("bg_trimmed", 0)) + 1
        if sticky:
            st["sticky"] = int(st.get("sticky", 0)) + 1
        if low_mem:
            st["low_mem"] = int(st.get("low_mem", 0)) + 1
        if deepen_rounds:
            st["deepen"] = int(st.get("deepen", 0)) + int(deepen_rounds)
        if deepen_capped:
            st["deepen_capped"] = int(st.get("deepen_capped", 0)) + 1
        if predictive_missed:
            st["preventive_missed"] = int(st.get("preventive_missed", 0)) + 1
        if fg_protected:
            st[fg.FG_STAT_KEY] = int(st.get(fg.FG_STAT_KEY, 0)) + 1
        if process_killed:
            st["process_killed"] = int(st.get("process_killed", 0)) + 1
        if low_mem_leap:
            st["low_mem_leap"] = int(st.get("low_mem_leap", 0)) + 1
        cfg["stats"] = st
        save_config(cfg)
        return dict(st)


def _run_clean_actions(aggressive: bool, areas: dict, blacklist, protect_pids=()) -> tuple:
    """在「用完即关」的特权窗口内执行全部清理动作。

    返回 (detail, core, failed_privs)：detail 是人看的明细文案，core 是参与整体
    成败判断的核心 NT 操作返回码（0=成功），failed_privs 是启用失败的特权名。
    只编排动作，不做成败判定与统计（见 do_clean）。
    """
    with clean_privileges() as failed_privs:
        detail = [f"档位:{'激进' if aggressive else '保守'}"]
        if failed_privs:
            detail.append("特权启用失败:" + ",".join(failed_privs))

        core = []  # 参与整体成败判断的核心 NT 操作返回码

        if aggressive:
            if areas.get("working_sets", True):
                r_ws = purge_working_sets()
                core.append(r_ws)
                detail.append(f"清空工作集:{_status(r_ws)}")
            else:
                detail.append("清空工作集:已关闭")

        if areas.get("modified", True):
            r_fm = flush_modified_list()
            core.append(r_fm)
            detail.append(f"刷写修改页:{_status(r_fm)}")
        else:
            detail.append("刷写修改页:已关闭")

        if areas.get("standby", True):
            r_sb = purge_standby_list()
            core.append(r_sb)
            detail.append(f"清理Standby:{_status(r_sb)}")
        else:
            detail.append("清理Standby:已关闭")

        # 低优先级 standby：影响面更小的一步（部分系统不支持该命令，会如实展示失败码）
        if areas.get("low_priority_standby", True):
            r_lp = purge_low_priority_standby()
            detail.append(f"清理低优先级Standby:{_status(r_lp)}")

        protect = tuple(int(p) for p in (protect_pids or ()) if p)
        if aggressive:
            n, skipped = empty_process_working_sets(blacklist, protect)
            detail.append(f"进程工作集:{n} 个"
                          + (f"（白名单跳过 {skipped}）" if skipped else "")
                          + (f"（前台保护 {len(protect)}）" if protect else ""))
        else:
            detail.append("进程工作集:已跳过(保守档)")

        if areas.get("file_cache", True):
            fc = clear_system_file_cache()
            detail.append(f"文件缓存:{'成功' if fc else '失败'}")
        else:
            detail.append("文件缓存:已关闭")

        return detail, core, failed_privs


def _headroom_pct(cfg: dict) -> int:
    """降压余量(百分点)：判定「仍受压」时两条百分比阈值先让出这么多（v1.14.0）。

    读 target_headroom_pct（clamp 0.._HEADROOM_MAX），脏值/缺省一律视为 0=关。
    只让百分比阈值：min_avail_mb 是绝对量，让不出「百分之几」，原样不动。
    """
    try:
        hr = int(cfg.get("target_headroom_pct") or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(hr, _HEADROOM_MAX))


def _effective_threshold(cfg: dict, key: str):
    """套上降压余量后的百分点阈值：threshold - target_headroom_pct。

    阈值缺失(None)或减不动(非数字)时原样返回，让调用方照旧跳过对应判断；余量为 0
    时与阈值相同，行为与旧版完全一致。_still_pressured 与 predictive_due 共用这
    一个口径：两处的「触线」标准必须一致，否则会出现「预防说还早、清理说已经晚
    了」的自相矛盾。
    """
    threshold = cfg.get(key)
    if threshold is None:
        return None
    try:
        return threshold - _headroom_pct(cfg)
    except TypeError:
        return threshold


def _deepen_rounds(cfg: dict) -> int:
    """定向加深轮数上限：stage_deepen_rounds，clamp 1.._DEEPEN_MAX_ROUNDS（v1.14.0）。

    默认 1 即 v1.13.0 的单轮加深；脏值/缺省取 1。这里只是天花板：真正跑几轮还看
    每轮实战——没有还没碰过的候选、这一轮没清动、或已经按住，都会提前收尾。
    """
    try:
        rounds = int(cfg.get("stage_deepen_rounds") or 1)
    except (TypeError, ValueError):
        return 1
    return max(1, min(rounds, _DEEPEN_MAX_ROUNDS))


def _deepen_diminish_pct(cfg: dict) -> int:
    """加深「收益衰减」判据：单轮释放不足上轮的这么多百分比就收尾（v1.15.0）。

    读 stage_deepen_diminish_pct（clamp 0..100）；0=关，此时仍只受 v1.14.0 的三条
    收尾条件约束（已按住 / 没有还没碰过的候选 / 这一轮没清动）。加深是度量式补刀：
    网撒到收益衰减区就停，别为了「再宽一点」多清一批无关紧要的中等进程。
    """
    try:
        pct = int(cfg.get("stage_deepen_diminish_pct") or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(pct, 100))


def _still_pressured(m: dict, cfg: dict) -> bool:
    """清理后是否仍超阈值：物理或提交使用率任一仍越线、或可用物理仍低于
    「低内存触发」下限（min_avail_mb，0=关闭），就算没清到位。

    v1.14.0 起两条百分比线都先让出降压余量（_effective_threshold）：清到留有余量
    才算按住；min_avail_mb 是绝对量，不参与让余量。

    用 .get 老老实实取值——部分采样桩/回退路径不含 phys_pct，缺项视为未越线，
    别在这里 KeyError。阈值缺失同样跳过对应判断（配置总是 normalize 过的，多为兜底）。
    """
    pt = _effective_threshold(cfg, "phys_threshold")
    ct = _effective_threshold(cfg, "commit_threshold")
    phys = m.get("phys_pct")
    commit = m.get("commit_pct")
    if pt is not None and phys is not None and phys >= pt:
        return True
    if ct is not None and commit is not None and commit >= ct:
        return True
    floor = cfg.get("min_avail_mb") or 0
    avail = m.get("avail_phys")
    if floor and avail is not None and avail < floor * 1024 * 1024:
        return True
    return False


def _target_clean_candidates(rows, cfg, extra_rows=None, widen=False, round_=1) -> list:
    """从 Top 进程采样里挑出「工作集大户」：≥ target_clean_min_mb，取前 target_clean_top 个。

    rows 是 top_processes_list 的返回 [(name, rss_bytes, pid), ...]（已按工作集降序）；
    extra_rows 是 leak_candidates() 的返回：疑似泄漏的进程排在最前且不受 min_mb
    下限约束（泄漏初期可能还没到「大户」级别，但那正是最该掐的时候），仍受 top
    截断并按 PID 去重。开关关闭或 top ≤0 时返回 []；min_mb ≤0 时只返回 extras。
    widen=True（v1.13.0 定向加深，v1.14.0 起可多轮）：round_ 是第几轮加深（从 1 起），
    候选数按 _DEEPEN_TOP_FACTOR**round_ 翻倍、大户下限按 _DEEPEN_MIN_MB_DIV**round_
    逐轮减半（仍不低于 _DEEPEN_MIN_MB_FLOOR）。上一轮已经证明「清大户有效」但压力没
    完全按住时，把网撒向还没碰过的中等进程，而不是直接升级成全清；下限 <=0 时不是
    「全都算大户」，只翻倍 extras 的截断，不回退成扫整个进程表。
    纯函数，便于单测。
    """
    if not cfg.get("target_clean", True):
        return []
    min_bytes = int(cfg.get("target_clean_min_mb") or 0) * 1024 * 1024
    top = int(cfg.get("target_clean_top") or 0)
    if widen:
        rounds = max(1, int(round_ or 1))
        if min_bytes > 0:
            min_bytes = max(min_bytes // _DEEPEN_MIN_MB_DIV ** rounds,
                            _DEEPEN_MIN_MB_FLOOR)
        top *= _DEEPEN_TOP_FACTOR ** rounds
    if top <= 0:
        return []
    out = []
    seen = set()
    for row in extra_rows or []:
        try:
            name, rss, pid = row
        except (TypeError, ValueError):
            continue
        if pid in seen:
            continue
        seen.add(pid)
        out.append((name, rss, pid))
        if len(out) >= top:
            return out
    if min_bytes <= 0:
        return out
    for row in rows or []:
        if len(out) >= top:
            break
        try:
            name, rss, pid = row
        except (TypeError, ValueError):
            continue
        if int(rss) >= min_bytes and pid not in seen:
            seen.add(pid)
            out.append((name, rss, pid))
    return out


def _run_target_clean(cands, blacklist) -> tuple:
    """在特权窗口内只清空候选大户的工作集，返回 (已清理数, 跳过数)。"""
    with clean_privileges():
        return empty_selected_working_sets([pid for _, _, pid in cands], blacklist)


def _run_bg_trim(exclude_pids, blacklist) -> tuple:
    """在特权窗口内清空后台进程工作集，返回 (已清理数, 跳过数)。"""
    with clean_privileges():
        return empty_background_working_sets(exclude_pids, blacklist)


def _slope_per_sec(samples, idx: int) -> float:
    """最小二乘拟合 samples 第 idx 列随时钟(第 0 列，epoch 秒)的斜率，单位/秒。

    采样点至少 2 个、且时间戳不能全相同（sxx<=0 时无斜率可言）。"""
    n = len(samples)
    if n < 2:
        return 0.0
    t0 = samples[0][0]
    xs = [row[0] - t0 for row in samples]
    ys = [float(row[idx]) for row in samples]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return 0.0
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / sxx


def predictive_due(history, cfg: dict):
    """趋势预防判定：预计窗口内触及阈值就返回触阈倒计时，否则 None（纯函数）。

    history 是 (t, phys_pct, commit_pct) 采样列表（新在后，即 Guard.history）；
    cfg 读 predict_clean / predict_window_min / 两个阈值（v1.14.0 起先套降压余量
    _effective_threshold，与 _still_pressured 同一口径）。采样不足、跨度太短、
    读数为平稳(斜率低于 _PREDICT_MIN_SLOPE)、已越线(那是超阈值清理的活)、
    或预计触阈时间超出窗口，一律 None——任何一条不满足都不该提前打扰。
    返回 {"eta": 秒, "slope_pm": %/分钟, "metric": "物理"|"提交"}，eta 取两者较小。
    """
    if not cfg.get("predict_clean", True):
        return None
    samples = list(history or [])[-_PREDICT_MAX_SAMPLES:]
    if len(samples) < _PREDICT_MIN_SAMPLES:
        return None
    if samples[-1][0] - samples[0][0] < _PREDICT_MIN_SPAN:
        return None
    try:
        window = float(int(cfg.get("predict_window_min", 5) or 0)) * 60.0
    except (TypeError, ValueError):
        return None
    if window <= 0:
        return None
    best = None
    for idx, key, metric in ((1, "phys_threshold", "物理"),
                             (2, "commit_threshold", "提交")):
        threshold = _effective_threshold(cfg, key)
        if threshold is None:
            continue
        slope = _slope_per_sec(samples, idx)
        if slope < _PREDICT_MIN_SLOPE:
            continue    # 涨得太慢：交给预警气泡和超阈值清理，别提前动
        now_pct = float(samples[-1][idx])
        if now_pct >= threshold:
            continue    # 已经越线：预防不抢超阈值触发源的活
        eta = (threshold - now_pct) / slope
        if eta <= window and (best is None or eta < best["eta"]):
            best = {"eta": eta, "slope_pm": slope * 60.0, "metric": metric}
    return best


def _pid_series(history) -> dict:
    """把 Guard.proc_history 的采样摊平成 {pid: (name, [(t, rss_bytes), ...])}。

    只有每个采样点都出现的进程才进入结果——中途启动或退出的进程不是趋势，是噪声。
    单条采样脏了(结构不符)只跳过那一层，别让一次读写异常掀翻整个识别。
    """
    total = len(history or [])
    series = {}
    for sample in history or []:
        try:
            t, snap = sample
        except (TypeError, ValueError):
            continue
        for pid, item in (snap or {}).items():
            try:
                name, rss = item
                pid = int(pid)
            except (TypeError, ValueError):
                continue
            series.setdefault(pid, []).append((float(t), name, int(rss)))
    out = {}
    for pid, pts in series.items():
        if len(pts) != total:
            continue    # 中途启动或退出：不是趋势，是噪声
        out[pid] = (pts[0][1], [(p[0], p[2]) for p in pts])
    return out


def growth_slopes(history) -> list:
    """对全程在场的进程拟合 RSS 上升斜率，按斜率降序返回
    [(pid, name, rss_bytes, slope_bytes_per_sec, net_growth_bytes), ...]。

    history 是 (t, {pid: (name, rss_bytes)}) 采样列表（新在后，即 Guard.proc_history）。
    沿用 /_slope_per_sec/ 的最小二乘；样本数、时间跨度不足或斜率 ≤0 的进程一律
    剔除。纯函数，便于单测。
    """
    samples = list(history or [])
    if len(samples) < _LEAK_MIN_SAMPLES:
        return []
    if samples[-1][0] - samples[0][0] < _LEAK_MIN_SPAN:
        return []
    rows = []
    for pid, (name, pts) in _pid_series(samples).items():
        slope = _slope_per_sec(pts, 1)
        if slope <= 0:
            continue
        rows.append((pid, name, pts[-1][1], slope, pts[-1][1] - pts[0][1]))
    rows.sort(key=lambda r: r[3], reverse=True)
    return rows


def leak_candidates(history) -> list:
    """泄漏进程识别：斜率与净增长双双越线才算疑似泄漏，返回 [(name, rss, pid), ...]。

    单看斜率会把「本来就大、只是偶发分配」误判，单看增量会把良性冷启动误判，
    两个条件都要满足（详见 _LEAK_MIN_SLOPE / _LEAK_MIN_GROWTH）。结果按斜率
    降序、最多 _LEAK_MAX_ROWS 条，供定向清理优先下刀与 advisor 提醒使用。
    纯函数，便于单测。
    """
    out = []
    for pid, name, rss, slope, growth in growth_slopes(history):
        if slope < _LEAK_MIN_SLOPE or growth < _LEAK_MIN_GROWTH:
            continue
        out.append((name, rss, pid))
        if len(out) >= _LEAK_MAX_ROWS:
            break
    return out


def _long_term_names(samples, top):
    """从采样列表里统计「长期在榜」的名字与它占据的位次数（v1.19.0 抽出）。

    samples 是 [(t, {pid: (name, rss_bytes)}), ...]，top 是单次大户数
    （target_clean_top）。逐采样按 rss 降序取前 top 个名字并归一化
    （_norm_proc_name），出现于过半可用采样的名字算「长期在榜」。返回
    (name -> 在榜次数字典, 实际总位次数)：位次数按各份采样真实取到的名字数求和，
    别拿 top*份数 凑数。采样不够干净 / 一个位次都没有时返回 ({}, 0)——调用方据此
    判「证据不足」。纯函数，便于单测。
    """
    seen_times = {}
    slots = 0
    usable = 0
    for sample in samples:
        try:
            _, snap = sample
        except (TypeError, ValueError, IndexError):
            continue
        rows = []
        for _, item in (snap or {}).items():
            try:
                name, rss = item
                rows.append((_norm_proc_name(name), int(rss)))
            except (TypeError, ValueError):
                continue
        if not rows:
            continue
        usable += 1
        rows.sort(key=lambda r: r[1], reverse=True)
        names = [n for n, _ in rows[:top]]
        slots += len(names)
        for name in set(names):
            seen_times[name] = seen_times.get(name, 0) + 1
    if slots <= 0 or usable <= 0:
        return {}, 0
    sticky = usable / 2.0
    focus_times = {n: c for n, c in seen_times.items() if c >= sticky}
    if not focus_times:
        return {}, 0
    return focus_times, slots


def top_focus_ratio(history, top) -> float:
    """定向大户榜的集中度：长期在榜的名字占了多少个位次（v1.15.0）。

    history 是 (t, {pid: (name, rss_bytes)}) 采样列表（即 Guard.proc_history），
    top 是本次的单次大户数（target_clean_top）。逐采样按 rss 取前 top 个名字并
    归一化（_norm_proc_name），出现于过半可用采样的名字算「长期在榜」；集中度 =
    这些名字累计占据的位次数 / 实际总位次数（各采样真实取到的名字数之和，不是
    top*份数——取的没这么多就是没这么多，别自己凑）。返回 0.0~1.0，越大越集中。

    采样不足 / 跨度过短 / top<=0 / 一份有效采样都没有，一律 0.0：证据不够就不下
    结论，让调用方照常走人工建议。集中度不是「该清谁」，而是「网撒得够不够宽」——
    窄到八成位次都钉在同几个进程时，旁边新长出来的中等进程就一直排不上号。
    纯函数，便于单测。
    """
    try:
        top = int(top)
    except (TypeError, ValueError):
        return 0.0
    samples = list(history or [])
    if top <= 0 or len(samples) < _FOCUS_MIN_SAMPLES:
        return 0.0
    try:
        if float(samples[-1][0]) - float(samples[0][0]) < _FOCUS_MIN_SPAN:
            return 0.0
    except (TypeError, ValueError, IndexError):
        return 0.0
    seen_times, slots = _long_term_names(samples, top)
    if slots <= 0 or not seen_times:
        return 0.0
    return min(1.0, sum(seen_times.values()) / float(slots))


def focused_top_rss(history, top):
    """长期在榜名字的 rss 中位数(字节)，够不着大户下限时用来把下限降一档（v1.19.0）。

    history 是 (t, {pid: (name, rss_bytes)}) 采样列表（即 Guard.proc_history），top 是
    单次大户数（target_clean_top）。先按 top_focus_ratio 的同源门槛圈出「长期在榜」的
    名字（采样不足、跨度过短、top<=0、没有长期在榜名字时一律 None：证据不够就不下
    结论），再把这些名字在所有采样里出现过的 rss 收起来取中位数——中位数比均值抗
    一次性的尖峰。None 表示证据不足或无值可看。纯函数，便于单测。
    """
    try:
        top = int(top)
    except (TypeError, ValueError):
        return None
    samples = list(history or [])
    if top <= 0 or len(samples) < _FOCUS_MIN_SAMPLES:
        return None
    try:
        if float(samples[-1][0]) - float(samples[0][0]) < _FOCUS_MIN_SPAN:
            return None
    except (TypeError, ValueError, IndexError):
        return None
    names, _slots = _long_term_names(samples, top)
    if not names:
        return None
    values = []
    for sample in samples:
        try:
            _, snap = sample
        except (TypeError, ValueError, IndexError):
            continue
        for _, item in (snap or {}).items():
            try:
                name, rss = item
                if _norm_proc_name(name) not in names:
                    continue
                values.append(int(rss))
            except (TypeError, ValueError):
                continue
    if not values:
        return None
    values.sort()
    mid = len(values) // 2
    if len(values) % 2:
        return float(values[mid])
    return (values[mid - 1] + values[mid]) / 2.0


def _maybe_self_trim(cfg: dict, ok: bool) -> bool:
    """一次成功清理后回收 MemGuard 自身内存（对标 Mem Reduct 的「清自己」）。

    先 `gc.collect()` 收掉本轮产生的临时对象，再 `trim_own_working_set()` 把自身
    工作集交还系统——常驻托盘的几十 MB 会掉到个位数 MB，正是内存守护工具该有的
    自我实践。只驱逐可重读页、不丢数据，下次访问按需换回，对守护逻辑零影响。
    受 `self_trim` 门控；只在清理成功时做；任何异常吞成「未执行」，绝不影响清理结果。
    返回是否执行了修剪（供测试与调用方断言）。
    """
    if not ok or not (cfg or {}).get("self_trim", True):
        return False
    try:
        gc.collect()
        return bool(trim_own_working_set())
    except Exception:
        return False


def do_clean(reason: str = "手动", level: str | None = None, user_blacklist=None,
                preventive: bool = False, low_relief: bool = False,
                low_mem: bool = False,
                growth_rows=None, sticky: bool = False, skip=(),
                predictive_missed: bool = False) -> dict:
    """执行一次清理，返回结果统计（特权在返回前恢复，用完即关）。

    level: "conservative"（默认，只清 standby/修改页/文件缓存）或
    "aggressive"（在此基础上额外清空各进程工作集）；None 时读取配置里的 clean_level。
    具体清理哪些区域由配置 clean_areas 控制（对标 WinMemoryCleaner 的勾选项）；
    全部核心区域被关闭时不会误报失败。清理成功后更新累计统计（stats）并持久化。
    preventive=True 表示本次由「趋势预防式清理」触发（v1.8.0）：只多累计一个
    stats.preventive 计数供统计行与建议引擎使用，清理动作本身完全一样。
    low_relief=True 表示本次距上次自动清理不足 effect_min_relief_sec（v1.9.0
    效果闭环）：只多累计一个 stats.short_relief 计数供统计行、通知与 advisor
    自调优使用，清理动作本身完全一样。
    low_mem=True 表示本次由「低内存下限」触发——可用物理内存低于 min_avail_mb 这
    条绝对下限（v1.17.0）：只多累计一个 stats.low_mem 计数，供统计与 advisor
    抬高该下限的自调优使用，清理动作本身完全一样。
    growth_rows 是 leak_candidates() 的返回（疑似泄漏进程）：与大户采样合并后
    作为定向清理的优先候选，泄漏初期还没长成大户也能第一时间掐住。
    sticky=True 表示「持续压力粘滞激进」（v1.12.0）：上一轮走完整条阶梯仍没压住
    内存压力，这轮不再从保守档重跑，直接按激进档执行并回传 sticky 标记，供托盘
    进入/退出粘滞态；阶梯各级本就只在 not aggressive 时跑，粘滞即天然跳过整条阶梯。
    skip 是本轮跳过的阶段名集合（「targeted」「bg」 的子集），来源托盘的阶段自
    学习（v1.15.0 起含「deepen」）：某一级连续多次没释放出东西就跳过它，只影响阶梯
    阶段、不影响升档本身；加深被跳过只省掉撒宽补刀，第一轮定向大户照跑。
    v1.13.0 起定向清理证明有效（释放到了东西）但压力没完全按住时，会按 stage_deepen
    把挑选网撒宽再清一次「定向加深」，仍不达标才轮到后台级与升档全清；v1.14.0 起
    加深可多轮（stage_deepen_rounds，默认 1 轮即 v1.13.0 行为），每轮只挑还没碰过
    的进程，没候选/没清动/已按住都会提前收尾。加深的释放量计入 targeted_freed，另
    以回传键 deepened（加深清掉的进程数）/ deepen_freed / deepen_rounds（实际跑了几
    轮）报给通知与统计（stats.deepen 按轮累计）。v1.20.0 起另以回传键
    deepen_capped 报「加深是否被轮数上限卡住」：轮数跑满、最后一轮仍在释放、
    加深级收尾时压力仍没按住（stats.deepen_capped 按次累计）。
    predictive_missed=True 表示「上次预防式清理没防住」（v1.21.0）：预防式清理后
    压力仍很快复发（距上次清理比当时预测的触阈时间还短），只多累计一个
    stats.preventive_missed 计数供统计行、通知与 advisor 放宽预测窗口使用。
    v1.15.0 起加深还会看「收益衰减」：单轮释放不足上轮的 stage_deepen_diminish_pct
    这么多（默认 50%，0=关）就收尾——网撒到收益衰减区就停，别为「再宽一点」多清
    一批无关紧要的中等进程（明细里点明「收益衰减」）。
    """
    if not is_admin():
        return {"ok": False, "msg": "需要管理员权限才能清理内存"}

    cfg = load_config()
    lvl = str(level or cfg.get("clean_level") or "conservative").strip().lower()
    if lvl not in CLEAN_LEVELS:
        lvl = "conservative"
    aggressive = lvl == "aggressive"
    if sticky:
        # v1.12.0 持续压力粘滞激进：上一轮使完整条阶梯仍没压住，这轮直接上最强力度；
        # 阶梯各级本就只在 not aggressive 时跑，粘滞即天然跳过整条阶梯
        aggressive = True
        lvl = "aggressive"
    bl = cfg.get("user_blacklist") if user_blacklist is None else user_blacklist
    areas = cfg.get("clean_areas") or {}
    # v1.24.0 前台进程保护（fs_protect）：要清进程工作集的档位都会经过这里，
    # 但用户正在用的那个进程一个页都不该动——正在被访问的页全在它工作集里，
    # 清了就是一次卡顿。取不到前台 PID 时为空，行为与旧版完全一致。
    protect = ()
    if aggressive:
        fg_pid = fg.protected_pid(cfg)
        if fg_pid:
            protect = (fg_pid,)

    # before 必须在动手前采样，否则"释放了多少"无从算起
    before = get_mem()
    detail, core, failed_privs = _run_clean_actions(aggressive, areas, bl, protect)
    if sticky:
        detail.append("粘滞激进(持续高压)")

    # 核心 NT 操作全部失败 -> 视为整体失败，直接返回可读原因
    if core and all(rc != 0 for rc in core):
        why = ("特权启用失败: " + ", ".join(failed_privs)) if failed_privs else "特权未启用或权限不足"
        log(f"{reason}清理失败 | {why} | {', '.join(detail)}")
        return {"ok": False, "msg": f"清理失败（{why}）"}

    after = _wait_avail_rise(before)
    escalated = False
    targeted = []
    # v1.12.0 分阶段释放量：拆开报给阶段自学习（哪一级真的清到了东西）
    targeted_freed = 0
    bg_freed = 0
    escalated_freed = 0
    deepen_rounds = 0            # v1.14.0：实际跑过的加深轮数（stats 按轮累计）
    deepen_capped = False         # v1.20.0：加深是否被轮数上限卡住（stats.deepen_capped 累计）

    # 定向清理（v1.7.0 阶梯第一级）：保守清理后仍超阈值时，先只对工作集最大的几个
    # 进程精确清空——比直接全量升档的打扰小；仍不达标才轮到升档的「全清」
    deepened = 0
    deepen_freed = 0
    if (not aggressive and "targeted" not in skip
            and bool(cfg.get("target_clean", True))
            and _still_pressured(after, cfg)):
        cands = []
        try:
            cands = _target_clean_candidates(top_processes_list(15), cfg, growth_rows)
        except Exception:
            cands = []
        if cands:
            n, skipped = _run_target_clean(cands, bl)
            names = "、".join(f"{name} {gb(rss)}" for name, rss, _ in cands)
            if n:
                # 采纳定向：再等一次把回补计入，供下面的升档判断复用最新 after
                after, targeted_freed = _gain(after)
                targeted = list(cands)
                detail.append(f"定向清理大户({names}): {n} 个"
                              + (f"（跳过 {skipped}）" if skipped else ""))
            else:
                detail.append(f"定向清理大户({names}): 未成功")

    # 定向加深（v1.13.0 阶梯第一级半，v1.14.0 起可多轮，v1.15.0 起会看收益收尾）：
    # 定向清理确实释放到了东西、但压力没完全按住时，把同一张网撒宽再清一轮——候选数
    # 翻倍、大户下限减半，且只挑之前还没碰过的进程。仍不达标才轮到后面的后台级与升档
    # 全清：能用小幅加深按住，就不必清空每个进程的工作集。stage_deepen_rounds 给轮数
    # 上限（默认 1 轮，即 v1.13.0 行为）；每轮开头先确认「现在还压着、上轮真清出了
    # 东西」，然后每轮收尾再确认「收益还没衰减」，任何一条不成立就收尾——加深是度量式
    # 补刀，不是加码竞赛。
    # 加深度量计入 targeted_freed：阶段自学习看到的仍是「定向这一级」的总战绩。
    # 不排除有可见窗口的进程——那会让加深变成后台级的子集（bg 已全覆盖不可见进程），
    # 加深的意义恰恰在于按工作集大小再往上数几个中等进程。
    # 「deepen」由托盘阶段自学习单独给出：只跳过加深，定向第一轮照跑。
    if (targeted and targeted_freed > 0 and not aggressive and "targeted" not in skip
            and "deepen" not in skip and bool(cfg.get("stage_deepen", True))):
        cap = _deepen_rounds(cfg)
        diminish = _deepen_diminish_pct(cfg)
        # 收益基线取首次定向那轮的释放量：加深是「上一轮确实有效」的补刀，比较对象
        # 自然就是那个让它获准开工的数字
        prev_freed = targeted_freed
        round_freed = 0
        for rnd in range(1, cap + 1):
            if not _still_pressured(after, cfg):
                break               # 上一轮已经按住：加深到此为止，别再多撒网
            try:
                wide = _target_clean_candidates(top_processes_list(15), cfg,
                                                growth_rows, widen=True, round_=rnd)
            except Exception:
                wide = []
            extra = [c for c in wide
                     if int(c[2]) not in {int(p) for _, _, p in targeted}]
            if not extra:
                break               # 没有还没碰过的候选：再撒也是空转
            n, skipped = _run_target_clean(extra, bl)
            if not n:
                detail.append(f"定向加深(第 {rnd} 轮): 未成功")
                break               # 清不动：照常走后面的后台级与升档
            # 采纳加深：再等一次把回补计入，供后面的后台/升档判断复用最新 after
            after, round_freed = _gain(after)
            targeted = list(targeted) + extra
            deepen_freed += round_freed
            targeted_freed += round_freed
            deepened += n
            deepen_rounds += 1
            # v1.15.0 收益衰减收尾：这一轮网撒得更宽，却只清出上轮的不足这么多——
            # 边际收益见底，再宽下去只是在清一批无关紧要的中等进程。最后一轮没有
            # 「下一轮」可省，照常收尾，别在即将停止时还改口。
            if (diminish > 0 and prev_freed > 0 and rnd < cap
                    and round_freed * 100 < prev_freed * diminish):
                detail.append(f"定向加深: 收益衰减(本轮 {gb(round_freed)} < 上轮 "
                              f"{gb(prev_freed)} 的 {diminish}%)，收尾")
                log(f"{reason}加深收尾 | 收益衰减 | 本轮 {gb(round_freed)} < 上轮 "
                    f"{gb(prev_freed)} 的 {diminish}%")
                break
            prev_freed = round_freed
            # 轮次只在真的跑了多轮时写进明细：默认 1 轮的配置里别多一行噪声
            rnd_txt = f"第 {rnd} 轮, " if rnd > 1 else ""
            names = "、".join(f"{name} {gb(rss)}" for name, rss, _ in extra)
            detail.append(f"定向加深({rnd_txt}{names}): {n} 个"
                          + (f"（跳过 {skipped}）" if skipped else ""))
        else:
            # v1.20.0 加深被轮数上限卡住：一次都没提前收尾（候选没枯竭、收益没衰减、
            # 中途没被按住），且最后一轮仍在释放、加深级跑完后压力仍没按住——温和阶梯
            # 是被轮数卡住的，多给一轮加深比升档全清打扰小。报回给自调优把上限 +1。
            if round_freed > 0 and _still_pressured(after, cfg):
                deepen_capped = True
                detail.append(f"定向加深: 轮数跑满({cap} 轮)仍释放且压力未按住")
                log(f"{reason}加深卡住 | 轮数上限 {cap} 跑满，末轮仍释放 "
                    f"{gb(round_freed)}，收尾时压力仍未按住")

    # 后台进程工作集清理（v1.11.0 阶梯第二级）：定向大户仍不达标时，清空「没有可见
    # 顶层窗口」的后台进程工作集——比直接全量升档的打扰小（前台正在访问的页不动），
    # 覆盖面又比定向大户全；枚举不到窗口时宁可不做，绝不能当成「都没有窗口」
    bg_trimmed = 0
    # 低内存两级跃迁（v1.29.13 / v1.29.17）：可用物理跌破紧迫红线且仍受压时，强制执行
    # 后台无窗口进程减压（绕过 stage_learn 跳过标记）。大内存沿用 1.5GB 红线，小内存
    # 按总内存的 1/4 收窄、最低 256MB，避免 4G 机器把 1.5GB（37.5%）常态当危机。
    total_phys = int(after.get("total_phys", 0) or 0)
    leap_line_mb = _CRITICAL_LOW_MEM_MB
    if total_phys > 0:
        leap_line_mb = min(_CRITICAL_LOW_MEM_MB,
                           max(256, total_phys // 4 // (1024 * 1024)))
    critical_leap = (
        not aggressive
        and bool(cfg.get("low_mem_leap", True))
        and bool(cfg.get("bg_trim", True))
        and int(after.get("avail_phys", 0) or 0) < leap_line_mb * 1024 * 1024
        and _still_pressured(after, cfg)
    )
    if (not aggressive and ("bg" not in skip or critical_leap)
            and bool(cfg.get("bg_trim", True))
            and _still_pressured(after, cfg)):
        try:
            exclude = visible_window_pids()
        except Exception:
            exclude = None
        if exclude is None:
            detail.append("后台进程工作集:跳过(无法枚举窗口)")
            log(f"{reason}后台清理跳过 | 枚举窗口不可信(EnumWindows 失败或触顶)，宁可不做")
        else:
            # v1.14.0 后台级去重：定向/加深已经逐个清过的进程，后台这一级别再碰一遍
            exclude = set(exclude) | {int(p) for _, _, p in targeted}
            try:
                bg_trimmed, skipped = _run_bg_trim(exclude, bl)
            except Exception:
                bg_trimmed, skipped = 0, 0
            if bg_trimmed:
                # 采纳后台清理：再等一次把回补计入，供下面的升档判断复用最新 after
                after, bg_freed = _gain(after)
                tag = "低内存跃迁·后台进程工作集" if (critical_leap and "bg" in skip) else "后台进程工作集"
                detail.append(f"{tag}:{bg_trimmed} 个"
                              + (f"（跳过 {skipped}）" if skipped else ""))
                if critical_leap and "bg" in skip:
                    log(f"{reason}低内存两级跃迁 | 可用物理紧迫({gb(after['avail_phys'])} < {leap_line_mb}MB)，"
                        f"强制唤醒后台减压 | 成功清理 {bg_trimmed} 个后台进程")
            else:
                detail.append("后台进程工作集:未成功")

    # 自动升档：保守清理后若仍超阈值，立即补一次激进清理（最多一次、带开关、最小打扰）
    if (not aggressive and bool(cfg.get("escalate_clean", True))
            and _still_pressured(after, cfg)):
        detail2, core2, _ = _run_clean_actions(True, areas, bl, protect)
        # 第二遍核心操作全部失败就不记升档，只在日志里留痕，保留第一次的保守结果
        if core2 and all(rc != 0 for rc in core2):
            log(f"{reason}升档未采纳 | 二次激进清理核心操作全部失败 | " + ", ".join(detail2))
        else:
            # 采纳升档：再等一次把激进清理的回补计入；整体释放量按 before->最终 after 合计
            after, escalated_freed = _gain(after)
            escalated = True
            lvl = "aggressive"
            detail.append("升档重效(激进)")
            detail.extend(detail2)
            if _still_pressured(after, cfg):
                # 最多一次，不再补第二次；只留痕，让日志能解释「刚清完怎么又超了」
                log(f"{reason}升档后仍超阈值（最多一次，不再补） | "
                    f"可用物理 {gb(after['avail_phys'])} | "
                    f"物理 {after.get('phys_pct', '-')}% / 提交 {after.get('commit_pct', '-')}%")

    still = _still_pressured(after, cfg)
    freed = after["avail_phys"] - before["avail_phys"]
    result = {
        "ok": True,
        "freed": freed,
        "before": before,
        "after": after,
        "level": lvl,
        "escalated": escalated,
        "targeted": targeted,
        "bg_trim": bg_trimmed,
        "targeted_freed": targeted_freed,
        "bg_freed": bg_freed,
        "escalated_freed": escalated_freed,
        "deepened": deepened,
        "deepen_freed": deepen_freed,
        "deepen_rounds": deepen_rounds,
        "deepen_capped": deepen_capped,
        "sticky": sticky,
        "still": still,
        "low_mem_leap": bool(critical_leap and bg_trimmed > 0),
        "detail": ", ".join(detail),
    }
    # 累计统计：只统计真正成功的清理，随配置持久化；写盘失败不影响本次清理结果
    try:
        result["stats"] = _bump_stats(freed, escalated, bool(targeted), preventive,
                                     low_relief, bool(bg_trimmed), sticky,
                                     deepen_rounds, low_mem, deepen_capped,
                                     predictive_missed, bool(protect),
                                     process_killed=False,
                                     **({'low_mem_leap': True} if (critical_leap and bg_trimmed > 0) else {}))
    except Exception:
        pass
    log(f"{reason}清理 | 可用物理 {gb(before['avail_phys'])} -> {gb(after['avail_phys'])} "
        f"(释放 {gb(max(freed, 0))}) | 提交 {before['commit_pct']:.0f}% -> {after['commit_pct']:.0f}% | {result['detail']}")
    _maybe_self_trim(cfg, result.get("ok"))
    return result



def kill_protect_reason(pname: str) -> str | None:
    """这个进程名该不该挡住「结束进程」；该挡就给人话原因，不挡返回 None。

    虚拟机宿主（WSL / Hyper-V 的 vmmem* / vmcompute / vmwp）单列一条：它常年是这台
    机器上工作集最大的一行，清得动却杀不得——TerminateProcess 它等于给虚拟机拔电，
    所有 Linux 发行版一起中断。v1.27.0 的实测反馈就是这条：用户在 Top8 里点了
    vmmemWSL，只拿到一句没有信息的「结束失败」。

    注意与清理黑名单是分开的：vmmem 不在 CLEAN_BLACKLIST 里，清空它的工作集是划算的。
    """
    if name_in_blacklist(pname, PROCESS_KILL_VMHOST_STEMS):
        return ("这是虚拟机宿主进程（vmmem / Hyper-V）：结束它等于给虚拟机断电，"
                "所有 WSL 发行版和容器会一起中断。要收回它的内存用「立即清理」就够了；"
                "真要关掉请在命令行执行 wsl --shutdown")
    # Windows 核心/安全组件（v1.29.0）：真机「无法结束任何进程」点的就是这两类。
    # MemCompression 是内核内存压缩，MsMpEng 是 Defender——两者都属 SYSTEM，
    # 未提权开不到句柄，提权了也不该由这里下手。收掉假按钮，话术说清为什么。
    if name_in_blacklist(pname, PROCESS_KILL_CORE_STEMS):
        return ("这是 Windows 核心或安全组件（如 MemCompression / Defender）："
                "它由 SYSTEM 拥有，普通权限结束不了，强行结束也会让系统失去防护或直接蓝屏。"
                "要收回内存请用「立即清理」")
    if name_in_blacklist(pname, CLEAN_BLACKLIST_STEMS) or name_in_blacklist(
            pname, PROCESS_KILL_PROTECT_STEMS):
        return f"进程 {pname} 在保护黑名单内，已跳过"
    return None


def can_kill(pname: str) -> bool:
    """菜单/列表用：这一行值不值得做成可点的按钮。"""
    return kill_protect_reason(pname) is None


def kill_process(pid: int, name: str | None = None, cfg: dict | None = None) -> dict:
    """编排式结束单个进程：保护判定 -> TerminateProcess -> 返回结构化结果。

    保护判定顺序（不可跳）：
      1. PID 0/4：系统保留，拒绝；
      2. 本进程 os.getpid()：自杀保护，拒绝；
      3. 前台进程 fg.protected_pid(cfg)：fs_protect 下用户正在用的进程，拒绝；
      4. 保护名单 kill_protect_reason（含通配符）：系统/关键进程与虚拟机宿主，拒绝；
      5. process_kill_min_mb 门槛：RSS 低于阈值拒绝，拒杀轻量进程；
      6. actions.terminate_process_with_reason 真正下手（内部再核对名防 PID 复用）。

    失败时 msg 一定带原因（错误码翻译成人话），不再只回一句「结束进程 X 失败」。

    返回 {"ok": bool, "msg": str, "pid": int, "name": str, "rss": int}。
    任何异常只记日志、返回 ok=False，绝不抛出、不影响主流程。
    """
    result = {"ok": False, "msg": "", "pid": pid, "name": name or "", "rss": 0}
    cfg = cfg or load_config()
    try:
        pid = int(pid)
        result["pid"] = pid
    except (TypeError, ValueError):
        result["msg"] = f"非法 PID {pid!r}"
        log(f"kill_process: {result['msg']}")
        return result
    if pid in (0, 4):
        result["msg"] = "PID 0/4 是系统保留进程，禁止结束"
        log(f"kill_process: {result['msg']} (pid={pid})")
        return result
    if pid == os.getpid():
        result["msg"] = "禁止结束本进程（自杀保护）"
        log(f"kill_process: {result['msg']} (pid={pid})")
        return result
    # 前台保护
    try:
        prot = fg.protected_pid(cfg)
    except Exception:
        prot = None
    if prot is not None and pid == prot:
        result["msg"] = "前台进程受保护，禁止结束"
        log(f"kill_process: {result['msg']} (pid={pid})")
        return result
    # 取名 + RSS
    try:
        proc = psutil.Process(pid)
        pname = proc.name() or ""
        prss = int(proc.memory_info().rss)
    except Exception:
        pname = name or ""
        prss = 0
    result["name"] = pname
    result["rss"] = prss
    # 保护名单（含通配符）：虚拟机宿主单独一句话，普通黑名单走通用话术
    protected = kill_protect_reason(pname)
    if protected:
        result["msg"] = protected
        log(f"kill_process: {result['msg']} (pid={pid}, name={pname})")
        return result
    # min_mb 门槛（MB 字节比较）
    min_mb = int(cfg.get("process_kill_min_mb", 64))
    if prss and prss < min_mb * 1024 * 1024:
        result["msg"] = f"工作集 {prss / 1024 / 1024:.0f}MB < 下限 {min_mb}MB，已拒绝"
        log(f"kill_process: {result['msg']} (pid={pid}, name={pname})")
        return result
    # 真正结束（terminate_process_with_reason 内部再核对名防 PID 复用）
    ok, why = terminate_process_with_reason(pid, expected_name=pname)
    # TerminateProcess 是异步的：返回 True 只代表终止请求被接受，目标进程还要
    # 一会儿才真正消失。这里等到它退出（或超时）再上报，否则界面说「已结束」
    # 而任务管理器里进程还在，看起来就像结束失败。
    if ok and not _wait_process_gone(pid):
        ok = False
        why = (f"终止请求已经被接受，但 {_KILL_EXIT_TIMEOUT:.0f} 秒内它没有退出"
               "（系统还在等它释放资源，稍后会自己消失）")
        log(f"kill_process: PID {pid} 终止请求已接受但进程未在 "
            f"{_KILL_EXIT_TIMEOUT:.0f}s 内退出")
    result["ok"] = bool(ok)
    if ok:
        result["msg"] = f"已结束进程 {pname} (PID {pid})"
        log(f"kill_process: {result['msg']}")
        # 结束进程不计入 count/freed；只累计 process_killed 统计
        try:
            _bump_stats(0, process_killed=True)
        except Exception:
            pass
    else:
        result["msg"] = f"结束进程 {pname} (PID {pid}) 失败：{why}"
        log(f"kill_process: {result['msg']}")
    return result

def top_processes_list(n: int = 10) -> list:
    """返回物理内存占用最高的 n 个进程 [(name, rss_bytes, pid), ...]。

    主用 Toolhelp32 快路径（一次全量约 16ms）；其中句柄被拒绝的受保护进程
    （工作集为 0）只对这几个 PID 用 psutil 定点补齐，整体失败才回退到 psutil
    全量扫描（约 1s，仅兜底）。
    """
    try:
        rows = process_working_sets()
    except Exception:
        return _top_processes_via_psutil(n)

    by_pid = {pid: [name, rss] for name, rss, pid in rows}
    denied = [p for p, (_, rss) in by_pid.items() if not rss]
    # 管理员下句柄被拒的通常只有个位数（PPL 保护进程），补齐它们才划算；
    # 非管理员下别人会话的进程会成片被拒，逐个 psutil 补齐会把整体从十几毫秒拖回秒级，
    # 这时宁可少几行也不补。
    if len(denied) <= _FILL_MAX:
        for pid in denied:
            try:
                by_pid[pid][1] = psutil.Process(pid).memory_info().rss
            except Exception:
                continue    # 进程已退出或完全不可读，跳过这一行
    out = [(nm, rss, pid) for pid, (nm, rss) in by_pid.items() if rss]
    out.sort(key=lambda x: x[1], reverse=True)
    return out[:n]


def _top_processes_via_psutil(n: int = 10) -> list:
    """psutil 全量扫描：快路径不可用时的兜底，口径与历史实现一致。"""
    rows = []
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            rss = p.info["memory_info"].rss
            if rss:
                rows.append((p.info["name"] or "?", rss, p.pid))
        except Exception:
            continue
    rows.sort(key=lambda x: x[1], reverse=True)
    return rows[:n]


def top_processes(n: int = 10) -> str:
    lines = [f"{i + 1:>2}. {name:<28} {rss / 1024 ** 3:>6.2f} GB   (PID {pid})"
             for i, (name, rss, pid) in enumerate(top_processes_list(n))]
    return "\n".join(lines)
_KILL_EXIT_TIMEOUT = 3.0   # TerminateProcess 后等待进程真正退出的上限（秒）
_KILL_EXIT_POLL = 0.05     # 轮询间隔（秒）


def _wait_process_gone(pid: int, timeout: float = _KILL_EXIT_TIMEOUT) -> bool:
    """等待 pid 真正退出：TerminateProcess 是异步的，返回成功只表示终止请求已被接受。

    Windows 让目标进程跑完 DLL 通知 / 句柄关闭 / I/O 刷新后才真正消失，
    这中间有几百毫秒到数秒的窗口。不等待就上报成功，
    用户会看到进程还在，看起来就像"关不掉"。
    """
    deadline = time.monotonic() + timeout
    while True:
        if not psutil.pid_exists(pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_KILL_EXIT_POLL)
