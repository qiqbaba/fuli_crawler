import os
import re

def parse_filename(filename):
    """
    解析 PDF 文件名，提取日期前缀和标题。
    支持格式:
      1. YYYY-MM-DD_Title.pdf
      2. Unknown_Date_Title.pdf
      3. Other_Title.pdf (无日期前缀)
    """
    # 移除 .pdf 后缀
    if filename.lower().endswith('.pdf'):
        name_part = filename[:-4]
    else:
        name_part = filename

    # 匹配 YYYY-MM-DD
    date_pattern = re.compile(r"^(\d{4}-\d{2}-\d{2})_(.*)$")
    match = date_pattern.match(name_part)
    if match:
        return match.group(1), match.group(2)

    # 匹配 Unknown_Date
    if name_part.startswith("Unknown_Date_"):
        return "Unknown_Date", name_part[len("Unknown_Date_"):]

    return None, name_part

def clean_title_suffix(title_part):
    """
    剥离标题中可能含有的数字后缀，如 _1, _2 等
    """
    if not title_part:
        return ""
    match = re.search(r"_(?P<num>\d+)$", title_part)
    if match:
        suffix = match.group(0)
        return title_part[:-len(suffix)]
    return title_part

def to_relative_path(pdf_path):
    """将 PDF 路径统一成数据库使用的相对写法：pdf/{相对 PDF 根目录的路径}

    兼容三类输入：
      1. 已带 pdf/ 前缀的相对路径（原样返回，只统一斜杠）
      2. 不带前缀的相对路径（补上 pdf/，保持 年份/文件名 层级）
      3. 绝对路径（按 config.PDF_BASE_DIR 换算真实层级；跨盘符等无法换算时
         才退回「末两级目录」的旧启发式）

    旧实现无条件取末两级目录，会把 PDF 根目录下的文件（如
    E:/hide/fuli_pdf/x.pdf）错误转换成 pdf/fuli_pdf/x.pdf，导致后续
    resolve_pdf_path 找不到文件、重建任务误判缺失重复下载。
    """
    if not pdf_path:
        return ""
    raw = str(pdf_path).strip()
    p = raw.replace('\\', '/')

    if not os.path.isabs(raw):
        parts = [x for x in p.split('/') if x]
        if not parts:
            return ""
        if parts[0].lower() == 'pdf' and '..' not in parts:
            return '/'.join(parts)
        if '..' in parts:
            # 含 .. 的相对路径（如 ../hide/fuli_pdf/x.pdf）无法可靠判断层级，
            # 退回末两级目录的启发式，避免拼出 pdf/../ 这类非法路径
            return f"pdf/{parts[-2]}/{parts[-1]}" if len(parts) >= 2 else parts[-1]
        if len(parts) >= 2:
            return f"pdf/{'/'.join(parts)}"
        return f"pdf/{parts[0]}"

    # 绝对路径：优先按 PDF 根目录计算，保留真实的年份/子目录层级
    try:
        from config import PDF_BASE_DIR
        base = os.path.abspath(PDF_BASE_DIR)
        rel = os.path.relpath(os.path.abspath(raw), base).replace('\\', '/')
        # C2-5：relpath 结果可能恰好是 '..'（raw 为 base 的父目录），
        # 它同样表示目标在 PDF 根目录之外，不能当成 pdf/.. 返回。
        if rel != '.' and not (rel == '..' or rel.startswith('../')):
            return f"pdf/{rel}"
        if rel == '.':
            return ""
    except Exception:
        pass

    parts = [x for x in p.split('/') if x]
    if len(parts) >= 2:
        return f"pdf/{parts[-2]}/{parts[-1]}"
    return p

def generate_unique_path(target_dir, base_name):
    """
    在目标目录下生成一个唯一的文件路径（避免重名覆盖）。

    用 O_CREAT|O_EXCL 原子抢占文件名：旧实现先 exists() 判断再返回路径，
    并发调用会拿到同一个路径并互相覆盖（TOCTOU）。
    """
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)
    name, ext = os.path.splitext(base_name)
    candidate = base_name
    counter = 1
    while True:
        target_path = os.path.join(target_dir, candidate)
        try:
            fd = os.open(target_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            candidate = f"{name}_{counter}{ext}"
            counter += 1
            continue
        else:
            os.close(fd)
            return target_path
