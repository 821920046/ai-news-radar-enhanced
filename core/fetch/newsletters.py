"""Newsletter fetchers: AI Breakfast, BestBlogs."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

from core.models import AIBREAKFAST_JINA_URL, BROWSER_UA, OFFICIAL_AI_MAX_AGE_DAYS, RawItem
from core.utils import (
    clean_title,
    maybe_fix_mojibake,
    parse_date_any,
    parse_unix_timestamp,
    truncate_description,
)

logger = logging.getLogger(__name__)


def parse_ai_breakfast_items(markdown_text: str, now: datetime) -> list[RawItem]:
    site_id = "aibreakfast"
    site_name = "AI Breakfast"
    out: list[RawItem] = []
    seen: set[str] = set()
    pattern = re.compile(
        r"([A-Z][a-z]{2}\s+\d{1,2},\s+\d{4})\s+•\s+\d+\s+min read\s+###\s+\*\*(.*?)\*\*.*?"
        r"\]\((https?://aibreakfast\.beehiiv\.com/p/[^)]+)\)",
        re.S,
    )

    for date_text, title_text, url in pattern.findall(markdown_text or ""):
        url = url.strip()
        if not url or url in seen:
            continue
        published = parse_date_any(date_text, now)
        if not published:
            continue
        if now and published < now - timedelta(days=OFFICIAL_AI_MAX_AGE_DAYS):
            continue

        seen.add(url)
        title = re.sub(r"\s+", " ", title_text).strip()
        out.append(
            RawItem(
                site_id=site_id,
                site_name=site_name,
                source="AI Breakfast",
                title=maybe_fix_mojibake(title),
                url=url,
                published_at=published,
                meta={"feed_home": "https://aibreakfast.beehiiv.com/"},
            )
        )

    return out


def fetch_ai_breakfast(session: requests.Session, now: datetime) -> list[RawItem]:
    resp = session.get(
        AIBREAKFAST_JINA_URL,
        timeout=25,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept": "text/plain, */*",
        },
    )
    resp.raise_for_status()
    out = parse_ai_breakfast_items(resp.text, now)
    if not out:
        raise ValueError("No AI Breakfast items parsed")
    return out


_BESTBLOGS_ISSUE_PREFIX_RE = re.compile(r"^Issue\s+\d+\s+\d{1,2}-\d{1,2}\s+", re.I)
_BESTBLOGS_SITE_SUFFIX_RE = re.compile(r"\s+BestBlogs\s*\.?\s*dev\s*$", re.I)


def parse_bestblogs_issue(blob: str) -> tuple[str, str]:
    """把 BestBlogs API 的 `title` 拆成（真正的标题, 正文摘要）。

    实测该 API 的 title 形如：
        "Issue 116 10-09 BestBlogs.dev Issue #116: Co-evolution BestBlogs .dev
         · Newsletter 10-09 Hey there! Welcome to BestBlogs.dev Issue #116..."
    即「期号 + 日期 + 标题 + 站点 + · Newsletter 日期 + 整期正文」。直接当标题用
    会让一条新闻的标题长达 6 KB（见 core.utils.clean_title 的说明）。
    拆不出来时退回 clean_title 的硬上限，保证不会打爆快照。
    """
    text = re.sub(r"\s+", " ", str(blob or "")).strip()
    if not text:
        return "", ""
    head, sep, tail = text.partition(" · Newsletter ")
    if not sep:
        return clean_title(text), ""
    title = _BESTBLOGS_ISSUE_PREFIX_RE.sub("", head)
    title = _BESTBLOGS_SITE_SUFFIX_RE.sub("", title).strip()
    # 正文以 "Newsletter 10-09 " 开头，去掉这段日期标记
    body = re.sub(r"^\d{1,2}-\d{1,2}\s+", "", tail).strip()
    return clean_title(title or text), truncate_description(body) if body else ""


def fetch_bestblogs(session: requests.Session, now: datetime) -> list[RawItem]:
    site_id = "bestblogs"
    site_name = "BestBlogs"

    api = "https://api.bestblogs.dev/api/newsletter/list"
    out: list[RawItem] = []
    seen: set[str] = set()

    try:
        current_page = 1
        page_count = 1

        while current_page <= page_count and current_page <= 2:
            payload = {
                "currentPage": current_page,
                "pageSize": 20,
                "userLanguage": "en",
            }
            r = session.post(api, json=payload, timeout=30, headers={
                "User-Agent": BROWSER_UA,
                "Accept": "application/json",
                "Origin": "https://www.bestblogs.dev",
                "Referer": "https://www.bestblogs.dev/en/newsletter",
            })
            r.raise_for_status()
            body = r.json()
            data = body.get("data", {})
            page_count = int(data.get("pageCount", 1) or 1)

            for issue in data.get("dataList", []):
                issue_id = str(issue.get("id", "")).strip()
                raw_title = str(issue.get("title", "")).strip()
                if not issue_id or not raw_title:
                    continue
                url = f"https://www.bestblogs.dev/en/newsletter#{issue_id}"
                if url in seen:
                    continue
                seen.add(url)
                title, description = parse_bestblogs_issue(raw_title)

                published = parse_unix_timestamp(issue.get("createdTimestamp"))
                out.append(
                    RawItem(
                        site_id=site_id,
                        site_name=site_name,
                        source="Weekly Newsletter",
                        title=title,
                        url=url,
                        published_at=published,
                        description=description,
                        meta={
                            "issue_id": issue_id,
                            "article_count": issue.get("articleCount"),
                        },
                    )
                )
            current_page += 1
    except Exception as exc:
        logger.warning("BestBlogs API fetch failed: %s", exc)

    if out:
        return out

    r = session.get("https://www.bestblogs.dev/en/newsletter", timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    for a in soup.select("a[href*='/newsletter']"):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        url = href if href.startswith("http") else urljoin("https://www.bestblogs.dev", href)
        title = clean_title(a.get_text(" ", strip=True))
        if len(title) < 8:
            continue
        if url in seen:
            continue
        seen.add(url)
        dt = None
        time_tag = a.select_one("time")
        if time_tag:
            dt = parse_date_any(time_tag.get("datetime") or time_tag.get_text(" ", strip=True), now)
        out.append(
            RawItem(
                site_id=site_id,
                site_name=site_name,
                source="Weekly Newsletter",
                title=title,
                url=url,
                published_at=dt,
                meta={},
            )
        )

    return out
