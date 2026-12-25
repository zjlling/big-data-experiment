# -*- coding: utf-8 -*-
"""
当当网真实评论与商品信息采集器（移动端商品页 + App 官方评论 JSON，38 列统一字段）
================================================================================
为什么使用移动端/App 链路（2026-12-24 实测结论）：
- PC 商品页 product.dangdang.com/{pid}.html 在部分共享出口 IP（如校园教育网 IP）下会被阿里云 WAF
  下发无滑块的 405 硬阻断页，登录账号也不能豁免（属 IP 信誉拦截而非登录墙）。
- 移动端商品页 product.m.dangdang.com 与 App 评论接口 api.dangdang.com 实测匿名直连 200 无 WAF、
  无需登录、无需签名。

接口链路（全部实测验证）：
1) 跨品类选品（移动端搜索销量排序 sort_type=sales_1，来自官方 tpl/search_category/nav.tpl）：
   GET http://search.m.dangdang.com/search_ajax.php?act=get_product_flow_search&keyword={kw}&sort_type=sales_1&page=1
   -> JSON products[]（含 id / name / total_review_count / shop_name / is_publication / cat_paths）。
   注意：flow 搜索对宽泛词（如“四件套/面膜/电饭煲”）易匹配同名图书，故默认按 is_publication=='0' 过滤非图书，
   更推荐直接传已验证真实评论充足的非图书 --seed-pids。
2) 商品详情页（商品元数据权威来源）：
   GET http://product.m.dangdang.com/product.php?pid={pid}
   -> 内嵌 var prd_info = {...} JSON：标题 product_name、副标题 subname、现价 price_1/划线价 price_2、
      主图 images_big、类目 category_info、SPU评论总数 total_review_count、店铺 shop_info、简介 product_desc。
3) 评论列表（官方 App 评论 JSON 接口，匿名免登录免签名）：
   GET http://api.dangdang.com/community/mobile/get_product_comment_list
       ?action=get_product_comment_list&product_id={pid}&page={N}&page_size=20&sort_type=1&filter_type=1
   -> 纯 JSON：summary（含 total_comment_num 总数、total_auto_count 超时自动好评数——判刷评核心原生指标！）
      与 review_list[]（comment_id、score 含半星、content、creation_date 精确到秒、cust_id 真实用户ID、
      product_id 下单子SKU、shop_id、total_helpful_num 点赞数、total_useless_num 点踩数、comment_image 买家秀大图、
      shop_reply_content 商家回复、delivery_confirm_date 确认收货时间、is_bought、is_official_commentator 等）。
   -> 重要口径：平台显示评论总数含大量自动好评（total_comment_num = 非自动真实评论 + total_auto_count），
      本接口 review_list 只返回真实可见用户评论（非自动评论），翻页到 review_list 为空即该商品可见评论采尽。

安全与合规约束：
- 单线程、强制最小请求间隔 SAFE_MIN_SLEEP=2.0s（只能调高不可调低）、国内本机直连（trust_env=False）。
- 不登录、不绕过任何验证码或 WAF；若返回 WAF/405 阻断，立即停止（退出码 2）并保存已采部分。
- 三核心字段强保证：product_title、price、商品主图（非买家秀图）任一缺失的行直接丢弃，不写入 CSV。
"""
import argparse
import csv
import hashlib
import html as html_lib
import json
import os
import re
import socket
import sys
import time
from collections import deque
from datetime import datetime
from urllib.parse import urlparse, parse_qs, urlencode

import requests
from bs4 import BeautifulSoup

PRODUCT_URL = "http://product.m.dangdang.com/product.php?pid={pid}"
SEARCH_URL = "http://search.m.dangdang.com/search_ajax.php"
REVIEW_BASE = "http://product.m.dangdang.com/review.php"
APP_COMMENT_URL = "http://api.dangdang.com/community/mobile/get_product_comment_list"

UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
SAFE_MIN_SLEEP = 2.0
NA = "NA"
SALT = "ec_fake_info_2026"

FIELDS = [
    # A 元信息与商品标识 (7)
    "platform", "record_id", "crawl_time", "product_url", "spu_id", "sku_id", "category",
    # B 商品标题/价格/属性/描述/图片 (10)
    "product_title", "price", "original_price", "product_attrs", "sku_desc", "spu_desc",
    "sku_image_urls", "spu_image_urls", "sku_review_count", "spu_review_count",
    # C 商户信息 (4)
    "shop_id", "shop_name", "ship_from", "shop_star",
    # D 评论与账号 (14)
    "review_id", "review_text", "review_date", "review_time", "review_like_count",
    "review_dislike_count", "review_rating", "review_image_urls", "appended_text", "merchant_reply",
    "user_id", "user_nick", "user_level", "reviewer_location",
    # E 判假特征、标签与扩展 (3)
    "image_flags", "truth_label", "extra_json",
]


class RiskBlocked(RuntimeError):
    """命中阿里云 WAF 硬阻断等风控，立即停止。"""


class TransientNetworkError(RuntimeError):
    """DNS 解析失败或连接超时等瞬时网络异常（重试上限后仍未恢复，跳过当前页而非终止全局）。"""


# ---- 进程内 DNS 缓存兜底：解决部分校园网/系统 DNS 偶发 getaddrinfo 失败导致任务中断的问题 ----
_DNS_HOSTS = {"product.m.dangdang.com", "search.m.dangdang.com", "api.dangdang.com"}
_DNS_CACHE = {}
_ORIG_GETADDRINFO = socket.getaddrinfo


def _safe_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    try:
        res = _ORIG_GETADDRINFO(host, port, family, type, proto, flags)
        if host in _DNS_HOSTS:
            ips = [r[4][0] for r in res if r[4] and ":" not in str(r[4][0])]
            if ips:
                _DNS_CACHE[host] = ips
        return res
    except socket.gaierror:
        if host in _DNS_HOSTS and _DNS_CACHE.get(host):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in _DNS_CACHE[host]]
        # 公共 DoH 兜底（仅限本脚本白名单域名，不用于任何绕过验证行为）
        if host in _DNS_HOSTS:
            try:
                ds = requests.Session()
                ds.trust_env = False
                r = ds.get("https://dns.alidns.com/resolve", params={"name": host, "type": "A"}, timeout=6)
                ips = [a["data"] for a in (r.json().get("Answer") or []) if a.get("type") == 1]
                if ips:
                    _DNS_CACHE[host] = ips
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]
            except Exception:
                pass
        raise


socket.getaddrinfo = _safe_getaddrinfo


def is_na(v):
    return v in (NA, None, "", "[]", "{}")


def norm_price(v):
    if v is None or isinstance(v, (dict, list)):
        return NA
    m = re.search(r"\d+(?:\.\d+)?", str(v))
    return m.group(0) if m else NA


def norm_date(v):
    s = str(v or "").strip()
    m = re.search(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m2 = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", s)
    if m2:
        now = datetime.now()
        mo, d = int(m2.group(1)), int(m2.group(2))
        y = now.year if mo <= now.month else now.year - 1
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m3 = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    return m3.group(1) if m3 else NA


def abs_url(u):
    if not u or not isinstance(u, str):
        return NA
    u = u.strip()
    if u.startswith("//"):
        return "http:" + u
    return u if u.startswith("http") else NA


def as_json(obj):
    return json.dumps(obj, ensure_ascii=False)


def pseudo_id(raw):
    if raw in (None, "", NA):
        return NA
    return hashlib.md5((str(raw) + SALT).encode("utf-8")).hexdigest()[:16]


def clean_ws(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def extract_prd_info(html_text):
    m = re.search(r"var prd_info\s*=\s*(\{.*?\});\s*(?:\r?\n|var\s|</script>)", html_text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except Exception:
        return {}


def parse_mobile_product(html_text, pid):
    """解析移动端商品页 prd_info 与官方评论页链接。"""
    prd = extract_prd_info(html_text)
    pi = prd.get("product_info_new") or {}
    si = prd.get("shop_info") or {}
    pd = prd.get("product_desc") or {}

    title = clean_ws(pi.get("product_name") or "") or NA
    subname = clean_ws(pi.get("subname") or "") or NA
    np = pi.get("new_price") or {}
    price = norm_price(np.get("price_1") or np.get("low_price"))
    orig_price = norm_price(np.get("price_2"))
    if orig_price == price:
        orig_price = NA

    imgs_raw = pi.get("images_big") or pi.get("images") or []
    if isinstance(imgs_raw, str):
        imgs_raw = [imgs_raw]
    spu_imgs = []
    for u in imgs_raw:
        uu = abs_url(u)
        if uu != NA and uu not in spu_imgs:
            spu_imgs.append(uu)
    sku_img = spu_imgs[0] if spu_imgs else NA

    ci = pi.get("category_info") or {}
    category = clean_ws(ci.get("path_name") or "") or NA
    full_cats = ci.get("full_categorys") or []
    full_path = " / ".join(x.get("path_name", "") for x in full_cats if isinstance(x, dict) and x.get("path_name"))
    category_path = ci.get("category_path") or ""

    raw_shop_id = str(si.get("shop_id") or pi.get("shop_id") or "").strip()
    shop_name = clean_ws(si.get("shop_name") or "") or ("当当自营" if raw_shop_id == "0" else NA)
    # 平台对部分自营店/入驻店下发哨兵 shop_id="0"（不同店名共用 "0"），直接用会把多家店串成一家。
    # 此处用店名加盐哈希派生稳定且可区分的伪编号，并在 extra_json 如实记录原始值与派生口径。
    if raw_shop_id in ("", "0", NA):
        shop_id = "ddshop_" + hashlib.md5(("ddshop:" + (shop_name if shop_name != NA else str(pid))).encode("utf-8")).hexdigest()[:12]
        shop_id_basis = "shop_name_md5_salted_derived_for_sentinel_zero"
    else:
        shop_id = raw_shop_id
        shop_id_basis = "platform_shop_id"
    ship_from = clean_ws(si.get("delivery_address") or "").replace("-", "") or NA

    # 商品属性（图书出版信息 / 品牌等）
    attrs = {}
    pub = pi.get("publish_info") or {}
    if isinstance(pub, dict):
        label_map = {
            "publisher": "出版社", "author_name": "作者", "publish_date": "出版时间",
            "product_size": "开本", "binding": "装帧", "paper_quality": "纸张", "standard_id": "ISBN",
            "number_of_pages": "页数",
        }
        for k, cn in label_map.items():
            v = pub.get(k)
            if v not in (None, "", NA):
                attrs[cn] = clean_ws(v)
    if pi.get("brand"):
        attrs["品牌"] = str(pi.get("brand"))

    spu_desc = clean_ws(pd.get("abstract") or "") or subname
    if len(spu_desc) > 1500:
        spu_desc = spu_desc[:1500]

    # 评论页官方链接（优先顶部「评论」标签链接，含聚合 pid）
    soup = BeautifulSoup(html_text, "lxml")
    comment_url = ""
    for el in (soup.select_one("a.j_review_jump"), soup.select_one("a[href*='review.php?action=get_review_info']"), soup.select_one(".review_area[data-href*='review.php']")):
        if el is not None:
            u = el.get("href") or el.get("data-href") or ""
            u = html_lib.unescape(u).strip()
            if "review.php" in u and "get_review_info" in u:
                comment_url = u if u.startswith("http") else ("http://product.m.dangdang.com" + u)
                break

    total_rev = pi.get("total_review_count")
    total_rev = str(total_rev) if total_rev not in (None, "") else NA

    stars = pi.get("stars") or {}
    pstar = None
    if isinstance(stars, dict) and stars.get("full_star") is not None:
        pstar = float(stars["full_star"]) + (0.5 if stars.get("has_half_star") else 0.0)

    return {
        "pid": str(pid),
        "title": title, "subname": subname,
        "price": price, "original_price": orig_price,
        "sku_img": sku_img, "spu_imgs": spu_imgs,
        "category": category, "category_full_path": full_path, "category_path": category_path,
        "category_id": str(ci.get("category_id") or ""),
        "shop_id": shop_id, "shop_name": shop_name, "ship_from": ship_from,
        "raw_shop_id": raw_shop_id or NA, "shop_id_basis": shop_id_basis,
        "product_medium": str(pi.get("product_medium") or "0"),
        "spu_review_count": total_rev,
        "product_attrs": attrs, "spu_desc": spu_desc,
        "content_desc": clean_ws(pd.get("content") or "")[:2000],
        "product_star": pstar,
        "comment_url": comment_url,
    }


def parse_php_review_dump(text):
    """解析 review.php 页面顶部 HTML 注释中的 PHP var_dump，按 comment_id 返回补充字段索引。"""
    m = re.search(r"<!--\s*array\(.*?\n\s*\}\s*-->", text, re.S)
    if not m:
        return {}
    s = re.sub(r"^\s*<!--", "", m.group(0).strip())
    pos = 0
    n = len(s)

    def skip_ws():
        nonlocal pos
        while pos < n and s[pos].isspace():
            pos += 1

    def parse_value():
        nonlocal pos
        skip_ws()
        mk = re.match(r"\[([^\]]+)\]=>\s*", s[pos:])
        if mk:
            key_raw = mk.group(1).strip()
            km = re.match(r'^"(.*)"$', key_raw)
            key = km.group(1) if km else int(key_raw)
            pos += mk.end()
            return key, parse_value()
        ms = re.match(r'string\(\d+\)\s*"', s[pos:])
        if ms:
            pos += ms.end()
            end_q = s.find('"\n', pos)
            if end_q == -1:
                raise ValueError("unterminated string")
            val = s[pos:end_q]
            pos = end_q + 2
            return val
        mi = re.match(r"int\((-?\d+)\)", s[pos:])
        if mi:
            pos += mi.end()
            return int(mi.group(1))
        mf = re.match(r"float\(([-\d.]+)\)", s[pos:])
        if mf:
            pos += mf.end()
            return float(mf.group(1))
        mb = re.match(r"bool\((true|false)\)", s[pos:])
        if mb:
            pos += mb.end()
            return mb.group(1) == "true"
        if s[pos:pos + 4] == "NULL":
            pos += 4
            return None
        ma = re.match(r"array\(\d+\)\s*\{", s[pos:])
        if ma:
            pos += ma.end()
            obj = {}
            while True:
                skip_ws()
                if pos >= n:
                    break
                if s[pos] == "}":
                    pos += 1
                    break
                k, v = parse_value()
                obj[k] = v
            return obj
        raise ValueError(f"bad token at {pos}: {s[pos:pos+40]!r}")

    try:
        res = parse_value()
        arr = res[1] if isinstance(res, tuple) else res
        out = {}
        rl = (arr.get("review_list") or {}) if isinstance(arr, dict) else []
        if isinstance(rl, dict):
            rl = list(rl.values())
        for c in rl:
            if isinstance(c, dict) and c.get("comment_id") is not None:
                out[str(c["comment_id"])] = c
        return out
    except Exception:
        return {}


def parse_review_lis(html_frag, php_index=None):
    """解析移动端 <li class="comment_item"> 列表（与 PHP dump 补充字段按 comment_id 合并）。"""
    php_index = php_index or {}
    soup = BeautifulSoup(html_frag, "lxml")
    out = []
    for li in soup.select("li.comment_item"):
        rid = str(li.get("comment_id") or "").strip()
        if not rid:
            continue
        extra = php_index.get(rid) or {}

        a_name = li.select_one("a.name_text")
        nick = clean_ws(a_name.get_text()) if a_name else NA
        cust_id = ""
        for a in li.select("a[href*='cust_id=']"):
            m = re.search(r"cust_id=(\d+)", a.get("href") or "")
            if m:
                cust_id = m.group(1)
                break
        if not cust_id and extra.get("cust_id"):
            cust_id = str(extra["cust_id"])

        star_el = li.select_one(".star_num")
        rating = NA
        if extra.get("score") not in (None, ""):
            try:
                sv = float(extra["score"])
                rating = str(int(sv)) if sv.is_integer() else str(sv)
            except Exception:
                rating = NA
        if rating == NA and star_el:
            m = re.search(r"(\d+(?:\.\d+)?)\s*分", star_el.get_text())
            if m:
                v = float(m.group(1)) / 2.0
                rating = str(int(v)) if v.is_integer() else str(round(v, 1))

        txt_el = li.select_one("p.review_text") or li.select_one(".j_review_text")
        text = clean_ws(txt_el.get_text(" ", strip=True)) if txt_el else NA

        imgs = []
        for im in li.select("dl.review_pics dd img") or li.select(".j_img img"):
            u = im.get("big") or im.get("imgsrc") or im.get("src")
            uu = abs_url(u)
            if uu != NA and uu not in imgs:
                imgs.append(uu)

        like = "0"
        sp_like = li.select_one('span.j_opreate_div[type="good"] span.text') or li.select_one("span.j_opreate_div span.text[data-num]")
        if sp_like:
            raw_l = sp_like.get("data-num") or sp_like.get_text(strip=True) or "0"
            like = str(raw_l) if str(raw_l).isdigit() else "0"
        elif extra.get("total_helpful_num") is not None:
            like = str(extra["total_helpful_num"])

        rdate = NA
        rtime = NA  # 统一口径：review_time 仅存 HH:MM:SS（平台未提供时分秒则 NA）
        if extra.get("createdDate"):
            full_ts = clean_ws(str(extra["createdDate"]))
            rdate = norm_date(full_ts)
            mt = re.search(r"(\d{1,2}:\d{2}:\d{2})", full_ts)
            if mt:
                hh, mm, ss = mt.group(1).split(":")
                rtime = f"{int(hh):02d}:{mm}:{ss}"
        if rdate == NA:
            d_el = li.select_one(".opreate_div .date") or li.select_one(".date")
            if d_el:
                rdate = norm_date(d_el.get_text())

        if nick in (NA, "", None) and extra.get("cust_name"):
            nick = clean_ws(str(extra["cust_name"]))
        ulvl = clean_ws(str(extra.get("cust_identity") or "")) or NA
        oid = str(extra.get("order_id") or "").strip()
        order_hash = pseudo_id("order:" + oid) if oid and oid != "0" else NA

        reply_cnt = 0
        a_reply = li.select_one("a.reply")
        if a_reply and a_reply.get_text(strip=True).isdigit():
            reply_cnt = int(a_reply.get_text(strip=True))
        elif extra.get("total_reply_num") is not None:
            try:
                reply_cnt = int(extra["total_reply_num"])
            except Exception:
                reply_cnt = 0

        shop_reply = clean_ws(extra.get("shop_reply_content") or "")
        if not shop_reply:
            rp = li.select_one(".shop_reply, .reply_content, .dd_reply")
            if rp:
                shop_reply = clean_ws(rp.get_text(" ", strip=True))

        appended = NA
        for el in li.select(".append_review, .appended_text, .add_review, [class*='append_text']"):
            t = clean_ws(el.get_text(" ", strip=True))
            if t:
                appended = t
                break

        # 评论指向的具体子商品 pid（点赞按钮属性）
        op = li.select_one("span.j_opreate_div[pid]")
        sku_pid = op.get("pid") if op else ""

        # 规格文本（若有 SKU/规格节点）
        sku_spec = ""
        for sel in (".sku_info", ".product_format", ".spec_info", ".guige"):
            el = li.select_one(sel)
            if el and clean_ws(el.get_text()):
                sku_spec = clean_ws(el.get_text())
                break

        out.append({
            "review_id": rid,
            "user_id_raw": cust_id or NA,
            "user_nick": nick or NA,
            "review_rating": rating,
            "review_text": text or NA,
            "review_imgs": imgs,
            "review_like_count": like,
            "reply_count": reply_cnt,
            "review_date": rdate, "review_time": rtime,
            "merchant_reply": shop_reply or NA,
            "appended_text": appended,
            "sku_pid": sku_pid or "",
            "sku_spec": sku_spec,
            "is_official_commentator": extra.get("is_official_commentator"),
            "is_certified": extra.get("isCertified"),
            "comment_type": extra.get("comment_type"),
            "main_product_id_in_review": str(extra.get("main_product_id") or ""),
            "user_level": ulvl,
            "delivery_confirm_date": clean_ws(str(extra.get("delivery_confirm_date") or "")) or NA,
            "is_anonymous": str(extra.get("is_anonymous")) if extra.get("is_anonymous") is not None else NA,
            "is_wonderful": str(extra.get("is_wonderful")) if extra.get("is_wonderful") is not None else NA,
            "order_id_hash": order_hash,
        })
    return out


def extract_review_page_globals(html_text):
    """提取评论页内联 JS 全局变量 pid / main_pid / product_medium（供 get_review_html_by_page 使用）。"""
    def gv(name, default=""):
        m = re.search(r"\bvar\s+" + re.escape(name) + r"\s*=\s*['\"]([^'\"]*)['\"]", html_text)
        if m:
            return m.group(1)
        m2 = re.search(r"\b" + re.escape(name) + r"\s*=\s*['\"]?([A-Za-z0-9_.]+)", html_text)
        return m2.group(1) if m2 else default
    return {
        "pid": gv("pid") or "",
        "main_pid": gv("main_pid") or "",
        "product_medium": gv("product_medium", "0"),
    }


def parse_app_reviews(data):
    """解析 api.dangdang.com 评论 JSON 的 review_list 为内部统一评论 dict 列表。"""
    out = []
    for x in (data.get("review_list") or []):
        if not isinstance(x, dict) or not x.get("comment_id"):
            continue
        cd = clean_ws(x.get("creation_date") or "")
        parts = cd.split()
        rdate = norm_date(parts[0]) if parts else NA
        rtime = NA
        if len(parts) >= 2 and re.match(r"^\d{1,2}:\d{2}:\d{2}$", parts[1]):
            hh, mm, ss = parts[1].split(":")
            rtime = f"{int(hh):02d}:{mm}:{ss}"

        rating = NA
        sc = x.get("score")
        if sc not in (None, ""):
            try:
                sv = float(sc)
                rating = str(int(sv)) if sv.is_integer() else f"{sv:.1f}"
            except Exception:
                rating = NA

        imgs = []
        for im in (x.get("comment_image") or []):
            if isinstance(im, dict):
                u = abs_url(im.get("big_img") or im.get("small_img"))
            else:
                u = abs_url(im)
            if u != NA and u not in imgs:
                imgs.append(u)

        is_anon = str(x.get("is_anonymous") if x.get("is_anonymous") is not None else "")
        nick = clean_ws(x.get("cust_name") or "")
        if not nick and is_anon == "1":
            nick = "匿名用户"

        attr_pairs = []
        for a in (x.get("product_attr") or []):
            if isinstance(a, dict):
                an, av = clean_ws(a.get("attr_name")), clean_ws(a.get("attr_value_name"))
                if an and av and [an, av] not in attr_pairs:
                    attr_pairs.append([an, av])

        oid = str(x.get("order_id") or "").strip()
        mr = clean_ws(x.get("shop_reply_content") or "")

        out.append({
            "review_id": str(x["comment_id"]),
            "review_text": clean_ws(x.get("content")) or NA,
            "review_date": rdate,
            "review_time": rtime,
            "review_like_count": str(x.get("total_helpful_num") or 0),
            "review_dislike_count": str(x.get("total_useless_num") or 0),
            "review_rating": rating,
            "review_imgs": imgs,
            "appended_text": NA,  # 实测 first_reply_content 为“商家回复:”前缀内容，非用户追评，绝不误填
            "merchant_reply": mr or NA,
            "user_id_raw": str(x.get("cust_id") or ""),
            "user_nick": nick or NA,
            "user_level": clean_ws(x.get("cust_identity")) or NA,
            "sku_pid": str(x.get("product_id") or ""),
            "review_shop_id": str(x.get("shop_id") or ""),
            "main_product_id_in_review": str(x.get("main_product_id") or ""),
            "reply_count": int(x.get("total_reply_num") or 0),
            "delivery_confirm_date": clean_ws(x.get("delivery_confirm_date")) or NA,
            "is_anonymous": is_anon or NA,
            "is_bought": x.get("is_bought"),
            "is_official_commentator": x.get("is_official_commentator"),
            "is_wonderful": str(x.get("is_wonderful")) if x.get("is_wonderful") is not None else NA,
            "is_certified": x.get("is_certified") if x.get("is_certified") is not None else None,
            "spu_attr_options": attr_pairs[:12],
            "order_id_hash": pseudo_id("order:" + oid) if oid else NA,
        })
    return out


class DangdangMobileClient:
    def __init__(self, sleep=SAFE_MIN_SLEEP, proxy=""):
        self.sleep = max(float(sleep), SAFE_MIN_SLEEP)
        self.s = requests.Session()
        self.s.trust_env = False  # 关键：不受环境变量沙箱代理影响
        if proxy:
            self.s.proxies = {"http": proxy, "https": proxy}
        self.s.headers.update({"User-Agent": UA_MOBILE, "Accept": "*/*"})
        self.last_ts = 0.0
        self.requests_made = 0
        # 预热域名 IP 缓存，防止后续系统 DNS 偶发失效
        for h in _DNS_HOSTS:
            try:
                socket.getaddrinfo(h, 80, socket.AF_INET)
            except Exception:
                pass

    def _pace(self, referer=None):
        dt = time.time() - self.last_ts
        if dt < self.sleep:
            time.sleep(self.sleep - dt)
        self.last_ts = time.time()
        self.s.headers["Referer"] = referer or "http://product.m.dangdang.com/"

    def _get(self, url, params=None, referer=None, headers=None, ctx=""):
        """带速率限制与有限次网络退避重试的 GET（绝不重试任何风控拦截）。"""
        last_err = None
        for attempt in range(3):
            self._pace(referer=referer)
            self.requests_made += 1
            try:
                r = self.s.get(url, params=params, headers=headers or {}, timeout=25)
                text = r.content.decode("utf-8", errors="replace")
                self._check_waf(text, ctx or url)
                return r, text
            except RiskBlocked:
                raise
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, socket.gaierror) as e:
                last_err = e
                print(f"  [网络瞬时异常] {ctx} 第 {attempt+1}/3 次: {type(e).__name__}，{max(4, self.sleep+2):.0f}s 后重试...", flush=True)
                time.sleep(max(4.0, self.sleep + 2))
                # 重试前尝试通过 DoH 刷新缓存 IP
                for h in _DNS_HOSTS:
                    try:
                        ds = requests.Session()
                        ds.trust_env = False
                        dr = ds.get("https://dns.alidns.com/resolve", params={"name": h, "type": "A"}, timeout=5)
                        ips = [a["data"] for a in (dr.json().get("Answer") or []) if a.get("type") == 1]
                        if ips:
                            _DNS_CACHE[h] = ips
                    except Exception:
                        pass
        raise TransientNetworkError(f"{ctx}: 网络重试 3 次仍失败: {type(last_err).__name__} {str(last_err)[:120]}")

    @staticmethod
    def _check_waf(text, ctx):
        if ("aliyun_waf" in text or "<title>405</title>" in text or "potential threats to the server" in text
                or ("安全威胁" in text and len(text) < 12000 and "comment_item" not in text)):
            raise RiskBlocked(f"{ctx} 命中 WAF/405 阻断页，已按约束立即停止（不绕过）。")

    def search_products(self, keyword, page=1, sort_type="sales_1"):
        params = {
            "keyword": keyword, "act": "get_product_flow_search", "page": str(page),
            "result_set_all_count": "0",
        }
        if sort_type:
            params["sort_type"] = sort_type
        r, t = self._get(SEARCH_URL, params=params,
                         referer="http://search.m.dangdang.com/search.php?keyword=" + requests.utils.quote(keyword),
                         ctx=f"搜索 {keyword}")
        j = json.loads(t)
        out = []
        for p in (j.get("products") or []):
            if not isinstance(p, dict):
                continue
            pid = str(p.get("id") or "").strip()
            if not pid.isdigit():
                m = re.search(r"(\d{6,12})", str(p.get("product_url") or ""))
                if m:
                    pid = m.group(1)
            if not pid.isdigit():
                continue
            try:
                rc = int(p.get("total_review_count") or 0)
            except Exception:
                rc = 0
            out.append({
                "pid": pid, "review_count": rc, "shop_name": p.get("shop_name") or "",
                "is_publication": str(p.get("is_publication") or ""),
                "cat_paths": str(p.get("cat_paths") or ""),
                "name": p.get("name") or "",
            })
        return out

    def get_product(self, pid):
        url = PRODUCT_URL.format(pid=pid)
        r, html_text = self._get(url, referer="http://product.m.dangdang.com/", ctx=f"商品页 {pid}")
        prod = parse_mobile_product(html_text, pid)
        prod["_ok"] = (r.status_code == 200 and prod["title"] != NA
                       and prod["price"] != NA and bool(prod["spu_imgs"]))
        return prod

    def get_app_review_page(self, pid, page_no, page_size=20):
        params = {
            "action": "get_product_comment_list",
            "product_id": str(pid),
            "page": str(page_no),
            "page_size": str(min(max(int(page_size), 1), 30)),
            "sort_type": "1",
            "filter_type": "1",
            "product_medium": "0",
        }
        r, text = self._get(APP_COMMENT_URL, params=params,
                            referer="http://m.dangdang.com/", ctx=f"App评论 {pid} p{page_no}")
        if r.status_code != 200:
            raise TransientNetworkError(f"App评论 {pid} p{page_no} HTTP {r.status_code}")
        try:
            data = json.loads(text)
        except Exception as e:
            raise TransientNetworkError(f"App评论 {pid} p{page_no} 非JSON响应（{len(text)}字符）: {e}")
        if str(data.get("errorCode", "0")) != "0" and data.get("status") != 0:
            raise TransientNetworkError(f"App评论 {pid} p{page_no} 返回业务错误: {str(data)[:120]}")
        raw_list = data.get("review_list") or []
        comments = parse_app_reviews(data)
        sm = data.get("summary") or {}
        return {
            "ok": True,
            "comments": comments,
            "has_more": len(raw_list) >= int(params["page_size"]),
            "raw_count": len(raw_list),
            "app_summary": {
                "total_comment_num": sm.get("total_comment_num"),
                "total_auto_count": sm.get("total_auto_count"),
                "total_image_count": sm.get("total_image_count"),
                "average_score": sm.get("average_score"),
                "high_common_rate": sm.get("high_common_rate"),
            },
        }

    def get_review_page1(self, prod):
        res = self.get_app_review_page(prod["pid"], 1)
        res["js_globals"] = {}
        return res

    def get_review_page_next(self, prod, js_g, page_no):
        return self.get_app_review_page(prod["pid"], page_no)


def to_row(c, prod, crawl_time):
    title = prod["title"]
    price = prod["price"]
    sku_imgs = [prod["sku_img"]] if prod.get("sku_img") and prod["sku_img"] != NA else []
    spu_imgs = prod.get("spu_imgs") or []
    if not spu_imgs and sku_imgs:
        spu_imgs = list(sku_imgs)

    # SKU 描述：评论规格优先，其次副标题，再退商品属性摘要
    sku_desc = c.get("sku_spec") or ""
    if not sku_desc:
        sku_desc = prod.get("subname") if prod.get("subname") != NA else ""
    if not sku_desc and prod.get("product_attrs"):
        sku_desc = "；".join(f"{k}：{v}" for k, v in prod["product_attrs"].items())[:300]
    sku_desc = sku_desc or title

    spu_desc = prod.get("spu_desc")
    if not spu_desc or spu_desc == NA:
        spu_desc = prod.get("subname") if prod.get("subname") not in (None, "", NA) else title
    rid = c["review_id"]
    r = {k: NA for k in FIELDS}
    r.update({
        "platform": "dangdang",
        "record_id": f"dd_{rid}",
        "crawl_time": crawl_time,
        "product_url": f"http://product.m.dangdang.com/product.php?pid={prod['pid']}",
        "spu_id": prod["pid"],
        "sku_id": c.get("sku_pid") or prod["pid"],
        "category": prod.get("category") or NA,
        "product_title": title,
        "price": price,
        "original_price": prod.get("original_price") or NA,
        "product_attrs": as_json(prod.get("product_attrs") or {}) if prod.get("product_attrs") else NA,
        "sku_desc": sku_desc,
        "spu_desc": spu_desc,
        "sku_image_urls": as_json(sku_imgs) if sku_imgs else NA,
        "spu_image_urls": as_json(spu_imgs) if spu_imgs else NA,
        "sku_review_count": NA,  # 评论接口不返回 SKU 维度原生评论总数；样本内 SKU 计数写 extra_json
        "spu_review_count": prod.get("spu_review_count") or NA,
        "shop_id": prod.get("shop_id") or NA,
        "shop_name": prod.get("shop_name") or NA,
        "ship_from": prod.get("ship_from") or NA,
        "shop_star": NA,  # 移动端店铺分仅显示“-”，PC score-service 域名受 WAF 阻断，诚实记 NA
        "review_id": rid,
        "review_text": c.get("review_text") or NA,
        "review_date": c.get("review_date") or NA,
        "review_time": c.get("review_time") or NA,
        "review_like_count": c.get("review_like_count") or "0",
        "review_dislike_count": c.get("review_dislike_count") if c.get("review_dislike_count") not in (None, "") else NA,  # App接口原生 total_useless_num 点踩数
        "review_rating": c.get("review_rating") or NA,
        "review_image_urls": as_json(c["review_imgs"]) if c.get("review_imgs") else "[]",
        "appended_text": c.get("appended_text") or NA,
        "merchant_reply": c.get("merchant_reply") or NA,
        "user_id": pseudo_id("cust:" + str(c["user_id_raw"])) if c.get("user_id_raw") not in (None, NA, "") else NA,
        "user_nick": c.get("user_nick") or NA,
        "user_level": c.get("user_level") if c.get("user_level") not in (None, "") else NA,
        "reviewer_location": NA,
        "image_flags": NA,  # 当当移动端不提供平台图像审核标签（唯品会原生 factorInfo 为独有能力）
        "truth_label": NA,
        "extra_json": as_json({
            "pc_product_url": f"https://product.dangdang.com/{prod['pid']}.html",
            "raw_shop_id": prod.get("raw_shop_id") or NA,
            "shop_id_basis": prod.get("shop_id_basis") or NA,
            "user_id_basis": "cust_id_md5_salted_16",
            "review_sku_product_id": c.get("sku_pid") or None,
            "review_shop_id": c.get("review_shop_id") or None,
            "is_bought": c.get("is_bought"),
            "spu_attr_options": c.get("spu_attr_options") or None,
            "spu_summary_total_comment_num": (prod.get("app_summary") or {}).get("total_comment_num"),
            "spu_summary_total_auto_count": (prod.get("app_summary") or {}).get("total_auto_count"),
            "spu_non_auto_review_estimate": (
                (prod["app_summary"]["total_comment_num"] - prod["app_summary"]["total_auto_count"])
                if isinstance((prod.get("app_summary") or {}).get("total_comment_num"), int)
                and isinstance((prod.get("app_summary") or {}).get("total_auto_count"), int) else None
            ),
            "order_id_hash": c.get("order_id_hash") if c.get("order_id_hash") != NA else None,
            "delivery_confirm_date": c.get("delivery_confirm_date") if c.get("delivery_confirm_date") != NA else None,
            "is_anonymous": c.get("is_anonymous") if c.get("is_anonymous") != NA else None,
            "is_wonderful": c.get("is_wonderful") if c.get("is_wonderful") != NA else None,
            "main_product_id_in_review": c.get("main_product_id_in_review") or None,
            "reply_count": c.get("reply_count", 0),
            "is_official_commentator": c.get("is_official_commentator"),
            "is_certified": c.get("is_certified"),
            "comment_type": c.get("comment_type"),
            "product_star": prod.get("product_star"),
            "category_full_path": prod.get("category_full_path"),
            "category_id": prod.get("category_id"),
            "content_desc": prod.get("content_desc") or None,
            "comment_aggregate_pid": (parse_qs(urlparse(prod["comment_url"]).query).get("pid") or [None])[0] if prod.get("comment_url") else None,
        }),
    })
    return r


def core_ok(r):
    return (not is_na(r["product_title"])
            and not is_na(r["price"])
            and (not is_na(r["sku_image_urls"]) or not is_na(r["spu_image_urls"])))


def build_stats(rows, client, sleep, limit, elapsed, stopped_reason, skipped_core, pool_brief):
    n = len(rows)
    fill = {}
    for c in FIELDS:
        cnt = sum(1 for r in rows if not is_na(r[c]))
        fill[c] = {"count": cnt, "pct": round(cnt * 100.0 / n, 2) if n else 0.0}
    core_all = sum(1 for r in rows if core_ok(r))
    return {
        "platform": "dangdang",
        "login_required": False,
        "login_note": "移动端匿名直连无需登录（PC product.dangdang.com 在部分共享 IP 受阿里云 WAF 405 阻断，移动端不受影响）。",
        "network_mode": "trust_env=False（国内本机直连，不受环境变量代理影响）",
        "channel": "mobile product.m.dangdang.com (商品元数据) + api.dangdang.com App评论JSON (匿名免登录免签名)",
        "requested_limit": limit,
        "collected_rows": n,
        "unique_review_id": len({r["review_id"] for r in rows}),
        "unique_record_id": len({r["record_id"] for r in rows}),
        "unique_spu_id": len({r["spu_id"] for r in rows}),
        "unique_shop_id": len({r["shop_id"] for r in rows if not is_na(r["shop_id"])}),
        "requests_made": client.requests_made,
        "sleep_seconds_actual": client.sleep,
        "elapsed_seconds": round(elapsed, 2),
        "stopped_reason": stopped_reason,
        "skipped_rows_missing_core": skipped_core,
        "active_product_pool": pool_brief,
        "core_check": {
            "product_title_filled": sum(1 for r in rows if not is_na(r["product_title"])),
            "price_filled": sum(1 for r in rows if not is_na(r["price"])),
            "sku_image_urls_filled": sum(1 for r in rows if not is_na(r["sku_image_urls"])),
            "spu_image_urls_filled": sum(1 for r in rows if not is_na(r["spu_image_urls"])),
            "all_three_core_ok_rows": core_all,
            "all_three_core_ok_pct": round(core_all * 100.0 / n, 2) if n else 0.0,
        },
        "field_fill": fill,
        "missing_reasons": {
            "sku_review_count": "平台接口不返回 SKU 维度原生总评论数；样本内计数写 extra_json.sample_sku_review_count",
            "shop_star": "移动端商品页店铺分仅显示 '-'，PC 店铺分接口域名受 WAF 405 阻断",
            "reviewer_location": "移动端评论接口不返回评论者 IP 属地字段",
            "appended_text": "App review_list 接口未下发用户追评正文（first_reply_content 实测为商家回复内容，不误填）",
            "image_flags": "平台不提供图像审核标签（唯品会原生 factorInfo 为独有能力）",
            "original_price": "未提供独立划线价或划线价与现价相同时记 NA",
            "ship_from": "部分店铺未下发 shop_info.delivery_address，缺失记 NA",
            "user_level": "cust_identity 仅特殊身份用户下发，普通用户为空记 NA",
        },
    }


def save_csv(path, rows):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    os.replace(tmp, path)


def prepare_output_file(path, resume=False, overwrite=False):
    """输出文件防误覆盖与断点恢复。

    - 文件不存在或为空：返回 []（全新采集）。
    - 文件非空且未指定 --resume / --overwrite：退出码 4 拒绝执行（绝不静默覆盖旧成果）。
    - --resume：严格校验 38 列表头一致，按 review_id 去重恢复已有行。
    - 仅 --overwrite：允许本次运行原子覆盖旧文件（首次 save_csv 前旧文件仍保留）。
    """
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    if not resume and not overwrite:
        print(f"[拒绝覆盖] 输出文件 {path} 已存在且非空（可能是此前已采集的成果）。\n"
              f"  - 接着上次继续采：在原命令后加 --resume\n"
              f"  - 另存为新一批：换一个新的 --out 文件名\n"
              f"  - 确认清空旧文件重新采集：显式加 --overwrite", flush=True)
        raise SystemExit(4)
    if not resume:
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        rdr = csv.DictReader(f)
        if rdr.fieldnames != FIELDS:
            print(f"[错误] {path} 表头与当前 38 列 FIELDS 不一致，不能续跑，请更换 --out 文件名。", flush=True)
            raise SystemExit(4)
        out, seen = [], set()
        for r in rdr:
            rid = r.get("review_id") or ""
            if rid and rid != NA:
                if rid in seen:
                    continue
                seen.add(rid)
            out.append({k: (r[k] if r.get(k) is not None else NA) for k in FIELDS})
    return out


# ---- 商品粒度模式（--unit product）公共工具导入（支持未下载 category_utils.py 时单文件兜底）----
try:
    from category_utils import DEFAULT_PRODUCT_KEYWORDS, apply_l1_category
except Exception:
    DEFAULT_PRODUCT_KEYWORDS = [
        "连衣裙", "外套", "卫衣", "运动鞋", "保温杯", "水杯", "咖啡", "茶叶", "坚果", "牛奶", "面膜", "洗面奶", "洗发水",
        "口红", "粉底液", "抽纸", "洗衣液", "垃圾袋", "收纳箱", "床单", "枕头", "被子", "电饭煲", "空气炸锅", "吹风机",
        "电水壶", "吸尘器", "手机壳", "充电宝", "数据线", "蓝牙耳机", "键盘", "鼠标", "纸尿裤", "奶瓶", "积木", "毛绒玩具",
        "瑜伽垫", "哑铃", "跳绳", "帐篷", "鱼竿", "猫粮", "狗粮", "猫砂", "中性笔", "笔记本", "螺丝刀", "插座", "项链", "戒指",
    ]
    def apply_l1_category(row, kw="", full_path="", leaf_name=""):
        import json as _j
        NA_ = "NA"
        ex = {}
        try:
            ex = _j.loads(row.get("extra_json") or "{}")
        except Exception:
            ex = {}
        old = row.get("category")
        if old and old != NA_ and str(old) not in ex.get("category_id_raw", str(old)):
            ex.setdefault("category_id_raw", str(old))
        txt = f"{kw} {row.get('product_title', '')} {row.get('spu_desc', '')} {full_path}"
        rules = [
            ("食品饮料", ["咖啡", "茶", "零食", "坚果", "奶", "米", "面", "酒", "饮料", "巧克力", "饼干"]),
            ("服装鞋包", ["裙", "裤", "T恤", "衫", "衣", "外套", "鞋", "靴", "包", "箱", "内衣", "袜"]),
            ("美妆个护", ["口红", "面膜", "洁面", "洗面", "护肤", "霜", "乳", "洗发", "护发", "沐浴", "牙膏", "香水", "防晒", "眼影"]),
            ("母婴玩具", ["婴儿", "宝宝", "纸尿裤", "奶瓶", "积木", "玩具", "乐高", "拼图"]),
            ("家用电器", ["电饭煲", "炸锅", "微波炉", "冰箱", "洗衣机", "空调", "电视", "风扇", "吹风机", "电吹风", "电动牙刷", "剃须刀", "吸尘器"]),
            ("3C数码", ["手机", "充电", "数据线", "耳机", "键盘", "鼠标", "电脑", "平板", "相机", "音箱", "手表"]),
            ("宠物园艺", ["猫", "狗", "宠物", "鱼", "花盆", "多肉"]),
            ("运动户外", ["瑜伽", "哑铃", "跳绳", "篮球", "足球", "羽毛球", "帐篷", "露营", "登山", "钓"]),
            ("汽车用品", ["汽车", "车载", "洗车", "机油", "玻璃水"]),
            ("图书文娱", ["笔", "文具", "笔记本", "本子", "书", "绘本", "文件夹", "打印"]),
            ("家居生活", ["杯", "锅", "碗", "盘", "收纳", "床", "被", "枕", "桌", "椅", "柜"]),
        ]
        cat = "其他"
        for cname, kws in rules:
            if any(w in txt for w in kws):
                cat = cname
                break
        row["category"] = cat
        ex["category_l1"] = cat
        if kw:
            ex["source_keyword"] = kw
        row["extra_json"] = _j.dumps(ex, ensure_ascii=False)
        row["truth_label"] = NA_
        return row



def _dd_candidate_pid_stream(client, seed_pids, keywords, sort_type="sales_1", include_books=False, max_kw_pages=20):
    """商品粒度候选 pid 生成器：种子优先 + 跨关键词轮转翻页（避免单词深翻风控），关键词枯竭自动剔除。"""
    for p in seed_pids:
        yield p, None
    kw_exhausted = set()
    seen_pid = set(str(p) for p in seed_pids)
    for page_no in range(1, max_kw_pages + 1):
        new_in_round = 0
        for kw in keywords:
            if kw in kw_exhausted:
                continue
            try:
                prods = client.search_products(kw, page=page_no, sort_type=sort_type)
            except RiskBlocked:
                raise
            except TransientNetworkError as e:
                print(f"  [搜索网络波动] {kw} p{page_no}: {str(e)[:60]}", flush=True)
                continue
            except Exception as e:
                print(f"  [搜索跳过] {kw} p{page_no}: {type(e).__name__} {str(e)[:60]}", flush=True)
                continue
            if not prods:
                kw_exhausted.add(kw)
                continue
            got_kw = 0
            for p in prods:
                pid = str(p.get("pid") or "")
                if not pid or pid in seen_pid:
                    continue
                if not include_books and (p.get("is_publication") == "1" or str(p.get("cat_paths", "")).startswith("01.")):
                    continue
                seen_pid.add(pid)
                new_in_round += 1
                got_kw += 1
                yield pid, kw
            if got_kw == 0 and page_no >= 3:
                kw_exhausted.add(kw)
        print(f"  [候选扩池] 搜索第 {page_no} 轮完成，本轮新增候选 pid {new_in_round} 个，活跃关键词 {len(keywords) - len(kw_exhausted)}/{len(keywords)}", flush=True)
        if len(kw_exhausted) >= len(keywords):
            return


def run_product_unit(args):
    """商品粒度模式（--unit product）：每行一个唯一商品 pid（spu_id），行数 == 唯一商品数。
    - 支持 --category-profile 锁定单一类别：只用该画像关键词扩池（跨关键词轮转），强制不混入图书（图书不是本组四类中的任何一类），
      并按商品详情标题做 apply_profile_category 严格过滤；该平台该类别真实候选不足时如实返回已有数量与退出码 3，绝不拿其它类凑数。
    - 三核心（标题/价格/商品图）100% 有值；有未重复评论则填 1 条代表评论，无评论则评论字段如实 NA、review_image_urls="[]"。
    """
    from category_utils import DEFAULT_PRODUCT_KEYWORDS, CATEGORY_PROFILES, apply_profile_category

    profile_key = getattr(args, "category_profile", "") or ""
    category_name = (getattr(args, "category_name", "") or "").strip()
    profile = CATEGORY_PROFILES.get(profile_key) if profile_key else None
    max_pages_kw = max(1, int(getattr(args, "max_pages_per_kw", 24) or 24))
    target = int(args.target_products or args.limit)

    raw_rows = prepare_output_file(args.out, args.resume, args.overwrite)
    rows, seen_spu, used_rids = [], set(), set()
    for r in raw_rows:
        s = str(r.get("spu_id") or "")
        if not s or s == NA or s in seen_spu:
            continue
        rid = r.get("review_id")
        if rid not in (None, "", NA) and rid in used_rids:
            continue
        seen_spu.add(s)
        if rid not in (None, "", NA):
            used_rids.add(rid)
        rows.append(r)

    sleep = max(float(args.sleep), SAFE_MIN_SLEEP)
    client = DangdangMobileClient(sleep=sleep, proxy=args.proxy)
    t0 = time.time()

    seed_raw = args.seed_pids if args.seed_pids is not None else ""
    seed_pids = [p.strip() for p in seed_raw.split(",") if p.strip().isdigit()]
    if args.seed_pids_file and os.path.exists(args.seed_pids_file):
        for p in re.split(r"[,\s]+", open(args.seed_pids_file, encoding="utf-8-sig").read()):
            if p.strip().isdigit() and p.strip() not in seed_pids:
                seed_pids.append(p.strip())

    kw_list = [k.strip() for k in (args.keywords or "").split(",") if k.strip()]
    for k in (profile["keywords"] if profile else DEFAULT_PRODUCT_KEYWORDS):
        if k not in kw_list:
            kw_list.append(k)

    cat_disp = category_name or (profile["category_name"] if profile else "")
    print(f"[商品模式启动] 模式={'单一类别【' + cat_disp + '】' if profile else '全品类'}；目标唯一商品 {target} 个（已有 {len(rows)}）；"
          f"种子 {len(seed_pids)} 个，候选关键词 {len(kw_list)} 个（每词最多 {max_pages_kw} 页），请求基础间隔 >= {sleep}s，免登录匿名采集（严禁图书凑数）", flush=True)

    stopped_reason = "candidate_pool_exhausted"
    skipped_invalid, skipped_err, skipped_cat = 0, 0, 0
    try:
        for pid, kw in _dd_candidate_pid_stream(client, seed_pids, kw_list, sort_type=args.sort_type,
                                               include_books=False, max_kw_pages=max_pages_kw):
            if len(rows) >= target:
                break
            if pid in seen_spu:
                continue
            seen_spu.add(pid)

            try:
                prod = client.get_product(pid)
            except RiskBlocked:
                raise
            except Exception as e:
                skipped_err += 1
                print(f"  [商品页异常跳过] pid={pid}: {type(e).__name__} {str(e)[:60]}", flush=True)
                continue
            if not prod or not prod.get("_ok"):
                skipped_invalid += 1
                continue

            # 先用详情标题做画像过滤（非本类直接跳过，省掉一次评论接口请求）
            if profile_key:
                from category_profiles import match_category_profile
                if not match_category_profile(prod.get("title") or "", prod.get("spu_desc") or "", profile_key):
                    skipped_cat += 1
                    continue

            crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            p1_list, p1 = [], {}
            try:
                p1 = client.get_review_page1(prod)
                p1_list = p1.get("comments") or []
            except RiskBlocked:
                raise
            except Exception as e:
                print(f"  [评论首页暂缺，保留商品三核心] pid={pid}: {type(e).__name__} {str(e)[:60]}", flush=True)
            prod["app_summary"] = p1.get("app_summary") or {}

            chosen_c = None
            for c in p1_list:
                rid = c.get("review_id")
                if rid in (None, "", NA) or rid in used_rids:
                    continue
                chosen_c = c
                break
            if chosen_c is not None:
                r = to_row(chosen_c, prod, crawl_time)
            else:
                r = to_row({"review_id": NA}, prod, crawl_time)
                r["sku_id"] = NA
            if not core_ok(r):
                skipped_invalid += 1
                continue

            r["record_id"] = f"dd_prod_{pid}"
            r["review_image_urls"] = r.get("review_image_urls") if r.get("review_image_urls") not in (None, "") else "[]"
            r["truth_label"] = NA
            full_path = ""
            try:
                full_path = (json.loads(r.get("extra_json") or "{}") or {}).get("category_full_path") or ""
            except Exception:
                full_path = ""
            if not apply_profile_category(r, profile_key=profile_key, category_name=category_name,
                                          kw=kw or "", full_path=full_path, leaf_name=prod.get("category") or ""):
                skipped_cat += 1
                continue
            try:
                ex = json.loads(r["extra_json"])
            except Exception:
                ex = {}
            ex["unit_mode"] = "product"
            if chosen_c is None:
                ex["no_review_for_item"] = True
            r["extra_json"] = as_json(ex)
            if chosen_c is not None:
                used_rids.add(chosen_c["review_id"])

            rows.append(r)
            if len(rows) % 5 == 0 or len(rows) >= target:
                save_csv(args.out, rows)
                el = time.time() - t0
                rev_rows = sum(1 for x in rows if x.get("review_id") not in (None, "", NA))
                print(f"  [商品模式进度] 唯一商品 {len(rows)}/{target}（带评论 {rev_rows} 行）| 非本类过滤 {skipped_cat} | "
                      f"无三核心跳过 {skipped_invalid} | 已运行 {el/3600:.2f}h", flush=True)
        if len(rows) >= target:
            stopped_reason = "target_reached"
    except RiskBlocked as e:
        stopped_reason = f"risk_control_stopped: {e}"
        print(f"[风控停止] {e} 已原子保存 {len(rows)} 个商品到 {args.out}。处理验证后用相同命令加 --resume 续跑。", flush=True)
    except Exception as e:
        import traceback
        traceback.print_exc()
        stopped_reason = f"error: {type(e).__name__}: {e}"

    save_csv(args.out, rows)
    rev_rows = sum(1 for x in rows if x.get("review_id") not in (None, "", NA))
    stats = {
        "platform": "dangdang", "unit": "product",
        "category_profile": profile_key or NA, "category_name": (cat_disp or NA),
        "target_unique_products": target, "collected_unique_products": len(rows),
        "rows_with_review": rev_rows,
        "core_check": {"all_three_core_ok_pct": round(sum(1 for r in rows if core_ok(r)) * 100.0 / len(rows), 2) if rows else 0.0},
        "skipped_invalid_core": skipped_invalid, "skipped_off_category": skipped_cat,
        "elapsed_seconds": round(time.time() - t0, 1), "stopped_reason": stopped_reason,
    }
    with open(os.path.splitext(args.out)[0] + "_stats.json", "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)
    print(f"[商品模式结束] 唯一商品 {len(rows)}/{target}（带评论 {rev_rows} 行）-> {args.out}；三核心达标率={stats['core_check']['all_three_core_ok_pct']}%；原因={stopped_reason}", flush=True)
    if len(rows) < target:
        print(f"[重要提示] 当前平台可采到的【{cat_disp or '目标类别'}】候选已耗尽或达页数上限，实际仅 {len(rows)} 个唯一商品（目标 {target}）。"
              f"脚本绝不拿其它类别或重复商品凑数，请向组长如实汇报该平台此类目供给量。", flush=True)
    print(f"交付前请运行：python verify_output.py --csv {args.out} --unit product --platform dangdang --min-products {min(len(rows), target)}", flush=True)
    if stopped_reason.startswith("risk_control"):
        return 2
    return 0 if len(rows) >= target else 3


def main():
    ap = argparse.ArgumentParser(description="当当移动端匿名评论采集器（38列统一字段、强制三核心字段）")
    default_seeds = "1309821137,1364193367,1438138285,1322754872,1477608567,1218675086,1218673686,1218836186,1358395530,1499520450"
    ap.add_argument("--seed-pids", default=None,
                    help=f"优先入池的种子商品 pid（逗号分隔）。不传且未给 --seed-pids-file 时使用内置种子：{default_seeds}")
    ap.add_argument("--seed-pids-file", default="",
                    help="从 txt 文件读取种子 pid（逗号/空格/换行分隔，一行一个最佳），适合大批量共享商品池；给了该文件则不再自动混入内置种子")
    ap.add_argument("--keywords", default="",
                    help="搜索关键词（逗号分隔）。不传时：商品模式用 --category-profile 画像词库或全品类词库；评论模式用默认词")
    ap.add_argument("--sort-type", default="sales_1", help="搜索排序类型（官方 nav.tpl：sales_1 销量、default_0 默认、score_1 好评），默认 sales_1")
    ap.add_argument("--include-books", action="store_true",
                    help="搜索候选中包含图书（默认仅保留 is_publication!='1' 且类目非 01. 开头的非图书实物商品；显式 seed-pids 不受此过滤影响）")
    ap.add_argument("--max-products", type=int, default=10, help="最多入池轮询的有效商品数（默认 10；大批量请调大，如 50~200）")
    ap.add_argument("--min-review-count", type=int, default=40, help="非种子搜索候选入池的搜索侧最低评论总数门槛（默认 40；种子 pid 不受此限）")
    ap.add_argument("--min-page1-reviews", type=int, default=10,
                    help="入池商品 App 接口第 1 页至少返回的真实用户评论条数（默认 10，用于过滤“总数高但几乎全是自动好评”的商品）")
    ap.add_argument("--max-pages-per-product", type=int, default=40, help="单商品最大翻页上限（每页 20 条，默认 40 页=最多 800 条/商品；大批量可调大如 100）")
    ap.add_argument("--limit", type=int, default=300, help="目标评论总条数（含 --resume 恢复的行），默认 300")
    ap.add_argument("--sleep", type=float, default=SAFE_MIN_SLEEP, help=f"请求间隔秒数（下限 {SAFE_MIN_SLEEP}s，只能调高）")
    ap.add_argument("--proxy", default="", help="可选国内代理 URL；默认空=国内本机直连（严禁海外代理）")
    ap.add_argument("--out", default="dangdang_reviews.csv", help="输出 CSV 路径（已存在且非空时须加 --resume 或 --overwrite，否则退出码 4 拒绝覆盖）")
    ap.add_argument("--resume", action="store_true", help="从 --out 已有 CSV 恢复行与 review_id 去重集合继续采集")
    ap.add_argument("--overwrite", action="store_true", help="显式允许覆盖 --out 已有文件（与 --resume 同时给时以 --resume 为准）")
    ap.add_argument("--unit", choices=["review", "product"], default="review", help="review=按评论条数（默认旧模式）；product=按唯一商品计数（每行一个不同 pid）")
    ap.add_argument("--target-products", type=int, default=None, help="商品粒度模式下的目标唯一商品数（不给则取 --limit 数值）")
    from category_utils import add_category_unit_args
    add_category_unit_args(ap)
    args = ap.parse_args()
    if getattr(args, "unit", "review") == "product":
        return run_product_unit(args)

    if args.seed_pids_file and not os.path.exists(args.seed_pids_file):
        print(f"[错误] --seed-pids-file 文件不存在：{args.seed_pids_file}", flush=True)
        return 1

    # 在任何网络请求前先检查输出文件，杜绝误覆盖
    rows = prepare_output_file(args.out, args.resume, args.overwrite)
    seen = {r["review_id"] for r in rows if r.get("review_id") not in (None, "", NA)}

    sleep = max(float(args.sleep), SAFE_MIN_SLEEP)
    client = DangdangMobileClient(sleep=sleep, proxy=args.proxy)
    t0 = time.time()
    crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stopped_reason = "target_reached"
    skipped_core = 0

    seed_raw = args.seed_pids if args.seed_pids is not None else ("" if args.seed_pids_file else default_seeds)
    seed_pids = [p.strip() for p in seed_raw.split(",") if p.strip().isdigit()]
    if args.seed_pids_file:
        for p in re.split(r"[,\s]+", open(args.seed_pids_file, encoding="utf-8-sig").read()):
            p = p.strip()
            if p.isdigit() and p not in seed_pids:
                seed_pids.append(p)
    keywords = [k.strip() for k in (args.keywords or "积木拼装玩具,滴露消毒液,良品铺子,电磁炉家用").split(",") if k.strip()]

    prod_map, js_map, next_pg, pages_per_item, added_per_item = {}, {}, {}, {}, {}

    if rows:
        print(f"[断点续采] 已从 {args.out} 恢复 {len(rows)} 条已有评论（review_id 去重），继续采到目标 {args.limit} 条", flush=True)
    print(f"[启动] 当当移动端匿名采集（无需登录），目标 {args.limit} 条，间隔 {sleep}s，国内直连", flush=True)

    try:
        # 1) 候选队列：种子优先，然后各搜索关键词按轮次交错（保证品类多样）
        kw_lists = {}
        for kw in (keywords if len(rows) < args.limit else []):
            collected_kw, seen_kw = [], set()
            try:
                for spg in (1, 2, 3):
                    prods = client.search_products(kw, page=spg, sort_type=args.sort_type)
                    for p in prods:
                        if not args.include_books and (p.get("is_publication") == "1" or p.get("cat_paths", "").startswith("01.")):
                            continue
                        if p["review_count"] >= args.min_review_count and p["pid"] not in seen_kw:
                            seen_kw.add(p["pid"])
                            collected_kw.append(p)
                    if len(collected_kw) >= 6 or not prods:
                        break
                collected_kw.sort(key=lambda x: x["review_count"], reverse=True)
                kw_lists[kw] = collected_kw
                top_rc = [x["review_count"] for x in collected_kw[:4]]
                print(f"[搜索] {kw}: 满足评论>={args.min_review_count} 的候选 {len(collected_kw)} 个（Top评论数 {top_rc}）", flush=True)
            except TransientNetworkError as e:
                print(f"[搜索网络跳过] {kw}: {e}", flush=True)
                kw_lists[kw] = collected_kw
            except RiskBlocked:
                raise
            except Exception as e:
                print(f"[搜索跳过] {kw}: {type(e).__name__} {str(e)[:80]}", flush=True)
                kw_lists[kw] = collected_kw

        ordered_candidates = list(dict.fromkeys(seed_pids))
        for rank in range(25):
            for kw in keywords:
                lst = kw_lists.get(kw) or []
                if rank < len(lst):
                    pid = lst[rank]["pid"]
                    if pid not in ordered_candidates:
                        ordered_candidates.append(pid)

        active_pids = []
        # 2) 逐个构建商品池（校验商品三核心字段 + 评论第 1 页非空）
        for pid in ordered_candidates:
            if len(active_pids) >= args.max_products or len(rows) >= args.limit:
                break
            try:
                prod = client.get_product(pid)
            except TransientNetworkError as e:
                print(f"[跳过网络异常] 商品页 {pid}: {e}", flush=True)
                continue
            if not prod.get("_ok"):
                print(f"[跳过] {pid} 商品页三核心字段不全或缺评论链接", flush=True)
                continue
            try:
                p1 = client.get_review_page1(prod)
            except TransientNetworkError as e:
                print(f"[跳过网络异常] 评论首页 {pid}: {e}", flush=True)
                continue
            p1_list = p1.get("comments") or []
            print(f"[入池检查] {pid} 《{prod['title'][:22]}》 价={prod['price']} 评论总数={prod['spu_review_count']} 首页解析={len(p1_list)} 条", flush=True)
            if not p1["ok"] or len(p1_list) < max(1, int(args.min_page1_reviews)):
                print(f"  -> 首页真实评论 {len(p1_list)} 条 < 入池门槛 {args.min_page1_reviews}（多为自动好评或评论过少），剔除该商品", flush=True)
                continue

            prod["app_summary"] = p1.get("app_summary") or {}
            prod_map[pid] = prod
            js_map[pid] = p1.get("js_globals") or {}
            added_per_item[pid] = 0
            active_pids.append(pid)

            for c in p1_list:
                rid = c["review_id"]
                if rid in seen:
                    continue
                seen.add(rid)
                r = to_row(c, prod, crawl_time)
                if not core_ok(r):
                    skipped_core += 1
                    continue
                rows.append(r)
                added_per_item[pid] += 1
            # 续跑时首页已全量去重合并；按该商品累计条数推算下一页（若上次在某页中途停止，会重读该页并靠 review_id 去重补齐尾部）
            cnt_pid_total = sum(1 for r in rows if r["spu_id"] == pid)
            next_pg[pid] = max(2, (cnt_pid_total // 20) + 1)
            pages_per_item[pid] = next_pg[pid] - 1
            save_csv(args.out, rows)

        print(f"[池就绪] 有效入池商品 {len(active_pids)} 个: {active_pids}，当前累计 {len(rows)} 条", flush=True)

        # 3) 跨商品轮询后续页（第 2 页起）直到达到目标条数
        stagnant = 0
        while len(rows) < args.limit and active_pids and stagnant < 4:
            before = len(rows)
            for pid in list(active_pids):
                if len(rows) >= args.limit:
                    break
                pg = next_pg[pid]
                if pg > args.max_pages_per_product:
                    continue
                try:
                    res = client.get_review_page_next(prod_map[pid], js_map[pid], pg)
                except TransientNetworkError as e:
                    print(f"[轮询网络波动] pid={pid} p{pg}: {e}（保留页码下轮再试，不跳页）", flush=True)
                    continue
                next_pg[pid] = pg + 1
                pages_per_item[pid] = pg
                added = 0
                for c in res.get("comments") or []:
                    rid = c["review_id"]
                    if rid in seen:
                        continue
                    seen.add(rid)
                    r = to_row(c, prod_map[pid], crawl_time)
                    if not core_ok(r):
                        skipped_core += 1
                        continue
                    rows.append(r)
                    added += 1
                    added_per_item[pid] += 1
                    if len(rows) >= args.limit:
                        break
                if not res.get("comments") or not res.get("has_more", True):
                    # 该商品真实可见评论已采到头（App 接口 page_size=20，不满页或空页即无下一页），直接淘汰不再空转
                    next_pg[pid] = args.max_pages_per_product + 1
                print(f"[轮询] pid={pid} p{pg}: 本页解析 {len(res.get('comments') or [])}，新增有效 {added}，累计 {len(rows)}/{args.limit}", flush=True)
                save_csv(args.out, rows)

            active_pids = [p for p in active_pids if next_pg.get(p, 1) <= args.max_pages_per_product]
            if len(rows) == before:
                stagnant += 1
            else:
                stagnant = 0
        stopped_reason = "target_reached" if len(rows) >= args.limit else "pool_exhausted"
    except RiskBlocked as e:
        print(f"[风控停止] {e} 已保存已采部分（{len(rows)} 条）。", flush=True)
        stopped_reason = f"risk_control_stopped: {e}"
    except Exception as e:
        import traceback
        traceback.print_exc()
        stopped_reason = f"error: {type(e).__name__}: {e}"

    # 回填样本内 SKU 计数（非平台原生总量，存 extra_json）
    sku_cnt = {}
    for r in rows:
        sku_cnt[r["sku_id"]] = sku_cnt.get(r["sku_id"], 0) + 1
    for r in rows:
        ex = json.loads(r["extra_json"])
        ex["sample_sku_review_count"] = sku_cnt.get(r["sku_id"], 0)
        ex.setdefault("item_collected_in_run", added_per_item.get(r["spu_id"], 0))
        r["extra_json"] = as_json(ex)

    save_csv(args.out, rows)
    elapsed = time.time() - t0
    pool_brief = {p: {"title": prod_map[p]["title"], "price": prod_map[p]["price"],
                      "collected": added_per_item.get(p, 0), "pages_fetched": pages_per_item.get(p, 0)}
                  for p in prod_map}
    stats = build_stats(rows, client, client.sleep, args.limit, elapsed, stopped_reason, skipped_core, pool_brief)
    stats["resume_used"] = bool(args.resume)
    stats["total_rows_in_csv"] = len(rows)
    stats_path = os.path.splitext(args.out)[0] + "_stats.json"
    with open(stats_path, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)
    print(f"[完成] 写入 {len(rows)} 条 -> {args.out}；原因={stopped_reason}；核心三字段达标率={stats['core_check']['all_three_core_ok_pct']}%", flush=True)
    if stopped_reason.startswith("risk_control"):
        return 2
    return 0 if len(rows) >= args.limit else 3


if __name__ == "__main__":
    sys.exit(main())
