# 闲鱼爬虫协作提交指南（致 @rosefinch55）

本文件说明你在本仓库中**应该新增哪些文件、如何修改 README、如何发起合并请求**，确保在不覆盖 @xingchenyd 已有内容的前提下，顺利增添闲鱼爬虫。

> 仓库 `main` 分支已启用保护：不接受直接推送，任何变更必须通过 Pull Request，且需代码所有者 `@xingchenyd` 审批后合并。因此即使本地误改了原有文件，也不会直接写入 `main`；但仍请按本指南自查，避免 PR 被退回。

## 1. 分工与文件清单

| 文件路径 | 允许的操作 | 负责人 | 说明 |
| --- | --- | --- | --- |
| `xianyu_crawler.py` | **新增（NEW）** | @rosefinch55 | 闲鱼爬虫主脚本，必须新建此文件 |
| `requirements_xianyu.txt` | 新增（可选） | @rosefinch55 | 仅当闲鱼需要额外依赖时新建；**不要**改 `requirements.txt` |
| `README.md` | **仅末尾追加（APPEND-ONLY）** | 双方 | 只能在文件末尾追加「第 9 节 闲鱼」，不得改动第 1~8 节任何一行 |
| `dangdang_crawler.py` | 禁止修改/删除 | @xingchenyd | 当当爬虫 |
| `taobao_crawler.py` | 禁止修改/删除 | @xingchenyd | 淘宝爬虫 |
| `vip_crawler.py` | 禁止修改/删除 | @xingchenyd | 唯品会爬虫 |
| `requirements.txt` | 禁止修改/删除 | @xingchenyd | 公共依赖 |
| `.gitignore` | 禁止修改/删除 | @xingchenyd | 排除采集数据与登录凭证 |
| `.github/CODEOWNERS` | 禁止修改/删除 | @xingchenyd | 审批保护规则 |
| `CONTRIBUTING.md` / `CONTRIBUTING_XIANYU.md` | 禁止修改/删除 | @xingchenyd | 协作规范 |

**核心原则：只新增文件 + 只在 README 末尾追加一节；其余原有文件一律零改动。**

## 2. 需要上传的文件（最小集合）

1. `xianyu_crawler.py`（必需）：闲鱼爬虫主脚本。
2. `requirements_xianyu.txt`（可选）：仅在需要公共依赖之外的新包时新建。
3. `README.md`（可选但推荐）：仅在末尾追加闲鱼说明，模板见第 4 节。

**绝对不要提交**：采集产物 `*.csv`、`*_stats.json`、`login_state.json`、`*storage_state*.json`、Cookie 文件、`.har`、浏览器 Profile 目录、`.env`。这些已被 `.gitignore` 排除，请勿使用 `git add -f` 强行入库。

## 3. `xianyu_crawler.py` 的硬性规范

1. **字段口径**：从 `dangdang_crawler.py` 逐字复制 `FIELDS` 常量（38 列，列名与顺序完全一致），并在文件内加断言保证一致；`platform` 固定为 `xianyu`；`record_id` 使用 `xy_` 前缀 + 评论 ID；`truth_label` 爬取阶段恒为 `NA`。
2. **数据真实性**：100% 从闲鱼实时请求获取真实商品与真实评论，禁止使用公开数据集或编造评论/标签；`product_title`、`price`、商品图（`sku_image_urls` / `spu_image_urls`）三项核心字段缺一即丢弃并计入 `skipped_rows_missing_core`；绝不把买家秀图或用户头像当商品图。
3. **合规与限速**：单线程、内置安全间隔下限（只能调高不能调低）、遇风控/滑块/登录失效立即停止（建议退出码 `2`）并保留断点；不并发、不压测、不绕过验证码/滑块/WAF/接口签名。仅供课程学术研究，遵守平台用户协议。
4. **输出与隐私**：CSV 列名与顺序严格等于 `FIELDS`；用户标识做加盐哈希脱敏，不落明文 ID；运行时在 CSV 同目录生成 `<文件名>_stats.json`，记录请求数、实际间隔、跳过行数与停止原因；建议支持 `--limit`、`--out`、`--resume` 参数，与现有三份脚本保持一致。
5. **凭据管理**：登录态从本地文件读取（如 `--state`），文件名使用 `.gitignore` 已覆盖的模式，不得在代码中硬编码 Cookie/Token。

## 4. README.md 唯一允许的改法（末尾追加）

**不要重排、删改或覆盖 README 第 1~8 节的任何内容**（包含三平台实测结果表、风控根因分析、38 列字段总表、运行命令与合规说明）。只在文件最后追加如下一节，把占位符替换为真实信息：

````markdown
## 9. 闲鱼（新增，@rosefinch55 负责）

> 本节由闲鱼爬虫协作者追加，前三平台章节与 38 列字段口径保持不变。

- 脚本：`xianyu_crawler.py`
- 字段口径：沿用统一 38 列 `FIELDS`，`platform=xianyu`，`truth_label` 恒为 `NA`
- 登录要求：（填写，例如：需要/不需要登录态，如何准备）
- 运行命令：

```bash
python xianyu_crawler.py --limit 300 --out xy_300.csv
```

- 实测结果：（填写真实采集行数、三核心字段达标率、停止原因等；未实测请写「待补充」，不要编造）
- 依赖：见 `requirements_xianyu.txt`（若无额外依赖则删除本条）
````

占位符必须替换为真实信息；未实测的数据请写「待补充」，**不要伪造实测数字**。

## 5. 提交与合并步骤

```bash
git checkout main
git pull origin main
git checkout -b feat/xianyu-crawler
# 只新增闲鱼相关文件，并仅在 README.md 末尾追加第 9 节
git status
git add xianyu_crawler.py requirements_xianyu.txt README.md   # 按实际新增文件调整
git commit -m "feat: add xianyu crawler"
git push -u origin feat/xianyu-crawler
```

然后在 GitHub 页面发起 Pull Request（`base: main` ← `compare: feat/xianyu-crawler`），PR 描述建议使用以下模板：

````markdown
### 新增内容
- `xianyu_crawler.py`：闲鱼商品与评论采集
- `requirements_xianyu.txt`：（如有）
- `README.md`：仅在末尾追加第 9 节「闲鱼」

### 自查清单
- [ ] 未修改/删除 `dangdang_crawler.py`、`taobao_crawler.py`、`vip_crawler.py`、`requirements.txt`、`.gitignore`、`.github/CODEOWNERS`
- [ ] README 第 1~8 节无任何改动，仅末尾追加
- [ ] 未提交 CSV、stats、Cookie、登录态、浏览器 Profile 等排除文件
- [ ] `FIELDS` 为统一 38 列，`platform=xianyu`，`truth_label=NA`
- [ ] 真实爬取、安全限速、遇风控即停，无绕过逻辑

### 备注
（填写需要所有者关注的问题）
````

## 6. 合并前会发生什么

@xingchenyd 会检查 PR 的 Files changed 与 diff：确认只新增闲鱼文件、README 仅追加而不覆盖原有内容、无敏感文件入库后批准合并。若 PR 包含对既有爬虫文件的改动，会被要求撤回该部分后再合并。
