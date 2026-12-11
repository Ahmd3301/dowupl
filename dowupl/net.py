"""HTTP layer for the Vplyr port: cookies, manual redirects, Cloudflare gate.

This is the Python counterpart of ``SiteHttp.kt`` + ``CloudflareGate.kt`` from
the Android app (dump lines L189-359, L362-580, L582-624). Behaviour is ported
deliberately, including the sharp edges:

* redirects are followed by hand (GET up to 10 hops, POST re-POSTs its body up
  to 5 hops), because a 301'd episode page must still receive ``View=1``;
* the cookie jar is a flat ``host -> {name: value}`` map with no path, domain or
  expiry, exactly like the SharedPreferences jar (L266-299);
* ``is_challenge`` keeps the ``min_expected_length`` floor, and ``Fetcher.get``
  keeps its default of 2000 bytes. Callers that expect a small body must pass
  ``min_expected_length=None`` or healthy responses get "solved" forever.

Two deliberate departures from the Kotlin, both documented in the porting spec:

* the browser-mode latch is keyed by host on write *and* read (the Kotlin wrote
  a full URL and read a host, so it never latched: L303-318 vs L445), and it
  actually expires;
* the TLS fingerprint comes from curl_cffi's Chrome impersonation instead of a
  WebView, which is the reason the app needed a hidden browser at all.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

from curl_cffi import requests as creq

DEFAULT_TIMEOUT = 20.0
BROWSER_MODE_TTL_S = 22 * 60.0          # L192: "approximates cf_clearance lifetime"
PAGE_CACHE_TTL_S = 90.0                 # L193
CHALLENGE_RETRY_SLEEP_S = 0.3           # L437, L547


class HttpError(RuntimeError):
    """Non-2xx response that was not a Cloudflare challenge."""

    def __init__(self, status: int, url: str, body: str = "") -> None:
        super().__init__(f"HTTP {status} for {url}")
        self.status = status
        self.url = url
        self.body = body


class ChallengeNeeded(RuntimeError):
    """A challenge was hit and the caller did not clear it (L73)."""

    def __init__(self, url: str) -> None:
        super().__init__(f"Cloudflare challenge: {url}")
        self.url = url


class ChallengeRecurred(RuntimeError):
    """Challenged again immediately after a solve: IP/reputation, not the flow (L80)."""

    def __init__(self, url: str) -> None:
        super().__init__(f"Cloudflare returned immediately after solve: {url}")
        self.url = url


@dataclass
class HttpResp:
    status: int
    body: str
    location: Optional[str]
    server: Optional[str]
    cf_mitigated: bool
    final_url: str
    headers: Mapping[str, str] = field(default_factory=dict)


class CloudflareGate:
    """Port of ``CloudflareGate`` (L584-624)."""

    PHRASES = (
        "Just a moment",
        "Performing security verification",
        "Attention Required! | Cloudflare",
        "Enable JavaScript and cookies to continue",
    )

    @classmethod
    def is_challenge(
        cls,
        body: Optional[str],
        code: int,
        server: Optional[str],
        cf_mitigated: bool,
        min_expected_length: Optional[int] = None,
    ) -> bool:
        if code in (403, 503):
            if server and "cloudflare" in server.lower():
                return True
            if cf_mitigated:
                return True
        if not body:
            return False
        if min_expected_length is not None and len(body) < min_expected_length:
            return True
        return any(p in body for p in cls.PHRASES)

    @staticmethod
    def title_looks_challenged(title: Optional[str]) -> bool:
        """L617-623. Unused by the app; kept because the browser fallback uses it."""
        if not title:
            return False
        low = title.lower()
        return ("just a moment" in low) or ("attention required" in low) or ("verify you are human" in low)


class CookieJar:
    """Flat per-host jar (L266-299).

    Values are stored as strings; there is no path/domain/expiry handling, which
    matches the app. ``import_header`` is the port of ``syncCookiesFromHeader``.
    """

    _PAIR = None

    def __init__(self, data: Optional[Dict[str, Dict[str, str]]] = None) -> None:
        self._data: Dict[str, Dict[str, str]] = {h: dict(c) for h, c in (data or {}).items()}

    def __bool__(self) -> bool:
        return any(self._data.values())

    def as_dict(self) -> Dict[str, Dict[str, str]]:
        return {h: dict(c) for h, c in self._data.items()}

    def header_for(self, url: str) -> Optional[str]:
        host = host_of(url)
        if not host:
            return None
        jar = self._data.get(host) or {}
        if not jar:
            return None
        return "; ".join(f"{k}={v}" for k, v in jar.items())

    def store_set_cookie(self, url: str, set_cookies: Iterable[str]) -> None:
        host = host_of(url)
        if not host:
            return
        jar = self._data.setdefault(host, {})
        for raw in set_cookies:
            first = raw.split(";", 1)[0]
            if "=" not in first:
                continue
            name, _, value = first.partition("=")
            name = name.strip()
            if not name:
                continue
            jar[name] = value.strip()

    def import_header(self, url: str, cookie_header: str) -> None:
        """L266-275: parse ``a=b; c=d`` from the solved WebView into the jar."""
        host = host_of(url)
        if not host:
            return
        jar = self._data.setdefault(host, {})
        for pair in cookie_header.split(";"):
            pair = pair.strip()
            if "=" not in pair:
                continue
            name, _, value = pair.partition("=")
            name = name.strip()
            if name:
                jar[name] = value.strip()

    def clearance(self, url: str) -> Optional[str]:
        """The cf_clearance value for this host, if we have one (see spec 9.3)."""
        host = host_of(url)
        if not host:
            return None
        value = (self._data.get(host) or {}).get("cf_clearance")
        return value or None

    def drop_host(self, host: str) -> None:
        self._data.pop(host.lower(), None)

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"saved_at": time.time(), "hosts": self._data}, fh, ensure_ascii=False, indent=2)

    @classmethod
    def load(cls, path: str) -> "CookieJar":
        try:
            with open(path, encoding="utf-8") as fh:
                return cls((json.load(fh) or {}).get("hosts") or {})
        except FileNotFoundError:
            return cls()

    # Playwright interop (cf.py exports into the jar after a solve).
    def to_playwright(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for host, jar in self._data.items():
            for name, value in jar.items():
                out.append({"name": name, "value": value, "domain": host, "path": "/"})
        return out

    def from_playwright(self, cookies: Iterable[Mapping[str, Any]]) -> None:
        for c in cookies:
            domain = str(c.get("domain") or "").lstrip(".").lower()
            name = str(c.get("name") or "")
            if not domain or not name:
                continue
            self._data.setdefault(domain, {})[name] = str(c.get("value") or "")


class LatchStore:
    """Browser-mode latch: ``host -> latched_at``, expiring (spec 9.3/9.4).

    The Kotlin wrote a URL and read a host, never applied its TTL and never read
    ``solvedAt``; this stores the host and enforces both.
    """

    def __init__(self, ttl_s: float = BROWSER_MODE_TTL_S, data: Optional[Dict[str, float]] = None) -> None:
        self.ttl_s = ttl_s
        self._data: Dict[str, float] = dict(data or {})

    def mark(self, url_or_host: str, now: Optional[float] = None) -> str:
        host = normalize_host(url_or_host)
        if host:
            self._data[host] = float(now if now is not None else time.time())
        return host

    def active(self, url: str, now: Optional[float] = None) -> bool:
        host = normalize_host(url)
        at = self._data.get(host) if host else None
        if at is None:
            return False
        if (now if now is not None else time.time()) - at > self.ttl_s:
            self._data.pop(host, None)
            return False
        return True

    def clear(self, url_or_host: str) -> None:
        host = normalize_host(url_or_host)
        if host:
            self._data.pop(host, None)

    def as_dict(self) -> Dict[str, float]:
        return dict(self._data)


class PageCache:
    """90-second URL -> html cache (L300-337)."""

    def __init__(self, ttl_s: float = PAGE_CACHE_TTL_S) -> None:
        self.ttl_s = ttl_s
        self._data: Dict[str, Tuple[float, str]] = {}

    def get(self, url: str) -> Optional[str]:
        item = self._data.get(url)
        if not item:
            return None
        at, html = item
        if time.time() - at > self.ttl_s:
            self._data.pop(url, None)
            return None
        return html

    def put(self, url: str, html: str) -> None:
        self._data[url] = (time.time(), html)

    def drop(self, url: str) -> None:
        self._data.pop(url, None)


def host_of(url: str) -> Optional[str]:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    return host.lower() if host else None


def normalize_host(url_or_host: str) -> str:
    """Accept either a URL or a bare host, always return a lowercase host."""
    if not url_or_host:
        return ""
    if "://" in url_or_host:
        return host_of(url_or_host) or ""
    return url_or_host.strip().strip("/").lower()


def absolute_url(base: str, location: Optional[str]) -> Optional[str]:
    """Port of ``absoluteUrl`` (L345-357)."""
    if not location:
        return None
    location = location.strip()
    if not location:
        return None
    if location.startswith("http"):
        return location
    try:
        return urljoin(base, location)
    except ValueError:
        return None


def _decode_body(content: bytes, content_type: Optional[str]) -> str:
    charset = "utf-8"
    if content_type and "charset=" in content_type.lower():
        charset = content_type.lower().split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
    try:
        return content.decode(charset, errors="replace")
    except LookupError:
        return content.decode("utf-8", errors="replace")


class Session:
    """Transport: one curl_cffi session, manual redirects, per-host cookies."""

    def __init__(
        self,
        jar: Optional[CookieJar] = None,
        impersonate: str = "chrome",
        timeout: float = DEFAULT_TIMEOUT,
        proxy: Optional[str] = None,
    ) -> None:
        self.jar = jar if jar is not None else CookieJar()
        self.timeout = timeout
        self._s = creq.Session(impersonate=impersonate)
        # We manage cookies ourselves, per host, exactly like the app's jar.
        try:
            self._s.cookies.clear()
        except Exception:
            pass
        if proxy:
            self._s.proxies = {"http": proxy, "https": proxy}

    def close(self) -> None:
        try:
            self._s.close()
        except Exception:
            pass

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def request(
        self,
        method: str,
        url: str,
        headers: Optional[Mapping[str, str]] = None,
        data: Optional[Mapping[str, str]] = None,
    ) -> HttpResp:
        hdrs: Dict[str, str] = dict(headers or {})
        cookie = self.jar.header_for(url)
        if cookie:
            hdrs["Cookie"] = cookie
        try:
            resp = self._s.request(
                method.upper(),
                url,
                headers=hdrs,
                data=data,
                timeout=self.timeout,
                allow_redirects=False,
            )
        except Exception as exc:  # curl_cffi raises RequestsError subclasses
            raise HttpError(0, url, str(exc)) from exc

        set_cookies = []
        try:
            set_cookies = resp.headers.get_list("set-cookie") or []
        except Exception:
            single = resp.headers.get("set-cookie")
            set_cookies = [single] if single else []
        if set_cookies:
            self.jar.store_set_cookie(url, set_cookies)

        location = absolute_url(url, resp.headers.get("location"))
        cf_mitigated = bool(resp.headers.get("cf-mitigated") or resp.headers.get("cf-chl-outcome"))
        body = _decode_body(resp.content or b"", resp.headers.get("content-type"))
        return HttpResp(
            status=int(resp.status_code),
            body=body,
            location=location,
            server=resp.headers.get("server"),
            cf_mitigated=cf_mitigated,
            final_url=url,
            headers={k.lower(): v for k, v in resp.headers.items()},
        )

    def get(self, url: str, headers: Optional[Mapping[str, str]] = None) -> HttpResp:
        return self.request("GET", url, headers=headers)

    def post_form(
        self,
        url: str,
        fields: Mapping[str, str],
        headers: Optional[Mapping[str, str]] = None,
        max_hops: int = 5,
    ) -> HttpResp:
        """L229-264: re-POST the same fields to every redirect target."""
        current = url
        hops = 0
        while True:
            resp = self.request("POST", current, headers=headers, data=fields)
            if resp.location and hops < max_hops:
                hops += 1
                current = resp.location
                continue
            return HttpResp(
                status=resp.status,
                body=resp.body,
                location=resp.location,
                server=resp.server,
                cf_mitigated=resp.cf_mitigated,
                final_url=current,
                headers=resp.headers,
            )


class Fetcher:
    """Port of ``Fetcher`` (L362-580).

    ``on_challenge(url) -> bool`` is the manual/browser solve hook, ``load_page``
    is the browser GET hook (``JsExecutor.loadPage``), ``watch_page`` the browser
    POST hook (``loadWatchPage``).
    """

    def __init__(
        self,
        session: Session,
        on_challenge=None,
        load_page=None,
        watch_page=None,
        latch: Optional[LatchStore] = None,
        cache: Optional[PageCache] = None,
    ) -> None:
        self.session = session
        self.on_challenge = on_challenge
        self.load_page = load_page
        self.watch_page = watch_page
        self.latch = latch if latch is not None else LatchStore()
        self.cache = cache if cache is not None else PageCache()
        self.last_needed_solve = False
        self.last_fetch: Optional[Dict[str, Any]] = None

    # -- internals -------------------------------------------------------
    def _via_browser(self, url: str, min_expected_length: Optional[int] = 2000) -> str:
        """L386-402."""
        if self.load_page is None:
            raise RuntimeError("Browser unavailable")
        html = self.load_page(url)
        if html is None:
            raise RuntimeError("Browser unavailable")
        if not CloudflareGate.is_challenge(html, 200, None, False, min_expected_length=min_expected_length):
            self.last_fetch = {"code": 200, "final_url": url, "length": len(html), "via_browser": True}
            return html
        self.last_needed_solve = True
        if not (self.on_challenge and self.on_challenge(url)):
            raise ChallengeNeeded(url)
        retry = self.load_page(url)
        if retry is not None and not CloudflareGate.is_challenge(retry, 200, None, False):
            self.last_fetch = {"code": 200, "final_url": url, "length": len(retry), "via_browser": True}
            return retry
        raise ChallengeRecurred(url)

    def _via_browser_post(self, url: str) -> str:
        """L474-489."""
        if self.watch_page is None:
            raise RuntimeError("Browser unavailable")
        html = self.watch_page(url)
        if html is None:
            raise RuntimeError(f"Browser watch failed for {url}")
        self.last_fetch = {"code": 200, "final_url": url, "length": len(html), "via_browser": True}
        if not CloudflareGate.is_challenge(html, 200, None, False):
            return html
        self.last_needed_solve = True
        if not (self.on_challenge and self.on_challenge(url)):
            raise ChallengeNeeded(url)
        retry = self.watch_page(url)
        if retry is not None and not CloudflareGate.is_challenge(retry, 200, None, False):
            self.last_fetch = {"code": 200, "final_url": url, "length": len(retry), "via_browser": True}
            return retry
        raise ChallengeRecurred(url)

    # -- public ----------------------------------------------------------
    def get(
        self,
        url: str,
        headers: Optional[Mapping[str, str]] = None,
        retries: int = 2,
        min_expected_length: Optional[int] = 2000,
    ) -> str:
        """L404-462."""
        self.last_needed_solve = False
        if self.latch.active(url):
            cached = self.cache.get(url)
            if cached is not None:
                self.last_fetch = {"code": 200, "final_url": url, "length": len(cached), "via_browser": True}
                return cached
            html = self._via_browser(url, min_expected_length)
            self.cache.put(url, html)
            return html

        cached = self.cache.get(url)
        if cached is not None:
            self.last_fetch = {"code": 200, "final_url": url, "length": len(cached), "via_browser": False}
            return cached

        current = url
        remaining = retries
        hops = 0
        while True:
            resp = self.session.get(current, headers)
            if resp.location and hops < 10:
                hops += 1
                current = resp.location
                continue
            if CloudflareGate.is_challenge(
                resp.body, resp.status, resp.server, resp.cf_mitigated, min_expected_length=min_expected_length
            ):
                if remaining > 0:
                    remaining -= 1
                    time.sleep(CHALLENGE_RETRY_SLEEP_S)
                    continue
                self.last_needed_solve = True
                if not (self.on_challenge and self.on_challenge(current)):
                    raise ChallengeNeeded(current)
                self.latch.mark(current)
                html = self._via_browser(current, min_expected_length)
                if current == url:
                    self.cache.put(url, html)
                return html
            self.last_fetch = {
                "code": resp.status,
                "final_url": current,
                "length": len(resp.body),
                "via_browser": False,
            }
            if not (200 <= resp.status <= 299):
                raise HttpError(resp.status, current, resp.body)
            if current == url:
                self.cache.put(url, resp.body)
            return resp.body

    def post_form(
        self,
        url: str,
        fields: Mapping[str, str],
        headers: Optional[Mapping[str, str]] = None,
    ) -> str:
        """L490-512. In browser mode the fields are dropped (the browser clicks)."""
        self.last_needed_solve = False
        if self.latch.active(url):
            return self._via_browser_post(url)
        resp = self.session.post_form(url, fields, headers)
        final = resp.final_url or url
        self.last_fetch = {
            "code": resp.status,
            "final_url": final,
            "length": len(resp.body),
            "via_browser": False,
        }
        if not CloudflareGate.is_challenge(resp.body, resp.status, resp.server, resp.cf_mitigated):
            if not (200 <= resp.status <= 299):
                raise HttpError(resp.status, final, resp.body)
            return resp.body
        self.last_needed_solve = True
        if not (self.on_challenge and self.on_challenge(url)):
            raise ChallengeNeeded(url)
        self.latch.mark(url)
        return self._via_browser_post(url)

    def get_api(
        self,
        url: str,
        headers: Optional[Mapping[str, str]] = None,
        retries: int = 2,
    ) -> str:
        """L528-575: raw only, never the browser, never the page cache."""
        self.last_needed_solve = False
        current = url
        remaining = retries
        hops = 0
        solved_once = False
        while True:
            resp = self.session.get(current, headers)
            if resp.location and hops < 10:
                hops += 1
                current = resp.location
                continue
            if CloudflareGate.is_challenge(resp.body, resp.status, resp.server, resp.cf_mitigated):
                if not solved_once and remaining > 0:
                    remaining -= 1
                    time.sleep(CHALLENGE_RETRY_SLEEP_S)
                    continue
                if solved_once:
                    raise ChallengeRecurred(current)
                self.last_needed_solve = True
                if not (self.on_challenge and self.on_challenge(current)):
                    raise ChallengeNeeded(current)
                self.latch.mark(current)
                solved_once = True
                continue
            self.last_fetch = {
                "code": resp.status,
                "final_url": current,
                "length": len(resp.body),
                "via_browser": False,
            }
            if not (200 <= resp.status <= 299):
                raise HttpError(resp.status, current, resp.body)
            return resp.body

    def drop_cache(self, url: str) -> None:
        self.cache.drop(url)

    def browser_mode_active(self, url: str) -> bool:
        return self.latch.active(url)
