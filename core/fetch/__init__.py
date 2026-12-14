"""Fetcher orchestrator: concurrent collection of all source fetchers.

## 墙钟预算

每个源都有硬截止时间。历史上 `iris` 单源平均 166 秒、40 次只成功 2 次，而所有源是
并发跑的 —— 于是它一个人把整个 Stage 1 钉在 183 秒（整轮 438 秒的 42%）。
「并发」只能让快源不被慢源拖累，不能让**最慢的那个**不拖累整体：
并发的完成时间 = max(各源耗时)，所以必须给每个源一个上限。

## 熔断

一个源死掉时不会报错退出，而是每轮都白等一个超时。连续失败 N 次后自动冷却
若干小时，期间直接跳过；成功一次即清零。状态落在 `fetch_health.json`（随
pipeline 状态一起持久化），没有它也能跑，只是不会熔断。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from core.models import RawItem

from core.fetch.github_fetcher import fetch_oss_trending
from core.fetch.rss_fetcher import fetch_official_ai_updates
from core.fetch.newsletters import fetch_ai_breakfast, fetch_bestblogs
from core.fetch.builders import fetch_follow_builders
from core.fetch.aggregators import (
    fetch_techurls,
    fetch_buzzing,
    fetch_iris,
    fetch_tophub,
    fetch_zeli,
    fetch_aihot,
    fetch_newsnow,
)
from core.fetch.aihub import fetch_ai_hubtoday, fetch_aibase
from core.fetch.aihot_virxact import fetch_aihot_virxact

logger = logging.getLogger(__name__)


# ── 预算与熔断参数（都可用环境变量覆盖，方便不改进代码地调参）──────────────

def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


# 普通源的墙钟预算（秒）
DEFAULT_SITE_TIMEOUT = _env_float("FETCH_SITE_TIMEOUT_SECONDS", 45.0)
# 已知慢但高价值的源：官方源内部并发 25+ feed，正常 22s、抖动可到 88s
SLOW_SITE_TIMEOUT = _env_float("FETCH_SLOW_SITE_TIMEOUT_SECONDS", 90.0)
SLOW_SITES = frozenset({"official_ai"})

# 连续失败多少次触发熔断；冷却多久
FAIL_STREAK_TO_TRIP = _env_int("FETCH_FAIL_STREAK_TO_TRIP", 3)
TRIP_COOLDOWN_SECONDS = _env_float("FETCH_TRIP_COOLDOWN_SECONDS", 6 * 3600.0)

# 实测 40 份快照里成功率为 0–5% 的源（iris 2/40、aihubtoday 0/40、aihot 0/40）。
# 保留 fetcher 代码，只从任务表里摘掉：源恢复时把 site_id 从环境变量里删掉即可，
# 或者设 `FETCH_DISABLED_SITES=""` 一次性全部启用。
_DISABLED_DEFAULT = "iris,aihubtoday,aihot"


def _disabled_sites() -> set[str]:
    raw = os.environ.get("FETCH_DISABLED_SITES")
    if raw is None:
        raw = _DISABLED_DEFAULT
    return {s.strip() for s in raw.split(",") if s.strip()}


ALL_TASKS: list[tuple[str, str, Any]] = [
    ("oss_trending", "开源热榜", fetch_oss_trending),
    ("official_ai", "Official AI Updates", fetch_official_ai_updates),
    ("aibreakfast", "AI Breakfast", fetch_ai_breakfast),
    ("followbuilders", "Follow Builders", fetch_follow_builders),
    ("aihot", "AI HOT", fetch_aihot_virxact),
    ("techurls", "TechURLs", fetch_techurls),
    ("buzzing", "Buzzing", fetch_buzzing),
    ("iris", "Info Flow", fetch_iris),
    ("bestblogs", "BestBlogs", fetch_bestblogs),
    ("tophub", "TopHub", fetch_tophub),
    ("zeli", "Zeli", fetch_zeli),
    ("aihubtoday", "AI HubToday", fetch_ai_hubtoday),
    ("aibase", "AIbase", fetch_aibase),
    ("newsnow", "NewsNow", fetch_newsnow),
]


# ── 健康状态（熔断器）────────────────────────────────────────────────────

def _load_health(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_health(path: Path | None, data: dict[str, dict[str, Any]]) -> None:
    if path is None:
        return
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception as exc:  # 熔断状态只是优化，写失败不影响抓取
        logger.warning("[Fetch] 无法写入 fetch_health: %s", exc)


def _record_health(
    path: Path | None,
    health: dict[str, dict[str, Any]],
    statuses: list[dict[str, Any]],
    now_ts: float,
) -> None:
    if path is None:
        return
    for st in statuses:
        sid = str(st.get("site_id") or "")
        if not sid:
            continue
        entry = dict(health.get(sid) or {})
        if st.get("ok"):
            entry["fail_streak"] = 0
            entry["skip_until"] = 0
        else:
            streak = int(entry.get("fail_streak") or 0) + 1
            entry["fail_streak"] = streak
            if streak >= FAIL_STREAK_TO_TRIP:
                entry["skip_until"] = now_ts + TRIP_COOLDOWN_SECONDS
                logger.warning(
                    "[Fetch] %s 连续失败 %d 次，熔断 %.0f 分钟。",
                    sid, streak, TRIP_COOLDOWN_SECONDS / 60,
                )
        entry["last_ok"] = bool(st.get("ok"))
        entry["last_error"] = (st.get("error") or "")[:200]
        health[sid] = entry
    _save_health(path, health)


# ── 单个源的执行 ─────────────────────────────────────────────────────────

def _run_one(
    session: requests.Session,
    now: datetime,
    site_id: str,
    site_name: str,
    fn: Any,
) -> tuple[list[RawItem], dict[str, Any]]:
    start = time.perf_counter()
    error = None
    count = 0
    items: list[RawItem] = []
    try:
        items = fn(session, now)
        count = len(items)
    except Exception as exc:
        logger.warning("%s fetcher failed: %s", site_id, exc)
        error = str(exc)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    status = {
        "site_id": site_id,
        "site_name": site_name,
        "ok": error is None,
        "item_count": count,
        "duration_ms": elapsed_ms,
        "error": error,
    }
    return items, status


def collect_all(
    session: requests.Session,
    now: datetime,
    *,
    health_path: Path | str | None = None,
    default_timeout: float | None = None,
    slow_timeout: float | None = None,
) -> tuple[list[RawItem], list[dict[str, Any]]]:
    """并发抓取所有启用中的源；任何源超过预算即判失败，绝不阻塞整轮。

    `health_path` 为 None 时不启用熔断（测试与一次性调用）。
    """
    site_timeout = DEFAULT_SITE_TIMEOUT if default_timeout is None else float(default_timeout)
    slow_to = SLOW_SITE_TIMEOUT if slow_timeout is None else float(slow_timeout)
    health_file = Path(health_path) if health_path is not None else None

    health = _load_health(health_file)
    now_ts = time.time()
    disabled = _disabled_sites()

    active: list[tuple[str, str, Any]] = []
    for sid, name, fn in ALL_TASKS:
        if sid in disabled:
            continue
        entry = health.get(sid) or {}
        if float(entry.get("skip_until") or 0) > now_ts:
            logger.info(
                "[Fetch] %s 熔断冷却中（还剩 %.0f 分钟），本轮跳过。",
                sid, (float(entry.get("skip_until") or 0) - now_ts) / 60,
            )
            continue
        active.append((sid, name, fn))

    if disabled:
        logger.info("[Fetch] 已停用 %d 个实测失效的源：%s", len(disabled), sorted(disabled))

    results: dict[str, tuple[list[RawItem], dict[str, Any]]] = {}
    lock = threading.Lock()

    def worker(sid: str, name: str, fn: Any) -> None:
        out = _run_one(session, now, sid, name, fn)
        with lock:
            results[sid] = out

    started = time.monotonic()
    # 用 daemon 线程而不是 ThreadPoolExecutor：后者在解释器退出时会 join 所有
    # 工作线程，一个卡死的 socket 能把进程退出也一起拖住 —— 那样"超时"就只是
    # 个假动作。daemon 线程允许我们在超时后真的不再等它。
    threads: list[tuple[str, str, threading.Thread]] = []
    for sid, name, fn in active:
        t = threading.Thread(target=worker, args=(sid, name, fn), name=f"fetch-{sid}", daemon=True)
        t.start()
        threads.append((sid, name, t))

    # 阶段 1：等到普通预算到期
    deadline = started + site_timeout
    for _sid, _name, t in threads:
        t.join(max(0.0, deadline - time.monotonic()))

    # 阶段 2：慢源再多给一段时间（预算从同一个起点算）
    slow_deadline = started + slow_to
    for sid, _name, t in threads:
        if t.is_alive() and sid in SLOW_SITES:
            t.join(max(0.0, slow_deadline - time.monotonic()))

    raw_items: list[RawItem] = []
    statuses: list[dict[str, Any]] = []
    for sid, name, t in threads:
        if t.is_alive():
            budget = slow_to if sid in SLOW_SITES else site_timeout
            logger.warning("[Fetch] %s 超过 %.0fs 预算，判为超时并继续。", sid, budget)
            statuses.append({
                "site_id": sid,
                "site_name": name,
                "ok": False,
                "item_count": 0,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "error": f"timeout after {budget:.0f}s",
            })
            continue
        items, status = results.get(sid, ([], {
            "site_id": sid, "site_name": name, "ok": False,
            "item_count": 0, "duration_ms": 0, "error": "no result",
        }))
        raw_items.extend(items)
        statuses.append(status)

    _record_health(health_file, health, statuses, now_ts)
    return raw_items, statuses
