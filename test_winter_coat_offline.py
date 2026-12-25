# -*- coding: utf-8 -*-
"""冬装外套画像（winter_coat）离线自测：不联网、不登录、不写数据。"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import category_profiles as cp
import category_utils as cu
import taobao_20k_crawler as tb
import vip_crawler as vip
import xianyu_crawler as xy

GOOD = [
    ("波司登羽绒服女长款过膝白鸭绒", "羽绒服"),
    ("轻薄羽绒服男短款立领", "轻薄羽绒服"),
    ("加厚棉服女中长款连帽面包服", "棉服"),
    ("棉衣男冬季加厚工装外套", "棉服"),
    ("派克服女中长款狐狸毛内胆", "派克服"),
    ("三合一冲锋衣男户外防水", "冲锋衣"),
    ("滑雪服女防风防水加厚", "冲锋衣"),
    ("双面呢大衣女100%羊毛", "毛呢大衣"),
    ("皮草外套女短款貂皮", "皮草皮衣"),
    ("冬装外套男加厚加绒夹克", "冬装加厚外套"),
]

BAD = [
    "水星家纺羽绒被冬被加厚",
    "羽绒裤男加厚保暖裤",
    "羽绒马甲男款加厚",
    "羽绒服清洗剂干洗剂",
    "保暖内衣男加绒秋衣秋裤",
    "冬装外套防尘收纳袋",
    "宠物羽绒服狗狗冬季衣服",
    "防晒衣女薄款外套",
    "冬季加绒裤女保暖裤",
    "羽绒服纸样裁剪图DIY",
    "迪奥999哑光口红",
    "冬季围巾帽子手套三件套",
    "运动鞋男冬加绒保暖",
]


def main():
    p = cp.CATEGORY_PROFILES["winter_coat"]
    assert p["category_name"] == "冬装外套"
    assert p["l1"] == "服装鞋包"
    for title, expected_sub in GOOD:
        got = cp.match_category_profile(title, profile_key="winter_coat")
        assert got == expected_sub, f"正向误判: {title} -> {got} (期望 {expected_sub})"
    for title in BAD:
        got = cp.match_category_profile(title, profile_key="winter_coat")
        assert got is None, f"负向误收: {title} -> {got}"

    ap = argparse.ArgumentParser()
    cu.add_category_unit_args(ap)
    assert ap.parse_args([]).category_profile == "winter_coat", "vip/xianyu 默认画像不是 winter_coat"
    assert "winter_coat" in ap.parse_args(["--category-profile", "winter_coat"]).category_profile

    assert len(tb.FIELDS) == len(vip.FIELDS) == len(xy.FIELDS) == 38
    assert tb.FIELDS == vip.FIELDS == xy.FIELDS, "38 列 FIELDS 不一致"
    print(f"[PASS] winter_coat 画像：{len(p['keywords'])} 关键词，{len(GOOD)} 条正向 + {len(BAD)} 条负向全部通过；"
          "三平台默认画像 winter_coat，38 列 FIELDS 逐字一致")


if __name__ == "__main__":
    main()
