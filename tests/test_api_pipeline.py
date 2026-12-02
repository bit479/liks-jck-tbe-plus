#!/usr/bin/env python
"""接口点赞流水线离线回归（不联网，mock NewsApi）。

    python tests/test_api_pipeline.py

覆盖：
  1. 正常 token：detail 说未赞 → addDigg 成功 → 统计为 liked
  2. token 过期：addDigg 抛 NewsAuthError → 统计 auth-expired，并标记 _auth_expired
  3. 服务端拒绝：addDigg 返回 (False, "code=0 ...") → like-failed 并带原因
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tbeplus.config import Config  # noqa: E402
from tbeplus.engine import LikeEngine, SectionResult  # noqa: E402
from tbeplus.newsapi import NewsApi, NewsAuthError  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, label: str) -> None:
    print(("  [PASS] " if cond else "  [FAIL] ") + label)
    if not cond:
        FAILS.append(label)


def _tmp_state() -> Path:
    """测试专用的临时 state.json 路径。

    绝不能指向 APP_DIR/state.json：ensure_http 成功时会 remember_token，
    用假 token 跑测试会把真实配置写成假值，导致程序永远"用不了"。
    """
    import tempfile
    f = tempfile.NamedTemporaryFile(prefix="tbe_state_", suffix=".json", delete=False)
    f.close()
    p = Path(f.name)
    p.unlink(missing_ok=True)
    return p


def make_engine(api) -> LikeEngine:
    cfg = Config()
    cfg.api_mode = True
    cfg.api_read_state = True
    cfg.api_verify = False
    cfg.api_concurrency = 4
    cfg.api_rate = 0
    eng = LikeEngine(cfg, log=lambda _m: None,
                     state_path=_tmp_state())
    eng.http = api
    eng._http_checked = True
    return eng


def articles(n: int = 5) -> list:
    return [{"id": str(i), "title": f"文章 {i}",
             "url": f"https://tbeanews.tbea.com/detail?id={i}", "date": None}
            for i in range(1, n + 1)]


async def case_ok() -> None:
    print("\n[1] 正常点赞")
    api = NewsApi("0" * 32)
    api.check_login = lambda: "ok"                      # type: ignore[assignment]
    api.detail = lambda aid: {"is_digg": False, "digg_count": 1}  # type: ignore[assignment]
    api.add_digg_detail = lambda aid: (True, "")        # type: ignore[assignment]
    eng = make_engine(api)
    res = SectionResult(name="新闻资讯")
    left = await eng.process_articles_via_api(articles(5), res)
    check(left == [], "没有剩余文章需要兜底")
    check(res.stats.get("liked") == 5, f"5 篇都记为新点赞（实际 {res.stats}）")


async def case_expired() -> None:
    print("\n[2] token 过期")
    api = NewsApi("0" * 32)

    def boom(_aid):
        raise NewsAuthError("登录态已失效")

    api.check_login = lambda: "ok"                      # type: ignore[assignment]
    api.detail = boom                                   # type: ignore[assignment]
    eng = make_engine(api)
    res = SectionResult(name="新闻资讯")
    await eng.process_articles_via_api(articles(5), res)
    check(res.stats.get("auth-expired") == 5,
          f"5 篇都记为 auth-expired（实际 {res.stats}）")
    check(eng._auth_expired is True, "引擎标记本次运行 token 已失效")


async def case_rejected() -> None:
    print("\n[3] 服务端拒绝点赞")
    api = NewsApi("0" * 32)
    api.check_login = lambda: "ok"                      # type: ignore[assignment]
    api.detail = lambda aid: {"is_digg": False, "digg_count": 1}  # type: ignore[assignment]
    api.add_digg_detail = lambda aid: (False, "code=0 缺少参数")  # type: ignore[assignment]
    eng = make_engine(api)
    res = SectionResult(name="新闻资讯")
    rows = await eng._api_batch_http(["1", "2"], do_like=True)
    statuses = [r.get("status") for r in rows]
    check(statuses.count("like-failed") == 2, f"2 篇记为 like-failed（实际 {statuses}）")
    check(all(r.get("why") for r in rows), "失败行带回了服务端原因")


async def case_unknown_fallback() -> None:
    """登录校验返回 unknown（detail 超时）但列表可用时，必须沿用该 token。

    这是 2.0.2 线上"用不了"的真实根因：check_login 因 detail 慢返回
    unknown，旧逻辑把有效 token 判死、抛 DingtalkTokenRequired，任务卡住。
    """
    print("\n[4] 校验超时(unknown)但列表可用 → 沿用 token，不抛异常")
    import tbeplus.engine as eng_mod
    from pathlib import Path as _P

    cfg = Config()
    cfg.http_mode = True
    cfg.portal_cards = []
    cfg.dingtalk_news = True
    cfg.api_request_timeout = 5.0
    eng = LikeEngine(cfg, log=lambda _m: None,
                     state_path=_tmp_state())

    class FakeApi:
        def __init__(self, *a, **k):
            pass

        def check_login(self):
            return "unknown"          # detail 超时

        def list_page(self, code="", page_no=1, page_size=5):
            return [{"id": 1}], 1     # 列表可用

        def detail(self, aid):
            # 模拟详情接口超时（网络抖动），不应判死
            raise eng_mod.NewsApiError("timed out")

    # 让 state.json 里有一个 token，并替换 NewsApi 构造与内存扫描
    orig_api = eng_mod.NewsApi
    orig_remember = eng_mod.remembered_token
    orig_scan = eng_mod.scan_token_in_memory
    import tbeplus.dingtalk as _dt
    orig_find = _dt.find_valid_token_from_home
    eng_mod.NewsApi = FakeApi
    eng_mod.remembered_token = lambda _p: "a" * 32
    eng_mod.scan_token_in_memory = lambda _imgs=(): ""
    _dt.find_valid_token_from_home = lambda status=None: ""
    try:
        ok = await eng.ensure_http()
    finally:
        eng_mod.NewsApi = orig_api
        eng_mod.remembered_token = orig_remember
        eng_mod.scan_token_in_memory = orig_scan
        _dt.find_valid_token_from_home = orig_find

    check(ok is True, "ensure_http 返回 True（沿用超时 token）")
    check(eng.http is not None, "http 会话已建立")
    check(eng._token_source == "state.json", f"来源记为 state.json（实际 {eng._token_source}）")


async def case_token_expired_early() -> None:
    """token 明确过期时，必须在认证阶段就拦截并提示重新登录，
    而不是放行后让用户跑完整轮才看到"点赞中断"。"""
    print("\n[5] token 明确过期 → 认证阶段拦截，提示重新登录")
    import tbeplus.engine as eng_mod

    cfg = Config()
    cfg.http_mode = True
    cfg.portal_cards = []
    cfg.dingtalk_news = True
    cfg.api_request_timeout = 5.0
    eng = LikeEngine(cfg, log=lambda _m: None,
                     state_path=_tmp_state())

    class ExpiredApi:
        def __init__(self, *a, **k):
            pass

        def list_page(self, code="", page_no=1, page_size=5):
            return [{"id": 1}], 1

        def detail(self, aid):
            raise eng_mod.NewsAuthError("登录超时，请重新登录")

        def check_login(self):
            return "expired"

    orig_api = eng_mod.NewsApi
    orig_remember = eng_mod.remembered_token
    orig_scan = eng_mod.scan_token_in_memory
    import tbeplus.dingtalk as _dt
    orig_find = _dt.find_valid_token_from_home
    eng_mod.NewsApi = ExpiredApi
    eng_mod.remembered_token = lambda _p: "a" * 32
    eng_mod.scan_token_in_memory = lambda _imgs=(): ""
    _dt.find_valid_token_from_home = lambda status=None: ""
    raised = ""
    try:
        await eng.ensure_http()
    except eng_mod.DingtalkTokenRequired as exc:
        raised = str(exc)
    finally:
        eng_mod.NewsApi = orig_api
        eng_mod.remembered_token = orig_remember
        eng_mod.scan_token_in_memory = orig_scan
        _dt.find_valid_token_from_home = orig_find

    check(bool(raised), "抛出 DingtalkTokenRequired")
    check("重新登录" in raised, f"错误里明确提示重新登录（{raised[:40]}…）")
    check(eng.http is None, "没有把失效 token 当成可用")


async def case_no_prod_state_pollution() -> None:
    """跑测试绝不能写生产 state.json。

    2.0.8 的真实故障：测试用假 token 走 ensure_http，成功后
    remember_token 把 "a"*32 写进真实 state.json，程序从此一直失败。
    """
    print("\n[6] 测试不污染生产 state.json")
    import tbeplus.engine as eng_mod
    from tbeplus.config import APP_DIR

    prod = APP_DIR / "state.json"
    before = prod.read_bytes() if prod.is_file() else None

    cfg = Config()
    cfg.http_mode = True
    cfg.portal_cards = []
    cfg.dingtalk_news = True
    cfg.api_request_timeout = 5.0
    eng = LikeEngine(cfg, log=lambda _m: None, state_path=_tmp_state())

    class OkApi:
        def __init__(self, *a, **k):
            pass

        def list_page(self, code="", page_no=1, page_size=5):
            return [{"id": 1}], 1

        def detail(self, aid):
            return {"is_digg": False}

    orig_api = eng_mod.NewsApi
    orig_remember = eng_mod.remembered_token
    orig_scan = eng_mod.scan_token_in_memory
    import tbeplus.dingtalk as _dt
    orig_find = _dt.find_valid_token_from_home
    eng_mod.NewsApi = OkApi
    eng_mod.remembered_token = lambda _p: "f" * 32
    eng_mod.scan_token_in_memory = lambda _imgs=(): ""
    _dt.find_valid_token_from_home = lambda status=None: ""
    try:
        ok = await eng.ensure_http()
    finally:
        eng_mod.NewsApi = orig_api
        eng_mod.remembered_token = orig_remember
        eng_mod.scan_token_in_memory = orig_scan
        _dt.find_valid_token_from_home = orig_find

    after = prod.read_bytes() if prod.is_file() else None
    check(ok is True, "认证成功")
    check(before == after, "生产 state.json 字节未变（未被假 token 污染）")


async def case_ssl_pem_present() -> None:
    """打包资源里必须带 codex-rejected-cas.pem。

    2.1.0 的真实故障：定制版 Python 的 ssl.SSLContext.__new__ 会强制加载
    这个 pem，onefile 没打包它 → 任何 https 请求都 FileNotFoundError
    （报 [Errno 2]），新闻站全不通，用户看到"用不了"。
    """
    print("\n[7] SSL 证书文件兜底：pem 必须在打包资源里")
    import tbeplus.newsapi as na
    from tbeplus.config import APP_DIR

    pem = APP_DIR / "assets" / "codex-rejected-cas.pem"
    check(pem.is_file(), f"assets/codex-rejected-cas.pem 存在（{pem}）")
    check(hasattr(na, "ensure_ssl_pem"), "newsapi.ensure_ssl_pem 存在")
    try:
        na.ensure_ssl_pem()
        check(True, "ensure_ssl_pem 调用无异常")
    except Exception as exc:  # noqa: BLE001
        check(False, f"ensure_ssl_pem 抛异常：{exc}")
    # 打包脚本必须引用它
    build = (APP_DIR / "build_exe.py")
    if build.is_file():
        src = build.read_text(encoding="utf-8")
        check("codex-rejected-cas.pem" in src,
              "build_exe.py 会把它打进 exe 根目录")


async def main() -> int:
    await case_ok()
    await case_expired()
    await case_rejected()
    await case_unknown_fallback()
    await case_token_expired_early()
    await case_no_prod_state_pollution()
    await case_ssl_pem_present()
    print("\n" + "=" * 52)
    if FAILS:
        print(f"[FAIL] {len(FAILS)} 项未通过")
        return 1
    print("[PASS] 接口点赞流水线全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
