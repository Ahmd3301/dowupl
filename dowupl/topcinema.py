"""TopCinema (topcineema.com): series -> seasons -> episodes -> watch -> Server.php.

Port of ``TopCinemaExtractor.kt`` (dump L1436-1734). The site-side flow works from
a datacenter IP; the embed hosts behind it do not, so this module resolves as far
as the iframe URL and then reports what the embed did, instead of pretending.

Host note: the Kotlin hardcodes ``topcinema.io`` (L1447). That host now answers a
Cloudflare challenge; ``topcinema.cam`` redirects to ``topcineema.com`` (double e),
which is the live property and the one this module uses after resolution.

Selector status on the live site (checked 2026-12-11, one series page):
    section.allseasonss          1 match
    section.allepcont            1 match
    .episodes--list--side        6 matches
    div.epnum                    9 matches
    h3.title                    11 matches
    li[data-id][data-server]     5 on the watch page
    Server.php                  200, returns the chosen server's iframe
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlsplit

from .net import ChallengeNeeded, Fetcher, HttpError, Session

UA = (
    "Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Mobile Safari/537.36"
)
LOCALE = "ar-EG,ar;q=0.9,en-US;q=0.8,en;q=0.7"
SEED_HOSTS = ("topcinema.io", "topcinema.cam", "topcineema.com")

RX_H1_POST = re.compile(r"""<h1[^>]*class="post-title"[^>]*>\s*<a[^>]*>([\s\S]*?)</a>""", re.I)
RX_TITLE = re.compile(r"<title[^>]*>([\s\S]*?)</title>", re.I)
RX_H1 = re.compile(r"<h1[^>]*>([\s\S]*?)</h1>", re.I)
RX_SEASONS_SEC = re.compile(r'<section[^>]*class="[^"]*allseasonss[^"]*"[^>]*>([\s\S]*?)</section>', re.I)
RX_SEASON_A = re.compile(r'<a[^>]+href="([^"]*/series/[^"]*)"[^>]*>([\s\S]{0,2500}?)</a>', re.I)
RX_EPNUM = re.compile(r'<div[^>]*class="epnum"[^>]*>([\s\S]*?)</div>', re.I)
RX_H3_TITLE = re.compile(r'<h3[^>]*class="title"[^>]*>([\s\S]*?)</h3>', re.I)
RX_EPS_SEC = re.compile(r'<section[^>]*class="[^"]*allepcont[^"]*"[^>]*>([\s\S]*?)</section>', re.I)
RX_EPS_SIDE = re.compile(r'<div[^>]*class="episodes--list--side"[^>]*>([\s\S]*?)</div>\s*</div>', re.I)
RX_ANCHOR = re.compile(r'<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', re.I)
RX_SERVERS = re.compile(
    r'<li[^>]*data-id="([^"]+)"[^>]*data-server="([^"]+)"[^>]*>([\s\S]*?)</li>', re.I
)
RX_SPAN = re.compile(r"<span[^>]*>([\s\S]*?)</span>", re.I)
RX_IFRAME = re.compile(r'<iframe[^>]+src="([^"]+)"', re.I)
RX_NUM = re.compile(r"(\d+)")
RX_URL_NUM = re.compile(r"الحلقة-(\d+)|episode-(\d+)|حلقة-(\d+)", re.I)
SKIP_HREF = re.compile(
    r"/category/|/genre/|/release-year/|/language/|/nation/|/director/|/actor/|/Quality/|download|list/?$"
)


def nav_headers(referer: str) -> Dict[str, str]:
    """L1449-1456."""
    return {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
        "Accept-Language": LOCALE,
        "Cache-Control": "max-age=0",
        "Upgrade-Insecure-Requests": "1",
        "Referer": referer,
    }


def xhr_headers(base: str, referer: str) -> Dict[str, str]:
    """L1458-1467."""
    return {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": LOCALE,
        "Cache-Control": "max-age=0",
        "Referer": referer,
        "Origin": base,
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    }


@dataclass
class Season:
    num: int
    url: str
    title: str = ""


@dataclass
class Episode:
    num: int
    url: str
    label: str = ""


@dataclass
class Server:
    id: str
    index: str
    name: str


@dataclass
class EmbedProbe:
    url: str
    host: str
    status: int
    blocked: str
    packer_blocks: int
    m3u8_hits: int
    bytes: int

    def as_dict(self) -> Dict[str, Any]:
        return {
            "url": self.url,
            "host": self.host,
            "status": self.status,
            "blocked": self.blocked,
            "packer_blocks": self.packer_blocks,
            "m3u8_hits": self.m3u8_hits,
            "bytes": self.bytes,
        }


def clean_name(name: str) -> str:
    out = re.sub(r"<[^>]+>", "", name)
    out = re.sub(r"&#\d+;", "", out)
    out = re.sub(r"\s*-\s*توب سينما.*$", "", out, flags=re.I)
    out = re.sub(r"\s+", " ", out).strip()
    return out or "Unknown"


class TopCinema:
    id = "topcinema"

    def __init__(self, fetcher: Fetcher, base: Optional[str] = None) -> None:
        self.fetcher = fetcher
        self.base = base or "https://topcineema.com"
        self.trace: List[str] = []

    def _t(self, line: str) -> None:
        self.trace.append(line)

    # -- resolution ------------------------------------------------------
    @staticmethod
    def resolve_base(session: Session) -> Dict[str, Any]:
        """Follow the seed list to a host whose homepage is the movies2023 theme."""
        chain: List[str] = []
        for host in SEED_HOSTS:
            url = f"https://{host}/"
            resp = None
            hops = 0
            try:
                while True:
                    resp = session.get(url, headers={"Accept": "text/html,*/*", "Accept-Language": LOCALE})
                    if resp.location and hops < 5:
                        chain.append(f"{host}: {resp.status} -> {resp.location}")
                        url = resp.location
                        hops += 1
                        continue
                    break
            except Exception as exc:
                chain.append(f"{host}: {type(exc).__name__}")
                continue
            if resp is None:
                continue
            final_host = urlsplit(url).hostname or host
            body = resp.body
            challenge = any(
                p in body for p in ("Just a moment", "Enable JavaScript and cookies to continue")
            )
            if resp.status != 200 or challenge:
                chain.append(f"{host}: HTTP {resp.status} challenge={challenge}")
                continue
            if "movies2023" not in body and "/series/" not in body:
                chain.append(f"{host}: not the movies2023 theme")
                continue
            chain.append(f"{host}: ok via {final_host} ({len(body)}B)")
            return {"base": f"https://{final_host}", "chain": chain, "bytes": len(body)}
        raise HttpError(0, "topcinema", f"no usable host: {chain}")

    # -- geometry --------------------------------------------------------
    def parse_name(self, html: str) -> str:
        for rx in (RX_H1_POST, RX_TITLE, RX_H1):
            m = rx.search(html)
            if m:
                name = clean_name(m.group(1))
                if name and name != "Unknown":
                    return name
        return "Unknown"

    def parse_seasons(self, html: str) -> List[Season]:
        sec = RX_SEASONS_SEC.search(html)
        scope = sec.group(1) if sec else html
        out: List[Season] = []
        seen: set = set()
        for m in RX_SEASON_A.finditer(scope):
            href = m.group(1)
            inner = m.group(2)
            if "/series/" not in href:
                continue
            nm = RX_EPNUM.search(inner)
            text = nm.group(1) if nm else inner
            num_m = RX_NUM.search(re.sub(r"<[^>]+>", " ", text))
            if not num_m:
                continue
            num = int(num_m.group(1))
            if num in seen:
                continue
            seen.add(num)
            title_m = RX_H3_TITLE.search(inner)
            out.append(Season(num=num, url=urljoin(self.base, href), title=clean_name(title_m.group(1)) if title_m else ""))
        return sorted(out, key=lambda s: s.num)

    def parse_episodes(self, html: str) -> List[Episode]:
        found: Dict[str, Episode] = {}
        for rx in (RX_EPS_SEC, RX_EPS_SIDE):
            sec = rx.search(html)
            if not sec:
                continue
            for m in RX_ANCHOR.finditer(sec.group(1)):
                href, label_html = m.group(1), m.group(2)
                if not href or href.startswith("javascript"):
                    continue
                href = urljoin(self.base, href)
                if not href.startswith("http"):
                    continue
                if "/series/" in href and not re.search(r"الحلقة|الحلقه|episode|حلقة", href + " " + label_html, re.I):
                    if not re.search(r"حلقة|episode", label_html, re.I):
                        continue
                if SKIP_HREF.search(href):
                    continue
                text = re.sub(r"<[^>]+>", " ", label_html)
                url_num = RX_URL_NUM.search(href)
                num_m = RX_NUM.search(text + " " + (url_num.group(0) if url_num else ""))
                num = int(num_m.group(1)) if num_m else 9999
                key = re.sub(r"/watch/?$", "/", href)
                if key not in found:
                    found[key] = Episode(num=num, url=href, label=re.sub(r"\s+", " ", text).strip()[:80])
        return sorted(found.values(), key=lambda e: e.num)

    def describe(self, page_url: str) -> Dict[str, Any]:
        html = self.fetcher.get(page_url, nav_headers(page_url))
        name = self.parse_name(html)
        seasons = self.parse_seasons(html)
        episodes = self.parse_episodes(html)
        kind = "series" if (seasons or episodes) else "movie"
        self._t(f"describe: kind={kind} seasons={len(seasons)} episodes={len(episodes)}")
        return {"name": name, "kind": kind, "seasons": seasons, "episodes": episodes, "url": page_url}

    def watch_url(self, page_url: str) -> str:
        return page_url if re.search(r"/watch/?$", page_url) else page_url.rstrip("/") + "/watch/"

    def servers(self, watch_url: str) -> List[Server]:
        html = self.fetcher.get(watch_url, nav_headers(watch_url))
        out: List[Server] = []
        for m in RX_SERVERS.finditer(html):
            span = RX_SPAN.search(m.group(3))
            name = re.sub(r"<[^>]+>", "", span.group(1)).strip() if span else ""
            out.append(Server(id=m.group(1), index=m.group(2), name=name or f"Server {len(out) + 1}"))
        self._t(f"servers: {len(out)} " + ", ".join(s.name for s in out))
        return out

    def server_php(self) -> str:
        return self.base + "/wp-content/themes/movies2023/Ajaxat/Single/Server.php"

    def resolve_iframe(self, watch_url: str, server: Server) -> Optional[str]:
        """POST Server.php with id/i and return the iframe src (L1557-1568)."""
        body = self.fetcher.post_form(
            self.server_php(),
            {"id": server.id, "i": server.index},
            xhr_headers(self.base, watch_url),
        )
        m = RX_IFRAME.search(body)
        if not m:
            self._t(f"server.php: no iframe for {server.name} ({len(body)}B)")
            return None
        src = m.group(1)
        if src.startswith("//"):
            src = "https:" + src
        elif src.startswith("/"):
            src = self.base + src
        return src

    def probe_embed(self, iframe_url: str, watch_url: str) -> EmbedProbe:
        """What the embed host actually does for this IP, without guessing."""
        host = urlsplit(iframe_url).hostname or ""
        current = iframe_url
        resp = None
        hops = 0
        try:
            while True:
                resp = self.fetcher.session.get(current, headers=nav_headers(watch_url))
                if resp.location and hops < 5:
                    current = resp.location
                    hops += 1
                    continue
                break
        except Exception as exc:
            return EmbedProbe(iframe_url, host, 0, f"error: {type(exc).__name__}", 0, 0, 0)
        if resp is None:
            return EmbedProbe(iframe_url, host, 0, "no-response", 0, 0, 0)
        body = resp.body
        challenge = ""
        if resp.status in (403, 503) and (
            "cloudflare" in (resp.server or "").lower() or resp.cf_mitigated
        ):
            challenge = "cloudflare-challenge"
        elif any(p in body for p in ("Just a moment", "Enable JavaScript and cookies to continue")):
            challenge = "challenge-body"
        elif resp.status == 404:
            challenge = "not-found"
        elif resp.status != 200:
            challenge = f"http-{resp.status}"
        return EmbedProbe(
            url=current,
            host=host,
            status=resp.status,
            blocked=challenge,
            packer_blocks=len(re.findall(r"eval\(function\(p,a,c,k,e,d\)", body)),
            m3u8_hits=len(re.findall(r"\.m3u8", body)),
            bytes=len(body),
        )


# ---------------------------------------------------------------- media
# The site layer resolves to five embeds. Measured on 2026-12-11 from this
# sandbox (a datacenter IP), with the same watch page:
#
#   VideoTube  down.vidtube.one   403 Cloudflare "Just a moment"
#   UpDown     updown.cam         403 Cloudflare "Just a moment"
#   Doodstream d0o0d.com -> playmogo.com   200, but the player needs a Cloudflare
#                                 Turnstile token (`/dood?op=validate&gc_response=`)
#                                 before it will serve any source at all
#   Streamtape streamtape.cc      404 for this episode
#   Mixdrop    mixdrop.ps -> mxdrop.click  200, one packed block, and the unpacked
#                                 `MDCore.wurl` is a progressive MP4 on
#                                 mxcontent.net that answers 206 video/mp4
#
# So Mixdrop is the one embed that serves media here, and it serves a single
# progressive MP4 rather than an HLS ladder.

RX_PACKER = re.compile(
    r"eval\(function\(p,a,c,k,e,d\)\{(.*?)\}\('((?:\\.|[^'])*)',(\d+),(\d+),'((?:\\.|[^'])*)'\.split\('\|'\)",
    re.S,
)
RX_MD_WURL = re.compile(r'MDCore\.wurl="([^"]+)"')
RX_TURNSTILE = re.compile(r"turnstile\.render|challenges\.cloudflare\.com", re.I)
_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _unbase(value: int, base: int) -> str:
    if value == 0:
        return "0"
    out = ""
    while value:
        out = _DIGITS[value % base] + out
        value //= base
    return out


def unpack_packer(payload: str, radix: int, count: int, words: str) -> str:
    """Dean Edwards' packer, unwrapped: the inverse of eval(function(p,a,c,k,e,d))."""
    table = words.split("|")
    for i in range(count - 1, -1, -1):
        if i < len(table) and table[i]:
            payload = re.sub(
                r"\b" + re.escape(_unbase(i, radix)) + r"\b",
                lambda _m, value=table[i]: value,
                payload,
            )
    return payload


@dataclass
class Media:
    """One playable file behind a TopCinema watch page."""

    server: str
    url: str
    referer: str
    size: Optional[int] = None
    kind: str = "mp4"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "server": self.server,
            "url": self.url,
            "referer": self.referer,
            "size": self.size,
            "kind": self.kind,
        }


@dataclass
class Attempt:
    server: str
    iframe: str = ""
    final: str = ""
    status: int = 0
    reason: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "server": self.server,
            "iframe": self.iframe,
            "final": self.final,
            "status": self.status,
            "reason": self.reason,
        }


def _follow(session: Session, url: str, referer: str, max_hops: int = 6):
    """Follow the embed's redirect chain by hand: the Session never does."""
    current = url
    resp = session.get(current, headers=nav_headers(referer))
    hops = 0
    while resp.location and resp.status in (301, 302, 303, 307, 308) and hops < max_hops:
        current = resp.location
        resp = session.get(current, headers=nav_headers(referer))
        hops += 1
    return current, resp


def _content_length(session: Session, url: str, referer: str) -> Optional[int]:
    """Exact byte count of a media file from a one-byte ranged request."""
    headers = dict(nav_headers(referer))
    headers["Range"] = "bytes=0-0"
    resp = session.request("GET", url, headers=headers)
    total = (resp.headers.get("content-range") or "").rsplit("/", 1)[-1].strip()
    if total.isdigit():
        return int(total)
    length = (resp.headers.get("content-length") or "").strip()
    return int(length) if length.isdigit() and resp.status == 200 else None


def _mixdrop_media(session: Session, iframe: str, watch_url: str) -> tuple:
    final, resp = _follow(session, iframe, watch_url)
    attempt = Attempt(server="Mixdrop", iframe=iframe, final=final, status=resp.status)
    if resp.status != 200:
        attempt.reason = f"http-{resp.status}"
        return None, attempt
    packed = RX_PACKER.findall(resp.body)
    if not packed:
        attempt.reason = "no packed block on the page"
        return None, attempt
    for _inner, payload, radix, count, words in packed:
        try:
            decoded = unpack_packer(payload, int(radix), int(count), words)
        except (ValueError, re.error):
            continue
        match = RX_MD_WURL.search(decoded)
        if not match:
            continue
        url = match.group(1)
        if url.startswith("//"):
            url = "https:" + url
        attempt.reason = "ok"
        return Media(server="Mixdrop", url=url, referer=final,
                     size=_content_length(session, url, final)), attempt
    attempt.reason = "packed block carried no MDCore.wurl"
    return None, attempt


def resolve_media(tc: "TopCinema", watch_url: str) -> tuple:
    """Every server on the watch page, and the first one that serves a file.

    Returns (Media or None, list of Attempt). The attempts are the evidence: a
    caller can say which embeds are gated instead of reporting a bare failure.
    """
    session = tc.fetcher.session
    attempts: List[Attempt] = []
    servers = tc.servers(watch_url)
    ordered = sorted(servers, key=lambda s: 0 if "mixdrop" in s.name.lower() else 1)
    for server in ordered:
        iframe = tc.resolve_iframe(watch_url, server)
        if not iframe:
            attempts.append(Attempt(server=server.name, reason="Server.php returned no iframe"))
            continue
        if "mixdrop" in server.name.lower():
            media, attempt = _mixdrop_media(session, iframe, watch_url)
        else:
            final, resp = _follow(session, iframe, watch_url)
            attempt = Attempt(server=server.name, iframe=iframe, final=final, status=resp.status)
            if resp.cf_mitigated or "Just a moment" in resp.body:
                attempt.reason = "cloudflare-challenge"
            elif RX_TURNSTILE.search(resp.body):
                attempt.reason = "turnstile-captcha (the player has no source until it is solved)"
            elif resp.status == 404:
                attempt.reason = "not-found (the host has no file for this episode)"
            else:
                attempt.reason = f"no media in the page (http-{resp.status})"
            media = None
        attempts.append(attempt)
        if media is not None:
            return media, attempts
    return None, attempts
