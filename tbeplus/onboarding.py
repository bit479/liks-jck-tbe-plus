"""首次启动的**版本自动识别**与**一键启动状态机**。

设计约束（ Ponytail ）：
- 纯标准库、无第三方依赖；不依赖 tkinter，可被测试直接 import。
- 只做"判断"和"状态流转"，真正的客户端操作仍复用 client/dingtalk/newsapi。
- 探测结果是一个普通 dataclass，UI 与测试都能构造它。

版本识别规则（见 docs/ui-redesign/一键动线改造_现状审计.md）：
  1. 上次选择过且仍有效       → 直接用它（记住上次）
  2. 只有一个明确可用的版本   → 直接进
  3. 两个都在、无法可靠区分   → 让用户选一次，并记住
  4. 客户端和有效 token 都没有 → 给出简短引导
绝不因为"文件存在"就武断下结论；有歧义必须回到用户。

钉钉版硬约束：绝不回退到旧版 TBe.exe。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import client as client_mod
from . import dingtalk
from . import newsapi
from .config import APP_DIR, Config

# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------
IDLE = "IDLE"
CHECKING = "CHECKING"
PREPARING = "PREPARING"
AUTHENTICATING = "AUTHENTICATING"
READY = "READY"
RUNNING = "RUNNING"
COMPLETED = "COMPLETED"

CLIENT_NOT_FOUND = "CLIENT_NOT_FOUND"
LOGIN_REQUIRED = "LOGIN_REQUIRED"
TOKEN_INVALID = "TOKEN_INVALID"
CONNECTION_FAILED = "CONNECTION_FAILED"
PREPARE_CANCELLED = "PREPARE_CANCELLED"
TASK_FAILED = "TASK_FAILED"
STOPPING = "STOPPING"
STOPPED = "STOPPED"

# 展示给用户的中文（只用于显示，状态一律用上面的常量做 key）
STATE_LABEL: Dict[str, str] = {
    IDLE: "空闲", CHECKING: "正在识别", PREPARING: "正在准备",
    AUTHENTICATING: "正在登录", READY: "已就绪", RUNNING: "正在点赞",
    COMPLETED: "已完成", CLIENT_NOT_FOUND: "没找到客户端",
    LOGIN_REQUIRED: "需要登录", TOKEN_INVALID: "登录已失效",
    CONNECTION_FAILED: "连接失败", PREPARE_CANCELLED: "已取消",
    TASK_FAILED: "任务失败", STOPPING: "正在停止", STOPPED: "已停止",
}

# 这些状态下用户不能点「一键开始」/切版本
BUSY_STATES = frozenset({
    CHECKING, PREPARING, AUTHENTICATING, READY, RUNNING, STOPPING,
})


# ---------------------------------------------------------------------------
# 环境探测结果
# ---------------------------------------------------------------------------
@dataclass
class Detection:
    """一次启动时的环境快照。字段都是标量，便于构造假数据测试。"""
    remembered_mode: str = ""          # state.json 记住的上次版本 old/dingtalk
    remember_valid: bool = False       # 记住的版本是否仍然有效
    old_exe: str = ""                  # 找到的 TBe.exe
    old_port: int = 0                  # 已接管的调试端口（0=未接管）
    old_running: bool = False          # TBe.exe 进程在跑
    home_exe: str = ""                 # 找到的 TBeHome.exe
    home_running: bool = False         # TBeHome.exe 进程在跑
    token: str = ""                    # state.json 里缓存的 token（脱敏后展示）
    token_valid: bool = False          # 该 token 是否通过登录校验

    # 结论
    mode: str = ""                     # old / dingtalk / ""（需用户选）
    need_choice: bool = False          # 是否需要用户选一次
    reason: str = ""                   # 判据（给用户看的人话）
    guide: str = ""                    # 没找到时的简短引导
    can_run_old: bool = False          # 老版本是否具备运行条件
    can_run_dingtalk: bool = False     # 钉钉版是否具备运行条件


def _mode_remembered(state_path: Path) -> str:
    data = newsapi.load_state(state_path)
    value = data.get("work_mode")
    return value if value in ("old", "dingtalk") else ""


def remember_mode(state_path: Path, mode: str) -> None:
    """记住用户选的版本；只接受两个合法值，避免写坏状态文件。"""
    if mode not in ("old", "dingtalk"):
        return
    data = newsapi.load_state(state_path)
    data["work_mode"] = mode
    newsapi.save_state(state_path, data)


def mask_token(token: str) -> str:
    """脱敏：只露前后各 4 位，日志与界面都不显示完整凭证。"""
    if not token:
        return ""
    if len(token) <= 8:
        return "*" * len(token)
    return f"{token[:4]}…{token[-4:]}"


@dataclass
class _Probes:
    """把慢/有副作用的探测集中成可替换的函数，测试时传假的即可。"""
    remembered: Callable[[], str]
    old_exe: Callable[[], str]
    old_port: Callable[[], int]
    old_running: Callable[[], bool]
    home_exe: Callable[[], str]
    home_running: Callable[[], bool]
    token: Callable[[], str]
    token_valid: Callable[[str], bool]


def _real_probes(cfg: Config, state_path: Path) -> _Probes:
    def old_exe() -> str:
        path = client_mod.find_client_exe(cfg.client_exe_candidates)
        if path is None:
            path = client_mod.detect_client_exe()      # 进程/快捷方式/注册表/常见目录
        if path:
            client_mod.save_client_exe(path, cfg.client_exe_candidates)
        return str(path) if path else ""

    def home_exe() -> str:
        candidates = [cfg.dingtalk_exe] if cfg.dingtalk_exe else []
        path = dingtalk.find_home_exe(candidates)
        return str(path) if path else ""

    def token() -> str:
        return newsapi.remembered_token(state_path)

    def token_valid(value: str) -> bool:
        # 启动探测阶段**只判断有没有 token，不做网络校验**。
        # 之前这里调 dingtalk.token_valid() 打新闻站详情接口，而详情接口
        # 实测慢到 20~30 秒（还带重试），导致界面长时间卡在「正在识别…」，
        # 用户点开始只会提示"请先选择工作版本"，看起来就是"程序用不了"。
        # 真正的有效性校验放到一键开始的认证阶段去做（那里有超时兜底）。
        return bool(value)

    return _Probes(
        remembered=lambda: _mode_remembered(state_path),
        old_exe=old_exe,
        # 启动识别用 fast：不扫端口（完整扫描 20 个端口要 30 秒，
        # 界面会卡在"正在识别…"，用户以为程序用不了）
        old_port=lambda: client_mod.resolve_debug_port(cfg.debug_port, fast=True) or 0,
        old_running=client_mod.is_client_running,
        home_exe=home_exe,
        home_running=dingtalk.is_home_running,
        token=token,
        token_valid=token_valid,
    )


def decide(d: Detection) -> Detection:
    """纯判定：根据快照得出 mode / need_choice / reason。

    输入是普通 dataclass，测试里可以直接构造，不需要真实客户端或网络。
    """
    old_signal = bool(d.old_exe or d.old_port or d.old_running)
    home_signal = bool(d.home_exe or d.home_running)
    d.can_run_old = old_signal or d.token_valid
    # 钉钉版有有效 token 就能纯 HTTP 跑，不需要客户端在线
    d.can_run_dingtalk = home_signal or d.token_valid

    valid_old = d.remembered_mode == "old" and d.can_run_old
    valid_home = d.remembered_mode == "dingtalk" and d.can_run_dingtalk
    d.remember_valid = valid_old or valid_home

    if valid_old or valid_home:
        d.mode = d.remembered_mode
        d.reason = f"沿用上次使用的版本。{STATE_LABEL['READY']}：直接开始即可。"
    elif old_signal and not home_signal and not d.token_valid:
        d.mode = "old"
        d.reason = "只找到老版本 TBe+，已自动进入。"
    elif home_signal and not old_signal:
        d.mode = "dingtalk"
        d.reason = "只找到钉钉版 e+，已自动进入。"
    elif old_signal and home_signal and not d.token_valid:
        d.need_choice = True
        d.reason = "两个版本的客户端都装了，选一次本次要用哪个（之后会记住）。"
    elif d.token_valid and not old_signal and not home_signal:
        # 只有缓存 token、没有客户端：两个版本其实都能用这个 token 跑，
        # 但处理范围不同（钉钉版上万篇），不能替用户猜。
        d.need_choice = True
        d.reason = "找到已保存的登录信息，但没有客户端。选一次要用的版本即可直接开始。"
    elif d.token_valid:
        d.need_choice = True
        d.reason = "检测到客户端和已保存的登录信息，选一次本次要用的版本。"
    else:
        d.need_choice = True
        d.reason = "没有找到客户端，也没有已保存的登录信息。"
        d.guide = (
            "请先安装并登录任一版本的 TBe+ 客户端，"
            "或在「账号与连接」里填写账号凭证。"
        )
    return d


def detect(cfg: Config, state_path: Optional[Path] = None,
           probes: Optional[_Probes] = None) -> Detection:
    """跑一次环境探测。probes 可替换，供测试注入假结果。"""
    p = probes or _real_probes(cfg, state_path or (APP_DIR / "state.json"))
    d = Detection()
    try:
        d.remembered_mode = p.remembered()
    except Exception:  # noqa: BLE001 - 探测失败不能挡住启动
        pass
    for attr, probe in (
        ("old_exe", p.old_exe), ("old_port", p.old_port),
        ("old_running", p.old_running), ("home_exe", p.home_exe),
        ("home_running", p.home_running),
    ):
        try:
            setattr(d, attr, probe())
        except Exception:  # noqa: BLE001
            pass
    try:
        d.token = p.token()
        d.token_valid = p.token_valid(d.token)
    except Exception:  # noqa: BLE001
        d.token_valid = False
    return decide(d)


# ---------------------------------------------------------------------------
# 一键启动状态机
# ---------------------------------------------------------------------------
@dataclass
class LaunchRequest:
    """一次启动请求的快照。运行期间不再从 UI 控件读配置。

    这样用户在任务运行中改设置，不会污染正在跑的这一轮。
    """
    mode: str
    dry_run: bool = False
    snapshot: Optional[Config] = None
    reply_to: Callable[[str], None] = field(default=lambda _: None, repr=False)


class LaunchController:
    """轻量状态机：保证同一时间只有一个启动流程，且取消后能重新开始。

    不碰 Tk、不起线程，所有副作用由调用方（UI）根据状态回调执行。
    """

    def __init__(self) -> None:
        self.state = IDLE
        self.detail = ""
        self.last_error = ""
        self.current_request: Optional[LaunchRequest] = None
        self._pending_auth: Optional[LaunchRequest] = None  # 认证成功后要恢复的请求
        self._lock = threading.Lock()

    @property
    def busy(self) -> bool:
        return self.state in BUSY_STATES

    def can_start(self) -> bool:
        return not self.busy and self.state not in (STOPPING,)

    def begin(self, request: LaunchRequest) -> bool:
        """尝试开始。已有流程在跑时返回 False（防连点重复启动）。"""
        with self._lock:
            if not self.can_start():
                return False
            self.current_request = request
            self.last_error = ""
            self.state = CHECKING
            self.detail = "正在识别工作方式…"
            return True

    def to(self, state: str, detail: str = "") -> None:
        with self._lock:
            self.state = state
            self.detail = detail

    def fail(self, state: str, detail: str) -> None:
        with self._lock:
            self.state = state
            self.detail = detail
            self.last_error = detail
            self._pending_auth = None

    def need_auth(self, detail: str) -> None:
        """需要人工登录：记住当前请求，登录成功后自动接着跑。"""
        with self._lock:
            self._pending_auth = self.current_request
            self.state = LOGIN_REQUIRED
            self.detail = detail

    def take_pending_auth(self) -> Optional[LaunchRequest]:
        """登录成功后取回请求（取走后不会重复触发）。"""
        with self._lock:
            req = self._pending_auth
            self._pending_auth = None
            if req is not None:
                self.current_request = req
                self.state = AUTHENTICATING
            return req

    def cancel(self) -> None:
        with self._lock:
            self._pending_auth = None
            self.state = STOPPED
            self.detail = "已取消，可以重新开始"

    def finish(self, detail: str = "") -> None:
        with self._lock:
            self.state = COMPLETED
            self.detail = detail
            self._pending_auth = None

    def reset(self) -> None:
        with self._lock:
            self.state = IDLE
            self.detail = ""
            self.last_error = ""
            self.current_request = None
            self._pending_auth = None
