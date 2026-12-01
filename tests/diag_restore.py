#!/usr/bin/env python
"""最小化/恢复性能诊断：真实屏幕采样 + UI 重绘时序（纯标准库）。

用法：
    python tests/diag_restore.py [rounds] [out_dir]

输出：
  - 每轮恢复后各采样帧与「稳定态」的像素吻合度（整体 + 分区域）
  - 恢复后 500ms 内触发的布局/重绘事件时间线
  - out_dir 下保存 baseline / restore_000ms / restore_100ms / restore_500ms 截图
"""
from __future__ import annotations

import ctypes
import struct
import sys
import threading
import time
import zlib
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OFFSETS_MS = (0, 16, 33, 60, 100, 160, 250, 400, 600)
SAMPLE_STEP = 8  # 每 8px 采一个点，足够判定"是否画完"，且开销极小

RESTORE_T0 = 0.0
EVENTS: list[tuple[float, str]] = []
FRAMES: list[tuple[int, float, bytes]] = []
BASE_SAMPLE: bytes = b""
REGIONS: dict[str, tuple[int, int, int, int, bytes]] = {}
WIN_RECT: tuple[int, int, int, int] = (0, 0, 0, 0)
TARGET_HWND = 0


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


def _png(path: Path, w: int, h: int, rgb: bytes) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))
    rows = b"".join(b"\x00" + rgb[y * w * 3:(y + 1) * w * 3]
                    for y in range(h))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" +
        chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) +
        chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def grab(x: int, y: int, w: int, h: int) -> bytes:
    """抓目标窗口自身内容（PrintWindow，不受其它应用抢占前台影响）。

    默认用 PW_RENDERFULLCONTENT=2：让 DWM 把窗口当前合成结果交出来，
    不会强制应用重绘，因此能看到真实的"当前已呈现内容"。
    """
    u = ctypes.WinDLL("user32")
    g = ctypes.WinDLL("gdi32")
    hdc = u.GetWindowDC(TARGET_HWND)
    mem = g.CreateCompatibleDC(hdc)
    bmp = g.CreateCompatibleBitmap(hdc, w, h)
    g.SelectObject(mem, bmp)
    u.PrintWindow(TARGET_HWND, mem, 2)
    bi = BITMAPINFOHEADER()
    bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.biWidth, bi.biHeight = w, -h
    bi.biPlanes, bi.biBitCount, bi.biCompression = 1, 32, 0
    buf = ctypes.create_string_buffer(w * h * 4)
    g.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0)
    raw = buf.raw
    rgb = bytearray(w * h * 3)
    rgb[0::3] = raw[2::4]
    rgb[1::3] = raw[1::4]
    rgb[2::3] = raw[0::4]
    g.DeleteObject(bmp)
    g.DeleteDC(mem)
    u.ReleaseDC(TARGET_HWND, hdc)
    return bytes(rgb)


def sample_region(img: bytes, w: int, box: tuple[int, int, int, int]) -> bytes:
    x0, y0, rw, rh = box
    out = bytearray()
    for y in range(y0, min(y0 + rh, WIN_RECT[3]), SAMPLE_STEP):
        start = y * w * 3 + x0 * 3
        out += img[start:start + rw * 3:SAMPLE_STEP * 3]
    return bytes(out)


def match(a: bytes, b: bytes) -> float:
    n = len(a) // 3
    if not n or len(a) != len(b):
        return 0.0
    same = sum(1 for i in range(0, len(a), 3) if a[i:i + 3] == b[i:i + 3])
    return same / n


def install_probes(app) -> None:
    """记录恢复后布局/重绘事件的真实触发时刻。"""
    def wrap_instance(obj, name: str, label: str) -> None:
        orig = getattr(obj, name, None)
        if orig is None:
            return

        def w(*a, **k):
            if RESTORE_T0:
                EVENTS.append((time.perf_counter() - RESTORE_T0, label))
            return orig(*a, **k)
        setattr(obj, name, w)

    for name in ("_on_map", "_on_root_configure", "_place_grips",
                 "_debounce_compact", "_sync_compact", "_apply_compact",
                 "_layout_vertical", "_layout_cards", "_layout_actions",
                 "_show_page", "_refresh_summary"):
        wrap_instance(app, name, name)

    from tbeplus import widgets as W
    for cls in (W.Panel, W.StatCard, W.Steps, W.SegBar, W.Bar,
                W.NavItem, W.StatusPill, W.Btn, W.IconBtn):
        name = "_draw"
        if not hasattr(cls, name):
            continue
        orig = getattr(cls, name)

        def make(label, fn):
            def w(self, *a, **k):
                if RESTORE_T0:
                    EVENTS.append((time.perf_counter() - RESTORE_T0, label))
                return fn(self, *a, **k)
            return w
        setattr(cls, name, make(cls.__name__ + "._draw", orig))


def build_regions(app) -> None:
    global WIN_RECT
    u = ctypes.WinDLL("user32")
    u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    hwnd = int(app.root.frame(), 16)  # frame() 已是顶层窗口 HWND
    rect = wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(rect))
    WIN_RECT = (rect.left, rect.top, rect.right - rect.left,
                rect.bottom - rect.top)
    wx, wy, ww, wh = WIN_RECT
    sb = 200
    cards = getattr(app, "_cards", [])
    card_box = (wx + sb + 20, wy + 140, ww - sb - 40, 120)
    if cards:
        c0, cl = cards[0], cards[-1]
        card_box = (c0.winfo_rootx() - wx, c0.winfo_rooty() - wy,
                    cl.winfo_rootx() + cl.winfo_width() - c0.winfo_rootx(),
                    c0.winfo_height())
    REGIONS.clear()
    REGIONS.update({
        "标题栏": (0, 0, ww, 48),
        "侧栏": (0, 48, sb, wh - 48),
        "统计卡": card_box,
        "执行面板": (sb + 20, 260, ww - sb - 40, max(60, wh - 420)),
        "底边框": (0, wh - 5, ww, 5),
    })


def sampler() -> None:
    start = RESTORE_T0
    x, y, w, h = WIN_RECT
    for off in OFFSETS_MS:
        while time.perf_counter() - start < off / 1000.0:
            time.sleep(0.0005)
        img = grab(x, y, w, h)
        FRAMES.append((off, time.perf_counter() - start, img))


def analyze(round_no: int, out_dir: Path, save: bool) -> None:
    x, y, w, h = WIN_RECT
    rows = []
    for off, actual, img in FRAMES:
        sample = sample_region(img, w, (0, 0, w, h))
        overall = match(BASE_SAMPLE, sample)
        cells = []
        for name, box in REGIONS.items():
            cells.append(f"{name}={match(REGIONS[name][4], sample_region(img, w, box[:4])):.0%}")
        rows.append((off, actual, overall, " ".join(cells)))
        if save and off in (0, 100, 600):
            _png(out_dir / f"restore_{round_no:02d}_{off:03d}ms.png", w, h, img)

    print(f"\n--- 第 {round_no} 轮恢复（共 {len(FRAMES)} 帧）---")
    for off, actual, overall, cells in rows:
        print(f"  目标{off:3d}ms 实测{actual * 1000:6.1f}ms  吻合{overall:5.1%}  {cells}")
    first = next((r[1] for r in rows if r[2] >= 0.95), None)
    print(f"  整体≥95%首帧: {first * 1000 if first else float('nan'):.1f}ms")

    if save:
        print("  恢复后 500ms 内事件（前 30 条）：")
        for t, label in [e for e in EVENTS if e[0] <= 0.5][:30]:
            print(f"    {t * 1000:7.1f}ms  {label}")
        print(f"  共 {len(EVENTS)} 条事件（恢复后 1s 内）")


def main() -> int:
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    out_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "output" / "restore_diag"
    out_dir.mkdir(parents=True, exist_ok=True)

    from tkinter import Tk
    from tbeplus.config import load_config
    from tbeplus.ui import HOME, App, _enable_dpi_awareness
    from tbeplus.app_icon import set_app_user_model_id

    _enable_dpi_awareness()
    set_app_user_model_id()
    root = Tk()
    app = App(root, load_config())
    app._enter_mode("old")
    app._show_page(HOME, animate=False)
    print("app ready", flush=True)
    install_probes(app)
    print("probes installed", flush=True)
    root.update_idletasks()
    root.update()
    time.sleep(1.2)
    build_regions(app)
    print(f"regions built: {WIN_RECT}", flush=True)

    global BASE_SAMPLE, RESTORE_T0, TARGET_HWND
    x, y, w, h = WIN_RECT
    TARGET_HWND = int(root.frame(), 16)
    if __import__("os").environ.get("TBE_DIAG_COMPOSITED") == "1":
        u0 = ctypes.WinDLL("user32")
        st = u0.GetWindowLongW(TARGET_HWND, -20)
        u0.SetWindowLongW(TARGET_HWND, -20, st | 0x02000000)
        print("WS_EX_COMPOSITED enabled", flush=True)
    # 让测试窗口始终在顶层，避免其它应用遮挡屏幕采样区
    ctypes.WinDLL("user32").SetWindowPos(
        TARGET_HWND, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
    base_img = grab(x, y, w, h)
    print("baseline grabbed", flush=True)
    _png(out_dir / "baseline.png", w, h, base_img)
    BASE_SAMPLE = sample_region(base_img, w, (0, 0, w, h))
    for name, box in REGIONS.items():
        REGIONS[name] = (*box, sample_region(base_img, w, box))
    print(f"窗口 {w}x{h} @ ({x},{y})，区域: "
          + ", ".join(f"{k}{v[:4]}" for k, v in REGIONS.items()))

    hwnd = int(root.frame(), 16)
    u = ctypes.WinDLL("user32")
    state = {"i": 0, "thread": None}

    def round_start(i: int) -> None:
        if i >= rounds:
            print("\n诊断完成。")
            root.destroy()
            return
        state["i"] = i
        u.ShowWindow(hwnd, 6)  # SW_MINIMIZE
        root.after(450, lambda: round_restore(i))

    def round_restore(i: int) -> None:
        global RESTORE_T0
        EVENTS.clear()
        FRAMES.clear()
        RESTORE_T0 = time.perf_counter()
        t = threading.Thread(target=sampler, daemon=True)
        state["thread"] = t
        t.start()
        u.ShowWindow(hwnd, 9)  # SW_RESTORE
        # 模拟用户点击任务栏：恢复的同时把窗口置前，避免别的窗口盖住采样区
        u.SetForegroundWindow(hwnd)
        u.BringWindowToTop(hwnd)
        root.after(950, lambda: round_done(i))

    def round_done(i: int) -> None:
        state["thread"].join(timeout=2)
        RESTORE_T0 = 0.0
        analyze(i + 1, out_dir, save=(i == 0))
        root.after(300, lambda: round_start(i + 1))

    root.after(300, lambda: round_start(0))
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
