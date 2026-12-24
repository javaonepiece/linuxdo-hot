# LINUX DO 热榜 Top20

每天 08:00–20:00 的整点，抓取 [LINUX DO 每日热门榜](https://linux.do/top?period=daily) 前 20 条帖子（标题、分类、作者与首帖正文），由 AI 整理中文标题、过滤重复/同质帖子并写出详细要点总结（读者不看原帖也能掌握要点），更新到 GitHub Pages，并写入 `feed.json` 供新闻合集读取。**不发送钉钉消息。**

- 展示页面：https://javaonepiece.github.io/linuxdo-hot/
- 合计索引：https://javaonepiece.github.io/linuxdo-hot/feed.json
- 每次执行都会生成独立历史快照：`history/YYYYMMDD-HHMMSS.html`，首页只展示最新一期
- 重复/同质话题会被过滤，去重后保留 8–20 条；每条总结 100–300 字、分 2–4 行要点
- 数据抓取：云主机直连 linux.do 会被拦截，脚本优先通过 rss2json 公共服务读取 `https://linux.do/top.rss?period=daily`（带时间戳避免缓存），失败时回退直连 RSS
- 调度：`0 8-20 * * *`（Asia/Shanghai，每个自然日 08:00–20:00 每个整点）

## 本地脚本

```bash
python3 linuxdo_push.py collect   # 抓取热榜 Top20 与正文 -> pending.json
# 由 AI 读取 pending.json，写入 ai_summaries.json
python3 linuxdo_push.py publish   # 校验总结、生成快照页、原子提交 GitHub Pages 与 feed.json
python3 linuxdo_push.py publish --skip-publish   # 只本地预览
```

`config.json` 保存 GitHub 仓库配置（GitHub token 读取本机 gh CLI 凭证，不落盘到仓库）。