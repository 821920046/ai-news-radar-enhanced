"""抓取阶段的墙钟预算与熔断。

回归的原始症状：`iris` 一个源平均 166 秒、40 次只成功 2 次，把整个 Stage 1 钉在
183 秒（整轮 438 秒的 42%）；`aihubtoday` / `aihot` 40 次全败。并发的完成时间等于
最慢的那个源，所以"没有超时上限"就等于"所有源一起陪跑最慢的死源"。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

import core.fetch as fetch_mod
from core.models import RawItem

ROOT = Path(__file__).resolve().parents[1]


def _item(site_id: str, title: str) -> RawItem:
    return RawItem(
        site_id=site_id,
        site_name=site_id,
        source=site_id,
        title=title,
        url=f"https://example.com/{site_id}/{title}",
        published_at=datetime(2026, 12, 14, tzinfo=timezone.utc),
        meta={},
    )


@pytest.fixture()
def no_disabled(monkeypatch):
    monkeypatch.setenv("FETCH_DISABLED_SITES", "")


def test_slow_source_is_cut_off_at_budget_and_fast_one_still_returns(monkeypatch, no_disabled):
    def fast(session, now):
        return [_item("fast", "a")]

    def hang(session, now):
        time.sleep(5)
        return [_item("hang", "b")]

    monkeypatch.setattr(fetch_mod, "ALL_TASKS", [("fast", "Fast", fast), ("hang", "Hang", hang)])
    monkeypatch.setattr(fetch_mod, "SLOW_SITES", frozenset())

    started = time.monotonic()
    items, statuses = fetch_mod.collect_all(None, datetime.now(timezone.utc), default_timeout=0.25)
    elapsed = time.monotonic() - started

    assert elapsed < 1.5, "不能在超时后继续等卡死的源"
    assert [i.title for i in items] == ["a"]
    by_site = {s["site_id"]: s for s in statuses}
    assert by_site["fast"]["ok"] is True
    assert by_site["hang"]["ok"] is False
    assert "timeout" in (by_site["hang"]["error"] or "")


def test_slow_site_gets_its_own_longer_budget(monkeypatch, no_disabled):
    def slow(session, now):
        time.sleep(0.5)
        return [_item("official_ai", "slow-but-valuable")]

    monkeypatch.setattr(fetch_mod, "ALL_TASKS", [("official_ai", "Official", slow)])
    monkeypatch.setattr(fetch_mod, "SLOW_SITES", frozenset({"official_ai"}))

    items, statuses = fetch_mod.collect_all(
        None, datetime.now(timezone.utc), default_timeout=0.15, slow_timeout=3.0
    )

    assert [i.title for i in items] == ["slow-but-valuable"]
    assert statuses[0]["ok"] is True


def test_disabled_sites_are_not_executed(monkeypatch):
    ran: list[str] = []

    def make(name):
        def fn(session, now):
            ran.append(name)
            return []
        return fn

    monkeypatch.setenv("FETCH_DISABLED_SITES", "dead")
    monkeypatch.setattr(
        fetch_mod, "ALL_TASKS",
        [("dead", "Dead", make("dead")), ("alive", "Alive", make("alive"))],
    )
    monkeypatch.setattr(fetch_mod, "SLOW_SITES", frozenset())

    _items, statuses = fetch_mod.collect_all(None, datetime.now(timezone.utc), default_timeout=2)

    assert ran == ["alive"]
    assert [s["site_id"] for s in statuses] == ["alive"]


def test_consecutive_failures_trip_the_breaker_and_skip_next_round(tmp_path, monkeypatch, no_disabled):
    calls: list[str] = []

    def boom(session, now):
        calls.append("x")
        raise RuntimeError("connection refused")

    monkeypatch.setattr(fetch_mod, "ALL_TASKS", [("bad", "Bad", boom)])
    monkeypatch.setattr(fetch_mod, "SLOW_SITES", frozenset())
    monkeypatch.setattr(fetch_mod, "FAIL_STREAK_TO_TRIP", 2)
    health = tmp_path / "fetch_health.json"

    now = datetime.now(timezone.utc)
    fetch_mod.collect_all(None, now, health_path=health, default_timeout=1)
    fetch_mod.collect_all(None, now, health_path=health, default_timeout=1)
    assert len(calls) == 2
    assert json.loads(health.read_text(encoding="utf-8"))["bad"]["skip_until"] > 0

    # 第三轮：在冷却窗口内，直接跳过，不再真的去请求
    _items, statuses = fetch_mod.collect_all(None, now, health_path=health, default_timeout=1)
    assert len(calls) == 2, "熔断后不应再执行该源"
    assert statuses == []


def test_success_resets_the_failure_streak(tmp_path, monkeypatch, no_disabled):
    state = {"fail": True}

    def flaky(session, now):
        if state["fail"]:
            raise RuntimeError("boom")
        return []

    monkeypatch.setattr(fetch_mod, "ALL_TASKS", [("flaky", "Flaky", flaky)])
    monkeypatch.setattr(fetch_mod, "SLOW_SITES", frozenset())
    monkeypatch.setattr(fetch_mod, "FAIL_STREAK_TO_TRIP", 3)
    health = tmp_path / "fetch_health.json"
    now = datetime.now(timezone.utc)

    fetch_mod.collect_all(None, now, health_path=health, default_timeout=1)
    fetch_mod.collect_all(None, now, health_path=health, default_timeout=1)
    assert json.loads(health.read_text(encoding="utf-8"))["flaky"]["fail_streak"] == 2

    state["fail"] = False
    fetch_mod.collect_all(None, now, health_path=health, default_timeout=1)
    entry = json.loads(health.read_text(encoding="utf-8"))["flaky"]
    assert entry["fail_streak"] == 0
    assert entry["skip_until"] == 0


def test_no_health_path_means_no_breaker_state_written(tmp_path, monkeypatch, no_disabled):
    def boom(session, now):
        raise RuntimeError("boom")

    monkeypatch.setattr(fetch_mod, "ALL_TASKS", [("bad", "Bad", boom)])
    monkeypatch.setattr(fetch_mod, "SLOW_SITES", frozenset())

    _items, statuses = fetch_mod.collect_all(None, datetime.now(timezone.utc), default_timeout=1)
    assert statuses[0]["ok"] is False
    assert not list(Path(tmp_path).iterdir())


def test_cli_does_not_wait_for_timed_out_fetch_threads():
    """被超时的源不能在进程退出时把整轮拖住。

    实测（run 49314701272）：official_ai 在 90 s 被判定超时，但它的
    ThreadPoolExecutor 工作线程仍在后台重试；流水线 14:59:18 完成，
    进程直到 15:03:14 才退出 —— 白等 236 秒。硬超时只在「进程能退出」时
    才真正省时间，所以入口必须显式 os._exit。
    """
    src = (ROOT / "scripts" / "update_news.py").read_text(encoding="utf-8")
    assert "os._exit" in src, "CLI 入口必须显式 os._exit，否则僵尸抓取线程会阻塞进程退出"
    assert "sys.stdout.flush()" in src, "退出前必须 flush，否则最后几行日志会丢"


def test_official_feeds_do_not_inherit_retry_storm():
    """官方源并发抓取必须用无重试 session。

    实测 run 49561296924：单个死 feed（rsshub.rssforever.com）在共享 session 的
    Retry(total=3, read=3) 下 10s × 4 次 + 退避 ≈ 48s，把抓取阶段从 8s 拖到 57s。
    """
    import requests
    from core.fetch import rss_fetcher

    original = requests.Session()
    clone = rss_fetcher._no_retry_session(original)
    adapter = clone.get_adapter("https://example.com")
    assert adapter.max_retries.total == 0
    assert adapter.max_retries.read == 0
