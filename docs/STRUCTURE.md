# 项目结构

本文描述重构后的目录职责。一条原则：**每个目录只有一种东西，每种东西只在一个目录。**

| 目录 | 放什么 | 不放什么 |
|------|--------|----------|
| `core/` | 全部业务实现 | 任何可执行入口 |
| `scripts/` | 可执行入口（`update_news.py` / `prerender.py` / `build_feeds.py` / `notify_ci.py`） | 库代码、shell 脚本 |
| `config/` | 全部配置（三个 YAML + `topic_rules.json`） | 代码 |
| `data/` | 管道产物（4 个前端 JSON + 状态文件），**全部不进 git** | 任何被 git 跟踪的文件 |
| `tests/` | 业务单测 | 被测代码 |
| `docs/` | 文档；`history/` 历史记录，`maintenance/` 运维诊断 | 根目录的重复副本 |
| `api/` | 可选 FastAPI 服务 | 静态站资源 |
| 仓库根 | GitHub Pages 必须在根的站点文件（`index.html` / `sw.js` / `manifest.json` 等） | 文档、脚本、游离模块 |

## 为什么 `data/` 下没有任何文件进 git

2026-12 之前，流水线每小时把快照 commit 回 main：每轮 9.9 MB（`archive.json` 7.8 MB
+ `latest-24h-all.json` 1.87 MB + 其余），225 天把仓库撑到 **1.94 GB**，而
「提高更新频率」与「数据进 git」是互斥的 —— 96 轮/天 × 1.3 MB 会在 37 天内撞上
GitHub 5 GB 仓库上限。现在：

- 前端要 fetch 的 4 个 JSON（`latest-24h.json` / `latest-24h-all.json` /
  `source-status.json` / `waytoagi-7d.json`）由 update 作业产出，经 Actions artifact
  交给 build 作业部署，**不落进 git 历史**；
- 跨轮状态（`archive.json` / `trend_history.json` / `title-zh-cache.json` /
  `fetch_health.json`）走 Actions cache（搜 `Restore pipeline state` / `Save pipeline state`）。

整个 `data/` 目录都在 `.gitignore` 里，`tests/test_p0_regressions.py` 有断言守着
（`test_data_snapshots_are_gitignored` / `test_data_snapshots_are_not_tracked`）。

## 为什么 `index.html` 不能挪进子目录

GitHub Pages 从仓库根发布，`update-news.yml` 的 build 作业组装 `_site` 时直接
`cp index.html manifest.json sw.js robots.txt sitemap.xml _site/`。
移动这些文件会同时弄坏发布流程和 Service Worker 的作用域。
