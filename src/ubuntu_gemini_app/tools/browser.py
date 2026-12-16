"""Browser & WebToApp controller (Chrome Extension Bridge default + optional CDP fallback)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Protocol
from urllib.parse import urlsplit
from urllib.request import urlopen

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.chrome_bridge import (
    ChromeBridgeError,
    ChromeBridgeNotConnectedError,
)
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin

logger = logging.getLogger(__name__)

_HIGH_IMPACT_CLICK_RE = re.compile(
    r"\b(send|submit|purchase|buy\s+now|checkout|place\s+order|delete|remove|pay|confirm\s+order)\b",
    re.IGNORECASE,
)

_DISALLOWED_URL_SCHEMES = ("javascript:", "data:", "vbscript:", "file:")


def _is_high_impact_click(args: dict[str, Any]) -> RiskTier:
    target = str(args.get("selector_or_text", ""))
    if _HIGH_IMPACT_CLICK_RE.search(target):
        return RiskTier.CONFIRM_REQUIRED
    return RiskTier.SAFE_MUTATE


def _is_high_impact_browser_action(args: dict[str, Any]) -> RiskTier:
    action = str(args.get("action", "")).strip().lower()
    if action in ("evaluate", "submit"):
        return RiskTier.CONFIRM_REQUIRED
    return RiskTier.SAFE_MUTATE


def normalize_browser_url(url: str) -> str:
    """Normalize a user/model URL and reject dangerous non-web schemes."""
    target = str(url or "").strip()
    if not target:
        raise ValueError("URL cannot be empty.")
    lower = target.lower()
    if lower.startswith(_DISALLOWED_URL_SCHEMES):
        raise ValueError(f"Disallowed URL scheme in '{target}'. Only http/https URLs are permitted.")
    if not lower.startswith(("http://", "https://", "about:")):
        target = "https://" + target
    return target


def _normalize_host(host: str) -> str:
    h = (host or "").strip().lower()
    if h.startswith("www."):
        h = h[4:]
    return h


def _normalize_path(path: str) -> str:
    return (path or "").rstrip("/")


def find_matching_tab(tabs: list[dict[str, Any]], target_url: str) -> dict[str, Any] | None:
    """Find the best already-open tab or WebToApp window matching `target_url`.

    Prefers exact URL matches, then root/path-prefix matches on the same host,
    prioritizing `web-to-app` windows (`window_type == 'app'`).
    """
    req = urlsplit(normalize_browser_url(target_url))
    req_host = _normalize_host(req.hostname or "")
    if not req_host:
        return None
    req_path = _normalize_path(req.path)
    req_query = req.query

    best_tab: dict[str, Any] | None = None
    best_score = -1

    for tab in tabs:
        tab_url = str(tab.get("url") or "").strip()
        if not tab_url or not tab_url.lower().startswith(("http://", "https://")):
            continue
        parsed = urlsplit(tab_url)
        tab_host = _normalize_host(parsed.hostname or "")
        if tab_host != req_host:
            continue

        tab_path = _normalize_path(parsed.path)
        tab_query = parsed.query

        score = -1
        if tab_path == req_path and tab_query == req_query:
            score = 100
        elif not req_path and not req_query:
            # Opening a site/app root (e.g. music.youtube.com or keep.google.com) reuses
            # the existing open app window/tab without clobbering its state.
            score = 80
        elif not req_query and (tab_path == req_path or tab_path.startswith(req_path + "/")):
            score = 75

        if score < 0:
            continue

        if tab.get("window_type") == "app":
            score += 15
        if tab.get("window_focused"):
            score += 5
        if tab.get("active"):
            score += 3

        if score > best_score:
            best_score = score
            best_tab = tab

    return best_tab


class ChromeBridgeClient(Protocol):
    """Protocol satisfied by ChromeExtensionBridgeServer and IPCChromeBridgeProxy."""

    @property
    def is_connected(self) -> bool: ...

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]: ...


class ExtensionBrowserController:
    """Controls the user's live Google Chrome tabs and WebToApp windows via MV3 extension bridge."""

    def __init__(self, bridge: ChromeBridgeClient) -> None:
        self.bridge = bridge

    @property
    def is_connected(self) -> bool:
        return bool(self.bridge.is_connected)

    async def browser_list_tabs(self) -> dict[str, Any]:
        return await self.bridge.request("list_tabs", {})

    async def browser_focus_tab(self, tab_id: int) -> dict[str, Any]:
        return await self.bridge.request("focus_tab", {"tab_id": int(tab_id)})

    async def browser_open_url(
        self,
        url: str,
        new_tab: bool = True,
        reuse_matching: bool = True,
    ) -> dict[str, Any]:
        target_url = normalize_browser_url(url)
        if reuse_matching:
            listed = await self.bridge.request("list_tabs", {})
            tabs = listed.get("tabs") or []
            matched = find_matching_tab(tabs, target_url)
            if matched is not None and matched.get("tab_id") is not None:
                focused = await self.bridge.request(
                    "focus_tab", {"tab_id": int(matched["tab_id"])}
                )
                focused["reused"] = True
                return focused

        return await self.bridge.request(
            "open_url",
            {"url": target_url, "new_tab": bool(new_tab)},
            timeout=20.0,
        )

    async def browser_read_page(
        self, tab_id: int | None = None, max_chars: int = 6000
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"max_chars": int(max_chars)}
        if tab_id is not None:
            params["tab_id"] = int(tab_id)
        return await self.bridge.request("read_page", params)

    async def browser_click(
        self, selector_or_text: str, tab_id: int | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"selector_or_text": str(selector_or_text).strip()}
        if tab_id is not None:
            params["tab_id"] = int(tab_id)
        return await self.bridge.request("click", params)

    async def browser_fill(
        self,
        field: str,
        value: str,
        tab_id: int | None = None,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "field": str(field).strip(),
            "value": str(value),
            "press_enter": bool(press_enter),
        }
        if tab_id is not None:
            params["tab_id"] = int(tab_id)
        return await self.bridge.request("fill", params)

    async def browser_run_action(
        self,
        action: str,
        tab_id: int | None = None,
        key: str | None = None,
        script: str | None = None,
    ) -> dict[str, Any]:
        act = str(action).strip().lower()
        if act == "evaluate" and not script:
            return {"status": "error", "error": "script is required for evaluate action"}
        params: dict[str, Any] = {"action": act}
        if tab_id is not None:
            params["tab_id"] = int(tab_id)
        if key is not None:
            params["key"] = str(key)
        if script is not None:
            params["script"] = str(script)
        return await self.bridge.request("run_action", params)

    async def browser_close_tab(self, tab_id: int) -> dict[str, Any]:
        return await self.bridge.request("close_tab", {"tab_id": int(tab_id)})

    async def close(self) -> None:
        return None


class CDPBrowserController:
    """Manages an isolated persistent Chrome profile launched on demand with CDP enabled.

    Used only when `BROWSER_BACKEND=cdp` or when an explicit `CDP_URL` fallback is configured.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.profile_dir = settings.chrome_profile_dir
        self.cdp_port = settings.chrome_cdp_port
        self.external_cdp_url = settings.cdp_url
        self._chrome_proc: subprocess.Popen[bytes] | None = None
        self._playwright = None
        self._browser = None
        self._lock = asyncio.Lock()

    @property
    def cdp_endpoint(self) -> str:
        if self.external_cdp_url:
            return self.external_cdp_url
        return f"http://127.0.0.1:{self.cdp_port}"

    def _cdp_is_listening(self) -> bool:
        url = f"{self.cdp_endpoint.rstrip('/')}/json/version"
        try:
            with urlopen(url, timeout=1.0) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _launch_chrome_if_needed(self) -> None:
        if self._cdp_is_listening():
            return
        if self.external_cdp_url:
            raise RuntimeError(
                f"Configured CDP_URL '{self.external_cdp_url}' is not reachable. "
                "Start Chrome with --remote-debugging-port or unset CDP_URL."
            )

        chrome_bin = (
            shutil.which("google-chrome")
            or shutil.which("google-chrome-stable")
            or shutil.which("chromium")
        )
        if not chrome_bin:
            raise RuntimeError("No google-chrome or chromium binary found in PATH.")

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            chrome_bin,
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "about:blank",
        ]
        self._chrome_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            if self._cdp_is_listening():
                return
            time.sleep(0.25)
        raise RuntimeError(
            f"Timed out waiting for Chrome CDP endpoint at {self.cdp_endpoint}."
        )

    async def _ensure_browser(self) -> Any:
        async with self._lock:
            if self._browser is not None:
                try:
                    if self._browser.is_connected():
                        return self._browser
                except Exception:
                    self._browser = None

            await asyncio.to_thread(self._launch_chrome_if_needed)

            from playwright.async_api import async_playwright

            if self._playwright is None:
                self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.connect_over_cdp(
                self.cdp_endpoint
            )
            return self._browser

    async def _get_pages(self) -> list[Any]:
        browser = await self._ensure_browser()
        pages: list[Any] = []
        for ctx in browser.contexts:
            pages.extend(ctx.pages)
        if not pages:
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            pages.append(await ctx.new_page())
        return pages

    async def _resolve_page(self, tab_id: int | None = None) -> tuple[int, Any]:
        pages = await self._get_pages()
        idx = 0 if tab_id is None else max(0, min(int(tab_id), len(pages) - 1))
        return idx, pages[idx]

    async def browser_list_tabs(self) -> dict[str, Any]:
        pages = await self._get_pages()
        tabs = []
        for idx, page in enumerate(pages):
            try:
                title = await page.title()
            except Exception:
                title = ""
            tabs.append(
                {
                    "tab_id": idx,
                    "window_id": 0,
                    "window_type": "normal",
                    "active": idx == len(pages) - 1,
                    "url": page.url,
                    "title": title,
                }
            )
        return {"status": "ok", "backend": "cdp", "count": len(tabs), "tabs": tabs}

    async def browser_focus_tab(self, tab_id: int) -> dict[str, Any]:
        idx, page = await self._resolve_page(tab_id)
        if hasattr(page, "bring_to_front"):
            await page.bring_to_front()
        return {
            "status": "focused",
            "backend": "cdp",
            "tab_id": idx,
            "window_id": 0,
            "window_type": "normal",
            "url": page.url,
            "title": await page.title(),
        }

    async def browser_open_url(
        self,
        url: str,
        new_tab: bool = True,
        reuse_matching: bool = True,
    ) -> dict[str, Any]:
        target_url = normalize_browser_url(url)
        if reuse_matching:
            listed = await self.browser_list_tabs()
            matched = find_matching_tab(listed.get("tabs", []), target_url)
            if matched is not None:
                focused = await self.browser_focus_tab(int(matched["tab_id"]))
                focused["reused"] = True
                return focused

        browser = await self._ensure_browser()
        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
        if new_tab or not ctx.pages:
            page = await ctx.new_page()
        else:
            page = ctx.pages[-1]

        await page.goto(target_url, wait_until="domcontentloaded", timeout=20000)
        pages = await self._get_pages()
        tab_idx = pages.index(page) if page in pages else len(pages) - 1
        return {
            "status": "ok",
            "backend": "cdp",
            "reused": False,
            "tab_id": tab_idx,
            "url": page.url,
            "title": await page.title(),
        }

    async def browser_read_page(
        self, tab_id: int | None = None, max_chars: int = 6000
    ) -> dict[str, Any]:
        idx, page = await self._resolve_page(tab_id)
        title = await page.title()
        text = await page.evaluate("() => (document.body && document.body.innerText) || ''")
        cleaned = re.sub(r"\n{3,}", "\n\n", str(text)).strip()
        return {
            "status": "ok",
            "backend": "cdp",
            "tab_id": idx,
            "url": page.url,
            "title": title,
            "text": cleaned[:max_chars],
            "truncated": len(cleaned) > max_chars,
        }

    async def browser_click(
        self, selector_or_text: str, tab_id: int | None = None
    ) -> dict[str, Any]:
        idx, page = await self._resolve_page(tab_id)
        target = selector_or_text.strip()
        looks_like_css = target.startswith(("#", ".", "[", "//")) or ">" in target
        if looks_like_css:
            await page.locator(target).first.click(timeout=8000)
        else:
            locator = page.get_by_role("button", name=target)
            if await locator.count() > 0:
                await locator.first.click(timeout=8000)
            else:
                link = page.get_by_role("link", name=target)
                if await link.count() > 0:
                    await link.first.click(timeout=8000)
                else:
                    await page.get_by_text(target, exact=False).first.click(timeout=8000)
        return {
            "status": "clicked",
            "backend": "cdp",
            "tab_id": idx,
            "target": target,
            "url": page.url,
            "title": await page.title(),
        }

    async def browser_fill(
        self,
        field: str,
        value: str,
        tab_id: int | None = None,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        idx, page = await self._resolve_page(tab_id)
        target = field.strip()
        looks_like_css = target.startswith(("#", ".", "[")) or ">" in target
        if looks_like_css:
            await page.locator(target).first.fill(value, timeout=8000)
        else:
            by_label = page.get_by_label(target, exact=False)
            if await by_label.count() > 0:
                await by_label.first.fill(value, timeout=8000)
            else:
                by_placeholder = page.get_by_placeholder(target, exact=False)
                if await by_placeholder.count() > 0:
                    await by_placeholder.first.fill(value, timeout=8000)
                else:
                    await page.locator(target).first.fill(value, timeout=8000)
        if press_enter:
            await page.keyboard.press("Enter")
        return {
            "status": "filled",
            "backend": "cdp",
            "tab_id": idx,
            "field": target,
            "chars": len(value),
            "pressed_enter": press_enter,
        }

    async def browser_run_action(
        self,
        action: str,
        tab_id: int | None = None,
        key: str | None = None,
        script: str | None = None,
    ) -> dict[str, Any]:
        idx, page = await self._resolve_page(tab_id)
        act = action.strip().lower()
        if act == "back":
            await page.go_back(wait_until="domcontentloaded", timeout=15000)
        elif act == "forward":
            await page.go_forward(wait_until="domcontentloaded", timeout=15000)
        elif act == "reload":
            await page.reload(wait_until="domcontentloaded", timeout=15000)
        elif act == "scroll_down":
            await page.evaluate("() => window.scrollBy(0, Math.round(window.innerHeight * 0.8))")
        elif act == "scroll_up":
            await page.evaluate("() => window.scrollBy(0, -Math.round(window.innerHeight * 0.8))")
        elif act == "press":
            await page.keyboard.press(key or "Enter")
        elif act == "submit":
            await page.keyboard.press("Enter")
        elif act == "evaluate":
            if not script:
                return {"status": "error", "error": "script is required for evaluate action"}
            result = await page.evaluate(script)
            return {"status": "ok", "backend": "cdp", "tab_id": idx, "action": act, "result": result}
        else:
            return {
                "status": "error",
                "error": (
                    f"Unknown browser action '{action}'. Use: back, forward, reload, "
                    "scroll_down, scroll_up, press, submit, evaluate."
                ),
            }
        return {
            "status": "ok",
            "backend": "cdp",
            "tab_id": idx,
            "action": act,
            "url": page.url,
            "title": await page.title(),
        }

    async def browser_close_tab(self, tab_id: int) -> dict[str, Any]:
        idx, page = await self._resolve_page(tab_id)
        url = page.url
        try:
            title = await page.title()
        except Exception:
            title = ""
        if hasattr(page, "close"):
            await page.close()
        return {
            "status": "closed",
            "backend": "cdp",
            "tab_id": idx,
            "url": url,
            "title": title,
        }

    async def close(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None


class HybridBrowserController:
    """Routes browser calls to the live Chrome Extension Bridge by default.

    Only uses the isolated Playwright/CDP browser when `BROWSER_BACKEND=cdp`,
    or when an explicit external `CDP_URL` is configured and the extension bridge
    is not connected.
    """

    def __init__(
        self,
        settings: Settings,
        chrome_bridge: ChromeBridgeClient | None = None,
        cdp_controller: CDPBrowserController | None = None,
    ) -> None:
        self.settings = settings
        self._extension = (
            ExtensionBrowserController(chrome_bridge) if chrome_bridge is not None else None
        )
        self._cdp = cdp_controller or CDPBrowserController(settings)

    def _select_backend(self) -> ExtensionBrowserController | CDPBrowserController:
        mode = self.settings.browser_backend
        if mode == "cdp":
            return self._cdp
        if self._extension is not None and self._extension.is_connected:
            return self._extension
        if mode == "auto" and self.settings.cdp_url:
            return self._cdp
        raise ChromeBridgeNotConnectedError(
            "Chrome extension bridge is not connected. Make sure Google Chrome is running "
            "with the Ubuntu Gemini Browser Bridge extension loaded in chrome://extensions "
            "(or set BROWSER_BACKEND=cdp to use an isolated Playwright Chrome profile)."
        )

    async def _dispatch(self, method_name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            backend = self._select_backend()
            return await getattr(backend, method_name)(*args, **kwargs)
        except ChromeBridgeError as exc:
            return {"status": "error", "error": str(exc)}

    async def browser_list_tabs(self) -> dict[str, Any]:
        return await self._dispatch("browser_list_tabs")

    async def browser_focus_tab(self, tab_id: int) -> dict[str, Any]:
        return await self._dispatch("browser_focus_tab", tab_id)

    async def browser_open_url(
        self,
        url: str,
        new_tab: bool = True,
        reuse_matching: bool = True,
    ) -> dict[str, Any]:
        return await self._dispatch(
            "browser_open_url",
            url,
            new_tab=new_tab,
            reuse_matching=reuse_matching,
        )

    async def browser_read_page(
        self, tab_id: int | None = None, max_chars: int = 6000
    ) -> dict[str, Any]:
        return await self._dispatch("browser_read_page", tab_id=tab_id, max_chars=max_chars)

    async def browser_click(
        self, selector_or_text: str, tab_id: int | None = None
    ) -> dict[str, Any]:
        return await self._dispatch("browser_click", selector_or_text, tab_id=tab_id)

    async def browser_fill(
        self,
        field: str,
        value: str,
        tab_id: int | None = None,
        press_enter: bool = False,
    ) -> dict[str, Any]:
        return await self._dispatch(
            "browser_fill",
            field,
            value,
            tab_id=tab_id,
            press_enter=press_enter,
        )

    async def browser_run_action(
        self,
        action: str,
        tab_id: int | None = None,
        key: str | None = None,
        script: str | None = None,
    ) -> dict[str, Any]:
        return await self._dispatch(
            "browser_run_action",
            action,
            tab_id=tab_id,
            key=key,
            script=script,
        )

    async def browser_close_tab(self, tab_id: int) -> dict[str, Any]:
        return await self._dispatch("browser_close_tab", tab_id)

    async def close(self) -> None:
        await self._cdp.close()


class BrowserControlPlugin(ToolPlugin):
    """Exposes live Chrome extension bridge (and optional CDP) browser tools."""

    name = "browser_control"

    def __init__(
        self,
        settings: Settings,
        controller: Any | None = None,
        chrome_bridge: ChromeBridgeClient | None = None,
    ) -> None:
        if controller is not None:
            self.controller = controller
        else:
            self.controller = HybridBrowserController(settings, chrome_bridge=chrome_bridge)

    def get_tools(self) -> list[ToolDefinition]:
        c = self.controller
        return [
            ToolDefinition(
                name="browser_list_tabs",
                description=(
                    "List all open Google Chrome tabs and web-to-app windows "
                    "(tab_id, window_id, window_type such as 'app' or 'normal', title, URL, active)."
                ),
                parameters={"type": "object", "properties": {}},
                handler=c.browser_list_tabs,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="browser_focus_tab",
                description=(
                    "Focus and bring to front a specific open Chrome tab or web-to-app window by tab_id."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tab_id": {"type": "integer"},
                    },
                    "required": ["tab_id"],
                },
                handler=c.browser_focus_tab,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="browser_open_url",
                description=(
                    "Open a URL in Google Chrome. By default (reuse_matching=true), focuses an "
                    "already-open matching tab or web-to-app window instead of creating duplicates."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "new_tab": {"type": "boolean"},
                        "reuse_matching": {"type": "boolean"},
                    },
                    "required": ["url"],
                },
                handler=c.browser_open_url,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="browser_read_page",
                description=(
                    "Read visible page text AND a concise structured list of interactive elements "
                    "(buttons, links, search boxes, text inputs with labels/placeholders) from an "
                    "open Chrome tab or web-to-app window."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tab_id": {"type": "integer"},
                        "max_chars": {"type": "integer"},
                    },
                },
                handler=c.browser_read_page,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="browser_click",
                description=(
                    "Click a button, link, or interactive element (including inside SPA / Shadow DOM "
                    "web components like YouTube Music) by visible text, aria-label, or CSS selector. "
                    "High-impact clicks (send, submit, purchase, delete) require user confirmation."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "selector_or_text": {"type": "string"},
                        "tab_id": {"type": "integer"},
                    },
                    "required": ["selector_or_text"],
                },
                handler=c.browser_click,
                risk_tier=_is_high_impact_click,
                summary_builder=lambda a: f"Click '{a.get('selector_or_text')}' in browser",
            ),
            ToolDefinition(
                name="browser_fill",
                description=(
                    "Fill a search box, form input, or contenteditable editor (including Shadow DOM / "
                    "Polymer SPAs like YouTube Music and Google Keep) by label, placeholder, or CSS selector. "
                    "Set press_enter=true to submit a search immediately."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "field": {"type": "string"},
                        "value": {"type": "string"},
                        "tab_id": {"type": "integer"},
                        "press_enter": {"type": "boolean"},
                    },
                    "required": ["field", "value"],
                },
                handler=c.browser_fill,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="browser_run_action",
                description=(
                    "Run a browser navigation or page action: back, forward, reload, "
                    "scroll_down, scroll_up, press, submit (confirm-required), evaluate (confirm-required)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "back",
                                "forward",
                                "reload",
                                "scroll_down",
                                "scroll_up",
                                "press",
                                "submit",
                                "evaluate",
                            ],
                        },
                        "tab_id": {"type": "integer"},
                        "key": {"type": "string"},
                        "script": {"type": "string"},
                    },
                    "required": ["action"],
                },
                handler=c.browser_run_action,
                risk_tier=_is_high_impact_browser_action,
                summary_builder=lambda a: f"Run browser action '{a.get('action')}'",
            ),
            ToolDefinition(
                name="browser_close_tab",
                description=(
                    "Close a specific Chrome tab or shared-profile web-to-app window by tab_id "
                    "without closing the rest of Chrome. Always requires verbal confirmation first."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tab_id": {"type": "integer"},
                    },
                    "required": ["tab_id"],
                },
                handler=c.browser_close_tab,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: (
                    f"Close browser tab/window {a.get('tab_id')} — confirm any work is saved"
                ),
            ),
        ]
