"""The bot's user-visible strings, read from worker/strings.json.

One file for both languages and both sides: the Worker imports it as a module,
and this reads the same bytes, so an edit cannot reach one side only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict

_CACHE: Dict[str, Any] = {}


def _path() -> Path:
    env = os.environ.get("DOWUPL_STRINGS")
    if env and Path(env).exists():
        return Path(env)
    here = Path(__file__).resolve()
    for candidate in (here.parents[1] / "worker" / "strings.json", Path.cwd() / "worker" / "strings.json"):
        if candidate.exists():
            return candidate
    raise FileNotFoundError("worker/strings.json not found next to the package or in the cwd")


def strings() -> Dict[str, Any]:
    if not _CACHE:
        _CACHE.update(json.loads(_path().read_text(encoding="utf-8")))
    return _CACHE


def t(lang: str, key: str, **vars: Any) -> str:
    table = strings().get(lang) or strings()["ar"]
    s = table.get(key) or strings()["ar"].get(key) or key
    for name, value in vars.items():
        s = s.replace("{%s}" % name, str(value))
    return s
