"""TopHub 板块过滤：只保留 AI / 科技相邻板块。

2026-12 实测：tophub 一轮产出 1445 条，其中 120 条虎扑 NBA、108 条虎扑步行街、
95 条百度热点、91 条微博热搜、77 条淘宝热销、62 条京东热销……「全部」模式
2278 条里 90% 是这类噪声。过滤放在抓取阶段（而不是输出阶段）：
既省掉 1368 条的解析/去重/打分，也保证 items_ai 与 items_all 用同一套板块口径。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.fetch.aggregators import fetch_tophub  # noqa: E402
from core.normalize.normalizer import is_relevant_tophub_board  # noqa: E402


class _Resp:
    def __init__(self, html: str):
        self.content = html.encode("utf-8")

    def raise_for_status(self):
        return None


class _Session:
    def __init__(self, html: str):
        self._html = html

    def get(self, url, timeout=30):  # noqa: ARG002
        return _Resp(self._html)


def _block(board_source: str, board: str, title: str, href: str = "/n/1") -> str:
    return f"""
<div class="cc-cd">
  <div class="cc-cd-lb"><span>{board_source}</span></div>
  <div class="cc-cd-sb-st">{board}</div>
  <div class="cc-cd-cb-l">
    <a href="{href}"><div class="cc-cd-cb-ll">
      <span class="t">{title}</span><span class="e">1.2万热度</span>
    </div></a>
  </div>
</div>"""


def test_shopping_and_entertainment_boards_are_rejected():
    for source in (
        "淘宝 ‧ 天猫 · 热销总榜",
        "京东 · 实时热销榜",
        "淘宝 · TOP100人气榜",
        "微博 · 热搜榜",
        "虎扑社区 · NBA论坛热帖",
        "抖音 · 总榜",
        "快手 · 实时热榜",
    ):
        assert not is_relevant_tophub_board(source), f"应过滤掉噪声板块：{source}"


def test_tech_and_ai_boards_are_kept():
    for source in (
        "Readhub · AI",
        "量子位 · 每日最新",
        "36氪 · 24小时热榜",
        "Product Hunt · 今日新产品",
        "掘金 · 人工智能本周最热",
        "开源中国 · 热门资讯",
    ):
        assert is_relevant_tophub_board(source), f"应保留科技板块：{source}"


def test_empty_source_is_rejected():
    assert not is_relevant_tophub_board("")


def test_fetch_tophub_skips_irrelevant_boards():
    html = (
        _block("淘宝 ‧ 天猫", "热销总榜", "某爆款商品", "/n/1")
        + _block("虎扑社区", "NBA论坛热帖", "某球星交易流言", "/n/2")
        + _block("量子位", "每日最新", "某大模型发布新版本", "/n/3")
    )
    items = fetch_tophub(_Session(html), now=__import__("datetime").datetime(2026, 12, 14))
    assert [i.title for i in items] == ["某大模型发布新版本"]
    assert items[0].source == "量子位 · 每日最新"
