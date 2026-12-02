"""新闻站的纯 HTTP 客户端：只要拿到 tbea_art_token，就不需要任何客户端在线。

实测（2026-10）：
    Cookie: tbea_art_token=<32 位十六进制>
    GET  /api/article/lists?page_no=&page_size=[&section_code=]
    GET  /api/article/detail?id=
    POST /api/article/addDigg      （表单 id=）
这三个接口都正常返回 code=1，不需要 Electron/CDP/钉钉界面。

token 从哪来：
    1. config.json 里的 news_token（也可以 cli.py --token 写入）；
    2. 上次成功用的 state.json；
    3. 从已经登录的客户端进程内存里读（新版 TBeHome.exe / 旧版 TBe.exe）。
读不到就提示用户手填一次，之后会缓存复用。
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from ctypes import wintypes
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_BASE = "https://tbeanews.tbea.com/api"
TOKEN_RE = re.compile(rb"tbea_art_token=([0-9a-fA-F]{32})")
# 新版客户端把 cookie 加密存了，只能凭名字定位、再在附近找 32 位 hex 候选
COOKIE_NAME_RE = re.compile(rb"tbea_art_token")
HEX32_RE = re.compile(rb"(?<![0-9a-fA-F])([0-9a-f]{32})(?![0-9a-fA-F])")
# cookie 条目附近的搜索窗口（字节）。实测候选就在同一块内存的几十 KB 内。
CANDIDATE_WINDOW = 256 * 1024
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)


def ensure_ssl_pem() -> None:
    """兜底修复定制版 Python 的 SSL 证书文件缺失。

    某些定制运行时的 ssl.SSLContext.__new__ 会强制加载
    ``os.path.dirname(ssl.__file__)/codex-rejected-cas.pem``。
    打包成 onefile 后这个文件常常不在，于是**任何 https 请求**都会
    抛 FileNotFoundError（表现为 [Errno 2] No such file or directory），
    新闻站接口全部不通——用户看到的就是"用不了"。

    打包脚本已经会把它放到位；这里再做一层运行时自愈：
    缺文件就从 assets 复制一份过去，失败也不抛。
    """
    try:
        import ssl as _ssl
        import sys as _sys
        from .config import APP_DIR as _app_dir
        pem = Path(_ssl.__file__).resolve().parent / "codex-rejected-cas.pem"
        if pem.is_file():
            return
        for cand in (
            Path(getattr(_sys, "_MEIPASS", "")) / "assets" / "codex-rejected-cas.pem",
            Path(getattr(_sys, "_MEIPASS", "")) / "codex-rejected-cas.pem",
            _app_dir / "assets" / "codex-rejected-cas.pem",
        ):
            if cand.is_file():
                pem.write_bytes(cand.read_bytes())
                return
    except Exception:  # noqa: BLE001 - 兜底失败不影响主流程
        pass


class NewsApiError(RuntimeError):
    pass


class NewsAuthError(NewsApiError):
    """登录态失效（token 过期 / 被顶掉）。

    服务端对过期 token 一律回 ``{"code": -1, "msg": "登录超时，请重新登录"}``。
    这个状态必须单独拎出来：它跟"服务端配额用完了"是两回事，
    降速重试只会把 200 篇全耗光，一篇也点不上。
    """


def _is_auth_fail(payload: Dict[str, Any]) -> bool:
    """这个返回是不是"登录态没了"。

    实测（2026-11）：游客不带 cookie → code=0「请求参数缺token」；
    带过期/伪造 token → code=-1「登录超时，请重新登录」；
    正常 token → code=1。列表接口 /article/lists 是公开的，
    不带 token 也回 code=1，所以不能用它判断登录态。
    """
    code = payload.get("code")
    msg = str(payload.get("msg") or "")
    if code == -1:
        return True
    if code == 0 and ("登录" in msg or "token" in msg.lower()):
        return True
    return False


class NewsApi:
    """极简新闻站客户端（纯标准库）。"""

    def __init__(self, token: str, base: str = DEFAULT_BASE, timeout: float = 25.0):
        self.token = token.strip()
        self.base = base.rstrip("/")
        self.timeout = timeout

    # ------------------------------------------------------------------
    def _call(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base}{path}"
        ensure_ssl_pem()      # 缺 cert pem 时 https 会直接 FileNotFoundError
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Cookie": f"tbea_art_token={self.token}",
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json, text/plain, */*",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                text = resp.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NewsApiError(f"请求失败：{exc}") from exc
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise NewsApiError(f"返回不是 JSON：{text[:120]!r}") from exc
        if not isinstance(payload, dict):
            raise NewsApiError(f"返回结构异常：{text[:120]!r}")
        return payload

    # ------------------------------------------------------------------
    def check(self) -> bool:
        """token 还有效吗（**登录态**也有效才算）。

        注意：**不能**用 /article/lists 来判断——那是公开接口，
        游客不带 token 也返回 code=1，所以过期 token 照样"通过校验"。
        这里必须打一个需要登录的接口，过期 token 才会老实回 code=-1 被认出来。
        """
        return self.check_login() == "ok"

    def check_login(self) -> str:
        """校验登录态，返回 "ok" / "expired" / "unknown"。

        之所以分三态：详情接口慢（实测平均 2.5 秒，慢时 8 秒以上），
        偶尔会超时。这时候并不能断定 token 失效——把好 token 误判成失效，
        会让程序白白丢掉一个能用的 token 去找别的来源。
        """
        try:
            payload = self._call("/article/lists", {"page_no": 1, "page_size": 1})
        except NewsApiError:
            return "unknown"
        if payload.get("code") != 1:
            return "unknown"
        # 先拿一篇文章 id，再查它的详情——详情接口要登录。
        items = (payload.get("data") or {}).get("lists") or []
        aid = ""
        for item in items:
            raw_id = item.get("id") or item.get("article_id")
            if raw_id is not None:
                aid = str(raw_id)
                break
        if not aid:
            return "unknown"
        # detail 接口实测经常 20~30 秒（2026-12 实测一次 29.5s），单次超时
        # 不代表 token 失效。超时先重试一次再下结论，避免把好 token 判死。
        for attempt in range(2):
            try:
                self.detail(aid)
                return "ok"
            except NewsAuthError:
                return "expired"          # 服务端明确回 "登录超时"，才判失效
            except NewsApiError:
                if attempt == 0:
                    continue              # 超时/抖动，重试一次
                return "unknown"
        return "unknown"

    def list_page(
        self, section_code: str = "", page_no: int = 1, page_size: int = 200
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        params: Dict[str, Any] = {"page_no": page_no, "page_size": page_size}
        if section_code:
            params["section_code"] = section_code
        payload = self._call("/article/lists", params)
        if payload.get("code") != 1:
            raise NewsApiError(
                f"列表失败：code={payload.get('code')} msg={payload.get('msg')!r}"
            )
        data = payload.get("data") or {}
        items = data.get("lists") or []
        return items, data.get("count")

    def portal_sections(self) -> Dict[str, str]:
        """栏目名 → section_code（新闻资讯=news、开讲了=lecture…）。"""
        payload = self._call("/pc/portal")
        if payload.get("code") not in (0, 1):
            raise NewsApiError(f"门户接口异常：code={payload.get('code')}")
        data = payload.get("data") or {}
        codes: Dict[str, str] = {}
        for key, value in data.items():
            if isinstance(value, dict) and value.get("name"):
                codes[str(value["name"]).strip()] = key
        return codes

    def detail(self, article_id: str) -> Dict[str, Any]:
        payload = self._call("/article/detail", {"id": article_id})
        if payload.get("code") != 1:
            if _is_auth_fail(payload):
                raise NewsAuthError(
                    f"登录态已失效：{payload.get('msg') or '登录超时，请重新登录'}"
                )
            raise NewsApiError(
                f"详情失败：code={payload.get('code')} msg={payload.get('msg')!r}"
            )
        data = payload.get("data")
        if not isinstance(data, dict) or not data:
            raise NewsApiError("详情为空")
        return data

    def add_digg_detail(self, article_id: str) -> Tuple[bool, str]:
        """点个赞，返回 (是否成功, 失败原因)。

        登录态失效时抛 NewsAuthError——**不是**返回 (False, ...)。
        (False, reason) 只表示"服务端没接受这次点赞"（配额、参数、风控等），
        原因带回去写进日志，避免用户只看到"点赞失败"却不知道卡在哪。
        """
        payload = self._call("/article/addDigg", data={"id": article_id})
        if payload.get("code") == 1:
            return True, ""
        if _is_auth_fail(payload):
            raise NewsAuthError(
                f"登录态已失效：{payload.get('msg') or '登录超时，请重新登录'}"
            )
        code = payload.get("code")
        msg = str(payload.get("msg") or "").strip()
        return False, f"code={code} {msg}".strip()

    def add_digg(self, article_id: str) -> bool:
        """兼容旧调用：只关心成败。"""
        return self.add_digg_detail(article_id)[0]


# ----------------------------------------------------------------------
# 令牌来源：配置文件 / state.json / 客户端内存
# ----------------------------------------------------------------------
def load_state(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, data: Dict[str, Any]) -> None:
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def remembered_token(state_path: Path) -> str:
    data = load_state(state_path)
    token = data.get("news_token")
    return token if isinstance(token, str) else ""


def remember_token(state_path: Path, token: str, source: str) -> None:
    data = load_state(state_path)
    data["news_token"] = token
    data["news_token_source"] = source
    data["news_token_saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_state(state_path, data)


# ---------------- Windows 进程内存扫描（只读） ----------------
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
PAGE_GUARD = 0x100
PAGE_NOACCESS = 0x01


class _MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wintypes.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
    ]


def _pids(image_name: str) -> List[int]:
    # 纯 Win32 进程快照，不再起 tasklist。钉钉版 watch_token 每 2 秒轮询一次，
    # 原来的 tasklist 子进程会让运行时一直闪黑框。
    from . import winproc
    return winproc.pids(image_name)


def _scan_process(pid: int, found: Dict[str, int], budget: int = 400) -> None:
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        return
    addr = 0
    mbi = _MBI()
    size = ctypes.sizeof(_MBI)
    try:
        while kernel32.VirtualQueryEx(
            handle, ctypes.c_void_p(addr), ctypes.byref(mbi), size
        ):
            base = mbi.BaseAddress or 0
            if (
                mbi.State == MEM_COMMIT
                and not (mbi.Protect & (PAGE_GUARD | PAGE_NOACCESS))
                and 0 < mbi.RegionSize <= 64 * 1024 * 1024
            ):
                buf = ctypes.create_string_buffer(mbi.RegionSize)
                read = ctypes.c_size_t(0)
                if kernel32.ReadProcessMemory(
                    handle,
                    ctypes.c_void_p(base),
                    buf,
                    mbi.RegionSize,
                    ctypes.byref(read),
                ):
                    data = buf.raw[: read.value]
                    for match in TOKEN_RE.finditer(data):
                        token = match.group(1).decode("ascii").lower()
                        found[token] = found.get(token, 0) + 1
                        budget -= 1
                        if budget <= 0:
                            return
                    # 新版客户端（TBeHome）把 cookie 存成 Chromium 的加密形式：
                    # 内存里只有 "tbea_art_token" 这个名字 + 一段密文，
                    # 没有 "tbea_art_token=<32位hex>" 这种明文。
                    # 所以还得在 cookie 条目附近挖一遍 32 位 hex 候选。
                    for match in COOKIE_NAME_RE.finditer(data):
                        lo = max(0, match.start() - CANDIDATE_WINDOW)
                        hi = min(len(data), match.end() + CANDIDATE_WINDOW)
                        for cand in HEX32_RE.finditer(data, lo, hi):
                            found.setdefault(cand.group(1).decode("ascii").lower(), 0)
            nxt = base + mbi.RegionSize
            if nxt <= addr:
                break
            addr = nxt
    finally:
        kernel32.CloseHandle(handle)


def scan_token_in_memory(images=("TBeHome.exe", "TBe.exe")) -> str:
    """从已登录客户端进程里读 tbea_art_token（新版优先）。找不到返回空串。

    钉钉版会传入 ``images=("TBeHome.exe",)``，确保不会误读旧版客户端。

    新版客户端（TBeHome）把 cookie 用 Chromium 的加密格式存，
    进程内存里**没有** ``tbea_art_token=<32位hex>`` 的明文，
    只有一个 cookie 条目名加一段密文。所以光靠正则找不到，
    得把条目附近的 32 位 hex 全挖出来，逐个拿服务端验一遍。
    """
    if os.name != "nt":
        return ""
    found: Dict[str, int] = {}
    # CEF 是多进程的：network 进程里的 cookie 比渲染进程新。
    # 不能"第一个进程有命中就收工"，否则经常拿到旧 token。
    for image in images:
        for pid in _pids(image):
            _scan_process(pid, found)
    if not found:
        return ""
    # 明文命中的（老客户端）优先，其次是候选里出现次数多的
    ordered = [t for t, _c in sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))][:40]
    # 并发校验：串行时每个候选要打一次 detail（平均 2.5s），40 个能等到天荒地老
    from concurrent.futures import ThreadPoolExecutor

    def probe(token: str) -> bool:
        try:
            return NewsApi(token, timeout=8.0).check()
        except Exception:  # noqa: BLE001
            return False

    with ThreadPoolExecutor(max_workers=min(6, len(ordered))) as pool:
        oks = list(pool.map(probe, ordered))
    for token, ok in zip(ordered, oks):
        if ok:
            return token
    return ""
