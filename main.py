"""
已授权前端资源采集工具
========================
功能：在已授权的前提下，采集前端页面的静态资源、网络请求、源码映射、WebGL 资源等信息。
要求：使用者必须拥有目标资源的合法访问权限。
"""

import asyncio
import json
import logging
import os
import re
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp
from dotenv import load_dotenv
from playwright.async_api import (
    Page,
    Request,
    Response,
    Route,
    async_playwright,
)

# ---------------------------------------------------------------------------
# 日志配置
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("asset_collector")

# ---------------------------------------------------------------------------
# 常量和配置
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
OUTPUT_ROOT = BASE_DIR / "output"

# 资源类型 → 扩展名映射
CONTENT_TYPE_MAP = {
    "application/javascript": ".js",
    "text/javascript": ".js",
    "application/x-javascript": ".js",
    "text/css": ".css",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
    "image/webp": ".webp",
    "application/wasm": ".wasm",
    "application/json": ".json",
    "application/octet-stream": ".bin",
    "font/woff": ".woff",
    "font/woff2": ".woff2",
    "application/x-font-ttf": ".ttf",
}

# 游戏引擎关键特征
ENGINE_SIGNATURES = {
    "Unity": ["unity", "unityWeb", "Build/UnityLoader", "unityInstance"],
    "Unreal Engine": ["ue4.js", "UnrealEngine", "pixelstreaming"],
    "Cocos Creator": ["cocos2d", "CocosEngine", "cc.js"],
    "Three.js": ["three.js", "THREE.", "WebGLRenderer"],
    "Babylon.js": ["babylon.js", "BABYLON."],
    "Pixi.js": ["pixi.js", "PIXI."],
    "Phaser": ["phaser.js", "phaser.min.js"],
    "Godot": ["godot.js", "godot.web", "Engine.start"],
    "PlayCanvas": ["playcanvas", "pc.Application"],
    "Egret": ["egret.js", "EgretEngine"],
    "Laya": ["laya.js", "LayaAir"],
    "Construct": ["c2runtime", "c3runtime"],
    "GameMaker": ["gml_Web", "GameMaker"],
}


# ---------------------------------------------------------------------------
# 认证管理器
# ---------------------------------------------------------------------------
class AuthManager:
    """从环境变量读取合法的认证信息，并注入到浏览器上下文中。"""

    def __init__(self) -> None:
        self.cookie_str: Optional[str] = os.getenv("COOKIE")
        self.token: Optional[str] = os.getenv("TOKEN")
        self.auth_header: Optional[str] = os.getenv("AUTH_HEADER")
        self.user_agent: str = os.getenv(
            "USER_AGENT",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        )

    def has_auth(self) -> bool:
        return bool(self.cookie_str or self.token or self.auth_header)

    def parse_cookies(self, target_domain: str) -> list[dict]:
        """将 Cookie 字符串解析为 Playwright 可用的 Cookie 列表。"""
        if not self.cookie_str:
            return []
        cookies = []
        for item in self.cookie_str.split(";"):
            item = item.strip()
            if "=" not in item:
                continue
            key, _, value = item.partition("=")
            cookies.append({
                "name": key.strip(),
                "value": value.strip(),
                "domain": target_domain,
                "path": "/",
            })
        return cookies

    def get_extra_headers(self) -> dict[str, str]:
        """构建额外的 HTTP 请求头。"""
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.auth_header:
            # 支持直接设置完整 Authorization 头
            if ":" in self.auth_header:
                parts = self.auth_header.split(":", 1)
                headers[parts[0].strip()] = parts[1].strip()
            else:
                headers["Authorization"] = self.auth_header
        return headers


# ---------------------------------------------------------------------------
# 网络监控器
# ---------------------------------------------------------------------------
class NetworkMonitor:
    """拦截并记录所有网络请求与响应。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.responses: list[dict] = []
        self.resource_urls: set[str] = set()
        self.console_logs: list[dict] = []
        self._pending_requests: set[str] = set()

    async def on_request(self, request: Request) -> None:
        url = request.url
        self._pending_requests.add(url)
        entry = {
            "url": url,
            "method": request.method,
            "resource_type": request.resource_type,
            "headers": dict(request.headers),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        try:
            post_data = request.post_data
            if post_data:
                entry["post_data"] = post_data[:2000]  # 截断过长数据
        except Exception:
            pass
        self.requests.append(entry)
        self.resource_urls.add(url)

    async def on_response(self, response: Response) -> None:
        url = response.url
        self._pending_requests.discard(url)
        entry = {
            "url": url,
            "status": response.status,
            "status_text": response.status_text,
            "headers": dict(response.headers),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        try:
            body = await response.body()
            entry["body_size"] = len(body)
        except Exception:
            entry["body_size"] = -1
        self.responses.append(entry)

    async def on_route(self, route: Route) -> None:
        """透明放行所有请求（不做修改），仅用于监听。"""
        await route.continue_()

    def on_console(self, msg) -> None:
        self.console_logs.append({
            "type": msg.type,
            "text": msg.text,
            "location": str(msg.location) if msg.location else None,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    @property
    def pending_count(self) -> int:
        return len(self._pending_requests)


# ---------------------------------------------------------------------------
# 资源提取器
# ---------------------------------------------------------------------------
class ResourceExtractor:
    """从页面 DOM 中提取各类资源 URL。"""

    def __init__(self, page: Page, base_url: str) -> None:
        self._page = page
        self._base_url = base_url

    async def extract_all(self) -> dict[str, list[str]]:
        """提取所有类型的资源 URL。"""
        result: dict[str, list[str]] = {}

        # script 标签
        result["scripts"] = await self._extract_attr("script", "src")

        # link 标签（CSS、icon、preload 等）
        result["links"] = await self._extract_attr("link", "href")

        # img 标签
        result["images"] = await self._extract_attr("img", "src")

        # video / audio 标签
        result["video"] = await self._extract_attr("video", "src")
        result["audio"] = await self._extract_attr("audio", "src")
        result["source"] = await self._extract_attr("source", "src")

        # iframe
        result["iframes"] = await self._extract_attr("iframe", "src")

        # object / embed
        result["objects"] = await self._extract_attr("object", "data")
        result["embeds"] = await self._extract_attr("embed", "src")

        # meta 标签中的特殊内容
        result["meta"] = await self._extract_meta()

        # 内联的 JSON 数据（<script type="application/json">）
        result["inline_json"] = await self._extract_inline_json()

        # 所有带完整 URL 的属性
        result["all_resolved"] = list(
            {urljoin(self._base_url, u) for u in result.get("scripts", []) + result.get("links", []) + result.get("images", []) + result.get("video", []) + result.get("audio", []) + result.get("source", []) + result.get("iframes", []) + result.get("objects", []) + result.get("embeds", []) if u}
        )

        return result

    async def _extract_attr(self, tag: str, attr: str) -> list[str]:
        try:
            elements = await self._page.query_selector_all(f"{tag}[{attr}]")
            urls = []
            for el in elements:
                val = await el.get_attribute(attr)
                if val:
                    urls.append(val.strip())
            return urls
        except Exception as exc:
            log.warning("提取 %s[%s] 失败: %s", tag, attr, exc)
            return []

    async def _extract_meta(self) -> list[str]:
        result = []
        try:
            for meta_name in ["og:image", "og:video", "twitter:image", "thumbnail"]:
                el = await self._page.query_selector(f'meta[name="{meta_name}"], meta[property="{meta_name}"]')
                if el:
                    val = await el.get_attribute("content")
                    if val:
                        result.append(f"{meta_name}: {val}")
        except Exception as exc:
            log.warning("提取 meta 失败: %s", exc)
        return result

    async def _extract_inline_json(self) -> list[dict]:
        result = []
        try:
            elements = await self._page.query_selector_all('script[type="application/json"]')
            for el in elements:
                text = await el.inner_text()
                try:
                    data = json.loads(text)
                    result.append(data)
                except json.JSONDecodeError:
                    result.append({"raw": text[:500]})
        except Exception as exc:
            log.warning("提取内联 JSON 失败: %s", exc)
        return result


# ---------------------------------------------------------------------------
# WebGL / 游戏引擎检测器
# ---------------------------------------------------------------------------
class WebGLDetector:
    """检测 WebGL 上下文、游戏引擎框架和资源包。"""

    def __init__(self, page: Page, network_monitor: NetworkMonitor) -> None:
        self._page = page
        self._network = network_monitor

    async def detect(self) -> dict:
        return {
            "webgl_info": await self._get_webgl_info(),
            "engine_hints": self._detect_engine(),
            "resource_packages": self._detect_resource_packages(),
            "module_entries": self._detect_module_entries(),
        }

    async def _get_webgl_info(self) -> dict:
        try:
            result = await self._page.evaluate("""() => {
                const canvas = document.querySelector('canvas');
                if (!canvas) return { has_canvas: false };
                const gl = canvas.getContext('webgl2') || canvas.getContext('webgl');
                if (!gl) return { has_canvas: true, has_webgl: false };
                const debugInfo = gl.getExtension('WEBGL_debug_renderer_info');
                return {
                    has_canvas: true,
                    has_webgl: true,
                    version: gl.getParameter(gl.VERSION),
                    vendor: debugInfo ? gl.getParameter(debugInfo.UNMASKED_VENDOR_WEBGL) : 'N/A',
                    renderer: debugInfo ? gl.getParameter(debugInfo.UNMASKED_RENDERER_WEBGL) : 'N/A',
                    shading_language_version: gl.getParameter(gl.SHADING_LANGUAGE_VERSION),
                    max_texture_size: gl.getParameter(gl.MAX_TEXTURE_SIZE),
                    canvas_width: canvas.width,
                    canvas_height: canvas.height,
                };
            }""")
            return result
        except Exception as exc:
            log.warning("获取 WebGL 信息失败: %s", exc)
            return {"error": str(exc)}

    def _detect_engine(self) -> list[str]:
        """根据网络请求 URL 和资源类型推断游戏引擎。"""
        hints = []
        all_urls = " ".join(self._network.resource_urls).lower()
        for engine, signatures in ENGINE_SIGNATURES.items():
            for sig in signatures:
                if sig.lower() in all_urls:
                    hints.append(engine)
                    break
        return list(set(hints)) if hints else ["unknown"]

    def _detect_resource_packages(self) -> list[str]:
        """识别游戏资源包（.data、.unityweb、.wasm、.pck 等）。"""
        patterns = [
            r"\.data\.(unityweb|gz|br)",
            r"\.wasm($|\?)",
            r"\.pck($|\?)",
            r"\.bundle($|\?)",
            r"\.assetbundle($|\?)",
            r"\.mem($|\?)",
            r"\.framework\.js($|\?)",
            r"\.code\.(unityweb|gz|br)",
        ]
        packages = []
        for url in self._network.resource_urls:
            for pat in patterns:
                if re.search(pat, url, re.IGNORECASE):
                    packages.append(url)
                    break
        return packages

    def _detect_module_entries(self) -> list[str]:
        """识别可能的模块入口点。"""
        entries = []
        for url in self._network.resource_urls:
            lower = url.lower()
            if any(kw in lower for kw in ["main", "index", "bundle", "app", "entry", "runtime", "loader", "engine", "game"]):
                if url.endswith((".js", ".mjs", ".wasm")):
                    entries.append(url)
        return entries


# ---------------------------------------------------------------------------
# SourceMap 解析器
# ---------------------------------------------------------------------------
class SourceMapParser:
    """下载并解析 sourcemap 文件。"""

    def __init__(self, session: aiohttp.ClientSession, output_dir: Path, extra_headers: dict[str, str]) -> None:
        self._session = session
        self._output_dir = output_dir
        self._extra_headers = extra_headers

    async def find_and_parse(self, js_urls: list[str]) -> list[dict]:
        results = []
        sourcemap_urls = set()

        # 第一步：从 JS 内容中提取 sourceMappingURL
        for js_url in js_urls:
            sm_url = await self._extract_sourcemap_url(js_url)
            if sm_url:
                sourcemap_urls.add(sm_url)

        # 第二步：对 .js.map 文件直接尝试
        for js_url in js_urls:
            if js_url.endswith(".js"):
                sourcemap_urls.add(js_url + ".map")

        # 第三步：下载并解析
        sem = asyncio.Semaphore(5)
        tasks = [self._download_and_parse_one(u, sem) for u in sourcemap_urls]
        raw_results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in raw_results:
            if isinstance(r, dict):
                results.append(r)
            elif isinstance(r, Exception):
                log.debug("SourceMap 处理异常: %s", r)
        return results

    async def _extract_sourcemap_url(self, js_url: str) -> Optional[str]:
        try:
            async with self._session.get(js_url, headers=self._extra_headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    return None
                text = await resp.text()
                m = re.search(r"//#\s*sourceMappingURL=(.+)$", text, re.MULTILINE)
                if m:
                    return urljoin(js_url, m.group(1).strip())
        except Exception:
            pass
        return None

    async def _download_and_parse_one(self, url: str, sem: asyncio.Semaphore) -> Optional[dict]:
        async with sem:
            try:
                async with self._session.get(url, headers=self._extra_headers, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json()
            except Exception as exc:
                log.debug("下载 SourceMap 失败 %s: %s", url, exc)
                return None

            safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", urlparse(url).path.split("/")[-1] or "sourcemap")
            map_path = self._output_dir / "sourcemaps" / safe_name
            map_path.parent.mkdir(parents=True, exist_ok=True)
            map_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

            parsed = {
                "sourcemap_url": url,
                "saved_to": str(map_path),
                "version": data.get("version"),
                "file": data.get("file"),
                "source_count": len(data.get("sources", [])),
                "sources": data.get("sources", [])[:50],  # 截断
                "source_root": data.get("sourceRoot"),
                "names_count": len(data.get("names", [])),
            }

            # 保存源码文件
            if "sourcesContent" in data and data["sourcesContent"]:
                src_dir = self._output_dir / "sourcemap_parsed" / safe_name.replace(".map", "")
                src_dir.mkdir(parents=True, exist_ok=True)
                saved_sources = []
                for i, (src_path, content) in enumerate(zip(data["sources"], data["sourcesContent"])):
                    if content:
                        safe_src_name = re.sub(r"[^a-zA-Z0-9._/-]", "_", src_path)
                        file_path = src_dir / safe_src_name
                        file_path.parent.mkdir(parents=True, exist_ok=True)
                        file_path.write_text(content, encoding="utf-8")
                        saved_sources.append(str(file_path))
                parsed["saved_sources"] = saved_sources[:50]

            return parsed


# ---------------------------------------------------------------------------
# 资源下载器
# ---------------------------------------------------------------------------
class ResourceDownloader:
    """下载前端资源文件到本地。"""

    def __init__(self, session: aiohttp.ClientSession, output_dir: Path, extra_headers: dict[str, str]) -> None:
        self._session = session
        self._output_dir = output_dir
        self._extra_headers = extra_headers

    async def download_all(self, urls: list[str], max_concurrent: int = 5) -> list[dict]:
        sem = asyncio.Semaphore(max_concurrent)
        tasks = [self._download_one(u, sem) for u in urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        final = []
        for r in results:
            if isinstance(r, dict):
                final.append(r)
            elif isinstance(r, Exception):
                log.debug("下载异常: %s", r)
        return final

    async def _download_one(self, url: str, sem: asyncio.Semaphore) -> Optional[dict]:
        async with sem:
            return await self._do_download(url)

    async def _do_download(self, url: str) -> Optional[dict]:
        timeout = int(os.getenv("DOWNLOAD_TIMEOUT", "30"))
        try:
            async with self._session.get(url, headers=self._extra_headers, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                if resp.status != 200:
                    return None
                content = await resp.read()
        except Exception as exc:
            log.debug("下载失败 %s: %s", url, exc)
            return None

        content_type = resp.headers.get("Content-Type", "").split(";")[0].strip()
        ext = CONTENT_TYPE_MAP.get(content_type, self._guess_ext_from_url(url))
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", urlparse(url).path.split("/")[-1] or "resource")
        if not safe_name.endswith(ext):
            safe_name += ext

        asset_dir = self._output_dir / "assets"
        asset_dir.mkdir(parents=True, exist_ok=True)
        file_path = asset_dir / safe_name
        # 避免重名
        counter = 1
        stem, suffix = safe_name.rsplit(".", 1) if "." in safe_name else (safe_name, "")
        while file_path.exists():
            file_path = asset_dir / f"{stem}_{counter}.{suffix}"
            counter += 1

        file_path.write_bytes(content)

        return {
            "url": url,
            "saved_to": str(file_path),
            "size": len(content),
            "content_type": content_type,
        }

    @staticmethod
    def _guess_ext_from_url(url: str) -> str:
        path = urlparse(url).path
        _, ext = os.path.splitext(path)
        if ext and len(ext) <= 8:
            return ext
        return ".bin"


# ---------------------------------------------------------------------------
# 报告生成器
# ---------------------------------------------------------------------------
class ReportGenerator:
    """生成结构化 JSON 报告。"""

    @staticmethod
    def generate(
        output_dir: Path,
        target_url: str,
        auth_method: str,
        page_html: str,
        dom_resources: dict,
        network_monitor: NetworkMonitor,
        webgl_info: dict,
        downloaded: list[dict],
        sourcemap_results: list[dict],
        inline_resources: dict,
        elapsed_seconds: float,
    ) -> dict:
        return {
            "meta": {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "tool_version": "1.0.0",
                "target_url": target_url,
                "auth_method": auth_method,
                "elapsed_seconds": round(elapsed_seconds, 2),
                "output_directory": str(output_dir),
            },
            "page": {
                "html_saved": bool(page_html),
                "html_size": len(page_html),
            },
            "dom_resources": {
                k: len(v) for k, v in dom_resources.items() if k != "all_resolved"
            },
            "dom_resources_detail": {
                k: v for k, v in dom_resources.items() if k != "all_resolved"
            },
            "network": {
                "total_requests": len(network_monitor.requests),
                "total_responses": len(network_monitor.responses),
                "unique_urls": len(network_monitor.resource_urls),
                "by_type": ReportGenerator._count_by_type(network_monitor.requests),
                "status_summary": ReportGenerator._status_summary(network_monitor.responses),
            },
            "webgl": webgl_info,
            "downloaded_resources": {
                "count": len(downloaded),
                "total_size": sum(d.get("size", 0) for d in downloaded),
                "files": downloaded,
            },
            "sourcemaps": {
                "count": len(sourcemap_results),
                "results": sourcemap_results,
            },
            "inline_resources": {
                "inline_script_count": inline_resources.get("inline_script_count", 0),
                "inline_style_count": inline_resources.get("inline_style_count", 0),
                "total_inline_size": inline_resources.get("total_inline_size", 0),
                "scripts_detail": inline_resources.get("inline_scripts", []),
                "styles_detail": inline_resources.get("inline_styles", []),
            },
            "console_logs": {
                "count": len(network_monitor.console_logs),
                "entries": network_monitor.console_logs,
            },
        }

    @staticmethod
    def _count_by_type(requests: list[dict]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for r in requests:
            t = r.get("resource_type", "unknown")
            counts[t] = counts.get(t, 0) + 1
        return counts

    @staticmethod
    def _status_summary(responses: list[dict]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for r in responses:
            s = str(r.get("status", "unknown"))
            counts[s] = counts.get(s, 0) + 1
        return counts


# ---------------------------------------------------------------------------
# 主采集器
# ---------------------------------------------------------------------------
class AssetCollector:
    """核心采集流程编排器。"""

    def __init__(self) -> None:
        self.target_url = os.getenv("TARGET_URL", "")
        self.page_timeout = int(os.getenv("PAGE_TIMEOUT", "30000"))
        self.network_idle_timeout = int(os.getenv("NETWORK_IDLE_TIMEOUT", "30000"))
        self.max_concurrent = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "5"))
        self.auth = AuthManager()
        self.output_dir = OUTPUT_ROOT / datetime.now().strftime("%Y%m%d_%H%M%S")
        self.output_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    async def run(self) -> None:
        start_time = datetime.now()
        log.info("=" * 60)
        log.info("开始采集: %s", self.target_url)
        log.info("输出目录: %s", self.output_dir)
        log.info("=" * 60)

        if not self.target_url:
            log.error("未设置 TARGET_URL，请检查 .env 文件")
            sys.exit(1)

        monitor = NetworkMonitor()
        extra_headers = self.auth.get_extra_headers()

        async with async_playwright() as pw:
            # 1. 启动浏览器
            browser = await pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-setuid-sandbox"],
            )

            context = await browser.new_context(
                user_agent=self.auth.user_agent,
                extra_http_headers=extra_headers if extra_headers else None,
            )

            # 注入 Cookie
            domain = urlparse(self.target_url).hostname or ""
            cookies = self.auth.parse_cookies(domain)
            if cookies:
                await context.add_cookies(cookies)
                log.info("已注入 %d 个 Cookie", len(cookies))

            page: Page = await context.new_page()

            # 2. 监听网络请求
            page.on("request", monitor.on_request)
            page.on("response", monitor.on_response)
            page.on("console", monitor.on_console)
            await page.route("**/*", monitor.on_route)

            # 3. 打开页面
            log.info("正在打开页面...")
            try:
                await page.goto(self.target_url, wait_until="domcontentloaded", timeout=self.page_timeout)
            except Exception as exc:
                log.warning("页面首次加载未完全完成: %s，继续等待...", exc)

            # 4. 等待 JS 渲染和网络空闲
            log.info("等待 JS 渲染和网络空闲...")
            await self._wait_for_render(page, monitor)

            # 额外等待确保 WebGL 初始化
            await asyncio.sleep(3)

            # 5. 尝试与页面交互，触发游戏实际加载
            await self._interact_with_page(page, monitor)

            # 6. 获取页面 HTML（交互后重新获取）
            page_html = ""
            try:
                page_html = await page.content()
            except Exception as exc:
                log.warning("获取页面 HTML 失败: %s", exc)

            html_path = self.output_dir / "page.html"
            html_path.write_text(page_html, encoding="utf-8")
            log.info("页面 HTML 已保存: %s", html_path)

            # 6b. 提取内联资源（script、style 内容）
            inline_resources = await self._extract_inline_resources(page, monitor)
            inline_path = self.output_dir / "inline_resources.json"
            inline_path.write_text(json.dumps(inline_resources, ensure_ascii=False, indent=2), encoding="utf-8")
            log.info("内联资源已提取: %d 个 script, %d 个 style", inline_resources.get("inline_script_count", 0), inline_resources.get("inline_style_count", 0))

            # 保存网络日志
            net_path = self.output_dir / "network_log.json"
            net_path.write_text(json.dumps({
                "requests": monitor.requests,
                "responses": monitor.responses,
            }, ensure_ascii=False, indent=2), encoding="utf-8")

            console_path = self.output_dir / "console_log.json"
            console_path.write_text(json.dumps(monitor.console_logs, ensure_ascii=False, indent=2), encoding="utf-8")

            # 7. 提取 DOM 资源
            log.info("提取 DOM 资源...")
            extractor = ResourceExtractor(page, self.target_url)
            dom_resources = await extractor.extract_all()

            manifest_path = self.output_dir / "resource_manifest.json"
            manifest_path.write_text(json.dumps(dom_resources, ensure_ascii=False, indent=2), encoding="utf-8")

            # 8. WebGL 检测
            log.info("检测 WebGL / 游戏引擎...")
            wgl_detector = WebGLDetector(page, monitor)
            webgl_info = await wgl_detector.detect()

            # 9. 合并所有待下载 URL
            all_urls = set(dom_resources.get("all_resolved", []))
            all_urls |= monitor.resource_urls
            # 过滤掉不可下载的 URL
            all_urls = {u for u in all_urls if u.startswith(("http://", "https://")) and not u.startswith("data:")}
            log.info("待下载资源总数: %d", len(all_urls))

            # 10. 下载资源
            log.info("开始下载资源...")
            downloader = ResourceDownloader(
                aiohttp.ClientSession(),
                self.output_dir,
                extra_headers,
            )
            downloaded = await downloader.download_all(list(all_urls), self.max_concurrent)
            await downloader._session.close()
            log.info("已下载 %d 个资源", len(downloaded))

            # 11. 处理 SourceMap
            log.info("处理 SourceMap...")
            js_urls = [
                u for u in all_urls
                if u.endswith((".js", ".mjs")) or "javascript" in u.lower()
            ]
            sm_parser = SourceMapParser(
                aiohttp.ClientSession(),
                self.output_dir,
                extra_headers,
            )
            sourcemap_results = await sm_parser.find_and_parse(js_urls)
            await sm_parser._session.close()
            log.info("处理了 %d 个 SourceMap", len(sourcemap_results))

            # 12. 生成报告
            elapsed = (datetime.now() - start_time).total_seconds()
            report = ReportGenerator.generate(
                self.output_dir,
                self.target_url,
                self._describe_auth(),
                page_html,
                dom_resources,
                monitor,
                webgl_info,
                downloaded,
                sourcemap_results,
                inline_resources,
                elapsed,
            )
            report_path = self.output_dir / "report.json"
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            log.info("报告已生成: %s", report_path)

            await browser.close()

        log.info("=" * 60)
        log.info("采集完成！耗时 %.1f 秒", elapsed)
        log.info("输出目录: %s", self.output_dir)
        log.info("=" * 60)

    # ------------------------------------------------------------------
    async def _interact_with_page(self, page: Page, monitor: NetworkMonitor) -> None:
        """尝试与页面交互以触发游戏实际加载（点击开始按钮等）。"""
        log.info("尝试与页面交互以触发动态资源加载...")
        # 尝试点击常见的开始/启动按钮
        click_selectors = [
            "button:has-text('Begin')",
            "button:has-text('Start')",
            "button:has-text('Play')",
            "button:has-text('开始')",
            "button:has-text('进入')",
            ".start-button",
            "#start",
            "[data-action='start']",
        ]
        for selector in click_selectors:
            try:
                btn = await page.query_selector(selector)
                if btn:
                    log.info("找到交互按钮: %s，正在点击...", selector)
                    await btn.click()
                    await asyncio.sleep(2)
                    # 点击后等待更多网络请求
                    try:
                        await page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:
                        log.debug("点击后 networkidle 等待结束")
                    break
            except Exception as exc:
                log.debug("点击 %s 失败: %s", selector, exc)

        # 尝试点击 Canvas 元素（有些游戏需要点击 canvas 获取焦点）
        try:
            canvas = await page.query_selector("canvas")
            if canvas:
                await canvas.click()
                log.info("已点击 Canvas 元素")
                await asyncio.sleep(2)
        except Exception as exc:
            log.debug("点击 Canvas 失败: %s", exc)

        # 模拟键盘输入（有些游戏需要按键触发）
        try:
            await page.keyboard.press("Enter")
            await asyncio.sleep(1)
            await page.keyboard.press("Space")
            await asyncio.sleep(1)
        except Exception:
            pass

        log.info("页面交互完成，当前网络请求数: %d", len(monitor.resource_urls))

    async def _extract_inline_resources(self, page: Page, monitor: NetworkMonitor) -> dict:
        """提取页面中内联的 script 和 style 内容。"""
        result = {
            "inline_scripts": [],
            "inline_styles": [],
            "inline_script_count": 0,
            "inline_style_count": 0,
            "total_inline_size": 0,
        }
        try:
            # 提取内联 script（非 src 引用的）
            scripts = await page.evaluate("""() => {
                const scripts = [];
                document.querySelectorAll('script:not([src])').forEach((s, i) => {
                    const content = s.textContent || '';
                    scripts.push({
                        index: i,
                        type: s.type || 'text/javascript',
                        size: content.length,
                        preview: content.substring(0, 200),
                        has_module_keywords: /\\bimport\\b|\\bexport\\b|\\brequire\\b/.test(content),
                        has_react: /\\bReact\\b|\\bcreateElement\\b|react/.test(content),
                        has_webgl: /\\bwebgl\\b|\\bWebGL\\b|\\bgetContext\\b/.test(content),
                        has_game_engine: /\\bUnity\\b|\\bUnreal\\b|\\bPhaser\\b|\\bPixi\\b|\\bThree\\b|\\bBabylon\\b/.test(content),
                    });
                });
                return scripts;
            }""")
            result["inline_scripts"] = scripts
            result["inline_script_count"] = len(scripts)

            # 提取内联 style
            styles = await page.evaluate("""() => {
                const styles = [];
                document.querySelectorAll('style').forEach((s, i) => {
                    const content = s.textContent || '';
                    styles.push({
                        index: i,
                        size: content.length,
                        preview: content.substring(0, 200),
                        has_tailwind: /tailwind|@layer|@tailwind/.test(content),
                        has_keyframes: /@keyframes/.test(content),
                    });
                });
                return styles;
            }""")
            result["inline_styles"] = styles
            result["inline_style_count"] = len(styles)

            result["total_inline_size"] = sum(s.get("size", 0) for s in scripts) + sum(s.get("size", 0) for s in styles)

            # 保存完整的内联 JS 到文件
            js_dir = self.output_dir / "inline_js"
            js_dir.mkdir(parents=True, exist_ok=True)
            for i, s in enumerate(scripts):
                content = await page.evaluate(f"""() => {{
                    const scripts = document.querySelectorAll('script:not([src])');
                    return scripts[{i}] ? scripts[{i}].textContent || '' : '';
                }}""")
                if content:
                    file_path = js_dir / f"inline_script_{i}.js"
                    file_path.write_text(content, encoding="utf-8")
                    s["saved_to"] = str(file_path)

            css_dir = self.output_dir / "inline_css"
            css_dir.mkdir(parents=True, exist_ok=True)
            for i, s in enumerate(styles):
                content = await page.evaluate(f"""() => {{
                    const styles = document.querySelectorAll('style');
                    return styles[{i}] ? styles[{i}].textContent || '' : '';
                }}""")
                if content:
                    file_path = css_dir / f"inline_style_{i}.css"
                    file_path.write_text(content, encoding="utf-8")
                    s["saved_to"] = str(file_path)

        except Exception as exc:
            log.warning("提取内联资源失败: %s", exc)

        return result

    # ------------------------------------------------------------------
    async def _wait_for_render(self, page: Page, monitor: NetworkMonitor) -> None:
        """等待页面渲染完成。"""
        try:
            await page.wait_for_load_state("networkidle", timeout=self.network_idle_timeout)
        except Exception:
            log.warning("等待 networkidle 超时，当前仍有 %d 个待处理请求", monitor.pending_count)
            await asyncio.sleep(3)

        # 尝试等待 Canvas 元素出现
        try:
            await page.wait_for_selector("canvas", timeout=10000)
            log.info("检测到 Canvas 元素（WebGL 渲染目标）")
        except Exception:
            log.info("未检测到 Canvas 元素（可能不是 WebGL 页面）")

    # ------------------------------------------------------------------
    def _describe_auth(self) -> str:
        methods = []
        if self.auth.cookie_str:
            methods.append("Cookie")
        if self.auth.token:
            methods.append("BearerToken")
        if self.auth.auth_header:
            methods.append("AuthHeader")
        return ", ".join(methods) if methods else "none"


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
async def main() -> None:
    load_dotenv()
    collector = AssetCollector()
    await collector.run()


if __name__ == "__main__":
    asyncio.run(main())