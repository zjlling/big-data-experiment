# 协作约定

本仓库为「电商虚假信息检测」课程项目，当前由两位协作者分工维护：

- **@xingchenyd（所有者）**：负责 `dangdang_crawler.py`、`taobao_crawler.py`、`vip_crawler.py` 及仓库总体规范（`README.md` 原有章节、`requirements.txt`、`.gitignore`、`.github/CODEOWNERS`）。
- **@rosefinch55**：负责新增**闲鱼**平台爬虫，以增添新文件为主。

> 详细的上传文件清单、README 追加模板与 PR 描述模板，请见 **[CONTRIBUTING_XIANYU.md](CONTRIBUTING_XIANYU.md)**。

## 文件边界（重要）

1. 只允许**新增**闲鱼爬虫相关文件，建议主脚本命名为 `xianyu_crawler.py`，如需独立依赖可新增 `requirements_xianyu.txt`。
2. **不得修改或删除**已有文件：`dangdang_crawler.py`、`taobao_crawler.py`、`vip_crawler.py`、`requirements.txt`、`.gitignore`、`.github/CODEOWNERS`、`CONTRIBUTING.md`、`CONTRIBUTING_XIANYU.md`。
3. `README.md` **仅允许在文件末尾追加「第 9 节 闲鱼」**，不得改动或删除第 1~8 节的任何内容（含三平台实测结果、风控分析、38 列字段总表与运行命令）。追加格式见 `CONTRIBUTING_XIANYU.md` 第 4 节。
4. 新增代码请遵循 `README.md` 中的数据与合规纪律：统一 38 列 `FIELDS` 口径、`truth_label` 恒为 `NA`、100% 真实爬取、不伪造标签、单线程安全限速、遇风控即停、不绕过验证码/滑块/WAF/接口签名。
5. 采集产物（`*.csv`、`*_stats.json`）、登录态与 Cookie 文件已由 `.gitignore` 排除，请勿 `git add -f` 强制提交。

## 提交流程

`main` 分支已启用保护：协作者**不能直接推送 `main`**，须通过 Pull Request 合入，且所有变更需代码所有者 `@xingchenyd` 审批。

```bash
git checkout main && git pull
git checkout -b feat/xianyu-crawler
# 仅新增闲鱼爬虫相关文件，并在 README.md 末尾追加第 9 节
git add xianyu_crawler.py README.md
git commit -m "feat: add xianyu crawler"
git push -u origin feat/xianyu-crawler
# 在 GitHub 页面发起 PR，等待 @xingchenyd 审核合并
```
