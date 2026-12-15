"""Title translation (EN->ZH) and bilingual field enrichment.

支持两种翻译后端：
1. OpenRouter AI 翻译（高质量，需要 OPENROUTER_KEYS）
2. Google Translate 免费 API（兜底方案）

v3.1: 增加全局熔断器，429/402/403 连续失败 ≥ MAX_CONSECUTIVE_FAILURES 次后
自动触发熔断，跳过所有后续 AI 调用，平滑降级至 Google Translate。

v3.2: 修复 Google 兜底阶段长时间挂起（曾导致 Stage 3 卡死 39 分钟、整条流水线被
40 分钟超时 kill）。三处根因：
  1) Google 兜底**逐条串行**请求 → 条数 × 单条耗时线性放大；
  2) 复用 create_session() 的 Retry(total=3, backoff_factor=0.8) × timeout=12
     → 单条最坏 ~44s，56 条 ≈ 41 分钟；
  3) 无失败计数、无日志 → 全程静默，属于「不可观测 ⇒ 不可断言」。
对策：Google 也有熔断器（连续失败即永久跳过本轮的 Google 兜底）+ 单条超时收紧为
GOOGLE_TIMEOUT + 全局墙上时钟预算 GOOGLE_BUDGET_SECONDS，超预算即停止兜底并留下日志。

v3.3: 让 OpenRouter 的**多账号 key 池**真正生效。
背景（run 36960192663 实测）：配了多个账号的 key，但 AI 翻译 0 条、全部降级 Google。
四处独立缺陷叠加：
  1) 熔断语义错误 —— `_mark_ai_failure()` 在**每次 HTTP 失败**时自增，连续 3 次就全局
     熔断。10 个账号的池实际只试到第 2 个就被关掉，「池」形同虚设。单次 429 只能
     证明「这个账号额度用完了」，不能证明「整个池不可用」。
  2) 无模型轮换 —— 只认单个 `OPENROUTER_MODEL`，而 `core/utils.get_model_chain()`
     早就实现了模型回退链，translator 却没用；且默认链里 5 个模型的 `:free` 变体
     已被 OpenRouter 全部撤下（静默失效）。
  3) 重试放大 —— OpenRouter 请求继承了 `Retry(total=3, status_forcelist=[429])`，
     一次 429 被放大成 4 次请求：既浪费免费额度，又把状态码藏进
     `ResponseError('too many 429 error responses')`，日志里看不出是哪个 key/模型。
  4) 无时间上界 —— `worst_case = 条数 × 路由数 × 超时`，没有任何一层设限。
对策：`_RouteCursor` 做 (key, model) 笛卡尔积轮询，429/402/403 只淘汰 key、
400/404 只淘汰 model，其余失败两维都不淘汰；熔断只在**所有路由都淘汰**时触发；
失败原因结构化回传（outcome）以便归因；加墙上时钟预算与单批路由尝试上限。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from core.utils import has_cjk, is_mostly_english, normalize_url

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# OpenRouter AI 翻译配置
# ---------------------------------------------------------------------------

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENROUTER_MODEL = "google/gemma-4-31b-it:free"

# AI 翻译的系统提示词：要求高质量、自然流畅的中文翻译
AI_TRANSLATE_SYSTEM_PROMPT = (
    "你是专业的中英科技新闻翻译官。将以下英文标题翻译成简洁准确的中文。"
    "要求：1) 保留专有名词原文（如 GPT-5、Claude、OpenAI）；"
    "2) 译文自然流畅，符合中文新闻标题习惯；"
    "3) 只输出翻译结果，不要任何解释或前缀。"
)

# 批量翻译的系统提示词
AI_BATCH_TRANSLATE_SYSTEM_PROMPT = (
    "你是专业的中英科技新闻翻译官。将以下编号的英文标题逐条翻译为简洁准确的中文。"
    "要求：1) 保留专有名词原文（如 GPT-5、Claude、OpenAI）；"
    "2) 译文自然流畅，符合中文新闻标题习惯；"
    "3) 严格按原编号输出，每行一条，格式：编号. 中文译文；"
    "4) 不要任何额外解释。"
)

# AI 翻译 description 的系统提示词
AI_DESC_TRANSLATE_SYSTEM_PROMPT = (
    "你是专业的科技新闻编辑。将以下英文文章描述翻译为精炼的中文摘要（一到两句话，不超过100字）。"
    "要求：1) 保留关键数据和专有名词；"
    "2) 译文自然流畅；3) 只输出翻译结果。"
)

# 批量翻译每批的上限。
# 免费模型的限额是按**请求数**计的（见 OpenRouter limits 文档：未充值账号每天仅 50 次），
# 所以批越大、请求越少、越不容易撞 429。可用 TRANSLATE_BATCH_SIZE 环境变量调大
# （例如 16 可把 80 条标题的请求数从 10 降到 5），代价是单条解析失败时影响面更大。
BATCH_SIZE = max(1, int(os.environ.get("TRANSLATE_BATCH_SIZE") or 8))

# ---------------------------------------------------------------------------
# Google 兜底配置（v3.2）
# ---------------------------------------------------------------------------
# 单条 Google 请求超时。免费端点从 CI 出口常常不可达，宁可快速放弃也不要拖垮流水线。
GOOGLE_TIMEOUT = 5
# 整个 Google 兜底阶段的墙上时钟预算（秒）。超出即停止兜底、留下日志、继续后续阶段。
GOOGLE_BUDGET_SECONDS = float(os.environ.get("GOOGLE_TRANSLATE_BUDGET_SECONDS") or 60)
# Google 连续失败 N 次即熔断（本轮不再尝试 Google），避免 × 条数的线性放大。
GOOGLE_MAX_CONSECUTIVE_FAILURES = 3
# Google 兜底并发度。免费端点无 key、可容忍，用线程池把串行等待压成并行。
GOOGLE_MAX_WORKERS = 8

# ---------------------------------------------------------------------------
# OpenRouter 路由池配置（v3.3）
# ---------------------------------------------------------------------------
# 「路由」= (api_key, model) 的一个组合。免费额度**按账号计**（key 维度），
# 但单个模型的可用性/限流是**按模型计**（model 维度），两个维度都要轮换，
# 可用容量才是 keys × models，而不是 max(keys, models)。
#
# 时间放大：worst_case = 路由数 × 单次超时。所以必须同时有
#   1) 单批路由尝试次数上限（防止一个批次把整轮预算吃光）
#   2) 整个 AI 阶段的墙上时钟预算（防止 80 条 × N 路由线性放大）
#
# 预算取值依据（实测 run 36967071191）：AI 阶段 240s 只够 17 条路由 —— 免费模型
# 每次 8 条批量请求约 17s，50 条标题要 7 批以上。240s 用尽后剩 4 条标题转 Google，
# 而 Google 在 GitHub runner 上**瞬间**失败（3 次 <0.4s 全部 ConnectionError，
# 兜底熔断）—— 也就是说兜底并不存在，预算耗尽就等于**永久丢掉**这些标题。
# 480s 覆盖约 28 条路由，足够 50 条标题走完并留出重试余量；上限由外层兜住：
# 「Update data」step 20min、job 40min，实测该 step 除翻译外仅约 84s。
AI_TRANSLATE_BUDGET_SECONDS = float(os.environ.get("AI_TRANSLATE_BUDGET_SECONDS") or 480)
# 同一个批次最多换几条路由重试（1 = 不重试，直接交给 Google 兜底）
MAX_ROUTE_TRIES_PER_BATCH = max(1, int(os.environ.get("AI_MAX_ROUTE_TRIES_PER_BATCH") or 3))
# 同一个模型连续几次「200 但输出不可解析」后淘汰它。
# 实测 run 36967871798：5 个模型全部不守输出约定，80 条路由烧掉 76 条（约 228 秒）
# 却零产出。这类失败是**模型级**的（换 key 无用），必须能定向淘汰。
UNPARSEABLE_LIMIT = max(1, int(os.environ.get("AI_UNPARSEABLE_LIMIT") or 2))
# 单条 OpenRouter 请求超时（秒）
OPENROUTER_TIMEOUT = int(os.environ.get("OPENROUTER_TIMEOUT") or 30)
# 是否要求模型关闭思维链。翻译是纯转换任务，思维链既浪费 token 又可能把
# max_tokens 吃光导致 content 为空。取 "auto" 时不发送该字段。
OPENROUTER_REASONING = (os.environ.get("OPENROUTER_REASONING") or "off").strip().lower()

# ---------------------------------------------------------------------------
# Index-Translate（B站官方免费翻译 API）配置
# ---------------------------------------------------------------------------
# 2026-10-20：B站 Index LLM 团队开源的翻译模型家族（基于 Qwen3.5，Apache-2.0），
# 并提供一个**完全 OpenAI 兼容的免费公共服务** https://index-translate.bilibili.com/v1 。
# GitHub: https://github.com/bilibili/Index-Translate
#
# 为什么接它（全部实测，2026-10-20，不是宣传）：
#   1) 免费且**无需 API Key**。OpenRouter 免费额度是**平台级 50 次/天**，多账号
#      组池不能乘以账号数（官方原话 "we govern capacity globally"），这是当前
#      AI 翻译的实际天花板；Index-Translate 不受该口径约束。
#   2) 快：批量 8 条实测 2.8s / 8s / 13s（服务端负载波动大），OpenRouter 免费
#      模型同样批量约 17s。
#   3) 专门的翻译模型：术语保留、格式维持是它的设计目标，实测品牌名保留率更高。
#   4) **GitHub runner 可达**（run 39412653380 实测：TLS 握手 0.108s，
#      连发 8 次全部 200）。Google 兜底当年就是没过这一关——本地连通、
#      runner 上 3 次 <0.4s 全失败，于是「兜底」根本不存在。
#
# 与 OpenRouter 池的关系：Index-Translate 是**首选**；它失败 / 不守格式 / 超预算
# 时，标题交给 OpenRouter 池；最后才是 Google。三级都是普通 HTTP 调用，
# 不引入任何常驻进程 / 数据库 / 付费服务，零成本架构不变。
#
# ⚠️ 它是**第三方公共服务，没有任何 SLA 承诺**（实测出现过偶发 504）。
#    所以绝不能只依赖它：必须有 OpenRouter 兜底 + 单批重试 + 连续失败放弃
#    + 墙上时钟预算。否则就是把 Google 兜底的坑再踩一遍。
INDEX_TRANSLATE_API_URL = (
    os.environ.get("INDEX_TRANSLATE_API_URL")
    or "https://index-translate.bilibili.com/v1/chat/completions"
)
# 注意：API 的模型名是 Index-Translate-35B-A3B，**不带** `-preview` 后缀
# （HuggingFace 权重名才是 IndexTeam/Index-Translate-35B-A3B-preview）。
INDEX_TRANSLATE_MODEL = (
    os.environ.get("INDEX_TRANSLATE_MODEL") or "Index-Translate-35B-A3B"
)
# 官方示例用这个 UA；服务端看起来不强制，但跟着官方走最稳。
INDEX_TRANSLATE_USER_AGENT = "Index-Translate-Client/1.0"
# 单条请求超时。实测 2.8-13s，偶发更长；留足余量但别拖到 job 超时。
INDEX_TRANSLATE_TIMEOUT = int(os.environ.get("INDEX_TRANSLATE_TIMEOUT") or 45)
# 描述翻译阶段的单次请求超时上限（秒）。
# 实测 run 49566944534：该阶段总预算 30s，而请求超时直接取了「剩余预算」= 30s，
# 于是**一个**挂住的请求就把整段预算吃光 —— 日志「成功 0/40 条」且白等 30 秒。
# 正常批次 7-9s 返回，把单次超时钉在 15s 才能在一次挂起后还有余量重试。
INDEX_TRANSLATE_DESC_REQUEST_TIMEOUT = float(
    os.environ.get("INDEX_TRANSLATE_DESC_TIMEOUT") or 15
)
# Index-Translate 阶段的墙上时钟子预算（秒）。它独占这份预算，剩余留给 OpenRouter。
# 8 条/批实测 2.8-13s，80 条标题 = 10 批 ≈ 30-130s，180s 足够并含重试余量。
INDEX_TRANSLATE_BUDGET_SECONDS = float(
    os.environ.get("INDEX_TRANSLATE_BUDGET_SECONDS") or 180
)
# 单个批次在本阶段最多重试几次（换来的标题失败要退回队列重试，但不能死磕）
INDEX_TRANSLATE_MAX_TRIES = max(1, int(os.environ.get("INDEX_TRANSLATE_MAX_TRIES") or 2))
# 连续几次请求失败就放弃 Index-Translate 阶段，剩余标题转交 OpenRouter。
# 实测偶发 504，给 3 次容错；再高就是在浪费墙上时钟。
INDEX_TRANSLATE_MAX_CONSECUTIVE_FAILURES = max(
    1, int(os.environ.get("INDEX_TRANSLATE_MAX_CONSECUTIVE_FAILURES") or 3)
)
# 默认启用。第三方免费服务随时可能撤下，所以留了逃生口，也保留了 OpenRouter 兜底。
INDEX_TRANSLATE_ENABLED = (
    os.environ.get("INDEX_TRANSLATE_ENABLED", "1").strip().lower()
    not in {"0", "false", "no", "off", "none"}
)

# Index-Translate 专用的批量提示词。
# 不能直接复用 AI_BATCH_TRANSLATE_SYSTEM_PROMPT：实测（2026-10-20）复用时
# "Anthropic" 被音译成「安赛克」—— 原提示词只举例了 GPT-5/Claude/OpenAI，
# 模型于是认为没点名的公司可以音译。所以这里把「不要音译」写死成显式约束。
INDEX_TRANSLATE_BATCH_SYSTEM_PROMPT = (
    "你是专业的中英科技新闻翻译官。将以下编号的英文标题逐条翻译成简洁准确的中文。\n"
    "要求：\n"
    "1) 公司名、产品名、模型名、技术术语、版本号一律保留英文原文"
    "（如 Anthropic、Claude、GPT-5、OpenAI），不要音译成中文；\n"
    "2) 译文自然流畅，符合中文新闻标题习惯；\n"
    "3) 严格按原编号顺序输出，每行一条，格式：编号. 中文译文；\n"
    "4) 直接输出结果，不要任何解释或额外内容。"
)

# ---------------------------------------------------------------------------
# description 翻译（走同一个免费 Index-Translate 后端 + 缓存）
# ---------------------------------------------------------------------------
# 为什么不再用 OpenRouter 翻 description（2026-12 实测 run 49319837917）：
#   - 标题已由免费的 Index-Translate 翻完（80/80），但 enrich() 仍逐条把
#     description 丢给 OpenRouter 池：54 条 × 每条一条路由 = 49 次请求、90 秒，
#     撞上一个返回空内容的坏模型还不淘汰，死循环重试；
#   - 更要命的是它把 10 个 key 的免费配额在 Stage 4 就烧光/触顶，Stage 6 的
#     TL;DR 随后 1 秒内全部 429 —— 「TL;DR 覆盖率 0%」的直接推手之一；
#   - description 每轮都会被重新抓取重建，没有缓存就等于**每轮重复付费**。
# 现在：description 也在 Index-Translate 阶段批量翻（同一份免费额度），
# 结果按 URL 写入 title-zh-cache（前缀 desc::），每个条目一辈子只翻一次。
DESC_CACHE_PREFIX = "desc::"
# description 翻译阶段的墙上时钟子预算（秒）与每轮最多处理的条数。
# description 是次要字段（Top 条目有 TL;DR 后会直接替换它），不值得为它拖慢整轮：
# 实测 run 49561296924 冷启动时 655 条待译，90s 只译出 104 条且把 Stage 4 拉到
# 335 秒。按 hotness 取前 N 条 + 30s 预算后，首轮 ~15-20s，之后有缓存只译新条目。
INDEX_TRANSLATE_DESC_BUDGET_SECONDS = float(
    os.environ.get("INDEX_TRANSLATE_DESC_BUDGET_SECONDS") or 30
)
INDEX_TRANSLATE_DESC_MAX_ITEMS = max(
    0, int(os.environ.get("INDEX_TRANSLATE_DESC_MAX_ITEMS") or 40)
)
# 单条 description 送去翻译前截断到的字符数（摘要只需要前几句）
INDEX_TRANSLATE_DESC_MAX_CHARS = 300
INDEX_TRANSLATE_DESC_SYSTEM_PROMPT = (
    "你是专业的中英科技新闻翻译官。将以下编号的英文新闻摘要逐条翻译成简洁准确的中文。\n"
    "要求：\n"
    "1) 公司名、产品名、模型名、技术术语、版本号一律保留英文原文，不要音译；\n"
    "2) 译文自然流畅，保留原意，不要添加原文没有的信息；\n"
    "3) 严格按原编号顺序输出，每行一条，格式：编号. 中文译文；\n"
    "4) 直接输出结果，不要任何解释或额外内容。"
)

# ---------------------------------------------------------------------------
# 全局熔断器 — 429/402/403 连续失败达阈值后切断所有 AI 翻译
# ---------------------------------------------------------------------------

MAX_CONSECUTIVE_FAILURES = 3  # 连续失败 N 次触发熔断

_ai_circuit_broken = False              # 熔断标志
_ai_consecutive_failures = 0            # 连续失败计数
_circuit_breaker_lock = threading.Lock() # 线程安全

# Google 兜底熔断器（与 AI 熔断器独立：AI 熔断后正是 Google 兜底最吃力的时候）
_google_circuit_broken = False
_google_consecutive_failures = 0
_google_lock = threading.Lock()


def _mark_google_failure() -> bool:
    """记录一次 Google 兜底失败。返回 True 表示 Google 兜底已熔断。"""
    global _google_circuit_broken, _google_consecutive_failures
    with _google_lock:
        _google_consecutive_failures += 1
        if _google_consecutive_failures >= GOOGLE_MAX_CONSECUTIVE_FAILURES:
            if not _google_circuit_broken:
                _google_circuit_broken = True
                logger.warning(
                    "[Google 熔断器] 连续 %d 次 Google 翻译失败，本轮跳过剩余 Google 兜底"
                    "（剩余标题保留英文原标题，不再消耗流水线时间）。",
                    _google_consecutive_failures,
                )
            return True
        return False


def _mark_google_success() -> None:
    global _google_consecutive_failures
    with _google_lock:
        _google_consecutive_failures = 0


def is_google_circuit_broken() -> bool:
    with _google_lock:
        return _google_circuit_broken


def reset_google_circuit_breaker() -> None:
    global _google_circuit_broken, _google_consecutive_failures
    with _google_lock:
        _google_circuit_broken = False
        _google_consecutive_failures = 0


def _mark_ai_failure() -> bool:
    """记录一次 AI 调用失败。返回 True 表示已触发熔断。"""
    global _ai_circuit_broken, _ai_consecutive_failures
    with _circuit_breaker_lock:
        _ai_consecutive_failures += 1
        if _ai_consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            if not _ai_circuit_broken:
                _ai_circuit_broken = True
                logger.warning(
                    "[AI 熔断器] 连续 %d 次 AI 翻译失败，触发全局熔断！"
                    "后续所有 AI 翻译将跳过，降级至 Google Translate。",
                    _ai_consecutive_failures,
                )
            return True
        return False


def trip_circuit_breaker(reason: str = "手动触发") -> None:
    """立即触发全局熔断（例如所有 key 均已标记耗尽时）。"""
    global _ai_circuit_broken
    with _circuit_breaker_lock:
        if not _ai_circuit_broken:
            _ai_circuit_broken = True
            logger.warning("[AI 熔断器] 触发全局熔断原因：%s。后续 AI 翻译跳过。", reason)


def _mark_ai_success() -> None:
    """记录一次 AI 调用成功，重置连续失败计数。"""
    global _ai_consecutive_failures
    with _circuit_breaker_lock:
        _ai_consecutive_failures = 0


def _is_circuit_broken() -> bool:
    """检查熔断器是否已触发。"""
    with _circuit_breaker_lock:
        return _ai_circuit_broken


def reset_circuit_breaker() -> None:
    """重置熔断器（供测试和新 Pipeline 运行时调用）。"""
    global _ai_circuit_broken, _ai_consecutive_failures
    with _circuit_breaker_lock:
        _ai_circuit_broken = False
        _ai_consecutive_failures = 0


# ---------------------------------------------------------------------------
# 翻译缓存管理
# ---------------------------------------------------------------------------

def load_title_zh_cache(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if str(k).strip() and str(v).strip()}
    except Exception:
        pass
    return {}


def safeguard_title_zh_cache(title_cache_path: Path, new_cache: dict[str, str]) -> None:
    """检查原缓存文件大小，若新生成的缓存出现断崖式暴跌，拒绝写入并生成备份。"""
    from core.utils import atomic_write_text

    if not title_cache_path.exists():
        return

    try:
        with open(title_cache_path, "r", encoding="utf-8") as old_f:
            old_cache = json.load(old_f)
    except Exception as e:
        logger.warning("Failed to load old cache for safeguard checks: %s", e)
        return

    if isinstance(old_cache, dict) and len(old_cache) > 100:
        if len(new_cache) < len(old_cache) * 0.5:
            bak_path = title_cache_path.with_suffix(".json.bak")
            try:
                atomic_write_text(bak_path, json.dumps(old_cache, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as e:
                logger.warning("Failed to write backup cache file: %s", e)
            raise ValueError(
                f"Translation cache data plummeted suspiciously from {len(old_cache)} to {len(new_cache)} entries! "
                f"Aborted write to protect translation data. Previous cache backed up to {bak_path}."
            )


# ---------------------------------------------------------------------------
# Google Translate 免费 API（兜底方案）
# ---------------------------------------------------------------------------

def _no_retry_session(session: requests.Session) -> requests.Session:
    """返回一个**禁用重试**的 session。

    复用 create_session() 的 Retry(total=3, backoff_factor=0.8) 有两个害处：
      1) 端点不可达时单条耗时 = 3 次重试 × (超时 + 退避) ≈ 4x，N 条串行即线性放大
         （v3.1 曾因此把流水线卡死 39 分钟）；
      2) 429 被 urllib3 吞掉重试 3 次后抛 ResponseError，日志里只剩
         `too many 429 error responses` —— **看不到是哪个 key / 哪个模型被限流**，
         属于「不可观测 ⇒ 不可断言」。重试由上层路由池负责，HTTP 层不该自己重试。
    """
    s = requests.Session()
    adapter = HTTPAdapter(max_retries=Retry(total=0, connect=0, read=0))
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    # 继承调用方 UA / 语言头，保证行为与主 session 一致
    if getattr(session, "headers", None):
        s.headers.update(session.headers)
    return s


def _google_session(session: requests.Session) -> requests.Session:
    """Google 兜底专用 session（禁用重试）。"""
    return _no_retry_session(session)


def _openrouter_session(session: requests.Session) -> requests.Session:
    """OpenRouter 专用 session（禁用重试）。

    429 必须原样暴露给路由池，才能判定「这个 key 的免费额度用完了」并换下一个 key。
    """
    return _no_retry_session(session)


def _index_translate_session(session: requests.Session) -> requests.Session:
    """Index-Translate 专用 session（禁用重试）。

    与 `_openrouter_session` / `_google_session` 刻意分开：它是**另一个上游**，
    共用工厂会让「给 OpenRouter 打补丁」顺手改到别处的行为，也让测试无法只拦住
    其中一个。（`_no_retry_session` 的复用才是刻意共享的那一层。）
    """
    return _no_retry_session(session)


def _index_translate_post(
    session: requests.Session,
    *,
    system_prompt: str,
    user_text: str,
    max_tokens: int,
    timeout: int = INDEX_TRANSLATE_TIMEOUT,
    outcome: dict[str, Any] | None = None,
) -> str | None:
    """向 B站 Index-Translate 免费 API 发一次请求，返回 message.content；失败返回 None。

    失败原因经 `outcome` 回传（status / http / body），让上层能区分「网络不可达」
    「被限流」「服务端 5xx」并做不同处置 —— 否则又变成一行无信息 warning，
    属于「不可观测 ⇒ 不可断言」。

    注意：这里**没有** key / model 两个维度可以淘汰（不需要 key，模型只有一个），
    所以 outcome 不需要参与 `_apply_route_outcome` 的淘汰逻辑；上层用
    「单批重试 + 连续失败放弃」兜住。
    """
    headers = {
        "Content-Type": "application/json",
        "User-Agent": INDEX_TRANSLATE_USER_AGENT,
    }
    payload: dict[str, Any] = {
        "model": INDEX_TRANSLATE_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
        "temperature": 0.0,
        "max_tokens": max_tokens,
        # 必须关掉思维链：否则 CoT 文本会混在译文里（该模型的模板默认会输出思考过程）。
        # 官方示例与本地代理都硬编码了这一项，照抄。
        "chat_template_kwargs": {"enable_thinking": False},
    }

    def _record(status: str, **extra: Any) -> None:
        if outcome is not None:
            outcome.update({"status": status, "model": INDEX_TRANSLATE_MODEL, **extra})

    try:
        resp = _index_translate_session(session).post(
            INDEX_TRANSLATE_API_URL, headers=headers, json=payload, timeout=timeout
        )
    except requests.exceptions.RequestException as exc:
        # 常规网络失败（连接被拒 / 超时 / DNS 失败）
        logger.warning("[Index-Translate] 请求失败：%s", exc)
        _record("network_error", error=str(exc)[:200])
        return None
    except Exception as exc:
        # 兜底绝不抛给上层：任何意外（包括测试期 URL 层守卫抛出的 RuntimeError）
        # 都只能算是「这一批没译出来」，绝不能把整轮翻译掀翻。
        logger.warning("[Index-Translate] 请求出现非网络异常：%r", exc)
        _record("unexpected_error", error=repr(exc)[:200])
        return None

    if resp.status_code == 200:
        try:
            data = resp.json()
        except ValueError:
            _record("bad_json", http=200)
            return None
        choices = data.get("choices") if isinstance(data, dict) else None
        if not choices:
            _record("empty", http=200)
            return None
        content = str((choices[0].get("message") or {}).get("content") or "").strip()
        if not content:
            _record("empty", http=200)
            return None
        _record("ok", http=200)
        return content

    # HTTP 层失败：把状态码和响应体都记下来。只记「非 200」等于又回到
    # 「看不到原因的失败」—— body 里才有直接原因（限流 / 上游拥塞 / 参数错）。
    body = (resp.text or "")[:300]
    status_map = {429: "rate_limited", 400: "bad_request", 404: "not_found"}
    status = status_map.get(resp.status_code, "server_error" if resp.status_code >= 500 else "http_error")
    _record(status, http=resp.status_code, body=body)
    logger.warning(
        "[Index-Translate] HTTP %d（%s）；body=%s",
        resp.status_code, status, body,
    )
    return None


def _ai_translate_batch_index(
    session: requests.Session,
    titles: list[str],
    *,
    timeout: int = INDEX_TRANSLATE_TIMEOUT,
    outcome: dict[str, Any] | None = None,
    system_prompt: str | None = None,
    max_tokens: int | None = None,
) -> list[str | None]:
    """用 Index-Translate 批量翻译标题，复用同一套编号解析器。

    返回值与 `_ai_translate_batch` 完全对齐：成功给译文，失败给 None，
    所以上层可以同一套代码处理两个后端。
    """
    if not titles:
        return []

    numbered_input = "\n".join(f"{i + 1}. {title}" for i, title in enumerate(titles))
    content = _index_translate_post(
        session,
        system_prompt=system_prompt or INDEX_TRANSLATE_BATCH_SYSTEM_PROMPT,
        user_text=numbered_input,
        max_tokens=max_tokens if max_tokens is not None else max(150 * len(titles), 512),
        timeout=timeout,
        outcome=outcome,
    )
    if content is None:
        return [None] * len(titles)

    parsed = _parse_batch_result(content, titles)
    missing = sum(1 for item in parsed if not item)
    if missing:
        logger.warning(
            "[Index-Translate] 返回了内容，但只解析出 %d/%d 条译文 —— 输出不符合"
            "「编号. 译文」约定。原始输出（前 300 字符）：%s",
            len(titles) - missing, len(titles), content[:300].replace("\n", "\\n"),
        )
    if outcome is not None:
        wiped_out = missing == len(titles)
        outcome["unparseable"] = len(titles) if wiped_out else 0
        if wiped_out:
            outcome["raw_head"] = content[:300]
    return parsed


def _run_index_translate_phase(
    session: requests.Session,
    pending: list[tuple[dict[str, Any], str]],
    cache: dict[str, str],
    *,
    budget_seconds: float | None = None,
) -> tuple[list[tuple[dict[str, Any], str]], int]:
    """三级翻译链路的第一级：B站 Index-Translate 免费 API。

    返回 (仍未译出的条目, 本轮成功条数)。调用方把剩余条目交给下一级
    （OpenRouter 路由池），最后才是 Google 兜底。

    `budget_seconds` 由调用方传入（通常已被总预算划走一份），默认取模块常量。
    不传参而让本函数自己读常量的做法有个漏洞：当 `INDEX_TRANSLATE_BUDGET_SECONDS`
    大于总 AI 预算时，外层扣掉了 OpenRouter 的份额，本阶段却仍按大额度计时 ——
    两级各自的账都平，加起来就是超支。

    四条约束，每条都是踩坑换来的：

    1. **墙上时钟**：超限立即停并把剩余交下一级。worst_case = 批次数 × 重试 × 超时
       —— 单批 45s × 2 次重试 × 10 批 = 900s，足够把 job 拖到超时被 kill、
       其后所有步骤全 skip（run 36890199782 的 39 分钟就是这么来的）。
    2. **连续失败放弃**：连续 `INDEX_TRANSLATE_MAX_CONSECUTIVE_FAILURES` 个批次
       全军覆没就整体放弃。它是**第三方公共服务、无任何 SLA**（实测出现过 504），
       死磕等于把预算烧在注定失败的上游上。
    3. **单批重试上限**：某批全军覆没最多重试几次。服务端偶发 504，重试常能救回
       整批 8 条 —— 比整批换后端便宜得多。
    4. **成功即落缓存**：部分命中时已拿到的译文立刻写入 cache，绝不退回重译
       （重复消耗额度），只把没译出的交给下一级。
    """
    if budget_seconds is None:
        budget_seconds = INDEX_TRANSLATE_BUDGET_SECONDS
    budget_seconds = max(0.0, float(budget_seconds))

    total = len(pending)
    logger.info(
        "[Index-Translate] 阶段开始：%d 条待译，预算 %.0fs，每批 %d 条，"
        "单批重试 %d 次，连续 %d 批失败即放弃",
        total, budget_seconds, BATCH_SIZE,
        INDEX_TRANSLATE_MAX_TRIES, INDEX_TRANSLATE_MAX_CONSECUTIVE_FAILURES,
    )
    deadline = time.monotonic() + budget_seconds
    remaining: list[tuple[dict[str, Any], str]] = []
    translated = 0
    consecutive_failures = 0
    stopped_reason = ""

    index = 0
    while index < len(pending):
        if time.monotonic() >= deadline:
            stopped_reason = f"触及 {budget_seconds:.0f}s 子预算"
            break
        if consecutive_failures >= INDEX_TRANSLATE_MAX_CONSECUTIVE_FAILURES:
            stopped_reason = f"连续 {consecutive_failures} 批全军覆没"
            break

        batch = pending[index:index + BATCH_SIZE]
        index += BATCH_SIZE

        outcome: dict[str, Any] = {}
        results: list[str | None] = [None] * len(batch)
        exhausted_tries = False
        for _attempt in range(INDEX_TRANSLATE_MAX_TRIES):
            if time.monotonic() >= deadline:
                stopped_reason = "重试途中触及子预算"
                exhausted_tries = True
                break
            outcome = {}
            results = _ai_translate_batch_index(
                session, [title for _, title in batch], outcome=outcome
            )
            if any(results):
                break  # 有进展就不再重试，剩余交给下一级
        else:
            # 重试耗尽仍全军覆没 —— 原因由下面的收尾统一记录，不能静默
            exhausted_tries = True

        hit, missed = 0, []
        for (item, en_title), zh in zip(batch, results):
            if zh:
                cache[en_title] = zh
                hit += 1
            else:
                missed.append((item, en_title))

        if hit:
            translated += hit
            logger.info(
                "[Index-Translate] 本批 %d 条成功 %d，累计 %d/%d",
                len(batch), hit, translated, total,
            )
        else:
            consecutive_failures += 1
            if exhausted_tries:
                logger.warning(
                    "[Index-Translate] 本批 %d 条全军覆没（status=%s，http=%s），"
                    "这 %d 条转交 OpenRouter 池",
                    len(batch), outcome.get("status"), outcome.get("http", "-"), len(missed),
                )
        remaining.extend(missed)

        if stopped_reason:
            break
        if index < len(pending):
            # 免费公共服务，礼貌一点，也给 runner 留出余量
            time.sleep(0.3)

    if stopped_reason:
        # ⚠️ break 时 index 之后的批次**还没被处理**，必须一并交出去，
        # 否则这些标题会被静默丢掉（缓存里没有、Google 也可能不可达）。
        remaining.extend(pending[index:])
        logger.warning(
            "[Index-Translate] 阶段中止（%s）：已译 %d 条，剩余 %d 条转交 OpenRouter 池",
            stopped_reason, translated, len(remaining),
        )
    logger.info(
        "[Index-Translate] 阶段结束：成功 %d 条，剩余 %d 条转交下一级",
        translated, len(remaining),
    )
    return remaining, translated


def _run_index_translate_descriptions(
    session: requests.Session,
    items: list[dict[str, Any]],
    cache: dict[str, str],
    *,
    budget_seconds: float | None = None,
) -> int:
    """用 Index-Translate 批量翻译英文 description，结果按 URL 落缓存。

    返回本轮新译出的条数。任何异常 / 超预算都只停止本阶段，绝不影响标题与主流程。
    缓存键为 `desc::<normalized_url>`，与标题译文共用 title-zh-cache 文件。
    """
    if budget_seconds is None:
        budget_seconds = INDEX_TRANSLATE_DESC_BUDGET_SECONDS
    budget_seconds = max(0.0, float(budget_seconds))
    if budget_seconds <= 0:
        return 0

    # 只翻译最值得看的前 N 条（按 hotness 降序）：description 是次要字段，
    # 655 条全译既慢（实测 90s 只译出 104 条）又没必要。
    if INDEX_TRANSLATE_DESC_MAX_ITEMS <= 0:
        return 0
    ordered = sorted(
        items,
        key=lambda it: int(it.get("hotness_score") or 0),
        reverse=True,
    )
    pending: list[tuple[dict[str, Any], str, str]] = []  # (item, cache_key, desc)
    seen: set[str] = set()
    for item in ordered:
        if len(pending) >= INDEX_TRANSLATE_DESC_MAX_ITEMS:
            break
        desc = str(item.get("description") or "").strip()
        if not desc or len(desc) < 20 or has_cjk(desc) or not is_mostly_english(desc):
            continue
        url = normalize_url(str(item.get("url") or ""))
        if not url:
            continue
        cache_key = DESC_CACHE_PREFIX + url
        if cache_key in cache or cache_key in seen:
            continue
        seen.add(cache_key)
        pending.append((item, cache_key, desc[:INDEX_TRANSLATE_DESC_MAX_CHARS]))

    if not pending:
        return 0

    deadline = time.monotonic() + budget_seconds
    translated = 0
    consecutive_failures = 0
    logger.info(
        "[Index-Translate] 描述翻译阶段开始：%d 条待译（上限 %d），预算 %.0fs，每批 %d 条",
        len(pending), INDEX_TRANSLATE_DESC_MAX_ITEMS, budget_seconds, BATCH_SIZE,
    )
    index = 0
    while index < len(pending):
        if time.monotonic() >= deadline:
            logger.warning(
                "[Index-Translate] 描述翻译触及 %.0fs 预算，剩余 %d 条保留原文",
                budget_seconds, len(pending) - index,
            )
            break
        if consecutive_failures >= INDEX_TRANSLATE_MAX_CONSECUTIVE_FAILURES:
            logger.warning(
                "[Index-Translate] 描述翻译连续 %d 批失败，放弃剩余 %d 条",
                consecutive_failures, len(pending) - index,
            )
            break

        batch = pending[index:index + BATCH_SIZE]
        index += BATCH_SIZE
        results: list[str | None] = [None] * len(batch)
        for _attempt in range(INDEX_TRANSLATE_MAX_TRIES):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # 单次请求超时取「剩余预算」与 15s 的较小值：既不越界（30s 预算
            # 不会拖成 70s），也不会让一个挂起的请求吃光整段预算（见常量注释）。
            results = _ai_translate_batch_index(
                session,
                [desc for _, _, desc in batch],
                system_prompt=INDEX_TRANSLATE_DESC_SYSTEM_PROMPT,
                max_tokens=max(220 * len(batch), 1024),
                timeout=max(
                    5.0,
                    min(INDEX_TRANSLATE_DESC_REQUEST_TIMEOUT, remaining),
                ),
            )
            if any(results):
                break

        hit = 0
        for (_, cache_key, _), zh in zip(batch, results):
            if zh and has_cjk(zh):
                cache[cache_key] = zh
                hit += 1
        if hit:
            translated += hit
            consecutive_failures = 0
        else:
            consecutive_failures += 1
        if index < len(pending):
            time.sleep(0.3)

    logger.info(
        "[Index-Translate] 描述翻译阶段结束：成功 %d/%d 条", translated, len(pending)
    )
    return translated


def translate_to_zh_cn(session: requests.Session, text: str) -> str | None:
    s = (text or "").strip()
    if not s:
        return None
    if is_google_circuit_broken():
        return None
    try:
        r = _google_session(session).get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": "zh-CN",
                "dt": "t",
                "q": s,
            },
            timeout=GOOGLE_TIMEOUT,
        )
        r.raise_for_status()
        payload = r.json()
        if not isinstance(payload, list) or not payload:
            _mark_google_failure()
            return None
        segs = payload[0]
        if not isinstance(segs, list):
            _mark_google_failure()
            return None
        translated = "".join(str(seg[0]) for seg in segs if isinstance(seg, list) and seg and seg[0])
        translated = translated.strip()
        if translated and translated != s:
            _mark_google_success()
            return translated
        _mark_google_failure()
    except Exception:
        _mark_google_failure()
        return None
    return None


# ---------------------------------------------------------------------------
# OpenRouter AI 翻译（高质量）— 集成熔断器
# ---------------------------------------------------------------------------

def _get_openrouter_keys() -> list[str]:
    """从环境变量获取 OpenRouter API keys（多账号池，逗号分隔）。

    去重保序：同一个 key 配两遍没有意义，还会让「所有 key 已耗尽」的判定失真。
    """
    keys_str = os.environ.get("OPENROUTER_KEYS", "")
    return list(dict.fromkeys(k.strip() for k in keys_str.split(",") if k.strip()))


def _get_openrouter_models() -> list[str]:
    """返回有序的模型回退链。

    优先级（实现见 core.utils.get_model_chain）：
      显式参数 > OPENROUTER_MODELS（逗号分隔）> OPENROUTER_MODEL（单个，向后兼容）
      > 内置默认链；本轮已判定下线的模型会被自动剔除。
    """
    from core.utils import get_model_chain

    return get_model_chain()


def _ai_translate_enabled() -> bool:
    return (
        os.environ.get("AI_TRANSLATE_ENABLED", "true").strip().lower()
        not in {"0", "false", "no", "off"}
    )


class _RouteCursor:
    """(key, model) 路由游标：**错位扫描**轮询 + 定向淘汰 + 全局预算。

    为什么需要「路由」这个概念：免费额度按**账号**计（key 轴），而模型是否在线、
    是否被上游 provider 限流按**模型**计（model 轴）。只轮换其中一条轴，可用容量
    就只有 max(keys, models)；两条轴都轮换才是 keys × models。

    ⚠️ 顺序不能「先把同一个模型的所有 key 试完」，也不能只换 key。429 有两个
    来源，方向相反：
      - OpenRouter 平台限额（按 key）→ 该换 key；
      - 上游 provider 限流/满载（按模型）→ 该换 model，同一模型的所有 key 都会被拒。
    固定按某一轴优先，一旦猜错方向，整个池就浪费在注定失败的组合上。
    实测 run 36964009801：按 model 优先，10 个 key 全撞在 qwen 一个模型上
    （该模型上游 provider 当时正限流）→ AI 翻译 0 条、80 条全降级 Google。
    错位扫描对两种失败都不敏感：**连续两次尝试的 key 和 model 都会变**，
    任一条轴被淘汰，下一次尝试立刻换到另一条轴；同时覆盖全部 keys × models。

    - 定向淘汰：平台限额淘汰 key、provider 限流淘汰 model、模型下线淘汰 model；
      网络抖动/5xx 两条轴都不淘汰（一次失败不足以断言资源坏了）。
    - 尝试次数上界 = keys × models，保证即使一条轴都没被淘汰也必然终止。
    - 墙上时钟预算：超出后 `available()` 立即转 False，上层停止 AI 阶段。
    """

    def __init__(self, keys: list[str], models: list[str], budget_seconds: float):
        self.keys = list(keys)
        self.models = list(models)
        self.dead_keys: set[str] = set()
        self.dead_models: set[str] = set()
        self.attempts = 0
        self.hard_failures = 0
        self._unparseable: dict[str, int] = {}
        self._deadline = time.monotonic() + max(0.0, budget_seconds)
        # 自上次路由池变化（key/model 被淘汰）以来的尝试次数。
        # 用「变化后清零」的计数器替代「历史累计 attempts」，可避免死路由的尝试
        # 把活路由的可用额度「吃掉」—— 这是 _live_routes bound 提前熔断的根因。
        self._attempts_since_change = 0

    def _live_keys(self) -> list[str]:
        return [k for k in self.keys if k not in self.dead_keys]

    def _live_models(self) -> list[str]:
        return [m for m in self.models if m not in self.dead_models]

    def out_of_budget(self) -> bool:
        return time.monotonic() >= self._deadline

    def cap_deadline(self, seconds: float) -> None:
        """把剩余预算收紧到不超过 seconds（只能收紧，不能放宽）。

        用于「剩余标题很少」的场景：Index-Translate 已经译完 75/80 条，剩下 8 条
        在路由池里轮询 80 秒仍全军覆没（实测 run 49561296924）。按批数估算
        合理预算后收紧，超出即交给 Google 兜底，不再把整轮预算耗在尾巴上。
        """
        self._deadline = min(self._deadline, time.monotonic() + max(0.0, seconds))

    def available(self) -> bool:
        return (
            bool(self._live_keys())
            and bool(self._live_models())
            and self._attempts_since_change < self._live_routes
            and not self.out_of_budget()
        )

    @property
    def total_routes(self) -> int:
        """原始配置时的路由总数（只用于统计展示，不用于终止判断）。"""
        return len(self.keys) * len(self.models)

    @property
    def _live_routes(self) -> int:
        """当前仍活着的路由数 = live_keys × live_models。

        用 live 计数作为终止上界，避免模型/key 被淘汰后仍反复重试注定失败的组合。
        实测 run 36970496683：5 个模型被淘汰后只剩 3 个，原始 bound 80 让后 50 次
        尝试全是重复浪费（约 150 秒预算）。
        """
        return max(0, self.live_keys * self.live_models)

    @property
    def live_keys(self) -> int:
        return len(self.keys) - len(self.dead_keys)

    @property
    def live_models(self) -> int:
        return len(self.models) - len(self.dead_models)

    def next_route(self) -> tuple[str, str] | None:
        """按**错位扫描**给出下一条 (key, model)。

        枚举方式是「外层 model 偏移量 r，内层 key 下标 i」：
            key   = live_keys[i]
            model = live_models[(i + r) % M]
        其中 i = attempts % K，r = (attempts // K) % M。

        为什么不是「两条轴同时 +1」的朴素对角线：那种写法在环面上的周期是
        lcm(K, M)，**不是** K × M —— 例如 2 key × 2 model 只走得到 2 个组合，
        另外 2 个永远试不到。错位扫描对每个 i 遍历全部 M 个模型，覆盖完整的
        K × M；同时因为 i 每步 +1，**连续两次尝试的 key 和 model 都会变**，
        保留了「不把池浪费在注定失败的组合上」这一关键性质。
        """
        if not self.available():
            return None
        live_keys = self._live_keys()
        live_models = self._live_models()
        k_count = len(live_keys)
        m_count = len(live_models)
        i = self.attempts % k_count
        r = (self.attempts // k_count) % m_count
        key = live_keys[i]
        model = live_models[(i + r) % m_count]
        self.attempts += 1
        self._attempts_since_change += 1
        return key, model

    def mark_key_exhausted(self, key: str, reason: str = "额度耗尽/被限流") -> None:
        """OpenRouter **平台**限额（按 key）→ 这个账号本轮已用完 → 淘汰 key。

        判据是响应**带** `X-RateLimit-*` 头：那是平台在按账号计数。
        """
        if key in self.dead_keys:
            return
        self.dead_keys.add(key)
        self.hard_failures += 1
        self._attempts_since_change = 0
        masked = f"{key[:6]}...{key[-4:]}" if len(key) > 10 else "short-key"
        logger.warning(
            "[AI Route] key %s %s，已淘汰（剩余 key %d/%d）",
            masked, reason, self.live_keys, len(self.keys),
        )

    def mark_model_dead(
        self, model: str, reason: str = "模型不可用（HTTP 400/404）", *, retired: bool = True
    ) -> None:
        """把**这个模型**从本轮路由池中淘汰（而不是换 key）。两种情形共用：

          - 400/404（`retired=True`）：模型名不存在或已被上游撤下 —— 这个模型
            对**所有**消费方都无效，同步给 `core.utils._DEAD_MODELS`；
          - 429 但**不带** `X-RateLimit-*` 头（`retired=False`）：上游 provider
            限流/满载，这是**按模型**计的 —— 同一模型换任何 key 都会被拒，换 key
            纯属浪费。但它只是**这一轮暂时**不可用，模型本身没坏，故**不**同步给
            全局注册表，以免连带压制 notifier / analyst_agent 对该模型的使用。
        """
        if model in self.dead_models:
            return
        self.dead_models.add(model)
        self.hard_failures += 1
        self._attempts_since_change = 0
        logger.warning(
            "[AI Route] 模型 %s %s，已淘汰（剩余模型 %d/%d）",
            model, reason, self.live_models, len(self.models),
        )
        if not retired:
            return
        try:
            from core.utils import mark_model_dead as _mark_dead

            _mark_dead(model)  # 同步给其他消费方（notifier / analyst_agent）
        except Exception:
            pass

    def note_unparseable(self, model: str) -> bool:
        """记录一次「HTTP 200 且内容非空，但一条译文都解析不出来」。

        这是**模型级**属性（这个模型不会按约定格式输出），不是瞬时抖动 —— 换 key
        无用，只有换模型才有意义。但一次不足以断言，故设阈值
        `UNPARSEABLE_LIMIT`。达到阈值即淘汰该模型（`retired=False`：模型本身没坏，
        只是不适合这个任务，不该进全局黑名单）。

        为什么要专门处理：实测 run 36967871798 里 5 个模型全部输出不可解析，
        80 条路由被烧掉 76 条（每条约 3 秒 ≈ 228 秒预算）却零产出。没有这层，
        路由池就会被「注定失败的组合」吃掉。
        """
        count = self._unparseable.get(model, 0) + 1
        self._unparseable[model] = count
        if count < UNPARSEABLE_LIMIT:
            return False
        self.mark_model_dead(
            model, reason=f"连续 {count} 次输出不符合「编号. 译文」约定", retired=False
        )
        return True

    def summary(self) -> str:
        return (
            f"尝试 {self.attempts}/{self.total_routes} 条路由，淘汰 {self.hard_failures} 次；"
            f"可用 key {self.live_keys}/{len(self.keys)}，可用模型 {self.live_models}/{len(self.models)}"
        )


def _apply_route_outcome(
    cursor: _RouteCursor, api_key: str, model: str, outcome: dict[str, Any]
) -> None:
    """把一次请求的结构化失败原因翻译成路由池的淘汰动作。

    关键区别（这是「多账号池形同虚设」的根因，务必分清）：
      - key_exhausted（429/402/403 且**带** X-RateLimit-* 头）→ OpenRouter 平台
        按**账号**计的限额用完了 → 淘汰这个 key，换 key 就能恢复；
      - provider_rate_limited（429 但**不带** X-RateLimit-* 头）→ 上游 provider
        按**模型**计的限流/满载 → 淘汰这个 model，换 key 无用（所有 key 都会被拒）；
      - model_error（400/404）      → 淘汰**这个模型**，换模型就可能恢复；
      - unparseable / invalid_output（HTTP 200 但输出不符合约定）→ 达到阈值后淘汰
        **这个模型**：换 key 无用（同一个模型换个账号照样不守格式）；
      - 其余（网络抖动 / 5xx / 空内容 / 解析失败）→ 两维都不淘汰，
        因为一次失败不足以断言「这个 key 或这个模型坏了」。它们由单批尝试次数
        上限和全局预算兜住，不会无限重试。

    实测 run 36964009801：429 响应不带 X-RateLimit-* 头，即上游 provider 限流；
    而当时顺序是「model 外层 / key 内层」，10 个账号全撞在同一个模型上 →
    AI 翻译 0 条。故此处必须把两个来源分开，否则淘汰方向会完全相反。

    实测 run 36967871798：5 个模型全部「200 但输出不可解析」，80 条路由烧掉 76 条
    却零产出、零日志。故新增 unparseable 归因。
    """
    status = str(outcome.get("status") or "")
    if status == "key_exhausted":
        cursor.mark_key_exhausted(api_key)
    elif status == "provider_rate_limited":
        cursor.mark_model_dead(
            model, reason="被上游 provider 限流/满载（429 无平台限额头）", retired=False
        )
    elif status == "model_error":
        cursor.mark_model_dead(model)
    elif status in {"ok", "invalid_output"} and outcome.get("unparseable"):
        cursor.note_unparseable(model)


def _openrouter_post(
    session: requests.Session,
    *,
    api_key: str,
    model: str,
    system_prompt: str,
    user_text: str,
    max_tokens: int,
    temperature: float,
    timeout: int,
    outcome: dict[str, Any] | None = None,
) -> str | None:
    """向 OpenRouter 发一次请求，返回 message.content；失败返回 None。

    通过 `outcome` 回传**结构化**失败原因（status / http / model），让上层路由池能
    区分「key 被限流」和「模型下线」并做不同的淘汰决策。此前所有失败在日志里长得
    一模一样（一行 warning），既无法归因也无法自动恢复 —— 属于「不可观测 ⇒ 不可断言」。
    """
    if not api_key or not model:
        return None

    referer = os.environ.get("OPENROUTER_HTTP_REFERER") or "https://github.com/LearnPrompt/ai-news-radar"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": referer,
        "X-Title": os.environ.get("OPENROUTER_APP_TITLE") or "AI News Radar",
    }
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if OPENROUTER_REASONING != "auto":
        # 翻译是纯转换任务，不需要思维链；关掉它可避免推理内容吃光 max_tokens
        # 导致 content 为空（推理型模型在短输出任务上最常见的静默失败）。
        payload["reasoning"] = {"enabled": False}

    def _record(status: str, **extra: Any) -> None:
        if outcome is not None:
            outcome.update({"status": status, "model": model, **extra})

    def _send(body: dict[str, Any]):
        try:
            return _openrouter_session(session).post(
                OPENROUTER_API_URL, headers=headers, json=body, timeout=timeout
            )
        except requests.exceptions.RequestException as exc:
            logger.warning("[AI Translate] 请求失败（模型 %s）：%s", model, exc)
            _record("network_error", error=str(exc)[:200])
            return None

    resp = _send(payload)
    if resp is None:
        return None

    # 个别模型不接受 reasoning 字段 → 摘掉后重试一次，而不是把模型误判为下线
    if resp.status_code == 400 and "reasoning" in payload and "reasoning" in (resp.text or "").lower():
        logger.info("[AI Translate] 模型 %s 不支持 reasoning 字段，摘掉后重试一次", model)
        payload.pop("reasoning", None)
        resp = _send(payload)
        if resp is None:
            return None

    if resp.status_code == 200:
        try:
            data = resp.json()
        except ValueError:
            _record("bad_json", http=200)
            return None
        choices = data.get("choices") if isinstance(data, dict) else None
        if not choices:
            _record("empty", http=200)
            return None
        message = choices[0].get("message") or {}
        content = str(message.get("content") or "").strip()
        finish = choices[0].get("finish_reason")
        if not content:
            # 必须把「思维链吃光 max_tokens」和「模型返回垃圾」区分开，否则无法归因
            has_reasoning = bool(message.get("reasoning"))
            _record("empty_reasoning" if has_reasoning else "empty", http=200, finish_reason=finish)
            logger.warning(
                "[AI Translate] 模型 %s 返回空内容（finish_reason=%s，reasoning=%s）",
                model, finish, "有" if has_reasoning else "无",
            )
            return None
        _record("ok", http=200, finish_reason=finish)
        _mark_ai_success()
        return content

    if resp.status_code in {402, 403, 429}:
        # 429 有**两个来源，处置方向相反**，必须先分清再决定淘汰哪一维：
        #   (a) OpenRouter 平台限额（按 key）：响应带 X-RateLimit-Limit/-Remaining/-Reset
        #       → 这个账号今天的免费额度用完了 → 换 key。
        #   (b) 上游 provider 限流/满载（按 model）：响应**不带**这些头（可能带 Retry-After）
        #       → 同一个模型换任何 key 都会被拒 → 换 model，换 key 是浪费。
        # 判据只能是「响应头是否存在」。实测 run 36964009801 的 429 就不带
        # X-RateLimit-* 头 —— 若仍按 (a) 处理，10 个账号会全撞在同一个模型上。
        limit_info: dict[str, Any] = {}
        resp_headers = getattr(resp, "headers", None) or {}
        for name in ("X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset", "Retry-After"):
            value = resp_headers.get(name)
            if isinstance(value, str) and value:
                limit_info[name] = value

        platform_limited = bool(limit_info.get("X-RateLimit-Limit")) or bool(
            limit_info.get("X-RateLimit-Remaining")
        )
        # 响应体必须记下来：`X-RateLimit-*` 头的**缺失**只是间接证据，body 里才有
        # 直接原因（例如 "Rate limit exceeded: free-models-per-day" vs
        # "Provider returned error"）。只看头不看体，就是在用「没看到」推断「不存在」。
        body = (resp.text or "")[:300]
        if resp.status_code == 429 and not platform_limited:
            _record("provider_rate_limited", http=429, body=body, **limit_info)
            logger.warning(
                "[AI Translate] 模型 %s 被**上游 provider** 限流/满载（HTTP 429，"
                "响应无 X-RateLimit-* 头%s），换下一个**模型**；body=%s",
                model,
                "；" + str(limit_info) if limit_info else "",
                body,
            )
            return None

        _record("key_exhausted", http=resp.status_code, body=body, **limit_info)
        logger.warning(
            "[AI Translate] 模型 %s 被平台限流/额度不足（HTTP %d）%s，换下一个 key；body=%s",
            model,
            resp.status_code,
            "；平台限额 " + str(limit_info) if limit_info else "（响应未带 X-RateLimit-* 头）",
            body,
        )
        return None

    if resp.status_code in {400, 404}:
        _record("model_error", http=resp.status_code, body=(resp.text or "")[:200])
        logger.warning(
            "[AI Translate] 模型 %s 报 HTTP %d：%s", model, resp.status_code, (resp.text or "")[:200]
        )
        return None

    _record("server_error", http=resp.status_code, body=(resp.text or "")[:200])
    logger.warning(
        "[AI Translate] 模型 %s 返回 HTTP %d：%s", model, resp.status_code, (resp.text or "")[:200]
    )
    return None


def _resolve_model(model: str | None) -> str:
    """解析本次请求使用的模型：显式指定 > 模型链首个可用 > 兜底常量。"""
    if model:
        return model
    chain = _get_openrouter_models()
    return chain[0] if chain else DEFAULT_OPENROUTER_MODEL


def _ai_translate_single(
    session: requests.Session,
    text: str,
    api_key: str,
    *,
    model: str | None = None,
    system_prompt: str = AI_TRANSLATE_SYSTEM_PROMPT,
    max_tokens: int = 120,
    timeout: int = 15,
    outcome: dict[str, Any] | None = None,
) -> str | None:
    """通过 OpenRouter API 翻译单条文本。集成熔断器。

    注意：这里**不再**调用 `_mark_ai_failure()`。单次 HTTP 失败不能证明「整个
    key 池都不可用」—— 那正是旧逻辑 3 次失败就全局熔断、把多账号池彻底废掉的
    原因。失败原因经 `outcome` 上抛，由调用方按 key / model 维度分别淘汰。
    """
    if not text or not api_key:
        return None

    # 前置熔断检查
    if _is_circuit_broken():
        return None

    model = _resolve_model(model)
    content = _openrouter_post(
        session,
        api_key=api_key,
        model=model,
        system_prompt=system_prompt,
        user_text=text[:800],
        max_tokens=max_tokens,
        temperature=0.1,
        timeout=timeout,
        outcome=outcome,
    )
    if content is None:
        return None

    # 清理常见前缀。注意：旧写法把 \s 写成了字面量反斜杠+s（raw string 里多打了一个
    # 反斜杠），导致这个正则从来没生效过；这里顺手修掉。
    content = re.sub(r"^(翻译[：:]\s*|译文[：:]\s*)", "", content).strip()
    if content and has_cjk(content):
        return content

    if outcome is not None and outcome.get("status") == "ok":
        # 200 且非空，但输出里没有中文 → 判为无效输出，让上层换路由重试。
        # `unparseable` 与批量路径同名同义，供 `_apply_route_outcome` 做模型级淘汰。
        outcome["status"] = "invalid_output"
        outcome["unparseable"] = 1
        logger.warning("[AI Translate] 模型 %s 输出不含中文，判为无效：%s", model, content[:80])
    return None


def _ai_translate_batch(
    session: requests.Session,
    titles: list[str],
    api_key: str,
    *,
    model: str | None = None,
    timeout: int = 30,
    outcome: dict[str, Any] | None = None,
) -> list[str | None]:
    """通过 OpenRouter API 批量翻译标题（一次 API 调用翻译多条）。集成熔断器。

    失败原因经 `outcome` 上抛，由调用方按 key / model 维度分别淘汰。
    """
    if not titles or not api_key:
        return [None] * len(titles)

    # 前置熔断检查
    if _is_circuit_broken():
        return [None] * len(titles)

    model = _resolve_model(model)

    # 构建编号列表
    numbered_input = "\n".join(f"{i + 1}. {title}" for i, title in enumerate(titles))

    content = _openrouter_post(
        session,
        api_key=api_key,
        model=model,
        system_prompt=AI_BATCH_TRANSLATE_SYSTEM_PROMPT,
        user_text=numbered_input,
        # 150/条的余量 + 512 的地板：给推理型模型留出思维链空间，
        # 避免 content 还没开始输出就被 max_tokens 截断（表现为「空内容」）。
        max_tokens=max(150 * len(titles), 512),
        temperature=0.1,
        timeout=timeout,
        outcome=outcome,
    )
    if content is None:
        return [None] * len(titles)

    parsed = _parse_batch_result(content, titles)
    missing = sum(1 for item in parsed if not item)
    if missing:
        # ⚠️ 这里以前是**完全静默**的：HTTP 200、内容非空，但一条都解析不出来时，
        # 上层只看到 [None]*n，日志里一行痕迹都没有。实测 run 36967871798 因此
        # 烧掉 76 条路由（占 80 条的 95%）而**零输出、零日志**，事后无法归因。
        # 现在把原始输出留下 —— 「返回了什么」必须可观测。
        logger.warning(
            "[AI Translate] 模型 %s 返回了内容，但只解析出 %d/%d 条译文 —— 输出不符合"
            "「编号. 译文」约定。原始输出（前 300 字符）：%s",
            model, len(titles) - missing, len(titles), content[:300].replace("\n", "\\n"),
        )
    if outcome is not None:
        # 只有**全军覆没**才算「这个模型不守输出约定」；部分命中说明它会按格式输出，
        # 只是漏了几条 —— 那是抖动，不该用来淘汰模型。
        wiped_out = missing == len(titles)
        outcome["unparseable"] = len(titles) if wiped_out else 0
        if wiped_out:
            outcome["raw_head"] = content[:300]
    return parsed


# ---------------------------------------------------------------------------
# 批量输出的解析（对「格式漂移」宽容，但绝不猜）
# ---------------------------------------------------------------------------
# 免费模型（尤其中文母语模型）经常出现这些无害的格式漂移，此前每一条都会让整批
# 结果变成 None：
#   - 全角编号/句点：`１． 译文`、`1． 译文`
#   - markdown 强调与代码围栏：`**1. 译文**`、```1. 译文```
#   - 行首列表符号：`- 1. 译文`、`> 1. 译文`
#   - 漏掉编号：只输出四行译文
_FULLWIDTH_TRANSLATION = str.maketrans("０１２３４５６７８９．：（）", "0123456789.:()")
_LEADING_DECORATION = re.compile(r"^(?:[-*+>]\s+|#{1,6}\s+|\*{1,4}|_{1,4}|`{1,4})+")
_TRAILING_DECORATION = re.compile(r"(?:\*{1,2}|_{1,2}|`{1,3})$")

# 第一段：编号 + 标点分隔符（约定格式）。必须严格，否则正文里的数字会被当编号。
_STRICT_NUMBERED = re.compile(r"^(\d{1,3})\s*[.、)．:：]\s*(.+)$")
# 第二段：编号 + 空白分隔（`1 译文`）。只在第一段一条都没命中时才启用 ——
# 放宽到空白会让「3 天前发布的 GPT-5」这类正文被误判成第 3 条译文。
_LOOSE_NUMBERED = re.compile(r"^(\d{1,3})\s+(.+)$")


def _normalize_output_line(line: str) -> str:
    """剥掉 markdown 装饰、统一全角字符，让编号行能被稳定识别。"""
    text = line.strip().translate(_FULLWIDTH_TRANSLATION)
    if text.startswith("```"):
        text = text.lstrip("`").strip()
    if text.endswith("```"):
        text = text.rstrip("`").strip()
    text = _LEADING_DECORATION.sub("", text)
    text = _TRAILING_DECORATION.sub("", text)
    return text.strip()


def _extract_numbered(
    lines: list[str],
    pattern: "re.Pattern[str]",
    expected_count: int,
    norm_originals: list[str],
) -> list[str | None]:
    """按编号模式提取译文。对品牌名/专有名词宽容：若输出与原标题一致
    （无中文但内容相同），也算合法结果 —— 模型正确地决定无需翻译。
    """
    results: list[str | None] = [None] * expected_count
    for line in lines:
        match = pattern.match(line)
        if not match:
            continue
        # 编号必须落在 1..expected_count 内，避免把年份/数量当成编号
        if not 1 <= int(match.group(1)) <= expected_count:
            continue
        idx = int(match.group(1)) - 1
        translated = match.group(2).strip().strip("\"'「」『』")
        if not translated:
            continue
        if has_cjk(translated):
            results[idx] = translated
            continue
        # 无中文，但与原标题一致 → 品牌名/专有名词，保留原样
        if translated.lower() == norm_originals[idx]:
            results[idx] = translated
    return results


def _parse_batch_result(content: str, originals: list[str]) -> list[str | None]:
    """解析批量翻译的编号结果。三段式，越往后越宽松：

      1. 严格：`编号 + 标点`（约定格式）；
      2. 宽松：`编号 + 空白`（仅在第 1 段零命中时启用）；
      3. 兜底：编号全丢，但「含中文的行数」恰好等于期望条数 → 按出现顺序采用。

    第 3 段刻意加了「数量相等 + 前两段零命中」两个约束：一旦顺序错位，就会把
    A 的译文贴到 B 的标题上。**宁可少翻，不可错配。**

    品牌名宽容：编号匹配到的行若与原标题一致（无中文），仍算合法 —— 避免
    品牌名被反复重试、烧光路由（实测 run 36967871798 的根因之一）。
    """
    expected_count = len(originals)
    norm_originals = [orig.strip().lower() for orig in originals]
    lines = [text for text in (_normalize_output_line(raw) for raw in content.split("\n")) if text]

    for pattern in (_STRICT_NUMBERED, _LOOSE_NUMBERED):
        results = _extract_numbered(lines, pattern, expected_count, norm_originals)
        if any(results):
            return results

    # 兜底：编号全丢，但「含中文且不以数字开头」的行数恰好等于期望条数。
    # 不以数字开头是为了排除被前两段拒绝的编号行（如 999. 甲）。
    cjk_lines = [line.strip("\"'「」『』") for line in lines
                 if has_cjk(line) and not re.match(r"^\d", line)]
    if len(cjk_lines) == expected_count:
        # 兜底里的品牌名：逐一比对，若某行与原标题一致，保留原样
        filled: list[str | None] = []
        for line, orig_norm in zip(cjk_lines, norm_originals):
            if line.lower() == orig_norm:
                filled.append(line)
            else:
                filled.append(line if has_cjk(line) else None)
        return filled

    return [None] * expected_count


def _ai_translate_description(
    session: requests.Session,
    desc: str,
    api_key: str,
    *,
    model: str | None = None,
    timeout: int = 20,
    outcome: dict[str, Any] | None = None,
) -> str | None:
    """通过 OpenRouter 将英文 description 翻译为中文精炼摘要。"""
    return _ai_translate_single(
        session,
        desc,
        api_key,
        model=model,
        system_prompt=AI_DESC_TRANSLATE_SYSTEM_PROMPT,
        max_tokens=200,
        timeout=timeout,
        outcome=outcome,
    )


# ---------------------------------------------------------------------------
# 核心入口：双语字段添加（整合 AI 翻译 + Google 翻译兜底）
# ---------------------------------------------------------------------------

def add_bilingual_fields(
    items_ai: list[dict[str, Any]],
    items_all: list[dict[str, Any]],
    session: requests.Session,
    cache: dict[str, str],
    max_new_translations: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """为文章添加双语标题字段，优先使用 AI 翻译。"""

    # 每次 Pipeline 运行重置熔断器状态（AI + Google 两个熔断器都要复位）
    reset_circuit_breaker()
    reset_google_circuit_breaker()

    # 收集已有的中文标题映射（URL → 中文标题）
    zh_by_url: dict[str, str] = {}
    for it in items_all:
        title = str(it.get("title") or "").strip()
        url = normalize_url(str(it.get("url") or ""))
        if title and url and has_cjk(title):
            zh_by_url[url] = title

    # 获取 OpenRouter API keys 与模型链，构造 (key, model) 路由池
    api_keys = _get_openrouter_keys()
    models = _get_openrouter_models()
    use_ai = bool(api_keys) and bool(models) and _ai_translate_enabled()
    current_key_idx = 0
    ai_translated_count = 0
    google_translated_count = 0

    # 三级链路（Index-Translate → OpenRouter 池 → Google）共用**同一个**墙上时钟预算。
    # 两级各自都不超，加起来仍能把 job 拖到超时被 kill（其后所有步骤全 skip）——
    # 实测 Google 兜底当年就是这么把流水线卡死 39 分钟的。所以这里先划走
    # Index-Translate 的子预算，OpenRouter 池只剩剩下的，二者之和恒定 ≤ AI 预算。
    phase_start = time.monotonic()
    index_budget = (
        min(AI_TRANSLATE_BUDGET_SECONDS, INDEX_TRANSLATE_BUDGET_SECONDS)
        if INDEX_TRANSLATE_ENABLED
        else 0.0
    )
    openrouter_budget = max(0.0, AI_TRANSLATE_BUDGET_SECONDS - index_budget)
    cursor = _RouteCursor(api_keys, models, openrouter_budget) if use_ai else None

    if use_ai:
        logger.info(
            "[Translate] AI 翻译已启用：%d 个 key × %d 个模型 = %d 条路由，预算 %.0fs"
            "（Index-Translate 先占 %.0fs），单批最多换 %d 条路由",
            len(api_keys), len(models), len(api_keys) * len(models),
            AI_TRANSLATE_BUDGET_SECONDS, index_budget, MAX_ROUTE_TRIES_PER_BATCH,
        )
    elif not api_keys:
        logger.info("[Translate] 未配置 OPENROUTER_KEYS，直接使用 Google Translate 兜底")
    elif not models:
        logger.warning("[Translate] 模型链为空（检查 OPENROUTER_MODELS / OPENROUTER_MODEL），直接使用 Google 兜底")
    else:
        logger.info("[Translate] AI 翻译未启用（AI_TRANSLATE_ENABLED），将使用 Google Translate 兜底")

    # 第一轮：收集需要翻译的英文标题
    pending_titles: list[tuple[dict[str, Any], str]] = []  # (item, english_title)

    def _needs_translation(item: dict[str, Any]) -> tuple[bool, str]:
        """检查是否需要翻译，返回 (需要翻译, 英文标题)。"""
        title = str(item.get("title") or "").strip()
        url = normalize_url(str(item.get("url") or ""))

        if has_cjk(title):
            return False, title

        if not is_mostly_english(title):
            return False, title

        # 检查缓存
        zh = zh_by_url.get(url) or cache.get(title)
        if zh:
            return False, title

        return True, title

    # 为 items_ai 收集需要翻译的条目
    for item in items_ai:
        needs, title = _needs_translation(item)
        if needs and len(pending_titles) < max_new_translations:
            pending_titles.append((item, title))

    # -----------------------------------------------------------------------
    # 阶段 0：Index-Translate（B站免费翻译 API，首选后端）
    # -----------------------------------------------------------------------
    # 放在 OpenRouter 池之前，因为：免费无 key（不受平台级 50 次/天限制）、
    # 专门的翻译模型（术语/格式保留更好）、且实测更快（8 条约 3-13s vs 17s）。
    # 失败或不守格式的标题**不丢**，交给下一级 —— 三级链路，不是三选一。
    openrouter_pending = pending_titles
    if INDEX_TRANSLATE_ENABLED and pending_titles:
        try:
            openrouter_pending, index_done = _run_index_translate_phase(
                session, pending_titles, cache, budget_seconds=index_budget
            )
            ai_translated_count += index_done
        except Exception as exc:
            # 本阶段绝不能让整轮翻译崩掉：任何异常都等价于「它没干活」，
            # 退回全量标题由 OpenRouter 池接管（原路径，不受本次接入影响）。
            logger.warning(
                "[Index-Translate] 阶段异常，本次跳过，%d 条标题转交 OpenRouter 池：%r",
                len(pending_titles), exc,
            )
            openrouter_pending = pending_titles
    elif not INDEX_TRANSLATE_ENABLED:
        logger.info("[Index-Translate] 已禁用（INDEX_TRANSLATE_ENABLED），标题直接走 OpenRouter 池")

    # -----------------------------------------------------------------------
    # 阶段 0.5：description 翻译（同一个免费后端 + 按 URL 缓存）
    # -----------------------------------------------------------------------
    # 不再把 description 丢给 OpenRouter：那会为 54 条英文描述各烧一条路由，
    # 把免费配额在 Stage 4 耗尽，Stage 6 的 TL;DR 永远轮不到配额（详见常量注释）。
    if INDEX_TRANSLATE_ENABLED and items_ai:
        elapsed = time.monotonic() - phase_start
        desc_budget = min(
            INDEX_TRANSLATE_DESC_BUDGET_SECONDS,
            max(0.0, AI_TRANSLATE_BUDGET_SECONDS - index_budget - elapsed),
        )
        if desc_budget > 0:
            try:
                _run_index_translate_descriptions(
                    session, items_ai, cache, budget_seconds=desc_budget
                )
            except Exception as exc:
                logger.warning("[Index-Translate] 描述翻译阶段异常，跳过：%r", exc)

    # -----------------------------------------------------------------------
    # AI 批量翻译：key × model 轮询，逐条路由淘汰
    # -----------------------------------------------------------------------
    # v3.3 之前：单个模型 + 单个 key 游标，且**连续 3 次 HTTP 失败就全局熔断**。
    # 后果是 10 个账号的 key 池实际只用到 2 个，第 3 次 429 就把整轮 AI 翻译关掉
    # （实测 run 36960192663：AI 翻译 0 条，全部降级 Google）。
    # 现在：每次失败只淘汰**出问题的那一维**（429→淘汰 key，400/404→淘汰 model），
    # 只要还有一条路由活着就继续翻；真正无路可走才熔断。
    if use_ai and openrouter_pending and cursor is not None:
        # 剩余标题很少时别把整段预算耗在路由轮询上：实测 run 49561296924 里
        # Index-Translate 已译完 75/80 条，剩下 8 条在 OpenRouter 池里轮询 49 条
        # 路由、耗时 80 秒仍全部失败（随后 Google 0.1 秒译完）。按批数给预算：
        # 每批 15s + 30s 余量，超出即交 Google 兜底。
        tail_batches = max(1, math.ceil(len(openrouter_pending) / BATCH_SIZE))
        cursor.cap_deadline(max(30.0, 15.0 * tail_batches))
        logger.info(
            "[Translate] OpenRouter 池批量翻译剩余 %d 条标题（尾部预算 %.0fs）...",
            len(openrouter_pending), max(30.0, 15.0 * tail_batches),
        )

        # 用「待办队列」而不是固定切片：失败的条目**退回队列**，而不是直接丢弃。
        # 终止性由路由池保证 —— 每轮至少消耗一条路由，池子有限（keys × models），
        # 池空 / 预算耗尽 / 熔断三者任一都会让 while 退出。
        queue: list[tuple[dict[str, Any], str]] = list(openrouter_pending)

        while queue:
            # 熔断检查：若已触发，立即停止批量翻译
            if _is_circuit_broken():
                logger.warning(
                    "[Translate] 熔断器已触发（%s），剩余 %d 条标题切换到 Google Translate",
                    cursor.summary(), len(queue),
                )
                break

            # 墙上时钟预算：防止「条数 × 路由数 × 超时」把这一步拖到 job 超时被 kill
            if cursor.out_of_budget():
                logger.warning(
                    "[Translate] AI 翻译触及 %.0fs 预算（%s），剩余 %d 条转 Google 兜底",
                    AI_TRANSLATE_BUDGET_SECONDS, cursor.summary(), len(queue),
                )
                break

            if not cursor.available():
                trip_circuit_breaker("所有 key×模型路由均已淘汰")
                logger.warning(
                    "[Translate] 路由全部淘汰（%s），剩余 %d 条切换到 Google Translate",
                    cursor.summary(), len(queue),
                )
                break

            still = queue[:BATCH_SIZE]
            del queue[:BATCH_SIZE]

            # 同一批最多换 MAX_ROUTE_TRIES_PER_BATCH 条路由，避免单批把预算吃光
            for _ in range(MAX_ROUTE_TRIES_PER_BATCH):
                if not still or not cursor.available():
                    break
                route = cursor.next_route()
                if route is None:
                    break
                api_key, model = route
                outcome: dict[str, Any] = {}
                results = _ai_translate_batch(
                    session,
                    [title for _, title in still],
                    api_key,
                    model=model,
                    timeout=OPENROUTER_TIMEOUT,
                    outcome=outcome,
                )
                _apply_route_outcome(cursor, api_key, model, outcome)

                # 只对**这一批里还没拿到译文**的条目换路由重试；已成功的立即落缓存
                failed: list[tuple[dict[str, Any], str]] = []
                for (item, en_title), zh_title in zip(still, results):
                    if zh_title:
                        cache[en_title] = zh_title
                        ai_translated_count += 1
                    else:
                        failed.append((item, en_title))

                if len(failed) < len(still):
                    # 这一批有进展：剩下的退回队尾，先让别的批次推进，别死磕同一批
                    queue.extend(failed)
                    still = []
                    break
                still = failed

            # 换满 MAX_ROUTE_TRIES_PER_BATCH 条路由仍全军覆没 → 也退回队列，
            # 下一轮会拿到新的活路由；池空则整体退出（不会无限循环）。
            queue.extend(still)

            # 控制请求频率，避免触发限流
            time.sleep(0.5)

    # -----------------------------------------------------------------------
    # Google 兜底：**并行预取**（v3.2）
    # -----------------------------------------------------------------------
    # v3.1 在 enrich() 内逐条串行调用 Google，端点不可达时 N 条 × ~44s 线性放大，
    # 直接把 Stage 3 拖到 40 分钟被 kill。这里改为一个并行、有墙上时钟预算、
    # 带独立熔断器的预取阶段：先把能拿到的翻译一次性放进 cache，enrich() 只查表。
    google_budget = max_new_translations - ai_translated_count

    if google_budget > 0:
        # 收集还没有译文的英文标题（去重，保持顺序稳定）
        pending_google: list[str] = []
        seen_pending: set[str] = set()
        for item in items_ai:
            title = str(item.get("title") or "").strip()
            if not title or has_cjk(title) or not is_mostly_english(title):
                continue
            url = normalize_url(str(item.get("url") or ""))
            if zh_by_url.get(url) or cache.get(title):
                continue
            if title in seen_pending:
                continue
            seen_pending.add(title)
            pending_google.append(title)
            if len(pending_google) >= google_budget:
                break

        if pending_google:
            logger.info(
                "[Translate] Google 兜底：待翻译 %d 条，预算 %.0fs，并发 %d。",
                len(pending_google), GOOGLE_BUDGET_SECONDS, GOOGLE_MAX_WORKERS,
            )
            deadline = time.monotonic() + GOOGLE_BUDGET_SECONDS
            skipped_by_budget = 0

            def _fetch(title: str) -> tuple[str, str | None]:
                # 预算 / 熔断 任一先行即短路，避免把时间花在已知无望的请求上
                if is_google_circuit_broken() or time.monotonic() >= deadline:
                    return title, None
                return title, translate_to_zh_cn(session, title)

            try:
                with ThreadPoolExecutor(max_workers=GOOGLE_MAX_WORKERS) as pool:
                    for title, tr in pool.map(_fetch, pending_google):
                        if tr and has_cjk(tr):
                            cache[title] = tr
                            google_translated_count += 1
                        elif time.monotonic() >= deadline and title not in cache:
                            skipped_by_budget += 1
            except Exception as exc:  # 兜底阶段绝不抛出让上层崩掉
                logger.warning("[Translate] Google 兜底并行阶段异常，跳过剩余：%s", exc)

            if is_google_circuit_broken():
                logger.warning(
                    "[Translate] Google 兜底已熔断，本轮成功 %d 条，剩余标题保留英文原标题。",
                    google_translated_count,
                )
            elif skipped_by_budget:
                logger.warning(
                    "[Translate] Google 兜底触及 %.0fs 预算上限，已翻译 %d 条，%d 条超时放弃"
                    "（保留英文原标题）。可调 GOOGLE_TRANSLATE_BUDGET_SECONDS 放宽。",
                    GOOGLE_BUDGET_SECONDS, google_translated_count, skipped_by_budget,
                )
            else:
                logger.info("[Translate] Google 兜底完成，翻译 %d 条。", google_translated_count)

    # 通用 enrich 函数（应用翻译结果）
    def enrich(item: dict[str, Any], allow_translate: bool) -> dict[str, Any]:
        out = dict(item)
        title = str(out.get("title") or "").strip()
        url = normalize_url(str(out.get("url") or ""))

        out["title_original"] = title
        out["title_en"] = None
        out["title_zh"] = None
        out["title_bilingual"] = title

        # description 译文来自免费 Index-Translate 预取阶段（阶段 0.5，按 URL 缓存）。
        # 不在这里逐条调 OpenRouter：54 条 × 1 路由 = 49 次请求 / 90 秒，还会把
        # 10 个 key 的免费配额在 Stage 4 烧光，导致 Stage 6 的 TL;DR 永远 429。
        # 放在标题早退之前：标题本来就是中文的条目，英文描述同样应该翻。
        if allow_translate and url:
            desc = str(out.get("description") or "").strip()
            if desc and not has_cjk(desc) and is_mostly_english(desc):
                zh_desc = cache.get(DESC_CACHE_PREFIX + url)
                if zh_desc:
                    out["description"] = zh_desc

        if has_cjk(title):
            out["title_zh"] = title
            return out

        if not is_mostly_english(title):
            return out

        out["title_en"] = title

        # 查找已有翻译（AI 批量结果 + Google 预取结果都已在 cache 里）
        zh_title = zh_by_url.get(url) or cache.get(title)

        if zh_title:
            out["title_zh"] = zh_title
            out["title_bilingual"] = f"{zh_title} / {title}"

        return out

    ai_out = [enrich(it, allow_translate=True) for it in items_ai]
    all_out = [enrich(it, allow_translate=False) for it in items_all]

    logger.info(
        "[Translate] 翻译完成：AI 翻译 %d 条，Google 翻译 %d 条，AI 熔断=%s，Google 熔断=%s，缓存命中跳过其余",
        ai_translated_count, google_translated_count,
        "已触发" if _is_circuit_broken() else "正常",
        "已触发" if is_google_circuit_broken() else "正常",
    )
    if cursor is not None:
        logger.info("[Translate] 路由池统计：%s", cursor.summary())

    return ai_out, all_out, cache


def _try_translate_desc(
    session: requests.Session,
    item: dict[str, Any],
    api_keys: list[str],
    start_key_idx: int,
    *,
    cursor: "_RouteCursor | None" = None,
) -> None:
    """尝试将英文 description 翻译为中文（仅在没有 tldr 且 desc 是英文时触发）。

    `cursor` 非空时走路由池，且**只取一条路由**：批量标题阶段已经证明哪条路由能用，
    这里再对每个条目遍历整个 key 池就是典型的「时间放大」
    （80 条 × N key × 15s 可以轻松吃光整轮预算）。
    """
    # 前置熔断检查
    if _is_circuit_broken():
        return

    desc = str(item.get("description") or "").strip()
    if not desc or has_cjk(desc) or len(desc) < 20:
        return

    # 只对没有 tldr 的条目翻译 description
    if item.get("tldr"):
        return

    if not is_mostly_english(desc):
        return

    if cursor is not None:
        if not cursor.available():
            return
        route = cursor.next_route()
        if route is None:
            return
        api_key, model = route
        outcome: dict[str, Any] = {}
        zh_desc = _ai_translate_description(
            session, desc, api_key, model=model, timeout=15, outcome=outcome
        )
        _apply_route_outcome(cursor, api_key, model, outcome)
        if zh_desc:
            item["description"] = zh_desc
            return
    else:
        # 旧路径：保留给直接调用者（含单元测试）
        for idx in range(start_key_idx, len(api_keys)):
            # 循环内也检查熔断
            if _is_circuit_broken():
                break
            zh_desc = _ai_translate_description(session, desc, api_keys[idx], timeout=15)
            if zh_desc:
                item["description"] = zh_desc
                return

    # AI 翻译失败，用 Google Translate 兜底
    try:
        tr = translate_to_zh_cn(session, desc[:300])
        if tr and has_cjk(tr):
            item["description"] = tr
    except Exception:
        pass
