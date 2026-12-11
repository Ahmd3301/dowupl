"""Host resolution for the platforms whose domains rotate.

The Android app hardcodes hosts (``topcinema.io`` at L1447, ``majed-koora.live``
at L3360, ``krmzy.org`` at L3311). Those rot: by the time of the port
``majed-koora.live`` is a dead Namecheap parking page and the live host is
``majed-koora.site``. This module replaces a hardcoded host with a resolved one:

1. walk a platform's seed list;
2. follow the redirect chain to the canonical host (manual hops, like the app);
3. prove the body is real content and not a parking page or ad interstitial, by
   asking the platform's own API for something only the real site can answer;
4. cache the winner with a TTL;
5. fall back to the platform's Telegram channel when every seed fails.

Nothing here guesses a host: a seed that cannot prove itself is rejected.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .net import HttpResp, Session, host_of, normalize_host

DEFAULT_TTL_S = 6 * 3600
MAX_REDIRECT_HOPS = 6

PARKING_MARKERS = (
    "namecheap",
    "this domain is for sale",
    "buy this domain",
    "domain is parked",
    "parked domain",
    "sedoparking",
    "afternic",
    "hugedomains",
    "domain has expired",
    "renew your domain",
    "make an offer on this domain",
    "this domain may be for sale",
)

RIYADH = timezone(timedelta(hours=3))


class ResolverError(RuntimeError):
    """No seed for this platform proved itself usable."""


def riyadh_today(now: Optional[datetime] = None) -> str:
    """The date the Majed API wants (L3404-3410), computed in Asia/Riyadh."""
    moment = now.astimezone(RIYADH) if now is not None else datetime.now(RIYADH)
    return moment.strftime("%Y-%m-%d")


def looks_like_parking(html: str) -> Optional[str]:
    low = (html or "").lower()
    for marker in PARKING_MARKERS:
        if marker in low:
            return marker
    return None


@dataclass
class ProbeResult:
    ok: bool
    reason: str
    payload: Any = None


@dataclass
class Platform:
    name: str
    seeds: List[str]
    probe_path: str
    validator: Callable[[HttpResp], ProbeResult]
    ttl_s: float = DEFAULT_TTL_S
    telegram_channel: Optional[str] = None
    probe_headers: Dict[str, str] = field(default_factory=lambda: {"Accept": "application/json"})
    notes: List[str] = field(default_factory=list)


@dataclass
class ResolvedHost:
    platform: str
    base_url: str
    host: str
    redirect_chain: List[str]
    validated_at: float
    expires_at: float
    evidence: str

    def expired(self, now: Optional[float] = None) -> bool:
        return (now if now is not None else time.time()) > self.expires_at

    def as_dict(self) -> Dict[str, Any]:
        return {
            "platform": self.platform,
            "base_url": self.base_url,
            "host": self.host,
            "redirect_chain": self.redirect_chain,
            "validated_at": self.validated_at,
            "expires_at": self.expires_at,
            "evidence": self.evidence,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ResolvedHost":
        return cls(
            platform=data["platform"],
            base_url=data["base_url"],
            host=data["host"],
            redirect_chain=list(data.get("redirect_chain") or []),
            validated_at=float(data.get("validated_at") or 0),
            expires_at=float(data.get("expires_at") or 0),
            evidence=str(data.get("evidence") or ""),
        )


def validate_majed_api(resp: HttpResp) -> ProbeResult:
    """A Majed host is real when its matches API answers with the expected shape."""
    if resp.status != 200:
        return ProbeResult(False, f"HTTP {resp.status}")
    parking = looks_like_parking(resp.body)
    if parking:
        return ProbeResult(False, f"parking marker: {parking!r}")
    try:
        data = json.loads(resp.body)
    except Exception:
        return ProbeResult(False, "probe body is not JSON")
    if not isinstance(data, dict):
        return ProbeResult(False, "probe JSON is not an object")
    if data.get("success") is not True:
        return ProbeResult(False, f"success={data.get('success')!r}")
    matches = data.get("matches")
    if not isinstance(matches, list):
        return ProbeResult(False, "no matches array")
    counts = data.get("counts") or {}
    return ProbeResult(
        True,
        f"matches={len(matches)} counts={counts} date={data.get('date')}",
        payload=data,
    )


def majed_platform(telegram_channel: Optional[str] = None) -> Platform:
    return Platform(
        name="majed",
        seeds=[
            "majed-koora.site",   # verified live at the time of the port
            "majed-koora.live",   # the host hardcoded in the Kotlin (L3360), now parked
            "majed-koora.com",
        ],
        probe_path="/api/matches?date={date}&scope=all&lang=ar",
        validator=validate_majed_api,
        telegram_channel=telegram_channel,
    )


class Resolver:
    """Resolve and cache a platform's canonical base URL."""

    def __init__(self, session: Optional[Session] = None, cache_path: Optional[str] = None) -> None:
        self.session = session if session is not None else Session()
        self.cache_path = cache_path
        self._cache: Dict[str, ResolvedHost] = {}
        if cache_path:
            self._load()

    # -- persistence -----------------------------------------------------
    def _load(self) -> None:
        try:
            with open(self.cache_path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (FileNotFoundError, json.JSONDecodeError):
            return
        for name, entry in (raw.get("platforms") or {}).items():
            try:
                self._cache[name] = ResolvedHost.from_dict(entry)
            except Exception:
                continue

    def save(self) -> None:
        if not self.cache_path:
            return
        payload = {"platforms": {k: v.as_dict() for k, v in self._cache.items()}}
        with open(self.cache_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)

    # -- resolution ------------------------------------------------------
    def resolve(self, platform: Platform, force: bool = False) -> ResolvedHost:
        cached = self._cache.get(platform.name)
        if cached and not force and not cached.expired():
            return cached

        attempts: List[str] = []
        for seed in platform.seeds:
            host = normalize_host(seed)
            if not host:
                continue
            chain = self._follow_chain(f"https://{host}/")
            final_host = host_of(chain[-1]) if chain else None
            if not final_host:
                attempts.append(f"{host}: no final host")
                continue
            if final_host != host:
                attempts.append(f"{host}: redirected to {final_host}")
            base = f"https://{final_host}"
            probe_url = base + platform.probe_path.format(date=riyadh_today())
            try:
                resp = self.session.get(probe_url, headers=dict(platform.probe_headers))
            except Exception as exc:
                attempts.append(f"{final_host}: probe failed ({exc})")
                continue
            verdict = platform.validator(resp)
            if not verdict.ok:
                attempts.append(f"{final_host}: {verdict.reason}")
                continue
            now = time.time()
            resolved = ResolvedHost(
                platform=platform.name,
                base_url=base,
                host=final_host,
                redirect_chain=chain,
                validated_at=now,
                expires_at=now + platform.ttl_s,
                evidence=verdict.reason,
            )
            self._cache[platform.name] = resolved
            self.save()
            return resolved

        return self._telegram_fallback(platform, attempts)

    def _follow_chain(self, url: str) -> List[str]:
        chain = [url]
        current = url
        for _ in range(MAX_REDIRECT_HOPS):
            try:
                resp = self.session.get(current, headers={"Accept": "text/html,*/*"})
            except Exception:
                break
            if resp.location:
                chain.append(resp.location)
                current = resp.location
                continue
            break
        return chain

    def _telegram_fallback(self, platform: Platform, attempts: List[str]) -> ResolvedHost:
        """Last resort: the platform's Telegram channel is the source of truth.

        A channel post is not machine-readable without API credentials, so this
        raises unless a caller supplies a fetcher. It exists so the failure is
        explicit and the attempts are visible, instead of a silent stale host.
        """
        detail = "; ".join(attempts) or "no seeds configured"
        channel = platform.telegram_channel or "(not configured)"
        raise ResolverError(
            f"could not resolve a live host for {platform.name!r}. "
            f"Attempts: {detail}. "
            f"Telegram fallback channel: {channel} (no channel reader configured)."
        )

    def forget(self, platform_name: str) -> None:
        self._cache.pop(platform_name, None)
        self.save()


FASELHD_THEME_MARKERS = ("faselhd_2020", "faselhdcdn.com")


def validate_faselhd_home(resp: HttpResp) -> ProbeResult:
    """A FaselHD host is real when its homepage is the faselhd_2020 WordPress theme.

    The marker check is what separates faselhd.cc from fasselhd.com: the latter
    answers 200 with full content but is a different site entirely (different
    template, ``/page/...`` paths), so its HTML would not satisfy one selector
    this extractor uses.
    """
    if resp.status != 200:
        return ProbeResult(False, f"HTTP {resp.status}")
    parking = looks_like_parking(resp.body)
    if parking:
        return ProbeResult(False, f"parking marker: {parking!r}")
    hits = [m for m in FASELHD_THEME_MARKERS if m in resp.body]
    if not hits:
        return ProbeResult(False, "no faselhd_2020 theme markers (different site?)")
    nav = [p for p in ("/movies", "/series", "/asian-series", "/most_recent") if f'"{p}"' in resp.body]
    return ProbeResult(True, f"theme={hits} nav={nav} len={len(resp.body)}")


def faselhd_platform(telegram_channel: Optional[str] = None) -> Platform:
    return Platform(
        name="faselhd",
        seeds=[
            "www.faselhd.cc",   # primary: the host the user named
            "faselhd.cc",
            "fasselhd.com",     # different site; kept only so the rejection is explicit
        ],
        probe_path="/",
        probe_headers={"Accept": "text/html,application/xhtml+xml,*/*", "Accept-Language": "ar-EG,ar;q=0.9"},
        validator=validate_faselhd_home,
        telegram_channel=telegram_channel,
    )


def probe_content_gate(session: Session, base_url: str, paths=("/movies/", "/series/")) -> List[Dict[str, Any]]:
    """Report what each content path does for this IP: status, cf-mitigated, body size."""
    out: List[Dict[str, Any]] = []
    for path in paths:
        url = base_url.rstrip("/") + path
        try:
            resp = session.get(url, headers={"Accept": "text/html,*/*", "Accept-Language": "ar-EG,ar;q=0.9"})
        except Exception as exc:
            out.append({"path": path, "error": f"{type(exc).__name__}: {exc}"})
            continue
        challenge = any(p in resp.body for p in ("Just a moment", "Enable JavaScript and cookies to continue"))
        out.append(
            {
                "path": path,
                "status": resp.status,
                "cf_mitigated": bool(resp.headers.get("cf-mitigated")),
                "server": resp.server,
                "bytes": len(resp.body),
                "challenge_body": challenge,
            }
        )
    return out


def resolve_majed(session: Optional[Session] = None, cache_path: Optional[str] = None, force: bool = False) -> ResolvedHost:
    resolver = Resolver(session=session, cache_path=cache_path)
    return resolver.resolve(majed_platform(), force=force)
