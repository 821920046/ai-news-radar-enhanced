"""标题规范化回归（2026-12）：上游把整期正文塞进 `title` 时的防御。

实测现象：BestBlogs 的 newsletter API 把整期正文放进 `title` 字段，7 条 Issue
的标题各 5–6 KB（合计 ~39 KB）。后果是首屏分包 bootstrap.json 被撑到 166 KB
（gzip 43.7 KB，目标 <60 KB raw），翻译配额被拿去翻 6 KB 的"标题"，前端卡片
标题一屏塞不下。

这里钉住四层防御：
  1. `clean_title` 的硬上限（任何来源都不会再产出 KB 级标题）；
  2. BestBlogs 解析器把「期号 + 日期 + 标题 + 站点 + · Newsletter + 正文」
     拆成（真正的标题, 正文摘要）；
  3. 历史归档里已存的长标题记录会被迁移并重算 item_id（否则新旧主键并存，
     同一期 newsletter 会在列表里重复出现）；
  4. 首屏分包只带前端真正会渲染的 hot_events（前 20 条，前端只画 15 条）。
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.fetch.newsletters import parse_bestblogs_issue  # noqa: E402
from core.models import RawItem  # noqa: E402
from core.pipeline import main_pipeline as mp  # noqa: E402
from core.utils import clean_title, make_item_id  # noqa: E402
from scripts.build_bootstrap import HOT_EVENTS_KEEP, build_bootstrap  # noqa: E402

UTC = timezone.utc


class CleanTitleTests(unittest.TestCase):
    def test_short_title_untouched(self):
        self.assertEqual(clean_title("OpenAI Releases GPT-6"), "OpenAI Releases GPT-6")

    def test_whitespace_and_html_collapsed(self):
        self.assertEqual(clean_title("  <b>Hello</b>\n\n  world  "), "Hello world")

    def test_long_title_is_capped(self):
        title = clean_title("word " * 2000)
        self.assertLessEqual(len(title), 201, f"标题必须被截断，实际 {len(title)} 字符")
        self.assertTrue(title.endswith("…"))

    def test_long_title_breaks_at_sentence_boundary(self):
        sentence = "This is a complete sentence. "
        title = clean_title(sentence * 40)
        self.assertTrue(
            title.endswith(".") or title.endswith("…"),
            f"应在句界截断，实际结尾：{title[-20:]!r}",
        )
        self.assertGreater(len(title), 100, "不应截得过短（至少保留一半长度）")


class BestBlogsTitleTests(unittest.TestCase):
    BLOB = (
        "Issue 116 10-09 BestBlogs.dev Issue #116: Co-evolution BestBlogs .dev "
        "· Newsletter 10-09 Hey there! Welcome to BestBlogs.dev Issue #116. "
        + "body text " * 600
    )

    def test_extracts_issue_title_and_body(self):
        title, desc = parse_bestblogs_issue(self.BLOB)
        self.assertEqual(title, "BestBlogs.dev Issue #116: Co-evolution")
        self.assertTrue(desc.startswith("Hey there!"), f"正文摘要应以正文开头：{desc[:40]!r}")
        self.assertLessEqual(len(desc), 210)

    def test_plain_title_passthrough(self):
        title, desc = parse_bestblogs_issue("BestBlogs.dev Issue #1: Hello World")
        self.assertEqual(title, "BestBlogs.dev Issue #1: Hello World")
        self.assertEqual(desc, "")

    def test_blob_without_marker_is_capped(self):
        title, desc = parse_bestblogs_issue("x" * 6000)
        self.assertLessEqual(len(title), 201)
        self.assertEqual(desc, "")


class ArchiveMigrationTests(unittest.TestCase):
    def test_long_title_archive_record_is_rekeyed(self):
        long_title = "Issue 1 " + "blob " * 1000
        old_id = make_item_id("bestblogs", "Weekly Newsletter", long_title, "https://example.com/n#1")
        archive = {
            old_id: {
                "id": old_id,
                "site_id": "bestblogs",
                "site_name": "BestBlogs",
                "source": "Weekly Newsletter",
                "title": long_title,
                "url": "https://example.com/n#1",
                "first_seen_at": "2026-12-15T10:00:00Z",
                "last_seen_at": "2026-12-15T10:00:00Z",
            }
        }
        migrated = mp._migrate_archive_titles(archive)
        self.assertEqual(migrated, 1)
        self.assertEqual(len(archive), 1)
        rec = next(iter(archive.values()))
        self.assertLessEqual(len(rec["title"]), 201)
        expected_id = make_item_id(
            "bestblogs", "Weekly Newsletter", rec["title"], "https://example.com/n#1"
        )
        self.assertEqual(rec["id"], expected_id)
        self.assertIn(expected_id, archive)

    def test_short_title_record_untouched(self):
        title = "OpenAI Releases GPT-6"
        item_id = make_item_id("src", "Test", title, "https://example.com/1")
        archive = {item_id: {"id": item_id, "site_id": "src", "source": "Test",
                             "title": title, "url": "https://example.com/1"}}
        self.assertEqual(mp._migrate_archive_titles(archive), 0)
        self.assertEqual(list(archive.keys()), [item_id])


class BootstrapHotEventsTests(unittest.TestCase):
    def test_hot_events_trimmed_to_rendered_window(self):
        payload = {
            "generated_at": "2026-12-15T14:00:00Z",
            "items_ai": [{"url": f"https://e.test/{i}"} for i in range(100)],
            "hot_events": [{"title": f"事件 {i}"} for i in range(36)],
        }
        boot = build_bootstrap(payload, top=50)
        self.assertEqual(len(boot["hot_events"]), HOT_EVENTS_KEEP)
        self.assertEqual(boot["hot_events"][0]["title"], "事件 0")
        # 不足上限时不补也不截
        payload["hot_events"] = payload["hot_events"][:5]
        self.assertEqual(len(build_bootstrap(payload, top=50)["hot_events"]), 5)


class PipelineTitleCapTests(unittest.TestCase):
    def test_pipeline_caps_upstream_title_blob(self):
        long_title = "BestBlogs.dev Issue #116: AI Co-evolution " + "body " * 1200
        raws = [
            RawItem("bestblogs", "BestBlogs", "Weekly Newsletter", long_title,
                    "https://example.com/issue116", datetime.now(UTC) - timedelta(minutes=5), {}),
            RawItem("src", "Test Source", "Test", "OpenAI Releases GPT-6",
                    "https://a.test/1", datetime.now(UTC) - timedelta(minutes=5), {}),
            RawItem("src", "Test Source", "Test", "Anthropic Ships Claude 5",
                    "https://b.test/2", datetime.now(UTC) - timedelta(minutes=5), {}),
            RawItem("src", "Test Source", "Test", "Google DeepMind Solves Protein Folding",
                    "https://c.test/3", datetime.now(UTC) - timedelta(minutes=5), {}),
            RawItem("src", "Test Source", "Test", "Meta Open-Sources New AI Model",
                    "https://d.test/4", datetime.now(UTC) - timedelta(minutes=5), {}),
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
                    "signal_score_enabled": False,
                    "ai_tldr_enabled": False,
                    "trend_engine_enabled": False,
                })
                result = pipeline.run(output_dir=str(out_dir))
            self.assertTrue(result["success"], result)
            payload = json.loads((out_dir / "latest-24h.json").read_text(encoding="utf-8"))
        titles = [it.get("title") or "" for it in payload["items_ai"]]
        self.assertTrue(any("Co-evolution" in t for t in titles), f"条目丢失：{titles}")
        for t in titles:
            self.assertLessEqual(len(t), 201, f"快照里仍有超长标题（{len(t)} 字符）")
