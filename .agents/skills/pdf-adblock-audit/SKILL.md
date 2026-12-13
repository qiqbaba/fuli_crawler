---
name: pdf-adblock-audit
description: >-
  Audits PDF ad-blocking effectiveness across all PDF-enabled crawler sites in this repository.
  Use this skill when the user asks to verify, test, or re-test whether JS/CSS/network ad-blocking
  rules in utils/pdf_generator.py successfully remove ads without deleting article content before saving PDFs.
---

# PDF 广告屏蔽实测审计（pdf-adblock-audit）

本技能用于对项目中所有启用 PDF 保存的爬虫站点（共 10 个：`seju`、`gcbt`、`dashen`、`datang`、`madou`、`taose`、`tanhua`、`jingpin`、`jingpin_toupai`、`mianfei_guochan`）执行端到端广告屏蔽实测，验证是否存在**广告漏屏蔽**或**正文被误删**，并生成结构化报告与可视化截图。

## 前置条件

- 使用项目虚拟环境 `.venv\Scripts\python.exe`（需已安装 `playwright` 与 `pymupdf`）。
- 确保可访问目标站点（脚本默认自动探测本机 `7890`/`7897`/`10809`/`10808` 代理或读取 `CRAWLER_PROXY`；如需强制指定或直连，使用 `--proxy` / `--no-proxy`）。
- 实测脚本使用只读桩数据库 `DummyDB`，**不会修改 `all_data.db`**。

## 执行步骤

### 1. 运行自动化对比与 PDF 渲染实测

全量测试全部 10 个站点：

```powershell
.\.venv\Scripts\python.exe .agents\skills\pdf-adblock-audit\scripts\audit_pdf_adblock.py
```

常用参数：

- `--sources seju gcbt datang`：仅测试指定站点。
- `--url "<detail_url>"`：针对单个站点指定特定详情页 URL（不可与多站点同时使用）。
- `--proxy http://127.0.0.1:7890` 或 `--no-proxy`：显式指定代理或强制直连。
- `--out-dir <path>`：自定义输出目录（默认 `cache/adblock_audit`）。

脚本对每个站点依次执行：

1. 在进入外层 `sync_playwright()` 之前，调用对应爬虫抓取第 1 页实时列表，提取最新有效详情页 URL（避免 `e=` Token 过期或 `SejuCrawler` 嵌套 Playwright 报错）。
2. **Baseline（无屏蔽）**：不加载路由拦截与广告 JS，加载详情页并记录基线 DOM 特征，保存 `01_before_adblock.png`。
3. **Production（生产配置）**：精确复用 `utils.pdf_generator.build_pdf_render_config(source)`、`PDFGenerator._setup_ad_blocking_route` 与 `_apply_ad_blocking`，加载详情页并生成真实 A4 PDF（`<source>_test.pdf`），同时保存 `02_after_adblock.png` 并用 PyMuPDF 将 PDF 页面渲染为 `03_pdf_p*.png`。
4. **自动审计**：比对前后 `iframe`、`fixed/sticky` 浮层、`<a><img>` 横幅、已知广告容器（`.hf-*`、`.dp-*`、`.partner-grid`、`#bottom_float` 等）、友情链接/广告页脚，以及**可见 DOM 正文完整性**（避免 SPA `<script>` 中的 `__data__` 掩盖正文被误删）。

脚本位置：[audit_pdf_adblock.py](./scripts/audit_pdf_adblock.py)

### 2. 检查报告与判定结果

实测完成后读取输出目录下的：

- `audit_report.md`：各站点的 `PASS` / `FAIL_ADS_LEAKED` / `FAIL_CONTENT_DELETED` 汇总表。
- `audit_report.json`：每个站点被拦截的 URL、残留可疑 `<a><img>` 链接、残留 `iframe` 与完整 DOM 指标。

### 3. 人工/视觉复核截图与 PDF 页面（必做）

DOM 启发式可能漏掉非标准结构的广告或异步注入的 iframe，务必抽查每个站点的视觉产物：
- 对比 `01_before_adblock.png` 与 `02_after_adblock.png`，确认顶部横幅、底部合作伙伴、底飘、侧边栏、页脚友链已清除，且标题、预览图、下载按钮/磁力链接完整保留。
- 检查 `03_pdf_p*.png`（尤其是首尾页），确认无异步广告 iframe（如 `300x250` 弹窗/VPN iframe）或 `position: fixed` 悬浮工具栏遮挡 PDF 内容。

## 常见故障排查与规则位置

所有 PDF 渲染与广告屏蔽规则均集中在 `utils/pdf_generator.py`：

- `COMMON_AD_URL_PATTERNS` / `GAMBLING_AD_URL_PATTERNS`：网络层路由拦截与通用博彩横幅 DOM 清除正则。
- `TEMPLATE_SITE_AD_SELECTORS` / `_TEMPLATE_SITE_AD_JS`：模板站群（`taose`、`tanhua`、`jingpin`、`jingpin_toupai`、`mianfei_guochan`、`madou`）规则。若站点切到新版 `.hf-container` / `.dp-container` / `.partner-grid` / `.site-footer` 模板而旧规则未同步，会出现新域名广告漏屏蔽。
- `_DATANG_AD_JS`：`datang` 专属规则。注意正文主容器可能复用 `.gs-isgood` 类名，不可仅凭 `!textContent.includes('永久')` 整块删除。
- `_DASHEN_AD_SELECTORS` / `_DASHEN_AD_JS`：`dashen` 专属规则。
- `_GCBT_AD_SELECTORS`：`gcbt` 专属规则（若未清理 `iframe` 或固定浮层 `.page-tools`，可能漏入 PDF）。
- `_SEJU_AD_SELECTORS` / `_SEJU_AD_JS`：`seju` 专属规则（注意 `SejuCrawler` 为复用页面渲染，网络拦截对初始导航不生效，主要依赖加载后的 DOM 清理）。

## 独立横幅判定与常见误报（重要）

`DOM_AUDIT_JS` 第 4 段对**非 `<a>` 包裹的独立 `<img>`** 做广告横幅启发式。历史误报源：`datang` / `madou` 正文的**影片预览区**使用 200×200 的正方形 `loading.gif`（父容器 `capture-col` / `img_item`）作为加载占位，曾被 `isGif` 条件误判为"独立横幅广告"，导致假 `FAIL_ADS_LEAKED`。

现判定已收紧，只有满足**横向长条形态**（宽 ≥ 300 且宽高比 ≥ 2.8、高 ≤ 180）的独立图才算广告横幅，并明确排除 `loading|spinner|placeholder|lazyload|pixel|1x1` 等命名及 `capture-col|img_item|preview|player` 父类容器。`summarize_site_result` 中 `_is_real_standalone_banner()` 再做一层防御性过滤。`.gs-isgood`（`datang` 正文主卡片）不计入残留广告容器判定。
