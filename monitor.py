#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ludinggong-xueqiu-monitor — 老舅雪球帖增量监控（免 Token 版）

  1. 抓取 xueqiu.com 用户时间线（UID 8790885129 = 老舅）；
  2. 只收原创帖（转发跳过）；
  3. 增量去重：优先雪球 id，退化 (日期, 正文) 与 (日期, 正文前30字) 双键，历史绝不重复；
  4. 新帖追加进 data/posts.json（新→旧），有新帖推送飞书（仅成功入库通知，无新帖不推）。

免 Token 原理：
  雪球对未登录访客会在首页下发访客态 xq_a_token（uid=-1），带着它请求
  /v4/statuses/user_timeline.json 第 1 页即可拿到最新约 6 条帖子。
  所以整个流程不需要任何账号 Cookie、不需要 Secret，也不会「到期」。

  匿名态的限制：只有第 1 页（约 6 条），翻页会返回 400016 要求登录。
  按 15~30 分钟一次的定时触发，6 条/次足够覆盖增量。

  兼容：如果 Secrets 里仍配着 XQ_COOKIE，会先用登录态抓（可翻深页）；
  登录态失败（过期/被风控）时自动回退匿名，不会再整轮失败。

用法：
  python3 monitor.py                 # 免 Token，匿名抓取
  python3 monitor.py --dry-run       # 只打印会新增什么，不写文件
  XQ_COOKIE="xq_a_token=...; xqat=..." python3 monitor.py   # 可选，登录态

环境变量：
  XUEQIU_UID      可选，默认 8790885129
  XQ_COOKIE       可选，雪球登录 Cookie；不配就走匿名（推荐）
  FEISHU_WEBHOOK  可选，飞书自定义机器人 Webhook
  XQ_GUEST_PAGES  可选，匿名模式最多翻几页，默认 1（匿名只放行第 1 页）
"""
import html as htmllib
import json
import os
import re
import sys
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data", "posts.json")
UID = os.environ.get("XUEQIU_UID", "8790885129")
COOKIE = os.environ.get("XQ_COOKIE", "").strip()
FEISHU = os.environ.get("FEISHU_WEBHOOK", "").strip()
DRY_RUN = "--dry-run" in sys.argv
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
MAX_PAGES = 30                       # 登录态下的兜底上限
GUEST_PAGES = max(1, int(os.environ.get("XQ_GUEST_PAGES", "1") or 1))
PAGE_DELAY = 1.5

# 雪球挂了阿里云 WAF：普通 urllib 的 TLS 指纹会被直接拦截，
# 必须用 curl_cffi 模拟真实 Chrome TLS 指纹（requirements.txt 提供）。
from curl_cffi import requests as _creq  # noqa: E402

# 不同指纹轮流试，单个指纹被风控时换一个还能过
IMPERSONATIONS = ("chrome124", "chrome131", "chrome123", "edge101")
# 领访客 Cookie 的入口页，首页失败时再试备用页
SEED_URLS = ("https://xueqiu.com/", "https://xueqiu.com/hq")


def sanitize_pii(text):
    """入库前脱敏：身份证号、手机号、邮箱。"""
    text = re.sub(r"(?<!\d)(\d{3})\d{11}(\d{3}[\dXx])(?!\d)", r"\1***********\2", text)
    text = re.sub(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)", r"\1****\2", text)
    text = re.sub(r"([A-Za-z0-9])[A-Za-z0-9._%+\-]*(@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})", r"\1***\2", text)
    return text


class ApiError(RuntimeError):
    pass


def open_session(impersonate):
    """开一个会话并领访客 Cookie（xq_a_token）。领不到返回 None。"""
    s = _creq.Session(impersonate=impersonate)
    for u in SEED_URLS:
        try:
            s.get(u, headers={"User-Agent": UA}, timeout=30)
        except Exception:  # noqa: BLE001
            continue
        if s.cookies.get("xq_a_token"):
            return s
    return s if s.cookies.get("xq_a_token") else None


def api_json(s, url, referer=True):
    h = {
        "User-Agent": UA,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "*/*",
    }
    if referer:
        h["Referer"] = "https://www.xueqiu.com/u/%s" % UID
    r = s.get(url, headers=h, timeout=30)
    try:
        j = r.json()
    except Exception:  # noqa: BLE001
        raise ApiError("非JSON响应(HTTP %s, 疑似WAF): %r" % (r.status_code, r.text[:100]))
    if j.get("error_description") or j.get("error_code"):
        raise ApiError("HTTP %s: %s(%s)" % (r.status_code,
                                            j.get("error_description"), j.get("error_code")))
    return j


def fetch_page(page):
    """按 登录态 → 匿名(多指纹) 的顺序抓一页，返回 JSON。

    每次调用都新建会话，避免上一轮被风控的会话污染下一轮。
    """
    url = "https://www.xueqiu.com/v4/statuses/user_timeline.json?page=%d&user_id=%s" % (page, UID)
    attempts = []
    if COOKIE:
        attempts.append(("登录态", lambda: _creq.Session(impersonate="chrome124")))
    for imp in IMPERSONATIONS:
        attempts.append((imp, lambda imp=imp: open_session(imp)))

    errors = []
    for label, factory in attempts:
        try:
            s = factory()
            if s is None:
                errors.append("%s: 未领到访客Cookie" % label)
                continue
            j = api_json(s, url)
            sts = j.get("statuses") or []
            if sts:
                print("  抓取通道：%s（第 %d 页 %d 条）" % (label, page, len(sts)))
                return j
            errors.append("%s: 空列表" % label)
        except Exception as e:  # noqa: BLE001
            errors.append("%s: %s" % (label, str(e)[:80]))
        time.sleep(2)
    raise RuntimeError("缩略接口失败 → " + " | ".join(errors))


def fetch_full_text(sid):
    """长文/专栏帖全文：时间线只有导读，api 域名 show.json 返回完整正文。失败返回空串。"""
    url = "https://api.xueqiu.com/statuses/show.json?id=%s" % sid
    for attempt in range(2):
        try:
            s = open_session("chrome124")
            if s is None:
                return ""
            j = api_json(s, url)
            return clean_text(j.get("text") or "")
        except Exception as e:  # noqa: BLE001
            if attempt:
                print("  长文 %s 全文获取失败：%s" % (sid, str(e)[:80]))
                return ""
            time.sleep(3)
    return ""


def clean_text(s):
    s = re.sub(r"<br\s*/?>", "\n", s or "")
    s = re.sub(r"<[^>]+>", "", s)
    return htmllib.unescape(s).strip()


def norm(s):
    return re.sub(r"\s+", "", s)


def ts_date(sec):
    v = sec or 0
    if v > 1e12:  # 部分 v4 条目时间戳是毫秒
        v /= 1000.0
    return time.strftime("%Y-%m-%d", time.localtime(v))


def feishu(text):
    if not FEISHU:
        print("(未配置 FEISHU_WEBHOOK，跳过通知)")
        return
    body = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
    req = urllib.request.Request(FEISHU, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15)
    except Exception as e:  # noqa: BLE001
        print("飞书通知失败:", e)


def main():
    if COOKIE:
        print("检测到 XQ_COOKIE：先试登录态，失败自动回退匿名（免 Token）")
    else:
        print("未配置 XQ_COOKIE：匿名访客态抓取（免 Token，第 1 页）")

    if not os.path.exists(DATA):
        print("底库不存在：%s" % DATA)
        sys.exit(1)
    with open(DATA, encoding="utf-8") as f:
        db = json.load(f)
    posts = db["posts"]
    known_ids = {str(p.get("id")) for p in posts if p.get("id")}
    known_keys = {(p["date"], norm(p["text"])) for p in posts}
    known_keys30 = {(p["date"], norm(p["text"])[:30]) for p in posts}

    max_pages = MAX_PAGES if COOKIE else GUEST_PAGES
    new_posts = []
    repaired = []          # 本轮补全正文的老帖 id
    hit_known = False
    pages_fetched = 0
    for page in range(1, max_pages + 1):
        try:
            j = fetch_page(page)
        except Exception as e:  # noqa: BLE001
            print("第 %d 页抓取失败: %s" % (page, e))
            if page == 1:
                feishu("⚠️ 老舅雪球监控失败：第 1 页抓取异常 %s" % str(e)[:120])
                sys.exit(1)
            break
        sts = j.get("statuses") or []
        pages_fetched += 1
        if not sts:
            print("第 %d 页为空，停止" % page)
            break
        for s in sts:
            # 全文取值：text 是完整正文（含回复的引用链）；description 常被截到 ~150 字
            raw = clean_text(s.get("text") or "")
            desc = clean_text(s.get("description") or "")
            text = raw
            if not text or len(desc) > len(text):
                text = desc
            title = (s.get("title") or "").strip()
            if title and title not in text:
                text = (title + "\n" + text) if text else title
            if s.get("retweeted_status"):
                # 转发式回复（回复@xxx: ...）保留；无自己评论的纯转发才跳过
                if re.sub(r"\s+", "", text) in ("", "转发微博", "Repost"):
                    continue
            sid = str(s.get("id") or "")
            date = ts_date(s.get("created_at") or 0)
            if not sid or not text or not date:
                continue
            # 有标题的长文/专栏帖：时间线只有导读，调 api 域名 show.json 取全文；
            # 取不到且仍明显短于雪球自报全文长度（original_text_length）才标「已截断」
            gated = bool(title) and not raw
            if gated:
                full = fetch_full_text(sid)
                if len(full) > len(text):
                    text = full
                if title and title not in text:
                    text = title + "\n" + text
                otl = (s.get("extend_st_feed_info") or {}).get("original_text_length") or 0
                gated = otl > len(text) + 20
            text = sanitize_pii(text)
            key = (date, norm(text))
            key30 = (date, norm(text)[:30])
            if sid in known_ids or key in known_keys or key30 in known_keys30:
                hit_known = True
                # 修复老帖：接口正文比库内长（历史截断）就更新
                for p in posts:
                    if str(p.get("id")) == sid:
                        if len(text) > len(p["text"]):
                            p["text"] = text
                            repaired.append(sid)
                        if gated and not p.get("trunc"):
                            p["trunc"] = True
                            if sid not in repaired:
                                repaired.append(sid)
                        elif not gated and p.get("trunc"):
                            del p["trunc"]   # 全文已取到，撤掉误标的「已截断」
                            if sid not in repaired:
                                repaired.append(sid)
                        break
                continue
            known_ids.add(sid)
            known_keys.add(key)
            known_keys30.add(key30)
            np = {"id": sid, "date": date, "text": text}
            if gated:
                np["trunc"] = True
            new_posts.append(np)
        if hit_known:
            print("第 %d 页撞上已知旧帖，停止" % page)
            break
        time.sleep(PAGE_DELAY)

    if not new_posts and not repaired:
        print("抓取完成：翻 %d 页，新增雪球帖 0 条" % pages_fetched)
        print("无新帖，不推送。")
        return

    if new_posts:
        merged = posts + new_posts
        merged.sort(key=lambda p: p["date"], reverse=True)  # 稳定排序，同日保持原序
        db["posts"] = merged
        db["meta"]["count"] = len(merged)
        db["meta"]["date_min"] = merged[-1]["date"]
        db["meta"]["date_max"] = merged[0]["date"]
    if repaired:
        print("修复历史截断帖 %d 条" % len(repaired))
    db["meta"]["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if DRY_RUN:
        print("[dry-run] 不写文件。新增 %d 条：" % len(new_posts))
        for p in new_posts:
            print("  - %s %s %s" % (p["date"], p.get("id"), p["text"][:60].replace("\n", " ")))
        return
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=1)

    if not new_posts:
        print("无新帖，不推送。")
        return

    dates = sorted({p["date"] for p in new_posts})
    span = dates[0] if len(dates) == 1 else "%s ~ %s" % (dates[0], dates[-1])
    print("抓取完成：翻 %d 页，新增雪球帖 %d 条（%s），共 %d 条"
          % (pages_fetched, len(new_posts), span, len(merged)))
    feishu("✅ 已成功将 %d 条老舅的雪球帖加入帖子库（posts.json）（%s）"
           % (len(new_posts), span))


if __name__ == "__main__":
    main()
