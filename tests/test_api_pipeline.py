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


def make_engine(api) -> LikeEngine:
    cfg = Config()
    cfg.api_mode = True
    cfg.api_read_state = True
    cfg.api_verify = False
    cfg.api_concurrency = 4
    cfg.api_rate = 0
    eng = LikeEngine(cfg, log=lambda _m: None)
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


async def main() -> int:
    await case_ok()
    await case_expired()
    await case_rejected()
    print("\n" + "=" * 52)
    if FAILS:
        print(f"[FAIL] {len(FAILS)} 项未通过")
        return 1
    print("[PASS] 接口点赞流水线全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
