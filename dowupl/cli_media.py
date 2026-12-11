"""CLI for the media platforms: Krmzy and TopCinema."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List

from .krmzy import Krmzy, KrmzyError, KrmzySession, download_hls
from .net import Fetcher, Session
from .topcinema import TopCinema


def _print(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- krmzy
def cmd_krmzy_servers(args: argparse.Namespace) -> int:
    session = KrmzySession()
    try:
        ext = Krmzy(session)
        servers = ext.servers(args.url)
        payload = ext.payload(args.url)
        out = {
            "episode": args.url,
            "payload_keys": sorted(payload.keys()),
            "servers": [
                {"label": s.label, "family": s.family, "embed": s.embed, "raw_name": s.raw_name, "raw_id": s.raw_id}
                for s in servers
            ],
            "trace": session.trace,
        }
    except KrmzyError as exc:
        print(f"krmzy: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        session.close()
    if args.json:
        _print(out)
    else:
        print(f"episode {args.url}")
        print(f"payload keys: {out['payload_keys']}")
        for s in out["servers"]:
            print(f"  {s['label']:10s} {s['family']:8s} {s['embed'][:80]}")
    return 0


def cmd_krmzy_resolve(args: argparse.Namespace) -> int:
    session = KrmzySession()
    try:
        ext = Krmzy(session)
        resolved = ext.resolve(args.url, label=args.server, index=args.index)
        duration = ext.variant_duration(resolved.variants[0].url, resolved.server.referer) if resolved.variants else None
        out = {
            "server": {"label": resolved.server.label, "family": resolved.server.family, "embed": resolved.server.embed},
            "master": resolved.master,
            "referer": resolved.server.referer,
            "duration_s": duration,
            "variants": [
                {"height": v.height, "width": v.width, "bandwidth": v.bandwidth, "codecs": v.codecs, "url": v.url}
                for v in resolved.variants
            ],
            "trace": session.trace,
        }
    except KrmzyError as exc:
        print(f"krmzy: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        session.close()
    if args.json:
        _print(out)
        return 0
    print(f"server    {out['server']['label']} ({out['server']['family']})")
    print(f"master    {out['master'][:110]}")
    print(f"duration  {out['duration_s']}")
    for v in out["variants"]:
        print(f"  {v['height']}p  {v['bandwidth']} bps  {v['codecs']}")
    return 0


def cmd_krmzy_download(args: argparse.Namespace) -> int:
    session = KrmzySession()
    try:
        ext = Krmzy(session)
        resolved = ext.resolve(args.url, label=args.server, index=args.index)
        variants = resolved.variants
        chosen = None
        if args.height:
            chosen = next((v for v in variants if v.height == args.height), None)
        if chosen is None:
            chosen = max(variants, key=lambda v: v.height or 0) if variants else None
        if chosen is None:
            print("no variant to download", file=sys.stderr)
            return 2
        out_path = args.out or f"krmzy-{chosen.height or 'best'}p.mp4"
        result = download_hls(
            chosen.url,
            out_path,
            referer=resolved.server.referer,
            seconds=args.seconds,
            ffmpeg=args.ffmpeg,
        )
        result["server"] = resolved.server.label
        result["variant"] = {"height": chosen.height, "bandwidth": chosen.bandwidth}
        result["source_url"] = chosen.url
    except KrmzyError as exc:
        print(f"krmzy: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        session.close()
    if args.json:
        _print(result)
        return 0 if result.get("bytes") else 3
    print(f"server    {result['server']}  variant {result['variant']['height']}p")
    print(f"file      {result['path']}  {result['bytes']} bytes")
    probe = result.get("ffprobe") or {}
    if probe:
        v = probe.get("video") or {}
        a = probe.get("audio") or {}
        print(f"duration  {probe.get('duration_s')}s  bitrate {probe.get('bit_rate')}")
        print(f"video     {v.get('codec')} {v.get('width')}x{v.get('height')} {v.get('fps')}fps")
        print(f"audio     {a.get('codec')} {a.get('sample_rate')}Hz {a.get('channels')}ch")
    print(f"elapsed   {result['elapsed_s']}s")
    return 0 if result.get("bytes") else 3


# ---------------------------------------------------------------- topcinema
def cmd_tc_series(args: argparse.Namespace) -> int:
    session = Session()
    fetcher = Fetcher(session)
    try:
        info = TopCinema.resolve_base(session)
        tc = TopCinema(fetcher, base=info["base"])
        desc = tc.describe(args.url)
        out = {
            "base": info["base"],
            "chain": info["chain"],
            "name": desc["name"],
            "kind": desc["kind"],
            "seasons": [{"num": s.num, "url": s.url, "title": s.title} for s in desc["seasons"]],
            "episodes": [{"num": e.num, "url": e.url, "label": e.label} for e in desc["episodes"]],
            "trace": tc.trace,
        }
    except Exception as exc:
        print(f"topcinema: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        session.close()
    if args.json:
        _print(out)
        return 0
    print(f"base     {out['base']}")
    print(f"name     {out['name']}  ({out['kind']})")
    for s in out["seasons"]:
        print(f"  season {s['num']}: {s['url'][-60:]}")
    for e in out["episodes"][:12]:
        print(f"  ep{e['num']:>3}: {e['label'][:60]}")
    if len(out["episodes"]) > 12:
        print(f"  ... {len(out['episodes']) - 12} more")
    return 0


def cmd_tc_servers(args: argparse.Namespace) -> int:
    session = Session()
    fetcher = Fetcher(session)
    try:
        info = TopCinema.resolve_base(session)
        tc = TopCinema(fetcher, base=info["base"])
        watch = tc.watch_url(args.url)
        servers = tc.servers(watch)
        rows: List[Dict[str, Any]] = []
        for s in servers:
            iframe = tc.resolve_iframe(watch, s)
            row: Dict[str, Any] = {"name": s.name, "id": s.id, "index": s.index, "iframe": iframe}
            if iframe:
                row["embed"] = tc.probe_embed(iframe, watch).as_dict()
            rows.append(row)
        out = {"base": info["base"], "watch": watch, "servers": rows, "trace": tc.trace}
    except Exception as exc:
        print(f"topcinema: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        session.close()
    if args.json:
        _print(out)
        return 0
    print(f"watch    {out['watch'][-70:]}")
    for r in out["servers"]:
        emb = r.get("embed") or {}
        print(
            f"  {r['name']:12s} server.php iframe={str(r['iframe'])[:52]:52s} "
            f"embed={emb.get('status')} blocked={emb.get('blocked') or '-':22s} "
            f"packer={emb.get('packer_blocks')} m3u8={emb.get('m3u8_hits')}"
        )
    return 0


def register(sub: Any) -> None:
    sp = sub.add_parser("krmzy-servers", help="list a Krmzy episode's servers")
    sp.add_argument("url")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_krmzy_servers)

    sp = sub.add_parser("krmzy-resolve", help="resolve a Krmzy episode to a master playlist")
    sp.add_argument("url")
    sp.add_argument("--server", default=None, help="server label, e.g. 'Arab HD'")
    sp.add_argument("--index", type=int, default=None)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_krmzy_resolve)

    sp = sub.add_parser("krmzy-download", help="download a Krmzy episode with ffmpeg")
    sp.add_argument("url")
    sp.add_argument("--server", default=None)
    sp.add_argument("--index", type=int, default=None)
    sp.add_argument("--height", type=int, default=None, help="preferred variant height")
    sp.add_argument("--seconds", type=float, default=None, help="cut length for a smoke test")
    sp.add_argument("--out", default=None)
    sp.add_argument("--ffmpeg", default="ffmpeg")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_krmzy_download)

    sp = sub.add_parser("tc-series", help="TopCinema series -> seasons and episodes")
    sp.add_argument("url")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_tc_series)

    sp = sub.add_parser("tc-servers", help="TopCinema watch page -> servers -> Server.php iframes")
    sp.add_argument("url")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_tc_servers)
