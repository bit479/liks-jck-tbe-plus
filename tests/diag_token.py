#!/usr/bin/env python
"""token 连接诊断：候选来源、有效性与 addDigg 返回码。

    python tests/diag_token.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tbeplus import dingtalk, newsapi  # noqa: E402
from tbeplus.config import APP_DIR  # noqa: E402


def main() -> int:
    print("1) state.json 缓存 token")
    cached = newsapi.remembered_token(APP_DIR / "state.json")
    print("   ", (cached[:6] + "…" + cached[-4:]) if cached else "(空)")

    print("2) 客户端进程")
    pids = dingtalk.home_pids()
    print("    TBeHome.exe PIDs:", pids or "(未运行)")

    print("3) 内存候选 token（全部，不再只取出现最多的一个）")
    tokens = dingtalk.tokens_from_home() if pids else []
    print(f"    候选 {len(tokens)} 个")

    print("4) 逐个校验（并发）")
    valid = ""
    for token in tokens:
        try:
            state = newsapi.NewsApi(token, timeout=12).check_login()
        except Exception as exc:  # noqa: BLE001
            state = f"err:{exc}"
        print(f"    {token[:6]}…{token[-4:]}  -> {state}")
        if state == "ok" and not valid:
            valid = token
    if cached and cached not in tokens:
        print(f"    [缓存] {cached[:6]}…{cached[-4:]} -> "
              f"{newsapi.NewsApi(cached, timeout=12).check_login()}")

    print("5) 结论")
    if valid:
        print("    有可用 token：", valid[:6] + "…" + valid[-4:])
        return 0
    if tokens:
        print("    客户端里有 token，但全部被服务端判定为「登录超时」。")
        print("    这是登录态过期，不是网络问题。请在客户端重新登录，")
        print("    或从浏览器/抓包复制新的 tbea_art_token 手动填入。")
    else:
        print("    客户端里没读到 token：请先登录客户端并打开「新闻资讯」，")
        print("    或手动粘贴 tbea_art_token。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
