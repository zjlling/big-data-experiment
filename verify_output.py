#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
电商虚假信息检测——统一数据验收与多批次合并工具（仅依赖 Python 标准库）
=========================================================================
用途（组员交数据前必跑；组长收到后也可直接复跑核验）：
1) 单文件验收：
   python verify_output.py --csv vip_300.csv --platform vip --expect-rows 300
2) 大批量目标验收（允许超过目标条数，或只检查至少达到某条数）：
   python verify_output.py --csv taobao_day1.csv --platform taobao --min-rows 5000
3) 多个批次文件合并去重（按 review_id 全局去重、统一重算样本内 SKU 计数，并自动做全套验收）：
   python verify_output.py --merge part1.csv part2.csv part3.csv --out merged.csv --platform dangdang

退出码（写死，方便组内自动化检查）：
  0 = 全部硬性核验规则通过（PASS）
  1 = 文件已生成，但某项数据质量硬性核验未通过（FAIL，切勿交付，先看报告定位原因）
  2 = 参数错误 / 输入文件不存在 / 表头不是标准 38 列（文件本身格式不被识别）
  4 = --merge 输出目标已存在且未加 --overwrite（防止误覆盖）

核验原则（严格对齐三平台爬虫契约）：
- 38 列 FIELDS 名称与顺序逐字一致；platform 列与指定平台一致。
- 三核心 100%：product_title 非空非 NA、price 为正数、商品图（spu_image_urls 或 sku_image_urls）非空且为合法 http(s) URL 数组。
- 商品图与买家秀图 0 混用：每行商品图集合与 review_image_urls 集合交集必须为 0；review_image_urls 必须是 JSON 数组（无图为 "[]"）。
- review_id / record_id 100% 非 NA 且全局唯一（杜绝重复评论冒充条数）。
- review_date 100% 为合法 YYYY-MM-DD；review_time 为合法 HH:MM:SS 或 NA（不拿日期冒充时分秒）。
- truth_label 100% 为 "NA"（采集阶段绝不伪造标签）。
- user_id 为 "NA" 或 16 位小写十六进制加盐哈希（不落明文用户 ID/手机号）。
- product_attrs / image_flags / extra_json 非 NA 时必须是可解析的 JSON 对象。
"""
import argparse
import csv
import json
import math
import os
import re
import sys
from collections import Counter
from datetime import datetime

NA = "NA"

FIELDS = [
    "platform", "record_id", "crawl_time", "product_url", "spu_id", "sku_id", "category",
    "product_title", "price", "original_price", "product_attrs", "sku_desc", "spu_desc",
    "sku_image_urls", "spu_image_urls", "sku_review_count", "spu_review_count",
    "shop_id", "shop_name", "ship_from", "shop_star", "review_id", "review_text",
    "review_date", "review_time", "review_like_count", "review_dislike_count",
    "review_rating", "review_image_urls", "appended_text", "merchant_reply",
    "user_id", "user_nick", "user_level", "reviewer_location", "image_flags",
    "truth_label", "extra_json",
]

PLATFORM_NAMES = {"dangdang": "dangdang", "vip": "vip", "taobao": "taobao"}
HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")


def is_na(v):
    return v is None or str(v).strip() in ("", NA)


def parse_url_list(raw):
    """解析图片字段（JSON 数组字符串；兼容个别历史 JSON 字符串单 URL 的情况）-> URL 列表。非法返回 None。"""
    if is_na(raw):
        return None
    try:
        obj = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return None
    if isinstance(obj, str):
        obj = [obj]
    if not isinstance(obj, list):
        return None
    urls = []
    for u in obj:
        if not isinstance(u, str) or not (u.startswith("http://") or u.startswith("https://")):
            return None
        urls.append(u)
    return urls


def valid_date(s):
    if not isinstance(s, str) or not DATE_RE.match(s):
        return False
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def valid_time(s):
    if s == NA:
        return True
    if not isinstance(s, str) or not TIME_RE.match(s):
        return False
    h, m, sec = int(s[0:2]), int(s[3:5]), int(s[6:8])
    return 0 <= h <= 23 and 0 <= m <= 59 and 0 <= sec <= 59


def read_csv_rows(path):
    if not os.path.exists(path) or not os.path.isfile(path):
        print(f"[错误] CSV 文件不存在：{path}", flush=True)
        raise SystemExit(2)
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            rdr = csv.DictReader(f)
            header = rdr.fieldnames or []
            if header != FIELDS:
                print(f"[格式错误] {path} 表头与统一 38 列不一致（列数={len(header)}）。\n"
                      f"  期望首 5 列：{FIELDS[:5]}\n  实际首 5 列：{header[:5]}\n"
                      f"  提示：请确认使用的是本仓库最新版爬虫，且没有用 Excel 另存时改动列顺序/编码。", flush=True)
                raise SystemExit(2)
            return [{k: (r.get(k) if r.get(k) is not None else NA) for k in FIELDS} for r in rdr]
    except UnicodeDecodeError:
        print(f"[格式错误] {path} 编码无法按 UTF-8 解码（请用爬虫直接产出的 CSV，不要用记事本/Excel 转存成 GBK）。", flush=True)
        raise SystemExit(2)


def save_csv_atomic(path, rows):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    os.replace(tmp, path)


def merge_files(inputs, out_path, overwrite=False, unit="review"):
    out_abs = os.path.abspath(out_path)
    seen_in_abs = set()
    for p in inputs:
        ap = os.path.abspath(p)
        if ap == out_abs:
            print(f"[拒绝] 合并输出文件 --out 不能与输入文件相同：{p}", flush=True)
            raise SystemExit(4)
        if ap in seen_in_abs:
            print(f"[拒绝] --merge 输入列表中重复包含同一文件：{p}", flush=True)
            raise SystemExit(2)
        seen_in_abs.add(ap)
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0 and not overwrite:
        print(f"[拒绝覆盖] 合并输出 {out_path} 已存在且非空。确认覆盖请加 --overwrite，或换一个 --out 文件名。", flush=True)
        raise SystemExit(4)

    merged, seen_keys = [], set()
    total_raw, dup_removed, bad_extra_json = 0, 0, 0
    per_file = {}
    for p in inputs:
        rows = read_csv_rows(p)
        per_file[os.path.basename(p)] = len(rows)
        total_raw += len(rows)
        for r in rows:
            rid = r["review_id"]
            if unit == "product":
                key = ("spu", r["spu_id"])
            else:
                key = ("rid", rid) if not is_na(rid) else ("rec", r["record_id"])
            if key in seen_keys:
                dup_removed += 1
                continue
            seen_keys.add(key)
            merged.append(dict(r))

    # 重算合并后样本内 SKU 评论计数（明确为样本内统计，非平台总量）
    sku_cnt = Counter(r["sku_id"] for r in merged if not is_na(r["sku_id"]))
    for r in merged:
        try:
            ex = json.loads(r["extra_json"])
            if not isinstance(ex, dict):
                ex = {}
        except Exception:
            ex = {}
            bad_extra_json += 1
        ex["sample_sku_review_count"] = sku_cnt.get(r["sku_id"], 0) if not is_na(r["sku_id"]) else 0
        ex["merged_from_batches"] = len(inputs)
        r["extra_json"] = json.dumps(ex, ensure_ascii=False)

    save_csv_atomic(out_path, merged)
    print(f"[合并完成] 输入 {len(inputs)} 个文件共 {total_raw} 行 -> 去重剔除 {dup_removed} 行 -> 写出 {len(merged)} 行到 {out_path}",
          flush=True)
    return {"input_files": per_file, "raw_rows_total": total_raw, "duplicates_removed": dup_removed,
            "merged_rows": len(merged), "extra_json_parse_fallback_rows": bad_extra_json}


def verify_rows(rows, platform=None, expect_rows=None, min_rows=None,
                unit="review", min_products=None, require_review=False):
    n = len(rows)
    checks = {}
    details = {"unit": unit}

    def set_check(name, ok, msg):
        checks[name] = {"ok": bool(ok), "msg": msg}

    set_check("rows_non_empty", n > 0, f"数据行数 = {n}")
    if expect_rows is not None:
        set_check("row_count_target", n == expect_rows, f"实际 {n} 行，期望精确 {expect_rows} 行")
    if min_rows is not None:
        set_check("row_count_min", n >= min_rows, f"实际 {n} 行，要求至少 {min_rows} 行")

    plats = Counter(r["platform"] for r in rows)
    if platform:
        exp = PLATFORM_NAMES.get(platform, platform)
        set_check("platform_consistent", plats == {exp: n} or (n == 0 and False),
                  f"platform 分布 = {dict(plats)}，期望全部为 {exp}")
    else:
        set_check("platform_single_value", len(plats) <= 1, f"platform 分布 = {dict(plats)}")

    rids = [r["review_id"] for r in rows]
    rid_na = sum(1 for x in rids if is_na(x))
    rid_uniq = len(set(x for x in rids if not is_na(x)))
    if unit == "product" and not require_review:
        set_check("review_id_unique_if_present", rid_uniq == (n - rid_na),
                  f"商品粒度模式：review_id 非 NA {n - rid_na}/{n}（有评论行 {n - rid_na}，去重后 {rid_uniq}，要求非 NA 评论互不重复）")
    else:
        set_check("review_id_complete_unique", rid_na == 0 and rid_uniq == n,
                  f"review_id 非 NA {n - rid_na}/{n}，唯一数 {rid_uniq}（应与行数 {n} 相等）")

    recs = [r["record_id"] for r in rows]
    rec_na = sum(1 for x in recs if is_na(x))
    rec_uniq = len(set(x for x in recs if not is_na(x)))
    set_check("record_id_complete_unique", rec_na == 0 and rec_uniq == n,
              f"record_id 非 NA {n - rec_na}/{n}，唯一数 {rec_uniq}")

    title_bad = sum(1 for r in rows if is_na(r["product_title"]) or len(str(r["product_title"]).strip()) < 2)
    price_bad = 0
    for r in rows:
        try:
            v = float(str(r["price"]).replace(",", "").strip())
            if not math.isfinite(v) or v <= 0:
                price_bad += 1
        except Exception:
            price_bad += 1
    img_bad_rows = []
    overlap_rows = []
    review_img_fmt_bad = 0
    real_review_img_rows = 0
    spu_img_nonempty = 0
    sku_img_nonempty = 0
    for i, r in enumerate(rows):
        p_spu = parse_url_list(r["spu_image_urls"])
        p_sku = parse_url_list(r["sku_image_urls"])
        # 非 NA 的图片字段自身格式也必须合法（不能是半截坏字符串）
        fmt_bad = ((not is_na(r["spu_image_urls"]) and p_spu is None)
                   or (not is_na(r["sku_image_urls"]) and p_sku is None))
        p_set = set((p_spu or []) + (p_sku or []))
        if fmt_bad or not p_set:
            img_bad_rows.append(i + 2)  # CSV 行号（含表头）
        if p_spu:
            spu_img_nonempty += 1
        if p_sku:
            sku_img_nonempty += 1

        r_imgs = parse_url_list(r["review_image_urls"]) if r["review_image_urls"] != NA else None
        # 契约要求 review_image_urls 统一为 JSON 数组字符串（无图为 "[]"）
        try:
            parsed_r = json.loads(r["review_image_urls"])
            if not isinstance(parsed_r, list) or (r_imgs is None and len(parsed_r) > 0):
                review_img_fmt_bad += 1
        except Exception:
            review_img_fmt_bad += 1
        if r_imgs:
            real_review_img_rows += 1
            if p_set & set(r_imgs):
                overlap_rows.append(i + 2)

    set_check("core_title_100pct", title_bad == 0, f"product_title 合格 {n - title_bad}/{n}（异常 {title_bad}）")
    set_check("core_price_100pct_positive", price_bad == 0, f"price 为有限正数 {n - price_bad}/{n}（异常 {price_bad}）")
    set_check("core_product_image_100pct", not img_bad_rows,
              f"商品图（spu 或 sku 图）非空且为合法 URL 数组 {n - len(img_bad_rows)}/{n}；"
              f"spu_image_urls 非空 {spu_img_nonempty}、sku_image_urls 非空 {sku_img_nonempty}；异常 CSV 行号示例 {img_bad_rows[:10]}")
    set_check("review_image_urls_json_array", review_img_fmt_bad == 0,
              f"review_image_urls 全部为合法 JSON 数组（无图为 \"[]\"），异常 {review_img_fmt_bad}；真实带买家秀图 {real_review_img_rows} 行（{round(real_review_img_rows * 100.0 / n, 2) if n else 0}%）")
    set_check("product_vs_review_image_zero_overlap", not overlap_rows,
              f"商品主图与买家秀图 URL 重叠行数 = {len(overlap_rows)}（必须为 0），重叠 CSV 行号示例 {overlap_rows[:10]}")

    date_bad = sum(1 for r in rows if not (r["review_date"] == NA and unit == "product") and not valid_date(r["review_date"]))
    time_bad = sum(1 for r in rows if not valid_time(r["review_time"]))
    if unit == "product":
        set_check("review_date_YYYY_MM_DD_or_NA", date_bad == 0,
                  f"商品粒度模式：review_date 为合法 YYYY-MM-DD 或 NA 共 {n - date_bad}/{n}（异常 {date_bad}；非 NA 日期 {n - sum(1 for r in rows if r['review_date']==NA)} 行）")
    else:
        set_check("review_date_YYYY_MM_DD", date_bad == 0, f"review_date 合法 YYYY-MM-DD {n - date_bad}/{n}（异常 {date_bad}）")
    set_check("review_time_HH_MM_SS_or_NA", time_bad == 0, f"review_time 为 HH:MM:SS 或 NA {n - time_bad}/{n}（异常 {time_bad}）")

    if require_review and unit == "product":
        rtext_bad = sum(1 for r in rows if is_na(r["review_text"]))
        set_check("review_text_100pct_present", rtext_bad == 0, f"要求全部行带评论正文：非 NA {n - rtext_bad}/{n}")

    truth_bad = sum(1 for r in rows if r["truth_label"] != NA)
    set_check("truth_label_all_NA", truth_bad == 0, f"truth_label 全为 NA：{n - truth_bad}/{n}（非 NA {truth_bad}，采集阶段严禁写标签）")

    spu_na = sum(1 for r in rows if is_na(r["spu_id"]))
    spu_uniq = len({r["spu_id"] for r in rows if not is_na(r["spu_id"])})
    if unit == "product":
        set_check("spu_id_complete_and_unique", spu_na == 0 and spu_uniq == n,
                  f"商品粒度铁律：spu_id 非 NA {n - spu_na}/{n}，唯一商品数 {spu_uniq}（必须等于行数 {n}，严禁同一商品多条评论凑数）")
        if min_products is not None:
            set_check("unique_product_count_min", spu_uniq >= min_products,
                      f"唯一商品数 {spu_uniq}，要求至少 {min_products} 个不同商品")
    else:
        set_check("spu_id_present", spu_na == 0, f"spu_id 非 NA {n - spu_na}/{n}")

    uid_bad = sum(1 for r in rows if r["user_id"] != NA and not HEX16_RE.match(r["user_id"]))
    uid_non_na = sum(1 for r in rows if r["user_id"] != NA)
    uid_uniq = len({r["user_id"] for r in rows if r["user_id"] != NA})
    set_check("user_id_hashed_or_NA", uid_bad == 0,
              f"user_id 为加盐哈希或 NA {n - uid_bad}/{n}；非 NA {uid_non_na}，其中不同用户 {uid_uniq} 个")

    json_bad = {}
    for col in ("product_attrs", "image_flags", "extra_json"):
        bad = 0
        for r in rows:
            if r[col] == NA and col != "extra_json":
                continue
            try:
                if not isinstance(json.loads(r[col]), dict):
                    bad += 1
            except Exception:
                bad += 1
        json_bad[col] = bad
        set_check(f"{col}_valid_json_object", bad == 0, f"{col} 为合法 JSON 对象（或非 NA 的必为对象）异常 {bad} 行")

    # 描述性统计（不作硬性通过/失败判据，因为部分字段平台客观不提供）
    fill = {}
    for c in FIELDS:
        cnt = sum(1 for r in rows if not is_na(r[c]))
        fill[c] = {"count": cnt, "pct": round(cnt * 100.0 / n, 2) if n else 0.0}
    rating_dist = Counter(r["review_rating"] for r in rows)
    cat_top = Counter(r["category"] for r in rows).most_common(10)
    shop_top = Counter(r["shop_name"] for r in rows if not is_na(r["shop_name"])).most_common(10)

    passed = all(v["ok"] for v in checks.values())
    summary = {
        "passed": passed,
        "unit": unit,
        "rows": n,
        "platform_filter": platform,
        "unique_spu_id": len({r["spu_id"] for r in rows if not is_na(r["spu_id"])}),
        "unique_shop_id_nonNA": len({r["shop_id"] for r in rows if not is_na(r["shop_id"])}),
        "unique_user_id_nonNA": uid_uniq,
        "buyer_show_image_rows": real_review_img_rows,
        "buyer_show_image_pct": round(real_review_img_rows * 100.0 / n, 2) if n else 0.0,
        "rating_distribution": dict(sorted(rating_dist.items())),
        "top_categories": cat_top,
        "top_shops": shop_top,
        "checks": checks,
        "field_fill": fill,
        "note_on_fill": "field_fill 为“非 NA 填充率”；其中 review_image_urls 无图填 []，真实带图率请看 buyer_show_image_pct。平台客观不提供的字段（见 README 缺失原因表）为 NA 属正常，不影响 PASS。",
    }
    if details:
        summary.update(details)
    return summary


def print_report(rep, path_label):
    print("=" * 72, flush=True)
    print(f"验收文件：{path_label}", flush=True)
    print(f"总判定：{'PASS（全部硬性规则通过，可交付）' if rep['passed'] else 'FAIL（存在硬性规则未通过，禁止交付！）'}  |  行数：{rep['rows']}", flush=True)
    print("-" * 72, flush=True)
    for k, v in rep["checks"].items():
        mark = "[OK]" if v["ok"] else "[FAIL]"
        print(f"{mark} {k}: {v['msg']}", flush=True)
    print("-" * 72, flush=True)
    print(f"覆盖 SPU 数={rep['unique_spu_id']}，店铺数（非NA）={rep['unique_shop_id_nonNA']}，"
          f"不同用户数（非NA）={rep['unique_user_id_nonNA']}，带买家秀图={rep['buyer_show_image_rows']} 行"
          f"（{rep['buyer_show_image_pct']}%）", flush=True)
    print(f"评分分布：{rep['rating_distribution']}", flush=True)
    print("非 NA 填充率低于 100% 的列（平台不提供/客观稀疏字段属正常，详见 README）：", flush=True)
    low_cols = [(c, v["pct"]) for c, v in rep["field_fill"].items() if v["pct"] < 100.0]
    for c, pct in low_cols:
        print(f"    {c}: {pct}%", flush=True)
    if not low_cols:
        print("    （全部 38 列均 100% 非 NA）", flush=True)
    print("=" * 72, flush=True)


def main():
    ap = argparse.ArgumentParser(description="统一 38 列数据验收与多批次合并去重工具（仅标准库）")
    ap.add_argument("--csv", default="", help="要验收的单个 CSV 路径")
    ap.add_argument("--merge", nargs="+", default=None, help="要合并的多个 CSV 路径（默认按 review_id 去重；--unit product 时按 spu_id 去重并自动验收）")
    ap.add_argument("--out", default="", help="--merge 模式的合并输出 CSV 路径")
    ap.add_argument("--overwrite", action="store_true", help="--merge 模式允许覆盖已存在的 --out")
    ap.add_argument("--platform", default="", help="限定平台标识（dangdang / vip / taobao / xianyu 等，与 CSV 中 platform 列一致）")
    ap.add_argument("--unit", choices=["review", "product"], default="review",
                    help="review=按评论条数验收（默认，旧口径）；product=按唯一商品验收（spu_id 必须全表唯一）")
    ap.add_argument("--expect-rows", type=int, default=None, help="要求精确行数")
    ap.add_argument("--min-rows", type=int, default=None, help="要求最少行数（商品粒度下等价于最少商品数）")
    ap.add_argument("--min-products", type=int, default=None, help="商品粒度模式下要求唯一 spu_id 最少数量（如 --unit product --min-products 20000）")
    ap.add_argument("--require-review", action="store_true", help="商品粒度模式下额外强制要求每行 review_id 非 NA 且 review_text 非 NA")
    ap.add_argument("--report", default="", help="验收 JSON 报告保存路径（默认 <csv文件名>_verify_report.json）")
    args = ap.parse_args()

    merge_info = None
    if args.merge:
        if not args.out:
            print("[错误] 使用 --merge 时必须同时指定 --out 合并输出路径。", flush=True)
            return 2
        merge_info = merge_files(args.merge, args.out, args.overwrite, unit=args.unit)
        target_csv = args.out
    elif args.csv:
        target_csv = args.csv
    else:
        print("[错误] 请指定 --csv <文件> 或 --merge <文件1> <文件2> ... --out <合并文件>。", flush=True)
        return 2

    rows = read_csv_rows(target_csv)
    rep = verify_rows(rows, platform=args.platform or None, expect_rows=args.expect_rows, min_rows=args.min_rows,
                      unit=args.unit, min_products=args.min_products, require_review=args.require_review)
    if merge_info is not None:
        rep["merge_info"] = merge_info
    report_path = args.report or (os.path.splitext(target_csv)[0] + "_verify_report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    print_report(rep, target_csv)
    print(f"验收报告 JSON 已保存：{report_path}（可把 CSV + 该 JSON 一起交给组长复核）", flush=True)
    return 0 if rep["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
