"""resource_link 文本行清洗工具

提供统一的资源链接行过滤逻辑，供爬虫与修复脚本共用：
1. 剔除首部的纯标签行（如 "115 ed2k:"、"磁力："、"磁力资源："、"ed2k:" 等）
2. 剔除尾部的说明/推广行（如 "ed2k请用115保存，迅雷等支持ed2k的客户端会失败"、"更多xx资源，尽在 https://..." 等）
3. 剔除与链接挤在同一行的内嵌说明文字（如 "…|/ ed2k请用115保存…"）
4. 整条记录仅剩标签/说明行时清空；普通内容（含纯文字文章）保持原样，不做截断
"""

import re

# 资源/关键信息行判定模式（命中即视为需要保留的行）
# URL 模式不锚定行首：说明文字与链接混排时链接可能位于行中，
# 整行删除会连带吞掉有效链接，因此只要行内出现即视为资源行。
RESOURCE_PATTERNS = [
    r'magnet:\?',
    r'ed2k://',
    r'thunder://',
    r'https?://',
    r'提取码',
    r'解压密码',
    r'天翼',
]

# M4 修复：尾部说明行判定时，只有真实资源协议/关键信息才阻止删除。
# 纯 http(s) 推广链接不算真实资源，避免 "更多资源，尽在 https://..." 残留。
_REAL_RESOURCE_PATTERNS = [
    r'magnet:\?',
    r'ed2k://',
    r'thunder://',
    r'提取码',
    r'解压密码',
    r'天翼',
]

# 纯标签行模式，如 "115 ed2k:"、"磁力："、"磁力资源："、"ed2k:" 等
LABEL_PATTERNS = [
    r'^115\s*ed2k\s*[:：]?\s*$',
    r'^(磁力|磁力链接|磁力资源|磁力链|ed2k|magnet|thunder|迅雷|天翼云盘|天翼网盘|百度网盘|百度云盘|115网盘|夸克网盘|阿里云盘|蓝奏云)\s*[:：]?\s*$',
]

# 说明/推广行模式，如 "ed2k请用115保存，迅雷等支持ed2k的客户端会失败"、"更多xx资源，尽在 https://..." 等
NOTE_PATTERNS = [
    r'^ed2k请用115保存',
    r'^更多.*?(资源|福利|热舞)',
]

# 内嵌说明文字（与链接挤在同一行时，如 "ed2k://...|/ ed2k请用115保存，迅雷等支持ed2k的客户端会失败"）
# 高危：说明文字后面可能还有同一行的有效链接，删除时必须停在 URL 之前，
# 否则整行尾部（含有效链接）会被一起吞掉。
_INLINE_LINK_START = r'(?:https?://|magnet:\?|ed2k://|thunder://)'
INLINE_NOTE_PATTERNS = [
    r'[ \t]*ed2k请用115保存[^\n]*?(?=' + _INLINE_LINK_START + r'|\n|$)',
]


def _strip_inline_notes(text):
    """剔除行内嵌的说明文字片段"""
    for pattern in INLINE_NOTE_PATTERNS:
        text = re.sub(pattern, '', text)
    return text.strip()


def is_resource_line(line):
    """判断一行是否为真正的资源/关键信息行"""
    lowered = (line or '').strip().lower()
    if not lowered:
        return False
    return any(re.search(pattern, lowered) for pattern in RESOURCE_PATTERNS)


def is_label_line(line):
    """判断一行是否为纯标签行（如 "115 ed2k:"、"磁力："）"""
    lowered = (line or '').strip().lower()
    if not lowered:
        return False
    return any(re.match(pattern, lowered) for pattern in LABEL_PATTERNS)


def is_note_line(line):
    """判断一行是否为说明/推广行（如 "ed2k请用115保存…"、"更多xx资源，尽在 https://…"）"""
    lowered = (line or '').strip().lower()
    if not lowered:
        return False
    return any(re.match(pattern, lowered) for pattern in NOTE_PATTERNS)


def _is_removable_line(line):
    """说明/标签行才可删除；明确推广行优先，真实资源/关键信息行一律保留"""
    if _is_promotional_note_line(line):
        return True
    if is_resource_line(line):
        return False
    return is_label_line(line) or is_note_line(line)


def _is_promotional_note_line(line):
    """判断是否为可删除的说明/推广行（纯 http(s) 推广链接不视为真实资源）"""
    if not is_note_line(line):
        return False
    lowered = (line or '').strip().lower()
    return not any(re.search(pattern, lowered) for pattern in _REAL_RESOURCE_PATTERNS)


def clean_resource_lines(lines):
    """清洗资源链接文本行列表，返回清洗后的行列表

    规则：
    1. 去除空行与首尾空白
    2. 剔除行内嵌的说明文字片段（如 "…|/ ed2k请用115保存…"）
    3. 从首部循环去除纯标签行（如 "115 ed2k:"）与说明行
    4. 从尾部循环去除说明/推广行；纯 http(s) 推广行优先删除，真实资源行保留
    5. 若整条记录只剩标签/说明行（无任何真实内容），返回空列表
    6. 纯文字文章/普通内容保持原样，不做截断
    """
    cleaned = []
    for t in (lines or []):
        t = _strip_inline_notes(t.strip())
        if t:
            cleaned.append(t)
    if not cleaned:
        return []

    # 首部：循环去除纯标签行与说明行（含链接的资源行保留）
    while len(cleaned) > 1 and _is_removable_line(cleaned[0]):
        cleaned.pop(0)
    # 尾部：明确说明/推广行优先；仅纯 http(s) 推广行会被删除，真实资源行保留
    while len(cleaned) > 1 and _is_promotional_note_line(cleaned[-1]):
        cleaned.pop()

    # 若整条记录都是标签/说明行（无任何真实内容），清空
    if all(_is_removable_line(l) for l in cleaned):
        return []

    return cleaned


def clean_resource_link(resource_link):
    """清洗多行 resource_link 字符串，返回清洗后的字符串（无变化时返回原值）"""
    if not resource_link:
        return resource_link
    cleaned = clean_resource_lines(resource_link.split('\n'))
    result = '\n'.join(cleaned)
    return result if result != resource_link else resource_link
