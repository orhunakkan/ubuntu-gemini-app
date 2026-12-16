"""Playwright + Chrome DevTools Protocol (CDP) browser & WebToApp controller (Mode A)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any
from urllib.request import urlopen

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin

logger = logging.getLogger(__name__)

_HIGH_IMPACT_CLICK_RE = re.compile(
    r"\b(send|submit|purchase|buy\s+now|checkout|place\s+order|delete|remove|pay|confirm\s+order)\b",
    re.IGNORECASE,
)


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


class CDPBrowserController:
    """Manages an isolated persistent Chrome profile launched on demand with CDP enabled.

    Mode A (default): launches `/usr/bin/google-chrome` with a dedicated
    `--user-data-dir=~/.config/ubuntu-gemini-app/chrome-profile` and
    `--remote-debugging-port=9222`, keeping the user's daily Chrome/WebToApp
    windows completely untouched. If `CDP_URL` is configured in `.env`, attaches
    to that external CDP endpoint instead.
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
                "Start Chrome with --remote-debugging-port or unset CDP_URL to use Mode A."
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

    async def browser_open_url(self, url: str, new_tab: bool = True) -> dict[str, Any]:
        target_url = url.strip()
        if not target_url.startswith(("http://", "https://", "about:")):
            target_url = "https://" + target_url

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
            "tab_id": tab_idx,
            "url": page.url,
            "title": await page.title(),
        }

    async def browser_list_tabs(self) -> dict[str, Any]:
        pages = await self._get_pages()
        tabs = []
        for idx, page in enumerate(pages):
            try:
                title = await page.title()
            except Exception:
                title = ""
            tabs.append({"tab_id": idx, "url": page.url, "title": title})
        return {"status": "ok", "count": len(tabs), "tabs": tabs}

    async def browser_read_page(
        self, tab_id: int | None = None, max_chars: int = 6000
    ) -> dict[str, Any]:
        idx, page = await self._resolve_page(tab_id)
        title = await page.title()
        text = await page.evaluate("() => (document.body && document.body.innerText) || ''")
        cleaned = re.sub(r"\n{3,}", "\n\n", str(text)).strip()
        return {
            "status": "ok",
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
        # Try CSS selector first if it looks like one, otherwise semantic text/role lookup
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
            "tab_id": idx,
            "target": target,
            "url": page.url,
            "title": await page.title(),
        }

    async def browser_fill(
        self, field: str, value: str, tab_id: int | None = None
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
        return {"status": "filled", "tab_id": idx, "field": target, "chars": len(value)}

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
            return {"status": "ok", "tab_id": idx, "action": act, "result": result}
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
            "tab_id": idx,
            "action": act,
            "url": page.url,
            "title": await page.title(),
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


class BrowserControlPlugin(ToolPlugin):
    """Exposes DOM-level CDP/Playwright tools over the isolated agent Chrome profile."""

    name = "browser_control"

    def __init__(
        self,
        settings: Settings,
        controller: CDPBrowserController | None = None,
    ) -> None:
        self.controller = controller or CDPBrowserController(settings)

    def get_tools(self) -> list[ToolDefinition]:
        c = self.controller
        return [
            ToolDefinition(
                name="browser_open_url",
                description=(
                    "Open a URL in the agent's isolated Chrome browser (e.g. Google Flights, "
                    "Google Keep, Maps, AI Studio, or any website)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "url": {"type": "string"},
                        "new_tab": {"type": "boolean"},
                    },
                    "required": ["url"],
                },
                handler=c.browser_open_url,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="browser_list_tabs",
                description="List all open tabs (tab_id, title, URL) in the agent Chrome browser.",
                parameters={"type": "object", "properties": {}},
                handler=c.browser_list_tabs,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="browser_read_page",
                description="Read the visible text, title, and URL of an open browser tab.",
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
                    "Click a button, link, or element by visible text or CSS selector. "
                    "High-impact buttons (send, submit, purchase, delete) require confirmation."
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
                description="Fill a form input by label, placeholder, or CSS selector.",
                parameters={
                    "type": "object",
                    "properties": {
                        "field": {"type": "string"},
                        "value": {"type": "string"},
                        "tab_id": {"type": "integer"},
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
        ]
