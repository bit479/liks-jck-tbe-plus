#!/usr/bin/env python
"""版本自动识别 + 一键启动状态机测试（无 pytest，直接运行）。

全部使用 Fake / Mock：不起 Tk、不读真实客户端、不发任何点赞请求。

    python tests/test_onboarding.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tbeplus import onboarding as ob  # noqa: E402
from tbeplus.config import Config  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, label: str) -> None:
    print(("  [PASS] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAILS.append(label)


def fake_probes(**overrides) -> ob._Probes:
    """默认：什么都没有。测试用例只覆盖需要的信号。"""
    values = dict(
        remembered=lambda: "",
        old_exe=lambda: "",
        old_port=lambda: 0,
        old_running=lambda: False,
        home_exe=lambda: "",
        home_running=lambda: False,
        token=lambda: "",
        token_valid=lambda _t: False,
    )
    values.update(overrides)
    return ob._Probes(**values)


def detect(**overrides) -> ob.Detection:
    return ob.detect(Config(), probes=fake_probes(**overrides))


def main() -> int:
    print("[1] 首次启动：只有一个版本")
    d = detect(old_exe=lambda: r"C:\tbea\2305\TBe.exe")
    check(d.mode == "old" and not d.need_choice, "只有老版本 → 自动识别老版本")
    d = detect(home_exe=lambda: r"C:\TBeHome.exe")
    check(d.mode == "dingtalk" and not d.need_choice, "只有钉钉版 → 自动识别钉钉版")
    d = detect(old_port=lambda: 9223)
    check(d.mode == "old", "已接管的调试端口也算老版本信号")

    print("\n[2] 两个版本同时存在：不误判")
    d = detect(old_exe=lambda: "TBe.exe", home_exe=lambda: "TBeHome.exe")
    check(d.need_choice and not d.mode, "两版都在 → 要求选一次，不武断")
    d = detect(
        remembered=lambda: "old",
        old_exe=lambda: "TBe.exe",
        home_exe=lambda: "TBeHome.exe",
    )
    check(d.mode == "old" and d.remember_valid, "记住的版本仍有效 → 优先沿用")

    print("\n[3] 记住的版本失效：不盲从")
    d = detect(remembered=lambda: "old", home_exe=lambda: "TBeHome.exe")
    check(d.mode == "dingtalk" and not d.remember_valid, "上次选老版但只剩钉版 → 改用钉版")

    print("\n[4] 再次打开：记住上次版本")
    d = detect(remembered=lambda: "dingtalk", token=lambda: "a" * 32,
               token_valid=lambda t: t == "a" * 32)
    check(d.mode == "dingtalk" and d.can_run_dingtalk, "记住钉钉版 + 有效 token → 直接进")

    print("\n[5] 什么都没有：给引导")
    d = detect()
    check(d.need_choice and bool(d.guide), "无客户端无 token → 需要选择并给出引导")
    d = detect(token=lambda: "b" * 32, token_valid=lambda t: True)
    check(d.need_choice and not d.guide, "只有 token → 需选版本，但不误导用户去装客户端")

    print("\n[6] 钉钉版隔离：只用 token 也能判定可运行")
    d = detect(token=lambda: "c" * 32, token_valid=lambda t: True)
    check(d.can_run_old and d.can_run_dingtalk, "有效 token 对两版都是运行条件")
    d = detect(old_exe=lambda: "TBe.exe")
    check(not d.can_run_dingtalk, "只有老版客户端时，钉钉版标记为不可运行")

    print("\n[7] token 脱敏")
    check(ob.mask_token("1a2b3c4d5e6f") == "1a2b…5e6f", "完整 token 只显示首尾各 4 位")
    check(ob.mask_token("") == "", "空 token 返回空串")

    print("\n[8] 状态机：防连点")
    ctl = ob.LaunchController()
    req = ob.LaunchRequest(mode="old")
    check(ctl.can_start(), "初始状态可启动")
    check(ctl.begin(req) is True, "第一次点击被接受")
    check(ctl.begin(req) is False, "进行中再次点击被拒绝（不重复启动）")
    check(ctl.state == ob.CHECKING, "状态进入 CHECKING")

    print("\n[9] 状态机：准备/认证/运行/完成")
    ctl.to(ob.PREPARING)
    check(ctl.state == ob.PREPARING and ctl.busy, "PREPARING 处于忙碌态")
    ctl.to(ob.AUTHENTICATING)
    ctl.to(ob.RUNNING)
    check(ctl.busy, "RUNNING 不允许再启动")
    ctl.finish("完成")
    check(ctl.state == ob.COMPLETED and ctl.can_start(), "完成后按钮恢复，可再来一次")

    print("\n[10] 状态机：登录等待 → 自动恢复原请求")
    ctl = ob.LaunchController()
    check(ctl.begin(req), "用户发起一键开始")
    ctl.to(ob.PREPARING)
    ctl.need_auth("请在钉钉版 e+ 打开 e+ → 新闻资讯")
    check(ctl.state == ob.LOGIN_REQUIRED, "进入登录等待态")
    pending = ctl.take_pending_auth()
    check(pending is req, "登录成功后取回同一份请求（自动恢复，不用再点开始）")
    check(ctl.take_pending_auth() is None, "同一请求不会被恢复两次")
    check(ctl.state == ob.AUTHENTICATING, "恢复后进入认证态")

    print("\n[11] 状态机：失败 / 停止 / 取消后都能重来")
    for fail_state in (ob.CLIENT_NOT_FOUND, ob.LOGIN_REQUIRED, ob.TOKEN_INVALID,
                       ob.CONNECTION_FAILED, ob.PREPARE_CANCELLED,
                       ob.TASK_FAILED, ob.STOPPED):
        ctl = ob.LaunchController()
        ctl.begin(req)
        if fail_state == ob.LOGIN_REQUIRED:
            ctl.need_auth("x")
        else:
            ctl.fail(fail_state, "x")
        check(ctl.can_start(), f"{fail_state} 后允许重新开始")

    print("\n[12] 状态机：运行中停止")
    ctl = ob.LaunchController()
    ctl.begin(req)
    ctl.to(ob.RUNNING)
    ctl.to(ob.STOPPING)
    check(ctl.busy, "STOPPING 仍是忙碌态，不能点开始")
    ctl.cancel()
    check(ctl.state == ob.STOPPED and ctl.can_start(), "停止完成后状态正确")

    print("\n[13] 配置快照隔离")
    cfg = Config(api_rate=1.4, filter_since="2026-01-01")
    snapshot = Config(**{**cfg.__dict__})
    request = ob.LaunchRequest(mode="old", snapshot=snapshot)
    cfg.api_rate = 99.0               # 运行中 UI 改了配置
    check(request.snapshot.api_rate == 1.4, "请求快照不被后续 UI 修改污染")
    check(request.snapshot is not cfg, "快照是独立对象")

    print("\n[14] 启动探测必须快（不能做网络校验/端口全扫）")
    # 2.0.5 的真凶：detect 里扫 20 个调试端口(1.5s each)+ 校验 token 打慢接口，
    # 启动卡 30 秒，界面停在"正在识别…"，用户以为程序用不了。
    import time as _t
    probes = ob._Probes(
        remembered=lambda: "",
        old_exe=lambda: "C:/TBe.exe",
        old_port=lambda: 0,
        old_running=lambda: False,
        home_exe=lambda: "C:/TBeHome.exe",
        home_running=lambda: True,
        token=lambda: "a" * 32,
        token_valid=lambda v: bool(v),   # 只看格式，不打网络
    )
    t0 = _t.time()
    d = ob.detect(Config(), None, probes=probes)
    elapsed = _t.time() - t0
    check(elapsed < 0.5, f"探测耗时 {elapsed*1000:.0f}ms < 500ms")
    # 两版都有信号时本就该让用户选；关键是"快速给出结论"，不能卡住
    check(d.mode in ("dingtalk", "old") or d.need_choice,
          f"探测给出结论（mode={d.mode!r} need_choice={d.need_choice}）")

    # 真实探测函数也必须快：不能因为是真实实现就慢回去
    from tbeplus import client as _client
    t0 = _t.time()
    _client.resolve_debug_port(9222, fast=True)
    fast_elapsed = _t.time() - t0
    check(fast_elapsed < 1.0, f"fast 端口探测 {fast_elapsed*1000:.0f}ms < 1000ms")

    print("\n" + "=" * 56)
    if FAILS:
        print(f"[FAIL] {len(FAILS)} 项未通过：")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("[PASS] 版本识别与启动状态机全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
