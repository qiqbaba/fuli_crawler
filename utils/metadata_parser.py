import os
import re
from urllib.parse import urlparse, parse_qs, unquote


def _extract_video_photo_count(text, filter_small_p_without_v=False):
    """
    从文本中提取视频数 (V) 和图片数 (P)，返回格式化字符串如 "30V" 或 "137V/537P"。

    Args:
        text: 要搜索的文本
        filter_small_p_without_v: 若为 True，过滤掉 <=5 且无 V 伴随的 P 值
                                  （用于标题解析，避免将 "3P" 玩法误识别为图片数）

    Returns:
        格式化字符串如 "30V/537P"，无匹配时返回 None
    """
    if not text:
        return None

    v_matches = re.findall(r'(?<![a-zA-Z0-9])(\d+)[Vv](?![a-zA-Z0-9])', text)
    p_matches = re.findall(r'(?<![a-zA-Z0-9])(\d+)[Pp](?![a-zA-Z0-9])', text)

    valid_v = [f"{v}V" for v in v_matches]

    valid_p = []
    bad_resolutions = _BAD_RESOLUTIONS
    for p in p_matches:
        p_int = int(p)
        # 排除常见的视频分辨率（720P/1080P/2160P 等），避免被当成图片数量
        if p_int in bad_resolutions:
            continue
        # 单独的小数字 P (如 3P, 4P) 通常代表玩法而不是图片张数
        if filter_small_p_without_v and p_int <= 5 and not v_matches:
            continue
        valid_p.append(f"{p}P")

    if not valid_v and not valid_p:
        return None

    return "/".join(valid_v + valid_p)

_BAD_RESOLUTIONS = {240, 360, 480, 540, 576, 720, 1080, 1440, 2160, 3840, 4320}
_BAD_YEARS = set(range(1990, 2035))
_SIZE_PATTERN = re.compile(r'^\d+(?:\.\d+)?\s*(?:[KMGT]B?|B)$', re.IGNORECASE)


def parse_title(title):
    """从标题中提取文件大小 size 和资源形式 resource_format"""
    if not title:
        return None, None
        
    # 1. 优先尝试匹配方括号中的内容，这是绝大多数最规范的格式
    bracket_matches = re.findall(r'[\[【]([^\]】]+)[\]】]', title)

    size_val = None
    size_priority = -1  # 0=纯数字, 1=带单位；带单位的 size 更可信
    formats = []

    # 与 _extract_video_photo_count 保持一致：先收集全标题中的 V 标签，
    # 用于判断小数字 P 是玩法标签还是图片张数。
    title_v_matches = re.findall(r'(?<![a-zA-Z0-9])(\d+)[Vv](?![a-zA-Z0-9])', title)

    # C2-9：遍历全部方括号，累加 formats，避免多标签元数据丢失。
    if bracket_matches:
        for bracket_content in bracket_matches:
            parts = bracket_content.split('/')
            for part in parts:
                part = part.strip()
                if not part:
                    continue
                upper = part.upper()
                # 视频 (e.g. 16V) 或者 图片 (e.g. 1077P)
                if re.match(r'^\d+[Vv]$', part):
                    formats.append(upper)
                elif re.match(r'^\d+[Pp]$', part):
                    # 720P/1080P/2160P 等是分辨率标签，不是图片张数
                    p_int = int(part[:-1])
                    if p_int in _BAD_RESOLUTIONS:
                        continue
                    # 小数字 P (如 3P/4P) 在无 V 伴随时通常是玩法标签，不是图片张数
                    if p_int <= 5 and not title_v_matches:
                        continue
                    formats.append(upper)
                elif re.match(r'^\d+[Kk]$', part):
                    # 4K/8K 等画质标签，不是文件大小
                    continue
                elif _SIZE_PATTERN.match(part):
                    # 带单位的 size 优先级最高
                    if size_priority < 1:
                        size_val = upper
                        size_priority = 1
                elif re.match(r'^\d+(?:\.\d+)?$', part):
                    # 纯数字只有在既不是年份也不是常见分辨率时才当作大小，
                    # 避免把 [2024]/[1080] 这类标签写成文件大小。超长数字
                    # 直接跳过，防止 float/int 转换溢出中断整条解析。
                    try:
                        numeric = int(float(part))
                    except (ValueError, OverflowError):
                        continue
                    if numeric not in _BAD_YEARS and numeric not in _BAD_RESOLUTIONS:
                        if size_priority < 0:
                            size_val = upper
                            size_priority = 0
                # 其余方括号内容（中文字幕、无码、日期、标签等）一律忽略。

    # M3 修复：方括号解析后若 size/resource_format 仍为空，继续用无括号兜底正则
    # 扫描完整标题，避免 "[中文字幕] 10.9G" 这类混合格式丢失元数据。
    if size_val is None or not formats:
        # 2. 通过正则匹配标题中的特定元数据
        vp_format = _extract_video_photo_count(title, filter_small_p_without_v=True)
        if vp_format:
            for item in vp_format.split('/'):
                if item not in formats:
                    formats.append(item)

        # 匹配大小，例如 10.9G, 5.83G, 10.9GB, 500MB 等
        if size_val is None:
            size_match = re.search(r'(?<![a-zA-Z0-9])(\d+(?:\.\d+)?\s*[GgMmTt][Bb]?)(?![a-zA-Z0-9])', title)
            if size_match:
                size_val = size_match.group(1).upper()
            
    # 格式化资源形式，例如 "30V" 或 "137V/537P"
    if formats:
        v_parts = [f for f in formats if 'V' in f]
        p_parts = [f for f in formats if 'P' in f]
        resource_format = "/".join(v_parts + p_parts)
    else:
        resource_format = None
        
    return size_val, resource_format

def parse_link_metadata(resource_link):
    """
    尝试从磁力链接或电驴链接中提取 size 和 resource_format
    """
    if not resource_link:
        return None, None
        
    lines = resource_link.strip().split('\n')
    
    for line in lines:
        line = line.strip()
        
        # 1. 尝试解析电驴链接
        if line.lower().startswith("ed2k://"):
            try:
                parts = line.split('|')
                if len(parts) >= 5:
                    raw_name = parts[2]
                    raw_size = parts[3]
                    
                    # 1.1 解析大小
                    size_str = None
                    if raw_size.isdigit():
                        bytes_val = int(raw_size)
                        if bytes_val >= 1024**3:
                            size_str = f"{bytes_val / (1024**3):.2f}GB"
                        else:
                            size_str = f"{bytes_val / (1024**2):.2f}MB"
                    
                    # 1.2 解析资源形式
                    decoded_name = unquote(raw_name)
                    vp_format = _extract_video_photo_count(decoded_name)
                    if vp_format:
                        resource_format = vp_format
                    else:
                        ext_match = re.search(r'\.([a-zA-Z0-9]+)$', decoded_name)
                        resource_format = ext_match.group(1).upper() if ext_match else None

                    # L2 修复：首条链接无有效字段时继续看下一条，不提前返回。
                    if size_str or resource_format:
                        return size_str, resource_format
            except Exception:
                pass

        # 2. 尝试解析磁力链接
        elif line.lower().startswith("magnet:?"):
            try:
                parsed = urlparse(line)
                query_params = parse_qs(parsed.query, keep_blank_values=True)
                
                size_str = None
                resource_format = None
                
                # 2.1 解析大小
                xl_list = query_params.get('xl')
                if xl_list and xl_list[0].isdigit():
                    bytes_val = int(xl_list[0])
                    if bytes_val >= 1024**3:
                        size_str = f"{bytes_val / (1024**3):.2f}GB"
                    else:
                        size_str = f"{bytes_val / (1024**2):.2f}MB"
                        
                # 2.2 解析资源形式
                dn_list = query_params.get('dn')
                if dn_list:
                    # parse_qs 已完成一次解码；再次 unquote 会改写含 %25xx 的文件名
                    decoded_dn = dn_list[0]
                    vp_format = _extract_video_photo_count(decoded_dn)
                    if vp_format:
                        resource_format = vp_format
                    else:
                        ext_match = re.search(r'\.([a-zA-Z0-9]+)$', decoded_dn)
                        resource_format = ext_match.group(1).upper() if ext_match else None

                # L2 修复：首条磁力无 xl/dn 时继续看下一条。
                if size_str or resource_format:
                    return size_str, resource_format
            except Exception:
                pass
                
    return None, None

_PIKPAK_HOSTS = ('pikpak.com', 'mypikpak.com')


def _is_pikpak_host(host):
    """精确校验主机名是否为 PikPak 官方域名或其子域，杜绝 pikpak.com.evil.com 伪装"""
    host = (host or '').strip().lower().rstrip('.')
    return bool(host) and any(
        host == name or host.endswith('.' + name) for name in _PIKPAK_HOSTS
    )


def parse_pikpak_link(resource_link):
    """
    尝试从 resource_link 中提取 PikPak 链接。

    旧正则在 `pikpak.com.evil.com` 这类多级后缀上会只截取到 `pikpak.com`，
    把被截断的假链接写回数据库；这里改为宽泛抓取 URL 后用 urlparse 校验 host。
    """
    if not resource_link:
        return None
    for m in re.finditer(r'https?://[^\s，。；）)]+', resource_link):
        url = m.group(0).rstrip('.,;:!?】]')
        try:
            host = urlparse(url).hostname
        except Exception:
            continue
        if _is_pikpak_host(host):
            return url
    return None


def sanitize_filename(filename):
    """清理文件名中的非法字符，移除表情符号及特殊变体字符防止编码问题"""
    if filename is None:
        return ""
    filename = str(filename)
    # 替换 Windows 文件名非法字符
    filename = re.sub(r'[\\/:*?"<>|]', '_', filename)
    # C2-10：清除 ASCII 控制字符（0x00-0x1f）
    filename = re.sub(r'[\x00-\x1f]', '', filename)
    # 移除非 BMP 字符（如 Emoji 等 Unicode 码点大于 0xFFFF 的字符）
    filename = re.sub(r'[^\u0000-\uFFFF]', '', filename)
    # 移除特殊的不可见控制字符和变体选择器
    filename = re.sub(r'[\u200b-\u200d\ufe00-\ufe0f\ufeff]', '', filename)
    filename = filename.strip(" .")
    # C2-10：Windows 保留名（去扩展名后判断，不区分大小写），命中加下划线前缀
    stem = os.path.splitext(filename)[0].upper() if filename else ""
    reserved_names = {'CON', 'PRN', 'AUX', 'NUL'}
    reserved_names |= {f'COM{i}' for i in range(1, 10)}
    reserved_names |= {f'LPT{i}' for i in range(1, 10)}
    if stem in reserved_names:
        filename = '_' + filename
    # Windows 单个文件名上限 255 字符；这里预留日期/来源/扩展名的空间，
    # 避免超长标题触发 ENAMETOOLONG 导致 PDF 永久无法生成。
    return filename[:120]
