#!/usr/bin/env python3
"""
PDF 广告屏蔽效果实测与审计脚本

针对项目中所有启用 PDF 保存的爬虫站点，执行：
1. 实时抓取第 1 页列表，获取真实有效的详情页 URL（或使用 --url 指定）
2. 基线加载（无广告拦截）：记录页面原始广告元素（iframe / 外链横幅图 / fixed 浮层 / 已知广告选择器）并截图
3. 生产配置加载（精确复用 build_pdf_render_config + _setup_ad_blocking_route + _apply_ad_blocking + page.pdf）
4. 前后 DOM 差异与残留风险审计 + 内容完整性校验（标题、磁力/网盘链接、正文是否误删）
5. 使用 PyMuPDF 将生成的 PDF 逐页渲染为 PNG，便于人工/AI 视觉核查
"""

import argparse
import json
import os
import re
import socket
import sys
import time
from datetime import datetime
from urllib.parse import urlparse

PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
)
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

ALL_PDF_SOURCES = [
    "seju",
    "gcbt",
    "dashen",
    "datang",
    "madou",
    "taose",
    "tanhua",
    "jingpin",
    "jingpin_toupai",
    "mianfei_guochan",
]

# 用于在页面内做全面广告审计的 JS（同时检查已知选择器与启发式可疑广告特征）
DOM_AUDIT_JS = r"""() => {
    const host = (location.hostname || '').toLowerCase();
    const isSameOrSubHost = (h) => {
        if (!h) return true;
        h = h.toLowerCase();
        return h === host || h.endsWith('.' + host) || host.endsWith('.' + h);
    };
    const isResourceScheme = (href) => /^(magnet:|ed2k:|thunder:|mailto:|javascript:|tel:|#)/i.test(href || '');
    const isNetdiskHost = (h) => /(mypikpak|pikpak|pan\.baidu|quark|aliyundrive|alipan|115\.com|lanzou|mega\.nz|mediafire)/i.test(h || '');
    const isVisible = (el) => {
        if (!el) return false;
        const st = getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const descEl = (el) => {
        const r = el.getBoundingClientRect();
        const st = getComputedStyle(el);
        return {
            tag: el.tagName.toLowerCase(),
            id: el.id || '',
            className: typeof el.className === 'string' ? el.className.slice(0, 120) : '',
            style: (el.getAttribute('style') || '').slice(0, 120),
            position: st.position,
            visible: isVisible(el),
            rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
            text: (el.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 80),
        };
    };

    // 1. iframes
    const iframes = Array.from(document.querySelectorAll('iframe')).map(el => ({
        ...descEl(el),
        src: (el.getAttribute('src') || '').slice(0, 160),
    }));

    // 2. fixed / sticky elements (visible)
    const fixedOrSticky = [];
    document.querySelectorAll('*').forEach(el => {
        const st = getComputedStyle(el);
        if ((st.position === 'fixed' || st.position === 'sticky') && isVisible(el)) {
            fixedOrSticky.push(descEl(el));
        }
    });

    // 3. <a><img> banners (区分外链横幅 / 同域非图集横幅 / 疑似 GIF 横幅)
    const linkedImages = [];
    document.querySelectorAll('a[href]').forEach(a => {
        const imgs = a.querySelectorAll('img');
        if (!imgs.length) return;
        const href = a.getAttribute('href') || '';
        if (isResourceScheme(href)) return;
        let linkHost = '';
        try { linkHost = new URL(a.href, location.href).hostname; } catch (e) {}
        const external = !isSameOrSubHost(linkHost) && !isNetdiskHost(linkHost);
        imgs.forEach(img => {
            const r = img.getBoundingClientRect();
            const ar = r.height > 0 ? +(r.width / r.height).toFixed(2) : 0;
            const src = img.getAttribute('src') || img.getAttribute('data-src') || img.getAttribute('data-original') || '';
            const isGif = /\.gif(\?|$)/i.test(src);
            const suspiciousBanner = external || isGif || (r.width >= 300 && r.height > 0 && r.height <= 180 && ar >= 2.8);
            if (suspiciousBanner) {
                linkedImages.push({
                    href: (a.href || href).slice(0, 180),
                    linkHost,
                    external,
                    isGif,
                    aspectRatio: ar,
                    imgSrc: src.slice(0, 180),
                    naturalW: img.naturalWidth || 0,
                    naturalH: img.naturalHeight || 0,
                    visible: isVisible(img),
                    rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
                    parentClass: a.parentElement ? String(a.parentElement.className || '').slice(0, 100) : '',
                    onclick: (a.getAttribute('onclick') || '').slice(0, 80),
                });
            }
        });
    });

    // 4. 独立 <img>（非 <a> 包裹，但可能是外链广告图或 GIF 横幅）
    // 注意：站点正文的影片预览区常用 200x200 的 loading.gif / spinner 占位图，
    // 它们是最常见的独立 <img>，但绝不是广告横幅。判定必须要求“横幅形态”：
    //   - 疑似 loading / spinner / 占位 / 播放器预览等命名直接排除；
    //   - 仅当图片呈明显横向长条（宽高比 >= 2.8 且宽 >= 300 或高 <= 160）时才算独立横幅；
    //   - GIF 亦然，不能再单凭 isGif 命中（正方形小 GIF 多为加载动画）。
    const isPlaceholderImg = (src, el) => {
        const s = (src || '').toLowerCase();
        if (/loading|spinner|placeholder|lazyload|lazy\.|blank\.|pixel|transparent|1x1|dummy|noimage|no-image|default\.(gif|png)/.test(s)) return true;
        const cls = (el && typeof el.className === 'string' ? el.className : '').toLowerCase();
        const parentCls = (el && el.parentElement && typeof el.parentElement.className === 'string' ? el.parentElement.className : '').toLowerCase();
        if (/capture-col|img_item|preview|player|cover-loading/.test(cls + ' ' + parentCls)) return true;
        return false;
    };
    const standaloneBannerImgs = [];
    document.querySelectorAll('img').forEach(img => {
        if (img.closest('a')) return;
        const src = img.getAttribute('src') || img.getAttribute('data-src') || img.getAttribute('data-original') || '';
        if (isPlaceholderImg(src, img)) return;
        const r = img.getBoundingClientRect();
        const ar = r.height > 0 ? +(r.width / r.height).toFixed(2) : 0;
        let imgHost = '';
        try { imgHost = new URL(img.src || src, location.href).hostname; } catch (e) {}
        const isGif = /\.gif(\?|$)/i.test(src);
        const hasOnclick = !!(img.getAttribute('onclick') || (img.parentElement && img.parentElement.getAttribute('onclick')));
        // 真横幅：横向长条（宽高比 >= 2.8，宽 >= 300，高 <= 180）。普通正文大图/正方形 GIF/预览占位都不算。
        const looksLikeBanner = r.width >= 300 && r.height > 0 && r.height <= 180 && ar >= 2.8;
        if (isVisible(img) && (looksLikeBanner || (hasOnclick && ar >= 2.0))) {
            standaloneBannerImgs.push({
                imgSrc: src.slice(0, 180),
                imgHost,
                isGif,
                hasOnclick,
                aspectRatio: ar,
                rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) },
                parentClass: img.parentElement ? String(img.parentElement.className || '').slice(0, 100) : '',
            });
        }
    });

    // 5. 已知广告容器 / 常见广告特征选择器命中情况
    const knownAdSelectors = [
        'div[style*="height:60px"]', 'div[style*="height:55px"]', 'div[style*="height:70px"]',
        'div[style*="height:80px"]', 'div[style*="height:95px"]', 'div[style*="height:140px"]',
        'div[style*="height:150px"]',
        '#bottom_float', '.bottom_float',
        '.layui-layer', '.layui-layer-shade', '[id*="layui-layer"]',
        '.modal', '.modal-backdrop', '.swal-overlay', '.swal-modal', '.swal2-container',
        '#hf-wrapper', '.hf-outer', '.hf-container', '#hf-container', '.hf-link', '.hf-img',
        '[class^="pic_j"]', '[class*=" pic_j"]',
        '#icon-wrapper', '#icon-container', '.partner-zone',
        '.dp-container', '#dp-container', '.dp-link', '.dp-img',
        '.partner-grid', '.partner-links', '.M-PartnerGrid',
        '.site-footer', 'footer.site-footer', '.C-Footer', '.F-Links',
        '.friend-links', '.friend_links', '.footer-links', '.flink-grid', '.flink-box',
        '.gcbt-top-announcement', '.page-tools',
        '.gs-isgood',
        'aside.sidebar', 'div.d_textbanner', 'form#commentform', '.comt-author',
        '.article-footer', 'footer.footer', '.wp-block-search',
        '[class*="ad-box"]', '[class*="ad_box"]', '[class*="banner"]', '[id*="banner"]',
        '[class*="sponsor"]', '[class*="gg_"]', '[id*="gg_"]', '[class*="float-ad"]'
    ];
    const matchedKnownSelectors = {};
    knownAdSelectors.forEach(sel => {
        try {
            const els = Array.from(document.querySelectorAll(sel));
            if (els.length > 0) {
                matchedKnownSelectors[sel] = els.slice(0, 5).map(descEl);
            }
        } catch (e) {}
    });

    // 6. 外部文本/推广链接（非网盘、非磁力）
    const externalLinks = [];
    document.querySelectorAll('a[href]').forEach(a => {
        const href = a.getAttribute('href') || '';
        if (isResourceScheme(href)) return;
        let linkHost = '';
        try { linkHost = new URL(a.href, location.href).hostname; } catch (e) {}
        if (!linkHost || isSameOrSubHost(linkHost) || isNetdiskHost(linkHost)) return;
        if (!isVisible(a)) return;
        externalLinks.push({
            href: (a.href || href).slice(0, 180),
            host: linkHost,
            text: (a.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 60),
            hasImg: !!a.querySelector('img'),
            parentClass: a.parentElement ? String(a.parentElement.className || '').slice(0, 80) : '',
        });
    });

    // 7. onclick 跳广告嫌疑元素
    const onclickEls = [];
    document.querySelectorAll('[onclick]').forEach(el => {
        const oc = el.getAttribute('onclick') || '';
        if (/open\(|location|href/i.test(oc) && isVisible(el)) {
            onclickEls.push({ ...descEl(el), onclick: oc.slice(0, 120) });
        }
    });

    // 7.5 友情链接 / 广告合作页脚
    const adFooters = [];
    document.querySelectorAll('footer, #footer, .footer, .site-footer, .C-Footer, .F-Links, .friend-links, .friend_links, .footer-links, .flink-grid, .flink-box').forEach(el => {
        if (!isVisible(el)) return;
        const txt = (el.innerText || '').trim();
        if (/友情链接|广告联系|广告合作|联系我们/.test(txt)) {
            adFooters.push(descEl(el));
        }
    });

    // 8. 内容完整性校验（必须基于可见 DOM，避免 SPA <script> 里的 __data__ 掩盖正文被误删）
    const bodyText = (document.body ? document.body.innerText : '').trim();
    const visibleHtmlStr = document.body ? document.body.innerHTML : '';
    const hasMagnet = /magnet:\?xt=urn:btih:/i.test(bodyText) || /magnet:\?xt=urn:btih:/i.test(visibleHtmlStr);
    const hasDownloadBtn = Array.from(document.querySelectorAll('a, button')).some(el => {
        if (!isVisible(el)) return false;
        const t = (el.innerText || '').trim();
        const h = el.getAttribute('href') || '';
        return /下载种子|打开磁力|复制磁力|前往下载|网盘|PikPak|磁力/i.test(t) || /download\.php|mypikpak|pikpak|magnet:/i.test(h);
    });
    const hasDownloadLink = hasDownloadBtn || /download\.php|mypikpak|pikpak|ed2k:|thunder:/i.test(visibleHtmlStr);
    const allImgs = Array.from(document.querySelectorAll('img'));
    const visibleContentImgs = allImgs.filter(img => {
        if (!isVisible(img)) return false;
        const r = img.getBoundingClientRect();
        // 排除被广告选择器包裹或明显横幅尺寸的图片
        return r.width >= 100 && r.height >= 100;
    });
    const imgCount = allImgs.length;
    const loadedImgCount = allImgs.filter(i => i.complete && i.naturalWidth > 0).length;

    return {
        url: location.href,
        title: document.title || '',
        scrollWidth: document.documentElement ? document.documentElement.scrollWidth : 0,
        scrollHeight: document.body ? document.body.scrollHeight : 0,
        bodyTextLen: bodyText.length,
        bodyTextSample: bodyText.replace(/\s+/g, ' ').slice(0, 200),
        hasMagnet,
        hasDownloadLink,
        visibleContentImgCount: visibleContentImgs.length,
        imgCount,
        loadedImgCount,
        iframes,
        fixedOrSticky,
        linkedImages,
        standaloneBannerImgs,
        matchedKnownSelectors,
        adFooters,
        externalLinksCount: externalLinks.length,
        externalLinks: externalLinks.slice(0, 25),
        onclickEls: onclickEls.slice(0, 15),
    };
}"""


class DummyDB:
    """只读桩 DB，保证实测过程绝不修改项目数据库"""
    def check_url_exists(self, *args, **kwargs):
        return False

    def filter_existing_urls(self, urls, *args, **kwargs):
        return set()

    def filter_existing_resource_links(self, links, *args, **kwargs):
        return set()


def detect_local_proxy():
    """自动检测本机常见代理端口（优先环境变量 CRAWLER_PROXY）"""
    env_proxy = os.environ.get("CRAWLER_PROXY", "").strip()
    if env_proxy:
        return env_proxy
    for port in (7890, 7897, 10809, 10808):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return f"http://127.0.0.1:{port}"
        except OSError:
            pass
    return None


def get_crawler_instance(source, db):
    from crawlers.dashen_crawler import DashenCrawler
    from crawlers.datang_crawler import DatangCrawler
    from crawlers.gcbt_crawler import GcbtCrawler
    from crawlers.jingpin_crawler import JingpinCrawler
    from crawlers.jingpin_toupai_crawler import JingpinToupaiCrawler
    from crawlers.madou_crawler import MadouCrawler
    from crawlers.mianfei_guochan_crawler import MianfeiGuochanCrawler
    from crawlers.seju_crawler import SejuCrawler
    from crawlers.tanhua_crawler import TanhuaCrawler
    from crawlers.taose_crawler import TaoseCrawler

    mapping = {
        "seju": SejuCrawler,
        "gcbt": GcbtCrawler,
        "dashen": DashenCrawler,
        "datang": DatangCrawler,
        "madou": MadouCrawler,
        "taose": TaoseCrawler,
        "tanhua": TanhuaCrawler,
        "jingpin": JingpinCrawler,
        "jingpin_toupai": JingpinToupaiCrawler,
        "mianfei_guochan": MianfeiGuochanCrawler,
    }
    return mapping[source](db)


def fetch_sample_detail_url(source, crawler):
    """动态抓取站点第 1 页并挑选 1 个真实详情页条目"""
    if source == "seju":
        try:
            html = crawler.fetch_list_page(1)
            items = crawler.parse_list_page(html, 1) if html else []
        finally:
            crawler._destroy_thread_resources()
        # 优先挑带日期或非置顶广告推广的真实文章
        for it in items:
            u = it.get("url", "")
            t = it.get("title", "")
            if "seju.life" in u and "研究所" not in t and "老司机福利资源站" not in t:
                return u, t
        if items:
            return items[0].get("url", ""), items[0].get("title", "")
        return None, None

    html = crawler.fetch_list_page(1)
    items = crawler.parse_list_page(html, 1) if html else []
    if not items:
        return None, None
    return items[0].get("url", ""), items[0].get("title", "")


def render_pdf_to_pngs(pdf_path, out_prefix, max_pages=4):
    """用 PyMuPDF 将 PDF 页面渲染为 PNG，返回生成的 PNG 路径列表与总页数"""
    import pymupdf

    doc = pymupdf.open(pdf_path)
    total_pages = len(doc)
    indices = list(range(min(max_pages, total_pages)))
    if total_pages > max_pages and (total_pages - 1) not in indices:
        indices.append(total_pages - 1)
    pngs = []
    for idx in indices:
        page = doc.load_page(idx)
        pix = page.get_pixmap(dpi=130)
        png_path = f"{out_prefix}_p{idx + 1}.png"
        pix.save(png_path)
        pngs.append(png_path)
    doc.close()
    return pngs, total_pages


def launch_browser_context(playwright, proxy_url=None, persistent_dir=None):
    from config import USER_AGENTS
    from utils.stealth import get_browser_launch_args, apply_stealth

    launch_args = get_browser_launch_args(browser_type="chromium", headless=True)
    proxy_cfg = {"server": proxy_url} if proxy_url else None
    ua = USER_AGENTS[0]

    if persistent_dir:
        os.makedirs(persistent_dir, exist_ok=True)
        try:
            ctx = playwright.chromium.launch_persistent_context(
                user_data_dir=persistent_dir,
                headless=True,
                channel="chrome",
                args=launch_args,
                user_agent=ua,
                viewport={"width": 1280, "height": 900},
                bypass_csp=True,
                ignore_https_errors=True,
                proxy=proxy_cfg,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
            )
        except Exception:
            ctx = playwright.chromium.launch_persistent_context(
                user_data_dir=persistent_dir,
                headless=True,
                args=launch_args,
                user_agent=ua,
                viewport={"width": 1280, "height": 900},
                bypass_csp=True,
                ignore_https_errors=True,
                proxy=proxy_cfg,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
            )
        apply_stealth(ctx, browser_type="chromium")
        return None, ctx

    try:
        browser = playwright.chromium.launch(headless=True, channel="chrome", args=launch_args, proxy=proxy_cfg)
    except Exception:
        browser = playwright.chromium.launch(headless=True, args=launch_args, proxy=proxy_cfg)
    ctx = browser.new_context(
        viewport={"width": 1280, "height": 900},
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        user_agent=ua,
        ignore_https_errors=True,
        bypass_csp=True,
    )
    apply_stealth(ctx, browser_type="chromium")
    return browser, ctx


def wait_cf_if_needed(page, timeout_sec=45):
    def _is_cf():
        try:
            title = page.title() or ""
            if "Just a moment" in title or "Attention Required" in title:
                return True
            return "challenges.cloudflare.com" in (page.url or "").lower()
        except Exception:
            return False

    if not _is_cf():
        return True
    start = time.time()
    while time.time() - start < timeout_sec:
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        time.sleep(2.0)
        if not _is_cf():
            return True
    return False


def audit_single_site(source, target_url, item_title, out_dir, proxy_url, playwright):
    from utils.pdf_generator import PDFGenerator, PDFRenderConfig, build_pdf_render_config

    site_dir = os.path.join(out_dir, source)
    os.makedirs(site_dir, exist_ok=True)
    prod_config = build_pdf_render_config(source)

    if not target_url:
        return {
            "source": source,
            "status": "FETCH_URL_FAILED",
            "error": "未能从第 1 页获取到有效详情页 URL",
        }

    result = {
        "source": source,
        "target_url": target_url,
        "item_title": item_title,
        "config_summary": {
            "ad_selectors_count": len(prod_config.ad_selectors),
            "ad_url_patterns_count": len(prod_config.ad_url_patterns),
            "has_ad_block_js": bool(prod_config.ad_block_js),
            "emulate_media": prod_config.emulate_media,
            "scale": prod_config.scale,
            "margin": prod_config.margin,
            "need_lazy_scroll": prod_config.need_lazy_scroll,
            "wait_until": prod_config.wait_until,
            "referer": prod_config.referer,
        },
        "baseline": None,
        "pre_js_after_network": None,
        "post_js_after_adblock": None,
        "network_blocked_urls": [],
        "pdf": None,
        "artifacts": {},
    }

    pdf_gen = PDFGenerator(r2_uploader=None)
    persistent_dir = os.path.join(site_dir, "_cf_profile") if source == "seju" else None
    browser, ctx = launch_browser_context(playwright, proxy_url=proxy_url, persistent_dir=persistent_dir)

    try:
        # ------------------------------------------------------------------
        # Pass 1: Baseline (无任何网络/JS 广告屏蔽)
        # ------------------------------------------------------------------
        base_page = ctx.new_page()
        try:
            base_cfg = PDFRenderConfig(
                use_common_ad_block=False,
                need_lazy_scroll=prod_config.need_lazy_scroll,
                wait_until=prod_config.wait_until,
                referer=prod_config.referer,
                pre_access_url=prod_config.pre_access_url,
                emulate_media=prod_config.emulate_media,
            )
            pdf_gen._load_target_url(base_page, target_url, base_cfg)
            if source == "seju":
                wait_cf_if_needed(base_page)
                try:
                    base_page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass
                pdf_gen._trigger_lazy_load(base_page)
            if prod_config.emulate_media:
                try:
                    base_page.emulate_media(media=prod_config.emulate_media)
                except Exception:
                    pass

            result["baseline"] = base_page.evaluate(DOM_AUDIT_JS)
            before_png = os.path.join(site_dir, "01_before_adblock.png")
            base_page.screenshot(path=before_png, full_page=True)
            result["artifacts"]["before_png"] = before_png
        except Exception as e:
            result["baseline_error"] = str(e)
        finally:
            try:
                base_page.close()
            except Exception:
                pass

        # ------------------------------------------------------------------
        # Pass 2: Production Ad-Block + PDF Render
        # ------------------------------------------------------------------
        page = ctx.new_page()
        blocked_urls = []
        try:
            # 模拟生产环境路由：seju 在页面加载后才调用 generate_pdf(sub_page, ...)，
            # 其他站点在 goto 前注册 _setup_ad_blocking_route。
            patterns = [re.compile(p, re.I) for p in (prod_config.ad_url_patterns or [])]

            def tracking_ad_blocker(route):
                u = route.request.url
                for pat in patterns:
                    if pat.search(u):
                        blocked_urls.append(u)
                        route.abort()
                        return
                route.fallback()

            if source != "seju" and patterns:
                page.route("**/*", tracking_ad_blocker)

            pdf_gen._load_target_url(page, target_url, prod_config)
            if source == "seju":
                wait_cf_if_needed(page)
                try:
                    page.wait_for_load_state("networkidle", timeout=12000)
                except Exception:
                    pass
                pdf_gen._trigger_lazy_load(page)

            result["pre_js_after_network"] = page.evaluate(DOM_AUDIT_JS)

            # 执行生产环境的 _apply_ad_blocking
            pdf_gen._apply_ad_blocking(page, prod_config)
            time.sleep(0.5)

            if prod_config.emulate_media:
                try:
                    page.emulate_media(media=prod_config.emulate_media)
                except Exception:
                    pass

            result["post_js_after_adblock"] = page.evaluate(DOM_AUDIT_JS)
            result["network_blocked_urls"] = blocked_urls

            after_png = os.path.join(site_dir, "02_after_adblock.png")
            page.screenshot(path=after_png, full_page=True)
            result["artifacts"]["after_png"] = after_png

            pdf_path = os.path.join(site_dir, f"{source}_test.pdf")
            page.pdf(
                path=pdf_path,
                format="A4",
                scale=prod_config.scale,
                print_background=True,
                margin=prod_config.margin,
            )
            pdf_size = os.path.getsize(pdf_path) if os.path.exists(pdf_path) else 0
            pngs, total_pages = render_pdf_to_pngs(pdf_path, os.path.join(site_dir, "03_pdf"), max_pages=4)
            result["pdf"] = {
                "path": pdf_path,
                "size_bytes": pdf_size,
                "total_pages": total_pages,
                "rendered_pngs": pngs,
            }
            result["artifacts"]["pdf_pngs"] = pngs
            result["status"] = "TESTED"
        except Exception as e:
            result["status"] = "RENDER_ERROR"
            result["error"] = str(e)
        finally:
            try:
                page.close()
            except Exception:
                pass
    finally:
        try:
            ctx.close()
        except Exception:
            pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass

    return result


def summarize_site_result(res):
    if res.get("status") != "TESTED":
        return {"source": res.get("source"), "status": res.get("status"), "verdict": "ERROR", "error": res.get("error")}

    b = res.get("baseline") or {}
    a = res.get("post_js_after_adblock") or {}
    visible_iframes = [x for x in a.get("iframes", []) if x.get("visible")]
    # 过滤掉 1x1 统计像素（如 histats）后统计可见横幅广告
    visible_banner_links = [
        x for x in a.get("linkedImages", [])
        if x.get("visible") and (x.get("rect", {}).get("w", 0) > 20 or x.get("rect", {}).get("h", 0) > 20)
    ]

    # 独立横幅图二次防御：仅采纳真正呈横向长条的图片，
    # 排除影片预览区的 loading.gif / spinner / 占位图等正文固有元素（历史误报源）。
    def _is_real_standalone_banner(x):
        src = (x.get("imgSrc") or "").lower()
        if re.search(r"loading|spinner|placeholder|lazyload|blank\.|pixel|transparent|1x1|noimage|no-image|default\.(gif|png)", src):
            return False
        parent_cls = (x.get("parentClass") or "").lower()
        if re.search(r"capture-col|img_item|preview|player", parent_cls):
            return False
        w = x.get("rect", {}).get("w", 0)
        h = x.get("rect", {}).get("h", 0)
        ar = x.get("aspectRatio", 0)
        # 真横幅：宽 >= 300 且为横向长条（ar >= 2.8）或高 <= 160
        return w >= 300 and (ar >= 2.8 or (0 < h <= 160))
    leaked_standalone = [x for x in (a.get("standaloneBannerImgs") or []) if _is_real_standalone_banner(x)]
    b_content_imgs = b.get("visibleContentImgCount", 0)
    a_content_imgs = a.get("visibleContentImgCount", 0)
    content_deleted = (
        a.get("bodyTextLen", 0) < 80
        or (b_content_imgs > 0 and a_content_imgs == 0)
        or ((b.get("hasMagnet") or b.get("hasDownloadLink")) and not (a.get("hasMagnet") or a.get("hasDownloadLink")))
    )
    content_ok = (not content_deleted) and (
        a_content_imgs > 0 or a.get("hasMagnet") or a.get("hasDownloadLink")
    )

    known_remaining = list((a.get("matchedKnownSelectors") or {}).keys())
    # gcbt 的 footer.site-footer 仅含版权声明，其余站点含友链/广告联系
    ad_selectors_leaked = [
        s for s in known_remaining
        if not (res["source"] == "gcbt" and s in (".site-footer", "footer.site-footer"))
        and not (s == ".gs-isgood" and res["source"] == "datang")
    ]
    has_leaked_ads = bool(
        visible_iframes
        or visible_banner_links
        or leaked_standalone
        or a.get("adFooters")
        or ad_selectors_leaked
    )

    if content_deleted:
        verdict = "FAIL_CONTENT_DELETED"
    elif has_leaked_ads:
        verdict = "FAIL_ADS_LEAKED"
    else:
        verdict = "PASS"

    return {
        "source": res["source"],
        "status": res["status"],
        "verdict": verdict,
        "final_url": a.get("url", res.get("target_url")),
        "page_title": a.get("title", ""),
        "network_blocked_count": len(res.get("network_blocked_urls", [])),
        "before_iframes": len(b.get("iframes", [])),
        "after_visible_iframes": len(visible_iframes),
        "before_fixed": len(b.get("fixedOrSticky", [])),
        "after_fixed": len(a.get("fixedOrSticky", [])),
        "before_suspicious_linked_imgs": len(b.get("linkedImages", [])),
        "after_visible_banner_links": len(visible_banner_links),
        "before_standalone_banner_imgs": len(b.get("standaloneBannerImgs", [])),
        "after_standalone_banner_imgs": len(leaked_standalone),
        "before_known_ad_selectors": list((b.get("matchedKnownSelectors") or {}).keys()),
        "after_known_ad_selectors": known_remaining,
        "after_ad_footers": len(a.get("adFooters", [])),
        "after_external_links_count": a.get("externalLinksCount", 0),
        "after_onclick_count": len(a.get("onclickEls", [])),
        "content_ok": content_ok,
        "content_deleted": content_deleted,
        "visibleContentImgs": f"{b_content_imgs}->{a_content_imgs}",
        "hasMagnet": a.get("hasMagnet"),
        "hasDownloadLink": a.get("hasDownloadLink"),
        "bodyTextLen": a.get("bodyTextLen", 0),
        "imgs_loaded": f"{a.get('loadedImgCount', 0)}/{a.get('imgCount', 0)}",
        "pdf_size_kb": round((res.get("pdf") or {}).get("size_bytes", 0) / 1024, 1),
        "pdf_pages": (res.get("pdf") or {}).get("total_pages", 0),
    }


def main():
    parser = argparse.ArgumentParser(description="实测各站点保存 PDF 前 JS/路由广告屏蔽效果")
    parser.add_argument("--sources", nargs="+", default=ALL_PDF_SOURCES, help="要测试的站点列表")
    parser.add_argument("--url", default=None, help="指定单个测试 URL（仅限单站点测试）")
    parser.add_argument("--proxy", default=None, help="指定代理地址（如 http://127.0.0.1:7890），默认自动探测")
    parser.add_argument("--no-proxy", action="store_true", help="强制直连，不使用代理")
    parser.add_argument(
        "--out-dir",
        default=os.path.join(PROJECT_ROOT, "cache", "adblock_audit"),
        help="输出报告、截图与测试 PDF 的目录",
    )
    args = parser.parse_args()

    if args.url and len(args.sources) != 1:
        parser.error("使用 --url 时 --sources 只能指定 1 个站点")

    os.makedirs(args.out_dir, exist_ok=True)
    proxy_url = None if args.no_proxy else (args.proxy or detect_local_proxy())
    if proxy_url:
        os.environ["CRAWLER_PROXY"] = proxy_url
    print(f"[*] Using proxy: {proxy_url or 'DIRECT'}")
    print(f"[*] Output dir: {args.out_dir}")

    # 预先在进入 sync_playwright() 上下文前解析全部待测 URL（避免 SejuCrawler 内部再启动 sync_playwright 触发嵌套冲突）
    db = DummyDB()
    targets = {}
    for src in args.sources:
        if args.url:
            targets[src] = (args.url, f"{src}_manual_url")
        else:
            print(f"[*] Resolving live detail URL for [{src}]...", flush=True)
            try:
                crawler = get_crawler_instance(src, db)
                targets[src] = fetch_sample_detail_url(src, crawler)
            except Exception as e:
                print(f"[!] Failed to resolve URL for [{src}]: {e}", flush=True)
                targets[src] = (None, None)

    import gc
    from playwright.sync_api import sync_playwright

    all_results = []
    with sync_playwright() as p:
        for src in args.sources:
            target_url, item_title = targets.get(src, (None, None))
            print(f"\n=== Testing [{src}] === ({target_url})", flush=True)
            t0 = time.time()
            try:
                res = audit_single_site(src, target_url, item_title, args.out_dir, proxy_url, p)
            except Exception as site_exc:
                res = {
                    "source": src,
                    "target_url": target_url,
                    "status": "SITE_CRASHED",
                    "error": str(site_exc),
                }
            elapsed = round(time.time() - t0, 1)
            res["elapsed_sec"] = elapsed
            all_results.append(res)
            summary = summarize_site_result(res)
            print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
            gc.collect()

    summaries = [summarize_site_result(r) for r in all_results]
    report_json_path = os.path.join(args.out_dir, "audit_report.json")
    with open(report_json_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "proxy": proxy_url or "DIRECT",
                "summaries": summaries,
                "details": all_results,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    report_md_path = os.path.join(args.out_dir, "audit_report.md")
    md_lines = [
        f"# PDF 广告屏蔽实测报告",
        f"",
        f"- 生成时间: `{datetime.now().isoformat(timespec='seconds')}`",
        f"- 代理配置: `{proxy_url or 'DIRECT'}`",
        f"",
        f"| 站点 | 判定 | 网络拦截 | 可见 iframe | 漏出横幅 | 残留广告容器 | 广告页脚 | 正文完整性 | PDF 大小 / 页数 |",
        f"| :--- | :--- | :---: | :---: | :---: | :--- | :---: | :---: | :---: |",
    ]
    for s in summaries:
        if s.get("status") != "TESTED":
            md_lines.append(f"| `{s['source']}` | `{s.get('verdict', 'ERROR')}` | - | - | - | `{s.get('error', '')}` | - | - | - |")
            continue
        leaked_sel = ", ".join(s.get("after_known_ad_selectors") or []) or "无"
        integrity = f"OK ({s.get('visibleContentImgs')}, {s.get('bodyTextLen')}字)" if s.get("content_ok") else f"异常 ({s.get('visibleContentImgs')}, {s.get('bodyTextLen')}字)"
        md_lines.append(
            f"| `{s['source']}` | `{s['verdict']}` | {s['network_blocked_count']} | "
            f"{s['after_visible_iframes']} | {s['after_visible_banner_links']} | "
            f"{leaked_sel} | {s['after_ad_footers']} | {integrity} | "
            f"{s['pdf_size_kb']} KB / {s['pdf_pages']}p |"
        )
    with open(report_md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines) + "\n")

    print(f"\n[+] Audit complete! Full report saved to:\n    - {report_json_path}\n    - {report_md_path}")


if __name__ == "__main__":
    main()
