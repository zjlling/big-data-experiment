# -*- coding: utf-8 -*-
"""
淘宝/天猫真实评论与商品信息采集器（浏览器页面内 JSONP 主模式 + 纯 Python mtop 备选，38 列统一字段）
====================================================================================================
核心架构（参考开源 LeapYa/taobao-review-crawler 与本次多轮实测风控根因）：
1. 默认主模式（--mode browser）【商品元数据 + 评论接口都在真实有头浏览器内完成】：
   * 为每个商品在浏览器中打开标签页 https://item.taobao.com/item.htm?id={item}（天猫自动跳 detail.tmall.com 同理）；
   * 商品元数据（标题、现价/原价、商品主图、SKU 价格表与规格图、店铺编号、店名、店星级、发货地、6 项 DSR、副标题）
     直接离线解析该页面 HTML 内嵌 hydration JSON：loaderData.home.data.res，【不调用】mtop 商详 API（pcdetail 极易 punish）；
   * 评论调用在该商品自己的页面内通过 <script src="https://h5api.m.taobao.com/h5/mtop.taobao.rate.detaillist.get/6.0/?...">
     发起官方 H5 JSONP 请求（与淘宝 H5 前端原生加载评论的方式一致）：
       - 使用浏览器原生 TLS/HTTP2 指纹、真实 User-Agent、Referer=当前商品详情页 URL、浏览器实时 _m_h5_tk 签名；
       - 彻底规避纯 Python requests 因 CPython OpenSSL TLS 指纹在第 7~8 次请求被识别触发 x5sec/punish 的问题（本次实测实证）；
       - 回调结果通过 window 对象直接读取 JSON，不走 Python 解析 script 阻塞，安全稳定。
   * 浏览器接入方式二选一：
       - --attach-cdp http://127.0.0.1:9222：连接用户已打开并登录好的浏览器（推荐！遇滑块/登录可直接在同窗口人工处理，
         爬虫断开后浏览器与用户登录态保持不动）；
       - 不传 --attach-cdp：自动启动独立持久化 profile 的有头浏览器并注入 --state 中的淘宝 cookie（不碰其他软件窗口）。
2. 备选模式（--mode python）：纯 Python requests 签名调 mtop.taobao.rate.detaillist.get（适合短页数/干净住宅 IP；
   实测连续多页后可能因非浏览器 TLS 指纹触发 x5sec 并连带账号掉线，故作为备选并默认严格限速）。

风控与安全纪律（强制写死，不可调低）：
- 评论接口配额保护：任意两次 mtop 评论请求间隔 >= --sleep（默认 19s，硬下限 18s）且【62 秒滑动窗口内最多 3 次请求】。
- _m_h5_tk 过期（TOKEN_EXOIRED / TOKEN_EMPTY）：浏览器/Session 自动吸收新 token 后间隔重签【仅 1 次】。
- 一旦命中 RGV587 / FAIL_SYS_USER_VALIDATE / punish / x5sec / _____tmd_____ 或页面跳转登录墙：
  立即抛 RiskBlocked 停止整个任务（退出码 2），原子保存已采集部分与翻页断点，【绝不自动重试、绝不绕过验证码】。
- 支持 --resume：从上次 --out CSV 与每商品已采条数恢复（已采页自动跳过、review_id 全局去重）。
  人工在浏览器完成滑块/重新登录后，重新执行相同命令并加 --resume 即可无缝续采到目标条数。
- 三核心字段强保证：product_title、price、商品图（SKU 图或 SPU 主图）任一缺失的行不写入 CSV。
- review_date 统一 YYYY-MM-DD；review_time 统一 HH:MM:SS（detaillist 接口 feedbackDate 仅精确到日，故如实记 NA，不拿日期冒充）。
- truth_label 恒为 NA（爬取阶段绝不伪造商品真假标签）。
"""
import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
from collections import deque
from datetime import datetime

import requests

API_HOST = "https://h5api.m.taobao.com/h5/"
REVIEW_API = "mtop.taobao.rate.detaillist.get"
REVIEW_V = "6.0"
APP_KEY = "12574478"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SAFE_MIN_SLEEP = 18.0           # 任意两次 mtop 评论调用最小间隔硬下限秒数
WINDOW_SECONDS = 62.0           # 滑动窗口长度（>60s 留安全余量）
WINDOW_MAX_CALLS = 3            # 窗口内最大请求数（对齐官方开源项目 3页/60s 配额）
MAX_PAGES_PER_ITEM_SAFE = 50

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

RISK_CODES = ("RGV587", "FAIL_SYS_USER_VALIDATE", "FAIL_SYS_ILLEGAL_ACCESS",
              "_____tmd_____", "x5sec", "FAIL_BIZ_CAPTCHA", "USER_VALIDATE")
RATE_TO_STAR = {"1": "5", "0": "3", "-1": "1"}


class RiskBlocked(RuntimeError):
    """命中淘宝风控码/处罚页/登录态失效，立即停止，绝不重试或绕过。"""


def is_na(v):
    return v in (NA, None, "", "[]", "{}")


def norm_price(v):
    if v is None or isinstance(v, (dict, list)):
        return NA
    m = re.search(r"\d+(?:\.\d+)?", str(v))
    if not m:
        return NA
    try:
        return m.group(0) if float(m.group(0)) > 0 else NA
    except ValueError:
        return NA


def norm_img(u):
    if not u or not isinstance(u, str):
        return NA
    u = u.strip()
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http"):
        return u
    return NA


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
    return NA


def pseudo_id(raw):
    if raw in (None, "", NA, "0"):
        return NA
    return hashlib.md5((str(raw) + SALT).encode("utf-8")).hexdigest()[:16]


def as_json(obj):
    return json.dumps(obj, ensure_ascii=False)


def dig(obj, *path, default=NA):
    cur = obj
    for p in path:
        if not isinstance(cur, dict) or p not in cur:
            return default
        cur = cur[p]
    return default if cur is None else cur


def clean_title(s):
    return str(s).strip()


def extract_balanced_json(text, start_idx):
    depth, in_str, esc = 0, False, False
    n = len(text)
    for i in range(start_idx, n):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start_idx:i + 1]), i + 1
    raise ValueError("unbalanced braces")


def extract_res_from_html(html):
    """从商品页 HTML 内嵌脚本提取 loaderData.home.data.res（商品详情结构）。"""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    for sc in soup.find_all("script"):
        st = sc.string or sc.get_text() or ""
        if '"sku2info"' not in st or '"titleVO"' not in st:
            continue
        for am in re.finditer(r"(?:window\.[A-Za-z0-9_$\[\]'\"]+\s*=\s*|var\s+[A-Za-z0-9_$]+\s*=\s*)\{", st):
            sidx = am.end() - 1
            try:
                obj, _ = extract_balanced_json(st, sidx)
            except Exception:
                continue
            res = dig(obj, "loaderData", "home", "data", "res", default=None)
            if isinstance(res, dict) and ("item" in res or "titleVO" in res or "componentsVO" in res):
                return res
        sidx = st.find("{")
        if sidx != -1:
            try:
                obj, _ = extract_balanced_json(st, sidx)
                res = dig(obj, "loaderData", "home", "data", "res", default=None)
                if isinstance(res, dict):
                    return res
            except Exception:
                pass
    return {}


def parse_pcdetail(j, item_id):
    """解析商品详情结构（兼容 pcdetail 响应与商品页内嵌 res）。"""
    d = j.get("data") if isinstance(j, dict) else {}
    if not isinstance(d, dict):
        return {}
    cvo = d.get("componentsVO") or d.get("componentsVo") or {}
    if not isinstance(cvo, dict):
        cvo = {}
    else:
        cvo = dict(cvo)
    seller = d.get("seller") or cvo.get("seller") or {}
    item = d.get("item") or {}
    sku_base = d.get("skuBase") or {}
    sku_core = d.get("skuCore") or {}
    for k in ("priceVO", "deliveryVO", "storeCardVO", "titleVO", "subTitleVO"):
        if k not in cvo and isinstance(d.get(k), (dict, list)):
            cvo[k] = d[k]

    shop_id = seller.get("shopId") or dig(cvo, "storeCardVO", "shopId", default=None)
    if shop_id in (None, "", NA):
        u = seller.get("pcShopUrl") or seller.get("shopUrl") or dig(cvo, "storeCardVO", "shopUrl", default="") or ""
        m = re.search(r"shop(\d+)\.taobao\.com", str(u))
        if m:
            shop_id = m.group(1)
    seller_id = seller.get("sellerId") or seller.get("userId")
    if shop_id in (None, "", NA):
        shop_id = seller_id

    shop_name = (seller.get("shopName") or seller.get("sellerNick")
                 or dig(cvo, "storeCardVO", "shopName", default=None) or NA)
    shop_star = dig(cvo, "storeCardVO", "starNum", default=None) or dig(cvo, "storeCardVO", "overallScore", default=None)
    if shop_star in (None, ""):
        shop_star = d.get("starNum") or dig(d, "storeCardVO", "starNum", default=None)
    shop_star = str(shop_star).strip() if shop_star not in (None, "") else NA

    dsr = {}
    for ev in (seller.get("evaluates") or []):
        if isinstance(ev, dict) and ev.get("title"):
            dsr[clean_title(ev["title"])] = str(ev.get("score", "")).strip()
    for ev in (dig(cvo, "storeCardVO", "evaluates", default=[]) or []):
        if isinstance(ev, dict) and (ev.get("title") or ev.get("name")):
            dsr[clean_title(ev.get("title") or ev.get("name"))] = str(ev.get("score", "")).strip()

    ship_from = dig(cvo, "deliveryVO", "deliveryFromAddr", default=NA)
    aging = dig(cvo, "deliveryVO", "agingDesc", default=None) or dig(cvo, "deliveryVO", "agingText", default=None)

    price_vo = cvo.get("priceVO") or {}
    price_txt = dig(price_vo, "price", "priceText", default=NA)
    orig_price = (dig(price_vo, "price", "originalPrice", default=None)
                  or dig(price_vo, "price", "marketPrice", default=None)
                  or dig(price_vo, "marketPrice", "priceText", default=None) or NA)

    imgs = item.get("images") or dig(cvo, "headImageVO", "images", default=[])
    if isinstance(imgs, str):
        imgs = [imgs]
    spu_imgs = []
    for u in imgs or []:
        uu = norm_img(u)
        if uu != NA and uu not in spu_imgs:
            spu_imgs.append(uu)

    val_img, props_summary = {}, {}
    for prop in (sku_base.get("props") or []):
        if not isinstance(prop, dict):
            continue
        pname = prop.get("name") or "规格"
        vnames = []
        for val in (prop.get("values") or []):
            if not isinstance(val, dict):
                continue
            vname = val.get("name")
            if vname:
                vnames.append(vname)
            vim = norm_img(val.get("image") or val.get("img"))
            if vname and vim != NA:
                val_img.setdefault(vname, vim)
            vid = val.get("vid") or val.get("valueId")
            if vid and vim != NA:
                val_img[str(vid)] = vim
        if vnames:
            props_summary[pname] = vnames[:40]

    sku_price_map = {}
    for sid, info in (sku_core.get("sku2info") or {}).items():
        if isinstance(info, dict):
            p_txt = dig(info, "price", "priceText", default=None)
            if p_txt is None and isinstance(info.get("price"), (str, int, float)):
                p_txt = info.get("price")
            if p_txt is not None:
                sku_price_map[str(sid)] = p_txt

    title = item.get("title") or dig(cvo, "titleVO", "title", "title", default=None)
    if isinstance(title, dict):
        title = title.get("title")
    title = title or dig(cvo, "titleVO", "titleText", default=None) or NA

    subtitle = item.get("subtitle") or dig(cvo, "subTitleVO", "subtitle", default=None)
    if subtitle in (None, NA, ""):
        subs = dig(cvo, "titleVO", "subTitles", default=[]) or []
        if isinstance(subs, list):
            parts = [s.get("title") for s in subs if isinstance(s, dict) and s.get("title")]
            subtitle = " | ".join(parts) if parts else NA
    subtitle = subtitle or NA

    category = item.get("categoryId") or item.get("itemCateId") or dig(cvo, "extensionInfoVO", "itemCateId", default=None)
    category = str(category) if category not in (None, "") else NA

    desc_url = item.get("taobaoDescUrl")
    if not isinstance(desc_url, str):
        desc_url = NA

    return {
        "title": title, "subtitle": subtitle,
        "sku_text": item.get("skuText") or NA,
        "price": norm_price(price_txt), "price_raw": price_txt,
        "original_price": norm_price(orig_price),
        "shop_id": str(shop_id) if shop_id not in (None, "") else NA,
        "seller_id": str(seller_id) if seller_id not in (None, "") else NA,
        "shop_name": shop_name, "shop_star": shop_star,
        "ship_from": str(ship_from) if ship_from not in (None, "") else NA,
        "aging_desc": aging, "category": category,
        "spu_images": spu_imgs, "val_img": val_img,
        "sku_price_map": sku_price_map, "props_summary": props_summary,
        "dsr": dsr, "taobao_desc_url": desc_url,
        "source": "browser_page_json",
    }


def parse_from_meta_html(html, item_id):
    res = extract_res_from_html(html)
    if not res:
        return {}
    return parse_pcdetail({"data": res}, item_id)


def parse_appended(af):
    if not af:
        return NA
    try:
        d = af if isinstance(af, dict) else json.loads(af)
    except Exception:
        return str(af).strip() or NA
    for k in ("appendedFeedback", "appendContent", "feedback", "content"):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return NA


def to_row(rate, item_id, meta, summary, crawl_time):
    meta = meta or {}
    rid = str(rate.get("id") or "")
    sid = str(rate.get("skuId") or "")
    sku_p_raw = (meta.get("sku_price_map") or {}).get(sid)
    price = norm_price(sku_p_raw) if sku_p_raw is not None else NA
    if price in (None, NA):
        price = meta.get("price", NA)

    sku_desc = rate.get("skuValueStr") or NA
    sku_map_raw = rate.get("skuMap")
    sku_map = {}
    if isinstance(sku_map_raw, dict):
        sku_map = sku_map_raw
    elif isinstance(sku_map_raw, str) and sku_map_raw.strip().startswith("{"):
        try:
            sku_map = json.loads(sku_map_raw)
        except Exception:
            pass
    if (sku_desc == NA or not sku_desc) and sku_map:
        sku_desc = "；".join(f"{k}：{v}" for k, v in sku_map.items())
    if not sku_desc or sku_desc == NA:
        sku_desc = meta.get("sku_text") if meta.get("sku_text") not in (None, NA, "") else (meta.get("title") or NA)

    # SKU 规格图：按 skuMap 的规格值去 val_img 匹配；注意只放匹配到的规格图，若无匹配则回退商品主图（均为商品图）
    sku_imgs = []
    for v in sku_map.values():
        u = (meta.get("val_img") or {}).get(str(v))
        if u and u not in sku_imgs:
            sku_imgs.append(u)
    if not sku_imgs:
        sku_imgs = [val for val in (meta.get("val_img") or {}).values() if isinstance(val, str)][:1]
    spu_imgs = meta.get("spu_images") or []
    if not sku_imgs and spu_imgs:
        sku_imgs = [spu_imgs[0]]
    if not spu_imgs and sku_imgs:
        spu_imgs = list(sku_imgs)

    title = meta.get("title")
    if title in (None, NA, ""):
        title = rate.get("auctionTitle") or NA

    fb_date = rate.get("feedbackDate") or rate.get("createTime") or ""
    rdate = norm_date(fb_date)
    mtime = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", str(fb_date) + " " + str(rate.get("createTime") or ""))
    rtime = f"{int(mtime.group(1)):02d}:{mtime.group(2)}:{mtime.group(3) or '00'}" if mtime else NA

    interact = rate.get("interactInfo") or {}
    if not isinstance(interact, dict):
        interact = {}
    like_cnt = interact.get("likeCount")
    if like_cnt is None:
        like_cnt = rate.get("likeCount", 0)
    like_cnt = str(like_cnt) if str(like_cnt).lstrip("-").isdigit() else "0"

    rate_type = str(rate.get("rateType") if rate.get("rateType") is not None else "")
    rating = RATE_TO_STAR.get(rate_type, NA)  # userStar 实测为会员星标('7'/'8'/'9')而非1-5评分，不用它

    unick = rate.get("reduceUserNick") or rate.get("userNick") or NA
    raw_uid = rate.get("userId")
    if raw_uid not in (None, "", "0"):
        user_id = pseudo_id(raw_uid)
        uid_basis = "userId_hashed"
    elif unick != NA:
        user_id = pseudo_id("nick:" + unick)
        uid_basis = "masked_nick_hashed"
    else:
        user_id, uid_basis = NA, "none"

    pics = rate.get("feedPicPathList") or []
    if isinstance(pics, str):
        try:
            pics = json.loads(pics)
        except Exception:
            pics = [pics] if pics.startswith("http") or pics.startswith("//") else []
    review_imgs = []
    for u in pics:
        uu = norm_img(u)
        if uu != NA and uu not in review_imgs:
            review_imgs.append(uu)

    spu_total = summary.get("total")
    if spu_total in (None, ""):
        spu_total = summary.get("feedAllCount")
    spu_total = str(spu_total) if spu_total not in (None, "") else NA

    spu_desc_parts = []
    for k in ("subtitle", "sku_text"):
        v = meta.get(k)
        if v not in (None, NA, ""):
            spu_desc_parts.append(str(v))
    spu_desc = " | ".join(spu_desc_parts)[:1500] if spu_desc_parts else (title if title != NA else NA)

    category = meta.get("category")
    if category in (None, NA, ""):
        category = str(summary.get("itemCateId")) if summary.get("itemCateId") else NA

    ex_map = rate.get("extraInfoMap") or {}
    if not isinstance(ex_map, dict):
        ex_map = {}

    image_flags_obj = {}
    if summary.get("ai_photo_tag_global"):
        image_flags_obj["ai_photo_tag_text"] = summary["ai_photo_tag_global"]
        image_flags_obj["ai_photo_tag_scope"] = "item_review_panel_global_hint"  # 商品面板级官方AI提示，非逐条真值
    if summary.get("rate_ai_photo_feedback") is not None:
        image_flags_obj["rate_ai_photo_feedback_enabled"] = summary.get("rate_ai_photo_feedback")
    if summary.get("is_ai_flood_category") is not None:
        image_flags_obj["is_ai_flood_category"] = summary.get("is_ai_flood_category")

    r = {k: NA for k in FIELDS}
    r.update({
        "platform": "taobao",
        "record_id": f"tb_{rid}" if rid else NA,
        "crawl_time": crawl_time,
        "product_url": f"https://item.taobao.com/item.htm?id={item_id}",
        "spu_id": str(item_id),
        "sku_id": sid or NA,
        "category": category,
        "product_title": title,
        "price": price,
        "original_price": meta.get("original_price") if meta.get("original_price") not in (None, NA, "") else NA,
        "product_attrs": as_json(meta.get("props_summary") or {}) if meta.get("props_summary") else NA,
        "sku_desc": sku_desc,
        "spu_desc": spu_desc,
        "sku_image_urls": as_json(sku_imgs) if sku_imgs else NA,
        "spu_image_urls": as_json(spu_imgs) if spu_imgs else NA,
        "sku_review_count": NA,  # 平台不公开 SKU 原生评论总数；样本内 SKU 计数写 extra_json.sample_sku_review_count
        "spu_review_count": spu_total,
        "shop_id": meta.get("shop_id") or NA,
        "shop_name": meta.get("shop_name") or NA,
        "ship_from": meta.get("ship_from") or NA,
        "shop_star": meta.get("shop_star") or NA,
        "review_id": rid or NA,
        "review_text": (rate.get("feedback") or "").strip() or NA,
        "review_date": rdate,
        "review_time": rtime,
        "review_like_count": like_cnt,
        "review_dislike_count": NA,  # 接口仅返回当前用户是否已点踩(alreadyDislike)，非点踩总数
        "review_rating": rating,
        "review_image_urls": as_json(review_imgs) if review_imgs else "[]",
        "appended_text": parse_appended(rate.get("appendedFeed")),
        "merchant_reply": (rate.get("reply") or "").strip() or NA,
        "user_id": user_id,
        "user_nick": unick,
        "user_level": str(rate.get("creditLevel")) if rate.get("creditLevel") not in (None, "") else NA,
        "reviewer_location": rate.get("address") or NA,
        "image_flags": as_json(image_flags_obj) if image_flags_obj else NA,
        "truth_label": NA,
        "extra_json": as_json({
            "user_id_basis": uid_basis,
            "seller_id": meta.get("seller_id"),
            "dsr": meta.get("dsr") or None,
            "price_text_raw": sku_p_raw or meta.get("price_raw"),
            "sku_map": sku_map,
            "rate_type": rate_type or None,
            "feedback_date_raw": rate.get("feedbackDate"),
            "create_time_raw": rate.get("createTime"),
            "create_time_interval": rate.get("createTimeInterval"),
            "repurchase_tip": ex_map.get("repurchaseCountOneTip"),  # 如“TA近两年买过1次该商品”——复购/刷单判假参考
            "user_grade_tag": ex_map.get("userGrade"),
            "repeat_business": rate.get("repeatBusiness"),        # 平台标记是否回头客
            "user_mark": rate.get("userMark"),
            "gold_user": rate.get("goldUser"),
            "interact_read_count": interact.get("readCount"),
            "interact_comment_count": interact.get("commentCount"),
            "already_dislike": interact.get("alreadyDislike"),
            "dislike_reasons": summary.get("dislike_reasons"),  # 平台点踩理由标签（含“没帮助”“不真实”等语义参考）
            "item_cate_id": summary.get("itemCateId"),
            "total_page": summary.get("totalPage"),
            "meta_source": meta.get("source"),
        }),
    })
    return r


def core_ok(r):
    return (not is_na(r["product_title"])
            and not is_na(r["price"])
            and (not is_na(r["sku_image_urls"]) or not is_na(r["spu_image_urls"])))


def _rate_limit_common(sleep_s, window, last_ts_holder):
    """通用限速：固定最小间隔 + 62s 滑动窗口最多 3 次。"""
    now = time.time()
    dt = now - last_ts_holder[0]
    if dt < sleep_s:
        time.sleep(sleep_s - dt)
    now = time.time()
    while window and now - window[0] > WINDOW_SECONDS:
        window.popleft()
    if len(window) >= WINDOW_MAX_CALLS:
        wait_s = window[0] + WINDOW_SECONDS - now + 0.5
        if wait_s > 0:
            print(f"  [配额保护] 最近 {WINDOW_SECONDS:.0f}s 窗口已达 {len(window)} 次请求，休眠 {wait_s:.1f}s 防限流...", flush=True)
            time.sleep(wait_s)
    last_ts_holder[0] = time.time()
    window.append(last_ts_holder[0])


def _parse_mtop_body(txt):
    t = (txt or "").strip()
    if not t:
        raise RiskBlocked("评论接口返回空响应，疑似风控拦截，已停止。")
    if t.startswith("{") or t.startswith("["):
        return json.loads(t)
    m = re.search(r"^[^(]+\((.*)\)\s*;?\s*$", t, re.S)
    if not m:
        raise RiskBlocked(f"评论接口返回非 JSON/JSONP 内容（{len(t)}B），疑似 HTML 风控页，已停止：{t[:80]!r}")
    return json.loads(m.group(1))


def _check_mtop_risk(j):
    ret = "::".join(str(x) for x in (j.get("ret") or []))
    if any(c in ret for c in RISK_CODES) or "punish" in ret.lower():
        raise RiskBlocked(f"{REVIEW_API} 命中风控码 [{ret}]，已按纪律立即停止、绝不重试。")
    if "SUCCESS" in ret and j.get("data") and ("punish" in json.dumps(j.get("data"), ensure_ascii=False)[:400] or "x5sec" in json.dumps(j.get("data"), ensure_ascii=False)[:400]):
        # data.url 指向处罚页时也视为风控（正常业务 SUCCESS 不会返回 punish url）
        durl = str((j.get("data") or {}).get("url") or "")
        if "punish" in durl or "x5sec" in durl or "_____tmd_____" in durl:
            raise RiskBlocked(f"{REVIEW_API} data.url 指向风控处罚页 [{durl[:90]}]，已停止。")
    return ret


class BrowserMtopClient:
    """通过真实浏览器商品页内 <script> JSONP 调 mtop 评论接口（原生 TLS/Referer/cookie/签名）。"""

    def __init__(self, attach_cdp="", state_path="", sleep=19.0, profile_dir=""):
        from playwright.sync_api import sync_playwright
        self._pw_cm = sync_playwright()
        self._pw = self._pw_cm.__enter__()
        self.sleep = max(float(sleep), SAFE_MIN_SLEEP)
        self.window = deque()
        self.last_ts = [0.0]
        self.requests_made = 0
        self.last_nav_ts = 0.0
        self.pages = {}
        self.ctx = None
        self.browser = None
        self.is_cdp = False

        if attach_cdp:
            self.browser = self._pw.chromium.connect_over_cdp(attach_cdp)
            self.ctx = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
            self.is_cdp = True
        else:
            profile_dir = profile_dir or os.path.join(os.path.expanduser("~"), ".cache", "ecom_tb_profile")
            os.makedirs(profile_dir, exist_ok=True)
            edge_exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
            kw = dict(user_data_dir=profile_dir, headless=False,
                      args=["--disable-blink-features=AutomationControlled", "--no-first-run"],
                      viewport={"width": 1366, "height": 880}, locale="zh-CN", ignore_https_errors=True)
            if os.path.exists(edge_exe):
                kw["executable_path"] = edge_exe
            self.ctx = self._pw.chromium.launch_persistent_context(**kw)
            try:
                self.ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            except Exception:
                pass
            if state_path and os.path.exists(state_path):
                st = json.load(open(state_path, encoding="utf-8"))
                raw_ck = st.get("cookies", st if isinstance(st, list) else [])
                tb_cookies = []
                for c in raw_ck:
                    dom = c.get("domain", "")
                    if "taobao.com" not in dom and "tmall.com" not in dom:
                        continue
                    tb_cookies.append({"name": c["name"], "value": c["value"], "domain": dom,
                                       "path": c.get("path", "/"), "secure": bool(c.get("secure", True))})
                if tb_cookies:
                    self.ctx.add_cookies(tb_cookies)

    def close(self, close_pages=False):
        # 注意：CDP 连接模式下绝不关闭用户的远程浏览器，只断开 CDP 连接（退出 Playwright driver 即自动断开）
        try:
            if close_pages and self.is_cdp:
                for p in self.pages.values():
                    try:
                        p.close()
                    except Exception:
                        pass
            if not self.is_cdp and self.ctx is not None:
                self.ctx.close()
        except Exception:
            pass
        try:
            self._pw_cm.__exit__(None, None, None)
        except Exception:
            pass

    def _pace_nav(self):
        """商品详情页导航限速：任意两次真实页面跳转间隔 >= max(6s, min(sleep, 12s))（默认约 9.5s）。"""
        min_nav = max(6.0, min(self.sleep, 12.0))
        dt = time.time() - self.last_nav_ts
        if dt < min_nav:
            time.sleep(min_nav - dt)
        self.last_nav_ts = time.time()

    def ensure_item_page(self, item):
        """复用单个已正常加载的页面顺序访问商品页（天猫会自动跳 detail.tmall.com）。
        实测 CDP 模式下频繁 ctx.new_page() 创建全新 about:blank 标签跨域跳转易卡死，复用已加载标签极稳定。
        """
        page = getattr(self, "shared_page", None)
        if page is None or page.is_closed():
            candidates = []
            for p in self.ctx.pages:
                try:
                    u = p.url or ""
                    if (not p.is_closed() and "about:blank" not in u and "chrome-error" not in u
                            and "edge://" not in u and "login.taobao.com" not in u and "_____tmd_____" not in u):
                        candidates.append(p)
                except Exception:
                    pass
            if candidates:
                # 优先选当前已在淘宝/天猫商品页的页面
                item_pages = [p for p in candidates if ("item.taobao.com" in p.url or "detail.tmall.com" in p.url)]
                page = item_pages[0] if item_pages else candidates[0]
            elif self.ctx.pages:
                page = self.ctx.pages[0]
            else:
                page = self.ctx.new_page()
            self.shared_page = page

        cur = page.url or ""
        if (f"id={item}" not in cur) or ("login" in cur) or ("_____tmd_____" in cur) or ("punish" in cur):
            self._pace_nav()
            try:
                page.goto(f"https://item.taobao.com/item.htm?id={item}", wait_until="domcontentloaded", timeout=30000)
            except Exception as e:
                # 若超时时页面 DOM 已经加载出商品数据（仅个别懒加载资源未完成），视为可用；否则交由上层按网络异常跳过本轮
                html_now = page.content() if not page.is_closed() else ""
                if "sku2info" not in html_now:
                    raise RuntimeError(f"商品页 {item} 导航超时且未加载出商详: {type(e).__name__}")
            page.wait_for_timeout(3500)
        self._check_page_state(page, item)
        self.pages[item] = page
        return page

    @staticmethod
    def _check_page_state(page, item):
        u = page.url or ""
        if "login.taobao.com" in u or "_____tmd_____" in u or "punish" in u:
            slider = page.evaluate("""() => {
                let c = 0;
                for (const e of document.querySelectorAll('iframe[src*="_____tmd_____"], div[id*="nc_"], div[class*="baxia"], iframe[src*="punish"]')) {
                    const r = e.getBoundingClientRect(); if (r.width > 60 && r.height > 30) c++;
                }
                return c;
            }""")
            raise RiskBlocked(f"商品页 {item} 被重定向到登录/风控页 ({u[:80]})，页面可见验证组件数={slider}。"
                              f"请在浏览器中完成登录或滑块验证后用 --resume 续跑。")

    def fetch_meta(self, item, local_html_dir=""):
        if local_html_dir:
            fp = os.path.join(local_html_dir, f"tb_meta_{item}.html")
            if os.path.exists(fp):
                m = parse_from_meta_html(open(fp, encoding="utf-8").read(), item)
                if m and m.get("title") not in (None, NA) and m.get("price") not in (None, NA):
                    return m
        page = self.ensure_item_page(item)
        html = page.content()
        m = parse_from_meta_html(html, item)
        # 自动写入本地商品页 HTML 缓存：续跑/分批补采同一商品时直接读缓存，不再重复打开页面
        if local_html_dir and m and m.get("title") not in (None, NA) and m.get("price") not in (None, NA) and m.get("spu_images"):
            os.makedirs(local_html_dir, exist_ok=True)
            fp = os.path.join(local_html_dir, f"tb_meta_{item}.html")
            tmp_fp = fp + ".tmp"
            with open(tmp_fp, "w", encoding="utf-8") as f:
                f.write(html)
            os.replace(tmp_fp, fp)
        return m

    def _get_token(self):
        for scope in (["https://h5api.m.taobao.com/"], ["https://item.taobao.com/"]):
            try:
                for c in self.ctx.cookies(scope):
                    if c.get("name") == "_m_h5_tk" and c.get("value"):
                        return c["value"]
            except Exception:
                pass
        return ""

    def review_page(self, item, page_no):
        last_err = None
        for attempt in (0, 1):
            _rate_limit_common(self.sleep, self.window, self.last_ts)
            tk = self._get_token()
            token = tk.split("_")[0] if tk else ""
            body = json.dumps({"auctionNumId": str(item), "pageNo": int(page_no), "pageSize": 20},
                              ensure_ascii=False, separators=(",", ":"))
            t_str = str(int(time.time() * 1000))
            sign = hashlib.md5(f"{token}&{t_str}&{APP_KEY}&{body}".encode("utf-8")).hexdigest()
            cb = "mtopjsonp" + str(int(time.time() * 1000) % 100000000) + str(attempt)
            from urllib.parse import urlencode
            params = {
                "jsv": "2.7.2", "appKey": APP_KEY, "t": t_str, "sign": sign,
                "api": REVIEW_API, "v": REVIEW_V, "type": "jsonp", "dataType": "jsonp",
                "callback": cb, "data": body,
            }
            full_url = f"{API_HOST}{REVIEW_API}/{REVIEW_V}/?" + urlencode(params)
            page = self.ensure_item_page(item)
            self.requests_made += 1

            raw_holder = {}

            def on_finished(req):
                try:
                    if "h5api.m.taobao.com" in req.url and cb in req.url:
                        raw_holder["req"] = req
                except Exception:
                    pass

            page.on("requestfinished", on_finished)
            js_result = None
            script_err = False
            try:
                page.evaluate("""([u, cb]) => {
                    window.__tb_cb_res = window.__tb_cb_res || {};
                    window.__tb_cb_err = window.__tb_cb_err || {};
                    window[cb] = function(d) { try { window.__tb_cb_res[cb] = JSON.stringify(d); } catch(e) { window.__tb_cb_err[cb] = 'stringify'; } };
                    const s = document.createElement('script');
                    s.src = u; s.async = true; s.id = 'mtsc_' + cb;
                    s.onerror = function() { window.__tb_cb_err[cb] = 'onerror'; };
                    document.head.appendChild(s);
                }""", [full_url, cb])
                waited = 0
                while waited < 18000:
                    page.wait_for_timeout(350)
                    waited += 350
                    js_result = page.evaluate(
                        "([cb]) => (window.__tb_cb_res && window.__tb_cb_res[cb]) || null", [cb])
                    if js_result:
                        break
                    err_flag = page.evaluate("([cb]) => (window.__tb_cb_err && window.__tb_cb_err[cb]) || ''", [cb])
                    if err_flag:
                        script_err = True
                        page.wait_for_timeout(300)
                        break
            finally:
                try:
                    page.remove_listener("requestfinished", on_finished)
                except Exception:
                    pass
                try:
                    page.evaluate("""([cb]) => {
                        try { delete window[cb]; } catch(e) {}
                        if (window.__tb_cb_res) delete window.__tb_cb_res[cb];
                        if (window.__tb_cb_err) delete window.__tb_cb_err[cb];
                        const el = document.getElementById('mtsc_' + cb); if (el) el.remove();
                    }""", [cb])
                except Exception:
                    pass

            raw_txt = None
            if js_result:
                try:
                    j = json.loads(js_result)
                except Exception:
                    j = _parse_mtop_body(js_result)
            else:
                # 回调未执行（常见为服务端返回非 JSONP 的 punish HTML），此时请求已 finished 或超时，安全读取原始响应诊断
                if "req" in raw_holder:
                    try:
                        resp = raw_holder["req"].response()
                        if resp is not None:
                            raw_txt = resp.text()
                    except Exception:
                        pass
                try:
                    j = _parse_mtop_body(raw_txt or "")
                except RiskBlocked:
                    raise RiskBlocked(f"{REVIEW_API} item={item} p{page_no} JSONP 未回调（script_err={script_err}），"
                                      f"原始响应头片段={(raw_txt or '')[:80]!r}，按风控纪律停止不重试。")

            ret = _check_mtop_risk(j)
            if ("TOKEN_EXOIRED" in ret or "TOKEN_EMPTY" in ret) and attempt == 0:
                print(f"  [{REVIEW_API}] token 过期，间隔 {self.sleep:.0f}s 后由浏览器新 token 重签一次...", flush=True)
                continue
            if ("TOKEN_EXOIRED" in ret or "TOKEN_EMPTY" in ret):
                raise RiskBlocked(f"{REVIEW_API} token 连续失效 [{ret}]，请检查登录态。")
            self._check_page_state(page, item)  # 若 JSONP 触发整页跳登录/验证，同样立即停止
            return j
        return {}


class PythonMtopClient:
    """备选：纯 Python requests mtop 签名客户端（严格限速，遇风控立即停止）。"""

    def __init__(self, state_path, sleep=SAFE_MIN_SLEEP, proxy=""):
        self.sleep = max(float(sleep), SAFE_MIN_SLEEP)
        self.s = requests.Session()
        self.s.trust_env = False
        if proxy:
            self.s.proxies = {"http": proxy, "https": proxy}
        self.s.headers.update({"User-Agent": UA, "Referer": "https://item.taobao.com/"})
        self.last_ts = [0.0]
        self.window = deque()
        self.requests_made = 0
        self._load_state(state_path)

    def _load_state(self, path):
        if not path or not os.path.exists(path):
            raise SystemExit(f"[错误] 找不到登录态文件：{path}")
        st = json.load(open(path, encoding="utf-8"))
        raw_ck = st.get("cookies", st if isinstance(st, list) else [])
        for c in raw_ck:
            dom = c.get("domain", "")
            if "taobao.com" in dom:
                self.s.cookies.set(c["name"], c["value"], domain=dom, path=c.get("path", "/"))
        names = {c.name for c in self.s.cookies}
        if not ({"cookie2", "unb", "_nk_", "tracknick"} & names):
            raise SystemExit("[错误] --state 中未发现淘宝登录标识。")

    def _get_token(self):
        for c in self.s.cookies:
            if c.name == "_m_h5_tk" and "taobao.com" in (c.domain or ""):
                return c.value
        for c in self.s.cookies:
            if c.name == "_m_h5_tk":
                return c.value
        return ""

    def review_page(self, item, page_no):
        for attempt in (0, 1):
            _rate_limit_common(self.sleep, self.window, self.last_ts)
            tk = self._get_token()
            token = tk.split("_")[0]
            body = json.dumps({"auctionNumId": str(item), "pageNo": int(page_no), "pageSize": 20},
                              ensure_ascii=False, separators=(",", ":"))
            t_str = str(int(time.time() * 1000))
            sign = hashlib.md5(f"{token}&{t_str}&{APP_KEY}&{body}".encode("utf-8")).hexdigest()
            params = {
                "jsv": "2.7.2", "appKey": APP_KEY, "t": t_str, "sign": sign,
                "api": REVIEW_API, "v": REVIEW_V, "type": "jsonp", "dataType": "jsonp",
                "callback": "mtopjsonp1", "data": body,
            }
            self.requests_made += 1
            r = self.s.get(f"{API_HOST}{REVIEW_API}/{REVIEW_V}/", params=params, timeout=25)
            txt = r.text
            if "_____tmd_____" in txt or "x5secdata" in txt or "punish" in txt[:600]:
                raise RiskBlocked(f"{REVIEW_API} 返回处罚页 (punish/x5sec)，已按纪律停止不重试。")
            j = _parse_mtop_body(txt)
            ret = _check_mtop_risk(j)
            if ("TOKEN_EXOIRED" in ret or "TOKEN_EMPTY" in ret) and attempt == 0:
                time.sleep(self.sleep)
                continue
            return j
        return {}


def build_stats(rows, m, limit, elapsed, stopped_reason, skipped_core, item_stats, meta_map, extra=None):
    n = len(rows)
    fill = {}
    for c in FIELDS:
        cnt = sum(1 for r in rows if not is_na(r[c]))
        fill[c] = {"count": cnt, "pct": round(cnt * 100.0 / n, 2) if n else 0.0}
    core_all = sum(1 for r in rows if core_ok(r))
    st = {
        "platform": "taobao",
        "login_required": True,
        "login_note": "必须登录淘宝（--attach-cdp 连接已登录浏览器，或 --state 注入登录 cookie 到独立浏览器）。",
        "network_mode": "真实浏览器页面内 JSONP（原生 TLS/cookie/Referer；严禁海外代理，海外 IP 必触发 RGV587）",
        "requested_limit": limit,
        "collected_rows": n,
        "unique_review_id": len({r["review_id"] for r in rows if r["review_id"] != NA}),
        "unique_record_id": len({r["record_id"] for r in rows}),
        "unique_spu_id": len({r["spu_id"] for r in rows}),
        "mtop_review_calls_made": m.requests_made,
        "min_interval_seconds": m.sleep,
        "window_quota": f"{WINDOW_MAX_CALLS} calls per {WINDOW_SECONDS:.0f}s",
        "elapsed_seconds": round(elapsed, 2),
        "stopped_reason": stopped_reason,
        "skipped_rows_missing_core": skipped_core,
        "per_item": item_stats,
        "items_meta_brief": {it: {"title": meta_map.get(it, {}).get("title"), "price": meta_map.get(it, {}).get("price"),
                                  "shop_name": meta_map.get(it, {}).get("shop_name")} for it in meta_map},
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
            "review_time": "mtop rate.detaillist.get 的 feedbackDate 精度为 YYYY年M月D日（仅到日），不含时分秒，故如实记 NA",
            "review_dislike_count": "接口仅返回当前用户是否已点踩(alreadyDislike)，不返回点踩总数",
            "sku_review_count": "平台不公开 SKU 原生评论总数（样本内 SKU 计数写入 extra_json.sample_sku_review_count）",
            "reviewer_location": "本批接口样本未返回 address 属地字段（接口对部分商品/区域才下发）",
            "review_image_urls": "非每条评论都有买家秀图片，无图评论如实记 []（有图率见核验报告）",
            "appended_text": "只有用户发布追评的评论才返回 appendedFeed，属于客观稀疏字段",
            "merchant_reply": "只有商家回复过的评论才返回 reply，属于客观稀疏字段",
            "original_price": "当 SKU 无划线价或 priceVO 未返回 originalPrice/marketPrice 时记 NA（price 现价 100% 有）",
        },
    }
    if extra:
        st.update(extra)
    return st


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
    """输出文件防误覆盖与断点恢复（退出码 4 表示文件已存在、拒绝误覆盖）。"""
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


def norm_item(s):
    s = (s or "").strip()
    if s.isdigit():
        return s
    m = re.search(r"[?&](?:id|itemId)=(\d+)", s)
    if m:
        return m.group(1)
    m = re.search(r"(?<!\d)(\d{10,15})(?!\d)", s)
    return m.group(1) if m else ""


def finalize_sku_counts(rows):
    sku_cnt = {}
    for r in rows:
        sid = r["sku_id"]
        if not is_na(sid):
            sku_cnt[sid] = sku_cnt.get(sid, 0) + 1
    for r in rows:
        ex = json.loads(r["extra_json"])
        ex["sample_sku_review_count"] = sku_cnt.get(r["sku_id"], 0)
        r["extra_json"] = as_json(ex)


def main():
    ap = argparse.ArgumentParser(description="淘宝/天猫采集器（默认浏览器内 JSONP，商品页内嵌 JSON 商详，38列强制三核心）")
    ap.add_argument("--state", default="", help="Playwright storage_state JSON（--mode python 必填；独立浏览器模式用于注入 cookie）")
    ap.add_argument("--mode", choices=["browser", "python"], default="browser", help="评论采集模式（默认且推荐 browser=真实浏览器页面内 JSONP，原生 TLS 指纹）")
    ap.add_argument("--allow-unsafe-mode", action="store_true",
                    help="仅供研究对照：显式允许非 CDP 独立浏览器注入 Cookie 模式或 --mode python（实测易触发 RGV587/x5sec 并连带掉线，正常采集严禁使用）")
    ap.add_argument("--attach-cdp", default="", help="可选：连接已打开的浏览器 CDP 地址（如 http://127.0.0.1:9222），直接复用其中已登录的淘宝会话")
    default_items = "891644124146,666640816810,730344766230,736750577642"
    ap.add_argument("--items", default=None,
                    help=f"商品 ID 或商品链接（含 id=数字），逗号分隔。不传且未给 --items-file 时用内置测试商品：{default_items}")
    ap.add_argument("--items-file", default="",
                    help="从 txt 文件读取商品 ID 或商品链接（逗号/空格/换行分隔，一行一个最佳；不要用淘口令或短链）；给了该文件则不再混入内置商品")
    ap.add_argument("--limit", type=int, default=300, help="目标评论总条数（含 --resume 已恢复行），默认 300")
    ap.add_argument("--resume", action="store_true", help="从 --out 已有 CSV 恢复行、review_id 去重并推算各商品下一页继续采集（--items 或 --items-file 应与原任务一致）")
    ap.add_argument("--overwrite", action="store_true", help="显式允许覆盖 --out 已有文件（与 --resume 同时给时以 --resume 为准）")
    ap.add_argument("--sleep", type=float, default=19.0, help=f"任意两次 mtop 评论调用最小间隔秒数（硬下限 {SAFE_MIN_SLEEP}s，只能调高）")
    ap.add_argument("--max-pages-per-item", type=int, default=30,
                    help=f"单商品最大评论页数（每页 20 条，默认 30 页=600 条/商品；硬上限 {MAX_PAGES_PER_ITEM_SAFE} 页=1000 条/商品）")
    ap.add_argument("--meta-html-dir", default="",
                    help="可选：商品页 HTML 缓存目录。传入后首次抓取自动保存 tb_meta_<item>.html，续跑/补采直接读缓存、不再重复打开商品页")
    ap.add_argument("--profile-dir", default="", help="独立浏览器持久 profile 目录（未用 --attach-cdp 时生效）")
    ap.add_argument("--proxy", default="", help="可选国内代理（仅 --mode python 生效；严禁海外代理）")
    ap.add_argument("--out", default="taobao_reviews.csv", help="输出 CSV 路径（已存在且非空时须加 --resume 或 --overwrite，否则退出码 4 拒绝覆盖）")
    args = ap.parse_args()

    if args.items_file and not os.path.exists(args.items_file):
        print(f"[错误] --items-file 文件不存在：{args.items_file}", flush=True)
        return 1

    # 在启动浏览器与发任何请求前先检查输出文件，杜绝误覆盖
    rows = prepare_output_file(args.out, args.resume, args.overwrite)
    seen = {r["review_id"] for r in rows if r.get("review_id") not in (None, "", NA)}

    sleep = max(float(args.sleep), SAFE_MIN_SLEEP)
    raw_item_tokens = []
    if args.items is not None:
        raw_item_tokens.extend(args.items.split(","))
    elif not args.items_file:
        raw_item_tokens.extend(default_items.split(","))
    if args.items_file:
        raw_item_tokens.extend(re.split(r"[,\s]+", open(args.items_file, encoding="utf-8-sig").read()))

    items = []
    for x in raw_item_tokens:
        v = norm_item(x)
        if v and v not in items:
            items.append(v)
    if not items:
        print("[错误] --items / --items-file 未解析出有效商品 ID（请粘贴含 id=数字 的完整商品链接或纯数字商品 ID）。")
        return 1
    # 安全模式硬门槛：实测纯 Python mtop 第 8 页触发 x5sec 并连带踢掉浏览器登录；
    # 全新浏览器注入 Cookie（非 CDP）因缺少老号设备信任 Cookie 立即触发 RGV587。
    # 因此默认只允许「--mode browser + --attach-cdp」，保护组员账号不被误操作触发风控。
    if not args.allow_unsafe_mode:
        if args.mode != "browser":
            print("[安全拦截] 纯 Python mtop（--mode python）实测第 8 页左右必触发 x5sec 风控并连带淘宝掉线，已默认禁用。", flush=True)
            print("  正常采集请按 README 使用：--mode browser --attach-cdp http://127.0.0.1:9222（连接你自己已登录的 Edge）。", flush=True)
            return 1
        if not args.attach_cdp:
            print("[安全拦截] 淘宝采集默认要求使用 --attach-cdp 连接你已登录的真实浏览器（--mode browser + --attach-cdp）。", flush=True)
            print("  实测原因：在全新浏览器目录里只注入 Cookie 会缺少老号设备信任 Cookie，mtop 评论接口第一次请求即返回 RGV587。", flush=True)
            print("  正确两步（详见 README）：", flush=True)
            print("    1) 用带 --remote-debugging-port=9222 和独立 --user-data-dir 的 Edge 打开并扫码登录淘宝。", flush=True)
            print("    2) 运行：python taobao_crawler.py --mode browser --attach-cdp http://127.0.0.1:9222 --limit 300 --out tb_300.csv", flush=True)
            return 1
    if args.mode == "python" and not args.state:
        print("[错误] --mode python 必须提供 --state。", flush=True)
        return 1

    t0 = time.time()
    crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    resumed_counts = {}
    for r in rows:
        it_r = str(r.get("spu_id") or "")
        resumed_counts[it_r] = resumed_counts.get(it_r, 0) + 1
    per_item_added = {it: 0 for it in items}
    page_map = {it: (resumed_counts.get(it, 0) // 20) + 1 for it in items}

    if rows:
        print(f"[断点续采] 从 {args.out} 恢复 {len(rows)} 条已有评论（review_id 去重），各商品下一页起始 page_map={page_map}", flush=True)

    stopped_reason = "target_reached"
    skipped_core = 0
    meta_map = {it: {} for it in items}
    summary_map = {}
    item_stats = [{"item": it, "added_this_run": 0, "pages_this_run": 0, "total_added": 0} for it in items]
    max_pg = min(int(args.max_pages_per_item), MAX_PAGES_PER_ITEM_SAFE)

    m = None
    try:
        if args.mode == "browser":
            print(f"[启动] 淘宝浏览器内 JSONP 模式，目标 {args.limit} 条（已有 {len(rows)}），商品 {items}，"
                  f"间隔>={sleep}s，配额 {WINDOW_MAX_CALLS}次/{WINDOW_SECONDS:.0f}s", flush=True)
            m = BrowserMtopClient(attach_cdp=args.attach_cdp, state_path=args.state,
                                  sleep=sleep, profile_dir=args.profile_dir)
        else:
            print(f"[启动] 淘宝纯 Python mtop 备选模式（注意 TLS 指纹风险），目标 {args.limit} 条，间隔 {sleep}s", flush=True)
            m = PythonMtopClient(args.state, sleep=sleep, proxy=args.proxy)

        # 商品元数据按需懒加载：只为真正要采评论的商品读取内嵌 JSON（或 --meta-html-dir 本地缓存），
        # 绝不调用商详 mtop API，也不会因 --items-file 有几千个商品就一次性打开几千个页面。
        meta_map = {}
        meta_invalid = set()
        active_items = list(items)
        page_map_eff = {it: max(1, page_map[it]) for it in items}

        stagnant = 0
        while len(rows) < args.limit and active_items and stagnant < 3:
            before = len(rows)
            for it in list(active_items):
                if len(rows) >= args.limit:
                    break
                pg = page_map_eff[it]
                if pg > max_pg:
                    continue
                if it not in meta_map and it not in meta_invalid:
                    try:
                        if args.mode == "browser":
                            meta_map[it] = m.fetch_meta(it, local_html_dir=args.meta_html_dir)
                        elif args.meta_html_dir and os.path.exists(os.path.join(args.meta_html_dir, f"tb_meta_{it}.html")):
                            meta_map[it] = parse_from_meta_html(
                                open(os.path.join(args.meta_html_dir, f"tb_meta_{it}.html"), encoding="utf-8").read(), it)
                        else:
                            meta_map[it] = {}
                    except RiskBlocked:
                        raise
                    except Exception as e:
                        print(f"  [商详暂缺] item={it} 商品页读取异常（{type(e).__name__} {str(e)[:60]}），下轮重试", flush=True)
                        continue
                    mm = meta_map[it] or {}
                    meta_ok = (mm.get("title") not in (None, NA, "") and mm.get("price") not in (None, NA, "")
                               and bool(mm.get("spu_images")))
                    print(f"  [商详] item={it} title={str(mm.get('title'))[:24]} price={mm.get('price')} "
                          f"shop={mm.get('shop_name')} star={mm.get('shop_star')} ship={mm.get('ship_from')} "
                          f"imgs={len(mm.get('spu_images') or [])} 三核心可用={meta_ok}", flush=True)
                    if not meta_ok:
                        print(f"  [跳过商品] item={it} 商品页三核心缺失（可能已下架/页面异常），不浪费评论接口配额", flush=True)
                        meta_invalid.add(it)
                        page_map_eff[it] = max_pg + 1
                        page_map[it] = max_pg + 1
                        for st_i in item_stats:
                            if st_i["item"] == it:
                                st_i["skipped_invalid_meta"] = True
                        continue
                try:
                    j = m.review_page(it, pg)
                except RiskBlocked:
                    raise  # 风控立即停止整个任务，绝不吞掉
                except Exception as e:
                    # 非风控的网络/导航瞬时异常：跳过本轮该商品页，下轮再试（受 stagnant<3 上限保护，绝不死循环）
                    print(f"  [网络/导航瞬时异常] item={it} p{pg}: {type(e).__name__} {str(e)[:100]}，下轮重试该页", flush=True)
                    continue
                ret = "::".join(j.get("ret") or [])
                if "SUCCESS" not in ret:
                    if any(k in ret for k in ("NOT_LOGIN", "SESSION", "AUTH")):
                        raise RiskBlocked(f"登录态失效 [{ret}]，请在浏览器重新登录后用 --resume 续跑。")
                    print(f"  [评论] item={it} p{pg} 业务非成功 [{ret[:80]}]，停止该商品后续页", flush=True)
                    page_map_eff[it] = max_pg + 1
                    continue

                d = j.get("data") or {}
                ex = d.get("extraInfo") or {}
                summary_map[it] = {
                    "total": d.get("total"), "totalPage": d.get("totalPage"),
                    "feedAllCount": d.get("feedAllCount"),
                    "itemCateId": ex.get("itemCateId"),
                    "ai_photo_tag_global": ex.get("aiPhotoTagText"),
                    "rate_ai_photo_feedback": ex.get("rateAiPhotoFeedback"),
                    "is_ai_flood_category": ex.get("isAiFloodCategory"),
                    "dislike_reasons": ex.get("dislikeReasons"),
                }
                rates = d.get("rateList") or []
                page_map_eff[it] = pg + 1
                page_map[it] = pg + 1
                for st_i in item_stats:
                    if st_i["item"] == it:
                        st_i["pages_this_run"] += 1
                if not rates:
                    print(f"  [评论] item={it} p{pg} 空页，停止该商品翻页", flush=True)
                    page_map_eff[it] = max_pg + 1
                    continue

                added_it = 0
                for rt in rates:
                    rid = str(rt.get("id") or "")
                    if not rid or rid in seen:
                        continue
                    seen.add(rid)
                    r = to_row(rt, it, meta_map.get(it) or {}, summary_map[it], crawl_time)
                    if not core_ok(r):
                        skipped_core += 1
                        continue
                    rows.append(r)
                    added_it += 1
                    per_item_added[it] += 1
                    for st_i in item_stats:
                        if st_i["item"] == it:
                            st_i["added_this_run"] += 1
                            st_i["total_added"] = per_item_added[it]
                    if len(rows) >= args.limit:
                        break
                print(f"  [评论] item={it} p{pg}: 接口 {len(rates)} 条，新增有效 {added_it}，累计 {len(rows)}/{args.limit}", flush=True)
                tp = d.get("totalPage")
                if tp and pg >= int(tp):
                    page_map_eff[it] = max_pg + 1
                finalize_sku_counts(rows)
                save_csv(args.out, rows)  # 每页原子保存

            active_items = [it for it in active_items if page_map_eff[it] <= max_pg]
            stagnant = stagnant + 1 if len(rows) == before else 0
    except RiskBlocked as e:
        stopped_reason = f"risk_control_stopped: {e}"
        print(f"[风控停止] {e}\n已原子保存 {len(rows)} 条到 {args.out}。请在浏览器窗口手动完成滑块/登录后，重新执行原命令并加 --resume 续跑。", flush=True)
    except Exception as e:
        import traceback
        traceback.print_exc()
        stopped_reason = f"error: {type(e).__name__}: {e}"
    finally:
        finalize_sku_counts(rows)
        save_csv(args.out, rows)
        elapsed = time.time() - t0
        if m is not None:
            stats = build_stats(rows, m, args.limit, elapsed, stopped_reason, skipped_core, item_stats, meta_map,
                                extra={"mode": args.mode, "page_map_next": page_map})
        else:
            stats = {"platform": "taobao", "collected_rows": len(rows), "stopped_reason": stopped_reason}
        stats_path = os.path.splitext(args.out)[0] + "_stats.json"
        with open(stats_path, "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False, indent=2)
        if m is not None and isinstance(m, BrowserMtopClient):
            m.close(close_pages=False)  # CDP 模式保留所有标签页给用户检查/验证，仅断开连接
        print(f"[结束] 写入 {len(rows)} 条 -> {args.out}；原因={stopped_reason}；"
              f"核心三字段达标率={stats.get('core_check', {}).get('all_three_core_ok_pct', 0)}%", flush=True)

    if stopped_reason.startswith("risk_control"):
        return 2
    return 0 if len(rows) >= args.limit else 3


if __name__ == "__main__":
    sys.exit(main())
