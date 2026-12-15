"""Main Pipeline: V3 AI Intelligence System orchestrator.

Replaces the procedural update_news.py with a class-based pipeline
that integrates Signal Score 2.0, Trend Engine, and Multi-Agent reporting.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.models import SH_TZ, UTC, WAYTOAGI_DEFAULT, RawItem
from core.logging_config import setup_logging
from core.utils import (
    add_hotness_scores,
    add_importance_scores,
    atomic_write_text,
    clean_title,
    create_session,
    event_time,
    iso,
    make_item_id,
    maybe_fix_mojibake,
    normalize_url,
    parse_iso,
    utc_now,
)
from core.normalize.normalizer import (
    classify_item,
    classify_tags,
    is_ai_related_record,
    normalize_source_for_display,
    sanitize_public_payload,
)
from core.dedup.deduplicator import (
    dedupe_items_by_title_url,
    is_hubtoday_placeholder_title,
    normalize_aihubtoday_records,
)
from core.normalize.translator import (
    DESC_CACHE_PREFIX,
    add_bilingual_fields,
    load_title_zh_cache,
    safeguard_title_zh_cache,
)
from core.archive import load_archive
from core.output import build_latest_payloads
from core.recommend import enrich_recommendation_fields
from core.fetch import collect_all
from core.fetch.opml import fetch_opml_rss
from core.fetch.waytoagi import fetch_waytoagi_recent_7d
from core.agents.analyst_agent import (
    TLDR_CACHE_FILENAME,
    apply_tldr_cache,
    load_tldr_cache,
    process_items_with_ai,
    save_tldr_cache,
    update_tldr_cache,
)
from core.notifier import maybe_send_news_notification

logger = logging.getLogger(__name__)


def _migrate_archive_titles(archive: dict[str, dict]) -> int:
    """把归档里超长/带 HTML 的标题就地规范化，并重算 item_id 主键。

    历史归档里已经存了 7 条 BestBlogs 的 6 KB 标题记录。若不迁移主键，
    下一次抓到同一条（标题已被 clean_title 截断）会算出新的 item_id，
    于是新旧两条同时留在 24h 窗口里 —— 列表里出现同一期 newsletter 的重复项。
    """
    migrated = 0
    for old_id in list(archive.keys()):
        rec = archive.get(old_id)
        if not isinstance(rec, dict):
            continue
        raw_title = str(rec.get("title") or "")
        cleaned = clean_title(maybe_fix_mojibake(raw_title))
        if cleaned == raw_title:
            continue
        rec["title"] = cleaned
        new_id = make_item_id(
            str(rec.get("site_id") or ""),
            str(rec.get("source") or ""),
            cleaned,
            str(rec.get("url") or ""),
        )
        if new_id == old_id:
            continue
        rec["id"] = new_id
        existing = archive.get(new_id)
        archive.pop(old_id, None)
        if existing is None or str(rec.get("last_seen_at") or "") > str(
            existing.get("last_seen_at") or ""
        ):
            archive[new_id] = rec
        migrated += 1
    return migrated


class Pipeline:
    """V3 AI Intelligence Pipeline — orchestrates all stages from fetch to report."""

    def __init__(self, config: dict | None = None):
        self.config = config or {}

        # Feature gates
        self.signal_score_enabled = self.config.get("signal_score_enabled", True)
        self.trend_engine_enabled = self.config.get("trend_engine_enabled", False)
        self.ai_tldr_enabled = self.config.get("ai_tldr_enabled", True)

        # Lazy-loaded engines
        self._signal_engine: Any = None
        self._trend_detector: Any = None
        self._editor_agent: Any = None
        self._critic_agent: Any = None

    # ── Lazy init helpers ────────────────────────────────────────────────

    def _get_signal_engine(self):
        if self._signal_engine is None:
            from core.signal_score.scorer import SignalScoreEngine
            self._signal_engine = SignalScoreEngine(self.config.get("signal_score"))
        return self._signal_engine

    def _get_trend_detector(self):
        if self._trend_detector is None:
            from core.trend_engine.trend_detector import TrendDetector
            cfg = dict(self.config.get("trend_engine") or {})
            # 趋势历史必须跟随 output_dir。其余状态（archive / 快照 / 翻译缓存）
            # 都以 output_dir 为准，只有它按 CWD（或 DATA_DIR）解析：换 output_dir
            # 的调用方（本地试跑、测试）会读写彼此的状态，冷启动判定也会失真。
            # 显式配置的 history_path 仍然优先。
            if not cfg.get("history_path") and getattr(self, "_output_path", None) is not None:
                cfg["history_path"] = str(self._output_path / "trend_history.json")
            self._trend_detector = TrendDetector(cfg)
        return self._trend_detector

    def _get_editor_agent(self):
        if self._editor_agent is None:
            from core.agents.editor_agent import EditorAgent
            self._editor_agent = EditorAgent(self.config.get("editor"))
        return self._editor_agent

    def _get_critic_agent(self):
        if self._critic_agent is None:
            from core.agents.critic_agent import CriticAgent
            self._critic_agent = CriticAgent(self.config.get("critic"))
        return self._critic_agent

    # ── Main pipeline ─────────────────────────────────────────────────────

    def run(
        self,
        *,
        output_dir: str = "data",
        window_hours: int = 24,
        archive_days: int = 3,
        translate_max_new: int = 80,
        rss_opml: str = "",
        rss_max_feeds: int = 0,
    ) -> dict[str, Any]:
        """Execute the full V3 pipeline and return a result summary."""
        setup_logging()
        # 供 _get_trend_detector 推导 trend_history 路径（必须跟随 output_dir）
        self._output_path = Path(output_dir)
        now = utc_now()
        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)

        # ── Stage 1: Fetch ────────────────────────────────────────────────
        logger.info("[Pipeline] Stage 1/7: Fetching from all sources...")
        fetch_started = time.monotonic()
        session = create_session()
        raw_items, statuses = collect_all(
            session, now, health_path=output_path / "fetch_health.json"
        )
        # OPML RSS (optional)
        rss_feed_statuses: list[dict] = []
        if rss_opml:
            opml_path = Path(rss_opml).expanduser()
            if opml_path.exists():
                rss_items, rss_summary, rss_feed_statuses = fetch_opml_rss(
                    now, opml_path, max_feeds=max(0, int(rss_max_feeds)), session=session,
                )
                raw_items.extend(rss_items)
                statuses.append(rss_summary)

        logger.info("[Pipeline] Fetched %d raw items from %d sources.", len(raw_items), len(statuses))
        fetch_elapsed = time.monotonic() - fetch_started
        if fetch_elapsed > 240:  # 4 分钟
            # 抓取阶段自己没有硬预算（靠各源的 timeout + OPML 的 RSS_FETCH_BUDGET_SECONDS），
            # 超过警戒线必须响一声：这一步变长会直接挤压后面每一步，最终撞上 job 的
            # 20 分钟步超时 —— 而被 kill 的步骤之后的所有步骤都会被 skip。
            logger.warning(
                "[Pipeline] Stage 1 抓取耗时 %.1f 秒（超过 4 分钟警戒线）："
                "可能有信源在反复超时，检查上面的 fetcher failed / retrying 日志。",
                fetch_elapsed,
            )

        # ── Stage 2: Normalize ─────────────────────────────────────────────
        logger.info("[Pipeline] Stage 2/7: Normalizing...")
        archive = load_archive(output_path / "archive.json")
        migrated_titles = _migrate_archive_titles(archive)
        if migrated_titles:
            logger.info(
                "[Pipeline] Normalized %d archive record title(s) and re-keyed them.",
                migrated_titles,
            )
        seen_this_run: set[str] = set()

        for raw in raw_items:
            # clean_title 是硬上限（200 字符）：上游把整篇正文塞进 title 时
            # （BestBlogs newsletter 实测 6 KB/条）在这里被截断，避免污染
            # 翻译配额、title_zh、以及最终快照体积。
            title = clean_title(raw.title)
            url = normalize_url(raw.url)
            if not title or not url or not url.startswith("http"):
                continue
            item_id = make_item_id(raw.site_id, raw.source, title, url)
            seen_this_run.add(item_id)
            raw_meta = raw.meta if isinstance(raw.meta, dict) else {}

            existing = archive.get(item_id)
            if existing is None:
                archive[item_id] = {
                    "id": item_id, "site_id": raw.site_id, "site_name": raw.site_name,
                    "source": raw.source, "title": title, "url": url,
                    "published_at": iso(raw.published_at),
                    "first_seen_at": iso(now), "last_seen_at": iso(now),
                    "description": raw.description or "", "meta": raw_meta,
                }
            else:
                existing["site_id"] = raw.site_id
                existing["site_name"] = raw.site_name
                existing["source"] = raw.source
                existing["title"] = title
                existing["url"] = url
                if raw.published_at:
                    if raw.site_id == "opmlrss" or not existing.get("published_at"):
                        existing["published_at"] = iso(raw.published_at)
                existing["last_seen_at"] = iso(now)
                if raw.description:
                    existing["description"] = raw.description or ""

        # Prune archive
        #
        # 注意 `or now` 这个兜底是错的，会让归档只增不减：
        # 若某条记录三个时间戳全部缺失或损坏，表达式退化为 `now`，
        # 而 `now >= keep_after` 恒为真 —— 于是这条永远无法被剔除。
        # 日积月累，归档会囤积大量无法解析、也永远不会再被匹配到的僵尸记录
        # （实测 pipeline-state 上就冻结着 24986 条，最旧超过 200 天）。
        #
        # 正确语义：时间戳全部不可用的记录无法证明自己「新鲜」，应视为陈旧而剔除。
        # 代价极低 —— 它只会导致该条目在下次抓到时被当作新条目重新入库。
        keep_after = now - timedelta(days=archive_days)
        pruned_archive: dict[str, dict] = {}
        dropped_unparsable = 0
        for k, v in archive.items():
            ts = (
                parse_iso(v.get("last_seen_at"))
                or parse_iso(v.get("published_at"))
                or parse_iso(v.get("first_seen_at"))
            )
            if ts is None:
                dropped_unparsable += 1
                continue
            if ts >= keep_after:
                pruned_archive[k] = v
        if dropped_unparsable:
            logger.info(
                "[Pipeline] Pruned %d archive records with unusable timestamps "
                "(previously retained forever).",
                dropped_unparsable,
            )
        archive = pruned_archive

        # 24h window
        window_start = now - timedelta(hours=window_hours)
        latest_all: list[dict] = []
        for rec in archive.values():
            ts = event_time(rec)
            if ts and ts >= window_start:
                normed = dict(rec)
                normed["title"] = clean_title(maybe_fix_mojibake(str(normed.get("title", ""))))
                normed["source"] = maybe_fix_mojibake(normalize_source_for_display(
                    str(normed.get("site_id", "")), str(normed.get("source", "")), str(normed.get("url", ""))))
                if str(normed.get("site_id", "")) == "aihubtoday" and is_hubtoday_placeholder_title(
                    str(normed.get("title", ""))):
                    continue
                latest_all.append(normed)

        latest_all = normalize_aihubtoday_records(latest_all)
        latest_all.sort(key=lambda x: event_time(x) or datetime.min.replace(tzinfo=UTC), reverse=True)

        # Classify + tag
        for rec in latest_all:
            rec["category"] = classify_item(rec)
            rec["tags"] = classify_tags(rec)

        # AI filter
        latest_ai = [r for r in latest_all if is_ai_related_record(r)]

        # ── Stage 3: Dedup + hotness（刻意放在翻译**之前**）────────────────
        # 顺序是性能问题：翻译每轮只翻 max_new_translations（默认 80）条新标题，
        # 而同一事件常被多个来源报道。先去重再翻译 = 每个独特事件只花 1 次配额；
        # 反过来（旧顺序）则 5 个来源花 5 次，其中 4 条会在紧接着的合并里被扔掉，
        # 独特条目因此被推迟到下一小时才拿到中文标题。
        # 附带好处：去重时标题还都是抓取时的原文，不会出现「同一条事件一条英文、
        # 一条中文」导致 bigram 相似度算不出来而漏合并。
        logger.info("[Pipeline] Stage 3/7: Deduplicating...")
        items_ai = dedupe_items_by_title_url(latest_ai)
        items_all = dedupe_items_by_title_url(latest_all)

        add_hotness_scores(items_ai)
        add_hotness_scores(items_all)

        # 条目数不足时提前收工，不要再烧翻译预算。
        # 去重只会减少数量，所以「去重前 < 3」必然「去重后 < 3」，前移是安全的
        # （旧代码把这次检查放在翻译之后，等于先花掉一整轮 AI 预算再宣布失败）。
        if len(items_ai) < 3:
            logger.error("[Pipeline] Too few AI items (%d), aborting.", len(items_ai))
            return {"success": False, "error": "Too few AI items", "item_count": len(items_ai)}

        # ── Stage 4: Translate ─────────────────────────────────────────────
        # 只翻译去重后的条目：items_ai 为主，items_all 用于建立「已有中文标题」
        # 的 URL 映射（已译过的直接复用，不重复消耗配额）。
        logger.info("[Pipeline] Stage 4/7: Translating titles...")
        title_cache_path = output_path / "title-zh-cache.json"
        title_cache = load_title_zh_cache(title_cache_path)
        translate_start = time.monotonic()
        try:
            items_ai, items_all, title_cache = add_bilingual_fields(
                items_ai, items_all, session, title_cache, max_new_translations=max(0, int(translate_max_new)))
            translate_elapsed = time.monotonic() - translate_start
            if translate_elapsed > 300:  # 5 分钟
                logger.warning("[Pipeline] Stage 4 翻译耗时 %.1f 秒（超过 5 分钟警戒线），请检查 AI API 状态。", translate_elapsed)
            else:
                logger.info("[Pipeline] Stage 4 翻译完成，耗时 %.1f 秒。", translate_elapsed)
        except Exception as exc:
            translate_elapsed = time.monotonic() - translate_start
            logger.warning("[Pipeline] Stage 4 翻译异常（耗时 %.1f 秒），降级继续执行后续阶段: %s", translate_elapsed, exc)

        # ── Stage 5: Signal Score 2.0 ──────────────────────────────────────
        if self.signal_score_enabled:
            logger.info("[Pipeline] Stage 5/7: Signal Score 2.0...")
            signal_engine = self._get_signal_engine()
            signal_engine.score_batch(items_ai)
            signal_engine.score_batch(items_all)
        else:
            logger.info("[Pipeline] Stage 5/7: Skipped (signal_score_enabled=False)")

        # 统一口径：importance = 0.6×signal + 0.4×(hotness/10)，0-100。
        # 前端「热门」排序、卡片分数、精选挑选都只认它，不再各看一个字段。
        # 必须在 Stage 5 之后（signal_score 此时才写入）。
        add_importance_scores(items_ai)
        add_importance_scores(items_all)

        # ── Stage 6: AI TL;DR ──────────────────────────────────────────────
        if self.ai_tldr_enabled:
            logger.info("[Pipeline] Stage 6/7: AI TL;DR generation...")
            tldr_cache_path = output_path / TLDR_CACHE_FILENAME
            tldr_cache = load_tldr_cache(tldr_cache_path)
            cache_hits = apply_tldr_cache(items_ai, tldr_cache)
            if cache_hits:
                logger.info(
                    "[Pipeline] TL;DR 缓存命中 %d 条（跳过重复生成，节省 OpenRouter 配额）。",
                    cache_hits,
                )
            try:
                items_ai = process_items_with_ai(items_ai)
            except Exception as exc:
                logger.warning("[Pipeline] AI TL;DR failed (non-fatal): %s", exc)
            new_tldr = update_tldr_cache(tldr_cache, items_ai)
            try:
                save_tldr_cache(tldr_cache_path, tldr_cache)
                logger.info(
                    "[Pipeline] TL;DR 缓存：本轮新增 %d 条，累计 %d 条。",
                    new_tldr, len(tldr_cache),
                )
            except Exception as exc:
                logger.warning("[Pipeline] 保存 TL;DR 缓存失败（非致命）: %s", exc)
        else:
            logger.info("[Pipeline] Stage 6/7: Skipped (ai_tldr_enabled=False)")

        # Recommendation fields (backward compat)
        enrich_recommendation_fields(items_ai)
        enrich_recommendation_fields(items_all)

        # ── Stage 7: Trend Engine + Report ─────────────────────────────────
        trend_result: dict = {}
        report: str = ""
        if self.trend_engine_enabled:
            logger.info("[Pipeline] Stage 7/7: Trend Engine + Report generation...")
            try:
                trend_detector = self._get_trend_detector()
                # 传入本轮在场的信源集合，让热度算法能识别「源没跟上」，
                # 从而不把「抓取失败」误报成「热度下跌」。
                expected_sites = {
                    str(rec.get("site_id"))
                    for rec in latest_all
                    if rec.get("site_id")
                }
                trend_result = trend_detector.analyze(
                    items_ai, expected_site_ids=expected_sites
                )
                editor = self._get_editor_agent()
                report = editor.generate_report(items_ai, trend_result)
                critic = self._get_critic_agent()
                validation = critic.validate(report)
                if not validation.get("valid"):
                    report = critic.improve(report, validation)
                logger.info(
                    "[Pipeline] Report generated (%d chars, validated: %s, hot_events: %d).",
                    len(report),
                    validation.get("level", "unknown"),
                    len(trend_result.get("hot_events", [])),
                )
            except Exception as exc:
                logger.warning("[Pipeline] Trend/Report failed (non-fatal): %s", exc)
        else:
            logger.info("[Pipeline] Stage 7/7: Skipped (trend_engine_enabled=False)")

        # ── Output ─────────────────────────────────────────────────────────
        ai_tldr_count = sum(1 for item in items_ai if item.get("tldr"))

        # Site stats
        site_stat: dict = {}
        raw_count_by_site: dict = {}
        for rec in latest_all:
            sid = rec["site_id"]
            raw_count_by_site[sid] = raw_count_by_site.get(sid, 0) + 1

        site_name_by_id: dict = {}
        for rec in latest_all:
            site_name_by_id[rec["site_id"]] = rec["site_name"]
        for s in statuses:
            sid = s["site_id"]
            if sid not in site_name_by_id:
                site_name_by_id[sid] = s.get("site_name") or sid

        for rec in items_ai:
            sid = rec["site_id"]
            if sid not in site_stat:
                site_stat[sid] = {"site_id": sid, "site_name": rec["site_name"], "count": 0,
                                  "raw_count": raw_count_by_site.get(sid, 0)}
            site_stat[sid]["count"] += 1
        for sid, sn in site_name_by_id.items():
            if sid not in site_stat:
                site_stat[sid] = {"site_id": sid, "site_name": sn, "count": 0,
                                  "raw_count": raw_count_by_site.get(sid, 0)}

        latest_payload = {
            "generated_at": iso(now), "window_hours": window_hours,
            "total_items": len(items_ai), "total_items_ai_raw": len(latest_ai),
            "total_items_raw": len(latest_all), "total_items_all_mode": len(items_all),
            "topic_filter": "ai_tech_robotics", "archive_total": len(archive),
            "site_count": len(site_stat),
            "source_count": len({f"{i['site_id']}::{i['source']}" for i in items_ai}),
            "site_stats": sorted(site_stat.values(), key=lambda x: x["count"], reverse=True),
            "items": items_ai, "items_ai": items_ai, "items_all": items_all,
            # ── 事件级热度（heat v1）─────────────────────────────────
            # 与单条内容的 hotness_score 不同：这里按**事件**算跨来源关注度。
            # heat_trend == "unknown" 表示有源未跟上，方向不可判定。
            "hot_events": trend_result.get("hot_events", []),
            "heat_rule": trend_result.get("heat_rule"),
            "heat_behind_sources": trend_result.get("behind_sources", []),
        }

        archive_payload = {
            "generated_at": iso(now), "total_items": len(archive),
            "items": sorted(archive.values(),
                            key=lambda x: parse_iso(x.get("last_seen_at")) or datetime.min.replace(tzinfo=UTC),
                            reverse=True),
        }

        status_payload = {
            "generated_at": iso(now), "sites": statuses,
            "successful_sites": sum(1 for s in statuses if s["ok"]),
            "failed_sites": [s["site_id"] for s in statuses if not s["ok"]],
            "zero_item_sites": [s["site_id"] for s in statuses if s.get("ok") and int(s.get("item_count") or 0) == 0],
            "fetched_raw_items": len(raw_items),
            "items_before_topic_filter": len(latest_all), "items_in_24h": len(items_ai),
            "ai_processing": {"tldr_items": ai_tldr_count},
            "rss_opml": {
                "enabled": bool(rss_opml), "feed_total": len(rss_feed_statuses),
                "ok_feeds": sum(1 for s in rss_feed_statuses if s["ok"]),
                # skipped（预算耗尽）与真的抓失败分开：前者是「本轮没抓」，
                # 混进 failed_feeds 会让前端把没试过的 feed 报成失败。
                "failed_feeds": [s.get("feed_url") for s in rss_feed_statuses
                                 if not s["ok"] and not s.get("skipped")],
                "skipped_feeds": [s.get("feed_url") for s in rss_feed_statuses
                                  if s.get("skipped")],
            },
        }

        # Write outputs
        latest_path = output_path / "latest-24h.json"
        latest_all_path = output_path / "latest-24h-all.json"
        archive_path = output_path / "archive.json"
        status_path = output_path / "source-status.json"
        waytoagi_path = output_path / "waytoagi-7d.json"

        slim_payload, all_payload = build_latest_payloads(latest_payload)
        atomic_write_text(latest_path, json.dumps(sanitize_public_payload(slim_payload),
                                                   ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        atomic_write_text(latest_all_path, json.dumps(sanitize_public_payload(all_payload),
                                                       ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        atomic_write_text(archive_path, json.dumps(sanitize_public_payload(archive_payload),
                                                    ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        atomic_write_text(status_path, json.dumps(sanitize_public_payload(status_payload),
                                                   ensure_ascii=False, indent=2), encoding="utf-8")

        # WaytoAGI
        try:
            waytoagi_payload = fetch_waytoagi_recent_7d(session, now, WAYTOAGI_DEFAULT)
        except Exception as exc:
            logger.warning("[Pipeline] WaytoAGI fetch failed: %s", exc)
            waytoagi_payload = {"generated_at": iso(now), "count_7d": 0, "warning": str(exc), "has_error": True}

        atomic_write_text(waytoagi_path, json.dumps(sanitize_public_payload(waytoagi_payload),
                                                     ensure_ascii=False, indent=2), encoding="utf-8")

        # Title cache（同时含 desc::<url> 的描述译文）
        # 两类键的归属判据不同：标题键是英文原标题，描述键是 URL —— 只按
        # archive_titles 过滤会把描述缓存整批删掉，等于每轮重新翻译一遍。
        archive_titles = {rec.get("title") for rec in archive.values() if rec.get("title")}
        archive_urls = {
            normalize_url(str(rec.get("url") or ""))
            for rec in archive.values()
            if rec.get("url")
        }
        title_cache = {
            k: v
            for k, v in title_cache.items()
            if (
                k.startswith(DESC_CACHE_PREFIX)
                and k[len(DESC_CACHE_PREFIX):] in archive_urls
            )
            or (not k.startswith(DESC_CACHE_PREFIX) and k in archive_titles)
        }
        safeguard_title_zh_cache(title_cache_path, title_cache)
        atomic_write_text(title_cache_path, json.dumps(sanitize_public_payload(title_cache),
                                                        ensure_ascii=False, indent=2), encoding="utf-8")

        # Webhook notification
        try:
            maybe_send_news_notification(items_ai)
        except Exception as exc:
            logger.warning("[Pipeline] Notification failed (non-fatal): %s", exc)

        result = {
            "success": True,
            "items_ai": len(items_ai),
            "items_all": len(items_all),
            "archive": len(archive),
            "successful_sources": sum(1 for s in statuses if s["ok"]),
            "signal_scored": self.signal_score_enabled,
            "trends_detected": bool(trend_result.get("bursts")),
            "hot_events": len(trend_result.get("hot_events", [])),
            "behind_sources": len(trend_result.get("behind_sources", [])),
            "report_length": len(report),
        }
        logger.info("[Pipeline] Complete: %s", result)
        return result


def _load_sources_config() -> dict[str, Any]:
    from pathlib import Path
    config_path = Path(__file__).resolve().parent.parent.parent / "config" / "sources.yaml"
    if config_path.exists():
        try:
            import yaml
            with open(config_path, "r", encoding="utf-8") as fh:
                return yaml.safe_load(fh) or {}
        except Exception as e:
            logger.warning("Failed to load config/sources.yaml: %s", e)
    return {}


# ── CLI entry point (backward compatible with scripts/update_news.py) ──────

def main() -> int:
    """CLI entry point — mirrors the old scripts/update_news.py interface."""
    import argparse
    import os
    
    cfg = _load_sources_config()
    pipeline_cfg = cfg.get("pipeline", {})
    
    # 动态将 yaml 中的模型链写入环境变量以供全局使用。
    # 顺序很关键：OPENROUTER_MODELS（链）优先于 OPENROUTER_MODEL（单个），
    # 见 core.utils.get_model_chain()。只写入「未被外部显式设置」的那一个，
    # 这样 CI 上的 secrets 仍能覆盖 yaml。
    models_cfg = cfg.get("openrouter_models")
    if models_cfg and not os.environ.get("OPENROUTER_MODELS"):
        if isinstance(models_cfg, str):
            models_cfg = [p.strip() for p in models_cfg.split(",") if p.strip()]
        chain = [str(m).strip() for m in models_cfg if str(m).strip()]
        if chain:
            os.environ["OPENROUTER_MODELS"] = ",".join(chain)
    default_model = cfg.get("openrouter_default_model")
    if default_model and not os.environ.get("OPENROUTER_MODEL"):
        os.environ["OPENROUTER_MODEL"] = str(default_model)

    parser = argparse.ArgumentParser(description="V3 AI News Radar Pipeline")
    parser.add_argument("--output-dir", default="data")
    parser.add_argument("--window-hours", type=int, default=pipeline_cfg.get("window_hours", 24))
    parser.add_argument("--archive-days", type=int, default=pipeline_cfg.get("archive_days", 3))
    parser.add_argument("--translate-max-new", type=int, default=pipeline_cfg.get("translate_max_new", 80))
    parser.add_argument("--rss-opml", default="")
    parser.add_argument("--rss-max-feeds", type=int, default=0)
    parser.add_argument("--trend-engine", action="store_true", default=False, help="Enable Trend Engine")
    args = parser.parse_args()

    config = {"trend_engine_enabled": args.trend_engine}
    pipeline = Pipeline(config)
    result = pipeline.run(
        output_dir=args.output_dir,
        window_hours=args.window_hours,
        archive_days=args.archive_days,
        translate_max_new=args.translate_max_new,
        rss_opml=args.rss_opml,
        rss_max_feeds=args.rss_max_feeds,
    )

    if not result.get("success"):
        return 1
    print(f"Pipeline complete: {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
