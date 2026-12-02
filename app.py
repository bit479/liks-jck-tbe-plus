#!/usr/bin/env python
"""图形界面入口：双击「启动.bat」跑的就是这个。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _selftest() -> int:
    """`exe --selftest`：不建窗口，把关键路径写进 exe 同目录的 selftest.log。

    打包成 --windowed 后没有 stdout，这是交付后唯一能远程确认
    "配置目录在哪、图标资源在不在、tkinter 有没有打进去" 的办法。
    """
    import tkinter  # noqa: F401

    from tbeplus import __version__
    from tbeplus.app_icon import ICON_PATH
    from tbeplus.config import APP_DIR, CONFIG_FILE

    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) \
        else Path(__file__).resolve().parent
    lines = [
        f"version      = {__version__}",
        f"frozen       = {bool(getattr(sys, 'frozen', False))}",
        f"executable   = {sys.executable}",
        f"APP_DIR      = {APP_DIR}",
        f"CONFIG_FILE  = {CONFIG_FILE}  (exists={CONFIG_FILE.exists()})",
        f"ICON         = {ICON_PATH}  (exists={ICON_PATH.exists()})",
        f"tkinter      = {tkinter.TkVersion}",
        f"config_json  = {'找到' if CONFIG_FILE.exists() else '无（用默认值）'}",
    ]
    # 网络自检：把 api_base 与真实请求结果写出来。
    # 之前出现过 urlopen 报 [Errno 2] No such file or directory——
    # 那是 URL 不以 http 开头（base 为空）时的特征，必须能远程看出来。
    try:
        from tbeplus.config import load_config
        from tbeplus.newsapi import NewsApi
        cfg = load_config()
        lines.append(f"api_base     = {cfg.api_base!r}")
        lines.append(f"http_mode    = {cfg.http_mode}")
        api = NewsApi("", cfg.api_base, timeout=30)
        lines.append(f"request_url  = {api.base}/article/lists")
        try:
            items, count = api.list_page("", 1, 1)
            lines.append(f"list_probe   = OK count={count} items={len(items)}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"list_probe   = FAIL {type(exc).__name__}: {exc}")
            import traceback as _tb
            lines.append("--- traceback ---")
            lines.append(_tb.format_exc())
            # 直接打最底层的原因
            lines.append(f"--- ssl/proxy 环境 ---")
            import os as _os
            for k in ("SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
                      "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                if _os.environ.get(k):
                    lines.append(f"  {k}={_os.environ.get(k)}")
            try:
                import ssl as _ssl
                lines.append(f"  ssl.OPENSSL_VERSION={_ssl.OPENSSL_VERSION}")
                lines.append(f"  default_verify_paths={_ssl.get_default_verify_paths()}")
            except Exception as exc2:  # noqa: BLE001
                lines.append(f"  ssl 导入失败: {type(exc2).__name__}: {exc2}")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"net_selftest = EXC {type(exc).__name__}: {exc}")
    out = base / "selftest.log"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # onefile + windowed 下，导入过 tkinter 后正常 return 偶尔会卡在解释器清理；
    # 自检只写一个日志，直接退出最稳（PyInstaller 的临时目录留给系统清理）。
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def _onepass() -> int:
    """`exe --onepass [--real]`：无界面跑一次，把结果写 onepass.log。

    交付诊断用：能在 exe 真实环境里验证"认证 + 取列表 + 处理文章"整条链路，
    不用建窗口、不用人点。默认 dry-run（不真点赞），加 --real 才真点。
    """
    import asyncio
    import traceback

    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) \
        else Path(__file__).resolve().parent
    lines: list[str] = []
    add = lines.append
    real = "--real" in sys.argv
    add(f"mode         = {'real' if real else 'dry-run'}")
    try:
        from tbeplus.config import load_config
        from tbeplus.engine import LikeEngine, summarize

        cfg = load_config()
        cfg.portal_cards = []
        cfg.dingtalk_news = True
        cfg.skip_session_by_default = True
        lim = 3
        for arg in sys.argv:
            if arg.startswith("--since="):
                cfg.filter_since = arg.split("=", 1)[1]
                add(f"filter_since = {cfg.filter_since}")
            elif arg.startswith("--limit="):
                lim = int(arg.split("=", 1)[1])
        add(f"limit        = {lim}")
        add(f"api_base     = {cfg.api_base!r}")
        add(f"state.json   = {(Path(base) / 'state.json').exists()}")

        async def run() -> None:
            log = add
            eng = LikeEngine(cfg, dry_run=not real, log=log)
            ok = await eng.ensure_http()
            add(f"ensure_http  = {ok}  source={eng._token_source}")
            if not ok:
                return
            result = await eng.run(limit=lim)
            add("--- summary ---")
            add(summarize(result))

        asyncio.run(run())
    except Exception:  # noqa: BLE001
        add("EXC:")
        add(traceback.format_exc())
    out = base / "onepass.log"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def main() -> int:
    if "--selftest" in sys.argv:
        return _selftest()
    if "--onepass" in sys.argv:
        return _onepass()

    # 图形界面要 tkinter。绝大多数官方 Python 都自带，个别精简版没有。
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print()
        print("  你的 Python 里没有图形界面组件（tkinter），打不开窗口。")
        print()
        print("  两个办法：")
        print("    1) 双击「命令行.bat」用命令行模式，功能完全一样；")
        print("    2) 或者到 https://www.python.org/downloads/ 重装一次官方版本，")
        print("       tkinter 是默认勾选的。")
        print()
        input("  按回车退出…")
        return 1

    from tbeplus.ui import run_ui

    run_ui()
    return 0


if __name__ == "__main__":
    sys.exit(main())
