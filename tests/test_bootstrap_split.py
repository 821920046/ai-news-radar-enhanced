"""首屏分包（bootstrap.json）与 payload 字段瘦身回归（P3.3，2026-12）。

背景：official_ai 源恢复后 items_ai 从 543 涨到 912 条，latest-24h.json 变成
raw 1000 KB / gzip 177 KB，而移动端首屏只渲染前 50 条。拆出 bootstrap.json
（第一屏 50 条 + hot_events + stats）后首屏体积降到 ~20 KB gzip 级别，
完整快照由前端后台 hydrate；同时把快照里零消费方的 meta 字段与重复的
title_en 去掉。
"""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.output import build_latest_payloads  # noqa: E402
from scripts.build_bootstrap import build_bootstrap  # noqa: E402


def _item(i: int, **over):
    item = {
        "site_id": "official_ai", "site_name": "Official AI Updates",
        "source": "Google AI Blog",
        "title": f"AI announcement number {i}",
        "title_zh": f"AI 公告第 {i} 条",
        "title_en": f"AI announcement number {i}",
        "url": f"https://example.com/{i}",
        "published_at": "2026-12-15T10:00:00Z",
        "first_seen_at": "2026-12-15T10:05:00Z",
        "description": "A description that is reasonably long for payload size testing. " * 2,
        "meta": {"feed_url": "https://example.com/rss", "image_url": "https://example.com/x.webp"},
        "category": "AI", "tags": ["模型发布"],
        "hotness_score": 100 - i, "hotness_raw": "",
        "recommendation_reason": "值得扫一眼",
    }
    item.update(over)
    return item


def _payload(n: int = 500):
    items = [_item(i) for i in range(n)]
    return {
        "generated_at": "2026-12-15T14:00:00Z",
        "window_hours": 24,
        "topic_filter": "ai_tech_robotics",
        "total_items": n,
        "total_items_all_mode": n * 2,
        "items_ai": items,
        "hot_events": [{"topic": "模型发布", "heat": 39.1, "title": "事件"}] * 10,
        "site_stats": [{"site_id": "official_ai", "count": n}],
    }


def test_bootstrap_contains_only_first_screen_and_metadata():
    payload = _payload(500)
    boot = build_bootstrap(payload, top=50)
    assert boot["bootstrap"] is True
    assert boot["full_data_url"] == "data/latest-24h.json"
    assert boot["items_ai_partial"] is True
    assert len(boot["items_ai"]) == 50
    # 前 50 条必须与完整快照同序（前端 hydrate 前先渲染它们）
    assert [it["url"] for it in boot["items_ai"]] == [
        it["url"] for it in payload["items_ai"][:50]
    ]
    # 元信息完整保留
    assert boot["generated_at"] == payload["generated_at"]
    assert boot["total_items"] == 500
    assert boot["hot_events"] == payload["hot_events"]
    assert "items_all" not in boot


def test_bootstrap_is_far_smaller_than_full_payload():
    payload = _payload(500)
    full_raw = json.dumps(payload, ensure_ascii=False).encode()
    boot = build_bootstrap(payload, top=50)
    boot_raw = json.dumps(boot, ensure_ascii=False).encode()
    assert len(boot_raw) < len(full_raw) * 0.25, "分包应显著小于完整快照"
    assert len(gzip.compress(boot_raw)) < len(gzip.compress(full_raw)) * 0.25


def test_bootstrap_marks_complete_when_fewer_items_than_top():
    payload = _payload(10)
    boot = build_bootstrap(payload, top=50)
    assert boot["items_ai_partial"] is False
    assert len(boot["items_ai"]) == 10


def test_build_bootstrap_script_writes_valid_json(tmp_path):
    data = tmp_path / "latest-24h.json"
    out = tmp_path / "bootstrap.json"
    data.write_text(json.dumps(_payload(120), ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "build_bootstrap.py"),
         "--data", str(data), "--out", str(out), "--top", "50"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    boot = json.loads(out.read_text(encoding="utf-8"))
    assert len(boot["items_ai"]) == 50
    assert boot["bootstrap"] is True


def test_frontend_loads_bootstrap_then_hydrates_full_data():
    app = (ROOT / "assets" / "app.js").read_text(encoding="utf-8")
    assert "./data/bootstrap.json" in app, "首屏必须优先请求分包"
    assert "hydrateFullNewsData" in app, "分包之后必须后台 hydrate 完整快照"
    assert "data/latest-24h.json" in app, "分包缺失时应回退完整快照"
    # title_en 置空后前端必须能用 title 兜底英文副标题
    assert "item.title_en || (item.title && item.title !== item.title_zh ? item.title" in app


def test_workflow_builds_copies_and_purges_bootstrap():
    wf = (ROOT / ".github" / "workflows" / "update-news.yml").read_text(encoding="utf-8")
    assert "scripts/build_bootstrap.py" in wf, "构建作业未生成首屏分包"
    assert "bootstrap.json" in wf.split("Assemble site", 1)[1], "分包未被打包进 _site"
    purge_block = wf.split("Purge Cloudflare", 1)[1].split("Verify the live site", 1)[0]
    assert "data/bootstrap.json" in purge_block, "verify 未清除分包边缘缓存"


def test_payload_strips_unused_meta_and_duplicate_title_en():
    items = [_item(1), _item(2, meta={"stars_today": 12, "total_stars": 340,
                                      "feed_url": "https://example.com/feed"})]
    slim, all_payload = build_latest_payloads({
        "generated_at": "2026-12-15T14:00:00Z", "window_hours": 24,
        "topic_filter": "ai_tech_robotics", "total_items": 2,
        "total_items_ai_raw": 2, "total_items_raw": 2, "total_items_all_mode": 2,
        "items": items, "items_ai": items, "items_all": list(items),
        "hot_events": [], "site_stats": [],
    })
    first, second = slim["items_ai"]
    # meta 只剩前端读取的 stars 字段；没有 stars 的条目整个 meta 被移除
    assert "meta" not in first
    assert second["meta"] == {"stars_today": 12, "total_stars": 340}
    # title_en 与 title 相同时置空（前端用 title 兜底英文副标题）
    assert first["title_en"] is None
    assert first["title"] == "AI announcement number 1"
    # all 模式同样瘦身
    assert "meta" not in all_payload["items_all"][0]
