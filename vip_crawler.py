# -*- coding: utf-8 -*-
"""
唯品会真实评论与商品信息采集器（38 列统一字段版，productId -> spuId 两段式正确链路）
==================================================================================
【本副本类别口径】默认 --category-profile winter_coat（冬装外套：羽绒服、棉服、派克服、冲锋衣、
毛呢/羊绒大衣、皮草皮衣、加厚/加绒冬装外套），严格过滤非冬装外套商品；38 列 FIELDS 字段与其余字段口径未改。
修复的关键根因（对照开源 Rockobass/vip-spider 与本机实测得出）：
- 唯品会搜索接口返回的 pid 是【productId / goodsId】（69 开头 19 位），【不是】评论接口的 spuId！
  旧版直接把搜索 pid 当 spuId 传给 queryBySpuId_for_pc，导致返回其它 SPU 的评论（甚至重复页），
  并因大量“假 spuId”异常查询触发 TFS 风控（code 11000）。
- 正确两段式链路（关键词模式，适合中国大陆住宅/干净 IP）：
  1) 搜索接口 search/product/rank 拿 productIds（批量候选）；
  2) 商品模块接口 module/list/v2 传【productIds】（逗号分隔，一次最多约 50 个）批量换取真【spuId】与 brandId/brandSn；
  3) 评论接口 queryBySpuId_for_pc 只传真【spuId】，且逐行强校验返回的 reputationProduct.spuIdStr == 请求的 spuId，
     不一致的行一律丢弃（绝不跨商品串数据）。
- 双模式兼容 TFS 敏感 IP：
  * --keywords 模式：自动走上述 1→2→3 两段式链路（部分机房/教育网共享 IP 上 shopping 搜索与 module/list 接口会被 TFS 弹滑块，
    遇到 code=11000 立即按纪律停止，不绕过验证码）；
  * --spu-ids 模式：直接传入已知的真实 spuId（逗号分隔），完全跳过 shopping 搜索/module 接口，只请求 reputation 评论接口。
    实测在搜索接口被 TFS 拦截的教育网共享 IP 上，本模式用浏览器登录 cookie + 商品详情页 Referer 稳定返回 code=1。

三核心字段与判假增强字段：
- 商品标题(goodsName)、商品价格(vipShopPrice)、商品图(squareImage/goodsImage，官方商品图床 upload/merchandise，非买家秀/头像)
  全部来自评论接口原生 reputationProduct，内部严格一致；缺任一核心的行不写入 CSV。
- 图像判假黄金字段：imageList[].factorInfo（duplicateImg 盗图/重复图、isDetailPic 盗详情页图、isModelPic 模特图非实拍、
  isRealshot 是否实拍、isRelevance 图文是否相关、qualityValue 质量分）+ rep.imgRelevance + extensionFlags.realShotImg，
  并汇总进 image_flags.summary。
- 水军/刷单判假线索：extensionFlags.repeatCus（回头客标记）、memberLvl/degreeNew/stature（会员等级与成长值）、
  userIdentity（稳定用户标识，加盐 MD5 脱敏写入 user_id，绝不落盘明文）、nlpClass/nlpScore、isEssence、isCommentConvert、
  reviewer_location（评论者属地 address）、postTime 精确到毫秒。

网络与风控纪律（写死不可调低）：
- session.trust_env = False 强制国内本机直连（不受 HTTP_PROXY/HTTPS_PROXY 沙箱代理与海外 Clash 影响）；
  仅加载 .vip.com 域 cookie；必须含登录标识（PASSPORT_ACCESS_TOKEN 或有效会员会话）。
- 安全间隔下限 3.0 秒（--sleep 只能调高不能调低）；单线程、跨 SPU 轮询翻页；每页原子保存断点 CSV。
- 一旦命中 TFS（Forbidden by TFS / Captcha by TFS / code 11000）或 HTTP 403/429：立即抛 RiskBlocked 停止（退出码 2），
  已采数据保留，绝不自动重试、绝不绕过验证码；需人工在浏览器完成验证或更换干净国内网络/冷却后再跑。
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
from datetime import datetime
from urllib.parse import urlencode

import requests

SEARCH_URL = "https://mapi.vip.com/vips-mobile/rest/shopping/pc/search/product/rank"
MODULE_LIST_URL = "https://mapi.vip.com/vips-mobile/rest/shopping/pc/product/module/list/v2"
COMMENT_URL = "https://mapi.vip.com/vips-mobile/rest/content/reputation/queryBySpuId_for_pc"
API_KEY = "70f71280d5d547b2a7bb370a529aeea1"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")
SAFE_MIN_SLEEP = 3.0            # 安全间隔下限秒数（只能调高不能调低）
MAX_PAGES_HARD_CAP = 200
NA = "NA"
SALT = "ec_fake_info_2026"

FIELDS = [
    # A 元信息与商品标识 (7)
    "platform", "record_id", "crawl_time", "product_url", "spu_id", "sku_id", "category",
    # B 商品标题/价格/属性/描述/图片 (10) —— 核心三字段：product_title / price / 商品图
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

RATING = {
    "VERY_SATISFIED": "5", "SATISFIED": "4", "NORMAL": "3", "SATISFACTORY": "3",
    "OK": "3", "UNSATISFIED": "2", "UN_SATISFIED": "2", "DISSATISFIED": "2",
    "VERY_UNSATISFIED": "1", "VERY_DISSATISFIED": "1", "ANGRY": "1",
}


class RiskBlocked(RuntimeError):
    """命中平台 TFS 风控或访问限制，按纪律立即停止，绝不重试或绕过。"""


def is_na(v):
    return v in (NA, None, "", "[]", "{}")


def norm_price(v):
    """提取首个正数价格，避免区间价拼接成非法小数。"""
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
        u = "https:" + u
    elif u.startswith("http://"):
        u = "https://" + u[len("http://"):]
    return u if u.startswith("https://") else NA


def pseudo_id(raw):
    if raw in (None, "", NA, "0"):
        return NA
    return hashlib.md5((str(raw) + SALT).encode("utf-8")).hexdigest()[:16]


def as_json(obj):
    return json.dumps(obj, ensure_ascii=False)


def parse_json_or_jsonp(text):
    t = (text or "").strip()
    m = re.search(r"^[A-Za-z0-9_$]+\s*\((.*)\)\s*;?\s*$", t, re.S)
    body = m.group(1) if m else t
    return json.loads(body)


class VipClient:
    def __init__(self, state_path, sleep=SAFE_MIN_SLEEP, proxy="", ua=""):
        self.sleep = max(float(sleep), SAFE_MIN_SLEEP)
        self.s = requests.Session()
        self.s.trust_env = False  # 关键：强制国内本机直连，彻底忽略沙箱环境变量代理
        if proxy:
            self.s.proxies = {"http": proxy, "https": proxy}
        self.s.headers.update({"User-Agent": ua or UA, "Accept": "*/*"})
        self.cookies = {}
        self.has_token = False
        self.mars_cid = ""
        self.requests_made = 0
        self.last_ts = 0.0
        if state_path and os.path.exists(state_path):
            self._load_state(state_path)

    def _load_state(self, path):
        st = json.load(open(path, encoding="utf-8"))
        raw_ck = st.get("cookies", st if isinstance(st, list) else [])
        for c in raw_ck:
            dom = c.get("domain", "")
            if "vip.com" in dom:
                self.s.cookies.set(c["name"], c["value"], domain=dom, path=c.get("path", "/"))
                self.cookies[c["name"]] = c["value"]
        self.has_token = "PASSPORT_ACCESS_TOKEN" in self.cookies
        try:
            self.mars_cid = self.s.cookies.get("mars_cid", domain=".vip.com") or self.cookies.get("mars_cid", "")
        except Exception:
            self.mars_cid = self.cookies.get("mars_cid", "")

    def _pace(self):
        dt = time.time() - self.last_ts
        if dt < self.sleep:
            time.sleep(self.sleep - dt)
        self.last_ts = time.time()

    def get_api(self, url, params, referer="https://detail.vip.com/", is_shopping=False):
        """带安全间隔的 mapi GET。TFS 命中立即 RiskBlocked（绝不重试）。"""
        self._pace()
        self.requests_made += 1
        r = self.s.get(url, params=params, headers={"Referer": referer}, timeout=25)
        t = r.text
        if r.status_code in (403, 429):
            raise RiskBlocked(f"HTTP {r.status_code}，触发访问限制，已停止。")
        if ("Forbidden by TFS" in t or "Captcha by TFS" in t
                or '"code":11000' in t.replace(" ", "") or '"code": 11000' in t):
            raise RiskBlocked("TFS 风控要求人机验证 (Captcha by TFS / code 11000)，已按纪律停止，不绕过验证码。")
        try:
            j = parse_json_or_jsonp(t)
        except Exception as e:
            raise RiskBlocked(f"接口返回非 JSON（HTTP {r.status_code}, {len(t)}B），疑似拦截页，已停止：{e}")
        code = j.get("code")
        if code is not None and str(code) not in ("1", "200"):
            msg = str(j.get("msg") or j.get("message") or "")
            # 11001 为签名/权限校验失败（非滑块），也停止当前调用并说明原因，绝不伪造签名硬刚
            raise RuntimeError(f"接口业务非成功 code={code} msg={msg} url={url.split('/')[-1]}")
        return j

    # ---- 发现链路 A：搜索 productId -> module/list/v2 换真 spuId ----
    def search_product_ids(self, keyword, page_offset=0, batch=60):
        p = {
            "app_name": "shop_pc", "app_version": "4.0", "api_key": API_KEY,
            "keyword": keyword, "pageOffset": str(page_offset), "batchSize": str(batch),
            "sort": "0", "warehouse": "VIP_BJ", "fdc_area_id": "101101101", "province_id": "101101",
            "user_id": "", "mars_cid": self.mars_cid, "wap_consumer": "a",
            "standby_id": "search", "ff": "235|12|1|1",
        }
        j = self.get_api(SEARCH_URL, p, referer="https://category.vip.com/", is_shopping=True)
        sd = j.get("data") or {}
        prods = (sd.get("products") or []) if isinstance(sd, dict) else []
        out = []
        for x in prods:
            if not isinstance(x, dict):
                continue
            pid = x.get("pid") or x.get("productId")
            if pid and str(pid) not in out:
                out.append(str(pid))
        return out

    def map_product_ids_to_spu(self, product_ids):
        """开源标准转换：productIds 批量换真 spuId + brandId/brandSn，返回去重后的 SPU 字典列表。"""
        spus = []
        seen_spu = set()
        ids = [str(x) for x in product_ids if x]
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            ext_params = ('{"stdSizeVids":"","preheatTipsVer":"3","couponVer":"v2",'
                          '"exclusivePrice":"1","iconSpec":"2x","ic2label":1}')
            p = {
                "app_name": "shop_pc", "app_version": "4.0", "api_key": API_KEY,
                "warehouse": "VIP_SH", "fdc_area_id": "103103101", "client": "pc",
                "mobile_platform": "1", "province_id": "103103", "user_id": "",
                "mars_cid": self.mars_cid, "wap_consumer": "a",
                "productIds": ",".join(chunk), "scene": "search", "standby_id": "nature",
                "extParams": ext_params, "context": "", "_": str(int(time.time() * 1000)),
            }
            j = self.get_api(MODULE_LIST_URL, p, referer="https://category.vip.com/", is_shopping=True)
            prods = (j.get("data") or {}).get("products") or []
            for pr in prods:
                if not isinstance(pr, dict):
                    continue
                spu = pr.get("spuId") or pr.get("spuIdStr")
                if spu is None:
                    continue
                spu = str(spu)
                if not spu.isdigit() or spu in seen_spu:
                    continue
                seen_spu.add(spu)
                spus.append({
                    "spu_id": spu,
                    "product_id": str(pr.get("productId") or pr.get("goodsId") or ""),
                    "brand_sn": str(pr.get("brandSn") or pr.get("brandId") or ""),
                    "brand_id": str(pr.get("brandId") or pr.get("brandSn") or ""),
                    "title": pr.get("title") or pr.get("productName") or pr.get("name") or NA,
                })
        return spus

    # ---- 评论接口：仅传真 spuId，返回原始评论列表 ----
    def get_comments(self, spu_id, page=1, page_size=20, referer="https://detail.vip.com/"):
        p = {
            "api_key": API_KEY, "spuId": str(spu_id), "page": int(page), "pageSize": int(page_size),
        }
        j = self.get_api(COMMENT_URL, p, referer=referer, is_shopping=False)
        data = j.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for k in ("list", "reputations", "data", "items"):
                if isinstance(data.get(k), list):
                    return data[k]
        return []


def to_row(item, requested_spu_id, crawl_time, referer_spu_map=None):
    """将单条评论映射到统一 38 列；强校验 spuIdStr 与请求的 spuId 一致（不一致返回 None）。"""
    p = item.get("reputationProduct") or {}
    rep = item.get("reputation") or {}
    u = item.get("reputationUser") or {}
    if not isinstance(p, dict) or not isinstance(rep, dict) or not isinstance(u, dict):
        return None

    actual_spu = str(p.get("spuIdStr") or p.get("spuId") or "")
    if not actual_spu or actual_spu != str(requested_spu_id):
        return None  # 跨商品串数据防护：绝不接受服务端回退/聚合的其它 SPU 评论

    title = p.get("goodsName") or p.get("titleNoBrand") or NA
    price = norm_price(p.get("vipShopPrice"))
    orig_price = norm_price(p.get("marketPrice"))

    # 商品图：仅取 reputationProduct 官方商品图（squareImage / goodsImage），绝不混入买家秀
    sku_img = norm_img(p.get("squareImage")) if p.get("squareImage") else NA
    spu_img = norm_img(p.get("goodsImage")) if p.get("goodsImage") else NA
    if sku_img == NA and spu_img != NA:
        sku_img = spu_img
    if spu_img == NA and sku_img != NA:
        spu_img = sku_img
    sku_imgs = [sku_img] if sku_img != NA else []
    spu_imgs = list(dict.fromkeys([x for x in (spu_img, sku_img) if x != NA]))

    color = str(p.get("colorInfo") or "").strip()
    size = str(p.get("size") or "").strip()
    sku_parts = []
    if color:
        sku_parts.append(f"颜色：{color}")
    if size:
        sku_parts.append(f"尺码：{size}")
    sku_desc = "；".join(sku_parts) if sku_parts else (p.get("titleNoBrand") or title)

    brand_name = p.get("brandName") or NA
    spu_desc_parts = []
    tnb = p.get("titleNoBrand")
    if tnb and tnb != title:
        spu_desc_parts.append(str(tnb))
    if p.get("scheduleName"):
        spu_desc_parts.append(str(p["scheduleName"]))
    spu_desc = " | ".join(spu_desc_parts) if spu_desc_parts else title

    attrs = {k: v for k, v in {
        "品牌": p.get("brandName"), "颜色": color or None, "尺码": size or None,
        "折扣": p.get("discountTips") or None, "cat3Id": p.get("cat3Id"),
        "活动场次": p.get("scheduleName") or None,
    }.items() if v not in (None, "", NA)}

    rid = str(rep.get("reputationId") or "")
    ts = rep.get("postTime")
    review_date, review_time = NA, NA  # review_time 统一口径为 HH:MM:SS（无时分秒则 NA）
    if isinstance(ts, (int, float)) and ts > 10**11:
        dt = datetime.fromtimestamp(ts / 1000.0)
        review_date = dt.strftime("%Y-%m-%d")
        review_time = dt.strftime("%H:%M:%S")
    elif rep.get("timeDesc"):
        m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", str(rep.get("timeDesc")))
        if m:
            review_date = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"

    status = str(rep.get("satisfiedStatus") or "")
    rating = RATING.get(status, NA)

    # 买家秀图与平台原生图像审核标签（判“图与文不符/盗图/非实拍”核心特征）
    img_list = rep.get("imageList") or []
    review_imgs, factor_list = [], []
    dup_flags, detail_flags, model_flags, real_flags, rel_flags = [], [], [], [], []
    for im in img_list:
        if not isinstance(im, dict):
            continue
        uu = norm_img(im.get("url")) if im.get("url") else NA
        if uu != NA and uu not in review_imgs:
            review_imgs.append(uu)
        fi = im.get("factorInfo")
        if isinstance(fi, dict):
            factor_list.append(fi)
            if isinstance(fi.get("duplicateImg"), bool):
                dup_flags.append(fi["duplicateImg"])
            if isinstance(fi.get("isDetailPic"), bool):
                detail_flags.append(fi["isDetailPic"])
            if isinstance(fi.get("isModelPic"), bool):
                model_flags.append(fi["isModelPic"])
            if isinstance(fi.get("isRealshot"), bool):
                real_flags.append(fi["isRealshot"])
            if isinstance(fi.get("isRelevance"), bool):
                rel_flags.append(fi["isRelevance"])

    ext_flags = rep.get("extensionFlags") or {}
    if not isinstance(ext_flags, dict):
        ext_flags = {}
    image_flags = {
        "imgRelevance": rep.get("imgRelevance"),
        "realShotImg": ext_flags.get("realShotImg"),
        "hasVideo": rep.get("hasVideo"),
        "imageCount": rep.get("imageCount", len(review_imgs)),
        "factorInfo": factor_list,
        "summary": {
            "any_duplicate_img": any(dup_flags) if dup_flags else None,
            "any_detail_pic": any(detail_flags) if detail_flags else None,
            "any_model_pic": any(model_flags) if model_flags else None,
            "all_isRealshot": all(real_flags) if real_flags else None,
            "all_isRelevance": all(rel_flags) if rel_flags else None,
        },
    }

    brand_sn = p.get("brandSn")
    goods_id = p.get("goodsId") or p.get("midStr")
    if referer_spu_map is not None and brand_sn and goods_id:
        referer_spu_map[str(requested_spu_id)] = f"https://detail.vip.com/detail-{brand_sn}-{goods_id}.html"

    # 用户匿名标识（加盐哈希，不落明文）
    raw_uid = u.get("userIdentity")
    uid_basis = "userIdentity_hashed"
    if raw_uid in (None, "", 0, "0"):
        raw_uid = u.get("authorUid")
        uid_basis = "authorUid_hashed"
    if raw_uid in (None, "", 0, "0"):
        raw_uid = u.get("authorName")
        uid_basis = "authorName_hashed"
    user_id = pseudo_id(raw_uid)

    # 追评：当前 queryBySpuId_for_pc 主评论列表不返回追评正文；若接口个别字段附带则提取
    appended = NA
    for k in ("appendContent", "appendedContent", "addContent", "additionalContent"):
        if rep.get(k):
            appended = str(rep[k]).strip() or NA
            break

    r = {k: NA for k in FIELDS}
    r.update({
        "platform": "vip",
        "record_id": f"vip_{rid}" if rid else NA,
        "crawl_time": crawl_time,
        "product_url": f"https://detail.vip.com/detail-{brand_sn}-{goods_id}.html" if (brand_sn and goods_id) else NA,
        "spu_id": str(requested_spu_id),
        "sku_id": str(p.get("skuId")) if p.get("skuId") not in (None, "") else NA,
        "category": str(p.get("cat3Id")) if p.get("cat3Id") is not None else NA,
        "product_title": title,
        "price": price,
        "original_price": orig_price,
        "product_attrs": as_json(attrs) if attrs else NA,
        "sku_desc": sku_desc,
        "spu_desc": spu_desc,
        "sku_image_urls": as_json(sku_imgs) if sku_imgs else NA,
        "spu_image_urls": as_json(spu_imgs) if spu_imgs else NA,
        "sku_review_count": NA,  # 平台接口不公开 SKU 原生评论总数；样本计数另存 extra_json.sample_sku_review_count
        "spu_review_count": NA,  # queryBySpuId_for_pc 返回纯列表不含总数；getCountBySpuId 需额外签名(11001)，不伪造签名
        "shop_id": str(brand_sn) if brand_sn is not None else NA,
        "shop_name": brand_name,  # 唯品会以品牌特卖店运营，brandName 即品牌/店铺主体标识（brandSn 为店铺编号）
        "ship_from": NA,         # 唯品会自营仓配，评论接口不返回商户发货地
        "shop_star": NA,         # 评论接口不返回店铺星级（pointVal/highPointVal 实测为 0 非星级，不冒用）
        "review_id": rid or NA,
        "review_text": (rep.get("content") or "").strip() or NA,
        "review_date": review_date,
        "review_time": review_time,
        "review_like_count": str(rep.get("usefulCount", 0)) if str(rep.get("usefulCount", 0)).isdigit() else "0",
        "review_dislike_count": NA,  # 接口仅返回 isUseful（当前用户是否点有用）而非点踩数
        "review_rating": rating,
        "review_image_urls": as_json(review_imgs) if review_imgs else "[]",
        "appended_text": appended,
        "merchant_reply": (rep.get("reputationReply") or "").strip() or NA,
        "user_id": user_id,
        "user_nick": u.get("authorName") or NA,
        "user_level": str(u.get("memberLvl")) if u.get("memberLvl") not in (None, "") else NA,
        "reviewer_location": rep.get("address") or NA,
        "image_flags": as_json(image_flags),
        "truth_label": NA,  # 爬取阶段绝不伪造真值标签
        "extra_json": as_json({
            "user_id_basis": uid_basis,
            "goods_id": str(goods_id) if goods_id is not None else None,
            "spu_id_str": p.get("spuIdStr"),
            "brand_sn": str(brand_sn) if brand_sn is not None else None,
            "brand_name": p.get("brandName"),
            "cat3_id": p.get("cat3Id"),
            "discount_tips": p.get("discountTips"),
            "schedule_name": p.get("scheduleName"),
            "satisfied_status": status or None,
            "repeat_cus": ext_flags.get("repeatCus"),             # 回头客标记（刷单/水军分析参考）
            "high_quality_tag": ext_flags.get("highQualityTag"),
            "point_val": item.get("pointVal"),
            "degree_new": u.get("degreeNew"),
            "stature": u.get("stature"),
            "talent_level_id": u.get("talentLevelId"),
            "gender": u.get("gender"),
            "is_vip": u.get("vips"),
            "is_anonymous": rep.get("isAnonymous"),
            "is_essence": rep.get("isEssence"),
            "is_comment_convert": rep.get("isCommentConvert"),
            "nlp_class": rep.get("nlpClass"),
            "nlp_score": rep.get("nlpScore"),
            "impresses": rep.get("impresses"),
            "rep_type": rep.get("repType"),
        }),
    })
    return r


def core_ok(r):
    return (not is_na(r["product_title"])
            and not is_na(r["price"])
            and (not is_na(r["sku_image_urls"]) or not is_na(r["spu_image_urls"])))


def build_stats(rows, client, limit, elapsed, stopped_reason, skipped_core, extra):
    n = len(rows)
    fill = {}
    for c in FIELDS:
        cnt = sum(1 for r in rows if not is_na(r[c]))
        fill[c] = {"count": cnt, "pct": round(cnt * 100.0 / n, 2) if n else 0.0}
    core_all = sum(1 for r in rows if core_ok(r))
    return {
        "platform": "vip",
        "login_required": True,
        "login_note": "需 --state 提供含 .vip.com 登录会话（PASSPORT_ACCESS_TOKEN）的 storage_state JSON。",
        "network_mode": "trust_env=False（国内本机直连，严禁海外代理；只加载 .vip.com cookie）",
        "channel": "productId -> module/list/v2 真 spuId（关键词模式）或 --spu-ids 直连 -> queryBySpuId_for_pc（逐行校验 spuIdStr 一致）",
        "requested_limit": limit,
        "collected_rows": n,
        "unique_review_id": len({r["review_id"] for r in rows if r["review_id"] != NA}),
        "unique_record_id": len({r["record_id"] for r in rows}),
        "unique_spu_id": len({r["spu_id"] for r in rows if not is_na(r["spu_id"])}),
        "unique_shop_id_nonNA": len({r["shop_id"] for r in rows if not is_na(r["shop_id"])}),
        "requests_made": client.requests_made,
        "sleep_seconds_actual": client.sleep,
        "elapsed_seconds": round(elapsed, 2),
        "stopped_reason": stopped_reason,
        "skipped_rows_missing_core": skipped_core,
        "core_check": {
            "product_title_filled": sum(1 for r in rows if not is_na(r["product_title"])),
            "price_filled": sum(1 for r in rows if not is_na(r["price"])),
            "sku_image_urls_filled": sum(1 for r in rows if not is_na(r["sku_image_urls"])),
            "spu_image_urls_filled": sum(1 for r in rows if not is_na(r["spu_image_urls"])),
            "all_three_core_ok_rows": core_all,
            "all_three_core_ok_pct": round(core_all * 100.0 / n, 2) if n else 0.0,
        },
        "field_fill": fill,
        **(extra or {}),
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
    """输出文件防误覆盖与断点恢复（与当当/淘宝完全一致的规则，退出码 4 表示拒绝覆盖）。"""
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



def run_product_unit(args):
    """商品粒度模式（--unit product）：主表每行一个唯一 spu_id，行数 == 唯一 spu_id 数。
    - 支持 --category-profile 锁定单一类别（默认 winter_coat=冬装外套：羽绒服/棉服/派克服/冲锋衣/大衣/皮草/加厚外套；
      另可选 羽绒服/数码/家居/美妆个护）：关键词库只取该画像词库（跨子类轮转），
      先用 productId->spuId 映射接口标题粗筛，再用正式商品标题精筛（apply_profile_category），非本类绝不凑数；
    - 三核心（标题/价格/官方商品图）100% 来自 reputationProduct；每商品取第 1 页第 1 条未重复的真实评论；
    - 全程复用 client 内置 _pace() 限速与 TFS 风控停机（退出码 2 原子落盘，--resume 可续跑）。
    """
    from category_utils import DEFAULT_PRODUCT_KEYWORDS, CATEGORY_PROFILES, match_category_profile, apply_profile_category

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
    client = VipClient(args.state, sleep=sleep, proxy=args.proxy)
    if not client.has_token:
        print("[错误] --state 中缺少唯品会 PASSPORT_ACCESS_TOKEN（请先用 python export_login_state.py --platform vip 登录导出）。", flush=True)
        return 1

    t0 = time.time()
    kw_list = [k.strip() for k in (args.keywords or "").split(",") if k.strip()]
    for k in (profile["keywords"] if profile else DEFAULT_PRODUCT_KEYWORDS):
        if k not in kw_list:
            kw_list.append(k)
    init_cap = min(max_pages_kw, max(6, int(args.search_pages_per_kw or 2) if int(args.search_pages_per_kw or 2) >= 6 else 6))
    cat_disp = category_name or (profile["category_name"] if profile else "")

    print(f"[商品模式启动] 模式={'单一类别【' + cat_disp + '】' if profile else '全品类'}；"
          f"目标唯一商品 {target} 个（已有 {len(rows)}）；关键词 {len(kw_list)} 个，初始页窗口每词 {init_cap} 页（单页60个productId，上限 {max_pages_kw} 页），"
          f"接口基础间隔 >= {sleep}s", flush=True)

    def _safe_map(chunk):
        try:
            return client.map_product_ids_to_spu(chunk) or []
        except RiskBlocked:
            raise
        except Exception as e:
            print(f"  [映射业务异常] {str(e)[:80]}，跳过该批", flush=True)
            return []

    def _map_to_yield(m, pid_kw, kw_fb, yielded):
        s = str(m.get("spu_id") or "")
        if not s or s in yielded:
            return None
        mtitle = m.get("title") or ""
        if profile_key and mtitle and mtitle != NA and not match_category_profile(mtitle, "", profile_key):
            yielded.add(s)
            return None
        yielded.add(s)
        bsn, gid = m.get("brand_sn"), m.get("product_id")
        ref = f"https://detail.vip.com/detail-{bsn}-{gid}.html" if (bsn and gid) else "https://detail.vip.com/"
        return s, pid_kw.get(str(m.get("product_id") or ""), kw_fb), ref

    def candidate_stream():
        spu_in = [x.strip() for x in re.split(r"[,\s]+", args.spu_ids or "") if x.strip().isdigit()]
        if args.spu_ids_file and os.path.exists(args.spu_ids_file):
            for x in re.split(r"[,\s]+", open(args.spu_ids_file, encoding="utf-8-sig").read()):
                if x.strip().isdigit() and x.strip() not in spu_in:
                    spu_in.append(x.strip())
        yielded = set()
        for s in spu_in:
            yielded.add(s)
            yield s, None, "https://detail.vip.com/"

        # 页窗口逐级扩大（如 6 -> 12 -> 18 -> 24），每一级内按页轮次跨关键词轮转，保证子类均衡
        caps, c = [], init_cap
        while True:
            caps.append(c)
            if c >= max_pages_kw:
                break
            c = min(max_pages_kw, c + max(6, init_cap))
        exhausted = set()
        prev_top = 0
        for top in caps:
            for p_idx in range(prev_top, top):
                batch_pids, pid_kw = [], {}
                for kw in kw_list:
                    if kw in exhausted:
                        continue
                    try:
                        pids = client.search_product_ids(kw, page_offset=p_idx * 60, batch=60)
                    except RiskBlocked:
                        raise
                    except Exception as e:
                        print(f"  [搜索业务提示] {kw} off={p_idx*60}: {str(e)[:80]}，跳过该页", flush=True)
                        continue
                    if not pids:
                        exhausted.add(kw)
                        continue
                    for pid in pids:
                        ps = str(pid)
                        if ps not in pid_kw:
                            pid_kw[ps] = kw
                            batch_pids.append(ps)
                    while len(batch_pids) >= 100:
                        chunk, batch_pids = batch_pids[:100], batch_pids[100:]
                        for m in _safe_map(chunk):
                            it_y = _map_to_yield(m, pid_kw, kw, yielded)
                            if it_y is not None:
                                yield it_y
                if batch_pids:
                    kw_fb = batch_pids[0] and pid_kw.get(batch_pids[0], "")
                    for m in _safe_map(batch_pids):
                        it_y = _map_to_yield(m, pid_kw, kw_fb, yielded)
                        if it_y is not None:
                            yield it_y
            prev_top = top
            print(f"  [候选扩池] 跨子类轮转已覆盖至每词前 {top} 页，已耗尽关键词 {len(exhausted)}/{len(kw_list)}", flush=True)
            if len(exhausted) >= len(kw_list):
                return
        return

    stopped_reason = "candidate_pool_exhausted_or_window_cap"
    skipped_candidates, skipped_mismatch, skipped_cat = 0, 0, 0
    referer_map = {}
    try:
        for s, kw, ref in candidate_stream():
            if len(rows) >= target:
                break
            if s in seen_spu:
                skipped_candidates += 1
                continue
            seen_spu.add(s)  # 同一轮运行内同一候选只查一次

            try:
                items = client.get_comments(s, page=1, page_size=20, referer=ref or "https://detail.vip.com/")
            except RiskBlocked:
                raise
            except Exception as e:
                skipped_candidates += 1
                print(f"  [商品接口异常跳过] spu={s}: {type(e).__name__} {str(e)[:60]}", flush=True)
                continue

            chosen = None
            for it in items or []:
                r = to_row(it, s, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), referer_spu_map=referer_map)
                if r is None:
                    skipped_mismatch += 1
                    continue
                rid = r.get("review_id")
                if rid in (None, "", NA) or rid in used_rids:
                    continue
                if not core_ok(r):
                    continue
                chosen = r
                break

            if chosen is None:
                skipped_candidates += 1
                continue

            chosen["record_id"] = f"vip_prod_{s}"
            chosen["truth_label"] = NA
            if chosen.get("review_time") in (None, ""):
                chosen["review_time"] = NA
            full_path = ""
            if not apply_profile_category(chosen, profile_key=profile_key, category_name=category_name, kw=kw or "", full_path=full_path):
                skipped_cat += 1
                continue
            try:
                ex = json.loads(chosen["extra_json"])
            except Exception:
                ex = {}
            ex["unit_mode"] = "product"
            ex["representative_review_for_spu"] = True
            chosen["extra_json"] = as_json(ex)

            rows.append(chosen)
            used_rids.add(chosen["review_id"])
            if len(rows) % 5 == 0 or len(rows) >= target:
                save_csv(args.out, rows)
                el = time.time() - t0
                spd = len(rows) * 3600.0 / el if el > 0 else 0
                print(f"  [商品模式进度] 唯一商品 {len(rows)}/{target} | 本类过滤剔除 {skipped_cat} | 其他跳过 {skipped_candidates}，"
                      f"已运行 {el/3600:.2f}h，约 {spd:.0f} 商品/h", flush=True)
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
    stats = {
        "platform": "vip", "unit": "product",
        "category_profile": profile_key or NA, "category_name": (cat_disp or NA),
        "target_unique_products": target, "collected_unique_products": len(rows),
        "core_check": {"all_three_core_ok_pct": round(sum(1 for r in rows if core_ok(r)) * 100.0 / len(rows), 2) if rows else 0.0},
        "skipped_candidates": skipped_candidates, "skipped_rows_spu_mismatch": skipped_mismatch,
        "skipped_off_category": skipped_cat,
        "elapsed_seconds": round(time.time() - t0, 1), "stopped_reason": stopped_reason,
    }
    with open(os.path.splitext(args.out)[0] + "_stats.json", "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)
    print(f"[商品模式结束] 唯一商品 {len(rows)}/{target} -> {args.out}；三核心达标率={stats['core_check']['all_three_core_ok_pct']}%；原因={stopped_reason}", flush=True)
    print(f"交付前请运行：python verify_output.py --csv {args.out} --unit product --platform vip --min-products {min(len(rows), target)}", flush=True)
    if stopped_reason.startswith("risk_control"):
        return 2
    return 0 if len(rows) >= target else 3


def main():
    ap = argparse.ArgumentParser(description="唯品会评论采集器（productId->spuId 正确链路，38列，强制三核心与 spuId 一致）")
    ap.add_argument("--state", required=True, help="Playwright storage_state JSON（含 .vip.com 登录 cookie）")
    ap.add_argument("--spu-ids", default="", help="可选：直接指定真实 spuId（逗号分隔），跳过 shopping 搜索与 module/list 接口（TFS 敏感 IP 推荐）")
    ap.add_argument("--spu-ids-file", default="", help="可选：从文本文件读取逗号/换行分隔的真实 spuId")
    ap.add_argument("--keywords", default="", help="搜索关键词（逗号分隔）。不传时：商品模式用 --category-profile 画像词库或全品类词库；评论模式用默认词）")
    ap.add_argument("--search-pages-per-kw", type=int, default=2, help="关键词模式每个关键词搜索页数（pageOffset 递增）")
    ap.add_argument("--limit", type=int, default=300, help="目标评论条数，默认 300")
    ap.add_argument("--max-pages-per-product", type=int, default=40, help="单 SPU 最大翻页数上限（轮询翻页保证商品多样性）")
    ap.add_argument("--page-size", type=int, default=20, help="每页评论数（实测 20 稳定且翻页无重叠），默认 20")
    ap.add_argument("--sleep", type=float, default=SAFE_MIN_SLEEP, help=f"任意两次接口请求最小间隔秒数（下限 {SAFE_MIN_SLEEP}s，只能调高）")
    ap.add_argument("--proxy", default="", help="可选国内住宅代理 URL；默认空=本机直连（严禁海外代理）")
    ap.add_argument("--out", default="vip_reviews.csv", help="输出 CSV 路径（已存在且非空时须加 --resume 或 --overwrite，否则退出码 4 拒绝覆盖）")
    ap.add_argument("--resume", action="store_true",
                    help="从 --out 已有 CSV 恢复行并自动跳过已采 review_id（为避免唯品会不满 20 条的短页漏采，续跑从第 1 页起重扫并去重）")
    ap.add_argument("--overwrite", action="store_true", help="显式允许覆盖 --out 已有文件（与 --resume 同时给时以 --resume 为准）")
    ap.add_argument("--unit", choices=["review", "product"], default="review", help="review=按评论条数（默认旧模式）；product=按唯一商品计数（每行一个不同 spu_id）")
    ap.add_argument("--target-products", type=int, default=None, help="商品粒度模式下的目标唯一商品数（不给则取 --limit 数值）")
    from category_utils import add_category_unit_args
    add_category_unit_args(ap)
    args = ap.parse_args()
    if getattr(args, "unit", "review") == "product":
        return run_product_unit(args)

    # 在读取登录态与发任何网络请求前先检查输出文件，杜绝误覆盖
    rows = prepare_output_file(args.out, args.resume, args.overwrite)
    seen = {r["review_id"] for r in rows if r.get("review_id") not in (None, "", NA)}
    resumed_rows_count = len(rows)

    sleep = max(float(args.sleep), SAFE_MIN_SLEEP)
    client = VipClient(args.state, sleep=sleep, proxy=args.proxy)
    if not client.has_token:
        print("[错误] --state 中缺少唯品会 PASSPORT_ACCESS_TOKEN（请先用 python export_login_state.py --platform vip 登录导出）。")
        return 1

    t0 = time.time()
    crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    stopped_reason = "target_reached"
    skipped_core = 0
    skipped_mismatch = 0
    if rows:
        print(f"[断点续采] 已从 {args.out} 恢复 {resumed_rows_count} 条（review_id 去重），继续采到目标 {args.limit} 条", flush=True)
    pool = []           # 真实 spu_id 字符串列表
    pool_set = set()
    per_spu = {}
    referer_map = {}    # spu_id -> 商品详情页 URL（拿到 brandSn/goodsId 后自动更新为精确 Referer）

    print(f"[启动] 唯品会采集，目标 {args.limit} 条，安全间隔 {sleep}s，pageSize={args.page_size}，国内直连", flush=True)

    # 1) 构建真实 spuId 候选池
    spu_inputs = [x.strip() for x in re.split(r"[,\s]+", args.spu_ids or "") if x.strip().isdigit()]
    if args.spu_ids_file and os.path.exists(args.spu_ids_file):
        raw = open(args.spu_ids_file, encoding="utf-8").read()
        for x in re.split(r"[,\s]+", raw):
            if x.strip().isdigit() and x.strip() not in spu_inputs:
                spu_inputs.append(x.strip())
    for s in spu_inputs:
        if s not in pool_set:
            pool_set.add(s)
            pool.append(s)

    if pool:
        print(f"[模式] --spu-ids 直连模式：跳过 shopping 搜索/module 接口，直接使用 {len(pool)} 个已知真实 spuId", flush=True)
    elif len(rows) < args.limit:
        keywords = [k.strip() for k in (args.keywords or "连衣裙,外套,卫衣,衬衫,运动鞋,面膜").split(",") if k.strip()]
        print(f"[模式] 关键词两段式链路（productId -> module/list/v2 真 spuId）：关键词 {keywords}", flush=True)
        try:
            product_ids_all = []
            for kw in keywords:
                for off in range(max(1, args.search_pages_per_kw)):
                    try:
                        pids = client.search_product_ids(kw, page_offset=off * 60, batch=60)
                    except RuntimeError as e:
                        # 非 TFS 的单次业务异常跳过该页，继续下一关键词
                        print(f"  [搜索业务提示] {kw} off={off}: {e}", flush=True)
                        break
                    print(f"[搜索] {kw} off={off * 60}: 获得 productId {len(pids)} 个", flush=True)
                    for pid in pids:
                        if pid not in product_ids_all:
                            product_ids_all.append(pid)
            print(f"[映射] 共 {len(product_ids_all)} 个 productId，批量调 module/list/v2 转换真实 spuId ...", flush=True)
            mapped = client.map_product_ids_to_spu(product_ids_all)
            for m in mapped:
                s = m["spu_id"]
                if s not in pool_set:
                    pool_set.add(s)
                    pool.append(s)
                    if m.get("brand_sn") and m.get("product_id"):
                        referer_map[s] = f"https://detail.vip.com/detail-{m['brand_sn']}-{m['product_id']}.html"
            print(f"[映射] 成功换取真实 spuId 去重后 {len(pool)} 个", flush=True)
        except RiskBlocked as e:
            stopped_reason = f"risk_control_stopped: {e}"
            print(f"[风控停止] 搜索/映射阶段：{e}", flush=True)
        except Exception as e:
            stopped_reason = f"error: {type(e).__name__}: {e}"
            print(f"[异常停止] 搜索/映射阶段：{stopped_reason}", flush=True)

    # 2) 跨 SPU 轮询翻页（保证多商品、多品牌覆盖）
    if pool and stopped_reason == "target_reached":
        # 续跑时从第 1 页起重扫并用 seen 跳过已采 review_id（唯品会部分 SPU 单页不足 20 条，按条数推算页码会漏评论）
        page_map = {s: 1 for s in pool}
        active = list(pool)
        max_pg = min(int(args.max_pages_per_product), MAX_PAGES_HARD_CAP)
        page_size = min(max(1, int(args.page_size)), 20)  # 上限 20，防大 pageSize 触发风控
        stagnant = 0
        net_errs = {}
        caught_up = not bool(resumed_rows_count)  # 续跑追赶历史页期间不计入 stagnant，避免误判停滞提前退出
        try:
            while len(rows) < args.limit and active and stagnant < 3:
                before = len(rows)
                for s in list(active):
                    if len(rows) >= args.limit:
                        break
                    pg = page_map[s]
                    if pg > max_pg:
                        continue
                    ref = referer_map.get(s) or "https://detail.vip.com/"
                    try:
                        items = client.get_comments(s, page=pg, page_size=page_size, referer=ref)
                    except RiskBlocked as e:
                        stopped_reason = f"risk_control_stopped: {e}"
                        print(f"[风控停止] 评论接口 spu={s} p{pg}: {e}", flush=True)
                        break
                    except requests.exceptions.RequestException as e:
                        # 家用网络瞬时超时/断连：不永久丢弃该 SPU，保留页码下轮再试（受 stagnant<3 与单 SPU 3 次上限保护）
                        net_errs[s] = net_errs.get(s, 0) + 1
                        print(f"  [网络波动] spu={s} p{pg}: {type(e).__name__}（累计 {net_errs[s]} 次），保留该页下轮再试", flush=True)
                        if net_errs[s] >= 3:
                            page_map[s] = max_pg + 1
                        continue
                    except Exception as e:
                        # 非风控的业务异常（如单 SPU 已下架/业务码非成功）只跳过该 SPU，不影响其余 SPU
                        print(f"  [评论接口业务异常] spu={s} p{pg}: {e}，跳过该 SPU 后续页", flush=True)
                        page_map[s] = max_pg + 1
                        continue

                    page_map[s] = pg + 1
                    if not items:
                        page_map[s] = max_pg + 1
                        print(f"  [评论] spu={s} p{pg}: 空页，停止该 SPU 翻页", flush=True)
                        continue

                    added_here = 0
                    for it in items:
                        r = to_row(it, s, crawl_time, referer_spu_map=referer_map)
                        if r is None:
                            # 区分是 spu 不一致还是缺 ID
                            rp = (it.get("reputationProduct") or {}) if isinstance(it, dict) else {}
                            actual_s = str(rp.get("spuIdStr") or rp.get("spuId") or "")
                            if actual_s and actual_s != s:
                                skipped_mismatch += 1
                            continue
                        rid = r["review_id"]
                        if rid in (NA, "") or rid in seen:
                            continue
                        seen.add(rid)
                        if not core_ok(r):
                            skipped_core += 1
                            continue
                        rows.append(r)
                        added_here += 1
                        per_spu[s] = per_spu.get(s, 0) + 1
                        if len(rows) >= args.limit:
                            break
                    print(f"  [评论] spu={s} p{pg}: 接口 {len(items)} 条，新增有效 {added_here}，累计 {len(rows)}/{args.limit}", flush=True)
                    save_csv(args.out, rows)
                active = [s for s in active if page_map[s] <= max_pg]
                if len(rows) > before:
                    caught_up = True
                stagnant = (stagnant + 1 if len(rows) == before else 0) if caught_up else 0
                if stopped_reason != "target_reached":
                    break
        except Exception as e:
            import traceback
            traceback.print_exc()
            stopped_reason = f"error: {type(e).__name__}: {e}"

    # 样本内 SKU 计数写入 extra_json（明确标注 sample_ 前缀，绝不冒充平台总评论数）
    sku_cnt = {}
    for r in rows:
        sid = r["sku_id"]
        if not is_na(sid):
            sku_cnt[sid] = sku_cnt.get(sid, 0) + 1
    for r in rows:
        ex = json.loads(r["extra_json"])
        ex["sample_sku_review_count"] = sku_cnt.get(r["sku_id"], 0)
        r["extra_json"] = as_json(ex)

    save_csv(args.out, rows)
    elapsed = time.time() - t0
    per_spu_total = {}
    for r in rows:
        per_spu_total[r["spu_id"]] = per_spu_total.get(r["spu_id"], 0) + 1
    extra_info = {
        "per_spu_added": per_spu,
        "resumed_rows_restored": resumed_rows_count,
        "per_spu_total_in_csv": per_spu_total,
        "skipped_rows_spu_mismatch": skipped_mismatch,
        "missing_reasons": {
            "sku_review_count": "平台不公开 SKU 原生评论总数（样本内计数见 extra_json.sample_sku_review_count）",
            "spu_review_count": "queryBySpuId_for_pc 返回纯评论列表不含总数；getCountBySpuId 需额外签名（返回 11001），不伪造签名",
            "ship_from": "唯品会自营仓配，评论接口无商户发货地字段",
            "shop_star": "评论接口不返回店铺星级（pointVal/highPointVal 实测为 0 非星级）",
            "review_dislike_count": "接口只返回 isUseful（当前用户是否已点有用），不返回点踩总数",
            "appended_text": "queryBySpuId_for_pc 主评论列表 repType=0，不内嵌追评正文",
            "review_image_urls": "非每条评论都有买家秀图，无图行如实填 []",
        },
    }
    stats = build_stats(rows, client, args.limit, elapsed, stopped_reason, skipped_core, extra_info)
    stats_path = os.path.splitext(args.out)[0] + "_stats.json"
    with open(stats_path, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)
    print(f"[完成] 写入 {len(rows)} 条 -> {args.out}；统计 -> {stats_path}；原因={stopped_reason}；"
          f"核心三字段达标率={stats['core_check']['all_three_core_ok_pct']}%；spu不一致拦截={skipped_mismatch}", flush=True)
    if stopped_reason.startswith("risk_control"):
        return 2
    return 0 if len(rows) >= args.limit else 3


if __name__ == "__main__":
    sys.exit(main())
