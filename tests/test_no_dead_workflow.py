"""工作流卫生检查：防止死工作流与「文档承诺、代码没做」再次出现。

背景（2026-12 清理前）：仓库里有 7 个 workflow，其中 4 个是同一个小时级
流程的串联件（update → workflow_run → deploy → workflow_run → cleanup，
外加一个 retry 包装），每轮要启动 4 个 runner；另外还有脚本被删了但 workflow
仍在引用的情况。这里用两条硬断言把它钉住：

  1. 自动触发的工作流 ≤ 3 个（update / digest / watchdog）。
     每多一个自动工作流就是一份要长期维护的调度、一份要读的日志、
     一个会静默失效的失败面。纯手动触发（workflow_dispatch）的诊断工具
     不计入：它不产生周期成本。
  2. workflow 里引用的仓库脚本必须真实存在。
     否则 CI 会在运行到那一行时才报 "No such file"，而那时已经烧掉了
     前面所有步骤的时间。
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"

AUTO_TRIGGERS = {"schedule", "push", "pull_request", "workflow_run", "repository_dispatch"}
MAX_AUTO_WORKFLOWS = 3

# `python scripts/x.py` / `python3 ./scripts/x.py` / `bash core/foo.sh` …
_SCRIPT_RE = re.compile(r"(?<![\w./-])((?:scripts|core|tools|tests)/[\w./-]+\.(?:py|sh))")


def _workflows() -> dict[str, dict]:
    out = {}
    for path in sorted(WORKFLOW_DIR.glob("*.yml")):
        # PyYAML 会把裸 `on:` 解析成布尔 True，这里统一成字符串键方便判断
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        triggers = data.get("on", data.get(True, {})) or {}
        if isinstance(triggers, str):
            triggers = {triggers: None}
        elif isinstance(triggers, list):
            triggers = {k: None for k in triggers}
        out[path.name] = {"raw": path.read_text(encoding="utf-8"), "triggers": set(triggers)}
    return out


def test_no_more_than_three_auto_triggered_workflows():
    auto = {
        name: wf["triggers"] & AUTO_TRIGGERS
        for name, wf in _workflows().items()
        if wf["triggers"] & AUTO_TRIGGERS
    }
    assert len(auto) <= MAX_AUTO_WORKFLOWS, (
        f"自动触发的工作流超过 {MAX_AUTO_WORKFLOWS} 个：{sorted(auto)}；"
        "每多一个都是长期的调度与失败面，新增前先问「能不能并进 update-news」"
    )


def test_every_script_referenced_by_a_workflow_exists():
    missing = []
    for name, wf in _workflows().items():
        for rel in set(_SCRIPT_RE.findall(wf["raw"])):
            if not (ROOT / rel).exists():
                missing.append(f"{name} -> {rel}")
    assert not missing, "workflow 引用了不存在的脚本：\n" + "\n".join(missing)


def test_workflow_run_triggers_point_at_real_workflows():
    """workflow_run 的 workflows 列表必须逐字匹配目标工作流的 name:。"""
    names = set()
    for wf in _workflows().values():
        m = re.search(r"^name:\s*(.+)$", wf["raw"], re.M)
        if m:
            names.add(m.group(1).strip())
    for fname, wf in _workflows().items():
        block = wf["raw"].split("workflow_run:", 1)
        if len(block) < 2:
            continue
        for ref in re.findall(r"^\s*-\s*\"([^\"]+)\"", block[1].split("permissions:", 1)[0], re.M):
            assert ref in names, f"{fname} 监听了不存在的工作流 {ref!r}"
