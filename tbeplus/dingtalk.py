"""钉钉版 e+（新版 TBeHome）的启动与 token 接管。

和旧版 TBe.exe 完全分开：

- 只查找、只启动 ``TBeHome.exe``，代码里没有任何回退到 TBe.exe 的分支；
- 不依赖 CDP：新版是钉钉 CEF 壳，实测不接受 ``--remote-debugging-port``；
- 登录态已经在客户端里时，直接从 TBeHome 进程内存读取 ``tbea_art_token``，
  校验有效后写入 state.json，之后点赞走纯 HTTP，客户端可以关掉；
- 首次未登录时，把客户端窗口带到前台，等用户点开「e+ → 新闻资讯」，
  后台每 2 秒重试一次，读到 token 就自动接管。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, List, Optional

from . import newsapi
from .newsapi import NewsApi

LogFn = Callable[[str], None]
StatusFn = Callable[[str], None]
_noop = lambda *_: None  # noqa: E731

HOME_IMAGE = "TBeHome.exe"


# ---------------------------------------------------------------------------
# 基础
# ---------------------------------------------------------------------------
def is_home_running() -> bool:
    return bool(newsapi._pids(HOME_IMAGE))


def home_pids() -> List[int]:
    return newsapi._pids(HOME_IMAGE)


# ---------------------------------------------------------------------------
# 查找 TBeHome.exe
# ---------------------------------------------------------------------------
def _valid(path: Optional[Path]) -> Optional[Path]:
    """硬约束：只接受 TBeHome.exe，绝不返回旧版 TBe.exe。"""
    if path is None:
        return None
    try:
        path = path.resolve()
    except OSError:
        return None
    if not path.is_file() or path.name.lower() != HOME_IMAGE.lower():
        return None
    return path


def _from_configured(candidates: Iterable[str]) -> Optional[Path]:
    for item in candidates:
        path = _valid(Path(item))
        if path:
            return path
    return None


def _from_running() -> Optional[Path]:
    from . import winproc
    for pid in winproc.pids(HOME_IMAGE):
        path = winproc.exe_path(pid)
        if path is not None:
            found = _valid(path)
            if found:
                return found
    return None


def _install_roots() -> List[Path]:
    roots: List[Path] = []
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        value = os.environ.get(env)
        if value:
            roots.append(Path(value))
    for letter in "CDEFGH":
        drive = Path(f"{letter}:\\")
        if drive.exists():
            roots.append(drive / "Program Files")
            roots.append(drive / "Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "Programs")
    return roots


def _from_common_dirs() -> Optional[Path]:
    patterns = (
        "TBeHome/main/current/TBeHome.exe",
        "TBeHome/TBeHome.exe",
        "*/TBeHome/main/current/TBeHome.exe",
        "*/TBeHome/TBeHome.exe",
    )
    for root in _install_roots():
        if not root.is_dir():
            continue
        for pattern in patterns:
            try:
                for path in root.glob(pattern):
                    found = _valid(path)
                    if found:
                        return found
            except OSError:
                continue
    return None


def _from_registry() -> Optional[Path]:
    from . import winproc
    for info in winproc.iter_uninstall():
        blob = " ".join(str(v) for v in info.values())
        if "tbehome" not in blob.lower() and "钉钉版" not in blob:
            continue
        for field in ("InstallLocation", "DisplayIcon"):
            text = str(info.get(field) or "").strip().strip('"')
            if not text:
                continue
            path = Path(text.split(",")[0])
            candidates = [path]
            if path.is_file():
                candidates.append(path.parent / "main" / "current" / HOME_IMAGE)
            for base in list(candidates):
                if base.is_dir():
                    candidates += [
                        base / "TBeHome.exe",
                        base / "main" / "current" / "TBeHome.exe",
                    ]
            for item in candidates:
                found = _valid(item)
                if found:
                    return found
    return None


def find_home_exe(candidates: Iterable[str] = (), log: LogFn = _noop) -> Optional[Path]:
    """按可靠性查 TBeHome.exe；绝不回退到旧版客户端。"""
    path = _from_configured(candidates)
    if path:
        log(f"用配置里的钉钉版路径：{path}")
        return path
    for label, func in (
        ("正在运行的 TBeHome 进程", _from_running),
        ("常见安装目录", _from_common_dirs),
        ("卸载注册表项", _from_registry),
    ):
        log(f"  查找钉钉版 e+：{label} …")
        try:
            path = func()
        except Exception as exc:  # noqa: BLE001
            log(f"    （{label} 出错：{exc}）")
            continue
        if path:
            log(f"  找到：{path}")
            return path
    log("  没有找到钉钉版 e+（TBeHome.exe）。")
    log("  请先安装新版客户端，或在「账号与连接」里手动指定 TBeHome.exe。")
    return None


# ---------------------------------------------------------------------------
# 启动 / 前台
# ---------------------------------------------------------------------------
def launch_home(exe: Path, log: LogFn = _noop) -> bool:
    if is_home_running():
        log("钉钉版 e+ 已经在运行。")
        return True
    log(f"启动钉钉版 e+：{exe}")
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        subprocess.Popen([str(exe)], cwd=str(exe.parent), close_fds=True,
                         creationflags=flags)
    except OSError as exc:
        log(f"  启动失败：{exc}")
        return False
    deadline = time.time() + 45
    while time.time() < deadline:
        if is_home_running():
            log("  客户端已启动。")
            time.sleep(2)
            return True
        time.sleep(1)
    log("  等了 45 秒还没看到 TBeHome 进程。")
    return False


def _main_window():
    """找到 TBeHome 的主窗口（类名 StandardFrame_DingTalk）。

    返回 (hwnd, user32)；找不到返回 (None, None)。只用 Win32，零依赖。
    """
    if os.name != "nt" or not is_home_running():
        return None, None
    from ctypes import wintypes

    pids = set(home_pids())
    user32 = ctypes.windll.user32
    EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    found = []

    def cb(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in pids:
            return True
        cls = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls, 128)
        if cls.value == "StandardFrame_DingTalk":
            found.append(hwnd)
        return True

    try:
        user32.EnumWindows(EnumProc(cb), 0)
    except Exception:  # noqa: BLE001
        return None, None
    return (found[0] if found else None), user32


def bring_home_to_front() -> bool:
    """把主窗口还原、移到屏幕内并置前。"""
    hwnd, user32 = _main_window()
    if hwnd is None:
        return False
    try:
        from ctypes import wintypes
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)      # SW_RESTORE
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        # 窗口被最小化到屏幕外(-25600)时挪回可见区域
        if rect.left < -1000 or rect.top < -1000 or rect.right <= rect.left:
            user32.SetWindowPos(hwnd, 0, 100, 60, 1100, 760, 0x0040)  # SWP_SHOWWINDOW
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


def open_news_section(log: LogFn = _noop) -> bool:
    """自动点击左侧「新闻资讯」，让客户端访问新闻站并下发 token。

    这是「一键开始」做到全自动的关键：不再干等用户手动点开新闻资讯。

    坐标定位（实测 1100×760 窗口，物理像素）：
      左侧栏「新闻资讯」在窗口相对 (61, 282)。
    为避免不同 DPI / 窗口尺寸失效：
      - 先把窗口固定到 1100×760 的已知尺寸（相对坐标才成立）；
      - 按相对比例换算点击点，并在纵向给几个候选位置兜底；
      - 只点一次主候选，失败时由上层 watcher 继续等（用户仍可手动点）。

    返回是否成功发出点击（不代表 token 一定拿到）。
    """
    hwnd, user32 = _main_window()
    if hwnd is None:
        log("  没找到钉钉版主窗口，无法自动打开新闻资讯。")
        return False
    try:
        from ctypes import wintypes
        # 固定窗口尺寸，保证下面的相对坐标成立
        user32.ShowWindow(hwnd, 9)
        user32.SetWindowPos(hwnd, 0, 100, 60, 1100, 760, 0x0040)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.8)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w < 400 or h < 300:
            log(f"  窗口尺寸异常（{w}x{h}），跳过自动点击。")
            return False
        # 实测坐标换算成比例；新闻资讯在左侧栏第 5 项
        x = rect.left + int(w * 61 / 1100)
        y = rect.top + int(h * 282 / 760)
        user32.SetCursorPos(x, y)
        user32.mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
        user32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
        log(f"  已自动点击「新闻资讯」（坐标 {x},{y}）。")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"  自动点击新闻资讯失败：{exc}")
        return False


# ---------------------------------------------------------------------------
# token
# ---------------------------------------------------------------------------
def tokens_from_home(limit: int = 40) -> List[str]:
    """从 TBeHome.exe 进程内存读出**全部**候选 token（未校验）。

    以前只保留 ``max(found)`` 那一个。问题是客户端里常常同时存在旧 token
    的残留（出现次数更多），真正的当前 token 反而排在后面，于是永远拿到
    过期值、一直"连接不上"。这里把所有候选按出现次数排序后返回，逐个校验。
    """
    found: dict = {}
    # 不要扫到第一个有命中的进程就停：CEF 是多进程，network 进程里的值更新。
    for pid in home_pids():
        newsapi._scan_process(pid, found, budget=800)
    if not found:
        return []
    ordered = sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))
    return [token for token, _count in ordered[:limit]]


def token_from_home() -> str:
    """兼容旧调用：返回出现次数最多的候选（不保证登录态有效）。"""
    tokens = tokens_from_home(limit=1)
    return tokens[0] if tokens else ""


def find_valid_token_from_home(status: Optional[StatusFn] = None) -> str:
    """在内存候选里找第一个真正能通过登录校验的 token。"""
    tokens = tokens_from_home()
    if not tokens:
        return ""
    from concurrent.futures import ThreadPoolExecutor

    def probe(token: str) -> bool:
        try:
            return NewsApi(token, timeout=10).check()
        except Exception:  # noqa: BLE001
            return False

    if status is not None and len(tokens) > 1:
        status(f"发现 {len(tokens)} 个候选 token，正在逐个校验…")
    with ThreadPoolExecutor(max_workers=min(6, len(tokens))) as pool:
        results = list(pool.map(probe, tokens))
    for token, ok in zip(tokens, results):
        if ok:
            return token
    return ""


def token_valid(token: str, timeout: float = 8.0) -> bool:
    if not token:
        return False
    try:
        return NewsApi(token, timeout=timeout).check()
    except Exception:  # noqa: BLE001
        return False


def watch_token(
    state_path: Path,
    timeout: float = 60.0,
    log: LogFn = _noop,
    status: StatusFn = _noop,
    stop_event=None,
    reopen_fn=None,
) -> str:
    """轮询 TBeHome 内存，读到有效 token 就缓存并返回。

    reopen_fn 可选：每隔一段时间重试自动打开「新闻资讯」（窗口刚启动、
    页面异常时第一次点击可能没生效）。它和 token 轮询在同一个线程里，
    不会额外创建 watcher。
    """
    deadline = time.time() + timeout
    last_note = 0.0
    last_reopen = time.time()
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return ""
        tokens = tokens_from_home()
        if tokens:
            token = find_valid_token_from_home(status=status)
            if token:
                newsapi.remember_token(state_path, token, "钉钉版e+内存")
                log("  已接管 token（来自钉钉版 e+），之后可纯 HTTP 运行。")
                return token
            # 有候选但全部过期：这不是"还没加载"，是客户端当前登录态已失效。
            status("token 已过期：请在客户端重新登录后点「重试」")
            log("  客户端内存里读到 token，但服务端返回「登录超时」——"
                "说明当前登录态已过期，不是网络问题。请在客户端重新登录。")
        else:
            # 没有候选 token：周期性重试自动打开新闻资讯
            now = time.time()
            if reopen_fn is not None and now - last_reopen >= 24:
                last_reopen = now
                try:
                    reopen_fn(log)
                except Exception:  # noqa: BLE001
                    pass
        now = time.time()
        if now - last_note > 8:
            last_note = now
            status("等待客户端登录 / 打开「新闻资讯」…")
        time.sleep(2)
    return ""


def auto_prepare(
    state_path: Path,
    candidates: Iterable[str] = (),
    log: LogFn = _noop,
    status: StatusFn = _noop,
    stop_event=None,
) -> str:
    """一键准备：优先复用缓存 token，否则启动新版客户端并接管。

    返回有效 token；失败返回空串。不会启动、也不会读取旧版 TBe.exe。
    """
    cached = newsapi.remembered_token(state_path)
    if cached:
        status("检查已缓存的 token…")
        if token_valid(cached):
            log("  沿用已缓存的 token，不需要启动客户端。")
            return cached
        log("  缓存 token 已失效，准备从钉钉版 e+ 重新读取。")

    exe = find_home_exe(candidates, log)
    if exe is None:
        status("没有找到钉钉版 e+")
        return ""
    if not launch_home(exe, log):
        status("钉钉版 e+ 启动失败")
        return ""

    # 关键：自动打开新闻资讯。token 只有客户端访问新闻站时才会下发，
    # 所以先还原窗口、自动点左侧「新闻资讯」，再等 token。
    # 用户无需手动展开 e+ → 新闻资讯。
    status("正在自动打开新闻资讯…")
    log("  正在自动打开钉钉版 e+ 的「新闻资讯」…")
    if not bring_home_to_front():
        log("  没找到客户端可见窗口，稍后再试。")
    if stop_event is not None and stop_event.is_set():
        return ""
    opened = open_news_section(log)
    if not opened:
        log("  自动点击没成功，仍在后台等待 token。")

    status("正在读取登录信息…")
    token = watch_token(state_path, timeout=15, log=log, status=status,
                        stop_event=stop_event)
    if token:
        return token

    # 兜底：自动点击后仍未读到 token（可能是页面异常/登录态失效）。
    # 提示一次，交给 UI 的后台 watcher 继续等；用户也可手动点一下新闻资讯。
    log("")
    log("还没有读到登录信息。请确认钉钉版 e+ 已登录，并点开左侧「新闻资讯」。")
    log("程序会在后台继续等待，读到后自动接管，不用再点其它按钮。")
    status("等待登录 / 打开「新闻资讯」…")
    # 不在这里长时间阻塞：交给 UI 起一个后台 watcher。
    return ""
