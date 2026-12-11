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
import urllib.parse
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
                body_text = r.read().decode("utf-8", "replace")[:160]
                if state == "uploading":
                    print(f"post uploading -> {body_text}", file=sys.stderr)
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
def make_thumb(path: str, duration: float, out_dir: str, ffmpeg: str) -> Optional[str]:
    """A frame at ~10% of the duration, 320px wide, JPEG under 200KB."""
    at = max(1.0, (duration or 0) * 0.10)
    out = os.path.join(out_dir, os.path.splitext(os.path.basename(path))[0] + "-thumb.jpg")
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-ss", f"{at:.1f}", "-i", path,
           "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "6", out]
    subprocess.run(cmd, check=False, capture_output=True, text=True)
    if os.path.exists(out) and 0 < os.path.getsize(out) <= 200 * 1024:
        return out
    return None


def _cap() -> int:
    """Telegram's 2GB wall, or a smaller cap for exercising the split path."""
    raw = os.environ.get("SPLIT_CAP_MB")
    if raw:
        try:
            return int(float(raw) * 1024 * 1024)
        except ValueError:
            pass
    return UPLOAD_CAP


def plan_parts(size: int, duration: float) -> List[Dict[str, float]]:
    """Split by time, not bytes: each part must be independently playable."""
    cap = _cap()
    if size <= cap or not duration:
        return [{"index": 1, "start": 0.0, "length": duration or 0.0}]
    count = int(size // cap) + 1
    while count * cap < size:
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
            probe = _ffprobe(out, ffmpeg)
            print(
                "part {}: {} bytes, {:.1f}s, {} {}x{}".format(
                    part["index"],
                    os.path.getsize(out),
                    probe.get("duration_s") or 0,
                    (probe.get("video") or {}).get("codec"),
                    (probe.get("video") or {}).get("width"),
                    (probe.get("video") or {}).get("height"),
                )
            )
    return made


# ---------------------------------------------------------------- upload
class _LogProgress:
    """Real upload progress from tdlight's own log.

    The local Bot API returns nothing until the upload to Telegram finishes, but
    with --verbosity 5 TDLib writes "uploaded_size = N" as it goes (3,199 distinct
    values for a 400MB upload), so the counter is read from there instead of being
    invented.
    """

    def __init__(self, path: str, size: int, reporter: "Reporter", state: str, interval_s: int = 5, part: int = 1, parts: int = 1) -> None:
        import threading

        self.path = path
        self.size = max(1, size)
        self.reporter = reporter
        self.state = state
        self.interval_s = interval_s
        self.part = part
        self.parts = parts
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            f = open(self.path, "r", errors="replace")
        except Exception:
            return
        f.seek(0, 2)
        buf = ""
        last = 0.0
        last_pct = -1
        while not self.stop.is_set():
            chunk = f.read()
            if chunk:
                buf = (buf + chunk)[-4096:]
                m = re.findall(r"uploaded_size = (\d+)", buf)
                if m:
                    done = min(self.size, int(m[-1]))
                    pct = int(done / self.size * 100)
                    now = time.time()
                    if pct != last_pct and now - last >= self.interval_s:
                        last, last_pct = now, pct
                        self.reporter.progress(self.state, ((self.part - 1) + done / self.size) * 100 / self.parts, size=self.size)
            else:
                time.sleep(0.5)
        f.close()

    def __enter__(self) -> "_LogProgress":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop.set()


def upload(
    parts: List[str],
    chat_id: str,
    title: str,
    token: str,
    reporter: Reporter,
    base_url: str = "http://127.0.0.1:8081",
    interval_s: int = 5,
    meta: Optional[Dict[str, Any]] = None,
    thumbs: Optional[List[Optional[str]]] = None,
    audio_only: bool = False,
) -> List[Dict[str, Any]]:
    """Stream each part as multipart with a byte counter.

    curl -s hides its progress meter, so the body is built here as a readable
    stream that counts the bytes it hands to the socket; that count drives the
    5-second edit. Video goes out as sendVideo with duration, size and a
    thumbnail so Telegram shows the real length and streams it inline.
    """
    import http.client
    import uuid

    meta = meta or {}
    results: List[Dict[str, Any]] = []
    total = len(parts)
    parsed = urllib.parse.urlparse(base_url)
    host, port = parsed.hostname or "127.0.0.1", parsed.port or 8081

    for i, path in enumerate(parts, start=1):
        caption = title if total == 1 else f"{title} — جزء {i} من {total}"
        boundary = "----dowupl" + uuid.uuid4().hex
        size = os.path.getsize(path)
        method = "sendAudio" if audio_only else "sendVideo"
        field = "audio" if audio_only else "video"

        fields = [("chat_id", str(chat_id)), ("caption", caption)]
        if audio_only:
            fields.append(("performer", "DowUpl"))
            if meta.get("duration"):
                fields.append(("duration", str(int(meta["duration"]))))
        else:
            fields.append(("supports_streaming", "true"))
            for key in ("duration", "width", "height"):
                if meta.get(key):
                    fields.append((key, str(int(meta[key]))))

        head = b""
        for name, value in fields:
            head += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n").encode()
        head += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field}"; filename="part.mp4"\r\n'
            f"Content-Type: {'audio/mp4' if audio_only else 'video/mp4'}\r\n\r\n"
        ).encode()

        thumb_path = (thumbs or [None] * total)[i - 1] if thumbs else None
        mid = b""
        if thumb_path and os.path.exists(thumb_path):
            mid = (
                f"\r\n--{boundary}\r\n"
                f'Content-Disposition: form-data; name="thumb"; filename="thumb.jpg"\r\n'
                f"Content-Type: image/jpeg\r\n\r\n"
            ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()

        segments: List[Any] = [(head, None), (path, os.path.getsize(path))]
        if mid:
            segments.append((mid, None))
            segments.append((thumb_path, os.path.getsize(thumb_path)))
        segments.append((tail, None))
        total_len = sum(len(s) if isinstance(s, bytes) else n for s, n in segments)

        state = {"sent": 0, "last_post": 0.0}

        class Body:
            def __init__(self) -> None:
                self.seg = 0
                self.offset = 0
                self.f = None

            def read(self, n: int = 262144) -> bytes:
                while self.seg < len(segments):
                    src, _size = segments[self.seg]
                    if isinstance(src, bytes):
                        self.seg += 1
                        state["sent"] += len(src)
                        return src
                    if self.f is None:
                        self.f = open(src, "rb")
                    chunk = self.f.read(n)
                    if chunk:
                        state["sent"] += len(chunk)
                        return chunk
                    self.f.close()
                    self.f = None
                    self.seg += 1
                return b""

            def close(self) -> None:
                if self.f:
                    self.f.close()

        # No percentage: the local Bot API gives no upload progress. The body
        # reaches tdlight in about two seconds; tdlight then spends the rest of
        # the time uploading to Telegram, where we cannot see inside. An honest
        # indeterminate state beats a bar that sits at 0% and then jumps.
        reporter.post("uploading", {"bytes": size, "part": i, "parts": total, "progress": {}})

        body = Body()
        conn = http.client.HTTPConnection(host, port, timeout=1800)
        status = 0
        raw = ""
        log_path = os.environ.get("TD_LOG", "/tmp/tdlight/server.log")
        tracker = _LogProgress(log_path, size, reporter, "uploading", interval_s, i, total)
        try:
            conn.putrequest("POST", f"/bot{token}/{method}")
            conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
            conn.putheader("Content-Length", str(total_len))
            conn.putheader("User-Agent", "dowupl-runner/1.0")
            conn.endheaders()
            tracker.__enter__()
            while True:
                chunk = body.read()
                if not chunk:
                    break
                conn.send(chunk)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
        except Exception as exc:  # noqa: BLE001
            results.append({"part": i, "ok": False, "error": f"{type(exc).__name__}: {exc}", "bytes": size})
            break
        finally:
            tracker.__exit__()
            try:
                body.close()
                conn.close()
            except Exception:
                pass

        try:
            res = json.loads(raw or "{}")
        except Exception:
            res = {}
        media = (res.get("result") or {}).get("video") or (res.get("result") or {}).get("audio") or {}
        results.append(
            {
                "part": i,
                "ok": bool(res.get("ok")),
                "http_status": status,
                "tg_duration": media.get("duration"),
                "tg_width": media.get("width"),
                "tg_height": media.get("height"),
                "tg_thumb": bool(media.get("thumbnail") or media.get("thumb")),
                "tg_file_size": media.get("file_size"),
                "message_id": (res.get("result") or {}).get("message_id"),
                "error": res.get("description"),
                "bytes": size,
            }
        )
        if not res.get("ok"):
            break  # report honestly instead of retrying silently
    return results
