"""Command line for the DowUpl extraction core.

    python -m dowupl.cli hosts                     # resolve each platform's live host
    python -m dowupl.cli matches [--date YYYY-MM-DD]
    python -m dowupl.cli resolve [MATCH_ID] [--probe]
    python -m dowupl.cli probe URL [--referer R] [--ua U]
    python -m dowupl.cli selftest                  # offline checks of the ported logic
    python -m dowupl.cli faselhd-hosts             # FaselHD host + content-gate probe
    python -m dowupl.cli faselhd-parsers           # FaselHD selectors, offline fixture
    python -m dowupl.cli faselhd-decoder           # FaselHD decoder through the browser
    python -m dowupl.cli faselhd-describe URL
    python -m dowupl.cli faselhd-resolve URL [--probe]

``--json`` on any command emits machine-readable output.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from typing import Any, Dict, List, Optional

from . import __version__
from .cli_faselhd import register as register_faselhd
from .cli_media import register as register_media
from .majed import KDF_PREFIX, UA, MajedClient, MajedError, decrypt_envelope, resolve_match
from .net import CloudflareGate, CookieJar, LatchStore
from .probe import probe_stream
from .resolver import Resolver, looks_like_parking, majed_platform, riyadh_today


def _print(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- majed
def cmd_hosts(args: argparse.Namespace) -> int:
    resolver = Resolver(cache_path=args.cache)
    try:
        host = resolver.resolve(majed_platform(), force=args.force)
    except Exception as exc:
        print(f"resolve failed: {exc}", file=sys.stderr)
        return 1
    finally:
        resolver.session.close()
    out = {
        "platform": host.platform,
        "base_url": host.base_url,
        "host": host.host,
        "redirect_chain": host.redirect_chain,
        "evidence": host.evidence,
        "validated_at": host.validated_at,
        "expires_in_s": round(host.expires_at - host.validated_at),
    }
    if args.json:
        _print(out)
    else:
        print(f"platform   {out['platform']}")
        print(f"base_url   {out['base_url']}")
        print(f"chain      {' -> '.join(out['redirect_chain'])}")
        print(f"evidence   {out['evidence']}")
        print(f"ttl        {out['expires_in_s']}s")
    return 0


def cmd_matches(args: argparse.Namespace) -> int:
    resolver = Resolver(cache_path=args.cache)
    try:
        host = resolver.resolve(majed_platform())
    finally:
        resolver.session.close()
    client = MajedClient(host.base_url)
    day = args.date or riyadh_today()
    try:
        matches = client.fetch_matches(day)
    except MajedError as exc:
        print(f"matches failed: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    rows = []
    for m in matches:
        home = m.get("home_team") if isinstance(m.get("home_team"), dict) else {}
        away = m.get("away_team") if isinstance(m.get("away_team"), dict) else {}
        tour = m.get("tournament") if isinstance(m.get("tournament"), dict) else {}
        rows.append(
            {
                "id": m.get("id"),
                "time": m.get("time"),
                "state": m.get("state"),
                "home": (home or {}).get("name"),
                "away": (away or {}).get("name"),
                "tournament": (tour or {}).get("name"),
                "watch_url": bool(str(m.get("watch_url") or "").strip()),
                "watch_ready": m.get("watch_ready"),
                "watch_available": m.get("watch_available"),
            }
        )
    if args.json:
        _print({"date": day, "host": host.base_url, "count": len(rows), "matches": rows})
        return 0
    print(f"{day} (Asia/Riyadh) via {host.base_url}: {len(rows)} matches")
    print(f"{'id':>10}  {'time':>5}  {'state':<9}  {'watch':<5}  match")
    for r in rows:
        watch = "yes" if r["watch_url"] else "no"
        print(
            f"{str(r['id']):>10}  {str(r['time'] or ''):>5}  {str(r['state']):<9}  "
            f"{watch:<5}  {r['home']} v {r['away']}  ({r['tournament']})"
        )
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    try:
        resolution = resolve_match(
            args.match_id,
            server_id=args.server_id,
            preferred_server_label=args.server_label,
            allow_first_match=args.allow_first_match,
            date=args.date,
            cache_path=args.cache,
        )
    except MajedError as exc:
        print(f"resolve failed: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"resolve failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2

    stream = resolution.stream
    out: Dict[str, Any] = {
        "match": {
            "id": resolution.match.get("id"),
            "time": resolution.match.get("time"),
            "state": resolution.match.get("state"),
        },
        "servers": [{"id": s.id, "label": s.label} for s in resolution.servers],
        "chosen": {"id": resolution.chosen.id, "label": resolution.chosen.label},
        "stream": {
            "url": stream.url,
            "user_agent": stream.user_agent,
            "referer": stream.referer,
            "channel_name": stream.channel_name,
        },
        "trace": resolution.trace,
    }
    if args.probe:
        report = probe_stream(stream.url, user_agent=stream.user_agent, referer=stream.referer)
        out["probe"] = report.as_dict()
    if args.json:
        _print(out)
        return 0

    print(f"match      {out['match']['id']}  {out['match']['time']}  {out['match']['state']}")
    print(f"servers    {len(out['servers'])}: " + ", ".join(s["label"] for s in out["servers"]))
    print(f"chosen     {out['chosen']['label']} ({out['chosen']['id']})")
    print(f"channel    {stream.channel_name}")
    print(f"stream     {stream.url}")
    print(f"headers    UA={stream.user_agent[:40]}...  Referer={stream.referer}")
    if args.probe:
        print("probe:")
        for step in out["probe"]["steps"]:
            print(f"  [{'ok' if step['ok'] else 'FAIL'}] {step['name']}: {step['detail']}")
        print(f"  playable: {out['probe']['playable']}")
    if args.trace:
        print("trace:")
        for line in resolution.trace:
            print(f"  {line}")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    report = probe_stream(args.url, user_agent=args.ua, referer=args.referer, ffprobe=not args.no_ffprobe)
    if args.json:
        _print(report.as_dict())
        return 0 if report.playable else 3
    print(f"url        {report.url}")
    for step in report.steps:
        print(f"[{'ok' if step.ok else 'FAIL'}] {step.name}: {step.detail}")
    print(f"playable   {report.playable}")
    return 0 if report.playable else 3


# ---------------------------------------------------------------- fetch
def cmd_fetch(args: argparse.Namespace) -> int:
    from .fetch import FetchError, fetch

    try:
        result = fetch(
            args.url,
            quality=args.quality,
            out_dir=args.out_dir,
            name=args.name,
            ffmpeg=args.ffmpeg,
            seconds=args.seconds,
            timeout_s=args.timeout,
        )
    except FetchError as exc:
        payload = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print(f"fetch: {payload['error']}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"platform  {result['platform']}  server {result['server']}  {result['quality']}")
        if result.get("title"):
            print(f"title     {result['title']}")
        print(f"file      {result['path']}  {result['bytes']} bytes  {result['elapsed_s']}s")
        if result.get("duration_s"):
            print(f"duration  {result['duration_s']}s  bitrate {result.get('bit_rate')}")
        v = result.get("video") or {}
        if v:
            print(f"video     {v.get('codec')} {v.get('width')}x{v.get('height')} {v.get('fps')}fps")
        a = result.get("audio") or {}
        if a:
            print(f"audio     {a.get('codec')} {a.get('sample_rate')}Hz {a.get('channels')}ch")
    return 0 if result.get("ok") else 3


def cmd_series_job(args: argparse.Namespace) -> int:
    import os

    from .krmzy import Krmzy, KrmzySession, episode_number
    from .runner import Reporter

    job_id = os.environ.get("JOB_ID", "")
    user_id = os.environ.get("USER_ID", "")
    worker = os.environ.get("WORKER_URL", "")
    secret = os.environ.get("ACTION_SECRET", "")
    if not (job_id and user_id and worker and secret):
        print("series-job needs JOB_ID, USER_ID, WORKER_URL and ACTION_SECRET", file=sys.stderr)
        return 2
    reporter = Reporter(worker, secret, job_id, user_id)

    session = KrmzySession()
    try:
        ext = Krmzy(session)
        title = ext.series_name(args.url)
        urls = ext.episodes(args.url)
    except Exception as exc:  # noqa: BLE001
        reporter.post("failed")
        print(f"series failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    finally:
        session.close()

    episodes = []
    for i, u in enumerate(urls):
        n = episode_number(u)
        episodes.append({"index": i, "label": f"الحلقة {n}" if n else f"#{i + 1}", "url": u})
    reporter.post("series", {"title": title, "episodes": episodes})
    print(json.dumps({"ok": True, "episodes": len(episodes), "title": title}, ensure_ascii=False))
    return 0


def cmd_download_job(args: argparse.Namespace) -> int:
    import os
    import time

    from .runner import Reporter, download, make_thumb, plan_parts, split_file, upload

    job_id = os.environ.get("JOB_ID", "")
    user_id = os.environ.get("USER_ID", "")
    worker = os.environ.get("WORKER_URL", "")
    secret = os.environ.get("ACTION_SECRET", "")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("CHAT_ID", user_id)
    if not (job_id and user_id and worker and secret):
        print("download-job needs JOB_ID, USER_ID, WORKER_URL and ACTION_SECRET", file=sys.stderr)
        return 2

    reporter = Reporter(worker, secret, job_id, user_id)
    os.makedirs(args.out_dir, exist_ok=True)
    out_path = os.path.join(args.out_dir, f"{job_id}.mp4")
    try:
        result = download(args.url, args.quality, out_path, args.ffmpeg, reporter)
    except Exception as exc:  # noqa: BLE001 - every failure must reach the user
        reporter.post("failed")
        print(f"download failed: {type(exc).__name__}", file=sys.stderr)
        return 2

    if not result["ok"]:
        reporter.post("failed")
        print("download produced no file", file=sys.stderr)
        return 2

    parts = plan_parts(result["bytes"], result["duration_s"] or 0)
    reporter.post("uploading", {"progress": {"pct": 0}, "bytes": result["bytes"]})
    files = split_file(out_path, parts, args.out_dir, args.ffmpeg)
    if not files:
        reporter.post("failed")
        print("split produced no parts", file=sys.stderr)
        return 2

    probe = result.get("ffprobe") or {}
    meta = {
        "duration": probe.get("duration_s") or result.get("duration_s"),
        "width": (probe.get("video") or {}).get("width"),
        "height": (probe.get("video") or {}).get("height"),
    }
    thumbs = [make_thumb(f, meta.get("duration") or 0, args.out_dir, args.ffmpeg) for f in files]
    started = time.time()
    results = upload(
        files, chat_id, result["title"], token, reporter,
        base_url=args.td, meta=meta, thumbs=thumbs,
        audio_only=(args.quality or "").lower() == "audio",
    )
    upload_s = time.time() - started
    sent_bytes = sum(r["bytes"] for r in results if r.get("ok"))
    print(json.dumps({
        "upload_seconds": round(upload_s, 1),
        "upload_mb_s": round(sent_bytes / upload_s / 1048576, 2) if upload_s else None,
    }))
    ok = all(r["ok"] for r in results)
    if ok:
        reporter.post("done", {"bytes": result["bytes"], "parts": len(results)})
    else:
        reporter.post("failed", {"parts": len(results)})
    print(json.dumps({"ok": ok, "parts": len(results), "bytes": result["bytes"],
                      "elapsed_s": result["elapsed_s"], "height": result["height"]}))
    return 0 if ok else 3


def cmd_probe_job(args: argparse.Namespace) -> int:
    from .fetch import FetchError, probe

    try:
        result = probe(args.url)
    except FetchError as exc:
        payload = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
        print(json.dumps(payload, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    """Offline checks of the logic that was ported, including the sharp edges."""
    results: List[Dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        results.append({"check": name, "ok": bool(ok), "detail": detail})

    gate = CloudflareGate.is_challenge
    check("gate: 403 + cloudflare", gate("nope", 403, "cloudflare", False) is True)
    check("gate: 403 plain server", gate("nope", 403, "nginx", False) is False)
    check("gate: 503 + cf-mitigated", gate("x", 503, "nginx", True) is True)
    check("gate: phrase", gate("Just a moment...", 200, None, False) is True)
    check("gate: empty body not challenge", gate("", 200, None, False) is False)
    check("gate: 2000-byte floor fires", gate("x" * 100, 200, None, False, min_expected_length=2000) is True)
    check("gate: floor skipped when None", gate("x" * 100, 200, None, False, min_expected_length=None) is False)
    check(
        "gate: real JSON is not a challenge with floor=None",
        gate('{"success":true}', 200, None, False, min_expected_length=None) is False,
    )

    latch = LatchStore(ttl_s=60)
    latch.mark("https://example.com/a/b", now=1000.0)
    check("latch: URL write readable via host", latch.active("https://example.com/other", now=1030.0) is True)
    check("latch: expired after ttl", latch.active("https://example.com/other", now=1061.0) is False)
    check("latch: other host unaffected", latch.active("https://other.example/x", now=1010.0) is False)

    jar = CookieJar()
    jar.import_header("https://example.com/x", "cf_clearance=abc123; other=1")
    check("jar: import header", jar.header_for("https://example.com/y") == "cf_clearance=abc123; other=1")
    check("jar: clearance lookup", jar.clearance("https://example.com/") == "abc123")
    jar.store_set_cookie("https://example.com/", ["sid=xyz; Path=/; HttpOnly"])
    check("jar: set-cookie stored", (jar.as_dict().get("example.com") or {}).get("sid") == "xyz")

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    token = "tok-123"
    key = hashlib.sha256((KDF_PREFIX + "|" + token).encode()).digest()
    iv = os.urandom(12)
    plaintext = json.dumps({"url": "https://cdn.example/master.m3u8", "channel": {"name": "Test"}}).encode()
    blob = AESGCM(key).encrypt(iv, plaintext, KDF_PREFIX.encode())
    ct, tag = blob[:-16], blob[-16:]
    env = {
        "v": "1",
        "alg": "A256GCM",
        "iv": base64.urlsafe_b64encode(iv).decode().rstrip("="),
        "tag": base64.urlsafe_b64encode(tag).decode().rstrip("="),
        "data": base64.urlsafe_b64encode(ct).decode().rstrip("="),
    }
    try:
        decoded = decrypt_envelope(token, env)
        check("gcm: roundtrip decrypt", decoded.get("url") == "https://cdn.example/master.m3u8")
    except Exception as exc:
        check("gcm: roundtrip decrypt", False, str(exc))
    try:
        decrypt_envelope("wrong-token", env)
        check("gcm: wrong token rejected", False)
    except Exception:
        check("gcm: wrong token rejected", True)

    check("resolver: parking marker", looks_like_parking("<title>This domain is for sale</title>") == "this domain is for sale")
    check("resolver: clean page", looks_like_parking("<html>hello</html>") is None)
    check("riyadh_today format", len(riyadh_today()) == 10 and riyadh_today()[4] == "-")
    check("UA is the Chrome 131 identity", "Chrome/131" in UA)

    if args.json:
        _print({"version": __version__, "results": results})
    else:
        for r in results:
            print(f"[{'ok' if r['ok'] else 'FAIL'}] {r['check']}" + (f"  ({r['detail']})" if r["detail"] else ""))
        failed = [r for r in results if not r["ok"]]
        print(f"{len(results) - len(failed)}/{len(results)} checks passed")
    return 0 if all(r["ok"] for r in results) else 1


# ---------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dowupl", description="DowUpl extraction core (Vplyr port)")
    p.add_argument("--version", action="version", version=f"dowupl {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--json", action="store_true", help="machine-readable output")
        sp.add_argument("--cache", default=None, help="path to the host-resolution cache JSON")

    sp = sub.add_parser("hosts", help="resolve a platform's live host")
    add_common(sp)
    sp.add_argument("--force", action="store_true", help="ignore the cached host")
    sp.set_defaults(func=cmd_hosts)

    sp = sub.add_parser("matches", help="list today's matches")
    add_common(sp)
    sp.add_argument("--date", default=None, help="YYYY-MM-DD (default: today in Asia/Riyadh)")
    sp.set_defaults(func=cmd_matches)

    sp = sub.add_parser("resolve", help="resolve one match to a stream URL")
    add_common(sp)
    sp.add_argument("match_id", nargs="?", default=None)
    sp.add_argument("--server-id", default=None)
    sp.add_argument("--server-label", default=None)
    sp.add_argument("--date", default=None)
    sp.add_argument("--allow-first-match", action="store_true", help="Kotlin-compatible fallback (wrong-stream risk)")
    sp.add_argument("--probe", action="store_true", help="check that the URL actually serves media")
    sp.add_argument("--trace", action="store_true", help="print the resolution trace")
    sp.set_defaults(func=cmd_resolve)

    sp = sub.add_parser("probe", help="check a stream URL for playability")
    sp.add_argument("url")
    sp.add_argument("--ua", default=None)
    sp.add_argument("--referer", default=None)
    sp.add_argument("--no-ffprobe", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser("series-job", help="resolve a series page to its episode list")
    sp.add_argument("--url", required=True)
    sp.set_defaults(func=cmd_series_job)

    sp = sub.add_parser("download-job", help="download, split if needed, upload through tdlight")
    sp.add_argument("--url", required=True)
    sp.add_argument("--quality", default="720")
    sp.add_argument("--out-dir", default="/tmp/dowupl")
    sp.add_argument("--ffmpeg", default="ffmpeg")
    sp.add_argument("--td", default="http://127.0.0.1:8081")
    sp.set_defaults(func=cmd_download_job)

    sp = sub.add_parser("probe-job", help="probe a link for the bot: title, duration, poster, formats")
    sp.add_argument("url")
    sp.set_defaults(func=cmd_probe_job)

    sp = sub.add_parser("fetch", help="one command: URL + quality -> a finished file")
    sp.add_argument("url")
    sp.add_argument("--quality", default="best", help="720, 480, 360, 1080, best, worst or audio")
    sp.add_argument("--out-dir", default=".")
    sp.add_argument("--name", default=None, help="output file stem (default: <platform>-<height>p)")
    sp.add_argument("--ffmpeg", default="ffmpeg")
    sp.add_argument("--seconds", type=float, default=None, help="cut to N seconds (smoke tests)")
    sp.add_argument("--timeout", type=int, default=3600, help="ffmpeg timeout in seconds")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_fetch)

    sp = sub.add_parser("selftest", help="offline checks of the ported logic")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_selftest)

    register_faselhd(sub)
    register_media(sub)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
