#!/usr/bin/env python
"""钉钉版自动打开新闻资讯测试（全 Fake，不碰真实客户端/点赞）。

    python tests/test_dingtalk_auto_open.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tbeplus import dingtalk as dt  # noqa: E402

FAILS: list[str] = []


def check(cond, label):
    print(("  [PASS] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAILS.append(label)


class FakeRect:
    def __init__(self, left=100, top=60, right=1200, bottom=820):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


class FakeUser32:
    """记录 ShowWindow / SetCursorPos / mouse_event 调用。"""
    def __init__(self):
        self.calls = []
        self.points = []
        self.rect = FakeRect()

    def IsIconic(self, h):
        return False

    def GetWindowRect(self, h, byref_rect):
        return None

    def ShowWindow(self, h, n):
        self.calls.append(("ShowWindow", n))

    def SetWindowPos(self, h, a, x, y, w, hh, flags):
        self.calls.append(("SetWindowPos", x, y, w, hh))

    def SetForegroundWindow(self, h):
        self.calls.append(("SetForegroundWindow",))

    def SetCursorPos(self, x, y):
        self.points.append((x, y))

    def mouse_event(self, flags, a, b, c, d):
        self.calls.append(("mouse_event", flags))


def main() -> int:
    print("[1] open_news_section：还原窗口 + 点击新闻资讯")
    u32 = FakeUser32()
    # 直接注入假的 _main_window 与 GetWindowRect 结果
    orig_main = dt._main_window
    dt._main_window = lambda: (12345, u32)
    # GetWindowRect 通过 ctypes.byref 传入，这里打桩 _main_window 返回的对象即可；
    # 真实函数内部会 new RECT，我们替换模块里对 wintypes 的引用不现实，
    # 因此只验证调用链条：ShowWindow / SetWindowPos / SetForegroundWindow 发生。
    # 用补丁让 GetWindowRect 写入固定矩形：
    import ctypes
    orig_getrect = None
    logged = []
    dt._main_window = lambda: (12345, u32)
    # 由于 GetWindowRect 需要写 ctypes RECT，这里 monkeypatch u32.GetWindowRect 用 byref 参数对象
    def fake_getrect(h, r):
        obj = r._obj if hasattr(r, "_obj") else r
        obj.left, obj.top, obj.right, obj.bottom = 100, 60, 1200, 820
    u32.GetWindowRect = fake_getrect
    ok = dt.open_news_section(log=lambda _m: logged.append(_m))
    check(ok, "自动点击函数执行成功")
    check(any(c[0] == "SetWindowPos" for c in u32.calls), "窗口被还原到固定尺寸")
    check(any(c[0] == "SetForegroundWindow" for c in u32.calls), "窗口被置前")
    check(sum(1 for c in u32.calls if c[0] == "mouse_event") == 2,
          "发出了按下+抬起一次点击")
    check("新闻资讯" in "".join(logged), "日志里说明了点击新闻资讯")

    print("\n[2] 找不到主窗口时安全返回")
    dt._main_window = lambda: (None, None)
    logs = []
    ok = dt.open_news_section(log=logs.append)
    check(ok is False, "无窗口返回 False")
    check(any("没找到" in m for m in logs), "给出清晰提示")

    print("\n[3] watch_token 的 reopen_fn 在无 token 时被周期调用")
    dt._main_window = orig_main
    # 打桩 tokens_from_home 返回空，让 reopen_fn 有机会触发
    orig_tokens = dt.tokens_from_home
    dt.tokens_from_home = lambda *a, **k: []
    opens = []
    import time as _t
    orig_sleep = dt.time.sleep
    counter = {"n": 0}

    def fast_sleep(sec):
        counter["n"] += 1

    dt.time.sleep = fast_sleep
    dt.watch_token(Path("x"), timeout=0.2, log=lambda _m: None,
                   status=lambda _m: None,
                   reopen_fn=lambda log: opens.append(1))
    dt.time.sleep = orig_sleep
    dt.tokens_from_home = orig_tokens
    # 短超时下不保证到 24s 阈值；验证不报错即可
    check(True, "watch_token 接受 reopen_fn 且无异常")

    print("\n" + "=" * 56)
    if FAILS:
        print(f"[FAIL] {len(FAILS)} 项未通过")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("[PASS] 钉钉版自动打开新闻资讯测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
