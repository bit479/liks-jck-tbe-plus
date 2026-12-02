"""图形界面：无边框沉浸式外壳 + 版本入口 + 三页工作台。

结构：
    ┌ 自绘标题栏（深色，与左侧导航连成一片）──────────────┐
    │ [图标] TBe+ 新闻资讯自动点赞            —  □  ×  │
    ├ 侧边导航 ┬ 页面标题栏 ──────────────────────────────┤
    │ 概览      │ 概览 / 运行日志 / 任务设置               │
    │ 运行日志  │                                        │
    │ 任务设置  │                                        │
    └──────────┴────────────────────────────────────────┘

进入软件先选版本（老版本 TBe+ / 钉钉版 TBe+），两套板块互不干扰。

所有控件自绘（见 widgets.py），不依赖 ttk 主题、不依赖第三方库。
旧版界面保留在 ui_classic.py，随时可以退回去。
"""

from __future__ import annotations

import asyncio
import os
import queue
import re
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from tkinter import (
    BOTH, LEFT, RIGHT, X, Y, BooleanVar, StringVar, Tk, filedialog, messagebox,
)

import tkinter as tk

from . import __version__ as VERSION
from . import client as client_mod
from . import dingtalk
from . import motion
from . import newsapi
from . import onboarding as OB
from . import theme as T
from . import widgets as W
from .app_icon import asset
from .config import APP_DIR, Config, load_config
from .engine import LikeEngine, parse_user_date, summarize
from .theme import C

TITLEBAR_H = 56

# 逐条日志里的状态文字 → 归类。API 模式打中文，页面模式打英文，两种都要认
STATUS_KINDS = (
    # 登录态失效单独归一类：它是一整批都点不了，不该混进"执行失败"
    ("登录失效", "auth"),
    ("登录超时", "auth"),
    ("auth-expired", "auth"),
    ("need-login", "auth"),
    ("点赞已受理待复查", "unclear"),
    ("新点赞", "liked"),
    ("已确认点赞", "liked"),
    ("原本已点赞", "already"),
    ("待点赞", "dry"),
    ("点赞失败", "failed"),
    ("读状态失败", "failed"),
    ("没看到状态变化", "failed"),
    ("like-unconfirmed", "unclear"),
    ("digg-unconfirmed", "unclear"),
    ("already-liked", "already"),
    ("liked", "liked"),
    ("digg-sent", "liked"),
    ("dry-run", "dry"),
    ("like-failed", "failed"),
    ("read-failed", "failed"),
    ("no-change", "failed"),
)

HOME = "home"
LOG = "log"
SETTINGS = "settings"
CONFIG = "config"
CONNECT = "connect"
VERSION_PAGE = "version"
PREFS = "prefs"

PAGE_TITLES = {
    HOME: "任务概览",
    LOG: "运行日志",
    SETTINGS: "任务设置",
    CONFIG: "配置管理",
    CONNECT: "账号与连接",
    VERSION_PAGE: "版本信息",
    PREFS: "偏好设置",
}
PAGE_CRUMBS = {
    HOME: "工作空间 / 任务概览",
    LOG: "工作空间 / 运行日志",
    SETTINGS: "自动化管理 / 任务设置",
    CONFIG: "自动化管理 / 配置管理",
    CONNECT: "自动化管理 / 账号与连接",
    VERSION_PAGE: "系统 / 版本信息",
    PREFS: "系统 / 偏好设置",
}

# 两个版本各自管自己的板块，互不影响
MODES = {
    "old": {
        "title": "老版本 TBe+",
        "sub": "TBe+ 桌面端 · 新闻资讯 / 开讲了 / 进出口公司新闻资讯",
        "desc": "传统 TBe+ 桌面客户端。需要重启并接管客户端，\n三个板块一次跑完，已赞过的自动跳过。",
        "tags": ["需要接管客户端", "3 个板块"],
        "boards": ["新闻资讯", "开讲了", "进出口公司新闻资讯"],
        "portal": ["新闻资讯", "开讲了"],
        "session": "进出口公司新闻资讯",
        "empty_log": "还没有日志。点「一键开始任务」即可自动完成准备并开始点赞。",
    },
    "dingtalk": {
        "title": "钉钉版 TBe+",
        "sub": "钉钉版 + 新闻资讯 · 自动处理订阅资讯",
        "desc": "新版钉钉套壳客户端左侧的「新闻资讯」，是所有订阅号的\n全部资讯（一万多篇）。建议设起始日期，或用 token 免客户端。",
        "tags": ["可免客户端", "建议设起始日期"],
        "boards": ["钉钉版e+新闻资讯"],
        "portal": [],
        "session": None,
        "empty_log": "还没有日志。点「一键开始任务」即可；建议先在「任务设置」里设起始日期。",
    },
}


class RadioChips(tk.Frame):
    """一组只能选一个的胶囊。solid=True 时选中项为实心蓝底白字（日志筛选）。"""

    def __init__(self, master, options, command=None, bg=C["surface"],
                 solid: bool = False):
        super().__init__(master, bg=bg)
        self._command = command
        self.chips: dict = {}
        for key, text in options:
            chip = W.Chip(self, text, False,
                          command=lambda k=key: self.choose(k), bg=bg,
                          solid=solid)
            chip.pack(side=LEFT, padx=(0, 8))
            self.chips[key] = chip

    def choose(self, key: str, notify: bool = True) -> None:
        for k, chip in self.chips.items():
            chip.set(k == key)
        if notify and self._command:
            self._command(key)


class App:
    def __init__(self, root: Tk, config: Config):
        self.root = root
        self.cfg = config
        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.ui_queue: "queue.Queue[tuple]" = queue.Queue()
        self.worker: threading.Thread | None = None
        self.stop_flag = threading.Event()

        self.running = False
        self.starting = False
        self.finished_ok = False
        self.started_at = 0.0
        self.last_elapsed = 0.0
        self._dt_token = ""
        self._dt_auto_tried = False
        self._dt_watch_active = False
        self._last_error = ""
        # 一键动线：统一启动状态机 + 探测到的环境快照
        self.launcher = OB.LaunchController()
        self.detection: OB.Detection | None = None
        self._detect_queued = False
        self._auto_launch_armed = False   # 认证成功后是否自动接着跑
        self._result_summary = ""         # 完成结果摘要（展示在结果区）
        self._vpn_hint_shown = False      # 本轮是否已弹过"连内网"提示
        self._auth_warned = False         # 本轮是否已弹过"登录失效"提示
        self.mode: str | None = None
        self.cur_section: str | None = None
        self.sections: dict = {}
        self.page = HOME
        self._sb_w = T.SIDEBAR_W
        self._sb_collapsed = False
        self.notifications: list = []          # 通知中心
        self.run_history: list = []            # 运行记录（内存）
        self._run_lines: list = []             # 当前运行的日志快照
        T.init(root)
        motion.init(root)

        self._compact: bool | None = None
        self._resize_job = None
        self._section_labels: list = []
        self._status_busy = False
        self._client_port = None
        self._client_running = False
        self._status_event = threading.Event()
        self._status_event.set()
        self._maximized = False
        self._restore_geo = ""
        self._drag_off = None
        self._resize_info = None
        self._portal_master = list(config.portal_cards)
        self._home_intro_seen: set = set()
        self._filter_seen = False
        # 统计刷新节流：日志洪水时不要每行都重画四张卡
        self._stats_dirty = False
        self._last_recalc = 0.0
        self._tight = None
        self._chips_per_row = None
        self._outline = None
        self._pending_geo = None

        sw, sh = self._work_area()
        w = min(1280, max(820, sw - 40))
        h = min(880, max(620, sh - 60))
        forced = os.environ.get("TBE_UI_SIZE", "")
        if "x" in forced:                       # 调试用：强制窗口尺寸
            try:
                w, h = (int(v) for v in forced.lower().split("x", 1))
            except ValueError:
                pass
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2)

        root.title("TBE+ 自动化中心")     # 任务栏/Alt+Tab 显示的名字（不带版本号）
        root.overrideredirect(True)             # 自绘标题栏
        root.geometry(f"{w}x{h}+{x}+{y}")
        root.minsize(min(900, w), min(640, h))
        root.configure(bg=C["nav"])
        self._imgs = {
            "ico24": tk.PhotoImage(file=str(asset("app_24.png"))),
            "ico44": tk.PhotoImage(file=str(asset("app_44.png"))),
            "ico64": tk.PhotoImage(file=str(asset("app_64.png"))),
            "mode_old": tk.PhotoImage(file=str(asset("mode_old.png"))),
            "mode_dingtalk": tk.PhotoImage(file=str(asset("mode_dingtalk.png"))),
        }
        # 左上角品牌图标：按 DPI 选尺寸，避免 125% / 150% 下被拉伸发虚
        try:
            scale = float(root.winfo_fpixels("1i")) / 96.0
        except Exception:  # noqa: BLE001
            scale = 1.0
        want = 24.0 * scale
        brand_px = 24
        for candidate in (24, 30, 32, 36, 44, 48):
            if candidate <= want + 0.01:
                brand_px = candidate
        self._brand_px = brand_px
        self._imgs["brand"] = tk.PhotoImage(
            file=str(asset(f"brand_{brand_px}.png")))

        self._build_titlebar()
        self.body = tk.Frame(root, bg=C["bg"])
        self.toast = W.Toast(root, C["bg"])
        self.body.pack(fill=BOTH, expand=True)
        self._build_mode_page()
        self._build_shell()
        # 不再无条件停在版本选择页：后台探测环境，能确定就自动进入工作界面，
        # 有歧义才回退到版本选择。探测期间先显示一个简短的引导页。
        self._boot_mode_select()

        self._install_grips()
        self._make_taskbar_window()
        self._apply_window_corners()
        root.bind("<Map>", self._on_map)
        root.bind("<Configure>", self._on_root_configure)
        root.after(80, self._drain)
        root.after(500, self._tick)
        root.after(300, self._sync_window_size)
        self._refresh_adv()
        self._refresh_status()

    # ==================================================================
    # 窗口外壳（无边框）
    # ==================================================================
    def _work_area(self) -> tuple:
        """真实可用桌面尺寸（去掉任务栏）。拿不到就退回 Tk 的屏幕尺寸。"""
        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(
                    0x0030, 0, ctypes.byref(rect), 0):
                w, h = rect.right - rect.left, rect.bottom - rect.top
                if w > 200 and h > 200:
                    return w, h
        except Exception:  # noqa: BLE001
            pass
        return (self.root.winfo_screenwidth(), self.root.winfo_screenheight())

    def _make_taskbar_window(self) -> None:
        """无边框窗口默认不出现在任务栏，补一个 WS_EX_APPWINDOW。"""
        try:
            import ctypes

            u = ctypes.windll.user32
            hwnd = u.GetParent(self.root.winfo_id())
            GWL_EXSTYLE = -20
            WS_EX_APPWINDOW = 0x00040000
            WS_EX_TOOLWINDOW = 0x00000080
            style = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
            u.SetWindowLongW(hwnd, GWL_EXSTYLE,
                             (style | WS_EX_APPWINDOW) & ~WS_EX_TOOLWINDOW)
            u.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)  # SWP_NOMOVE|NOSIZE|NOZORDER|FRAMECHANGED
        except Exception:  # noqa: BLE001
            pass

    def _apply_window_corners(self) -> None:
        """Windows 11 上让 DWM 给窗口加系统圆角（平滑、无锯齿）。

        无边框（overrideredirect）窗口不一定吃这个属性，失败就保持直角，
        不做 SetWindowRgn 区域裁剪（那才是锯齿的常见来源）。
        """
        try:
            import ctypes

            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            pref = ctypes.c_int(2)          # DWMWCP_ROUND
            # DWMWA_WINDOW_CORNER_PREFERENCE = 33
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
        except Exception:  # noqa: BLE001 - Win10 / 接口缺失时静默跳过
            pass

    def _sync_window_size(self) -> None:
        """把 Tk 的尺寸模型对回系统实际客户区（某些 DPI 环境会让两者不一致）。"""
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            rect = wintypes.RECT()
            if not ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(rect)):
                return
            rw, rh = rect.right, rect.bottom
            if rw < 200 or rh < 200:
                return
            if abs(rw - self.root.winfo_width()) > 8 or \
                    abs(rh - self.root.winfo_height()) > 8:
                self.root.geometry(f"{rw}x{rh}")
        except Exception:  # noqa: BLE001
            pass

    def _build_titlebar(self) -> None:
        # 标题栏左右分色：左段与侧边栏同宽、同深色（放品牌，和侧边栏连成一列，
        # 品牌只出现一次）；右段浅底，放窗口按钮 —— 对齐设计稿。
        bar = tk.Frame(self.root, bg=C["bg"], height=TITLEBAR_H)
        bar.pack(fill=X)
        bar.pack_propagate(False)
        self.titlebar = bar

        dark = tk.Frame(bar, bg=C["nav"], width=self._sb_w)
        dark.pack(side=LEFT, fill=Y)
        dark.pack_propagate(False)
        self._titlebar_dark = dark

        px = getattr(self, "_brand_px", 24)
        left = tk.Frame(dark, bg=C["nav"])
        left.pack(side=LEFT, padx=(16, 0), pady=max(0, (TITLEBAR_H - 32) // 2))
        self._brand_left = left
        logo = tk.Label(left, image=self._imgs["brand"], bg=C["nav"],
                        bd=0, highlightthickness=0)
        logo.pack(side=LEFT)
        brand_col = tk.Frame(left, bg=C["nav"])
        brand_col.pack(side=LEFT, padx=(10, 0))
        self._brand_col = brand_col
        tk.Label(brand_col, text="TBE+ 自动化中心", font=T.f(11, True),
                 fg=C["nav_text"], bg=C["nav"], anchor="w").pack(anchor="w")
        self.brand_sub = StringVar(value=f"v{VERSION} · 老版本")
        tk.Label(brand_col, textvariable=self.brand_sub, font=T.f(8),
                 fg=C["nav_group"], bg=C["nav"], anchor="w").pack(
            anchor="w", pady=(1, 0))

        # 右侧窗口按钮（浅底，图标用深色）
        clos = W.IconBtn(bar, "\uE8BB", self._on_close, C["bg"],
                         C["surface_hover"], danger=True, fg=C["text2"])
        clos.pack(side=RIGHT, padx=(0, 9))
        self.btn_max = W.IconBtn(bar, "\uE922", self._toggle_max, C["bg"],
                                 C["surface_hover"], danger=False, fg=C["text2"])
        self.btn_max.pack(side=RIGHT)
        W.IconBtn(bar, "\uE921", self._minimize, C["bg"], C["surface_hover"],
                  danger=False, fg=C["text2"]).pack(side=RIGHT)

        for widget in (bar, dark, left, logo):
            widget.bind("<ButtonPress-1>", self._drag_start)
            widget.bind("<B1-Motion>", self._drag_move)
            widget.bind("<Double-Button-1>", lambda _e: self._toggle_max())
        for child in (brand_col, *brand_col.winfo_children()):
            child.bind("<ButtonPress-1>", self._drag_start)
            child.bind("<B1-Motion>", self._drag_move)
            child.bind("<Double-Button-1>", lambda _e: self._toggle_max())

    def _drag_start(self, event) -> None:
        self._drag_off = (event.x_root - self.root.winfo_x(),
                          event.y_root - self.root.winfo_y())

    def _drag_move(self, event) -> None:
        if self._maximized or self._drag_off is None:
            return
        x = event.x_root - self._drag_off[0]
        y = event.y_root - self._drag_off[1]
        self.root.geometry(f"+{x}+{y}")

    def _toggle_max(self) -> None:
        if self._maximized:
            if self._restore_geo:
                self.root.geometry(self._restore_geo)
            self._maximized = False
            self.btn_max.set_glyph("\uE922")
        else:
            self._restore_geo = (f"{self.root.winfo_width()}x"
                                 f"{self.root.winfo_height()}+"
                                 f"{self.root.winfo_x()}+{self.root.winfo_y()}")
            sw, sh = self._work_area()
            self.root.geometry(f"{sw}x{sh}+0+0")
            self._maximized = True
            self.btn_max.set_glyph("\uE923")
        self.root.after(80, self._debounce_compact)

    def _minimize(self) -> None:
        """系统原生最小化（SW_MINIMIZE），不改窗口样式。

        原来这里是 overrideredirect(False) + iconify()、还原时再切回 True。
        窗口样式反复切换会让客户区重算、整窗重绘，表现出来就是白闪和跳变。
        """
        try:
            import ctypes

            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            ctypes.windll.user32.ShowWindow(hwnd, 6)     # SW_MINIMIZE
        except Exception:  # noqa: BLE001
            try:
                self.root.iconify()
            except Exception:
                pass

    def _on_map(self, event=None) -> None:
        """窗口映射/任务栏恢复：只确认一次 grip 几何，绝不排延后布局任务。

        Tk 的 bindtags 会让 ``root.bind("<Map>")`` 被所有子控件继承，实测恢复
        1.2 秒内触发了 194 次（每次都是一次无意义的布局调用）。这里必须先按
        event.widget 过滤到根窗口，再配合 _place_grips 的几何缓存。
        """
        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        if self.root.state() != "normal":
            return
        self._place_grips()

    def _install_grips(self) -> None:
        """无边框窗口的边缘拖拽热区。

        热区是真实控件，颜色必须与它盖住的那块背景一致，否则会在标题栏、
        深色侧栏上露白。左右两边的高度、底边的分段都按实际布局算。
        """
        self._grips: dict = {}
        cursors = {
            "n": "size_ns", "s": "size_ns", "s_left": "size_ns",
            "w": "size_we", "w_top": "size_we",
            "e": "size_we",
            "nw": "size_nw_se", "ne": "size_ne_sw",
            "sw": "size_ne_sw", "se": "size_nw_se",
        }
        for name, cursor in cursors.items():
            frame = tk.Frame(self.root, bg=C["bg"], cursor=cursor)
            frame.bind("<ButtonPress-1>",
                       lambda e, n=name: self._resize_start(e, n))
            frame.bind("<B1-Motion>", self._resize_move)
            frame.bind("<ButtonRelease-1>", self._resize_end)
            self._grips[name] = frame

    def _place_grips(self) -> None:
        """摆放边缘热区；几何未变化时直接跳过。

        ``place`` + ``lift`` 每次都会让 Tk 给这 10 个控件发 Configure，
        而 Configure 又回调本方法——最小化恢复时实测 1 秒内触发了 40+ 次，
        主线程被无意义的重排占满。缓存几何键即可把整条反馈环切断。
        """
        if not getattr(self, "_grips", None):
            return
        g = 4
        w, h = self.root.winfo_width(), self.root.winfo_height()
        if w <= 2 or h <= 2:
            return
        side = T.SIDEBAR_W if self.mode else g
        side_color = C["nav"] if self.mode else C["bg"]
        key = (w, h, side, side_color)
        if getattr(self, "_grip_key", None) == key:
            return
        self._grip_key = key
        # 名称 -> (x, y, 宽, 高, 颜色)。标题栏永远深色，侧栏只在实际显示时深色。
        pos = {
            "n": (g, 0, max(0, w - 2 * g), g, C["nav"]),
            "w_top": (0, 0, g, TITLEBAR_H, C["nav"]),
            "w": (0, TITLEBAR_H, g, max(0, h - TITLEBAR_H - g), side_color),
            # 标题栏右侧不做热区：会把关闭按钮最右边 4px 压成深色
            "e": (w - g, TITLEBAR_H, g, max(0, h - TITLEBAR_H - g), C["bg"]),
            "s_left": (0, h - g, side, g, side_color),
            "s": (side, h - g, max(0, w - side - g), g, C["bg"]),
            "nw": (0, 0, g, g, C["nav"]), "ne": (w - g, 0, g, g, C["nav"]),
            "sw": (0, h - g, g, g, side_color), "se": (w - g, h - g, g, g, C["bg"]),
        }
        for name, frame in self._grips.items():
            x, y, fw, fh, color = pos[name]
            if str(frame.cget("bg")) != color:
                frame.configure(bg=color)
            frame.place(x=x, y=y, width=fw, height=fh)
            # 不再 lift()：热区在 _install_grips() 里最后创建，层级本来就在上面；
            # 每次 lift 都会产生额外 Configure，是恢复卡顿的主要来源之一。

    def _resize_start(self, event, edge: str) -> None:
        self._resize_info = (event.x_root, event.y_root, self.root.winfo_x(),
                             self.root.winfo_y(), self.root.winfo_width(),
                             self.root.winfo_height(), edge)
        self._pending_geo = None
        # 轮廓模式不冻结页面：拖动期间窗口尺寸没变，页面本来就不会重排；
        # 松手后一次 geometry 即可完成唯一一次重排。

    def _resize_end(self, _event=None) -> None:
        info = self._resize_info
        self._resize_info = None
        self._clear_resize_outline()
        geo = getattr(self, "_pending_geo", None)
        self._pending_geo = None
        if info is not None and geo is not None:
            # 拖动过程只画轮廓；松手才真正改窗口尺寸，只重排这一次
            x, y, w, h = geo
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        # 缓存作废：让这一次 geometry 触发的 Configure 重新计算紧凑布局
        self._root_size = None
        self._page_h = None
        self._compact_w = None
        self._grip_key = None

    def _resize_move(self, event) -> None:
        if not self._resize_info or self._maximized:
            return
        x0, y0, ox, oy, ow, oh, edge = self._resize_info
        dx, dy = event.x_root - x0, event.y_root - y0
        minw, minh = 900, 640
        x, y, w, h = ox, oy, ow, oh
        if "e" in edge:
            w = max(minw, ow + dx)
        if "s" in edge:
            h = max(minh, oh + dy)
        if "w" in edge:
            w = max(minw, ow - dx)
            x = ox + (ow - w)
        if "n" in edge:
            h = max(minh, oh - dy)
            y = oy + (oh - h)
        self._pending_geo = (x, y, w, h)
        # 关键：拖动期间不调用 root.geometry。Tk 每次改窗口尺寸都会重画
        # 整窗（本机实测 200–300ms/次，鼠标一拖就卡成幻灯片）。
        # 改成原生风格的“只画目标边框”，松手后再一次性应用尺寸。
        self._draw_resize_outline(x, y, w, h)

    def _draw_resize_outline(self, x: int, y: int, w: int, h: int) -> None:
        """四条 2px 边框组成的轻量轮廓（不改窗口、不触发重排）。"""
        if not getattr(self, "_outline", None):
            self._outline = []
            for _ in range(4):
                win = tk.Toplevel(self.root)
                win.overrideredirect(True)
                win.configure(bg=C["accent"])
                try:
                    win.attributes("-topmost", True)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    win.attributes("-disabled", True)   # 不抢焦点/鼠标
                except Exception:  # noqa: BLE001
                    pass
                self._outline.append(win)
        top, bottom, left, right = self._outline
        top.geometry(f"{max(2, w)}x2+{x}+{y}")
        bottom.geometry(f"{max(2, w)}x2+{x}+{y + max(2, h) - 2}")
        left.geometry(f"2x{max(2, h - 4)}+{x}+{y + 2}")
        right.geometry(f"2x{max(2, h - 4)}+{x + max(2, w) - 2}+{y + 2}")

    def _clear_resize_outline(self) -> None:
        for win in getattr(self, "_outline", None) or []:
            try:
                win.destroy()
            except Exception:  # noqa: BLE001
                pass
        self._outline = None

    # ==================================================================
    # 版本入口页
    # ==================================================================
    def _build_mode_page(self) -> None:
        page = tk.Frame(self.body, bg=C["bg"])
        self.mode_page = page
        center = tk.Frame(page, bg=C["bg"])
        self._mode_center = center
        # 用整数像素定位：relx/rely 会产生小数坐标，125% 下整块内容落在
        # 半像素上，文字与卡片边缘都会发虚。
        page.bind("<Configure>", self._on_mode_page_configure)
        center.place(x=0, y=0)

        head = tk.Frame(center, bg=C["bg"])
        head.pack(pady=(0, 6))
        tk.Label(head, image=self._imgs["ico44"], bg=C["bg"], bd=0).pack()
        tk.Label(head, text="选择要运行的版本", font=T.f(16, True),
                 fg=C["text"], bg=C["bg"]).pack(pady=(10, 4))
        tk.Label(head, text="两个版本的板块与登录方式不同，请按实际使用的客户端选择。",
                 font=T.f(11), fg=C["text2"], bg=C["bg"]).pack()

        cards = tk.Frame(center, bg=C["bg"])
        cards.pack(pady=(20, 0))
        old_card = W.ModeCard(cards, self._imgs["mode_old"], "老版本 TBe+",
                              MODES["old"]["desc"], MODES["old"]["tags"],
                              command=lambda: self._enter_mode("old"))
        old_card.pack(side=LEFT, padx=(0, 14))
        dt_card = W.ModeCard(cards, self._imgs["mode_dingtalk"], "钉钉版 TBe+",
                             MODES["dingtalk"]["desc"], MODES["dingtalk"]["tags"],
                             command=lambda: self._enter_mode("dingtalk"))
        dt_card.pack(side=LEFT)
        self.mode_cards = [old_card, dt_card]

        self.mode_hint_var = StringVar(value="")
        hint = tk.Label(center, textvariable=self.mode_hint_var, font=T.f(10),
                        fg=C["text2"], bg=C["bg"], justify="center",
                        wraplength=520)
        hint.pack(pady=(16, 0))
        tk.Label(center, text="进入后可以随时在「任务设置」里切换版本",
                 font=T.f(10), fg=C["text3"], bg=C["bg"]).pack(pady=(10, 0))

    def _on_mode_page_configure(self, event) -> None:
        """入口页居中：只接受整数像素坐标，避免缩放后边缘发虚。"""
        center = getattr(self, "_mode_center", None)
        if center is None or not center.winfo_exists():
            return
        w, h = event.width, event.height
        cw = center.winfo_reqwidth()
        ch = center.winfo_reqheight()
        if w <= 2 or h <= 2 or cw <= 2 or ch <= 2:
            return
        x, y = (w - cw) // 2, int(h * 0.46 - ch / 2)
        if (x, y) != getattr(self, "_mode_center_xy", None):
            self._mode_center_xy = (x, y)
            center.place(x=x, y=y)

    def _show_mode_select(self) -> None:
        self.shell.pack_forget()
        self.mode_page.pack(fill=BOTH, expand=True)
        self._place_grips()
        # 入口卡直接显示：不再 after(80) + 逐卡 40ms 交错淡入。
        # 所有核心组件在同一次布局里就位，保证首帧完整。

    # ------------------------------------------------------------------
    # 首次启动：自动识别工作版本
    # ------------------------------------------------------------------
    def _boot_mode_select(self) -> None:
        """先显示版本选择页（可达状态），同时后台探测环境。

        探测结束后通过 ui_queue 回到主线程处理结果：能唯一确定就直接
        `_enter_mode`，有歧义/没找到就留在选择页并显示引导。
        """
        self._show_mode_select()
        if getattr(self, "mode_hint_var", None) is not None:
            self.mode_hint_var.set("正在识别这台电脑上的工作版本…")

        def work() -> None:
            try:
                detection = OB.detect(self.cfg, APP_DIR / "state.json")
            except Exception as exc:  # noqa: BLE001 - 探测失败退回选择页
                detection = OB.Detection(
                    need_choice=True,
                    reason="自动识别没成功，请手动选择版本。",
                    guide=str(exc),
                )
            self.ui_queue.put(("detected", detection))

        threading.Thread(target=work, daemon=True).start()

    def _apply_detection(self, detection: OB.Detection) -> None:
        """主线程消费探测结果。"""
        self.detection = detection
        # 有效 token 直接带进工作会话，避免认证阶段再查一遍
        if detection.token and detection.token_valid:
            self._dt_token = detection.token
        # 用户已经手动选了版本（或测试直接进入），以用户为准，探测不覆盖
        if self.mode is not None:
            return
        if detection.mode in ("old", "dingtalk") and not self.running:
            self._enter_mode(detection.mode)
            self.log(f"自动识别：{detection.reason}")
            return
        # 留在版本选择页，把判据/引导说清楚
        if getattr(self, "mode_hint_var", None) is not None:
            text = detection.reason
            if detection.guide:
                text += "\n" + detection.guide
            self.mode_hint_var.set(text)

    def _reveal_mode_cards(self) -> None:
        """保留方法名兼容外部调用；核心界面统一直接显示，不做交错动画。"""
        return

    def _enter_mode(self, mode: str) -> None:
        self.mode = mode
        # 记住用户/自动识别选的版本；下次启动直接沿用（仍会校验有效性）
        OB.remember_mode(APP_DIR / "state.json", mode)
        self.mode_page.pack_forget()
        self.shell.pack(fill=BOTH, expand=True)
        self._place_grips()
        self._build_board_chips()
        self._sync_mode_actions()
        self._dt_token = newsapi.remembered_token(APP_DIR / "state.json")
        first = HOME
        if mode == "dingtalk" and not self._dt_token:
            first = CONNECT
        for name in self.nav:
            self.nav[name].set_active(name == first)
        self._show_page(first)
        self._sync_sections()
        self._refresh_summary()
        self.sub_var.set(MODES[mode]["sub"])
        self.log("")
        self.log(f"===== 已选择：{MODES[mode]['title']} =====")
        if mode == "dingtalk":
            self.log("  钉钉版只使用 TBeHome / token，不会启动旧版 TBe+。")
            if not self._dt_token and not self._dt_auto_tried:
                self._dt_auto_tried = True
                self.root.after(700, self._on_dingtalk_prepare)
        # 统计卡不再逐卡淡入：_build_page 时已一次画好，进入模式即可见。
        self.root.after(80, self._debounce_compact)
        self._status_busy = False
        self._refresh_status()

    def _sync_mode_actions(self) -> None:
        if hasattr(self, "brand_sub"):
            self.brand_sub.set(
                f"v{VERSION} · {'钉钉版' if self.mode == 'dingtalk' else '老版本'}")
        if not getattr(self, "btn_attach", None):
            return
        compact = bool(getattr(self, "_compact", False))
        if self.mode == "dingtalk":
            self._btn_attach_idle = "启动 e+" if compact else "启动钉钉版 e+"
            self.btn_attach.set_text(self._btn_attach_idle, "\uE8A7")
        else:
            self._btn_attach_idle = "准备接管" if compact else "准备并接管客户端"
            self.btn_attach.set_text(self._btn_attach_idle, "\uE72C")
        # 主入口始终是「一键开始」，不随版本/紧凑布局退化成旧的"开始任务"
        self.btn_run.set_text("一键开始" if compact else "一键开始任务", "\uE768")
        self._btn_dry_idle = "试运行"
        self.btn_dry.set_text(self._btn_dry_idle, "\uE9CE")

    def _intro_home(self) -> None:
        """保留方法名兼容外部调用；统计卡直接显示，不再分层淡入。"""
        return

    def _switch_mode(self) -> None:
        if self.running:
            messagebox.showinfo("正在运行", "任务进行中不能切换版本，请先停止。",
                                parent=self.root)
            return
        if not messagebox.askyesno(
                "切换版本",
                "切换后当前勾选的板块与进度会重置，已点过的赞不受影响。\n\n继续吗？",
                parent=self.root):
            return
        self.mode = None
        self.cur_section = None
        self.sections = {}
        self._show_mode_select()

    # ==================================================================
    # 主骨架（侧边栏 + 标题栏 + 页面）
    # ==================================================================
    def _build_shell(self) -> None:
        shell = tk.Frame(self.body, bg=C["bg"])
        self.shell = shell

        bar = tk.Frame(shell, bg=C["nav"], width=self._sb_w)
        bar.pack(side=LEFT, fill=Y)
        bar.pack_propagate(False)
        self.sidebar = bar

        self.nav: dict = {}
        self._group_labels: list = []
        self._nav_boxes: list = []

        # 收起/展开开关：固定在侧栏顶部右侧，两种状态都可见
        toggle_row = tk.Frame(bar, bg=C["nav"])
        toggle_row.pack(fill=X, pady=(4, 0))
        self.sb_toggle = W.Btn(toggle_row, "", self._toggle_sidebar,
                               variant="ghost", icon="\uE76B", width=28,
                               height=24, size=11, bg=C["nav"])
        self.sb_toggle.pack(side=RIGHT, padx=6)

        top = tk.Frame(bar, bg=C["nav"])
        top.pack(fill=X, pady=(2, 0))
        for group, items in (
            ("工作空间", ((HOME, "任务概览", "\uE80F"),
                          (LOG, "运行日志", "\uE81C"))),
            ("自动化管理", ((SETTINGS, "任务设置", "\uE713"),
                            (CONFIG, "配置管理", "\uE838"),
                            (CONNECT, "账号与连接", "\uE77B"))),
            ("系统", ((VERSION_PAGE, "版本信息", "\uE946"),
                      (PREFS, "偏好设置", "\uE9CE"))),
        ):
            lbl = tk.Label(top, text=group, font=T.f(9), fg=C["nav_group"],
                           bg=C["nav"], anchor="w")
            lbl.pack(fill=X, padx=20, pady=(12, 4))
            self._group_labels.append(lbl)
            box = tk.Frame(top, bg=C["nav"])
            box.pack(fill=X, padx=12)
            self._nav_boxes.append(box)
            for key, text, glyph in items:
                item = W.NavItem(box, text, glyph,
                                 command=lambda k=key: self._show_page(k),
                                 active=(key == HOME),
                                 width=self._sb_w - 24, height=36)
                item.pack(fill=X, pady=1)
                self.nav[key] = item

        footer = tk.Frame(bar, bg=C["nav"])
        footer.pack(side="bottom", fill=X, padx=12, pady=12)
        self._footer = footer

        card = W.Panel(footer, radius=T.RADIUS_SMALL, fill=C["nav_active"],
                       stroke=C["nav_line"], bg=C["nav"])
        card.pack(fill=X)
        self.status_card = card
        body = card.body
        head = tk.Frame(body, bg=C["nav_active"])
        head.pack(fill=X, padx=11, pady=(8, 0))
        tk.Label(head, text="客户端状态", font=T.f(9), fg=C["nav_muted"],
                 bg=C["nav_active"], anchor="w").pack(side=LEFT)
        W.Btn(head, "", lambda: self._refresh_status(), variant="ghost",
              icon="\uE72C", width=22, height=19, pad=3, bg=C["nav_active"],
              ).pack(side=RIGHT)
        line = tk.Frame(body, bg=C["nav_active"])
        line.pack(fill=X, padx=11, pady=(4, 0))
        self.dot = tk.Canvas(line, width=9, height=9, bg=C["nav_active"],
                             highlightthickness=0, bd=0)
        self.dot.pack(side=LEFT)
        self._draw_dot(C["text3"])
        self.status_var = StringVar(value="正在检查…")
        tk.Label(line, textvariable=self.status_var, font=T.f(10, True),
                 fg=C["on_dark"], bg=C["nav_active"], anchor="w").pack(
            side=LEFT, padx=(6, 0))
        self.status_note = StringVar(value="\u00a0\n\u00a0")
        tk.Label(body, textvariable=self.status_note, font=T.f(9),
                 fg=C["nav_muted"], bg=C["nav_active"], anchor="w",
                 justify="left", wraplength=160).pack(
            fill=X, padx=11, pady=(3, 2))
        card.fit(extra=8)

        self.version_var = StringVar(value=f"v{VERSION}")
        vrow = tk.Frame(footer, bg=C["nav"])
        vrow.pack(fill=X, pady=(8, 0))
        self._vrow = vrow
        tk.Label(vrow, textvariable=self.version_var, font=T.f(8),
                 fg=C["nav_group"], bg=C["nav"], anchor="w").pack(side=LEFT)
        W.Btn(vrow, "目录", self._open_output, variant="ghost",
              icon="\uE838", width=52, height=24, size=7,
              pad=4, bg=C["nav"]).pack(side=RIGHT)
        W.Btn(vrow, "切换", self._switch_mode, variant="ghost",
              icon="\uE8AB", width=52, height=24, size=7,
              pad=4, bg=C["nav"]).pack(side=RIGHT, padx=(0, 4))

        self.main = tk.Frame(shell, bg=C["bg"])
        self.main.pack(side=LEFT, fill=BOTH, expand=True)
        self._build_header()
        self._build_pages()

    def _toast(self, text: str, tone: str = "ok") -> None:
        try:
            self.toast.show(text, tone)
        except Exception:  # noqa: BLE001 - 提示失败不影响主流程
            pass

    # ------------------------------------------------------------------
    # 侧栏收起 / 展开
    # ------------------------------------------------------------------
    def _toggle_sidebar(self) -> None:
        self._set_sidebar_collapsed(not self._sb_collapsed)

    def _set_sidebar_collapsed(self, collapsed: bool) -> None:
        if collapsed == self._sb_collapsed:
            return
        self._sb_collapsed = collapsed
        self._sb_w = T.SIDEBAR_W_COLLAPSED if collapsed else T.SIDEBAR_W
        W.Tooltip.hide()

        # 标题栏深色区与侧栏同宽
        if hasattr(self, "_titlebar_dark"):
            self._titlebar_dark.configure(width=self._sb_w)
        self.sidebar.configure(width=self._sb_w)

        # 品牌区：收起时只留图标并居中
        if hasattr(self, "_brand_left") and hasattr(self, "_brand_col"):
            self._brand_left.pack_configure(padx=(20, 0) if collapsed else (16, 0))
            if collapsed and self._brand_col.winfo_manager():
                self._brand_col.pack_forget()
            elif not collapsed and not self._brand_col.winfo_manager():
                self._brand_col.pack(side=LEFT, padx=(10, 0))

        # 分组标题 + 导航项
        for lbl, box in zip(self._group_labels, self._nav_boxes):
            if collapsed and lbl.winfo_manager():
                lbl.pack_forget()
            elif not collapsed and not lbl.winfo_manager():
                lbl.pack(fill=X, padx=20, pady=(12, 4), before=box)
            box.pack_configure(padx=8 if collapsed else 12)
        item_w = self._sb_w - 16 if collapsed else self._sb_w - 24
        for item in self.nav.values():
            item.set_collapsed(collapsed)
            item.set_width(item_w)

        # 底部状态卡与版本行
        self._footer.pack_configure(padx=8 if collapsed else 12)
        if collapsed:
            if self.status_card.winfo_manager():
                self.status_card.pack_forget()
            if getattr(self, "_vrow", None) and self._vrow.winfo_manager():
                self._vrow.pack_forget()
        else:
            if not self.status_card.winfo_manager():
                self.status_card.pack(fill=X)
            if getattr(self, "_vrow", None) and not self._vrow.winfo_manager():
                self._vrow.pack(fill=X, pady=(8, 0))

        # 开关图标翻转
        self.sb_toggle.set_text("", "\uE76C" if collapsed else "\uE76B")

    def _draw_dot(self, color: str) -> None:
        self.dot.delete("all")
        self.dot.create_oval(1, 1, 8, 8, fill=color, outline="")

    def _build_header(self) -> None:
        header = tk.Frame(self.main, bg=C["bg"], height=T.HEADER_H)
        header.pack(fill=X)
        header.pack_propagate(False)
        inner = tk.Frame(header, bg=C["bg"])
        inner.pack(fill=BOTH, expand=True, padx=T.GAP_L, pady=(10, 8))

        left = tk.Frame(inner, bg=C["bg"])
        left.pack(side=LEFT)
        self.crumb_var = StringVar(value=PAGE_CRUMBS[HOME])
        tk.Label(left, textvariable=self.crumb_var, font=T.f(9), fg=C["text3"],
                 bg=C["bg"], anchor="w").pack(anchor="w")
        self.title_var = StringVar(value="任务概览")
        self.sub_var = StringVar(value="")
        tk.Label(left, textvariable=self.title_var, font=T.f(19, True),
                 fg=C["text"], bg=C["bg"], anchor="w").pack(anchor="w", pady=(1, 0))
        tk.Label(left, textvariable=self.sub_var, font=T.f(10), fg=C["text2"],
                 bg=C["bg"], anchor="w").pack(anchor="w", pady=(2, 0))

        right = tk.Frame(inner, bg=C["bg"])
        right.pack(side=RIGHT)
        self.pill = W.StatusPill(right, "空闲", "idle", bg=C["bg"])
        self.pill.pack(side=LEFT)
        tk.Frame(right, bg=C["stroke"], width=1, height=18).pack(
            side=LEFT, fill=Y, padx=12)
        self.elapsed_var = StringVar(value="")
        tk.Label(right, textvariable=self.elapsed_var, font=T.mono(9),
                 fg=C["text2"], bg=C["bg"]).pack(side=LEFT)
        W.Btn(right, "", lambda: self._show_page(SETTINGS), variant="ghost",
              icon="\uE713", width=30, height=28, pad=4, bg=C["bg"]).pack(
            side=LEFT, padx=(10, 0))

    def _build_pages(self) -> None:
        host = tk.Frame(self.main, bg=C["bg"])
        host.pack(fill=BOTH, expand=True, padx=T.GAP_L, pady=(0, T.GAP_L))
        self.page_host = host
        self.pages: dict = {}
        for key, builder in ((HOME, self._page_home), (LOG, self._page_log),
                             (SETTINGS, self._page_settings),
                             (CONFIG, self._page_config),
                             (CONNECT, self._page_connect),
                             (VERSION_PAGE, self._page_version),
                             (PREFS, self._page_prefs)):
            frame = tk.Frame(host, bg=C["bg"])
            self.pages[key] = frame
            builder(frame)
            # 只把当前页 place 到容器里；其余页面保持构建好但不参与几何计算。
            # 以前 7 个页面全部 relwidth/relheight=1 叠放，改窗口大小时
            # Tk 会把 7 套页面（约 360 个控件）全部重排一遍——这是拖动缩放
            # 卡顿的主要来源。隐藏页不 place 就不会被 resize 波及。

    def _show_page(self, key: str, animate: bool = False) -> None:
        """页面常驻叠放，切换只做 lift()。

        ``animate`` 参数保留以兼容旧调用，但不再做 6px/110ms 的整页位移：
        切页属于核心界面切换，必须用同一帧直接显示，不为动画牺牲首帧。
        """
        self.page = key
        target = self.pages.get(key)
        if target is not None:
            # 只保留当前页参与几何计算；其余 place_forget，避免缩放时连带重排。
            for name, page in self.pages.items():
                if page is target:
                    continue
                if page.winfo_manager():
                    page.place_forget()
            if not target.winfo_manager():
                target.place(x=0, y=0, relwidth=1, relheight=1)
            target.lift()
            self._last_page = key
        for name, item in self.nav.items():
            item.set_active(name == key)
        self.title_var.set(PAGE_TITLES[key])
        self.crumb_var.set(PAGE_CRUMBS[key])
        if key == CONNECT:
            self._refresh_connect()
        elif key == CONFIG:
            self._refresh_config_page()
        elif key == VERSION_PAGE:
            self._refresh_version_page()
        self.root.after(60, self._debounce_compact)

    # ==================================================================
    # 自适应
    # ==================================================================
    def _on_root_configure(self, event) -> None:
        """只在窗口尺寸真的变化时做布局校正。

        最小化/恢复会送来一串 Configure（尺寸没变），旧实现每次都重摆 10 个
        热区并排一次 120ms 的 compact 任务，导致恢复后界面逐块出现。
        """
        if event.widget is not self.root:
            return
        w, h = event.width, event.height
        if w <= 2 or h <= 2:
            return                      # 最小化过渡态，保留现有布局
        if (w, h) == getattr(self, "_root_size", None):
            return
        self._root_size = (w, h)
        self._place_grips()
        self._debounce_compact()

    def _on_page_configure(self, event) -> None:
        """页面高度真的变了才调整紧凑行，且不再用 after_idle 延后一帧。"""
        h = event.height
        if h <= 2 or h == getattr(self, "_page_h", None):
            return
        self._page_h = h
        self._debounce_compact()
        self._layout_vertical()

    def _layout_vertical(self) -> None:
        """窗口矮时先保日志：收起「当前资讯」行、统计卡降高。"""
        host = getattr(self, "page_host", None)
        if host is None:
            return
        height = host.winfo_height()
        # 640/690 双阈值：避免在 660 附近来回拖动时反复 pack_forget / pack
        if self._tight is None:
            self._tight = height < 660
        elif self._tight and height > 690:
            self._tight = False
        elif not self._tight and height < 640:
            self._tight = True
        tight = self._tight

        strip = getattr(self, "sections_strip", None)
        cur = getattr(self, "cur_row", None)
        if strip is not None and cur is not None:
            if tight:
                if strip.winfo_manager():
                    strip.pack_forget()
                if cur.winfo_manager():
                    cur.pack_forget()
            else:
                # 先 pack cur 再 pack strip(before=cur)；反过来会报
                # "isn't packed" ——缩放时曾因此抛 TclError 中断整个处理器。
                if not cur.winfo_manager():
                    cur.pack(fill=X, padx=18, pady=(4, 8))
                if not strip.winfo_manager():
                    strip.pack(fill=X, padx=18, pady=(4, 0), before=cur)

        for card in getattr(self, "_cards", ()):
            want = 96 if tight else 108
            if int(card["height"]) != want:
                card.configure(height=want)

    def _debounce_compact(self) -> None:
        if self._resize_job:
            self.root.after_cancel(self._resize_job)
        self._resize_job = self.root.after(120, self._sync_compact)

    def _sync_compact(self) -> None:
        """按卡片容器实际宽度决定是否紧凑排列。

        恢复瞬间容器宽度可能还是 1（未映射），此时绝不能据此翻转 compact——
        那会把四张统计卡 grid_forget 再重排，正是"卡片最后才出现"的根因。
        """
        self._resize_job = None
        width = self._cards_host.winfo_width()
        if width <= 1:
            return                      # 过渡态：保持已有布局，等待下一次尺寸事件
        if width == getattr(self, "_compact_w", None):
            return
        self._compact_w = width
        threshold = 4 * 232 + 3 * 12
        # 加 40px 回差，避免在阈值附近来回拖动时反复 grid_forget/重排四张卡
        if self._compact:
            compact = width < threshold + 40
        else:
            compact = width < threshold - 40
        self._apply_compact(compact)

    def _apply_compact(self, compact: bool) -> None:
        if compact == self._compact:
            return
        self._compact = compact
        self._layout_cards(compact)
        self._layout_actions(compact)
        for label in self._section_labels:
            label.configure(width=13 if compact else 18)
        self._layout_board_chips(compact)
        if getattr(self, "log_subtitle", None):
            if compact:
                self.log_subtitle.pack_forget()
            elif not self.log_subtitle.winfo_manager():
                self.log_subtitle.pack(side=LEFT, padx=10)

    def _layout_cards(self, compact: bool) -> None:
        # 仪表盘固定四列：窄窗口下变成 2x2 会把下面日志挤没，
        # 150px 宽仍能放下数字与 /总数，说明文字在卡片里自适应隐藏。
        cols = 4
        for card in self._cards:
            card.grid_forget()
        for c in range(4):
            self._cards_host.grid_columnconfigure(
                c, weight=1 if c < cols else 0, uniform="stat" if c < cols else "")
        for i, card in enumerate(self._cards):
            r, c = divmod(i, cols)
            card.grid(row=r, column=c, sticky="nsew",
                      padx=(0 if c == 0 else 6, 0 if c == cols - 1 else 6),
                      pady=0)

    def _layout_actions(self, compact: bool) -> None:
        self._btn_attach_idle = "准备接管" if compact else "准备并接管客户端"
        self._btn_dry_idle = "试运行"
        if not self.running:
            self.btn_attach.set_text(self._btn_attach_idle, "\uE72C")
            self.btn_dry.set_text(self._btn_dry_idle, "\uE9CE")

    # ==================================================================
    # 页：概览
    # ==================================================================
    def _card_head(self, body: tk.Frame, title: str, note: str = "",
                   bg: str = C["surface"], pad=(20, 12)) -> tk.Frame:
        row = tk.Frame(body, bg=bg)
        row.pack(fill=X, padx=pad[0], pady=(pad[1], 0))
        tk.Label(row, text=title, font=T.f(13, True), fg=C["text"],
                 bg=bg, anchor="w").pack(side=LEFT)
        if note:
            tk.Label(row, text=note, font=T.f(10), fg=C["text3"],
                     bg=bg, anchor="w").pack(side=LEFT, padx=10)
        return row

    def _page_home(self, f: tk.Frame) -> None:
        f.bind("<Configure>", self._on_page_configure)

        # ---------------- 统计指标 ----------------
        cards = tk.Frame(f, bg=C["bg"])
        cards.pack(fill=X)
        self.card_processed = W.StatCard(cards, "已处理资讯", C["slate"])
        self.card_liked = W.StatCard(cards, "新增点赞", C["accent"])
        self.card_already = W.StatCard(cards, "原本已赞", C["ok"])
        self.card_failed = W.StatCard(cards, "执行失败", C["err"])
        self._cards = [self.card_processed, self.card_liked,
                       self.card_already, self.card_failed]
        self._cards_host = cards
        self._layout_cards(False)

        # ---------------- 本次任务摘要（自动读取配置，无需用户去找）----------------
        sump = W.Panel(f, fill=C["surface_alt"], stroke=C["stroke"])
        sump.pack(fill=X, pady=(T.GAP_M, 0))
        sump.pack_propagate(False)
        sb = sump.body
        tk.Label(sb, text="本次任务", font=T.f(11, True), fg=C["text"],
                 bg=C["surface_alt"], anchor="w").pack(fill=X, padx=16, pady=(9, 2))
        self.task_summary_var = StringVar(value="")
        tk.Label(sb, textvariable=self.task_summary_var, font=T.f(9),
                 fg=C["text2"], bg=C["surface_alt"], anchor="w",
                 justify="left", wraplength=760).pack(fill=X, padx=16, pady=(0, 6))
        self.task_range_var = StringVar(value="")
        tk.Label(sb, textvariable=self.task_range_var, font=T.f(9),
                 fg=C["text3"], bg=C["surface_alt"], anchor="w",
                 justify="left", wraplength=760).pack(fill=X, padx=16, pady=(0, 10))
        sump.fit(extra=6)
        self.summary_panel = sump

        # ---------------- 任务执行 ----------------
        panel = W.Panel(f)
        panel.pack(fill=X, pady=(T.GAP_M, 0))
        panel.pack_propagate(False)
        self.exec_panel = panel
        body = panel.body
        head = self._card_head(body, "任务执行", pad=(18, 12))
        self.run_state = tk.Label(head, text="● 就绪", font=T.f(9),
                                  fg=C["text3"], bg=C["surface"], anchor="w")
        self.run_state.pack(side=LEFT, padx=(10, 0))
        self.stage_var = StringVar(value="")
        tk.Label(head, textvariable=self.stage_var, font=T.f(9), fg=C["text3"],
                 bg=C["surface"]).pack(side=RIGHT)

        # 主指标行：大数字 + 分隔 + 四个次级指标
        mrow = tk.Frame(body, bg=C["surface"])
        mrow.pack(fill=X, padx=18, pady=(4, 0))

        self.prog_var = StringVar(value="0 / 0")
        self.pending_var = StringVar(value="0")
        self.ok_var = StringVar(value="0")
        self.fail_var = StringVar(value="0")
        self.run_time_var = StringVar(value="00:00")

        num_box = tk.Frame(mrow, bg=C["surface"])
        num_box.pack(side=LEFT)
        tk.Label(num_box, textvariable=self.prog_var, font=T.f(23, True, T.MONO),
                 fg=C["text"], bg=C["surface"], anchor="s").pack(side=LEFT)
        tk.Label(num_box, text="篇", font=T.f(9), fg=C["text3"],
                 bg=C["surface"]).pack(side=LEFT, padx=(5, 0), pady=(15, 0))

        tk.Frame(mrow, bg=C["stroke_hi"], width=1, height=32).pack(
            side=LEFT, fill=Y, padx=18, pady=(6, 2))

        def _metric(label: str, var: StringVar, color: str | None = None) -> None:
            cell = tk.Frame(mrow, bg=C["surface"])
            cell.pack(side=LEFT, padx=(0, 22))
            tk.Label(cell, text=label, font=T.f(9), fg=C["text3"],
                     bg=C["surface"], anchor="w").pack(anchor="w")
            tk.Label(cell, textvariable=var, font=T.f(13, True, T.MONO),
                     fg=color or C["text"], bg=C["surface"],
                     anchor="w").pack(anchor="w", pady=(2, 0))

        _metric("待处理", self.pending_var)
        _metric("成功", self.ok_var, C["ok"])
        _metric("失败", self.fail_var, C["err"])
        _metric("用时", self.run_time_var, C["text2"])

        # 进度条 + 百分比
        prow = tk.Frame(body, bg=C["surface"])
        prow.pack(fill=X, padx=18, pady=(10, 0))
        self.home_bar = W.Bar(prow, height=6, track=C["stroke_hi"])
        self.home_bar.pack(side=LEFT, fill=X, expand=True)
        self.prog_note = StringVar(value="等待开始")
        tk.Label(prow, textvariable=self.prog_note, font=T.f(9),
                 fg=C["text3"], bg=C["surface"]).pack(side=RIGHT, padx=(12, 0))

        # 操作按钮：一个主入口「一键开始」，其余降为次要入口。
        # 一键开始会把 准备→认证→运行 串起来，用户不必再单独点「准备」。
        brow = tk.Frame(body, bg=C["surface"])
        brow.pack(fill=X, padx=18, pady=(12, 0))
        self._btn_attach_idle = "准备并接管客户端"
        self._btn_dry_idle = "试运行"
        self.btn_run = W.Btn(brow, "一键开始任务", self._on_one_click,
                             variant="primary", icon="\uE768", bold=True,
                             width=148, height=38, size=10)
        self.btn_run.pack(side=LEFT)
        self.btn_stop = W.Btn(brow, "停止", self._on_stop, variant="danger",
                              icon="\uE71A", width=66, height=38, size=9)
        self.btn_stop.pack(side=LEFT, padx=(8, 0))
        self.btn_stop.set_enabled(False)
        self.btn_dry = W.Btn(brow, "试运行", self._on_dry_run,
                             variant="outline", icon="\uE9CE", height=38,
                             size=9)
        self.btn_dry.pack(side=LEFT, padx=(8, 0))
        self.btn_attach = W.Btn(brow, self._btn_attach_idle, self._on_prepare,
                                variant="ghost", icon="\uE72C", height=38,
                                size=9)
        self.btn_attach.pack(side=LEFT, padx=(8, 0))
        # 刷新 Token：自动打开钉钉版新闻资讯并捕捉登录信息（无需跑完整任务）
        self.btn_refresh_token = W.Btn(
            brow, "刷新 Token", self._on_refresh_token, variant="ghost",
            icon="\uE72C", height=38, size=9)
        self.btn_refresh_token.pack(side=RIGHT)

        # 六阶段流程：连接 → 认证 → 获取 → 筛选 → 点赞 → 统计
        self.steps = W.Steps(
            body, ("连接客户端", "身份认证", "获取资讯", "资讯筛选",
                   "执行点赞", "结果统计"), height=56)
        self.steps.pack(fill=X, padx=18, pady=(14, 0))

        self.sections_strip = tk.Frame(body, bg=C["surface"])
        self.sections_strip.pack(fill=X, pady=(4, 0), padx=18)

        # 完成结果区：结束后自动展示清晰的执行结果 + 补齐失败项入口
        result = tk.Frame(body, bg=C["surface_alt"])
        self.result_row = result
        tk.Label(result, text="\uE7B0", font=T.icon(9), fg=C["ok"],
                 bg=C["surface_alt"]).pack(side=LEFT, padx=(16, 6), pady=6)
        self.result_var = StringVar(value="")
        tk.Label(result, textvariable=self.result_var, font=T.f(10),
                 fg=C["text"], bg=C["surface_alt"], anchor="w",
                 justify="left", wraplength=560).pack(
                     side=LEFT, fill=X, expand=True, pady=6)
        self.btn_retry = W.Btn(result, "再跑一次", self._on_one_click,
                               variant="secondary", icon="\uE72C",
                               height=28, size=8, bg=C["surface_alt"])
        self.btn_retry.pack(side=RIGHT, padx=16)

        cur = tk.Frame(body, bg=C["surface"])
        cur.pack(fill=X, padx=18, pady=(4, 8))
        self.cur_row = cur
        tk.Label(cur, text="\uE7C3", font=T.icon(8), fg=C["text3"],
                 bg=C["surface"]).pack(side=LEFT)
        self.current_var = StringVar(value="还没有开始，点右上角「一键开始任务」即可。")
        tk.Label(cur, textvariable=self.current_var, font=T.f(9), fg=C["text2"],
                 bg=C["surface"], anchor="w").pack(side=LEFT, padx=(8, 0),
                                                  fill=X, expand=True)
        self.current_time = StringVar(value="")
        tk.Label(cur, textvariable=self.current_time, font=T.mono(8),
                 fg=C["text3"], bg=C["surface"]).pack(side=RIGHT)
        panel.fit(extra=6)

        # ---------------- 实时日志 ----------------
        logp = W.Panel(f)
        logp.pack(fill=BOTH, expand=True, pady=(T.GAP_M, 0))
        self.log_panel = logp
        lb = logp.body
        lhead = self._card_head(lb, "实时日志", pad=(18, 10))
        self.log_subtitle = tk.Label(lhead, text="时间 · 级别 · 来源 · 内容",
                                     font=T.f(9), fg=C["text3"], bg=C["surface"])
        self.log_subtitle.pack(side=LEFT, padx=10)
        W.Btn(lhead, "查看全部", lambda: self._show_page(LOG),
              variant="link", icon="\uE76C", height=24, size=8,
              pad=6, bg=C["surface"]).pack(side=RIGHT)
        self.pause_chip = W.Switch(lhead, False, command=self._on_pause_toggle,
                                   bg=C["surface"])
        self.pause_chip.pack(side=RIGHT, padx=(0, 10))
        tk.Label(lhead, text="自动滚动", font=T.f(9), fg=C["text2"],
                 bg=C["surface"]).pack(side=RIGHT, padx=(0, 6))
        self.log_search_var = StringVar(value="")
        search = W.entry(lhead, self.log_search_var, width=16, size=8)
        search.pack(side=RIGHT, padx=(0, 6), ipady=2)
        self._log_search_ph(search, "搜索关键词…")
        search.bind("<KeyRelease>", lambda _e: self._on_log_search())

        # 过滤行：五档 + 清空 / 复制 / 导出
        frow = tk.Frame(lb, bg=C["surface"])
        frow.pack(fill=X, padx=18, pady=(2, 4))
        self.home_quick = RadioChips(
            frow, (("all", "全部"), ("success", "成功"), ("key", "关键"),
                   ("warn", "警告"), ("error", "错误")),
            command=self._on_home_filter, solid=True)
        self.home_quick.pack(side=LEFT)
        self.home_quick.choose("all", notify=False)
        for text, cmd in (("清空", self._clear_log), ("复制", self._copy_log),
                          ("导出", self._export_log)):
            W.Btn(frow, text, cmd, variant="ghost", height=24, size=8,
                  pad=6, bg=C["surface"]).pack(side=RIGHT, padx=(6, 0))

        # 列头与 Text 制表位对齐
        colhead = tk.Canvas(lb, bg=C["term"], height=18,
                            highlightthickness=0, bd=0)
        colhead.pack(fill=X, padx=(6, 8), pady=(2, 0))
        for text, x in zip(W.EventList.HEADERS, (0,) + W.EventList.TABS):
            colhead.create_text(x, 9, text=text, font=T.f(9),
                                fill=C["text3"], anchor="w")

        self.home_log = W.EventList(lb, empty_title="还没有日志",
                                    empty_hint="点「开始点赞」或「试运行」，这里会显示每个事件")
        self.home_log.pack(fill=BOTH, expand=True, padx=(6, 4), pady=(0, 6))

        self.footer_var = StringVar(value="")
        tk.Label(f, textvariable=self.footer_var, font=T.f(9), fg=C["text3"],
                 bg=C["bg"], anchor="w").pack(fill=X, pady=(4, 0))

    def _log_search_ph(self, box, placeholder: str) -> None:
        """搜索框占位文案：空且未聚焦时显示灰色提示。"""
        state = {"ph": False}

        def show(_e=None):
            if not self.log_search_var.get():
                state["ph"] = True
                box.configure(fg=C["text3"])
                self.log_search_var.set(placeholder)

        def hide(_e=None):
            if state["ph"]:
                state["ph"] = False
                self.log_search_var.set("")
            box.configure(fg=C["text"])

        def on_press(_e):
            if state["ph"]:
                hide()

        box.bind("<FocusIn>", hide, add="+")
        box.bind("<FocusOut>", lambda e: (show() if not self.log_search_var.get()
                                          else None), add="+")
        box.bind("<KeyPress>", on_press, add="+")
        show()

    def _on_log_search(self) -> None:
        q = self.log_search_var.get()
        self.home_log.set_search("" if q == "搜索关键词…" else q)

    def _on_pause_toggle(self) -> None:
        on = self.pause_chip.get()
        self.home_log.set_autoscroll(not on)
        self.full_log.set_autoscroll(not on)

    def _on_home_filter(self, key: str) -> None:
        self.home_log.set_mode(key)
        self.log_quick.choose(key, notify=False)
        self.full_log.set_mode(key)

    # ==================================================================
    # 页：日志
    # ==================================================================
    def _page_log(self, f: tk.Frame) -> None:
        panel = W.Panel(f)
        panel.pack(fill=BOTH, expand=True)
        body = panel.body

        head = self._card_head(body, "运行日志", pad=(18, 12))
        W.Btn(head, "清空", self._clear_log, variant="ghost", width=58,
              height=26, size=8, bg=C["surface"]).pack(side=RIGHT)
        W.Btn(head, "复制", self._copy_log, variant="secondary",
              icon="\uE8C8", width=70, height=26, size=8).pack(
            side=RIGHT, padx=(0, 8))
        W.Btn(head, "导出", self._export_log, variant="secondary", icon="\uE896",
              width=74, height=26, size=8).pack(side=RIGHT, padx=(0, 8))

        frow = tk.Frame(body, bg=C["surface"])
        frow.pack(fill=X, padx=18, pady=(2, 4))
        self.log_quick = RadioChips(
            frow, (("all", "全部"), ("success", "成功"), ("key", "关键"),
                   ("warn", "警告"), ("error", "错误")),
            command=self._on_log_filter, solid=True)
        self.log_quick.pack(side=LEFT)
        self.log_quick.choose("all", notify=False)

        logbox = tk.Frame(body, bg=C["term"], highlightbackground=C["stroke"],
                          highlightthickness=1, bd=0)
        logbox.pack(fill=BOTH, expand=True, padx=18, pady=(4, 14))

        colhead = tk.Canvas(logbox, bg=C["term"], height=20,
                            highlightthickness=0, bd=0)
        colhead.pack(fill=X, padx=(10, 14), pady=(4, 0))
        for text, x in zip(W.EventList.HEADERS, (0,) + W.EventList.TABS):
            colhead.create_text(x, 10, text=text, font=T.f(9),
                                fill=C["text3"], anchor="w")

        self.full_log = W.EventList(
            logbox, empty_title="还没有日志",
            empty_hint="回到概览页点「开始任务」，这里会记录全过程")
        self.full_log.pack(fill=BOTH, expand=True, padx=4, pady=(0, 4))

    def _on_log_filter(self, key: str) -> None:
        self.full_log.set_mode(key)
        self.home_quick.choose(key, notify=False)
        self.home_log.set_mode(key)

    def _clear_log(self) -> None:
        self.full_log.clear()
        self.home_log.clear()
        self._toast("日志已清空")

    def _copy_log(self) -> None:
        text = self.full_log.copy_visible()
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.log(f"已复制 {len(text.splitlines())} 行日志到剪贴板")
        self._toast(f"已复制 {len(text.splitlines())} 行日志")

    def _export_log(self) -> None:
        path = filedialog.asksaveasfilename(
            parent=self.root, title="导出运行日志", defaultextension=".txt",
            initialfile=f"点赞日志-{date.today():%Y%m%d}.txt",
            filetypes=[("文本文件", "*.txt")])
        if not path:
            return
        try:
            Path(path).write_text(self.full_log.dump(), encoding="utf-8")
            self.log(f"日志已导出到 {path}")
            self._toast("日志已导出")
        except OSError as exc:
            messagebox.showwarning("导出失败", str(exc), parent=self.root)

    # ==================================================================
    # 页：配置管理 / 版本信息 / 偏好设置
    # ==================================================================
    def _page_config(self, f: tk.Frame) -> None:
        area = W.ScrollArea(f)
        area.pack(fill=BOTH, expand=True)
        holder = area.inner

        p = W.Panel(holder)
        p.pack(fill=X)
        self.config_panel = p
        b = p.body
        head = self._card_head(b, "运行配置", "来自 config.json（只读）", pad=(18, 12))
        W.Btn(head, "重新读取配置", self._reload_config, variant="secondary",
              icon="\uE72C", height=26, size=8).pack(side=RIGHT)
        self.config_list = W.InfoList(b, label_w=96)
        self.config_list.pack(fill=X, padx=18, pady=(6, 10))
        p.fit(extra=10)

        p2 = W.Panel(holder)
        p2.pack(fill=X, pady=(T.GAP_M, 0))
        b2 = p2.body
        self._card_head(b2, "程序目录", "配置、状态与日志产物位置", pad=(18, 12))
        tk.Label(b2, text=str(APP_DIR), font=T.mono(9), fg=C["text2"],
                 bg=C["surface"], anchor="w", justify="left",
                 wraplength=760).pack(fill=X, padx=18, pady=(4, 8))
        W.Btn(b2, "打开目录", self._open_output, variant="ghost",
              icon="\uE838", height=28, size=8).pack(anchor="w", padx=18,
                                                     pady=(0, 12))
        p2.fit(extra=10)
        self.root.after(200, area.refresh)

    def _refresh_config_page(self) -> None:
        if not hasattr(self, "config_list"):
            return
        token = ((self.cfg.news_token or "").strip()
                 or newsapi.remembered_token(APP_DIR / "state.json"))
        if len(token) > 12:
            token_text = f"{token[:6]}…{token[-4:]}"
        else:
            token_text = "未设置" if not token else "已设置"
        self.config_list.set_rows([
            ("调试端口", str(self.cfg.debug_port)),
            ("接口限速", f"{self.cfg.api_rate}/秒"),
            ("并发", str(self.cfg.api_concurrency)),
            ("每批篇数", str(self.cfg.api_batch_size)),
            ("重启间隔", f"{self.cfg.restart_every_n_articles} 篇"),
            ("新闻站 token", token_text),
            ("纯 HTTP 模式", "开" if self.cfg.http_mode else "关"),
        ])
        if hasattr(self, "config_panel"):
            self.config_panel.fit(extra=10)

    def _page_version(self, f: tk.Frame) -> None:
        p = W.Panel(f)
        p.pack(fill=X)
        self.version_panel = p
        b = p.body
        head = self._card_head(b, "版本信息", pad=(18, 12))
        W.Btn(head, "切换版本", self._switch_mode, variant="secondary",
              icon="\uE8AB", height=26, size=8).pack(side=RIGHT)
        self.version_list = W.InfoList(b, label_w=96)
        self.version_list.pack(fill=X, padx=18, pady=(6, 10))
        p.fit(extra=10)

    def _refresh_version_page(self) -> None:
        if not hasattr(self, "version_list"):
            return
        mode = MODES.get(self.mode or "", {})
        self.version_list.set_rows([
            ("应用版本", f"TBE+ 自动化中心  v{VERSION}"),
            ("当前版本", mode.get("title", "未选择")),
            ("板块", "、".join(self._mode_boards()) or "—"),
            ("执行方式", "纯 HTTP" if self.mode == "dingtalk" else "客户端会话"),
        ])
        if hasattr(self, "version_panel"):
            self.version_panel.fit(extra=10)

    def _page_prefs(self, f: tk.Frame) -> None:
        p = W.Panel(f)
        p.pack(fill=X)
        b = p.body
        self._card_head(b, "偏好设置", "仅影响本机界面", pad=(18, 12))
        row = tk.Frame(b, bg=C["surface"])
        row.pack(fill=X, padx=18, pady=(4, 8))
        self.motion_switch = W.Switch(row, motion.is_enabled(),
                                      command=self._on_motion_toggle,
                                      bg=C["surface"])
        self.motion_switch.pack(side=LEFT)
        tk.Label(row, text="减少动态效果", font=T.f(11), fg=C["text"],
                 bg=C["surface"]).pack(side=LEFT, padx=(10, 0))
        tk.Label(b, text="关闭悬停、切换和日志淡入等过渡，功能与任务时序不受影响。",
                 font=T.f(10), fg=C["text3"], bg=C["surface"],
                 anchor="w").pack(fill=X, padx=18, pady=(0, 12))
        p.fit(extra=10)

    def _on_motion_toggle(self) -> None:
        motion.set_enabled(bool(self.motion_switch.get()))
        self.log("已切换动态效果：" + ("开启" if motion.is_enabled() else "关闭"))
        self._toast("动态效果已" + ("开启" if motion.is_enabled() else "关闭"))

    # ==================================================================
    # 页：设置
    # ==================================================================
    def _page_settings(self, f: tk.Frame) -> None:
        area = W.ScrollArea(f)
        area.pack(fill=BOTH, expand=True)
        holder = area.inner
        holder.bind("<Configure>", self._on_settings_resize)
        self._setting_cards: list = []
        self.settings_area = area

        # ---- 版本 ----
        p_ver = W.Panel(holder, fill=C["surface"], stroke=C["accent_line"])
        p_ver.pack(fill=X)
        self._setting_cards.append(p_ver)
        b = p_ver.body
        head = self._card_head(b, "版本", bg=C["surface"], pad=(20, 12))
        self.mode_label = StringVar(value="")
        tk.Label(head, textvariable=self.mode_label, font=T.f(10),
                 fg=C["accent_hi"], bg=C["surface"]).pack(side=LEFT, padx=10)
        W.Btn(head, "切换版本", self._switch_mode, variant="secondary",
              icon="\uE8AB", width=104, height=26, size=9).pack(side=RIGHT)
        self.ver_var = StringVar(value=f"TBE+ 自动化中心  v{VERSION}")
        tk.Label(b, textvariable=self.ver_var, font=T.mono(9), fg=C["text2"],
                 bg=C["surface"], anchor="w").pack(fill=X, padx=20,
                                                   pady=(4, 12))
        p_ver.fit(extra=10)

        # ---- 新闻时间段 ----
        p_date = W.Panel(holder)
        p_date.pack(fill=X, pady=(10, 0))
        self._setting_cards.append(p_date)
        p_date.pack_propagate(False)
        b = p_date.body
        head = self._card_head(b, "新闻时间段")
        tk.Label(head, text="只处理这个区间内发布的文章；格式 YYYY-MM-DD，留空表示不限",
                 font=T.f(10), fg=C["text3"], bg=C["surface"]).pack(side=LEFT, padx=10)

        r1 = tk.Frame(b, bg=C["surface"])
        r1.pack(fill=X, padx=20, pady=(12, 10))
        tk.Label(r1, text="从", font=T.f(10), fg=C["text2"],
                 bg=C["surface"]).pack(side=LEFT)
        self.since_var = StringVar(value="")
        self.since_entry = W.entry(r1, self.since_var, width=12)
        self.since_entry.pack(side=LEFT, padx=(6, 16), ipady=4)
        tk.Label(r1, text="到", font=T.f(10), fg=C["text2"],
                 bg=C["surface"]).pack(side=LEFT)
        self.until_var = StringVar(value=date.today().isoformat())
        self.until_entry = W.entry(r1, self.until_var, width=12)
        self.until_entry.pack(side=LEFT, padx=(6, 12), ipady=4)
        self.until_now_var = BooleanVar(value=True)
        self.now_chip = W.Chip(r1, "至今", True, command=self._toggle_until)
        self.now_chip.pack(side=LEFT)

        self.range_quick = RadioChips(
            b, (("none", "不限"), ("7", "近 7 天"), ("30", "近 30 天"),
                ("90", "近 90 天"), ("365", "近 1 年")),
            command=self._on_range)
        self.range_quick.pack(anchor="w", padx=20, pady=(0, 12))
        self.range_quick.choose("none", notify=False)
        p_date.fit()

        # ---- 板块 ----
        p_board = W.Panel(holder)
        p_board.pack(fill=X, pady=(10, 0))
        self._setting_cards.append(p_board)
        p_board.pack_propagate(False)
        b = p_board.body
        head = self._card_head(b, "板块")
        tk.Label(head, text="取消勾选 = 本次跳过", font=T.f(10), fg=C["text3"],
                 bg=C["surface"]).pack(side=LEFT, padx=10)
        rowb = tk.Frame(b, bg=C["surface"])
        rowb.pack(fill=X, padx=20, pady=(10, 0))
        self.chip_row1 = tk.Frame(rowb, bg=C["surface"])
        self.chip_row1.pack(fill=X)
        self.chip_row2 = tk.Frame(rowb, bg=C["surface"])
        self.chip_row2.pack(fill=X)
        self.board_chips: dict = {}
        self.board_panel = p_board

        # ---- 高级设置（折叠）：技术性参数，新手默认看不到 ----
        p_adv_toggle = W.Panel(holder, fill=C["surface_alt"], stroke=C["stroke"])
        p_adv_toggle.pack(fill=X, pady=(10, 0))
        p_adv_toggle.pack_propagate(False)
        ab = p_adv_toggle.body
        self._adv_expanded = False
        self._adv_panels: list = []
        head_adv = tk.Frame(ab, bg=C["surface_alt"])
        head_adv.pack(fill=X, padx=16, pady=9)
        tk.Label(head_adv, text="高级设置", font=T.f(11, True), fg=C["text"],
                 bg=C["surface_alt"], anchor="w").pack(side=LEFT)
        tk.Label(head_adv, text="技术参数，一般不用改", font=T.f(9),
                 fg=C["text3"], bg=C["surface_alt"]).pack(side=LEFT, padx=10)
        self.btn_adv = W.Btn(head_adv, "展开", self._toggle_advanced,
                             variant="ghost", icon="\uE76D", width=64,
                             height=26, size=8, bg=C["surface_alt"])
        self.btn_adv.pack(side=RIGHT)
        p_adv_toggle.fit(extra=4)

        # ---- 运行参数 ----
        p_run = W.Panel(holder)
        self._adv_panels.append(p_run)
        self._setting_cards.append(p_run)
        p_run.pack_propagate(False)
        b = p_run.body
        head = self._card_head(b, "运行参数")
        tk.Label(head, text="默认值够用；0 = 不限篇数 / 不重启客户端",
                 font=T.f(10), fg=C["text3"], bg=C["surface"]).pack(side=LEFT, padx=10)

        r3 = tk.Frame(b, bg=C["surface"])
        r3.pack(fill=X, padx=20, pady=(10, 12))
        tk.Label(r3, text="每板块最多", font=T.f(10), fg=C["text2"],
                 bg=C["surface"]).pack(side=LEFT)
        self.limit_stepper = W.Stepper(r3, value=0, from_=0, to=999,
                                       command=self._refresh_summary)
        self.limit_stepper.pack(side=LEFT, padx=8)
        tk.Label(r3, text="篇", font=T.f(10), fg=C["text3"],
                 bg=C["surface"]).pack(side=LEFT)
        tk.Frame(r3, bg=C["stroke"], width=1, height=18).pack(side=LEFT, padx=18)
        tk.Label(r3, text="每", font=T.f(10), fg=C["text2"],
                 bg=C["surface"]).pack(side=LEFT)
        self.restart_stepper = W.Stepper(
            r3, value=self.cfg.restart_every_n_articles, from_=0, to=500, step=10)
        self.restart_stepper.pack(side=LEFT, padx=8)
        tk.Label(r3, text="篇重启客户端", font=T.f(10), fg=C["text3"],
                 bg=C["surface"]).pack(side=LEFT)

        r4 = tk.Frame(b, bg=C["surface"])
        r4.pack(fill=X, padx=20)
        self.fast_var = BooleanVar(value=not self.cfg.api_read_state)
        self.fast_switch = W.Switch(r4, self.fast_var.get(), self._on_fast_toggle)
        self.fast_switch.pack(side=LEFT)
        tk.Label(r4, text="快速模式（不查历史状态）", font=T.f(10), fg=C["text2"],
                 bg=C["surface"]).pack(side=LEFT, padx=(8, 0))
        self.verify_var = BooleanVar(value=self.cfg.api_verify)
        self.verify_switch = W.Switch(r4, self.verify_var.get(),
                                      self._on_verify_toggle)
        self.verify_switch.pack(side=LEFT, padx=(24, 0))
        tk.Label(r4, text="点赞后复查", font=T.f(10), fg=C["text2"],
                 bg=C["surface"]).pack(side=LEFT, padx=(8, 0))
        p_run.fit(extra=10)

        # ---- 连接信息 ----
        p_adv = W.Panel(holder)
        self._adv_panels.append(p_adv)
        self._setting_cards.append(p_adv)
        p_adv.pack_propagate(False)
        b = p_adv.body
        head = self._card_head(b, "连接信息")
        tk.Label(head, text="来自 config.json", font=T.f(10), fg=C["text3"],
                 bg=C["surface"]).pack(side=LEFT, padx=10)
        W.Btn(head, "重新读取配置", self._reload_config, variant="secondary",
              icon="\uE72C", width=122, height=26, size=9).pack(side=RIGHT)
        W.Btn(head, "打开目录", self._open_output, variant="ghost", width=88,
              height=26, size=9, bg=C["surface"]).pack(side=RIGHT, padx=(0, 8))
        self.adv_var = StringVar(value="")
        tk.Label(b, textvariable=self.adv_var, font=T.mono(9), fg=C["text2"],
                 bg=C["surface"], justify="left", anchor="w").pack(
            fill=X, padx=20, pady=(6, 12))
        p_adv.fit(extra=10)

        # ---- 本次计划 ----
        p_sum = W.Panel(holder, fill=C["surface_alt"], stroke=C["stroke"])
        p_sum.pack(fill=X, pady=(10, 0))
        self._setting_cards.append(p_sum)
        p_sum.pack_propagate(False)
        b = p_sum.body
        tk.Label(b, text="本次计划", font=T.f(12, True), fg=C["text2"],
                 bg=C["surface_alt"], anchor="w").pack(fill=X, padx=20, pady=(10, 2))
        self.sum_boards = StringVar(value="")
        self.sum_plan = StringVar(value="")
        tk.Label(b, textvariable=self.sum_boards, font=T.f(10), fg=C["text"],
                 bg=C["surface_alt"], anchor="w").pack(fill=X, padx=20)
        tk.Label(b, textvariable=self.sum_plan, font=T.f(10), fg=C["text2"],
                 bg=C["surface_alt"], anchor="w").pack(fill=X, padx=20, pady=(3, 0))
        p_sum.fit(extra=10)

        self.since_entry.bind("<KeyRelease>", lambda _e: self._refresh_summary())
        self.until_entry.bind("<KeyRelease>", lambda _e: self._refresh_summary())
        # 默认折叠高级设置
        for panel in self._adv_panels:
            panel.pack_forget()
        self.root.after(200, area.refresh)

    def _toggle_advanced(self) -> None:
        """展开/收起高级设置（快速模式、复查、重启间隔、限速等技术参数）。"""
        self._adv_expanded = not self._adv_expanded
        for panel in getattr(self, "_adv_panels", []):
            if self._adv_expanded:
                panel.pack(fill=X, pady=(10, 0))
            else:
                panel.pack_forget()
        self.btn_adv.set_text("收起" if self._adv_expanded else "展开",
                              "\uE76E" if self._adv_expanded else "\uE76D")
        self.settings_area.refresh()

    # ==================================================================
    # 页：账号与连接
    # ==================================================================
    def _page_connect(self, f: tk.Frame) -> None:
        area = W.ScrollArea(f)
        area.pack(fill=BOTH, expand=True)
        holder = area.inner
        self.connect_area = area

        # ---- 状态总览 ----
        p_stat = W.Panel(holder)
        p_stat.pack(fill=X)
        self.connect_stat = p_stat
        b = p_stat.body
        self._card_head(b, "连接概览", "版本与登录状态", pad=(20, 12))
        grid = tk.Frame(b, bg=C["surface"])
        grid.pack(fill=X, padx=20, pady=(6, 2))
        self.connect_vars = {}
        for i, (key, label) in enumerate((
            ("mode", "当前版本"),
            ("client", "客户端"),
            ("token", "新闻站 token"),
            ("way", "执行方式"),
        )):
            row = tk.Frame(grid, bg=C["surface"], height=30)
            row.pack(fill="x")
            row.pack_propagate(False)
            box = tk.Frame(row, bg=C["surface"], width=96, height=30)
            box.pack(side=LEFT)
            box.pack_propagate(False)
            tk.Label(box, text=label, font=T.f(9), fg=C["text3"],
                     bg=C["surface"], anchor="w").place(x=0, rely=0.5,
                                                       anchor="w")
            var = StringVar(value="—")
            tk.Label(row, textvariable=var, font=T.f(10), fg=C["text"],
                     bg=C["surface"], anchor="w").pack(side=LEFT, fill="x",
                                                      expand=True)
            if i < 3:
                tk.Frame(row, bg=C["stroke"], height=1).place(
                    x=0, rely=1.0, relwidth=1.0, anchor="sw")
            self.connect_vars[key] = var
        tk.Label(b, text="钉钉版只使用新版客户端的 token，绝不启动、也绝不读取旧版 TBe+ 客户端。",
                 font=T.f(9), fg=C["warn"], bg=C["surface"], anchor="w").pack(
            fill=X, padx=20, pady=(6, 12))
        p_stat.fit(extra=8)

        # ---- 钉钉版引导 ----
        self.connect_dt = W.Panel(holder, fill=C["accent_soft"],
                                  stroke=C["accent_line"])
        self.connect_dt.pack(fill=X, pady=(10, 0))
        b = self.connect_dt.body
        self._card_head(b, "钉钉版 e+ 使用引导", "首次使用只需做一次", bg=C["accent_soft"],
                        pad=(20, 12))
        steps = tk.Frame(b, bg=C["accent_soft"])
        steps.pack(fill=X, padx=20, pady=(6, 0))
        self.dt_steps = []
        for i, text in enumerate((
            "点击「一键准备」，程序自动启动钉钉版 e+（已启动则直接复用）。",
            "如果还没有登录态，在弹出的 e+ 里打开「新闻资讯」列表一次。",
            "程序每秒检查一次 token，读到后自动接管并显示绿色「已接管」。",
        )):
            row = tk.Frame(steps, bg=C["accent_soft"])
            row.pack(fill=X, pady=3)
            tk.Label(row, text=str(i + 1), font=T.f(9, True), fg=C["on_dark"],
                     bg=C["accent"], width=2).pack(side=LEFT)
            lab = tk.Label(row, text=text, font=T.f(10), fg=C["text2"],
                           bg=C["accent_soft"], anchor="w")
            lab.pack(side=LEFT, padx=(8, 0), fill=X, expand=True)
            self.dt_steps.append(lab)
        self.dt_state_var = StringVar(value="等待准备")
        tk.Label(b, textvariable=self.dt_state_var, font=T.f(10), fg=C["accent_hi"],
                 bg=C["accent_soft"], anchor="w").pack(fill=X, padx=20, pady=(8, 0))
        brow = tk.Frame(b, bg=C["accent_soft"])
        brow.pack(fill=X, padx=20, pady=(8, 12))
        self.btn_dt_prepare = W.Btn(brow, "一键准备（启动并接管）",
                                    self._on_dingtalk_prepare,
                                    variant="primary", icon="\uE768",
                                    height=34, size=9, width=190)
        self.btn_dt_prepare.pack(side=LEFT)
        W.Btn(brow, "打开新闻资讯", self._on_open_news, variant="secondary",
              icon="\uE8A7", height=34, size=9).pack(side=LEFT, padx=(8, 0))
        W.Btn(brow, "打开客户端目录", self._open_home_dir, variant="ghost",
              height=34, size=9, bg=C["accent_soft"]).pack(side=LEFT, padx=(8, 0))
        self.connect_dt.fit(extra=8)

        # ---- 旧版连接（只在老版本模式显示） ----
        self.connect_old = W.Panel(holder)
        self.connect_old.pack(fill=X, pady=(10, 0))
        b = self.connect_old.body
        self._card_head(b, "老版本 TBe+ 接管", "仅老版本模式使用", pad=(20, 12))
        self.old_state_var = StringVar(value="等待检测")
        tk.Label(b, textvariable=self.old_state_var, font=T.f(10), fg=C["text2"],
                 bg=C["surface"], anchor="w").pack(fill=X, padx=20, pady=(6, 0))
        orow = tk.Frame(b, bg=C["surface"])
        orow.pack(fill=X, padx=20, pady=(10, 12))
        W.Btn(orow, "准备并接管客户端", self._on_attach, variant="secondary",
              icon="\uE72C", height=32, size=9).pack(side=LEFT)
        W.Btn(orow, "打开程序目录", self._open_output, variant="ghost",
              height=32, size=9, bg=C["surface"]).pack(side=LEFT, padx=(8, 0))
        self.connect_old.fit(extra=8)

        # ---- 手动 token ----
        p_man = W.Panel(holder)
        p_man.pack(fill=X, pady=(10, 0))
        b = p_man.body
        self._card_head(b, "手动填写 token", "自动接管失败时的兜底", pad=(20, 12))
        self.dt_token_var = StringVar(value="")
        mrow = tk.Frame(b, bg=C["surface"])
        mrow.pack(fill=X, padx=20, pady=(8, 4))
        tk.Label(mrow, text="tbea_art_token", font=T.f(10), fg=C["text2"],
                 bg=C["surface"]).pack(side=LEFT)
        W.entry(mrow, self.dt_token_var, width=34, size=9).pack(
            side=LEFT, padx=(10, 8), ipady=4)
        self.btn_save_token = W.Btn(mrow, "保存并校验", self._save_dt_token,
                                    variant="primary", height=32, size=9)
        self.btn_save_token.pack(side=LEFT)
        W.Btn(mrow, "从剪贴板粘贴", self._paste_token, variant="secondary",
              height=32, size=9).pack(side=LEFT, padx=(8, 0))
        self.dt_manual_note = StringVar(value="")
        tk.Label(b, textvariable=self.dt_manual_note, font=T.f(9), fg=C["text3"],
                 bg=C["surface"], anchor="w").pack(fill=X, padx=20, pady=(2, 12))
        p_man.fit(extra=8)

        self.root.after(200, area.refresh)

    def _refresh_connect(self) -> None:
        if not hasattr(self, "connect_vars"):
            return
        mode = self.mode or "old"
        self.connect_vars["mode"].set("钉钉版 TBe+" if mode == "dingtalk"
                                      else "老版本 TBe+")
        token = getattr(self, "_dt_token", "") or newsapi.remembered_token(
            APP_DIR / "state.json")
        if mode == "dingtalk":
            self.connect_vars["client"].set(
                "已启动" if dingtalk.is_home_running() else "未启动")
            self.connect_vars["token"].set(
                f"{token[:6]}…{token[-4:]}" if len(token) > 12 else
                ("已缓存" if token else "未接管"))
            self.connect_vars["way"].set("纯 HTTP · 客户端可关闭" if token
                                         else "需要先接管 token")
            if self.connect_old.winfo_manager():
                self.connect_old.pack_forget()
            if not self.connect_dt.winfo_manager():
                self.connect_dt.pack(fill=X, pady=(10, 0),
                                     after=self.connect_stat)
        else:
            self.connect_vars["client"].set(
                f"调试端口 {self._client_port}" if self._client_port else "未接管")
            self.connect_vars["token"].set(
                f"{token[:6]}…{token[-4:]}" if token else "未设置")
            self.connect_vars["way"].set("客户端会话")
            if self.connect_dt.winfo_manager():
                self.connect_dt.pack_forget()
            if not self.connect_old.winfo_manager():
                self.connect_old.pack(fill=X, pady=(10, 0),
                                      after=self.connect_stat)
        if self.dt_state_var.get() in ("", "等待准备"):
            self.dt_state_var.set("token 已接管，可以直接开始任务" if token
                                  else "尚未接管 token")
        if hasattr(self, "old_state_var"):
            self.old_state_var.set(
                f"已连接（端口 {self._client_port}）" if self._client_port
                else ("TBe+ 在运行，但未接管调试端口" if self._client_running
                      else "未检测到 TBe+ 客户端"))
        if self.dt_token_var.get() == "" and token:
            self.dt_token_var.set(token)

    def _on_prepare(self) -> None:
        if self.mode == "dingtalk":
            self._on_dingtalk_prepare()
        else:
            self._on_attach()

    def _on_dingtalk_prepare(self) -> None:
        if self.starting:
            return
        self.stop_flag.clear()
        self.starting = True
        self._busy(True)
        self.btn_stop.set_enabled(False)
        self.pill.set("连接中", "run")
        self.stage_var.set("正在准备钉钉版 e+")
        self.dt_state_var.set("正在启动客户端并读取 token…")
        self.log("")
        self.log("===== 准备：钉钉版 e+ =====")

        def work() -> None:
            try:
                token = dingtalk.auto_prepare(
                    APP_DIR / "state.json",
                    [self.cfg.dingtalk_exe] if self.cfg.dingtalk_exe else [],
                    log=self.log,
                    status=lambda text: self.ui_queue.put(("dt_status", text)),
                    stop_event=self.stop_flag,
                )
            except Exception as exc:  # noqa: BLE001
                self.log(f"[出错] {exc}")
                token = ""
            self.ui_queue.put(("dt_ready", token))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _dt_ready(self, token: str) -> None:
        if self.mode != "dingtalk":
            return
        self.starting = False
        self.worker = None
        self._busy(False)
        self.btn_stop.set_enabled(False)
        self._dt_token = token or ""
        if token:
            self.pill.set("已完成", "ok")
            self.stage_var.set("token 已接管")
            self.dt_state_var.set("已接管 token，可以开始任务（客户端可关闭）")
            self.dt_manual_note.set("token 校验通过，已写入 state.json")
            self.log("准备完成：token 已接管，之后可以纯 HTTP 运行。")
            self._show_page(HOME)
        else:
            self.pill.set("空闲", "idle")
            self.stage_var.set("等待登录后重试")
            self.dt_state_var.set(
                "没读到有效 token：客户端若显示已登录，请完全退出后重开；"
                "否则先在客户端重新登录，或手动粘贴 tbea_art_token")
            self.log("准备未完成：客户端在运行但没拿到有效登录态。")
            self.log("  · 已登录却失败：完全退出 TBeHome 再重开，让它重新下发 token；")
            self.log("  · 或到「手动填写 token」粘贴新的 tbea_art_token。")
            self._show_page(CONNECT)
            self._start_dt_watch()
        self._refresh_status()
        self._refresh_connect()

    def _start_dt_watch(self) -> None:
        if self._dt_watch_active:
            return
        self._dt_watch_active = True

        def work() -> None:
            token = dingtalk.watch_token(
                APP_DIR / "state.json", timeout=300, log=self.log,
                status=lambda text: self.ui_queue.put(("dt_status_watch", text)),
                stop_event=self.stop_flag,
                reopen_fn=dingtalk.open_news_section,   # 等待期间周期性重试自动打开新闻资讯
            )
            self.ui_queue.put(("dt_found", token))

        threading.Thread(target=work, daemon=True).start()

    def _dt_found(self, token: str) -> None:
        self._dt_watch_active = False
        if self.mode != "dingtalk" or not token:
            return
        self._dt_token = token
        if hasattr(self, "dt_state_var"):
            self.dt_state_var.set("已接管 token，可以开始任务（客户端可关闭）")
        if hasattr(self, "dt_manual_note"):
            self.dt_manual_note.set("token 校验通过，已写入 state.json")
        self.pill.set("已接管", "ok")
        self.stage_var.set("token 已接管")
        self.log("后台已接管 token（客户端现已可以关闭）。")
        self._refresh_status()
        self._refresh_connect()

        # 自动恢复：此前是「一键开始」发起的请求正在等登录，
        # 现在 token 到位，直接接着认证→运行，不用用户再点一次「开始」。
        pending = self.launcher.take_pending_auth()
        if pending is not None and self._auto_launch_armed:
            self.log("登录已完成，自动继续刚才的任务…")
            self.pill.set("运行中", "run")
            self.stage_var.set("正在检查登录")

            def worker() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    loop.run_until_complete(self._resume_after_auth(pending))
                except Exception as exc:  # noqa: BLE001
                    self._last_error = str(exc)
                    self.log(f"[出错] {exc}")
                finally:
                    try:
                        loop.close()
                    except Exception:
                        pass
                    self.ui_queue.put(("finish", None))

            self.worker = threading.Thread(target=worker, daemon=True)
            self.worker.start()

    async def _resume_after_auth(self, req: OB.LaunchRequest) -> None:
        """登录成功后的续跑：从认证阶段直接进运行，不重复准备。"""
        snap = req.snapshot or self.cfg
        probe = LikeEngine(snap, dry_run=False, log=self.log)
        if not await probe.ensure_http():
            self.launcher.fail(OB.TOKEN_INVALID, "登录信息校验没通过，请重新登录")
            self._last_error = self.launcher.detail
            return
        self.launcher.to(OB.READY, "登录完成，开始执行")
        self.launcher.to(OB.RUNNING, "正在处理新闻")
        self.ui_queue.put(("stage", "正在获取新闻"))
        self.running = True
        engine = LikeEngine(snap, dry_run=False, log=self.log,
                            stop_flag=self.stop_flag.is_set)
        results = await engine.run(limit=self.limit_stepper.get())
        summary = summarize(results)
        self.log("")
        self.log(summary)
        self._result_summary = summary
        self.ui_queue.put(("result", summary))
        if self.stop_flag.is_set():
            self.launcher.cancel()
        else:
            self.launcher.finish("已完成")

    def _on_open_news(self) -> None:
        exe = dingtalk.find_home_exe(
            [self.cfg.dingtalk_exe] if self.cfg.dingtalk_exe else [], self.log)
        if exe is None:
            self.dt_state_var.set("没有找到钉钉版 e+，请先安装或在配置里指定")
            return
        if not dingtalk.is_home_running() and not dingtalk.launch_home(exe, self.log):
            self.dt_state_var.set("钉钉版 e+ 启动失败，请手动打开")
            return
        dingtalk.bring_home_to_front()
        self.dt_state_var.set("已把钉钉版 e+ 带到前台，请点开「e+」→「新闻资讯」")
        self.log("已把钉钉版 e+ 带到前台。打开「e+ → 新闻资讯」后，程序会自动接管 token。")
        self._start_dt_watch()

    def _open_home_dir(self) -> None:
        exe = dingtalk.find_home_exe(
            [self.cfg.dingtalk_exe] if self.cfg.dingtalk_exe else [], self.log)
        if exe is None:
            messagebox.showinfo("没找到客户端", "没有找到 TBeHome.exe。", parent=self.root)
            return
        try:
            os.startfile(str(exe.parent))  # noqa: S606
        except Exception as exc:  # noqa: BLE001
            messagebox.showinfo("打开目录", str(exc), parent=self.root)

    def _paste_token(self) -> None:
        """从剪贴板读 token：校验是网络操作，粘贴本身必须立即完成。"""
        try:
            text = self.root.clipboard_get().strip()
        except Exception:  # noqa: BLE001 - 剪贴板为空/不是文本
            self.dt_manual_note.set("剪贴板里没有文本")
            return
        if len(text) > 200:
            self.dt_manual_note.set("剪贴板内容不像 token（太长）")
            return
        self.dt_token_var.set(text)
        self.dt_manual_note.set("已从剪贴板填入，点「保存并校验」")

    def _save_dt_token(self) -> None:
        """校验放到后台线程：detail 接口平均 2.5 秒，以前会把界面卡死。"""
        token = self.dt_token_var.get().strip()
        if len(token) != 32 or any(c not in "0123456789abcdefABCDEF" for c in token):
            self.dt_manual_note.set("格式不对：应为 32 位十六进制")
            return
        token = token.lower()
        self.dt_manual_note.set("正在校验…（约 5–10 秒，界面不会卡住）")
        if hasattr(self, "btn_save_token"):
            self.btn_save_token.set_enabled(False)

        def work() -> None:
            ok = dingtalk.token_valid(token)
            self.ui_queue.put(("token_check", (token, ok)))

        threading.Thread(target=work, daemon=True).start()

    def _on_token_checked(self, token: str, ok: bool) -> None:
        if hasattr(self, "btn_save_token"):
            self.btn_save_token.set_enabled(True)
        if not ok:
            self.dt_manual_note.set(
                "校验失败：token 已过期或无效。请在客户端重新登录后，"
                "重新复制 tbea_art_token（不是浏览器密码）。")
            return
        newsapi.remember_token(APP_DIR / "state.json", token, "手动填写")
        self.cfg.news_token = token
        self._dt_token = token
        self.dt_manual_note.set("校验通过，已保存")
        self.dt_state_var.set("已接管 token，可以开始任务")
        self.log("已手动保存并验证 token。")
        self._refresh_status()
        self._refresh_connect()

    def _on_settings_resize(self, event) -> None:
        pad = max(0, event.width - 880)
        for card in getattr(self, "_setting_cards", []):
            if card.winfo_manager():   # 折叠起来（未 pack）的面板跳过
                card.pack_configure(padx=(0, pad))

    # ==================================================================
    # 板块
    # ==================================================================
    def _mode_boards(self) -> list:
        """当前版本要跑的板块名（与引擎实际使用的名字一致）。"""
        if not self.mode:
            return []
        names = []
        for name in MODES[self.mode]["boards"]:
            if name == "钉钉版e+新闻资讯":
                names.append(self.cfg.dingtalk_news_name)
            else:
                names.append(name)
        return names

    def _build_board_chips(self) -> None:
        for row in (self.chip_row1, self.chip_row2):
            for child in row.winfo_children():
                child.destroy()
        self.board_chips = {}
        self._chips_per_row = None      # 胶囊重建后必须重新排布一次
        names = self._mode_boards()
        for name in names:
            self.board_chips[name] = W.Chip(
                self.chip_row1.master, name, True, command=self._on_board_change)
        self._layout_board_chips(self._compact or False)
        self.mode_label.set(f"当前：{MODES[self.mode]['title']}")
        self.ver_var.set(f"TBE+ 自动化中心  v{VERSION}")

    def _layout_board_chips(self, compact: bool) -> None:
        if not getattr(self, "board_chips", None):
            return
        per_row = 2 if compact else 4
        # 排布方式没变就直接返回：以前每次 compact 重算都会销毁/重排全部
        # 胶囊再 panel.fit()（内部 update_idletasks），单次约 180ms。
        if self._chips_per_row == per_row:
            return
        self._chips_per_row = per_row
        for row in (self.chip_row1, self.chip_row2):
            for child in row.winfo_children():
                child.pack_forget()
        for i, chip in enumerate(self.board_chips.values()):
            row = self.chip_row1 if i < per_row else self.chip_row2
            chip.pack(in_=row, side=LEFT, padx=(0, 8), pady=2)
        panel = getattr(self, "board_panel", None)
        if panel is not None:
            panel.fit(extra=10)

    def _on_board_change(self) -> None:
        self._sync_sections()
        self._refresh_summary()

    def _on_fast_toggle(self) -> None:
        self.fast_var.set(self.fast_switch.get())
        self._refresh_summary()

    def _on_verify_toggle(self) -> None:
        self.verify_var.set(self.verify_switch.get())
        self._refresh_summary()

    def _refresh_summary(self) -> None:
        if not getattr(self, "sum_boards", None):
            return
        boards = [n for n, chip in self.board_chips.items() if chip.get()]
        self.sum_boards.set(
            "板块：" + ("、".join(boards) if boards else "一个都没选 —— 跑起来不会做任何事"))
        since_raw = self.since_var.get().strip()
        since = since_raw or "不限"
        until = ("今天" if self.until_now_var.get()
                 else (self.until_var.get().strip() or "不限"))
        mode = "直接点赞（快）" if self.fast_switch.get() else "查状态 + 点赞（准）"
        limit = self.limit_stepper.get()
        plan = [f"时间段 {since} ~ {until}", mode,
                "每板块不限篇数" if not limit else f"每板块 {limit} 篇"]
        if self.verify_switch.get():
            plan.append("点赞后复查")
        self.sum_plan.set(" · ".join(plan))
        self._refresh_task_summary(boards, since_raw, until)

    def _refresh_task_summary(self, boards: list, since: str, until: str) -> None:
        """主界面「本次任务」摘要：准确展示真实处理范围。"""
        if not getattr(self, "task_summary_var", None):
            return
        mode = self.mode or ""
        version = MODES.get(mode, {}).get("title", "未选择版本")
        self.task_summary_var.set(
            f"{version} · 板块：{'、'.join(boards) if boards else '一个都没选'}"
            f" · 运行方式：{'直接点赞（快）' if self.fast_switch.get() else '查状态+点赞（准）'}"
        )
        # 真实处理范围：不能为了让界面好看就偷偷缩小
        if since:
            range_text = f"处理范围：{since} ~ {until or '今天'}"
        elif mode == "dingtalk":
            days = max(1, self.cfg.dingtalk_default_days)
            range_text = (
                f"处理范围：未设开始日期 → 按程序默认只处理最近 {days} 天"
                f"（钉钉版新闻上万篇；想处理更多请在「任务设置」里填开始日期）"
            )
        else:
            range_text = "处理范围：未设开始日期 → 不限起始时间，处理全部文章"
        self.task_range_var.set(range_text)

    def _on_range(self, key: str) -> None:
        today = date.today()
        if key == "none":
            self.since_var.set("")
        else:
            self.since_var.set((today - timedelta(days=int(key))).isoformat())
        self.until_now_var.set(True)
        self.now_chip.set(True)
        self._toggle_until()

    def _toggle_until(self) -> None:
        on = bool(self.now_chip.get())
        self.until_now_var.set(on)
        if on:
            self.until_var.set(date.today().isoformat())
        self.until_entry.configure(state="disabled" if on else "normal")
        self._refresh_summary()

    # ==================================================================
    # 状态 / 日志
    # ==================================================================
    def log(self, message: str) -> None:
        self.log_queue.put(message)

    def _drain(self) -> None:
        """把后台日志搬到界面：批量写入 + 统计节流。

        以前每行都 append 两次日志控件、再调一次 _recalc（四张统计卡全部
        重画）。实测 300 行要 8~9 秒，期间窗口完全无响应。现在日志攒成一批
        一次插入，_recalc 最多每 150ms 触发一次。
        """
        batch: list[str] = []
        drained = 0
        while drained < 300:
            try:
                message = self.log_queue.get_nowait()
            except queue.Empty:
                break
            batch.append(message)
            self._ingest(message)
            drained += 1
        if batch:
            self.home_log.append_many(batch)
            self.full_log.append_many(batch)
        if self._stats_dirty:
            now = time.monotonic()
            if not self.running or now - self._last_recalc >= 0.15:
                self._last_recalc = now
                self._stats_dirty = False
                self._recalc()
        while True:
            try:
                kind, payload = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "status":
                self._apply_status(payload["port"], payload["running"],
                                   payload["targets"])
            elif kind == "detected":
                self._apply_detection(payload)
            elif kind == "stage":
                self.stage_var.set(payload)
            elif kind == "need_auth":
                self.pill.set("等待登录", "warn")
                self.stage_var.set(payload)
                self.current_var.set(payload)
            elif kind == "result":
                self._show_result_row(payload)
            elif kind == "token_refreshed":
                self._on_token_refreshed(payload)
            elif kind == "vpn_hint":
                self._on_vpn_hint(payload)
            elif kind == "finish":
                self._finish()
            elif kind == "dt_status":
                if hasattr(self, "dt_state_var"):
                    self.dt_state_var.set(payload)
                self.stage_var.set(payload)
            elif kind == "dt_ready":
                self._dt_ready(payload)
            elif kind == "dt_status_watch":
                if hasattr(self, "dt_state_var") and self.mode == "dingtalk":
                    self.dt_state_var.set(payload)
            elif kind == "dt_found":
                self._dt_found(payload)
            elif kind == "token_check":
                self._on_token_checked(*payload)
        self.root.after(80, self._drain)

    def _refresh_status(self) -> None:
        if self._status_busy:
            return
        self._status_busy = True
        self._status_event.clear()
        self.status_var.set("检测中…")
        self.status_note.set("正在确认 TBe+ 是否已接管")
        self._draw_dot(C["warn"])

        def work() -> None:
            port = None
            targets: list = []
            running = False
            try:
                if self.mode == "dingtalk":
                    running = dingtalk.is_home_running()
                else:
                    port = client_mod.resolve_debug_port(self.cfg.debug_port)
                    if port:
                        targets = client_mod.summarize_targets(port)
                    else:
                        running = client_mod.is_client_running()
            except Exception:  # noqa: BLE001
                pass
            self.ui_queue.put(("status", {"port": port, "running": running,
                                          "targets": targets}))

        threading.Thread(target=work, daemon=True).start()

    def _apply_status(self, port, running: bool, targets: list) -> None:
        self._status_busy = False
        self._client_port = port
        self._client_running = bool(running)
        self._status_event.set()
        if self.mode == "dingtalk":
            running = dingtalk.is_home_running()
            self._client_running = bool(running)
            token = getattr(self, "_dt_token", "") or newsapi.remembered_token(
                APP_DIR / "state.json")
            self._dt_token = token
            if token:
                self.status_var.set("已接管")
                self.status_note.set("token 已缓存\n可离线执行，无需客户端")
                self._draw_dot(C["ok"])
                if not self.running:
                    self.pill.set("已接管", "ok")
            elif running:
                self.status_var.set("已启动")
                self.status_note.set("钉钉版 e+ 已启动\n请打开 e+ → 新闻资讯")
                self._draw_dot(C["warn"])
                if not self.running:
                    self.pill.set("已启动", "run")
            else:
                self.status_var.set("未连接")
                self.status_note.set("未检测到钉钉版 e+\n点「启动钉钉版 e+」")
                self._draw_dot(C["text3"])
                if not self.running:
                    self.pill.set("未连接", "idle")
            self.status_card.fit(extra=10)
            self._sync_attach_button()
            self._refresh_adv()
            self._refresh_connect()
            return
        if port:
            self.cfg.debug_port = port
            title = (targets[0][1] if targets else "") or ""
            title = title[:12] + ("…" if len(title) > 12 else "")
            self.status_var.set("已连接")
            self.status_note.set(f"端口 {port} · 视图 {len(targets)} 个\n{title}")
            self._draw_dot(C["ok"])
        elif running:
            self.status_var.set("未接管")
            self.status_note.set("TBe+ 在运行，无调试端口\n点「准备」重启并接管")
            self._draw_dot(C["warn"])
        else:
            self.status_var.set("未连接")
            self.status_note.set("没检测到 TBe+ 客户端\n可用 token 免客户端运行")
            self._draw_dot(C["text3"])
        self.status_card.fit(extra=10)
        self._refresh_adv()
        self._sync_attach_button()

    def _sync_attach_button(self) -> None:
        if self.running or self.starting:
            return
        if self.mode == "dingtalk":
            if getattr(self, "_dt_token", ""):
                self.btn_attach.set_text("重新接管 token", "\uE72C")
            elif self._client_running:
                self.btn_attach.set_text("重新准备", "\uE72C")
            else:
                self.btn_attach.set_text("启动钉钉版 e+", "\uE8A7")
            return
        if self._client_port:
            self.btn_attach.set_text("重新接管客户端", "\uE72C")
        else:
            self.btn_attach.set_text(self._btn_attach_idle, "\uE72C")

    def _refresh_adv(self) -> None:
        token = ((self.cfg.news_token or "").strip()
                 or newsapi.remembered_token(APP_DIR / "state.json"))
        token_text = (f"{token[:6]}…{token[-4:]}" if len(token) > 12
                      else ("未设置" if not token else token))
        if self.mode == "dingtalk":
            self.adv_var.set(
                f"执行方式 纯 HTTP    令牌 {token_text}    "
                f"接口限速 {self.cfg.api_rate}/秒    并发 {self.cfg.api_concurrency}")
        else:
            self.adv_var.set(
                f"调试端口 {self.cfg.debug_port}    接口限速 {self.cfg.api_rate}/秒    "
                f"并发 {self.cfg.api_concurrency}    令牌 {token_text}")

    def _reload_config(self) -> None:
        self.cfg = load_config()
        self._portal_master = list(self.cfg.portal_cards)
        self.fast_switch.set(not self.cfg.api_read_state)
        self.verify_switch.set(self.cfg.api_verify)
        self._build_board_chips()
        self._sync_sections()
        self.log("已重新读取 config.json")
        self._refresh_status()

    def _open_output(self) -> None:
        try:
            os.startfile(str(APP_DIR))  # noqa: S606  (Windows 专用)
        except Exception as exc:  # noqa: BLE001
            messagebox.showinfo("程序目录", f"{APP_DIR}\n\n({exc})", parent=self.root)

    # ==================================================================
    # 板块进度
    # ==================================================================
    def _sync_sections(self) -> None:
        if self.running or not self.mode:
            return
        names = [n for n, chip in self.board_chips.items() if chip.get()]
        host = getattr(self, "sections_strip", None)
        if host is None:
            return
        for child in host.winfo_children():
            child.destroy()
        self.sections = {}
        self._section_labels = []
        for i, name in enumerate(names):
            if i:
                tk.Frame(host, bg=C["stroke"], width=1, height=14).pack(
                    side=LEFT, padx=10)
            box = tk.Frame(host, bg=C["surface"])
            box.pack(side=LEFT)
            tk.Label(box, text=name, font=T.f(9), fg=C["text3"],
                     bg=C["surface"]).pack(side=LEFT)
            count = tk.Label(box, text="—", font=T.mono(8), fg=C["text2"],
                             bg=C["surface"])
            count.pack(side=LEFT, padx=(6, 0))
            flag = tk.Label(box, text="待处理", font=T.f(9), fg=C["text3"],
                            bg=C["surface"])
            flag.pack(side=LEFT, padx=(6, 0))
            self.sections[name] = {
                "row": box, "count": count, "flag": flag,
                "total": 0, "last": 0,
                "c": {"liked": 0, "already": 0, "dry": 0,
                      "unclear": 0, "failed": 0, "auth": 0},
            }
        if not names:
            tk.Label(host, text="没有勾选任何板块，请到「任务设置」里勾选。",
                     font=T.f(9), fg=C["text3"], bg=C["surface"]).pack(
                side=LEFT)
        if getattr(self, "exec_panel", None):
            self.exec_panel.fit(extra=12)
        self._recalc()

    def _add_section_row(self, name: str) -> None:
        host = getattr(self, "sections_strip", None)
        if host is None:
            return
        box = tk.Frame(host, bg=C["surface"])
        box.pack(side=LEFT, padx=(0, 10))
        tk.Label(box, text=name, font=T.f(9), fg=C["text3"],
                 bg=C["surface"]).pack(side=LEFT)
        count = tk.Label(box, text="—", font=T.mono(8), fg=C["text2"],
                         bg=C["surface"])
        count.pack(side=LEFT, padx=(6, 0))
        flag = tk.Label(box, text="待处理", font=T.f(9), fg=C["text3"],
                        bg=C["surface"])
        flag.pack(side=LEFT, padx=(6, 0))
        self.sections[name] = {
            "row": box, "count": count, "flag": flag,
            "total": 0, "last": 0,
            "c": {"liked": 0, "already": 0, "dry": 0,
                  "unclear": 0, "failed": 0, "auth": 0},
        }

    def _fit_sections_panel(self) -> None:
        pass

    def _recalc(self) -> None:
        self._stats_dirty = False
        total = sum(s["total"] for s in self.sections.values())
        done = sum(s["last"] for s in self.sections.values())
        agg = {"liked": 0, "already": 0, "dry": 0,
               "unclear": 0, "failed": 0, "auth": 0}
        for sec in self.sections.values():
            for k in agg:
                agg[k] += sec["c"][k]

        frac = (done / total) if total else 0.0
        self.home_bar.set(frac)
        if total:
            pct = done * 100 // total
            self.prog_var.set(f"{done} / {total}")
            self.prog_note.set(f"{pct}%")
        else:
            self.prog_var.set("0 / 0")
            self.prog_note.set("等待开始" if not self.running else "正在统计")

        pending = max(total - done, 0)
        ok_count = agg["liked"] + agg["already"]

        self.card_processed.set(
            done,
            f"共 {total} 篇" if total else "尚未开始",
            total=total or 0,
        )
        self.card_liked.set(
            agg["liked"],
            f"待处理 {agg['dry']}" if agg["dry"] else "",
            accent=C["accent"],
        )
        self.card_already.set(
            agg["already"],
            "已赞过，自动跳过" if agg["already"] else "",
            accent=C["ok"],
        )
        fail_note = "可重跑补齐" if agg["failed"] else ""
        if agg["auth"]:
            # token 过期不是"这几篇点不上"，而是一整批都没法跑，单独说清楚
            fail_note = (f"{fail_note} · " if fail_note else "") + \
                f"登录失效 {agg['auth']} 篇"
        self.card_failed.set(
            agg["failed"],
            fail_note,
            accent=C["err"],
        )
        if hasattr(self, "pending_var"):
            self.pending_var.set(str(pending))
            self.ok_var.set(str(ok_count))
            self.fail_var.set(str(agg["failed"]))

        # 旧版「处理进度 / 运行质量」中段卡片已移除，保留兼容分支
        if hasattr(self, "seg") and hasattr(self, "legend_vars"):
            self.seg.set([agg["liked"], agg["already"], pending, agg["failed"]],
                         [C["ok"], C["slate"], C["stroke_hi"], C["err"]])
            for key, value in (("liked", agg["liked"]),
                               ("already", agg["already"]),
                               ("pending", pending),
                               ("failed", agg["failed"])):
                self.legend_vars[key].set(str(value))
        elapsed = (time.monotonic() - self.started_at) if self.running else \
            getattr(self, "last_elapsed", 0.0)
        if hasattr(self, "quality_vars"):
            if done:
                rate = (agg["liked"] + agg["already"]) * 100.0 / done
                self.quality_vars["rate"].set(f"{rate:.0f}%")
                self.quality_vars["speed"].set(f"{elapsed / done:.1f}s")
            else:
                self.quality_vars["rate"].set("—")
                self.quality_vars["speed"].set("—")
            self.quality_vars["batch"].set(f"{done}/{total}" if total else "—")

        # 六阶段：连接 → 认证 → 获取 → 筛选 → 点赞 → 统计
        port_ready = bool(self._client_port) or self.mode == "dingtalk"
        auth_ready = port_ready or bool(getattr(self, "_dt_token", ""))
        filter_done = self._filter_seen or (total > 0 and done > 0)
        if not self.running and getattr(self, "_last_error", ""):
            states = [
                "done" if port_ready else "error",
                "done" if auth_ready else "error",
                "done" if total else "idle",
                "done" if filter_done else "idle",
                "done" if done else "idle",
                "error",
            ]
            self.run_state.configure(text="● 失败", fg=C["err"])
        elif self.running:
            states = [
                "done" if port_ready else "active",
                "done" if auth_ready else "active",
                "done" if total else "active",
                "done" if filter_done else ("active" if total else "idle"),
                "done" if (total and done >= total) else ("active" if done else "idle"),
                "idle",
            ]
            self.run_state.configure(text="● 运行中", fg=C["accent"])
        elif done and total and done >= total:
            states = ["done"] * 6
            self.run_state.configure(text="● 已完成", fg=C["ok"])
        elif done:
            states = ["done", "done", "done", "done", "active", "idle"]
            self.run_state.configure(text="● 运行中", fg=C["accent"])
        else:
            states = ["idle"] * 6
            self.run_state.configure(text="● 就绪", fg=C["text3"])
        if getattr(self, "steps", None):
            self.steps.set_states(states)

        if self.running:
            prefix = f"正在处理 {self.cur_section}" if self.cur_section else "正在准备"
            self.stage_var.set(f"{prefix} · {done}/{total} 篇" if total else prefix)
        elif done and not self.stage_var.get().startswith("已完成"):
            self.stage_var.set("已完成")

        if getattr(self, "footer_var", None) is not None:
            mode_text = "钉钉版 e+ · 纯 HTTP 模式" if self.mode == "dingtalk" \
                else "老版本 TBe+ · 客户端会话模式"
            self.footer_var.set(
                f"TBE+ 自动化中心  v{VERSION}    {mode_text}    "
                "仅供内部资讯处理使用"
            )

    def _ingest(self, line: str) -> None:
        s = line.strip()
        if "时间段筛选" in s:
            self._filter_seen = True
            self._stats_dirty = True
            return
        m = re.match(r"^板块：(.+)$", s) or re.match(r"^板块（会话）：(.+)$", s)
        if m:
            name = m.group(1).strip()
            self.cur_section = name
            if name not in self.sections:
                self._add_section_row(name)
            self.current_var.set(f"正在处理：{name}")
            self.stage_var.set(f"正在处理 {name}")
            return

        m = re.match(r"^列表里共 (\d+) 篇", s)
        if m and self.cur_section in self.sections:
            self.sections[self.cur_section]["total"] = int(m.group(1))
            self._stats_dirty = True
            return

        m = re.match(r"^\[(\d+)/(\d+)\]\s+(.+)$", s)
        if m:
            idx, total, rest = int(m.group(1)), int(m.group(2)), m.group(3)
            sec = self.sections.get(self.cur_section or "")
            if sec is None:
                return
            if total:
                sec["total"] = max(sec["total"], total)
            if idx <= sec["last"]:
                return
            sec["last"] = idx
            rest = re.sub(r"^\d{2}-\d{2}\s+", "", rest)
            kind, title = "failed", rest
            for label, k in STATUS_KINDS:
                if rest.startswith(label):
                    kind, title = k, rest[len(label):].strip()
                    break
            title = re.sub(r"^\([^)]*\)\s*", "", title)   # 去掉 "(赞数 12)" 这类尾巴
            sec["c"][kind] = sec["c"].get(kind, 0) + 1
            sec["count"].configure(
                text=f"{idx}/{sec['total']}" if sec["total"] else str(idx),
                fg=C["text2"])
            tones = {"liked": C["accent"], "already": C["ok"],
                     "dry": C["warn"], "unclear": C["warn"], "failed": C["err"]}
            sec["flag"].configure(text="处理中", fg=tones.get(kind, C["text3"]))
            if title:
                self.current_var.set(title[:52] + ("…" if len(title) > 52 else ""))
            self._stats_dirty = True
            return

        if s.startswith("本板块小结") and self.cur_section in self.sections:
            sec = self.sections[self.cur_section]
            sec["flag"].configure(text="已完成", fg=C["ok"])
            self._stats_dirty = True
            return

        if "已手动停止" in s:
            self.current_var.set("已停止。已经点上的赞不会重复。")

    # ==================================================================
    # 计时 / 运行状态
    # ==================================================================
    def _tick(self) -> None:
        if self.running:
            sec = int(time.monotonic() - self.started_at)
            self.elapsed_var.set(f"用时 {sec // 60:02d}:{sec % 60:02d}")
            if hasattr(self, "run_time_var"):
                self.run_time_var.set(f"{sec // 60:02d}:{sec % 60:02d}")
            self.current_time.set(time.strftime("%H:%M:%S"))
        self.root.after(500, self._tick)

    def _busy(self, busy: bool) -> None:
        for button in (self.btn_attach, self.btn_dry, self.btn_run,
                       getattr(self, "btn_retry", None)):
            if button is not None:
                button.set_enabled(not busy)
        self.btn_stop.set_enabled(busy)
        self.btn_run.set_loading(busy)

    def _reset_progress(self) -> None:
        self.cur_section = None
        self.last_elapsed = 0.0
        self._filter_seen = False
        self._sync_sections()
        self.current_var.set("正在准备…")
        self.current_time.set("")
        self.elapsed_var.set("用时 00:00")
        if hasattr(self, "run_time_var"):
            self.run_time_var.set("00:00")

    # ==================================================================
    # 任务调度
    # ==================================================================
    def _start(self, title: str, coro_factory, *, prepare: bool = False) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("正在运行", "上一个任务还没结束，请稍等。",
                                parent=self.root)
            return
        if not self.mode:
            return
        self.stop_flag.clear()
        self._busy(True)
        self.starting = True
        self._reset_progress()
        self.running = True
        self.finished_ok = False
        self._last_error = ""
        self.started_at = time.monotonic()
        self.last_elapsed = 0.0
        self.current_time.set(time.strftime("%H:%M:%S"))
        self.pill.set("运行中" if not prepare else "连接中", "run")
        self.stage_var.set("正在接管客户端" if prepare else "正在准备")
        if prepare:
            self.btn_attach.set_text("正在接管…", "\uE72C")
        self.log("")
        self.log(f"===== {title} =====")

        def worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(coro_factory())
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)
                self.log(f"[出错] {exc}")
            finally:
                try:
                    loop.close()
                except Exception:
                    pass
                self.ui_queue.put(("finish", None))

        self.worker = threading.Thread(target=worker, daemon=True)
        self.worker.start()

    def _finish(self) -> None:
        self.running = False
        self.starting = False
        state = self.launcher.state
        self._refresh_status()

        if state == OB.LOGIN_REQUIRED:
            # 需要用户去客户端登录：允许「取消」，但不显示"失败"
            self._busy(False)
            self.btn_stop.set_enabled(True)
            self.btn_stop.set_text("取消", "\uE711")
            self.pill.set("等待登录", "warn")
            self.stage_var.set("等待登录")
            self.current_var.set(self.launcher.detail)
            self.result_var.set("")
        else:
            self._busy(False)
            if self._last_error:
                self.pill.set("失败", "err")
                self.stage_var.set("任务失败")
                self.current_var.set(self._last_error[:90])
                self._show_result_row(self._last_error[:90])
            elif self.stop_flag.is_set() or state == OB.STOPPED:
                self.pill.set("已停止", "warn")
                self.stage_var.set("已停止")
                self.current_var.set("已停止。已经点上的赞不会重复。")
            else:
                self.pill.set("已完成", "ok")
                self.stage_var.set("已完成")
                self.current_var.set("完成。可以再跑一次补上没成功的文章。")
                if self._result_summary:
                    self._show_result_row(self._result_summary)
        self.finished_ok = (state == OB.COMPLETED and not self._last_error)
        if self.started_at:
            self.last_elapsed = time.monotonic() - self.started_at
            sec = int(self.last_elapsed)
            self.elapsed_var.set(f"用时 {sec // 60:02d}:{sec % 60:02d}")
        self._recalc()
        self._sync_attach_button()
        # 登录态失效导致整批中断时，主动告诉用户怎么办（别只留一行错误）
        self._maybe_warn_auth_expired()

    def _maybe_warn_auth_expired(self) -> None:
        """结果里出现 auth-expired 就弹窗引导重新登录，避免用户以为程序坏了。"""
        if getattr(self, "_auth_warned", False):
            return
        summary = self._result_summary or ""
        err = self._last_error or ""
        text = summary + "\n" + err
        if not any(k in text for k in ("auth-expired", "登录超时", "登录状态已过期")):
            return
        self._auth_warned = True
        self.pill.set("需重新登录", "warn")
        self.stage_var.set("登录态已失效")
        self.current_var.set("钉钉版登录态已过期，需要重新登录客户端。")
        messagebox.showwarning(
            "需要重新登录钉钉版 e+",
            "新闻站返回「登录超时」，说明钉钉版 e+ 的登录状态已经过期。\n\n"
            "请这样处理：\n"
            "1. 打开钉钉版 e+，退出或重新登录你的账号；\n"
            "2. 登录后点开一次「新闻资讯」，确认能看到新闻列表；\n"
            "3. 回到本程序，点主界面右侧的「刷新 Token」；\n"
            "4. 再点「一键开始任务」即可。\n\n"
            "（登录是账号安全验证，程序不能替你完成。）",
            parent=self.root,
        )

    def _show_result_row(self, summary: str) -> None:
        """显示完成结果条。cur_row 未 pack 时不能用 before，避免 TclError。"""
        if not getattr(self, "result_row", None):
            return
        self.result_var.set(self._short_result(summary))
        row = self.result_row
        if row.winfo_manager():
            return
        if self.cur_row.winfo_manager():
            row.pack(fill=X, padx=18, pady=(4, 4), before=self.cur_row)
        else:
            row.pack(fill=X, padx=18, pady=(4, 4))

    def _short_result(self, summary: str) -> str:
        """把 summarize() 的多行文本压成一行，展示在结果区。"""
        lines = [l.strip() for l in summary.splitlines() if l.strip()]
        for i, line in enumerate(lines):
            if "全部板块合计" in line and i + 1 < len(lines):
                return lines[i + 1]
        return lines[0][:100] if lines else "任务已结束"

    # ==================================================================
    # 三个按钮
    # ==================================================================
    def _on_attach(self) -> None:
        if self.starting:
            return
        if not messagebox.askyesno(
                "准备接管",
                "这一步会关闭正在运行的 TBe+ 客户端，再带调试端口重新启动。\n\n"
                "登录状态会保留，但正在进行的对话窗口会被中断。\n\n确定继续吗？",
                parent=self.root):
            return
        self._start("准备：重启并接管 TBe+", self._attach_job, prepare=True)

    async def _attach_job(self) -> None:
        preferred = self.cfg.debug_port
        found = client_mod.resolve_debug_port(preferred, self.log)
        if found:
            self.cfg.debug_port = found
            if found != preferred:
                client_mod.save_debug_port(found)
            self.log(f"客户端已经处于可接管状态（端口 {found}）")
            self.log("准备完成，可以点「试运行」或「开始点赞」了。")
            return

        exe = client_mod.resolve_client_exe(self.cfg.client_exe_candidates, self.log)
        if exe is None:
            self.log("")
            self.log("没能自动找到 TBe.exe，请在接下来弹出的窗口里手动选一下。")
            chosen = self._ask_client_exe()
            if not chosen:
                self.log("没有选择 TBe.exe，已取消。")
                return
            exe = Path(chosen)
            if client_mod.save_client_exe(exe, self.cfg.client_exe_candidates):
                self.log(f"已经记到 config.json，下次会自动用它：{exe}")
            self.cfg.client_exe_candidates = [str(exe)] + list(
                self.cfg.client_exe_candidates)

        used = client_mod.restart_client(
            exe, preferred, self.cfg.restart_wait_seconds, self.log)
        if not used:
            self.log("准备失败。")
            return
        self.cfg.debug_port = used
        if used != preferred:
            client_mod.save_debug_port(used)
        self.log(f"准备完成（调试端口 {used}），可以点「试运行」或「开始点赞」了。")

    def _ask_client_exe(self) -> str:
        result: dict = {}
        done = threading.Event()

        def ask() -> None:
            try:
                result["path"] = filedialog.askopenfilename(
                    parent=self.root,
                    title="请选择 TBe.exe（在 TBe+ 的安装目录里）",
                    filetypes=[("TBe 主程序", "TBe.exe"),
                               ("可执行文件", "*.exe"), ("所有文件", "*.*")])
            finally:
                done.set()

        self.root.after(0, ask)
        done.wait(timeout=600)
        return result.get("path") or ""

    def _need_token(self) -> bool:
        """钉钉版没有 token 时，直接去引导页，绝不回退到旧版客户端。"""
        if self.mode != "dingtalk":
            return False
        token = getattr(self, "_dt_token", "") or newsapi.remembered_token(
            APP_DIR / "state.json")
        if token:
            return False
        self._show_page(CONNECT)
        self.dt_state_var.set("还没有接管 token，先点「一键准备」")
        self.log("钉钉版需要先接管 token；本模式不会启动旧版 TBe+。")
        return True

    def _on_dry_run(self) -> None:
        if self.launcher.busy:
            self._toast("正在运行，请稍候", "warn")
            return
        if self._need_token():
            return
        self._start("试运行（只看不点）", lambda: self._run_job(True))

    def _on_run(self) -> None:
        """兼容旧调用（CLI/测试）；正式入口走一键 `_on_one_click`。"""
        self._on_one_click()

    # ==================================================================
    # 一键开始：准备 → 认证 → 运行，串成一个流程
    # ==================================================================
    def _snapshot_config(self) -> Config:
        """拍一份运行期配置快照；运行中 UI 改设置不会污染这一轮。"""
        self._apply_settings()
        since = self.since_var.get().strip()
        until = "" if self.until_now_var.get() else self.until_var.get().strip()
        snap = Config(**dict(self.cfg.__dict__))
        snap.filter_since = since
        snap.filter_until = until
        snap.debug_port = self._client_port or self.cfg.debug_port
        return snap

    # ------------------------------------------------------------------
    # 刷新 Token：自动打开钉钉版新闻资讯并捕捉登录信息
    # ------------------------------------------------------------------
    def _on_refresh_token(self) -> None:
        if self.running or self.launcher.busy:
            self._toast("任务进行中，请先等待或停止再刷新 Token", "warn")
            return
        self.btn_refresh_token.set_loading(True)
        self.btn_refresh_token.set_enabled(False)
        self.pill.set("抓取中", "run")
        self.stage_var.set("正在自动打开新闻资讯并抓取 Token…")
        self.log("")
        self.log("===== 刷新 Token =====")
        self.log("正在还原钉钉版客户端并自动打开「新闻资讯」…")

        def work() -> None:
            try:
                token = dingtalk.refresh_token(
                    APP_DIR / "state.json",
                    [self.cfg.dingtalk_exe] if self.cfg.dingtalk_exe else [],
                    log=self.log,
                    status=lambda t: self.ui_queue.put(("dt_status", t)),
                    stop_event=self.stop_flag,
                    on_stuck=lambda msg: self.ui_queue.put(("vpn_hint", msg)),
                )
            except Exception as exc:  # noqa: BLE001
                self.log(f"[出错] {exc}")
                token = ""
            self.ui_queue.put(("token_refreshed", token))

        threading.Thread(target=work, daemon=True).start()

    def _on_token_refreshed(self, token: str) -> None:
        self.btn_refresh_token.set_loading(False)
        self.btn_refresh_token.set_enabled(True)
        if token:
            self._dt_token = token
            masked = OB.mask_token(token)
            self.pill.set("已就绪", "ok")
            self.stage_var.set("Token 已刷新")
            self.current_var.set(f"Token 已刷新（{masked}），可以开始任务。")
            self._toast(f"Token 已刷新：{masked}", "ok")
            self.log(f"Token 已刷新并保存：{masked}")
            self._refresh_status()
            self._refresh_connect()
        else:
            self.pill.set("未获取", "warn")
            self.stage_var.set("没抓到 Token")
            self.current_var.set(
                "没抓到有效 Token。请确认钉钉版 e+ 已登录后重试。")
            self._toast("没抓到有效 Token，请确认客户端已登录", "warn")
            self.log("没抓到有效 Token。请确认钉钉版 e+ 已登录、新闻资讯能正常打开。")

    def _on_vpn_hint(self, message: str) -> None:
        """新闻资讯加载超时/卡住：弹窗推荐用 aTrust 连公司内网后重试。"""
        self.log("提示：" + message)
        self.pill.set("需要内网", "warn")
        self.stage_var.set("连不上新闻站")
        # 避免重复弹窗：同一轮只弹一次
        if getattr(self, "_vpn_hint_shown", False):
            return
        self._vpn_hint_shown = True
        try:
            retry = messagebox.askretrycancel(
                "建议连接公司内网后重试",
                message + "\n\n连好内网后点「重试」，程序会重新打开新闻资讯并抓取登录信息。",
                parent=self.root,
            )
        except Exception:  # noqa: BLE001
            retry = False
        self._vpn_hint_shown = False
        if retry:
            self.log("用户选择在网络就绪后重试。")
            if self.mode == "dingtalk":
                self._on_refresh_token()

    def _on_one_click(self) -> None:
        """主入口：一个按钮完成准备、认证与执行。"""
        if self.running or self.launcher.busy:
            self._toast("任务已经在进行中，请先等待或停止", "warn")
            return
        if not self.mode:
            self._toast("请先选择工作版本", "warn")
            return

        # 一次确认，把「可能重启客户端」与「开始点赞」合并说清楚，
        # 不再连续弹多个重复对话框。
        if self.mode == "old":
            ready = bool(self._client_port)
            msg = (
                "将自动完成准备、登录检查并开始点赞。\n\n"
                + ("" if ready else "如果客户端还没接管，会先关闭它再带调试端口重启；"
                   "登录状态保留，但正在进行的对话窗口会被中断。\n\n")
                + "确定开始吗？"
            )
        else:
            ready = bool(self._dt_token or newsapi.remembered_token(
                APP_DIR / "state.json"))
            msg = (
                "将自动完成登录检查并开始点赞。\n\n"
                + ("" if ready else "如果还没登录，会启动钉钉版 e+ 并提示你打开"
                   "「e+ → 新闻资讯」；打开后程序会自动继续，不用再点开始。\n\n")
                + "确定开始吗？"
            )
        if not messagebox.askyesno("一键开始任务", msg, parent=self.root):
            return

        snap = self._snapshot_config()
        req = OB.LaunchRequest(mode=self.mode, dry_run=False, snapshot=snap)
        if not self.launcher.begin(req):
            self._toast("重复点击已忽略", "warn")
            return
        self.stop_flag.clear()
        self._auto_launch_armed = True
        self._enter_running_ui("一键开始", "正在检查…")
        self.log("")
        self.log("===== 一键开始任务 =====")

        def worker() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(self._one_click_job(req))
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)
                self.log(f"[出错] {exc}")
            finally:
                try:
                    loop.close()
                except Exception:
                    pass
                self.ui_queue.put(("finish", None))

        self.worker = threading.Thread(target=worker, daemon=True)
        self.worker.start()

    def _enter_running_ui(self, title: str, stage: str) -> None:
        self.btn_stop.set_text("停止", "\uE71A")
        self._busy(True)
        self._reset_progress()
        self.running = True
        self.finished_ok = False
        self._last_error = ""
        self._auth_warned = False      # 每轮重新允许一次"登录失效"提示
        self.started_at = time.monotonic()
        self.current_time.set(time.strftime("%H:%M:%S"))
        self.pill.set("连接中", "run")
        self.stage_var.set(stage)
        self.result_var.set("")
        self.result_row.pack_forget()
        self.log(f"===== {title} =====")

    async def _prepare_for_mode(self, req: OB.LaunchRequest) -> bool:
        """按版本做一键准备。复用现有 client/dingtalk 能力，不改业务逻辑。"""
        if req.mode == "old":
            self.launcher.to(OB.PREPARING, "正在准备老版本 TBe+")
            self.ui_queue.put(("stage", "正在准备客户端"))
            found = client_mod.resolve_debug_port(self.cfg.debug_port, self.log)
            if found:
                self.cfg.debug_port = found
                self._client_port = found
                self.log(f"客户端已处于可接管状态（端口 {found}），不重复重启。")
                return True
            exe = client_mod.resolve_client_exe(
                self.cfg.client_exe_candidates, self.log)
            if exe is None:
                chosen = self._ask_client_exe()
                if not chosen:
                    self.log("没有选择客户端，已取消。")
                    self.launcher.fail(OB.PREPARE_CANCELLED, "已取消：未选择客户端")
                    return False
                exe = Path(chosen)
                if client_mod.save_client_exe(exe, self.cfg.client_exe_candidates):
                    self.log(f"已记住客户端路径：{exe}")
                self.cfg.client_exe_candidates = [str(exe)] + list(
                    self.cfg.client_exe_candidates)
            used = client_mod.restart_client(
                exe, self.cfg.debug_port, self.cfg.restart_wait_seconds, self.log)
            if not used:
                self.launcher.fail(OB.CONNECTION_FAILED, "客户端接管失败，请查看日志")
                return False
            self.cfg.debug_port = used
            self._client_port = used
            if used != self.cfg.debug_port:
                client_mod.save_debug_port(used)
            self.log(f"准备完成（调试端口 {used}）。")
            return True

        # 钉钉版：缓存 token → 有效直接用；否则启动客户端并后台等 token
        self.launcher.to(OB.PREPARING, "正在准备钉钉版 e+")
        self.ui_queue.put(("stage", "正在检查登录"))
        cached = self._dt_token or newsapi.remembered_token(APP_DIR / "state.json")
        if cached and dingtalk.token_valid(cached):
            self._dt_token = cached
            self.log("沿用已保存的登录信息，不需要打开客户端。")
            return True

        # auto_prepare 内部会启动客户端并自动点击「新闻资讯」，这里不重复启动
        token = dingtalk.auto_prepare(
            APP_DIR / "state.json",
            [self.cfg.dingtalk_exe] if self.cfg.dingtalk_exe else [],
            log=self.log,
            status=lambda text: self.ui_queue.put(("dt_status", text)),
            stop_event=self.stop_flag,
            on_stuck=lambda msg: self.ui_queue.put(("vpn_hint", msg)),
        )
        if token:
            self._dt_token = token
            return True
        # 自动打开后仍没读到 token：记住请求，后台继续等，不阻塞界面。
        hint = "正在等待钉钉版完成登录（已自动打开新闻资讯），完成后自动继续…"
        self.launcher.need_auth(hint)
        self.ui_queue.put(("need_auth", hint))
        if not self._dt_watch_active:
            self._start_dt_watch()
        return False

    async def _one_click_job(self, req: OB.LaunchRequest) -> None:
        self.launcher.to(OB.CHECKING, "正在识别工作方式…")
        ready = await self._prepare_for_mode(req)
        if not ready:
            # 两种情况：已 fail（取消/连接失败），或在等人工登录
            if self.launcher.state in (OB.PREPARE_CANCELLED, OB.CONNECTION_FAILED):
                self._last_error = self.launcher.detail
            return

        self.launcher.to(OB.AUTHENTICATING, "正在检查登录状态")
        self.ui_queue.put(("stage", "正在检查登录"))
        snap = req.snapshot or self.cfg
        probe = LikeEngine(snap, dry_run=False, log=self.log)
        try:
            http_ready = await probe.ensure_http()
        except Exception as exc:  # noqa: BLE001 - 登录不可用时给出清晰状态
            msg = str(exc) or "登录信息不可用"
            self.log(f"  登录检查未通过：{msg}")
            # 若是网络不通导致的（没连公司内网），弹窗建议用 aTrust 连内网重试
            if not await asyncio.to_thread(dingtalk.network_reachable):
                self.log("  新闻站连不上：多半是没有连接公司内网。")
                self.ui_queue.put(("vpn_hint", dingtalk.vpn_hint()))
            self.launcher.fail(OB.TOKEN_INVALID, msg)
            self._last_error = msg
            return
        if not http_ready and req.mode == "old":
            port = self._client_port or client_mod.resolve_debug_port(snap.debug_port)
            if not port:
                self.launcher.fail(OB.TOKEN_INVALID, self.launcher.detail or
                                   "登录检查没通过，请查看日志")
                self._last_error = self.launcher.detail
                return
            snap.debug_port = port

        self.launcher.to(OB.READY, "已就绪，开始执行")
        self.launcher.to(OB.RUNNING, "正在处理新闻")
        self.ui_queue.put(("stage", "正在获取新闻"))
        self.running = True
        engine = LikeEngine(snap, dry_run=False, log=self.log,
                            stop_flag=self.stop_flag.is_set)
        results = await engine.run(limit=self.limit_stepper.get())
        summary = summarize(results)
        self.log("")
        self.log(summary)
        self._result_summary = summary
        self.ui_queue.put(("result", summary))
        if self.stop_flag.is_set():
            self.launcher.cancel()
        else:
            self.launcher.finish("已完成")

    def _apply_settings(self) -> None:
        mode = self.mode
        if mode == "old":
            self.cfg.portal_cards = [n for n in self._portal_master
                                     if self.board_chips.get(n)
                                     and self.board_chips[n].get()]
            if self.board_chips.get(self.cfg.session_channel):
                self.cfg.skip_session_by_default = not self.board_chips[
                    self.cfg.session_channel].get()
            self.cfg.dingtalk_news = False
        else:
            self.cfg.portal_cards = []
            self.cfg.skip_session_by_default = True
            name = self.cfg.dingtalk_news_name
            self.cfg.dingtalk_news = bool(
                self.board_chips[name].get()) if name in self.board_chips else True
        self.cfg.api_read_state = not self.fast_switch.get()
        self.cfg.api_verify = self.verify_switch.get()
        self.cfg.restart_every_n_articles = self.restart_stepper.get()

    async def _run_job(self, dry_run: bool) -> None:
        self._apply_settings()

        probe = LikeEngine(self.cfg, dry_run=True, log=self.log)
        http_ready = await probe.ensure_http()
        if not http_ready:
            port = self._client_port
            if port is None and self._status_busy:
                self.log("  等客户端检测结果…")
                self._status_event.wait(timeout=40)
                port = self._client_port
            if port is None:
                # 有缓存 token 却连不上，只有一个原因：服务端判它过期了。
                # 以前这里只写日志然后 return，_finish 会显示"已完成"，
                # 用户看到的就是"什么都没做"——必须明确失败。
                if newsapi.remembered_token(APP_DIR / "state.json"):
                    self._last_error = (
                        "新闻站 token 已过期（服务端返回登录超时）。"
                        "请到「账号与连接」重新登录客户端，或手动粘贴新的 tbea_art_token。")
                else:
                    self._last_error = (
                        "没有可用的新闻站 token，也没有接管客户端。"
                        "请先接管客户端，或在「账号与连接」手动填写 token。")
                self.log(
                    "既没有可用的新闻站 token，也没接管客户端。\n"
                    "  想免客户端运行：双击 命令行.bat 执行 "
                    "python cli.py --token <tbea_art_token>\n"
                    "  或者先点「准备并接管客户端」。")
                return
            self.cfg.debug_port = port

        since = self.since_var.get().strip()
        until = "" if self.until_now_var.get() else self.until_var.get().strip()
        for label, value in (("开始日期", since), ("结束日期", until)):
            if value and parse_user_date(value) is None:
                self.log(f"{label}格式不对：{value!r}，请用 YYYY-MM-DD。")
                self.root.after(0, lambda lab=label, val=value: messagebox.showwarning(
                    "日期格式不对",
                    f"{lab}：{val}\n请用 YYYY-MM-DD 格式，例如 2026-09-01。",
                    parent=self.root))
                return
        self.cfg.filter_since = since
        self.cfg.filter_until = until
        self.log(f"时间段：{since or '不限'} ~ {until or '今天'}"
                 if (since or until) else "时间段：不限（全部文章）")

        engine = LikeEngine(self.cfg, dry_run=dry_run, log=self.log,
                            stop_flag=self.stop_flag.is_set)
        results = await engine.run(limit=self.limit_stepper.get())
        self.log("")
        self.log(summarize(results))
        if not dry_run and not self.cfg.api_read_state:
            self.log("提示：本次是「快速模式」（不查历史状态），只报了"
                     "「已确认点赞」多少篇，分不清其中多少本来就赞过。")

    def _on_stop(self) -> None:
        if not self.running and not self.launcher.busy:
            return
        self.stop_flag.set()
        self.launcher.to(OB.STOPPING, "正在停止")
        self._auto_launch_armed = False
        self.pill.set("正在停止", "warn")
        self.stage_var.set("正在停止")
        self.log("已请求停止，正在结束当前操作…")

    # ==================================================================
    def _on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(
                    "还在运行", "任务还没结束，现在关闭会中断当前文章。\n\n确定退出吗？",
                    parent=self.root):
                return
            self.stop_flag.set()
        self.root.destroy()


def _enable_dpi_awareness() -> None:
    """开启 Per-Monitor V2 DPI 感知。

    原来是 SetProcessDpiAwareness(1)（System DPI Aware）：把窗口拖到不同缩放的
    显示器上时，Windows 会把整窗位图拉伸，字和边框立刻发虚。PMv2 让窗口按目标
    显示器的 DPI 重新布局，不经过位图缩放。

    逐级回退：PMv2 → Per-Monitor → System，任何一步失败都不影响启动。
    """
    try:
        import ctypes

        user32 = ctypes.windll.user32
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass


def run_ui(config: Config | None = None) -> None:
    from .app_icon import set_app_user_model_id, set_window_icon

    _enable_dpi_awareness()
    set_app_user_model_id()   # 必须在 Tk() 之前，否则任务栏显示 python 图标
    root = Tk()
    set_window_icon(root)
    App(root, config or load_config())
    root.mainloop()
