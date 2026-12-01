#!/usr/bin/env python
"""UI 清晰度 / 窗口恢复回归测试（无 pytest，直接运行）。

    python tests/test_ui_quality.py
"""
from __future__ import annotations

import ctypes
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tkinter import Tk  # noqa: E402

from tbeplus import motion, theme as T  # noqa: E402
from tbeplus.app_icon import set_app_user_model_id  # noqa: E402
from tbeplus.config import load_config  # noqa: E402
from tbeplus.ui import (CONFIG, CONNECT, HOME, LOG, PREFS, SETTINGS,  # noqa: E402
                        VERSION_PAGE, App, _enable_dpi_awareness)

FAILS: list[str] = []


def check(cond: bool, label: str) -> None:
    print(("  [PASS] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAILS.append(label)


def count_widgets(widget) -> int:
    n = 1
    try:
        for child in widget.winfo_children():
            n += count_widgets(child)
    except Exception:  # noqa: BLE001
        pass
    return n


def main() -> int:
    _enable_dpi_awareness()
    set_app_user_model_id()
    root = Tk()
    app = App(root, load_config())
    # 真实启动后用户会先选版本；测试直接进入老版本，主界面才是 shell
    app._enter_mode("old")
    root.update_idletasks()
    root.update()
    time.sleep(1.0)

    print("\n[1] 字体/图标全部为整数设备像素")
    for scale in (1.0, 1.25, 1.5, 2.0):
        T._SCALING = scale  # 100/125/150/200%
        specs = [T.f(7), T.f(9), T.f(11), T.f(13), T.f(19),
                 T.mono(10), T.icon(7), T.icon(8), T.icon(12), T.icon(16)]
        check(all(s[1] < 0 for s in specs), f"缩放 {scale:.0%} 下字体都用负数字节尺寸")
    T.init(root)

    print("\n[2] 七个页面可切换，组件不重建")
    # 首次进入配置/版本页会填充一次键值列表（一次性懒加载）；
    # 先走一遍热身，再验证后续切换不再创建/销毁任何控件。
    for key in (HOME, LOG, SETTINGS, CONFIG, CONNECT, VERSION_PAGE, PREFS):
        app._show_page(key, animate=False)
        root.update_idletasks()
    baseline = count_widgets(root)
    for key in (HOME, LOG, SETTINGS, CONFIG, CONNECT, VERSION_PAGE, PREFS, HOME):
        app._show_page(key, animate=False)
        root.update_idletasks()
    check(app.page == HOME, "切页后回到概览")
    check(count_widgets(root) == baseline, "切页前后控件数量一致（页面常驻复用）")
    check(app.pages[LOG].winfo_manager() == "", "隐藏页不参与几何布局（未 place）")

    print("\n[3] 功能入口完好")
    for name in ("btn_run", "btn_dry", "btn_stop", "btn_attach"):
        check(hasattr(app, name), f"{name} 存在")
    check(bool(getattr(app, "home_log", None)), "日志控件存在")
    check(len(getattr(app, "_cards", [])) == 4, "四张统计卡齐全")

    print("\n[4] 首屏无残留交错动画")
    # 运行期日志淡入等轻量反馈允许存在；这里只禁止"逐卡/逐块错峰出现"的 reveal。
    from tbeplus import widgets as W
    reveal_calls = [0]
    for cls in (W.StatCard, W.ModeCard):
        orig = cls.reveal

        def counted(self, delay=0, _fn=orig):
            reveal_calls[0] += 1
            return _fn(self, delay)

        cls.reveal = counted
    for key in (HOME, LOG, HOME):
        app._show_page(key, animate=False)
        root.update_idletasks()
    check(reveal_calls[0] == 0,
          f"页面切换没有触发逐块 reveal（实际 {reveal_calls[0]} 次）")

    print("\n[5] 连续 10 次最小化/恢复")
    hwnd = int(root.frame(), 16)
    u = ctypes.WinDLL("user32")
    layout_calls = [0]
    sync_calls = [0]
    orig_place = app._place_grips
    orig_apply = app._apply_compact

    def tracked_place():
        layout_calls[0] += 1
        return orig_place()

    def tracked_apply(compact):
        sync_calls[0] += 1
        return orig_apply(compact)

    app._place_grips = tracked_place
    app._apply_compact = tracked_apply
    # 先让进入模式/切页排定的 compact 任务跑完，再开始计数
    time.sleep(0.6)
    root.update()
    layout_calls[0] = 0
    sync_calls[0] = 0
    widgets_before = count_widgets(root)
    errors: list[str] = []
    for i in range(10):
        try:
            u.ShowWindow(hwnd, 6)
            root.update()
            time.sleep(0.12)
            u.ShowWindow(hwnd, 9)
            u.SetForegroundWindow(hwnd)
            root.update()
            time.sleep(0.12)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"round {i + 1}: {exc}")
    check(not errors, "10 次最小化/恢复无异常" + (str(errors[:2]) if errors else ""))
    check(count_widgets(root) == widgets_before, "连续恢复后控件数量未增长")
    check(sync_calls[0] == 0, f"恢复期间未触发全量卡片重排（实际 {sync_calls[0]} 次）")
    print(f"    布局校正调用 {layout_calls[0]} 次（修复前单次恢复约 194 次）")

    print("\n[6] 恢复结束后界面仍完整")
    root.update_idletasks()
    root.update()
    check(app.root.winfo_width() > 800, "窗口宽度正常")
    check(bool(app.shell.winfo_ismapped()), "主界面处于映射状态")

    print("\n[7] 日志洪水不再卡死主线程")
    rows_before = app.home_log._rows
    app.log("板块：新闻资讯")
    app.log("列表里共 300 篇")
    for i in range(1, 301):
        kind = ("新点赞", "原本已点赞", "点赞失败", "待点赞")[i % 4]
        app.log(f"[{i}/300] 09-30 {kind:<8} 测试标题 {i}")
    t0 = time.perf_counter()
    while not app.log_queue.empty():
        app._drain()
    cost = time.perf_counter() - t0
    check(app.home_log._rows - rows_before >= 302, "302 行全部写入事件列表")
    check(cost < 1.0, f"302 行批量写入耗时 {cost * 1000:.0f}ms（目标 < 1000ms）")
    root.update_idletasks()
    check(app.card_processed._value >= 300, "统计卡已更新到 300 篇")

    print("\n[8] 拖动缩放（轮廓模式）")
    class _E:
        x_root = 0
        y_root = 0

    ev = _E()
    ev.x_root, ev.y_root = 1000, 700
    app._resize_start(ev, "se")
    step_times = []
    for _ in range(15):
        ev.x_root += 12
        ev.y_root += 8
        t0 = time.perf_counter()
        app._resize_move(ev)
        root.update()
        step_times.append(time.perf_counter() - t0)
    median = sorted(step_times)[len(step_times) // 2]
    check(median < 0.08, f"拖动单步中位 {median * 1000:.0f}ms（目标 < 80ms）")
    check(bool(app._outline), "拖动过程中显示轮廓窗口")
    pending = app._pending_geo
    app._resize_end()
    root.update()
    check(app._outline is None, "松手后轮廓窗口已销毁")
    check(app.root.winfo_width() == (pending[2] if pending else -1),
          f"松手后窗口宽度应用为目标值（{app.root.winfo_width()}）")

    root.destroy()
    print("\n" + "=" * 56)
    if FAILS:
        print(f"[FAIL] {len(FAILS)} 项未通过：")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("[PASS] UI 质量与恢复性能回归全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
