"""统一排序/展示口径 importance 的回归测试（P4.2，2026-12）。

背景：快照里并存两套互不相干的分数 ——
  - `hotness_score`（0-1000，来源站内热度）：「热门」排序按它排；
  - `signal_score`（0-100，5 维加权）：卡片右上角显示的数字、精选挑选依据。
实测 912 条上两者 Pearson r=0.459、Top20 仅重合 3 条，用户看到的分数和列表
顺序对不上。现在统一为 importance = 0.6×signal + 0.4×min(100, hotness/10)，
前端排序、卡片分数、精选、SSR 预渲染全部只认这一个字段。
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.models import RawItem  # noqa: E402
from core.output import build_latest_payloads  # noqa: E402
from core.pipeline import main_pipeline as mp  # noqa: E402
from core.utils import add_importance_scores, compute_importance  # noqa: E402
from scripts.build_feeds import _select_hot_items  # noqa: E402

UTC = timezone.utc
APP_JS = ROOT / "assets" / "app.js"


class ComputeImportanceTests(unittest.TestCase):
    def test_formula(self):
        # 0.6×80 + 0.4×(500/10) = 48 + 20 = 68
        self.assertEqual(compute_importance(80, 500), 68)
        # 0.6×60 + 0.4×0 = 36
        self.assertEqual(compute_importance(60, 0), 36)
        # 0.6×0 + 0.4×100 = 40（GitHub 热榜满分）
        self.assertEqual(compute_importance(0, 1000), 40)

    def test_missing_values_default_to_zero(self):
        self.assertEqual(compute_importance(None, None), 0)
        self.assertEqual(compute_importance("", ""), 0)
        self.assertEqual(compute_importance("bad", "bad"), 0)

    def test_both_terms_are_clamped_to_100(self):
        self.assertEqual(compute_importance(200, 99999), 100)
        self.assertEqual(compute_importance(-50, -10), 0)

    def test_add_importance_scores_writes_field(self):
        items = [{"signal_score": 80, "hotness_score": 500}, {"hotness_score": 350}]
        add_importance_scores(items)
        self.assertEqual(items[0]["importance_score"], 68)
        self.assertEqual(items[1]["importance_score"], 14)


class FrontendContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = APP_JS.read_text(encoding="utf-8")

    def test_hot_sort_uses_importance_score(self):
        self.assertIn("importance_score", self.js, "前端「热门」排序必须用统一口径")
        block = self.js.split('if (state.sortBy === "hot" || state.category', 1)[1][:900]
        self.assertIn("importance_score", block, "热门排序分支未读 importance_score")

    def test_card_score_uses_importance_score(self):
        block = self.js.split("card-score span:last-child", 1)[1][:600]
        self.assertIn("importance_score", block, "卡片分数必须与排序同源")

    def test_fallback_hot_rows_use_importance_score(self):
        block = self.js.split("function articleRows", 1)[1][:1200]
        self.assertIn("importance_score", block)
        self.assertLess(
            block.index("importance_score"),
            block.index("signal_score"),
            "importance_score 必须优先于 signal_score 兜底",
        )


class SelectHotItemsTests(unittest.TestCase):
    def test_tie_break_prefers_importance_score(self):
        items = [
            {"title": "a", "signal_level": "A", "signal_score": 60, "importance_score": 65},
            {"title": "b", "signal_level": "A", "signal_score": 50, "importance_score": 70},
        ]
        picked = _select_hot_items(items, 1)
        self.assertEqual(picked[0]["title"], "b", "同级别应按 importance_score 降序")

    def test_falls_back_to_signal_score_when_importance_missing(self):
        items = [
            {"title": "a", "signal_level": "A", "signal_score": 60},
            {"title": "b", "signal_level": "A", "signal_score": 50},
        ]
        self.assertEqual(_select_hot_items(items, 1)[0]["title"], "a")


class PayloadTests(unittest.TestCase):
    def test_importance_score_survives_payload_slimming(self):
        item = {
            "site_id": "official_ai", "site_name": "Official", "source": "Blog",
            "title": "AI News", "title_zh": "AI 新闻", "title_en": "AI News",
            "url": "https://example.com/1", "published_at": "2026-12-15T10:00:00Z",
            "first_seen_at": "2026-12-15T10:05:00Z", "description": "d",
            "category": "AI", "tags": ["模型发布"], "hotness_score": 350,
            "hotness_raw": "", "signal_score": 60.0, "signal_level": "B",
            "importance_score": 50, "recommendation_reason": "值得扫一眼",
        }
        payload = {
            "generated_at": "2026-12-15T14:00:00Z", "window_hours": 24,
            "topic_filter": "ai_tech_robotics", "total_items": 1,
            "items_ai": [dict(item)], "items": [dict(item)], "items_all": [dict(item)],
            "hot_events": [], "site_stats": [],
        }
        slim, all_payload = build_latest_payloads(payload)
        self.assertEqual(slim["items_ai"][0]["importance_score"], 50)
        self.assertEqual(all_payload["items_all"][0]["importance_score"], 50)


class PipelineImportanceTests(unittest.TestCase):
    def test_pipeline_writes_importance_for_every_item(self):
        now = datetime.now(UTC)
        raws = [
            RawItem("src", "Test", "Test", title, f"https://a.test/{i}",
                    now - timedelta(minutes=5), {}, description="A long description about AI.")
            for i, title in enumerate([
                "OpenAI Releases GPT-6",
                "Anthropic Ships Claude 5",
                "Google DeepMind AI Research Update",
                "Meta Open-Sources New AI Model",
            ])
        ]

        def fake_translate(items_ai, items_all, session, cache, max_new_translations):
            return items_ai, items_all, dict(cache)

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            with patch.object(mp, "collect_all", lambda s, n, **k: (list(raws), [])), \
                    patch.object(mp, "add_bilingual_fields", fake_translate), \
                    patch.object(mp, "load_archive", lambda path: {}), \
                    patch.object(mp, "load_title_zh_cache", lambda path: {}), \
                    patch.object(mp, "safeguard_title_zh_cache", lambda *a, **k: None), \
                    patch.object(mp, "fetch_waytoagi_recent_7d", lambda *a, **k: {"count_7d": 0}), \
                    patch.object(mp, "maybe_send_news_notification", lambda items: True):
                pipeline = mp.Pipeline({
                    "signal_score_enabled": True,
                    "ai_tldr_enabled": False,
                    "trend_engine_enabled": False,
                })
                result = pipeline.run(output_dir=str(out_dir))
            self.assertTrue(result["success"], result)
            payload = json.loads((out_dir / "latest-24h.json").read_text(encoding="utf-8"))
        items = payload["items_ai"]
        self.assertTrue(items)
        for it in items:
            self.assertIn("importance_score", it, "每条记录都必须带 importance_score")
            expected = compute_importance(it.get("signal_score"), it.get("hotness_score"))
            self.assertEqual(it["importance_score"], expected)
            self.assertTrue(0 <= it["importance_score"] <= 100)


if __name__ == "__main__":
    unittest.main()
