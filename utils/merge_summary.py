"""
汇总所有爬虫模块的运行摘要 (summary_*.json)，生成 GitHub Actions Step Summary Markdown 表格，
并提取熔断爬虫列表写入 stats/circuit_break_crawlers.txt。
"""
import glob
import json
import math
import os
import sys
from typing import Any, Dict, List

# 确保项目根目录在 sys.path 中并设置控制台 utf-8 编码
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from utils import setup_console_utf8
    setup_console_utf8()
except Exception:
    pass

CRAWLER_ORDER = [
    "seju",
    "u3c3",
    "datang",
    "gcbt",
    "madou",
    "jingpin_toupai",
    "taose",
    "dashen",
    "tanhua",
    "jingpin",
    "mianfei_guochan",
]

# 板块失败原因类型 -> 展示文案
CATEGORY_REASON_LABELS = {
    "network": "网络请求失败/超时",
    "empty_parse": "解析为空/结构变更",
    "unknown": "原因未知",
}


def _num(data, key):
    """摘要数值字段容错：null / 空串 / 非数字 / 非有限数一律按 0 处理"""
    value = data.get(key)
    if value is None or value == "":
        return 0
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return 0
        return int(number) if math.isfinite(number) else 0


def merge_summaries(
    stats_dir: str = "downloaded-stats",
    circuit_break_file: str = "stats/circuit_break_crawlers.txt",
    step_summary_file: str = None,
) -> None:
    # 同时收集 stats_dir 与 logs/ 下的摘要；不再因旧目录有文件就忽略新目录。
    summary_files = glob.glob(os.path.join(stats_dir, "summary_*.json"))
    if os.path.isdir("logs"):
        summary_files += glob.glob(os.path.join("logs", "summary_*.json"))

    # 按 crawler 去重：旧目录/新目录出现同一 crawler 的多份摘要时，只保留
    # mtime 最新的一份，避免总计翻倍以及旧数据覆盖新数据。
    by_crawler: Dict[str, Any] = {}
    for sf in summary_files:
        try:
            with open(sf, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
            cname = data.get("crawler")
            if not cname:
                basename = os.path.basename(sf)
                cname = basename.replace("summary_", "").replace(".json", "")
            data["crawler"] = cname
            try:
                mtime = os.path.getmtime(sf)
            except OSError:
                mtime = 0
            prev = by_crawler.get(cname)
            if prev is None or mtime > prev[0]:
                by_crawler[cname] = (mtime, data)
        except Exception as e:
            print(f"[!] 读取摘要文件 {sf} 失败: {e}", file=sys.stderr)

    summaries: List[Dict[str, Any]] = [entry[1] for entry in by_crawler.values()]

    # 按照标准爬虫顺序排序
    def get_sort_key(item: Dict[str, Any]) -> int:
        cname = item.get("crawler", "")
        if cname in CRAWLER_ORDER:
            return CRAWLER_ORDER.index(cname)
        return len(CRAWLER_ORDER) + 1

    summaries.sort(key=get_sort_key)

    # 生成 Markdown 汇总表格
    if not step_summary_file:
        step_summary_file = os.environ.get("GITHUB_STEP_SUMMARY")

    if summaries:
        # 仅当确实读到摘要时才刷新熔断文件；摘要缺失或全部损坏时保留旧状态，
        # 避免无条件写空导致上一次的熔断记录被抹掉。
        circuit_broken = sorted({
            (s.get("crawler") or "unknown")
            for s in summaries if s.get("circuit_break")
        })
        os.makedirs(os.path.dirname(circuit_break_file) or ".", exist_ok=True)
        with open(circuit_break_file, "w", encoding="utf-8") as f:
            f.write(",".join(circuit_broken))

        tot_ins = sum(_num(s, "total_inserted") for s in summaries)
        tot_skp = sum(_num(s, "total_skipped") for s in summaries)
        tot_pgs = sum(_num(s, "total_crawled_pages") for s in summaries)
        tot_fpgs = sum(_num(s, "total_failed_pages") for s in summaries)

        md_lines = [
            "## 🚀 爬虫任务运行汇总\n",
            "| 爬虫模块 | 运行状态 | 入库条数 | 跳过/重复 | 成功抓取页数 | 失败/空页数 | 耗时 | 备注 / 诊断 |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
        ]

        for s in summaries:
            circuit_break = s.get("circuit_break", False)
            failed_cats = s.get("failed_categories", [])
            completed_cats = s.get("completed_categories", [])
            status_str = s.get("status", "")

            if circuit_break:
                status = "🔴 **已熔断**"
                reason = s.get("circuit_break_reason") or "网络超时或连续失败熔断"
                rsn = f"⚠️ {reason}"
            elif status_str == "site_unavailable" or s.get("site_unavailable"):
                status = "🔴 **站点不可用**"
                rsn = "⚠️ 站点当前不可达（5xx/健康检查失败），本次跳过抓取，待站点恢复后自动重试"
            elif status_str == "failed":
                status = "🔴 **失败**"
                failed_total = (
                    _num(s, "total_failed_pages") + _num(s, "total_failed_items")
                )
                rsn = f"⚠️ 零入库且存在 {failed_total} 个失败/空页或失败详情"
            elif failed_cats or status_str == "partial_success":
                status = "🟡 **部分完成**"
                failed_reasons = s.get("failed_category_reasons", {}) or {}
                skipped_info = ", ".join(
                    f"{cat}({CATEGORY_REASON_LABELS.get(failed_reasons.get(cat, 'unknown'), '原因未知')})"
                    for cat in failed_cats
                )
                if completed_cats:
                    comp_info = ", ".join(completed_cats)
                    rsn = f"⚠️ 跳过异常板块: {skipped_info} (已完成: {comp_info})"
                else:
                    rsn = f"⚠️ 跳过异常板块: {skipped_info}"
            else:
                status = "🟢 **正常完成**"
                rsn = "正常完成"

            cname = s.get("crawler", "")
            ins = _num(s, "total_inserted")
            skp = _num(s, "total_skipped")
            pgs = _num(s, "total_crawled_pages")
            fpgs = _num(s, "total_failed_pages")
            dur = s.get("duration") or "-"
            md_lines.append(f"| `{cname}` | {status} | {ins} | {skp} | {pgs} | {fpgs} | {dur} | {rsn} |")

        if len(summaries) > 1:
            md_lines.append(
                f"| **总计 ({len(summaries)} 个模块)** | - | **{tot_ins}** | **{tot_skp}** | **{tot_pgs}** | **{tot_fpgs}** | - | - |"
            )

        md_content = "\n".join(md_lines) + "\n\n"

        print("=== 爬虫任务运行汇总 ===")
        print(md_content)

        if step_summary_file:
            try:
                with open(step_summary_file, "a", encoding="utf-8") as f:
                    f.write(md_content)
                print(f"[+] 已将汇总表写入 GITHUB_STEP_SUMMARY: {step_summary_file}")
            except Exception as e:
                print(f"[!] 写入 GITHUB_STEP_SUMMARY 失败: {e}", file=sys.stderr)
    else:
        print("[*] 未找到任何爬虫运行摘要文件")


if __name__ == "__main__":
    merge_summaries()
