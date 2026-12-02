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
# 公司内网 / aTrust VPN
# ---------------------------------------------------------------------------
# 新闻站 tbeanews.tbea.com 属于公司内网资源，离开内网时页面会一直转圈、
# 接口请求超时。用户已装 aTrust（深信服）VPN，检测它在不在运行，
# 好在"卡住"时给出对得上的提示。
ATRUST_IMAGES = ("aTrustAgent.exe", "aTrustTray.exe", "aTrustXtunnel.exe")


def is_atrust_running() -> bool:
    """aTrust VPN 客户端是否在运行（任一进程存在即可）。"""
    for image in ATRUST_IMAGES:
        try:
            if newsapi._pids(image):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def vpn_hint() -> str:
    """给用户看的一句提示：推荐用 aTrust 连公司内网后重试。"""
    if is_atrust_running():
        return ("新闻资讯加载很慢或卡住了：很可能是 aTrust 还没连上公司内网。"
                "请确认 aTrust 已连接公司内网，再点「重试」。")
    return ("新闻资讯加载很慢或卡住了：新闻站在公司内网，"
            "请先用 aTrust VPN 连接公司内网，再点「重试」。")


def network_reachable(timeout: float = 8.0) -> bool:
    """轻量探测新闻站是否可达（走公开列表接口，不依赖 token）。

    用于区分"卡住是因为没连内网/VPN"还是"登录态问题"：
    真正连上内网时，即便接口慢，8 秒基本也能拿到响应；完全连不上
    才会超时。返回 True 表示内网通。
    """
    try:
        api = NewsApi("", timeout=timeout)
        items, _count = api.list_page("", 1, 1)
        return True
    except Exception:  # noqa: BLE001
        return False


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
    _ensure_dpi_aware()      # 坐标点击必须先声明 DPI 感知，否则会被系统缩放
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


_dpi_ready = False


def _ensure_dpi_aware() -> None:
    """声明进程 DPI 感知（每进程一次）。

    这是坐标点击准不准的**决定性前提**：本机系统 DPI=120（125%），
    如果进程不是 DPI 感知的，SetCursorPos 传的坐标会被系统再乘 1.25，
    传 y=288 实际落到 y=360（"我的日程"），于是怎么点都点偏——
    2.0.1~2.0.6 反复"点错板块"的真正根因。
    """
    global _dpi_ready
    if _dpi_ready or os.name != "nt":
        return
    _dpi_ready = True
    try:
        user32 = ctypes.windll.user32
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


def _dismiss_overlays(user32, hwnd, rect) -> None:
    """收起可能遮挡左侧栏的提示浮层（如「已自动切换至个人版」）。

    做法：按一次 Esc，再点一下窗口顶部搜索栏右侧的空白区——
    那里不会触发任何菜单，但能把焦点/浮层收掉。失败静默。
    """
    try:
        VK_ESCAPE = 0x1B
        user32.keybd_event(VK_ESCAPE, 0, 0, 0)
        user32.keybd_event(VK_ESCAPE, 0, 2, 0)   # KEYEVENTF_KEYUP
        time.sleep(0.25)
        # 点搜索栏右侧空白（约窗口宽度 78% 处、顶部 40px），避免误触菜单
        w = rect.right - rect.left
        bx = rect.left + int(w * 0.78)
        by = rect.top + 40
        user32.SetCursorPos(bx, by)
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        time.sleep(0.2)
    except Exception:  # noqa: BLE001
        pass


# 「新闻资讯」菜单项相对窗口顶部的**固定物理像素**偏移。
# 前提：进程必须先声明 DPI 感知（见 _ensure_dpi_aware）——否则坐标会被
# 系统按 125% 再缩放，传 340 实际落到 425，怎么点都偏。
# 声明 DPI 感知后，1500×950 与 1219×750 两种窗口下 rect.top+340
# 都精确命中新闻资讯（菜单是固定像素布局，不随窗口尺寸变化）。
_NEWS_MENU_OFFSET = 340


def _grab_left_column(rect) -> list:
    """全屏抓取…… 不，只抓窗口左边缘一条竖带，返回每个浅色文字行的屏幕 y。

    为什么不用 PrintWindow 截窗口：实测窗口截图坐标与鼠标坐标存在约 80px
    的系统性偏移（非 DPI），用窗口相对坐标点击会点偏。直接抓屏幕像素、
    定位左侧栏文字行的真实屏幕 y，点击才准。

    返回 [(center_y), ...]（屏幕绝对坐标），失败返回 []。
    """
    try:
        gdi = ctypes.WinDLL("gdi32")
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        SW = user32.GetSystemMetrics(0)
        SH = user32.GetSystemMetrics(1)
        hdc = user32.GetDC(0)
        mem = gdi.CreateCompatibleDC(hdc)
        bmp = gdi.CreateCompatibleBitmap(hdc, SW, SH)
        gdi.SelectObject(mem, bmp)
        gdi.BitBlt(mem, 0, 0, SW, SH, hdc, 0, 0, 0x00CC0020)

        class _BIH(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        bi = _BIH()
        bi.biSize = ctypes.sizeof(_BIH)
        bi.biWidth = SW
        bi.biHeight = -SH
        bi.biPlanes = 1
        bi.biBitCount = 32
        buf = ctypes.create_string_buffer(SW * SH * 4)
        gdi.GetDIBits(mem, bmp, 0, SH, buf, ctypes.byref(bi), 0)
        raw = buf.raw
        gdi.DeleteObject(bmp)
        gdi.DeleteDC(mem)
        user32.ReleaseDC(0, hdc)

        # 只在窗口左边缘一条竖带里找浅色文字（避开右侧亮色内容）
        x0 = max(0, rect.left + 40)
        x1 = max(x0 + 1, rect.left + 150)
        y0 = max(0, rect.top)
        y1 = min(SH, rect.bottom)
        stride = SW * 4
        rows = []
        start = None
        for y in range(y0, y1):
            base = y * stride
            cnt = 0
            for x in range(x0, x1):
                p = base + x * 4
                if raw[p] > 140 and raw[p + 1] > 140 and raw[p + 2] > 140:
                    cnt += 1
                    if cnt >= 4:
                        break
            if cnt >= 4:
                if start is None:
                    start = y
            else:
                if start is not None:
                    if y - start >= 4:
                        rows.append((start + y - 1) // 2)
                    start = None
        if start is not None and y1 - start >= 4:
            rows.append((start + y1 - 1) // 2)
        return rows
    except Exception:  # noqa: BLE001
        return []


def open_news_section(log: LogFn = _noop) -> bool:
    """自动点击左侧「新闻资讯」，让客户端访问新闻站并下发 token。

    token 只有客户端访问新闻站时才会下发，所以这一步必须自动完成。

    定位策略：还原并置前主窗口后，点「窗口顶部 + 162 物理像素」——
    这是实测出来的「新闻资讯」菜单项固定偏移（975×608 与 1200×760 两种
    窗口下都精确命中，左侧栏菜单不随窗口缩放）。

    不能用窗口高度比例、也不能按"左侧栏第 N 个文字行"：
    顶部头像/搜索区会混进序号、组织架构那行常被漏检，导致点偏到
    应用中心/组织架构/视频会议（2.0.1~2.0.4 反复踩的就是这两个坑）。

    返回是否发出点击（不代表 token 一定拿到）。
    """
    hwnd, user32 = _main_window()
    if hwnd is None:
        log("  没找到钉钉版主窗口，无法自动打开新闻资讯。")
        return False
    try:
        from ctypes import wintypes
        user32.ShowWindow(hwnd, 9)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.8)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w < 300 or h < 250:
            log(f"  窗口尺寸异常（{w}x{h}），跳过自动点击。")
            return False
        # 先把窗口拉到前台并"洗一次"焦点：钉钉客户端偶尔会弹
        # 「已自动切换至个人版」这类绿色提示浮层，盖住左侧栏，
        # 导致点击被浮层吃掉、菜单根本不切换（用户看到的"点不到"）。
        # 按 Esc + 点一下窗口空白处，让浮层收起。
        user32.SetForegroundWindow(hwnd)
        _dismiss_overlays(user32, hwnd, rect)

        click_x = rect.left + 90
        # 「新闻资讯」菜单项相对窗口顶部是**固定物理像素偏移 162**：
        # 975×608 与 1200×760 两种窗口下点 rect.top+162 都精确命中新闻资讯。
        # 注意 GetWindowRect 返回的已是物理像素，本机 DPI=120 也不能再乘 1.25，
        # 否则会多点 40px 落到「组织架构」（2.0.4 踩过这个坑）。
        click_y = rect.top + _NEWS_MENU_OFFSET
        x, y = click_x, click_y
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
    """在内存候选里找第一个真正能通过登录校验的 token。

    注意超时：校验走 check_login → 需要打 detail 接口，实测 20~30 秒。
    以前这里只给 timeout=10，必然超时，于是**把有效 token 全判成
    "登录超时"**（用户遇到的"已登录却一直失败"就是这么来的）。
    现在给足时间，并且区分三态：
      - ok      ：服务端确认可用
      - expired ：服务端明确回"登录超时"，真的失效
      - unknown ：超时/抖动，判不了，不冤枉 token
    """
    tokens = tokens_from_home()
    if not tokens:
        return ""
    from concurrent.futures import ThreadPoolExecutor

    def probe(token: str) -> str:
        try:
            return NewsApi(token, timeout=35).check_login()
        except Exception:  # noqa: BLE001
            return "unknown"

    if status is not None and len(tokens) > 1:
        status(f"发现 {len(tokens)} 个候选 token，正在逐个校验…")
    with ThreadPoolExecutor(max_workers=min(6, len(tokens))) as pool:
        results = list(pool.map(probe, tokens))
    # 先取确认可用的
    for token, state in zip(tokens, results):
        if state == "ok":
            return token
    # 没有确认可用的：把"判不了"的留给调用方去试，总比直接判死好
    for token, state in zip(tokens, results):
        if state == "unknown":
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
    on_stuck=None,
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
    # 给足时间：校验走 detail 接口，实测 13~35 秒。以前只给 15 秒，
    # 一次完整校验都跑不完就判失败（用户"已登录却读不到 token"的原因之一）。
    token = watch_token(state_path, timeout=45, log=log, status=status,
                        stop_event=stop_event)
    if token:
        return token

    # 兜底：自动点击后仍未读到 token（可能是页面异常/登录态失效）。
    # 提示一次，交给 UI 的后台 watcher 继续等；用户也可手动点一下新闻资讯。
    # 超时：先判断是不是"没连公司内网"导致的页面卡住。
    # 内网通 → 只是登录态问题；内网不通 → 强烈建议用 aTrust 连内网后重试。
    if on_stuck is not None:
        if not network_reachable():
            log("  新闻站连不上：多半是没有连接公司内网。")
            try:
                on_stuck(vpn_hint())
            except Exception:  # noqa: BLE001
                pass
            status("连不上新闻站，建议先连公司内网")
            return ""
    log("")
    log("还没有读到登录信息。请确认钉钉版 e+ 已登录，并点开左侧「新闻资讯」。")
    log("程序会在后台继续等待，读到后自动接管，不用再点其它按钮。")
    status("等待登录 / 打开「新闻资讯」…")
    # 不在这里长时间阻塞：交给 UI 起一个后台 watcher。
    return ""


def refresh_token(
    state_path: Path,
    candidates: Iterable[str] = (),
    log: LogFn = _noop,
    status: StatusFn = _noop,
    stop_event=None,
    on_stuck=None,
) -> str:
    """「刷新 Token」按钮：强制重新抓取一次登录信息（忽略缓存）。

    和 auto_prepare 的区别：不信任缓存 token，直接还原客户端 → 自动打开
    「新闻资讯」→ 扫描内存里的候选 → 校验出有效值保存返回。
    一次调用内最多尝试两轮，每轮之间重新尝试点开新闻资讯。
    """
    exe = find_home_exe(candidates, log)
    if exe is not None and not is_home_running():
        status("正在启动钉钉版 e+…")
        launch_home(exe, log)
    if not is_home_running():
        status("钉钉版 e+ 没有在运行")
        log("  没找到正在运行的钉钉版 e+，无法抓取 Token。")
        return ""

    for attempt in range(1, 3):
        if stop_event is not None and stop_event.is_set():
            return ""
        status(f"正在打开新闻资讯（第 {attempt} 次）…")
        bring_home_to_front()
        open_news_section(log)

        # 同 watch_token：校验要打 detail 接口（13~35 秒），给 12 秒必然
        # 一次都校验不完，会把有效 token 误判成失败。
        deadline = time.time() + 45
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return ""
            tokens = tokens_from_home()
            if tokens:
                token = find_valid_token_from_home(status=status)
                if token:
                    newsapi.remember_token(state_path, token, "刷新Token")
                    log("  已抓取到有效 Token（来自钉钉版 e+）。")
                    return token
                status("抓到 token 但服务端说已过期：请在客户端重新登录")
                log("  内存里有 token，但服务端返回「登录超时」——登录态已过期，"
                    "请先在钉钉版 e+ 重新登录再刷新。")
                return ""
            time.sleep(2)
        if attempt == 1:
            log("  这一轮没读到，重新打开一次新闻资讯再试…")
            time.sleep(2)

    # 两轮都没抓到：判断是不是没连公司内网，给用户明确建议。
    if on_stuck is not None and not network_reachable():
        log("  新闻站连不上：多半是没有连接公司内网。")
        try:
            on_stuck(vpn_hint())
        except Exception:  # noqa: BLE001
            pass
        status("连不上新闻站，建议先连公司内网")
        return ""
    status("没有抓到有效 Token")
    return ""
