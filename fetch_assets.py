import argparse
import asyncio
import json
import os
import re
import hashlib
from pathlib import Path
from urllib.parse import urlparse, unquote, urljoin
from playwright.async_api import async_playwright

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36"
)

NOISE_HOST_KEYWORDS = [
    "chartbeat", "doubleclick", "googlesyndication", "googletag",
    "adservice", "amazon-adsystem", "criteo", "taboola", "outbrain",
    "scorecardresearch", "quantserve", "moatads", "datadog",
    "google-analytics", "facebook", "twitter", "tiktok", "snapchat",
]
NOISE_PATH_KEYWORDS = [
    "/ping", "ping?", "track", "beacon", "metrics", "analytics", "pixel",
]
IRRELEVANT_STEMS = [
    "logo", "icon", "sprite", "favicon", "blank", "placeholder",
    "tracking", "pixel", "ads", "ad_",
]

MIN_BYTES = {
    ("video", "mp4"): 100_000,
    ("image", "jpeg"): 5_000,
    ("image", "webp"): 4_000,
    ("image", "gif"): 5_000,
    ("model", "glb"): 50_000,
}

ASSET_URL_RE = re.compile(
    r'https?://[^\s"\'<>\)\]\\]+\.(?:mp4|jpg|jpeg|webp|gif|glb)(?:\?[^\s"\'<>\)\]\\]*)?',
    re.IGNORECASE,
)


def clean_name(text):
    text = unquote(text or "")
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"[^a-zA-Z0-9_\-\.]", "", text)
    return text[:60].lower() or "untitled"


def get_slug(url):
    parts = [p for p in urlparse(url).path.split("/") if p]
    return parts[-1] if parts else "unknown_post"


def short_hash(u):
    return hashlib.sha1(u.encode("utf-8")).hexdigest()[:8]


def strip_fragment(u):
    return u.split("#", 1)[0]


def strip_query(u):
    return u.split("?", 1)[0]


def is_allowed_host(u):
    try:
        h = (urlparse(u).hostname or "").lower()
    except Exception:
        return False
    return h.endswith("nytimes.com") or h.endswith("nyt.com")


def is_noise(u):
    lu = u.lower()
    return (
        any(k in lu for k in NOISE_HOST_KEYWORDS)
        or any(k in lu for k in NOISE_PATH_KEYWORDS)
    )


def is_irrelevant_filename(stem):
    s = stem.lower()
    return any(k in s for k in IRRELEVANT_STEMS)


def infer_kind_and_format_from_url(u):
    lu = strip_query(u).lower()
    if lu.endswith(".mp4") or "/.mp4" in lu or "/mp4/" in lu:
        return ("video", "mp4")
    if lu.endswith(".jpg") or lu.endswith(".jpeg"):
        return ("image", "jpeg")
    if lu.endswith(".gif"):
        return ("image", "gif")
    if lu.endswith(".webp"):
        return ("image", "webp")
    if lu.endswith(".glb") or ".glb" in lu:
        return ("model", "glb")
    return (None, None)


def infer_kind_and_format(u, ct=""):
    kind, fmt = infer_kind_and_format_from_url(u)
    if kind:
        return (kind, fmt)
    lct = (ct or "").lower()
    if "video/mp4" in lct:
        return ("video", "mp4")
    if "model/gltf-binary" in lct:
        return ("model", "glb")
    if "image/jpeg" in lct:
        return ("image", "jpeg")
    if "image/gif" in lct:
        return ("image", "gif")
    if "image/webp" in lct:
        return ("image", "webp")
    return (None, None)


async def enable_stealth(page):
    await page.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
        Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
    """)


async def force_video_sources(page):
    await page.evaluate("""
        () => {
            document.querySelectorAll('video').forEach(v => {
                v.setAttribute('preload', 'auto');
                v.muted = true;
                v.querySelectorAll('source').forEach(s => {
                    const ds = s.getAttribute('data-src');
                    if (ds && !s.getAttribute('src')) {
                        s.setAttribute('src', ds);
                    }
                });
                const vds = v.getAttribute('data-src');
                if (vds && !v.getAttribute('src')) {
                    v.setAttribute('src', vds);
                }
                try { v.load(); } catch(e) {}
            });
        }
    """)


async def scroll_full_page(page, scroll_state):
    await force_video_sources(page)

    print("SCROLLING PASS 1...")
    total_height = await page.evaluate("document.body.scrollHeight")
    viewport_height = await page.evaluate("window.innerHeight")
    step = max(viewport_height // 3, 300)
    current = 0

    while current < total_height:
        await page.mouse.wheel(0, step)
        current += step
        scroll_state["y"] = min(current, total_height)
        await page.wait_for_timeout(500)
        try:
            await page.evaluate("""
                () => {
                    document.querySelectorAll('video').forEach(v => {
                        const r = v.getBoundingClientRect();
                        if (r.top < window.innerHeight * 2 && r.bottom > -window.innerHeight) {
                            v.setAttribute('preload', 'auto');
                            v.muted = true;
                            v.querySelectorAll('source').forEach(s => {
                                const ds = s.getAttribute('data-src');
                                if (ds && !s.getAttribute('src')) s.setAttribute('src', ds);
                            });
                            try { v.load(); v.play().catch(() => {}); } catch(e) {}
                        }
                    });
                }
            """)
        except Exception:
            pass
        new_height = await page.evaluate("document.body.scrollHeight")
        if new_height > total_height:
            total_height = new_height

    await page.wait_for_timeout(2000)

    print("SCROLLING PASS 2...")
    await page.evaluate("window.scrollTo(0, 0)")
    await page.wait_for_timeout(500)
    total_height = await page.evaluate("document.body.scrollHeight")
    current = 0
    while current < total_height:
        await page.evaluate(f"window.scrollTo(0, {current})")
        current += viewport_height
        scroll_state["y"] = min(current, total_height)
        await page.wait_for_timeout(400)
        try:
            await page.evaluate("""
                () => {
                    document.querySelectorAll('video').forEach(v => {
                        const r = v.getBoundingClientRect();
                        if (r.top < window.innerHeight * 2 && r.bottom > -window.innerHeight) {
                            v.setAttribute('preload', 'auto');
                            v.muted = true;
                            v.querySelectorAll('source').forEach(s => {
                                const ds = s.getAttribute('data-src');
                                if (ds && !s.getAttribute('src')) s.setAttribute('src', ds);
                            });
                            try { v.load(); v.play().catch(() => {}); } catch(e) {}
                        }
                    });
                }
            """)
        except Exception:
            pass
        new_height = await page.evaluate("document.body.scrollHeight")
        if new_height > total_height:
            total_height = new_height

    await page.wait_for_timeout(1500)

    print("SCROLLING PASS 3 (video focus)...")
    video_positions = await page.evaluate("""
        () => {
            const positions = [];
            document.querySelectorAll('video').forEach(v => {
                const r = v.getBoundingClientRect();
                positions.push(Math.round(r.top + window.scrollY));
            });
            return positions;
        }
    """)
    for vp in video_positions:
        target = max(0, vp - viewport_height // 2)
        await page.evaluate(f"window.scrollTo(0, {target})")
        scroll_state["y"] = target
        await page.wait_for_timeout(800)
        await force_video_sources(page)
        await page.wait_for_timeout(500)

    await page.evaluate("window.scrollTo(0, 0)")
    await page.wait_for_timeout(1000)


def setup_network_interception(page, scroll_state, network_assets):
    saved_keys = set()
    url_request_y = {}

    def handle_request(request):
        try:
            u = strip_fragment(request.url)
            base = strip_query(u)
            kind, _ = infer_kind_and_format_from_url(base)
            if kind:
                url_request_y[base] = int(scroll_state.get("y", 0))
        except Exception:
            pass

    async def handle_response(response):
        try:
            if response.status not in [200, 206]:
                return
            u_full = strip_fragment(response.url)
            if not is_allowed_host(u_full):
                return
            if is_noise(u_full):
                return
            ct = response.headers.get("content-type", "")
            kind, fmt = infer_kind_and_format(u_full, ct)
            if kind is None:
                return
            base = strip_query(u_full)
            key = f"{kind}:{fmt}:{base}"
            if key in saved_keys:
                return
            saved_keys.add(key)
            y_pos = url_request_y.get(base, scroll_state.get("y", 0))
            try:
                size = int(response.headers.get("content-length", 0))
            except Exception:
                size = 0
            network_assets.append({
                "type": kind,
                "format": fmt,
                "y": int(y_pos),
                "original_url": u_full,
                "content_type": ct.lower(),
                "content_length": int(size) if size else 0,
            })
        except Exception:
            pass

    page.on("request", handle_request)
    page.on("response", handle_response)


async def extract_dom_assets(page):
    js = r"""
    () => {
        const NOISE_SEL = [
            'nav', 'footer', 'header',
            '[class*="ad-"]', '[class*="Ad-"]', '[class*="AdSlot"]',
            '[data-testid*="ad"]', '[id*="ad-"]',
            '[class*="promo"]', '[class*="newsletter"]',
            '[class*="subscribe"]', '[class*="related"]',
            '[class*="share-tool"]', '[class*="social"]',
            '[role="complementary"]',
            '[aria-label*="advertisement"]',
            '[class*="byline"]', '[class*="credit"]',
        ].join(', ');

        function isInNoise(el) {
            try { return !!el.closest(NOISE_SEL); } catch(e) { return false; }
        }

        function parseSrcset(srcset) {
            if (!srcset) return [];
            return srcset.split(',').map(s => {
                const parts = s.trim().split(/\s+/);
                return { url: parts[0], value: parseInt(parts[1]) || 0 };
            }).filter(x => x.url && !x.url.startsWith('data:'));
        }

        function bestUrl(srcset) {
            const entries = parseSrcset(srcset);
            if (!entries.length) return null;
            entries.sort((a, b) => b.value - a.value);
            return entries[0].url;
        }

        function getY(el) {
            try {
                const rect = el.getBoundingClientRect();
                return Math.round(rect.top + window.scrollY);
            } catch(e) { return 0; }
        }

        const results = [];
        const seen = new Set();

        function addUrl(url, y) {
            if (!url || url.startsWith('data:') || url.startsWith('blob:')) return;
            url = url.split('#')[0];
            const base = url.split('?')[0];
            if (seen.has(base)) return;
            seen.add(base);
            results.push({ url: url, y: y });
        }

        document.querySelectorAll('img').forEach(img => {
            if (isInNoise(img)) return;
            const y = getY(img);
            const srcset = img.getAttribute('srcset') || img.getAttribute('data-srcset');
            if (srcset) addUrl(bestUrl(srcset), y);
            const dataSrc = img.getAttribute('data-src') || img.getAttribute('data-lazy-src');
            if (dataSrc) addUrl(dataSrc, y);
            if (img.currentSrc) addUrl(img.currentSrc, y);
            if (img.src) addUrl(img.src, y);
        });

        document.querySelectorAll('picture source').forEach(source => {
            if (isInNoise(source)) return;
            const y = getY(source.closest('picture') || source);
            const srcset = source.getAttribute('srcset');
            if (srcset) addUrl(bestUrl(srcset), y);
        });

        document.querySelectorAll('video').forEach(video => {
            if (isInNoise(video)) return;
            const y = getY(video);
            video.querySelectorAll('source').forEach(source => {
                if (source.src) addUrl(source.src, y);
                const dataSrc = source.getAttribute('data-src');
                if (dataSrc) addUrl(dataSrc, y);
            });
            if (video.currentSrc) addUrl(video.currentSrc, y);
            if (video.src) addUrl(video.src, y);
            const poster = video.getAttribute('poster');
            if (poster) addUrl(poster, y);
        });

        document.querySelectorAll('a[href$=".glb"], a[href*=".glb?"]').forEach(a => {
            if (isInNoise(a)) return;
            addUrl(a.href, getY(a));
        });
        document.querySelectorAll('model-viewer, [data-src$=".glb"]').forEach(el => {
            if (isInNoise(el)) return;
            const src = el.getAttribute('src') || el.getAttribute('data-src');
            if (src) addUrl(src, getY(el));
        });

        return results;
    }
    """
    return await page.evaluate(js)


async def extract_urls_from_page_source(page):
    html = await page.content()
    script_texts = await page.evaluate("""
        () => {
            return [...document.querySelectorAll('script')].map(s => s.textContent || '');
        }
    """)
    combined = html + "\n" + "\n".join(script_texts)
    raw_urls = ASSET_URL_RE.findall(combined)
    results = []
    seen = set()
    for u in raw_urls:
        u = u.replace("\\u002F", "/").replace("\\/", "/")
        u = strip_fragment(u)
        base = strip_query(u)
        if base in seen:
            continue
        seen.add(base)
        if not is_allowed_host(u):
            continue
        if is_noise(u):
            continue
        kind, fmt = infer_kind_and_format_from_url(base)
        if kind:
            results.append({"url": u, "y": 0})
    return results


def merge_assets(network_assets, dom_assets, source_assets=None):
    merged = {}

    for a in network_assets:
        u = strip_fragment(a.get("original_url", ""))
        if not u:
            continue
        base = strip_query(u)
        kind = a.get("type")
        fmt = a.get("format")
        if not kind or not fmt:
            continue
        key = f"{kind}:{fmt}:{base}"
        if key not in merged:
            merged[key] = a

    for d in dom_assets:
        u = strip_fragment(d.get("url", ""))
        if not u:
            continue
        if not is_allowed_host(u):
            continue
        if is_noise(u):
            continue
        base = strip_query(u)
        kind, fmt = infer_kind_and_format_from_url(base)
        if not kind:
            continue
        key = f"{kind}:{fmt}:{base}"
        if key not in merged:
            merged[key] = {
                "type": kind,
                "format": fmt,
                "y": int(d.get("y", 0)),
                "original_url": u,
                "content_type": "",
                "content_length": 0,
            }
        else:
            existing_y = merged[key].get("y", 0)
            dom_y = int(d.get("y", 0))
            if dom_y > 0 and (existing_y == 0 or dom_y < existing_y):
                merged[key]["y"] = dom_y

    for s in (source_assets or []):
        u = strip_fragment(s.get("url", ""))
        if not u:
            continue
        base = strip_query(u)
        kind, fmt = infer_kind_and_format_from_url(base)
        if not kind:
            continue
        key = f"{kind}:{fmt}:{base}"
        if key not in merged:
            merged[key] = {
                "type": kind,
                "format": fmt,
                "y": 0,
                "original_url": u,
                "content_type": "",
                "content_length": 0,
            }

    return list(merged.values())


async def download_assets(context, post_url, out_dir, all_assets):
    def make_dirs():
        (out_dir / "videos").mkdir(parents=True, exist_ok=True)
        for ext in ["jpeg", "gif", "webp"]:
            (out_dir / "images" / ext).mkdir(parents=True, exist_ok=True)
        (out_dir / "models").mkdir(parents=True, exist_ok=True)

    def target_subfolder(kind, fmt):
        if kind == "video":
            return "videos"
        if kind == "image":
            return f"images/{fmt}"
        if kind == "model":
            return "models"
        return "assets"

    def label(kind):
        mapping = {"video": "VIDEO", "image": "IMAGE", "model": "MODEL"}
        return mapping.get(kind, "ASSET")

    def filename_from_url(u, kind, fmt):
        base = os.path.basename(urlparse(strip_query(u)).path) or "asset"
        base = unquote(base)
        base = re.sub(r"\s+", "_", base)
        base = re.sub(r"[^a-zA-Z0-9_\-\.]", "", base)
        base_no_ext = re.sub(r"\.[a-zA-Z0-9]{1,6}$", "", base)
        base_no_ext = base_no_ext[:60].lower() or "asset"
        ext_map = {
            ("video", "mp4"): "mp4",
            ("image", "jpeg"): "jpeg",
            ("image", "gif"): "gif",
            ("image", "webp"): "webp",
            ("model", "glb"): "glb",
        }
        ext = ext_map.get((kind, fmt), fmt)
        return base_no_ext, ext

    make_dirs()

    dedup = {}
    for a in all_assets:
        u = strip_fragment(a.get("original_url", ""))
        if not u or not is_allowed_host(u) or is_noise(u):
            continue
        kind = a.get("type")
        fmt = a.get("format")
        if kind == "video" and fmt != "mp4":
            continue
        if kind == "image" and fmt not in ["jpeg", "gif", "webp"]:
            continue
        if kind == "model" and fmt != "glb":
            continue
        key = f"{kind}:{fmt}:{strip_query(u)}"
        if key not in dedup or int(a.get("y", 0)) < int(dedup[key].get("y", 0)):
            dedup[key] = a

    final_assets = []
    for _, a in sorted(dedup.items(), key=lambda kv: int(kv[1].get("y", 0))):
        u = strip_fragment(a["original_url"])
        kind = a["type"]
        fmt = a["format"]

        stem, ext = filename_from_url(u, kind, fmt)
        if is_irrelevant_filename(stem):
            continue

        y = int(a.get("y", 0))
        subfolder = target_subfolder(kind, fmt)
        prefix = f"{y:06d}__{label(kind)}__{stem}"
        fname = f"{prefix}.{ext}"

        save_dir = out_dir / subfolder
        save_dir.mkdir(parents=True, exist_ok=True)
        save_path = save_dir / fname
        if save_path.exists():
            fname = f"{prefix}__{short_hash(u)}.{ext}"
            save_path = save_dir / fname

        accept_map = {
            "mp4": "video/mp4,*/*;q=0.8",
            "jpeg": "image/jpeg,image/*;q=0.8,*/*;q=0.5",
            "gif": "image/gif,image/*;q=0.8,*/*;q=0.5",
            "webp": "image/webp,image/*;q=0.8,*/*;q=0.5",
            "glb": "*/*",
        }
        headers = {
            "referer": post_url,
            "accept": accept_map.get(fmt, "*/*"),
        }

        try:
            resp = await context.request.get(u, headers=headers, timeout=90000)
        except Exception as e:
            print(f"  FETCH FAILED [{stem}]: {e}")
            continue
        if resp.status not in [200, 206]:
            print(f"  HTTP {resp.status} [{stem}]: {u[:120]}")
            continue

        ct = (resp.headers.get("content-type", "") or "").lower()
        actual_kind, actual_fmt = infer_kind_and_format(u, ct)

        if kind == "video" and actual_kind != "video":
            continue
        if kind == "model" and actual_kind != "model":
            continue
        if kind == "image" and actual_kind != "image":
            continue

        body = await resp.body()
        min_size = MIN_BYTES.get((kind, fmt), 0)
        if len(body) < min_size:
            continue

        if actual_fmt and actual_fmt != fmt:
            ext_remap = {
                "jpeg": "jpeg", "gif": "gif", "webp": "webp",
                "mp4": "mp4", "glb": "glb",
            }
            new_ext = ext_remap.get(actual_fmt, ext)
            if new_ext != ext:
                new_subfolder = target_subfolder(kind, actual_fmt)
                new_prefix = f"{y:06d}__{label(kind)}__{stem}"
                fname = f"{new_prefix}.{new_ext}"
                save_dir = out_dir / new_subfolder
                save_dir.mkdir(parents=True, exist_ok=True)
                save_path = save_dir / fname
                if save_path.exists():
                    fname = f"{new_prefix}__{short_hash(u)}.{new_ext}"
                    save_path = save_dir / fname
                subfolder = new_subfolder
                ext = new_ext
                fmt = actual_fmt

        with open(save_path, "wb") as f:
            f.write(body)

        print(f"  SAVED [{kind.upper()}]: {subfolder}/{fname} ({len(body)} bytes)")

        final_assets.append({
            "type": kind,
            "format": fmt,
            "y": y,
            "filename": fname,
            "path": f"{subfolder}/{fname}",
            "original_url": u,
            "bytes": len(body),
            "content_type": ct,
        })

    return final_assets


async def extract_clean_text(page):
    js = r"""
    () => {
        const root = document.querySelector('article') || document.body;

        const isNoise = (el) => {
            const cls = (el.className || '').toString().toLowerCase();
            const tid = (el.getAttribute('data-testid') || '').toLowerCase();
            const pattern = /(ad|ads|promo|newsletter|subscribe|related|footer|header|share-tools|menu)/;
            if (pattern.test(cls) || pattern.test(tid)) return true;
            if (el.closest('nav, footer, header')) return true;
            return false;
        };

        const candidates = [...root.querySelectorAll('p, h1, h2, h3, h4, li, div, span')];
        const results = [];
        const seenTexts = new Set();

        candidates.forEach(el => {
            if (isNoise(el)) return;

            const text = el.innerText.trim();
            if (text.length < 15) return;

            const hasDirectText = [...el.childNodes].some(
                n => n.nodeType === 3 && n.textContent.trim().length > 0
            );
            if (!hasDirectText) return;

            const rect = el.getBoundingClientRect();
            if (rect.width === 0 || rect.height === 0) return;

            const y = Math.round(rect.top + window.scrollY);
            const cls = (el.className || '').toString().toLowerCase();
            const isOverlay = cls.includes('overlay')
                || cls.includes('annotation')
                || cls.includes('step')
                || cls.includes('caption');

            const signature = text.substring(0, 50);
            if (seenTexts.has(signature)) return;
            seenTexts.add(signature);

            results.push({
                text: text,
                y: y,
                h: Math.round(rect.height),
                type: isOverlay ? 'annotation' : 'body',
                tag: el.tagName.toLowerCase(),
            });
        });

        return results.sort((a, b) => a.y - b.y);
    }
    """
    return await page.evaluate(js)


def generate_manifest(out_dir, slug, text_data, assets_data):
    text_data.sort(key=lambda x: x["y"])
    assets_data.sort(key=lambda x: x["y"])

    for asset in assets_data:
        asset_y = asset["y"]
        min_dist = float("inf")
        nearest = None
        for txt in text_data:
            dist = abs(txt["y"] - asset_y)
            if dist < min_dist:
                min_dist = dist
                nearest = txt["text"][:50] + "..."
        asset["nearest_text_preview"] = nearest

    manifest = {
        "slug": slug,
        "total_height_px": max([x["y"] for x in text_data + assets_data] or [0]),
        "assets": assets_data,
        "text_blocks": text_data,
    }

    with open(out_dir / "manifest.json", "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)

    print(f"SAVED [MANIFEST]: manifest.json")


async def process_url(context, url, base_dir):
    print(f"\nPROCESSING: {url}")
    slug = clean_name(get_slug(url))
    post_dir = base_dir / slug
    post_dir.mkdir(parents=True, exist_ok=True)

    network_assets = []
    scroll_state = {"y": 0}

    page = await context.new_page()
    await enable_stealth(page)

    try:
        setup_network_interception(page, scroll_state, network_assets)

        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(4000)

        try:
            await page.evaluate("""
                () => {
                    document.querySelectorAll('video').forEach(v => {
                        try { v.muted = true; v.play().catch(() => {}); } catch(e) {}
                    });
                }
            """)
        except Exception:
            pass

        await scroll_full_page(page, scroll_state)

        print("EXTRACTING DOM ASSETS...")
        dom_assets = await extract_dom_assets(page)
        print(f"  DOM found {len(dom_assets)} URLs")

        print("EXTRACTING SOURCE ASSETS...")
        source_assets = await extract_urls_from_page_source(page)
        print(f"  Source found {len(source_assets)} URLs")

        print(f"  Network intercepted {len(network_assets)} assets")

        all_assets = merge_assets(network_assets, dom_assets, source_assets)
        print(f"  Merged total: {len(all_assets)} unique assets")

        final_assets = await download_assets(context, url, post_dir, all_assets)
        print(f"DOWNLOADED: {len(final_assets)} assets")

        text_data = await extract_clean_text(page)
        print(f"EXTRACTED: {len(text_data)} text blocks")

        text_dir = post_dir / "text"
        text_dir.mkdir(parents=True, exist_ok=True)
        for t in text_data:
            prefix = "NOTE" if t.get("type") == "annotation" else "TEXT"
            fname = f"{t['y']:06d}__{prefix}__{clean_name(t['text'][:20])}.txt"
            with open(text_dir / fname, "w", encoding="utf-8") as f:
                f.write(t["text"])

        generate_manifest(post_dir, slug, text_data, final_assets)

    except Exception as e:
        print(f"ERROR: {e}")
        import traceback
        traceback.print_exc()
    finally:
        await page.close()


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="downloads")
    parser.add_argument("--relogin", action="store_true")
    args = parser.parse_args()

    base_dir = Path(args.out)
    base_dir.mkdir(exist_ok=True)
    state_file = Path("auth_state.json")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)

        if args.relogin or not state_file.exists():
            print("LOGIN SEQUENCE...")
            context = await browser.new_context(user_agent=USER_AGENT)
            page = await context.new_page()
            await enable_stealth(page)
            await page.goto("https://www.nytimes.com/login")
            input("Press ENTER after login...")
            await context.storage_state(path=state_file)
            await context.close()

        context = await browser.new_context(
            storage_state=state_file,
            user_agent=USER_AGENT,
        )

        print("PASTE URLS:")
        urls = []
        while True:
            line = input().strip()
            if not line:
                break
            urls.append(line)

        for url in urls:
            await process_url(context, url, base_dir)

        await context.close()
        await browser.close()


if __name__ == "__main__":
    asyncio.run(main())