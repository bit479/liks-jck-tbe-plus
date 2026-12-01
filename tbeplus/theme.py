"""设计令牌：颜色、字体、间距、圆角、字号档位。

UI 2.0（Linear / Raycast / Vercel 启发）：
- 用相邻灰阶 + 低对比边框分层，不用大面积彩色和发光；
- 强调色低饱和紫，只给主操作、当前选中、焦点与进行中状态；
- 字号按「页标题 > 模块标题 > 正文 > 辅助」分档，禁止临时定字号；
- 所有颜色只在本文件定义，组件与页面不得写死色值。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 配色
C = {
    # 底色（由深到浅）
    "bg": "#0B0E14",             # 应用主背景
    "surface": "#151B27",        # 卡片 / 主面板
    "surface_alt": "#111620",    # 次级面（表头、摘要、日志区）
    "surface_hi": "#202A3A",     # 输入框 / 次级按钮 / 弱填充
    "surface_hover": "#1B2432",  # 悬停
    "card_hover": "#1A2230",     # 卡片悬停底
    "overlay": "#00000000",

    # 线条（低对比）
    "stroke": "#293346",
    "stroke_hi": "#354056",

    # 文字
    "text": "#E8EDF5",
    "text2": "#8D9AAF",
    "text3": "#6B7689",
    "text4": "#4E5766",          # 极弱：占位、禁用

    # 主强调色（低饱和紫）
    "accent": "#9275FF",
    "accent_hi": "#A995FF",
    "accent_soft": "#221E3F",
    "accent_line": "#3E3670",

    # 语义色
    "ok": "#27C99B",
    "ok_soft": "#0F2A21",
    "ok_line": "#1F4A3A",
    "warn": "#F2B866",
    "warn_soft": "#2A2112",
    "warn_line": "#4A3A1E",
    "err": "#EF7783",
    "err_soft": "#2A161B",
    "err_line": "#4E2A32",

    # 左侧导航
    "nav": "#111620",
    "nav_active": "#1A2230",
    "nav_hover": "#161C28",
    "nav_text": "#E8EDF5",
    "nav_muted": "#8D9AAF",
    "nav_line": "#212A3A",
    "nav_accent": "#9275FF",
    "nav_sel": "#232042",          # 选中：柔和紫低饱和底
    "nav_sel_hover": "#2A2652",

    # 深色底上的文字 / 强调底上的文字
    "on_dark": "#FFFFFF",
    "on_accent": "#0D0B14",
    "nav_group": "#5B6474",
    "nav_icon": "#6B7689",

    # 中性色阶
    "slate": "#B4BCCC",
    "ink": "#05060A",

    # 语义色亮一档（深底上的胶囊文字）
    "ok_deep": "#7BE7C6",
    "warn_deep": "#F2CF9A",
    "err_deep": "#F6A7B0",

    # 日志控制台
    "term": "#0F141E",
    "log_text": "#C2C9D6",
    "like": "#9275FF",
    "like_hi": "#A995FF",
    "like_soft": "#221E3F",
}

# ---------------------------------------------------------------- 字体
UI = "Microsoft YaHei UI"
MONO = "Consolas"
ICON = "Segoe MDL2 Assets"

# 字号档位（磅，随系统 DPI 缩放）
FS_PAGE = 17        # 页面主标题
FS_SECTION = 10     # 模块标题
FS_BODY = 9         # 正文
FS_META = 8         # 辅助说明 / 表格内容
FS_MICRO = 7        # 极小标注


# Tk 的 scaling（每磅多少像素），由 init() 在窗口创建后写入。
# 字体统一换算成“整数设备像素”（负数 size），避免 10pt 在 125% 下
# 被算成 16.67px 这种小数、进而触发亚像素渲染导致发虚。
_SCALING = 1.333


def init(root) -> None:
    """记录当前窗口的 DPI 缩放；所有字号据此换算成整数像素。"""
    global _SCALING
    try:
        _SCALING = float(root.tk.call("tk", "scaling"))
    except Exception:  # noqa: BLE001
        _SCALING = 1.333


def px(size_pt: float) -> int:
    """磅 → 整数设备像素（最小 9px，避免中文糊成一团）。"""
    return max(9, int(round(size_pt * _SCALING)))


def f(size: int, bold: bool = False, family: str = UI) -> tuple:
    """tkinter 字体元组；size 仍是“磅”，内部转成整数像素。"""
    weight = "bold" if bold else "normal"
    return (family, -px(size), weight)


def mono(size: int, bold: bool = False) -> tuple:
    """等宽字体（日志、数字），同样走整数像素。"""
    return (MONO, -px(size), "bold" if bold else "normal")


def icon(size: int = 10, bold: bool = False) -> tuple:
    """Segoe MDL2 字体图标：同样走整数设备像素。

    正数 size 会被 Tk 当磅处理，125% 下 7pt → 11.67px 这类小数尺寸，
    图标边缘会落在半像素上发虚；这里统一取 -px(size)。
    """
    return (ICON, -px(size), "bold") if bold else (ICON, -px(size))


# ---------------------------------------------------------------- 间距 / 圆角
GAP_XS = 4
GAP_S = 8
GAP_M = 12
GAP = 16
GAP_L = 24
GAP_XL = 32

RADIUS_WINDOW = 12
RADIUS_DIALOG = 12   # 弹窗
RADIUS_CARD = 10     # 主面板 / 卡片 / 执行面板 / 日志面板
RADIUS_SMALL = 8     # 侧栏状态卡这类小面板
RADIUS_CTRL = 7      # 按钮 / 输入框
RADIUS_BADGE = 5     # 状态标签
RADIUS_CHIP = 999    # 胶囊

SIDEBAR_W = 200
SIDEBAR_W_COLLAPSED = 64
NAV_W = 172
HEADER_H = 78
TITLEBAR_H = 48
