"""Krmzy (krmzy.org): episode page -> qesen payload -> server embed -> master m3u8.

Port of ``KrmzyExtractor.kt`` (dump L2804-3322). The whole path is plain HTTP; no
browser is involved at any step, and the survey proved two of the four server
families on a live episode resolve to a playable HLS master.

Two rules from the Kotlin that are load-bearing and are enforced in code here:

1. **No ``Accept-Language`` on any request, ever.** The ``artrk.online`` edges
   bind the m3u8 token they mint to the ``Accept-Language`` of the embed request
   (L3295-3300). ``KrmzySession`` refuses to send one: the session is built
   without curl_cffi's browser impersonation (which injects
   ``Accept-Language: en-US,en;q=0.9`` and a macOS Chrome UA), and every request
   passes a guard that raises ``AcceptLanguageLeak`` if the header is present.
2. **Desktop User-Agent.** ``krmzy.org``'s mobile template hides episode links
   behind a base64 ``sayyarh.com`` proxy; the desktop template lists them plainly
   (L3288-3293).

Deviations from the Kotlin, all deliberate:

* the sayyarh proxied-URL decoder is implemented but off by default, because the
  Kotlin's is unreachable (duplicate ``return``, L3202-3203). ``use_proxied=True``
  turns it on;
* failures are named (``ServerUnsupported``, ``MailRuTokenOnly``,
  ``NoManifest``, ``EmbedUnreachable``) instead of collapsing to ``null``, so a
  dead family reads as a reason;
* ``express`` ids that are bare tokens cannot be turned into a URL by the
  Kotlin's rule (it uses the id as the URL), so that family raises
  ``MailRuTokenOnly`` with the id it saw.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urljoin, urlsplit

from curl_cffi import requests as creq

HOME = "https://krmzy.org"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
PACK_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

RX_EPISODE_ABS = re.compile(r"""https?://krmzy\.org/episode/[^"'\\]+?/""")
RX_EPISODE_REL = re.compile(r"""["'](/episode/[^"'\\]+?/)["']""")
RX_EPISODE_PROXIED = re.compile(r"""sayyarh\.com/\S*?[?&]url=([A-Za-z0-9%+/=]+)""")
RX_QESEN = re.compile(r"qesen\.net/krmzi\?post=([A-Za-z0-9+/=]+)")
RX_PACK = re.compile(r"eval\(function\(p,a,c,k,e,d\)[\s\S]*?\}\('([\s\S]*?)',(\d+),(\d+),'([\s\S]*?)'\.split")
RX_H1 = re.compile(r"<h1[^>]*>([\s\S]*?)</h1>", re.I)


# -- exceptions --------------------------------------------------------------
class KrmzyError(RuntimeError):
    """Base for named Krmzy failures."""


class AcceptLanguageLeak(KrmzyError):
    """A request tried to carry Accept-Language. That breaks the artrk token."""


class ServerUnsupported(KrmzyError):
    """The server family has no resolver (YouTube, per L3099)."""


class MailRuTokenOnly(KrmzyError):
    """An ``express``/``mail`` id that is a bare token, not a URL."""


class NoManifest(KrmzyError):
    """The embed answered but no m3u8 could be found."""


class EmbedUnreachable(KrmzyError):
    """The embed host did not answer 200."""


class ServerNotFound(KrmzyError):
    """A requested server label or index does not exist for this episode."""


# -- session -----------------------------------------------------------------
class KrmzySession:
    """HTTP for krmzy.org and its embeds: no impersonation, no Accept-Language."""

    FORBIDDEN = "accept-language"

    def __init__(self, timeout: float = 25.0) -> None:
        # No impersonate= here on purpose: curl_cffi's browser profiles inject
        # Accept-Language and a macOS UA, which is exactly what must not happen.
        self._s = creq.Session()
        self.timeout = timeout
        self.trace: List[str] = []
        # Variant URL -> sizes.VariantSize, so one probe measures each rung once.
        self.size_cache: Dict[str, Any] = {}

    def close(self) -> None:
        try:
            self._s.close()
        except Exception:
            pass

    def headers(self, referer: str = HOME + "/") -> Dict[str, str]:
        """L3286-3301, verbatim. No Accept-Language key exists in this dict."""
        return {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Cache-Control": "max-age=0",
            "Upgrade-Insecure-Requests": "1",
            "Referer": referer,
        }

    @classmethod
    def _guard(cls, headers: Dict[str, str]) -> None:
        for key in headers:
            if key.lower() == cls.FORBIDDEN:
                raise AcceptLanguageLeak(
                    "refusing to send Accept-Language: the artrk stream edges bind the "
                    "m3u8 token to the embed request's Accept-Language (Kotlin L3295-3300)"
                )

    def get(self, url: str, referer: Optional[str] = None, extra: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
        headers = self.headers(referer or HOME + "/")
        if extra:
            headers.update(extra)
        self._guard(headers)
        try:
            resp = self._s.get(url, headers=headers, timeout=self.timeout, allow_redirects=True)
        except Exception as exc:
            self.trace.append(f"GET {url} -> ERR {type(exc).__name__}: {exc}")
            return 0, ""
        body = resp.content.decode("utf-8", errors="replace") if resp.content else ""
        self.trace.append(f"GET {url} -> {resp.status_code} ({len(body)}B)")
        return int(resp.status_code), body

    def request(self, method: str, url: str, referer: Optional[str] = None,
                extra: Optional[Dict[str, str]] = None):
        """Any method, same header discipline. Returns the response, or None."""
        headers = self.headers(referer or HOME + "/")
        if extra:
            headers.update(extra)
        self._guard(headers)
        try:
            return self._s.request(method, url, headers=headers, timeout=self.timeout, allow_redirects=True)
        except Exception as exc:
            self.trace.append(f"{method} {url.split('?')[0]} -> ERR {type(exc).__name__}")
            return None

    def head(self, url: str, referer: Optional[str] = None) -> Optional[int]:
        """The real byte length of one segment, or None.

        This CDN answers HEAD with Content-Length. Where it does not, a single
        ranged byte carries the total in Content-Range.
        """
        resp = self.request("HEAD", url, referer)
        if resp is not None:
            length = resp.headers.get("content-length")
            if resp.status_code == 200 and length and str(length).isdigit():
                return int(length)
        ranged = self.request("GET", url, referer, extra={"Range": "bytes=0-0"})
        if ranged is not None and ranged.status_code == 206:
            total = (ranged.headers.get("content-range") or "").rsplit("/", 1)[-1].strip()
            if total.isdigit():
                return int(total)
        return None

    def post(self, url: str, data: Dict[str, str], referer: Optional[str] = None) -> Tuple[int, str]:
        headers = self.headers(referer or HOME + "/")
        headers["X-Requested-With"] = "XMLHttpRequest"
        self._guard(headers)
        try:
            resp = self._s.post(url, data=data, headers=headers, timeout=self.timeout, allow_redirects=True)
        except Exception as exc:
            self.trace.append(f"POST {url} -> ERR {type(exc).__name__}")
            return 0, ""
        body = resp.content.decode("utf-8", errors="replace") if resp.content else ""
        return int(resp.status_code), body


# -- parsing helpers ---------------------------------------------------------
def base_n(n: int, b: int) -> str:
    if n == 0:
        return "0"
    if b < 2 or b > 62:
        return str(n)
    out = []
    while n > 0:
        out.append(PACK_ALPHABET[n % b])
        n //= b
    return "".join(reversed(out))


def unpack_all(html: str) -> str:
    """L3244-3259: unpack every packer block and append the result."""
    hay = html
    for m in RX_PACK.finditer(html):
        p, a, c, k = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4).split("|")
        out = p
        i = c
        while i > 0:
            i -= 1
            key = k[i] if i < len(k) else ""
            if key:
                out = re.sub(r"\b" + re.escape(base_n(i, a)) + r"\b", lambda _m, key=key: key, out)
        hay += "\n" + out
    return hay


def clean_url(u: str) -> str:
    """L3224-3229."""
    return (
        u.replace("\\/", "/")
        .replace("\\u0026", "&")
        .replace("&#x2F;", "/")
        .replace("&amp;", "&")
        .strip()
    )


def html_unescape(s: str) -> str:
    """L3231-3242."""
    for a, b in (
        ("&quot;", '"'),
        ("&#34;", '"'),
        ("&#x27;", "'"),
        ("&#39;", "'"),
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&#x2F;", "/"),
        ("&#47;", "/"),
        ("&amp;", "&"),
    ):
        s = s.replace(a, b)
    return s


def episode_number(url: str) -> int:
    m = re.search(r"-(\d+)/?$", url.strip().rstrip("/"))
    return int(m.group(1)) if m else 0


@dataclass
class ServerEntry:
    label: str
    embed: str
    referer: str
    family: str
    raw_name: str
    raw_id: str


@dataclass
class Variant:
    url: str
    bandwidth: Optional[int] = None
    height: Optional[int] = None
    width: Optional[int] = None
    codecs: Optional[str] = None


@dataclass
class Resolved:
    master: str
    referer: str
    server: ServerEntry
    variants: List[Variant] = field(default_factory=list)
    duration: Optional[float] = None
    trace: List[str] = field(default_factory=list)


def parse_master(text: str) -> Tuple[List[Variant], float]:
    """Return (variants, total_duration) for a master or media playlist."""
    variants: List[Variant] = []
    duration = 0.0
    pending: Optional[Variant] = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-STREAM-INF"):
            attrs = line.split(":", 1)[1] if ":" in line else ""
            v = Variant(url="")
            for part in attrs.split(","):
                if "=" not in part:
                    continue
                k, val = part.split("=", 1)
                k = k.strip().upper()
                if k == "BANDWIDTH":
                    v.bandwidth = int(val.strip() or 0)
                elif k == "RESOLUTION":
                    mm = re.match(r"(\d+)x(\d+)", val.strip())
                    if mm:
                        v.width, v.height = int(mm.group(1)), int(mm.group(2))
                elif k == "CODECS":
                    v.codecs = val.strip().strip('"')
            pending = v
        elif line.startswith("#EXTINF"):
            try:
                duration += float(line.split(":", 1)[1].split(",")[0])
            except Exception:
                pass
        elif line and not line.startswith("#") and pending is not None:
            pending.url = line
            variants.append(pending)
            pending = None
    return variants, duration


class Krmzy:
    """The extractor. One instance per session."""

    id = "krmzy"

    def __init__(self, session: Optional[KrmzySession] = None) -> None:
        self.session = session if session is not None else KrmzySession()
        self.trace: List[str] = []

    def _t(self, line: str) -> None:
        self.trace.append(line)

    # -- geometry --------------------------------------------------------
    def series_name(self, page_url: str) -> str:
        code, html = self.session.get(page_url, referer=HOME + "/")
        if code != 200:
            raise EmbedUnreachable(f"series page HTTP {code}")
        m = RX_H1.search(html)
        if not m:
            return "Krmzy"
        name = re.sub(r"<[^>]+>", " ", m.group(1))
        return html_unescape(re.sub(r"\s+", " ", name).strip()) or "Krmzy"

    def episodes(self, page_url: str, use_proxied: bool = False) -> List[str]:
        """L3190-3205 plus the dead proxied branch, off by default."""
        code, html = self.session.get(page_url, referer=HOME + "/")
        if code != 200:
            return []
        urls = [m.group(0).replace("\\/", "/") for m in RX_EPISODE_ABS.finditer(html)]
        urls += ["https://krmzy.org" + m.group(1) for m in RX_EPISODE_REL.finditer(html)]
        if use_proxied:
            urls += [u for u in (self.decode_proxied(m.group(1)) for m in RX_EPISODE_PROXIED.finditer(html)) if u]
        seen: List[str] = []
        for u in urls:
            if u not in seen:
                seen.append(u)
        return sorted(seen, key=episode_number)

    @staticmethod
    def decode_proxied(raw: str) -> Optional[str]:
        """L3210-3217: sayyarh.com/...?url=<b64> -> the real episode URL."""
        try:
            b64 = unquote(raw).replace("-", "+").replace("_", "/")
            pad = "=" * ((4 - len(b64) % 4) % 4)
            s = base64.b64decode(b64 + pad).decode("utf-8", errors="replace")
            return s if s.startswith("http") else None
        except Exception:
            return None

    def payload(self, episode_url: str) -> Dict[str, Any]:
        """L2995-3005: qesen base64 JSON."""
        code, html = self.session.get(episode_url, referer=HOME + "/")
        if code != 200:
            raise EmbedUnreachable(f"episode page HTTP {code}")
        m = RX_QESEN.search(html)
        if not m:
            raise NoManifest("qesen payload missing from the episode page")
        b64 = m.group(1) + "=" * ((4 - len(m.group(1)) % 4) % 4)
        try:
            return json.loads(base64.b64decode(b64).decode("utf-8", errors="replace"))
        except Exception as exc:
            raise NoManifest(f"qesen payload did not decode: {exc}") from exc

    def servers(self, episode_url: str) -> List[ServerEntry]:
        """L2968-2993 + L3020-3076."""
        payload = self.payload(episode_url)
        code_daily = str(payload.get("codeDaily") or "")
        out: List[ServerEntry] = []
        for i, srv in enumerate(payload.get("servers") or []):
            if not isinstance(srv, dict):
                continue
            name = str(srv.get("name") or srv.get("nName") or "")
            sid = str(srv.get("id") or srv.get("ID") or "")
            if "daily" in name.lower() and not sid:
                sid = code_daily
            out.append(self.embed_info(name, sid, code_daily))
        # L3078-3088: keep site order, make repeated labels unique.
        counts: Dict[str, int] = {}
        for e in out:
            n = counts.get(e.label, 0) + 1
            counts[e.label] = n
            if n > 1:
                e.label = f"{e.label} {n}"
        self._t(f"servers: {len(out)} -> " + ", ".join(e.label for e in out))
        return out

    @staticmethod
    def embed_info(name: str, sid: str, code_daily: str) -> ServerEntry:
        """L3020-3076, same branch order (arabveturk before arab)."""
        n = name.strip()
        nl = n.lower()
        sid = sid.strip()
        if "estream" in nl or "turk" in nl or "arabveturk" in nl:
            return ServerEntry("Turk", f"https://arabveturk.com/embed-{sid}.html", "https://arabveturk.com/", "JW", n, sid)
        if "arab" in nl:
            return ServerEntry("Arab HD", f"https://arabhd.onl/embed-{sid}.html", "https://arabhd.onl/", "JW", n, sid)
        if "express" in nl or "mail" in nl or sid.startswith("https://cloud.mail.ru"):
            return ServerEntry("MailRu", sid, "https://cloud.mail.ru/", "MAILRU", n, sid)
        if nl == "ok" or "ok.ru" in sid:
            vid = sid if re.fullmatch(r"\d+", sid) else (re.search(r"(\d{6,})", sid).group(1) if re.search(r"(\d{6,})", sid) else sid)
            return ServerEntry("OK", f"https://ok.ru/videoembed/{vid}", "https://ok.ru/", "OK", n, sid)
        if "red" in nl:
            return ServerEntry("Red HD", f"https://iplayerhls.com/e/{sid}", "https://iplayerhls.com/", "RED", n, sid)
        if "pro" in nl:
            return ServerEntry("Pro HD", f"https://embedo.co/e/{sid}", "https://embedo.co/", "GENERIC", n, sid)
        if "box" in nl:
            return ServerEntry("Box", f"https://youdboox.com/embed-{sid}.html", "https://youdboox.com/", "GENERIC", n, sid)
        if "now" in nl:
            return ServerEntry("Now", f"https://extreamnow.org/embed-{sid}.html", "https://extreamnow.org/", "GENERIC", n, sid)
        if "daily" in nl:
            vid = sid or code_daily
            return ServerEntry(
                "DailyMotion",
                f"https://www.dailymotion.com/video/{vid}?syndication=273805",
                "https://www.dailymotion.com/",
                "DAILY",
                n,
                sid,
            )
        if "youtube" in nl:
            return ServerEntry("YouTube", f"https://www.youtube.com/watch?v={sid}", "https://www.youtube.com/", "YOUTUBE", n, sid)
        if sid.startswith("http"):
            return ServerEntry(n or "Direct", sid, HOME + "/", "DIRECT", n, sid)
        return ServerEntry(n or "Unknown", sid, HOME + "/", "DIRECT", n, sid)

    # -- families --------------------------------------------------------
    def resolve(
        self,
        episode_url: str,
        server: Optional[ServerEntry] = None,
        label: Optional[str] = None,
        index: Optional[int] = None,
    ) -> Resolved:
        """Resolve one server. An explicit label or index that does not exist is an
        error, never a silent fall back to the first server."""
        servers = self.servers(episode_url)
        if not servers:
            raise NoManifest("no servers in the episode payload")
        chosen = server
        if chosen is None and label:
            chosen = next((s for s in servers if s.label.lower() == label.lower()), None)
            if chosen is None:
                raise ServerNotFound(f"no server labelled {label!r}; have: {[s.label for s in servers]}")
        if chosen is None and index is not None:
            if not (0 <= index < len(servers)):
                raise ServerNotFound(f"server index {index} out of range (0..{len(servers) - 1})")
            chosen = servers[index]
        if chosen is None:
            chosen = servers[0]
        master = self.resolve_embed(chosen)
        variants, duration = self._master_variants(master, chosen)
        return Resolved(
            master=master,
            referer=chosen.referer,
            server=chosen,
            variants=variants,
            duration=duration or None,
            trace=list(self.trace),
        )

    def resolve_embed(self, s: ServerEntry) -> str:
        family = s.family
        if family == "JW":
            return self.jw_master(s)
        if family == "RED":
            return self.red_master(s)
        if family == "OK":
            return self.ok_master(s)
        if family == "MAILRU":
            return self.mailru_master(s)
        if family == "DAILY":
            return self.dailymotion_master(s)
        if family == "GENERIC":
            return self.generic_master(s)
        if family == "DIRECT":
            if ".m3u8" in s.embed or ".mp4" in s.embed:
                return s.embed
            raise NoManifest(f"direct entry is not a media URL: {s.embed[:60]}")
        raise ServerUnsupported(f"{s.label} ({family}) has no resolver in the Kotlin (L3099)")

    def _embed_html(self, url: str, referer: str) -> str:
        code, html = self.session.get(url, referer=referer)
        if code != 200:
            raise EmbedUnreachable(f"{urlsplit(url).hostname} -> HTTP {code}")
        return html

    def jw_master(self, s: ServerEntry) -> str:
        """L3102-3111."""
        hay = unpack_all(self._embed_html(s.embed, s.referer))
        m = re.search(r'file\s*:\s*"([^"]+?\.m3u8[^"]*)"', hay, re.I)
        if m:
            return clean_url(m.group(1))
        m = re.search(r"""https?://[^"']+?\.m3u8[^"']*""", hay, re.I)
        if m:
            return clean_url(m.group(0))
        raise NoManifest(f"{s.label}: no m3u8 after unpacking ({len(hay)}B)")

    def red_master(self, s: ServerEntry) -> str:
        """L3113-3124."""
        hay = unpack_all(self._embed_html(s.embed, "https://iplayerhls.com/"))
        for key in ("hls2", "hls3", "hls4", "hls"):
            m = re.search(r'"' + key + r'"\s*:\s*"([^"]+?\.m3u8[^"]*)"', hay, re.I)
            if m:
                return clean_url(m.group(1))
        m = re.search(r"""https?://[^\s"']+?\.m3u8[^\s"']*""", hay, re.I)
        if m:
            return clean_url(m.group(0))
        raise NoManifest(f"{s.label}: no m3u8 after unpacking")

    def ok_master(self, s: ServerEntry) -> str:
        """L3126-3144. On the live site this family answers 200 with no manifest."""
        code, txt = self.session.get(s.embed, referer=HOME + "/")
        if code != 200:
            raise EmbedUnreachable(f"ok.ru -> HTTP {code}")
        unesc = html_unescape(txt)
        m = re.search(r'hlsManifestUrl"?\s*:\s*"([^"]+?\.m3u8[^"]*)"', unesc)
        if m:
            u = clean_url(m.group(1))
            return "https:" + u if u.startswith("//") else u
        m = re.search(r"""(https?:\\/\\/[^"']+?\.m3u8[^"']*)""", txt)
        if m:
            return clean_url(m.group(1))
        mp4 = None
        for mm in re.finditer(r'"name"\s*:\s*"(full|hd)"[^}]*?"url"\s*:\s*"([^"]+)"', unesc):
            mp4 = clean_url(mm.group(2))
        if mp4 and (".m3u8" in mp4 or ".mp4" in mp4):
            return mp4
        raise NoManifest("ok.ru: page has no hlsManifestUrl (same outcome as the Kotlin)")

    def mailru_master(self, s: ServerEntry) -> str:
        """L3146-3155."""
        if not s.embed.startswith("http"):
            raise MailRuTokenOnly(
                f"{s.label}: id {s.embed!r} is a bare token; the Kotlin uses the id as a URL (L3029-3030)"
            )
        txt = self._embed_html(s.embed, "https://cloud.mail.ru/")
        m = re.search(r"""videowl_view[\s\S]*?url[\s\S]*?"(https://[^"]+)""", txt)
        if not m:
            raise NoManifest(f"{s.label}: no videowl_view url")
        base = m.group(1)
        vid = s.embed.split("public/", 1)[1].strip("/") if "public/" in s.embed else ""
        if not vid:
            raise MailRuTokenOnly(f"{s.label}: no public/ id in {s.embed[:60]}")
        enc = base64.b64encode(vid.encode()).decode()
        return clean_url(f"{base}/0p/{enc}.m3u8?double_encode=1")

    def dailymotion_master(self, s: ServerEntry) -> str:
        """L3157-3168."""
        m = re.search(r"/video/([^_?/]+)", s.embed)
        if not m:
            raise NoManifest("dailymotion: no video id")
        vid = m.group(1)
        url = f"https://www.dailymotion.com/player/metadata/video/{vid}?app=com.dailymotion.neon"
        code, body = self.session.get(
            url,
            referer="https://www.dailymotion.com/",
            extra={"Accept": "application/json, text/plain, */*", "Accept-Language": "ar,en-US;q=0.9,en;q=0.8"},
        )
        if code != 200:
            raise EmbedUnreachable(f"dailymotion metadata HTTP {code}")
        try:
            data = json.loads(body)
        except Exception as exc:
            raise NoManifest(f"dailymotion metadata not JSON: {exc}") from exc
        auto = ((data.get("qualities") or {}).get("auto") or [])
        if auto and isinstance(auto[0], dict) and auto[0].get("url"):
            return str(auto[0]["url"])
        raise NoManifest("dailymotion: no auto quality url")

    def generic_master(self, s: ServerEntry) -> str:
        """L3170-3183."""
        hay = unpack_all(self._embed_html(s.embed, s.referer))
        m = re.search(r'file\s*:\s*"([^"]+?\.(?:m3u8|mp4)[^"]*)"', hay, re.I)
        if m:
            return clean_url(m.group(1))
        m = re.search(r"""https?://[^\s"']+?\.(?:m3u8|mp4)[^\s"']*""", hay, re.I)
        if m:
            return clean_url(m.group(0))
        raise NoManifest(f"{s.label}: no media URL after unpacking")

    # -- master ----------------------------------------------------------
    def _master_variants(self, master: str, server: ServerEntry) -> Tuple[List[Variant], float]:
        code, body = self.session.get(master, referer=server.referer)
        if code != 200:
            raise EmbedUnreachable(f"master playlist HTTP {code}")
        variants, duration = parse_master(body)
        if not variants:
            # Media playlist: the master is the stream itself.
            return [Variant(url=master)], duration
        out: List[Variant] = []
        for v in variants:
            v.url = urljoin(master, v.url)
            out.append(v)
        return out, duration

    def variant_duration(self, variant_url: str, referer: str) -> Optional[float]:
        code, body = self.session.get(variant_url, referer=referer)
        if code != 200:
            return None
        _, duration = parse_master(body)
        return duration or None


def download_hls(
    url: str,
    out_path: str,
    referer: str,
    user_agent: str = UA,
    seconds: Optional[float] = None,
    ffmpeg: str = "ffmpeg",
    timeout_s: int = 600,
    audio_only: bool = False,
) -> Dict[str, Any]:
    """Download an HLS stream to a local file with ffmpeg, then verify with ffprobe.

    ``seconds`` caps the cut, so a smoke test does not pull a two-hour episode.
    Headers are passed the same way the Kotlin's per-item headers are: UA and
    Referer on every request, no Accept-Language.
    """
    import json as _json
    import os
    import subprocess

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    headers = f"User-Agent: {user_agent}\r\nReferer: {referer}\r\n"
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-headers", headers, "-i", url]
    if seconds:
        cmd += ["-t", str(int(seconds))]
    if audio_only:
        cmd += ["-vn", "-c:a", "copy", "-movflags", "+faststart", out_path]
    else:
        cmd += ["-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", out_path]
    started = __import__("time").time()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    elapsed = __import__("time").time() - started
    result: Dict[str, Any] = {
        "cmd": " ".join(cmd[:6]) + " ... " + out_path,
        "returncode": proc.returncode,
        "elapsed_s": round(elapsed, 1),
        "stderr_tail": (proc.stderr or "").strip().splitlines()[-3:],
        "path": out_path,
        "bytes": os.path.getsize(out_path) if os.path.exists(out_path) else 0,
    }
    if result["bytes"]:
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                out_path,
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        try:
            data = _json.loads(probe.stdout or "{}")
        except Exception:
            data = {}
        fmt = data.get("format") or {}
        streams = data.get("streams") or []
        video = next((s for s in streams if s.get("codec_type") == "video"), {})
        audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
        result["ffprobe"] = {
            "duration_s": float(fmt.get("duration") or 0) or None,
            "size_bytes": int(fmt.get("size") or 0) or result["bytes"],
            "bit_rate": int(fmt.get("bit_rate") or 0) or None,
            "container": fmt.get("format_name"),
            "video": {
                "codec": video.get("codec_name"),
                "width": video.get("width"),
                "height": video.get("height"),
                "fps": video.get("avg_frame_rate"),
            },
            "audio": {"codec": audio.get("codec_name"), "sample_rate": audio.get("sample_rate"), "channels": audio.get("channels")},
        }
    return result
