#!/usr/bin/env python3
"""V3 AI News Radar — CLI entry point.
Delegates to core.pipeline.main_pipeline.Pipeline for backward compatibility.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path as _Path

# Ensure project root is on sys.path
_project_root = str(_Path(__file__).resolve().parent.parent)
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from core.pipeline.main_pipeline import main

if __name__ == "__main__":
    code = main()
    # 流水线已经跑完并写完产物，绝不能让「被超时的后台抓取线程」拖住进程退出。
    #
    # collect_all 用 daemon 线程做硬超时，但 fetcher 内部还会用
    # concurrent.futures.ThreadPoolExecutor（rss_fetcher/github_fetcher/opml），
    # 而 concurrent.futures 的 atexit 钩子会 join 所有工作线程。实测（run
    # 49314701272）：official_ai 在 90s 被判定超时后仍在后台重试，流水线于
    # 14:59:18 完成，进程却一直等到 15:03:14 才退出 —— 白等 236 秒，
    # 而这 236 秒完全不影响任何已写出的数据。
    #
    # 所以这里显式 flush 后用 os._exit：退出码仍由 main() 决定，只是不再等
    # 那些已经失去意义的僵尸线程。
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        os._exit(int(code) if isinstance(code, int) else (0 if code else 1))
