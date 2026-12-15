"""外部触发器（Cloudflare Worker）与 workflow 的契约测试（P1，2026-12）。

Worker 只做一件事：Cron 时 POST /repos/{owner}/{repo}/dispatches {"event_type":"tick"}。
两侧任何一处改名都会让触发**静默失效**（422 或永远不触发），所以把契约钉住。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKER_DIR = ROOT / "infra" / "cloudflare-worker"
WORKER_JS = WORKER_DIR / "dispatch-update.js"
WRANGLER_TOML = WORKER_DIR / "wrangler.toml"
WORKFLOW = ROOT / ".github" / "workflows" / "update-news.yml"


def test_worker_posts_tick_dispatch_to_the_right_repo():
    js = WORKER_JS.read_text(encoding="utf-8")
    assert 'event_type: "tick"' in js or 'event_type:"tick"' in js
    assert "/dispatches" in js
    assert "Bearer ${token}" in js, "必须用 PAT 走 Authorization 头"
    repo = re.search(r'const REPO\s*=\s*"([^"]+)"', js)
    assert repo, "Worker 必须声明 REPO 常量"
    assert repo.group(1) == "821920046/ai-news-radar-enhanced"


def test_workflow_accepts_the_tick_event():
    wf = WORKFLOW.read_text(encoding="utf-8")
    assert "repository_dispatch:" in wf
    assert re.search(r"types:\s*\[\s*tick\s*\]", wf), "workflow 必须接受 tick 事件"
    # dispatch 事件必须真的会跑 update 作业（push 才跳过）
    assert "if: github.event_name != 'push'" in wf


def test_worker_skips_when_a_run_is_already_in_progress():
    js = WORKER_JS.read_text(encoding="utf-8")
    assert "status=in_progress" in js
    assert "hasRunningWorkflow" in js


def test_wrangler_config_has_cron_and_entrypoint():
    toml = WRANGLER_TOML.read_text(encoding="utf-8")
    assert 'main = "dispatch-update.js"' in toml
    assert re.search(r'crons\s*=\s*\[\s*"[^"]+"\s*\]', toml), "必须配置 Cron Trigger"
