"""FaselHD command line: host resolution, selector check, decoder check, resolve."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Dict, List

from .faselhd import EpisodeRef, FaselHD, make_runtime, nav_headers
from .resolver import Resolver, faselhd_platform, probe_content_gate


def _print(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# A synthetic page built to the markup the Kotlin selectors expect. It proves the
# parsers, not the live site: the live site's content paths are behind Turnstile
# (see the report), so this fixture is labelled as such wherever it is shown.
_DECODER_BODY = (
    "function _0xdeadbeef(){var s='https://cdn.example/master.m3u8?t=abc';"
    "document.write('<video src=\"'+s+'\">');}\n"
    "_0xdeadbeef();\n/*" + ("x" * 5200) + "*/"
)

FIXTURE_HTML = (
    "<html><head><title>مسلسل العرض - الموسم 1 | FaselHD</title></head><body>"
    "<h1>مسلسل العرض - الحلقة 1 مترجم</h1>"
    '<div class="seasons">'
    '<div class="title">موسم 1</div><div class="title">موسم 2</div>'
    "<div onclick=\"window.location.href='/?p=12345'\">S1</div>"
    "<div onclick=\"window.location.href='/?p=67890'\">S2</div>"
    "</div>"
    '<div class="epAll">'
    '<a href="https://www.faselhd.cc/episodes/show-1">الحلقة 1</a>'
    '<a href="https://www.faselhd.cc/episodes/show-2">الحلقة 2</a>'
    "</div>"
    "<script>player_iframe.location.href = 'https://player.example/embed/abc?x=1%26y=2';</script>"
    '<div data-src="https://cdn.example/video_player/xyz"></div>'
    "<script>" + _DECODER_BODY + "</script>"
    "</body></html>"
)


class _NoNet:
    def get(self, url, headers=None, **kwargs):  # pragma: no cover - guard only
        raise RuntimeError("no network in the parser check")


def cmd_faselhd_hosts(args: argparse.Namespace) -> int:
    resolver = Resolver(cache_path=args.cache)
    try:
        host = resolver.resolve(faselhd_platform(), force=args.force)
    except Exception as exc:
        print(f"resolve failed: {exc}", file=sys.stderr)
        return 1
    gate = probe_content_gate(resolver.session, host.base_url)
    out = {
        "base_url": host.base_url,
        "host": host.host,
        "redirect_chain": host.redirect_chain,
        "evidence": host.evidence,
        "gate": gate,
    }
    resolver.session.close()
    if args.json:
        _print(out)
        return 0
    print(f"base_url   {out['base_url']}")
    print(f"chain      {' -> '.join(out['redirect_chain'])}")
    print(f"evidence   {out['evidence']}")
    print("content gate for this IP:")
    for g in gate:
        if "error" in g:
            print(f"  {g['path']}: {g['error']}")
        else:
            print(
                f"  {g['path']}: HTTP {g['status']} cf-mitigated={g['cf_mitigated']} "
                f"{g['bytes']}B challenge_body={g['challenge_body']}"
            )
    return 0


def cmd_faselhd_describe(args: argparse.Namespace) -> int:
    rt = make_runtime(allow_browser=args.browser)
    try:
        desc = rt["extractor"].describe(args.url)
        out = {
            "name": desc.name,
            "kind": desc.kind,
            "seasons": [
                {"num": s.num, "page_url": s.page_url, "post_id": s.post_id} for s in desc.seasons
            ],
            "trace": rt["extractor"].trace,
        }
    except Exception as exc:
        print(f"describe failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        print("trace: " + " | ".join(rt["extractor"].trace[-4:]), file=sys.stderr)
        return 2
    finally:
        rt["session"].close()
        if rt["browser"]:
            rt["browser"].close()
    if args.json:
        _print(out)
        return 0
    print(f"name    {out['name']}")
    print(f"kind    {out['kind']}")
    for s in out["seasons"]:
        print(f"  season {s['num']}  post_id={s['post_id']}  {s['page_url']}")
    for line in out["trace"]:
        print(f"  trace: {line}")
    return 0


def cmd_faselhd_resolve(args: argparse.Namespace) -> int:
    rt = make_runtime(allow_browser=args.browser)
    ep = EpisodeRef(season_num=1, ep_num=1, page_url=args.url)
    try:
        stream = rt["extractor"].resolve_stream(ep, server_id=args.server)
    except Exception as exc:
        print(f"resolve failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        print("trace: " + " | ".join(rt["extractor"].trace[-6:]), file=sys.stderr)
        return 2
    finally:
        rt["session"].close()
        if rt["browser"]:
            rt["browser"].close()
    if not stream:
        print("no stream resolved", file=sys.stderr)
        print("trace: " + " | ".join(rt["extractor"].trace[-6:]), file=sys.stderr)
        return 2
    out: Dict[str, Any] = {
        "url": stream.url,
        "user_agent": stream.user_agent,
        "referer": stream.referer,
        "trace": rt["extractor"].trace,
    }
    if args.probe:
        from .probe import probe_stream

        out["probe"] = probe_stream(
            stream.url, user_agent=stream.user_agent, referer=stream.referer
        ).as_dict()
    if args.json:
        _print(out)
        return 0
    print(f"stream   {out['url']}")
    print(f"referer  {out['referer']}")
    for line in out["trace"]:
        print(f"  trace: {line}")
    if args.probe:
        for step in out["probe"]["steps"]:
            print(f"  [{'ok' if step['ok'] else 'FAIL'}] {step['name']}: {step['detail']}")
    return 0


def cmd_faselhd_parsers(args: argparse.Namespace) -> int:
    """Offline check of the ported selectors against a synthetic fixture."""
    ext = FaselHD(_NoNet())  # type: ignore[arg-type]
    checks: List[Dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    name = ext.parse_name(FIXTURE_HTML)
    check("name from h1 + clean_name", name == "العرض", name)
    seasons = [(s.num, s.post_id) for s in ext.parse_season_list(FIXTURE_HTML)]
    check("season list zips nums and ?p= ids", seasons == [(1, "12345"), (2, "67890")], str(seasons))
    eps = ext.parse_episode_links(FIXTURE_HTML)
    check(
        "episode links",
        len(eps) == 2 and eps[0].endswith("/episodes/show-1"),
        str(eps),
    )
    players = ext.parse_player_urls(FIXTURE_HTML)
    check(
        "player urls (both patterns, url-decoded)",
        len(players) == 2 and players[0].endswith("x=1&y=2"),
        str(players),
    )
    script = ext.find_decoder_script(FIXTURE_HTML)
    check(
        "decoder script selected",
        bool(script) and "function _0x" in (script or ""),
        f"len={len(script or '')}",
    )
    captured = '<video src="https://cdn.example/master.m3u8?t=abc">'
    check(
        "m3u8 from captured output",
        ext.extract_m3u8(captured) == ["https://cdn.example/master.m3u8?t=abc"],
        str(ext.extract_m3u8(captured)),
    )
    headers = nav_headers()
    check("headers: thirteen, Android identity", len(headers) == 13 and "Android" in headers["User-Agent"], str(len(headers)))
    check("headers: no Referer", "Referer" not in headers)
    check(
        "headers: Sec-Fetch-Site none",
        headers.get("Sec-Fetch-Site") == "none",
        headers.get("Sec-Fetch-Site", ""),
    )
    if args.json:
        _print({"checks": checks})
    else:
        for c in checks:
            print(f"[{'ok' if c['ok'] else 'FAIL'}] {c['check']}" + (f"  ({c['detail']})" if c["detail"] else ""))
        print(f"{sum(1 for c in checks if c['ok'])}/{len(checks)} checks passed")
    return 0 if all(c["ok"] for c in checks) else 1


def cmd_faselhd_decoder(args: argparse.Namespace) -> int:
    """Run a synthetic obfuscated decoder through the real browser path."""
    from .cf import BrowserSolver
    from .faselhd import UA

    script = (
        "function _0x1a2b(){var u='https://cdn.example/master.m3u8?token=abc';"
        "document.write('<video src=\"'+u+'\">');"
        "document.write('<div data-url=\"'+u+'\"></div>');}\n"
        "_0x1a2b();\n/* " + ("y" * 5200) + " */"
    )
    solver = BrowserSolver(user_agent=UA)
    solver.start()
    captured = None
    try:
        captured = solver.execute_decoder(script, "https://www.faselhd.cc/episodes/demo-1")
    finally:
        notes = list(solver.notes)
        solver.close()
    ext = FaselHD(_NoNet())  # type: ignore[arg-type]
    found = ext.extract_m3u8(captured or "")
    ok = bool(captured) and bool(found)
    out = {
        "ok": ok,
        "captured_len": len(captured or ""),
        "captured_head": (captured or "")[:200],
        "m3u8": found,
        "notes": notes,
    }
    if args.json:
        _print(out)
    else:
        print(f"captured {out['captured_len']}B: {out['captured_head']!r}")
        print(f"m3u8 found: {out['m3u8']}")
        print("ok" if ok else "FAILED")
        for note in notes:
            print("  note:", note)
    return 0 if ok else 1


def register(sub: Any) -> None:
    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--json", action="store_true")
        sp.add_argument("--cache", default=None)

    sp = sub.add_parser("faselhd-hosts", help="resolve the FaselHD host and probe the content gate")
    add_common(sp)
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_faselhd_hosts)

    sp = sub.add_parser("faselhd-describe", help="describe a FaselHD page (name, seasons)")
    add_common(sp)
    sp.add_argument("url")
    sp.add_argument("--no-browser", dest="browser", action="store_false", default=True)
    sp.set_defaults(func=cmd_faselhd_describe)

    sp = sub.add_parser("faselhd-resolve", help="resolve a FaselHD episode to an m3u8")
    add_common(sp)
    sp.add_argument("url")
    sp.add_argument("--server", default=None, help="server id, e.g. player:0")
    sp.add_argument("--probe", action="store_true")
    sp.add_argument("--no-browser", dest="browser", action="store_false", default=True)
    sp.set_defaults(func=cmd_faselhd_resolve)

    sp = sub.add_parser("faselhd-parsers", help="offline check of the ported selectors")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_faselhd_parsers)

    sp = sub.add_parser("faselhd-decoder", help="run a synthetic decoder through the browser")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_faselhd_decoder)
