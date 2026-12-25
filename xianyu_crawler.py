# -*- coding: utf-8 -*-
"""
闲鱼真实商品与卖家评价采集器（统一 38 列 FIELDS，单线程安全限速）
====================================================================
【本副本类别口径】默认 --category-profile winter_coat（冬装外套：羽绒服、棉服、派克服、冲锋衣、
毛呢/羊绒大衣、皮草皮衣、加厚/加绒冬装外套），严格过滤非冬装外套商品；38 列 FIELDS 字段与其余字段口径未改。
链路（2026-12-24 实测）：
1) 搜索：POST https://h5api.m.goofish.com/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/
   data={"keyword":..., "pageNumber":N, "rowsPerPage":30, "fromFilter":False, ...}
   -> data.resultList[].data.item.main.exContent / clickParam.args，取 item_id、标题、主图、价格、地区、卖家昵称。
2) 商品详情：POST .../mtop.taobao.idle.pc.detail/1.0/  data={"itemId":"<id>", "needFlash":False}
   -> data.itemDO 给出完整标题 desc（描述）、imageInfos[]（全部商品图）、soldPrice、cpvLabels（品牌型号等属性）、
      itemLabelExtList（中文分类）、wantCnt、browseCnt、collectCnt；data.sellerDO 给出 sellerId、nick、city、店铺等级。
3) 卖家交易评价：POST .../mtop.idle.web.trade.rate.list/1.0/
   data={"ratedUid":"<sellerId>", "pageNumber":N, "rowsPerPage":20}
   -> data.cardList[].cardData 给出 rateId、feedback、praiseCount、gmtCreate、raterUserNick、ipAddress、rate。
   口径说明：闲鱼商品页没有商品维度评论区，评价挂在卖家名下，cardData.itemId 恒为 0；
   脚本把卖家评价作为评论辅助证据附在同卖家的商品行上，并在 extra_json 标明来源。

认证与合规约束：
- 搜索接口强制登录态，通过 --state（Playwright storage_state）或 --cookie 传入已登录 www.goofish.com 的 Cookie；
  仅从环境变量或本地文件读取，代码不内置任何凭证，凭证文件不入库。
- 单线程、强制最小请求间隔 SAFE_MIN_SLEEP=2.0s（只能调高不能调低）、遇风控码立即停止（退出码 2）
  并保存已采部分，不并发、不压测、不绕过验证码/滑块/WAF。
- 三核心字段硬约束：product_title、price、商品主图（spu_image_urls，非买家秀图）缺任一项的行直接丢弃，
  计入 skipped_rows_missing_core；truth_label 恒为 NA。
"""
import argparse
import csv
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

APP_KEY = "34839810"
HOME_URL = "https://www.goofish.com/"
MTOP_BASE = "https://h5api.m.goofish.com/h5/{api}/1.0/"
SEARCH_API = "mtop.taobao.idlemtopsearch.pc.search"
DETAIL_API = "mtop.taobao.idle.pc.detail"
RATE_API = "mtop.idle.web.trade.rate.list"
ANNOUNCE_API = "mtop.gaia.nodejs.gaia.idle.data.gw.v2.index.get"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
SAFE_MIN_SLEEP = 2.0
NA = "NA"
SALT = "ec_fake_info_2026"
RISK_CODES = (
    "RGV587", "FAIL_SYS_USER_VALIDATE", "FAIL_SYS_ILLEGAL_ACCESS",
    "FAIL_SYS_SESSION_EXPIRED", "x5sec", "USER_VALIDATE", "FAIL_BIZ_CAPTCHA",
)
TOKEN_EXPIRED_CODES = ("TOKEN_EXPIRED", "TOKEN_EMPTY")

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

RATE_TO_STAR = {"1": "5", "0": "3", "-1": "1"}


class RiskBlocked(RuntimeError):
    """命中闲鱼风控码或登录态失效，立即停止采集并保留断点。"""


def is_na(v):
    """判断字段值是否为空占位。"""
    return v in (NA, None, "", "[]", "{}")


def norm_price(v):
    """提取正数价格字符串，非正数返回 NA。"""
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
    """把图片地址统一成 https，只接受明确 http(s) 链接。"""
    if not u or not isinstance(u, str):
        return NA
    u = u.strip()
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http://"):
        return "https://" + u[len("http://"):]
    return u if u.startswith("https://") else NA


def as_json(v):
    """把结构化附加字段序列化为紧凑 JSON。"""
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def pseudo_user_id(value):
    """按仓库口径对评价者昵称做加盐哈希，避免明文账号直接入库。"""
    return hashlib.md5((SALT + "|" + str(value or "")).encode("utf-8")).hexdigest()[:16]


def rich_text_plain(node):
    """递归抽取富文本描述里的纯文字节点。"""
    if isinstance(node, dict):
        if node.get("text"):
            return str(node["text"])
        return "".join(rich_text_plain(c) for c in (node.get("children") or []))
    if isinstance(node, list):
        return "".join(rich_text_plain(c) for c in node)
    return ""


class XianyuClient:
    """维护登录 Cookie、mtop 动态签名与单线程安全限速。"""

    def __init__(self, cookie_header, sleep=SAFE_MIN_SLEEP, timeout=20.0):
        self.cookies = {}
        for part in str(cookie_header or "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                self.cookies[k.strip()] = v.strip()
        self.sleep = max(float(sleep), SAFE_MIN_SLEEP)
        self.timeout = float(timeout)
        self.token = ""
        self.last_call = 0.0
        self._in_refresh = False
        self.session = urllib.request.build_opener(urllib.request.HTTPSHandler())
        self._refresh_token()

    def _headers(self):
        """构造 mtop 请求头，Cookie 随 Set-Cookie 动态更新。"""
        h = {
            "User-Agent": UA,
            "Referer": HOME_URL,
            "Origin": "https://www.goofish.com",
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }
        if self.cookies:
            h["Cookie"] = "; ".join("%s=%s" % (k, v) for k, v in self.cookies.items())
        return h

    def _absorb_set_cookie(self, headers):
        """把响应 Set-Cookie 合并进本地 Cookie，保持签名 token 与请求头一致。"""
        for line in headers.get_all("Set-Cookie") or []:
            kv = line.split(";", 1)[0]
            if "=" not in kv:
                continue
            name, value = kv.strip().split("=", 1)
            if "Max-Age=0" in line or "Expires=Thu, 01 Jan 1970" in line:
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = value
        tk = self.cookies.get("_m_h5_tk", "")
        if tk:
            self.token = tk.split("_")[0]

    def _request(self, url, body=None, headers=None):
        """发一次 HTTPS 请求并返回响应文本。"""
        req = urllib.request.Request(
            url, data=body, headers=headers or self._headers(),
            method="POST" if body is not None else "GET",
        )
        try:
            with self.session.open(req, timeout=self.timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
                self._absorb_set_cookie(resp.headers)
                return text, resp.headers
        except urllib.error.HTTPError as exc:
            raise RiskBlocked("HTTP %s: %s" % (exc.code, url)) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("网络异常: %s" % exc) from exc

    def _refresh_token(self):
        """从首页或公告接口下发 _m_h5_tk，供 mtop 动态签名使用。"""
        if self._in_refresh:
            return
        self._in_refresh = True
        try:
            self._request(HOME_URL)
            if not self.token:
                # 首页未下发时调一次公开公告接口触发 token 握手
                self._mtop_once(ANNOUNCE_API, {"piUrl": "https://h5.m.goofish.com/"}, "a21ybx.home.0.0")
            if not self.token:
                raise RiskBlocked("无法获取 _m_h5_tk，请检查登录态")
        finally:
            self._in_refresh = False

    def _pace(self):
        """单线程固定间隔，保护账号与平台接口。"""
        elapsed = time.time() - self.last_call
        gap = max(self.sleep + random.uniform(0.0, 0.4) - elapsed, 0.0)
        if gap > 0:
            time.sleep(gap)
        self.last_call = time.time()

    def _mtop_once(self, api, data, spm_cnt):
        """发一次签名的 mtop 调用并校验风控码。"""
        self._pace()
        data_str = as_json(data)
        t = str(int(time.time() * 1000))
        sign_str = "%s&%s&%s&%s" % (self.token, t, APP_KEY, data_str)
        sign = hashlib.md5(sign_str.encode("utf-8")).hexdigest()
        params = {
            "jsv": "2.7.2", "appKey": APP_KEY, "t": t, "sign": sign,
            "v": "1.0", "type": "originaljson", "accountSite": "xianyu",
            "dataType": "json", "timeout": "20000", "api": api,
            "sessionOption": "AutoLoginOnly", "spm_cnt": spm_cnt,
        }
        url = MTOP_BASE.format(api=api) + "?" + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode({"data": data_str}).encode("utf-8")
        text, _ = self._request(url, body)
        try:
            res = json.loads(text)
        except ValueError as exc:
            raise RiskBlocked("响应不是 JSON，可能被风控页拦截: %s" % text[:120]) from exc
        ret = " ".join(str(x) for x in (res.get("ret") or []))
        if any(code in ret for code in RISK_CODES):
            raise RiskBlocked("%s 命中风控: %s" % (api, ret))
        if any(code in ret for code in TOKEN_EXPIRED_CODES):
            self._refresh_token()
            return self._mtop_once(api, data, spm_cnt)
        return res

    def call(self, api, data, spm_cnt="a21ybx.search.0.0"):
        """调用 mtop 接口，签名过期时按公开握手流程重签一次。"""
        return self._mtop_once(api, data, spm_cnt)


def load_cookie(state_path, cookie_header):
    """从 storage_state 或命令行 Cookie 读取登录态，文件不入库。"""
    if cookie_header:
        return cookie_header
    if state_path:
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
        parts = []
        for c in state.get("cookies") or []:
            dom = str(c.get("domain") or "")
            if "goofish.com" in dom or "taobao.com" in dom:
                parts.append("%s=%s" % (c.get("name"), c.get("value")))
        return "; ".join(parts)
    raise SystemExit("请提供 --state <storage_state.json> 或 --cookie '<完整Cookie>'")


def parse_summary(item):
    """解析搜索结果中的商品摘要（用于拿 itemId 与关键词）。"""
    try:
        main = item["data"]["item"]["main"]
    except (KeyError, TypeError):
        return None
    ex = main.get("exContent") or {}
    args = (main.get("clickParam") or {}).get("args") or {}
    item_id = str(ex.get("itemId") or args.get("item_id") or args.get("id") or "")
    if not item_id.isdigit():
        return None
    return {"item_id": item_id, "title": ex.get("title") or "", "area": ex.get("area") or ""}


def parse_detail(item_id, resp, keyword, crawl_time):
    """把详情响应整理成 38 列基础行，抽不出三核心字段（标题/价格/商品图）时返回 None。
    修复：product_attrs 输出合法 JSON 对象（不再是分号串）；spu_desc 缺独立描述时回退标题保证商品描述非 NA；
    extra_json 显式记录 seller_city（卖家城市）、publish_city（发布地），不再只把卖家城市混进 ship_from 兜底。
    """
    data = resp.get("data") or {}
    it = data.get("itemDO") or {}
    seller = data.get("sellerDO") or {}
    if not it:
        return None

    title = str(it.get("title") or "").strip()
    price = norm_price(it.get("soldPrice"))
    images = [
        norm_img(p.get("url"))
        for p in (it.get("imageInfos") or [])
        if isinstance(p, dict) and p.get("url")
    ]
    images = list(dict.fromkeys(u for u in images if u != NA))
    if not (title and price and images):
        return None

    desc = str(it.get("desc") or "").strip()
    if not desc and isinstance(it.get("richTextDesc"), str) and it["richTextDesc"].strip().startswith("{"):
        try:
            desc = rich_text_plain(json.loads(it["richTextDesc"])).strip()
        except ValueError:
            desc = ""
    if not desc:
        desc = title

    category = NA
    for label in (it.get("itemLabelExtList") or []):
        if isinstance(label, dict) and label.get("propertyText") == "分类" and label.get("text"):
            category = str(label["text"])
            break

    attrs_dict = {}
    for c in (it.get("cpvLabels") or []):
        if isinstance(c, dict) and c.get("propertyName") and c.get("valueName"):
            attrs_dict[str(c["propertyName"])] = str(c["valueName"])
    credit = ((seller.get("idleFishCreditTag") or {}).get("trackParams") or {}).get("sellerLevel")
    publish_city = str(it.get("area") or NA)
    seller_city = str(seller.get("city") or seller.get("publishCity") or NA)
    ship_from = publish_city if publish_city != NA else seller_city
    gmt = it.get("gmtCreate")
    publish = (datetime.fromtimestamp(int(gmt) / 1000).strftime("%Y-%m-%d %H:%M:%S")
               if str(gmt).isdigit() and int(gmt) > 10**11 else (
                   datetime.fromtimestamp(int(gmt)).strftime("%Y-%m-%d %H:%M:%S")
                   if str(gmt).isdigit() and int(gmt) > 10**9 else NA))

    row = {k: NA for k in FIELDS}
    row.update({
        "platform": "xianyu",
        "record_id": "xy_i_%s" % item_id,
        "crawl_time": crawl_time,
        "product_url": "%sitem?id=%s" % (HOME_URL, item_id),
        "spu_id": item_id,
        "sku_id": NA,
        "category": category,
        "product_title": title,
        "price": price,
        "original_price": norm_price(it.get("originalPrice")),
        "product_attrs": as_json(attrs_dict) if attrs_dict else NA,
        "sku_desc": NA,
        "spu_desc": desc,
        "sku_image_urls": as_json(images[:1]),
        "spu_image_urls": as_json(images),
        "sku_review_count": NA,
        "spu_review_count": NA,
        "shop_id": str(seller.get("sellerId") or NA),
        "shop_name": str(seller.get("nick") or NA),
        "ship_from": ship_from,
        "shop_star": str(credit) if credit not in (None, "") else NA,
        "review_like_count": "0",
        "review_image_urls": "[]",
        "image_flags": NA,
        "truth_label": NA,
        "extra_json": as_json({
            "keyword": keyword,
            "source_keyword": keyword,
            "publish_time": publish,
            "want_cnt": it.get("wantCnt"),
            "browse_cnt": it.get("browseCnt"),
            "collect_cnt": it.get("collectCnt"),
            "transport_fee": it.get("transportFee"),
            "item_status": it.get("itemStatusStr"),
            "category_id": it.get("categoryId"),
            "platform_leaf_category": category,
            "seller_id": seller.get("sellerId"),
            "seller_city": seller_city,
            "publish_city": publish_city,
            "image_type": "seller_listing_photo",
        }),
    })
    return row, str(seller.get("sellerId") or "")


def norm_rate_date_time(v):
    """把毫秒/秒级时间戳或日期字符串规范化为 (YYYY-MM-DD 或 NA, HH:MM:SS 或 NA)，杜绝毫秒串写进日期/时间列。"""
    s = str(v or "").strip()
    if not s:
        return NA, NA
    if s.isdigit():
        ts = int(s)
        if ts > 10**11:
            ts = ts / 1000.0
        if ts > 10**9:
            dt = datetime.fromtimestamp(ts)
            return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S")
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{1,2}):(\d{1,2}))?", s)
    if m:
        d = "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        t = ("%02d:%02d:%02d" % (int(m.group(4)), int(m.group(5)), int(m.group(6)))) if m.group(4) else NA
        return d, t
    return NA, NA


def parse_rates(resp):
    """解析卖家交易评价列表，返回逐条评论字典（review_date/review_time 严格 YYYY-MM-DD / HH:MM:SS）。"""
    data = resp.get("data") or {}
    out = []
    for card in (data.get("cardList") or []):
        c = (card or {}).get("cardData") or {}
        rate_id = c.get("rateId")
        if rate_id is None:
            continue
        feedback = str(c.get("feedback") or "").strip()
        d_str, t_str = norm_rate_date_time(c.get("gmtCreate"))
        pics = [norm_img(u) for u in (c.get("pictCdnUrlList") or [])]
        pics = list(dict.fromkeys(u for u in pics if u != NA))
        pc = str(c.get("praiseCount") if c.get("praiseCount") is not None else "")
        pc_digits = re.sub(r"\D", "", pc)
        out.append({
            "review_id": str(rate_id),
            "review_text": feedback if feedback else NA,
            "review_date": d_str,
            "review_time": t_str,
            "review_like_count": pc_digits if pc_digits else "0",
            "review_dislike_count": NA,
            "review_rating": RATE_TO_STAR.get(str(c.get("rate")), NA),
            "review_image_urls": as_json(pics) if pics else "[]",
            "appended_text": NA,
            "merchant_reply": NA,
            "user_id": pseudo_user_id(c.get("raterUserNick") or rate_id),
            "user_nick": str(c.get("raterUserNick") or NA),
            "user_level": NA,
            "reviewer_location": str(c.get("ipAddress") or NA),
        })
    return out


def collect(client, keywords, pages, limit, resume_ids, out_path):
    """按关键词搜索、逐商品取详情与卖家评价，写出 38 列 CSV。"""
    summaries = []
    seen = set()
    for kw in keywords:
        for page in range(1, pages + 1):
            if len(summaries) >= limit * 2:
                break
            payload = {
                "pageNumber": page,
                "keyword": kw,
                "fromFilter": False,
                "rowsPerPage": 30,
                "sortValue": "",
                "sortField": "",
                "customDistance": "",
                "gps": "",
                "propValueStr": {"searchFilter": ""},
                "customGps": "",
                "searchReqFromPage": "pcSearch",
                "extraFilterValue": "{}",
                "userPositionJson": "{}",
            }
            res = client.call(SEARCH_API, payload, "a21ybx.search.0.0")
            for entry in ((res.get("data") or {}).get("resultList") or []):
                s = parse_summary(entry)
                if s and s["item_id"] not in seen:
                    seen.add(s["item_id"])
                    s["keyword"] = kw
                    summaries.append(s)
            if "NoneOfResult" in str(res) or not ((res.get("data") or {}).get("resultList") or []):
                break

    existing_rows = []
    if resume_ids and os.path.exists(out_path):
        try:
            existing_rows = _read_csv_full(out_path)
        except SystemExit:
            existing_rows = []
    seen_rec_existing = {r.get("record_id") for r in existing_rows}
    rows = []
    rate_cache = {}
    skipped_core = 0
    crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for idx, s in enumerate(summaries, 1):
        if len(existing_rows) + len(rows) >= limit:
            break
        if s["item_id"] in resume_ids:
            continue
        try:
            detail = client.call(DETAIL_API, {"itemId": s["item_id"], "needFlash": False},
                                 "a21ybx.item.detail.0.0")
            parsed = parse_detail(s["item_id"], detail, s["keyword"], crawl_time)
            if not parsed:
                skipped_core += 1
                continue
            base, seller_id = parsed
            rates = []
            if seller_id:
                if seller_id not in rate_cache:
                    r = client.call(RATE_API, {"ratedUid": seller_id, "pageNumber": 1, "rowsPerPage": 20},
                                    "a21ybx.item.detail.0.0")
                    rate_cache[seller_id] = parse_rates(r)
                rates = rate_cache[seller_id]
            if rates:
                for rv in rates[:max(1, limit - len(rows))]:
                    row = dict(base)
                    row.update(rv)
                    row["record_id"] = "xy_r_%s_%s" % (s["item_id"], rv["review_id"])
                    if row["record_id"] not in seen_rec_existing:
                        rows.append(row)
            else:
                rows.append(base)
            if idx % 20 == 0:
                print("已处理 %d 个商品，输出 %d 行" % (idx, len(rows)), flush=True)
        except RiskBlocked:
            _write_csv_atomic(out_path, existing_rows + rows)
            print("风控中止，已保存 %d 行到 %s" % (len(rows), out_path), file=sys.stderr)
            raise
        except (RuntimeError, ValueError) as exc:
            print("跳过商品 %s: %s" % (s["item_id"], str(exc)[:120]), file=sys.stderr)
            continue
    merged_rows = existing_rows + [r for r in rows if r.get("record_id") not in seen_rec_existing]
    _write_csv_atomic(out_path, merged_rows)
    return len(merged_rows), skipped_core, len(rate_cache)


def _write_csv_atomic(path, rows):
    """原子写出 38 列 CSV（tmp + os.replace，防中断损坏文件）。"""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: (r.get(k) if r.get(k) is not None else NA) for k in FIELDS})
    os.replace(tmp, path)


def _read_csv_full(path):
    if not path or not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        rdr = csv.DictReader(f)
        if rdr.fieldnames != FIELDS:
            raise SystemExit("已有 CSV 表头与统一 38 列不一致，不能续跑（请更换 --out 文件名）")
        return [{k: (r.get(k) if r.get(k) is not None else NA) for k in FIELDS} for r in rdr]


def _save_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def run_product_unit(args):
    """闲鱼商品粒度模式（--unit product）：主表每行一个唯一 spu_id，行数 == 唯一 spu_id 数。

    口径与修复要点：
    - 严格 1 商品 = 1 行：绝不为了凑行数把同一卖家的多条评价复制到同一商品多行（旧 review 模式的凑行问题在此根除）。
    - 评论来源说明：闲鱼无商品级评论区，评价挂在卖家名下（seller_trade_rate，cardData.itemId=0）。
      商品行附带该卖家评价列表中【全局未使用过】的 1 条真实评价（review_id 不重复）；若该卖家的评价已被其它商品用完，
      评论字段如实为 NA（review_image_urls="[]"），并在 extra_json.review_attached=False 标明。商品模式验收允许 review_date 为 NA。
    - 支持 --category-profile 锁定单一类别（默认 winter_coat=冬装外套：羽绒服/棉服/派克服/冲锋衣/大衣/皮草/加厚外套；
      另可选 羽绒服/数码/家居/美妆个护）：关键词只取画像词库，标题严格过滤非本类商品。
    - 真正的断点续跑（修复旧版 --resume 用 rows=[] 重写文件丢光旧数据的 bug）：
      * --resume 恢复旧 CSV 全部唯一 spu_id 行与已用 review_id；
      * 侧车 <out>_runstate.json 持久化 processed_ids（已检查过但失败/过滤的商品也不再重复请求）与各关键词翻页游标；
      * 每 10 个新增商品与每次搜索页结束原子落盘 CSV + 状态 JSON。
    - 卖家城市补齐到 extra_json.seller_city；product_attrs 为合法 JSON 对象；商品图与评价图严格 0 重叠；truth_label 恒 NA。
    """
    from category_utils import DEFAULT_PRODUCT_KEYWORDS, CATEGORY_PROFILES, match_category_profile, apply_profile_category

    target = int(args.target_products or args.limit)
    if os.path.exists(args.out) and os.path.getsize(args.out) > 0:
        if not args.resume and not args.overwrite:
            print(f"[拒绝覆盖] {args.out} 已存在且非空：续跑请加 --resume，重来请换文件名或显式加 --overwrite", flush=True)
            raise SystemExit(4)

    rows = _read_csv_full(args.out) if args.resume else []
    uniq_rows, seen_spu, used_rids = [], set(), set()
    for r in rows:
        s = str(r.get("spu_id") or "")
        if not s or s == NA or s in seen_spu:
            continue
        rid = r.get("review_id")
        if rid not in (None, "", NA) and rid in used_rids:
            # 极端情况下旧表有重复 review_id：保留商品行但清掉重复评论，确保 review_id 唯一
            r["review_id"], r["review_text"], r["review_date"], r["review_time"] = NA, NA, NA, NA
            r["review_image_urls"], r["review_like_count"] = "[]", "0"
            rid = NA
        seen_spu.add(s)
        if rid not in (None, "", NA):
            used_rids.add(rid)
        uniq_rows.append(r)
    rows = uniq_rows[:target]

    base_noext = os.path.splitext(args.out)[0]
    state_path = base_noext + "_runstate.json"
    state = {"kw_next_page": {}, "kw_none_streak": {}, "kw_exhausted": [], "kw_idx": 0, "page_cap": 5, "processed_ids": []}
    if args.resume and os.path.exists(state_path):
        try:
            saved = json.load(open(state_path, encoding="utf-8"))
            if isinstance(saved, dict):
                state.update(saved)
        except Exception as e:
            print(f"[警告] 状态文件读取异常，按 CSV 重建：{e}", flush=True)

    profile_key = getattr(args, "category_profile", "") or ""
    category_name = (getattr(args, "category_name", "") or "").strip()
    profile = CATEGORY_PROFILES.get(profile_key) if profile_key else None
    max_pages_kw = max(1, int(getattr(args, "max_pages_per_kw", 24) or 24))
    max_cap = max(int(state.get("page_cap", 5)), max_pages_kw)

    kw_list = [k.strip() for k in (args.keywords or "").split(",") if k.strip()]
    for k in (profile["keywords"] if profile else DEFAULT_PRODUCT_KEYWORDS):
        if k not in kw_list:
            kw_list.append(k)
    if not kw_list:
        raise SystemExit("关键词列表为空")
    kset = set(kw_list)

    kw_next_page = {k: int(v) for k, v in (state.get("kw_next_page") or {}).items() if k in kset}
    kw_none_streak = {k: int(v) for k, v in (state.get("kw_none_streak") or {}).items() if k in kset}
    exhausted_kws = set(k for k in (state.get("kw_exhausted") or []) if k in kset)
    processed_ids = set(str(x) for x in (state.get("processed_ids") or []))
    page_cap = min(max_cap, max(5, int(state.get("page_cap", 5))))
    kw_idx = int(state.get("kw_idx", 0)) % len(kw_list)

    cookie_header = load_cookie(args.state, args.cookie)
    sleep = max(float(args.sleep), SAFE_MIN_SLEEP)
    t0 = time.time()
    rate_cache = {}
    skipped_core, skipped_cat, net_err_streak, searched_pages = 0, 0, 0, 0
    stopped_reason = "candidate_pool_exhausted_or_page_cap"

    def flush_state():
        _write_csv_atomic(args.out, rows)
        st = dict(state)
        st.update({
            "kw_next_page": kw_next_page, "kw_none_streak": kw_none_streak,
            "kw_exhausted": sorted(list(exhausted_kws)), "kw_idx": kw_idx, "page_cap": page_cap,
            "processed_ids": sorted(list(processed_ids)),
            "main_rows_now": len(rows), "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        })
        _save_json_atomic(state_path, st)

    print(f"[闲鱼商品模式启动] 类别={'单一类别【' + (category_name or (profile['category_name'] if profile else '')) + '】' if profile else '全品类'}；"
          f"目标唯一商品 {target} 个（已恢复 {len(rows)}）；关键词 {len(kw_list)} 个，页窗口 {page_cap}（上限 {max_cap}），"
          f"mtop 接口基础间隔 >= {sleep}s（含评论接口）。注意：闲鱼评价挂在卖家维度，附带时严格保证 review_id 不重复。", flush=True)

    client = None
    try:
        client = XianyuClient(cookie_header, sleep=sleep)
        while len(rows) < target and kw_list:
            chosen = None
            for off in range(len(kw_list)):
                idx = (kw_idx + off) % len(kw_list)
                k = kw_list[idx]
                if k in exhausted_kws:
                    continue
                np_ = int(kw_next_page.get(k, 1))
                if np_ <= page_cap:
                    chosen = (idx, k, np_)
                    break
            if chosen is None:
                if page_cap < max_cap:
                    old_c = page_cap
                    page_cap = min(max_cap, page_cap + 5)
                    print(f"[页窗口扩大] 全部关键词前 {old_c} 页轮转完仍未达标，页窗口扩大到 {page_cap}", flush=True)
                    flush_state()
                    continue
                break

            idx, kw, p_no = chosen
            payload = {
                "pageNumber": p_no, "keyword": kw, "fromFilter": False, "rowsPerPage": 30,
                "sortValue": "", "sortField": "", "customDistance": "", "gps": "",
                "propValueStr": {"searchFilter": ""}, "customGps": "",
                "searchReqFromPage": "pcSearch", "extraFilterValue": "{}", "userPositionJson": "{}",
            }
            try:
                res = client.call(SEARCH_API, payload, "a21ybx.search.0.0")
                net_err_streak = 0
            except RiskBlocked:
                raise
            except Exception as e:
                net_err_streak += 1
                kw_idx = (idx + 1) % len(kw_list)
                print(f"  [搜索网络异常] {kw} p{p_no}: {str(e)[:80]}（连续 {net_err_streak}，稍后重试该页）", flush=True)
                if net_err_streak >= 15:
                    raise RiskBlocked(f"连续 {net_err_streak} 次网络请求异常，疑似网络中断或隐形风控，停机保护账号")
                flush_state()
                continue

            searched_pages += 1
            kw_next_page[kw] = p_no + 1
            kw_idx = (idx + 1) % len(kw_list)
            rlist = ((res.get("data") or {}).get("resultList") or [])
            if not rlist or "NoneOfResult" in str(res):
                kw_none_streak[kw] = int(kw_none_streak.get(kw, 0)) + 1
                if kw_none_streak[kw] >= 3:
                    exhausted_kws.add(kw)
            else:
                kw_none_streak[kw] = 0

            new_this_page = 0
            for entry in rlist:
                if len(rows) >= target:
                    break
                sinfo = parse_summary(entry)
                if not sinfo:
                    continue
                iid = sinfo["item_id"]
                if iid in seen_spu or iid in processed_ids:
                    continue
                processed_ids.add(iid)  # 记录已检查（无论成败，避免 --resume 重抓失败候选）

                try:
                    detail = client.call(DETAIL_API, {"itemId": iid, "needFlash": False}, "a21ybx.item.detail.0.0")
                    parsed = parse_detail(iid, detail, kw, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                except RiskBlocked:
                    raise
                except Exception as e:
                    print(f"  [详情网络异常跳过] item={iid}: {str(e)[:60]}", flush=True)
                    continue
                if not parsed:
                    skipped_core += 1
                    continue
                base, seller_id = parsed

                if profile_key and not match_category_profile(base.get("product_title") or "", base.get("spu_desc") or "", profile_key):
                    skipped_cat += 1
                    continue

                # 附带卖家维度真实评价：必须 review_id 全局未用过（不能两个商品带同一条评价）
                rv_chosen = None
                if seller_id:
                    if seller_id not in rate_cache:
                        try:
                            rr = client.call(RATE_API, {"ratedUid": seller_id, "pageNumber": 1, "rowsPerPage": 20},
                                             "a21ybx.item.detail.0.0")
                            rate_cache[seller_id] = parse_rates(rr)
                        except RiskBlocked:
                            raise
                        except Exception:
                            rate_cache[seller_id] = []
                    for cand_rv in rate_cache[seller_id]:
                        if cand_rv["review_id"] not in used_rids:
                            rv_chosen = cand_rv
                            break

                ex_base = json.loads(base["extra_json"])
                if rv_chosen is not None:
                    base.update(rv_chosen)
                    used_rids.add(rv_chosen["review_id"])
                    ex_base["review_attached"] = True
                    ex_base["review_source"] = "seller_trade_rate"
                    ex_base["review_item_id"] = 0
                else:
                    base["review_id"], base["review_text"], base["review_date"], base["review_time"] = NA, NA, NA, NA
                    base["review_image_urls"], base["review_like_count"] = "[]", "0"
                    ex_base["review_attached"] = False
                    ex_base["review_source"] = "seller_trade_rate"
                    ex_base["review_note"] = "该卖家无未使用的交易评价；商品三核心完整，评论字段如实为 NA"

                base["record_id"] = f"xy_prod_{iid}"
                base["spu_id"] = str(iid)
                base["truth_label"] = NA
                base["extra_json"] = as_json(ex_base)
                if not apply_profile_category(base, profile_key=profile_key, category_name=category_name, kw=kw):
                    skipped_cat += 1
                    continue
                try:
                    ex2 = json.loads(base["extra_json"])
                    ex2["unit_mode"] = "product"
                    ex2["review_attached"] = ex_base.get("review_attached")
                    if rv_chosen is not None:
                        ex2["review_source"] = "seller_trade_rate"
                        ex2["review_item_id"] = 0
                    base["extra_json"] = as_json(ex2)
                except Exception:
                    pass

                # 防御性三核心复查
                try:
                    if float(str(base["price"])) <= 0 or len(base["product_title"]) < 2 or not json.loads(base["spu_image_urls"]):
                        skipped_core += 1
                        continue
                except Exception:
                    skipped_core += 1
                    continue

                rows.append(base)
                seen_spu.add(iid)
                new_this_page += 1
                if len(rows) % 10 == 0 or len(rows) >= target:
                    flush_state()
                    rev_n = sum(1 for x in rows if x.get("review_id") not in (None, "", NA))
                    el = time.time() - t0
                    print(f"  [闲鱼商品进度] 唯一商品 {len(rows)}/{target}（带卖家评价 {rev_n} 行）| 本类过滤 {skipped_cat} | "
                          f"三核心丢弃 {skipped_core} | 运行 {el/3600:.2f}h", flush=True)

            print(f"  [搜索] {kw} p{p_no}: 结果 {len(rlist)} 条，本页新增有效商品 {new_this_page}，累计 {len(rows)}/{target}（页窗口 {page_cap}，已耗尽词 {len(exhausted_kws)}）", flush=True)
            flush_state()
            if searched_pages % 15 == 0:
                br = random.uniform(20.0, 40.0)
                print(f"  [拟人休息] 已搜索 {searched_pages} 页，休息 {br:.0f} 秒降低机械访问特征", flush=True)
                time.sleep(br)

        if len(rows) >= target:
            stopped_reason = "target_reached"
    except RiskBlocked as e:
        stopped_reason = f"risk_control_stopped: {e}"
        print(f"[风控停止] {e} 已原子保存 {len(rows)} 个唯一商品与断点状态到 {args.out}。人工处理验证后执行相同命令加 --resume 续跑。", flush=True)
    finally:
        flush_state()

    rev_n = sum(1 for r in rows if r.get("review_id") not in (None, "", NA))
    print(f"[闲鱼商品模式结束] 唯一商品 {len(rows)}/{target}（附带卖家评价 {rev_n} 行）-> {args.out}；原因={stopped_reason}", flush=True)
    if len(rows) < target and not stopped_reason.startswith("risk_control"):
        print(f"[重要提示] 当前闲鱼可搜到的【{category_name or '目标类别'}】三核心有效候选已达页数/供给上限（实际 {len(rows)} 个），"
              f"绝不拿非本类商品或重复商品凑数。请调大 --max-pages-per-kw 加 --resume 续采，或向组长如实汇报供给量。", flush=True)
    print(f"交付验收命令：python verify_output.py --csv {args.out} --unit product --platform xianyu --min-products {min(len(rows), target)}", flush=True)
    if stopped_reason.startswith("risk_control"):
        return 2
    return 0 if len(rows) >= target else 3


def _write_csv(path, rows):
    """写出统一 38 列 CSV。"""
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def load_resume_ids(path):
    """从已有 CSV 读取已采商品编号，供断点续跑跳过。"""
    if not path or not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8-sig") as f:
        return {r.get("spu_id") for r in csv.DictReader(f) if r.get("spu_id")}


def main():
    ap = argparse.ArgumentParser(description="闲鱼真实商品与卖家评价采集器（38列统一字段）")
    ap.add_argument("--state", default="", help="Playwright storage_state.json（含 goofish.com 登录 Cookie）")
    ap.add_argument("--cookie", default="", help="已登录 www.goofish.com 的完整 Cookie 字符串")
    ap.add_argument("--keywords", default="", help="搜索关键词，逗号分隔（不传时：商品模式用 --category-profile 画像词库或全品类词库；review 模式用默认数码词）")
    ap.add_argument("--pages", type=int, default=1, help="每个关键词搜索页数（每页 30 条）")
    ap.add_argument("--limit", type=int, default=300, help="输出行数上限")
    ap.add_argument("--sleep", type=float, default=SAFE_MIN_SLEEP,
                    help="任意两次 mtop 调用最小间隔秒数（硬下限 %.1fs，只能调高）" % SAFE_MIN_SLEEP)
    ap.add_argument("--out", default="xianyu_300.csv", help="输出 CSV 路径")
    ap.add_argument("--resume", action="store_true", help="断点续跑：保留已有行并跳过已处理商品编号（--unit product 下完整恢复旧行与游标）")
    ap.add_argument("--overwrite", action="store_true", help="显式允许覆盖 --out 已有非空文件（默认拒绝覆盖并返回退出码 4）")
    ap.add_argument("--unit", choices=["review", "product"], default="review", help="review=按评论条数（旧口径）；product=按唯一商品计数（每行一个不同 spu_id，推荐 2 万采集使用）")
    ap.add_argument("--target-products", type=int, default=None, help="商品粒度模式下的目标唯一商品数（不给则取 --limit）")
    from category_utils import add_category_unit_args
    add_category_unit_args(ap)
    args = ap.parse_args()

    if args.unit == "product":
        return run_product_unit(args)

    cookie_header = load_cookie(args.state, args.cookie)
    keywords = [k.strip() for k in (args.keywords or "手机,笔记本电脑,相机,耳机,平板电脑").split(",") if k.strip()]
    if not keywords:
        raise SystemExit("请提供至少一个搜索关键词")
    resume_ids = load_resume_ids(args.out) if args.resume else set()
    client = XianyuClient(cookie_header, args.sleep)
    try:
        written, skipped, sellers = collect(client, keywords, args.pages, args.limit, resume_ids, args.out)
    except RiskBlocked as exc:
        print("风控停止: %s" % exc, file=sys.stderr)
        return 2
    print("完成: 输出 %d 行，三核心缺失丢弃 %d 条，覆盖卖家 %d 个，文件 %s"
          % (written, skipped, sellers, args.out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
