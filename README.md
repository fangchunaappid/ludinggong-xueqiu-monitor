# ludinggong-xueqiu-monitor — 老舅雪球帖增量监控

只针对**雪球**，增量抓取「老舅」(UID `8790885129`) 的**原创帖**，
追加进 `data/posts.json` 底库（新→旧），并在有新帖时向飞书推送一条**仅成功入库**的通知。

- 主程序：[monitor.py](monitor.py)，依赖仅 [curl_cffi](requirements.txt)（模拟 Chrome TLS 指纹过雪球阿里云 WAF）
- 触发：**cron-job.org 外部触发（推荐，准时）** + GitHub Actions schedule 兜底（可能有延迟）
- 去重：优先按**雪球 id**，退化 **(日期, 正文)** 与 **(日期, 正文前30字)** 双键，历史绝不重复
- 收**原创帖 + 回复帖**（含转发式回复中的本人评论），无评论的纯转发跳过
- 接口：`https://www.xueqiu.com/v4/statuses/user_timeline.json`（旧接口已 404 下线）
- **不需要任何 Token / Cookie**：脚本先访问 `https://xueqiu.com/` 领访客态 `xq_a_token`（uid=-1），
  带着它请求时间线第 1 页即可拿到最新约 6 条；匿名只放行第 1 页，翻页返回 400016 要求登录
- 抓取通道按「登录态 → 匿名（chrome124 / chrome131 / chrome123 / edge101 多指纹轮试）」逐级降级，
  某一档被风控就自动换下一档，单轮不会再整体失败
- `XQ_COOKIE` **默认不配**：匿名即可覆盖 15~30 分钟一次的增量（6 条/次）；
  只有需要补抓超过 6 条的历史空档时，才临时加一个新鲜的 `XQ_COOKIE` Secret 手动跑一次，补完删掉
- 飞书通知格式（不含正文、无新帖不推）：
  > ✅ 已成功将 N 条老舅的雪球帖加入帖子库（posts.json）（日期区间）
  > ⚠️ 失败时推送告警（Cookie 过期 / 抓取异常）

## 数据格式（data/posts.json）

```json
{
  "meta": { "source": "...", "uid": "8790885129", "count": 3641, ... },
  "posts": [
    { "id": null, "date": "2026-10-06", "text": "…", "category": "周期与供需" },
    { "id": "321…", "date": "2026-10-30", "text": "…" }
  ]
}
```

- `id: null` = xlsx 历史底库帖（无雪球 id），按 (日期, 正文) 参与去重
- 在线浏览：GitHub Pages 上的 [index.html](index.html)（运行时拉取 posts.json，自动更新，支持搜索/年份/分类筛选）

## 配置 GitHub Secrets

| Secret | 说明 |
|---|---|
| `XQ_COOKIE` | **通常不需要**。浏览器登录 xueqiu.com 后的 Cookie（至少含 `xq_a_token`、`xqat`），只在补抓历史空档时临时配置，用完即可删除；Secrets 里没有这一项时脚本自动走匿名 |
| `FEISHU_WEBHOOK` | 可选，飞书自定义机器人 Webhook；不配则只写库不通知 |

## 手动触发

```bash
curl -X POST \
  -H "Authorization: Bearer <PAT>" \
  -H "Accept: application/vnd.github+json" \
  -d '{"event_type":"xueqiu-monitor"}' \
  https://api.github.com/repos/<owner>/ludinggong-xueqiu-monitor/dispatches
```
