/**
 * Cloudflare Worker：用 Cron 可靠地触发 GitHub Actions 流水线（P1）。
 *
 * 为什么需要它
 * ------------
 * GitHub 自带的 `on.schedule` cron 对低活跃仓库节流很狠：本仓库配置了
 * `7,22,37,52 * * * *`（96 次/天），实测 2026-12 只跑到 1–2 次/天。
 * 后果很具体：每轮最多翻译 80 条标题，1–2 轮/天 ≈ 160 条，而 24h 窗口里有
 * 921 条 —— 66% 的条目拿不到中文标题。Cloudflare Worker 的 Cron 由 CF 自己
 * 调度，实测稳定，且免费额度（10 万请求/天）对本用途绰绰有余。
 *
 * 触发方式
 * --------
 * POST /repos/{owner}/{repo}/dispatches  body: {"event_type":"tick"}
 * 对应 `.github/workflows/update-news.yml` 里的 `repository_dispatch: types: [tick]`。
 *
 * 需要的 Secret：GITHUB_PAT
 *   GitHub fine-grained PAT，权限只要：
 *     - Actions: Read and write（写：触发 dispatch；读：检查是否已有运行中的流水线）
 *     - Contents: Read（GitHub 要求 fine-grained PAT 至少有一项仓库权限才能调用 API）
 *   有效期建议 90 天，到期前换新（Worker 日志里会打 401/403，可在 CF 面板看）。
 */

const REPO = "821920046/ai-news-radar-enhanced";
const WORKFLOW_FILE = "update-news.yml";

function ghHeaders(token) {
  return {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json",
    "User-Agent": "ai-news-radar-trigger",
  };
}

/**
 * 已经有流水线在跑就跳过本轮：仓库侧的 `concurrency` 会把连续触发合并成
 * 一次，但没必要把 144 次/天的触发都变成排队记录（Actions 列表会很难读）。
 */
async function hasRunningWorkflow(headers) {
  try {
    const url =
      `https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW_FILE}` +
      `/runs?status=in_progress&per_page=1`;
    const res = await fetch(url, { headers });
    if (!res.ok) return false;
    const data = await res.json();
    return Number(data.total_count || 0) > 0;
  } catch (err) {
    // 查询失败不应该阻止触发：宁可多触发一次，也不要漏掉一轮更新
    console.warn("查询运行状态失败，继续触发：", err);
    return false;
  }
}

async function dispatch(headers) {
  const res = await fetch(`https://api.github.com/repos/${REPO}/dispatches`, {
    method: "POST",
    headers,
    body: JSON.stringify({ event_type: "tick" }),
  });
  if (res.status === 204) {
    console.log("dispatched tick");
    return true;
  }
  console.error("dispatch failed", res.status, await res.text());
  return false;
}

export default {
  async scheduled(event, env, ctx) {
    const token = env.GITHUB_PAT;
    if (!token) {
      console.error("GITHUB_PAT 未配置（wrangler secret put GITHUB_PAT）");
      return;
    }
    const headers = ghHeaders(token);
    if (await hasRunningWorkflow(headers)) {
      console.log("已有运行中的流水线，跳过本轮");
      return;
    }
    await dispatch(headers);
  },

  // 只用于手动自检：浏览器打开 Worker 域名应返回 200 与这段文字。
  // 刻意不提供 HTTP 触发入口 —— 无鉴权的触发 URL 等于让任何人刷你的 Actions。
  async fetch() {
    return new Response(
      "ai-news-radar trigger worker: cron only\n",
      { status: 200, headers: { "content-type": "text/plain; charset=utf-8" } },
    );
  },
};
