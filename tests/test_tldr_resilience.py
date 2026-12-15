"""TL;DR 与 description 翻译的回归测试（P4.4，2026-12 实测 run 49319837917）。

背景（两个叠加缺陷，导致 TL;DR 覆盖率长期 0%）：

1. `generate_tldr` 只认单个模型（默认 `google/gemma-4-31b-it:free`），
   且把所有 429 都当成「key 耗尽」。当该模型被上游 provider 限流
   （429 无 X-RateLimit-* 头）时，10 个账号的 key 在 1 秒内全被标死 ——
   日志里是 `All OpenRouter keys exhausted`，但实际上 key 一个都没坏。
2. Stage 4 的 `enrich()` 为每条英文 description 调一次 OpenRouter：
   54 条 × 1 路由 = 49 次请求 / 90 秒，把免费配额提前烧光，而且撞上
   返回空内容的坏模型还不淘汰（死循环重试）。description 每轮重新抓取、
   没有缓存，等于每轮重复付费。

本文件把这些行为钉住：模型级 429 换模型、平台 429 换 key、空内容淘汰模型、
payload 关闭思维链、模型链生效、TL;DR 缓存按 URL 命中、description 走
Index-Translate 缓存而不是 OpenRouter。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from core.agents import analyst_agent as A
from core.agents.analyst_agent import (
    KeyPoolManager,
    apply_tldr_cache,
    generate_tldr,
    load_tldr_cache,
    process_items_with_ai,
    save_tldr_cache,
    update_tldr_cache,
)
from core.normalize import translator as T

TLDR_TEXT = "OpenAI 发布新一代推理模型，工具调用能力提升。"


class FakeResponse:
    def __init__(self, status_code, payload=None, text="", headers=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text
        self.headers = dict(headers or {})

    def json(self):
        return self._payload


class FakeRequester:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        if not self.responses:
            raise AssertionError("FakeRequester 被调用次数超过了脚本响应数")
        return self.responses.pop(0)


def _ok_tldr(tldr: str = TLDR_TEXT) -> FakeResponse:
    return FakeResponse(
        200,
        {"choices": [{"message": {"content": json.dumps({"tldr": tldr, "tags": ["模型发布"]})},
                      "finish_reason": "stop"}]},
    )


def _provider_429() -> FakeResponse:
    """上游 provider 限流：429 但**不带** X-RateLimit-* 头 → 该换模型。"""
    return FakeResponse(429, text="Provider returned error")


def _platform_429() -> FakeResponse:
    """OpenRouter 平台限额：429 带 X-RateLimit-* 头 → 该换 key。"""
    return FakeResponse(
        429,
        text="Rate limit exceeded: free-models-per-day",
        headers={"X-RateLimit-Limit": "50", "X-RateLimit-Remaining": "0"},
    )


TEXT = "OpenAI released a new reasoning model with better tool use and lower latency for developers."


def test_provider_429_rotates_model_instead_of_killing_keys():
    requester = FakeRequester([_provider_429(), _ok_tldr()])
    pool = KeyPoolManager("k1,k2")
    result = generate_tldr(TEXT, pool, session=requester, models=["m-bad", "m-good"])
    assert result == TLDR_TEXT
    # 关键：key 一个都没被标死，被淘汰的是模型
    assert pool.exhausted_keys == set()
    assert pool.is_model_dead("m-bad")
    assert not pool.is_model_dead("m-good")
    assert [c["json"]["model"] for c in requester.calls] == ["m-bad", "m-good"]


def test_platform_429_marks_key_exhausted_and_rotates_key():
    requester = FakeRequester([_platform_429(), _ok_tldr()])
    pool = KeyPoolManager("k1,k2")
    result = generate_tldr(TEXT, pool, session=requester, models=["m1", "m2"])
    assert result == TLDR_TEXT
    assert pool.exhausted_keys == {"k1"}
    assert pool.dead_models == set()
    # 平台限额应换 key，而不是把好模型 m1 判死
    assert [c["json"]["model"] for c in requester.calls] == ["m1", "m1"]
    assert [c["headers"]["Authorization"] for c in requester.calls] == ["Bearer k1", "Bearer k2"]


def test_empty_200_content_eliminates_model_and_rotates():
    empty = FakeResponse(
        200,
        {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]},
    )
    requester = FakeRequester([empty, _ok_tldr()])
    pool = KeyPoolManager("k1,k2")
    result = generate_tldr(TEXT, pool, session=requester, models=["m-empty", "m-good"])
    assert result == TLDR_TEXT
    assert pool.is_model_dead("m-empty")
    assert pool.exhausted_keys == set()
    assert [c["json"]["model"] for c in requester.calls] == ["m-empty", "m-good"]


def test_payload_disables_reasoning_chain_of_thought():
    requester = FakeRequester([_ok_tldr()])
    pool = KeyPoolManager("k1")
    generate_tldr(TEXT, pool, session=requester, models=["m1"])
    assert requester.calls[0]["json"]["reasoning"] == {"enabled": False}


def test_uses_model_chain_when_no_explicit_model():
    requester = FakeRequester([_provider_429(), _ok_tldr()])
    pool = KeyPoolManager("k1")
    with patch("core.utils.get_model_chain", return_value=["chain-a", "chain-b"]):
        result = generate_tldr(TEXT, pool, session=requester)
    assert result == TLDR_TEXT
    assert [c["json"]["model"] for c in requester.calls] == ["chain-a", "chain-b"]


def test_explicit_single_model_still_rotates_keys_after_429():
    """向后兼容：只给一个模型时，429 只能换 key（旧行为保留）。"""
    requester = FakeRequester([FakeResponse(429, text="rate limited"), _ok_tldr()])
    pool = KeyPoolManager("k1,k2")
    result = generate_tldr(TEXT, pool, session=requester, model="only-model")
    assert result == TLDR_TEXT
    assert pool.exhausted_keys == {"k1"}
    assert [c["json"]["model"] for c in requester.calls] == ["only-model", "only-model"]


def test_process_items_passes_model_chain_and_deadline_to_generate_tldr():
    items = [
        {"title": "Low", "url": "https://e.com/1", "description": "short"},
        {"title": "High signal OpenAI release", "url": "https://e.com/2",
         "description": "A long enough English description about the release for TLDR.",
         "hotness_score": 900},
    ]
    captured = {}

    def fake_generate(text, key_manager, **kwargs):
        captured.update(kwargs)
        return "TLDR 摘要"

    env = {"OPENROUTER_KEYS": "k1", "AI_TLDR_TOP_N": "1", "AI_TLDR_MAX_WORKERS": "1"}
    with patch.dict("os.environ", env, clear=True):
        with patch.object(A, "_tldr_model_chain", return_value=["m1", "m2"]):
            with patch.object(A, "generate_tldr", side_effect=fake_generate):
                process_items_with_ai(items)
    assert captured.get("models") == ["m1", "m2"]
    assert captured.get("deadline") is not None
    assert items[1]["tldr"] == "TLDR 摘要"


def test_tldr_cache_roundtrip_apply_and_prune():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "tldr-cache.json"
        cache = {}
        items = [
            {"url": "https://example.com/a", "tldr": "摘要 A"},
            {"url": "https://example.com/b", "tldr": "摘要 B"},
        ]
        assert update_tldr_cache(cache, items) == 2
        save_tldr_cache(p, cache)

        loaded = load_tldr_cache(p)
        assert loaded == {"https://example.com/a": "摘要 A", "https://example.com/b": "摘要 B"}

        fresh = [
            {"url": "https://example.com/a"},
            {"url": "https://example.com/b", "tldr": "已有摘要"},
        ]
        assert apply_tldr_cache(fresh, loaded) == 1
        assert fresh[0]["tldr"] == "摘要 A"
        assert fresh[1]["tldr"] == "已有摘要"  # 不覆盖已有

        # 缓存文件缺失/损坏 → 空字典，不抛异常
        assert load_tldr_cache(Path(td) / "missing.json") == {}
        bad = Path(td) / "bad.json"
        bad.write_text("not json", encoding="utf-8")
        assert load_tldr_cache(bad) == {}

        # 上限裁剪：只保留最近 N 条
        big = {f"u{i}": f"t{i}" for i in range(A.TLDR_CACHE_MAX_ENTRIES + 50)}
        save_tldr_cache(p, big)
        pruned = load_tldr_cache(p)
        assert len(pruned) == A.TLDR_CACHE_MAX_ENTRIES
        assert "u0" not in pruned and f"u{A.TLDR_CACHE_MAX_ENTRIES + 49}" in pruned


def test_description_translation_uses_index_cache_not_openrouter():
    items = [
        {"title": "OpenAI 发布新模型", "url": "https://example.com/x",
         "description": "This is an English description that should come from cache."},
    ]
    cache = {T.DESC_CACHE_PREFIX + "https://example.com/x": "这是来自缓存的英文描述译文。"}
    with patch.dict("os.environ", {"AI_TRANSLATE_ENABLED": "false",
                                   "INDEX_TRANSLATE_ENABLED": "false"}, clear=False):
        ai_out, _all_out, _cache = T.add_bilingual_fields(
            [dict(items[0])], [dict(items[0])], object(), cache, max_new_translations=10
        )
    assert ai_out[0]["description"] == "这是来自缓存的英文描述译文。"


def test_run_index_translate_descriptions_populates_cache():
    items = [
        {"title": "标题", "url": "https://example.com/a",
         "description": "A long English description about AI chips and data centers."},
        {"title": "标题2", "url": "https://example.com/b",
         "description": "Another long English description about open source models."},
    ]
    cache = {}
    with patch.object(T, "_ai_translate_batch_index", return_value=["中文描述一", "中文描述二"]):
        n = T._run_index_translate_descriptions(object(), items, cache, budget_seconds=30)
    assert n == 2
    assert cache[T.DESC_CACHE_PREFIX + "https://example.com/a"] == "中文描述一"
    assert cache[T.DESC_CACHE_PREFIX + "https://example.com/b"] == "中文描述二"


def test_desc_translation_caps_single_request_timeout():
    """单个挂起的请求不能吃光整段描述预算。

    实测 run 49566944534：描述阶段预算 30s，而请求超时取了「剩余预算」= 30s，
    一个挂起的请求把 30s 全吃掉 —— 日志「成功 0/40 条」，本轮描述一条没译。
    """
    items = [
        {"title": "t", "url": f"https://example.com/{i}",
         "description": "A long English description about AI chips and data centers."}
        for i in range(4)
    ]
    cache = {}
    timeouts: list[float] = []
    calls = {"n": 0}

    def fake_batch(session, titles, *, timeout=None, **kwargs):
        timeouts.append(timeout)
        calls["n"] += 1
        if calls["n"] == 1:
            return [None] * len(titles)  # 模拟请求挂起超时
        return [f"中文描述{i}" for i in range(len(titles))]

    with patch.object(T, "_ai_translate_batch_index", side_effect=fake_batch), \
            patch.object(T, "INDEX_TRANSLATE_DESC_REQUEST_TIMEOUT", 15):
        n = T._run_index_translate_descriptions(object(), items, cache, budget_seconds=30)
    assert n == 4, "超时后应重试并成功译出整批"
    assert len(timeouts) == 2, f"应有 1 次重试，实际请求 {len(timeouts)} 次"
    assert all(t <= 15 for t in timeouts), f"单次超时必须钉在 15s 内：{timeouts}"


if __name__ == "__main__":
    pytest.main([__file__, "-q"])


def test_pipeline_applies_tldr_cache_and_keeps_desc_cache(tmp_path):
    """流水线：TL;DR 缓存命中不再请求模型；description 缓存不被标题裁剪删掉。"""
    from datetime import datetime, timezone

    from core.models import RawItem
    from core.pipeline import main_pipeline as mp
    from core.utils import make_item_id, normalize_url

    now = datetime.now(timezone.utc)
    raws = []
    archive = {}
    for i, title in enumerate(
        ["OpenAI Ships New Model", "Anthropic Launches Claude Update", "Google DeepMind AI Research"]
    ):
        url = normalize_url(f"https://a.test/{i}")
        raw = RawItem(
            site_id="testsrc", site_name="Test", source="Test", title=title, url=url,
            published_at=now, meta={},
            description="A long enough English description about the AI announcement.",
        )
        raws.append(raw)
        item_id = make_item_id("testsrc", "Test", title, url)
        archive[item_id] = {
            "id": item_id, "site_id": "testsrc", "site_name": "Test", "source": "Test",
            "title": title, "url": url, "published_at": now.isoformat(),
            "first_seen_at": now.isoformat(), "last_seen_at": now.isoformat(),
            "description": raw.description, "meta": {},
        }

    out = tmp_path / "data"
    out.mkdir()
    first_url = normalize_url("https://a.test/0")
    (out / "title-zh-cache.json").write_text(
        json.dumps({T.DESC_CACHE_PREFIX + first_url: "中文描述"}), encoding="utf-8"
    )
    (out / "tldr-cache.json").write_text(
        json.dumps({first_url: "缓存摘要"}), encoding="utf-8"
    )

    captured = {}

    def fake_process(items):
        captured["tldrs"] = [it.get("tldr") for it in items]
        return items

    with patch.object(mp, "collect_all", lambda session, now, **kw: (list(raws), [])), \
            patch.object(mp, "add_bilingual_fields",
                         lambda ai, all_, session, cache, max_new_translations: (ai, all_, cache)), \
            patch.object(mp, "load_archive", lambda path: dict(archive)), \
            patch.object(mp, "fetch_waytoagi_recent_7d", lambda *a, **k: {"count_7d": 0}), \
            patch.object(mp, "maybe_send_news_notification", lambda items: True), \
            patch.object(mp, "process_items_with_ai", fake_process):
        pipe = mp.Pipeline({
            "signal_score_enabled": False,
            "ai_tldr_enabled": True,
            "trend_engine_enabled": False,
        })
        result = pipe.run(output_dir=str(out))

    assert result["success"]
    assert "缓存摘要" in captured["tldrs"], "TL;DR 缓存命中后应直接写入条目"
    saved = json.loads((out / "title-zh-cache.json").read_text(encoding="utf-8"))
    assert T.DESC_CACHE_PREFIX + first_url in saved, "description 缓存不应被标题裁剪删除"
    saved_tldr = json.loads((out / "tldr-cache.json").read_text(encoding="utf-8"))
    assert saved_tldr.get(first_url) == "缓存摘要"


def test_cap_deadline_only_tightens_budget():
    cursor = T._RouteCursor(["k1"], ["m1"], 100.0)
    cursor.cap_deadline(500.0)
    assert not cursor.out_of_budget(), "cap_deadline 不能放宽原有预算"
    cursor.cap_deadline(0.0)
    assert cursor.out_of_budget(), "cap_deadline 应能把预算收紧到立即耗尽"


def test_desc_phase_only_translates_top_hotness_items():
    items = [
        {"title": f"t{i}", "url": f"https://example.com/{i}",
         "description": f"English description number {i} with enough characters.",
         "hotness_score": i}
        for i in range(5)
    ]
    calls = []

    def fake_batch(session, titles, **kwargs):
        calls.append(list(titles))
        return [f"中文描述{i}" for i in range(len(titles))]

    cache = {}
    with patch.object(T, "INDEX_TRANSLATE_DESC_MAX_ITEMS", 2), \
            patch.object(T, "_ai_translate_batch_index", side_effect=fake_batch):
        n = T._run_index_translate_descriptions(object(), items, cache, budget_seconds=30)
    assert n == 2
    # 只选 hotness 最高的两条（i=4、i=3）
    assert len(calls) == 1 and len(calls[0]) == 2
    assert T.DESC_CACHE_PREFIX + "https://example.com/4" in cache
    assert T.DESC_CACHE_PREFIX + "https://example.com/3" in cache
    assert T.DESC_CACHE_PREFIX + "https://example.com/0" not in cache
