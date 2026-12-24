#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LINUX DO 每日热榜 Top20 -> AI 中文标题与详细要点总结 -> GitHub Pages -> feed.json（新闻合集读取）

数据获取：
  云主机直连 linux.do 会被拦截，因此优先通过 rss2json 公共服务抓取
  https://linux.do/top.rss?period=daily（返回 JSON，含标题、分类、作者、正文），
  失败时回退直连 top.rss 解析 XML。

分两步执行（由定时任务 agent 在中间生成 AI 总结）：
  1) python3 linuxdo_push.py collect
     抓取 linux.do 每日热门榜前 20 条，写入 pending.json。
  2) 由 AI 阅读 pending.json，写入 ai_summaries.json：
     {"overview": "本期整体速览（不超过 120 字）",
      "items": [{"rank": 1, "title": "中文标题", "summary": "第1行要点\\n第2行要点\\n第3行要点"}, ...]}
     重复/同质话题不写入 items 即视为过滤，去重后保留 8–20 条。
  3) python3 linuxdo_push.py publish
     校验总结 -> 生成独立快照 history/YYYYMMDD-HHMMSS.html 并更新首页
     -> 原子提交 GitHub Pages（含 feed.json）-> 等待快照生效。
     本频道不发送钉钉，只写页面与合集 feed。

可选参数：
  publish --skip-publish  只生成本地 index.html 预览，不提交 GitHub
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
PENDING_PATH = BASE_DIR / "pending.json"
AI_PATH = BASE_DIR / "ai_summaries.json"
HTML_PATH = BASE_DIR / "index.html"
LOG_PATH = BASE_DIR / "linuxdo_push.log"
FEED_PATH = BASE_DIR / "feed.json"
FEED_KEEP_DAYS = 30  # 合集索引保留天数，页面端再按最近 7 天筛选

RSS_URL = "https://linux.do/top.rss?period=daily"
SITE_BASE = "https://linux.do"
TOP_N = 20
CN_TZ = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def now_cn():
    return datetime.now(CN_TZ)


def log(line):
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"[{now_cn().strftime('%Y-%m-%d %H:%M:%S')}] {line}\n")


def http_get(url, timeout=30, retries=2, accept="*/*"):
    last_err = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Accept": accept,
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
                    "Cache-Control": "no-cache",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return raw.decode("utf-8", errors="ignore")
        except Exception as e:  # noqa: BLE001
            last_err = e
            if i < retries:
                time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET 失败 {url}: {last_err}")


def clean_inline(s, max_len=None):
    s = re.sub(r"\s+", " ", (s or "")).strip()
    if max_len and len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def clean_multiline(s, max_len=None):
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t\u3000]+", " ", line).strip() for line in s.split("\n")]
    lines = [line for line in lines if line]
    out = "\n".join(lines)
    if max_len and len(out) > max_len:
        out = out[: max_len - 1].rstrip() + "…"
    return out


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in ("br", "p", "div", "li", "blockquote", "pre"):
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1
        elif tag in ("p", "div", "li", "blockquote", "pre"):
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_to_text(raw):
    if "<" not in (raw or ""):
        return clean_multiline(unescape(raw or ""))
    p = _TextExtractor()
    try:
        p.feed(raw or "")
    except Exception:  # noqa: BLE001
        pass
    return clean_multiline(unescape("".join(p.parts)))


def _topic_id(link):
    m = re.search(r"/t/(?:topic/)?(\d+)", link or "")
    return m.group(1) if m else ""


# ---------------------------------------------------------------- collect

def fetch_via_rss2json():
    nonce = int(time.time())
    target = f"{RSS_URL}&_={nonce}"
    api = "https://api.rss2json.com/v1/api.json?" + urllib.parse.urlencode({"rss_url": target, "count": TOP_N})
    raw = http_get(api, timeout=35, retries=2, accept="application/json")
    data = json.loads(raw)
    if data.get("status") != "ok":
        raise RuntimeError(f"rss2json 返回异常: {str(data)[:200]}")
    items = data.get("items") or []
    out = []
    for it in items:
        out.append({
            "title": clean_inline(it.get("title") or ""),
            "link": (it.get("link") or "").strip(),
            "author": clean_inline(it.get("author") or ""),
            "pubDate": clean_inline(it.get("pubDate") or ""),
            "categories": [clean_inline(c) for c in (it.get("categories") or []) if clean_inline(c)],
            "description": html_to_text(it.get("description") or it.get("content") or ""),
        })
    return out


def fetch_via_direct_rss():
    raw = http_get(RSS_URL, timeout=25, retries=1, accept="application/rss+xml,application/xml,text/xml,*/*")
    root = ET.fromstring(raw)
    out = []
    for it in root.iter("item"):
        def _txt(tag):
            el = it.find(tag)
            return (el.text or "").strip() if el is not None and el.text else ""
        cats = [clean_inline(c.text) for c in it.findall("category") if c.text and clean_inline(c.text)]
        author = _txt("author") or _txt("{http://purl.org/dc/elements/1.1/}creator")
        desc = _txt("description") or _txt("{http://purl.org/rss/1.0/modules/content/}encoded")
        out.append({
            "title": clean_inline(_txt("title")),
            "link": _txt("link"),
            "author": clean_inline(author),
            "pubDate": clean_inline(_txt("pubDate")),
            "categories": cats,
            "description": html_to_text(desc),
        })
    return out


def do_collect():
    now = now_cn()
    raw_items, err1 = None, None
    try:
        raw_items = fetch_via_rss2json()
    except Exception as e:  # noqa: BLE001
        err1 = e
        log(f"COLLECT rss2json failed: {e}")
    if not raw_items:
        try:
            raw_items = fetch_via_direct_rss()
        except Exception as e2:  # noqa: BLE001
            raise RuntimeError(f"linux.do 热榜抓取失败：rss2json={err1}；直连={e2}")

    items, seen = [], set()
    for r in raw_items:
        title = r.get("title") or ""
        if not title:
            continue
        tid = _topic_id(r.get("link") or "")
        key = tid or title
        if key in seen:
            continue
        seen.add(key)
        cats = r.get("categories") or []
        items.append({
            "rank": len(items) + 1,
            "id": tid,
            "title": title,
            "url": (r.get("link") or (f"{SITE_BASE}/t/topic/{tid}" if tid else SITE_BASE)).strip(),
            "category": " / ".join(cats) if cats else "LINUX DO",
            "author": r.get("author") or "",
            "published": r.get("pubDate") or "",
            "content": clean_multiline(r.get("description") or "", 2000),
            "reply_excerpts": [],
        })
        if len(items) >= TOP_N:
            break
    if len(items) < TOP_N:
        raise RuntimeError(f"热榜仅解析到 {len(items)} 条，不足 {TOP_N} 条")

    pending = {
        "generated_at": now.isoformat(),
        "date": now.strftime("%Y-%m-%d %H:%M"),
        "source": RSS_URL,
        "fetcher": "rss2json" if err1 is None else "direct",
        "count": len(items),
        "items": items,
    }
    PENDING_PATH.write_text(json.dumps(pending, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = sum(1 for it in items if len(it.get("content", "")) >= 30)
    log(f"COLLECT count={len(items)} content_ok={ok} fetcher={pending['fetcher']}")
    print(f"COLLECTED count={len(items)} content_ok={ok} fetcher={pending['fetcher']}")
    for it in items:
        excerpt = clean_inline(it.get("content", ""), 70)
        print(f"{it['rank']}. [{it.get('category','')}] {it['title']} | 正文字数={len(it.get('content',''))}" + (f" | {excerpt}" if excerpt else " | （原帖无正文，仅标题）"))


# ---------------------------------------------------------------- AI 总结校验

def load_pending():
    if not PENDING_PATH.exists():
        raise RuntimeError("缺少 pending.json，请先运行 python3 linuxdo_push.py collect")
    data = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
    items = data.get("items") or []
    if len(items) != TOP_N:
        raise RuntimeError(f"pending.json 应有 {TOP_N} 条，实际 {len(items)} 条")
    return data


def _split_summary(raw):
    if isinstance(raw, list):
        parts = [str(x or "").strip() for x in raw]
    else:
        parts = [x.strip() for x in str(raw or "").replace("\r", "").split("\n")]
    parts = [re.sub(r"[ \t]+", " ", x).strip() for x in parts]
    return [x for x in parts if x]


def load_ai_output(items):
    if not AI_PATH.exists():
        raise RuntimeError("缺少 ai_summaries.json，请先由 AI 生成中文标题与详细总结后写入该文件")
    try:
        data = json.loads(AI_PATH.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"ai_summaries.json 不是合法 JSON：{e}") from None
    by_rank = {it["rank"]: it for it in items}
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise RuntimeError("ai_summaries.json 格式错误：需要 {\"overview\", \"items\":[{\"rank\",\"title\",\"summary\"}]}")

    overview = clean_inline(str(data.get("overview") or ""), 160)
    entries, used = [], set()
    for i, raw in enumerate(data["items"], 1):
        if not isinstance(raw, dict):
            raise RuntimeError(f"items 第 {i} 项必须是对象")
        rank = raw.get("rank")
        if not isinstance(rank, int) or rank not in by_rank:
            raise RuntimeError(f"items 第 {i} 项 rank 非法：{rank!r}")
        if rank in used:
            raise RuntimeError(f"rank {rank} 重复出现")
        used.add(rank)
        src = by_rank[rank]
        orig_title = src["title"]
        title = clean_inline(str(raw.get("title") or ""), 80) or orig_title
        has_cn = bool(re.search(r"[\u4e00-\u9fff]", title))
        if re.search(r"[A-Za-z]{4,}", title) and not has_cn:
            raise RuntimeError(f"rank {rank} 的 title 没有翻译成中文：{title}")
        if not has_cn and re.search(r"[A-Za-z]{4,}", orig_title):
            raise RuntimeError(f"rank {rank} 的原标题含外文，请提供中文 title")
        parts = _split_summary(raw.get("summary"))
        total = sum(len(x) for x in parts)
        if total < 60:
            raise RuntimeError(f"rank {rank} 的总结过短（{total} 字），要求更详细")
        if total > 800:
            raise RuntimeError(f"rank {rank} 的总结过长（{total} 字），请压缩到 800 字以内")
        if any(len(x) > 220 for x in parts):
            raise RuntimeError(f"rank {rank} 的总结单段超过 220 字，请分段")
        joined = "".join(parts).casefold()
        if joined == title.casefold() or joined == orig_title.casefold():
            raise RuntimeError(f"rank {rank} 的总结只是重复标题")
        entries.append({
            "rank": rank, "src_rank": rank, "src": src, "title": title,
            "orig_title": orig_title, "parts": parts,
            "summary": "\n".join(parts), "url": src.get("url") or "",
            "node": src.get("category") or "LINUX DO", "author": src.get("author") or "",
            "published": src.get("published") or "", "content": src.get("content") or "",
        })
    if not (8 <= len(entries) <= TOP_N):
        raise RuntimeError(f"去重后条目数应为 8–{TOP_N} 条，实际 {len(entries)} 条")
    entries.sort(key=lambda x: x["src_rank"])
    for i, e in enumerate(entries, 1):
        e["rank"] = i
    if not overview:
        overview = "本期精选 LINUX DO 每日热门讨论，已剔除重复与同质话题，并附逐条详细 AI 解读。"
    return overview, entries


# ---------------------------------------------------------------- GitHub Pages

def github_config():
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    g = cfg.get("github") or {}
    if not g.get("repo") or not g.get("pages_url"):
        raise RuntimeError("config.json 缺少 github.repo / github.pages_url")
    return g


def gh_token():
    # 优先读取 gh CLI 的登录凭证（已验证可发布本仓库），不打印、不外传
    p = Path(os.path.expanduser("~/.config/gh/hosts.yml"))
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("oauth_token:"):
                tok = line.split(":", 1)[1].strip().strip('"').strip("'")
                if tok:
                    return tok
    env_tok = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    raise RuntimeError("未找到 GitHub 登录凭证")


def github_request(method, path, body=None, timeout=25):
    token = gh_token()
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        "https://api.github.com" + path,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "linuxdo-hot-push",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"GitHub {method} {path} HTTP {e.code}: {detail}") from None


def publish_site(files, message):
    """用一个原子 commit 同时更新多个文件，避免首页与本期快照不同步。"""
    g = github_config()
    repo, branch = g["repo"], g.get("branch", "main")
    branch_path = urllib.parse.quote(branch, safe="")
    last_err = None
    for attempt in range(4):
        try:
            ref = github_request("GET", f"/repos/{repo}/git/ref/heads/{branch_path}")
            parent_sha = ref["object"]["sha"]
            parent = github_request("GET", f"/repos/{repo}/git/commits/{parent_sha}")
            base_tree = parent["tree"]["sha"]

            entries = []
            for path, content in files.items():
                blob = github_request("POST", f"/repos/{repo}/git/blobs", {
                    "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                    "encoding": "base64",
                })
                entries.append({
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": blob["sha"],
                })

            tree = github_request("POST", f"/repos/{repo}/git/trees", {
                "base_tree": base_tree,
                "tree": entries,
            })
            commit = github_request("POST", f"/repos/{repo}/git/commits", {
                "message": message,
                "tree": tree["sha"],
                "parents": [parent_sha],
            })
            github_request("PATCH", f"/repos/{repo}/git/refs/heads/{branch_path}", {
                "sha": commit["sha"],
                "force": False,
            })
            return commit["sha"][:7]
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise last_err or RuntimeError("GitHub 页面发布失败")


def wait_for_page(page_url, build_id, timeout=90):
    sep = "&" if "?" in page_url else "?"
    url = f"{page_url}{sep}v={build_id}"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            page = http_get(url, timeout=15, retries=0)
            if f'name="linuxdo-build-id" content="{build_id}"' in page:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3)
    return False


# ---------------------------------------------------------------- 页面

def build_page(entries, overview, build_id, now, filtered_count=0):
    ts = now.strftime("%Y-%m-%d %H:%M")
    cards = []
    for it in entries:
        title = html_escape(it["title"])
        url = html_escape(it.get("url") or "", True)
        node = html_escape(it.get("node") or "LINUX DO")
        meta_parts = []
        if it.get("author"):
            meta_parts.append("@" + it["author"])
        if it.get("published"):
            meta_parts.append(it["published"])
        meta = html_escape(" · ".join(meta_parts))
        parts = it.get("parts") or [it.get("summary", "")]
        if len(parts) > 1:
            lis = "".join(f"<li>{html_escape(x)}</li>" for x in parts)
            summary_html = f"<ul>{lis}</ul>"
        else:
            summary_html = f"<p>{html_escape(parts[0])}</p>"
        content = it.get("content") or ""
        if content:
            excerpt = html_escape(content[:600] + ("…" if len(content) > 600 else ""))
            detail = f'<details class="origin"><summary>查看原帖摘录</summary><p>{excerpt}</p></details>'
        else:
            detail = ""
        cards.append(f'''    <article class="item">
      <div class="rank">{it['rank']:02d}</div>
      <div class="body">
        <div class="topline"><span class="node">{node}</span></div>
        <h2><a href="{url}" target="_blank" rel="noopener">{title}</a></h2>
        <div class="meta">{meta}</div>
        <div class="summary"><span class="ai-badge">AI 详细解读</span>{summary_html}</div>
        {detail}
        <a class="source-link" href="{url}" target="_blank" rel="noopener">查看 LINUX DO 原帖 →</a>
      </div>
    </article>''')
    items_html = "\n".join(cards)
    overview_html = html_escape(overview)
    dedupe_note = f"（已过滤 {filtered_count} 条重复/同质话题）" if filtered_count > 0 else ""
    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="linuxdo-build-id" content="{build_id}">
<title>LINUX DO 热榜 Top{TOP_N} · {ts}</title>
<style>
  :root {{ color-scheme: light; --ink:#1f2430; --muted:#6b7280; --line:#ece7e1; --brand:#ea580c; --bg:#f7f5f2; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; background:linear-gradient(180deg,#fff3e8 0,#f8f6f3 300px,#f8f6f3 100%); color:var(--ink); font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei","Noto Sans CJK SC",sans-serif; }}
  .wrap {{ max-width:800px; margin:0 auto; padding:0 14px 36px; }}
  header {{ padding:28px 4px 18px; }}
  .kicker {{ display:inline-flex; align-items:center; gap:7px; font-size:12px; font-weight:700; letter-spacing:.08em; color:#c2410c; background:#ffedd5; padding:5px 10px; border-radius:999px; }}
  h1 {{ margin:10px 0 6px; font-size:28px; letter-spacing:-.02em; }}
  .sub {{ margin:0; font-size:13px; color:var(--muted); line-height:1.7; }}
  .overview {{ background:linear-gradient(135deg,#7c2d12,#ea580c); color:#fff; border-radius:16px; padding:17px 18px; box-shadow:0 10px 28px rgba(234,88,12,.20); }}
  .overview .label {{ font-size:12px; font-weight:700; letter-spacing:.08em; opacity:.85; margin-bottom:6px; }}
  .overview p {{ margin:0; font-size:15px; line-height:1.75; }}
  .list-head {{ display:flex; align-items:center; justify-content:space-between; margin:24px 4px 4px; gap:10px; flex-wrap:wrap; }}
  .list-head h2 {{ margin:0; font-size:17px; }}
  .list-head span {{ font-size:12px; color:var(--muted); }}
  .item {{ display:flex; gap:12px; background:#fff; border:1px solid var(--line); border-radius:15px; padding:15px; margin-top:12px; box-shadow:0 2px 8px rgba(31,36,48,.04); }}
  .rank {{ flex:none; width:36px; height:36px; border-radius:11px; background:#fff1e6; color:#c2410c; font-weight:800; font-size:15px; display:flex; align-items:center; justify-content:center; }}
  .body {{ min-width:0; flex:1; }}
  .node {{ display:inline-block; font-size:11px; font-weight:700; color:#9a3412; background:#ffedd5; padding:2px 8px; border-radius:999px; }}
  h2 {{ margin:7px 0 4px; font-size:16px; line-height:1.55; font-weight:700; }}
  h2 a {{ color:var(--ink); text-decoration:none; }}
  h2 a:hover {{ color:var(--brand); }}
  .meta {{ font-size:12px; color:#8a8f9c; line-height:1.5; word-break:break-word; }}
  .summary {{ margin-top:10px; padding:10px 12px; background:#fffaf5; border:1px solid #ffe4cc; border-radius:10px; }}
  .ai-badge {{ display:inline-block; font-size:10px; font-weight:800; color:#c2410c; letter-spacing:.05em; margin-bottom:4px; }}
  .summary p {{ margin:0; font-size:14px; line-height:1.72; color:#334155; }}
  .summary ul {{ margin:0; padding-left:18px; }}
  .summary li {{ font-size:14px; line-height:1.72; color:#334155; margin:3px 0; }}
  .origin {{ margin-top:9px; font-size:12.5px; color:#64748b; }}
  .origin summary {{ cursor:pointer; user-select:none; }}
  .origin p {{ margin:7px 0 0; padding:8px 10px; background:#fafafa; border-radius:8px; white-space:pre-wrap; line-height:1.65; color:#5b6576; }}
  .source-link {{ display:inline-block; margin-top:9px; font-size:12.5px; color:var(--brand); text-decoration:none; }}
  footer {{ margin-top:22px; text-align:center; font-size:12px; color:#8a8f9c; line-height:1.7; }}
  @media (max-width:520px) {{
    header {{ padding-top:22px; }}
    h1 {{ font-size:24px; }}
    .item {{ padding:13px; gap:9px; border-radius:13px; }}
    .rank {{ width:31px; height:31px; font-size:13px; border-radius:9px; }}
    h2 {{ font-size:15px; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="kicker">LINUX DO · HOT TOP {TOP_N}</div>
    <h1>LINUX DO 热榜 Top {TOP_N}</h1>
    <p class="sub">更新于 {ts}（北京时间） · 每天 08:00–20:00 每小时自动更新<br>数据来源：linux.do 每日热门榜 · 标题与内容由 AI 提炼</p>
  </header>

  <section class="overview">
    <div class="label">AI 本期速览</div>
    <p>{overview_html}</p>
  </section>

  <div class="list-head">
    <h2>热门讨论</h2>
    <span>共 {len(entries)} 条{dedupe_note} · 点击标题查看原帖</span>
  </div>

  <main>
{items_html}
  </main>

  <footer>本页为 {ts}（北京时间）的独立快照，后续更新不会覆盖<br>由定时任务自动抓取、AI 整理与总结并发布到 GitHub Pages · 构建 {build_id}</footer>
</div>
</body>
</html>
'''


def html_escape(s, quote=False):
    from html import escape
    return escape(str(s or ""), quote=quote)


# ---------------------------------------------------------------- 合集索引 feed.json

def load_feed_items():
    """读取远端 feed.json（没有则用本地副本），返回条目列表。"""
    g = github_config()
    repo, branch = g["repo"], g.get("branch", "main")
    try:
        data = github_request("GET", f"/repos/{repo}/contents/feed.json?ref={urllib.parse.quote(branch, safe='')}")
        obj = json.loads(base64.b64decode(data["content"]).decode("utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get("items"), list):
            return [x for x in obj["items"] if isinstance(x, dict)]
    except Exception as e:  # noqa: BLE001
        log(f"FEED remote read skipped: {e}")
    if FEED_PATH.exists():
        try:
            obj = json.loads(FEED_PATH.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("items"), list):
                return [x for x in obj["items"] if isinstance(x, dict)]
        except Exception as e:  # noqa: BLE001
            log(f"FEED local read skipped: {e}")
    return []


def upsert_feed(entry, now):
    """把本期登记进 feed.json；返回 (文本, 条目数)。按 id 去重、按时间倒序、只保留最近 30 天。"""
    items = [x for x in load_feed_items() if x.get("id") != entry["id"]]
    items.append(entry)
    cutoff = (now - timedelta(days=FEED_KEEP_DAYS)).strftime("%Y%m%d")
    items = [x for x in items if str(x.get("date") or "") >= cutoff]
    items.sort(key=lambda x: str(x.get("id") or ""), reverse=True)
    obj = {"updated": now.strftime("%Y-%m-%d %H:%M:%S"), "items": items}
    txt = json.dumps(obj, ensure_ascii=False, indent=1)
    FEED_PATH.write_text(txt, encoding="utf-8")
    return txt, len(items)


def do_publish(skip_publish=False):
    pending = load_pending()
    overview, entries = load_ai_output(pending["items"])
    filtered_count = TOP_N - len(entries)
    now = now_cn()
    build_id = now.strftime("%Y%m%d-%H%M%S")
    snapshot_path = f"history/{build_id}.html"
    g = github_config()
    snapshot_url = g["pages_url"].rstrip("/") + f"/{snapshot_path}"
    page_html = build_page(entries, overview, build_id, now, filtered_count)

    HTML_PATH.write_text(page_html, encoding="utf-8")
    snapshot_file = BASE_DIR / snapshot_path
    snapshot_file.parent.mkdir(parents=True, exist_ok=True)
    snapshot_file.write_text(page_html, encoding="utf-8")

    if skip_publish:
        log(f"PREVIEW build_id={build_id} items={len(entries)} bytes={len(page_html.encode('utf-8'))} snapshot={snapshot_path}")
        print(f"PREVIEW OK {HTML_PATH} build_id={build_id} items={len(entries)} snapshot={snapshot_url}")
        return

    entry = {
        "id": build_id,
        "date": now.strftime("%Y%m%d"),
        "time": now.strftime("%H:%M"),
        "count": len(entries),
        "top": [e["title"] for e in entries[:3]],
        "url": snapshot_url,
    }
    feed_txt, feed_n = upsert_feed(entry, now)
    commit = publish_site(
        {snapshot_path: page_html, "index.html": page_html, "feed.json": feed_txt},
        f"update LINUX DO hot page {now.strftime('%Y-%m-%d %H:%M')} [{build_id}]",
    )
    log(f"PAGE published commit={commit} build_id={build_id} items={len(entries)} snapshot={snapshot_path} feed={feed_n}")
    page_live = wait_for_page(snapshot_url, build_id, timeout=90)
    log(f"PAGE live_check build_id={build_id} url={snapshot_url} live={page_live}")
    line = f"OK build_id={build_id} commit={commit} items={len(entries)} live={page_live} feed={feed_n} url={snapshot_url} dingtalk=disabled"
    log(line)
    print(line)


def main():
    ap = argparse.ArgumentParser(description="LINUX DO 热榜 Top20 AI 总结与 GitHub Pages 发布")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("collect", help="抓取 linux.do 每日热榜 Top20 与正文，写入 pending.json")
    p_pub = sub.add_parser("publish", help="校验 AI 总结，生成页面并发布 GitHub Pages 与 feed.json")
    p_pub.add_argument("--skip-publish", action="store_true", help="只生成本地 index.html 预览")
    args = ap.parse_args()

    try:
        if args.cmd == "collect":
            do_collect()
        elif args.cmd == "publish":
            do_publish(skip_publish=args.skip_publish)
        else:
            ap.print_help()
            sys.exit(2)
    except Exception as e:  # noqa: BLE001
        log(f"ERROR {type(e).__name__}: {e}")
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()