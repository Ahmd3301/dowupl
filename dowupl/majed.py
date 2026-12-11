"""Majed Koora: pure JSON + AES-GCM, no browser (dump L3324-3568).

Ported from ``MajedExtractor.kt``. The pieces that matter:

* ``KDF_PREFIX = "majed-player-stream-v1"``; the AES-256 key is
  ``SHA-256(prefix + "|" + token)`` and the AAD is the bare prefix (L3489-3495);
* the envelope is ``{v:"1", alg:"A256GCM", iv, tag, data}``, all base64url, and
  the tag is supplied separately (Java appends it because the JCE wants
  ``ciphertext||tag``; ``cryptography`` wants them separate, so we append it
  back for the AEAD call);
* the match list is a *same-day* schedule in Asia/Riyadh (L3404-3410), so a UTC
  runner between 21:00 and 24:00 UTC asks for the wrong day;
* the Kotlin falls back to "first match with a stream" when the id is not found
  (L3508-3510). That is a wrong-stream bug, so it is opt-in here.

Deliberate departures, all reported in the porting notes:

* the host is resolved at runtime (``resolver``) instead of the hardcoded
  ``majed-koora.live`` (L3360), which is now a parked domain;
* ``http()`` retries 429/5xx and network errors only, exactly like L3393-3401,
  but the ``timeoutSec`` parameter the Kotlin accepted and ignored (L3376) is
  actually applied here.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from curl_cffi import requests as creq
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .resolver import ResolvedHost, Resolver, majed_platform, riyadh_today

KDF_PREFIX = "majed-player-stream-v1"                      # L3362
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"   # L3363
)
PLAYER_ORIGIN = "https://player.majed-koora.live"          # L3361
STREAM_REFERER = "https://player.majed-koora.live/"        # L3562
TIMEOUT_S = 12
RETRIES = 4

_MK_RE = None


class MajedError(RuntimeError):
    """Any diagnosable failure in the Majed pipeline."""


def b64u_decode(value: str) -> bytes:
    """L3371-3374: repair padding, fold URL-safe alphabet, decode."""
    pad = "=" * ((4 - len(value) % 4) % 4)
    return base64.b64decode((value + pad).replace("-", "+").replace("_", "/"))


@dataclass
class ServerOption:
    id: str
    label: str


def decrypt_envelope(token: str, env: Dict[str, Any]) -> Dict[str, Any]:
    """Decrypt a ``stream.php`` envelope (L3489-3497).

    Key: ``SHA-256("majed-player-stream-v1|" + token)``.
    AAD: the bare prefix. Tag: supplied separately by the server, appended here
    only because the AEAD API wants ``ciphertext||tag`` in one buffer.
    """
    key = hashlib.sha256((KDF_PREFIX + "|" + token).encode()).digest()
    iv = b64u_decode(str(env["iv"]))
    data = b64u_decode(str(env["data"]))
    tag = b64u_decode(str(env["tag"]))
    try:
        plain = AESGCM(key).decrypt(iv, data + tag, KDF_PREFIX.encode())
    except Exception as exc:
        raise MajedError(
            f"AES-GCM decrypt failed ({type(exc).__name__}); envelope iv={len(iv)}B "
            f"tag={len(tag)}B ct={len(data)}B"
        ) from exc
    try:
        return json.loads(plain.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise MajedError(f"decrypted payload is not JSON: {exc}") from exc


@dataclass
class MajedStream:
    url: str
    user_agent: str
    referer: str
    channel_name: Optional[str]


@dataclass
class MajedResolution:
    stream: MajedStream
    servers: List[ServerOption]
    chosen: ServerOption
    match: Dict[str, Any]
    trace: List[str] = field(default_factory=list)


class MajedClient:
    """A small HTTP client mirroring ``http()`` (L3376-3402)."""

    def __init__(self, base_url: str, timeout_s: float = TIMEOUT_S, retries: int = RETRIES) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.retries = retries
        self.trace: List[str] = []
        self._session = creq.Session(impersonate="chrome")

    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    def http(self, url: str, headers: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
        hdrs: Dict[str, str] = {"User-Agent": UA, "Accept": "*/*", "Connection": "close"}
        if headers:
            hdrs.update(headers)
        last: Optional[str] = None
        for attempt in range(self.retries + 1):
            try:
                resp = self._session.get(
                    url,
                    headers=hdrs,
                    timeout=self.timeout_s,
                    allow_redirects=True,
                )
                body = resp.content.decode("utf-8", errors="replace") if resp.content else ""
                if resp.status_code == 429 or 500 <= resp.status_code <= 599:
                    last = f"HTTP {resp.status_code}"
                else:
                    self.trace.append(f"GET {url} -> {resp.status_code} ({len(body)}B)")
                    return int(resp.status_code), body
            except Exception as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < self.retries:
                delay = min(1.5 * (2 ** attempt), 8.0)
                self.trace.append(f"retry {attempt + 1}/{self.retries} after {delay:.1f}s ({last})")
                time.sleep(delay)
        raise MajedError(f"network error for {url} after {self.retries + 1} tries: {last}")

    # -- steps -----------------------------------------------------------
    def fetch_matches(self, date: str) -> List[Dict[str, Any]]:
        """L3431-3443."""
        url = f"{self.base_url}/api/matches?date={date}&scope=all&lang=ar"
        code, body = self.http(url, {"Accept": "application/json"})
        if code != 200:
            raise MajedError(f"matches endpoint returned HTTP {code}")
        try:
            data = json.loads(body)
        except Exception as exc:
            raise MajedError(f"matches payload is not JSON: {exc}") from exc
        payload: Any = data.get("data") if isinstance(data, dict) else data
        if payload is None:
            payload = data
        if isinstance(payload, dict):
            payload = payload.get("matches") or payload
        if not isinstance(payload, list):
            raise MajedError("unexpected matches payload shape")
        return [m for m in payload if isinstance(m, dict)]

    def extract_mk(self, watch_url: str) -> str:
        """L3419-3429: mk / key / m, from the query or the raw string."""
        parts = urlsplit(watch_url)
        query = parse_qs(parts.query)
        for key in ("mk", "key", "m"):
            values = query.get(key)
            if values and values[0]:
                return values[0]
        import re

        m = re.search(r"[?&](?:mk|key)=([A-Za-z0-9_\-]+)", watch_url)
        if m:
            return m.group(1)
        raise MajedError(f"no mk token in watch_url: {watch_url}")

    def fetch_watch_card(self, mk: str) -> Dict[str, Any]:
        """L3445-3452."""
        code, body = self.http(
            f"{self.base_url}/api/public/watch-card?key={mk}", {"Accept": "application/json"}
        )
        if code != 200:
            raise MajedError(f"watch-card HTTP {code}")
        try:
            data = json.loads(body)
        except Exception as exc:
            raise MajedError(f"watch-card payload is not JSON: {exc}") from exc
        if not data.get("success"):
            raise MajedError("watch-card not successful")
        watch = data.get("watch")
        if not isinstance(watch, dict):
            raise MajedError("watch-card has no watch object")
        return watch

    def fetch_player_token(self, player_url: str, referer: Optional[str]) -> str:
        """L3454-3465: the ``majed-player-authorization`` meta tag, either attribute order."""
        headers = {"Accept": "text/html,application/xhtml+xml,*/*"}
        if referer:
            headers["Referer"] = referer
        code, body = self.http(player_url, headers)
        if code != 200:
            raise MajedError(f"player page HTTP {code} (Referer required: {referer})")
        import re

        patterns = (
            r"""<meta[^>]+name=["']majed-player-authorization["'][^>]*content=["']([^"']+)["']""",
            r"""<meta[^>]+content=["']([^"']+)["'][^>]*name=["']majed-player-authorization["']""",
        )
        for pattern in patterns:
            m = re.search(pattern, body)
            if m:
                return m.group(1)
        raise MajedError("majed-player-authorization meta not found in player page")

    def stream_endpoint(self, player_url: Optional[str]) -> str:
        """L3468-3479: derive ``api/stream.php`` from the player URL's directory."""
        if not player_url:
            return f"{PLAYER_ORIGIN}/v2/api/stream.php"
        parts = urlsplit(player_url)
        path = parts.path if parts.path.endswith("/") else parts.path + "/"
        return f"{parts.scheme}://{parts.netloc}{path}api/stream.php"

    def fetch_stream_info(self, token: str, channel: str, player_url: Optional[str]) -> Dict[str, Any]:
        """L3467-3498: envelope validation and AES-256-GCM decryption."""
        endpoint = self.stream_endpoint(player_url)
        code, body = self.http(
            f"{endpoint}?id={channel}",
            {"X-Player-Authorization": token, "Accept": "application/json"},
        )
        if code != 200:
            raise MajedError(f"stream.php HTTP {code}: {body[:160]}")
        try:
            env = json.loads(body)
        except Exception as exc:
            raise MajedError(f"stream.php payload is not JSON: {exc}") from exc
        if not (
            env.get("v") == "1"
            and env.get("alg") == "A256GCM"
            and env.get("iv")
            and env.get("tag")
            and env.get("data")
        ):
            raise MajedError(f"unexpected stream envelope: {sorted(env.keys())}")
        key = hashlib.sha256((KDF_PREFIX + "|" + token).encode()).digest()
        iv = b64u_decode(env["iv"])
        data = b64u_decode(env["data"])
        tag = b64u_decode(env["tag"])
        self.trace.append(f"gcm: key=sha256(prefix|token) iv={len(iv)}B ct={len(data)}B tag={len(tag)}B")
        return decrypt_envelope(token, env)

    # -- full flow -------------------------------------------------------
    def resolve(
        self,
        match_id: Optional[str] = None,
        server_id: Optional[str] = None,
        preferred_server_label: Optional[str] = None,
        allow_first_match: bool = False,
        date: Optional[str] = None,
    ) -> MajedResolution:
        """L3500-3564, with the wrong-stream fallback made opt-in."""
        day = date or riyadh_today()
        matches = self.fetch_matches(day)
        if not matches:
            raise MajedError(f"no matches on {day} (Asia/Riyadh)")

        match: Optional[Dict[str, Any]] = None
        if match_id:
            match = next((m for m in matches if str(m.get("id")) == str(match_id)), None)
            if match is None and not allow_first_match:
                raise MajedError(
                    f"match id {match_id} not found on {day}; "
                    f"{len(matches)} matches listed (ids: {[m.get('id') for m in matches][:6]})"
                )
        if match is None:
            match = next((m for m in matches if str(m.get("watch_url") or "").strip()), None)
        if match is None:
            upcoming = [m for m in matches if m.get("state") == "upcoming"]
            raise MajedError(
                f"no match with a watch_url on {day}: {len(matches)} listed, "
                f"{len(upcoming)} upcoming. The watch link appears when the match goes live."
            )

        watch_url = str(match.get("watch_url") or "").strip()
        if not watch_url:
            raise MajedError(
                f"match {match.get('id')} has no stream yet "
                f"(state={match.get('state')!r}, watch_ready={match.get('watch_ready')!r}, "
                f"watch_available={match.get('watch_available')!r})"
            )
        self.trace.append(f"match {match.get('id')} watch_url host={urlsplit(watch_url).hostname}")

        mk = self.extract_mk(watch_url)
        watch = self.fetch_watch_card(mk)
        raw_servers = [s for s in (watch.get("servers") or []) if isinstance(s, dict)]
        enabled = [s for s in raw_servers if s.get("enabled", True)]
        if not enabled:
            raise MajedError("no enabled servers in watch-card")

        options: List[ServerOption] = []
        for idx, srv in enumerate(enabled):
            sid = str(srv.get("id") or f"srv_{idx}")
            name = str(srv.get("name") or f"Server {idx + 1}")
            quality = str(srv.get("quality") or "").strip()
            label = f"{name} ({quality})" if quality and quality != "تلقائي" and quality not in name else name
            options.append(ServerOption(id=sid, label=label))

        chosen_index = 0
        if server_id:
            found = next((i for i, s in enumerate(enabled) if str(s.get("id")) == str(server_id)), None)
            chosen_index = found if found is not None else 0
        elif preferred_server_label:
            found = next(
                (i for i, o in enumerate(options) if o.label.lower() == preferred_server_label.lower()), None
            )
            if found is not None:
                chosen_index = found
            else:
                default = next((i for i, s in enumerate(enabled) if s.get("is_default")), None)
                chosen_index = default if default is not None else 0
        else:
            default = next((i for i, s in enumerate(enabled) if s.get("is_default")), None)
            chosen_index = default if default is not None else 0

        srv = enabled[chosen_index]
        chosen = options[chosen_index]
        player_url = str(srv.get("url") or "")
        if not player_url:
            raise MajedError(f"server {chosen.label!r} has no url")

        query = parse_qs(urlsplit(player_url).query)
        channel = None
        for key in ("channel", "id"):
            values = query.get(key)
            if values and values[0]:
                channel = values[0]
                break
        if not channel:
            raise MajedError("no channel in player url")

        watch_parts = urlsplit(watch_url)
        referer = f"{watch_parts.scheme}://{watch_parts.netloc}/"
        token = self.fetch_player_token(player_url, referer)
        self.trace.append(f"token acquired ({len(token)} chars) channel={channel}")
        info = self.fetch_stream_info(token, channel, player_url)

        url = str(info.get("url") or "")
        if not url:
            raise MajedError("decrypted payload has no url")
        channel_obj = info.get("channel") if isinstance(info.get("channel"), dict) else {}
        channel_name = (channel_obj.get("name") or None) if channel_obj else None
        self.trace.append(f"decrypted url host={urlsplit(url).hostname}")

        return MajedResolution(
            stream=MajedStream(url=url, user_agent=UA, referer=STREAM_REFERER, channel_name=channel_name),
            servers=options,
            chosen=chosen,
            match=match,
            trace=list(self.trace),
        )


def resolve_match(
    match_id: Optional[str] = None,
    *,
    server_id: Optional[str] = None,
    preferred_server_label: Optional[str] = None,
    allow_first_match: bool = False,
    date: Optional[str] = None,
    cache_path: Optional[str] = None,
    force_resolve_host: bool = False,
) -> MajedResolution:
    """Resolve one match end to end, resolving the host first."""
    resolver = Resolver(cache_path=cache_path)
    try:
        host: ResolvedHost = resolver.resolve(majed_platform(), force=force_resolve_host)
    finally:
        resolver.session.close()
    client = MajedClient(host.base_url)
    try:
        return client.resolve(
            match_id=match_id,
            server_id=server_id,
            preferred_server_label=preferred_server_label,
            allow_first_match=allow_first_match,
            date=date,
        )
    finally:
        client.close()
