"""Playability checks: does the URL a platform hands back actually serve media?

The extractors stop at a master playlist URL. This module answers the next
question honestly, in layers, so a failure names its step:

1. HTTP: is the master reachable with the headers we would send (UA + Referer)?
2. Manifest: does it start with ``#EXTM3U``, and is it a master (``#EXT-X-STREAM-INF``)
   or a media playlist (``#EXTINF``)?
3. Variant: if it is a master, is the chosen variant reachable?
4. Segment: is the first segment fetchable and non-trivial in size?
5. ffprobe (optional): what does the decoder actually see?

Every step records what it observed. A URL is only reported "playable" when a
segment body came back; ffprobe output is extra evidence, not the gate.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from curl_cffi import requests as creq

DEFAULT_TIMEOUT = 25.0


@dataclass
class StepResult:
    name: str
    ok: bool
    detail: str
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ProbeReport:
    url: str
    steps: List[StepResult] = field(default_factory=list)
    playable: bool = False
    stream_url: Optional[str] = None

    def add(self, step: StepResult) -> StepResult:
        self.steps.append(step)
        return step

    def as_dict(self) -> Dict[str, Any]:
        return {
            "url": self.url,
            "playable": self.playable,
            "stream_url": self.stream_url,
            "steps": [
                {"name": s.name, "ok": s.ok, "detail": s.detail, "data": s.data} for s in self.steps
            ],
        }


def _headers(user_agent: Optional[str], referer: Optional[str]) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    if user_agent:
        headers["User-Agent"] = user_agent
    if referer:
        headers["Referer"] = referer
    return headers


def parse_master(text: str) -> Tuple[List[Dict[str, Any]], int]:
    """Return (variants, media_segment_count) for a playlist body."""
    variants: List[Dict[str, Any]] = []
    segments = 0
    lines = [ln.strip() for ln in text.splitlines()]
    pending: Optional[Dict[str, Any]] = None
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF"):
            pending = {"attrs": line, "uri": None}
            for part in line.split(":", 1)[1].split(",") if ":" in line else []:
                if "=" not in part:
                    continue
                k, v = part.split("=", 1)
                k = k.strip().upper()
                if k == "BANDWIDTH":
                    pending["bandwidth"] = int(v.strip() or 0)
                elif k == "RESOLUTION":
                    pending["resolution"] = v.strip()
        elif line.startswith("#EXTINF"):
            segments += 1
        elif line and not line.startswith("#") and pending is not None:
            pending["uri"] = line
            variants.append(pending)
            pending = None
    return variants, segments


def probe_stream(
    url: str,
    user_agent: Optional[str] = None,
    referer: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT,
    ffprobe: bool = True,
    ffprobe_path: str = "ffprobe",
    session: Optional[creq.Session] = None,
) -> ProbeReport:
    report = ProbeReport(url=url)
    own = session is None
    sess = session or creq.Session(impersonate="chrome")
    headers = _headers(user_agent, referer)
    try:
        # 1. master
        try:
            resp = sess.get(url, headers=headers, timeout=timeout, allow_redirects=True)
            body = resp.content.decode("utf-8", errors="replace") if resp.content else ""
        except Exception as exc:
            report.add(StepResult("master-http", False, f"{type(exc).__name__}: {exc}"))
            return report
        ctype = resp.headers.get("content-type", "")
        is_m3u8 = body.lstrip().startswith("#EXTM3U")
        report.add(
            StepResult(
                "master-http",
                resp.status_code == 200,
                f"HTTP {resp.status_code}, {len(body)}B, content-type={ctype!r}, m3u8={is_m3u8}",
                {"status": resp.status_code, "bytes": len(body), "content_type": ctype},
            )
        )
        if resp.status_code != 200:
            return report
        if not is_m3u8:
            report.add(StepResult("manifest", False, f"body does not start with #EXTM3U: {body[:120]!r}"))
            return report

        variants, segments = parse_master(body)
        report.add(
            StepResult(
                "manifest",
                True,
                f"variants={len(variants)} media-segments={segments}",
                {"variants": variants[:8], "segments": segments},
            )
        )

        # 2. pick a variant (highest bandwidth) or use the media playlist itself
        media_url = url
        if variants:
            best = max(variants, key=lambda v: v.get("bandwidth") or 0)
            media_url = urljoin(url, best.get("uri") or "")
            try:
                vresp = sess.get(media_url, headers=headers, timeout=timeout, allow_redirects=True)
                vbody = vresp.content.decode("utf-8", errors="replace") if vresp.content else ""
                _, vsegments = parse_master(vbody)
                ok = vresp.status_code == 200 and vbody.lstrip().startswith("#EXTM3U")
                report.add(
                    StepResult(
                        "variant-http",
                        ok,
                        f"HTTP {vresp.status_code}, {len(vbody)}B, segments={vsegments}, "
                        f"bw={best.get('bandwidth')} res={best.get('resolution')}",
                        {"status": vresp.status_code, "segments": vsegments, "url": media_url},
                    )
                )
                if not ok:
                    return report
                body = vbody
                segments = vsegments
            except Exception as exc:
                report.add(StepResult("variant-http", False, f"{type(exc).__name__}: {exc}"))
                return report

        # 3. first segment
        seg_uri = None
        for line in body.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                seg_uri = line
                break
        if not seg_uri:
            report.add(StepResult("segment", False, "no segment URI in the media playlist"))
            return report
        seg_url = urljoin(media_url, seg_uri)
        try:
            sresp = sess.get(seg_url, headers=headers, timeout=timeout, allow_redirects=True)
            nbytes = len(sresp.content or b"")
            ok = sresp.status_code == 200 and nbytes > 1000
            report.add(
                StepResult(
                    "segment",
                    ok,
                    f"HTTP {sresp.status_code}, {nbytes}B from {seg_url.split('?')[0]}",
                    {"status": sresp.status_code, "bytes": nbytes},
                )
            )
            report.playable = ok
            report.stream_url = media_url
        except Exception as exc:
            report.add(StepResult("segment", False, f"{type(exc).__name__}: {exc}"))
            return report

        # 4. ffprobe, best effort
        if ffprobe and report.playable:
            report.add(_ffprobe_step(media_url, headers, ffprobe_path))
        return report
    finally:
        if own:
            try:
                sess.close()
            except Exception:
                pass


def _ffprobe_step(url: str, headers: Dict[str, str], ffprobe_path: str) -> StepResult:
    hdr_arg = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    cmd = [
        ffprobe_path,
        "-hide_banner",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        "-analyzeduration",
        "4000000",
        "-probesize",
        "1000000",
        "-rw_timeout",
        "20000000",
    ]
    if hdr_arg:
        cmd += ["-headers", hdr_arg]
    cmd += ["-i", url]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=40, text=True)
    except FileNotFoundError:
        return StepResult("ffprobe", False, f"{ffprobe_path} not found")
    except subprocess.TimeoutExpired:
        return StepResult("ffprobe", False, "ffprobe timed out after 40s (normal for a live edge)")
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        return StepResult("ffprobe", False, err[-1][:300] if err else f"exit {proc.returncode}")
    try:
        data = json.loads(proc.stdout or "{}")
    except Exception:
        return StepResult("ffprobe", False, "ffprobe output was not JSON")
    streams = data.get("streams") or []
    summary = []
    for s in streams:
        if s.get("codec_type") == "video":
            summary.append(
                f"video {s.get('codec_name')} {s.get('width')}x{s.get('height')} {s.get('avg_frame_rate')}"
            )
        elif s.get("codec_type") == "audio":
            summary.append(f"audio {s.get('codec_name')} {s.get('sample_rate')}Hz ch={s.get('channels')}")
    fmt = data.get("format") or {}
    detail = "; ".join(summary) or "no streams reported"
    if fmt.get("duration"):
        detail += f"; duration={fmt.get('duration')}s"
    return StepResult("ffprobe", bool(summary), detail, {"format": fmt.get("format_name")})
