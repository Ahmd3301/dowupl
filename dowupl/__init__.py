"""DowUpl extraction core: a Python port of the Vplyr Android extractors.

Modules:
    net       HTTP session, per-host cookie jar, manual redirects, Cloudflare gate
    cf        Playwright fallback (optional dependency)
    resolver  runtime host resolution with validation, TTL cache, Telegram hook
    majed     Majed Koora: JSON API + AES-256-GCM, no browser
    probe     playability checks for a resolved stream URL
"""

__version__ = "0.1.0"
