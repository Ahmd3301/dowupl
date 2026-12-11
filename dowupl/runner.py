"""The Action body: download with progress, split if needed, upload through tdlight.

Everything here posts to the Worker's /action endpoint, which owns the Telegram
message. Nothing prints a token, a stream URL or a file path.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from .fetch import FetchError, NotSupported, pick_variant, platform_for
from .krmzy import Krmzy, KrmzyError, KrmzySession

UPLOAD_CAP = 2000 * 1024 * 1024  # 2 GB, Telegram's per-file cap on a local server


# ---------------------------------------------------------------- reporting
class Reporter:
    """Posts progress to the Worker. Never raises: a failed post must not kill a job."""

    def __init__(self, worker_url: str, secret: str, job_id: str, user_id: str) -> None:
        self.url = worker_url.rstrip("/") + "/action"
        self.secret = secret
        self.job_id = job_id
        self.user_id = user_id
        self.last_pct = -1

    def post(self, state: str, patch: Optional[Dict[str, Any]] = None) -> None:
        body = json.dumps(
            {"job_id": self.job_id, "user_id": int(self.user_id), "state": state, "patch": patch or {}}
        ).encode()
        req = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={
                "content-type": "application/json",
                "x-dowupl-action-secret": self.secret,
                # Cloudflare blocks the default Python-urllib agent (error 1010).
                "user-agent": "dowupl-runner/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                r.read()
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode()[:200]
            except Exception:
                pass
            print(f"progress post failed: HTTP {exc.code} {body}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - progress posts are best effort
            print(f"progress post failed: {type(exc).__name__}", file=sys.stderr)

    def progress(self, state: str, pct: float, **extra: Any) -> None:
        """Edit only when the whole percent actually changed."""
        whole = int(pct)
        if whole == self.last_pct:
            return
        self.last_pct = whole
        self.post(state, {"progress": {"pct": whole, **extra}})


# ---------------------------------------------------------------- download
def _resolve(url: str, quality: str):
    platform = platform_for(url)
    if platform != "krmzy":
        raise NotSupported(f"{platform}: no download path is wired up yet")
    session = KrmzySession()
    ext = Krmzy(session)
    resolved = ext.resolve(url)
    chosen = pick_variant(resolved.variants, quality)
    duration = resolved.duration
    if not duration:
        try:
            duration = ext.variant_duration(chosen.url, resolved.server.referer)
        except Exception:
            duration = None
    try:
        title = ext.series_name(url)
    except Exception:
        title = "DowUpl"
    return session, resolved, chosen, duration, title


def download(
    url: str,
    quality: str,
    out_path: str,
    ffmpeg: str,
    reporter: Reporter,
    interval_s: int = 5,
) -> Dict[str, Any]:
    session, resolved, chosen, duration, title = _resolve(url, quality)
    try:
        headers = f"User-Agent: {__import__('dowupl.krmzy', fromlist=['UA']).UA}\r\nReferer: {resolved.server.referer}\r\n"
        cmd = [
            ffmpeg, "-y", "-loglevel", "error", "-nostats",
            "-headers", headers, "-i", chosen.url,
            "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart",
            "-progress", "pipe:1", out_path,
        ]
        started = time.time()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        last_post = 0.0
        total_size = 0
        prev_size = 0
        prev_t = started
        speed_bps = None
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if line.startswith("total_size="):
                try:
                    total_size = int(line.split("=", 1)[1])
                except ValueError:
                    pass
            elif line.startswith("speed="):
                pass  # ffmpeg reports a multiplier here, not bytes; speed is measured below
            elif line.startswith("out_time_us=") and duration:
                try:
                    done = int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                pct = min(100.0, done / duration * 100.0)
                now = time.time()
                if now - last_post >= interval_s:
                    last_post = now
                    dt = max(1e-6, now - prev_t)
                    if total_size and prev_size:
                        speed_bps = int((total_size - prev_size) / dt)
                    prev_size, prev_t = total_size or prev_size, now
                    eta = int((duration - done) / max(1e-9, (done / max(1e-9, now - started)))) if done else None
                    reporter.progress(
                        "downloading",
                        pct,
                        size=total_size,
                        speed=speed_bps,
                        eta=eta,
                    )
        proc.wait(timeout=60)
        elapsed = round(time.time() - started, 1)
        err = (proc.stderr.read() or "").strip().splitlines()[-4:] if proc.stderr else []
        if proc.returncode != 0:
            print("ffmpeg: " + " | ".join(err), file=sys.stderr)
    finally:
        session.close()

    size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
    probe = _ffprobe(out_path, ffmpeg)
    return {
        "ok": proc.returncode == 0 and size > 0,
        "path": out_path,
        "bytes": size,
        "elapsed_s": elapsed,
        "height": chosen.height,
        "title": title,
        "duration_s": duration,
        "ffprobe": probe,
        "stderr_tail": err,
    }


def _speed_bps(speed: str) -> Optional[int]:
    m = re.match(r"([\d.]+)([kKmM]?)bits/s", speed.strip())
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit == "k":
        val *= 1000
    elif unit == "m":
        val *= 1_000_000
    return int(val)


def _ffprobe(path: str, ffmpeg: str) -> Dict[str, Any]:
    ffprobe = os.path.join(os.path.dirname(ffmpeg), "ffprobe") if os.path.dirname(ffmpeg) else "ffprobe"
    if not os.path.exists(ffprobe):
        ffprobe = "ffprobe"
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=120,
        ).stdout
        data = json.loads(out or "{}")
    except Exception:
        return {}
    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    return {
        "duration_s": float(fmt.get("duration") or 0),
        "bit_rate": int(fmt.get("bit_rate") or 0),
        "video": {"codec": video.get("codec_name"), "width": video.get("width"), "height": video.get("height")},
        "audio": {"codec": audio.get("codec_name"), "channels": audio.get("channels")},
    }


# ---------------------------------------------------------------- split
def plan_parts(size: int, duration: float) -> List[Dict[str, float]]:
    """Split by time, not bytes: each part must be independently playable."""
    if size <= UPLOAD_CAP or not duration:
        return [{"index": 1, "start": 0.0, "length": duration or 0.0}]
    count = int(size // UPLOAD_CAP) + 1
    while count * UPLOAD_CAP < size:
        count += 1
    seg = duration / count
    return [{"index": i + 1, "start": round(i * seg, 3), "length": round(seg, 3)} for i in range(count)]


def split_file(path: str, parts: List[Dict[str, float]], out_dir: str, ffmpeg: str) -> List[str]:
    if len(parts) == 1:
        return [path]
    made: List[str] = []
    stem = os.path.splitext(os.path.basename(path))[0]
    for part in parts:
        out = os.path.join(out_dir, f"{stem}-part{part['index']:02d}.mp4")
        cmd = [
            ffmpeg, "-y", "-loglevel", "error", "-nostats",
            "-ss", str(part["start"]), "-i", path, "-t", str(part["length"]),
            "-c", "copy", "-movflags", "+faststart", out,
        ]
        subprocess.run(cmd, check=False, capture_output=True, text=True)
        if os.path.exists(out) and os.path.getsize(out) > 0:
            made.append(out)
    return made


# ---------------------------------------------------------------- upload
def upload(
    parts: List[str],
    chat_id: str,
    title: str,
    token: str,
    reporter: Reporter,
    base_url: str = "http://127.0.0.1:8081",
    interval_s: int = 5,
) -> List[Dict[str, Any]]:
    results = []
    total = len(parts)
    for i, path in enumerate(parts, start=1):
        caption = title if total == 1 else f"{title} — جزء {i} من {total}"
        cmd = [
            "curl", "-s", "--max-time", "1800", "--progress-bar",
            "-F", f"chat_id={chat_id}",
            "-F", f"video=@{path}",
            "-F", f"caption={caption}",
            "-F", "supports_streaming=true",
            f"{base_url}/bot{token}/sendVideo",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        last_post = 0.0
        # curl writes the progress meter to stderr; read it for a percentage.
        buf = ""
        while True:
            chunk = proc.stderr.read(1)
            if not chunk:
                break
            buf += chunk
            if chunk in "\r\n":
                m = re.search(r"(\d{1,3}(?:\.\d)?)%", buf)
                if m:
                    pct = float(m.group(1))
                    now = time.time()
                    if now - last_post >= interval_s:
                        last_post = now
                        reporter.progress("uploading", (i - 1) * 100 / total + pct / total)
                buf = ""
        out = proc.stdout.read()
        proc.wait(timeout=60)
        try:
            res = json.loads(out or "{}")
        except Exception:
            res = {}
        results.append(
            {
                "part": i,
                "ok": bool(res.get("ok")),
                "message_id": (res.get("result") or {}).get("message_id"),
                "error": res.get("description"),
                "bytes": os.path.getsize(path),
            }
        )
        if not res.get("ok"):
            break  # report honestly instead of retrying silently
    return results
