"""fasselhd.com: the unguarded FaselHD property, as its own adapter.

This site is **not** the `faselhd_2020` WordPress theme the Kotlin extractor was
written for. It is a single-page shell (one ~83KB inline script) over a JSON
backend, so it needs its own mapping rather than the FaselHD selectors.

Discovered by reading the shipped JavaScript on 2026-12-11:

    listing (series)  GET https://fasselhd.com/page/series/GetSerieAll.php?All=yes
    listing (movies)  GET https://fasselhd.com/page/movies/GetmovieAll.php?All=yes
    search            GET https://fasselhd.com/page/scriptApi.php?query=<q>&page=1
    detail (series)   https://fasselhd.com/page/serie/<id>/<slug>/
    detail (movie)    https://fasselhd.com/page/movie/<id>/<slug>/

All three JSON endpoints are thin proxies over an upstream panel
(`https://flech.tn/panel/public/api/networks/media/show/...`). On 2026-12-11 that
upstream returned 404 for every call, so the site serves page shells with no
content and its own JSON says so:

    {"error":true,"message":"Impossible de se connecter a l'API: ..."}
    {"error":true,"message":"L'API a retourne une erreur (code 404)"}

The adapter therefore treats a JSON body with ``error: true`` as a first-class,
named failure (``UpstreamDown``) instead of an empty list. That distinction is
what stops a dead backend from looking like "no results" and is the same class
of mistake the porting spec flagged for the other platforms.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from .net import HttpError, Session

BASE = "https://fasselhd.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

LISTING = {
    "series": "/page/series/GetSerieAll.php?All=yes",
    "movies": "/page/movies/GetmovieAll.php?All=yes",
}
SEARCH = "/page/scriptApi.php?query={query}&page={page}"
DETAIL = {
    "series": "/page/serie/{id}/{slug}/",
    "movie": "/page/movie/{id}/{slug}/",
}


class UpstreamDown(RuntimeError):
    """The site's own JSON reported that its backend failed."""

    def __init__(self, message: str, endpoint: str) -> None:
        super().__init__(f"fasselhd.com backend error at {endpoint}: {message}")
        self.message = message
        self.endpoint = endpoint


def headers(referer: str = BASE + "/") -> Dict[str, str]:
    return {
        "User-Agent": UA,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "ar-EG,ar;q=0.9,en-US;q=0.8,en;q=0.7",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": referer,
    }


@dataclass
class Item:
    id: str
    title: str
    kind: str
    slug: str = ""
    poster: Optional[str] = None
    year: Optional[str] = None

    def url(self) -> str:
        return BASE + DETAIL[self.kind].format(id=self.id, slug=quote(self.slug or str(self.id)))


def _raise_if_error(payload: Any, endpoint: str) -> Any:
    if isinstance(payload, dict) and payload.get("error"):
        raise UpstreamDown(str(payload.get("message") or "unknown error"), endpoint)
    return payload


def _items_from(payload: Any, kind: str) -> List[Item]:
    """The listing shape is not pinned down: accept a list, or a dict with a list."""
    rows: Any = payload
    if isinstance(payload, dict):
        for key in ("data", "results", "items", kind, "media"):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
    if not isinstance(rows, list):
        return []
    out: List[Item] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = row.get("id") or row.get("ID") or row.get("media_id")
        if rid is None:
            continue
        title = row.get("title") or row.get("name") or row.get("ar_title") or ""
        slug = row.get("slug") or row.get("url") or ""
        if isinstance(slug, str) and slug.startswith("http"):
            slug = slug.rstrip("/").rsplit("/", 1)[-1]
        out.append(
            Item(
                id=str(rid),
                title=str(title),
                kind=kind,
                slug=str(slug),
                poster=row.get("poster_path") or row.get("poster"),
                year=str(row.get("year") or row.get("release_date") or "") or None,
            )
        )
    return out


class FasselhdAlt:
    """Listing, search and detail against fasselhd.com's JSON layer."""

    def __init__(self, session: Optional[Session] = None) -> None:
        self.session = session if session is not None else Session()
        self.trace: List[str] = []

    def _get_json(self, path: str, referer: str = BASE + "/") -> Any:
        url = path if path.startswith("http") else BASE + path
        resp = self.session.get(url, headers=headers(referer))
        self.trace.append(f"GET {url} -> {resp.status}")
        if not (200 <= resp.status <= 299):
            raise HttpError(resp.status, url, resp.body)
        try:
            payload = json.loads(resp.body)
        except Exception as exc:
            raise UpstreamDown(f"response is not JSON ({exc})", url) from exc
        return _raise_if_error(payload, url)

    def listing(self, kind: str) -> List[Item]:
        path = LISTING.get(kind)
        if not path:
            raise ValueError(f"unknown listing kind {kind!r}")
        payload = self._get_json(path, referer=BASE + f"/page/{kind}/")
        items = _items_from(payload, kind)
        self.trace.append(f"listing {kind}: {len(items)} items")
        return items

    def search(self, query: str, page: int = 1) -> List[Item]:
        path = SEARCH.format(query=quote(query), page=page)
        payload = self._get_json(path)
        items = _items_from(payload, "movies") + _items_from(payload, "series")
        self.trace.append(f"search {query!r}: {len(items)} items")
        return items

    def detail_html(self, item: Item) -> str:
        url = item.url()
        resp = self.session.get(url, headers=headers(BASE + "/"))
        self.trace.append(f"GET {url} -> {resp.status} ({len(resp.body)}B)")
        if not (200 <= resp.status <= 299):
            raise HttpError(resp.status, url, resp.body)
        return resp.body

    def probe(self) -> Dict[str, Any]:
        """Report which endpoints answer with data, for the build-order decision."""
        out: Dict[str, Any] = {"base": BASE, "endpoints": []}
        for kind in ("series", "movies"):
            entry: Dict[str, Any] = {"endpoint": LISTING[kind], "kind": kind}
            try:
                items = self.listing(kind)
                entry.update({"ok": True, "items": len(items), "sample": [i.title for i in items[:3]]})
            except UpstreamDown as exc:
                entry.update({"ok": False, "error": "upstream", "message": exc.message[:160]})
            except Exception as exc:
                entry.update({"ok": False, "error": type(exc).__name__, "message": str(exc)[:160]})
            out["endpoints"].append(entry)
        entry = {"endpoint": SEARCH.format(query="berlin", page=1), "kind": "search"}
        try:
            items = self.search("berlin")
            entry.update({"ok": True, "items": len(items)})
        except UpstreamDown as exc:
            entry.update({"ok": False, "error": "upstream", "message": exc.message[:160]})
        except Exception as exc:
            entry.update({"ok": False, "error": type(exc).__name__, "message": str(exc)[:160]})
        out["endpoints"].append(entry)
        out["trace"] = self.trace
        return out
