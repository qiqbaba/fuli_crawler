"""fixes - 本地数据库、记录与 PDF 文件维护修复工具包

本目录提供爬虫系统数据与文件的离线维护、修复、去重清洗与生命周期管理工具，包含以下核心模块：

1. pdf_maintenance.py: PDF 文件全生命周期维护合集
   - check-dates   : 扫描物理 PDF 与数据库发布日期比对，生成审计报告
   - fix-paths     : 将 Unknown_Year 及各年份下文件名日期不一致的 PDF 纠偏移动至正确年份目录
   - redownload    : 自动扫描小于 20KB 的损坏/空白 PDF 并重新抓取渲染覆盖
   - rebuild       : 检查数据库有效记录，将路径相对化并支持多线程并发重新生成物理缺失的 PDF
   - orphan        : 扫描无数据库记录的多余 PDF 隔离至根目录，或将隔离文件还原归位
   - associate     : 扫描磁盘孤儿/未关联 PDF，通过标题与站点智能关联回填数据库空/断链记录
   - clean-missing : 清理数据库中对应物理 PDF 文件已丢失的残留脏记录
   - dedup         : PDF 物理文件多维查重、去重与数据库引用自动纠偏

2. pdf_dedup.py: PDF 多维查重、智能去重与数据库引用自动纠偏工具
   - hash          : 基于 MD5 三阶段快速哈希查重（17万+文件秒级完成）
   - name/title    : 基于文件名/标题变体（如 _1.pdf）查重与主版本判定
   - db            : 数据库内 pdf_path 无效引用死链检测
   - all           : 全量综合查重、导出 CSV、物理删除/隔离与 DB 自动重定向

3. data_cleaner.py: 数据清洗与元数据修复工具合集
   - clean-noise       : 清洗 resource_link 中的残留广告、推广行与标签噪声（支持多云同步）
   - replace-domain    : 批量替换数据库中失效/过期的旧域名与 URL 镜像前缀
   - upgrade-db        : 自动升级 SQLite 表结构对齐标准 12 字段，并从历史数据提取 size/format/pikpak 元数据
   - fetch-sizes       : 并发调用 Darklyn API 批量补全磁力链接文件大小，支持看门狗自动重试入库
   - fetch-empty-links : 针对 resource_link 为空的记录，拉起 Playwright 重新访问页面解析回填

4. record_filter.py: 记录多维去重过滤与导出工具合集
   - duplicates : 按 URL / 磁力链接 / 标题+磁力组合进行多维查重，导出 CSV，批量去重并级联删除 PDF
   - fanhao     : 严格日本 AV 番号识别算法扫描、前缀分布统计、导出独立 SQLite 库或批量删除

5. db_utils.py: 共享数据库与维护基础设施公共库
   - 提供环境初始化、控制台编码配置、数据库连接、备份、表字段探测、相对路径转换及 VACUUM 压缩等公共函数

注意：所有导出符号均通过 __getattr__ 惰性加载。历史实现会在导入 fixes 包时
无条件 import 全部子模块，导致 `python -m fixes.xxx` 触发
"found in sys.modules after import of package 'fixes'" 的 RuntimeWarning，
并在仅仅导入 fixes.db_utils 时也执行各脚本的模块级目录创建等副作用。

惰性加载仅对 `import fixes` 或 `from fixes import 具体符号` 生效；`from fixes import *`
会按 __all__ 逐个触发 __getattr__，等价于一次性导入全部子模块，星号导入场景下惰性失效，
请避免在需要惰性加载的入口使用星号导入。
"""

_LAZY_EXPORTS = {
    # db_utils
    "setup_fixes_module": "fixes.db_utils",
    "get_connection": "fixes.db_utils",
    "get_columns": "fixes.db_utils",
    "get_total_count": "fixes.db_utils",
    "get_db_path": "fixes.db_utils",
    "resolve_pdf_path": "fixes.db_utils",
    "backup_db": "fixes.db_utils",
    "format_size": "fixes.db_utils",
    "vacuum_db": "fixes.db_utils",
    "get_export_dir": "fixes.db_utils",
    "get_timestamp": "fixes.db_utils",
    "export_records_to_db": "fixes.db_utils",
    "export_to_csv": "fixes.db_utils",
    "export_to_json": "fixes.db_utils",
    "delete_records_cascade_pdf": "fixes.db_utils",
    "print_banner": "fixes.db_utils",
    "print_section": "fixes.db_utils",
    "print_step": "fixes.db_utils",
    "print_success": "fixes.db_utils",
    "print_warning": "fixes.db_utils",
    "print_error": "fixes.db_utils",
    "confirm_action": "fixes.db_utils",
    "pause_for_user": "fixes.db_utils",
    # pdf_dedup
    "run_pdf_dedup": "fixes.pdf_dedup",
    "scan_all_physical_pdfs": "fixes.pdf_dedup",
    "find_hash_duplicates": "fixes.pdf_dedup",
    "find_name_variant_duplicates": "fixes.pdf_dedup",
    "find_db_pdf_duplicates": "fixes.pdf_dedup",
    "export_dedup_db": "fixes.pdf_dedup",
    "export_dedup_csv": "fixes.pdf_dedup",
    # pdf_maintenance
    "MissingPDFDownloader": "fixes.pdf_maintenance",
    "run_associate": "fixes.pdf_maintenance",
    "run_rebuild": "fixes.pdf_maintenance",
    "run_check_dates": "fixes.pdf_maintenance",
    "run_fix_names_and_paths": "fixes.pdf_maintenance",
    "run_clean_missing_records": "fixes.pdf_maintenance",
    # data_cleaner
    "run_clean_noise": "fixes.data_cleaner",
    "run_replace_domain": "fixes.data_cleaner",
    "run_upgrade_db": "fixes.data_cleaner",
    "run_fetch_sizes": "fixes.data_cleaner",
    "run_fetch_empty_links": "fixes.data_cleaner",
    # record_filter
    "run_duplicates_cli": "fixes.record_filter",
    "run_fanhao_cli": "fixes.record_filter",
    "get_all_duplicates": "fixes.record_filter",
    "scan_fanhao_records": "fixes.record_filter",
}

__all__ = list(_LAZY_EXPORTS)


def __getattr__(name):
    """惰性导入子模块符号，避免导入 fixes 包时执行全部脚本的模块级副作用。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
