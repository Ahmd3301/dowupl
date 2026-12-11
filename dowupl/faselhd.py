"""FaselHD extractor (dump L1228-1434), with the JS decoder step made real.

The Kotlin flow, unchanged:

    page -> name / seasons / episode links
    season -> episode links ("الحلقة N"), numbered by position
    episode page -> player iframe URLs (player_iframe.location.href, data-src *video_player*)
    player page -> first obfuscated decoder script -> run it -> m3u8 URLs

What is new in this port:

* the decoder runs in Playwright (``cf.BrowserSolver.execute_decoder``) instead of
  a hidden WebView. Reason: this platform already needs the browser for the gate,
  and the Kotlin's ``__scope`` fakes translate one-for-one into a page.evaluate
  scope object. A Node subprocess would add a second runtime for no gain;
* every network step goes through ``net.Fetcher``, so the Cloudflare gate, the
  cookie jar and the browser escalation are the same ones the other platforms use;
* a failure keeps a trace instead of collapsing to ``None`` (the Kotlin swallows
  every non-challenge exception at L1328-1330).

Selectors are ported verbatim. Whether the live site still emits them is a
separate question, answered in the report, not here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlsplit

from .net import ChallengeNeeded, ChallengeRecurred, Fetcher, HttpError

# L151-153, L1429-1431: one Android identity for the whole stack.
UA = (
    "Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Mobile Safari/537.36"
)
SEC_CH_UA = '"Chromium";v="126", "Google Chrome";v="126", "Not=A?Brand";v="99"'
SEC_CH_UA_PLATFORM = '"Android"'
LOCALE = "ar-EG,ar;q=0.9,en-US;q=0.8,en;q=0.7"

DECODER_MIN_LEN = 5000          # L1407
DECODER_EXCLUDE = "ChmaorrCfoz"  # L1407


def nav_headers() -> Dict[str, str]:
    """L1239-1253: thirteen headers, no Referer, no Accept-Encoding."""
    return {
        "User-Agent": UA,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,"
            "image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
        ),
        "Accept-Language": LOCALE,
        "Cache-Control": "max-age=0",
        "Sec-Ch-Ua": SEC_CH_UA,
        "Sec-Ch-Ua-Mobile": "?1",
        "Sec-Ch-Ua-Platform": SEC_CH_UA_PLATFORM,
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
        "DNT": "1",
    }


@dataclass
class SeasonRef:
    num: int
    page_url: str
    post_id: Optional[str] = None


@dataclass
class EpisodeRef:
    season_num: int
    ep_num: int
    page_url: str


@dataclass
class SeriesDescriptor:
    name: str
    seasons: List[SeasonRef]
    kind: str


@dataclass
class StreamRef:
    url: str
    user_agent: Optional[str]
    referer: Optional[str]


@dataclass
class ServerOption:
    id: str
    label: str


# -- regexes, ported verbatim ------------------------------------------------
RX_SCRIPT = re.compile(r"<script[^>]*>([\s\S]*?)</script>", re.I)
RX_H1 = re.compile(r"<h1[^>]*>([\s\S]*?)</h1>", re.I)
RX_H3_DIV = re.compile(r'<div class="h3"[^>]*>([\s\S]*?)</div>', re.I)
RX_TITLE = re.compile(r"<title[^>]*>([\s\S]*?)</title>", re.I)
RX_PLAYER_IFRAME = re.compile(r"player_iframe\.location\.href\s*=\s*'([^']+)'")
RX_PLAYER_DATA_SRC = re.compile(r'(?:data-src|src)\s*=\s*"([^"]*video_player[^"]*)"')
RX_EPISODES = re.compile(r'<a\s+href="([^"]*/episodes/[^"]*)"[^>]*>\s*الحلقة\s*\d+\s*</a>', re.I)
RX_ASIAN_EPISODES = re.compile(r'<a\s+href="([^"]*/asian-episodes/[^"]*)"[^>]*>\s*الحلقة\s*\d+\s*</a>', re.I)
RX_EPALL = re.compile(r'<div class="epAll"[^>]*>([\s\S]*?)</div>\s*</div>', re.I)
RX_ANY_A = re.compile(r'<a\s+href="([^"]+)"[^>]*>')
RX_SEASON_NUM = re.compile(r'<div class="title">موسم\s*(\d+)</div>')
RX_SEASON_POST = re.compile(r"onclick=\"window\.location\.href\s*=\s*'/\?p=(\d+)'\"")
RX_M3U8_DATA_URL = re.compile(r'data-url="([^"]*\.m3u8[^"]*)"')
RX_M3U8_VIDEO = re.compile(r'<video[^>]*src="([^"]*\.m3u8[^"]*)"')
RX_M3U8_LOADSOURCE = re.compile(r"""loadSource\s*\(\s*['"]([^'"]*\.m3u8[^'"]*)['"]""", re.I)


def host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def clean_name(name: str) -> str:
    """L1339-1353."""
    out = re.sub(r"&#\d+;", "", name)
    out = re.sub(r"<[^>]+>", "", out)
    out = re.sub(r"مسلسل\s*", "", out)
    out = re.sub(r"فيلم\s*", "", out)
    out = re.sub(r" الموسم\s*\S+", "", out)
    out = re.sub(r"[–\-]\s*الحلقة\s*\d+", "", out)
    out = re.sub(r"الحلقة\s*\d+", "", out)
    out = re.sub(r"مترجم", "", out)
    out = re.sub(r"[–\-]\s*فاصل إعلاني.*$", "", out, flags=re.I)
    out = re.sub(r"فاصل إعلاني.*$", "", out, flags=re.I)
    out = out.replace("&#8211;", "")
    out = re.sub(r"\s+", " ", out)
    return out.strip()


class FaselHD:
    """The extractor. One instance per session; reuse it across calls."""

    id = "faselhd"

    def __init__(self, fetcher: Fetcher, js: Any = None) -> None:
        self.fetcher = fetcher
        self.js = js
        self.trace: List[str] = []

    def _t(self, line: str) -> None:
        self.trace.append(line)

    # -- parsing ---------------------------------------------------------
    def parse_name(self, html: str) -> str:
        for rx in (RX_H1, RX_H3_DIV, RX_TITLE):
            m = rx.search(html)
            if m:
                name = clean_name(m.group(1))
                if name:
                    return name
        return "Unknown"

    def parse_player_urls(self, html: str) -> List[str]:
        """L1365-1372: both patterns, URL-decoded, de-duplicated, in document order."""
        found: List[str] = []
        for m in RX_PLAYER_IFRAME.finditer(html):
            found.append(unquote(m.group(1)))
        for m in RX_PLAYER_DATA_SRC.finditer(html):
            found.append(unquote(m.group(1)))
        return list(dict.fromkeys(found))

    def parse_episode_links(self, html: str) -> List[str]:
        """L1374-1388: /episodes/ anchors, then /asian-episodes/, then the epAll block."""
        links = [m.group(1) for m in RX_EPISODES.finditer(html)]
        if links:
            return links
        links = [m.group(1) for m in RX_ASIAN_EPISODES.finditer(html)]
        if links:
            return links
        block = RX_EPALL.search(html)
        if block:
            links = [m.group(1) for m in RX_ANY_A.finditer(block.group(1))]
        return links

    def parse_season_list(self, html: str) -> List[SeasonRef]:
        """L1390-1400: numbers from div.title, post ids from the onclick, zipped by position."""
        nums = [int(m.group(1)) for m in RX_SEASON_NUM.finditer(html)]
        posts = [m.group(1) for m in RX_SEASON_POST.finditer(html)]
        return [SeasonRef(num=nums[i], page_url="", post_id=posts[i]) for i in range(min(len(nums), len(posts)))]

    def find_decoder_script(self, html: str) -> Optional[str]:
        """L1402-1416: first script over 5000 chars that looks obfuscated."""
        for m in RX_SCRIPT.finditer(html):
            body = m.group(1)
            if len(body) > DECODER_MIN_LEN and DECODER_EXCLUDE not in body and (
                "!![]" in body or "function _0x" in body
            ):
                return body
        return None

    def extract_m3u8(self, captured: str) -> List[str]:
        """L1419-1424."""
        urls: List[str] = []
        for rx in (RX_M3U8_DATA_URL, RX_M3U8_VIDEO, RX_M3U8_LOADSOURCE):
            urls.extend(m.group(1) for m in rx.finditer(captured))
        return list(dict.fromkeys(urls))

    # -- network steps ---------------------------------------------------
    def describe(self, page_url: str) -> SeriesDescriptor:
        """L1255-1277."""
        html = self.fetcher.get(page_url, nav_headers())
        name = self.parse_name(html)
        seasons = self.parse_season_list(html)
        eps = self.parse_episode_links(html)
        has_seasons_in_url = "/seasons/" in page_url
        if (has_seasons_in_url and seasons) or len(seasons) > 1:
            kind = "seasons"
            host = host_of(page_url)
            seasons = [SeasonRef(num=s.num, page_url=f"https://{host}/", post_id=s.post_id) for s in seasons]
        elif eps:
            kind = "series"
            seasons = [SeasonRef(num=1, page_url=page_url)]
        else:
            kind = "movie"
            seasons = [SeasonRef(num=1, page_url=page_url)]
        self._t(f"describe: kind={kind} seasons={len(seasons)} eps={len(eps)} name={name[:40]!r}")
        return SeriesDescriptor(name=name, seasons=seasons, kind=kind)

    def load_season(self, season: SeasonRef) -> List[EpisodeRef]:
        """L1279-1293."""
        if season.post_id:
            host = host_of(season.page_url)
            html = self.fetcher.get(f"https://{host}/?p={season.post_id}", nav_headers())
            eps = self.parse_episode_links(html)
            return [EpisodeRef(season.num, i + 1, u) for i, u in enumerate(eps)]
        html = self.fetcher.get(season.page_url, nav_headers())
        eps = self.parse_episode_links(html)
        if eps:
            return [EpisodeRef(season.num, i + 1, u) for i, u in enumerate(eps)]
        return [EpisodeRef(season.num, 1, season.page_url)]

    def list_servers(self, ep: EpisodeRef) -> List[ServerOption]:
        """L1295-1305: the player iframes, labelled by host."""
        html = self.fetcher.get(ep.page_url, nav_headers())
        out = []
        for i, url in enumerate(self.parse_player_urls(html)):
            label = host_of(url) or f"Server {i + 1}"
            out.append(ServerOption(id=f"player:{i}", label=label))
        return out

    def decode_m3u8(self, player_html: str, player_url: str) -> List[str]:
        """L1402-1425: find the decoder, run it, collect the m3u8 URLs."""
        script = self.find_decoder_script(player_html)
        if script is None:
            self._t("decode: no decoder script matched the heuristic")
            return []
        if self.js is None:
            raise DecoderUnavailable(
                "the player page needs a JS decoder but no browser is attached; "
                "pass js=BrowserSolver(...) (see cf.execute_decoder)"
            )
        self._t(f"decode: running decoder script ({len(script)} chars) for {player_url}")
        captured = self.js.execute_decoder(script, player_url)
        if not captured:
            self._t("decode: decoder produced no captured output")
            return []
        urls = self.extract_m3u8(captured)
        self._t(f"decode: captured={len(captured)}B m3u8={len(urls)}")
        return urls

    def resolve_stream(self, ep: EpisodeRef, server_id: Optional[str] = None) -> Optional[StreamRef]:
        """L1307-1331."""
        try:
            html = self.fetcher.get(ep.page_url, nav_headers())
            player_urls = self.parse_player_urls(html)
            selected = None
            if server_id is not None:
                try:
                    index = int(server_id.replace("player:", ""))
                except ValueError:
                    index = -1
                if 0 <= index < len(player_urls):
                    selected = player_urls[index]
                else:
                    return None
            else:
                selected = player_urls[0] if player_urls else None
            first = selected if selected is not None else (None if server_id is not None else ep.page_url)
            if first is None:
                return None
            player_html = self.fetcher.get(first, nav_headers()) if player_urls else html
            urls = self.decode_m3u8(player_html, first)
            master = urls[0] if urls else None
            if not master:
                self._t("resolve: no master m3u8")
                return None
            return StreamRef(url=master, user_agent=UA, referer=first)
        except (ChallengeNeeded, ChallengeRecurred):
            raise
        except (HttpError, Exception) as exc:
            self._t(f"resolve failed: {type(exc).__name__}: {exc}")
            return None


class DecoderUnavailable(RuntimeError):
    """The page needs JS but no browser is attached."""


class LazyBrowser:
    """Starts the browser on first use; exposes the JsExecutor surface the extractor needs."""

    def __init__(self, jar: Any, user_agent: str = UA) -> None:
        self._jar = jar
        self._ua = user_agent
        self._solver = None
        self.notes: List[str] = []

    def solver(self):
        if self._solver is None:
            from .cf import BrowserSolver

            solver = BrowserSolver(jar=self._jar, user_agent=self._ua)
            solver.start()
            self._solver = solver
        return self._solver

    def execute_decoder(self, script: str, page_url: str) -> Optional[str]:
        return self.solver().execute_decoder(script, page_url)

    def load_page(self, url: str) -> Optional[str]:
        return self.solver().load_page(url)

    def close(self) -> None:
        if self._solver is not None:
            self._solver.close()
            self._solver = None


def make_runtime(allow_browser: bool = True) -> Dict[str, Any]:
    """Wire session -> fetcher -> extractor, with the browser created only when needed."""
    from .net import LatchStore, Session

    session = Session()
    latch = LatchStore()
    browser = LazyBrowser(session.jar) if allow_browser else None

    def on_challenge(url: str) -> bool:
        if browser is None:
            return False
        return browser.solver().solve(url)

    def load_page(url: str) -> Optional[str]:
        if browser is None:
            return None
        return browser.load_page(url)

    fetcher = Fetcher(session, on_challenge=on_challenge, load_page=load_page, latch=latch)
    extractor = FaselHD(fetcher, js=browser)
    return {"session": session, "fetcher": fetcher, "browser": browser, "extractor": extractor, "latch": latch}
