# Cloudflare Worker 外部触发器（P1）

## 为什么需要它

GitHub 自带的 `on.schedule` cron 在本仓库上几乎不生效：配置了
`7,22,37,52 * * * *`（96 次/天），实测 2026-12 只跑到 **1–2 次/天**。
直接后果是中文标题覆盖率只有 ~34%（每轮最多译 80 条 × 1–2 轮/天 ≈ 160 条，
而 24h 窗口里有 921 条）。

Cloudflare Worker 的 Cron 由 CF 自己调度，免费额度 10 万请求/天，
每 10 分钟一次 = 144 次/天，触发率稳定。

```
Cloudflare Cron ──POST /repos/.../dispatches {"event_type":"tick"}──▶ GitHub Actions
                                                                      └─ update-news.yml (repository_dispatch: tick)
```

`update-news.yml` 的 `repository_dispatch` 入口与 `types: [tick]` 早已就绪，
不需要改 workflow。

## 一次性部署（约 5 分钟）

### 1. 建 GitHub fine-grained PAT

GitHub → Settings → Developer settings → **Fine-grained tokens** → Generate new token：

| 项 | 值 |
|---|---|
| Resource owner | `821920046` |
| Repository access | Only select repositories → `821920046/ai-news-radar-enhanced` |
| Repository permissions | **Actions: Read and write**；**Contents: Read**（fine-grained PAT 至少要有一项仓库权限才能调 API） |
| Expiration | 90 天（到期前换新，Worker 日志会报 401/403） |

### 2. 部署 Worker

任选一种方式：

**A. 面板（不用装任何工具）**

1. Cloudflare 面板 → Workers & Pages → Create → Create Worker，名字随意（如 `ai-news-radar-trigger`）。
2. Edit code，把 `dispatch-update.js` 全文粘贴进去，Deploy。
3. Worker → Settings → **Variables and Secrets** → Add → 类型选 **Secret**，
   名字 `GITHUB_PAT`，值粘贴第 1 步的 token。
4. Worker → Settings → **Triggers** → Cron Triggers → Add Cron Trigger：
   `*/10 * * * *`（对应 `wrangler.toml`）。

**B. wrangler CLI**

```bash
cd infra/cloudflare-worker
npx wrangler deploy
npx wrangler secret put GITHUB_PAT      # 粘贴 PAT
```

### 3. 验证

1. 浏览器打开 `https://<worker 名>.<你的子域>.workers.dev/` → 应返回
   `ai-news-radar trigger worker: cron only`。
2. 等 10 分钟，看 Actions 列表是否出现 `repository_dispatch` 的运行：
   `gh run list --workflow=update-news.yml --limit 5`
3. 也可在 Worker 面板 → Logs 里看 `dispatched tick` / `已有运行中的流水线，跳过本轮`。

## 调参

| 想改什么 | 改哪里 |
|---|---|
| 频率 | Worker 的 Cron Trigger（`*/10` → `*/15` 省额度 / `*/5` 更勤） |
| 仓库 | `dispatch-update.js` 顶部 `REPO` 常量 |
| 关闭外部触发 | 删掉 Cron Trigger 即可；`on.schedule` 的兜底 cron 仍会保留（虽然慢，但不会完全停更） |

## 排障

| 现象 | 原因 | 处理 |
|---|---|---|
| Worker 日志 `dispatch failed 401` | PAT 过期 / 粘贴错误 | 重新生成并 `wrangler secret put GITHUB_PAT` |
| `dispatch failed 403` | PAT 缺 Actions: write 或未选对仓库 | 检查 fine-grained PAT 权限 |
| `dispatch failed 422` | workflow 没有 `repository_dispatch: types: [tick]` | 检查 `update-news.yml` 顶部 |
| 日志一直「跳过本轮」 | 上一轮还在跑（正常，单轮 2–4 分钟） | 若持续 >30 分钟，去 Actions 看是否有卡住的运行 |
