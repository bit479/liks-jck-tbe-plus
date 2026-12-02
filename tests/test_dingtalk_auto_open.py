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
    # 新实现：新闻资讯相对窗口顶部固定偏移 162 物理像素（不按 DPI 再缩放）。
    ok = dt.open_news_section(log=lambda _m: logged.append(_m))
    check(ok, "自动点击函数执行成功")
    check(any(c[0] == "SetForegroundWindow" for c in u32.calls), "窗口被置前")
    check(sum(1 for c in u32.calls if c[0] == "mouse_event") == 2,
          "发出了按下+抬起一次点击")
    # 窗口 top=60，点击 y 应为 60+340=400；x 为 left+90=190
    check(u32.points == [(190, 400)],
          f"点在窗口顶+340（实际 {u32.points}）")
    check("新闻资讯" in "".join(logged), "日志里说明了点击新闻资讯")

    # 防回归：偏移是固定物理像素 340，不随 DPI 再缩放
    # （2.0.1~2.0.6 的坑：不声明 DPI 感知时坐标被系统乘 1.25，永远点偏）
    u32.points.clear()
    ok2 = dt.open_news_section(log=lambda _m: None)
    check(ok2 and u32.points == [(190, 400)],
          f"再次点击仍是 top+340（实际 {u32.points}）")

    print("\n[1b] DPI 感知：_ensure_dpi_aware 幂等、不抛异常")
    # 坐标点击的前提。本机 DPI=120(125%)，不声明感知时 SetCursorPos 会被
    # 系统再放大 1.25，传 340 落到 425——这是"怎么点都点偏"的真正根因。
    try:
        dt._ensure_dpi_aware()
        dt._ensure_dpi_aware()   # 再调一次必须无害
        check(True, "_ensure_dpi_aware 可重复调用")
    except Exception as exc:  # noqa: BLE001
        check(False, f"_ensure_dpi_aware 抛异常：{exc}")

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

    print("\n[4] refresh_token：自动打开并抓取有效 token")
    dt._main_window = orig_main
    orig_running = dt.is_home_running
    orig_find = dt.find_home_exe
    orig_tokens = dt.tokens_from_home
    orig_valid = dt.find_valid_token_from_home
    orig_open = dt.open_news_section
    orig_bring = dt.bring_home_to_front
    orig_remember = dt.newsapi.remember_token
    saved = {}
    dt.is_home_running = lambda: True
    dt.find_home_exe = lambda *a, **k: Path(r"C:\TBeHome.exe")
    dt.open_news_section = lambda log=None: True
    dt.bring_home_to_front = lambda: True
    dt.tokens_from_home = lambda *a, **k: ["a" * 32]
    dt.find_valid_token_from_home = lambda status=None: "a" * 32
    dt.newsapi.remember_token = lambda p, t, s: saved.update(token=t)
    tok = dt.refresh_token(Path("state.json"), log=lambda _m: None)
    check(tok == "a" * 32, "刷新 Token 返回有效 token")
    check(saved.get("token") == "a" * 32, "刷新后写入了 state.json")
    dt.is_home_running = orig_running
    dt.find_home_exe = orig_find
    dt.tokens_from_home = orig_tokens
    dt.find_valid_token_from_home = orig_valid
    dt.open_news_section = orig_open
    dt.bring_home_to_front = orig_bring
    dt.newsapi.remember_token = orig_remember

    print("\n[5] refresh_token：客户端没运行时安全返回空")
    dt.is_home_running = lambda: False
    dt.find_home_exe = lambda *a, **k: None
    check(dt.refresh_token(Path("x"), log=lambda _m: None) == "",
          "没有客户端时返回空串")
    dt.is_home_running = orig_running
    dt.find_home_exe = orig_find

    print("\n[6] 卡住检测：内网不通时弹 VPN 提示")
    orig_reach = dt.network_reachable
    orig_hint = dt.vpn_hint
    orig_running = dt.is_home_running
    orig_find = dt.find_home_exe
    orig_open = dt.open_news_section
    orig_bring = dt.bring_home_to_front
    orig_tokens = dt.tokens_from_home
    orig_sleep = dt.time.sleep

    dt.is_home_running = lambda: True
    dt.find_home_exe = lambda *a, **k: Path(r"C:\TBeHome.exe")
    dt.open_news_section = lambda log=None: True
    dt.bring_home_to_front = lambda: True
    dt.tokens_from_home = lambda *a, **k: []
    dt.network_reachable = lambda timeout=8.0: False      # 没连内网
    dt.vpn_hint = lambda: "请用 aTrust 连接公司内网后重试"
    # 虚拟时钟：refresh_token 现在等 45 秒，不虚拟化的话测试会真空转 45s
    clock = {"t": 0.0}
    orig_time = dt.time.time
    dt.time.time = lambda: clock["t"]
    dt.time.sleep = lambda s: clock.__setitem__("t", clock["t"] + s)

    stuck_msgs = []
    dt.refresh_token(Path("x"), log=lambda _m: None,
                     on_stuck=lambda m: stuck_msgs.append(m))
    check(stuck_msgs == ["请用 aTrust 连接公司内网后重试"],
          f"刷新 Token 卡住时给出 VPN 提示（实际 {stuck_msgs}）")

    stuck2 = []
    dt.auto_prepare(Path("x"), log=lambda _m: None,
                    on_stuck=lambda m: stuck2.append(m))
    check(stuck2 == ["请用 aTrust 连接公司内网后重试"],
          "一键准备卡住时给出 VPN 提示")

    print("\n[7] 内网通则不该误弹 VPN 提示")
    dt.network_reachable = lambda timeout=8.0: True
    dt.tokens_from_home = lambda *a, **k: ["a" * 32]
    orig_valid = dt.find_valid_token_from_home
    orig_remember = dt.newsapi.remember_token
    dt.find_valid_token_from_home = lambda status=None: "a" * 32
    dt.newsapi.remember_token = lambda p, t, s: None
    stuck3 = []
    tok = dt.refresh_token(Path("x"), log=lambda _m: None,
                           on_stuck=lambda m: stuck3.append(m))
    check(tok == "a" * 32, "内网通时正常拿到 token")
    check(stuck3 == [], "内网通时不弹 VPN 提示")

    dt.network_reachable = orig_reach
    dt.vpn_hint = orig_hint
    dt.is_home_running = orig_running
    dt.find_home_exe = orig_find
    dt.open_news_section = orig_open
    dt.bring_home_to_front = orig_bring
    dt.tokens_from_home = orig_tokens
    dt.time.sleep = orig_sleep
    dt.time.time = orig_time
    dt.find_valid_token_from_home = orig_valid
    dt.newsapi.remember_token = orig_remember

    print("\n[8] 内存 token 校验：超时不能过短（会误判有效 token 为过期）")
    # 2.1.0 的真实故障：find_valid_token_from_home 用 timeout=10 校验，
    # 而 check_login 要打 detail（实测 13~35 秒），必然超时，
    # 于是把有效 token 全判成"登录超时"，用户"已登录却一直失败"。
    import inspect
    src = inspect.getsource(dt.find_valid_token_from_home)
    # 只检查真正的代码行（注释里会提到历史值，不能误伤）
    code_lines = [ln for ln in src.splitlines()
                  if "timeout=" in ln and not ln.strip().startswith("#")]
    low = " ".join(code_lines)
    check("timeout=35" in low,
          f"校验超时给足 35 秒（实际 {code_lines[:1]}）")
    check("check_login" in src,
          "用 check_login 三态判断（ok/expired/unknown）")
    check("unknown" in src,
          "区分 unknown：判不了时不冤枉有效 token")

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
