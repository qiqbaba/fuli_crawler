# fuli_crawler 全量代码复核报告（2026-12-09 二次审查）

> 审查对象：当前工作区代码（含 20 个未提交修改文件，共 +539/-210 行）。
> 覆盖范围：全部自有源码 —— 根目录核心、`crawlers/`、`utils/`、`fixes/`、`sync/`、`bridge/`、`analysis/`、`desktop/src/`、`*.yml`，排除 `.venv`/`node_modules`/`dist`/`.codeartsdoer`/缓存与数据文件。
> 方法：逐行静态审查 + `py_compile` 全量语法检查 + `ruff 0.17.6`（F/B/PLE/PLW/PIE）客观检查 + `git diff` 修复回溯 + Playwright 官方源码交叉验证。
> 说明：仓库已有 `bug_report_2026-12-09.md`（22+1 项）。本次重点不是重复旧报告，而是**验证修复正确性并找出遗漏项**。

---

## 统计

| 类别 | 严重 | 中等 | 轻微 | 合计 |
|---|---|---|---|---|
| 本次新发现 | 2 | 4 | 4 | **10** |
| 旧报告复核 | — | 3 项修复不完整/引入回归 | — | 22+1 项中 19 项已修复 |

**结论：当前代码不可直接发布。** 存在 1 个会让去重整体失效的严重回归（N1），是旧报告 L5「修复」直接引入的。

---

## 一、新发现（按优先级）

### N1【严重 · 必修】Bloom Filter 冷启动假阴性，DynamoDB 去重被整体绕过
- **位置**：`utils/deduplication.py:252-258`、`308-312`，关联 `:178-179`、`.gitignore:43,58`、`.github/workflows/crawl.yml`
- **证据**：
  ```python
  # check_url_exists (:257-258)
  if url not in self._url_bloom and (not rel_key or rel_key not in self._url_bloom):
      return False
  # filter_existing_urls (:311-312)
  if url not in self._url_bloom and (not rel_key or rel_key not in self._url_bloom):
      continue
  ```
- **根因**：旧报告 L5 指出 Bloom 只写不读、属死代码。本次「修复」把 `__contains__` 激活为预过滤，但**正确性前提是 Bloom 已包含全部历史 URL**。实际上 Bloom 仅从 `cache/bloom_filter.pkl` 加载（`:179`），而该 pkl 被 `.gitignore` 的 `*.pkl` 与 `cache/*` 双重排除，`git ls-files` 确认未被跟踪，CI 也只缓存 playwright/proxy、不缓存 pkl。**冷启动时 Bloom 恒为空**，`url not in bloom` 恒为 True → `check_url_exists()` 直接返回 False、`filter_existing_urls()` 直接跳过 DynamoDB 查询。
- **后果**：本地首次运行、pkl 丢失/损坏、每次 CI 运行时，**所有历史 URL 被判定为「不存在」→ 全量重复抓取 + 重复入库**，DynamoDB 跨进程去重完全失效。这比原「死代码」状态更糟：原来只浪费内存，现在直接破坏核心去重。另 `_save_bloom_filter_sync` 每 120 秒才落盘，崩溃窗口内数据同样丢失。
- **修复建议**（三选一，推荐 2）：
  1. 直接移除两处预过滤，恢复全量 DynamoDB 查询（保留 Bloom 写入备用）；
  2. 增加 `_bloom_trusted` 标志：仅当 Bloom 由**全表 scan 重建**或成功加载了完整 pkl 时才启用预过滤；冷启动/加载失败一律走全量查询；
  3. 初始化时从 DynamoDB 全表 scan 一次性重建 Bloom，之后增量维护，并保证 pkl 纳入 CI 缓存。
- **置信度**：高（缓存策略与代码路径均已交叉验证）。

### N2【严重 · 必修】浏览器复用设计与每页强制销毁冲突，清理任务仍不可靠
- **位置**：`crawlers/base_crawler.py:553-568`、`1376-1401`、`1315-1316`
- **证据**：
  ```python
  # _process_items_concurrently finally (:556-568)
  clean_futures = []
  for _ in range(max_workers * 2):
      clean_futures.append(executor.submit(browser_factory.destroy_thread_resources))
  for fut in clean_futures:
      fut.result()
  ```
  ```python
  # PlaywrightBaseCrawler.release_thread_resources (:1381-1385)
  if not self._reuse_browser:
      self._destroy_thread_resources()
  else:
      # 仅清理页面级资源，保留浏览器供复用
  ```
- **根因**：类注释与 `_reuse_browser=True` 明确设计「页面间复用浏览器，由 on_finish 统一清理」，但 `_process_items_concurrently` 在**每页**结束后向线程池提交 `max_workers*2` 个 `destroy_thread_resources`，把 worker 线程的浏览器整体销毁。S1 修复只解决了 `browser_factory` 层的复用判断，**未触及这处核心调用点**。
- **后果**：① 浏览器复用优化在所有爬虫的通用路径上完全失效，每页重建 Chromium；② 「提交 2N 个清理任务」正是旧报告 M8/M9 批评的缺陷模式——哪个 worker 领到任务不确定，同线程可能领多个、有的 worker 一个也领不到，部分 worker 的 Chromium/临时 profile 残留。旧报告只提了 `fixes/` 下两处，**遗漏了这处所有爬虫都走的核心路径**。
- **修复建议**：在 `process_sub_page_if_needed` 工作单元最外层 `try/finally` 中按 `_reuse_browser` 决定清理粒度；删除 `clean_futures` 批量提交，改为 worker 线程内自清理。
- **置信度**：高。

### N3【中等】persistent context 探活恒真，失效上下文被复用（S1 修复不完整）
- **位置**：`utils/browser_factory.py:47-49`；Playwright 源码 `.venv/.../sync_api/_generated.py:14188-14198`
- **证据**：注释称「上下文或底层浏览器已关闭时会抛异常，视为失效」，代码用 `_ = context.pages` 探活；但 Playwright 中 `pages` 是纯属性：`return mapping.from_impl_list(self._impl_obj.pages)`，上下文关闭后返回**空列表，不抛异常**。
- **后果**：浏览器崩溃导致 context 关闭但线程本地属性仍在时，探活误判为有效 → 复用已关闭 context → 后续 `new_page()` 抛 `BrowserContext has been closed`。
- **修复建议**：维护显式失效标志（在 `_cleanup_resources`/崩溃回调中置位），或用 `context._impl_obj._connection.is_stopped()` 等内部状态判断。
- **置信度**：中（依赖 Playwright 版本内部行为，已用本机 0.17.x 源码验证属性语义）。

### N4【中等】孤儿 PDF 按文件名匹配，同名文件误判为非孤儿
- **位置**：`bridge/db.py:396-400`、`411`
- **证据**：`db_paths.add(os.path.basename(clean).lower())` 后 `if rel in db_paths or name.lower() in db_paths: continue`。数据库任一记录的**纯文件名**与磁盘文件同名即跳过。
- **后果**：两个扫描根下存在同名 PDF 时，未入库的那份被误判为已入库 → 孤儿漏报，用户无法在孤儿视图看到并清理。
- **修复建议**：只用带相对目录的 `rel` 做匹配，或按 `(相对路径, 所在根)` 二元组精确比对。
- **置信度**：中。

### N5【中等】重试统计快照未覆盖 `synced_ids`，极端路径下云端清理范围偏差
- **位置**：`sync/supabase_sync.py:166-178`、`251-273`
- **说明**：S2 修复整体自洽（游标回退绑定成功路径、重试上限防死循环）。但快照只恢复 4 个计数器，不含 `synced_ids`；若首次写入在 commit 成功后、`synced_ids.extend` 前发生异常（`:231-241`），该批 id 会漏进失败重试路径。概率极低，但建议把 `synced_ids` 长度一并纳入快照。
- **置信度**：低（罕见竞态）。

### N6【轻微】`early_break` 死赋值
- `crawlers/base_crawler.py:1004`（ruff F841）：`early_break = True` 后不再被读取（M2 修复已移除最终校正的 `not early_break` 条件）。删除即可。

### N7【轻微】`zip()` 缺少 `strict=`
- `crawlers/base_crawler.py:620,639`：已核对 `batch_is_japanese`/`batch_has_fanhao` 均返回等长列表，当前安全，但建议补 `strict=True` 防未来回归。

### N8【轻微】`subprocess.run` 未显式 `check`
- `bridge/jobs.py:161`：taskkill 失败被 except 吞掉，属有意为之，建议补 `check=False` 消除告警。

### N9【轻微】多处无占位符 f-string / 未用导入
- `sync/r2_sync.py`、`analysis/analyze_r2_dates.py`、`fixes/record_filter.py` 等，纯风格，不影响功能。

### N10【轻微】`_darklyn_run_watchdog` 无限循环
- `fixes/data_cleaner.py:724` `while True:` 一旦失败列表非空即永不退出，Web 任务只能手动取消。建议增加最大轮次或总时长上限。

---

## 二、旧报告 22+1 项复核状态

| 编号 | 结论 | 依据 |
|---|---|---|
| S1 浏览器复用 | **部分修复** | `utils/browser_factory.py` 已加 `is_persistent` 标记，但探活方式失效（N3），且核心调用点未改（N2） |
| S2 游标越过失败批 | 已修复 | `sync/supabase_sync.py:130-273` 重试 + 游标绑定成功路径，逻辑自洽 |
| S3 任意路径写 | 已修复 | `bridge/api.py` 本机校验 + `registry.py:75-131` 白名单 + `worker.py:222` 写盘前二次校验 |
| S4 apply 绕过 Dry Run | 已修复 | `registry.py:226` `if p.get("run") and p.get("apply")` |
| S5 孤儿删错文件 | 已修复 | `db.py:443 resolved_path` + `:1003-1029` 精确映射 + `Gallery.tsx:547` 传参（残留 N4 漏报） |
| M1 代理变量名 | 已修复 | `config.py:69-102` NO_PROXY 补全 + `f"{proto}_proxy"` 候选 |
| M2 断点整页跳过 | 已修复 | `base_crawler.py:934-939` safe_next + `:1039-1047` 无条件最终校正 |
| M3 still_need 恒 False | 已修复 | `proxy_pool.py:662,676-679` `ignore_flags` |
| M4 /rest/v1/sql 失效 | 已修复 | `crawl_state.py:99-141` 改为探测 + 手动建表 SQL |
| M5 建表失败被吞 | 已修复 | `dynamodb_sync.py:74-118` 返回 bool + `:171` 调用检查 |
| M6 看门狗认 500 | 已修复 | `data_cleaner.py:696-705` 只认 200 且 size 有效 |
| M7 R2 只比大小 | 已修复 | `r2_sync.py:248` 增加 `_looks_like_pdf()` |
| M8/M9 线程清理 | 已修复（fixes）／**遗漏核心路径** | `pdf_maintenance.py:1392-1400`、`backfill` 已改；`base_crawler.py` 未改 → N2 |
| M10 代次竞态 | 已修复 | `db.py:87-100` `_set_orphan_count(value, generation)` |
| L1 PDF 目录创建 | 已修复 | `config.py:209-217` try/except + 回退 |
| L2 CSV 表头锁外 | 已修复 | `base_crawler.py:30-32` 判断移入锁内 |
| L3 gcbt 跳过摘要 | 已修复 | `gcbt_crawler.py:64-92` 手动补齐状态 + `on_finish()` |
| L4 浏览器清理无保护 | 已修复 | `browser_factory.py:190-194` 统一走 `_cleanup_resources` |
| L5 Bloom 死代码 | **修复引入严重回归** | 激活预过滤导致冷启动假阴性 → N1 |
| L6 重复 os.stat | 据 diff 推断已修复 | `bridge/db.py` 有 69 行改动，未逐行确认 |
| L7 首页不重试 | 已修复 | `Gallery.tsx:127-145` 首页走 retries 计数 |
| X1 缓存键不一致 | 已修复 | `crawl.yml:91-93` 注释说明故意用前缀回退 |

基础质量：`py_compile` 全量 129 个 .py 文件 0 语法错误；ruff 共 139 条，绝大多数为风格项，未发现未定义变量等致命静态问题。

---

## 三、修复优先级建议

1. **发布前必修**：N1（去重整体失效）、N2（浏览器复用失效 + 资源残留）。
2. **尽快修**：N3（失效 context 复用）、N4（孤儿漏报）。
3. **排期修**：N5、N6、N7、N8、N9、N10。

---

## 四、请审批

请选择本次修复范围：
- **A**：全部 10 项新发现（推荐，N1/N2 必须一并修）
- **B**：仅严重 2 项（N1、N2）
- **C**：严重 + 中等（N1-N5）
- **D**：自选编号（请注明）

批复后我将按编号逐项修复，每项保留 diff 供复查，并提交 py_compile + ruff 验证结果。**在你批复前不修改任何代码。**
