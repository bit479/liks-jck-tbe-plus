#!/usr/bin/env python
"""一键动线端到端测试（Fake 客户端 / Fake 引擎，禁止真实点赞）。

在真实 Tk 窗口（隐藏）上跑完整编排：
  自动识别 → 一键开始 → 准备 → 认证 → 运行 → 完成/结果
  钉钉等待登录 → token 到位 → 自动续跑
  防连点 / 停止 / 重跑 / 设置分层

所有外部调用都替换为 Fake，不发任何网络请求、不启动真实客户端。

    python tests/test_one_click_flow.py
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tkinter import Tk  # noqa: E402

from tbeplus import __version__  # noqa: E402
from tbeplus import engine as engine_mod  # noqa: E402
from tbeplus import onboarding as OB  # noqa: E402
from tbeplus import ui as ui_mod  # noqa: E402
from tbeplus.config import load_config  # noqa: E402
from tbeplus.engine import SectionResult  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, label: str) -> None:
    print(("  [PASS] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAILS.append(label)


class FakeEngine:
    """假引擎：run() 返回固定结果，绝不碰真实点赞。"""
    calls = 0
    gate: threading.Event | None = None   # 测试里可让它阻塞，观察运行中状态

    def __init__(self, cfg, dry_run=False, log=None, stop_flag=None):
        self.cfg = cfg
        self.log = log or (lambda _m: None)

    async def ensure_http(self):
        return True

    async def run(self, channels=None, limit=0):
        FakeEngine.calls += 1
        if FakeEngine.gate is not None:
            FakeEngine.gate.wait(timeout=5)   # 卡住，直到测试放行
        r = SectionResult(name="新闻资讯")
        r.total = 3
        r.stats.update({"liked": 2, "already-liked": 1})
        return [r]


class FakeClient:
    @staticmethod
    def resolve_debug_port(*a, **k):
        return 9223

    @staticmethod
    def resolve_client_exe(*a, **k):
        return None

    @staticmethod
    def save_client_exe(*a, **k):
        return True

    @staticmethod
    def save_debug_port(*a, **k):
        return True

    @staticmethod
    def restart_client(*a, **k):
        return 9223

    @staticmethod
    def is_client_running():
        return True


class FakeDingtalk:
    token = "a" * 32
    auto_prepare_calls = 0

    @staticmethod
    def token_valid(t):
        return t == FakeDingtalk.token

    @staticmethod
    def find_home_exe(*a, **k):
        return Path(r"C:\TBeHome.exe")

    @staticmethod
    def is_home_running():
        return True

    @staticmethod
    def launch_home(*a, **k):
        return True

    @staticmethod
    def auto_prepare(*a, **k):
        FakeDingtalk.auto_prepare_calls += 1
        return FakeDingtalk.token

    @staticmethod
    def bring_home_to_front():
        return True


def make_app():
    root = Tk()
    root.withdraw()                      # 隐藏窗口，避免遮挡
    app = ui_mod.App(root, load_config())
    return root, app


def pump(root, app, rounds: int = 40) -> None:
    """让 ui_queue / 后台线程的消息在主线程跑完。"""
    for _ in range(rounds):
        root.update()
        time.sleep(0.02)


def run_main() -> int:
    # 全局替换外部依赖（测试结束前不恢复，进程独立）
    ui_mod.LikeEngine = FakeEngine
    ui_mod.client_mod = FakeClient
    ui_mod.dingtalk = FakeDingtalk
    ui_mod.messagebox.askyesno = lambda *a, **k: True
    ui_mod.filedialog.askopenfilename = lambda *a, **k: ""

    root, app = make_app()
    pump(root, app)

    print("[1] 自动识别接入 UI")
    detection = OB.detect(
        app.cfg,
        probes=OB._Probes(
            remembered=lambda: "", old_exe=lambda: r"C:\TBe.exe",
            old_port=lambda: 0, old_running=lambda: False,
            home_exe=lambda: "", home_running=lambda: False,
            token=lambda: "", token_valid=lambda t: False,
        ),
    )
    check(detection.mode == "old", "Fake 环境识别出老版本")
    app._apply_detection(detection)
    pump(root, app)
    check(app.mode == "old", "探测结果自动进入老版本工作界面")

    print("\n[2] 新主界面元素齐全")
    check(app.btn_run.winfo_exists() == 1, "一键开始按钮存在")
    check(bool(getattr(app, "task_summary_var", None)), "任务摘要存在")
    check(bool(getattr(app, "task_range_var", None)), "处理范围说明存在")
    check(bool(getattr(app, "result_var", None)), "结果区存在")
    check(bool(getattr(app, "btn_retry", None)), "重跑入口存在")

    print("\n[3] 一键开始：防连点（运行中重复点击被拒）")
    FakeEngine.calls = 0
    gate = threading.Event()          # 初始 unset：让 run() 卡住
    FakeEngine.gate = gate
    app.launcher.reset()
    app._on_one_click()
    for _ in range(60):
        pump(root, app, 1)
        if app.launcher.state == OB.RUNNING and FakeEngine.calls >= 1:
            break
    check(app.launcher.state == OB.RUNNING, f"流程卡在运行中（{app.launcher.state}）")
    before = FakeEngine.calls
    app._on_one_click()               # 运行中再点，应被拒绝
    pump(root, app, 5)
    check(FakeEngine.calls == before, "运行中重复点击不会再发起任务")

    print("\n[4] 一键开始：完整流程跑到完成")
    gate.set()                        # 放行，让引擎跑完
    for _ in range(200):
        pump(root, app, 1)
        if app.launcher.state == OB.COMPLETED:
            break
    pump(root, app, 12)               # 让 result / finish 消息都被 _drain 消费
    check(app.launcher.state == OB.COMPLETED,
          f"流程到达 COMPLETED（实际 {app.launcher.state}）")
    check(FakeEngine.calls == 1, "引擎只跑了一次（准备阶段没有重复执行）")
    check("新点赞" in app.result_var.get() or "点赞" in app.result_var.get(),
          f"结果区显示统计（{app.result_var.get()!r}）")

    print("\n[5] 完成后可重跑，配置快照不被运行中修改污染")
    snap = app.launcher.current_request.snapshot
    original_rate = snap.api_rate
    app.cfg.api_rate = 99.0
    check(snap.api_rate == original_rate, "运行快照是独立对象")

    print("\n[6] 钉钉版：有效 token 直接进入工作界面")
    app.launcher.reset()
    app._enter_mode("dingtalk")
    pump(root, app)
    check(app.mode == "dingtalk", "切换到钉钉版")
    check(bool(getattr(app, "btn_adv", None)), "高级设置开关存在")
    check(not getattr(app, "_adv_expanded", True), "高级设置默认折叠")
    app._toggle_advanced()
    check(getattr(app, "_adv_expanded", False), "高级设置可展开")
    app._toggle_advanced()
    check(not getattr(app, "_adv_expanded", True), "高级设置可收起")

    print("\n[7] 钉钉版：等待登录 → token 到位自动续跑")
    app.launcher.reset()
    app._auto_launch_armed = True
    req = OB.LaunchRequest(mode="dingtalk", snapshot=app._snapshot_config())
    app.launcher.begin(req)
    app.launcher.need_auth("请在钉钉版 e+ 里打开 e+ → 新闻资讯")
    check(app.launcher.state == OB.LOGIN_REQUIRED, "进入等待登录态")
    FakeEngine.calls = 0
    app._dt_found(FakeDingtalk.token)
    for _ in range(200):
        pump(root, app, 1)
        if app.launcher.state == OB.COMPLETED:
            break
    check(FakeEngine.calls == 1, "token 到位后自动跑了一次任务（无需再点开始）")
    check(app.launcher.state == OB.COMPLETED,
          f"自动续跑到完成（实际 {app.launcher.state}）")

    print("\n[8] 停止后可重新开始")
    app.launcher.reset()
    req = OB.LaunchRequest(mode="old", snapshot=app._snapshot_config())
    check(app.launcher.begin(req), "停止后能再次 begin")

    root.destroy()
    print("\n" + "=" * 56)
    if FAILS:
        print(f"[FAIL] {len(FAILS)} 项未通过：")
        for f in FAILS:
            print("  - " + f)
        return 1
    print("[PASS] 一键动线端到端全部通过（Fake，无真实点赞）")
    return 0


if __name__ == "__main__":
    sys.exit(run_main())
