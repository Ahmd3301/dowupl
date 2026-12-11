"""Playwright fallback: the WebView replacement, used only when raw HTTP is challenged.

Port of ``ChallengeWebView.kt`` / ``HiddenJsRunner`` (dump L667-1224) with three
differences that the porting spec argues for:

* it is a *fallback*, not a per-request path: the raw client is the default and
  the browser is escalated to only when ``CloudflareGate`` fires (spec 10.6);
* a solve is attempted once per host per run (``_solved``), because a runner has
  no human in front of it and re-solving per request would burn the job;
* the solved cookies are exported back into the ``CookieJar`` so later raw
  requests carry ``cf_clearance`` (the app does the same at L6224).

Playwright is an optional dependency: importing this module never imports it.
``BrowserSolver.start()`` raises a clear RuntimeError when it or its Chromium
build is missing.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from .net import CloudflareGate, CookieJar, host_of

# The app's own constants (L1149-1150, L1160-1196).
SOLVE_BUDGET_S = float(os.environ.get("DOWUPL_SOLVE_BUDGET_S", "300"))
POLL_INTERVAL_S = 0.5
CLEAN_PASSES_REQUIRED = 2
MIN_CLEAN_BODY = 5000

# The app's Android identity (L151-153). A real Android engine cannot be
# emulated by desktop Chromium, so the UA is set explicitly and the mismatch is
# reported rather than hidden (spec 10.1).
ANDROID_UA = (
    "Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Mobile Safari/537.36"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            "Playwright is not installed. Install it with:\n"
            "  pip install playwright\n"
            "  python -m playwright install chromium"
        ) from exc
    return sync_playwright


class BrowserSolver:
    """Headless Chromium used for challenge solving and JS-dependent pages."""

    def __init__(
        self,
        jar: Optional[CookieJar] = None,
        user_agent: str = DESKTOP_UA,
        headless: bool = True,
        solve_budget_s: float = SOLVE_BUDGET_S,
    ) -> None:
        self.jar = jar if jar is not None else CookieJar()
        self.user_agent = user_agent
        self.headless = headless
        self.solve_budget_s = solve_budget_s
        self._pw = None
        self._browser = None
        self._context = None
        self._solved: Dict[str, bool] = {}
        self.notes: List[str] = []

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        sync_playwright = _require_playwright()
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(
                headless=self.headless,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
        except Exception as exc:
            self._pw.stop()
            self._pw = None
            raise RuntimeError(
                "Chromium could not start for Playwright. Install the browser with:\n"
                "  python -m playwright install chromium\n"
                f"Underlying error: {exc}"
            ) from exc
        self._context = self._browser.new_context(
            user_agent=self.user_agent,
            locale="ar-EG",
            viewport={"width": 412, "height": 915},
            is_mobile="Android" in self.user_agent,
            has_touch="Android" in self.user_agent,
        )
        cookies = self.jar.to_playwright()
        if cookies:
            try:
                self._context.add_cookies(cookies)
            except Exception as exc:
                self.notes.append(f"could not seed cookies into the browser: {exc}")

    def close(self) -> None:
        for closer in (self._context, self._browser):
            try:
                if closer is not None:
                    closer.close()
            except Exception:
                pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._context = self._browser = self._pw = None

    def __enter__(self) -> "BrowserSolver":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- cookies ---------------------------------------------------------
    def export_cookies(self) -> int:
        """Copy browser cookies back into the jar (the app's syncCookiesFromHeader)."""
        if self._context is None:
            return 0
        try:
            cookies = self._context.cookies()
        except Exception as exc:
            self.notes.append(f"cookie export failed: {exc}")
            return 0
        before = sum(len(v) for v in self.jar.as_dict().values())
        self.jar.from_playwright(cookies)
        after = sum(len(v) for v in self.jar.as_dict().values())
        return max(0, after - before)

    # -- challenge solve -------------------------------------------------
    @staticmethod
    def _body_is_clean(html: Optional[str], title: Optional[str]) -> bool:
        """L1160-1196: no challenge text, clean title, and a body over 5000 bytes."""
        if not html:
            return False
        if any(p in html for p in CloudflareGate.PHRASES):
            return False
        if CloudflareGate.title_looks_challenged(title):
            return False
        return len(html) > MIN_CLEAN_BODY

    def solve(self, url: str, force: bool = False) -> bool:
        """Navigate to ``url`` and wait for a clean document. One attempt per host."""
        host = host_of(url) or url
        if not force and self._solved.get(host):
            return True
        if self._context is None:
            raise RuntimeError("BrowserSolver.start() was not called")
        page = self._context.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=int(self.solve_budget_s * 1000))
            deadline = time.time() + self.solve_budget_s
            clean_passes = 0
            while time.time() < deadline:
                page.wait_for_timeout(int(POLL_INTERVAL_S * 1000))
                try:
                    html = page.evaluate("() => document.documentElement.outerHTML || ''")
                    title = page.title()
                except Exception:
                    clean_passes = 0
                    continue
                if self._body_is_clean(html, title):
                    clean_passes += 1
                    if clean_passes >= CLEAN_PASSES_REQUIRED:
                        self.export_cookies()
                        self._solved[host] = True
                        return True
                else:
                    clean_passes = 0
            self.notes.append(f"solve timed out for {host}")
            return False
        finally:
            try:
                page.close()
            except Exception:
                pass

    # -- page helpers ----------------------------------------------------
    def load_page(self, url: str, settle_ms: int = 1500) -> Optional[str]:
        """Port of ``HiddenJsRunner.loadPage`` (L721-744)."""
        if self._context is None:
            raise RuntimeError("BrowserSolver.start() was not called")
        page = self._context.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            for _ in range(120):
                page.wait_for_timeout(500)
                try:
                    if page.evaluate("() => document.readyState") == "complete":
                        break
                except Exception:
                    continue
            page.wait_for_timeout(settle_ms)
            html = page.evaluate("() => document.documentElement.outerHTML")
            self.export_cookies()
            return html
        except Exception as exc:
            self.notes.append(f"load_page failed for {url}: {exc}")
            return None
        finally:
            try:
                page.close()
            except Exception:
                pass

    def fetch_json_in_page(
        self,
        page_url: str,
        api_path: str,
        headers: Mapping[str, str],
        timeout_s: float = 45.0,
    ) -> Optional[str]:
        """Port of ``fetchJsonViaBrowser`` (L875-959).

        Runs ``fetch(location.origin + api_path)`` inside the loaded page so the
        custom ``X-Inertia`` headers travel with page cookies and same-origin TLS.
        """
        if self._context is None:
            raise RuntimeError("BrowserSolver.start() was not called")
        page = self._context.new_page()
        try:
            page.goto(page_url, wait_until="domcontentloaded", timeout=int((timeout_s - 15) * 1000))
            page.wait_for_timeout(1000)
            payload = page.evaluate(
                """async ({path, headers}) => {
                    try {
                        const r = await fetch(location.origin + path, {method: 'GET', headers, credentials: 'same-origin'});
                        const body = await r.text();
                        return {status: r.status, body};
                    } catch (e) {
                        return {status: 0, body: String(e && e.message || e)};
                    }
                }""",
                {"path": api_path, "headers": dict(headers)},
            )
            status = int(payload.get("status") or 0)
            body = payload.get("body") or ""
            if 200 <= status <= 299 and body.strip():
                return body
            return None
        except Exception as exc:
            self.notes.append(f"fetch_json_in_page failed for {page_url}: {exc}")
            return None
        finally:
            try:
                page.close()
            except Exception:
                pass


    def execute_decoder(self, script: str, page_url: str) -> Optional[str]:
        """Port of ``HiddenJsRunner.executeDecoder`` (L979-1021).

        The page's obfuscated decoder writes its result to ``document``. It runs
        inside ``with(__scope)`` so the fakes win name resolution (``var document``
        cannot shadow the real global, L981-986), and everything it writes is
        captured and returned.

        Playwright is used rather than a Node subprocess because this platform
        already needs the browser for the gate, and the fakes below are the same
        ones the Kotlin builds (L994-1014): ``document.write``, a ``video``
        element whose ``src`` setter records itself, ``Hls.isSupported()`` false,
        an immediately-fired ``setTimeout``.
        """
        if self._context is None:
            raise RuntimeError("BrowserSolver.start() was not called")
        page = self._context.new_page()
        try:
            page.goto("about:blank", wait_until="domcontentloaded", timeout=15000)
            result = page.evaluate(
                """({script, pageUrl}) => {
                    const ua = navigator.userAgent;
                    let host = '';
                    try { host = new URL(pageUrl).hostname; } catch (e) {}
                    let cap = '';
                    const noop = () => {};
                    const scope = {
                        document: {
                            write: (...a) => { cap += a.join(''); },
                            writeln: (...a) => { cap += a.join('') + '\\n'; },
                            getElementById: (id) => (id === 'video' ? {canPlayType: () => ''} : null),
                            createElement: (t) => {
                                if (t === 'video') {
                                    let _src = '';
                                    return {
                                        canPlayType: () => '',
                                        set src(v) { _src = v; cap += '<video src="' + v + '">'; },
                                        get src() { return _src; },
                                    };
                                }
                                return {setAttribute: noop, appendChild: noop, addEventListener: noop};
                            },
                            createTextNode: () => ({}),
                            querySelectorAll: () => [],
                            querySelector: () => null,
                            body: {appendChild: noop},
                            head: {appendChild: noop},
                        },
                        window: {
                            location: {href: pageUrl, hostname: host, search: ''},
                            addEventListener: noop,
                            setTimeout: (f) => { try { f(); } catch (e) {} return 0; },
                            setInterval: () => 0,
                            Hls: {isSupported: () => false, Events: {}},
                            navigator: {userAgent: ua},
                            console: {log: noop, error: noop, warn: noop},
                        },
                        location: {href: pageUrl, hostname: host, search: ''},
                        navigator: {userAgent: ua},
                        setTimeout: (f) => { try { f(); } catch (e) {} return 0; },
                        setInterval: () => 0,
                        console: {log: noop, error: noop, warn: noop},
                    };
                    const clean = script.replace(/^[\\s;]*['"]use strict['"]\\s*;?/, '');
                    try {
                        const fn = new Function('__scope', 'with(__scope){\\n' + clean + '\\n}');
                        fn(scope);
                    } catch (e) {
                        return {error: String((e && e.message) || e).slice(0, 200), captured: cap};
                    }
                    return {captured: cap};
                }""",
                {"script": script, "pageUrl": page_url},
            )
            if result.get("error"):
                self.notes.append(f"decoder error for {page_url}: {result['error']}")
            captured = result.get("captured") or ""
            return captured or None
        except Exception as exc:
            self.notes.append(f"execute_decoder failed for {page_url}: {exc}")
            return None
        finally:
            try:
                page.close()
            except Exception:
                pass


def make_challenge_hook(solver: BrowserSolver, latch=None):
    """Build ``on_challenge(url) -> bool`` for ``net.Fetcher``."""

    def on_challenge(url: str) -> bool:
        ok = solver.solve(url)
        if ok and latch is not None:
            latch.mark(url)
        return ok

    return on_challenge


def make_browser_hooks(solver: BrowserSolver) -> Tuple[Any, Any]:
    """Return ``(load_page, watch_page)`` for ``net.Fetcher``.

    ``watch_page`` clicks the site's watch button, exactly like the app
    (L806-832), instead of re-POSTing the form: the button's own ``View=1`` value
    is what the server checks.
    """
    watch_js = """() => {
        const sels = ['.watchNow button', '.watchNow input[type="submit"]', 'form[method="post"] button'];
        for (const s of sels) {
            const b = document.querySelector(s);
            if (b) { try { b.click(); } catch (e) {} return 'clicked:' + s; }
        }
        const forms = document.forms;
        for (let i = 0; i < forms.length; i++) {
            const f = forms[i];
            try {
                const hasView = !!f.querySelector('[name="View"]');
                const inWatch = !!f.closest('.watchNow');
                const isPost = !f.method || f.method.toLowerCase() === 'post';
                if (isPost && (hasView || inWatch)) {
                    const sub = f.querySelector('[type=submit],button');
                    if (sub && f.requestSubmit) { f.requestSubmit(sub); }
                    else {
                        const h = document.createElement('input');
                        h.type = 'hidden'; h.name = 'View'; h.value = '1';
                        f.appendChild(h);
                        if (f.requestSubmit) { f.requestSubmit(); } else { f.submit(); }
                    }
                    return 'submitted:' + i;
                }
            } catch (e) { return 'err:' + i; }
        }
        return 'none';
    }"""

    def watch_page(url: str) -> Optional[str]:
        if solver._context is None:  # noqa: SLF001 - intentional internal use
            raise RuntimeError("BrowserSolver.start() was not called")
        page = solver._context.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(500)
            page.evaluate(watch_js)
            for _ in range(50):
                page.wait_for_timeout(500)
                probe = page.evaluate(
                    """() => {
                        const h = document.documentElement.outerHTML || '';
                        const bad = h.includes('Just a moment')
                            || h.includes('Performing security verification')
                            || h.includes('Attention Required! | Cloudflare');
                        if (bad) return 'CHALLENGE';
                        const n = (h.match(/<li[^>]*data-link=/g) || []).length;
                        return n > 0 ? 'SERVERS:' + n : 'WAIT';
                    }"""
                )
                if probe == "CHALLENGE":
                    return page.evaluate("() => document.documentElement.outerHTML")
                if isinstance(probe, str) and probe.startswith("SERVERS:"):
                    return page.evaluate("() => document.documentElement.outerHTML")
            return None
        except Exception as exc:
            solver.notes.append(f"watch_page failed for {url}: {exc}")
            return None
        finally:
            try:
                page.close()
            except Exception:
                pass

    return solver.load_page, watch_page


def site_key(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"
