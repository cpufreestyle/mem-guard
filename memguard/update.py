# -*- coding: utf-8 -*-
"""
自动更新：查询 GitHub 最新 Release、比较版本，并按需下载静默安装 / 自替换。

只依赖标准库（hashlib / urllib / subprocess / os / sys / re / tempfile）+ config，
托盘后台静默检查、菜单「立即更新」、CLI（--check-update / --update）共用本模块。

最小打扰原则：
- 检查失败、已是最新版本：只写日志，不弹任何窗；
- 发现新版本：每个版本只发一条托盘气泡（update_notified_tag 去重）；
- 真正下载安装只发生在用户点「立即更新」，或配置开了「下载后自动安装」。

完整性原则：
- Release 随包发布 sha256 清单（checksums.txt，由 CI 生成后一起上传）；
- 下载完先比对 sha256，不通过就删包中止——绝不让未校验的二进制进引导批处理；
- 便携自替换前留一份旧 exe 备份，新版本起不来就自动还原旧版本。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import REPO_SLUG, __version__, log, update_config

# Release 资产命名，与 .github/workflows/release.yml 的上传清单保持一致：
# mem_guard.exe（便携单文件）与 MemGuard-Setup-x.y.z.exe（Inno 安装器）
SETUP_ASSET_RE = re.compile(r"^MemGuard-Setup-.*\.exe$", re.IGNORECASE)
PORTABLE_ASSET_RE = re.compile(r"^mem_guard\.exe$", re.IGNORECASE)

# Release 资产里的 sha256 清单：checksums.txt / sha256sums.txt / checksums.sha256 都认
CHECKSUMS_ASSET_RE = re.compile(
    r"^(checksums?|sha256sums?|sha256)\.(txt|sha256|sums?)$", re.IGNORECASE)

# 后台静默检查间隔的兜底值（小时）；实际以配置 update_check_hours 为准
DEFAULT_CHECK_HOURS = 12

# 下载超时（秒）：这是「单次读多久没有字节就判定断流」，不是整包总时长——
# 慢速但持续的下载不会被它掐断。弱网下对端一声不吭地挂着，旧值 300 秒等于
# 五分钟零反馈（用户看到的就是「点了没反应」）；30 秒没数据就断开续传，
# 至少日志里每 30 秒能留下一条证据。
DOWNLOAD_TIMEOUT = 30

# ---- 更新链路的网络出口（v1.29.7）----------------------------------------
# 国内直连 GitHub 的 Release CDN 常年只有一两百 KB/s 甚至直接超时（本项目实测
# 22MB 的 Setup 直连 30 秒只到 146KB，走本机 Clash 3.4 秒下完）。更新必须能找到
# 本机代理，顺序：配置 update_proxy（用户说了算）→ 系统代理 → 常见本地端口探测。
PROXY_PROBE_PORTS = (7897, 7890, 10809, 10808, 8080)  # Clash / v2rayN / 通用 http 代理
PROXY_PROBE_TIMEOUT = 0.2
# 自动探测结果的缓存秒数：一次更新要发三个请求，不能让探测跑三遍；用户中途
# 才开代理时，五分钟后重新探测一次就能用上，不必重启程序。
PROXY_CACHE_SEC = 300.0
_PROXY_CACHE = {}   # key -> (proxy, 探测时刻 monotonic)

# ---- PyInstaller onefile 私有环境变量隔离（v1.29.22）----------------------
# onefile 的父子判定在 PyInstaller 6.10+ 换了机制：除老 `_MEIPASS2` 外，还注入
# `_PYI_ARCHIVE_FILE`（父包路径）/`_PYI_APPLICATION_HOME_DIR`（解压目录）/
# `_PYI_PARENT_PROCESS_LEVEL`/`_PYI_SPLASH_IPC`。子进程据此「如果继承来的
# _PYI_ARCHIVE_FILE == 自身 exe 路径，就认定自己是同一个程序的 worker 子进程，
# 不重新解压，直接用父的 _MEI 目录」。自动更新的引导批处理是 `cmd /c start`
# 拉起新 exe 的，会把这些变量原样透传给新进程——新进程于是跳过解压、去加载
# 已被旧进程删掉的 _MEI 目录，弹出「invalid originating onefile parent process
# (PID not found)」或「Failed to load Python DLL」，托盘起不来。
# 修法是官方「重启自身/派生独立进程」口径：剥净这批私有变量，再显式置
# `PYINSTALLER_RESET_ENVIRONMENT=1`，让新进程按顶层实例重新解包。CI 走
# `pip install pyinstaller` 无版本锁定（release.yml），拿到的正是 6.10+，因此
# 这条对每一次自动更新重启都成立，不是偶发。
PYI_PRIVATE_ENV = (
    "_MEIPASS2",
    "_MEIPASS",
    "_PYI_APPLICATION_HOME_DIR",
    "_PYI_ARCHIVE_FILE",
    "_PYI_PARENT_PROCESS_LEVEL",
    "_PYI_SPLASH_IPC",
)
PYI_RESET_ENV = "PYINSTALLER_RESET_ENVIRONMENT"


def pyi_clean_env(base: dict) -> dict:
    """复制一份进程环境，剥净 PyInstaller 私有变量并置 RESET 标志。

    引导批处理的 `Popen` env 走这里，保证批处理自身（以及它 `start` 出去的新
    exe）继承不到任何会触发「误判 worker 子进程」的 `_PYI_*`/`_MEIPASS*`。
    """
    env = dict(base)
    for key in PYI_PRIVATE_ENV:
        env.pop(key, None)
    env[PYI_RESET_ENV] = "1"
    return env


def pyi_env_guard_batch() -> str:
    """生成引导批处理开头的 `set` 行：逐个清空私有变量 + 打开 RESET 开关。

    与 `pyi_clean_env` 形成双重隔离——`Popen` env 已剥一层，批处理首行再清一层，
    防止任何中间环节（如用户 shell 的 profile）把变量塞回来。
    """
    lines = "".join(f'set "{k}="\r\n' for k in PYI_PRIVATE_ENV)
    return lines + f'set "{PYI_RESET_ENV}=1"\r\n'


def _normalize_proxy(value) -> str:
    """把配置值归一成 urllib 认识的代理 URL；空串表示不指定。"""
    p = str(value or "").strip()
    if not p:
        return ""
    if "://" not in p:
        p = "http://" + p
    return p


def _proxy_label(proxy: str) -> str:
    """日志里只写 host:port：代理 URL 可能带用户名密码，凭据绝不落日志。"""
    try:
        parts = urllib.parse.urlsplit(proxy)
        return f"{parts.hostname or ''}:{parts.port}" if parts.port else (parts.hostname or "")
    except ValueError:
        return "（无法解析）"


def _detected_proxy() -> str:
    """系统里已经配好的代理：环境变量或 WinINET（urllib.getproxies 两处都读）。"""
    try:
        proxies = urllib.request.getproxies()
    except Exception:
        return ""
    for scheme in ("https", "http"):
        val = str(proxies.get(scheme) or "").strip()
        if val and val.lower() != "no":
            return _normalize_proxy(val)
    return ""


def _probe_local_proxy() -> str:
    """按常见本地端口做 TCP 探测：0.2 秒连不上就试下一个，绝不长时间阻塞。

    只认 http 代理端口：urllib 不支持 socks，探测 v2rayN 时取的是它的 http 入站
    端口（10809），不是 socks 端口（10808 也一并试，连上后再由 urllib 报协议错）。
    """
    for port in PROXY_PROBE_PORTS:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=PROXY_PROBE_TIMEOUT):
                return f"http://127.0.0.1:{port}"
        except OSError:
            continue
    return ""


def resolve_proxy(cfg: dict = None) -> str:
    """决定这次更新走哪个代理；返回 '' 表示直连。结果进程内缓存。

    显式配置写错也不猜：原样交给 urllib，失败原因会回到气泡与日志里。自动探测
    只碰 127.0.0.1，连不上是毫秒级的 ECONNREFUSED，不会拖慢托盘。
    """
    explicit = _normalize_proxy((cfg or {}).get("update_proxy"))
    key = explicit or "\x00auto"
    now = time.monotonic()
    hit = _PROXY_CACHE.get(key)
    if hit and (explicit or now - hit[1] < PROXY_CACHE_SEC):
        return hit[0]
    proxy = explicit or _detected_proxy() or _probe_local_proxy()
    _PROXY_CACHE[key] = (proxy, now)
    if proxy:
        log(f"更新链路走代理 {_proxy_label(proxy)}")
    else:
        log("更新链路直连（未发现可用代理）")
    return proxy


def _opener(proxy: str):
    """构造带代理的 opener。不 install_opener：绝不改全局状态影响别的模块。"""
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    # 直连时显式清空：环境变量里上一次会话残留的 http_proxy 不该偷偷生效
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _open(req, timeout: float, cfg: dict = None, direct: bool = False):
    """更新链路的唯一网络出口：三处请求全部走这里，代理只在这里决定。

    direct=True 强制直连：GitHub 的匿名 API 配额按**出口 IP** 计（60 次/小时），
    共享代理出口经常已经被别人用光（真机实测：同一个请求经代理 403、直连 200），
    而查询接口本身只有几 KB，直连往往反而更快。下载仍然走代理。
    """
    if direct:
        return _opener("").open(req, timeout=timeout)
    return _opener(resolve_proxy(cfg)).open(req, timeout=timeout)


def _proxy_hint(cfg: dict = None) -> str:
    """直连时给一句怎么配代理；已经走代理就别再劝人配代理。"""
    if resolve_proxy(cfg):
        return ""
    return '（可设置 update_proxy，如 "http://127.0.0.1:7897"）'


def _parse_version(v: str) -> tuple:
    """把 'v1.3.0' / '1.3.0' 解析为可比较的整数元组（非数字后缀按 0 处理）。"""
    nums = []
    for part in str(v).strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    return tuple(nums) if nums else (0,)


def _frozen_exe():
    """PyInstaller 单文件运行时返回当前 exe 绝对路径；源码运行返回 None。"""
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable)
    return None


def _parent_bootloader_pid(exe: str | None = None) -> int | None:
    """如果当前进程由 PyInstaller 引导进程拉起，返回父引导进程 PID。

    仅当父进程名与 exe 名字相同时才判定为引导进程，避免在由
    explorer.exe 或 cmd.exe 直接启动时误等无关父进程。
    """
    target = exe or _frozen_exe()
    if not target:
        return None
    try:
        import psutil
        parent = psutil.Process().parent()
        if parent and parent.is_running():
            if (parent.name() or "").lower() == os.path.basename(target).lower():
                return parent.pid
    except Exception:
        pass
    return None


def pick_asset(assets, prefer: str = "setup"):
    """从 Release 资产里挑安装包：默认优先安装器，没有才退回便携单文件。

    assets 既接受 GitHub API 原始字段（browser_download_url），也接受
    fetch_latest_release 归一化后的（url）——这两处曾各用一套键名，
    pick_asset 只认前者，于是真实 Release 永远挑不到包（v1.29.4 修）。
    """
    patterns = ((SETUP_ASSET_RE, PORTABLE_ASSET_RE) if prefer == "setup"
                else (PORTABLE_ASSET_RE, SETUP_ASSET_RE))
    for pat in patterns:
        for a in assets or ():
            name = str(a.get("name") or "")
            url = str(a.get("browser_download_url") or a.get("url") or "")
            if pat.match(name) and url:
                return {"name": name, "url": url}
    return None


def is_installed_layout() -> bool:
    """当前 exe 是否处于安装器部署的目录（Inno 总在安装目录留一个 unins000.exe）。"""
    exe = _frozen_exe()
    if not exe:
        return False
    return os.path.exists(os.path.join(os.path.dirname(exe), "unins000.exe"))


def portable_boot_cmd(pid: int, new_path: str, target_path: str,
                      parent_pid: int | None = None,
                      ck_path: str | None = None) -> str:
    """便携单文件原地替换引导脚本：等旧进程退出 -> 覆盖 -> 启动。

    生成的批处理作为命令串内嵌 PID 和路径，拼接必须恰当。任何语法错误、
    执行错误在内部均直接吞掉；可被用户打断或隐藏窗口（CREATE_NO_WINDOW
    下完全无黑窗口）。

    覆盖前先把当前 exe 拷一份 .bak，新版本 6 秒内没起就把旧版本还原回去。
    既防灰度上传大锅，也防用户手抖一个双击打不开的程序。
    """
    image = os.path.basename(target_path)
    bak = target_path + ".bak"
    # 清单在 move 之后、start 之前落进 exe 同目录，保持启动自校验的清单与 exe
    # 同版本——否则新 exe 对着旧清单每次启动都误报「可能被篡改」。v1.29.24 最早
    # 把 copy 放在「新实例存活 6 秒」的确认分支里，但新实例一两秒就完成了启动
    # 自校验，读到的仍是旧清单（12-11 真机 v1.29.26 升级实锤这条竞态）。移到
    # start 之前没有正确性风险：走到这里 new 包已通过 sha256 校验；若之后新实例
    # 起不来触发回滚，旧 exe 对着新清单会误报一次，但那种场景本就罕见且自校验
    # 只记日志不删文件，下次成功更新会重新对齐。
    ck_refresh = ""
    if ck_path:
        ck_dst = os.path.join(os.path.dirname(target_path), "checksums.txt")
        ck_refresh = (
            f'if exist "{ck_path}" copy /y "{ck_path}" "{ck_dst}" >nul\r\n'
        )
    wait_parent = ""
    if parent_pid:
        wait_parent = (
            ":wait_parent\r\n"
            f'tasklist /fi "PID eq {parent_pid}" 2>nul | find /i "%image%" >nul\r\n'
            "if not errorlevel 1 (timeout /t 1 /nobreak >nul & goto wait_parent)\r\n"
        )
    return (
        "@echo off\r\n"
        "setlocal\r\n"
        + pyi_env_guard_batch() +
        'set "new={0}"\r\n'
        'set "target={1}"\r\n'
        'set "bak={2}"\r\n'
        'set "image={3}"\r\n'
        ":wait\r\n"
        'tasklist /fi "PID eq {4}" 2>nul | find /i "%image%" >nul\r\n'
        "if not errorlevel 1 (timeout /t 1 /nobreak >nul & goto wait)\r\n"
        "{6}"
        'if exist "%target%" copy /y "%target%" "%bak%" >nul\r\n'
        'move /y "%new%" "%target%" >nul\r\n'
        "{5}"
        'start "" "%target%"\r\n'
        ":: wait for the new build; roll back when it does not come up\r\n"
        "timeout /t 6 /nobreak >nul\r\n"
        'tasklist /fi "IMAGENAME eq %image%" 2>nul | find /i "%image%" >nul\r\n'
        "if errorlevel 1 (\r\n"
        '  if exist "%bak%" (move /y "%bak%" "%target%" >nul & start "" "%target%")\r\n'
        ") else (\r\n"
        '  if exist "%bak%" del "%bak%"\r\n'
        ")\r\n"
        'del "%~f0"\r\n'
    ).format(new_path, target_path, bak, image, pid, ck_refresh, wait_parent)


def setup_boot_cmd(pid: int, setup_path: str, app_dir: str,
                   parent_pid: int | None = None) -> str:
    """安装包原地更新引导脚本：等旧进程退出 -> 调静默 Setup -> 启动新程序。

    Setup 的 [Run] 带 skipifsilent，静默安装不会自己拉起，这里补一个 start。
    """
    exe = os.path.join(app_dir, "mem_guard.exe")
    image = os.path.basename(exe)
    wait_parent = ""
    if parent_pid:
        wait_parent = (
            ":wait_parent\r\n"
            f'tasklist /fi "PID eq {parent_pid}" 2>nul | find /i "{image}" >nul\r\n'
            "if not errorlevel 1 (timeout /t 1 /nobreak >nul & goto wait_parent)\r\n"
        )
    return (
        "@echo off\r\n"
        "setlocal\r\n"
        + pyi_env_guard_batch() +
        'set "setup={0}"\r\n'
        'set "exe={1}"\r\n'
        ":wait\r\n"
        'tasklist /fi "PID eq {2}" 2>nul | find /i "{3}" >nul\r\n'
        "if not errorlevel 1 (timeout /t 1 /nobreak >nul & goto wait)\r\n"
        "{4}"
        '"{0}" /VERYSILENT /SP- /NORESTART\r\n'
        'start "" "{1}"\r\n'
        'del "%~f0"\r\n'
    ).format(setup_path, exe, pid, image, wait_parent)


# cmd.exe 按 ANSI 代码页读批处理。非中文 Windows（如 en-US 的 CI runner）的
# mbcs 是 cp1252，写不进中文；写失败就是整条更新链路在「准备切换版本」之后
# 静默中止——所以先按 mbcs 写，失败再退 UTF-8。
_BOOT_ENCODING = "mbcs"


def _write_boot_cmd(path: str, text: str) -> None:
    """把引导批处理写盘：mbcs 优先（与 cmd 的读取口径一致），失败退 UTF-8。"""
    try:
        with open(path, "w", encoding=_BOOT_ENCODING, newline="") as f:
            f.write(text)
        return
    except (LookupError, OSError, UnicodeEncodeError):
        pass
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


DOWNLOAD_ATTEMPTS = 3

# 进度日志间隔（秒）：弱网时一行一行看得出它其实在动，而不是「点了没反应」
PROGRESS_LOG_SEC = 5.0

_MB = 1024.0 * 1024.0


def _mb(n) -> str:
    """字节数转人话（1 位小数）：日志与悬停提示共用同一个口径。"""
    return f"{float(n or 0) / _MB:.1f}MB"


def progress_text(info: dict) -> str:
    """把进度 dict 变成一句人话（托盘悬停提示用）。"""
    info = info or {}
    done = float(info.get("done") or 0)
    total = float(info.get("total") or 0)
    if total > 0:
        pct = max(0, min(100, int(done * 100 / total)))
        return f"正在下载更新 {pct}%（{_mb(done)}/{_mb(total)}）"
    return f"正在下载更新 {_mb(done)}"


def _report_progress(progress, done: int, total, base: int, started: float,
                     resuming: bool) -> None:
    """落一行进度日志，并回调调用方（托盘）更新可见进度。"""
    elapsed = max(time.monotonic() - started, 0.001)
    speed = max(done - base, 0) / elapsed
    total_txt = _mb(total) if total else "未知大小"
    tail = f"，续传自 {_mb(base)}" if resuming and base else ""
    log(f"更新包下载中 {_mb(done)}/{total_txt}（{speed / _MB:.1f} MB/s{tail}）")
    if progress:
        try:
            progress({"phase": "download", "done": done, "total": total,
                      "speed": speed, "resuming": bool(resuming and base)})
        except Exception:
            pass


def download_asset(url: str, dest: str, timeout: int = DOWNLOAD_TIMEOUT,
                   attempts: int = DOWNLOAD_ATTEMPTS, cfg: dict = None,
                   progress=None) -> dict:
    """把 Release 资产流式下载到 dest，断线可续传。返回 {"ok": bool, "msg"?}。

    GitHub CDN 在弱网下经常半路断流（本项目实测 22MB 的 Setup 会断好几次）。
    旧实现一断就把已下载的部分删掉整包重来，于是弱网用户永远等不到一次完整的
    更新。现在带 Range 从断点续；服务端不认 Range（回 200 而不是 206）时退回
    整包重下，免得把整份内容追加成两份。全部尝试都失败才删掉半成品。

    v1.29.7 起每 5 秒落一行「已下多少 / 总共多少 / 多少 MB/s」，并把同样的
    进度回调给调用方（托盘悬停提示）；timeout 是「多久没有字节」而非总时长，
    对端一声不吭挂住时会在 30 秒内断开重试，不再五分钟零反馈。
    """
    last_err = None
    started_all = time.monotonic()
    for _attempt in range(max(1, int(attempts))):
        have = os.path.getsize(dest) if os.path.exists(dest) else 0
        headers = {"User-Agent": f"MemGuard/{__version__}"}
        if have:
            headers["Range"] = f"bytes={have}-"
        expected = None
        try:
            req = urllib.request.Request(url, headers=headers)
            with _open(req, timeout, cfg) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                resuming = have > 0 and status == 206
                try:
                    length = int(resp.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    length = 0
                if length > 0:
                    expected = (have if resuming else 0) + length
                base = have if resuming else 0
                done = base
                started = time.monotonic()
                # 第一块就报一次：悬停提示立刻有百分比，不必等满 5 秒
                last_report = 0.0
                log("更新包开始下载（{}{}）".format(
                    f"续传自 {_mb(base)}" if resuming and base else "从头开始",
                    f"，共 {_mb(expected)}" if expected else ""))
                with open(dest, "ab" if resuming else "wb") as f:
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        now = time.monotonic()
                        if now - last_report >= PROGRESS_LOG_SEC:
                            last_report = now
                            _report_progress(progress, done, expected, base, started, resuming)
            size = os.path.getsize(dest) if os.path.exists(dest) else 0
            if size == 0:
                last_err = "下载结果为空"
                continue
            # 连接被对端提前关掉时 read 不会抛异常，只能拿 Content-Length 对账
            if expected is not None and size < expected:
                last_err = f"连接中断（{size}/{expected} 字节）"
                continue
            log(f"更新包下载完成（{_mb(size)}，用时 {time.monotonic() - started_all:.1f}s）")
            return {"ok": True}
        except urllib.error.HTTPError as e:
            if getattr(e, "code", None) == 416 and have > 0:
                cr = str((getattr(e, "headers", None) or {}).get("Content-Range") or "")
                m = re.search(r"bytes\s+\*/(\d+)", cr)
                total = int(m.group(1)) if m else None
                if total is not None and have == total:
                    log(f"更新包已完整下载（{_mb(have)}，耗时 {time.monotonic() - started_all:.1f}s）")
                    return {"ok": True}
                log(f"更新包 Range 无效（416 {cr}），重置从头下载")
                try:
                    if os.path.exists(dest):
                        os.remove(dest)
                except OSError:
                    pass
                time.sleep(0.5)
                continue
            last_err = e
            log(f"更新包下载中断（{e}），1 秒后从断点续传")
            time.sleep(1)
        except Exception as e:
            size = os.path.getsize(dest) if os.path.exists(dest) else 0
            if expected is not None and size == expected and size > 0:
                log(f"更新包已完整下载（连接关闭提示 {e}，但数据已完整到达：{_mb(size)}）")
                return {"ok": True}
            last_err = e
            log(f"更新包下载中断（{e}），1 秒后从断点续传")
            time.sleep(1)
    try:
        if os.path.exists(dest):
            os.remove(dest)
    except OSError:
        pass
    return {"ok": False, "msg": f"下载失败：{last_err}{_proxy_hint(cfg)}"}


# ---------------------------------------------------------------- sha256 校验

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# 「sha256:<hex>」这种带算法前缀的写法，OCI 镜像清单和一部分打包工具用它
_SHA256_TAG_RE = re.compile(r"^sha256[:=]([0-9a-fA-F]{64})$")
_CERTUTIL_RE = re.compile(
    r"^\s*sha256\s*\((.+?)\)\s*=\s*([0-9a-fA-F]{64})\s*$", re.IGNORECASE)


def _clean_token(tok: str) -> str:
    """清单里的文件名 token：去掉引号、二进制模式前缀 * 与前后空白。"""
    return str(tok or "").strip().strip('"').strip("'").lstrip("*")


def sha256_of(path: str, chunk: int = 1 << 20) -> str:
    """流式计算文件 sha256（小写十六进制）；读不到文件返回 ''。

    流式是为了不把几十 MB 的安装包一次性读进内存——更新链路跑在托盘后台
    线程里，一次大块分配会让它自己成为被清理的对象。
    """
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while True:
                buf = f.read(chunk)
                if not buf:
                    break
                h.update(buf)
    except OSError:
        return ""
    return h.hexdigest()


def find_checksums_asset(assets):
    """从 Release 资产里挑 sha256 清单；没有则返回 None。"""
    for a in assets or ():
        name = str(a.get("name") or "")
        url = str(a.get("browser_download_url") or a.get("url") or "")
        if CHECKSUMS_ASSET_RE.match(name) and url:
            return {"name": name, "url": url}
    return None


def parse_checksums(text: str, name: str):
    """从 sha256 清单文本里取出指定资产的期望摘要；取不到返回 None。

    兼容三种常见写法，都是 CI 或用户手工核对时会遇到的：
      "<hex>  <name>"        coreutils sha256sum（CI 用这种）
      "<hex> *<name>"        二进制模式，PowerShell 的 Get-FileHash 常配这种
      "SHA256(<name>)= <hex>" Windows certutil -hashfile
    """
    want = _clean_token(name).lower()
    if not want:
        return None
    for raw in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _CERTUTIL_RE.match(line)
        if m and _clean_token(m.group(1)).lower() == want:
            return m.group(2).lower()
        hexes, names = [], []
        for tok in line.split():
            t = _clean_token(tok).lower()
            if _HEX64_RE.match(t):
                hexes.append(t)
            elif _SHA256_TAG_RE.match(t):
                hexes.append(_SHA256_TAG_RE.match(t).group(1).lower())
            else:
                names.append(t)
        if hexes and want in names:
            return hexes[0]
    return None


def _format_net_err(e) -> str:
    """把原始网络异常格式化为人性化提示（去除丑陋的 urlopen 内部包装）。"""
    msg = str(e or "")
    if "UNEXPECTED_EOF_WHILE_READING" in msg or "EOF occurred" in msg:
        return "网络 SSL 连接中断（代理或握手异常）"
    if "timed out" in msg.lower() or "timeout" in msg.lower():
        return "网络连接超时"
    if "connection refused" in msg.lower():
        return "网络连接被拒绝"
    return msg


def fetch_checksums(url: str, timeout: int = 30, cfg: dict = None) -> dict:
    """下载 Release 上的 sha256 清单（几 KB 文本）。"""
    req = urllib.request.Request(url, headers={"User-Agent": f"MemGuard/{__version__}"})
    try:
        with _open(req, timeout, cfg) as resp:
            return {"ok": True, "text": resp.read().decode("utf-8", "replace")}
    except Exception as e:
        if resolve_proxy(cfg):
            log(f"下载 sha256 清单经代理异常（{e}），改直连重试一次")
            try:
                direct_req = urllib.request.Request(url, headers={"User-Agent": f"MemGuard/{__version__}"})
                with _open(direct_req, timeout, cfg, direct=True) as resp:
                    return {"ok": True, "text": resp.read().decode("utf-8", "replace")}
            except Exception as e2:
                return {"ok": False, "msg": f"下载 sha256 清单失败：{_format_net_err(e)}（直连亦失败：{_format_net_err(e2)}）"}
        return {"ok": False, "msg": f"下载 sha256 清单失败：{_format_net_err(e)}"}


def verify_asset(path: str, expected: str) -> dict:
    """比对下载文件的 sha256。

    expected 为空表示无从校验（Release 没给摘要）：这时返回 skipped=True，
    由调用方决定是硬失败还是放行——自动更新默认硬失败。
    """
    want = str(expected or "").strip().lower()
    if not want:
        return {"ok": False, "skipped": True, "msg": "Release 未提供 sha256 摘要"}
    got = sha256_of(path)
    if not got:
        return {"ok": False, "msg": "已下载的文件读取不到，无法校验"}
    if got != want:
        return {"ok": False, "msg": "sha256 校验不通过（文件与 Release 清单不一致）"}
    return {"ok": True, "sha256": got}


def purge_stale_backup() -> None:
    """删掉上次更新遗留的旧版备份。

    便携自替换成功后 .bak 已无用，留着只会在安装目录里多一个大型可执行文件，
    既让用户困惑也容易被安全软件单独报毒。脏启动路径（批处理没跑完就被杀）
    留下的残留同样在这里清掉。
    """
    exe = _frozen_exe()
    if not exe:
        return
    try:
        bak = exe + ".bak"
        if os.path.exists(bak):
            os.remove(bak)
    except OSError:
        pass


def due_for_check(cfg: dict, now=None) -> bool:
    """后台静默检查的节流判断：开关打开且距上次检查超过设定间隔才返回 True。"""
    cfg = cfg or {}
    if not cfg.get("auto_update", True):
        return False
    try:
        hours = float(cfg.get("update_check_hours", DEFAULT_CHECK_HOURS) or 0)
    except (TypeError, ValueError):
        # 脏值不能把后台检查悄悄关成「永远不查」：回落默认间隔
        hours = DEFAULT_CHECK_HOURS
    if hours <= 0:
        return False
    try:
        last = float(cfg.get("last_update_check", 0) or 0)
    except (TypeError, ValueError):
        last = 0.0
    return (time.time() if now is None else now) - last >= hours * 3600


def _read_release_json(url: str, timeout: int, cfg: dict, direct: bool = False) -> dict:
    """读一次 Release JSON。

    每次都新建 Request：urllib 的 ProxyHandler 会**原地**改写请求对象
    （`set_proxy` 把 host 换成代理地址），复用同一个对象重试等于又走一遍代理——
    真机踩过：代理被限流后「直连重试」照样 403。
    """
    req = urllib.request.Request(url, headers={
        "User-Agent": f"MemGuard/{__version__}",
        "Accept": "application/vnd.github+json",
    })
    with _open(req, timeout, cfg, direct=direct) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def fetch_latest_release(timeout: int = 8, cfg: dict = None) -> dict:
    """查询 GitHub 最新 Release。

    返回 {"ok": True, "tag", "url", "newer", "assets"} 或 {"ok": False, "msg"}。
    仅用标准库 urllib，PyInstaller 打包后无需额外依赖。

    经代理失败（被限流 403/429、或代理链路断流 SSL EOF / 超时等）时自动改直连重试一次：
    查询接口只有几 KB，直连往往反而通畅；这一步直连成功也不影响后续大包下载仍走代理。
    """
    url = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
    proxy_used = resolve_proxy(cfg)
    try:
        data = _read_release_json(url, timeout, cfg)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"ok": False, "msg": "该仓库暂无 Release（或不可访问）"}
        if e.code in (403, 429) and proxy_used:
            log(f"检查更新经代理被限流（HTTP {e.code}），改直连重试一次")
            try:
                data = _read_release_json(url, timeout, cfg, direct=True)
            except Exception as e2:
                return {"ok": False,
                        "msg": f"检查更新失败：HTTP {e.code}（代理出口被限流，直连也没通：{_format_net_err(e2)}）"}
        elif e.code in (403, 429):
            return {"ok": False,
                    "msg": f"检查更新失败：HTTP {e.code}（GitHub 匿名 API 配额可能已用尽，稍后再试）"}
        elif proxy_used:
            log(f"检查更新代理异常（HTTP {e.code}），改直连重试一次")
            try:
                data = _read_release_json(url, timeout, cfg, direct=True)
            except Exception as e2:
                return {"ok": False, "msg": f"检查更新失败：HTTP {e.code}（直连亦失败：{_format_net_err(e2)}）"}
        else:
            return {"ok": False, "msg": f"检查更新失败：HTTP {e.code}"}
    except Exception as e:
        if proxy_used:
            log(f"检查更新经代理网络异常（{e}），改直连重试一次")
            try:
                data = _read_release_json(url, timeout, cfg, direct=True)
            except Exception as e2:
                return {"ok": False, "msg": f"检查更新失败：{_format_net_err(e)}（改直连亦失败：{_format_net_err(e2)}）"}
        else:
            return {"ok": False, "msg": f"检查更新失败：{_format_net_err(e)}{_proxy_hint(cfg)}"}

    tag = str(data.get("tag_name") or "").strip()
    if not tag:
        return {"ok": False, "msg": "最新 Release 缺少版本号"}
    assets = [
        {"name": str(a.get("name") or ""),
         "url": str(a.get("browser_download_url") or "")}
        for a in (data.get("assets") or []) if isinstance(a, dict)
    ]
    return {
        "ok": True,
        "tag": tag,
        "url": data.get("html_url") or f"https://github.com/{REPO_SLUG}/releases",
        "newer": _parse_version(tag) > _parse_version(__version__),
        "assets": assets,
    }


def record_check(now=None) -> None:
    """把「已检查」时间落盘：重启后不会立刻再查（弱网与 API 限流时更重要）。"""
    ts = round(float(time.time() if now is None else now), 3)
    try:
        update_config({"last_update_check": ts})
    except Exception as e:
        log(f"记录更新检查时间失败: {e!r}")


def _set_notified(tag: str) -> None:
    """记住已经气泡提醒过的版本，避免同一版本反复提醒。"""
    try:
        update_config({"update_notified_tag": tag})
    except Exception:
        pass


def check_and_notify(cfg: dict, notify=None, on_ready=None, now=None,
                     progress=None) -> dict:
    """检查一次更新并按结果安静处理，返回摘要 dict（供 CLI 与测试断言）。

    - 失败 / 已最新：只写日志，不打扰；
    - 有新版本：发一条气泡（每版本一次）；配了「下载后自动安装」则直接走安装；
    - 不打开浏览器：更新一律在程序内下载安装（v1.29.3 起），跳转网页留给用户自己。
    """
    record_check(now)
    r = fetch_latest_release(cfg=cfg)
    if not r.get("ok"):
        log(r.get("msg", "检查更新失败"))
        return {"ok": False, "action": "none", "msg": r.get("msg", "检查更新失败")}
    if not r["newer"]:
        log(f"已是最新版本 v{__version__}")
        _set_notified("")
        return {"ok": True, "tag": r["tag"], "newer": False, "action": "none",
                "msg": f"已是最新版本（v{__version__}）"}

    tag = r["tag"]
    log(f"发现新版本 {tag}（当前 v{__version__}）")
    if (cfg or {}).get("auto_install"):
        # 全屏让路护栏：若前台为全屏游戏/视频，暂缓自动安装避免突发打扰
        if bool((cfg or {}).get("fs_pause", True)):
            try:
                from .foreground import is_fullscreen
                if is_fullscreen():
                    log(f"检测到前台全屏运行中，暂缓自动安装更新 {tag}")
                    return {"ok": True, "tag": tag, "newer": True, "action": "postponed",
                            "msg": "全屏暂停自动安装更新"}
            except Exception:
                pass
        if notify:
            try:
                notify(f"正在下载并安装 {tag}，完成后自动重启", "MemGuard 更新")
            except Exception:
                pass
        return install_latest(cfg, on_ready=on_ready, release=r, progress=progress)
    if str((cfg or {}).get("update_notified_tag") or "") != tag:
        _set_notified(tag)
        if notify:
            try:
                notify(f"发现新版本 {tag}（当前 v{__version__}）\n"
                       f"右键托盘 → 立即更新到最新版", "MemGuard 更新")
            except Exception:
                pass
    return {"ok": True, "tag": tag, "newer": True, "action": "notify",
            "msg": f"发现新版本 {tag}"}



def _verify_download(asset: dict, assets, path: str, cfg: dict = None) -> dict:
    """下载后的完整性校验：取清单 → 找摘要 → 比对，任何一步不通都算失败。
    """
    cks = find_checksums_asset(assets)
    if not cks:
        return {"ok": False,
                "msg": "Release 缺少 sha256 清单，已取消安装（可在配置里关掉 sha256 校验）"}
    fetched = fetch_checksums(cks["url"], cfg=cfg)
    if not fetched.get("ok"):
        return {"ok": False, "msg": fetched.get("msg", "下载 sha256 清单失败")}
    expected = parse_checksums(fetched.get("text"), asset.get("name"))
    if not expected:
        return {"ok": False,
                "msg": f"sha256 清单里没有 {asset.get('name')} 的摘要，已取消安装"}
    v = verify_asset(path, expected)
    if not v.get("ok"):
        return {"ok": False, "msg": v.get("msg", "sha256 校验不通过")}
    return v

def install_latest(cfg: dict, on_ready=None, release: dict = None,
                   progress=None) -> dict:
    """下载最新版并静默安装 / 自替换。成功时进程被引导批处理重启，不再返回。

    on_ready 在引导批处理启动前回调：调用方在这里停托盘、收图标，保证目标 exe
    不被占用。任何失败都在动手前返回 {"ok": False, ...}，托盘可继续正常运行。
    """
    exe = _frozen_exe()
    if not exe:
        return {"ok": False, "action": "none",
                "msg": "源码运行模式无法自更新：没有可替换的 exe，请 git pull 后重新打包"}
    r = release or fetch_latest_release(cfg=cfg)
    if not r.get("ok"):
        return {"ok": False, "action": "none", "msg": r.get("msg", "检查更新失败")}
    if not r.get("newer"):
        return {"ok": False, "action": "none",
                "msg": f"已是最新版本（v{__version__}）"}
    asset = pick_asset(r.get("assets"), prefer="setup" if is_installed_layout() else "portable")
    if not asset:
        return {"ok": False, "action": "none",
                "msg": "Release 里没有可用安装包（需要 mem_guard.exe 或 MemGuard-Setup-x.y.z.exe），已取消更新"}

    tag = str(r["tag"])
    safe_tag = re.sub(r"[^0-9A-Za-z._-]", "_", tag)
    tmp_dir = tempfile.gettempdir()
    new_path = os.path.join(tmp_dir, f"mem_guard_update_{safe_tag}.exe")
    d = download_asset(asset["url"], new_path, cfg=cfg, progress=progress)
    if not d.get("ok"):
        return {"ok": False, "action": "none", "msg": d.get("msg", "下载失败")}
    # 完整性校验：自动更新链路上唯一一道「装进机器的确实是作者发的那个包」的
    # 关卡。默认硬失败——Release 一定带 sha256 清单（CI 生成并一起上传），
    # 缺清单 / 摘要对不上 / 清单里没这个文件，一律在动手安装前中止。
    if bool((cfg or {}).get("verify_update_sha256", True)):
        v = _verify_download(asset, r.get("assets"), new_path, cfg=cfg)
        if not v.get("ok"):
            # 校验不过的包当场删掉：引导批处理下一步就要 move 它，留着就是个
            # 未校验的可执行文件躺在临时目录里。
            try:
                if os.path.exists(new_path):
                    os.remove(new_path)
            except OSError:
                pass
            log(f"更新包 sha256 校验失败：{v.get('msg', '')}")
            return {"ok": False, "action": "none", "msg": v.get("msg", "sha256 校验不通过")}
        log(f"更新包 sha256 校验通过（{str(v.get('sha256', ''))[:12]}…）")
    log(f"更新包下载完成（{asset['name']}），准备切换到 {tag}")

    pid = os.getpid()
    parent_pid = _parent_bootloader_pid(exe)
    if is_installed_layout():
        boot_cmd = setup_boot_cmd(pid, new_path, os.path.dirname(exe),
                                  parent_pid=parent_pid)
    else:
        # 便携布局顺带刷新 exe 同目录的 sha256 清单：exe 与 checksums.txt 必须
        # 同版本，否则启动自校验会对新 exe 误报「与清单不一致」。失败静默降级
        # （清单缺失只影响自校验精度，不该挡更新）。
        ck_path = None
        cks = find_checksums_asset(r.get("assets"))
        if cks:
            fetched = fetch_checksums(cks["url"], cfg=cfg)
            if fetched.get("ok") and fetched.get("text"):
                ck_path = os.path.join(
                    tmp_dir, f"mem_guard_update_{safe_tag}_checksums.txt")
                try:
                    with open(ck_path, "w", encoding="utf-8", newline="\n") as fh:
                        fh.write(fetched["text"])
                except OSError:
                    ck_path = None
        boot_cmd = portable_boot_cmd(pid, new_path, exe,
                                     parent_pid=parent_pid, ck_path=ck_path)
    boot_path = os.path.join(tmp_dir, f"mem_guard_update_boot_{pid}.cmd")
    try:
        _write_boot_cmd(boot_path, boot_cmd)
    except Exception as e:
        return {"ok": False, "action": "none", "msg": f"写入更新脚本失败：{e}"}

    env = pyi_clean_env(os.environ)
    try:
        subprocess.Popen(
            ["cmd", "/c", boot_path],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
            env=env,
        )
    except Exception as e:
        return {"ok": False, "action": "none", "msg": f"启动更新脚本失败：{e}"}
    if on_ready:
        try:
            on_ready()
        except Exception:
            pass
    # 引导批处理在等本进程退出；留半秒让托盘把图标收干净
    time.sleep(0.5)
    log(f"MemGuard 退出以完成到 {tag} 的更新")
    os._exit(0)
