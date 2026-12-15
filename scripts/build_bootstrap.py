#!/usr/bin/env python3
"""Build the first-screen bootstrap payload from data/latest-24h.json.

为什么需要它
------------
移动端首屏以前直接 fetch 整份 `latest-24h.json`：2026-12 实测 912 条时
raw 1000 KB / gzip 177 KB，而首屏只渲染前 50 条（BATCH_SIZE=50）。
bootstrap.json 只带「渲染第一屏需要的全部东西」：
  - 全部顶层元信息（generated_at / site_stats / hot_events / totals / ...）
  - items_ai 的前 N 条（与完整快照同序，默认 50 条 = 首屏第一批）
  - bootstrap=true + full_data_url，前端据此在首屏渲染后后台 hydrate 完整快照

用法：
    python scripts/build_bootstrap.py --data data/latest-24h.json \
        --out data/bootstrap.json --top 50
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

DEFAULT_TOP = 50
# 前端热点榜只渲染前 15 条（app.js HOT_ROW_LIMIT），带 20 条留出余量。
HOT_EVENTS_KEEP = 20
# 超过这个大小说明分包失效（例如 hot_events 或单条 description 异常膨胀）
SIZE_WARN_BYTES = 60 * 1024


def build_bootstrap(payload: dict[str, Any], top: int = DEFAULT_TOP) -> dict[str, Any]:
    items = payload.get("items_ai") or payload.get("items") or []
    boot: dict[str, Any] = {
        k: v
        for k, v in payload.items()
        if k not in ("items_ai", "items", "items_all")
    }
    boot["bootstrap"] = True
    boot["full_data_url"] = "data/latest-24h.json"
    boot["items_ai"] = items[: max(0, top)]
    boot["items_ai_partial"] = len(items) > len(boot["items_ai"])
    hot_events = boot.get("hot_events")
    if isinstance(hot_events, list) and len(hot_events) > HOT_EVENTS_KEEP:
        boot["hot_events"] = hot_events[:HOT_EVENTS_KEEP]
    return boot


def main() -> int:
    ap = argparse.ArgumentParser(description="Build bootstrap.json for first paint")
    ap.add_argument("--data", default="data/latest-24h.json")
    ap.add_argument("--out", default="data/bootstrap.json")
    ap.add_argument("--top", type=int, default=DEFAULT_TOP)
    args = ap.parse_args()

    src = Path(args.data)
    if not src.exists():
        raise SystemExit(f"missing input: {src}")
    payload = json.loads(src.read_text(encoding="utf-8"))
    boot = build_bootstrap(payload, args.top)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(boot, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    size = out.stat().st_size
    total = len(payload.get("items_ai") or payload.get("items") or [])
    print(
        f"[bootstrap] {len(boot['items_ai'])}/{total} items, "
        f"{size / 1024:.1f} KB -> {out}"
    )
    if size > SIZE_WARN_BYTES:
        print(
            f"::warning::bootstrap.json is {size / 1024:.1f} KB (> "
            f"{SIZE_WARN_BYTES / 1024:.0f} KB); first-screen split is ineffective"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
