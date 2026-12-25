# -*- coding: utf-8 -*-
import csv, json, os, re, shutil, sys, tempfile, time

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)
os.chdir(REPO)

import category_profiles as cp
import verify_output as vo
import vip_crawler as vip
import dangdang_crawler as dd
import xianyu_crawler as xy

# 全程禁真实 sleep
time.sleep = lambda s: None
vip.time.sleep = lambda s: None
dd.time.sleep = lambda s: None
xy.time.sleep = lambda s: None

GOOD_TITLES = {
    "down_jacket": ["波司登羽绒服女长款过膝白鸭绒", "轻薄羽绒服男短款立领秋冬", "儿童羽绒服女童加厚连帽外套", "鹅绒羽绒服户外防风派克"],
    "digital": ["华为蓝牙耳机主动降噪真无线", "联想笔记本电脑轻薄办公本14寸", "索尼微单相机套机", "小米智能手表运动心率监测"],
    "home": ["陶瓷马克杯水杯家用办公", "不锈钢汤锅加厚炖锅", "水星家纺四件套纯棉全棉", "亚克力收纳盒桌面透明抽屉式"],
    "beauty": ["迪奥999哑光口红持久显色", "雅诗兰黛小棕瓶精华液30ml", "芙丽芳丝氨基酸洗面奶100g", "香奈儿邂逅香水50ml"],
}
BAD_TITLES = {
    "down_jacket": ["水星家纺羽绒被冬被加厚", "森马圆领毛衣针织衫男"],
    "digital": ["美的电饭煲智能家用电饭锅", "波司登羽绒服女长款"],
    "home": ["海飞丝去屑洗发水750ml", "波司登羽绒服女长款"],
    "beauty": ["亚克力口红收纳盒透明", "家用洗衣液整箱批"],
}
L1_EXP = {"down_jacket": "服装鞋包", "digital": "3C数码", "home": "家居生活", "beauty": "美妆个护"}


def check_rows_pass(csv_path, plat, prof_key, expect_min):
    rows = vo.read_csv_rows(csv_path)
    rep = vo.verify_rows(rows, platform=plat, unit="product", min_products=expect_min)
    if not rep["passed"]:
        bad = {k: v["msg"] for k, v in rep["checks"].items() if not v["ok"]}
        raise AssertionError(f"{plat} verify_rows 未通过: {bad}")
    cat_expect = cp.CATEGORY_PROFILES[prof_key]["category_name"]
    for r in rows:
        assert r["category"] == cat_expect, f"category 不固定: {r['category']}"
        sub = cp.match_category_profile(r["product_title"], profile_key=prof_key)
        assert sub, f"存在非本类商品混入: {r['product_title']}"
        ex = json.loads(r["extra_json"])
        assert ex.get("sub_category") == sub, f"sub_category 记录不一致: {ex.get('sub_category')} vs {sub}"
        assert ex.get("category_l1") == L1_EXP[prof_key], f"category_l1 错误: {ex.get('category_l1')}"
    return rows


# =========================================================================
# 1. 唯品会 Mock：category-profile = down_jacket
# =========================================================================
vip_titles_db = {}


class MockVipClient:
    calls_get_comments = []

    def __init__(self, state, sleep=3.0, proxy=""):
        self.has_token = True
        self._pid_counter = 0

    def search_product_ids(self, kw, page_offset=0, batch=60):
        out = []
        # 每个关键词每页给 6 个 productId（混合 4 好 2 坏 + 页号派生）
        pool = GOOD_TITLES["down_jacket"] + BAD_TITLES["down_jacket"]
        for i in range(6):
            t = pool[(i + page_offset // 60) % len(pool)]
            pid = str(690000000000000000 + page_offset * 100 + self._hash(kw) * 10 + i)
            vip_titles_db[pid] = t
            out.append(pid)
        return out

    @staticmethod
    def _hash(s):
        return sum(ord(c) for c in s) % 997

    def map_product_ids_to_spu(self, chunk):
        res = []
        for p in chunk:
            s = "9" + p[-10:]
            t = vip_titles_db.get(p, "波司登羽绒服女中长款")
            res.append({"spu_id": s, "product_id": p, "brand_sn": "BS001", "title": t})
        return res

    def get_comments(self, spu_id, page=1, page_size=20, referer="https://detail.vip.com/"):
        MockVipClient.calls_get_comments.append(spu_id)
        t = SPU_TITLE_DIRECT.get(str(spu_id), "波司登羽绒服女中长款")
        return [{
            "reputationProduct": {
                "spuIdStr": str(spu_id), "goodsName": t, "vipShopPrice": "399.00", "marketPrice": "899.00",
                "squareImage": f"https://img.vip.com/sq_{spu_id}.jpg", "goodsImage": f"https://img.vip.com/goods_{spu_id}.jpg",
                "cat3Id": 390123, "brandName": "波司登", "brandSn": "BS001", "goodsId": "10001", "skuId": "SKU1",
            },
            "reputation": {
                "reputationId": f"R{spu_id}", "content": "羽绒服很暖和，尺码正", "postTime": 1735689600000,
                "usefulCount": 3, "satisfiedStatus": "VERY_SATISFIED", "imageList": [{"url": "https://img.vip.com/review_pic_1.jpg"}],
            },
            "reputationUser": {"authorName": "vip买家", "authorUid": 7788, "memberLvl": "5"},
        }]


# 修正 MockVipClient.map_product_ids_to_spu 记录 spu->title 映射
_orig_map = MockVipClient.map_product_ids_to_spu
SPU_TITLE_DIRECT = {}
def _map_rec(self, chunk):
    res = _orig_map(self, chunk)
    for m in res:
        SPU_TITLE_DIRECT[m["spu_id"]] = m["title"]
    return res
MockVipClient.map_product_ids_to_spu = _map_rec
vip.VipClient = MockVipClient

tmp = tempfile.mkdtemp(prefix="team_mock_")
try:
    vip_out = os.path.join(tmp, "vip_down.csv")
    argv_vip = ["vip_crawler.py", "--state", "dummy.json", "--unit", "product", "--target-products", "40",
                "--category-profile", "down_jacket", "--keywords", "羽绒服,轻薄羽绒服,长款羽绒服,儿童羽绒服",
                "--sleep", "3", "--out", vip_out]
    old_argv = sys.argv
    sys.argv = argv_vip
    rc_vip = vip.main()
    sys.argv = old_argv
    assert rc_vip == 0, f"VIP main 返回码异常: {rc_vip}"
    vrows = check_rows_pass(vip_out, "vip", "down_jacket", 40)
    # 粗筛生效验证：所有调过 get_comments 的 SPU 标题都不该是非羽绒被的杂品（除了少数映射无标题防御外，这里模拟都带 title）
    assert all("羽绒被" not in (SPU_TITLE_DIRECT.get(s) or "") and "毛衣" not in (SPU_TITLE_DIRECT.get(s) or "")
               for s in MockVipClient.calls_get_comments), "粗筛未拦截非本类商品，白白调了评论接口"
    print(f"[PASS] 唯品会 --unit product + 羽绒服画像：{len(vrows)} 个唯一商品全过验收，非本类粗筛拦截有效")

    # =========================================================================
    # 2. 当当 Mock：category-profile = digital
    # =========================================================================
    dd_pid_title = {}
    dd_counter = [0]

    class MockDDClient:
        def __init__(self, sleep=2.0, proxy=""):
            self.sleep = sleep

        def search_products(self, kw, page=1, sort_type="sales_1"):
            pool = GOOD_TITLES["digital"] + BAD_TITLES["digital"]
            out = []
            for i in range(8):
                t = pool[(i + page) % len(pool)]
                dd_counter[0] += 1
                pid = str(3000000000 + dd_counter[0])
                dd_pid_title[pid] = t
                out.append({"pid": pid, "name": t, "is_publication": "0", "cat_paths": "05.01"})
            # 混入一本图书，必须被 include_books=False 拦掉
            dd_counter[0] += 1
            book_pid = str(3000000000 + dd_counter[0])
            dd_pid_title[book_pid] = "羽绒服穿搭与时尚史 图书"
            out.append({"pid": book_pid, "name": "羽绒服穿搭与时尚史", "is_publication": "1", "cat_paths": "01.05"})
            return out

        def get_product(self, pid):
            t = dd_pid_title.get(pid, "华为蓝牙耳机主动降噪")
            return {
                "_ok": True, "pid": pid, "title": t, "price": "299.00", "original_price": "399.00",
                "sku_img": f"https://img3m1.ddimg.cn/sku_{pid}.jpg",
                "spu_imgs": [f"https://img3m1.ddimg.cn/spu_{pid}.jpg"],
                "category": "数码", "category_full_path": "数码影音 / 耳机",
                "subname": "官方旗舰店正品", "product_attrs": {"品牌": "华为"},
                "spu_desc": "主动降噪蓝牙耳机", "shop_name": "数码自营店", "shop_id": "10001",
            }

        def get_review_page1(self, prod):
            pid = prod["pid"]
            # 前一半商品有评论，后一半模拟无评论（验证商品模式无评论也保留三核心行且过验收）
            if int(pid) % 2 == 0:
                return {"app_summary": {"total_comment_num": 10, "total_auto_count": 1}, "comments": []}
            return {"app_summary": {"total_comment_num": 5, "total_auto_count": 0}, "comments": [{
                "review_id": f"DDR{pid}", "review_text": "耳机音质清晰，续航久", "review_date": "2026-01-02",
                "review_time": "12:30:00", "review_like_count": "2", "review_imgs": [f"https://img3m1.ddimg.cn/buyer_{pid}.jpg"],
                "sku_spec": "颜色：黑", "user_id_raw": "u123",
            }]}

    dd.DangdangMobileClient = MockDDClient
    dd_out = os.path.join(tmp, "dd_digital.csv")
    sys.argv = ["dangdang_crawler.py", "--unit", "product", "--target-products", "30",
                "--category-profile", "digital", "--sleep", "3", "--out", dd_out]
    rc_dd = dd.main()
    sys.argv = old_argv
    assert rc_dd == 0, f"DD main 返回码异常: {rc_dd}"
    drows = check_rows_pass(dd_out, "dangdang", "digital", 30)
    assert any(r["review_id"] == "NA" for r in drows), "应包含无评论但三核心完整的商品行（商品模式允许）"
    assert all("图书" not in r["product_title"] and "时尚史" not in r["product_title"] for r in drows)
    print(f"[PASS] 当当 --unit product + 数码画像：{len(drows)} 个唯一商品全过验收（含部分无评论商品行，无图书混入）")

    # =========================================================================
    # 3. 闲鱼 Mock：category-profile = home + 时间戳/卖家城市/同卖家评论不重复/0重叠/resume不丢行/拒绝覆盖
    # =========================================================================
    xy_item_meta = {}
    xy_call_counter = [0]

    class MockXyClient:
        def __init__(self, cookie_header, sleep=2.0, timeout=20.0):
            self.sleep = sleep

        def call(self, api, data, spm_cnt=""):
            if api == xy.SEARCH_API:
                p = data["pageNumber"]
                kw = data["keyword"]
                base_idx = (sum(ord(c) for c in kw) % 50) * 1000 + (p - 1) * 30
                result_list = []
                for i in range(30):
                    idx = base_idx + i
                    iid = str(800000000 + idx)
                    is_good = (idx % 5 != 4)  # 80% 好，20% 坏
                    t = GOOD_TITLES["home"][idx % len(GOOD_TITLES["home"])] if is_good else BAD_TITLES["home"][idx % 2]
                    # 每 2 个商品属于同一卖家，用于测试同卖家 review_id 不重复（下面 RATE_API 只给 1 条评价）
                    sid = f"seller_{iid[:7]}" if idx % 2 == 0 else f"seller_odd_{iid}"
                    xy_item_meta[iid] = (t, sid)
                    result_list.append({"data": {"item": {"main": {
                        "exContent": {"itemId": iid, "title": t},
                        "clickParam": {"args": {"item_id": iid}},
                    }}}})
                return {"data": {"resultList": result_list}}
            elif api == xy.DETAIL_API:
                iid = data["itemId"]
                t, sid = xy_item_meta[iid]
                return {"data": {
                    "itemDO": {
                        "title": t, "soldPrice": "88.50", "originalPrice": "199",
                        "imageInfos": [{"url": f"https://img.alicdn.com/seller_img_{iid}.jpg"}],
                        "desc": "个人闲置，成色很好，实拍如图", "area": "杭州",
                        "gmtCreate": 1735689600000,
                        "itemLabelExtList": [{"propertyText": "分类", "text": "居家日用"}],
                        "cpvLabels": [{"propertyName": "材质", "valueName": "陶瓷"}, {"propertyName": "成色", "valueName": "9成新"}],
                        "wantCnt": 4, "browseCnt": 300, "collectCnt": 2, "transportFee": "8",
                    },
                    "sellerDO": {"sellerId": sid, "nick": "闲置卖家" + sid[-3:], "city": "宁波"},
                }}
            elif api == xy.RATE_API:
                sid = data["ratedUid"]
                # 每个卖家只给 1 条评价：同卖家第 2 个商品若脚本不去重就会拿到相同 review_id！
                num = re.sub(r"\D", "", sid)[-6:] or "1"
                return {"data": {"cardList": [{"cardData": {
                    "rateId": f"RATE{num.zfill(6)}",
                    "feedback": "卖家发货快，东西不错",
                    "gmtCreate": "1735689600123",  # 毫秒时间戳字符串（测试日期/时间修复）
                    "praiseCount": 5, "rate": 1,
                    "pictCdnUrlList": [
                        "https://img.alicdn.com/buyer_real_pic.jpg",
                    ],
                    "raterUserNick": "买家甲", "ipAddress": "浙江",
                }}]}}
            raise RuntimeError("unexpected api " + api)

    xy.XianyuClient = MockXyClient
    cookie_file = os.path.join(tmp, "xy_state.json")
    json.dump({"cookies": [{"domain": ".goofish.com", "name": "_m_h5_tk", "value": "abc_123"}]}, open(cookie_file, "w"))

    xy_out = os.path.join(tmp, "xy_home.csv")
    # 第一次采 25 个
    sys.argv = ["xianyu_crawler.py", "--state", cookie_file, "--unit", "product", "--target-products", "25",
                "--category-profile", "home", "--keywords", "水杯,汤锅,四件套,收纳盒,枕头,毛毯,收纳箱,衣架",
                "--sleep", "2", "--out", xy_out]
    rc_xy1 = xy.main()
    assert rc_xy1 == 0, f"闲鱼首次 main 返回码异常: {rc_xy1}"
    xrows1 = check_rows_pass(xy_out, "xianyu", "home", 25)
    ids1 = [r["spu_id"] for r in xrows1]
    for r in xrows1:
        ex = json.loads(r["extra_json"])
        assert ex.get("seller_city") == "宁波", f"seller_city 未正确写入: {ex}"
        if r["product_attrs"] != "NA":
            assert isinstance(json.loads(r["product_attrs"]), dict)
        if r["review_date"] != "NA":
            assert re.match(r"^\d{4}-\d{2}-\d{2}$", r["review_date"]), f"review_date 格式错误: {r['review_date']}"
            assert r["review_time"] == "NA" or re.match(r"^\d{2}:\d{2}:\d{2}$", r["review_time"])

    # 第二次 --resume 续采到 45 个，验证旧 25 行一个不少！
    sys.argv = ["xianyu_crawler.py", "--state", cookie_file, "--unit", "product", "--target-products", "45",
                "--category-profile", "home", "--keywords", "水杯,汤锅,四件套,收纳盒,枕头,毛毯,收纳箱,衣架",
                "--sleep", "2", "--out", xy_out, "--resume"]
    rc_xy2 = xy.main()
    assert rc_xy2 == 0, f"闲鱼 resume main 返回码异常: {rc_xy2}"
    xrows2 = check_rows_pass(xy_out, "xianyu", "home", 45)
    ids2 = {r["spu_id"] for r in xrows2}
    assert set(ids1).issubset(ids2), "--resume 丢失了第一次采到的旧商品！"
    print(f"[PASS] 闲鱼 --unit product + 家居画像：首次 {len(xrows1)} -> --resume 续采 {len(xrows2)}（旧 25 个全部保留，无覆盖丢失，无同卖家 review_id 重复，卖家城市/日期/0重叠全达标）")

    # 第三次：不带 --resume / --overwrite 应拒绝覆盖退出码 4
    sys.argv = ["xianyu_crawler.py", "--state", cookie_file, "--unit", "product", "--target-products", "45",
                "--category-profile", "home", "--out", xy_out]
    got_code = None
    try:
        xy.main()
    except SystemExit as e:
        got_code = e.code
    assert got_code == 4, f"预期拒绝覆盖退出码 4，实际: {got_code}"
    print("[PASS] 闲鱼非空文件无 --resume/--overwrite 正确拒绝覆盖（退出码 4）")

    # 美妆画像在闲鱼也跑一轮 15 个做交叉验证
    beauty_out = os.path.join(tmp, "xy_beauty.csv")
    # 复用 MockXyClient，但让它只针对美妆词返回好/坏对应标题
    orig_call = MockXyClient.call
    def beauty_call(self, api, data, spm_cnt=""):
        if api == xy.SEARCH_API:
            res = orig_call(self, api, data, spm_cnt)
            # 把一半标题替换成美妆标题，一半替换为非美妆
            for j, entry in enumerate(res["data"]["resultList"]):
                iid = entry["data"]["item"]["main"]["exContent"]["itemId"]
                bt = GOOD_TITLES["beauty"][j % 4] if (j % 3 != 0) else BAD_TITLES["beauty"][j % 2]
                entry["data"]["item"]["main"]["exContent"]["title"] = bt
                xy_item_meta[iid] = (bt, xy_item_meta[iid][1])
            return res
        return orig_call(self, api, data, spm_cnt)
    MockXyClient.call = beauty_call
    sys.argv = ["xianyu_crawler.py", "--state", cookie_file, "--unit", "product", "--target-products", "15",
                "--category-profile", "beauty", "--out", beauty_out, "--sleep", "2"]
    rc_xyb = xy.main()
    assert rc_xyb == 0
    check_rows_pass(beauty_out, "xianyu", "beauty", 15)
    print("[PASS] 闲鱼 beauty 画像交叉验证通过（所有行严格属于美妆个护）")

    print("\n=== 全部三平台 Mock 商品模式离线测试全部通过 ===")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
