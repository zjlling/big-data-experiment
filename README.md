# 电商评论与商品信息采集器（当当 / 唯品会 / 淘宝，统一 38 列）

面向「电商虚假信息检测」课程项目的 **100% 真实爬取**采集代码。三份脚本分别采集**当当网、唯品会、淘宝/天猫**的真实商品信息与真实用户评论，输出**完全统一的 38 列 `FIELDS`**（列名、顺序、类型口径三平台逐字一致），用于后续「商品图与文不符、评论虚假、水军账号」三类虚假信息识别研究。

- **绝不使用公开数据集补齐**：所有记录均为脚本运行时从平台实时请求获得的真实商品与真实评论。
- **绝不伪造标签**：爬取阶段 `truth_label` 恒为 `NA`，标签只在后续规则/人工/模型标注阶段产生（约定：`虚假=1`、`真实=0`、`百分之九十不确定=2`、`百分之三四十虚假=3`）。
- **三核心字段硬约束**：商品标题（`product_title`）、商品价格（`price`）、商品图（`sku_image_urls` / `spu_image_urls`）缺一不可，缺任一项的行直接丢弃并计入 `skipped_rows_missing_core`，**绝不把买家秀图片或用户头像当商品图**。
- **安全与合规纪律**：单线程、固定安全间隔（代码内写死下限，只能调高不能调低）、遇风控码/滑块/TFS 立即停止（退出码 `2`）并保存断点，**不并发、不压测、不绕过验证码/滑块/WAF/接口签名**。仅供课程学术研究，请遵守各平台用户协议，勿用于商业用途。

---

## ★★ 冬装外套专用修改说明（左金灵 / 大数据实验仓库）

本副本在原始 `xingchenyd/ecom-fake-review-crawlers` 基础上**只改类别画像与默认类别**，**38 列 `FIELDS` 表头、列名、顺序、字段口径、限速与风控纪律全部保持不变**。

- 新增画像 `winter_coat`（`category` 列固定写 `冬装外套`，`extra_json.category_l1="服装鞋包"`，细分小类写 `extra_json.sub_category`）：
  - 收：羽绒服（长/短/轻薄/儿童/鹅绒鸭绒）、棉服/棉衣/棉袄、派克服、冲锋衣/滑雪服、毛呢/羊绒/呢子大衣、皮草/皮衣、加厚/加绒冬装外套；
  - 不收：羽绒被/棉被/枕头、羽绒裤/棉裤/保暖裤/打底裤、马甲背心、内衣/睡衣/毛衣/卫衣/连衣裙、防晒衣/薄外套、鞋包帽围巾手套、清洗剂/收纳袋/纸样布料、宠物服装。
- `category_profiles.py`：新增 `WINTER_COAT_*` 规则与 `CATEGORY_PROFILES["winter_coat"]`（172 个跨平台搜索关键词，跨子类确定性交错轮转）；原有 `down_jacket` / `digital` / `home` / `beauty` 四个画像不动。
- `category_utils.py`、`taobao_20k_crawler.py`：`--category-profile` 增加 `winter_coat` 选项并设为**默认值**；因此直接运行即按冬装外套严格过滤，无需额外传参。
- 涉及三份爬虫：`taobao_20k_crawler.py`（淘宝）、`vip_crawler.py`（唯品会）、`xianyu_crawler.py`（闲鱼）。

### 直接运行命令（默认就是冬装外套，也可显式加 `--category-profile winter_coat`）

```bash
# 淘宝（需已登录的专用 Edge + CDP 9222 端口）
python taobao_20k_crawler.py --target-products 20000 --phase all \
  --search-sleep 15 --detail-sleep 15 --attach-cdp http://127.0.0.1:9222 --out taobao_winter_coat_20000.csv

# 唯品会（先扫码导出登录态）
python export_login_state.py --platform vip --out vip_login_state.json
python vip_crawler.py --state vip_login_state.json --unit product --target-products 20000 \
  --sleep 4 --out vip_winter_coat_20000.csv

# 闲鱼（先扫码导出登录态）
python export_login_state.py --platform xianyu --out xianyu_login_state.json
python xianyu_crawler.py --state xianyu_login_state.json --unit product --target-products 20000 \
  --sleep 4 --out xianyu_winter_coat_20000.csv

# 交付前验收（按各自平台与文件分别运行）
python verify_output.py --csv taobao_winter_coat_20000.csv --platform taobao --unit product --min-products 20000
python verify_output.py --csv vip_winter_coat_20000.csv --platform vip --unit product --min-products 20000
python verify_output.py --csv xianyu_winter_coat_20000.csv --platform xianyu --unit product --min-products 20000
```

> 注意：`truth_label` 仍恒为 `NA`，`category` 固定为 `冬装外套`，`extra_json.sub_category` 给出细分小类（如 `羽绒服`/`棉服`/`派克服`/`冲锋衣`/`毛呢大衣` 等）。单平台如真实供给不足 2 万，如实按退出码 3 保存实际数量，不得跨类凑数。

---

## ★ 最新分工 SOP（2026-12-25 起执行）：每人一个商品类别，只爬 20,000 个唯一商品

> **本节是当前最高优先级操作规范**，取代下方旧「一人一个平台按评论/300 条」的采集口径。旧第 0 节保留作字段背景参考；凡与下文冲突之处（计数单位、分工维度、目标条数），一律以下文为准。

### A. 我们怎么分工、爬什么、为什么不许串类

后续用 **CNN + 图像/文本描述/价格等多模态特征**判别商品真假与“图文不符”（例如标题写书、图片却是别的实物），所以每人只负责 **一个商品类别**、**20,000 个唯一商品**：

| 分工类别（写入 `category` 列的值） | `--category-profile` 参数值 | 负责人/组别 | 收什么 | 明确不收什么（跨组防重叠边界） |
|---|---|---|---|---|
| `羽绒服` | `down_jacket` | 组员 A | 羽绒服外套（长款/短款/轻薄/儿童/鹅绒鸭绒等） | 羽绒被、羽绒枕、羽绒裤（归家居）、羽绒马甲、羽绒服清洗剂 |
| `数码` | `digital` | 组员 B | 3C 数码（手机/耳机/电脑/平板/智能手表/相机/无人机/键鼠/充电配件） | 大家电与小家电（冰箱/洗衣机/电饭煲/吹风机/电风扇等）、手机维修零件 |
| `家居` | `home` | 组员 C | 家居日用/收纳/餐厨锅具/水杯水壶/家纺床品/窗帘地毯/家清纸品/家居香薰 | 个人洗护（洗发水/沐浴露/牙膏/护肤品归美妆个护）、羽绒服、家电、数码 |
| `美妆个护` | `beauty` | 组长（淘宝） | 有品牌包装的彩妆/护肤/香水/个人洗护（洗发护发/沐浴/口腔） | 化妆品收纳盒/空瓶分装/纯化妆工具/美容仪器/家居香薰/洗衣液 |

**`category` 与类别元数据口径（为了四人数据能直接合并训练模型）**：
- `category` 列固定写上面的分工类别名（如 `羽绒服`、`数码`、`家居`、`美妆个护`），**不要**写成 15 大类宽口径或平台数字 ID，这样合并后 `groupby('category')` 就直接对应四个人的类别。
- 细分小类（如 `口红唇釉`、`精华`、`长款羽绒服`、`耳机音频` 等）写在 **`extra_json.sub_category`**。
- 统一 15 个中文一级大类写在 **`extra_json.category_l1`**；平台原始类目 ID 或原始类目名备份在 **`extra_json.category_id_raw`**（当当完整中文类目路径还在 `extra_json.category_full_path`）。
- 脚本内置严格标题过滤：非本类商品、收纳盒、空瓶、维修零件、图书（非本组类别）等一律不写入主表。**平台该类别真实候选不足 2 万时，脚本会保存真实数量并以退出码 3 结束——绝不拿其它类别凑数，你也绝不允许手工改数据凑数。**

### B. 十条铁律（违反任何一条都可能导致账号被封或全组数据作废）

1. **按「商品数目」计数，不是按评论数目**：主表 **1 行 = 1 个唯一 `spu_id`**，`行数 == 唯一 spu_id 数`，目标 `--target-products 20000`。严禁同一商品复制多行或靠刷评论凑够 2 万行。
2. **三核心（商品图 / 商品描述 / 商品价格）必须 100%**：
   - `product_title`（标题，长度 ≥ 2）、`spu_desc`（商品描述，非空，脚本保证缺独立描述时回退标题/卖点）、`price`（正数价格）、商品图 `spu_image_urls`（非空合法 URL 数组）。缺任一核心直接丢弃，绝不写入。
3. **商品图与买家秀图严格分离（0 URL 重叠）**：`review_image_urls` 里的图绝不混入 `spu_image_urls`/`sku_image_urls`（无买家秀图时统一填 `"[]"`）。
4. **`truth_label` 恒为 `NA`**：爬取阶段**绝不写真假标签**（0/1/2/3 都留给后续人工与模型标注阶段）。
5. **绝不伪造数据、不用公开数据集补齐**：所有记录必须实时来自平台接口/页面。
6. **限速只许调高、绝不调低**：唯品会 `--sleep` 建议 `4`（代码硬下限 `3.0s`）、当当 `--sleep` 建议 `4`（硬下限 `2.0s`）、闲鱼 `--sleep` 建议 `4`（硬下限 `2.0s`）、淘宝 `--search-sleep 15 --detail-sleep 15`（硬下限 `12s`）。不要改源码里的 `SAFE_MIN_SLEEP` 常量去提速。
7. **风控即停，绝不硬刚**：遇到滑块、`TFS`、`RGV587`、被踢回登录页、连续网络异常，脚本**立即原子保存断点并停止（退出码 `2`）**。不要写循环脚本自动重启硬刚，不用打码平台绕过。人工在对应浏览器完成验证/重新登录后，**在原命令后加 `--resume`** 续跑。
8. **防误覆盖（退出码 4）**：`--out` 文件已存在且非空时，不加 `--resume` 或 `--overwrite` 脚本会拒绝执行（退出码 `4`），保护旧成果。**想接着采就加 `--resume`，想换一批就换新的 `--out` 文件名，不要随便 `--overwrite`。**
9. **绝对不要用 Excel 打开 CSV 后再「另存为 CSV」**：19 位 `spu_id`/`review_id` 会被转成科学计数法永久损坏精度。要看数据请转 `.xlsx` 副本查看，原 CSV 不动。合并多个文件用 `python verify_output.py --merge a.csv b.csv --unit product --out merged.csv`（按 `spu_id` 去重）。
10. **一人一账号、国内直连**：唯品会/闲鱼各用自己账号登录；不要用海外代理（`--proxy` 保持默认空，国内网络直连）。`*_login_state.json` 是账号凭证，只存在本机，不上传 GitHub、不发群。

### C. 环境准备与离线自测（所有平台先做这一步）

```bash
# 克隆仓库（若已克隆过，进目录执行 git pull）
git clone https://github.com/xingchenyd/ecom-fake-review-crawlers.git
cd ecom-fake-review-crawlers

# 安装依赖（推荐 Python 3.10+）
pip install -r requirements.txt
python -m playwright install chromium   # Windows 上若装有 Edge 也会自动优先调用 Edge

# 离线自测（不联网、不需要登录）：验证商品模式、类别过滤、断点续跑与验收工具全部正常
python test_product_unit_offline.py
# 看到「全部三平台 Mock 商品模式离线测试全部通过」即说明环境就绪。
```

### D. 各平台正式采集命令（按你拿到的【平台 + 类别画像】选对应小节）

把下文 `<PROFILE>` 换成你的类别画像（`down_jacket` / `digital` / `home` / `beauty`），`<CATEGORY_CN>` 换成类别中文名（`羽绒服` / `数码` / `家居` / `美妆个护`），`<PLAT>` 换成平台名（`vip` / `dangdang` / `xianyu` / `taobao`）。建议输出统一命名为 `<PLAT>_<PROFILE>_20000.csv`（例如 `vip_down_jacket_20000.csv`）。

#### D.1 唯品会（`vip`，需扫码登录）
```bash
# 1) 扫码登录导出登录态（生成 vip_login_state.json，含 PASSPORT_ACCESS_TOKEN）
python export_login_state.py --platform vip --out vip_login_state.json

# 2) 启动 2 万商品采集（按你的类别替换 --category-profile）
python vip_crawler.py --state vip_login_state.json --unit product --target-products 20000 \
  --category-profile <PROFILE> --sleep 4 --out vip_<PROFILE>_20000.csv

# 若中途退出（风控码 2 / 网络中断等），人工处理后【原命令加 --resume】续跑：
python vip_crawler.py --state vip_login_state.json --unit product --target-products 20000 \
  --category-profile <PROFILE> --sleep 4 --out vip_<PROFILE>_20000.csv --resume
```
- 商品模式自带两段式链路（搜索 productId → 映射真 spuId 与标题粗筛 → 评论接口取 `reputationProduct` 三核心与代表评论），并强校验返回 `spuIdStr == 请求 spuId`，绝不跨商品串数据。
- **唯品会无评论、无三核心来源或评论全重复的商品会跳过**，主表每条都有商品三核心并附 1 条真实评论。
- **TFS 风控提示**：唯品会搜索/映射接口对部分校园网共享 IP 会弹 TFS 滑块（code `11000`），遇到即退出码 `2` 停机；先人工在浏览器完成滑块验证，或换干净的国内家庭网络后加 `--resume` 续跑，绝不绕过。

#### D.2 当当（`dangdang`，免登录匿名采集）
```bash
python dangdang_crawler.py --unit product --target-products 20000 \
  --category-profile <PROFILE> --sleep 4 --out dangdang_<PROFILE>_20000.csv

# 中途停止后续跑加 --resume：
python dangdang_crawler.py --unit product --target-products 20000 \
  --category-profile <PROFILE> --sleep 4 --out dangdang_<PROFILE>_20000.csv --resume
```
- **重要供给提醒**：当当以图书为主，非图书实物（尤其羽绒服等服装）候选池较小。商品模式**已强制排除图书**（即使你误加 `--include-books` 也不会生效），且严格过滤非本类商品。
- 有真实评论的商品附带 1 条代表评论；无评论但三核心完整的商品保留为一行（评论字段为 `NA`、`review_image_urls="[]"`），商品模式验收允许 `review_date` 为 `NA`。
- 如果该平台该类别真实候选耗尽仍不足 2 万，脚本会**保留全部已采到的真实商品并以退出码 `3` 结束**，打印供给不足提示。此时**请如实把实际商品数和 `<out>_stats.json` 发给组长**，由组长决定是否换平台补这一类，绝不要私自跨类凑数。

#### D.3 闲鱼（`xianyu`，需扫码登录闲鱼）
```bash
# 1) 扫码登录导出登录态（支持 --platform xianyu，生成 xianyu_login_state.json）
python export_login_state.py --platform xianyu --out xianyu_login_state.json

# 2) 启动 2 万商品采集
python xianyu_crawler.py --state xianyu_login_state.json --unit product --target-products 20000 \
  --category-profile <PROFILE> --sleep 4 --out xianyu_<PROFILE>_20000.csv

# 中途停止后【原命令加 --resume】续跑（已修复旧版 --resume 覆盖丢行 bug）：
python xianyu_crawler.py --state xianyu_login_state.json --unit product --target-products 20000 \
  --category-profile <PROFILE> --sleep 4 --out xianyu_<PROFILE>_20000.csv --resume
```
- **闲鱼字段与评论口径特别说明（写报告必看）**：
  - `spu_id` = 闲鱼商品 `item_id`（个人闲置单品的发布 ID，每行一个不同商品）。商品图 `spu_image_urls` 来自详情 `imageInfos`（卖家上传的商品实拍图，非品牌精修官方图，`extra_json.image_type="seller_listing_photo"`）。
  - 闲鱼**没有商品级评论区**，评价挂在**卖家**名下（`extra_json.review_source="seller_trade_rate"`，`cardData.itemId=0`）。商品模式只附带该卖家评价中 **全局未使用过** 的 1 条真实评价，保证非 `NA` 的 `review_id` 绝不重复；卖家的评价被前序商品用完后，后续同卖家商品行的评论字段如实填 `NA`（`extra_json.review_attached=false`），绝不把一条评价复制到多个商品凑数。做真假模型时请把 `review_text`/`review_rating` 理解为**卖家信誉特征**而非该商品的买家反馈！
  - 卖家城市已补存到 **`extra_json.seller_city`**（发布地/发货地在 `ship_from` 与 `extra_json.publish_city`）；卖家昵称在 `shop_name`（`shop_id` 为卖家 ID）；发布时间/浏览数/想要数/收藏数/运费/商品状态分别在 `extra_json.publish_time / browse_cnt / want_cnt / collect_cnt / transport_fee / item_status`；品牌型号属性在 `product_attrs`（已修复为**合法 JSON 对象**）；`review_date`/`review_time` 已规范为 `YYYY-MM-DD` / `HH:MM:SS`。

#### D.4 淘宝（`taobao`，独立专用 Edge + CDP，组长在用）
```bash
# 1) 用独立 user-data-dir 启动带 9222 调试端口的 Edge 并手动扫码登录淘宝（登录态不注入其它浏览器）
# 2) 启动两阶段采集（阶段 1 搜索卡片快速保底 2 万个三核心商品；阶段 2 安全限速滚动补详情与内嵌 rateVO 真实评论）
python taobao_20k_crawler.py --category-profile beauty --target-products 20000 --phase all \
  --search-sleep 15 --detail-sleep 15 --attach-cdp http://127.0.0.1:9222 --out taobao_beauty_20000.csv

# 断点续跑（同样加 --resume）：
python taobao_20k_crawler.py --category-profile beauty --target-products 20000 --phase all \
  --search-sleep 15 --detail-sleep 15 --attach-cdp http://127.0.0.1:9222 --out taobao_beauty_20000.csv --resume
```
- 淘宝详情页风控很敏感（实测 8s 间隔连续打开约 20 个商品即触发踢登录），故 `--detail-sleep` 硬下限 `12s`、默认 `15s` 加随机抖动和每 15 个长休，绝不调低。

### E. 交付前统一验收（必须通过！）

每个平台采完后，运行仓库自带的 `verify_output.py`（商品粒度验收）：

```bash
# 以唯品会为例（--platform 换成你实际的平台：vip / dangdang / xianyu / taobao）
python verify_output.py --csv <你的csv路径> --platform <PLAT> --unit product --min-products 20000
```

`--unit product` 会检查以下全部项目，全部通过输出 `PASS`（退出码 `0`）：
- 表头与统一 **38 列**逐字一致；
- `spu_id` 非 `NA` 且全局唯一（**`唯一 spu_id 数 == 行数`**，`--min-products 20000` 要求至少 20,000 个）；
- `record_id` 唯一；非 `NA` 的 `review_id` 全局互不重复；
- 三核心 100%（`product_title` 非空、`price` 正数、商品图数组非空合法）；
- `review_image_urls` 全部是合法 JSON 数组，且与商品图 **0 URL 重叠**；
- `review_date` 为合法 `YYYY-MM-DD`（商品模式允许 `NA`），`review_time` 为 `HH:MM:SS` 或 `NA`；
- `product_attrs` / `image_flags` / `extra_json` 非 `NA` 时均为合法 **JSON 对象**；
- `truth_label` **100% 为 `NA`**。

> 如果因平台供给上限返回退出码 `3`（未达 20,000），除 `--min-products` 改成你的实际唯一商品数（或直接去掉 `--min-products` 检查三核心与去重）验证数据格式合格外，**必须同时向组长报告实际唯一商品数、平台供给耗尽原因和 `_stats.json`**。未通过验收的文件不要交。

### F. 交付给组长的文件清单（方便写小组报告分工）
1. 主数据文件：`<PLAT>_<PROFILE>_20000.csv`（UTF-8 with BOM，38 列原样）。
2. 采集统计文件：`<PLAT>_<PROFILE>_20000_stats.json`（唯品会/当当/闲鱼自动生成，含目标商品数、实际唯一商品数、跳过原因统计、停止原因 `stopped_reason`；淘宝对应 `*_runstate.json`）。
3. 一段说明文字：**负责人姓名/分工平台与类别、使用的仓库 commit 版本、实际运行命令、验收命令输出结果（PASS / 商品数）、遇到的风控停机次数与处理方式**。小组报告将据此写明每个人具体完成的工作。

---

## 0. 历史参考 SOP（早期“一人一个平台、按评论/300 条”口径，已被上方最新分工 SOP 取代）

> 本节写给组内实际执行采集的同学。**请完整读完第 0 节再开始跑**；第 1~8 节是实测数据结果、字段口径与技术原理备查。

### 0.1 分工方式与「铁律」（违反任何一条都可能导致账号被封或数据作废）

1. **一人只负责一个平台**：当前阶段 3 人分工——**组员 A = 当当**、**组员 B = 唯品会**、**组员 C = 淘宝**。不要把三个平台的进程挤在同一台电脑、同一个 IP 下同时跑。
2. **一人一账号、一网络**：唯品会和淘宝**各用各自己的账号**登录采集（淘宝尽量用正常购物的老号，别用刚注册的新小号）。不要把同一个淘宝/唯品会账号借给几个人同时爬。
3. **限速只许调高、不许调低**：代码写死了安全间隔硬下限（当当 `2.0s`、唯品会 `3.0s`、淘宝评论接口 `18s` 且 `62s` 内最多 `3` 次，默认 `--sleep` 分别为 `2.0`/`3.0`/`19.0`）。**不要改源码里的 `SAFE_MIN_SLEEP` 常量**，也不要在短时间连开多个终端跑同一平台。
4. **风控即停，绝不硬刚**：遇到滑块、验证码、`TFS`、`RGV587`、`x5sec`、登录失效，脚本会**立即停止（退出码 `2`）并保存已采部分**。绝不写循环脚本在退出后立刻自动重跑，绝不使用打码平台或绕过滑块的手段。
5. **100% 真实采集、绝不伪造标签**：所有数据必须是脚本运行时实时从平台接口/页面拉取的，**绝不拿公开数据集补齐条数**，绝不手工编造评论或价格。`truth_label` 列在采集阶段**恒为 `NA`**（后续统一按「虚假=1、真实=0、百分之九十不确定=2、百分之三四十虚假=3」人工/模型标注）。
6. **三核心缺一即弃**：代码在写入 CSV 前强制检查 `product_title`（标题）、`price`（正数价格）、商品官方图（`spu_image_urls` / `sku_image_urls`）。缺任一项的行**直接丢弃不写入**，并计入 `*_stats.json` 的 `skipped_rows_missing_core`。商品图绝不用买家秀图或用户头像冒充。
7. **绝对不要用 Excel 打开 CSV 后再「另存为 CSV」**！
   - 唯品会的 `spu_id`、`review_id` 是 **19 位数字**，Excel 另存 CSV 会把它变成 `1.94929E+18`，**后 4 位精度永久丢失、无法恢复**；
   - Excel 还可能把日期字符串改格式、改编码导致中文乱码。
   - **正确做法**：CSV 只由脚本生成和合并；想看数据，用我们提供的 `.xlsx` 预览文件，或在 Excel 里「另存为 `.xlsx`」查看（原 CSV 保持不动）。**绝不改动 38 列的名称和顺序。**
8. **登录态文件保密**：`*login_state.json` / `state*.json` 里装着你的登录 Cookie（等于账号密码）。不要发给同学、不要发群里、不要传 GitHub（仓库 `.gitignore` 已屏蔽）。

### 0.2 环境准备与网络自检（三平台通用，最先做）

**（1）安装 Python 与依赖**

- 安装 64 位 **Python 3.10 及以上**，安装时勾选 `Add python.exe to PATH`。
- 下载本仓库代码（`git clone https://github.com/xingchenyd/ecom-fake-review-crawlers.git` 或直接下载 ZIP 解压），在解压目录（能看到 `requirements.txt` 的目录）打开终端执行：

```bash
python -m pip install -r requirements.txt -i https://pypi.org/simple
```

（若默认 pip 源本身能正常下载，直接 `pip install -r requirements.txt` 也可以；`pypi.org` 较慢时可换 `-i https://mirrors.aliyun.com/pypi/simple/`。）

- 关于浏览器：脚本在 Windows 上优先调用系统自带的 **Microsoft Edge**（一般在 `C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe` 或 `C:\Program Files\Microsoft\Edge\Application\msedge.exe`），通常**不需要**运行 `playwright install`。如果你的电脑没有 Edge 或运行时报找不到浏览器可执行文件，再执行一次：`python -m playwright install chromium`。
- `verify_output.py`（验收工具）只用 Python 标准库，不装任何依赖也能跑。

**（2）代理与出口 IP 自检（决定淘宝/唯品会成败的关键）**

1. **关闭 Clash / V2Ray 的 TUN（虚拟网卡 / 全局接管）模式**。虽然三份代码的直连请求都设置了 `trust_env=False`（忽略系统 `HTTP_PROXY` 环境变量），但**挡不住 TUN 在网卡层把流量劫走到海外节点**。
2. 若使用代理软件，规则模式请确保国内电商域名走**中国大陆直连**。不要用中国香港、日本、美国等任何境外节点访问淘宝/唯品会——实测境外落地 IP 会让淘宝直接返回 `RGV587` 并强制踢登录。
3. 在浏览器地址栏打开 `https://myip.ipip.net` 或 `https://ip.sb`，确认显示的 IP 归属地是**中国大陆省市**（如「中国 湖南 长沙」）。**这一步必须做**，每次看到 IP 是海外就先关代理/关 TUN 再继续。
4. **校园教育网共享 IP 说明**：大家在同一个学校出口 IP 下采集时，当当 PC 网页域会被 WAF 405（我们的当当脚本走移动端+App 域，不受影响），唯品会的 `shopping` 搜索接口容易被 TFS 人机验证拦截（我们的唯品会 SOP 默认给你绕开该接口的 `--spu-ids-file` 直连方案）。能换到家里宽带或手机热点（4G/5G 流量，属干净国内动态 IP）时，选品扩池会更顺。

### 0.3 退出码速查与风控处置标准动作

三个爬虫与验收工具共用以下退出码语义：

| 退出码 | 含义 | 你必须执行的动作 |
| --- | --- | --- |
| `0` | 正常完成，达到目标条数（或 `--resume` 时已有条数已达标）；验收工具退出码 `0` 代表全部硬性核验 PASS | 运行 `verify_output.py` 复核，保存报告 |
| `1` | 参数错误（如淘宝没加 `--attach-cdp` 被安全门槛拦下、唯品会缺登录态 Cookie、商品清单文件路径写错）；或验收工具发现数据质量问题（FAIL） | 看终端第一行中文错误提示修正参数；验收 FAIL 时禁止交付，把 CSV 和 `*_verify_report.json` 发给组长 |
| `2` | **命中平台风控主动停止**（滑块 / `x5sec` / `RGV587` / `TFS` / WAF / 登录掉线）。已采集的部分已原子保存到 CSV | **当天立即停止**，不要换脚本立刻重试。打开浏览器看能否人工完成滑块或重新扫码登录；建议间隔数小时或隔天、确认国内 IP 后，在原命令末尾加 `--resume` 续跑 |
| `3` | 未触发风控，但候选商品池的真实可见评论已采完（池耗尽），未达到 `--limit` 目标条数 | 已采数据真实有效且已存盘。先跑验收看实际采到多少条；按对应平台的「扩池方法」往清单文件里补充新商品 ID/链接，再加 `--resume` 继续采 |
| `4` | **防误覆盖保护**：你指定的 `--out` 文件已存在且非空，但命令里既没加 `--resume` 也没加 `--overwrite`（或 `--resume` 的文件表头不是标准 38 列） | 想接着采加 `--resume`；想另存新批次换一个新 `--out` 文件名；确认不要旧数据了才加 `--overwrite` |

**断点保存可靠性**：三个爬虫都是**每采完一页就原子写入 CSV**（先写 `.tmp` 再 `os.replace` 替换），所以中途断网、误关终端、电脑休眠都不会损坏已有 CSV，最多损失当前正在请求的这一页。重新执行命令加 `--resume` 即可自动跳过已有 `review_id` 继续采。

### 0.4 三平台统一的 `--resume` 与 `--limit` 使用规则（非常重要）

- **`--limit` 指的是 CSV 里最终要有的「累计总条数」（包含 `--resume` 恢复的旧行），不是「本次新采多少条」！**
  - 例：文件已有 `300` 条，你想再新采 `300` 条让它变成 `600` 条 → 必须写 **`--limit 600 --resume`**。
  - 如果写 `--limit 300 --resume`，脚本发现文件里已经有 300 条 ≥ 目标 300，会不发任何请求直接退出码 `0`（这是设计如此，不是坏了）。
- **`--resume` 允许扩充商品池**：你可以往 `--seed-pids-file`（当当）/ `--spu-ids-file`（唯品会）/ `--items-file`（淘宝）里追加新的商品 ID 后加 `--resume` 运行：
  - 老商品：已采的 `review_id` 自动去重跳过，接着往后翻页采；
  - 新追加的商品：自动从第 1 页开始采。
- **两种方式选一种，别混用**：
  - **方式一（单文件累计续跑）**：一直用同一个 `--out`（如 `vip_total.csv`），每次把 `--limit` 往上加（3000 → 6000 → 10000 → 20000）并加 `--resume`。
  - **方式二（多批次文件最后合并，推荐给分多天/多人收数据）**：每批用不同 `--out` 文件名（如 `vip_day1.csv`、`vip_day2.csv`），**不加 `--resume`**（每批之间商品池尽量错开），最后用 `verify_output.py --merge` 合并去重（见 0.8 节）。注意：**同一批商品池反复新开文件跑 `--limit 300`，由于平台默认排序稳定，会反复采到排序最靠前的那批相同评论**，合并去重后数量涨不动——所以方式二每批一定要换/扩新商品池，或者用方式一 `--resume` 接着往后翻页。

---

### 0.5 组员 A：当当标准流程（免登录，无需准备 Cookie）

**原理一句话**：商品标题/价格/主图/类目/店铺来自移动端商品页 `product.m.dangdang.com`，评论来自官方 App 评论 JSON 接口 `api.dangdang.com/community/mobile/get_product_comment_list`（均匿名免登录）。评论字段含原生半星评分、精确到秒时间、真实下单 `sku_id`、原生点踩数 `review_dislike_count`（`total_useless_num`），`extra_json` 还存有自动好评数 `total_auto_count` 等判假强信号。

**第 1 步：先跑 300 条自测（仓库自带实测种子 `dangdang_pids.txt`）**

```bash
python dangdang_crawler.py --seed-pids-file dangdang_pids.txt --keywords "" --max-products 11 --limit 300 --sleep 2.2 --out dd_300.csv
python verify_output.py --csv dd_300.csv --platform dangdang --expect-rows 300
```

- 约 1~1.5 分钟跑完。看到验收 `PASS`（退出码 `0`）即说明本机网络与代码正常。
- 如果隔了几天跑，商品默认排序下前 300 条可能和以前测试那批有重叠——同一台机器自测不要覆盖以前的测试文件，换 `--out dd_selftest2.csv`。

**第 2 步：扩充商品池（目标 2 万条必读）**

- **为什么必须扩池**：当当大量商品页面显示的「评论总数」里，超时未评的**系统自动好评（`total_auto_count`）**占了大头，真实用户正文可能只有几条。脚本已内置 `--min-page1-reviews 10`（App 接口第 1 页真实返回的用户评论不足 10 条的商品直接淘汰，不进轮询池）。所以你需要准备足够大的候选池，让脚本自己筛出真实评论充足的商品。
- **准备候选池文件 `my_dd_pids.txt`**：一行一个纯数字 `pid`（**不要写注释文字**，文件名和每行格式参考仓库自带的 `dangdang_pids.txt`）。建议准备 **600~1500 个候选 `pid`**。
- **两种获取新 `pid` 的方法**：
  1. **手动浏览收集（最可控，品类搭配均匀）**：在手机浏览器或电脑浏览器打开 `http://search.m.dangdang.com/`，像普通顾客一样搜索具体实物品类词（如「全棉四件套」「收纳箱」「儿童积木」「电饭煲」「洗衣液」「保温杯」「休闲鞋」「猫粮」「洗发水」等，避开过于宽泛的词被图书占满），点进有销量的商品，复制地址栏 `pid=` 后面的数字。
  2. **脚本关键词自动选品**：命令里保留 `--keywords`（如 `--keywords "四件套,洗衣液,零食坚果,儿童玩具,收纳箱,保温杯,电饭煲,抽纸"`），脚本按销量排序（`--sort-type sales_1`）搜索，并默认过滤图书（`is_publication='1'` 或类目 `01.` 开头；想看图书评论研究可显式加 `--include-books`）。关键词候选还要满足 `--min-review-count`（默认 40）和上面的真实评论第 1 页门槛才会入池。

**第 3 步：分批跑 2 万条（推荐单文件累计 `--resume`）**

```bash
# 第 1 批（目标累计 5000 条；--max-products 控制本轮最多入池商品数，--max-pages-per-product 默认 40，这里调到 100）
python dangdang_crawler.py --seed-pids-file my_dd_pids.txt --keywords "" --max-products 80 --max-pages-per-product 100 --limit 5000 --out dd_total.csv

# 第 2 批（往 my_dd_pids.txt 补充新 pid 后，目标累计 10000；老商品已采空的会自动跳过重查一次确认后淘汰）
python dangdang_crawler.py --seed-pids-file my_dd_pids.txt --keywords "" --max-products 160 --max-pages-per-product 100 --limit 10000 --resume --out dd_total.csv

# 后续依次把 --limit 改为 15000、20000 并带 --resume；也可穿插 --keywords 让脚本自动补充搜索候选
```

- **耗时与安全**：纯评论请求约 1~1.5 小时量级（含选品入池校验约 2~3 小时），间隔保持 `>=2.0s`。虽然免登录，**也不要三个人在同一校园 IP 下同时猛跑当当**（同一出口 IP 频率叠加仍可能触发 WAF），最好各用各的网络（宿舍宽带/手机热点/家里）。

---

### 0.6 组员 B：唯品会标准流程（需登录，默认走真 `spuId` 直连避开搜索风控）

**原理一句话**：唯品会评论接口 `queryBySpuId_for_pc` 只认真 `spuId`（19 位长数字，`69...` 开头的是 `goodsId/productId`，**不是** `spuId`！）。脚本逐行强制校验返回的 `spuIdStr == 请求的 spuId`，不一致直接丢弃（实测 0 行不一致），防止张冠李戴。

**第 1 步：导出你的唯品会登录态（第一次运行或 Cookie 过期时做一次）**

```bash
python export_login_state.py --platform vip --out vip_login_state.json
```

- 会自动弹出一个独立的 Edge 窗口打开唯品会首页。你在里面点「登录」，用手机唯品会 App 扫码登录。
- 脚本每 2 秒自动检测 `PASSPORT_ACCESS_TOKEN` Cookie，登录成功后再等 5 秒自动保存 `vip_login_state.json` 并关闭该专用窗口，终端显示 `[成功] 登录态已保存并校验通过`。全程不需要手动按 F12 复制 Cookie。
- 下次再运行采集前如果间隔了很多天导致接口提示登录失效/非成功 `code`，重新跑一次上面这条导出命令即可。

**第 2 步：先跑 300 条自测（用仓库自带的 `vip_spus.txt`，跳过易被拦的 `shopping` 搜索接口）**

```bash
python vip_crawler.py --state vip_login_state.json --spu-ids-file vip_spus.txt --limit 300 --sleep 3.0 --out vip_300.csv
python verify_output.py --csv vip_300.csv --platform vip --expect-rows 300
```

- 正常情况下约 1~2 分钟跑完。若个别 SPU 的默认排序评论页数比测试时少导致总数未到 300（退出码 `3`），扩充 `spuId` 池后用 `--resume` 继续即可（见下一步）。

**第 3 步：扩充真实 `spuId` 池（从 300 条到 2 万条的核心工作）**

仓库自带的 16 个 `spuId` 只够几百到一千条量级，要采 **2 万条**必须准备**几百到一千个以上不同商品的真实 `spuId`**（覆盖尽量多的品牌与类目，评论多样性才好）。两种方式任选：

- **方式 A：关键词自动两段式（推荐在家庭宽带 / 手机热点干净国内 IP 下用）**
  不指定 `--spu-ids` 时，脚本自动走 `search/product/rank` 搜 `productId` → `module/list/v2` 批量换真 `spuId` 的正确两段式链路：

  ```bash
  python vip_crawler.py --state vip_login_state.json --keywords "连衣裙,羽绒服,卫衣,运动鞋,面膜,四件套,保温杯,零食坚果,箱包,洗护" --search-pages-per-kw 3 --limit 2000 --sleep 3.0 --out vip_kw_b1.csv
  ```

  若终端提示 `Captcha by TFS` / `code=11000`（退出码 `2`），说明当前 IP 的 `shopping` 搜索接口被人机验证保护——**立即停止，不要重试**，改用下面的方式 B，或换手机热点等干净 IP 再试。

- **方式 B：校园 IP 也能用的手动收集真 `spuId` 方法（走正常网页浏览，零额外请求压力）**
  1. 用你日常登录了唯品会的浏览器正常打开唯品会，搜索「连衣裙」「运动鞋」等词，点进商品详情页。
  2. 往下滚动页面直到「商品评价 / 买家秀」区域加载出来（也可以点一下评论的第 2 页）。
  3. 按键盘 `F12` 打开开发者工具，任选一种方法拿到**真实的 `spuId`**：
     - **界面点击法**：切到 `网络 (Network)` 标签 → 筛选框输入 `queryBySpuId` → 点一下评论区翻页触发新请求 → 点击列表里出现的请求 → 在右侧「标头 (Headers)」的请求 URL 中找到参数 `spuId=` 后面那串约 19 位的数字，复制下来。
     - **控制台复制法**：切到 `控制台 (Console)` 标签，粘贴下面这行代码并回车（原理：读取浏览器性能日志里**官方页面自己刚发过的评论请求 URL** 中的 `spuId` 参数，纯只读）：

       ```javascript
       performance.getEntriesByType('resource').map(e=>e.name).filter(u=>u.includes('queryBySpuId_for_pc')).map(u=>(u.match(/[?&]spuId=(\d+)/)||[])[1]).filter(Boolean)
       ```

       回车后会返回一个数字字符串数组，例如 `['1949291915255975936', ...]`，这些就是当前页真实评论接口使用的 `spuId`。把不重复的追加进你的 `my_vip_spus.txt`。
  - **特别提醒**：**不要**把商品详情页网址 `https://detail.vip.com/detail-10020688-6922210675218713478.html` 里 `6922...` 那段当成 `spuId`——那是 `goodsId/productId`，拿它当 `spuId` 正是旧版代码串评论、触发风控的根源！
  - 文件格式要求：`my_vip_spus.txt` **一行一个纯数字 `spuId`**（也支持逗号分隔），**不要写带数字的注释说明文字**。

**第 4 步：分批跑 2 万条**

```bash
# 第 1 批
python vip_crawler.py --state vip_login_state.json --spu-ids-file my_vip_spus.txt --limit 5000 --sleep 3.0 --out vip_total.csv

# 往 my_vip_spus.txt 补充新收集的 spuId 后，续跑到累计 10000、15000、20000
python vip_crawler.py --state vip_login_state.json --spu-ids-file my_vip_spus.txt --limit 10000 --sleep 3.0 --resume --out vip_total.csv
```

- **唯品会 `--resume` 为什么从第 1 页起重扫**：唯品会部分商品单页不满 20 条（实测有 5 条、3 条、2 条一页的情况），如果按「已有条数 ÷ 20」猜下一页会漏评论。所以续跑时从第 1 页开始翻，遇到已采过的 `review_id` 自动跳过（重扫历史页时不计入停滞退出计数），翻到没采过的页继续入库，保证一条不漏也不重复。
- **间隔纪律**：任意两次接口请求间隔 `>=3.0s`（代码强制），命中一次 TFS 人机验证当天该 IP 即停手。

---

### 0.7 组员 C：淘宝/天猫标准流程（需登录，强制 `--attach-cdp` 连接真实浏览器）

**为什么代码只允许 `--attach-cdp`（已实测验证的安全硬门槛，勿绕过）**：
- 实验 1：纯 Python `requests` 调 mtop 评论接口，前 7 页正常，**第 8 页返回 `punish/x5sec` 并连带把浏览器里的淘宝账号强制登出**（Python 的 TLS 指纹与真实浏览器不同）。
- 实验 2：在新开的干净 Edge 目录里只注入登录 Cookie（不带 `--attach-cdp` 的独立模式），商品元数据能打开，但评论接口**第 1 次请求就返回 `RGV587_ERROR::SM`**——因为全新浏览器缺少老号日常浏览积累的风控设备 Cookie（`isg`/`tfstk`/`cna` 等）与本地环境信任。
- 实验 3（唯一稳定成功的路径）：**连接你自己手动登录的真实 Edge（`--attach-cdp`），在商品详情页内用 `<script>` 发官方 JSONP**（原生浏览器 TLS/HTTP2 指纹、页面 Referer、浏览器实时 `_m_h5_tk` 签名、完整设备 Cookie），配合 `--sleep 19` 和 `62s ≤ 3 次` 配额，实测连续请求全部 `SUCCESS` 跑通 300 条。代码已默认禁用另外两种高危模式，按下面步骤做即可。

**第 1 步：用专用 CDP 模式启动 Edge 并登录淘宝**

1. 用 `Win + R` 或打开「命令提示符 (CMD)」执行下面这条命令（如果你日常 Edge 已打开也没关系，因为这里指定了**独立的 `--user-data-dir` 目录**，会作为独立进程启动，不影响你平时的浏览器）：

   **CMD（命令提示符）复制这一行：**
   ```bat
   start "" "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --remote-debugging-port=9222 --user-data-dir="%USERPROFILE%\ecom_tb_cdp_profile" "https://www.taobao.com/"
   ```

   **PowerShell 复制这一行（二选一即可）：**
   ```powershell
   & "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --remote-debugging-port=9222 --user-data-dir="$env:USERPROFILE\ecom_tb_cdp_profile" "https://www.taobao.com/"
   ```

   （若提示找不到路径，去 `C:\Program Files\Microsoft\Edge\Application\msedge.exe` 检查你的 Edge 是否装在无 `(x86)` 的目录，替换引号内路径即可。）

2. **检查 CDP 端口是否生效**：在这个刚打开的 Edge 窗口里新建一个标签页，地址栏输入 `http://127.0.0.1:9222/json/version` 回车。能看到一大段 JSON（含 `"Browser": "Edg/..."`）说明端口正常。如果显示「无法访问此网站」，先把这个专用 Edge 窗口关掉，并检查任务管理器里有没有残留的该 profile 进程，然后重新执行第 1 步命令。
3. 在这个窗口里点击淘宝左上角「亲，请登录」，**用手机淘宝 App 扫码登录**。确认淘宝首页右上角显示出你的淘宝昵称。
4. **简单预热**：手动在页面里随便搜索「咖啡」「收纳盒」并点开 2~3 个商品页面停留十几秒，让浏览器有正常浏览轨迹。登录窗口保持开着（采集期间**不要关闭这个窗口**）。

**第 2 步：跑 300 条自测（仓库自带商品清单 `taobao_items.txt`）**

```bash
python taobao_crawler.py --mode browser --attach-cdp http://127.0.0.1:9222 --items-file taobao_items.txt --limit 300 --sleep 19 --meta-html-dir meta_cache --out tb_300.csv
```

- 约 **5~8 分钟**（因为每次评论接口调用间隔 ≥19 秒，这是为了保护你账号故意压慢的，**绝对不要调低**）。
- 脚本在采集期间会复用窗口里的一个商品标签页顺序打开商品（天猫会自动跳 `detail.tmall.com`，脚本已兼容），请不要在那个标签页里手动乱点其他网址。爬虫结束时**只断开脚本连接，不会关闭你的浏览器窗口，也不会让你掉线**。
- 跑完后验收：
  - 若行数正好 300：`python verify_output.py --csv tb_300.csv --platform taobao --expect-rows 300`
  - 若商品评论排序波动导致退出码 `3` 差几条没满 300：先跑 `python verify_output.py --csv tb_300.csv --platform taobao --min-rows 280` 确认数据质量合格，然后往 `taobao_items.txt` 里多放几个新商品链接，用 `--resume --limit 300` 补满。

**第 3 步：准备大批量商品链接池 `my_tb_items.txt`（2 万条建议 100~200 个商品）**

- 在这个已登录的 Edge 窗口（或你自己日常已登录淘宝的浏览器）里，像正常购物一样逛淘宝/天猫搜索与类目页，挑选**有真实买家秀、评论数较多、不同店铺/不同品类**的商品。
- 复制**浏览器地址栏里的完整链接**（形如 `https://item.taobao.com/item.htm?id=123456789012` 或 `https://detail.tmall.com/item.htm?id=...`）或纯数字商品 `id`。
- **不要直接复制淘口令（如 `￥xxxx￥`）或 `m.tb.cn` 短链**：淘口令解析不出 ID；短链先在浏览器里打开等它跳转成带 `id=` 的长链接后再复制。
- 写入 `my_tb_items.txt`，**一行一个链接或纯数字 ID**（不要写注释文字）。默认单商品最多采 30 页（600 条），下面的命令把 `--max-pages-per-item` 设为硬上限 `50`（1000 条/商品），因此 **80~150 个评论较丰富的商品足以支撑 2 万条**；为了研究样本多样性，建议准备 100~200 个跨店铺商品。

**第 4 步：分 3~4 天采满 2 万条（保护账号的核心安排）**

不要试图单账号一天连续冲 2 万条（约 1000 次 mtop 调用，即使间隔 19s 也很容易被风控盯上）。按 **3~4 天**分摊，每天 5000~6000 条：

```bash
# 第 1 天：目标累计 5000 条（约 250 页，含限速与商品页加载预计 2~2.5 小时）
python taobao_crawler.py --mode browser --attach-cdp http://127.0.0.1:9222 --items-file my_tb_items.txt --limit 5000 --sleep 19 --max-pages-per-item 50 --meta-html-dir meta_cache --out tb_total.csv

# 第 2 天：确认仍是同一窗口登录态且 IP 为国内后，目标累计 11000（若中途关过 CDP 窗口，重新执行第 1 步启动命令并确认登录即可，--resume 靠 CSV 恢复数据）
python taobao_crawler.py --mode browser --attach-cdp http://127.0.0.1:9222 --items-file my_tb_items.txt --limit 11000 --sleep 19 --max-pages-per-item 50 --meta-html-dir meta_cache --resume --out tb_total.csv

# 第 3 天：目标累计 16500（把 --limit 改为 16500，其余不变，带 --resume）

# 第 4 天：目标累计 20000（把 --limit 改为 20000，其余不变，带 --resume）
```

- **`--meta-html-dir meta_cache` 的好处**：第一次打开某商品页时自动把 HTML 存到 `meta_cache/tb_meta_<商品ID>.html`；之后续跑或跨天补采同一商品时直接读本地缓存，**不再重复打开商品页**，既快又减少页面访问频率。缓存里的价格是首次抓取时点的价格快照；如果你希望跨周采集时刷新价格快照，删掉 `meta_cache` 里对应的 `tb_meta_<商品ID>.html` 即可。
- **中途触发滑块或掉线（退出码 `2`）怎么办**：
  1. 脚本已经自动把已采数据写入 `tb_total.csv` 并保留浏览器标签页，**不会退出关你浏览器**。
  2. 切到那个 Edge 窗口，如果当前页或弹窗有滑块拼图，**手动滑一下**；如果跳到了登录页，**重新扫码登录**。
  3. 不要马上重跑！休息几十分钟到几小时（若频繁触发就隔天再跑），确认网络仍是国内 IP 后，重新执行**当天那条带 `--resume` 的命令**，即可接着断点继续采。
  4. 如果 `--resume` 时你又往 `my_tb_items.txt` 里加了新商品链接，完全支持：老商品按已采条数推算下一页，新商品从第 1 页开始采。

---

### 0.8 验收、多批次合并与交付组长（三人通用收尾流程）

**1. 数据验收（每次交付前必跑，几秒内完成）**

`verify_output.py` 会对 CSV 做以下**硬性检查**（任一不过即判 `FAIL`、退出码 `1`）：
- 38 列 `FIELDS` 名称与顺序逐字一致，`platform` 与指定平台一致；
- 三核心 100%：标题非空非 `NA`、价格为有限正数、商品图（`spu_image_urls` 或 `sku_image_urls`）为非空合法 `http(s)` URL 数组；
- **商品图与买家秀图 0 混用**：每一行的商品图集合与该行的 `review_image_urls` 买家秀图集合交集必须为 `0`；`review_image_urls` 必须是 JSON 数组（无图为 `"[]"`）；
- `review_id` 与 `record_id` 非 `NA` 且全表唯一（杜绝拿重复评论凑数）；
- `review_date` 全部为合法 `YYYY-MM-DD`；`review_time` 全部为 `HH:MM:SS` 或 `NA`（不允许拿日期冒充时分秒）；
- `truth_label` 全部为 `NA`（防止把未标注数据误标或伪造标签）；
- `user_id` 为 `"NA"` 或 16 位小写十六进制加盐哈希（防止明文用户 ID 外泄）；
- `extra_json` 等 JSON 列可正常解析。

**注意区分「验收 FAIL」与「正常字段缺失」**：上面检查的是真实性、结构与安全契约。而像唯品会 `spu_review_count`（计数接口需签名，平台不给未签名总数）、淘宝 `review_time`（接口只给到日）、唯品会/淘宝 `review_dislike_count`（接口不返回点踩总数）等为 `NA` 属于**平台客观不提供**，验收报告里会列出填充率供参考，**不会因此判 FAIL**（逐字段原因见第 6 节）。

验收命令：

```bash
# 验收单次测试 300 条（精确行数）
python verify_output.py --csv dd_300.csv --platform dangdang --expect-rows 300

# 验收大批量（比如要求至少 2 万条，超过也可以）
python verify_output.py --csv tb_total.csv --platform taobao --min-rows 20000
```

终端会打印逐项 `[OK]` 或 `[FAIL]` 和 `总判定：PASS / FAIL`，同时在同目录生成 `<文件名>_verify_report.json`。

**2. 多批次文件合并去重（如果你用了「每天一个 CSV」的方式）**

```bash
# 例：当当把三批文件合并（自动按 review_id 去重、重算样本内 SKU 计数、再自动跑全套验收）
python verify_output.py --merge dd_b1.csv dd_b2.csv dd_b3.csv --out dd_final_20000.csv --platform dangdang --min-rows 20000
```

- 合并后的 CSV 仍是标准 38 列、UTF-8-SIG 编码。
- 若合并去重后总行数少于 `--min-rows`（退出码 `1`，原因是 `row_count_min` 未达标而不是数据造假），说明几个批次的商品池重叠较多、重复评论被剔除了——这时只需针对**新商品池**再补采一批加入 `--merge` 列表重新合并即可。
- `--merge` 的输出文件 `--out` 不能和任何一个输入文件同名（防止自我覆盖），输出已存在时需加 `--overwrite` 才会覆盖。

**3. 交什么给组长（重要）**

每人把自己平台最终合格的数据通过**课程组指定的内部渠道（微信群文件 / QQ / 邮箱 / 课程平台，不要传到公开 GitHub）**发给组长，共 2~3 个文件：

1. `xxx.csv`（原始采集结果或合并去重后的结果，**绝不经过 Excel 另存**）；
2. `xxx_verify_report.json`（由 `verify_output.py` 生成，里面包含逐项核验结论与 38 列填充率）；
3. （可选附上）`xxx_stats.json`（爬虫自动生成的运行统计，含请求次数、耗时、丢弃行数等溯源信息）。

**组长快速复核方法**（拿到 3 个平台的 CSV 后，在任意目录对各自文件运行下面三条命令，每条几秒钟出结果）：

```bash
python verify_output.py --csv dd_final.csv --platform dangdang --min-rows 20000
python verify_output.py --csv vip_final.csv --platform vip --min-rows 20000
python verify_output.py --csv tb_final.csv --platform taobao --min-rows 20000
```

三条都显示 `PASS` 且退出码为 `0`，即可确认三份数据**格式完全统一（38 列逐字一致）、商品标题/价格/商品图 100% 齐全、商品图与买家秀图无混用、无重复评论、`truth_label` 全部待标（NA）、无伪造标签**，可直接进入后续文本挖掘与「商品图与文不符」多模态判假流程。

---


## 1. 本次实测结果速览（三平台各 300 条，全部真实爬取）

| 指标 | 当当 (`dangdang`) | 唯品会 (`vip`) | 淘宝 (`taobao`) |
| --- | --- | --- | --- |
| CSV 行数 | 300 | 300 | 300 |
| 38 列完全一致 | 是（`columns_exact_match_38=True`） | 是（`columns_exact_match_38=True`） | 是（`columns_exact_match_38=True`） |
| 唯一 `review_id` 数 | 300 | 300 | 300 |
| 覆盖 SPU 商品数 | 11 | 16 | 4 |
| 覆盖店铺/品牌编号数 | 4 个编号（4 个店名/品牌名） | 14 个编号（14 个店名/品牌名） | 4 个编号（4 个店名/品牌名） |
| 标题填充 | 300/300（100.0%） | 300/300（100.0%） | 300/300（100.0%） |
| 价格正数填充 | 300/300（100.0%） | 300/300（100.0%） | 300/300（100.0%） |
| 商品图填充（规格图或主图） | 300/300（100.0%） | 300/300（100.0%） | 300/300（100.0%） |
| 带买家秀图评论数（真实带图率） | 53（17.7%） | 129（43.0%） | 33（11.0%） |
| 商品图与买家秀图重叠行数 | 0 | 0 | 0 |
| `user_id` 脱敏填充（不同用户数） | 300/300（275 个） | 300/300（295 个） | 300/300（187 个） |
| `review_date` 规范率 | 300/300 | 300/300 | 300/300 |
| `truth_label` 全为 `NA` | True | True | True |
| 是否需要登录 | **否（匿名可采）** | **是**（`.vip.com` 登录 Cookie，含 `PASSPORT_ACCESS_TOKEN`） | **是**（淘宝登录会话） |
| 最终达标段运行耗时 / 请求数 | 57.3s / 27 次请求（target_reached） | 66.21s / 23 次请求（target_reached） | 最后一次 `--resume` 段 149.76s / 8 次 mtop 调用（target_reached）；300 条由分段 `--resume` 累计合并 |

> 样本品类/品牌结构说明：当当本批 300 条为**非图书实物商品**（一级类目分布：食品（142 条）、家居家纺（118 条）、玩具童车（40 条）），覆盖 11 个 SPU、4 个店铺主体（便于做实物商品外观、颜色、规格、包装与标题参数之间的图文一致性研究，避免图书封面“图即是文”干扰多模态判假）；唯品会覆盖 16 个真 `spuId`、14 个品牌店铺主体；淘宝覆盖 4 个商品（4 个店铺）。

## 2. 登录要求与风控问题答疑（为什么当当没弹登录？为什么另外两个被风控？）

### 2.1 当当：没让你登录不是漏了——PC 域名是 IP 级 WAF 硬阻断，登录也不能解决；移动端域名匿名免登录可采

- 当当 PC 域 `product.dangdang.com` 在本次校园教育网共享出口 IP 下被**阿里云 WAF 按 IP 信誉硬阻断**：返回 HTTP 200 包装的 `<title>405</title>` 阻断页（「由于您访问的URL有可能对网站造成安全威胁，您的访问被阻断」）。该页面**没有滑块、没有验证码、没有登录框**；实测有头 Edge 浏览器、`curl_cffi` 模拟 Chrome TLS 指纹均被拦在 405。**因此即使登录账号也绕不开这个 IP 级 WAF，它根本不是登录墙。**
- 当当的移动端域名 **`product.m.dangdang.com`**、**`search.m.dangdang.com`** 与 App 接口域名 **`api.dangdang.com`** 不在该 WAF 封锁策略内：零 Cookie、零登录态、零签名直连全部 HTTP 200。代码用移动端商品页 `product.php?pid=...` 取标题/价格/划线价/主图/类目/店铺/简介，用官方 App 评论接口 `api.dangdang.com/community/mobile/get_product_comment_list`（`page_size=20`）取评论 JSON（真实 `cust_id`、精确到秒的 `creation_date`、原生点踩数 `total_useless_num`、点赞数、买家秀大图 `big_img`、商家回复、确认收货时间、是否已购标记）。
- **为什么不用移动端 HTML `review.php` 采非图书？（两个重要实测发现）**：①对非图书商品（`is_book=0`），`review.php?action=get_review_info` 只是空壳（SSR `<li>` 为空、PHP dump `review_list=array(0)`），评论原本由 App/前端接口异步加载；②商品页显示的「评论总数」包含大量**超时自动好评**：App 接口 `summary` 中 `total_comment_num = 真实非自动评论 + total_auto_count`（实测多款非图书 318 条总数全是自动好评 `total_auto_count=318`），而 `review_list` 只返回**真实可见的用户正文评论**。代码将 `total_auto_count` 与非自动估算值写入 `extra_json.spu_summary_total_auto_count` / `spu_non_auto_review_estimate`，这本身就是识别刷好评的宝贵原生特征。
- 所以当当代码已全面切换到移动端域名（注意该移动端仅开放 HTTP，HTTPS 握手会报密码套件不匹配，代码统一用 HTTP），**完全不需要登录**。仍有两个环境层面的注意点：①若开启 Clash **TUN 全局模式**把流量导去海外节点，任何域名都会异常（403/502/SSL 握手失败），必须走国内直连；②校园网系统 DNS 偶有瞬时解析失败（`Errno 11001`），代码内置了进程内 IP 缓存 + 阿里 DoH（`dns.alidns.com`）自动刷新 + 网络瞬时异常退避重试（重试仅限网络层超时/断连，绝不重试风控页）。

### 2.2 淘宝与唯品会：确实与代理 / 出口 IP / 调用方式有关，具体根因已全部查明

1. **代理环境变量劫持（已解决）**：运行沙箱设置了 `HTTP_PROXY` / `HTTPS_PROXY`（指向本地转发端口），Python `requests` 默认 `trust_env=True` 会走该代理；若代理落地在海外（实测海外落地 IP 访问淘宝会返回 `RGV587_ERROR::SM` 并跳 `login.jhtml?from=sm`），第一请求就风控。**三份代码的直连请求现已全部强制 `session.trust_env = False` 国内直连**（淘宝默认 `--mode browser` 走浏览器自身网络栈发请求）。但注意：**如果 Clash 开了 TUN 模式（虚拟网卡全局接管）**，`trust_env=False` 也挡不住流量被路由到海外！爬国内电商请务必关闭 TUN，或切「规则/直连」模式并确认浏览器落地 IP 在中国大陆。
2. **淘宝风控根因（TLS 指纹 + 评论接口风控）**：
   - 纯 Python `requests` 直连调 `mtop.taobao.rate.detaillist.get/6.0`：新登录账号前 7 页（140 条）全部成功，**第 8 次请求返回 `punish/x5sec` 处罚页**，并连带使浏览器中的淘宝会话被强制登出。根因是 **CPython/OpenSSL 的 TLS 指纹与真实浏览器不同**，连续调用后被 mtop 识别为非浏览器客户端。命中后立即按纪律停止、请用户重新登录，绝不硬刚重试。
   - **当前解决方案（已实测跑通 300 条，0 次风控）**：默认 `--mode browser`（配合强制的 `--attach-cdp`）把评论请求放回**真实有头浏览器的商品详情页内**，用官方 `<script>` JSONP 调用 `mtop.taobao.rate.detaillist.get/6.0`（浏览器原生 TLS/HTTP2 指纹 + 当前商品页 Referer + 浏览器实时 `_m_h5_tk` 签名 + 实时 Cookie），商品元数据直接读同一商品页 HTML 内嵌 hydration JSON `loaderData.home.data.res`（标题、SKU 价格表 `skuCore.sku2info`、规格图 `skuBase.props`、店铺星级与 DSR、发货地 `deliveryFromAddr`、主图 `item.images`），**全程不调用容易触发处罚的商详 `pcdetail.data.get` API，也不抓显示「访问异常提示」的 PC 评论区 DOM**（实测页面中部评论组件显示「访问异常」不影响内嵌商品 JSON 与 JSONP 评论接口正常返回）。
   - **严格限速与配额保护**：任意两次调用最小间隔默认 `19s`（硬下限 `SAFE_MIN_SLEEP=18.0s`，只能调高）且 **62 秒滑动窗口最多 3 次请求**；`TOKEN_EXOIRED`/`TOKEN_EMPTY` 最多间隔重签 1 次；一旦命中 `RGV587`/`punish`/`x5sec`/`USER_VALIDATE` 或页面跳转 `login.taobao.com`/`_____tmd_____` 立即抛 `RiskBlocked`（退出码 2），绝不自动重试。
   - **断点续跑**：若运行途中账号被风控或掉线，脚本立即停止并保留已写 CSV。你在浏览器里重新登录或手动完成验证后，加 `--resume` 重新执行相同命令即可按各商品已采条数推算起始页继续采集，`review_id` 全局去重。
3. **唯品会风控根因（旧代码 Bug + 教育网 IP 信誉叠加）**：
   - 旧代码误把搜索接口返回的 `pid`（19 位 `69...` 开头，实为 **`productId`**）直接当 `spuId` 传给评论接口，导致服务端回退返回**其它 SPU 的评论**（大量重复且与请求 SPU 不符），第 18 个请求触发 `Forbidden by TFS (code 11000)`。
   - 参考开源实现（`Rockobass/vip-spider` 等）核对正确链路：搜索拿到的是 `productId`，必须经 `module/list/v2`（参数 `productIds`）批量换取**真 `spuId`** 后才能调评论接口 `queryBySpuId_for_pc`。代码已内置该两段式转换，并**逐行强校验 `reputationProduct.spuIdStr == 请求的 spuId`**（不一致丢弃并计入 `skipped_rows_spu_mismatch`，本次实测为 `0`）。
   - 当前校园教育网共享 IP 上，唯品会 `shopping` 域的 `search/product/rank` 和 `module/list/v2` 即使在真实页面内发 JSONP 也会返回 `Captcha by TFS`（`code:11000`）；但 `reputation` 域的评论接口 `queryBySpuId_for_pc` 携带登录 Cookie（`PASSPORT_ACCESS_TOKEN`）、以商品详情页为 Referer、传入**真实 `spuId`** 时稳定返回 `code=1` 纯 JSON。因此代码提供两种模式：
     - **关键词自动两段式模式**（默认 `--keywords`，适合干净国内住宅宽带 IP）：搜索 → `module/list/v2` 换真 `spuId` → 拉评论；
     - **`--spu-ids` / `--spu-ids-file` 直连模式**（本次 300 条实测采用）：传入已知真实 `spuId`，**完全跳过被 TFS 人机验证拦截的 `shopping` 接口**，只采评论接口，安全间隔 ≥3.0s，跨 SPU 轮询翻页（部分 SPU 首页不足 20 条），约 1 分钟稳定跑完 300 条、0 风控。

## 3. 如何准备登录态与浏览器连接（简明版，详细逐步说明见第 0 节 SOP）

- **当当**：无需登录、无需 Cookie，直接运行。
- **唯品会**：需 `--state` 指向含 `.vip.com` 登录 Cookie（必须有 `PASSPORT_ACCESS_TOKEN`）的 Playwright `storage_state` JSON。
  **一键导出方法（推荐）**：直接运行 `python export_login_state.py --platform vip --out vip_login_state.json`，在弹出的专用 Edge 窗口扫码登录即可自动生成并校验该文件（代码只提取 `vip.com` 域 Cookie 并强制 `trust_env=False` 国内直连）。
- **淘宝**：**必须**使用 `--mode browser --attach-cdp http://127.0.0.1:9222` 连接你**已手动登录好淘宝**的 Edge 窗口（默认安全门槛禁止非 CDP 注入 Cookie 与纯 Python 模式，原因见 0.7 节实测证据）：

**CMD（命令提示符）启动专用 Edge：**
```bat
start "" "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --remote-debugging-port=9222 --user-data-dir="%USERPROFILE%\ecom_tb_cdp_profile" https://www.taobao.com/
```

**PowerShell 启动专用 Edge：**
```powershell
& "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --remote-debugging-port=9222 --user-data-dir="$env:USERPROFILE\ecom_tb_cdp_profile" "https://www.taobao.com/"
```

（若你的 Edge 装在 `C:\Program Files\Microsoft\Edge\Application\msedge.exe`，请相应替换路径。）在该窗口扫码登录淘宝、确认右上角显示你的昵称后，再运行淘宝脚本。爬虫结束时**只断开 CDP 连接（不关闭你的浏览器窗口和登录态）**。期间若掉线或遇滑块，在该窗口手动处理后加 `--resume` 续跑。

## 4. 安装依赖、参数说明与运行命令

```bash
pip install -r requirements.txt -i https://pypi.org/simple
# Windows 代码优先调用系统自带 msedge.exe；若系统无 Edge 可执行 python -m playwright install chromium
```

> 依赖说明：`requests` 用于国内直连，`beautifulsoup4` + `lxml` 解析 HTML，`playwright` 用于浏览器内 JSONP、页面内嵌 JSON 提取和扫码登录态导出。

**仓库文件清单**：

| 文件 | 作用 |
| --- | --- |
| `dangdang_crawler.py` | 当当爬虫（免登录，移动端商品页 + App 评论 JSON 接口） |
| `vip_crawler.py` | 唯品会爬虫（需 `--state`，真 `spuId` 直连或关键词两段式，逐行强校验 SPU 一致） |
| `taobao_crawler.py` | 淘宝/天猫爬虫（需 `--attach-cdp`，商品页内嵌 JSON + 浏览器内 JSONP） |
| `export_login_state.py` | 扫码登录自动导出 `storage_state` 工具（主要用于唯品会） |
| `verify_output.py` | 38 列数据硬性验收 + 多批次合并去重工具（仅标准库，退出码明确） |
| `dangdang_pids.txt` | 已实测有充足真实评论的当当非图书种子 `pid` 清单（11 个） |
| `vip_spus.txt` | 已实测的真实唯品会 `spuId` 清单（16 个，开箱自测用） |
| `taobao_items.txt` | 已实测的淘宝商品链接清单（4 个，开箱自测用） |
| `requirements.txt` / `.gitignore` | 依赖清单 / 防登录态与数据 CSV 误入库规则 |

**通用文件参数**：当当 `--seed-pids-file`、唯品会 `--spu-ids-file`、淘宝 `--items-file` 均支持一行一个 ID/链接（或逗号分隔）读取清单文件。显式传入清单文件时**不再混入代码内置默认种子**，避免清单里只有你要的商品却混入了默认商品。清单文件里请只写纯数字 ID 或完整商品链接，不要写带数字的注释行。

### 4.1 当当（免登录，默认 300 条）

```bash
# 开箱自测（用自带种子清单，纯非图书实物）
python dangdang_crawler.py --seed-pids-file dangdang_pids.txt --keywords "" --max-products 11 --limit 300 --out dd_300.csv

# 不传任何种子参数时，默认用内置种子 + 默认品类关键词（自动过滤图书，除非加 --include-books）
python dangdang_crawler.py --limit 300 --out dd_default.csv

# 大批量：扩充清单后 --resume 累计续跑（注意 --limit 为累计总条数）
python dangdang_crawler.py --seed-pids-file my_dd_pids.txt --keywords "" --max-products 150 --max-pages-per-product 100 --limit 10000 --resume --out dd_total.csv

# 如需研究图书评论虚假，加 --include-books 并配置关键词（输出到新文件）
python dangdang_crawler.py --include-books --keywords 三体,活着 --limit 300 --out dd_books.csv
```

### 4.2 唯品会（需 `--state`，默认 300 条）

```bash
# 首次先扫码导出登录态
python export_login_state.py --platform vip --out vip_login_state.json

# 方式 A（真 spuId 直连模式，跳过 campus IP 易触发 TFS 的 shopping 接口，本次实测采用）
python vip_crawler.py --state vip_login_state.json --spu-ids-file vip_spus.txt --limit 300 --out vip_300.csv

# 方式 B（关键词自动两段式 productId -> module/list/v2 真 spuId，推荐在干净国内住宅宽带/手机热点 IP 下使用）
python vip_crawler.py --state vip_login_state.json --keywords 连衣裙,运动鞋,面膜 --limit 300 --out vip_kw_300.csv

# 大批量累计续跑（从第 1 页重扫自动跳过已采 review_id）
python vip_crawler.py --state vip_login_state.json --spu-ids-file my_vip_spus.txt --limit 5000 --resume --out vip_total.csv
```

### 4.3 淘宝（需登录，强制浏览器内 JSONP + `--attach-cdp`）

```bash
# 先按第 3 节命令启动带 --remote-debugging-port=9222 的 Edge 并在窗口内扫码登录淘宝
# 开箱自测（用自带商品清单，约 5~8 分钟，间隔 19s）
python taobao_crawler.py --mode browser --attach-cdp http://127.0.0.1:9222 --items-file taobao_items.txt --limit 300 --sleep 19 --meta-html-dir meta_cache --out tb_300.csv

# 若途中触发滑块/掉线（退出码 2，已自动保存断点）：在该浏览器窗口手动完成滑块/重新登录，冷却后执行带 --resume 的原命令（扩大 --limit 为累计目标）
python taobao_crawler.py --mode browser --attach-cdp http://127.0.0.1:9222 --items-file my_tb_items.txt --limit 600 --sleep 19 --max-pages-per-item 50 --meta-html-dir meta_cache --resume --out tb_total.csv
```

> **关于 `--allow-unsafe-mode`**：代码默认拦截「非 `--attach-cdp` 的独立浏览器 Cookie 注入模式」和「`--mode python` 纯 Python mtop 模式」，因为这两种方式在本轮实测中分别触发了 `RGV587` 和第 8 页 `x5sec`（并连带踢掉账号登录）。普通组员**不需要也不应该**使用此开关；它仅为后续学术研究做对照实验保留。

### 4.4 数据验收与多批次合并命令

```bash
# 单文件验收
python verify_output.py --csv dd_300.csv --platform dangdang --expect-rows 300

# 多批次合并去重（按 review_id 全局去重，自动重算样本内 SKU 计数并自动验收）
python verify_output.py --merge part1.csv part2.csv part3.csv --out merged.csv --platform dangdang --min-rows 20000
```

**退出码约定（完整说明与处置动作见 0.3 节）**：`0` = 正常完成达到目标（验收 `PASS`）；`1` = 参数错误/安全门槛拦截（或验收 `FAIL`）；`2` = 命中风控/滑块/TFS/WAF/登录态失效主动停止（已原子保存断点，绝不自动重试绕过）；`3` = 未触发风控但商品池真实可见评论耗尽未达目标条数（已采数据有效保存）；`4` = 输出文件已存在且未指定 `--resume`/`--overwrite` 拒绝覆盖（保护已有成果不被误清空）。

## 5. 关于「判断商品图与文不符 + 其它虚假信息」特别有用的原生字段

除了三大核心字段（标题、价格、商品主图/规格图）用于后续图文多模态一致性比对（如 CLIP 图文相似度、OCR 提取商品图文字与标题参数冲突检测），代码还专门保留了以下**平台原生判假信号**（位于 `image_flags` 与 `extra_json`）：

| 平台 | 判假信号 | 在 JSON 字段中的位置与用途 |
| --- | --- | --- |
| 唯品会 | 平台原生图像审核 `factorInfo` | `image_flags.factorInfo` / `image_flags.summary`：每张买家秀图是否**盗图重复**(`duplicateImg`)、**盗详情页图**(`isDetailPic`)、**模特图冒充买家秀**(`isModelPic`)、**真实实拍**(`isRealshot`)、**图文是否相关**(`isRelevance`)、图像质量分 `qualityValue`；另有 `imgRelevance`、`realShotImg`、`hasVideo` |
| 唯品会 | 水军与账号特征 | `extra_json.repeat_cus`（回头客标记）、`user_level`（会员等级 `memberLvl`）+ `extra_json.degree_new` / `stature` / `talent_level_id`（成长值/达人身份）、`reviewer_location`（属地）、`extra_json.nlp_class` / `nlp_score`（平台 NLP 情感分类与分数）、`user_id` 跨评论聚集 |
| 淘宝 | 官方 AI 图提示与点踩理由 | `image_flags.ai_photo_tag_text`（平台提示如「疑似使用 AI 技术生成，请谨慎甄别」——已标 `ai_photo_tag_scope=item_review_panel_global_hint`，**是商品面板级提示，不是逐条评论真值标签**，需人工/模型复核）、`extra_json.dislike_reasons`（含「没帮助;不真实」等用户举报语义） |
| 淘宝 | 刷单/复购与卖家信誉 | `extra_json.repurchase_tip`（如「TA近两年买过1次该商品」）、`extra_json.repeat_business`（是否回头客）、`extra_json.dsr`（6 项店铺动态评分）、`product_attrs` 规格价格区间（防低价 SKU 引流虚假宣传） |
| 当当 | 下单—收货—评论时间链与评论者身份 | `extra_json.order_id_hash`（100% 覆盖，加盐订单哈希：检测同一订单多次评论等异常，不落明文订单号）、`extra_json.delivery_confirm_date`（确认收货时间，本批约 54% 记录下发，与 `review_date`/`review_time` 比对可识别「确认收货后几分钟即评」）、`extra_json.is_official_commentator`（官方评论员标记）、`extra_json.is_anonymous` |
| 当当 | 自动好评占比（刷好评强信号）与点踩/购买标记 | `extra_json.spu_summary_total_auto_count`（平台原生统计的**超时自动好评条数**）、`extra_json.spu_non_auto_review_estimate`（`total_comment_num - total_auto_count` 非自动评论估算，可算自动好评占比）；`review_dislike_count`（**原生点踩总数 `total_useless_num`**）、`extra_json.is_bought`（是否真实购买标记）、`extra_json.product_star`（商品整体评分）与 `review_rating` 对比 |

## 6. 38 列统一字段总表与逐平台真实填充率

> 填充率口径：非 `NA` 且非空字符串的比例。注意 `review_image_urls` 在无买家秀图时按统一 JSON 数组规范填 `"[]"`，因此 `review_image_urls` 非 `NA` 率为 100%，真实「带买家秀图比例」请看单元格括号内的「带图」标注或第 1 节表格。`truth_label` 按设计恒为 `NA`（0% 填充是刻意为之）。

| # | 列名 | 中文含义 | 字段口径说明 | 当当填充率 | 唯品会填充率 | 淘宝填充率 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `platform` | 平台标识 | 固定字符串：`dangdang` / `vip` / `taobao` | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 2 | `record_id` | 记录唯一编号 | 平台前缀 + 评论 ID（如 `dd_334681962`），全表唯一 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 3 | `crawl_time` | 采集时间 | 本次采集写入的本地时间 `YYYY-MM-DD HH:MM:SS` | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 4 | `product_url` | 商品链接 | 商品详情页 URL（当当填本次实测可达且免登录的移动端商品页 `product.m.dangdang.com/product.php?pid=...`，PC 链接另存 `extra_json.pc_product_url`） | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 5 | `spu_id` | SPU 编号 | 平台商品/SPU 唯一标识（当当为商品 `pid`、唯品会为真 `spuIdStr`、淘宝为 `itemId`） | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 6 | `sku_id` | SKU 编号 | 当当为评论关联子商品 `pid`（缺则回退主商品 `pid`）；唯品会为评论对应 `skuId`；淘宝为评论 `skuId`（部分历史评论未带 `skuId` 则记 `NA`） | 300（100.0%） | 300（100.0%） | 199（66.3%） |
| 7 | `category` | 商品类别 | 当当为末级类目中文名（如 `榨汁机/原汁机`；完整中文路径在 `extra_json.category_full_path`、类目 ID 在 `extra_json.category_id`）；唯品会为三级类目 `cat3Id`；淘宝为类目 ID（`itemCateId` 补全） | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 8 | `product_title` | 商品标题（核心①） | 商品完整标题，强保证非空 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 9 | `price` | 商品价格（核心②） | 商品实际售价（优先取对应 SKU 价，回退 SPU 现价），保证正数数值字符串 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 10 | `original_price` | 商品原价/划线价 | 当当市场价 `price_2`（等于现价时不重复填）、唯品会 `marketPrice`、淘宝 `priceVO` 划线价；未提供独立划线价或等于现价时记 `NA` | 0（0.0%） | 300（100.0%） | 0（0.0%） |
| 11 | `product_attrs` | 商品属性 JSON | 当当品牌（非图书）或出版社/作者/ISBN/开本等（图书）；唯品会品牌/颜色/尺码/折扣等；淘宝规格属性表（`skuBase.props`） | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 12 | `sku_desc` | SKU 规格描述 | 当当规格/副标题/属性摘要；唯品会 `颜色：…；尺码：…`；淘宝 `skuValueStr` 规格文本 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 13 | `spu_desc` | SPU 商品描述文本 | 当当推荐语（`product_desc.abstract`）→ 副标题 → 商品标题逐级回退；唯品会标题副文本+活动场次；淘宝副标题+规格说明 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 14 | `sku_image_urls` | SKU/规格商品图 URL 列表（核心③） | JSON 数组字符串，**商品官方图/规格图**，绝不用买家秀或头像；规格图缺失时回退商品主图首图 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 15 | `spu_image_urls` | SPU 商品主图 URL 列表（核心③） | JSON 数组字符串，**商品主图集合**（当当 `images_big` 主图列表、唯品会官方 `squareImage`+`goodsImage`、淘宝商品主图 `item.images`） | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 16 | `sku_review_count` | SKU 原生评论数 | 三平台公开评论接口均**不返回 SKU 维度原生总评论数**，统一 `NA`（本次样本内 SKU 计数另存 `extra_json.sample_sku_review_count`，明确标注不冒称平台总数） | 0（0.0%） | 0（0.0%） | 0（0.0%） |
| 17 | `spu_review_count` | SPU 评论总数 | 当当 `total_review_count` 原生总数；淘宝接口 `data.total`；唯品会 `queryBySpuId_for_pc` 返回纯列表不含总数（独立计数接口 `getCountBySpuId` 需额外签名，未签名请求返回 `11001`，坚持不伪造签名故记 `NA`） | 300（100.0%） | 0（0.0%） | 300（100.0%） |
| 18 | `shop_id` | 商户/店铺编号 | 唯品会为品牌店铺编号 `brandSn`、淘宝为 `shopId`；当当优先用原生 `shop_id`，若平台对多家店下发哨兵值 `'0'`，则用店名加盐 MD5 派生稳定编号 `ddshop_<12位hex>` 避免多店串号（原始值与口径见 `extra_json.raw_shop_id` / `shop_id_basis`） | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 19 | `shop_name` | 商户/店铺名称 | 当当 `shop_name`、唯品会品牌特卖主体名 `brandName`、淘宝店名 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 20 | `ship_from` | 发货地址 | 当当店铺发货地 `delivery_address`（自营仓配或无发货地信息时为空）；唯品会自营仓配接口无此字段；淘宝 `deliveryFromAddr` 发货地 | 300（100.0%） | 0（0.0%） | 300（100.0%） |
| 21 | `shop_star` | 商户星级/店铺评分 | 淘宝店铺星级 `starNum`（如 `5.0`）与 6 项 DSR（DSR 在 `extra_json.dsr`）；当当移动端店铺分位置仅显示 `-`、唯品会评论接口无真实店铺星级（`pointVal` 实测为 0 不冒用），均如实记 `NA` | 0（0.0%） | 0（0.0%） | 300（100.0%） |
| 22 | `review_id` | 评论编号 | 平台原生 `comment_id` / `reputationId` / `id`，三份 CSV 内均 100% 唯一 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 23 | `review_text` | 评论正文 | 用户首评正文原文 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 24 | `review_date` | 评论日期 | 统一 `YYYY-MM-DD` 格式 | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 25 | `review_time` | 评论时间（时分秒） | 统一 `HH:MM:SS` 或 `NA`：当当（App `creation_date` 的时分秒部分）与唯品会（`postTime` 毫秒时间戳）原生精确到秒；淘宝 `feedbackDate` 仅精确到日，不拿日期冒充时分秒，记 `NA` | 300（100.0%） | 300（100.0%） | 0（0.0%） |
| 26 | `review_like_count` | 评论点赞数 | 有用数/点赞数（当当 `total_helpful_num`、唯品会 `usefulCount`、淘宝 `likeCount`），无则 `0` | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 27 | `review_dislike_count` | 评论点踩数 | **当当 App 评论接口原生返回点踩总数 `total_useless_num`（100% 填充，未有点踩为 `'0'`）**；唯品会与淘宝评论接口不返回点踩总数，记 `NA`（淘宝点踩理由枚举如「没帮助;不真实」在 `extra_json.dislike_reasons`） | 300（100.0%） | 0（0.0%） | 0（0.0%） |
| 28 | `review_rating` | 评论星级评分 | 1~5 分制：当当原生 `score`（支持半星如 `3.5`，缺失记 `NA`）；唯品会 `satisfiedStatus` 枚举映射（`VERY_SATISFIED`→5、`SATISFIED`→4、`NORMAL`→3、`UNSATISFIED`→2、`VERY_UNSATISFIED`→1，未知或缺失记 `NA`）；淘宝 `rateType`（好评5/中评3/差评1；`userStar` 实测为 `'7'/'8'/'9'` 会员星标不采信） | 300（100.0%） | 297（99.0%） | 300（100.0%） |
| 29 | `review_image_urls` | 买家秀图片 URL 列表 | JSON 数组字符串，**买家秀实拍图**（无图评论填 `"[]"`），与商品主图严格分离存储 | 53（17.7% 带图） | 129（43.0% 带图） | 33（11.0% 带图） |
| 30 | `appended_text` | 追评正文 | 淘宝 `appendedFeed` 原生追评；唯品会主评论接口未下发 `appendContent` 等追评字段；当当 App `review_list` 未下发用户追评正文，均如实记 `NA` | 0（0.0%） | 0（0.0%） | 4（1.3%） |
| 31 | `merchant_reply` | 商家回复 | 唯品会 `reputationReply`、淘宝 `reply`、当当 `shop_reply_content`；商家未回复的评论客观为 `NA` | 1（0.3%） | 32（10.7%） | 22（7.3%） |
| 32 | `user_id` | 评论用户编号（脱敏） | 统一加盐 MD5 前 16 位哈希（当当真实 `cust_id`、唯品会 `userIdentity`→`authorUid`→昵称优先级、淘宝 `userId` 非 `'0'` 时优先否则用展示昵称），不落明文 ID，保护隐私且支持同一账号跨评论聚集分析（水军识别） | 300（100.0%） | 300（100.0%） | 300（100.0%） |
| 33 | `user_nick` | 用户昵称 | 平台展示昵称（部分已脱敏如 `x***`；当当接口 `cust_name` 为空且平台标记 `is_anonymous='1'` 时填平台匿名显示名 `匿名用户`，若平台直接隐藏昵称且未标匿名则如实记 `NA`，绝不伪造昵称） | 157（52.3%） | 300（100.0%） | 300（100.0%） |
| 34 | `user_level` | 用户等级 | 唯品会会员等级 `memberLvl`（如 `D3`）、淘宝信用等级数值 `creditLevel`（如 `11`）；当当取 `cust_identity` 特殊身份标记（普通用户为空则记 `NA`） | 0（0.0%） | 300（100.0%） | 300（100.0%） |
| 35 | `reviewer_location` | 评论者属地 | 唯品会 `address` 评论者属地；淘宝 `address`（本批接口响应未下发故 `NA`）；当当移动端评论列表与 PHP 数组均无属地字段故 `NA` | 0（0.0%） | 300（100.0%） | 0（0.0%） |
| 36 | `image_flags` | 图像判假特征 JSON | 唯品会**平台原生图像审核结果**（盗图 `duplicateImg`、盗详情图 `isDetailPic`、模特图 `isModelPic`、是否实拍 `isRealshot`、图文相关 `isRelevance` 及汇总）；淘宝官方面板级 AI 图提示（明确标 `scope=item_review_panel_global_hint` 非逐条真值）；当当平台不提供图像审核标签记 `NA` | 0（0.0%） | 300（100.0%） | 300（100.0%） |
| 37 | `truth_label` | 商品真假标签 | 爬取阶段**恒为 `NA`**。绝不伪造标签，待后续用规则模型、人工标注与文本图像一致性模型产出「虚假=1、真实=0、百分之九十不确定=2、百分之三四十虚假=3」标签 | 0（0.0%） | 0（0.0%） | 0（0.0%） |
| 38 | `extra_json` | 扩展判假与溯源字段 JSON | 各平台高价值补充信号（详见第 5 节） | 300（100.0%） | 300（100.0%） | 300（100.0%） |

**缺失原因诚实说明（所有 0% 或偏低列均给出平台机制层面的原因，不是静默漏采）**：

- **三平台共同 `NA` 的列**：`sku_review_count`（平台评论接口均不返回 SKU 原生评论总数；样本内计数已放 `extra_json.sample_sku_review_count` 并明确区分）和 `truth_label`（刻意留空待标注）。
- **`review_dislike_count` 差异**：当当通过 App 接口拿到了**原生点踩字段 `total_useless_num`**（100% 非 `NA`；本批 300 条接口下发的值均为 `0`，故填 `'0'`，这是平台返回值而非人为补零，其中点踩 > 0 的有 0 条）；唯品会与淘宝评论接口确实不下发点踩总数字段，故 100% `NA`（绝不给它们补 `'0'`，因为补 `'0'` 会把「平台未提供」伪装成「真实零踩」）。
- **当当特有 `NA` 与偏低列**：`shop_star`（移动端店铺分位置显示 `-`，PC 店铺接口域名被 WAF 405 阻断）、`reviewer_location`（App 评论 JSON 与移动端商品页均无 IP 属地字段）、`image_flags`（平台不提供图像审核标签）。`user_nick` 填充 52.3%（平台自身对大量评论隐藏昵称：其中 78 条标 `is_anonymous='1'` 填 `匿名用户`，其余平台隐藏昵称如实记 `NA`）；`user_nick` 之外，`user_id` 基于真实 `cust_id` 加盐哈希达 100%。`appended_text` 填充 0.0%（App `review_list` 未下发用户追评正文；实测 `first_reply_content` 字段内容为「商家回复:」开头，属商家回复而非追评，故不误填入追评列）；`user_level` 填充 0.0%（`cust_identity` 仅特殊身份用户下发，普通买家为空）；`merchant_reply` 填充 0.3%（客观商家回复稀疏）；`ship_from` 填充 100.0%（`shop_info.delivery_address` 并非所有商品/店铺下发，缺失即记 `NA`）；`original_price` 填充 0.0%（未提供独立划线价或划线价等于现价时不重复填充）；`product_attrs` 填充 100.0%（非图书实物商品页面常仅给品牌或无结构化属性表）；`spu_desc` 填充 100.0%（简介/推荐语为空时回退副标题或标题摘要）。
- **唯品会 `NA` 与偏低列**：`spu_review_count` 为 `NA` 是因为 `queryBySpuId_for_pc` 返回纯列表不含 `total`，独立计数接口 `getCountBySpuId` 要求额外 API 签名（未签名请求返回 `HTTP 203 / code 11001: API signature must not be empty`），我们坚持不伪造签名、不绕过签名验证，故记 `NA`；`ship_from` 因唯品会自营仓配评论接口无商家发货地字段；`shop_star` 因接口返回的 `pointVal` 实测恒为 0 并非真实店铺星级，不冒用；`appended_text` 填充 0.0%（主评论列表接口未下发追评正文字段）；`merchant_reply` 填充 10.7%（客观商家回复率）；`review_rating` 非 `NA` 297/300（99.0%）（个别评论 `satisfiedStatus` 为空或不在映射枚举内，如实记 `NA`，绝不默认填 5 分）。
- **淘宝 `NA` 与偏低列**：`review_time` 为 `NA` 是因为接口 `feedbackDate` 只有年月日、`createTime` 为「M月D日」，均无时分秒，统一记 `NA` 而不拿日期冒充；`reviewer_location` 填充 0.0%（本批响应未下发 `address` 字段）；`original_price` 填充 0.0%（`priceVO` 本批未给出独立划线价，现价与 SKU 价 100% 准确）；`sku_id` 填充 66.3%（部分历史/默认规格评论接口本身不带 `skuId`，价格回退取 `priceVO` 商品价）；`appended_text` 填充 1.3%、`merchant_reply` 填充 7.3% 均为追评与商家回复的客观稀疏比例。所有缺失列原因也已写入每次运行自动生成的 `*_stats.json` 的 `missing_reasons` 字段。

## 7. 长期采集（每人 2 万条）的安全速率估算与排期建议

以下为当前安全限速下的**保守实测推算**（全程未压缩安全间隔）：

| 平台 | 单次间隔与配额纪律（代码写死下限） | 单页评论量 | 纯请求耗时估算（2 万条） | 关键瓶颈与实战建议 |
| --- | --- | --- | --- | --- |
| 当当 | 间隔 ≥2.0s（默认 2.0~2.2s） | 20 条/页（App 接口） | 约 1000 页评论请求 ≈ **40 分钟纯评论请求**，含商品页校验/入池筛除低真实评论商品约 **2~3 小时** | 瓶颈是**非自动真实评论充足的商品池规模**：大量商品 `total_auto_count` 自动好评占 90% 以上。脚本用 `--min-page1-reviews`（默认 10）自动筛掉水分商品。建议准备 **600~1500 个候选实物 `pid`**（`dangdang_pids.txt` 格式），用 `--seed-pids-file` + `--max-products`（分批 80~160）+ `--max-pages-per-product 100` + `--resume` 递增 `--limit` 分几天跑完。**多人切勿在同一校园共享 IP 下同时开跑** |
| 唯品会 | 间隔 ≥3.0s | `pageSize=20`（部分页不满 20） | 约 1200~1800 请求 × 3.2s ≈ **1.5~2 小时纯评论请求**（按单页平均 11~16 条保守估计） | 瓶颈是真 `spuId` 候选池规模与 `shopping` 接口的 TFS 拦截。在校园 IP 建议用 `--spu-ids-file` 配合 0.6 节方式 B 手动收集的 **500~1500 个真 `spuId`**（跨品牌跨类目）；有干净家庭宽带/手机热点 IP 可用关键词两段式自动扩池。增量续跑用同一累计文件 `--resume`（重扫旧页自动去重跳过）并持续扩充 `spuId` 清单，一旦 `Captcha by TFS` 当天该 IP 停手 |
| 淘宝 | 间隔 ≥19s（硬下限 18s）且 62s 内 ≤3 次 | 20 条/页 | 1000 页评论接口按窗口配额连续理论约 **5.7~6.5 小时**（加首次商品页加载与缓存未命中导航约 **7~9 小时**） | **强烈建议分 3~4 天完成**（每天 5000~6000 条，第 1 天约 2~2.5 小时），每人**单独的老淘宝账号 + 单独的家庭宽带/手机热点国内 IP**（6 人错峰不同网络各自采）。`--items-file` 准备 **100~200 个跨店铺商品链接**，加 `--meta-html-dir meta_cache` 缓存商品页。触发风控即停手冷却，手动验证后用 `--resume` 续跑 |

> **关于「每人 2 万条 × 6 平台」的团队排期提醒**：上述耗时都是**单人单平台的安全估算**，前提是「一人一账号、一人一独立国内网络 IP、不同人不同商品池」。如果把 6 个人放在同一个校园网出口 IP 下同时跑淘宝或唯品会，出口侧请求速率会翻 6 倍，极易集体触发 `RGV587` / `TFS`，到时不仅慢，反而会让 6 个账号一起进入冷却。**宁可每个人在自己宿舍宽带/手机热点下按安全间隔跑，也不要共享 IP 抢速度。**

## 8. 合规、隐私与可复现性说明

- 所有用户标识（`user_id`）与当当订单号（`order_id_hash`）均使用固定盐做 MD5 截断哈希脱敏，CSV 中不落明文 `cust_id`/`userIdentity`/`userId` 和明文订单号；昵称采用平台自身展示（部分已脱敏）的昵称。数据仅限课程研究与模型训练，请勿尝试还原个人身份或公开传播可定位到个人的信息。
- 登录态文件（`storage_state.json`、`login_live_state.json` 等）、Cookie 文件与采集 CSV 均已在 `.gitignore` 中排除，请勿手动强制提交（`git add -f`）到仓库。
- 每次运行会在输出 CSV 同目录生成 `<文件名>_stats.json`，记录真实请求次数、实际间隔、入池商品、跳过条数（`skipped_rows_missing_core` / 唯品会另有 `skipped_rows_spu_mismatch`）、三核心达标率、逐列填充率、缺失原因与停止原因（`target_reached` / `risk_control_stopped` 等），保证论文与考核报告中的实验数据可核验、可追溯。
- 本仓库三份代码的 `FIELDS` 常量已断言**逐字一致（38 列）**，跨平台合并成一个总表时可直接按列名纵向拼接 `concat`。

