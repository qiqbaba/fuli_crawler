# fuli_crawler 全量代码审查 Bug 报告（2026-12-09）

> 审查范围：项目全部自有源码（排除 .venv / node_modules / __pycache__ / dist），共 129 个 Python 文件 + desktop 前端 TS/TSX + 2 个 GitHub Actions workflow。
> 方法：逐行人工静态审查（5 路并行覆盖：根目录核心 / crawlers / utils / fixes+sync+analysis / bridge+desktop），辅以 py_compile 全量语法检查（129 文件 0 错误）、AST 重复定义检测（0）、CI 日志真实报错交叉验证。
> 关键"严重"结论已回读源码原文二次核实。

## 统计

| 严重程度 | 数量 |
|---|---|
| 严重 | 5 |
| 中等 | 10 |
| 轻微 | 7 |
| **合计** | **22** |

---

## 一、严重（5 个）

### S1. 持久化浏览器上下文复用判断永远失效，浏览器被反复销毁重建
- 位置：`utils/browser_factory.py:41-49, 127, 143`
- 问题：`launch_persistent_context()` 返回的 context 其 `.browser` 属性恒为 `None`（Playwright 官方行为）。第 127/143 行 `browser = context.browser` 因此总是 None，第 42 行复用判断 `browser is not None and browser.is_connected()` 永远为 False → 每次调用都走 `destroy_thread_resources()`：关 context、rmtree 删 profile、重建浏览器。
- 后果：`use_persistent_context=True` 的爬虫（gcbt_crawler.py:24、seju_crawler.py:26）每次都重建整个浏览器与 user-data 目录，持久化登录态/Cookie 完全失效，性能骤降，profile 数据反复丢失。
- 修复：persistent 模式单独判断复用（保存 `is_persistent` 标记，复用时以 context 是否有效为准，允许 browser 为 None）；清理路径同步适配 persistent 形态。

### S2. Supabase 同步失败批次被游标越过，数据永久漏同步
- 位置：`sync/supabase_sync.py:208-216`
- 问题：某批 SQLite 写入失败时仅累加 `failed_batches` 统计，第 216 行 `last_id = data_list[-1]['id']` 无条件推进分页游标。
- 后果：失败批次的云端记录既没写入本地、也没进入 `synced_ids`（不会被清理），且本次与之后所有运行都从更大 `last_id` 开始——这批记录永远不会重试，形成永久漏同步。
- 修复：游标推进绑定事务成功路径；失败批次 ID 落入失败区并在主循环后单独重试，或中断并保存检查点。

### S3. 未鉴权的任务 API 暴露任意路径写/改文件能力
- 位置：`bridge/api.py:245-255`、`bridge/registry.py:684-713`、`bridge/worker.py:205-317`
- 问题：`POST /api/jobs` 无鉴权/来源校验；`normalize_params()` 对 `text`/路径参数只做 strip 和截断；`_export_links()` 对 `dst_path` 只要求 `.db` 后缀。
- 后果：任何能访问 127.0.0.1:8000 的进程可提交 `tool_id="export-links"`、`params={"dst_path":"任意路径.db","overwrite":true}`，在任意可写位置创建/覆盖 SQLite 文件；其它带 db/output 参数的工具同理。
- 修复：对路径类参数统一 realpath 后限制在 PROJECT_ROOT / PDF_BASE_DIR / 导出目录白名单内；`POST /api/jobs` 增加本机来源校验或 token；单独限制 `danger=True` 工具。

### S4. `fetch-sizes` 的 `apply` 参数绕过 Dry Run 约束
- 位置：`bridge/registry.py:8-9, 156-169`（底层佐证 `fixes/data_cleaner.py:751-766`）
- 问题：注册表约定"默认一律 Dry Run，只有显式 run 才允许写操作"，但 `_fetch_sizes_argv()` 只看 `p.get("apply")` 就追加 `--apply`，与 `run` 无关。
- 后果：前端只勾"写回数据库"不勾"正式抓取"，任务仍会执行写库操作，界面语义与实际行为不一致。
- 修复：改为 `if p.get("run") and p.get("apply")`；对 danger 工具统一强制校验 run 后再生成写参数。

### S5. 磁盘孤儿记录丢失根目录身份，重复相对路径时可能预览/删除错误文件
- 位置：`bridge/db.py:352-365, 415-436, 835, 983-1002`、`desktop/src/Gallery.tsx:537, 555`
- 问题：`_orphan_records()` 同时扫描 PDF_BASE_DIR 和 PROJECT_ROOT/pdf，但记录统一写成 `pdf/{rel}`，真实绝对路径被过滤。两个根下存在相同相对路径时，两条孤儿记录解析出同一个 `pdf_path`；`delete_record()` 只校验目标属于"任一孤儿"，不校验属于该 `ORPHAN-id`。
- 后果：前端删除第二条孤儿可能删掉第一条对应的物理文件。
- 修复：孤儿记录保留根目录信息（输出 resolved_path 正式字段），预览/定位/删除按 ID→精确绝对路径映射执行。

---

## 二、中等（10 个）

### M1. 失效代理环境变量名构造错误，失效代理无法从环境移除
- 位置：`config.py:69-72`
- 问题：`getproxies()` 的键是协议名（http/https），第 70 行却构造 `HTTP`/`HTTPS` 变量名（缺 `_PROXY` 后缀），`os.environ.get("HTTP")` 恒 None，删除逻辑永不生效。
- 后果：httpx/aiohttp 等直读 `HTTP_PROXY` 环境变量的客户端不受 monkey-patch 保护，继续走已失效代理报连接错误。
- 修复：按 `f"{proto}_proxy"`、`f"{proto.upper()}_PROXY"`、`all_proxy` 构造，或把失效代理 host 追加进 NO_PROXY。

### M2. 断点续爬"整页跳过"分支覆盖断点，失败页永久漏抓
- 位置：`crawlers/base_crawler.py:927-937`（问题行 :931，正确参照 :968-974）
- 问题：`items_to_process` 为空的整页跳过路径直接保存 `page_num+1`，未像正常路径那样用 `failed_list_pages`/`first_failed_page` 收敛断点；early_break 后 :1028 的最终校正又不执行。
- 后果：`--resume` 从失败页之后继续，之前失败的列表页/详情页被永久跳过。
- 修复：:931 改用与 :968-974 相同的 `min(page_num+1, min(failed_list_pages), first_failed_page)` 保护；去掉 :1028 的 `not early_break` 限制。

### M3. 代理补给 `still_need` 恒为 False，验证后不足时不会重新抓源
- 位置：`utils/proxy_pool.py:659-662`（根因 :674-677）
- 问题：`check_and_replenish()` 先置 `_is_replenishing=True`，再调 `_should_replenish()`，而后者开头 `if self._is_replenishing or self._is_verifying: return False` 自我短路。
- 后果：候选池够 200 时只验证一次现有代理，可用数仍低于阈值也不会 `fetch_proxies(force=True)`，代理池长期不足。
- 修复：直接用 `len(self._working_proxies) < threshold` 判断，或给 `_should_replenish()` 加 `ignore_flags=True` 参数。

### M4. Supabase 断点状态自动建表使用已被移除的 `/rest/v1/sql` 端点
- 位置：`utils/crawl_state.py:84-125`（关键 :99）
- 问题：通过 `POST {url}/rest/v1/sql` 执行 DDL，该端点在新版 Supabase 项目中已被移除（同仓 `sync/stats.py:160` 注释自证）。
- 后果：表不存在时自动建表必然失败，重试也失败，云端断点续爬状态无法落库。
- 修复：改用预建表探测 / rpc 函数 / Management API，并让 `save_crawl_state` 重试失败时显式报错。

### M5. DynamoDB 建表失败被吞，带着"表已就绪"假状态继续跑
- 位置：`sync/dynamodb_sync.py:105-106`（调用方 :153 未检查返回值）
- 问题：`ensure_dynamodb_table()` 捕获 ClientError 后只打日志正常返回；`run_upload()` 不检查继续执行。
- 后果：权限不足/限流时批量上传静默失败，错误定位被掩盖。
- 修复：返回 bool 或抛出致命异常；`ResourceInUseException` 视为并发创建成功，其余中止 `run_upload()`。

### M6. 看门狗把 HTTP 500 当作服务恢复信号
- 位置：`fixes/data_cleaner.py:703-704`（`_darklyn_is_recovered`）
- 问题：`elif code == 500: ok_count += 1`，而 `_darklyn_query()` 明确把非 200 当失败。
- 后果：API 故障期（全 500）被误判恢复，进入重抓后全部失败、写回 0 条，任务提前结束且无数据回填。
- 修复：删除 500 加分分支，只认 `code==200 且 size 有效且非 FAKE_SIZE`。

### M7. R2 断点续传只比文件大小，损坏文件被当作完整副本
- 位置：`sync/r2_sync.py:240-245`
- 问题：resume 跳过条件仅"本地大小==云端 Size"，未做 PDF magic 校验（同文件 :517-527 已有 `_looks_like_pdf()` 却未在此使用）。
- 后果：字节数相同但内容损坏/非 PDF 的文件永久保留，后续修复不触发。
- 修复：跳过前增加 `_looks_like_pdf(local_path)` 校验，失败则重新下载；更稳妥加 ETag 校验。

### M8. PDF 批量补全的线程清理依赖调度概率，浏览器资源残留
- 位置：`fixes/backfill_missing_pdfs.py:291-308`
- 问题：向线程池提交 `max_workers*2` 个 `destroy_thread_resources` 任务，但该函数只清理调用线程的线程本地资源；哪个 worker 领到任务不确定，同一线程可能领多个、有的 worker 一个也领不到。
- 后果：部分 worker 的 Chromium 上下文/临时 profile/代理绑定残留，长跑积累进程与句柄。
- 修复：把清理放进真正创建资源的工作单元 `try/finally`，删除 clean_futures。

### M9. PDF 维护下载器同类线程清理缺陷
- 位置：`fixes/pdf_maintenance.py:1380-1396`（worker 在 :1272 创建浏览器，成功 :1323-1335 / 失败 :1344-1348 均不清理）
- 问题与后果：同 M8。
- 修复：`process_single_record()` 最外层 `try/finally` 调 `destroy_thread_resources()`，移除 clean_futures。

### M10. 孤儿计数缓存代次竞态，删除后统计被旧扫描覆盖
- 位置：`bridge/db.py:184-192, 439, 578-604`
- 问题：`invalidate_scans()` 递增代次但运行中的 `_refresh_orphan_count()` 结束时无代次检查直接回写。
- 后果：删除孤儿后顶栏统计在 TTL 内显示过期值。
- 修复：`_set_orphan_count(value, generation)` 锁内比较代次，一致才写入。

---

## 三、轻微（7 个）

### L1. 默认 PDF 目录创建无异常保护，与注释的回退声明矛盾
- 位置：`config.py:182-184`（import 期执行）
- 问题：E 盘存在但目录不可写/被占用时 `os.makedirs` 抛 OSError，且发生在 `import config` 阶段，整个程序启动失败；同函数对环境变量目录的创建有 try/except，此处缺失。
- 修复：补 try/except 并回退到项目内 `pdf/`。

### L2. 重试统计 CSV 表头检查在锁外，并发下重复写表头
- 位置：`crawlers/base_crawler.py:29-43`
- 问题：`os.path.isfile` 在锁外执行，多线程可同时判 False 各写一行表头。
- 修复：存在性判断移入 `_RETRY_CSV_LOCK` 内。

### L3. gcbt 站点不可用提前 return，跳过 on_finish 不写运行摘要
- 位置：`crawlers/gcbt_crawler.py:64-72`
- 问题：直接 return，未走基类 finally 的 `on_finish()`，`summary_gcbt.json` 缺失。
- 后果：汇总 Job 误判 gcbt"未运行"，与"避免误报"意图相反。
- 修复：提前 return 前补 `on_finish()`（状态标记 skipped）。

### L4. 浏览器创建失败清理路径无保护，资源泄漏
- 位置：`utils/browser_factory.py:178-187`
- 问题：except 分支裸调 `context.close()` → `browser.close()` → `p.stop()`，前一步抛异常则后续不执行，且不删 profile 目录；与同类 `_cleanup_resources()` 的安全清理不一致。
- 修复：except 改调 `self._cleanup_resources(...)` 后再 raise。

### L5. Bloom Filter 全程只写不读，声称的去重优化是死代码
- 位置：`utils/deduplication.py:50-158, 244-274, 276-374`
- 问题：`__contains__` 全仓无调用，去重仍全量查 DynamoDB，Bloom 的内存与序列化开销纯浪费。
- 修复：在 `check_url_exists`/`filter_existing_urls` 中先以 Bloom 预过滤；或整体删除该功能与 `cache/bloom_filter.pkl` 维护逻辑。

### L6. `list_backups()` 重复的 `os.stat()` 复制粘贴代码
- 位置：`bridge/db.py:1098-1105`
- 修复：删除其中一段重复 stat。

### L7. PDF 第一页瞬时错误不重试，直接降级 iframe
- 位置：`desktop/src/Gallery.tsx:127-143, 160-166`
- 问题：`index===0` 的图片加载失败直接 `setPageCount(0)` 切 iframe，未按注释对偶发错误重试一次。
- 修复：首页也走 retries 计数，重试仍失败才降级。

---

## 四、审查者补充（lead 复核发现）

### X1.【轻微】代理缓存精确键永不命中
- 位置：`.github/workflows/crawl.yml:87-92 vs :116-121`
- 问题：保存的缓存键是 `proxy-cache-${{ run_id }}-${{ run_attempt }}`，恢复却写 `key: proxy-cache-latest`——该精确键从不被保存，每次必 miss 后靠 `restore-keys: proxy-cache-` 前缀回退。功能可用但精确查找每次白做，且语义误导。
- 修复：恢复步骤的 key 直接写 `proxy-cache-${{ github.run_id }}-${{ github.run_attempt }}`（同保存键），或去掉误导性的 latest 键只留前缀回退。

### X2. 基础质量检查结果（无 bug 项）
- py_compile 全量 129 个 .py 文件：0 语法错误。
- AST 同作用域重复函数定义检测：0。
- 运行日志交叉验证：日志中的报错均为代理/网络层面（ERR_SOCKS_CONNECTION_FAILED、熔断），与上述 M1/M3 代码缺陷吻合，无其它未覆盖的代码级崩溃。

---

## 五、修复优先级建议

1. **立即修**：S1（浏览器反复重建，直接拖垮 gcbt/seju 性能与登录态）、S2（数据永久漏同步）、S5（可能删错文件）。
2. **尽快修**：S3/S4（本机 API 暴露面与写库约束）、M1/M2/M3（代理与断点可靠性，直接对应日志中的熔断现象）、M6（看门狗误判）。
3. **排期修**：M4/M5/M7/M8/M9/M10 与全部轻微项。

---

**待审批**：请批复修复范围（全部 22+1 项 / 仅严重 5 项 / 严重+中等 15 项 / 自选编号），批复后按编号逐项修复并提交 diff 供复查。
