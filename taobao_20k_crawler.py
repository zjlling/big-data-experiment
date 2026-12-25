# -*- coding: utf-8 -*-
"""
淘宝「按商品计数」2 万条正式采集器（两阶段：先极速三核心保底，再滚动补详情与真实内嵌评论）
==========================================================================================
【本副本类别口径】默认 --category-profile winter_coat（冬装外套：羽绒服、棉服、派克服、冲锋衣、
毛呢/羊绒大衣、皮草皮衣、加厚/加绒冬装外套），严格过滤非冬装外套商品；38 列 FIELDS 字段与其余字段口径未改。
计数口径（铁律）：
- 主表每 1 行 = 1 个唯一商品（spu_id 全局唯一，行数 == 唯一 spu_id 数），目标 --target-products 20000。
- 三核心 100% 必须有：商品图（spu_image_urls / sku_image_urls）、商品描述（product_title 及 spu_desc/sku_desc）、商品价格（price 为正数）。
- truth_label 恒为 "NA"（爬取阶段绝不写真假标签）。

两阶段流水线：
- 阶段 1（discover）：在已登录的真实浏览器中访问淘宝搜索页，用 BeautifulSoup 解析商品卡片 DOM
  （id=item_id_<商品ID>），直接拿到商品 ID、标题、精确价格、商品原图 URL、店铺名、卖点标签。
  一旦主表唯一商品数达到 --target-products 立即原子落盘保底，多余候选写入备用池。
  【不调用任何 mtop 评论接口，不受 3次/62s 配额约束】。
- 阶段 2（enrich）：按安全导航限速逐个打开主表中商品的详情页，离线解析内嵌 hydration JSON
  与 rateVO（精选评论组件，自带真实 feedId / content / dateTime / media 买家秀图 / 用户昵称等级 / 已购规格）：
    * 原地 UPDATE 对应 spu_id 行的精确详情价格、SKU 图/主图、描述、店铺信息、发货地、规格参数；
    * 若 rateVO 有评论，取第 1 条有效评论写入主表（review_id=真实 feedId、评论正文、日期、买家秀图等），
      第 2 条有效评论追加写入副表 --extra-reviews-out（白赚真实评论，不占用主表商品数）；
    * 若商品已下架或详情页三核心缺失：保留该行原有有效三核心数据，并从备用候选池（必要时自动补充搜索）
      取出 1 个新商品补位（新商品阶段 2 直接采详情+评论），确保主表始终是 20,000 个有效商品。
    * 主表行数永远 <= 20000 且 spu_id 永不重复；补评论进度只增不减。

安全与风控纪律（绝不突破）：
- 全程 --mode browser + --attach-cdp 连接用户已登录的 Edge；不注入 Cookie 到新 profile、不用纯 Python mtop。
- 全局导航限速：任意两次页面跳转/翻页点击间隔 >= --search-sleep（阶段1，默认 12s）或 --detail-sleep（阶段2，默认 10s）秒；
  代码硬下限 SEARCH_MIN_SLEEP=8s、DETAIL_MIN_SLEEP=6s 不可调低（只能调高）。遵守用户“绝不改快导致账号风控”铁律。
- 命中滑块、punish、login 跳转、RGV587 / FAIL_SYS_USER_VALIDATE 等风控信号：立即原子保存主表/副表/断点状态，退出码 2 停机，
  绝不自动绕过验证码、绝不重试硬刚。人工在 Edge 窗口完成滑块/重新登录后，原命令加 --resume 续跑。
- 网络瞬时异常跳过该商品后续再试，不永久误判；连续异常 >= max_consecutive_errors（默认 15）视为全局网络/风控异常，停机退出码 2。
- 主表、副表、状态 JSON 全部 tmp + os.replace 原子写入，断电/中断不损坏文件；内置 SetThreadExecutionState 防止 Windows 休眠。
"""
import argparse
import csv
import json
import os
import random
import re
import sys
import time
import urllib.request
import urllib.parse

# 确保爬虫自身请求本机 CDP HTTP 接口时不走任何系统/环境代理
for _pk in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(_pk, None)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"
from datetime import datetime
from urllib.parse import quote, urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import taobao_crawler as tb  # 复用已验证的解析、清洗、哈希、限速与风控类
from category_profiles import CATEGORY_PROFILES, match_category_profile

NA = tb.NA
FIELDS = tb.FIELDS
parse_url_list = None  # 本地小工具

SEARCH_MIN_SLEEP = 12.0    # 搜索页导航/翻页硬下限（秒），默认 15s + 0~4s 随机抖动 + 每15页长休45~75s
DETAIL_MIN_SLEEP = 12.0    # 详情页导航硬下限（秒）。实测 8s 间隔约 20 个商品即触发淘宝踢登录，严禁调低；默认 15s
MAX_CONSECUTIVE_ERRORS = 15

# 统一中文一级商品大类（15 类 + 其他）；原始平台数字类目 ID 完整保留在 extra_json.category_id_raw
KEYWORD_TO_L1 = {
    "咖啡": "食品饮料", "咖啡豆": "食品饮料", "挂耳咖啡": "食品饮料", "茶叶": "食品饮料", "红茶": "食品饮料", "绿茶": "食品饮料",
    "普洱": "食品饮料", "乌龙茶": "食品饮料", "零食大礼包": "食品饮料", "坚果": "食品饮料", "巧克力": "食品饮料", "饼干": "食品饮料",
    "薯片": "食品饮料", "方便面": "食品饮料", "螺蛳粉": "食品饮料", "牛奶": "食品饮料", "酸奶": "食品饮料", "矿泉水": "食品饮料",
    "啤酒": "食品饮料", "红酒": "食品饮料", "白酒": "食品饮料", "果汁": "食品饮料", "可乐": "食品饮料", "气泡水": "食品饮料",
    "抽纸": "日用百货", "卷纸": "日用百货", "湿巾": "日用百货", "洗衣液": "日用百货", "洗衣粉": "日用百货", "消毒液": "日用百货",
    "洗洁精": "日用百货", "垃圾袋": "日用百货", "拖把": "日用百货", "扫把": "日用百货", "垃圾桶": "日用百货",
    "收纳箱": "家居生活", "收纳盒": "家居生活", "鞋架": "家居生活", "衣架": "家居生活", "置物架": "家居生活",
    "保温杯": "家居生活", "水杯": "家居生活", "马克杯": "家居生活", "陶瓷杯": "家居生活", "玻璃杯": "家居生活", "焖烧杯": "家居生活",
    "炒锅": "家居生活", "平底锅": "家居生活", "汤锅": "家居生活", "蒸锅": "家居生活", "不粘锅": "家居生活", "菜刀": "家居生活",
    "碗碟套装": "家居生活", "盘子": "家居生活", "筷子": "家居生活", "勺子": "家居生活", "饭盒": "家居生活",
    "四件套": "家居生活", "床单": "家居生活", "被套": "家居生活", "枕头": "家居生活", "被子": "家居生活", "凉席": "家居生活",
    "床垫": "家居生活", "窗帘": "家居生活", "地毯": "家居生活", "沙发垫": "家居生活", "抱枕": "家居生活",
    "连衣裙": "服装鞋包", "碎花连衣裙": "服装鞋包", "半身裙": "服装鞋包", "短裙": "服装鞋包", "毛衣": "服装鞋包", "针织衫": "服装鞋包",
    "卫衣": "服装鞋包", "T恤": "服装鞋包", "短袖T恤": "服装鞋包", "衬衫": "服装鞋包", "牛仔裤": "服装鞋包", "休闲裤": "服装鞋包",
    "外套": "服装鞋包", "风衣": "服装鞋包", "羽绒服": "服装鞋包", "棉服": "服装鞋包", "夹克": "服装鞋包", "防晒衣": "服装鞋包",
    "内衣": "服装鞋包", "文胸": "服装鞋包", "内裤": "服装鞋包", "袜子": "服装鞋包", "睡衣": "服装鞋包", "家居服": "服装鞋包",
    "运动鞋": "服装鞋包", "跑步鞋": "服装鞋包", "板鞋": "服装鞋包", "帆布鞋": "服装鞋包", "老爹鞋": "服装鞋包", "皮鞋": "服装鞋包",
    "高跟鞋": "服装鞋包", "凉鞋": "服装鞋包", "拖鞋": "服装鞋包", "双肩包": "服装鞋包", "单肩包": "服装鞋包", "斜挎包": "服装鞋包",
    "手提包": "服装鞋包", "拉杆箱": "服装鞋包", "行李箱": "服装鞋包", "书包": "服装鞋包", "帽子": "服装鞋包", "围巾": "服装鞋包",
    "口红": "美妆个护", "唇釉": "美妆个护", "唇膏": "美妆个护", "粉底液": "美妆个护", "气垫": "美妆个护", "面膜": "美妆个护",
    "洗面奶": "美妆个护", "洁面乳": "美妆个护", "爽肤水": "美妆个护", "乳液": "美妆个护", "面霜": "美妆个护", "精华液": "美妆个护",
    "防晒霜": "美妆个护", "防晒": "美妆个护", "身体乳": "美妆个护", "护手霜": "美妆个护", "沐浴露": "美妆个护", "洗发水": "美妆个护",
    "护发素": "美妆个护", "牙膏": "美妆个护", "牙刷": "美妆个护", "香水": "美妆个护", "眼影": "美妆个护", "腮红": "美妆个护",
    "纸尿裤": "母婴玩具", "拉拉裤": "母婴玩具", "尿不湿": "母婴玩具", "奶瓶": "母婴玩具", "婴儿连体衣": "母婴玩具", "童装": "母婴玩具",
    "积木": "母婴玩具", "乐高积木": "母婴玩具", "拼图": "母婴玩具", "毛绒玩具": "母婴玩具", "玩具车": "母婴玩具", "遥控车": "母婴玩具",
    "婴儿推车": "母婴玩具", "安全座椅": "母婴玩具",
    "瑜伽垫": "运动户外", "哑铃": "运动户外", "跳绳": "运动户外", "篮球": "运动户外", "足球": "运动户外", "羽毛球拍": "运动户外",
    "跑步机": "运动户外", "帐篷": "运动户外", "露营帐篷": "运动户外", "登山杖": "运动户外", "鱼竿": "运动户外", "滑板": "运动户外",
    "自行车": "运动户外", "骑行头盔": "运动户外",
    "手机壳": "3C数码", "iphone手机壳": "3C数码", "手机钢化膜": "3C数码", "充电宝": "3C数码", "数据线": "3C数码", "蓝牙耳机": "3C数码",
    "耳机": "3C数码", "蓝牙音箱": "3C数码", "鼠标": "3C数码", "键盘": "3C数码", "机械键盘": "3C数码", "笔记本电脑": "3C数码",
    "平板电脑": "3C数码", "智能手表": "3C数码", "智能手环": "3C数码", "相机": "3C数码", "无人机": "3C数码", "U盘": "3C数码", "路由器": "3C数码",
    "电视机": "家用电器", "冰箱": "家用电器", "洗衣机": "家用电器", "空调": "家用电器", "油烟机": "家用电器", "电饭煲": "家用电器",
    "空气炸锅": "家用电器", "微波炉": "家用电器", "电烤箱": "家用电器", "电水壶": "家用电器", "吹风机": "家用电器", "电吹风": "家用电器",
    "电动牙刷": "家用电器", "剃须刀": "家用电器", "吸尘器": "家用电器", "扫地机器人": "家用电器", "加湿器": "家用电器", "电风扇": "家用电器",
    "汽车脚垫": "汽车用品", "行车记录仪": "汽车用品", "玻璃水": "汽车用品", "雨刮器": "汽车用品", "机油": "汽车用品", "洗车液": "汽车用品",
    "车载充电器": "汽车用品", "车载香水": "汽车用品",
    "猫粮": "宠物园艺", "狗粮": "宠物园艺", "猫砂": "宠物园艺", "猫爬架": "宠物园艺", "猫玩具": "宠物园艺", "狗窝": "宠物园艺",
    "牵引绳": "宠物园艺", "鱼缸": "宠物园艺", "多肉": "宠物园艺", "花盆": "宠物园艺", "营养土": "宠物园艺",
    "中性笔": "图书文娱", "钢笔": "图书文娱", "笔记本": "图书文娱", "记事本": "图书文娱", "A4纸": "图书文娱", "文件夹": "图书文娱",
    "订书机": "图书文娱", "剪刀": "图书文娱", "吉他": "图书文娱", "尤克里里": "图书文娱", "古筝": "图书文娱",
    "项链": "珠宝配饰", "手链": "珠宝配饰", "手镯": "珠宝配饰", "戒指": "珠宝配饰", "耳钉": "珠宝配饰", "耳环": "珠宝配饰",
    "黄金": "珠宝配饰", "黄金项链": "珠宝配饰", "紫砂壶": "珠宝配饰", "茶具套装": "珠宝配饰",
    "血压计": "日用百货", "体温计": "日用百货", "口罩": "日用百货", "暖宝宝": "日用百货", "热水袋": "日用百货",
    "螺丝刀": "家装五金", "扳手": "家装五金", "电钻": "家装五金", "手电钻": "家装五金", "插座": "家装五金", "插排": "家装五金",
    "灯泡": "家装五金", "台灯": "家装五金", "锁具": "家装五金", "门锁": "家装五金",
}

CATEGORY_KEYWORD_RULES = [
    ("食品饮料", ["咖啡", "茶", "零食", "坚果", "巧克力", "饼干", "薯", "面", "米", "油", "酱", "牛奶", "酸奶", "奶", "果汁", "饮料", "水", "酒", "糖", "糕", "肉", "肠", "蛋", "粉"]),
    ("母婴玩具", ["婴儿", "宝宝", "新生儿", "纸尿裤", "尿不湿", "奶瓶", "母婴", "儿童玩具", "积木", "乐高", "拼图", "毛绒", "公仔", "玩偶", "芭比", "玩具", "手办", "盲盒", "童"]),
    ("宠物园艺", ["猫", "狗", "宠物", "犬", "鱼", "鱼缸", "水族", "多肉", "花盆", "花土", "营养土", "园艺", "花肥"]),
    ("汽车用品", ["汽车", "车载", "车充", "车用", "雨刮", "机油", "洗车", "车蜡", "轮胎", "后备箱"]),
    ("3C数码", ["手机壳", "手机膜", "钢化膜", "充电", "数据线", "耳机", "音箱", "鼠标", "键盘", "电脑", "笔记本", "平板", "iPad", "watch", "手环", "手表", "相机", "镜头", "无人机", "U盘", "硬盘", "内存", "路由", "WiFi", "wifi", "蓝牙", "支架"]),
    ("家用电器", ["电饭煲", "电压力锅", "空气炸锅", "烤箱", "微波炉", "电磁炉", "电水壶", "破壁机", "榨汁机", "豆浆机", "咖啡机", "吸尘器", "扫地机", "挂烫", "电熨斗", "风扇", "空调", "冰箱", "洗衣机", "电视", "取暖器", "加湿器", "净化器", "吹风机", "电吹风", "电动牙刷", "剃须刀", "理发器", "卷发棒"]),
    ("美妆个护", ["口红", "唇", "粉", "霜", "乳", "面膜", "洁面", "洗面奶", "卸妆", "防晒", "精华", "眼霜", "香水", "香薰", "洗发", "护发", "沐浴", "牙膏", "牙刷", "漱口", "美甲", "眼影", "睫毛", "眉笔", "腮红", "高光", "修容", "化妆", "卸妆", "染发"]),
    ("珠宝配饰", ["项链", "吊坠", "手链", "手镯", "手串", "佛珠", "菩提", "水晶", "玛瑙", "翡翠", "玉", "珍珠", "黄金", "足金", "戒指", "钻戒", "对戒", "耳钉", "耳环", "耳饰", "胸针", "紫砂", "茶具"]),
    ("服装鞋包", ["裙", "裤", "衣", "T恤", "t恤", "衫", "卫衣", "毛衣", "针织", "外套", "风衣", "大衣", "羽绒", "棉服", "夹克", "西装", "内衣", "文胸", "内裤", "袜", "睡衣", "家居服", "保暖", "鞋", "靴", "包", "箱", "拉杆", "皮带", "腰带", "帽", "围巾", "手套", "墨镜", "眼镜"]),
    ("运动户外", ["运动", "瑜伽", "健身", "哑铃", "杠铃", "跳绳", "篮球", "足球", "排球", "羽毛球", "网球", "乒乓球", "跑步", "筋膜", "护膝", "露营", "帐篷", "天幕", "睡袋", "户外", "登山", "徒步", "钓", "鱼竿", "滑板", "轮滑", "骑行", "泳衣", "泳镜", "泳帽"]),
    ("图书文娱", ["笔", "文具", "笔记本", "记事本", "手账", "手帐", "本子", "文件夹", "档案", "资料册", "纸", "订书", "打孔", "剪刀", "美工刀", "胶", "胶水", "胶带", "回形针", "长尾夹", "计算器", "尺子", "圆规", "打印", "硒鼓", "墨盒", "吉他", "钢琴", "小提琴", "古筝", "笛", "二胡", "口琴", "琴", "书"]),
    ("家装五金", ["螺丝", "扳手", "钳", "电钻", "电锤", "钻头", "万用表", "水平仪", "角磨", "切割", "锯", "玻璃胶", "结构胶", "热熔胶", "胶带", "插座", "插排", "插线板", "开关", "灯泡", "台灯", "落地灯", "吸顶灯", "灯带", "灯", "锁", "合页", "铰链", "滑轨", "拉手", "门铃", "猫眼", "水电"]),
    ("日用百货", ["纸", "湿巾", "洗衣", "清洁", "洗洁", "消毒", "垃圾袋", "拖把", "扫把", "垃圾桶", "保鲜", "口罩", "体温", "血压", "血糖", "暖宝宝", "热水袋", "电热毯", "蚊香", "驱蚊", "按摩", "泡脚", "足浴"]),
    ("家居生活", ["杯", "壶", "锅", "碗", "盘", "筷", "勺", "刀", "砧板", "饭盒", "保鲜盒", "收纳", "鞋架", "衣架", "置物架", "挂钩", "床", "被套", "床单", "枕", "被", "毯", "凉席", "窗帘", "地毯", "地垫", "沙发", "桌", "椅", "柜", "架", "镜"]),
]


def infer_l1_category(title, spu_desc="", kw=""):
    """综合来源搜索关键词与商品标题/描述推断统一中文一级大类（15 大类）。"""
    kw = (kw or "").strip()
    if kw:
        if kw in KEYWORD_TO_L1:
            return KEYWORD_TO_L1[kw]
        for k, v in KEYWORD_TO_L1.items():
            if len(k) >= 2 and (k in kw or kw in k):
                return v
    text = f"{kw} {title or ''} {spu_desc or ''}"
    for cat, words in CATEGORY_KEYWORD_RULES:
        for w in words:
            if w and w in text:
                return cat
    return "其他"

# 内置全品类搜索关键词库（覆盖服饰、美妆、食品、家居、家电、数码、母婴、运动、户外、汽车、宠物、文具、五金、饰品等）
DEFAULT_KEYWORDS = [
    # 食品冲调（14）
    "咖啡", "咖啡豆", "挂耳咖啡", "茶叶", "红茶", "绿茶", "普洱", "乌龙茶", "零食大礼包", "坚果", "巧克力", "饼干", "薯片", "方便面",
    "螺蛳粉", "米粉", "面粉", "大米", "食用油", "酱油", "醋", "辣椒酱", "火锅底料", "蜂蜜", "牛奶", "酸奶", "奶粉", "燕麦片", "芝麻糊", "果汁", "可乐", "气泡水", "矿泉水", "啤酒", "红酒", "白酒",
    # 家居清洁纸品（24）
    "抽纸", "卷纸", "湿巾", "洗衣液", "洗衣粉", "洗衣凝珠", "消毒液", "洗洁精", "油污清洁剂", "马桶清洁剂", "垃圾袋", "保鲜膜", "保鲜袋", "拖把", "扫把", "垃圾桶",
    "收纳箱", "收纳盒", "鞋架", "衣架", "晾衣架", "真空压缩袋", "挂钩", "置物架",
    # 厨房餐具水具（22）
    "保温杯", "水杯", "马克杯", "陶瓷杯", "玻璃杯", "咖啡杯", "随行杯", "焖烧杯", "炒锅", "平底锅", "汤锅", "蒸锅", "不粘锅", "菜刀", "砧板", "锅铲",
    "碗碟套装", "盘子", "筷子", "勺子", "饭盒", "便当盒",
    # 大家电小家电（26）
    "电饭煲", "电压力锅", "空气炸锅", "电烤箱", "微波炉", "电磁炉", "电水壶", "养生壶", "破壁机", "榨汁机", "豆浆机", "咖啡机", "面包机", "早餐机", "电饼铛", "酸奶机",
    "吸尘器", "扫地机器人", "除螨仪", "挂烫机", "电熨斗", "电风扇", "空调扇", "取暖器", "加湿器", "空气净化器",
    "电吹风", "吹风机", "电动牙刷", "冲牙器", "剃须刀", "理发器", "卷发棒", "直发器",
    # 大家电（10）
    "电视机", "冰箱", "洗衣机", "空调", "油烟机", "燃气灶", "热水器", "洗碗机", "消毒柜", "净水器",
    # 家纺床品家具家装（26）
    "四件套", "床单", "被套", "枕头", "记忆棉枕", "乳胶枕", "被子", "夏凉被", "毛毯", "凉席", "床垫", "床笠",
    "窗帘", "遮光窗帘", "地毯", "地垫", "门垫", "沙发垫", "抱枕", "靠垫", "坐垫", "桌布", "桌旗", "台布",
    "台灯", "护眼台灯", "落地灯", "吸顶灯", "小夜灯", "灯泡", "led灯带", "感应灯", "插座", "插排", "插线板", "开关面板", "转换插头",
    "书桌", "电脑桌", "餐桌", "茶几", "床头柜", "鞋柜", "衣柜", "书架", "置物柜", "折叠椅", "人体工学椅", "办公椅", "懒人沙发", "化妆镜", "穿衣镜", "穿衣镜全身", "全身镜",
    # 3C数码（30）
    "手机壳", "iphone手机壳", "手机钢化膜", "手机贴膜", "手机支架", "车载手机支架", "充电宝", "移动电源", "数据线", "充电头", "快充充电器", "无线充电器",
    "蓝牙耳机", "无线耳机", "头戴式耳机", "有线耳机", "降噪耳机", "蓝牙音箱", "小音箱", "麦克风", "直播麦克风", "声卡", "录音笔", "MP3",
    "鼠标", "无线鼠标", "键盘", "机械键盘", "游戏键盘", "鼠标垫", "键盘膜", "电脑包", "内胆包", "笔记本电脑支架", "散热支架", "显示器支架",
    "U盘", "移动硬盘", "固态硬盘", "内存卡", "读卡器", "扩展坞", "转换器", "HDMI线", "网线", "路由器", "随身wifi", "交换机",
    "平板电脑", "iPad保护壳", "平板保护套", "手写笔", "电容笔", "触控笔", "键盘保护套", "笔记本电脑", "游戏本", "轻薄本",
    "智能手表", "智能手环", "运动手环", "儿童电话手表", "电子手表", "石英表", "机械表", "手表带",
    "相机", "微单相机", "数码相机", "拍立得", "拍立得相纸", "相机包", "镜头", "三脚架", "相机云台", "稳定器", "无人机", "运动相机", "SD卡", "闪光灯", "补光灯", "反光板",
    # 女装男装（36）
    "连衣裙", "碎花连衣裙", "半身裙", "短裙", "百褶裙", "A字裙", "包臀裙", "吊带裙", "长裙", "毛衣", "针织衫", "开衫", "卫衣", "帽衫", "T恤", "短袖T恤", "长袖T恤",
    "衬衫", "白衬衫", "雪纺衫", "蕾丝上衣", "打底衫", "吊带背心", "背心", "牛仔裤", "阔腿裤", "直筒裤", "休闲裤", "运动裤", "卫裤", "鲨鱼裤", "打底裤", "短裤", "工装裤",
    "外套", "风衣", "大衣", "毛呢大衣", "羽绒服", "棉服", "棉袄", "夹克", "牛仔外套", "西装外套", "皮衣", "棒球服", "冲锋衣", "防晒衣", "马甲",
    "内衣", "文胸", "无钢圈内衣", "内裤", "女士内裤", "男士内裤", "平角裤", "三角裤", "袜子", "船袜", "中筒袜", "长袜", "丝袜", "连裤袜", "打底裤袜",
    "睡衣", "家居服", "睡裙", "睡袍", "情侣睡衣", "保暖内衣", "秋衣秋裤", "打底保暖",
    "男装夹克", "男士卫衣", "男士衬衫", "polo衫", "男士西裤", "男士休闲裤", "男士牛仔裤", "男士短裤", "男士羽绒服", "男士棉衣",
    "大码女装", "妈妈装", "中老年女装", "中老年男装", "爸爸装", "情侣装", "汉服", "汉服女", "新中式女装", "国风连衣裙", "旗袍", "改良旗袍",
    # 鞋靴箱包配饰（32）
    "运动鞋", "跑步鞋", "休闲鞋", "板鞋", "小白鞋", "帆布鞋", "老爹鞋", "厚底鞋", "增高鞋", "健步鞋", "网面鞋", "一脚蹬",
    "皮鞋", "商务皮鞋", "乐福鞋", "马丁靴", "短靴", "长靴", "雪地靴", "切尔西靴", "骑士靴", "高跟鞋", "单鞋", "平底鞋", "尖头鞋", "玛丽珍鞋", "芭蕾舞鞋",
    "凉鞋", "沙滩鞋", "洞洞鞋", "拖鞋", "凉拖鞋", "棉拖鞋", "家居拖鞋", "人字拖",
    "双肩包", "单肩包", "斜挎包", "手提包", "托特包", "腋下包", "链条包", "帆布包", "水桶包", "钱包", "卡包", "零钱包", "手拿包",
    "拉杆箱", "行李箱", "登机箱", "旅行箱", "密码箱", "旅行包", "健身包", "电脑双肩包", "书包", "学生书包", "小学生书包", "儿童书包",
    "腰带", "皮带", "男士皮带", "女士腰带", "帆布腰带", "围巾", "羊绒围巾", "丝巾", "披肩", "帽子", "棒球帽", "鸭舌帽", "渔夫帽", "贝雷帽", "针织帽", "毛线帽", "遮阳帽", "草帽",
    "手套", "保暖手套", "触屏手套", "耳罩", "耳暖", "墨镜", "太阳镜", "偏光镜", "近视眼镜框", "防蓝光眼镜", "老花镜",
    # 美妆个护（30）
    "口红", "唇釉", "唇膏", "润唇膏", "唇泥", "粉底液", "气垫", "BB霜", "隔离霜", "妆前乳", "散粉", "定妆粉", "粉饼", "遮瑕", "遮瑕膏", "腮红", "高光", "修容",
    "眼影", "眼影盘", "眼线笔", "睫毛膏", "眉笔", "眉粉", "染眉膏", "睫毛夹", "假睫毛", "化妆刷", "美妆蛋", "粉扑", "化妆包",
    "卸妆水", "卸妆油", "卸妆膏", "洗面奶", "洁面乳", "氨基酸洗面奶", "爽肤水", "化妆水", "精华水", "乳液", "面霜", "精华", "精华液", "眼霜", "颈霜",
    "面膜", "补水面膜", "涂抹面膜", "泥膜", "睡眠面膜", "芦荟胶", "防晒", "防晒霜", "防晒喷雾", "身体乳", "护手霜", "手膜", "足膜", "磨砂膏", "沐浴露", "沐浴乳",
    "洗发水", "洗头水", "护发素", "发膜", "护发精油", "免洗喷雾", "干发喷雾", "弹力素", "发蜡", "发泥", "定型喷雾", "染发剂", "染发膏",
    "牙膏", "牙刷", "电动牙刷头", "漱口水", "牙线", "牙线棒", "冲牙器喷头", "口气清新剂",
    "香水", "女士香水", "男士香水", "香薰", "香薰蜡烛", "无火香薰", "精油", "车载香薰",
    "美甲", "指甲油", "美甲贴片", "穿戴甲", "甲油胶", "美容仪", "洁面仪", "脱毛仪", "刮痧板", "卷发器", "刘海卷", "发圈", "发夹", "鲨鱼夹", "头绳", "发箍", "发带",
    # 母婴玩具（26）
    "纸尿裤", "拉拉裤", "尿不湿", "婴儿湿巾", "婴儿纸巾", "棉柔巾", "口水巾", "婴儿围兜", "隔尿垫", "婴儿抱被", "睡袋", "婴儿睡袋", "防惊跳睡袋",
    "婴儿连体衣", "新生儿衣服", "婴儿衣服", "宝宝爬服", "儿童内衣", "儿童睡衣", "儿童内裤", "儿童袜子", "童鞋", "学步鞋", "儿童运动鞋", "儿童凉鞋",
    "奶瓶", "玻璃奶瓶", "PPSU奶瓶", "奶嘴", "奶瓶刷", "奶瓶清洗剂", "吸奶器", "储奶袋", "温奶器", "调奶器", "辅食机", "婴儿辅食碗", "儿童餐具", "宝宝餐椅",
    "婴儿推车", "遛娃神器", "安全座椅", "儿童安全座椅", "婴儿床", "儿童床", "尿布台", "儿童衣柜", "婴儿浴盆", "宝宝洗澡盆", "水温计", "婴儿理发器", "指甲剪套装",
    "积木", "乐高积木", "大颗粒积木", "拼图", "儿童拼图", "磁力片", "磁力棒", "雪花片", "串串珠", "鲁班锁", "魔方", "华容道",
    "毛绒玩具", "公仔", "玩偶", "泰迪熊", "布娃娃", "抱枕公仔", "芭比娃娃", "洋娃娃", "过家家玩具", "厨房玩具", "医生玩具", "收银机玩具",
    "玩具车", "遥控车", "合金车模型", "回力车", "挖掘机玩具", "工程车玩具", "火车轨道玩具", "托马斯小火车", "变形金刚", "高达模型", "手办", "盲盒", "泡泡玛特",
    "水枪", "泡泡机", "儿童泡泡枪", "沙滩玩具", "戏水玩具", "儿童滑梯", "室内滑梯", "儿童秋千", "蹦床", "海洋球", "帐篷玩具", "儿童帐篷",
    # 运动户外（26）
    "瑜伽垫", "瑜伽砖", "瑜伽球", "瑜伽服", "瑜伽裤", "运动内衣", "运动文胸", "健身服", "速干衣", "速干裤", "运动套装", "暴汗服",
    "哑铃", "杠铃", "壶铃", "弹力带", "阻力带", "拉力绳", "握力器", "臂力器", "健腹轮", "俯卧撑支架", "引体向上器", "单杠", "跳绳", "无绳跳绳", "计数跳绳",
    "篮球", "篮球鞋", "篮球服", "足球", "足球鞋", "足球袜", "护腿板", "排球", "气排球", "羽毛球拍", "羽毛球", "羽毛球包", "羽毛球鞋", "网球拍", "网球", "乒乓球拍", "乒乓球",
    "跑步机", "动感单车", "椭圆机", "划船机", "踏步机", "健身车", "筋膜枪", "按摩枪", "泡沫轴", "按摩滚轮", "护膝", "护腕", "护腰", "护踝", "运动护具",
    "帐篷", "户外帐篷", "露营帐篷", "天幕", "睡袋", "防潮垫", "野餐垫", "充气床垫", "折叠桌椅", "露营桌椅", "户外折叠椅", "月亮椅", "克米特椅",
    "登山杖", "登山包", "徒步鞋", "登山鞋", "越野跑鞋", "头灯", "手电筒", "强光手电", "户外水壶", "保温杯户外", "卡式炉", "户外炉具", "气罐", "烧烤架", "烧烤炉", "炭火",
    "鱼竿", "钓竿", "路亚竿", "鱼线", "鱼钩", "鱼漂", "鱼饵", "钓箱", "钓椅", "抄网", "鱼护", "渔具包", "鱼线轮", "纺车轮",
    "滑板", "滑板车", "儿童滑板车", "轮滑鞋", "溜冰鞋", "滑冰护具", "轮滑护具", "平衡车", "电动滑板车", "自行车", "山地车", "公路车", "折叠自行车", "儿童自行车", "自行车头盔", "骑行头盔", "骑行手套", "骑行服",
    # 汽车用品（20）
    "汽车脚垫", "全包围脚垫", "后备箱垫", "后备箱收纳箱", "车载收纳箱", "车载储物箱", "座椅缝隙收纳盒", "车载挂钩", "车载垃圾桶", "车载纸巾盒",
    "汽车座套", "汽车坐垫", "四季坐垫", "冰丝坐垫", "方向盘套", "真皮方向盘套", "汽车头枕", "护颈枕", "汽车腰靠", "腰靠垫",
    "车载充电器", "车充", "点烟器转换器", "车载逆变器", "充气泵", "车载充气泵", "胎压监测", "搭电线", "电瓶充电器", "应急启动电源",
    "行车记录仪", "停车监控", "倒车影像", "车载导航仪", "HUD抬头显示", "车载吸尘器", "车载空气净化器", "车载冰箱", "车载风扇", "遮阳挡", "汽车遮阳伞", "车窗遮阳帘", "车衣", "车罩", "车罩防雨防晒",
    "玻璃水", "雨刮水", "雨刮器", "雨刷片", "机油", "机油滤芯", "空气滤芯", "空调滤芯", "燃油宝", "刹车油", "防冻液", "冷却液", "变速箱油",
    "洗车液", "洗车水蜡", "洗车毛巾", "擦车巾", "洗车海绵", "洗车拖把", "高压水枪", "家用洗车机", "车蜡", "镀膜剂", "表板蜡", "内饰清洗剂", "除胶剂", "柏油清洗剂", "划痕蜡", "补漆笔",
    "汽车香水", "车载香水", "汽车挂件", "临时停车牌", "挪车电话牌", "静电贴", "实习车贴", "反光贴", "防撞条", "门碗贴",
    # 宠物园艺（18）
    "猫粮", "幼猫粮", "成猫粮", "冻干猫粮", "烘焙猫粮", "猫罐头", "猫条", "猫零食", "冻干零食", "猫冻干", "猫草", "化毛膏", "营养膏",
    "狗粮", "幼犬粮", "成犬粮", "泰迪狗粮", "金毛狗粮", "狗罐头", "狗零食", "磨牙棒", "狗咬胶", "宠物火腿肠",
    "猫砂", "豆腐猫砂", "膨润土猫砂", "混合猫砂", "猫砂盆", "全封闭猫砂盆", "猫砂铲", "猫包", "猫背包", "航空箱", "宠物外出包",
    "猫爬架", "猫抓板", "猫抓柱", "猫窝", "猫房子", "猫玩具", "逗猫棒", "激光笔", "猫转盘", "漏食球", "自动喂食器", "宠物饮水机",
    "狗窝", "狗垫子", "狗笼", "狗厕所", "尿垫", "宠物尿垫", "牵引绳", "狗绳", "胸背带", "项圈", "狗牌", "宠物玩具", "咬咬球", "飞盘",
    "宠物沐浴露", "狗狗沐浴露", "猫咪沐浴露", "宠物洗发水", "宠物护毛素", "宠物梳", "排梳", "针梳", "宠物指甲剪", "宠物磨甲器", "宠物剃毛器", "电推剪",
    "鱼缸", "水族箱", "桌面鱼缸", "小鱼缸", "生态鱼缸", "过滤器", "鱼缸过滤器", "增氧泵", "氧气泵", "鱼缸灯", "加热棒", "水温计", "温度计", "鱼食", "鱼饲料", "金鱼饲料", "热带鱼饲料",
    "多肉", "多肉植物", "多肉花盆", "花盆", "陶瓷花盆", "塑料花盆", "加仑盆", "青山盆", "育苗盆", "营养土", "花土", "多肉土", "泥炭土", "椰砖", "珍珠岩", "蛭石", "陶粒", "有机肥", "复合肥", "营养液", "花肥", "磷酸二氢钾", "浇花水壶", "喷壶", "园艺工具", "铲子套装", "修枝剪", "园艺剪刀", "花盆托盘",
    # 文具办公图书（24）
    "中性笔", "签字笔", "水笔", "圆珠笔", "按动笔", "速干笔", "学生用笔", "笔芯", "中性笔芯", "替芯", "钢笔", "钢笔礼盒", "墨囊", "墨水", "马克笔", "水彩笔", "彩色铅笔", "彩铅", "油画棒", "蜡笔", "丙烯马克笔", "荧光笔", "荧光标记笔", "记号笔", "白板笔", "勾线笔", "针管笔", "高光笔", "金属笔",
    "铅笔", "自动铅笔", "铅笔芯", "橡皮", "橡皮擦", "卷笔刀", "削笔器", "削笔机", "文具盒", "铅笔盒", "笔袋", "笔筒", "文具收纳",
    "笔记本", "记事本", "手账本", "手帐本", "活页本", "线圈本", "作业本", "练习本", "错题本", "英语本", "田字格本", "生字本", "草稿本", "草稿纸", "便签本", "便利贴", "N次贴", "标签纸",
    "文件夹", "资料册", "档案盒", "文件袋", "拉链袋", "透明文件袋", "风琴包", "试卷收纳袋", "A4纸", "复印纸", "打印纸", "彩色打印纸", "卡纸", "牛皮纸", "不干胶标签",
    "订书机", "订书钉", "订书针", "起钉器", "打孔器", "打孔钳", "剪刀", "美工刀", "裁纸刀", "刻刀", "固体胶", "胶水", "液体胶", "双面胶", "透明胶带", "封箱胶带", "美纹纸胶带", "和纸胶带", "点点胶", "回形针", "长尾夹", "燕尾夹", "票夹", "图钉", "大头针",
    "计算器", "科学计算器", "财务计算器", "卷尺", "直尺", "三角尺", "量角器", "尺子套装", "圆规", "圆规套装", "橡皮筋", "放大镜", "显微镜儿童", "望远镜", "地球仪",
    "打印机", "家用打印机", "喷墨打印机", "激光打印机", "打印机墨盒", "硒鼓", "碳粉", "墨盒", "针式打印机", "标签打印机", "错题打印机", "照片打印机", "塑封机", "过塑机", "切纸刀", "装订机",
    # 五金工具电工（16）
    "螺丝刀", "螺丝刀套装", "十字螺丝刀", "一字螺丝刀", "梅花螺丝刀", "精密螺丝刀", "电动螺丝刀", "充电螺丝刀", "电钻", "手电钻", "冲击钻", "电锤", "手枪钻", "钻头套装", "麻花钻头",
    "扳手", "活动扳手", "开口扳手", "梅花扳手", "内六角扳手", "套筒扳手", "棘轮扳手", "扭矩扳手", "管钳", "钳子", "尖嘴钳", "斜口钳", "钢丝钳", "剥线钳", "压线钳", "老虎钳", "万用表", "数字万用表", "电笔", "测电笔", "水平仪", "激光水平仪", "卷尺5米", "卷尺3米", "钢卷尺", "角磨机", "切割机", "云石机", "电锯", "手锯", "锯条", "壁纸刀", "美工刀片", "玻璃胶", "玻璃胶枪", "结构胶", "发泡胶", "免钉胶", "热熔胶枪", "热熔胶棒", "502胶水", "AB胶", "环氧树脂胶", "防水胶带", "绝缘胶布", "电工胶布", "生料带",
    "膨胀螺丝", "螺丝螺母", "自攻螺丝", "螺栓", "螺母", "垫片", "弹簧垫片", "合页", "铰链", "滑轨", "抽屉滑轨", "导轨", "拉手", "柜门拉手", "门把手", "门锁", "指纹锁", "密码锁", "挂锁", "链条锁", "U型锁", "自行车锁", "密码挂锁", "门吸", "闭门器", "防盗链", "猫眼", "门镜", "门铃", "无线门铃", "可视门铃",
    # 珠宝手表文玩（14）
    "项链", "锁骨链", "吊坠项链", "银项链", "金项链", "珍珠项链", "毛衣链", "情侣项链", "手链", "手镯", "银手镯", "玉手镯", "手串", "佛珠手串", "菩提手串", "星月菩提", "金刚菩提", "小叶紫檀", "黄花梨", "沉香手串", "蜜蜡", "琥珀", "南红", "绿松石", "青金石", "石榴石", "草莓晶", "粉晶", "紫水晶", "黄水晶", "白水晶", "黑曜石",
    "戒指", "情侣戒指", "对戒", "钻戒", "求婚戒指", "银戒指", "素圈戒指", "尾戒", "耳钉", "银耳钉", "耳饰", "耳环", "长款耳环", "耳坠", "耳圈", "耳夹", "无耳洞耳夹", "胸针", "胸花", "别针",
    "黄金", "黄金项链", "黄金手链", "黄金戒指", "黄金耳钉", "足金吊坠", "转运珠", "本命年红绳", "红绳手链", "貔貅手链", "朱砂手串", "银饰", "925银项链", "925银耳钉", "钛钢项链", "莫桑石", "珍珠耳钉", "淡水珍珠", "巴洛克珍珠",
    "文玩核桃", "橄榄核", "猴头手串", "百香籽", "椰蒂", "文玩手串", "紫砂壶", "紫砂杯", "盖碗", "茶壶", "茶杯", "主人杯", "品茗杯", "公道杯", "茶海", "茶漏", "茶宠", "茶盘", "茶台", "茶则", "茶道六君子", "茶具套装", "功夫茶具", "陶瓷茶具", "玻璃茶具", "煮茶壶", "电陶炉",
    # 成人情趣/医疗辅具转为普通健康器械与日用百货补充（25）
    "血压计", "电子血压计", "血糖仪", "血糖试纸", "体温计", "电子体温计", "额温枪", "耳温枪", "体温枪", "血氧仪", "指夹血氧仪", "雾化器", "制氧机", "呼吸机", "轮椅", "拐杖", "助行器", "坐便椅", "护理床", "防褥疮气垫", "护腰带", "腰椎牵引器", "颈椎牵引器", "按摩仪", "颈椎按摩仪", "颈部按摩仪", "腰部按摩器", "腰椎按摩仪", "背部按摩器", "足底按摩器", "足疗机", "足浴盆", "泡脚桶", "按摩足浴盆", "头部按摩器", "眼部按摩仪", "护眼仪", "蒸汽眼罩", "暖宝宝", "暖贴", "发热贴", "暖手宝", "充电暖手宝", "热水袋", "充电热水袋", "电热毯", "水暖毯", "电热暖水袋",
    "口罩", "医用口罩", "N95口罩", "KN95口罩", "一次性口罩", "儿童口罩", "防晒口罩", "冰丝口罩", "面罩", "防护面罩", "护目镜", "游泳镜", "泳镜", "泳帽", "泳衣", "比基尼", "分体泳衣", "连体泳衣", "泡温泉泳衣",
    # 乐器与影音周边（18）
    "吉他", "民谣吉他", "木吉他", "古典吉他", "电吉他", "尤克里里", "吉他弦", "吉他拨片", "吉他调音器", "吉他变调夹", "吉他背带", "吉他包", "吉他架", "吉他谱架", "钢琴", "电钢琴", "电子琴", "手卷钢琴", "钢琴琴键贴", "钢琴脚踏板", "钢琴书", "琴谱", "小提琴", "中提琴", "大提琴", "小提琴弓", "松香", "小提琴弦", "二胡", "二胡弦", "二胡弓", "古筝", "古筝指甲", "古筝胶布", "古筝弦", "古筝架子", "琵琶", "竹笛", "笛子", "笛膜", "箫", "洞箫", "葫芦丝", "巴乌", "陶笛", "口琴", "布鲁斯口琴", "半音阶口琴", "复音口琴", "口风琴", "萨克斯", "长笛", "单簧管", "黑管", "架子鼓", "电子鼓", "非洲鼓", "手鼓", "卡宏鼓", "箱鼓", "沙锤", "沙蛋", "三角铁", "铃鼓", "碰铃", "木琴", "八音琴", "拇指琴", "卡林巴", "尤克里里包", "乐器包", "乐器调音器", "节拍器", "谱架", "谱台", "谱夹", "乐器支架", "耳机监听", "监听耳机", "声卡套装", "电容麦克风", "动圈麦克风", "无线麦克风", "话筒支架", "麦克风支架", "防震架", "防喷罩", "隔音罩", "录音棚隔音",
    # 母婴洗护/更多垂类补充（18）
    "婴儿洗衣液", "宝宝洗衣液", "儿童洗衣液", "婴儿洗发沐浴露", "宝宝沐浴露", "婴儿洗发水", "婴儿润肤霜", "宝宝面霜", "儿童面霜", "婴儿身体乳", "宝宝身体乳", "婴儿护臀膏", "护臀霜", "婴儿爽身粉", "痱子粉", "桃子水", "驱蚊液", "驱蚊喷雾", "驱蚊贴", "电蚊香液", "蚊香液", "蚊香片", "蚊帐", "婴儿蚊帐", "儿童蚊帐", "蒙古包蚊帐", "免安装蚊帐",
]


def _clean_search_img(url):
    if not url:
        return None
    u = url.strip()
    if u.startswith("//"):
        u = "https:" + u
    # 搜索页缩略图后缀如 _460x460q90.jpg_.webp，剥离后为原图 URL（已实测 HEAD 200）
    u2 = re.sub(r"_\d+x\d+[^.]*\.(jpg|png|webp)(_.webp)?$", "", u, flags=re.I)
    if u2.endswith("_.webp"):
        u2 = u2[:-7]
    return u2 if u2.startswith("http") else None


def parse_search_cards(html):
    """从淘宝搜索页 HTML 解析商品卡片，返回 [{spu_id, title, price, img, shop, desc_tags, is_ad}]。"""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    out, seen = [], set()
    for a in soup.select('a[id^="item_id_"]'):
        aid = a.get("id") or ""
        m = re.search(r"item_id_(\d+)", aid) or re.search(r"[?&]id=(\d+)", a.get("href") or "")
        if not m:
            continue
        iid = m.group(1)
        if iid in seen:
            continue
        t_el = a.select_one('div[class^="title--"]') or a.select_one('[class*="title--"]')
        title = (t_el.get_text(strip=True) if t_el else "").strip()
        pi = a.select_one('div[class^="priceInt--"]')
        pf = a.select_one('div[class^="priceFloat--"]')
        if pi:
            price_txt = (pi.get_text(strip=True) + (pf.get_text(strip=True) if pf else "")).replace(",", "")
        else:
            pw = a.select_one('div[class^="innerPriceWrapper--"]') or a.select_one('[class*="priceWrapper--"]')
            price_txt = pw.get_text("", strip=True) if pw else ""
        pm = re.search(r"(\d+(?:\.\d+)?)", price_txt)
        price = tb.norm_price(pm.group(1)) if pm else NA
        img_el = a.select_one('img[class^="mainPic--"]') or a.select_one('img[class^="mainImg--"]')
        img = _clean_search_img(img_el.get("src") if img_el else None)
        shop_el = a.select_one('[class^="shopNameText--"]')
        shop = (shop_el.get_text(strip=True) if shop_el else "").strip() or NA
        descs = []
        for de in a.select('div[class^="descBox--"]'):
            t = de.get_text(strip=True)
            if t and t not in descs:
                descs.append(t)
        is_ad = bool(a.select_one('img[class^="mainP4pPic--"]'))
        sales_el = a.select_one('[class^="realSales--"]')
        pay_count_text = sales_el.get_text(strip=True) if sales_el else NA
        shop_tags = []
        for se in a.select('[class^="shopTagText--"]'):
            st = se.get_text(strip=True)
            if st and st not in shop_tags:
                shop_tags.append(st)
        promo_tags = []
        for pe in a.select('[class^="innerkillText--"]'):
            pt = pe.get_text(strip=True)
            if pt and pt not in promo_tags:
                promo_tags.append(pt)
        pdesc_el = a.select_one('[class^="priceDesc--"]')
        price_desc = pdesc_el.get_text(strip=True) if pdesc_el else NA
        if not title or price in (NA, None, "") or not img:
            continue
        seen.add(iid)
        out.append({
            "spu_id": iid, "title": title, "price": price, "img": img,
            "shop": shop, "desc_tags": descs, "is_ad": is_ad,
            "pay_count_text": pay_count_text or NA,
            "shop_tags": shop_tags, "promo_tags": promo_tags, "price_desc": price_desc or NA,
        })
    return out


def search_row(it, keyword, page_no, crawl_time, category_name=None, sub_category=None, profile_key=""):
    """列表页商品 -> 38 列商品行（评论字段如实为 NA / []，等阶段 2 原地补齐）。
    指定 category_name（单一类别模式）时，category 固定写该分工类别名（如 美妆个护），
    原始平台类目ID写 extra_json.category_id_raw，一级大类写 extra_json.category_l1，子类写 extra_json.sub_category。
    """
    imgs = [it["img"]]
    tags = it.get("desc_tags") or []
    spu_desc = it["title"] if not tags else f"{it['title']} | 卖点：{'、'.join(tags)}"
    prof = CATEGORY_PROFILES.get(profile_key) if profile_key else None
    l1_cat = prof["l1"] if prof else infer_l1_category(it["title"], spu_desc, kw=keyword)
    if category_name:
        sub_now = sub_category or (match_category_profile(it["title"], spu_desc, profile_key) if profile_key else None)
        cat_val = category_name
    else:
        sub_now = None
        cat_val = l1_cat
    r = {k: NA for k in FIELDS}
    r.update({
        "platform": "taobao",
        "record_id": f"tb_item_{it['spu_id']}",
        "crawl_time": crawl_time,
        "product_url": f"https://item.taobao.com/item.htm?id={it['spu_id']}",
        "spu_id": str(it["spu_id"]),
        "category": cat_val,
        "product_title": it["title"],
        "price": it["price"],
        "product_attrs": tb.as_json({"search_tags": tags}) if tags else NA,
        "sku_desc": "、".join(tags)[:500] if tags else it["title"],
        "spu_desc": spu_desc[:1500],
        "sku_image_urls": tb.as_json(imgs),
        "spu_image_urls": tb.as_json(imgs),
        "shop_name": it.get("shop") or NA,
        "review_image_urls": "[]",
        "review_like_count": "0",
        "truth_label": NA,
        "extra_json": tb.as_json({
            "item_discovery_source": "taobao_search_card",
            "search_keyword": keyword,
            "source_keyword": keyword,
            "search_page": page_no,
            "search_tags": tags,
            "is_search_ad": bool(it.get("is_ad")),
            "pay_count_text": it.get("pay_count_text") or NA,
            "shop_tags": it.get("shop_tags") or [],
            "promo_tags": it.get("promo_tags") or [],
            "price_desc": it.get("price_desc") or NA,
            "search_price": it["price"],
            "category_id_raw": NA,
            "category_l1": l1_cat,
            "sub_category": sub_now if sub_now else NA,
            "target_category_profile": profile_key or NA,
            "detail_enriched": False,
        }),
    })
    return r


def parse_ratevo_items(meta_html_res, spu_images_set):
    """从内嵌 hydration res 的 componentsVO.rateVO 提取真实评论列表与扩展统计。"""
    cvo = (meta_html_res or {}).get("componentsVO") or {}
    rv = cvo.get("rateVO") or {}
    keywords = []
    for k in (rv.get("keywords") or []):
        if isinstance(k, dict) and k.get("title"):
            keywords.append({"title": str(k["title"]), "count": str(k.get("count", ""))})
    fav = rv.get("favorableRate") or {}
    fav_txt = fav.get("rateText") if isinstance(fav, dict) else None
    total_cnt = rv.get("totalCount")

    items_out = []
    for it in (rv.get("group") or {}).get("items") or []:
        if not isinstance(it, dict):
            continue
        fid = str(it.get("feedId") or "").strip()
        content = (it.get("content") or "").strip()
        if not fid or not content:
            continue
        media_urls = []
        for m in (it.get("media") or []):
            if isinstance(m, dict) and m.get("imageUrl"):
                u = tb.norm_img(m["imageUrl"])
                if u != NA and u not in spu_images_set and u not in media_urls:
                    media_urls.append(u)
        sku_txt = (it.get("skuInfo") or "").strip()
        if sku_txt.startswith("已购"):
            sku_txt = sku_txt[2:].strip()
        unick = (it.get("userName") or "").strip() or NA
        items_out.append({
            "review_id": fid,
            "review_text": content,
            "review_date": tb.norm_date(it.get("dateTime") or ""),
            "review_time": NA,  # rateVO 仅精确到日，绝不伪造时分秒
            "review_image_urls": tb.as_json(media_urls) if media_urls else "[]",
            "sku_desc": sku_txt or NA,
            "user_id": tb.pseudo_id("nick:" + unick) if unick != NA else NA,
            "user_nick": unick,
            "user_level": str(it.get("memberLevel")) if it.get("memberLevel") not in (None, "") else NA,
            "_extra": {
                "user_id_basis": "rateVO_userName_hashed",
                "review_source": "detail_page_rateVO_featured",
                "create_time_interval": it.get("createTimeInterval"),
                "ratevo_keywords": keywords,
                "favorable_rate_text": fav_txt,
            },
        })
    return items_out, {"ratevo_keywords": keywords, "favorable_rate_text": fav_txt, "ratevo_total_count": total_cnt}


def build_spu_desc(meta, old_ex=None, res=None):
    parts = []
    for k in ("subtitle", "sku_text"):
        v = (meta or {}).get(k)
        if v not in (None, NA, "") and str(v) not in parts:
            parts.append(str(v))
    # 规格参数（如 口味:海盐牛奶咖啡/炭烧拿铁...）
    props = (meta or {}).get("props_summary") or {}
    if props:
        ps = []
        for name, vals in list(props.items())[:6]:
            if isinstance(vals, list) and vals:
                ps.append(f"{name}:{'/'.join(str(x) for x in vals[:5])}")
        if ps:
            parts.append("规格[" + "；".join(ps) + "]")
    # 阶段 1 列表页卖点标签（材质/功能等，来自 search_tags）
    tags = []
    if isinstance(old_ex, dict) and isinstance(old_ex.get("search_tags"), list):
        tags = [str(t) for t in old_ex["search_tags"] if t]
    if tags:
        parts.append("卖点：" + "、".join(tags[:12]))
    # 详情页服务保障标签（如 7天无理由退换、假一赔四、破损包退）
    if res:
        ext = ((res.get("componentsVO") or {}).get("extensionInfoVO") or {})
        g_texts = []
        for info in (ext.get("infos") or []):
            if isinstance(info, dict) and str(info.get("type", "")).startswith("GUARANTEE"):
                for it in (info.get("items") or []):
                    if isinstance(it, dict):
                        for tx in (it.get("text") or []):
                            t = str(tx).strip()
                            if 2 <= len(t) <= 12 and t not in g_texts:
                                g_texts.append(t)
        if g_texts:
            parts.append("保障：" + "、".join(g_texts[:8]))
    if not parts:
        t = (meta or {}).get("title")
        return t if t not in (None, "") else NA
    return " | ".join(parts)[:1500]


def enrich_row_with_detail(row, meta, item_id, rev, extra_meta, used_review_ids, extra_rows_out,
                           category_name=None, sub_category=None, profile_key=""):
    """原地更新该商品行的详情字段与第 1 条内嵌评论；第 2 条写入副表 extra_rows_out。
    rev 传入详情页 hydration res 字典（含 componentsVO）。"""
    if extra_meta is None:
        extra_meta = {}
    old_ex = {}
    try:
        old_ex = json.loads(row.get("extra_json") or "{}")
        if not isinstance(old_ex, dict):
            old_ex = {}
    except Exception:
        old_ex = {}

    price = meta.get("price")
    if price in (None, NA, "") or tb.norm_price(price) == NA:
        price = row.get("price")  # 保底：详情页价格异常时沿用列表页已验证的正价格
    else:
        price = tb.norm_price(price)

    spu_imgs = list(meta.get("spu_images") or [])
    old_spu_imgs = []
    try:
        old_spu_imgs = json.loads(row.get("spu_image_urls") or "[]")
    except Exception:
        pass
    for u in old_spu_imgs or []:
        if isinstance(u, str) and u.startswith("http") and u not in spu_imgs:
            spu_imgs.append(u)
    sku_imgs = []
    for u in (meta.get("val_img") or {}).values():
        if isinstance(u, str) and u not in sku_imgs:
            sku_imgs.append(u)
    if not sku_imgs:
        sku_imgs = spu_imgs[:1] if spu_imgs else []
    if not spu_imgs and sku_imgs:
        spu_imgs = sku_imgs[:]

    spu_img_set = set(spu_imgs + sku_imgs)
    merged_ex = dict(old_ex)
    revs, rv_meta = parse_ratevo_items_from_rev(rev, spu_img_set)
    merged_ex.update(rv_meta)
    extra_meta = merged_ex

    row["product_title"] = meta.get("title") if meta.get("title") not in (None, NA, "") else row["product_title"]
    row["price"] = price
    if meta.get("original_price") not in (None, NA, ""):
        row["original_price"] = meta["original_price"]
    if spu_imgs:
        row["spu_image_urls"] = tb.as_json(spu_imgs)
    if sku_imgs:
        row["sku_image_urls"] = tb.as_json(sku_imgs)
    row["spu_desc"] = build_spu_desc(meta, old_ex=old_ex, res=rev)
    attrs = dict(meta.get("props_summary") or {})
    if attrs or (isinstance(old_ex, dict) and old_ex.get("search_tags")):
        merged_attrs = dict(attrs)
        if isinstance(old_ex, dict) and old_ex.get("search_tags"):
            merged_attrs["卖点标签"] = old_ex["search_tags"]
        row["product_attrs"] = tb.as_json(merged_attrs)
    # 若该行尚无评论可用规格文本，先用详情规格文本填充 sku_desc，避免回退成裸标题
    if (row.get("sku_desc") in (None, NA, "") or row.get("sku_desc") == row.get("product_title")) and meta.get("sku_text") not in (None, NA, ""):
        row["sku_desc"] = meta["sku_text"]
    raw_cat_id = meta.get("category") if meta.get("category") not in (None, NA, "") else NA
    extra_meta["category_id_raw"] = raw_cat_id
    src_kw = old_ex.get("source_keyword") or old_ex.get("search_keyword") or ""
    if category_name:
        row["category"] = category_name
        sub_after = match_category_profile(row.get("product_title"), row.get("spu_desc") or "", profile_key) if profile_key else None
        extra_meta["sub_category"] = sub_after or sub_category or old_ex.get("sub_category") or NA
        extra_meta["category_consistent_after_detail"] = bool(sub_after)
        if profile_key and profile_key in CATEGORY_PROFILES:
            extra_meta["category_l1"] = CATEGORY_PROFILES[profile_key]["l1"]
    else:
        row["category"] = infer_l1_category(row.get("product_title"), row.get("spu_desc") or "", kw=src_kw)
    row["shop_id"] = meta.get("shop_id") if meta.get("shop_id") not in (None, NA, "") else row.get("shop_id", NA)
    row["shop_name"] = meta.get("shop_name") if meta.get("shop_name") not in (None, NA, "") else row.get("shop_name", NA)
    row["shop_star"] = meta.get("shop_star") if meta.get("shop_star") not in (None, NA, "") else row.get("shop_star", NA)
    row["ship_from"] = meta.get("ship_from") if meta.get("ship_from") not in (None, NA, "") else row.get("ship_from", NA)
    cnt_txt = rv_meta.get("ratevo_total_count")
    cnt_num = re.sub(r"\D", "", str(cnt_txt or ""))
    if cnt_num:
        row["spu_review_count"] = cnt_num

    row["extra_json"] = None  # 下面统一组装
    chosen = None
    remaining = []
    for cand in revs:
        if cand["review_id"] in used_review_ids:
            continue
        if chosen is None:
            chosen = cand
            used_review_ids.add(cand["review_id"])
        else:
            remaining.append(cand)

    if chosen:
        row["review_id"] = chosen["review_id"]
        row["review_text"] = chosen["review_text"]
        row["review_date"] = chosen["review_date"]
        row["review_time"] = NA
        row["review_image_urls"] = chosen["review_image_urls"]
        if chosen["sku_desc"] != NA:
            row["sku_desc"] = chosen["sku_desc"]
        row["user_id"] = chosen["user_id"]
        row["user_nick"] = chosen["user_nick"]
        row["user_level"] = chosen["user_level"]
        extra_meta.update(chosen["_extra"])
        extra_meta["review_enriched"] = True
    else:
        row["review_id"] = NA
        row["review_text"] = NA
        row["review_date"] = NA
        row["review_time"] = NA
        row["review_image_urls"] = "[]"
        row["user_id"] = NA
        row["user_nick"] = NA
        extra_meta["review_enriched"] = False

    extra_meta.update({
        "detail_enriched": True,
        "detail_enrich_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "seller_id": meta.get("seller_id"),
        "dsr": meta.get("dsr") or None,
        "price_text_raw": meta.get("price_raw"),
        "meta_source": meta.get("source"),
    })
    row["extra_json"] = tb.as_json(extra_meta)

    # 副表：第 2 条及以后的内嵌评论（同一商品扩展评论样本，record_id 独立唯一）
    for c in remaining:
        if c["review_id"] in used_review_ids:
            continue
        used_review_ids.add(c["review_id"])
        r2 = dict(row)
        r2["record_id"] = f"tb_ratevo_{c['review_id']}"
        r2["review_id"] = c["review_id"]
        r2["review_text"] = c["review_text"]
        r2["review_date"] = c["review_date"]
        r2["review_time"] = NA
        r2["review_image_urls"] = c["review_image_urls"]
        if c["sku_desc"] != NA:
            r2["sku_desc"] = c["sku_desc"]
        r2["user_id"] = c["user_id"]
        r2["user_nick"] = c["user_nick"]
        r2["user_level"] = c["user_level"]
        ex2 = dict(extra_meta)
        ex2.update(c["_extra"])
        ex2["is_extra_review_row"] = True
        r2["extra_json"] = tb.as_json(ex2)
        r2["truth_label"] = NA
        extra_rows_out.append(r2)


def parse_ratevo_items_from_rev(res, spu_images_set):
    return parse_ratevo_items(res, spu_images_set)


class NotLoggedInError(RuntimeError):
    """CDP 已连接但浏览器内未检测到有效淘宝登录标识 unb。"""


def _http_json_no_proxy(url, method="GET", timeout=5):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method=method)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw) if raw.strip().startswith(("{", "[")) else raw


class ProductSearchEnricher:
    """基于真实浏览器 CDP 的串行采集客户端（复用同一个工作标签页，全局导航限速 + 拟人随机抖动）。"""

    def __init__(self, attach_cdp, search_sleep=13.0, detail_sleep=15.0):
        self.attach_cdp = attach_cdp.rstrip("/")
        self.search_sleep = max(float(search_sleep), SEARCH_MIN_SLEEP)
        self.detail_sleep = max(float(detail_sleep), DETAIL_MIN_SLEEP)
        self.last_nav_ts = 0.0
        self.next_interval = None
        self.work_page = None
        self.browser = None
        self.ctx = None
        self._pw = None
        self._connect()

    def _preclean_stuck_login_tabs(self):
        """connect_over_cdp 前的关键自愈：login/punish 反调试标签会让 CDP attach 卡死，先通过 HTTP 关闭它们。"""
        try:
            targets = _http_json_no_proxy(f"{self.attach_cdp}/json", method="GET", timeout=5)
        except Exception as e:
            raise RuntimeError(f"无法连接 CDP HTTP 接口 {self.attach_cdp}（请确认专用 Edge 已带 --remote-debugging-port=9222 启动）：{e}")
        pages = [t for t in targets if t.get("type") == "page"]
        good_pages = []
        closed_cnt = 0
        for t in pages:
            u = t.get("url") or ""
            if any(k in u for k in ("login.taobao.com", "login.m.taobao.com", "_____tmd_____", "punish", "identity_verify", "passport.taobao.com/iv")):
                try:
                    _http_json_no_proxy(f"{self.attach_cdp}/json/close/{t['id']}", method="GET", timeout=5)
                    closed_cnt += 1
                except Exception:
                    pass
            else:
                good_pages.append(t)
        if closed_cnt:
            print(f"[CDP自愈] 已关闭 {closed_cnt} 个停留在登录/风控验证页的标签（防止 CDP attach 卡死）。", flush=True)
            time.sleep(1.5)
            pages = [t for t in _http_json_no_proxy(f"{self.attach_cdp}/json", method="GET", timeout=5) if t.get("type") == "page"]
            good_pages = [t for t in pages if not any(k in (t.get("url") or "") for k in ("login.taobao.com", "punish", "_____tmd_____", "identity_verify"))]
        if not good_pages:
            try:
                _http_json_no_proxy(f"{self.attach_cdp}/json/new?https://www.taobao.com/", method="PUT", timeout=5)
                time.sleep(3.0)
            except Exception:
                pass

    def _connect(self):
        self._preclean_stuck_login_tabs()
        if self._pw is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.connect_over_cdp(self.attach_cdp, timeout=25000)
        self.ctx = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        cand = None
        for p in self.ctx.pages:
            u = p.url or ""
            if not p.is_closed() and not any(k in u for k in ("login.taobao.com", "punish", "_____tmd_____", "edge://")):
                cand = p
                if "item.taobao.com/item.htm" in u or "s.taobao.com/search" in u:
                    break
        if cand is None:
            cand = self.ctx.new_page()
        self.work_page = cand
        self.work_page.set_default_timeout(30000)

    def ensure_logged_in(self):
        """确认浏览器中存在淘宝登录态标识 unb；不存在则停机提示扫码（不发出任何采集请求）。"""
        try:
            names = {c["name"] for c in self.ctx.cookies(["https://www.taobao.com"])}
        except Exception:
            names = set()
        if "unb" not in names:
            raise NotLoggedInError("浏览器当前缺少淘宝登录标识 unb（尚未登录或登录已失效）。请在专用 Edge 窗口完成手机淘宝扫码登录后再启动/续跑！")

    def close(self):
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass

    def human_break(self, min_s, max_s, reason=""):
        sec = random.uniform(min_s, max_s)
        print(f"  [拟人节奏休息] {reason}，休息 {sec:.0f} 秒降低机械访问特征……", flush=True)
        time.sleep(sec)

    def _pace(self, interval_s):
        base = float(interval_s)
        target = self.next_interval if self.next_interval is not None else (base + random.uniform(0, 3.0))
        dt = time.time() - self.last_nav_ts
        if dt < target:
            time.sleep(target - dt)
        self.last_nav_ts = time.time()
        self.next_interval = base + random.uniform(0, 4.0)  # 下次导航间隔带 0~4s 随机抖动

    def _ensure_connected(self):
        try:
            if self.work_page is None or self.work_page.is_closed():
                self._connect()
            _ = self.work_page.url
        except Exception:
            time.sleep(20.0)
            self._connect()

    @staticmethod
    def _check_risk_page(page, stage_label):
        u = page.url or ""
        if any(k in u for k in ("login.taobao.com", "_____tmd_____", "punish", "login.m.taobao.com")):
            raise tb.RiskBlocked(f"{stage_label} 被重定向到登录/风控页 ({u[:100]})，请在 Edge 窗口手动完成验证/登录后用 --resume 续跑。")
        html_head = ""
        try:
            html_head = page.evaluate("""() => {
                const b = document.body ? document.body.innerText.slice(0, 500) : '';
                return b + '|' + (document.querySelector('iframe[src*="_____tmd_____"], iframe[src*="punish"]') ? 'HAS_PUNISH_IFRAME' : '');
            }""")
        except Exception:
            html_head = ""
        if "HAS_PUNISH_IFRAME" in html_head or "RGV587" in html_head:
            raise tb.RiskBlocked(f"{stage_label} 页面出现风控验证组件/风控码 ({html_head[:120]})，请人工处理后 --resume。")

    def search_page_fetch(self, keyword, target_page_no):
        """获取 keyword 的第 target_page_no 页商品卡片。
        target_page_no=1 直接 goto 第 1 页；target_page_no>1 先 goto 第 1 页再顺序点击下一页。
        返回 parse_search_cards 列表（调用方负责按需跳过已采页）。
        """
        self._ensure_connected()
        page = self.work_page
        qurl = f"https://s.taobao.com/search?q={quote(keyword)}"
        self._pace(self.search_sleep)
        page.goto(qurl, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3500)
        self._check_risk_page(page, f"搜索 {keyword} p1")

        if target_page_no > 1:
            for p in range(2, target_page_no + 1):
                # 先记录点击前的页码与前5个卡片ID（原先在点击后才读，内容若已刷新会误判为“未变化”白等12s）
                prev_top5 = page.evaluate("""() => Array.from(document.querySelectorAll('a[id^="item_id_"]')).slice(0,5).map(a => a.id).join(',')""")
                self._pace(self.search_sleep)
                clicked = page.evaluate("""() => {
                    const btn = document.querySelector('button.next-next');
                    if (!btn || btn.disabled) return false;
                    btn.click();
                    return true;
                }""")
                if not clicked:
                    return None  # 已无下一页，关键词页数耗尽
                # 等待当前页码变为 p 且前5个卡片ID组合发生变化（避免第1个广告位固定不变导致误判）
                ok = False
                waited = 0
                while waited < 12000:
                    page.wait_for_timeout(500)
                    waited += 500
                    state = page.evaluate("""() => {
                        const cur = document.querySelector('button.next-current');
                        const ids = Array.from(document.querySelectorAll('a[id^="item_id_"]')).slice(0,5).map(a => a.id).join(',');
                        return [(cur ? cur.innerText.trim() : ''), ids];
                    }""")
                    cur_txt, new_top5 = state[0], state[1]
                    if cur_txt == str(p) and new_top5 and new_top5 != prev_top5:
                        ok = True
                        break
                    self._check_risk_page(page, f"搜索 {keyword} 翻页中")
                page.wait_for_timeout(2500)
                self._check_risk_page(page, f"搜索 {keyword} p{p}")
                if not ok:
                    # 再确认一次页码与内容，实在没变则视为该词翻页受限
                    cur_txt = page.evaluate("() => (document.querySelector('button.next-current')||{innerText:''}).innerText.trim()")
                    if cur_txt != str(p):
                        print(f"  [搜索翻页未生效] {keyword} 期望 p{p}，当前停留页码 {cur_txt}，切换下一关键词", flush=True)
                        return None
        return parse_search_cards(page.content())

    def fetch_detail_meta_and_html(self, item_id):
        """打开商品详情页，返回 (meta, res_dict) 或抛出 RiskBlocked / RuntimeError。"""
        self._ensure_connected()
        page = self.work_page
        self._pace(self.detail_sleep)
        url = f"https://item.taobao.com/item.htm?id={item_id}"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            html_now = page.content() if not page.is_closed() else ""
            if "sku2info" not in html_now:
                raise RuntimeError(f"商品页 {item_id} 导航超时且未加载内嵌商详：{type(e).__name__}")
        page.wait_for_timeout(3000)
        cur_url = page.url or ""
        self._check_risk_page(page, f"商品详情 {item_id}")
        html = page.content()
        if "sku2info" not in html:
            page.wait_for_timeout(2500)
            html = page.content()
            self._check_risk_page(page, f"商品详情二次检查 {item_id}")
        meta = tb.parse_from_meta_html(html, item_id)
        res = tb.extract_res_from_html(html) or {}
        meta_ok = bool(meta) and meta.get("title") not in (None, NA, "") and meta.get("price") not in (None, NA, "") and bool(meta.get("spu_images"))
        if not meta_ok:
            # 下架/商品不存在/页面异常跳转非商详：返回 None 让上层走备用商品补位或保留原三核心
            if "item.taobao.com" not in cur_url and "detail.tmall.com" not in cur_url and "detail.taobao.com" not in cur_url:
                return None, {}
            return {"_invalid_meta": True, "raw_meta": meta}, res
        return meta, res


# ------------------ 原子落盘与断点状态 ------------------

def save_csv_atomic(path, rows):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: (r.get(k) if r.get(k) is not None else NA) for k in FIELDS})
    os.replace(tmp, path)


def save_json_atomic(path, obj):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_csv_rows(path):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    with open(path, encoding="utf-8-sig", newline="") as f:
        rdr = csv.DictReader(f)
        if rdr.fieldnames != FIELDS:
            raise SystemExit(f"[错误] {path} 表头与 38 列不一致，拒绝读写。")
        return [{k: (r.get(k) if r.get(k) is not None else NA) for k in FIELDS} for r in rdr]


def prepare_main_out(path, resume, overwrite):
    if os.path.exists(path) and os.path.getsize(path) > 0:
        if not resume and not overwrite:
            print(f"[拒绝覆盖] {path} 已存在且非空。续跑请加 --resume，重来请换路径或显式加 --overwrite。", flush=True)
            raise SystemExit(4)
        if overwrite and not resume:
            return []
    return load_csv_rows(path)


def prevent_sleep(enable=True):
    """Windows 防系统休眠（只声明执行状态，不修改系统电源计划；进程退出自动恢复）。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        flag = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if enable else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flag)
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser(description="淘宝按商品计数两阶段采集器（默认 2 万个唯一商品，先三核心保底再滚动补评论）")
    ap.add_argument("--attach-cdp", default="http://127.0.0.1:9222", help="已登录淘宝的专用 Edge CDP 地址（默认 http://127.0.0.1:9222）")
    ap.add_argument("--target-products", type=int, default=20000, help="目标唯一商品数（主表行数 = 唯一 spu_id 数），默认 20000")
    ap.add_argument("--phase", choices=["all", "discover", "enrich"], default="all",
                    help="all=先阶段1极速三核心到目标再自动进入阶段2补详情评论（默认）；discover=只跑阶段1；enrich=跳过搜索直接补详情")
    ap.add_argument("--search-sleep", type=float, default=15.0, help=f"阶段1搜索页基础间隔秒数（加0~4s随机抖动，硬下限 {SEARCH_MIN_SLEEP}s，只能调高）")
    ap.add_argument("--detail-sleep", type=float, default=15.0, help=f"阶段2详情页基础间隔秒数（加0~4s随机抖动+每15个长休，硬下限 {DETAIL_MIN_SLEEP}s；实测8s约20个即被踢登录，严禁调低）")
    ap.add_argument("--pages-per-kw", type=int, default=4, help="每个搜索关键词最多翻页数（避免单关键词深翻触发风控），默认 4")
    ap.add_argument("--keywords", default="", help="逗号分隔自定义关键词；不传则用内置全品类关键词库")
    ap.add_argument("--keywords-file", default="", help="可选：从 txt 追加关键词（一行一个或逗号分隔）")
    ap.add_argument("--out", default="taobao_products_20000.csv", help="主表 CSV（每行唯一 spu_id；已存在须 --resume 或 --overwrite）")
    ap.add_argument("--extra-reviews-out", default="", help="副表 CSV：存内嵌评论第 2 条起的额外真实评论（默认 <out去掉.csv>_extra_reviews.csv）")
    ap.add_argument("--state-file", default="", help="断点状态 JSON 路径（默认 <out去掉.csv>_runstate.json）")
    ap.add_argument("--resume", action="store_true", help="从主表 CSV 与状态 JSON 恢复继续采集")
    ap.add_argument("--overwrite", action="store_true", help="显式清空旧主表重采（建议换新 --out 文件名）")
    ap.add_argument("--category-profile", choices=["", "beauty", "down_jacket", "digital", "home", "winter_coat"],
                    default="winter_coat",
                    help="单一类别画像（默认 winter_coat=冬装外套）：winter_coat=冬装外套(羽绒服/棉服/派克服/冲锋衣/大衣/皮草/加厚外套), "
                         "beauty=美妆个护, down_jacket=羽绒服, digital=数码, home=家居；传空字符串=全品类。"
                         "启用后严格按标题过滤非本类商品、固定 category 列、关键词跨子类轮转并自动扩大页窗口")
    ap.add_argument("--category-name", default="",
                    help="写入 category 列的类别标签名（默认取画像的 category_name，冬装外套画像为 冬装外套）")
    ap.add_argument("--max-pages-per-kw", type=int, default=24,
                    help="单关键词页窗口自动扩大的硬上限页码（默认 24，每次按 --pages-per-kw 步长扩窗）")
    args = ap.parse_args()

    profile_key = args.category_profile
    profile = CATEGORY_PROFILES.get(profile_key) if profile_key else None
    category_name = (args.category_name.strip() or (profile["category_name"] if profile else "")) if (profile or args.category_name.strip()) else None

    base_noext = os.path.splitext(args.out)[0]
    extra_out = args.extra_reviews_out or (base_noext + "_extra_reviews.csv")
    state_file = args.state_file or (base_noext + "_runstate.json")

    main_rows = prepare_main_out(args.out, args.resume, args.overwrite)
    extra_rows = load_csv_rows(extra_out) if args.resume else []

    # 主表按 spu_id 严格去重（防御性：若恢复旧文件有重复 spu_id 只保留第一行）
    uniq_rows = []
    row_idx_by_spu = {}
    for r in main_rows:
        s = str(r.get("spu_id") or "")
        if not s or s == NA or s in row_idx_by_spu:
            continue
        row_idx_by_spu[s] = len(uniq_rows)
        uniq_rows.append(r)
    main_rows = uniq_rows[:args.target_products]

    state = {
        "kw_idx": 0, "page_in_kw": 1,
        "phase1_done": len(main_rows) >= args.target_products,
        "enrich_cursor": 0,
        "enriched_spus": [],
        "used_review_ids": [],
        "reserve_ids": [],
        "total_phase2_enriched": 0,
        "total_reviews_added": 0,
        "risk_stops": 0,
        "kw_next_page": {},          # 轮转子系统：每个关键词下一个待抓页码（持久化，跨 --resume 精确恢复）
        "kw_none_streak": {},        # 连续返回空/无下一页次数（>=3 判定该词页数耗尽）
        "kw_exhausted": [],          # 已耗尽关键词列表
        "page_cap": args.pages_per_kw,
        "total_cards_seen": 0,
        "filtered_out_by_profile": 0,
        "duplicate_spu_skipped": 0,
        "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if args.resume and os.path.exists(state_file):
        try:
            saved = json.load(open(state_file, encoding="utf-8"))
            if isinstance(saved, dict):
                state.update(saved)
        except Exception as e:
            print(f"[警告] 状态文件读取异常，按主表已有行重建游标：{e}", flush=True)
    # 以主表实际内容校准游标集合（确保幂等）
    enriched_set = {s for s in (state.get("enriched_spus") or []) if s in row_idx_by_spu}
    used_review_ids = {r["review_id"] for r in main_rows + extra_rows if r.get("review_id") not in (None, "", NA)}
    for x in (state.get("used_review_ids") or []):
        used_review_ids.add(x)

    if args.keywords:
        _raw_kws = args.keywords.split(",")
    elif profile:
        _raw_kws = profile["keywords"]
    else:
        _raw_kws = DEFAULT_KEYWORDS
    keywords = list(dict.fromkeys(k.strip() for k in _raw_kws if k and k.strip()))
    if args.keywords_file and os.path.exists(args.keywords_file):
        for k in re.split(r"[,\s]+", open(args.keywords_file, encoding="utf-8-sig").read()):
            if k.strip() and k.strip() not in keywords:
                keywords.append(k.strip())

    prevent_sleep(True)
    t0 = time.time()
    client = None

    def flush_all():
        save_csv_atomic(args.out, main_rows)
        if extra_rows or os.path.exists(extra_out):
            # 副表按 review_id 去重
            seen_r, uniq_ex = set(), []
            for er in extra_rows:
                rid = er.get("review_id")
                if rid and rid != NA and rid not in seen_r:
                    seen_r.add(rid)
                    uniq_ex.append(er)
            save_csv_atomic(extra_out, uniq_ex)
        st_save = dict(state)
        st_save["enriched_spus"] = sorted(list(enriched_set))
        st_save["used_review_ids"] = sorted(list(used_review_ids))
        st_save["main_rows_now"] = len(main_rows)
        st_save["review_rows_now"] = sum(1 for r in main_rows if r.get("review_text") not in (None, NA, ""))
        st_save["elapsed_seconds"] = round(time.time() - t0, 1)
        st_save["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        save_json_atomic(state_file, st_save)

    def count_detail_enriched(rows):
        c = 0
        for r in rows:
            try:
                if json.loads(r.get("extra_json") or "{}").get("detail_enriched") is True:
                    c += 1
            except Exception:
                pass
        return c

    def summary_line(tag):
        n = len(main_rows)
        rev_n = sum(1 for r in main_rows if r.get("review_text") not in (None, NA, ""))
        det_n = count_detail_enriched(main_rows)
        el = time.time() - t0
        speed_det = det_n * 3600.0 / el if (det_n and el > 0) else 0.0
        core_ok_n = sum(1 for r in main_rows if r.get("price") not in (NA, None, "")
                        and len(str(r.get("product_title") or "")) >= 2
                        and r.get("spu_image_urls") not in (NA, None, ""))
        print(f"[进度-{tag}] 主表唯一商品 {n}/{args.target_products} | 三核心达标 {core_ok_n} | "
              f"已补详情 {det_n}（{speed_det:.0f} 商品/小时） | 已带真实评论 {rev_n}（{round(rev_n*100/max(1,n),1)}%） | 运行 {el/3600:.2f}h", flush=True)

    try:
        client = ProductSearchEnricher(args.attach_cdp, search_sleep=args.search_sleep, detail_sleep=args.detail_sleep)
        client.ensure_logged_in()

        # ---------- 阶段 1：极速列表三核心保底（跨关键词轮转均衡 + 页窗口自动扩张） ----------
        if args.phase in ("all", "discover") and not state.get("phase1_done") and len(main_rows) < args.target_products:
            mode_desc = f"单一类别【{category_name}】(画像 {profile_key or '自定义关键词+类目过滤'})" if category_name else "全品类"
            print(f"[阶段1启动] 模式：{mode_desc}；目标 {args.target_products} 个唯一商品三核心保底；"
                  f"关键词库 {len(keywords)} 个，初始页窗口 {args.pages_per_kw} 页（耗尽后自动扩窗至硬上限 {args.max_pages_per_kw} 页），"
                  f"翻页基础间隔 {client.search_sleep:.1f}s + 0~4s 随机抖动 + 每15页长休", flush=True)
            # 从 state 恢复每个关键词游标（若 --resume 旧状态没有 kw_next_page，则用 kw_idx/page_in_kw 重建，绝不重抓已采页）
            kw_next_page = {k: int(v) for k, v in (state.get("kw_next_page") or {}).items() if k in set(keywords)}
            kw_none_streak = {k: int(v) for k, v in (state.get("kw_none_streak") or {}).items() if k in set(keywords)}
            exhausted_kws = set(k for k in (state.get("kw_exhausted") or []) if k in set(keywords))
            page_cap = max(args.pages_per_kw, int(state.get("page_cap", args.pages_per_kw)))
            max_cap = max(page_cap, int(args.max_pages_per_kw))
            kw_idx = int(state.get("kw_idx", 0)) % max(1, len(keywords))
            pages_fetched_total = int(state.get("search_pages_done_total", 0))

            while len(main_rows) < args.target_products and keywords:
                # 从 kw_idx 起按轮转顺序找一个“下一待抓页 <= page_cap 且未耗尽”的关键词
                chosen = None
                for offset in range(len(keywords)):
                    idx = (kw_idx + offset) % len(keywords)
                    k = keywords[idx]
                    if k in exhausted_kws:
                        continue
                    np_ = int(kw_next_page.get(k, 1))
                    if np_ <= page_cap:
                        chosen = (idx, k, np_)
                        break
                if chosen is None:
                    # 当前页窗口内所有未耗尽关键词都已轮转完：自动扩窗
                    if page_cap < max_cap:
                        old_cap = page_cap
                        page_cap = min(max_cap, page_cap + max(2, args.pages_per_kw))
                        state["page_cap"] = page_cap
                        print(f"[阶段1自动扩窗] 全部关键词前 {old_cap} 页轮转完成仍未达 {args.target_products}，页窗口扩大至 {page_cap} 页（继续跨子类均衡轮转）", flush=True)
                        flush_all()
                        continue
                    print(f"[阶段1] 所有关键词页窗口已达硬上限 {max_cap} 页且全部轮转/耗尽，停止搜索。", flush=True)
                    break

                idx, kw, p_target = chosen
                state["kw_idx"] = (idx + 1) % len(keywords)
                kw_idx = state["kw_idx"]
                items = None
                fetch_exc = None
                try:
                    items = client.search_page_fetch(kw, p_target)
                except tb.RiskBlocked:
                    raise
                except Exception as e:
                    fetch_exc = e
                    print(f"  [搜索瞬时异常] {kw} p{p_target}: {type(e).__name__} {str(e)[:80]}，游标前移并下轮继续", flush=True)

                # 游标推进（search_page_fetch 每次从 p1 顺序点击到目标页，因此即使本页临时异常也可安全推进到下一页）
                kw_next_page[kw] = p_target + 1
                state["kw_next_page"] = kw_next_page
                if items is None or len(items) == 0:
                    kw_none_streak[kw] = int(kw_none_streak.get(kw, 0)) + 1
                    if kw_none_streak[kw] >= 3:
                        exhausted_kws.add(kw)
                else:
                    kw_none_streak[kw] = 0
                state["kw_none_streak"] = kw_none_streak
                state["kw_exhausted"] = sorted(list(exhausted_kws))

                if not items:
                    print(f"  [搜索页空/翻页到底/异常] {kw} p{p_target}（连续空 {kw_none_streak[kw]} 次，窗口 {page_cap}，已耗尽词 {len(exhausted_kws)}/{len(keywords)}），推进游标", flush=True)
                    flush_all()
                    continue

                pages_fetched_total += 1
                state["search_pages_done_total"] = pages_fetched_total
                added, filt_out, dup_skip = 0, 0, 0
                crawl_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for it in items:
                    iid = it["spu_id"]
                    sub_cat = None
                    if profile:
                        sub_cat = match_category_profile(it["title"], "", profile_key)
                        state["total_cards_seen"] = int(state.get("total_cards_seen", 0)) + 1
                        if not sub_cat:
                            filt_out += 1
                            state["filtered_out_by_profile"] = int(state.get("filtered_out_by_profile", 0)) + 1
                            continue
                    if iid in row_idx_by_spu:
                        dup_skip += 1
                        continue
                    if iid in state["reserve_ids"]:
                        continue
                    r = search_row(it, kw, p_target, crawl_time,
                                   category_name=category_name, sub_category=sub_cat, profile_key=profile_key)
                    if len(main_rows) < args.target_products:
                        row_idx_by_spu[iid] = len(main_rows)
                        main_rows.append(r)
                        added += 1
                    else:
                        # 达到目标后，本页剩余商品（同样经过类目过滤）全部留作备用补位池
                        state["reserve_ids"].append(iid)

                print(f"  [搜索] {kw} p{p_target}: 卡片 {len(items)} 个"
                      + (f"，非本类过滤 {filt_out}" if profile else "")
                      + f"，跨词重复 {dup_skip}，主表新增 {added}，累计 {len(main_rows)}/{args.target_products}"
                      f"（页窗口 {page_cap}，已耗尽词 {len(exhausted_kws)}）", flush=True)
                flush_all()
                summary_line("阶段1")
                if pages_fetched_total % 15 == 0:
                    client.human_break(45, 75, "每完成 15 页搜索的拟人长休")

            if len(main_rows) >= args.target_products:
                state["phase1_done"] = True
            flush_all()
            print(f"[阶段1结束] 主表 {len(main_rows)} 个唯一商品已原子保存 -> {args.out}（阶段1结果状态：{'达标' if state['phase1_done'] else '关键词耗尽未达标'}）", flush=True)

        if args.phase == "discover":
            summary_line("仅阶段1完成")
            return 0 if state.get("phase1_done") and len(main_rows) >= args.target_products else 3

        # ---------- 阶段 2：滚动打开详情页补三核心细节 + 真实内嵌评论 ----------
        if args.phase in ("all", "enrich") and (main_rows or args.phase == "enrich"):
            print(f"[阶段2启动] 对主表 {len(main_rows)} 个商品滚动补详情与内嵌真实评论；导航间隔 >= {client.detail_sleep:.1f}s（另含页面加载等待）", flush=True)
            consecutive_err = 0
            # 初始化待处理商品队列：主表中尚未成功补过详情的 spu_id
            pending_ids = [str(r["spu_id"]) for r in main_rows if str(r["spu_id"]) not in enriched_set]
            retry_once_ids = set()   # 瞬时异常已重试过 1 次的商品 ID（最多重试 1 次，绝不死循环）

            def ensure_main_row_from_candidate(cid, cmeta):
                """当主表行数不足 target 时，用已验证详情三核心且符合目标类别的商品追加新行。"""
                if cid in row_idx_by_spu or len(main_rows) >= args.target_products:
                    return row_idx_by_spu.get(cid)
                imgs0 = (cmeta.get("spu_images") or [None])[0]
                if not imgs0:
                    return None
                sub_now = match_category_profile(cmeta["title"], "", profile_key) if profile_key else None
                if profile_key and not sub_now:
                    return None
                new_r = search_row({"spu_id": cid, "title": cmeta["title"], "price": cmeta["price"],
                                    "img": imgs0, "shop": cmeta.get("shop_name") or NA, "desc_tags": []},
                                   "detail_enrich_append", 1, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                   category_name=category_name, sub_category=sub_now, profile_key=profile_key)
                row_idx_by_spu[cid] = len(main_rows)
                main_rows.append(new_r)
                return row_idx_by_spu[cid]

            while pending_ids or len(main_rows) < args.target_products:
                if not pending_ids:
                    # 主表行数不足目标：用备用候选池补新行入队；备用池空则低频补充搜索第 1 页（同样过类目过滤）
                    if not state["reserve_ids"]:
                        added_res = 0
                        k_idx = int(state.get("kw_idx", 0)) % max(1, len(keywords))
                        for step in range(8):
                            kw2 = keywords[(k_idx + step) % len(keywords)]
                            try:
                                its2 = client.search_page_fetch(kw2, 1)
                                for it2 in its2 or []:
                                    if it2["spu_id"] in row_idx_by_spu or it2["spu_id"] in state["reserve_ids"]:
                                        continue
                                    if profile_key and not match_category_profile(it2["title"], "", profile_key):
                                        continue
                                    state["reserve_ids"].append(it2["spu_id"])
                                    added_res += 1
                                state["kw_idx"] = (k_idx + step + 1) % max(1, len(keywords))
                            except tb.RiskBlocked:
                                raise
                            except Exception:
                                pass
                            if added_res >= 80:
                                break
                        print(f"[阶段2补池] 备用候选补充（已按目标类别过滤） {added_res} 个", flush=True)
                        flush_all()
                    cand_batch = []
                    while state["reserve_ids"] and len(cand_batch) < max(20, args.target_products - len(main_rows)):
                        cid = state["reserve_ids"].pop(0)
                        if cid not in row_idx_by_spu and cid not in cand_batch:
                            cand_batch.append(cid)
                    if not cand_batch:
                        # 补池后依然拿不到任何新候选，退出并返回未达标退出码 3，绝不死循环
                        print("[阶段2] 无法获取更多有效候选商品，主表当前行数未达目标，保存退出。", flush=True)
                        break
                    # 先直接为这些候选打开详情页验证（验证成功后 append 到 main_rows）
                    for cid in cand_batch:
                        if len(main_rows) >= args.target_products:
                            # 多余候选放回备用池头部备用
                            state["reserve_ids"].insert(0, cid)
                            continue
                        try:
                            cmeta, cres = client.fetch_detail_meta_and_html(cid)
                        except tb.RiskBlocked:
                            raise
                        except Exception:
                            cmeta = None
                        if cmeta and not cmeta.get("_invalid_meta"):
                            sub_now = match_category_profile(cmeta["title"], "", profile_key) if profile_key else None
                            if profile_key and not sub_now:
                                print(f"  [阶段2补位过滤] 候选 {cid} 详情标题不属于【{category_name}】，跳过不凑数", flush=True)
                                continue
                            idx_new = ensure_main_row_from_candidate(cid, cmeta)
                            if idx_new is None:
                                continue
                            enrich_row_with_detail(main_rows[idx_new], cmeta, cid, cres, {}, used_review_ids, extra_rows,
                                                   category_name=category_name, sub_category=sub_now, profile_key=profile_key)
                            enriched_set.add(cid)
                            state["total_phase2_enriched"] = int(state.get("total_phase2_enriched", 0)) + 1
                            flush_all()
                            summary_line("阶段2-补充新行")
                        # 详情请求之间由 fetch_detail_meta_and_html 内部 _pace 保证 detail_sleep 限速
                    continue

                iid = pending_ids.pop(0)
                if iid in enriched_set or iid not in row_idx_by_spu:
                    continue
                row = main_rows[row_idx_by_spu[iid]]

                try:
                    meta, res = client.fetch_detail_meta_and_html(iid)
                    consecutive_err = 0
                except tb.RiskBlocked:
                    raise
                except Exception as e:
                    consecutive_err += 1
                    print(f"  [详情瞬时异常] item={iid}: {type(e).__name__} {str(e)[:80]}（连续异常 {consecutive_err}）", flush=True)
                    if consecutive_err >= MAX_CONSECUTIVE_ERRORS:
                        raise tb.RiskBlocked(f"连续 {consecutive_err} 次详情页访问异常，疑似网络故障或隐形风控，停机保护账号（已完成断点保存）。")
                    if iid not in retry_once_ids:
                        retry_once_ids.add(iid)
                        pending_ids.append(iid)  # 放到队尾重试一次
                    else:
                        try:
                            ex_tmp = json.loads(row.get("extra_json") or "{}")
                        except Exception:
                            ex_tmp = {}
                        ex_tmp["detail_enrich_error"] = "network_transient_after_retry"
                        row["extra_json"] = tb.as_json(ex_tmp)
                    flush_all()
                    continue

                if (meta is None) or bool(meta.get("_invalid_meta")):
                    # 下架/详情页三核心缺失：保留阶段1已验证的真实商品三核心，如实标注详情复核状态并继续下一个
                    try:
                        ex_tmp = json.loads(row.get("extra_json") or "{}")
                        if not isinstance(ex_tmp, dict):
                            ex_tmp = {}
                    except Exception:
                        ex_tmp = {}
                    ex_tmp["detail_enriched"] = False
                    ex_tmp["detail_check_note"] = "商品详情页三核心缺失或已下架，保留列表页已验证的真实三核心"
                    ex_tmp["detail_checked_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    row["extra_json"] = tb.as_json(ex_tmp)
                    # 标记入 enriched_set 使其在后续 --resume 时不反复重开已确认下架的商品（仍保留 detail_enriched=False 真实统计）
                    enriched_set.add(iid)
                    flush_all()
                    continue

                enrich_row_with_detail(row, meta, iid, res, {}, used_review_ids, extra_rows,
                                       category_name=category_name, sub_category=None, profile_key=profile_key)
                enriched_set.add(iid)
                state["total_phase2_enriched"] = int(state.get("total_phase2_enriched", 0)) + 1

                if len(enriched_set) % 10 == 0:
                    flush_all()
                    summary_line("阶段2")
                elif len(enriched_set) % 5 == 0:
                    flush_all()
                if len(enriched_set) % 15 == 0:
                    client.human_break(60, 120, "每处理 15 个商品详情的拟人长休")

            summary_line("阶段2完成")
            flush_all()
            return 0 if len(main_rows) >= args.target_products else 3

        summary_line("结束")
        flush_all()
        return 0 if len(main_rows) >= args.target_products else 3

    except tb.RiskBlocked as e:
        state["risk_stops"] = int(state.get("risk_stops", 0)) + 1
        stopped_reason = f"risk_control_stopped: {e}"
        rc = 2
        print(f"[风控停止] {e}\n已原子保存主表（{len(main_rows)} 行）与断点状态。请在 Edge 浏览器完成滑块/重新登录后，执行相同命令并加 --resume 续跑！", flush=True)
        flush_all()
        return rc
    except NotLoggedInError as e:
        stopped_reason = f"not_logged_in: {e}"
        rc = 1
        print(f"[未登录停机] {e}\n未发出任何采集请求。请扫码登录后使用相同命令加 --resume 启动。", flush=True)
        flush_all()
        return rc
    except KeyboardInterrupt:
        stopped_reason = "keyboard_interrupt"
        rc = 3
        print("\n[人工中断] 正在保存断点……", flush=True)
        flush_all()
        return rc
    except Exception as e:
        import traceback
        traceback.print_exc()
        stopped_reason = f"error: {type(e).__name__}: {e}"
        rc = 1
        flush_all()
        return rc
    finally:
        flush_all()
        if client is not None:
            client.close()
        prevent_sleep(False)


if __name__ == "__main__":
    sys.exit(main())
