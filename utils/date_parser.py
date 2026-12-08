import re
import calendar
from datetime import datetime, timedelta
from dateutil.relativedelta import relativedelta

def _safe_date(year, month, day):
    """校验年月日是否合法，非法时返回 None"""
    if not (1 <= month <= 12):
        return None
    try:
        max_day = calendar.monthrange(year, month)[1]
        if not (1 <= day <= max_day):
            return None
        return f"{year}-{str(month).zfill(2)}-{str(day).zfill(2)}"
    except Exception:
        return None

def parse_date(date_str):
    """从字符串中提取/推算年份和格式化日期 (YYYY-MM-DD)"""
    if not date_str:
        return "Unknown_Year", "Unknown_Date"
    
    now = datetime.now()
    
    # 格式1: YYYY-MM-DD / YYYY/MM/DD / YYYY年MM月DD日
    # 分隔符必须是明确的日期符号；旧实现的 [^\d]+ 会把
    # "2024年更新 10部 20集" 这类文本硬凑成 2024-10-20。
    match_full = re.search(r'(?<!\d)(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?(?!\d)', date_str)
    if match_full:
        year = int(match_full.group(1))
        month = int(match_full.group(2))
        day = int(match_full.group(3))
        safe_d = _safe_date(year, month, day)
        if safe_d:
            return str(year), safe_d
        # 非法日期不能直接判定为 Unknown，否则会阻断后续的相对时间/
        # MM-DD 解析（例如 "2024-13-40 5天前" 本应能解析出 5 天前）。
        
    # 格式2: X个月前（可带括号标注具体 MM-DD）
    match_month_ago = re.search(r'(\d+)\s*个?月前\s*(?:[（(]\s*(\d{1,2})[^\d]+(\d{1,2})\s*[）)])?', date_str)
    if match_month_ago:
        months_ago = int(match_month_ago.group(1))
        # 使用 relativedelta 进行健壮的日期计算，避免跨年错误
        target_date = now - relativedelta(months=months_ago)
        target_year = target_date.year
        target_month = target_date.month
        if match_month_ago.group(2) and match_month_ago.group(3):
            month = int(match_month_ago.group(2))
            day = int(match_month_ago.group(3))
            # 给定月份晚于推算月份时说明日期属于上一年（如 3 月看到
            # "1个月前(12-20)"，实际是去年 12 月）
            year = target_year - 1 if month > target_month else target_year
            safe_d = _safe_date(year, month, day)
            if safe_d:
                return str(year), safe_d
        safe_day = min(int(now.strftime('%d')), calendar.monthrange(target_year, target_month)[1])
        return str(target_year), f"{target_year}-{str(target_month).zfill(2)}-{str(safe_day).zfill(2)}"        
    # 格式3: X天前
    match_day_ago = re.search(r'(\d+)\s*天前', date_str)
    if match_day_ago:
        days_ago = int(match_day_ago.group(1))
        target_date = now - timedelta(days=days_ago)
        return str(target_date.year), target_date.strftime("%Y-%m-%d")
        
    # 格式4: 刚刚/小时前/分钟前
    if any(keyword in date_str for keyword in ["刚刚", "小时前", "分钟前"]):
        return str(now.year), now.strftime("%Y-%m-%d")
        
    # 格式5: MM-DD / MM月DD日 (默认今年)
    # 先剥离 URL，避免路径中的数字段 /05/15 被误匹配为日期。
    # 连字符仅在整个文本就是 MM-DD（可带方括号）时接受，避免把
    # "5-6人参与"/"3-4kg" 之类区间误判为发布日期。
    text_no_url = re.sub(r'https?://[^\s]+', '', date_str)
    match_short = re.search(r'(?<!\d)(\d{1,2})[/月](\d{1,2})(?:日)?(?!\d)', text_no_url)
    if not match_short:
        match_short = re.fullmatch(r'\s*\[?(\d{1,2})-(\d{1,2})\]?\s*', text_no_url)
    if match_short:
        month_val = int(match_short.group(1))
        day_val = int(match_short.group(2))
        # 列表页日期只有 MM-DD 时按“最近的过去日期”推断：若落在今天之后，
        # 说明是去年发布的，否则 1 月抓到的 12-28 会被标成未来日期并落错年份目录。
        target_year = now.year
        if (month_val, day_val) > (now.month, now.day):
            target_year -= 1
        safe_d = _safe_date(target_year, month_val, day_val)
        if safe_d:
            return str(target_year), safe_d
        
    return "Unknown_Year", "Unknown_Date"
