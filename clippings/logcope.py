#!/usr/bin/env python3
"""Logscope v2 | k9s-style OpenShift TUI & Java/Spring Boot log viewer.

Single-file zero-dependency bundle built from src/logscope/ via build.py.
Python 3.12+ standard library only (Windows VDI / PowerShell / VS Code / Linux / macOS).
"""
from __future__ import annotations

import argparse
import base64
import bisect
import codecs
import collections
import contextlib
import dataclasses
import datetime
import functools
import io
import ipaddress
import itertools
import json
import math
import operator
import os
import queue
import random
import re
import select
import shutil
import struct
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata

from pathlib import Path
from typing import Any
from typing import Any, Callable
from typing import Any, Callable, Iterable, Iterator
from typing import Any, Callable, Iterator
from typing import Iterable, Iterator
from typing import Iterator


# ==========================================================================
# Module: config.py
# ==========================================================================

VERSION = "2.0.0"

# Optional local shortcuts. Never put tokens or secrets here.
PROFILES: dict[str, tuple[str, str]] = {
    "SIT": ("", ""),
    "UAT": ("", ""),
}

DEFAULT_NOISE_PATTERNS: list[str] = [
    "/actuator/health",
    "Readiness UP",
    "Liveness UP",
    "/healthz",
    "/readyz",
]

DEFAULT_PROD_PATTERNS: list[str] = [
    "prod",
    "prd",
    "production",
    "live",
]

MAX_EVENT = 256 * 1024
MAX_CHARS = 24 * 1024 * 1024
FULL_EVENTS, FULL_CHARS = 200_000, 64 * 1024 * 1024  # a log file of 50 MB, the most OpenShift keeps, takes 500 MB here
MAX_PODS = 20  # logs read at the same time; each pod needs an oc process of its own
DEFAULT_REFRESH = 5.0
WINDOWS = os.name == "nt"

ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?)")
UNSAFE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
NAME_RE = re.compile(r"^[a-z0-9](?:[-.a-z0-9]*[a-z0-9])?$")

VIEW_NAMES = (
    "pods",
    "deployments",
    "configmaps",
    "secrets",
    "events",
    "routes",
    "services",
    "projects",
    "contexts",
    "portforwards",
    "types",
    "commands",
    "top",
    "logs",
)


def clean(text: str) -> str:
    """Strip ANSI escape sequences and unsafe control/bidi characters."""
    if text.isascii() and text.isprintable():
        return text  # nearly every line of a log
    return UNSAFE.sub("", ANSI.sub("", text)).replace("\t", "    ")


def validate_name(name: str, label: str) -> str:
    """Validate Kubernetes/OpenShift DNS-like resource names."""
    if not name or not NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid {label} name: {name!r}")
    return name


def validate_object(name: str, label: str) -> str:
    """Looser check for read-only lookups: some objects are called e.g. system:admin or app:latest."""
    if not re.fullmatch(r"[A-Za-z0-9][^\s/%]*", name):
        raise ValueError(f"Invalid {label} name: {name!r}")
    return name


def duration(s: str) -> str:
    """Validate oc --since duration like 30s, 15m, 2h, 1d."""
    s = s.strip()
    if s and not re.fullmatch(r"[1-9][0-9]*[smhd]", s):
        raise ValueError("Expected a duration like 30s, 15m, 2h or 1d.")
    return s


def oc_duration(s: str) -> str:
    """The same in hours: oc does not know days."""
    return f"{int(s[:-1]) * 24}h" if s.endswith("d") else s


def format_age(iso_ts: str | None, now: datetime.datetime | None = None) -> str:
    """Format an ISO-8601 UTC timestamp into compact k9s age (e.g. 12m, 3h, 5d)."""
    if not iso_ts:
        return "-"
    try:
        ts_str = iso_ts.strip()
        if ts_str.endswith("Z"):
            ts_str = ts_str[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        ref = now or datetime.datetime.now(datetime.timezone.utc)
        delta = max(0, int((ref - dt).total_seconds()))
    except ValueError:
        return "-"
    return age_words(delta)


def age_words(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        hours = seconds // 3600
        mins = (seconds % 3600) // 60
        return f"{hours}h{mins}m" if hours < 6 and mins else f"{hours}h"
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    return f"{days}d{hours}h" if days < 7 and hours else f"{days}d"


def default_config_path() -> Path:
    return Path.home() / ".logscope.json"


def default_user_config() -> dict[str, Any]:
    return {
        "profiles": {
            key: {"namespace": ns, "context": ctx}
            for key, (ns, ctx) in PROFILES.items()
        },
        "favorites": [],
        "prod_patterns": list(DEFAULT_PROD_PATTERNS),
        "noise_patterns": list(DEFAULT_NOISE_PATTERNS),
        "default_tail": 2000,
        "refresh_seconds": DEFAULT_REFRESH,
        "readonly": False,
    }


def load_user_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load ~/.logscope.json if present and merge with safe defaults."""
    cfg = default_user_config()
    target = Path(path) if path else default_config_path()
    if not target.is_file():
        return cfg
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    if isinstance(raw.get("profiles"), dict):
        merged = dict(cfg["profiles"])
        for k, v in raw["profiles"].items():
            if isinstance(v, dict):
                merged[str(k).upper()] = {
                    "namespace": str(v.get("namespace", "")),
                    "context": str(v.get("context", "")),
                }
            elif isinstance(v, (list, tuple)) and len(v) >= 1:
                merged[str(k).upper()] = {
                    "namespace": str(v[0]),
                    "context": str(v[1]) if len(v) > 1 else "",
                }
        cfg["profiles"] = merged
    if isinstance(raw.get("favorites"), list):
        cfg["favorites"] = [str(x).strip() for x in raw["favorites"] if str(x).strip()][:9]
    if isinstance(raw.get("prod_patterns"), list):
        cfg["prod_patterns"] = [str(x).lower() for x in raw["prod_patterns"] if str(x).strip()]
    if isinstance(raw.get("noise_patterns"), list):
        cfg["noise_patterns"] = [str(x) for x in raw["noise_patterns"] if str(x).strip()]
    if isinstance(raw.get("default_tail"), int) and raw["default_tail"] > 0:
        cfg["default_tail"] = raw["default_tail"]
    if isinstance(raw.get("refresh_seconds"), (int, float)) and raw["refresh_seconds"] >= 0:
        cfg["refresh_seconds"] = float(raw["refresh_seconds"])
    if isinstance(raw.get("readonly"), bool):
        cfg["readonly"] = raw["readonly"]
    return cfg


def save_user_config(cfg: dict[str, Any], path: str | Path | None = None) -> Path:
    """Persist user preferences (never credentials/tokens) to JSON."""
    target = Path(path) if path else default_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target


def split_context(ctx: str) -> tuple[str, str, str]:
    """(project, cluster, user) of a context. `oc login` names it project/api-my-cluster:6443/user.

    The project is the one the context was made in, not necessarily the one we are in now.
    Any other name, also one with slashes, is taken as the name of the cluster: nothing of it may
    get lost, because the production lock looks at it.
    """
    parts = ctx.split("/")
    if len(parts) != 3 or not re.search(r".:\d+$", parts[1]):
        return "", ctx, ""
    return parts[0], re.sub(r"^api[-.]|:\d+$", "", parts[1]), parts[2]


def is_prod_target(ctx: str, ns: str, cfg: dict[str, Any], cluster: str = "") -> bool:
    """Does a word in the names of context, project or cluster begin like one of the patterns?"""
    patterns = cfg.get("prod_patterns") or DEFAULT_PROD_PATTERNS
    haystack = " ".join((*split_context(ctx)[1:], ns, cluster)).lower()
    for pat in patterns:
        p = pat.lower().strip()
        if not p:
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(p), haystack):
            return True
    return False


def parse_options(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="logscope",
        description="Logscope v2 | k9s-style OpenShift TUI & Java/Spring Boot log viewer.",
    )
    src = p.add_mutually_exclusive_group()
    src.add_argument(
        "--demo",
        action="store_true",
        help="run offline with an interactive simulated OpenShift cluster & Spring Boot logs",
    )
    src.add_argument(
        "--file",
        "-F",
        action="append",
        help="read a local log snapshot (repeatable), '-' for stdin with --print",
    )
    src.add_argument(
        "--pod",
        action="append",
        help=f"read specific pod(s) directly (repeat up to {MAX_PODS} times)",
    )
    p.add_argument("--container", "-c", help="container for --pod")
    p.add_argument("--context", help="oc context, defaults to the current context")
    ns = p.add_mutually_exclusive_group()
    ns.add_argument("--env", type=str.upper, help="use a configured profile shortcut (e.g. SIT, UAT)")
    ns.add_argument("-n", "--namespace", help="OpenShift project / namespace name")
    p.add_argument(
        "--view",
        choices=VIEW_NAMES,
        default="",
        help="initial view (default: pods, or logs for --pod/--file)",
    )
    p.add_argument("--tail", type=int, default=2000, help="initial lines per pod (default 2000)")
    p.add_argument("--since", type=duration, default="", help="history window for oc, e.g. 30m, 2h")
    p.add_argument("--previous", action="store_true", help="previous container snapshot")
    p.add_argument("--snapshot", action="store_true", help="do not follow oc logs")
    p.add_argument("--limit", type=int, help=f"retained events across all sources (default 16000, for --file {FULL_EVENTS})")
    p.add_argument("--search", "-S", default="", help="initial log search query")
    p.add_argument("--issues", action="store_true", help="start log view filtered to warnings/errors/exceptions")
    p.add_argument("--encoding", default="auto", help="file decoding (default UTF-8 or UTF-16 BOM)")
    p.add_argument("--readonly", action="store_true", help="disable write actions (restart, delete, exec)")
    p.add_argument(
        "--allow-prod-writes",
        action="store_true",
        help="allow confirmed write actions even on prod-matching namespaces",
    )
    p.add_argument("--no-mouse", action="store_true", help="leave selecting text with the mouse to the console window")
    p.add_argument("--config", default="", help="path to JSON config file (default ~/.logscope.json)")
    p.add_argument("--refresh", type=float, default=-1.0, help="resource auto-refresh seconds (0 to disable)")
    p.add_argument("--print", dest="batch", action="store_true", help="print matches from --file/--demo and exit")
    p.add_argument("--version", action="version", version=f"Logscope {VERSION}")

    opts = p.parse_args(argv)
    if opts.limit is None:
        opts.limit = FULL_EVENTS if opts.file else 16000
    if min(opts.tail, opts.limit) < 1:
        p.error("--tail and --limit must be positive")
    if opts.pod and (len(opts.pod) > MAX_PODS or len(opts.pod) != len(set(opts.pod))):
        p.error(f"Choose up to {MAX_PODS} distinct pods.")
    if opts.container and not opts.pod:
        p.error("--container requires --pod")
    if opts.batch and not (opts.file or opts.demo):
        p.error("--print needs --file, --file - or --demo")
    if opts.file and "-" in opts.file and not opts.batch:
        p.error("Use --print with --file -")
    if opts.env and opts.context:
        p.error("Use a profile context with --env or specify --context with -n.")
    if opts.file and (opts.namespace or opts.context or opts.env or opts.previous or opts.since):
        p.error("Local --file mode cannot use cluster source options.")
    return opts


# ==========================================================================
# Module: terminal.py
# ==========================================================================

# Palette: (fg_idx, bg_idx) mapped to 16-color Win32 Console & 24-bit TrueColor RGB.
INK: dict[str, tuple[int, int]] = {
    "text": (7, 0),
    "muted": (8, 0),
    "accent": (11, 0),
    "white": (15, 0),
    "tag": (0, 11),
    "bar": (15, 1),
    "focus": (15, 1),
    "pill": (0, 14),
    "WARN": (14, 0),
    "ERROR": (12, 0),
    "FATAL": (15, 4),
    "INFO": (10, 0),
    "DEBUG": (13, 0),
    "TRACE": (9, 0),
    "bad": (12, 0),
    "dimbar": (11, 1),
    "hit": (0, 14),
    "ok": (10, 0),
    "prod_tag": (15, 4),
    "prod_badge": (4, 15),
    "ro_tag": (0, 14),
    "demo_tag": (0, 13),
    "cmd": (15, 1),
    "border": (8, 0),
    "colhead": (8, 0),
    "bar_muted": (7, 1),
    "bar_ok": (10, 1),
    "bar_warn": (14, 1),
    "bar_err": (12, 1),
    "header_key": (11, 0),
    "header_val": (15, 0),
    "yaml_key": (11, 0),
    "yaml_val": (15, 0),
    "pod0": (11, 0),
    "pod1": (10, 0),
    "pod2": (13, 0),
    "pod3": (14, 0),
    "pod4": (9, 0),
    "pod5": (6, 0),
}

# The same meaning drawn on the navy bar, so a selected row keeps its status colours.
ON_BAR: dict[str, str] = {
    "text": "focus",
    "white": "focus",
    "muted": "bar_muted",
    "accent": "dimbar",
    "ok": "bar_ok",
    "INFO": "bar_ok",
    "WARN": "bar_warn",
    "ERROR": "bar_err",
    "DEBUG": "focus",
    "TRACE": "bar_muted",
}

# Pairs the classic 16-colour console cannot show legibly: pure blue on black, red on blue.
CLASSIC_PAIRS: dict[tuple[int, int], tuple[int, int]] = {(9, 0): (3, 0), (12, 1): (15, 4)}

ELLIPSIS = "~"  # ASCII on purpose: old Windows console fonts lack many symbols

# An empty first cell with one of these says: this row goes on with the one above. Copying puts it back together.
JOINTS: dict[str, str] = {"next_word": " ", "same_word": ""}

RGB = [
    "0f141d",  # 0  bg dark slate
    "1f3a56",  # 1  selection / bar navy
    "25814c",  # 2  deep green
    "17bcc6",  # 3  teal
    "a82848",  # 4  crimson bg (FATAL / PROD)
    "8f52b3",  # 5  purple
    "e59956",  # 6  warm orange
    "c7d2de",  # 7  default text
    "7e91a8",  # 8  muted gray-blue
    "8ab4f8",  # 9  sky blue (TRACE)
    "72dca0",  # 10 mint green (INFO / Running)
    "56e0d4",  # 11 cyan accent (k9s vibe)
    "ff7b89",  # 12 coral red (ERROR / Crash)
    "caa6f7",  # 13 lavender (DEBUG / DEMO)
    "ffd166",  # 14 amber gold (WARN / hit)
    "f1f6fc",  # 15 bright white
]
ANSI_MAP = [0, 4, 2, 6, 1, 5, 3, 7]


def _supports_truecolor() -> bool:
    if os.environ.get("LOGSCOPE_COLORS") == "16":
        return False
    if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        return True
    if os.environ.get("WT_SESSION"):
        return True
    if os.environ.get("TERM_PROGRAM", "") in ("vscode", "iTerm.app", "WezTerm", "Hyper"):
        return True
    # Plain powershell.exe sets none of these; its console has 24-bit colour since Windows 10 1703.
    return WINDOWS and sys.getwindowsversion().build >= 15063


def _sgr(idx: int, bg: bool) -> str:
    if _supports_truecolor():
        hex_rgb = RGB[idx]
        r, g, b = int(hex_rgb[0:2], 16), int(hex_rgb[2:4], 16), int(hex_rgb[4:6], 16)
        return f"{48 if bg else 38};2;{r};{g};{b}"
    return str((40 if bg else 30) + (60 if idx >= 8 else 0) + ANSI_MAP[idx % 8])


def ink_pair(style: str, truecolor: bool) -> tuple[int, int]:
    pair = INK[style]
    return pair if truecolor else CLASSIC_PAIRS.get(pair, pair)


CODES: dict[str, str] = {
    k: f"\033[{_sgr(fg, False)};{_sgr(bg, True)}m"
    for k in INK
    for fg, bg in [ink_pair(k, _supports_truecolor())]
}


def char_width(c: str) -> int:
    if ord(c) < 128:
        return 1
    # Combining marks, variation selectors and joiners take no cell of their own.
    if unicodedata.category(c) in ("Mn", "Me", "Cf") and c != "\u00ad":
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def text_width(s: str) -> int:
    if s.isascii():
        return len(s)
    return sum(char_width(c) for c in s)


def clip_text(s: str, n: int, pad: bool = False) -> str:
    if n <= 0:
        return ""
    if s.isascii():
        return s[:n].ljust(n) if pad else s[:n]
    used = 0
    for i, c in enumerate(s):
        w = char_width(c)
        if used + w > n:
            s = s[:i]
            break
        used += w
    return s + (" " * (n - used) if pad else "")


def elide_text(s: str, n: int, tail: int = 0, pad: bool = False) -> str:
    """Fit s into n cells and mark the cut; `tail` cells survive at the end (pod hash, image tag)."""
    if text_width(s) > n > 0:
        tail = max(0, min(tail, n - 7))
        end = clip_text(s[::-1], tail)[::-1]
        s = clip_text(s, n - 1 - tail) + ELLIPSIS + end
    return clip_text(s, n, pad)


def fit_row(row: list[tuple[str, str]], n: int) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    remaining = n
    for value, key in row:
        if key in JOINTS:
            result.append(("", key))
            continue
        if remaining <= 0:
            break
        text = clip_text(clean(str(value)).replace("\n", " "), remaining)
        if text:
            result.append((text, key if key in INK else "text"))
            remaining -= text_width(text)
    if remaining > 0:
        fill_style = row[-1][1] if row else "text"
        if fill_style not in ("bar", "focus", "dimbar", "cmd", "prod_tag"):
            fill_style = "text"
        result.append((" " * remaining, fill_style))
    return result


def wrap_text(text: str, n: int, hang: bool = False, first: int = 0) -> Iterator[str]:
    """Cut lines into pieces of at most n cells, after a space or comma unless that wastes half the width.

    With `hang`, the pieces after the first are indented like the line they belong to.
    `first` is the width of the very first piece, if that has less room.
    """
    width = max(1, n)
    for line in text.split("\n"):
        indent = " " * min(len(line) - len(line.lstrip(" ")), width // 2) if hang else ""
        start, lead = 0, ""
        while True:
            room, first = first or width - len(lead), 0
            part = clip_text(line[start : start + room], room) or line[start : start + 1]
            end = start + len(part)
            if end < len(line) and line[end] != " ":
                cut = part.rfind(" ") + 1
                if cut <= len(part) // 2:  # JSON and lists of columns have no spaces
                    cut = max(map(part.rfind, ",;&")) + 1
                if cut > len(part) // 2:
                    end = start + cut
            yield lead + line[start:end]
            while hang and end < len(line) and line[end] == " ":
                end += 1
            if end >= len(line):
                break
            start, lead = end, indent


def flow_text(text: str, n: int, first: int = 0) -> list[tuple[str, str]]:
    """Wrapped into (piece, joint): the joint tells whether a new word begins here or the last one goes on."""
    pieces: list[tuple[str, str]] = []
    space = True
    for piece in wrap_text(text, n, first=first):
        joint = "next_word" if space or piece.startswith(" ") else "same_word"
        space = piece.endswith(" ")
        if not pieces or piece.strip():
            pieces.append((piece.strip() if pieces else piece.rstrip(), joint))
    return pieces


def flow_cells(row: list[tuple[str, str]], n: int, first: int = 0) -> list[list[tuple[str, str]]]:
    """A row wrapped like `flow_text`. The styles stay, also where a word is cut in two."""
    text = "".join(part for part, _ in row)
    rows: list[list[tuple[str, str]]] = []
    start = 0
    for piece, joint in flow_text(text, n, first):
        start = text.index(piece, start)
        cells, at = [("", joint)] if rows else [], 0
        for part, style in row:
            cells.append((part[max(0, start - at) : max(0, start + len(piece) - at)], style))
            at += len(part)
        rows.append([cell for cell in cells if cell[0] or cell[1] in JOINTS])
        start += len(piece)
    return rows


def one(text: str, style: str = "text") -> list[tuple[str, str]]:
    return [(text, style)]


def highlight_text(
    text: str,
    terms: Iterable[str] = (),
    style: str = "text",
    regexes: Iterable[re.Pattern[str]] = (),
) -> list[tuple[str, str]]:
    # Match each pattern on its own: joining user regexes breaks their group numbers and flags.
    words = [re.escape(t) for t in terms if t][:18]
    patterns = [re.compile("|".join(words), re.I)] if words else []
    patterns += list(regexes)[:6]
    spans = sorted(m.span() for rx in patterns for m in rx.finditer(text) if m.end() > m.start())
    out: list[tuple[str, str]] = []
    pos = 0
    for start, end in spans:
        if end <= pos:
            continue
        start = max(start, pos)
        if start > pos:
            out.append((text[pos:start], style))
        out.append((text[start:end], "hit"))
        pos = end
    if pos < len(text) or not out:
        out.append((text[pos:], style))
    return out


def cut_cells(row: str, start: int, end: int) -> str:
    """The characters of a line that lie in these cells; wide ones take two."""
    out, at = "", 0
    for c in row:
        if start <= at < end:
            out += c
        at += char_width(c)
    return out


def mark_cells(row: list[tuple[str, str]], start: int, end: int) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    at = 0
    for text, style in row:
        width = text_width(text)
        parts = (cut_cells(text, 0, start - at), cut_cells(text, start - at, end - at), cut_cells(text, end - at, width))
        out += [(part, look) for part, look in zip(parts, (style, "tag", style)) if part]
        at += width
    return out


def word_cells(row: str, cell: int) -> tuple[int, int] | None:
    """(first cell, cell after the last) of the name, number or address at this cell."""
    for m in re.finditer(r"[\w./:@%+~?&=#-]+", row):
        start = text_width(row[: m.start()])
        end = start + text_width(m[0].rstrip(".:"))
        if start <= cell < end:
            return start, end
    return None


class Terminal:
    """Cross-platform terminal I/O with row-diff rendering & suspend/resume."""

    def __init__(self, mouse: bool = False) -> None:
        self.mouse = mouse  # off: selecting text is left to the console, as in any other program
        self.lines: list[list[tuple[str, str]]] = []  # what the app wants to be on screen
        self.shown: list[list[tuple[str, str]]] = []  # the same cut to the window; stays put while selecting
        self.queued: list[str] = []
        self.anchor: tuple[int, int] | None = None  # (row, cell) where the left button went down
        self.marked: tuple[tuple[int, int], tuple[int, int]] | None = None
        self._holding = False  # the button is down, so the text under it must not move
        self._stale = False
        self._clicks = 0
        self._clicked_at = 0.0
        self._mark_until = 0.0
        self.message = ""
        self._message_until = 0.0
        self.input = None
        self.input_mode = 0
        self.old: list[list[tuple[str, str]]] = []
        self.legacy = False
        self.pending = b""
        self._active = False
        self.handle = None
        self.win = None
        self.mode = 0
        self.info = None
        self.attr = 7
        self.saved = None

    @property
    def sep_h(self) -> str:
        return "-" if self.legacy else "─"

    @property
    def sep_v(self) -> str:
        return "|" if self.legacy else "│"

    @property
    def pointer(self) -> str:
        return ">" if self.legacy or WINDOWS else "▸"

    def __enter__(self) -> Terminal:
        self._enter_screen()
        return self

    def __exit__(self, *_: object) -> None:
        self._leave_screen()

    def _enter_screen(self) -> None:
        if self._active:
            return
        self.old = []
        self.legacy = False
        self.pending = b""
        if WINDOWS:
            import ctypes as ct
            from ctypes import wintypes as wt
            import msvcrt

            self.handle = wt.HANDLE(msvcrt.get_osfhandle(sys.stdout.fileno()))
            self.win = ct.windll.kernel32
            mode = wt.DWORD()
            if not self.win.GetConsoleMode(self.handle, ct.byref(mode)):
                raise ValueError(
                    "Interactive console required. Run in VS Code Terminal, PowerShell, "
                    "or 'winpty python logscope.py' in Git Bash (or pass --print with --file)."
                )
            self.mode = mode.value
            if not self.win.SetConsoleMode(self.handle, self.mode | 4):
                self.legacy = True
                self.info = (ct.c_short * 11)()
                if not self.win.GetConsoleScreenBufferInfo(self.handle, ct.byref(self.info)):
                    raise ValueError("Cannot read Windows console buffer. Use --print.")
                self.attr = self.info[4]
            self.input = wt.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno()))
            if self.mouse and self.win.GetConsoleMode(self.input, ct.byref(mode)):
                self.input_mode = mode.value | 0x80
                # Mouse events on, QuickEdit off: with it the console keeps the mouse to itself.
                self.win.SetConsoleMode(self.input, (self.input_mode | 0x10) & ~0x40)
        else:
            import termios
            import tty

            self.saved = termios.tcgetattr(0)
            tty.setcbreak(0)
            attrs = termios.tcgetattr(0)
            attrs[0] &= ~(termios.IXON | termios.IXOFF)
            attrs[3] &= ~termios.IEXTEN
            termios.tcsetattr(0, termios.TCSANOW, attrs)
        if not self.legacy:
            mouse = "\033[?1002h\033[?1006h" if self.mouse and not WINDOWS else ""
            sys.stdout.write("\033[?1049h\033[?25l\033[2J" + mouse)
            sys.stdout.flush()
        self._active = True

    def _leave_screen(self) -> None:
        if not self._active:
            return
        self._drop_selection()
        self.message = ""
        try:
            if not self.legacy:
                mouse = "\033[?1006l\033[?1002l" if self.mouse and not WINDOWS else ""
                sys.stdout.write(mouse + "\033[0m\033[?25h\033[?1049l")
                sys.stdout.flush()
            else:
                self.win.SetConsoleTextAttribute(self.handle, self.attr)
                self.old = []
                self.draw([])
                self.win.SetConsoleTextAttribute(self.handle, self.attr)
                self.win.SetConsoleCursorPosition(self.handle, self.info[5] | (self.info[6] << 16))
        finally:
            if WINDOWS and self.win is not None:
                self.win.SetConsoleMode(self.handle, self.mode)
                if self.input_mode:
                    self.win.SetConsoleMode(self.input, self.input_mode)
            elif not WINDOWS and self.saved is not None:
                import termios

                termios.tcsetattr(0, termios.TCSADRAIN, self.saved)
            self._active = False

    def suspend(self) -> None:
        """Temporarily yield terminal to an interactive child process (e.g. oc rsh)."""
        self._leave_screen()

    def resume(self) -> None:
        """Re-enter alternate screen and force full redraw."""
        self._enter_screen()
        self.old = []

    def invalidate(self) -> None:
        self.old = []

    def size(self) -> tuple[int, int]:
        if self.legacy and self.win is not None:
            self.win.GetConsoleScreenBufferInfo(self.handle, self.info)
            return max(1, self.info[7] - self.info[5]), max(1, self.info[8] - self.info[6] + 1)
        w, h = shutil.get_terminal_size((120, 34))
        return max(1, w - 1), max(1, h)

    def draw(self, lines: list[list[tuple[str, str]]]) -> None:
        self.lines = lines
        if not self._holding and self.marked is None:
            self._paint()

    def _paint(self) -> None:
        w, h = self.size()
        self._stale = False
        if not self._holding and self.marked is None:
            self.shown = [fit_row(self.lines[i] if i < len(self.lines) else [], w) for i in range(h)]
        frame = list(self.shown)
        for y, start, end in self._marked_cells():
            frame[y] = mark_cells(frame[y], start, end)
        if self.message and frame:
            frame[-1] = fit_row([(f" {self.message} ", "pill"), ("", "bar")], w)
        chunks: list[str] = []
        for y, row in enumerate(frame):
            if y < len(self.old) and row == self.old[y]:
                continue
            if self.legacy and self.win is not None:
                import ctypes as ct

                pos = self.info[5] | ((self.info[6] + y) << 16)
                self.win.SetConsoleCursorPosition(self.handle, pos)
                for value, style in row:
                    if style in JOINTS:
                        continue
                    fg, bg = ink_pair(style, truecolor=False)
                    self.win.SetConsoleTextAttribute(self.handle, fg | (bg << 4))
                    cnt = ct.c_ulong()
                    utf16_len = len(value.encode("utf-16-le")) // 2
                    self.win.WriteConsoleW(self.handle, ct.c_wchar_p(value), utf16_len, ct.byref(cnt), None)
            else:
                # Rows stop one cell short to avoid auto-wrap; erase-to-end paints that last column.
                chunks.append(f"\033[{y + 1};1H" + "".join(CODES[key] + val for val, key in row if val) + "\033[K")
        self.old = frame
        if chunks:
            sys.stdout.write("".join(chunks))
            sys.stdout.flush()

    def _marked_cells(self) -> list[tuple[int, int, int]]:
        """(row, first cell, cell after the last) of the selection, which runs on from line to line."""
        if self.marked is None:
            return []
        (top, left), (bottom, right) = sorted(self.marked)
        return [
            (y, left if y == top else 0, right + 1 if y == bottom else self.size()[0])
            for y in range(top, min(bottom + 1, len(self.shown)))
        ]

    def _drop_selection(self) -> None:
        self.anchor = self.marked = None
        self._holding = False

    def _tidy(self) -> None:
        """Take the selection and the message off the screen when their time is over."""
        now = time.monotonic()
        if self.marked and not self._holding and now >= self._mark_until:
            self._drop_selection()
            self._stale = True
        if self.message and now >= self._message_until:
            self.message = ""
            self._stale = True
        if self._stale:
            self._paint()

    def _on_mouse(self, what: str, x: int, y: int) -> str:
        """One event of the mouse. Returns the key it stands for, if any."""
        if what in ("up", "down"):
            self.queued += [what] * 2
            return what
        if what == "paste" or not self.shown:
            return what if what == "paste" else ""
        spot = max(0, min(y, len(self.shown) - 1)), max(0, min(x, self.size()[0] - 1))
        if what == "press":
            now = time.monotonic()
            again = spot == self.anchor and now - self._clicked_at < 0.5
            self._clicks = self._clicks + 1 if again else 1
            self._clicked_at = now
            self.anchor, self.marked, self._holding = spot, None, True
            row = "".join(text for text, _ in self.shown[spot[0]])
            if self._clicks == 2:
                found = word_cells(row, spot[1])
                self.marked = ((spot[0], found[0]), (spot[0], found[1] - 1)) if found else None
            elif self._clicks > 2:
                top = bottom = spot[0]
                while top and self._joint(top) is not None:
                    top -= 1
                while bottom + 1 < len(self.shown) and self._joint(bottom + 1) is not None:
                    bottom += 1
                self.marked = (top, 0), (bottom, self.size()[0] - 1)
            self._stale = True
        elif what == "drag" and self._holding and self._clicks == 1 and self.anchor is not None:
            if self.marked or spot != self.anchor:
                self.marked = self.anchor, spot
                self._stale = True
        elif what == "release" and self._holding:
            self._holding = False
            self._stale = True
            if self.marked:
                self._copy_selection()
        return ""

    def _joint(self, y: int) -> str | None:
        """What was between this row and the one above before they were wrapped. None if they are two lines."""
        return JOINTS.get(self.shown[y][0][1]) if self.shown[y] else None

    def _copy_selection(self) -> None:
        lines: list[str] = []
        for y, start, end in self._marked_cells():
            line = cut_cells("".join(text for text, _ in self.shown[y]), start, end).rstrip()
            joint = self._joint(y) if lines else None
            if joint is None:
                lines.append(line)
            else:
                lines[-1] += joint + line.lstrip()
        text = "\n".join(lines).strip("\n") if len(lines) > 1 else lines[0].strip()
        self._mark_until = time.monotonic() + 0.6  # long enough to see what was taken
        self._message_until = time.monotonic() + 3
        if not text.strip():
            return
        try:
            copy_to_clipboard(text)
            what = f"{len(lines)} lines" if len(lines) > 1 else text
            cut = f"   ({ELLIPSIS} stands for a part that did not fit)" if ELLIPSIS in text else ""
            self.message = f"Copied: {elide_text(what, max(10, self.size()[0] - 12 - len(cut)))}{cut}"
        except (OSError, ValueError, subprocess.SubprocessError) as err:
            self.message = f"Not copied: {err}"

    def key(self, wait: float = 0.06) -> str:
        """The next key, or "" if none comes in time. The mouse is dealt with in passing."""
        if self.queued:
            return self.queued.pop(0)
        until = time.monotonic() + wait
        while True:
            self._tidy()
            k = self._read_input(max(0.0, until - time.monotonic()))
            if k:
                if k not in ("up", "down", "paste") and (self._holding or self.marked):
                    self._drop_selection()
                    self._stale = True
                return k
            if time.monotonic() >= until:
                self._tidy()
                return ""

    def _read_console_mouse(self) -> str | None:
        """Windows: take the next event if it is not a key. None when the keyboard is next, or nothing."""
        import ctypes as ct

        event, count = (ct.c_ubyte * 20)(), ct.c_ulong()
        while self.win.PeekConsoleInputW(self.input, event, 1, ct.byref(count)) and count.value:
            kind, down, _, code = struct.unpack_from("<H2xiHH", event)
            if kind == 1 and down and code not in (16, 17, 18, 20, 91, 92, 144, 145):  # not only Shift, Ctrl, ...
                return None
            self.win.ReadConsoleInputW(self.input, event, 1, ct.byref(count))
            if kind != 2:
                continue
            _, x, y, buttons, _, flags = struct.unpack("<H2xhhIII", event)
            if flags & 4:
                return self._on_mouse("down" if buttons & 0x80000000 else "up", x, y)
            info = (ct.c_short * 11)()
            self.win.GetConsoleScreenBufferInfo(self.handle, info)
            x, y = x - info[5], y - info[6]
            if buttons & 6 and not flags & 1:
                return self._on_mouse("paste", x, y)
            if buttons & 1:
                self._on_mouse("drag" if flags & 1 else "press", x, y)
            else:
                self._on_mouse("release", x, y)  # also if it was let go outside the window
        return None

    def _read_input(self, wait: float) -> str:
        if WINDOWS:
            import msvcrt

            until = time.monotonic() + wait
            while True:
                if self.mouse and self.input_mode:
                    k = self._read_console_mouse()
                    if k:
                        return k
                    if self._stale:
                        self._paint()
                if msvcrt.kbhit():
                    break
                if time.monotonic() >= until:
                    return ""
                time.sleep(0.01)
            c = msvcrt.getwch()
            if c in ("\x00", "\xe0"):
                ext = msvcrt.getwch()
                return {
                    "H": "up",
                    "P": "down",
                    "K": "left",
                    "M": "right",
                    "G": "home",
                    "O": "end",
                    "I": "pgup",
                    "Q": "pgdn",
                    "S": "del",
                }.get(ext, "")
        else:
            if not self.pending:
                if not select.select([0], [], [], wait)[0]:
                    return ""
                self.pending = os.read(0, 8192)
                if not self.pending:
                    raise KeyboardInterrupt
            if self.pending.startswith(b"\033"):
                if len(self.pending) == 1 and select.select([0], [], [], 0.025)[0]:
                    self.pending += os.read(0, 8192)
                if len(self.pending) >= 2 and self.pending[1:2] in (b"[", b"O"):
                    if len(self.pending) < 3 and select.select([0], [], [], 0.025)[0]:
                        self.pending += os.read(0, 8192)
                    while re.fullmatch(rb"\x1b\[<[0-9;]*", self.pending) and select.select([0], [], [], 0.025)[0]:
                        self.pending += os.read(0, 8192)
                    m = re.match(rb"\x1b\[<(\d+);(\d+);(\d+)([Mm])", self.pending)
                    if m:
                        self.pending = self.pending[m.end() :]
                        button, x, y = (int(n) for n in m.groups()[:3])
                        button &= ~28  # Shift, Alt and Ctrl
                        if button & 64:
                            what = {64: "up", 65: "down"}.get(button, "")
                        elif button & 3:
                            what = "paste" if button in (1, 2) and m[4] == b"M" else ""
                        else:
                            what = "release" if m[4] == b"m" else "drag" if button & 32 else "press"
                        return self._on_mouse(what, x - 1, y - 1) if what else ""
                    m = re.match(rb"\x1b(?:\[|O)[0-9;]*[A-Za-z~]", self.pending)
                    if m:
                        seq = m.group(0)
                        self.pending = self.pending[len(seq) :]
                        tail = seq[2:]
                        return {
                            b"A": "up",
                            b"B": "down",
                            b"C": "right",
                            b"D": "left",
                            b"Z": "btab",
                            b"5~": "pgup",
                            b"6~": "pgdn",
                            b"H": "home",
                            b"F": "end",
                            b"1~": "home",
                            b"4~": "end",
                            b"3~": "del",
                        }.get(tail, "")
            b = self.pending[0]
            n = 1 if b < 192 else 2 if b < 224 else 3 if b < 240 else 4
            while len(self.pending) < n and select.select([0], [], [], 0.03)[0]:
                chunk = os.read(0, 8192)
                if not chunk:
                    break
                self.pending += chunk
            c = self.pending[:n].decode("utf-8", "replace")
            self.pending = self.pending[n:]

        if c == "\x03":
            raise KeyboardInterrupt
        return {
            "\r": "enter",
            "\n": "enter",
            "\b": "back",
            "\x7f": "back",
            "\x1b": "esc",
            "\t": "tab",
            "\x04": "ctrl+d",
            "\x06": "ctrl+f",
            "\x0b": "ctrl+k",
            "\x0c": "ctrl+l",
            "\x12": "ctrl+r",
            "\x13": "ctrl+s",
            "\x15": "ctrl+u",
        }.get(c, c)


def copy_to_clipboard(text: str) -> None:
    if WINDOWS:
        cmd = [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "clip.exe")]
        data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-16-le")
    else:
        cmd = next(
            (
                v
                for v in (
                    ["pbcopy"],
                    ["wl-copy"],
                    ["xclip", "-selection", "clipboard"],
                    ["xsel", "--clipboard", "--input"],
                    ["clip.exe"],
                )
                if shutil.which(v[0])
            ),
            None,
        )
        if not cmd:
            raise ValueError("No clipboard utility found. Use Ctrl+S / W to export to a file.")
        data = text.encode("utf-16-le" if cmd[0] == "clip.exe" else "utf-8")
    r = subprocess.run(cmd, input=data, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=4)
    if r.returncode:
        raise ValueError("Clipboard unavailable or blocked on this VDI. Use Ctrl+S / W to save file.")


def clipboard_line() -> str:
    """The first line of the clipboard, or "" if there is no text in it."""
    text = ""
    if WINDOWS:
        import ctypes as ct

        user, kernel = ct.WinDLL("user32"), ct.WinDLL("kernel32")
        user.GetClipboardData.restype = kernel.GlobalLock.restype = ct.c_void_p
        kernel.GlobalLock.argtypes = kernel.GlobalUnlock.argtypes = [ct.c_void_p]
        if user.OpenClipboard(None):
            try:
                data = user.GetClipboardData(13)  # as Unicode text
                place = kernel.GlobalLock(data) if data else None
                if place:
                    text = ct.wstring_at(place)
                    kernel.GlobalUnlock(data)
            finally:
                user.CloseClipboard()
    else:
        for cmd in (["pbpaste"], ["wl-paste", "-n"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]):
            if shutil.which(cmd[0]):
                r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=4)
                text = r.stdout.decode("utf-8", "replace") if not r.returncode else ""
                break
    return clean(next((line for line in text.splitlines() if line.strip()), "")).strip()


def new_names(path_str: str) -> Iterator[Path]:
    """The wanted name, then the same with a number: an existing file is never replaced."""
    try:
        wanted = Path(path_str).expanduser()
    except RuntimeError:  # ~name, but there is no such user
        raise ValueError(f"Cannot save as '{path_str}'. Try a name without '~'.") from None
    if not wanted.is_absolute():
        wanted = Path.cwd() / wanted
    wanted.parent.mkdir(parents=True, exist_ok=True)
    yield wanted
    for number in itertools.count(2):
        yield wanted.with_stem(f"{wanted.stem}-{number}")


def export_to_file(path_str: str, content: str | bytes) -> tuple[Path, int]:
    """Write a new file and return its name and size."""
    raw = content.encode("utf-8") if isinstance(content, str) else content
    for target in new_names(path_str):
        with contextlib.suppress(FileExistsError), open(target, "xb") as out:
            out.write(raw)
            return target, len(raw)


# ==========================================================================
# Module: log_engine.py
# ==========================================================================

ISO = r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?"
OC_STAMP = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z) (.*)$")
STAMP = re.compile(r"^\s*\[?(" + ISO + r"|\d\d:\d\d:\d\d(?:[.,]\d+)?)\]?")
LEVEL = re.compile(r"\b(TRACE|DEBUG|INFO|NOTICE|WARN(?:ING)?|ERROR|FATAL|SEVERE|CRITICAL)\b", re.I)
PROBLEM = re.compile(
    r"(?:\b\w*(?:Exception|Error)\b|\bCaused by:|\bTraceback \(most recent call last\))",
    re.I,
)
FRAME = re.compile(
    r"^\s*(?:at\s+\S+\(|Caused by:|Suppressed:|\.{3} \d+ (?:more|common)|"
    r'Wrapped by:|File ".+", line \d+|Exception in thread )'
)
EXCLASS = re.compile(
    r"^\s*(?:(?:Caused by|Suppressed|Wrapped by):\s*)?([\w.$]+(?:Exception|Error)|Exception|Error)(?::|$)"
)
IDKEY = re.compile(
    r"""(?ix)(?<!\w)["']?((?:x[-_])?(?:b3[-_])?(?:trace|correlation|transaction|request|span)[-_.]?id|traceparent|tid|cid)["']?\s*[:=]\s*["']?([a-z0-9_./:+-]{3,200})"""
)
BRACKET = re.compile(r"\[([^\]\r\n]{1,300})\]")
HEXID = re.compile(r"^[0-9a-fA-F]{12,64}$|^[\da-fA-F]{8}-(?:[\da-fA-F]{4}-){3}[\da-fA-F]{12}$")

# Custom Spring Boot + MDC + line format (from Logscope v1)
SPRING = re.compile(
    r"^\s*(" + ISO + r")\s+(?:-\s*)?([A-Z]+)\s+\[([^\]]*)\]\s*(\d*)\s*"
    r"---\s*\[([^\]]*)\]\s*([^:]+):\s*(\d+|\?)\s*:\s?(.*)$"
)
# Standard Spring Boot / Logback default format:
# 2026-12-26T10:01:02.123Z  INFO 1 --- [app] [nio-8080-exec-1] c.e.Foo : message
SPRING_STD = re.compile(
    r"^\s*(" + ISO + r")\s+([A-Z]+)\s+(\d+)\s+---\s*(?:\[([^\]]*)\]\s+)?\[([^\]]*)\]\s+([^\s:]+)\s*:\s?(.*)$"
)

MDC = ("app", "traceId", "spanId", "authId", "bizId")
FIELDS: dict[str, str] = {
    k.lower(): k for k in MDC + ("pid", "thread", "logger", "line", "pod", "level", "time", "msg")
}
FIELDS.update(trace="traceId", span="spanId", biz="bizId", auth="authId", service="app")

LOG_MODES = ("ALL", "ISSUES", "ERROR+", "WARN", "BOOKMARKS")
TOKEN_RE = re.compile(r'(-?)"([^"]+)"|(\S+)')
POD_STYLES = ("pod0", "pod1", "pod2", "pod3", "pod4", "pod5")


def normalize_level(level: str) -> str:
    s = str(level).upper()
    return {"WARNING": "WARN", "SEVERE": "ERROR", "CRITICAL": "FATAL"}.get(s, s)


def ids_in(text: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for m in IDKEY.finditer(text):
        key, value = m.groups()
        if value.lower() in ("null", "none", "unknown", "undefined", "---"):
            continue
        if key.lower() == "traceparent" and len(value.split("-")) >= 3:
            value = value.split("-")[1]
        pairs.append((key, value))
    for group in BRACKET.findall(text[:1800]):
        cols = [s.strip() for s in re.split(r"[,\s]+", group)]
        if len(cols) in (2, 3, 4) and HEXID.match(cols[-1]) and HEXID.match(cols[-2]):
            pairs.extend([("traceId", cols[-2]), ("spanId", cols[-1])])
        elif len(cols) >= 3 and cols[1] and HEXID.match(cols[1]):
            pairs.append(("traceId", cols[1]))
        elif len(cols) == 1 and HEXID.match(cols[0]):
            pairs.append(("id", cols[0]))
    result: dict[str, str] = {}
    order = ["trace", "correlation", "transaction", "request", "tid", "cid", "id", "span"]
    for k, v in sorted(pairs, key=lambda p: next((i for i, a in enumerate(order) if a in p[0].lower()), 99)):
        if v not in result:
            result[v] = k
    return list(result.items())


def split_line(raw: str) -> tuple[str, str, str]:
    s = clean(raw.rstrip("\r\n"))
    m = OC_STAMP.match(s)
    return (s, m[1], m[2]) if m else (s, "", s)


def is_continuation_line(s: str) -> bool:
    t = s.lstrip()
    if STAMP.match(s) or LEVEL.match(t) or t.startswith("{"):
        return False
    return bool(FRAME.match(s) or EXCLASS.match(s) or not t or s[:1].isspace())


def short_time(stamp: str) -> str:
    m = re.search(r"\d\d:\d\d:\d\d(?:[.,]\d+)?", str(stamp))
    return m[0][:12].replace(",", ".") if m else ""


def _json_fields(body: str) -> dict[str, Any]:
    try:
        obj = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _from_keys(obj: dict[str, Any], *names: str) -> str:
    for key in names:
        val = obj.get(key)
        if isinstance(val, (str, float, int)) and not isinstance(val, bool) and val != "":
            return str(val)
    return ""


class Event:
    """Single logical log event (including folded multi-line Java stacktraces)."""

    __slots__ = (
        "num",
        "src",
        "raw",
        "lines",
        "mark",
        "fields",
        "level",
        "logger",
        "stack",
        "is_json",
        "cause",
        "issue",
        "stamp",
        "oc_time",
        "order",
        "trace",
        "time",
        "msg",
        "_search",
        "_verdict",
    )

    def __init__(self, num: int, src: str, line: str, outer: str, body: str) -> None:
        self.num = num
        self.src = src
        self.raw = line
        self.lines = 1
        self.mark = False
        self.fields: dict[str, str] = {}
        self.level = ""
        self.logger = ""
        self.stack = ""
        self.is_json = False
        self.cause = ""
        self.issue = False
        self.stamp = outer
        self.oc_time = outer
        self.order = outer.rstrip("Z") if outer else ""
        self.msg = ""

        boot = SPRING.match(body)
        boot_std = None if boot else SPRING_STD.match(body)
        if not boot and not boot_std and outer and not STAMP.match(body):
            # Spring Boot 3 ISO-8601 Z timestamps in local files (no outer oc stamp)
            # are split by OC_STAMP; fall back to matching the full line.
            boot = SPRING.match(line)
            boot_std = None if boot else SPRING_STD.match(line)
        obj = _json_fields(body) if (not boot and not boot_std and body.lstrip().startswith("{")) else {}

        if boot:
            self.stamp, level, mdc, pid, thread, logger, line_no, self.msg = boot.groups()
            self.level = normalize_level(level)
            self.logger = logger.strip()
            self.fields.update(zip(MDC, (v.strip() for v in mdc.split(","))))
            self.fields.update(pid=pid, thread=thread.strip(), line=line_no)
        elif boot_std:
            self.stamp, level, pid, app_mdc, thread, logger, self.msg = boot_std.groups()
            self.level = normalize_level(level)
            self.logger = logger.strip()
            if app_mdc:
                self.fields.update(zip(MDC, (v.strip() for v in app_mdc.split(","))))
            self.fields.update(pid=pid, thread=thread.strip())
        elif obj:
            self.is_json = True
            self.stamp = _from_keys(obj, "@timestamp", "timestamp", "time", "ts") or outer
            self.level = normalize_level(
                _from_keys(obj, "level", "severity", "log.level", "logLevel", "levelname")
            )
            self.logger = clean(_from_keys(obj, "logger_name", "logger", "log.logger"))
            for key in MDC + ("thread", "line", "pid"):
                for origin in (obj, obj.get("mdc"), obj.get("MDC")):
                    if isinstance(origin, dict):
                        found = _from_keys(origin, key)
                        if found:
                            self.fields[key] = clean(found)
                            break
            if not self.fields.get("app"):
                self.fields["app"] = clean(_from_keys(obj, "service.name", "service", "application"))
            self.msg = clean(_from_keys(obj, "message", "msg", "log", "short_message")) or body
            self.stack = clean(
                _from_keys(obj, "stack_trace", "stackTrace", "exception", "error.stack_trace", "stacktrace")
            )
            if isinstance(obj.get("error"), dict):
                self.stack = self.stack or clean(
                    _from_keys(obj["error"], "stack_trace", "stack", "message")
                )
        else:
            stamp = STAMP.match(body)
            if stamp:
                self.stamp = stamp[1]
            desc = body[stamp.end() :].lstrip() if stamp else body
            lv = LEVEL.search(desc[:180])
            if lv:
                self.level = normalize_level(lv[1])
            head, sep, msg = desc.partition(" : ")
            if sep and (lv or stamp):
                self.logger = head.split()[-1] if head.split() else ""
                self.msg = msg
            else:
                self.msg = desc[lv.end() :].lstrip(" :-|") if lv and lv.start() < 3 else desc
            self.msg = self.msg or desc or body

        if not boot:
            for v, k in ids_in(body[:16000]):
                canonical = re.sub(r"[-_.]", "", k.lower())
                target = next((name for name in MDC[1:] if canonical.endswith(name.lower())), None)
                if target:
                    self.fields.setdefault(target, v)
                elif canonical in ("traceparent", "tid", "id"):
                    self.fields.setdefault("traceId", v)
                elif canonical.endswith(("requestid", "correlationid", "transactionid", "cid")):
                    self.fields.setdefault("requestId", v)

        self.trace = self.fields.get("traceId") or self.fields.get("requestId") or ""
        self.stamp = clean(self.stamp)
        if not self.order and self.stamp:
            self.order = self.stamp.replace(" ", "T").replace(",", ".").rstrip("Z")
        self.time = short_time(self.stamp)
        self.level = (
            self.level
            if self.level in ("TRACE", "DEBUG", "INFO", "NOTICE", "WARN", "ERROR", "FATAL")
            else "OTHER"
        )
        self.fields.update(logger=self.logger, pod=src, time=self.stamp, msg=self.msg)
        self.issue = self.level in ("ERROR", "FATAL", "WARN")
        self.examine(self.msg + "\n" + self.stack)
        self.fields["level"] = self.level
        if self.is_json and not self.issue:
            self.issue = bool(obj.get("error") or obj.get("exception") or self.stack)
        self._search: str | None = None
        self._verdict: tuple[Filter, bool] | None = None

    @property
    def body(self) -> str:
        """The text without the timestamps of oc. Not kept: in a full log that would take 60 MB more."""
        return "\n".join(split_line(line)[2] for line in self.raw.split("\n"))

    def examine(self, text: str) -> None:
        low = text.casefold()  # most lines have none of these words, and to look for them is ten times faster
        hint = "error" in low or "exception" in low or "caused by:" in low or "traceback" in low
        if hint and PROBLEM.search(text) or FRAME.match(text):
            self.issue = True
            for line in text.splitlines():
                if EXCLASS.match(line) or line.strip().startswith("Caused by:"):
                    self.cause = line.strip()
            if self.level == "OTHER":
                self.level = "ERROR"

    def append(self, line: str, body: str) -> None:
        self.lines += 1
        self.raw += "\n" + line
        self.stack += ("\n" if self.stack else "") + body
        self.examine(body)
        self.fields["level"] = self.level
        self._search = None
        self._verdict = None

    def searchable(self) -> str:
        if self._search is None:
            extra = ("\n" + self.msg + "\n" + self.stack) if self.is_json else ""
            self._search = (self.src + "\n" + self.raw + extra).casefold()
        return self._search

    def reason(self) -> str:
        for line in (self.cause, self.msg):
            m = re.search(r"([\w$]+(?:Exception|Error))\b", line)
            if m:
                return m[1]
        return re.sub(r"\b(?:[a-fA-F0-9-]{8,}|\d+)\b", "#", self.msg.split("\n")[0])[:90] or self.level


class History:
    """Bounded ring buffer of folded Events per source pod/file."""

    def __init__(self, limit: int = 16000, chars: int = MAX_CHARS) -> None:
        self.limit = limit
        self.chars = chars
        self.rows: collections.OrderedDict[int, Event] = collections.OrderedDict()
        self.last: dict[str, Event] = {}
        self.read_up_to: dict[str, str] = {}  # source -> oc's timestamp of its latest line
        self.lines: collections.Counter[str] = collections.Counter()  # source -> lines it has sent
        self.size = 0
        self.serial = 0
        self.evicted = 0
        self.splits = 0
        self.seen = 0  # the latest event that is in the list on screen
        self.grown: dict[int, tuple[Event, str, bool]] = {}  # got more lines since then -> (event, level, issue) before

    def push(self, src: str, raw: str) -> Event | None:
        line, outer, body = split_line(raw)
        self.lines[src] += 1
        if outer:
            self.read_up_to[src] = outer
        old = self.last.get(src)
        # Keep Logback %wEx blank separators and stack frames attached to parent Event.
        if old and old.num in self.rows and is_continuation_line(body):
            if len(old.raw) + len(line) < MAX_EVENT and old.lines < 2000:
                if old.num <= self.seen:
                    self.grown.setdefault(old.num, (old, old.level, old.issue))
                old.append(line, body)
                self.size += len(line) + 1
                self.trim()
                return old
            self.splits += 1
        if not body.strip():
            return None
        self.serial += 1
        e = Event(self.serial, src, line, outer, body)
        self.size += len(line)
        self.rows[e.num] = self.last[src] = e
        self.trim()
        return e

    def trim(self) -> None:
        while len(self.rows) > self.limit or (self.size > self.chars and len(self.rows) > 1):
            _, e = self.rows.popitem(last=False)
            self.size -= len(e.raw)
            if self.last.get(e.src) is e:
                del self.last[e.src]
            self.evicted += 1


class Filter:
    """Structured + substring + regex + noise-exclusion filter for log Events."""

    def __init__(
        self,
        query: str = "",
        mode: str = "ALL",
        trace: str = "",
        group: str = "",
        hide_noise: bool = False,
        noise_patterns: list[str] | None = None,
    ) -> None:
        self.query = query
        self.mode = mode
        self.trace = trace
        self.group = group
        self.hide_noise = hide_noise
        self.noise_patterns = list(noise_patterns if noise_patterns is not None else DEFAULT_NOISE_PATTERNS)
        self._noise_cf = [p.casefold() for p in self.noise_patterns if p]

        self.yes: list[str] = []
        self.no: list[str] = []
        self.yes_re: list[re.Pattern[str]] = []
        self.no_re: list[re.Pattern[str]] = []
        self.tests: list[tuple[str, str, str, bool]] = []
        self.regex_error: str = ""

        for minus, quoted, word in TOKEN_RE.findall(query):
            token = quoted or word
            neg = bool(minus or (not quoted and word.startswith("-") and len(word) > 1))
            raw_val = word[1:] if (neg and not quoted) else token

            # Regex token: re:<pattern>, -re:<pattern>, or /<pattern>/
            rx_src = ""
            if not quoted and raw_val.lower().startswith("re:") and len(raw_val) > 3:
                rx_src = raw_val[3:]
            elif not quoted and len(raw_val) >= 3 and raw_val.startswith("/") and raw_val.endswith("/"):
                rx_src = raw_val[1:-1]

            if rx_src:
                try:
                    compiled = re.compile(rx_src, re.I)
                    (self.no_re if neg else self.yes_re).append(compiled)
                except re.error as err:
                    self.regex_error = f"regex error: {err}"
                continue

            value = raw_val.casefold()
            m = re.match(r"^([a-z]+)([=:])(.+)$", value)
            if not quoted and m and m[1] in FIELDS:
                self.tests.append((FIELDS[m[1]], m[2], m[3], neg))
            else:
                (self.no if neg else self.yes).append(value)

    def accepts(self, e: Event) -> bool:
        if self.mode == "BOOKMARKS" and not e.mark:
            return False
        # Streaming re-filters the whole buffer on every frame, so the verdict is kept on the
        # event. Safe because Filters never change once built and Event.append() clears it.
        if e._verdict is None or e._verdict[0] is not self:
            e._verdict = (self, self._matches(e))
        return e._verdict[1]

    def _matches(self, e: Event) -> bool:
        if self.mode == "ISSUES" and not e.issue:
            return False
        if self.mode == "ERROR+" and e.level not in ("ERROR", "FATAL") and not (e.issue and e.level != "WARN"):
            return False
        if self.mode == "WARN" and e.level != "WARN":
            return False
        if self.trace and self.trace != e.trace:
            return False
        if self.hide_noise and not e.issue and self._noise_cf:
            s = e.searchable()
            if any(p in s for p in self._noise_cf):
                return False
        for key, op, expected, neg in self.tests:
            value = e.fields.get(key, "").casefold()
            matched = (value == expected) if op == "=" else (expected in value)
            if neg == matched:
                return False
        if self.group and self.group != e.reason():
            return False
        if self.yes or self.no:
            s = e.searchable()
            for t in self.yes:  # not all(...): with 200,000 events the difference can be felt while typing
                if t not in s:
                    return False
            for t in self.no:
                if t in s:
                    return False
        if self.yes_re or self.no_re:
            hay = e.src + "\n" + e.raw + ("\n" + e.msg + "\n" + e.stack if e.is_json else "")
            if not all(rx.search(hay) for rx in self.yes_re):
                return False
            if any(rx.search(hay) for rx in self.no_re):
                return False
        return True

    def label(self) -> str:
        parts = [self.mode]
        if self.hide_noise:
            parts.append("NO-NOISE")
        if self.query:
            parts.append(self.query)
        if self.trace:
            parts.append("trace=" + self.trace)
        if self.group:
            parts.append(self.group)
        if self.regex_error:
            parts.append("[" + self.regex_error + "]")
        return "  |  ".join(parts)

    def with_query(self, query: str) -> Filter:
        return Filter(query, self.mode, self.trace, self.group, self.hide_noise, self.noise_patterns)

    def with_mode(self, mode: str) -> Filter:
        return Filter(self.query, mode, self.trace, self.group, self.hide_noise, self.noise_patterns)

    def with_noise(self, hide_noise: bool) -> Filter:
        return Filter(self.query, self.mode, self.trace, self.group, hide_noise, self.noise_patterns)


def event_location(event: Event) -> str:
    name = event.logger.split(".")[-1]
    return name + (":" + event.fields["line"] if event.fields.get("line") else "")


def format_event_details(
    e: Event,
    w: int,
    raw: bool,
    filt: Filter,
) -> list[list[tuple[str, str]]]:
    lines: list[list[tuple[str, str]]] = []
    terms = filt.yes
    regexes = filt.yes_re

    def add(s: str, style: str = "text", indent: str = "  ") -> None:
        for chunk in wrap_text(s, max(w - len(indent) - 1, 12)):
            lines.append(one(indent) + highlight_text(chunk, terms, style, regexes))

    if raw:
        add(e.raw, "white")
        return lines

    meta = [
        ("source", e.src),
        ("timestamp", e.stamp),
        ("logger", e.logger + (":" + e.fields["line"] if e.fields.get("line") else "")),
    ] + [(key, e.fields.get(key, "")) for key in ("thread", "pid") + MDC + ("requestId",)]
    for label, value in meta:
        if value:
            for i, part in enumerate(wrap_text(value, max(16, w - 16))):
                lines.append(
                    one("  %-12s" % (label if i == 0 else ""), "muted")
                    + highlight_text(part, terms, "accent" if label in MDC[1:] else "white", regexes)
                )
    lines.append([])
    if e.cause:
        add("ROOT CAUSE", "ERROR")
        add(e.cause, "white")
        lines.append([])
    add("MESSAGE", "accent")
    add(e.msg, "white")
    if e.stack:
        lines.append([])
        add("STACK TRACE", "accent")
        for line in e.stack.split("\n"):
            st = "WARN" if line.strip().startswith("Caused by:") else "text"
            add(line, st)

    body = e.body if e.is_json else e.msg
    start = body.find("{")
    if start >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(body[start:])
            pieces: list[str] = []
            size = 0
            for piece in json.JSONEncoder(ensure_ascii=False, indent=2, allow_nan=False).iterencode(obj):
                size += len(piece)
                if size > MAX_EVENT * 2:
                    pieces.append("\n[pretty view clipped, press r for raw text]")
                    break
                pieces.append(piece)
            pretty = clean("".join(pieces))
        except (ValueError, RecursionError, OverflowError):
            pass
        else:
            lines.append([])
            add("JSON PAYLOAD", "accent")
            add(pretty, "text")
    return lines


def demo_log_lines(service: str = "directory-api", include_oc_stamp: bool = True) -> Iterator[str]:
    """Rich synthetic Spring Boot / MDC / Java Stacktrace / JSON log generator."""
    trace_a = "007b4d8dbdf02a280c760f854c7fa991"
    trace_b = "abf09088a155810b99c4e120f84310aa"

    if "order" in service:
        samples = [
            (18, "INFO", "OrderController", trace_a, "aa12c09184ef0112", "user-1", "ord-9921", "POST /api/v2/orders received"),
            (19, "DEBUG", "DirectoryClient", trace_a, "aa12c09184ef0113", "user-1", "ord-9921", "Calling directory-api /sync for staff validation"),
            (20, "INFO", "HealthCheck", "", "", "", "", "GET /actuator/health -> Readiness UP"),
            (24, "WARN", "DirectoryClient", trace_a, "aa12c09184ef0113", "user-1", "ord-9921", "Downstream directory-api slow response 1842 ms"),
            (30, "ERROR", "OrderService", trace_a, "aa12c09184ef0119", "user-1", "ord-9921", "Order ord-9921 validation failed due to directory timeout"),
            (32, "INFO", "OrderController", trace_b, "bb22d09184ef0201", "user-2", "ord-9922", "POST /api/v2/orders received"),
            (34, "INFO", "OrderService", trace_b, "bb22d09184ef0205", "user-2", "ord-9922", "Order ord-9922 persisted successfully payload={\"orderId\":\"ord-9922\",\"amount\":149.50,\"currency\":\"USD\"}"),
            (36, "INFO", "HealthCheck", "", "", "", "", "GET /actuator/health -> Readiness UP"),
        ]
        for sec, level, logger, tr, sp, auth, biz, msg in samples:
            prefix = f"2026-12-26T03:10:{sec:02d}.{(43 * sec + 11) % 1000:03d}Z " if include_oc_stamp else ""
            mdc = f"order-service,{tr},{sp},{auth},{biz}" if tr else "order-service,,,,"
            yield (
                f"{prefix}2026-12-26 03:10:{sec:02d}.{(43 * sec + 11) % 1000:03d} - {level:>5} [{mdc}] 1 --- "
                f"[nio-8080-exec-3] com.example.order.{logger:<20} :{60 + sec} : {msg}"
            )
            if level == "ERROR":
                yield f"{prefix}com.example.order.DownstreamTimeoutException: directory-api read timeout after 2000ms"
                yield f"{prefix}\tat com.example.order.DirectoryClient.fetchStaff(DirectoryClient.java:118)"
                yield f"{prefix}\tat com.example.order.OrderService.createOrder(OrderService.java:74)"
                yield f"{prefix}Caused by: java.net.SocketTimeoutException: Read timed out"
                yield f"{prefix}\tat java.base/sun.nio.ch.NioSocketImpl.timedRead(NioSocketImpl.java:288)"
                yield f"{prefix}\t... 14 common frames omitted"
        return

    if "payment" in service:
        samples = [
            (17, "INFO", "PaymentBoot", "", "", "", "", "Starting PaymentGatewayApplication v2.14.3 on Java 21"),
            (19, "INFO", "HikariPool", "", "", "", "", "HikariPool-1 - Start completed (maxPoolSize=20)"),
            (22, "ERROR", "VaultSecretLoader", "", "", "", "", "Failed to connect to KMS endpoint https://kms.internal:8443"),
            (26, "FATAL", "SpringApplication", "", "", "", "", "Application run failed — exiting with code 1"),
        ]
        for sec, level, logger, tr, sp, auth, biz, msg in samples:
            prefix = f"2026-12-26T03:10:{sec:02d}.120Z " if include_oc_stamp else ""
            yield (
                f"{prefix}2026-12-26 03:10:{sec:02d}.120 - {level:>5} [payment-gateway,{tr},{sp},{auth},{biz}] 1 --- "
                f"[main] com.example.payment.{logger:<20} :{42 + sec} : {msg}"
            )
            if level == "ERROR":
                yield f"{prefix}javax.net.ssl.SSLHandshakeException: PKIX path building failed"
                yield f"{prefix}\tat java.base/sun.security.ssl.Alert.createSSLException(Alert.java:130)"
                yield f"{prefix}Caused by: sun.security.validator.ValidatorException: unable to find valid certification path"
                yield f"{prefix}\tat com.example.payment.VaultSecretLoader.init(VaultSecretLoader.java:64)"
        return

    samples = [
        ("INFO", "BatchController", "POST /sync received"),
        ("DEBUG", "AccessFilter", "Request accepted for team 42"),
        ("INFO", "StaffInfoReader", "Cleaned List size 48612"),
        ("INFO", "StaffInfoReader", "Reading batch 12 of 48"),
        ("DEBUG", "HttpClient", "GET /directory/staff?offset=12000"),
        ("WARN", "HttpClient", "Directory request took 1840 ms"),
        ("INFO", "RetryPolicy", "Retry 1 of 2 after 200 ms"),
        ("INFO", "BatchController", "POST /sync received"),
        ("DEBUG", "AccessFilter", "Using cached permissions"),
        ("INFO", "StaffInfoReader", "Reading batch 13 of 48"),
        ("WARN", "HttpClient", "Directory request took 2050 ms"),
        ("INFO", "RetryPolicy", "Retry 2 of 2 after 400 ms"),
        ("ERROR", "StaffInfoReader", "Could not read batch 12"),
        ("WARN", "BatchController", "Batch 12 moved to retry queue"),
        ("INFO", "BatchController", "Accepted 1000 records for batch 13"),
        ("ERROR", "StaffInfoReader", "Could not read batch 14"),
        ("INFO", "HealthCheck", "GET /actuator/health -> Readiness UP"),
        ("INFO", "BatchController", "Next scheduled run at 03:15:00"),
    ]
    for i, (level, logger, msg) in enumerate(samples):
        alt = i in (7, 8, 9, 14, 15, 16, 17)
        mdc = (
            f"{trace_b},ac75a35eb65134ae,user-2,batch-13"
            if alt
            else f"{trace_a},cf48c773a90c8198,user-1,batch-12"
        )
        if i == 2:
            mdc = mdc.split("user")[0]
        sec = 18 + i
        ms = (81 * i + 9) % 1000
        prefix = f"2026-12-26T03:10:{sec:02d}.{ms:03d}Z " if include_oc_stamp else ""
        yield (
            f"{prefix}2026-12-26 03:10:{sec:02d}.{ms:03d} - {level:>5} [directory-api,{mdc}] 1 --- "
            f"[nio-8080-exec-{2 if alt else 5}] com.example.batch.{logger:<22} :{85 if 'Reader' in logger else 40 + i} : {msg}"
        )
        if level == "ERROR":
            yield f"{prefix}org.example.BatchException: directory lookup failed"
            yield f"{prefix}\tat com.example.batch.StaffInfoReader.read(StaffInfoReader.java:85)"
            yield f"{prefix}\tat com.example.batch.BatchController.run(BatchController.java:52)"
            yield f"{prefix}Caused by: java.net.SocketTimeoutException: Read timed out"
            yield f"{prefix}\tat java.base/sun.nio.ch.NioSocketImpl.timedRead(NioSocketImpl.java:288)"
            yield f"{prefix}\t... 12 common frames omitted"
    end_prefix = "2026-12-26T03:10:38.318Z " if include_oc_stamp else ""
    yield (
        f'{end_prefix}{{"@timestamp":"2026-12-26T03:10:38.318Z","level":"INFO",'
        f'"logger":"com.example.batch.Summary","traceId":"{trace_b}",'
        f'"message":"Run finished","counts":{{"ok":46,"retry":2}}}}'
    )


def older_demo_lines(count: int) -> Iterator[str]:
    """What a batch job has written in the hours before `demo_log_lines`: more than one sees at first."""
    end = datetime.datetime(2026, 12, 26, 3, 10, 12)
    texts = (
        ("INFO", "SettlementJob :118", "Batch {n} of 480 started: region=EMEA accounts={k}"),
        ("DEBUG", "SQL :135", "select s1_0.id,s1_0.account_no,s1_0.amount,s1_0.booked_at,s1_0.currency,s1_0.status from settlement s1_0 "
         "where s1_0.batch_no={n} and s1_0.status=? order by s1_0.booked_at fetch first {k} rows only"),
        ("INFO", "BankClient :64", 'POST https://bank.corp.local/api/v2/transfers answered 200 in {k} ms: {{"batch":{n},"accepted":{k},'
         '"rejected":0,"currency":"EUR","next":{{"batch":{n},"notBefore":"2026-12-26T03:15:00Z"}}}}'),
        ("INFO", "SettlementJob :154", "Batch {n} done in {k} ms"),
        ("INFO", "HealthCheck :22", "GET /actuator/health -> Readiness UP"),
        ("WARN", "AddressBook :87", "Account 47{k} has no address in the directory, so its letter is not sent. It stays in the queue "
         "and is tried again with the next run at 03:15:00"),
    )
    for i in range(count):
        stamp = (end - datetime.timedelta(seconds=6.5 * (count - i))).isoformat(sep=" ", timespec="milliseconds")
        n, k = i // 6 % 480 + 1, 211 + i * 37 % 700
        level, logger, text = texts[i % 6 if i % 6 < 5 or i % 42 == 41 else 4]
        ids = f"{(i // 6 + 1) * 2654435761 % 16**8:08x}5b1c44d09a7e21f6c3b0d418,{(i + 1) * 2246822519 % 16**8:08x}90ab12cd,scheduler,batch-{n}"
        yield (
            f"{stamp.replace(' ', 'T')}Z {stamp} - {level:>5} [batch-worker,{ids}] 1 --- [scheduling-1] "
            f"com.example.settlement.{logger} : {text.format(n=n, k=k)}"
        )


def read_local_file(name: str, encoding: str) -> Iterator[str]:
    stream = sys.stdin.buffer if name == "-" else open(name, "rb")
    with stream:
        if encoding == "auto":
            encoding = (
                "utf-16"
                if stream.peek(2)[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
                else "utf-8-sig"
            )
        with io.TextIOWrapper(stream, encoding=encoding, errors="replace") as reader:
            while True:
                line = reader.readline(MAX_EVENT)
                if not line:
                    break
                yield line


def load_offline_history(opts: Any, tell: Callable[[str], None] | None = None) -> History:
    """Read the local files. `tell` gets something to show meanwhile: 50 MB take some seconds."""
    h = History(opts.limit, FULL_CHARS)
    for path in ["demo"] if opts.demo else opts.file:
        rows = demo_log_lines("directory-api", include_oc_stamp=False) if opts.demo else read_local_file(path, opts.encoding)
        for count, line in enumerate(rows):
            if tell and count % 5000 == 0:
                tell(f"Reading {path}: {count:,} lines")
            if len(line) >= MAX_EVENT and not line.endswith("\n"):
                h.splits += 1
            h.push(path, line)
    return h


# ==========================================================================
# Module: secret_values.py
# ==========================================================================

HIDDEN = "********"  # ASCII, because old console fonts have no bullet character
HARMLESS_NOTE = re.compile(r"""\s*[\w./"'-]+:\s*["']?(?:[\w./:@+-]{0,60}|[\w ./,-]{0,60})["']?\s*""")
PEM_CERTIFICATE = re.compile(rb"-----BEGIN CERTIFICATE-----(.+?)-----END CERTIFICATE-----", re.S)
WEB_TOKEN = re.compile(r"eyJ[\w-]{8,}\.[\w-]+(?:\.[\w-]*)?")  # e.g. the token of a service account


@dataclasses.dataclass
class Certificate:
    subject: str
    issuer: str
    starts: datetime.datetime
    ends: datetime.datetime
    hosts: list[str]


@dataclasses.dataclass
class SecretValue:
    """One value of a secret. It stays hidden on screen until somebody asks for it."""

    name: str
    raw: bytes
    text: str | None  # None if it is not text
    what: str  # the kind of value in plain words
    certificates: list[Certificate]
    shown: bool = False

    @property
    def one_line(self) -> bool:
        return self.text is not None and not self.certificates and "\n" not in self.text.strip()

    @property
    def warning(self) -> str:
        """Invisible mistakes that make a password fail although it looks right."""
        if not self.raw:
            return "empty"
        if self.one_line and self.text != self.text.strip():
            return "line break at the end" if self.text.endswith("\n") else "space around it"
        return ""


def expiry_words(cert: Certificate, now: datetime.datetime | None = None) -> tuple[str, str]:
    """(how long a certificate is still valid, the style to show that in)"""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now < cert.starts:
        return f"starts {cert.starts:%Y-%m-%d}", "WARN"
    left = cert.ends - now
    days = abs(left).days
    if left < datetime.timedelta():
        return f"EXPIRED {days}d ago" if days else "EXPIRED today", "ERROR"
    return f"{days}d left" if days else "expires today", "WARN" if days < 30 else "ok"


def der_items(data: bytes) -> Iterator[tuple[int, bytes]]:
    """(tag, content) of each element in DER, the binary format certificates are written in."""
    at = 0
    while at < len(data):
        tag, size, at = data[at], data[at + 1], at + 2
        if size & 0x80:
            at, size = at + (size & 0x7F), int.from_bytes(data[at : at + (size & 0x7F)], "big")
        if at + size > len(data):
            raise ValueError("cut off")
        yield tag, data[at : at + size]
        at += size


def der_time(tag: int, value: bytes) -> datetime.datetime:
    text = value.decode("ascii")
    if tag == 0x17:  # two-digit year
        text = ("20" if text < "5" else "19") + text
    return datetime.datetime.strptime(text, "%Y%m%d%H%M%SZ").replace(tzinfo=datetime.timezone.utc)


def der_name(name: bytes) -> str:
    """The common name (CN) of a certificate's owner or issuer, or else whatever is given."""
    encodings = {0x1E: "utf-16-be", 0x14: "latin-1"}  # older certificates; all others are UTF-8 or ASCII
    parts = {}
    for _, group in der_items(name):
        for _, pair in der_items(group):
            (_, kind), (tag, value) = der_items(pair)
            parts[kind] = clean(value.decode(encodings.get(tag, "utf-8"), "replace"))
    return parts.get(b"\x55\x04\x03") or ", ".join(parts.values()) or "(no name)"


def read_certificate(der: bytes) -> Certificate:
    [(_, certificate)] = der_items(der)
    (_, signed), *_ = der_items(certificate)
    fields = [f for f in der_items(signed) if f[0] != 0xA0]  # without the version, which is optional
    _serial, _algorithm, (_, issuer), (_, validity), (_, subject), _key, *more = fields
    starts, ends = (der_time(tag, value) for tag, value in der_items(validity))
    hosts = []
    for _, extensions in (f for f in more if f[0] == 0xA3):
        for _, group in der_items(extensions):
            for _, extension in der_items(group):
                (_, kind), *_, (_, content) = der_items(extension)
                if kind == b"\x55\x1d\x11":  # subject alternative names
                    [(_, names)] = der_items(content)
                    for tag, value in der_items(names):
                        if tag == 0x82:
                            hosts.append(clean(value.decode("ascii", "replace")))
                        elif tag == 0x87 and len(value) in (4, 16):
                            hosts.append(str(ipaddress.ip_address(value)))
    return Certificate(der_name(subject), der_name(issuer), starts, ends, hosts)


def certificates_in(raw: bytes) -> list[Certificate]:
    """The certificates of a PEM text or a binary .cer file. What cannot be read is left out."""
    found = []
    for block in PEM_CERTIFICATE.findall(raw) or [raw]:
        try:
            found.append(read_certificate(block if block is raw else base64.b64decode(block)))
        except (ValueError, IndexError):
            continue
    return found


def _kind_of_value(raw: bytes, text: str | None, certificates: list[Certificate]) -> str:
    if text is None:
        if certificates:
            return "certificate file"
        if raw.startswith(b"\xfe\xed\xfe\xed"):
            return "Java keystore (JKS)"
        if raw.startswith(b"\xce\xce\xce\xce"):
            return "Java keystore (JCEKS)"
        if raw[:1] == b"\x30" and b"\x2a\x86\x48\x86\xf7\x0d\x01\x07" in raw[:40]:
            return "Java keystore (PKCS12)" if b"\x02\x01\x03" in raw[2:9] else "certificate file (PKCS7)"
        return "gzip file" if raw.startswith(b"\x1f\x8b") else "zip file" if raw.startswith(b"PK\x03\x04") else "binary file"
    if "PRIVATE KEY-----" in text:
        return "certificate + private key" if certificates else "private key"
    if certificates and PEM_CERTIFICATE.sub(b"", raw).strip():  # there may be a password around it
        return "text with a certificate"
    if certificates:
        return "certificate" if len(certificates) == 1 else f"{len(certificates)} certificates"
    stripped = text.strip()
    if WEB_TOKEN.fullmatch(stripped):
        return "access token"
    if stripped[:1] in ("{", "["):
        try:
            json.loads(stripped)
            return "JSON"
        except (ValueError, RecursionError):
            pass
    lines = len(stripped.splitlines())
    return f"text, {lines} lines" if lines > 1 else "text"


def read_secret_value(name: str, encoded: str) -> SecretValue:
    raw = base64.b64decode(encoded)
    try:
        text: str | None = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text and "\0" in text:
        text = None
    certificates = certificates_in(raw)
    return SecretValue(name, raw, text, _kind_of_value(raw, text, certificates), certificates)


def secret_value_text(value: SecretValue, shown: bool) -> str:
    """One value on a screen of its own: what can be said about it, then the value or a mask."""
    lines: list[str] = []
    for i, cert in enumerate(value.certificates, 1):
        lines += [
            f"=== CERTIFICATE {i} of {len(value.certificates)} ===",
            f"For:         {cert.subject}",
            f"Host names:  {', '.join(cert.hosts) or '-'}",
            f"Issued by:   {cert.issuer}",
            f"Valid from:  {cert.starts:%Y-%m-%d %H:%M} UTC",
            f"Valid until: {cert.ends:%Y-%m-%d %H:%M} UTC, {expiry_words(cert)[0]}",
            "",
        ]
    if value.text is None:
        lines += [f"This is not text but a {value.what} of {len(value.raw)} bytes.", "Go back and press Ctrl+S to save it."]
        if "keystore" in value.what:
            lines += ["", "To look inside the saved file (it asks for the keystore password):", "  keytool -list -v -keystore FILE"]
    else:
        lines.append(clean(value.text).rstrip("\n") if shown else f"{HIDDEN}   press x to show it")
    return "\n".join(lines)


def _hide_annotations(lines: list[str]) -> list[str]:
    """Only a short word or date stays readable. All else may be a copy of the secret in any form."""
    start = _indent(lines[0])
    entries: list[list[str]] = []
    for line in lines:
        if not entries or (line.strip() and _indent(line) == start and re.match(r"\s*[\w./\"'-]+:(\s|$)", line)):
            entries.append([line])
        else:
            entries[-1].append(line)
    return [
        entry[0] if len(entry) == 1 and HARMLESS_NOTE.fullmatch(entry[0]) else f"{entry[0].partition(':')[0]}: {HIDDEN}"
        for entry in entries
    ]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def hide_secret_values(text: str) -> str:
    """oc's YAML or description of a secret without the values.

    Base64 protects nothing, and there are copies elsewhere: 'oc apply' and other tools keep the
    whole file in an annotation, and OpenShift writes the service account token into another one.
    """
    out: list[str] = []
    lines = text.splitlines()
    section, at = "", 0
    while at < len(lines):
        line, end = lines[at], at + 1
        if line.strip() and not _indent(line):
            section = line.partition(":")[0]
        if section == "Annotations" and line.startswith("Annotations:"):  # of 'oc describe', up to the type
            while end < len(lines) and not lines[end].startswith("Type:"):
                end += 1
            notes = [line.replace("Annotations:", " " * 12, 1), *lines[at + 1 : end]]
            blank = 0
            while len(notes) > 1 and not notes[-1].strip():
                notes.pop()
                blank += 1
            if notes[0].strip() != "<none>":
                notes = _hide_annotations(notes)
            out += [notes[0].replace(" " * 12, "Annotations:", 1), *notes[1:], *[""] * blank]
        elif line.strip() == "annotations:" or (_indent(line) and section in ("data", "stringData")):
            while end < len(lines) and (not lines[end].strip() or _indent(lines[end]) > _indent(line)):
                end += 1  # the value goes on in deeper lines, some of which may be blank
            if line.strip() == "annotations:":
                out += [line, *(_hide_annotations(lines[at + 1 : end]) if end > at + 1 else [])]
            else:
                out.append(f"{line.partition(':')[0]}: {HIDDEN}")
        else:
            out.append(line)
        at = end
    return WEB_TOKEN.sub(HIDDEN, "\n".join(out)) + "\n" * text.endswith("\n")


# ==========================================================================
# Module: command_log.py
# ==========================================================================

RUNNING, WORKED, FAILED, STOPPED, PRETENDED = "running", "ok", "FAILED", "stopped", "demo"
THREAD_ROLE = threading.local()


@contextlib.contextmanager
def in_background(on: bool = True, step: int | None = None) -> Iterator[None]:
    """What this thread runs in here is Logscope's own idea, not the answer to a key.

    A worker that does answer a key gets its `step`, because more keys may follow before it is done.
    """
    before = getattr(THREAD_ROLE, "background", False), getattr(THREAD_ROLE, "step", None)
    THREAD_ROLE.background, THREAD_ROLE.step = on or before[0], step if step is not None else before[1]
    try:
        yield
    finally:
        THREAD_ROLE.background, THREAD_ROLE.step = before


def shell_word(arg: str) -> str:
    """One argument as PowerShell has to be given it. Bash reads it the same way.

    PowerShell also splits at commas, and at dots and colons in words that begin with a dash.
    """
    if re.fullmatch(r"[A-Za-z0-9_+=:./-]+", arg) and not (arg.startswith("-") and re.search(r"[.:]", arg)):
        return arg
    return "'" + re.sub("(['\u2018-\u201b])", r"\1\1", arg) + "'"  # PowerShell takes curly quotes for quotes


@dataclasses.dataclass
class CommandRecord:
    number: int
    args: list[str]
    by_user: bool
    step: int  # which key press it belongs to
    begun: float = dataclasses.field(default_factory=time.monotonic)
    clock: str = dataclasses.field(default_factory=lambda: time.strftime("%H:%M:%S"))
    seconds: float | None = None
    result: str = RUNNING
    error: str = ""

    def text(self, leave_out: tuple[str, ...] = ()) -> str:
        """The command line, ready to paste, without the options that begin like `leave_out`."""
        return " ".join(self.words(leave_out))

    def words(self, leave_out: tuple[str, ...] = ()) -> list[str]:
        kept = [a for a in self.args if not (leave_out and a.startswith(leave_out))]
        return [clean(shell_word(a)).replace("\n", " ") for a in kept]

    @property
    def brief(self) -> str:
        return self.text(("--context=", "--namespace="))  # long, and the top line names both

    @property
    def took(self) -> str:
        if self.seconds is None or self.result == PRETENDED:
            return ""
        return f"{self.seconds:.1f}s" if self.seconds < 60 else f"{self.seconds / 60:.0f}m"

    @property
    def by(self) -> str:
        return "you" if self.by_user else "auto"

    @property
    def warning(self) -> str:
        """What to know before running a copy of it by hand."""
        verb = self.args[1] if len(self.args) > 1 else ""
        if verb in ("delete", "rollout"):
            return "Running it again changes the cluster again, and nobody asks first."
        kinds = self.args[2].split(",") if verb == "get" and len(self.args) > 2 else []
        names = {k.partition(".")[0] for k in kinds} if {"json", "yaml"} & set(self.args) else set()
        if names & {"secret", "secrets"}:
            return "It prints the values of secrets, and base64 does not protect them."
        if names & {"route", "routes"}:
            return "It also prints the private keys of routes that have their own certificate."
        return ""


class CommandLog:
    """The last commands. Every way to start oc has to call `start` first and `finish` at the end."""

    def __init__(self) -> None:
        # Apart, so that lookups every two seconds do not push out what the user did.
        self._kept = {by_user: collections.deque(maxlen=size) for by_user, size in ((True, 150), (False, 50))}
        self._lock = threading.Lock()
        self._count = 0
        self.step = 0  # goes up with every key press
        self.changes = 0

    def start(self, args: list[str]) -> CommandRecord:
        by_user = not getattr(THREAD_ROLE, "background", False)
        step = getattr(THREAD_ROLE, "step", None)
        with self._lock:
            self._count += 1
            self.changes += 1
            record = CommandRecord(self._count, list(args), by_user, self.step if step is None else step)
            self._kept[by_user].append(record)
        return record

    def finish(self, record: CommandRecord, result: str, error: str = "") -> None:
        with self._lock:
            record.seconds = time.monotonic() - record.begun
            record.result, record.error = result, clean(error).strip()
            self.changes += 1

    def newest_first(self) -> list[CommandRecord]:
        with self._lock:
            return sorted((r for kept in self._kept.values() for r in kept), key=lambda r: -r.number)

    def last_step(self) -> list[CommandRecord]:
        """What the last key press that needed oc has started."""
        with self._lock:
            mine = self._kept[True]
            latest = max((r.step for r in mine), default=0)
            return [r for r in mine if r.step == latest]


# ==========================================================================
# Module: oc_client.py
# ==========================================================================

# Common resource types: name.group -> (short name, what it is for in plain words), in the order
# they are listed. The group matters: real clusters have, for example, two different "builds".
KNOWN_TYPES: dict[str, tuple[str, str]] = {
    "pods": ("po", "One running copy of an app"),
    "deployments.apps": ("deploy", "Keeps copies of an app running"),
    "deploymentconfigs.apps.openshift.io": ("dc", "Older OpenShift kind of deployment"),
    "replicasets.apps": ("rs", "One version of a deployment"),
    "statefulsets.apps": ("sts", "Deployment for apps with their own disk"),
    "daemonsets.apps": ("ds", "Runs one copy on every machine"),
    "horizontalpodautoscalers.autoscaling": ("hpa", "Adds or removes pods as load changes"),
    "poddisruptionbudgets.policy": ("pdb", "Pods that must stay up in maintenance"),
    "cronjobs.batch": ("cj", "Starts a job on a schedule"),
    "jobs.batch": ("", "Runs once until it is finished"),
    "services": ("svc", "Fixed internal address in front of pods"),
    "routes.route.openshift.io": ("", "Public web address of a service"),
    "ingresses.networking.k8s.io": ("ing", "Public web address, Kubernetes style"),
    "endpoints": ("ep", "Pods a service sends traffic to now"),
    "endpointslices.discovery.k8s.io": ("", "Newer form of endpoints"),
    "networkpolicies.networking.k8s.io": ("netpol", "Firewall rules between pods"),
    "configmaps": ("cm", "Settings and config files for apps"),
    "secrets": ("", "Passwords, keys and certificates"),
    "persistentvolumeclaims": ("pvc", "Disk space an app has asked for"),
    "persistentvolumes": ("pv", "The real disk behind a volume claim"),
    "storageclasses.storage.k8s.io": ("sc", "Kinds of disk this cluster offers"),
    "events": ("ev", "What happened recently, with errors"),
    "resourcequotas": ("quota", "How much this project may use in total"),
    "limitranges": ("limits", "Default and maximum container size"),
    "serviceaccounts": ("sa", "The identity an app runs as"),
    "roles.rbac.authorization.k8s.io": ("", "A set of permissions"),
    "rolebindings.rbac.authorization.k8s.io": ("", "Who has which permissions"),
    "imagestreams.image.openshift.io": ("is", "OpenShift's list of image versions"),
    "buildconfigs.build.openshift.io": ("bc", "How OpenShift builds an image"),
    "builds.build.openshift.io": ("", "One run of a build"),
    "projects.project.openshift.io": ("", "Separate area for a team or environment"),
    "namespaces": ("ns", "Same as a project"),
    "nodes": ("no", "The machines the cluster runs on"),
    "customresourcedefinitions.apiextensions.k8s.io": ("crd", "Extra types added to this cluster"),
}


def singular_type(plural: str) -> str:
    if plural.endswith("ies"):
        return plural[:-3] + "y"
    return plural[:-2] if plural.endswith("sses") else plural[:-1]


# Every usual way to write a common type (hpa, cronjob, cronjobs) -> its plural name.
TYPE_WORDS: dict[str, str] = {
    word: plural
    for plural, short in ((full.partition(".")[0], known[0]) for full, known in KNOWN_TYPES.items())
    for word in (short, singular_type(plural), plural)
    if word
}


def type_note(kind: str) -> str:
    """What a type is for in plain words, "" if it is not one of the common ones."""
    return next((note for full, (_, note) in KNOWN_TYPES.items() if kind in (full, full.partition(".")[0])), "")


@dataclasses.dataclass
class ContextInfo:
    name: str
    current: bool = False
    cluster: str = ""
    namespace: str = ""
    server: str = ""  # the address of the cluster


@dataclasses.dataclass
class ProjectInfo:
    name: str
    display_name: str = ""
    status: str = "Active"
    age: str = "-"


@dataclasses.dataclass
class DeploymentInfo:
    name: str
    ready: str
    desired: int
    up_to_date: int
    available: int
    age: str
    images: list[str]
    selector: dict[str, str]
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)
    traffic: str = ""  # set by mark_traffic; "" means it could not be determined
    live_routes: list[tuple[str, int]] = dataclasses.field(default_factory=list)  # (route, percent)

    @property
    def selector_expr(self) -> str:
        """Which pods belong to the deployment, written the way 'oc -l' wants it."""
        rules = [f"{key}={value}" for key, value in sorted(self.selector.items())]
        for rule in ((self.raw.get("spec") or {}).get("selector") or {}).get("matchExpressions") or []:
            key, values = rule.get("key", ""), ",".join(rule.get("values") or [])
            forms = {"In": f"{key} in ({values})", "NotIn": f"{key} notin ({values})", "DoesNotExist": f"!{key}"}
            rules.append(forms.get(rule.get("operator", ""), key))
        return ",".join(rules)


@dataclasses.dataclass
class PodInfo:
    name: str
    ready: str
    status: str
    restarts: int
    age: str
    ip: str
    node: str
    containers: list[str]  # the app's own comes first, whatever the order in the pod
    init_containers: list[str]
    labels: dict[str, str]
    owner: str = ""
    last_reason: str = ""
    ports: list[int] = dataclasses.field(default_factory=list)
    created_ts: str = ""
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)

    @property
    def all_ready(self) -> bool:
        have, _, want = self.ready.partition("/")
        return have == want != "0"

    @property
    def has_logs(self) -> bool:
        """False while the app waits for its first start: 'oc logs' only gives an error then."""
        return self.status.startswith(("Running", "CrashLoop", "Error", "OOMKilled", "Completed", "Terminating"))

    @property
    def over(self) -> bool:
        """Evicted, for example. It stays in the list, but has been replaced and never runs again."""
        return (self.raw.get("status") or {}).get("phase") in ("Failed", "Succeeded")

    def restarts_of(self, container: str) -> int:
        """`restarts` counts all containers, also a helper that says nothing about the app."""
        status = self.raw.get("status") or {}
        for st in (status.get("containerStatuses") or []) + (status.get("initContainerStatuses") or []):
            if st.get("name") == container:
                return int(st.get("restartCount") or 0)
        return self.restarts


@dataclasses.dataclass
class ConfigMapInfo:
    name: str
    data_count: int
    age: str
    keys: list[str]
    data: dict[str, str] = dataclasses.field(default_factory=dict)
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class SecretInfo:
    name: str
    secret_type: str
    data_count: int
    age: str
    keys: list[str]
    data_b64: dict[str, str] = dataclasses.field(default_factory=dict)
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)
    certificate: Certificate | None = None  # the server's own, if there is one

    @property
    def generated(self) -> bool:
        """Written by OpenShift or Helm for their own use; every project has a pile of these."""
        return self.secret_type in GENERATED_SECRETS

    def values(self) -> list[SecretValue]:
        return [read_secret_value(key, self.data_b64[key]) for key in self.keys]


GENERATED_SECRETS = ("kubernetes.io/service-account-token", "kubernetes.io/dockercfg", "helm.sh/release.v1")


@dataclasses.dataclass
class EventInfo:
    last_seen: str
    event_type: str
    reason: str
    obj: str
    count: int
    message: str
    timestamp: str = ""
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class RouteInfo:
    name: str
    host: str
    path: str
    service: str
    port: str
    tls: str
    age: str
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)
    backends: list[tuple[str, int]] = dataclasses.field(default_factory=list)  # (service, percent)

    @property
    def url(self) -> str:
        scheme = "https" if self.tls and self.tls != "-" else "http"
        return f"{scheme}://{self.host}{self.path if self.path != '-' else ''}"


@dataclasses.dataclass
class ServiceInfo:
    name: str
    svc_type: str
    cluster_ip: str
    ports: str
    selector: str
    age: str
    port_nums: list[int] = dataclasses.field(default_factory=list)
    raw: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class TableRow:
    """One line of a table printed by oc; the columns are whatever oc chose to print."""

    cells: dict[str, str]

    @property
    def name(self) -> str:
        return self.cells.get("NAME") or next(iter(self.cells.values()), "")


@dataclasses.dataclass
class PortForwardEntry:
    entry_id: int
    ctx: str
    ns: str
    target: str
    local_port: int
    remote_port: int
    status: str = "STARTING"
    started_at: float = dataclasses.field(default_factory=time.time)
    message: str = ""
    proc: subprocess.Popen[bytes] | None = None

    @property
    def age(self) -> str:
        secs = max(0, int(time.time() - self.started_at))
        if secs < 60:
            return f"{secs}s"
        if secs < 3600:
            return f"{secs // 60}m"
        return f"{secs // 3600}h"


def shorten_image(image: str) -> str:
    if not image:
        return "-"
    parts = image.split("/")
    return parts[-1] if len(parts) > 1 else image


def native_sidecars(init_specs: list[dict[str, Any]]) -> set[str]:
    """Init containers that do not end, but go on running next to the app."""
    return {str(c.get("name")) for c in init_specs if c.get("restartPolicy") == "Always"}


def compute_pod_status(obj: dict[str, Any]) -> tuple[str, str]:
    """Compute kubectl/k9s-accurate Pod status and last termination reason."""
    meta = obj.get("metadata") or {}
    status_obj = obj.get("status") or {}
    phase = str(status_obj.get("phase") or "Unknown")
    reason = str(status_obj.get("reason") or phase)
    last_reason = ""

    if meta.get("deletionTimestamp"):
        return "Terminating", last_reason

    init_statuses = status_obj.get("initContainerStatuses") or []
    init_specs = (obj.get("spec") or {}).get("initContainers") or []
    init_total = len(init_specs)
    sidecars = native_sidecars(init_specs)
    if any(c.get("type") == "Initialized" and c.get("status") == "True" for c in status_obj.get("conditions") or []):
        init_statuses = []  # the start is over, so the app decides, even if a sidecar crashes later
    for idx, st in enumerate(init_statuses):
        if st.get("started") and st.get("name") in sidecars:
            continue
        state = st.get("state") or {}
        if "terminated" in state:
            term = state["terminated"]
            if term.get("exitCode", 0) != 0:
                r = term.get("reason") or f"ExitCode:{term.get('exitCode')}"
                return f"Init:{r}", str(r)
        elif "waiting" in state:
            w = state["waiting"]
            wr = w.get("reason")
            if wr and wr != "PodInitializing":
                return f"Init:{wr}", str(wr)
            return f"Init:{idx}/{init_total}", last_reason
        elif "running" in state:
            return f"Init:{idx}/{init_total}", last_reason

    c_statuses = status_obj.get("containerStatuses") or []
    has_running = False
    for st in c_statuses:
        last_term = (st.get("lastState") or {}).get("terminated")
        if isinstance(last_term, dict) and last_term.get("reason"):
            last_reason = str(last_term["reason"])
        state = st.get("state") or {}
        if "waiting" in state and state["waiting"].get("reason"):
            reason = str(state["waiting"]["reason"])
        elif "terminated" in state and state["terminated"].get("reason"):
            reason = str(state["terminated"]["reason"])
        elif "terminated" in state:
            code = state["terminated"].get("exitCode", 0)
            reason = "Completed" if code == 0 else f"Error({code})"
        elif "running" in state and st.get("ready"):
            has_running = True

    if reason == "Completed" and has_running:
        reason = "Running"
    return reason, last_reason


# Helpers that run in the same pod as the app. Their logs are not the ones to show first.
SIDECARS = (
    "istio-proxy", "oauth-proxy", "vault-agent", "kube-rbac-proxy", "linkerd-proxy", "envoy",
    "fluent-bit", "fluentd", "filebeat", "jaeger-agent", "otc-container",
)


def app_container_first(names: list[str], pod: str, marked: str) -> list[str]:
    """`marked` is what the pod itself calls its main container; without it the names must do."""
    return sorted(names, key=lambda name: (name != marked, not pod.startswith(name), name in SIDECARS))


def parse_pod_json(obj: dict[str, Any]) -> PodInfo:
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    status_obj = obj.get("status") or {}

    containers = [str(c.get("name", "")) for c in (spec.get("containers") or []) if c.get("name")]
    init_containers = [str(c.get("name", "")) for c in (spec.get("initContainers") or []) if c.get("name")]
    ports: list[int] = []
    for c in spec.get("containers") or []:
        for p in c.get("ports") or []:
            cp = p.get("containerPort")
            if isinstance(cp, int):
                ports.append(cp)

    sidecars = native_sidecars(spec.get("initContainers") or [])
    c_statuses = list(status_obj.get("containerStatuses") or [])
    total_count = (len(containers) or len(c_statuses)) + len(sidecars)
    # Without its sidecar a pod is not ready and gets no traffic, so it counts like the app.
    c_statuses += [st for st in status_obj.get("initContainerStatuses") or [] if st.get("name") in sidecars]
    ready_count = sum(1 for st in c_statuses if st.get("ready"))
    restarts = sum(int(st.get("restartCount") or 0) for st in c_statuses)
    status_str, last_reason = compute_pod_status(obj)

    owners = meta.get("ownerReferences") or []
    owner = str(owners[0].get("name", "")) if owners else ""
    created = str(meta.get("creationTimestamp") or "")
    name = str(meta.get("name") or "")
    marked = str((meta.get("annotations") or {}).get("kubectl.kubernetes.io/default-container") or "")

    return PodInfo(
        name=name,
        ready=f"{ready_count}/{total_count}",
        status=status_str,
        restarts=restarts,
        age=format_age(created),
        ip=str(status_obj.get("podIP") or "-"),
        node=str(spec.get("nodeName") or "-"),
        containers=app_container_first(containers, name, marked),
        init_containers=init_containers,
        labels=dict(meta.get("labels") or {}),
        owner=owner,
        last_reason=last_reason,
        ports=ports,
        created_ts=created,
        raw=obj,
    )


def parse_deployment_json(obj: dict[str, Any]) -> DeploymentInfo:
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    status_obj = obj.get("status") or {}

    desired = int(spec.get("replicas") if spec.get("replicas") is not None else 1)
    ready = int(status_obj.get("readyReplicas") or 0)
    up_to_date = int(status_obj.get("updatedReplicas") or 0)
    available = int(status_obj.get("availableReplicas") or 0)

    pod_spec = (spec.get("template") or {}).get("spec") or {}
    images = [shorten_image(str(c.get("image") or "")) for c in (pod_spec.get("containers") or [])]
    selector = dict(((spec.get("selector") or {}).get("matchLabels")) or {})
    return DeploymentInfo(
        name=str(meta.get("name") or ""),
        ready=f"{ready}/{desired}",
        desired=desired,
        up_to_date=up_to_date,
        available=available,
        age=format_age(meta.get("creationTimestamp")),
        images=images,
        selector=selector,
        raw=obj,
    )


def parse_configmap_json(obj: dict[str, Any]) -> ConfigMapInfo:
    meta = obj.get("metadata") or {}
    data = {str(k): str(v) for k, v in (obj.get("data") or {}).items()}
    binary_keys = [f"{k} (binary)" for k in (obj.get("binaryData") or {}).keys()]
    keys = sorted(data.keys()) + sorted(binary_keys)
    return ConfigMapInfo(
        name=str(meta.get("name") or ""),
        data_count=len(keys),
        age=format_age(meta.get("creationTimestamp")),
        keys=keys,
        data=data,
        raw=obj,
    )


def parse_secret_json(obj: dict[str, Any]) -> SecretInfo:
    meta = obj.get("metadata") or {}
    data = {str(k): str(v) for k, v in (obj.get("data") or {}).items()}
    keys = sorted(data.keys())
    return SecretInfo(
        name=str(meta.get("name") or ""),
        secret_type=str(obj.get("type") or "Opaque"),
        data_count=len(keys),
        age=format_age(meta.get("creationTimestamp")),
        keys=keys,
        data_b64=data,
        raw=obj,
        # The first one is the server's own, the others belong to those who issued it.
        certificate=next(iter(certificates_in(base64.b64decode(data.get("tls.crt", "")))), None),
    )


def parse_event_json(obj: dict[str, Any]) -> EventInfo:
    meta = obj.get("metadata") or {}
    inv = obj.get("involvedObject") or {}
    ts = str(
        obj.get("lastTimestamp")
        or obj.get("eventTime")
        or (obj.get("series") or {}).get("lastObservedTime")
        or meta.get("creationTimestamp")
        or ""
    )
    kind = str(inv.get("kind") or "")
    name = str(inv.get("name") or "")
    ref = f"{kind}/{name}" if kind and name else (name or kind or "-")
    return EventInfo(
        last_seen=format_age(ts),
        event_type=str(obj.get("type") or "Normal"),
        reason=str(obj.get("reason") or "-"),
        obj=ref,
        count=int(obj.get("count") or (obj.get("series") or {}).get("count") or 1),
        message=clean(str(obj.get("message") or "")).strip(),
        timestamp=ts,
        raw=obj,
    )


def event_belongs_to(obj: str, deployment: str) -> bool:
    """Is 'Pod/pay-7d9f8b6c5d-x2x4z' part of the deployment 'pay'?

    The deployment itself hardly reports anything: failed starts and health checks are events of
    its pods, and a used-up quota is one of the ReplicaSet in between. Kubernetes names them after
    the deployment plus a hash, for which it only uses the characters 4-9 and b c d f.
    """
    kind, _, name = obj.partition("/")
    stem, version = deployment + "-", "[4-9bcdf]{6,10}"
    if kind != "Pod" and name == deployment:
        return True
    if kind == "Pod":
        name, version = name[:-5], version + "-"  # the last five are random
        if len(name) == 58:  # longer names are cut off there, in the middle of the hash or even before it
            stem, version = stem[:58], "[4-9bcdf]*-?"
    return name.startswith(stem) and bool(re.fullmatch(version, name[len(stem) :]))


def events_about(events: list[EventInfo], about: str) -> list[EventInfo]:
    """Events of one object by its name, or of a deployment and all its pods: 'Deployment/pay'."""
    deployment = about.removeprefix("Deployment/")
    if deployment != about:
        events = [e for e in events if event_belongs_to(e.obj, deployment)]
    elif about:
        events = [e for e in events if e.obj.rpartition("/")[2] == about]
    return sorted(events, key=lambda e: e.timestamp, reverse=True)


def route_backends(spec: dict[str, Any]) -> list[tuple[str, int]]:
    """Services behind a Route with their share of the traffic in percent, busiest first."""
    backends = [spec.get("to") or {}] + list(spec.get("alternateBackends") or [])
    weights = [(str(b.get("name") or "-"), 100 if b.get("weight") is None else int(b["weight"])) for b in backends]
    total = sum(w for _, w in weights)
    # A tiny share must not round down to "gets nothing".
    return sorted(((n, max(1, round(100 * w / total)) if w else 0) for n, w in weights), key=lambda x: -x[1])


def backends_text(backends: list[tuple[str, int]]) -> str:
    if len(backends) == 1 and backends[0][1]:
        return backends[0][0]
    return ", ".join(f"{name} {percent}%" for name, percent in backends)


def _beyond_own(names: list[str], own: str) -> str:
    """The first name that says more than the deployment's own name, and how many others there are."""
    others = [n for n in names if n != own]
    if not others:
        return ""
    return f" {others[0]}" + (f" +{len(others) - 1}" if len(others) > 1 else "")


def mark_traffic(
    deployments: list[DeploymentInfo], services: list[ServiceInfo], routes: list[RouteInfo]
) -> list[DeploymentInfo]:
    """Note which deployments receive traffic, by following Route -> Service -> pod labels.

    This finds the live side for both usual blue/green switches: changed Route weights and a
    changed Service selector. A Route or Service is named when it is not called like the
    deployment, so the real address can be told from a preview address of the idle side.
    """
    selectors = [(s.name, set(s.selector.split(","))) for s in services if s.selector != "-"]
    reached_by: dict[str, list[str]] = {}
    for dep in deployments:
        template = (dep.raw.get("spec") or {}).get("template") or {}
        labels = {f"{k}={v}" for k, v in ((template.get("metadata") or {}).get("labels") or {}).items()}
        reached_by[dep.name] = [service for service, wanted in selectors if wanted <= labels]
    running = collections.Counter(s for dep in deployments if dep.desired for s in reached_by[dep.name])
    for dep in deployments:
        shares = sorted(
            (
                (percent, service, route.name)
                for route in routes
                for service, percent in route.backends or [(route.service, 100)]
                if service in reached_by[dep.name]
            ),
            # By name: the main address usually is the shortest, and "pay" sorts before "pay-preview".
            key=lambda share: (share[2] == dep.name, share[2]),
        )
        live = [share for share in shares if share[0]]
        replaced = dep.desired == 0 and (not live or running[live[0][1]])  # another side does the work
        if replaced or (shares and not live):
            dep.traffic = "idle"
        elif live:
            percent, service, _ = live[0]
            dep.live_routes = [(route, share) for share, _, route in live]
            part = " shared" if running[service] > 1 else f" {percent}%" if percent < 100 else ""
            dep.traffic = "LIVE" + part + _beyond_own([route for route, _ in dep.live_routes], dep.name)
        elif reached_by[dep.name]:
            dep.traffic = "internal" + _beyond_own(sorted(reached_by[dep.name]), dep.name)
        else:
            dep.traffic = "-"
    return deployments


def parse_oc_table(text: str) -> list[TableRow]:
    """Split an aligned table as printed by oc: every column starts where its title starts."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    starts = [m.start() for m in re.finditer(r"(?:^|(?<=  ))\S", lines[0])]
    spans = list(zip(starts, starts[1:] + [None]))
    titles = [lines[0][a:b].strip() for a, b in spans]
    return [TableRow({t: clean(line[a:b]).strip() for t, (a, b) in zip(titles, spans)}) for line in lines[1:]]


def tidy_types(rows: list[TableRow]) -> list[TableRow]:
    """Add plain words to 'oc api-resources' and put the common types first.

    Of several types with one name, oc takes the common one for the plain name; the others
    need their full name.group.
    """
    count = collections.Counter(r.name for r in rows)
    order = {full: i for i, full in enumerate(KNOWN_TYPES)}
    ranked: list[tuple[int, str, TableRow]] = []
    for r in rows:
        group = r.cells.get("APIGROUP") or r.cells.get("APIVERSION", "").rpartition("/")[0]
        full = f"{r.name}.{group}" if group else r.name
        if full not in order and count[r.name] > 1:
            r.cells["NAME"] = full
        r.cells["NOTE"] = KNOWN_TYPES[full][1] if full in order else f"{r.cells.get('KIND', '')} {group}".strip()
        ranked.append((order.get(full, len(order)), r.name, r))
    return [r for *_, r in sorted(ranked, key=lambda x: x[:2])]


def parse_route_json(obj: dict[str, Any]) -> RouteInfo:
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    tls = spec.get("tls") or {}
    tls_str = str(tls.get("termination") or "-") if isinstance(tls, dict) and tls else "-"
    port = str((spec.get("port") or {}).get("targetPort") or "-")
    backends = route_backends(spec)
    return RouteInfo(
        name=str(meta.get("name") or ""),
        host=str(spec.get("host") or "-"),
        path=str(spec.get("path") or "/"),
        service=backends_text(backends),
        port=port,
        tls=tls_str,
        age=format_age(meta.get("creationTimestamp")),
        raw=obj,
        backends=backends,
    )


def parse_service_json(obj: dict[str, Any]) -> ServiceInfo:
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    ports_raw = spec.get("ports") or []
    port_strs: list[str] = []
    port_nums: list[int] = []
    for p in ports_raw:
        pnum = p.get("port")
        tp = p.get("targetPort", pnum)
        proto = p.get("protocol", "TCP")
        if isinstance(pnum, int):
            port_nums.append(pnum)
        port_strs.append(f"{pnum}->{tp}/{proto}" if tp != pnum else f"{pnum}/{proto}")
    sel = spec.get("selector") or {}
    sel_str = ",".join(f"{k}={v}" for k, v in sorted(sel.items())) or "-"
    return ServiceInfo(
        name=str(meta.get("name") or ""),
        svc_type=str(spec.get("type") or "ClusterIP"),
        cluster_ip=str(spec.get("clusterIP") or "-"),
        ports=", ".join(port_strs) or "-",
        selector=sel_str,
        age=format_age(meta.get("creationTimestamp")),
        port_nums=port_nums,
        raw=obj,
    )


def format_configmap_text(cm: ConfigMapInfo) -> str:
    lines = [
        f"ConfigMap: {cm.name}",
        f"Age:       {cm.age}",
        f"Keys:      {cm.data_count}",
        "",
    ]
    if not cm.data:
        lines.append("(no text data keys)")
        return "\n".join(lines)
    for key in sorted(cm.data.keys()):
        lines.append(f"=== {key} ===")
        lines.append(cm.data[key].rstrip("\n"))
        lines.append("")
    return "\n".join(lines)


def format_env_and_spec(kind: str, obj: dict[str, Any]) -> str:
    """Extract backend-friendly summary: Images, Resources, Probes, Env, ConfigMounts."""
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    pod_spec = (spec.get("template") or {}).get("spec") if kind.lower().startswith("deploy") else spec
    pod_spec = pod_spec or {}

    lines = [
        f"{kind.upper()}: {meta.get('name', '-')}",
        f"Namespace: {meta.get('namespace', '-')}",
        f"Created:   {meta.get('creationTimestamp', '-')} ({format_age(meta.get('creationTimestamp'))})",
    ]
    labels = meta.get("labels") or {}
    if labels:
        lines.append("Labels:    " + ", ".join(f"{k}={v}" for k, v in sorted(labels.items())))
    lines.append("")

    for section_label, c_list in (
        ("CONTAINERS", pod_spec.get("containers") or []),
        ("INIT CONTAINERS", pod_spec.get("initContainers") or []),
    ):
        if not c_list:
            continue
        for c in c_list:
            lines.append(f"=== {section_label}: {c.get('name', '-')} ===")
            lines.append(f"  Image:   {c.get('image', '-')}")
            ports = c.get("ports") or []
            if ports:
                p_txt = ", ".join(
                    f"{p.get('containerPort')}/{p.get('protocol', 'TCP')}"
                    + (f" ({p.get('name')})" if p.get("name") else "")
                    for p in ports
                )
                lines.append(f"  Ports:   {p_txt}")
            res = c.get("resources") or {}
            req = res.get("requests") or {}
            lim = res.get("limits") or {}
            if req or lim:
                lines.append(
                    f"  CPU:     req={req.get('cpu', '-')}   limit={lim.get('cpu', '-')}"
                )
                lines.append(
                    f"  Memory:  req={req.get('memory', '-')}   limit={lim.get('memory', '-')}"
                )
            for probe_name in ("startupProbe", "readinessProbe", "livenessProbe"):
                pr = c.get(probe_name)
                if isinstance(pr, dict):
                    http = pr.get("httpGet")
                    if isinstance(http, dict):
                        desc = f"HTTP {http.get('path', '/')} :{http.get('port', '-')}"
                    elif "tcpSocket" in pr:
                        desc = f"TCP :{pr['tcpSocket'].get('port', '-')}"
                    elif "exec" in pr:
                        desc = "EXEC " + " ".join(pr["exec"].get("command") or [])
                    else:
                        desc = "configured"
                    lines.append(
                        f"  {probe_name}: {desc} "
                        f"(delay={pr.get('initialDelaySeconds', 0)}s period={pr.get('periodSeconds', 10)}s)"
                    )

            env_from = c.get("envFrom") or []
            if env_from:
                lines.append("  EnvFrom:")
                for ef in env_from:
                    if "configMapRef" in ef:
                        lines.append(f"    - ConfigMap: {ef['configMapRef'].get('name', '-')}")
                    elif "secretRef" in ef:
                        lines.append(f"    - Secret:    {ef['secretRef'].get('name', '-')}")

            envs = c.get("env") or []
            if envs:
                lines.append("  Environment Variables:")
                for ev in envs:
                    ename = ev.get("name", "")
                    if "value" in ev and ev["value"] is not None:
                        val = str(ev["value"])
                    elif "valueFrom" in ev:
                        vf = ev["valueFrom"] or {}
                        if "configMapKeyRef" in vf:
                            ref = vf["configMapKeyRef"]
                            val = f"<ConfigMap:{ref.get('name')}/{ref.get('key')}>"
                        elif "secretKeyRef" in vf:
                            ref = vf["secretKeyRef"]
                            val = f"<Secret:{ref.get('name')}/{ref.get('key')}>"
                        elif "fieldRef" in vf:
                            val = f"<Field:{vf['fieldRef'].get('fieldPath')}>"
                        else:
                            val = "<valueFrom>"
                    else:
                        val = ""
                    lines.append(f"    {ename} = {val}")

            mounts = c.get("volumeMounts") or []
            if mounts:
                lines.append("  Volume Mounts:")
                for m in mounts:
                    ro = " (ro)" if m.get("readOnly") else ""
                    lines.append(f"    {m.get('mountPath', '-')}  <-  {m.get('name', '-')}{ro}")
            lines.append("")

    vols = pod_spec.get("volumes") or []
    if vols:
        lines.append("=== VOLUMES ===")
        for v in vols:
            vname = v.get("name", "-")
            if "configMap" in v:
                lines.append(f"  {vname}: ConfigMap/{v['configMap'].get('name', '-')}")
            elif "secret" in v:
                lines.append(f"  {vname}: Secret/{v['secret'].get('secretName', '-')}")
            elif "persistentVolumeClaim" in v:
                lines.append(f"  {vname}: PVC/{v['persistentVolumeClaim'].get('claimName', '-')}")
            elif "emptyDir" in v:
                lines.append(f"  {vname}: emptyDir")
            else:
                lines.append(f"  {vname}: {','.join(k for k in v.keys() if k != 'name')}")
    return "\n".join(lines)


def simple_yaml_dump(obj: Any, indent: int = 0) -> str:
    """Lightweight pure-Python YAML serializer for offline demo/fallback views."""
    pad = " " * indent
    if isinstance(obj, dict):
        if not obj:
            return "{}"
        out: list[str] = []
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                out.append(f"{pad}{k}:")
                out.append(simple_yaml_dump(v, indent + 2))
            else:
                out.append(f"{pad}{k}: {simple_yaml_dump(v, 0)}")
        return "\n".join(out)
    if isinstance(obj, list):
        if not obj:
            return "[]"
        out = []
        for item in obj:
            if isinstance(item, dict) and item:
                first = True
                for k, v in item.items():
                    prefix = f"{pad}- " if first else f"{pad}  "
                    first = False
                    if isinstance(v, (dict, list)) and v:
                        out.append(f"{prefix}{k}:")
                        out.append(simple_yaml_dump(v, indent + 4))
                    else:
                        out.append(f"{prefix}{k}: {simple_yaml_dump(v, 0)}")
            else:
                out.append(f"{pad}- {simple_yaml_dump(item, 0)}")
        return "\n".join(out)
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, float)):
        return str(obj)
    s = str(obj)
    if "\n" in s:
        block = "\n".join(" " * (indent + 2) + ln for ln in s.splitlines())
        return "|\n" + block
    if not s or any(c in s for c in ":#{}[]&*!|>'\"%@`") or s.strip() != s:
        return json.dumps(s, ensure_ascii=False)
    return s


class Feed:
    """Bounded async log feed with backpressure for oc logs or demo streams."""

    def __init__(self) -> None:
        self.events: queue.Queue[tuple[str, str, Any]] = queue.Queue(64)
        self.behind = False  # there is more than the last `pump` had time for
        self._incoming = self._arrivals()
        self.ended = threading.Event()
        self.proc: list[subprocess.Popen[bytes]] = []
        self.active: set[str] = set()
        self.known_up_to: dict[str, str] = {}  # source -> timestamp of lines that are here already
        self.errors: collections.deque[str] = collections.deque(maxlen=20)

    def offer(self, src: str, kind: str, data: Any) -> None:
        while not self.ended.is_set():
            try:
                self.events.put((src, kind, data), timeout=0.15)
                return
            except queue.Full:
                pass

    def start_cmd(self, src: str, cmd: list[str], commands: CommandLog) -> None:
        record = commands.start(cmd)
        try:
            p = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                stdout=subprocess.PIPE,
                bufsize=65536,
            )
        except OSError as err:
            commands.finish(record, FAILED, str(err))
            raise
        complaints: collections.deque[str] = collections.deque(maxlen=5)
        self.proc.append(p)
        self.active.add(src)

        def drain_errors() -> None:
            assert p.stderr is not None
            with p.stderr:
                for line in iter(lambda: p.stderr.readline(4096), b""):
                    txt = clean(line.decode("utf-8", "replace")).strip()
                    if txt:
                        complaints.append(txt)
                        self.offer(src, "note", txt)

        def read_stdout() -> None:
            assert p.stdout is not None
            with p.stdout:
                self.read_lines(src, p.stdout)
            code = p.wait()
            err_thread.join(1)
            self.offer(src, "exit", code)

        def note_end() -> None:  # not in the reader: that one waits while nobody looks at the log
            code = p.wait()
            result = STOPPED if self.ended.is_set() else FAILED if code else WORKED
            err_thread.join(1)
            commands.finish(record, result, "\n".join(complaints))

        err_thread = threading.Thread(target=drain_errors, daemon=True)
        err_thread.start()
        threading.Thread(target=read_stdout, daemon=True).start()
        threading.Thread(target=note_end, daemon=True).start()

    def read_lines(self, src: str, stream: io.BufferedReader) -> None:
        """Hand over what has arrived, all lines at once: one by one takes three times as long."""
        rest = b""
        while not self.ended.is_set() and (chunk := stream.read1(65536)):
            whole, end, rest = (rest + chunk).rpartition(b"\n")
            if end:
                self.offer(src, "lines", whole.decode("utf-8", "replace").split("\n"))
            while len(rest) >= MAX_EVENT:
                self.offer(src, "part", rest[:MAX_EVENT].decode("utf-8", "replace"))
                rest = rest[MAX_EVENT:]
        if rest:
            self.offer(src, "lines", [rest.decode("utf-8", "replace")])

    def _arrivals(self) -> Iterator[tuple[str, str, Any] | None]:
        """One line, note or end after the other. None when there is nothing at the moment."""
        while True:
            try:
                src, kind, value = self.events.get_nowait()
            except queue.Empty:
                yield None
                continue
            if kind == "lines":
                for line in value:
                    yield src, "line", line
            else:
                yield src, kind, value

    def start_synthetic(
        self,
        src: str,
        initial_lines: Iterable[str],
        live_lines: Iterable[str] = (),
        live_interval: float = 2.4,
        stay: bool = False,
    ) -> None:
        """Feed synthetic demo lines (initial batch + optional live drip), then `stay` connected or end."""
        self.active.add(src)

        def run() -> None:
            for lines in itertools.batched(initial_lines, 500):
                self.offer(src, "lines", lines)
            for line in live_lines:
                if self.ended.wait(live_interval):
                    break
                self.offer(src, "line", line + "\n")
            if stay:
                self.ended.wait()
            self.offer(src, "exit", 0)

        threading.Thread(target=run, daemon=True).start()

    def pump(self, history: History) -> bool:
        """Take in new lines, but never for so long that a key has to wait. `behind` tells if there are more."""
        taken = 0
        until = time.monotonic() + 0.025
        self.behind = True
        while time.monotonic() < until:
            arrival = next(self._incoming)
            if arrival is None and taken > 50:
                time.sleep(0.001)  # they are pouring in: oc hands over only some lines at a time, above all on Windows
                continue
            if arrival is None:
                self.behind = False
                break
            src, kind, value = arrival
            taken += 1
            if kind in ("line", "part"):
                if src in self.known_up_to:
                    stamp = OC_STAMP.match(value)  # "Z" would sort after digits
                    if stamp and stamp[1].rstrip("Z") <= self.known_up_to[src].rstrip("Z"):
                        continue
                history.splits += kind == "part"  # longer than any line should be
                history.push(src, value)
            elif kind == "note":
                if "previous terminated container" in value:  # not a failure, although oc calls it one
                    value = "has not crashed, so there is no earlier log of it"
                self.errors.append(f"{src} | {value}")
            else:
                self.active.discard(src)
                if value and not any(err.startswith(src + " | ") for err in self.errors):
                    self.errors.append(f"{src} | oc stopped (exit {value})")
        return taken > 0

    def close(self) -> None:
        self.ended.set()
        for p in self.proc:
            if p.poll() is None:
                try:
                    p.terminate()
                except OSError:
                    pass
        for p in self.proc:
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


class LogDownload:
    """A whole log on its way into a new file. oc writes the file itself, so it can be of any size.

    Its name ends in .part until it is complete, so nobody takes half a log for all of it.
    """

    def __init__(self, wanted: str) -> None:
        for self.path in new_names(wanted):
            self.part = self.path.with_name(self.path.name + ".part")
            if self.path.exists():
                continue
            with contextlib.suppress(FileExistsError):
                self.file = open(self.part, "xb")
                break
        self.result, self.error = RUNNING, ""
        self.stopping = False
        self.proc: subprocess.Popen[bytes] | None = None

    def start_cmd(self, cmd: list[str], record: CommandRecord, commands: CommandLog) -> None:
        try:
            with self.file:
                self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=self.file, stderr=subprocess.PIPE)
        except OSError as err:
            self.finish(str(err))
            commands.finish(record, FAILED, str(err))
            raise

        def wait() -> None:
            _, complaints = self.proc.communicate()
            code = self.proc.returncode
            self.finish((clean(complaints.decode("utf-8", "replace")).strip() or f"oc stopped (exit {code})") if code else "")
            commands.finish(record, self.result, self.error)

        threading.Thread(target=wait, daemon=True).start()

    def stop(self) -> None:
        self.stopping = True
        if self.proc is not None and self.result == RUNNING:
            self.proc.kill()

    def finish(self, error: str = "") -> None:
        """Give the file its real name. What came before an error is kept, half a log can still help."""
        stopped = self.stopping
        try:
            if stopped or error and not self.size:
                self.part.unlink()
            elif not error:
                self.part.rename(self.path)
        except OSError as err:  # e.g. a virus scanner looks at it right now
            error = error or str(err)
        self.error = "" if stopped else error
        self.result = STOPPED if stopped else FAILED if error else WORKED

    @property
    def size(self) -> int:
        for file in (self.part, self.path):
            with contextlib.suppress(OSError):
                return file.stat().st_size
        return 0


def troubled_first(pods: list[PodInfo]) -> list[PodInfo]:
    return sorted(pods, key=lambda p: (p.status == "Running" and p.all_ready, p.name))


def own_secrets_first(secrets: list[SecretInfo]) -> list[SecretInfo]:
    return sorted(secrets, key=lambda s: (s.generated, s.name))


class PortForwardManager:
    """Manages active background oc port-forward processes with clean teardown."""

    def __init__(self) -> None:
        self.entries: list[PortForwardEntry] = []
        self._next_id = 1
        self._lock = threading.Lock()

    def start(
        self,
        client: OcClient | DemoClient,
        ctx: str,
        ns: str,
        target: str,
        local_port: int,
        remote_port: int,
    ) -> PortForwardEntry:
        with self._lock:
            entry = PortForwardEntry(
                entry_id=self._next_id,
                ctx=ctx,
                ns=ns,
                target=target,
                local_port=local_port,
                remote_port=remote_port,
            )
            self._next_id += 1
            self.entries.append(entry)

        try:
            started = client.start_port_forward_proc(ctx, ns, target, local_port, remote_port)
        except OSError as err:
            entry.status, entry.message = "FAILED", str(err)
            raise
        if started is None:
            # Demo mode simulation
            entry.status = "ACTIVE (DEMO)"
            entry.message = f"Forwarding 127.0.0.1:{local_port} -> {target}:{remote_port}"
            return entry

        proc, record = started
        entry.proc = proc

        def watch() -> None:
            assert proc.stdout is not None and proc.stderr is not None

            def read_out() -> None:
                with proc.stdout:
                    for raw in iter(lambda: proc.stdout.readline(4096), b""):
                        line = clean(raw.decode("utf-8", "replace")).strip()
                        if line:
                            entry.message = line
                            if "Forwarding from" in line:
                                entry.status = "ACTIVE"

            def read_err() -> None:
                with proc.stderr:
                    for raw in iter(lambda: proc.stderr.readline(4096), b""):
                        line = clean(raw.decode("utf-8", "replace")).strip()
                        if line:
                            entry.message = line

            t1 = threading.Thread(target=read_out, daemon=True)
            t2 = threading.Thread(target=read_err, daemon=True)
            t1.start()
            t2.start()
            code = proc.wait()
            t1.join(1)
            t2.join(1)
            if entry.status != "STOPPED":
                entry.status = "EXITED" if code == 0 else f"FAILED ({code})"
                client.commands.finish(record, FAILED if code else WORKED, entry.message if code else "")
            else:
                client.commands.finish(record, STOPPED)

        threading.Thread(target=watch, daemon=True).start()
        return entry

    def active_count(self) -> int:
        return sum(1 for e in self.entries if e.status.startswith(("ACTIVE", "STARTING")))

    def stop(self, entry_id: int) -> bool:
        with self._lock:
            entry = next((e for e in self.entries if e.entry_id == entry_id), None)
            if not entry:
                return False
            entry.status = "STOPPED"
            if entry.proc and entry.proc.poll() is None:
                try:
                    entry.proc.terminate()
                except OSError:
                    pass
            return True

    def stop_all(self) -> None:
        with self._lock:
            for entry in self.entries:
                if entry.proc and entry.proc.poll() is None:
                    try:
                        entry.proc.terminate()
                    except OSError:
                        pass
            for entry in self.entries:
                if entry.proc and entry.proc.poll() is None:
                    try:
                        entry.proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        entry.proc.kill()
                        entry.proc.wait()


class OcTimeout(ValueError):
    """oc did not answer in time. Asking again at once would only double the wait."""


class OcClient:
    """Real OpenShift CLI wrapper (uses oc / oc.exe exclusively via argv lists)."""

    is_demo = False

    def __init__(self) -> None:
        self.commands = CommandLog()

    def _run(self, args: list[str], timeout: float = 20.0, partial_ok: bool = False) -> str:
        record = self.commands.start(["oc", *args])
        try:
            answer = self._ask(args, timeout, partial_ok)
        except BaseException as err:
            self.commands.finish(record, FAILED, str(err))
            raise
        self.commands.finish(record, WORKED)
        return answer

    def _ask(self, args: list[str], timeout: float, partial_ok: bool) -> str:
        try:
            res = subprocess.run(
                ["oc"] + args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
        except FileNotFoundError:
            raise ValueError("oc is not on PATH. Run 'oc login' or try --demo / --file PATH.")
        except subprocess.TimeoutExpired:
            raise OcTimeout("oc command timed out. Check VPN/cluster connection and 'oc whoami'.")
        if res.returncode != 0 and not (partial_ok and res.stdout.strip()):
            err = clean(res.stderr.decode("utf-8", "replace")).strip()[:1200]
            raise ValueError(err or f"oc exited with code {res.returncode}")
        return res.stdout.decode("utf-8", "replace")

    def _scope(self, ctx: str, ns: str) -> list[str]:
        args: list[str] = []
        if ctx:
            args.append(f"--context={ctx}")
        if ns:
            args.append(f"--namespace={validate_name(ns, 'namespace')}")
        return args

    def list_contexts(self) -> list[ContextInfo]:
        """All that `oc login` has stored: each context with its project and the cluster behind it."""
        raw = self._run(["config", "view", "-o", "json"])
        doc = json.loads(raw)
        cur = str(doc.get("current-context") or "")
        servers = {c.get("name"): (c.get("cluster") or {}).get("server") for c in doc.get("clusters") or []}
        items: list[ContextInfo] = []
        for entry in doc.get("contexts") or []:
            name = str(entry.get("name") or "")
            c = entry.get("context") or {}
            items.append(
                ContextInfo(
                    name=name,
                    current=(name == cur),
                    cluster=str(c.get("cluster") or "-"),
                    namespace=str(c.get("namespace") or "default"),
                    server=str(servers.get(c.get("cluster")) or ""),
                )
            )
        return sorted(items, key=lambda x: (not x.current, x.name))

    def list_projects(self, ctx: str) -> list[ProjectInfo]:
        ctx_args = [f"--context={ctx}"] if ctx else []
        try:
            raw = self._run(["get", "projects", "-o", "json"] + ctx_args)
        except ValueError:
            raw = self._run(["get", "namespaces", "-o", "json"] + ctx_args)
        doc = json.loads(raw)
        items: list[ProjectInfo] = []
        for obj in doc.get("items") or []:
            meta = obj.get("metadata") or {}
            ann = meta.get("annotations") or {}
            status = str((obj.get("status") or {}).get("phase") or "Active")
            items.append(
                ProjectInfo(
                    name=str(meta.get("name") or ""),
                    display_name=str(ann.get("openshift.io/display-name") or ""),
                    status=status,
                    age=format_age(meta.get("creationTimestamp")),
                )
            )
        return sorted(items, key=lambda x: x.name)

    def list_deployments(self, ctx: str, ns: str) -> list[DeploymentInfo]:
        scope = ["-o", "json"] + self._scope(ctx, ns)
        try:
            # One oc call for all three: starting oc is the slow part, above all on Windows.
            docs = json.loads(self._run(["get", "deployments,services,routes"] + scope)).get("items") or []
        except OcTimeout:
            raise
        except ValueError:
            # No routes on this cluster, no permission, or their API is down: show the rest without traffic.
            docs = json.loads(self._run(["get", "deployments"] + scope)).get("items") or []
            return sorted((parse_deployment_json(o) for o in docs), key=lambda d: d.name)
        items = [parse_deployment_json(o) for o in docs if o.get("kind") == "Deployment"]
        services = [parse_service_json(o) for o in docs if o.get("kind") == "Service"]
        routes = [parse_route_json(o) for o in docs if o.get("kind") == "Route"]
        return sorted(mark_traffic(items, services, routes), key=lambda d: d.name)

    def list_pods(self, ctx: str, ns: str, label_selector: str = "") -> list[PodInfo]:
        args = ["get", "pods", "-o", "json"] + self._scope(ctx, ns)
        if label_selector:
            args.extend(["-l", label_selector])
        raw = self._run(args)
        doc = json.loads(raw)
        return troubled_first([parse_pod_json(obj) for obj in (doc.get("items") or [])])

    def list_configmaps(self, ctx: str, ns: str) -> list[ConfigMapInfo]:
        raw = self._run(["get", "configmaps", "-o", "json"] + self._scope(ctx, ns))
        doc = json.loads(raw)
        items = [parse_configmap_json(obj) for obj in (doc.get("items") or [])]
        return sorted(items, key=lambda c: c.name)

    def list_secrets(self, ctx: str, ns: str) -> list[SecretInfo]:
        raw = self._run(["get", "secrets", "-o", "json"] + self._scope(ctx, ns))
        doc = json.loads(raw)
        return own_secrets_first([parse_secret_json(obj) for obj in (doc.get("items") or [])])

    def list_events(self, ctx: str, ns: str, about: str = "") -> list[EventInfo]:
        args = ["get", "events", "-o", "json"] + self._scope(ctx, ns)
        if about and "/" not in about:  # oc can only search for one exact name
            args.append(f"--field-selector=involvedObject.name={about}")
        doc = json.loads(self._run(args))
        return events_about([parse_event_json(obj) for obj in (doc.get("items") or [])], about)

    def list_routes(self, ctx: str, ns: str) -> list[RouteInfo]:
        try:
            raw = self._run(["get", "routes", "-o", "json"] + self._scope(ctx, ns))
        except ValueError as err:
            if "the server doesn't have a resource type" in str(err).lower():
                return []
            raise
        doc = json.loads(raw)
        items = [parse_route_json(obj) for obj in (doc.get("items") or [])]
        return sorted(items, key=lambda r: r.name)

    def list_services(self, ctx: str, ns: str) -> list[ServiceInfo]:
        raw = self._run(["get", "services", "-o", "json"] + self._scope(ctx, ns))
        doc = json.loads(raw)
        items = [parse_service_json(obj) for obj in (doc.get("items") or [])]
        return sorted(items, key=lambda s: s.name)

    def list_any(self, ctx: str, ns: str, kind: str) -> list[TableRow]:
        """Any resource type oc knows, with the columns oc itself prints."""
        if kind == "all":
            raise ValueError("':all' mixes different types. Open :types and pick one.")
        # Not in chunks: oc may align a later chunk differently, and the columns are found by position.
        args = ["get", validate_name(kind, "resource type"), "-o", "wide", "--chunk-size=0"]
        return parse_oc_table(self._run(args + self._scope(ctx, ns)))

    def list_types(self, ctx: str) -> list[TableRow]:
        # oc reports an error if any add-on API is down, but still prints all the others.
        args = ["api-resources", "--verbs=list"] + self._scope(ctx, "")
        return tidy_types(parse_oc_table(self._run(args, timeout=60.0, partial_ok=True)))

    def top_pods(self, ctx: str, ns: str) -> list[TableRow]:
        return parse_oc_table(self._run(["adm", "top", "pods", "--sort-by=memory"] + self._scope(ctx, ns)))

    def explain(self, ctx: str, kind: str) -> str:
        return clean(self._run(["explain", validate_name(kind, "resource type")] + self._scope(ctx, "")))

    def describe(self, ctx: str, ns: str, kind: str, name: str) -> str:
        return clean(
            self._run(["describe", kind, validate_object(name, kind)] + self._scope(ctx, ns))
        )

    def get_yaml(self, ctx: str, ns: str, kind: str, name: str) -> str:
        return clean(
            self._run(["get", kind, validate_object(name, kind), "-o", "yaml"] + self._scope(ctx, ns))
        )

    def get_env_spec(self, ctx: str, ns: str, kind: str, name: str) -> str:
        raw = self._run(["get", kind, validate_name(name, kind), "-o", "json"] + self._scope(ctx, ns))
        return format_env_and_spec(kind, json.loads(raw))

    def rollout_restart(self, ctx: str, ns: str, deployment_name: str) -> str:
        return clean(
            self._run(
                ["rollout", "restart", f"deployment/{validate_name(deployment_name, 'deployment')}"]
                + self._scope(ctx, ns)
            )
        ).strip()

    def delete_pod(self, ctx: str, ns: str, pod_name: str) -> str:
        return clean(
            # Without --wait=false oc waits until the app has shut down, which takes Java up to a minute.
            self._run(["delete", "pod", validate_name(pod_name, "pod"), "--wait=false"] + self._scope(ctx, ns))
        ).strip()

    def read_logs(
        self,
        feed: Feed,
        ctx: str,
        ns: str,
        targets: list[tuple[str, str]],
        *,
        tail: int,
        since: str = "",
        previous: bool = False,
        snapshot: bool = False,
        after: str = "",
    ) -> None:
        """Let the logs of (pod, container) pairs run into the feed, next to what it already gets.

        A `tail` of -1 means all lines. `after` is the timestamp of the last known line, to go on
        with a log that broke off.
        """
        for pod, container in targets:
            if after:  # oc counts in whole seconds here; Feed drops what comes twice
                part = f"--since-time={after}"
            elif since:
                part = f"--since={oc_duration(since)}"
            else:
                part = f"--tail={tail}"
            args = self._logs_args(ctx, ns, pod, container, part, previous)
            if not previous and not snapshot:
                args.append("--follow")
            src = f"{pod}/{container}" if container else pod
            if after:
                feed.known_up_to[src] = after
            else:
                feed.known_up_to.pop(src, None)
            feed.start_cmd(src, args, self.commands)

    def _logs_args(self, ctx: str, ns: str, pod: str, container: str, part: str, previous: bool) -> list[str]:
        args = ["oc", "logs", validate_name(pod, "pod"), *self._scope(ctx, ns), "--timestamps=true", part]
        if container:
            args.extend(["-c", validate_name(container, "container")])
        return args + ["--previous"] * previous

    def save_log(self, ctx: str, ns: str, pod: str, container: str, path: str, previous: bool = False) -> LogDownload:
        """Write everything oc has of a log into a file, in the background."""
        args = self._logs_args(ctx, ns, pod, container, "--tail=-1", previous)
        record = self.commands.start(args)
        try:
            download = LogDownload(path)
        except (OSError, ValueError) as err:
            self.commands.finish(record, FAILED, str(err))
            raise
        download.start_cmd(args, record, self.commands)
        return download

    def run_exec_shell(self, ctx: str, ns: str, pod: str, container: str = "") -> int:
        args = ["oc", "rsh"] + self._scope(ctx, ns)
        if container:
            args.extend(["-c", validate_name(container, "container")])
        args.append(validate_name(pod, "pod"))
        record = self.commands.start(args)
        try:
            res = subprocess.run(args)
        except BaseException as err:
            self.commands.finish(record, FAILED, str(err))
            raise
        # Either oc could not open the shell, or that is the code of the last thing typed in there.
        self.commands.finish(record, f"exit {res.returncode}" if res.returncode else WORKED)
        return res.returncode

    def start_port_forward_proc(
        self, ctx: str, ns: str, target: str, local_port: int, remote_port: int
    ) -> tuple[subprocess.Popen[bytes], CommandRecord]:
        args = ["oc", "port-forward"] + self._scope(ctx, ns) + [target, f"{local_port}:{remote_port}"]
        record = self.commands.start(args)
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as err:
            self.commands.finish(record, FAILED, str(err))
            raise
        return proc, record


def _oc_table(titles: str, rows: list[str]) -> str:
    """Demo tables written as 'a | b | c', laid out the way oc prints them."""
    grid = [[cell.strip() for cell in line.split("|")] for line in [titles] + rows]
    widths = [max(len(row[i]) for row in grid) for i in range(len(grid[0]))]
    return "\n".join("   ".join(cell.ljust(w) for cell, w in zip(row, widths)) for row in grid)


DEMO_TABLES: dict[str, tuple[str, list[str]]] = {
    "horizontalpodautoscalers": (
        "NAME | REFERENCE | TARGETS | MINPODS | MAXPODS | REPLICAS | AGE",
        [
            "directory-api | Deployment/directory-api | cpu: 71%/80% | 2 | 6 | 2 | 92d",
            "order-service | Deployment/order-service | cpu: 38%/80% | 2 | 4 | 2 | 90d",
        ],
    ),
    "replicasets": (
        "NAME | DESIRED | CURRENT | READY | AGE | CONTAINERS | IMAGES",
        [
            "directory-api-6b4d4f | 0 | 0 | 0 | 9d | directory-api | registry.corp.local/payments/directory-api:2.18.3",
            "directory-api-7f8b9c | 2 | 2 | 2 | 3h | directory-api | registry.corp.local/payments/directory-api:2.18.4",
            "order-service-5c8d9b | 2 | 2 | 2 | 6h | order-service | registry.corp.local/payments/order-service:3.4.1",
            "order-history-blue-7d9f8b6c5d | 2 | 2 | 2 | 6d | order-history | registry.corp.local/payments/order-history:4.11.3",
            "order-history-green-5c6d7b8f9c | 2 | 2 | 2 | 95m | order-history | registry.corp.local/payments/order-history:4.12.0",
            "payment-gateway-6b9f5d | 1 | 1 | 0 | 24m | payment-gateway | registry.corp.local/payments/payment-gateway:2.14.3",
        ],
    ),
    "cronjobs": (
        "NAME | SCHEDULE | SUSPEND | ACTIVE | LAST SCHEDULE | AGE",
        ["directory-sync | */15 * * * * | False | 1 | 4m | 92d", "nightly-settlement | 0 2 * * * | False | 0 | 14h | 92d"],
    ),
    "jobs": (
        "NAME | STATUS | COMPLETIONS | DURATION | AGE",
        [
            "directory-sync-29381010 | Running | 0/1 | 42s | 42s",
            "nightly-settlement-29380120 | Complete | 1/1 | 6m12s | 14h",
            "nightly-settlement-29378680 | Failed | 0/1 | 9m40s | 38h",
        ],
    ),
    "persistentvolumeclaims": (
        "NAME | STATUS | VOLUME | CAPACITY | ACCESS MODES | STORAGECLASS | AGE",
        ["batch-worker-data | Bound | pvc-3f0c1d52-8a77-4b1e-9d6c-52f1c1a0e7b4 | 20Gi | RWO | thin-csi | 45d"],
    ),
    "endpoints": (
        "NAME | ENDPOINTS | AGE",
        ["directory-api | 10.128.4.21:8080,10.128.4.48:8080 | 92d", "payment-gateway | <none> | 60d"],
    ),
    "resourcequotas": (
        "NAME | AGE | REQUEST | LIMIT",
        ["payments-quota | 92d | pods: 10/40, requests.cpu: 2500m/16 | limits.memory: 15Gi/64Gi"],
    ),
    "nodes": (
        "NAME | STATUS | ROLES | AGE | VERSION | INTERNAL-IP",
        [
            "worker-01 | Ready | worker | 412d | v1.29.8+f10c92d | 10.0.4.11",
            "worker-02 | Ready | worker | 412d | v1.29.8+f10c92d | 10.0.4.12",
            "worker-03 | NotReady | worker | 412d | v1.29.8+f10c92d | 10.0.4.13",
        ],
    ),
    "top": (
        "NAME | CPU(cores) | MEMORY(bytes)",
        [
            "directory-api-7f8b9c-m8p4q | 412m | 1469Mi",
            "directory-api-7f8b9c-x2k9p | 230m | 1105Mi",
            "order-history-green-5c6d7b8f9c-q8k2m | 318m | 988Mi",
            "order-history-green-5c6d7b8f9c-b7n2p | 305m | 961Mi",
            "order-service-5c8d9b-k7n1w | 96m | 802Mi",
            "order-service-5c8d9b-v3r9z | 88m | 790Mi",
            "batch-worker-4b6c8f-p9w5d | 640m | 611Mi",
            "order-history-blue-7d9f8b6c5d-x2x4z | 4m | 604Mi",
            "order-history-blue-7d9f8b6c5d-h5v3r | 3m | 598Mi",
        ],
    ),
}


def _iso_ago(minutes: float) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _der(tag: int, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return bytes([tag]) + (bytes([len(body)]) if len(body) < 128 else b"\x82" + len(body).to_bytes(2, "big")) + body


def _demo_certificate(host: str, days_left: int) -> bytes:
    """Reads like a real certificate, but its key and signature are empty."""

    def name(text: str) -> bytes:
        return _der(0x30, _der(0x31, _der(0x30, _der(0x06, b"\x55\x04\x03"), _der(0x0C, text.encode()))))

    def day(offset: int) -> bytes:
        when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=offset, hours=1)
        return _der(0x17, when.strftime("%y%m%d%H%M%SZ").encode())

    hosts = _der(0x30, _der(0x06, b"\x55\x1d\x11"), _der(0x04, _der(0x30, _der(0x82, host.encode()))))
    validity = _der(0x30, day(days_left - 365), day(days_left))
    fields = (_der(0x02, b"\x01"), _der(0x30), name("Corp Issuing CA 2"), validity, name(host), _der(0x30))
    der = _der(0x30, _der(0x30, *fields, _der(0xA3, _der(0x30, hosts))), _der(0x30), _der(0x03, b"\0"))
    return b"-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(der) + b"-----END CERTIFICATE-----\n"


@dataclasses.dataclass
class DemoPod:
    name: str
    app: str
    node: str
    restarts: int = 0
    last_reason: str = ""
    minutes: int = 0  # age when the demo starts
    born: float = 0.0  # time.monotonic() of its start and end; 0 for pods that were always there
    dies: float = math.inf


class _NotRun(Exception):
    """Raised where the real client would have started oc."""


class _Rehearsal(CommandLog):
    """Given to a real client, it notes the commands down for the demo and lets none of them start."""

    def __init__(self, notes: CommandLog) -> None:
        super().__init__()
        self.notes = notes
        self.records: list[CommandRecord] = []

    def start(self, args: list[str]) -> CommandRecord:
        self.records.append(self.notes.start(args))
        raise _NotRun


class _PaperFeed(Feed):
    def start_cmd(self, src: str, cmd: list[str], commands: CommandLog) -> None:
        with contextlib.suppress(_NotRun):  # go on with the next pod
            super().start_cmd(src, cmd, commands)


def noted_like_oc(method: Callable[..., Any]) -> Callable[..., Any]:
    """For the demo: also note which command the real client runs for this. It is asked, so they cannot differ."""

    @functools.wraps(method)
    def with_note(self: DemoClient, *args: Any, **options: Any) -> Any:
        if getattr(self._noting, "on", False):  # called by another method, which is what counts
            return method(self, *args, **options)
        real = OcClient()
        real.commands = rehearsal = _Rehearsal(self.commands)
        given = [_PaperFeed() if isinstance(a, Feed) else a for a in args]
        with contextlib.suppress(_NotRun, ValueError):
            getattr(real, method.__name__)(*given, **options)
        self._noting.on = True
        result, error = PRETENDED, ""
        try:
            return method(self, *args, **options)
        except ValueError as err:
            result, error = FAILED, str(err)
            raise
        finally:
            self._noting.on = False
            for record in rehearsal.records:
                self.commands.finish(record, result, error)

    return with_note


class DemoClient:
    """Full offline interactive OpenShift cluster simulator for testing & demos."""

    is_demo = True
    restart_seconds = 3.0  # how long one pod takes from its creation until it is ready

    def __init__(self) -> None:
        self.commands = CommandLog()
        self._noting = threading.local()
        self._pods: dict[tuple[str, str], list[DemoPod]] = {}
        self._extra_events: dict[tuple[str, str], list[EventInfo]] = collections.defaultdict(list)
        self._init_cluster_data()

    def _init_cluster_data(self) -> None:
        self._contexts = [
            ContextInfo("ocp-nonprod", True, "api.ocp-nonprod.corp.local:6443", "payments-sit"),
            ContextInfo("ocp-uat", False, "api.ocp-uat.corp.local:6443", "payments-uat"),
            ContextInfo("ocp-prod", False, "api.ocp-prod.corp.local:6443", "payments-prod"),
        ]
        self._projects: dict[str, list[ProjectInfo]] = {
            "ocp-nonprod": [
                ProjectInfo("payments-sit", "Payments SIT Environment", "Active", "92d"),
                ProjectInfo("core-shared", "Shared Platform Services (SIT)", "Active", "180d"),
            ],
            "ocp-uat": [
                ProjectInfo("payments-uat", "Payments UAT Pre-Release", "Active", "90d"),
                ProjectInfo("core-shared-uat", "Shared Platform Services (UAT)", "Active", "180d"),
            ],
            "ocp-prod": [
                ProjectInfo("payments-prod", "Payments PRODUCTION (Protected)", "Active", "365d"),
            ],
        }

    @noted_like_oc
    def list_contexts(self) -> list[ContextInfo]:
        return list(self._contexts)

    @noted_like_oc
    def list_projects(self, ctx: str) -> list[ProjectInfo]:
        return list(self._projects.get(ctx, self._projects["ocp-nonprod"]))

    def _deploy_raw(self, ns: str, name: str, image: str, replicas: int, ready: int, port: int, jvm: str) -> dict[str, Any]:
        return {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": name,
                "namespace": ns,
                "creationTimestamp": _iso_ago(4200),
                "labels": {"app": name, "tier": "backend", "runtime": "java21"},
            },
            "spec": {
                "replicas": replicas,
                "selector": {"matchLabels": {"app": name}},
                "template": {
                    "metadata": {"labels": {"app": name}},
                    "spec": {
                        "containers": [
                            {
                                "name": image.split(":")[0],
                                "image": f"registry.corp.local/payments/{image}",
                                "ports": [{"name": "http", "containerPort": port, "protocol": "TCP"}],
                                "resources": {
                                    "requests": {"cpu": "250m", "memory": "512Mi"},
                                    "limits": {"cpu": "1000m", "memory": "1536Mi"},
                                },
                                "readinessProbe": {
                                    "httpGet": {"path": "/actuator/health/readiness", "port": port},
                                    "initialDelaySeconds": 15,
                                    "periodSeconds": 10,
                                },
                                "livenessProbe": {
                                    "httpGet": {"path": "/actuator/health/liveness", "port": port},
                                    "initialDelaySeconds": 30,
                                    "periodSeconds": 15,
                                },
                                "envFrom": [{"configMapRef": {"name": "common-jvm-opts"}}],
                                "env": [
                                    {"name": "SPRING_PROFILES_ACTIVE", "value": ns.split("-")[-1]},
                                    {"name": "JAVA_TOOL_OPTIONS", "value": jvm},
                                    {
                                        "name": "DB_PASSWORD",
                                        "valueFrom": {"secretKeyRef": {"name": "db-credentials", "key": "password"}},
                                    },
                                    {
                                        "name": "POD_NAME",
                                        "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}},
                                    },
                                ],
                                "volumeMounts": [
                                    {"name": "app-config", "mountPath": "/app/config", "readOnly": True},
                                ],
                            }
                        ],
                        "volumes": [
                            {"name": "app-config", "configMap": {"name": f"{name}-config"}},
                        ],
                    },
                },
            },
            "status": {
                "replicas": replicas,
                "readyReplicas": ready,
                "updatedReplicas": replicas,
                "availableReplicas": ready,
            },
        }

    @noted_like_oc
    def list_deployments(self, ctx: str, ns: str) -> list[DeploymentInfo]:
        specs = [
            ("directory-api", "directory-api:2.18.4", 2, 2, 8080, "-XX:MaxRAMPercentage=75.0 -Duser.timezone=UTC"),
            ("order-service", "order-service:3.4.1", 2, 2, 8080, "-XX:MaxRAMPercentage=75.0 -Dspring.threads.virtual.enabled=true"),
            ("payment-gateway", "payment-gateway:2.14.3", 1, 0 if "prod" not in ns else 1, 8443, "-XX:MaxRAMPercentage=70.0"),
            ("batch-worker", "batch-worker:1.9.0", 1, 1, 8081, "-XX:MaxRAMPercentage=80.0"),
            ("order-history-blue", "order-history:4.11.3", 2, 2, 8080, "-XX:MaxRAMPercentage=75.0"),
            ("order-history-green", "order-history:4.12.0", 2, 2, 8080, "-XX:MaxRAMPercentage=75.0"),
        ]
        items = [parse_deployment_json(self._deploy_raw(ns, *s)) for s in specs]
        return mark_traffic(items, self.list_services(ctx, ns), self.list_routes(ctx, ns))

    def _demo_pods(self, ctx: str, ns: str) -> list[DemoPod]:
        """All pods of the project, including those a restart will only create in some seconds."""
        if (ctx, ns) not in self._pods:
            broken = {} if "prod" in ns else {"restarts": 6, "last_reason": "Error"}
            self._pods[ctx, ns] = [
                DemoPod("directory-api-7f8b9c-x2k9p", "directory-api", "worker-01", minutes=185),
                DemoPod("directory-api-7f8b9c-m8p4q", "directory-api", "worker-02", 1, "OOMKilled", minutes=182),
                DemoPod("order-service-5c8d9b-k7n1w", "order-service", "worker-02", minutes=410),
                DemoPod("order-service-5c8d9b-v3r9z", "order-service", "worker-03", minutes=410),
                DemoPod("payment-gateway-6b9f5d-q4t2m", "payment-gateway", "worker-03", **broken, minutes=24),
                DemoPod("batch-worker-4b6c8f-p9w5d", "batch-worker", "worker-01", minutes=1340),
                DemoPod("order-history-blue-7d9f8b6c5d-x2x4z", "order-history-blue", "worker-01", minutes=8700),
                DemoPod("order-history-blue-7d9f8b6c5d-h5v3r", "order-history-blue", "worker-02", minutes=8700),
                DemoPod("order-history-green-5c6d7b8f9c-q8k2m", "order-history-green", "worker-01", minutes=95),
                DemoPod("order-history-green-5c6d7b8f9c-b7n2p", "order-history-green", "worker-02", minutes=95),
            ]
        return self._pods[ctx, ns]

    def _pod_json(self, ns: str, pod: DemoPod, spec: dict[str, Any]) -> dict[str, Any]:
        """The pod as a real cluster would describe it at this moment."""
        now = time.monotonic()
        age = (now - pod.born) / self.restart_seconds if pod.born else math.inf  # 1.0: ready
        restarts, reason, waiting = pod.restarts, pod.last_reason, ""
        if age < 0.6:
            waiting = "ContainerCreating"
        elif pod.app == "payment-gateway" and "prod" not in ns and age > 1:  # its vault cannot be reached
            restarts, reason, waiting = restarts or 1, "Error", "CrashLoopBackOff"
        app = {
            "name": spec["containers"][0]["name"],
            "ready": age >= 1 and not waiting,
            "restartCount": restarts,
            "state": {"waiting": {"reason": waiting}} if waiting else {"running": {}},
            "lastState": {"terminated": {"reason": reason}} if reason else {},
        }
        helper = {"name": "istio-proxy", "ready": True, "restartCount": 0, "state": {"running": {}}}
        meta = {
            "name": pod.name,
            "namespace": ns,
            "creationTimestamp": _iso_ago(pod.minutes if not pod.born else (now - pod.born) / 60),
            "labels": {"app": pod.app},
            "ownerReferences": [{"kind": "ReplicaSet", "name": pod.name.rpartition("-")[0]}],
        }
        if now > pod.dies:
            meta["deletionTimestamp"] = _iso_ago(0)
        containers = spec["containers"]
        if pod.app == "directory-api":  # a mesh proxy next to the app, listed first as on many clusters
            containers = [{"name": "istio-proxy", "image": "registry.corp.local/mesh/proxyv2:1.24"}, *containers]
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": meta,
            "spec": {**spec, "containers": containers, "nodeName": pod.node},
            "status": {
                "phase": "Pending" if age < 0.6 else "Running",
                "podIP": f"10.128.{len(pod.app)}.{sum(pod.name.encode()) % 200 + 20}",
                "containerStatuses": [] if age < 0.3 else [helper, app][len(containers) == 1 :],
            },
        }

    @noted_like_oc
    def list_pods(self, ctx: str, ns: str, label_selector: str = "") -> list[PodInfo]:
        specs = {d.name: d.raw["spec"]["template"]["spec"] for d in self.list_deployments(ctx, ns)}
        now, goodbye = time.monotonic(), self.restart_seconds / 2
        pods = [
            parse_pod_json(self._pod_json(ns, pod, specs[pod.app]))
            for pod in self._demo_pods(ctx, ns)
            if pod.born <= now < pod.dies + goodbye
        ]
        wanted = [part.partition("=") for part in label_selector.split(",") if part]
        return troubled_first([p for p in pods if all(p.labels.get(key) == value for key, _, value in wanted)])

    @noted_like_oc
    def list_configmaps(self, ctx: str, ns: str) -> list[ConfigMapInfo]:
        env_name = ns.split("-")[-1]
        cms = [
            ConfigMapInfo(
                name="directory-api-config",
                data_count=2,
                age="14d",
                keys=["application.yml", "logback-spring.xml"],
                data={
                    "application.yml": (
                        f"server:\n  port: 8080\nspring:\n  application:\n    name: directory-api\n"
                        f"  profiles:\n    active: {env_name}\n"
                        f"directory:\n  upstream-url: https://hr-directory.{env_name}.corp.local\n"
                        f"  read-timeout-ms: 2000\n  max-retries: 2\n  batch-size: 1000\n"
                        f"management:\n  endpoints:\n    web:\n      exposure:\n        include: health,info,metrics\n"
                    ),
                    "logback-spring.xml": (
                        "<configuration>\n"
                        "  <appender name=\"STDOUT\" class=\"ch.qos.logback.core.ConsoleAppender\">\n"
                        "    <encoder>\n"
                        "      <pattern>%d{yyyy-MM-dd HH:mm:ss.SSS} - %5p [%X{app},%X{traceId},%X{spanId},%X{authId},%X{bizId}] %pid --- [%t] %logger{36} :%L : %m%n%wEx</pattern>\n"
                        "    </encoder>\n"
                        "  </appender>\n"
                        "  <root level=\"INFO\"><appender-ref ref=\"STDOUT\"/></root>\n"
                        "</configuration>\n"
                    ),
                },
            ),
            ConfigMapInfo(
                name="order-service-config",
                data_count=1,
                age="21d",
                keys=["application.yml"],
                data={
                    "application.yml": (
                        f"server:\n  port: 8080\norder:\n  directory-api-url: http://directory-api:8080\n"
                        f"  circuit-breaker:\n    failure-rate-threshold: 50\n    wait-duration-s: 15\n"
                        f"  env: {env_name}\n"
                    )
                },
            ),
            ConfigMapInfo(
                name="common-jvm-opts",
                data_count=3,
                age="60d",
                keys=["JAVA_GC_OPTS", "LOG_LEVEL_ROOT", "TZ"],
                data={
                    "JAVA_GC_OPTS": "-XX:+UseG1GC -XX:MaxGCPauseMillis=200 -XX:+HeapDumpOnOutOfMemoryError",
                    "LOG_LEVEL_ROOT": "INFO",
                    "TZ": "UTC",
                },
            ),
        ]
        for cm in cms:
            cm.raw = {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": cm.name, "namespace": ns},
                "data": cm.data,
            }
        return cms

    @noted_like_oc
    def list_secrets(self, ctx: str, ns: str) -> list[SecretInfo]:
        def b64(value: str | bytes) -> str:
            return base64.b64encode(value.encode("utf-8") if isinstance(value, str) else value).decode("ascii")

        env_name = ns.split("-")[-1]
        token = "eyJhbGciOiJSUzI1NiJ9.eyJkZW1vIjoidHJ1ZSJ9.bm90LWEtcmVhbC10b2tlbg"
        host = f"history-{ns}.apps.{ctx}.corp.local"
        login = {"registry.corp.local": {"username": "robot-pull", "password": "demo-NotARealSecret"}}
        secrets: list[tuple[str, str, int, dict[str, str | bytes]]] = [
            ("db-credentials", "Opaque", 45, {
                "jdbc-url": f"jdbc:postgresql://pg-{env_name}.corp.local:5432/payments",
                "username": f"payments_{env_name}_svc",
                "password": f"demo-{env_name}-NotARealSecret-9482!",
            }),
            ("oauth-client-secret", "Opaque", 30, {
                "client-id": f"payments-gateway-{env_name}",
                "client-secret": "demo-oauth-secret-value-xyz789\n",  # made with 'echo', a classic mistake
            }),
            ("order-history-tls", "kubernetes.io/tls", 342, {
                "tls.crt": _demo_certificate(host, 23),
                "tls.key": "-----BEGIN PRIVATE KEY-----\nbm90IGEgcmVhbCBrZXk=\n-----END PRIVATE KEY-----\n",
            }),
            ("payment-gateway-keystore", "Opaque", 60, {
                "keystore.jks": b"\xfe\xed\xfe\xed\0\0\0\2" + bytes(range(256)) * 9,
                "keystore-password": "demo-changeit",
                "ssl.properties": "server.ssl.key-store=/etc/keys/keystore.jks\nserver.ssl.key-alias=gateway\n",
            }),
            ("registry-pull", "kubernetes.io/dockerconfigjson", 92, {".dockerconfigjson": json.dumps({"auths": login})}),
            ("default-dockercfg-x7k2m", "kubernetes.io/dockercfg", 92, {".dockercfg": json.dumps(login)}),
            ("default-token-9kq4w", "kubernetes.io/service-account-token", 92, {"namespace": ns, "token": token}),
        ]
        items = [
            {
                "apiVersion": "v1",
                "data": {key: b64(value) for key, value in sorted(data.items())},
                "kind": "Secret",
                "metadata": {"creationTimestamp": _iso_ago(days * 1440), "name": name, "namespace": ns},
                "type": kind,
            }
            for name, kind, days, data in secrets
        ]
        return own_secrets_first([parse_secret_json(item) for item in items])

    @noted_like_oc
    def list_events(self, ctx: str, ns: str, about: str = "") -> list[EventInfo]:
        base = [
            EventInfo(
                last_seen="1m",
                event_type="Warning",
                reason="BackOff",
                obj="Pod/payment-gateway-6b9f5d-q4t2m",
                count=18,
                message="Back-off restarting failed container payment-gateway in pod payment-gateway-6b9f5d-q4t2m",
                timestamp=_iso_ago(1),
            ),
            EventInfo(
                last_seen="4m",
                event_type="Warning",
                reason="Unhealthy",
                obj="Pod/directory-api-7f8b9c-m8p4q",
                count=3,
                message="Readiness probe failed: Get http://10.128.4.48:8080/actuator/health/readiness: context deadline exceeded",
                timestamp=_iso_ago(4),
            ),
            EventInfo(
                last_seen="38m",
                event_type="Warning",
                reason="OOMKilling",
                obj="Pod/directory-api-7f8b9c-m8p4q",
                count=1,
                message="Memory cgroup out of memory: Killed process 1 (java) total-vm:2418024kB",
                timestamp=_iso_ago(38),
            ),
            EventInfo(
                last_seen="182m",
                event_type="Normal",
                reason="Started",
                obj="Pod/directory-api-7f8b9c-x2k9p",
                count=1,
                message="Started container directory-api",
                timestamp=_iso_ago(182),
            ),
            EventInfo(
                last_seen="410m",
                event_type="Normal",
                reason="ScalingReplicaSet",
                obj="Deployment/order-service",
                count=1,
                message="Scaled up replica set order-service-5c8d9b to 2",
                timestamp=_iso_ago(410),
            ),
        ]
        return events_about(self._extra_events.get((ctx, ns), []) + base, about)

    @noted_like_oc
    def list_routes(self, ctx: str, ns: str) -> list[RouteInfo]:
        domain = f"apps.{ctx}.corp.local"
        split = [("order-history-green", 100), ("order-history-blue", 0)]
        return [
            RouteInfo("directory-api", f"directory-api-{ns}.{domain}", "/", "directory-api", "8080", "edge", "92d"),
            RouteInfo("order-service", f"orders-{ns}.{domain}", "/api/v2", "order-service", "8080", "reencrypt", "90d"),
            RouteInfo("payment-gateway", f"pay-{ns}.{domain}", "/", "payment-gateway", "8443", "passthrough", "60d"),
            RouteInfo(
                "order-history", f"history-{ns}.{domain}", "/", backends_text(split), "8080", "edge", "88d", backends=split
            ),
        ]

    @noted_like_oc
    def list_services(self, ctx: str, ns: str) -> list[ServiceInfo]:
        return [
            ServiceInfo("directory-api", "ClusterIP", "172.30.42.18", "8080/TCP", "app=directory-api", "92d", [8080]),
            ServiceInfo("order-service", "ClusterIP", "172.30.42.29", "8080/TCP", "app=order-service", "90d", [8080]),
            ServiceInfo("payment-gateway", "ClusterIP", "172.30.42.44", "8443/TCP", "app=payment-gateway", "60d", [8443]),
            ServiceInfo("batch-worker", "ClusterIP", "172.30.42.51", "8081/TCP", "app=batch-worker", "45d", [8081]),
            ServiceInfo("order-history-blue", "ClusterIP", "172.30.42.60", "8080/TCP", "app=order-history-blue", "88d", [8080]),
            ServiceInfo("order-history-green", "ClusterIP", "172.30.42.61", "8080/TCP", "app=order-history-green", "88d", [8080]),
        ]

    @noted_like_oc
    def list_types(self, ctx: str) -> list[TableRow]:
        kinds = {full: (short, singular_type(full.partition(".")[0])) for full, (short, _) in KNOWN_TYPES.items()}
        kinds["events.events.k8s.io"] = ("ev", "Event")
        kinds["servicemonitors.monitoring.coreos.com"] = ("smon", "ServiceMonitor")
        rows = []
        for full, (short, kind) in kinds.items():
            name, _, group = full.partition(".")
            rows.append(f"{name} | {short} | {group + '/' if group else ''}v1 | {kind}")
        return tidy_types(parse_oc_table(_oc_table("NAME | SHORTNAMES | APIVERSION | KIND", rows)))

    def _type(self, ctx: str, kind: str) -> TableRow:
        for t in self.list_types(ctx):
            if TYPE_WORDS.get(kind, kind) in (t.name, t.cells["SHORTNAMES"], t.cells["KIND"].lower()):
                return t
        raise ValueError(f'error: the server doesn\'t have a resource type "{kind}"')

    @noted_like_oc
    def list_any(self, ctx: str, ns: str, kind: str) -> list[TableRow]:
        table = DEMO_TABLES.get(self._type(ctx, kind).name)
        return parse_oc_table(_oc_table(*table)) if table else []

    @noted_like_oc
    def top_pods(self, ctx: str, ns: str) -> list[TableRow]:
        return parse_oc_table(_oc_table(*DEMO_TABLES["top"]))

    @noted_like_oc
    def explain(self, ctx: str, kind: str) -> str:
        t = self._type(ctx, kind)
        return (
            f"KIND:       {t.cells['KIND']}\nVERSION:    {t.cells['APIVERSION']}\n\n"
            f"DESCRIPTION:\n    (demo) On a real cluster this is the official text from 'oc explain {kind}'."
        )

    def _table_object(self, ctx: str, ns: str, kind: str, name: str) -> dict[str, str] | None:
        try:
            return next((r.cells for r in self.list_any(ctx, ns, kind) if r.name == name), None)
        except ValueError:
            return None

    @noted_like_oc
    def describe(self, ctx: str, ns: str, kind: str, name: str) -> str:
        k = kind.lower()
        cells = self._table_object(ctx, ns, kind, name)
        if cells:
            return "\n".join(f"{title.capitalize() + ':':<18}{value}" for title, value in cells.items())
        if k.startswith("pod"):
            pod = next((p for p in self.list_pods(ctx, ns) if p.name == name), None)
            if not pod:
                raise ValueError(f"Pod {name} not found")
            evs = self.list_events(ctx, ns, name)
            ev_lines = [f"  {e.event_type:<8} {e.reason:<14} {e.last_seen:<6} {e.message}" for e in evs] or ["  <none>"]
            return (
                f"Name:         {pod.name}\n"
                f"Namespace:    {ns}\n"
                f"Node:         {pod.node}\n"
                f"Status:       {pod.status}  (Ready {pod.ready}, Restarts {pod.restarts})\n"
                f"Last Reason:  {pod.last_reason or '-'}\n"
                f"IP:           {pod.ip}\n"
                f"Containers:   {', '.join(pod.containers)}\n\n"
                + format_env_and_spec("Pod", pod.raw)
                + "\nEvents:\n"
                + "\n".join(ev_lines)
            )
        if k.startswith("deploy"):
            dep = next((d for d in self.list_deployments(ctx, ns) if d.name == name), None)
            if not dep:
                raise ValueError(f"Deployment {name} not found")
            return (
                f"Name:         {dep.name}\n"
                f"Namespace:    {ns}\n"
                f"Replicas:     {dep.desired} desired | {dep.up_to_date} updated | {dep.available} available | Ready {dep.ready}\n"
                f"Selector:     {dep.selector_expr}\n\n"
                + format_env_and_spec("Deployment", dep.raw)
            )
        return self.get_yaml(ctx, ns, kind, name)

    @noted_like_oc
    def get_yaml(self, ctx: str, ns: str, kind: str, name: str) -> str:
        k = kind.lower()
        cells = self._table_object(ctx, ns, kind, name)
        if cells:
            return simple_yaml_dump(cells)
        if k.startswith("pod"):
            pod = next((p for p in self.list_pods(ctx, ns) if p.name == name), None)
            if pod:
                return simple_yaml_dump(pod.raw)
        elif k.startswith("deploy"):
            dep = next((d for d in self.list_deployments(ctx, ns) if d.name == name), None)
            if dep:
                return simple_yaml_dump(dep.raw)
        elif k.startswith("configmap") or k == "cm":
            cm = next((c for c in self.list_configmaps(ctx, ns) if c.name == name), None)
            if cm:
                return simple_yaml_dump(cm.raw)
        elif k.startswith("secret"):
            sec = next((s for s in self.list_secrets(ctx, ns) if s.name == name), None)
            if sec:
                return simple_yaml_dump(sec.raw)
        elif k.startswith("route"):
            rt = next((r for r in self.list_routes(ctx, ns) if r.name == name), None)
            if rt:
                return simple_yaml_dump(dataclasses.asdict(rt))
        elif k.startswith("service") or k == "svc":
            svc = next((s for s in self.list_services(ctx, ns) if s.name == name), None)
            if svc:
                return simple_yaml_dump(dataclasses.asdict(svc))
        raise ValueError(f"{kind}/{name} not found in {ns}")

    @noted_like_oc
    def get_env_spec(self, ctx: str, ns: str, kind: str, name: str) -> str:
        k = kind.lower()
        if k.startswith("pod"):
            pod = next((p for p in self.list_pods(ctx, ns) if p.name == name), None)
            if pod:
                return format_env_and_spec("Pod", pod.raw)
        elif k.startswith("deploy"):
            dep = next((d for d in self.list_deployments(ctx, ns) if d.name == name), None)
            if dep:
                return format_env_and_spec("Deployment", dep.raw)
        raise ValueError(f"Env/Spec view is supported for Pods and Deployments (got {kind}).")

    def _replace_pod(self, ctx: str, ns: str, old: DemoPod, version: str, born: float) -> None:
        name = f"{old.app}-{version}-" + "".join(random.choices("bcdfghjklmnpqrstvwxz2456789", k=5))
        self._pods[ctx, ns].append(DemoPod(name, old.app, old.node, born=born))

    @noted_like_oc
    def rollout_restart(self, ctx: str, ns: str, deployment_name: str) -> str:
        """Pods are replaced one after the other: the next one has to wait until the last one is ready."""
        now, version = time.monotonic(), "".join(random.choices("456789bcdf", k=10))
        running = [p for p in self._demo_pods(ctx, ns) if p.app == deployment_name and p.dies > now]
        stuck = deployment_name == "payment-gateway" and "prod" not in ns
        for i, old in enumerate(running[:1] if stuck else running):
            self._replace_pod(ctx, ns, old, version, born=now + i * self.restart_seconds)
            old.dies = old.dies if stuck else now + (i + 1) * self.restart_seconds
        self._extra_events[(ctx, ns)].append(
            EventInfo(
                last_seen="0s",
                event_type="Normal",
                reason="ScalingReplicaSet",
                obj=f"Deployment/{deployment_name}",
                count=1,
                message=f"Scaled up replica set {deployment_name}-{version} to 1",
                timestamp=_iso_ago(0),
            )
        )
        return f"deployment.apps/{deployment_name} restarted (demo)"

    @noted_like_oc
    def delete_pod(self, ctx: str, ns: str, pod_name: str) -> str:
        now = time.monotonic()
        for pod in [p for p in self._demo_pods(ctx, ns) if p.name == pod_name and p.dies > now]:
            pod.dies = now
            self._replace_pod(ctx, ns, pod, pod_name.split("-")[-2], born=now)
        return f'pod "{pod_name}" deleted (demo)'

    @noted_like_oc
    def read_logs(
        self,
        feed: Feed,
        ctx: str,
        ns: str,
        targets: list[tuple[str, str]],
        *,
        tail: int,
        since: str = "",
        previous: bool = False,
        snapshot: bool = False,
        after: str = "",
    ) -> None:
        for pod, container in targets:
            lines, live = self._demo_log(ctx, ns, pod, container)
            src = f"{pod}/{container}" if container else pod
            follow = not snapshot and not previous
            crashes = pod.startswith("payment-gateway") and "prod" not in ns
            part = lines[-tail:] if tail > 0 else lines
            feed.start_synthetic(src, part, live if follow else [], 2.8, stay=follow and not crashes)

    @noted_like_oc
    def save_log(self, ctx: str, ns: str, pod: str, container: str, path: str, previous: bool = False) -> LogDownload:
        download = LogDownload(path)
        with download.file as out:
            out.write("".join(line + "\n" for line in self._demo_log(ctx, ns, pod, container)[0]).encode())
        download.finish()
        return download

    def _demo_log(self, ctx: str, ns: str, pod: str, container: str) -> tuple[list[str], list[str]]:
        """The lines a container has written up to now, and those it is going to write."""
        started = {p.name: p.app for p in self._demo_pods(ctx, ns) if p.born}

        def line(seconds: float, level: str, app: str, ids: str, thread: str, logger: str, message: str) -> str:
            when = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds)
            stamp = when.isoformat(sep=" ", timespec="milliseconds")[:23]
            return f"{stamp.replace(' ', 'T')}Z {stamp} - {level:>5} [{app},{ids}] 1 --- [{thread}] {logger} : {message}"

        app = started.get(pod, "")
        if container == "istio-proxy":
            return [f'{_iso_ago(m)} [{_iso_ago(m)}] "GET /actuator/health HTTP/1.1" 200 - via_upstream' for m in (3, 2, 1)], []
        if app and app != "payment-gateway":
            boot, web = "com.example.Application", "nio-8080-exec-2"
            ids = "007b4d8dbdf02a280c760f854c7fa991,ee119044aa2109bb,user-7,ord-9988"
            return [
                line(-2.9, "INFO", app, ",,,", "main", f"{boot} :28", f"Starting {app} on {pod} with Java 21.0.5"),
                line(-1.6, "INFO", app, ",,,", "main", "o.s.b.w.e.tomcat.TomcatWebServer :108", "Tomcat initialized with port 8080 (http)"),
                line(-0.8, "INFO", app, ",,,", "main", "com.zaxxer.hikari.HikariDataSource :110", "HikariPool-1 - Start completed"),
                line(0, "INFO", app, ",,,", "main", f"{boot} :61", f"Started {app} in 2.91 seconds (process running for 3.34)"),
            ], [
                line(2.8, "INFO", app, ",,,", "nio-8080-exec-1", "com.example.HealthCheck :19", "GET /actuator/health -> Readiness UP"),
                line(5.6, "INFO", app, ids, web, "com.example.Controller :45", "First live request served on new pod in 18 ms"),
                line(8.4, "WARN", app, ids, web, "com.example.CacheClient :91", "Cold cache miss for key staff:42, warming cache"),
            ]
        older = older_demo_lines(12000) if pod.startswith("batch-worker") else []
        app = pod.split("-")[0]
        return [*older, *demo_log_lines(pod, include_oc_stamp=True)], [
            f"2026-12-26T03:10:42.104Z 2026-12-26 03:10:42.104 -  INFO [{app},,,,] 1 --- [nio-8080-exec-4] com.example.HealthCheck :22 : GET /actuator/health -> Readiness UP",
            f"2026-12-26T03:10:45.612Z 2026-12-26 03:10:45.612 -  INFO [{app},abf09088a155810b99c4e120f84310aa,de441098bc1100fa,user-2,batch-14] 1 --- [nio-8080-exec-6] com.example.SyncWorker :73 : Heartbeat sync completed ok=120 latencyMs=42",
        ]

    @noted_like_oc
    def run_exec_shell(self, ctx: str, ns: str, pod: str, container: str = "") -> int:
        print(f"\n[DEMO MODE] Simulated 'oc rsh -n {ns} {pod}' (no real cluster connected).")
        print("Press Enter to return to Logscope...")
        try:
            input()
        except EOFError:
            pass
        return 0

    @noted_like_oc
    def start_port_forward_proc(
        self, ctx: str, ns: str, target: str, local_port: int, remote_port: int
    ) -> None:
        return None


# ==========================================================================
# Module: ui_widgets.py
# ==========================================================================

COMMAND_ALIASES: dict[str, str] = {
    **TYPE_WORDS,
    "po": "pods",
    "pod": "pods",
    "pods": "pods",
    "dp": "deployments",
    "dep": "deployments",
    "deploy": "deployments",
    "deployment": "deployments",
    "deployments": "deployments",
    "cm": "configmaps",
    "configmap": "configmaps",
    "configmaps": "configmaps",
    "sec": "secrets",
    "secret": "secrets",
    "secrets": "secrets",
    "ev": "events",
    "event": "events",
    "events": "events",
    "rt": "routes",
    "route": "routes",
    "routes": "routes",
    "svc": "services",
    "service": "services",
    "services": "services",
    "ns": "projects",
    "namespace": "projects",
    "namespaces": "projects",
    "proj": "projects",
    "project": "projects",
    "projects": "projects",
    "ctx": "contexts",
    "context": "contexts",
    "contexts": "contexts",
    "pf": "portforwards",
    "portforward": "portforwards",
    "portforwards": "portforwards",
    "type": "types",
    "types": "types",
    "commands": "commands",
    "command": "commands",
    "cmd": "commands",
    "oc": "commands",
    "top": "top",
    "cpu": "top",
    "mem": "top",
    "log": "logs",
    "logs": "logs",
    "ro": "readonly",
    "readonly": "readonly",
    "since": "since",
    "help": "help",
    "?": "help",
    "q": "quit",
    "quit": "quit",
    "exit": "quit",
}

# One line about each view that is not a resource type of the cluster.
VIEW_NOTES: dict[str, str] = {
    "contexts": "The clusters this PC can talk to",
    "portforwards": "Tunnels from this PC into the cluster",
    "types": "Everything this cluster can list",
    "commands": "What Logscope has run; /you hides its own lookups",
    "top": "In use right now; 1000m is one CPU core",
    "secret values": "Hidden. x shows one, y copies it unseen",
}

# What the ':' menu offers first: (name, short form, what it is).
CANONICAL_COMMANDS: list[tuple[str, str, str]] = [
    (name, short, note or VIEW_NOTES.get(name) or type_note(name))
    for name, short, note in (
        ("deployments", "dp", ""),
        ("pods", "po", ""),
        ("logs", "log", "Back to the log you opened last"),
        ("configmaps", "cm", ""),
        ("secrets", "sec", ""),
        ("events", "ev", ""),
        ("routes", "rt", ""),
        ("services", "svc", ""),
        ("top", "cpu", "CPU and memory each pod uses now"),
        ("types", "", "Everything else this cluster has"),
        ("projects", "ns", "Switch to another project"),
        ("contexts", "ctx", "Switch to another cluster"),
        ("portforwards", "pf", ""),
        ("commands", "oc", "The oc commands behind your keys"),
        ("since", "", "How far back logs go, e.g. since 30m"),
        ("readonly", "ro", "Block restart, delete and shell on/off"),
        ("help", "?", "All keys and what they do"),
        ("quit", "q", "Leave Logscope"),
    )
]


def complete_command(raw: str) -> tuple[str, list[str]]:
    """Return best completion and candidate command names for ':...' input."""
    token = raw.strip().lower()
    names = [name for name, _, _ in CANONICAL_COMMANDS]
    if not token:
        return "", names
    if " " in token:
        return "", []
    found = {name for name in names if name.startswith(token)}
    found |= {target for alias, target in COMMAND_ALIASES.items() if alias.startswith(token)}

    def rank(name: str) -> tuple[bool, bool, bool, int, str]:
        own = name in names  # our own views before the many other types oc knows
        place = names.index(name) if own else 0
        return name != COMMAND_ALIASES.get(token), not own, not name.startswith(token), place, name

    matches = sorted(found, key=rank)
    best = matches[0] if matches else ""
    return best, matches


def command_words(name: str) -> tuple[str, str]:
    """(short form, what it is) of a command or resource type."""
    known = {full.partition(".")[0]: words for full, words in reversed(KNOWN_TYPES.items())}
    return next(((short, note) for own, short, note in CANONICAL_COMMANDS if own == name), known.get(name, ("", "")))


def resolve_command(raw: str) -> tuple[str, str]:
    """Parse ':cmd arg' into (canonical_cmd, arg_str)."""
    text = raw.strip()
    if not text:
        return "", ""
    parts = text.split(None, 1)
    cmd_key = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    return COMMAND_ALIASES.get(cmd_key, cmd_key), arg


def status_style(text: str) -> str:
    s = str(text)
    sl = s.lower()
    bad = ("crash", "error", "oom", "fail", "backoff", "errimage", "invalid", "evicted", "notready", "unknown", "lost")
    if any(k in sl for k in bad):
        return "ERROR"
    if any(k in sl for k in ("pending", "creating", "terminat", "init:", "warn", "starting", "wait", "disabled")):
        return "WARN"
    if any(k in sl for k in ("running", "active", "normal", "complete", "succeeded", "ready", "bound")):
        return "ok"
    return "text"


class InlineInput:
    """Non-blocking inline input editor for '/' filter and ':' command bars."""

    def __init__(self, kind: str, initial: str = "", hint: str = "") -> None:
        self.kind = kind  # "/" or ":"
        self.value = initial
        self.pos = len(initial)
        self.hint = hint
        self.choice = -1  # line of the menu picked with the arrow keys
        self.badge = (" : ", "pill") if kind == ":" else (" / ", "tag")

    def handle_key(self, k: str) -> str:
        """Process a key. Returns 'submit', 'cancel', 'changed', or 'noop'."""
        choice, self.choice = self.choice, -1
        if self.kind == ":" and k in ("up", "down"):
            count = len(complete_command(self.value)[1])
            self.choice = max(-1, min(count - 1, choice + (1 if k == "down" else -1)))
            return "noop"
        if k == "enter" and choice >= 0:
            self.value = complete_command(self.value)[1][choice]
            if self.value == "since":  # needs to know how long
                self.value, self.pos = "since ", 6
                return "changed"
        if k == "enter":
            typed = self.value.strip().lower()
            best = complete_command(typed)[0] if self.kind == ":" else ""
            if typed and best.startswith(typed):
                self.value = best  # as the rest of the word after the cursor promises
            return "submit"
        if k == "esc":
            return "cancel"
        if k == "ctrl+u":
            self.value = ""
            self.pos = 0
            return "changed"
        if k == "back":
            if self.pos > 0:
                self.value = self.value[: self.pos - 1] + self.value[self.pos :]
                self.pos -= 1
                return "changed"
            return "noop"
        if k == "del":
            if self.pos < len(self.value):
                self.value = self.value[: self.pos] + self.value[self.pos + 1 :]
                return "changed"
            return "noop"
        if k == "left":
            self.pos = max(0, self.pos - 1)
            return "noop"
        if k == "right":
            self.pos = min(len(self.value), self.pos + 1)
            return "noop"
        if k == "home":
            self.pos = 0
            return "noop"
        if k == "end":
            self.pos = len(self.value)
            return "noop"
        if k == "tab" and self.kind == ":":
            best, _ = complete_command(self.value)
            if best:
                self.value = best
                self.pos = len(self.value)
                return "changed"
            return "noop"
        text = clipboard_line() if k == "paste" else k if len(k) == 1 and k.isprintable() else ""
        if text and len(self.value) + len(text) <= 512:
            self.value = self.value[: self.pos] + text + self.value[self.pos :]
            self.pos += len(text)
            return "changed"
        return "noop"

    def render(self, w: int) -> list[tuple[str, str]]:
        max_vis = max(12, w - 34)
        start = max(0, self.pos - max_vis // 2)
        visible_left = self.value[start : self.pos]
        best = complete_command(self.value)[0] if self.kind == ":" else ""
        typed = self.value.strip().lower()
        # The completion starts under the cursor, so ":dep" previews as one word.
        ghost = best[len(typed) :] if best.startswith(typed) and self.pos == len(self.value) else ""
        cursor_ch = self.value[self.pos : self.pos + 1] or ghost[:1] or " "
        visible_right = self.value[self.pos + 1 :]

        row: list[tuple[str, str]] = [
            self.badge,
            (" ", "cmd"),
            (visible_left, "cmd"),
            (cursor_ch, "tag" if self.kind == ":" else "pill"),
            (visible_right, "cmd"),
        ]
        if self.kind == ":":
            row.append((ghost[1:], "dimbar"))
            row.append(("   Type a name or pick with Up/Down   Enter open   Esc cancel", "dimbar"))
        else:
            row.append(("   " + (self.hint or "Enter lock   Esc cancel   Ctrl+U clear"), "dimbar"))
        row.append(("", "cmd"))
        return row

    def menu_rows(self, w: int, limit: int) -> list[list[tuple[str, str]]]:
        """What fits the typed text so far, in plain words, one line each."""
        names = complete_command(self.value)[1]
        if not names:
            typed = self.value.strip()
            hint = "" if " " in typed else f"   Enter looks for '{typed}' among all types of this cluster."
            return [[(hint, "bar_muted"), ("", "cmd")]] if hint and limit > 0 else []
        first = max(0, min(self.choice - limit + 1, len(names) - limit))
        rows = []
        for i, name in enumerate(names[first : first + limit], first):
            short, note = command_words(name)
            line = [(f"   {name + ' ':<25}", "cmd"), (f"{short:<7}", "dimbar"), (note, "bar_muted"), ("", "cmd")]
            rows.append([(text, "tag") for text, _ in line[:3]] + [(" " * w, "tag")] if i == self.choice else line)
        return rows


def compose_bar(
    left: list[tuple[str, str]], right: list[tuple[str, str]], w: int
) -> list[tuple[str, str]]:
    """One-line bar: `right` always stays visible, `left` is shortened to make room for it."""
    room = max(0, w - sum(text_width(t) for t, _ in right))
    row: list[tuple[str, str]] = []
    for text, style in left:
        if text_width(text) > room < 12:
            break  # a stub this short says nothing
        row.append((elide_text(text, room), style))
        room -= min(room, text_width(text))
    return row + [(" " * room, "bar")] + right


def fit_place(cluster: str, project: str, breadcrumb: str, room: int) -> tuple[str, str]:
    """Where you are, in at most `room` cells: ("  cluster / project", "   [way > view(object)] ").

    What matters least gives way first: how you got here, then the cluster, then the middle of the
    object's name. Its end stays, because that is where blue or green is.
    """
    room -= text_width(project) + 8  # what is left for the cluster and the brackets
    if room < 12:  # the least that still shows "-green"
        less = text_width(project) + room - 12
        if less >= 8:
            project, room = elide_text(project, less, 6), 12
        else:  # dialogs still name them
            cluster, project, room = "", "", less + 12
    steps = breadcrumb.split(" > ")
    while len(steps) > 1 and text_width(f"{cluster} / {' > '.join(steps)}") > room:
        steps.pop(0)
    place = " > ".join(steps)
    spare = room - text_width(place) - 3
    if project and text_width(cluster) > spare:
        cluster = elide_text(cluster, spare) if spare >= 8 else ""
    place = elide_text(place, max(12, spare + text_width(place) - text_width(cluster) + 3 * (not cluster)), 12)
    return "  " + " / ".join(filter(None, (cluster, project))), f"   [{place}] "


def pack_hints(hints: list[tuple[str, str]], w: int, max_rows: int) -> list[list[tuple[str, str]]]:
    """Lay out '<key> label' hints without cutting one in half. The last hint always gets a place."""
    rows: list[list[tuple[str, str]]] = [[(" ", "text")]]
    used = 1
    for i, (key, label) in enumerate(hints):
        size = len(key) + len(label) + 5
        last_row = len(rows) == max_rows
        reserve = sum(len(part) for part in hints[-1]) + 5 if last_row and i < len(hints) - 1 else 0
        if used + size + reserve > w + 2:
            if last_row:
                continue
            rows.append([(" ", "text")])
            used = 1
        rows[-1] += [(f"<{key}>", "header_key"), (f" {label}  ", "muted")]
        used += size
    return rows + [[] for _ in range(max_rows - len(rows))]


def fit_words(parts: list[str], w: int, sep: str = "   ") -> str:
    """Join as many whole parts as fit in w cells."""
    line = ""
    for part in parts:
        joined = line + sep + part if line else part
        if text_width(joined) <= w:
            line = joined
    return line


def message_rows(text: str, style: str, w: int, limit: int = 2) -> list[list[tuple[str, str]]]:
    """A message on up to `limit` lines, so a narrow console does not hide the end of it."""
    return [one("  " + line, style) for line in textwrap.wrap(text, w - 3, break_on_hyphens=False)[:limit]]


def result_style(result: str) -> str:
    return {WORKED: "ok", FAILED: "ERROR", RUNNING: "accent"}.get(result, "muted")


def fit_command(text: str, room: int) -> str:
    """The options give way first, then the middle of the object's name: its end tells which pod it is."""
    if text_width(text) <= room:
        return text
    what = text.partition(" -")[0]
    if what == "oc rsh":  # needs its options before the pod
        return elide_text(text, room, 23)
    return elide_text(text, room) if text_width(what) < room else elide_text(what, room, 23)


def command_lines(record: CommandRecord, room: int) -> list[tuple[str, str]]:
    """(line, joint) of a command that breaks only between arguments, and never between -c and its value."""
    parts: list[str] = []
    for word in record.words():
        if parts and re.fullmatch(r"-[a-z]", parts[-1]) and not word.startswith("-"):
            parts[-1] += " " + word
        else:
            parts.append(word)
    lines = [(parts[0], "")]
    for part in parts[1:]:
        line, joint = lines[-1]
        if text_width(line) + 1 + text_width(part) <= room:
            lines[-1] = f"{line} {part}", joint
        else:
            lines += flow_text(part, room)  # cuts it only if it is longer than a whole line
    return lines


def command_rows(records: list[CommandRecord], w: int) -> list[list[tuple[str, str]]]:
    """The last of the oc commands a key press has started, never shortened, and how it ended."""
    last = records[-1]
    more = f"+{len(records) - 1} more  " if len(records) > 1 else ""
    end = f"  {more}{last.took + '  ' if last.took else ''}{last.result} "
    lines = command_lines(last, max(20, w - 4))
    if 3 + text_width(lines[-1][0]) + len(end) > w:
        lines.append(("", ""))
    rows = [[("", joint), (" $ " if i == 0 else "   ", "accent"), (line, "text")] for i, (line, joint) in enumerate(lines)]
    rows[-1] += [(" " * (w - 3 - text_width(lines[-1][0]) - len(end)), "text"), (end, result_style(last.result))]
    return rows


def command_details(record: CommandRecord) -> str:
    return "\n".join(
        [
            "=== THE COMMAND (y copies it) ===",
            record.text(),
            *(["", f"WARNING: {record.warning}"] if record.warning else []),
            "",
            "=== HOW IT WENT ===",
            f"Started: {record.clock}, by " + ("one of your keys" if record.by_user else "Logscope itself, in the background"),
            f"Result:  {record.result}" + (f" after {record.took}" if record.took else ""),
            *(["", "=== WHAT OC SAID ===", record.error] if record.error else []),
        ]
    )


def render_k9s_header(
    w: int,
    h: int,
    ctx: str,
    ns: str,
    breadcrumb: str,
    shortcuts: list[tuple[str, str]],
    *,
    is_demo: bool = False,
    is_prod: bool = False,
    readonly: bool = False,
    pf_count: int = 0,
    favorites: list[str] | None = None,
    right_extra: list[tuple[str, str]] | None = None,
) -> list[list[tuple[str, str]]]:
    """Build k9s-inspired top status + shortcut bar (2 or 3 rows based on height)."""
    top: list[tuple[str, str]] = []
    if is_demo:
        top.append((" DEMO ", "demo_tag"))
    if is_prod:
        top.append((" PROD ", "prod_badge"))
    if readonly:
        top.append((" RO ", "ro_tag"))
    if pf_count > 0:
        top.append((f" PF:{pf_count} ", "pill"))

    used = sum(text_width(t) for t, _ in top + (right_extra or []))
    where, place = fit_place(split_context(ctx)[1], ns, breadcrumb, w - used)
    top += [(where, "bar"), (place, "dimbar")]
    used += text_width(where + place)
    logo = f" LOGSCOPE {VERSION} " if w >= 120 else " LOGSCOPE "
    if w >= 90 and used + len(logo) <= w:
        top.insert(0, (logo, "tag"))
    top = compose_bar(top, right_extra or [], w)
    if is_prod:
        # The whole bar turns red: one small badge is too easy to miss before a write.
        navy = INK["bar"][1]
        top = [(text, "prod_tag" if INK[style][1] == navy else style) for text, style in top]

    # Compact shortcut rows (2 rows when tall, 1 row when compact)
    hint_rows = pack_hints(shortcuts, w, 1 if h < 22 else 2)
    if favorites:
        fav_txt = "NS: " + " ".join(f"{i + 1}:{name}" for i, name in enumerate(favorites[:4])) + " "
        for line in reversed(hint_rows):
            gap = w - sum(text_width(t) for t, _ in line) - len(fav_txt)
            if gap >= 2:
                line += [(" " * gap, "text"), (fav_txt, "accent")]
                break
    return [top] + hint_rows


def pick_list(
    term: Terminal,
    title: str,
    rows: list[tuple[str, Any]],
    *,
    multi: bool = False,
    max_marks: int = 8,
    hint: str = "",
) -> Any:
    """Interactive fuzzy picker modal (single or multi-select)."""
    if not rows:
        return None
    query = ""
    cursor = 0
    marked: list[int] = []
    while True:
        w, h = term.size()
        q_cf = query.casefold()
        filtered = [i for i, (label, _) in enumerate(rows) if q_cf in label.casefold()]
        cursor = max(0, min(cursor, len(filtered) - 1)) if filtered else 0
        count = max(1, h - 5)
        top = max(0, min(cursor - count // 2, max(0, len(filtered) - count)))
        status = f"   Tab mark {len(marked)}/{max_marks}" if multi else ""
        frame: list[list[tuple[str, str]]] = [
            [(" LOGSCOPE ", "tag"), (f"  {title}  ", "bar"), ("", "bar")],
            one("  " + hint, "muted"),
            [(" / ", "accent"), (query + "_  ", "white"), (f"{len(filtered)} matches", "muted")],
            [],
        ]
        for j in range(top, min(top + count, len(filtered))):
            i = filtered[j]
            ptr = f" {term.pointer} " if j == cursor else "   "
            box = ("[x] " if i in marked else "[ ] ") if multi else ""
            style = "focus" if j == cursor else ("ok" if i in marked else "text")
            frame.append(one(elide_text(ptr + box + rows[i][0], w), style))
        frame += [[]] * max(0, h - len(frame) - 1)
        frame.append(one(" Type to filter   Arrows move" + status + "   Enter select   Esc cancel", "bar"))
        term.draw(frame)

        k = term.key(0.2)
        if k == "esc":
            return None
        if k in ("up", "down", "pgup", "pgdn", "home", "end") and filtered:
            delta = {
                "up": -1,
                "down": 1,
                "pgup": -count,
                "pgdn": count,
                "home": -len(filtered),
                "end": len(filtered),
            }[k]
            cursor = max(0, min(len(filtered) - 1, cursor + delta))
        elif k == "tab" and multi and filtered:
            i = filtered[cursor]
            if i in marked:
                marked.remove(i)
            elif len(marked) < max_marks:
                marked.append(i)
            cursor = min(len(filtered) - 1, cursor + 1)
        elif k == "enter" and (filtered or marked):
            if multi:
                return [rows[i][1] for i in (marked or [filtered[cursor]])]
            return rows[filtered[cursor]][1]
        elif k == "back":
            query = query[:-1]
            cursor = 0
        elif k == "ctrl+u":
            query = ""
            cursor = 0
        elif len(k) == 1 and k.isprintable():
            query += k
            cursor = 0


def prompt_input(term: Terminal, title: str, initial: str = "", hint: str = "", hint_style: str = "muted") -> str | None:
    """Single-line modal text input."""
    value = initial
    pos = len(value)
    while True:
        w, h = term.size()
        # Around the cursor, but no further than to the end: of a long file name one wants to see all that fits.
        start = max(0, min(pos - max(8, w // 2 - 6), len(value) + 5 - w))
        row: list[tuple[str, str]] = [
            (" > ", "accent"),
            (value[start:pos], "white"),
            (value[pos : pos + 1] or " ", "tag"),
            (value[pos + 1 :], "white"),
        ]
        frame: list[list[tuple[str, str]]] = [
            [(" LOGSCOPE ", "tag"), (f"  {title}  ", "bar"), ("", "bar")],
            [],
            row,
            [],
            one("  " + hint, hint_style),
            one("  Enter confirm    Ctrl+U clear    Esc cancel", "accent"),
        ]
        frame += [[]] * max(0, h - len(frame))
        term.draw(frame)
        k = term.key(0.25)
        if k == "enter":
            return value.strip()
        if k == "esc":
            return None
        if k == "ctrl+u":
            value, pos = "", 0
        elif k == "back" and pos > 0:
            value, pos = value[: pos - 1] + value[pos:], pos - 1
        elif k == "del":
            value = value[:pos] + value[pos + 1 :]
        elif k in ("left", "right", "home", "end"):
            pos = min(
                len(value),
                max(0, {"left": pos - 1, "right": pos + 1, "home": 0, "end": len(value)}[k]),
            )
        else:
            typed = clipboard_line() if k == "paste" else k if len(k) == 1 and k.isprintable() else ""
            if len(value) + len(typed) <= 512:
                value, pos = value[:pos] + typed + value[pos:], pos + len(typed)


def confirm_action(
    term: Terminal,
    title: str,
    warning_lines: list[str],
    confirm_word: str = "yes",
    danger: str = "",
) -> bool:
    """Explicit confirmation dialog for write actions; `danger` is what must not be overlooked."""
    value = ""
    while True:
        w, h = term.size()
        frame: list[list[tuple[str, str]]] = [
            [(" CONFIRM ", "prod_tag"), (f"  {title}  ", "bar"), ("", "bar")],
            [],
        ]
        if danger:
            frame += message_rows(danger, "prod_tag", w, limit=4) + [[]]
        for ln in warning_lines:
            frame += message_rows(ln, "WARN", w)
        question = message_rows(f"Type '{confirm_word}' and press Enter to proceed, or Esc to cancel:", "white", w)
        question = [[], *question, [("  > ", "accent"), (value, "white"), (" ", "tag")]]
        if len(frame) + len(question) > h:  # the question must be on screen even if a detail is not
            frame, question = [row for row in frame if row], question[1:]
        frame = frame[: h - len(question)] + question
        frame += [[]] * max(0, h - len(frame))
        term.draw(frame)
        k = term.key(0.25)
        if k == "esc":
            return False
        if k == "enter":
            return value.strip().lower() == confirm_word.lower()
        if k == "ctrl+u":
            value = ""
        elif k == "back":
            value = value[:-1]
        elif len(k) == 1 and k.isprintable() and len(value) < 40:
            value += k


def show_text_viewer(
    term: Terminal,
    title: str,
    text: str,
    *,
    syntax: str = "plain",
    default_filename: str = "logscope-export.txt",
    toggle_label: str = "",
    on_toggle: Callable[[], str] | None = None,
    on_copy: Callable[[], str] | None = None,
    on_save: Callable[[], str] | None = None,
) -> None:
    """Scrollable, searchable text viewer for Describe / YAML / ConfigMap / Secret / Env / Help.

    `on_copy` and `on_save` replace copying and saving the visible text. They return what to tell the user.
    """
    offset = 0
    query = ""
    search_bar: InlineInput | None = None
    notice = ""
    notice_expiry = 0.0
    cur_text = text

    built_for: tuple[int, str, str] | None = None

    yaml_kv_re = re.compile(r"^(\s*-?\s*[A-Za-z0-9_./-]+:)(\s.*)?$")

    def build_lines(w: int) -> tuple[list[list[tuple[str, str]]], list[int]]:
        terms = [query] if query else []
        out: list[list[tuple[str, str]]] = []
        hits: list[int] = []
        max_w = max(20, w - 4)
        for raw_line in cur_text.splitlines():
            for chunk in wrap_text(raw_line, max_w, hang=True):
                idx = len(out)
                if query and query.casefold() in chunk.casefold():
                    hits.append(idx)
                if chunk.startswith("=== ") and chunk.endswith(" ==="):
                    out.append(one("  ") + highlight_text(chunk, terms, "accent"))
                elif chunk.startswith("WARNING:"):
                    out.append(one("  ") + highlight_text(chunk, terms, "ERROR"))
                elif syntax == "yaml":
                    m = yaml_kv_re.match(chunk)
                    if m:
                        k_part = m.group(1)
                        v_part = m.group(2) or ""
                        out.append(
                            one("  ")
                            + highlight_text(k_part, terms, "yaml_key")
                            + highlight_text(v_part, terms, "yaml_val")
                        )
                    else:
                        out.append(one("  ") + highlight_text(chunk, terms, "text"))
                elif syntax == "help":
                    st = "text" if chunk.startswith(" ") else "accent"
                    out.append(one("  ") + highlight_text(chunk, terms, st))
                else:
                    out.append(one("  ") + highlight_text(chunk, terms, "text"))
        if not out:
            out.append(one("  (empty)", "muted"))
        return out, hits

    while True:
        w, h = term.size()
        body_h = max(1, h - (3 if search_bar else 2))
        if built_for != (w, query, cur_text):  # wrapping a long YAML on every key made scrolling lag
            built_for = (w, query, cur_text)
            rows, hits = build_lines(w)
        offset = max(0, min(offset, max(0, len(rows) - body_h)))

        hit_info = f"   /{query} ({len(hits)} hits)" if query else ""
        header: list[tuple[str, str]] = [
            (" VIEW ", "tag"),
            (f"  {title}  ", "bar"),
            (f"  {offset + 1}-{min(offset + body_h, len(rows))}/{len(rows)}{hit_info}", "dimbar"),
            ("", "bar"),
        ]
        frame: list[list[tuple[str, str]]] = [header]
        if search_bar is not None:
            frame.append(search_bar.render(w))
        frame.extend(rows[offset : offset + body_h])
        frame += [[]] * max(0, h - len(frame) - 1)

        if notice and time.monotonic() < notice_expiry:
            foot = " " + notice
            foot_style = "pill"
        else:
            extra = [f"x {toggle_label}"] if toggle_label and on_toggle else []
            foot = " " + fit_words(["Esc back", *extra, "/ search", "n/N hit", "y copy", "Ctrl+S save", "PgUp/PgDn scroll"], w - 2)
            foot_style = "bar"
        frame.append(one(foot, foot_style))
        term.draw(frame)

        k = term.key(0.25)
        if not k:
            continue

        if search_bar is not None:
            res = search_bar.handle_key(k)
            if res == "changed":
                query = search_bar.value
            elif res == "submit":
                query = search_bar.value
                search_bar = None
                _, hits = build_lines(w)
                if hits:
                    offset = hits[0]
            elif res == "cancel":
                search_bar = None
            continue

        if k in ("esc", "q"):
            return
        if k in ("/", "ctrl+f"):
            search_bar = InlineInput("/", query, "Enter lock   Esc cancel")
        elif k == "x" and on_toggle is not None:
            cur_text = on_toggle()
            offset = 0
        elif k in ("y", "ctrl+s", "W"):
            missing = " without the hidden values" if on_toggle and HIDDEN in cur_text else ""
            try:
                if k == "y" and on_copy:
                    notice = on_copy()
                elif k == "y":
                    copy_to_clipboard(cur_text)
                    notice = f"Copied {len(cur_text)} chars to clipboard{missing}"
                elif on_save:
                    notice = on_save()
                else:
                    fname = prompt_input(term, "Save to file", default_filename, "Path to save UTF-8 text")
                    saved_path, nbytes = export_to_file(fname, cur_text) if fname else ("", 0)
                    notice = f"Saved {nbytes} bytes{missing} -> {saved_path}" if fname else ""
            except (OSError, ValueError) as err:
                notice = f"Not done: {err}"
            notice_expiry = time.monotonic() + 5
        elif k in ("n", "N"):
            if not hits:
                notice, notice_expiry = "No search hits (press / to search)", time.monotonic() + 2.5
            elif k == "n":
                offset = next((i for i in hits if i > offset), hits[0])
            else:
                offset = next((i for i in reversed(hits) if i < offset), hits[-1])
        else:
            delta = {
                "up": -1,
                "down": 1,
                "k": -1,
                "j": 1,
                "pgup": -body_h,
                "pgdn": body_h,
                "g": -len(rows),
                "G": len(rows),
                "home": -len(rows),
                "end": len(rows),
            }.get(k, 0)
            offset += delta


GLOBAL_HELP = f"""LOGSCOPE v{VERSION}  |  k9s-style OpenShift TUI + Java/Spring Boot Log Viewer

Global Navigation & Command Palette
  :               Menu of all views and commands, in plain words.
                  Pick with Up/Down or type the first letters, or short:
                  :pod (:po)  :deploy (:dp)  :cm  :sec  :ev  :rt  :svc
                  :ns (:proj) :ctx  :pf  :log  :since 30m  :ro  :q
  :types          Everything this cluster can list, in plain words
  :hpa :jobs ...  Any other type oc knows, by its short or long name
  :top            CPU and memory each pod uses right now
  /  or Ctrl+F    Inline live filter (never jumps screen or pauses logs)
  1..9            Quick-switch favorite projects from ~/.logscope.json
  Esc             Undo filter / close bar / go back to the previous view
  ?               Open this help screen
  Ctrl+R          Toggle read-only safety mode (PROD stays protected)
  Q  or :q        Quit Logscope from any view (q quits from root view)

Mouse: Copy by Selecting
  Drag            Copies the text as soon as you let go
  Double-click    Copies one word: a pod name, a traceId, an address
  Triple-click    Copies the whole line
  Right-click     Pastes into the line you are typing in
  Wheel           Moves up and down
                  The screen stands still while you select. To let Windows
                  do the selecting as before, start with --no-mouse

Resource Views (Deployments, Pods, ... and any type from :types)
  Enter           Drill down / Inspect (Deploy->Pods, Pod->Logs, CM->Data)
  x               Explain: what this type is for
  l / p           Stream current Logs / Logs of the last crashed container
  Tab             Mark multiple Pods (up to {MAX_PODS}) for multi-pod log streaming
  d / y / v       Describe  /  YAML view  /  Env & Container Spec summary
  e               Events of a Pod, or of a Deployment and all its pods
  R               Rollout Restart Deployment & watch all new pods start up
  s               Shell Exec into Pod container (oc rsh, then back here)
  F               Port-Forward Pod or Service (manage tunnels in :pf)
  r               Force refresh now (tables auto-refresh every 5s)
  Grey rows       From your last visit, until the new ones are here.
                  Restart and delete wait for the new ones
  Ctrl+D          Delete Pod (asks first) / Stop active Port-Forward

The oc Commands behind Your Keys (:commands)
  $ oc get ...    The line at the bottom: what your last key has run
                  +2 more means that key needed three commands
  :commands       The list. Many keys need no command at all: scrolling,
                  filters and issue groups work on what is already here
  Enter / y       The whole command and its errors / Copy it for PowerShell
  you / auto      Run for one of your keys / by Logscope, to keep watch
  /you   /FAILED  Only your own commands / only what went wrong

Several Copies of an App (Replicas): l or R on a Deployment
                  The logs of all its pods in one list. New pods join by
                  themselves, pods that are gone leave.
  LIVE 12/12      All 12 pods are being read (at most {MAX_PODS}, sick ones first)
  ROLLOUT 1/3     A restart is running: 1 of the 3 new pods is ready
  Red text        Pods that do not run, e.g. CrashLoopBackOff: x2x4z
  d               Errors, and in how many pods each one happens. In 1/12
                  that pod is sick, in 12/12 it is the app or a service
  v / c           Logs from before a crash / Another container, in all pods

Secrets: Passwords, Keys and Certificates (:sec)
  Enter           Open a secret. All its values are hidden at first
  x               Show / hide the selected value, also in YAML and Describe
  y               Copy the value without showing it
  Ctrl+S          Save it to a file exactly as it is, e.g. a keystore
  CERTIFICATE     How long the certificate inside is still valid

TRAFFIC in the Deployments View: Which Blue/Green Side Is Live
  LIVE            A public route sends users to this deployment
  LIVE 90%        Only this part of the route's users
  LIVE shared     Together with another deployment behind the same service
  LIVE payments   Through the route "payments" (named if it is called
                  differently than the deployment, e.g. a preview address)
  idle            No users are sent here, e.g. the waiting side
  internal        No public route, only apps in the cluster can reach it
  -               No service or route leads here
  ?               Could not be checked (no access to routes)
  Red             Users are sent here, but no pod is ready

Java / Spring Boot Log View
  /  or Ctrl+F    Live search in messages, MDC fields and folded stacks
  Enter / r       Inspect MDC, Root Cause, Stack Trace & JSON / Raw text
  e / l           Toggle Issues (WARN/ERROR/Exception) / Cycle severity
  d               Issue Groups (rank repeated Exceptions / errors)
  t               Exact Trace view across loaded pods, sorted by time
  i               Filter by MDC / field value (traceId, authId, bizId, ...)
  h               Toggle Hide Noise (/actuator/health, Readiness UP, etc.)
  m               Toggle multi-pod sort by time (auto-ON for >1 pod)
  a               Reveal surrounding events (Esc restores filtered view)
  [ / ]           Jump to previous / next issue
  b / B           Bookmark event / View bookmarks
  z               Show long messages completely / one line per event again
  F               The full log: all lines oc has, not only the last 2000.
                  Shown here, or saved to a file (one or all pods)
  Space           Pause / resume live log stream (backpressure reaches oc)
  w / v / f / c   Time window, e.g. 2h or 1d / Previous logs / Reload /
                  Switch container
  y / T / Y       Copy event / Copy traceId / Copy all filtered events
  Ctrl+S or W     Export all filtered logs directly to a local .log file
  x / !           Clear all filters / Source & oc diagnostics

Log Search Syntax    |    Case-insensitive, all terms must match
  "Read timed out" -DEBUG       Exact phrase, exclude term
  logger:Reader line=85         Contains logger, exact source line
  trace:007b biz=ord-9921       Trace prefix + exact business ID
  re:timeout\\s+\\d+ms          Regex match (also /pattern/ and -re:...)
  Fields: app, traceId, spanId, authId, bizId, logger, line, pid, thread,
          level, pod, time, msg. Short: trace, span, auth, biz, service.

Config File (~/.logscope.json)
  Store non-secret profiles, favorite namespaces (1..9), prod_patterns,
  and noise_patterns. Never store credentials or tokens in this file."""


# ==========================================================================
# Module: tables.py
# ==========================================================================

COLUMN_GAP = 2
LEAD_WIDTH = 3  # cursor pointer, multi-select mark, space


@dataclasses.dataclass(frozen=True)
class TableContext:
    """What a cell may need besides its own row."""

    ctx: str = ""
    ns: str = ""
    favorites: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class Column:
    title: str
    cell: Callable[[Any, TableContext], tuple[str, str]]  # -> (text, style)
    min_width: int = 0  # > 0: may be shortened, but not below this
    tail: int = 0  # cells kept from the end when shortened (blue/green + pod hash, image tag)
    optional: int = 0  # > 0: hidden when a row does not fit, highest number first
    fill: bool = False  # free text: gets the width nobody else needs
    shorten: Callable[[str, int], str] | None = None  # for text that needs more than `tail`
    share: int = 0  # > 0: takes at most room // share cells, unless there is width left over


def _attr(name: str, style: str = "text") -> Callable[[Any, TableContext], tuple[str, str]]:
    return lambda item, _: (str(getattr(item, name)), style)


def _joined(name: str, style: str = "muted") -> Callable[[Any, TableContext], tuple[str, str]]:
    return lambda item, _: (", ".join(getattr(item, name)), style)


def _status(item: Any, _: TableContext) -> tuple[str, str]:
    return item.status, status_style(item.status)


def _pod_ready(item: Any, _: TableContext) -> tuple[str, str]:
    return item.ready, "ok" if item.all_ready else "WARN"


def _pod_restarts(item: Any, _: TableContext) -> tuple[str, str]:
    if item.last_reason:
        return f"{item.restarts} {item.last_reason}", "ERROR"
    return str(item.restarts), "WARN" if item.restarts else "text"


def _deployment_ready(item: Any, _: TableContext) -> tuple[str, str]:
    if item.desired == 0:
        return item.ready, "muted"  # scaled to zero on purpose, e.g. the idle blue/green side
    return item.ready, "ok" if item.available >= item.desired else "WARN" if item.available else "ERROR"


def _deployment_traffic(item: Any, _: TableContext) -> tuple[str, str]:
    # Bright against dim, not green: "LIVE" in green on the blue side would be confusing.
    if item.traffic.startswith("LIVE"):
        return item.traffic, "white" if item.available else "ERROR"
    return item.traffic or "?", "text" if item.traffic.startswith("internal") else "muted"


def _secret_name(item: Any, _: TableContext) -> tuple[str, str]:
    return item.name, "muted" if item.generated else "text"


def _secret_what(item: Any, _: TableContext) -> tuple[str, str]:
    return item.what + (f", {item.warning}!" if item.warning else ""), "WARN" if item.warning else "accent"


def _secret_value(item: Any, _: TableContext) -> tuple[str, str]:
    if item.certificates and not item.what.startswith("text"):
        first = item.certificates[0]  # not secret, and the one thing to know about it is when it ends
        words, style = expiry_words(first)
        return f"{words}, {first.ends:%Y-%m-%d}, {first.subject}", "text" if style == "ok" else style
    if item.text is None:
        return "Ctrl+S saves it as a file", "muted"
    return (item.text.strip(), "white") if item.shown else (HIDDEN, "muted")


def _oc_cell(title: str) -> Callable[[Any, TableContext], tuple[str, str]]:
    """A cell of a table printed by oc, coloured by what its title promises."""

    def cell(item: Any, _: TableContext) -> tuple[str, str]:
        text = item.cells.get(title, "")
        if title == "IMAGES":
            text = ", ".join(shorten_image(image) for image in text.split(","))
        if title == "AGE" or text in ("", "<none>", "<unset>", "<unknown>"):
            return text, "muted"
        return text, status_style(text) if {"STATUS", "PHASE", "STATE"} & set(title.split()) else "text"

    return cell


def _project_mark(item: Any, tc: TableContext) -> tuple[str, str]:
    slot = str(tc.favorites.index(item.name) + 1) if item.name in tc.favorites else ""
    current = item.name == tc.ns
    return ("*" if current else " ") + slot, "ok" if current else "accent"


TABLE_COLUMNS: dict[str, tuple[Column, ...]] = {
    "pods": (
        Column("NAME", _attr("name"), min_width=30, tail=23),
        Column("READY", _pod_ready),
        Column("STATUS", _status, min_width=16),
        Column("RESTARTS", _pod_restarts, min_width=11),
        Column("AGE", _attr("age", "muted")),
        Column("IP", _attr("ip", "muted"), optional=2),
        Column("CONTAINERS", _joined("containers"), min_width=12, optional=1, fill=True),
    ),
    "deployments": (
        Column("NAME", _attr("name"), min_width=24, tail=14),
        Column("READY", _deployment_ready),
        Column("TRAFFIC", _deployment_traffic, min_width=11, tail=9),
        Column("UP-TO-DATE", _attr("up_to_date", "muted"), optional=2),
        Column("AVAIL", _attr("available", "muted"), optional=1),
        Column("AGE", _attr("age", "muted")),
        Column("IMAGE", _joined("images", "accent"), min_width=18, tail=14, fill=True),
    ),
    "configmaps": (
        Column("NAME", _attr("name"), min_width=24, tail=12),
        Column("DATA", _attr("data_count", "accent")),
        Column("AGE", _attr("age", "muted")),
        Column("KEYS", _joined("keys"), min_width=20, fill=True),
    ),
    "secrets": (
        Column("NAME", _secret_name, min_width=24, tail=12),
        Column("TYPE", lambda s, _: (s.secret_type.removeprefix("kubernetes.io/"), "muted"), min_width=12, tail=6),
        Column("CERTIFICATE", lambda s, _: expiry_words(s.certificate) if s.certificate else ("", "text"), optional=1),
        Column("AGE", _attr("age", "muted")),
        Column("KEYS", _joined("keys"), min_width=16, optional=2, fill=True),
    ),
    "secret values": (
        Column("KEY", _attr("name"), min_width=16, tail=8),
        Column("BYTES", lambda v, _: (str(len(v.raw)), "muted")),
        Column("WHAT IT IS", _secret_what, min_width=12),
        Column("VALUE", _secret_value, min_width=16, fill=True),
    ),
    "events": (
        Column("AGE", _attr("last_seen", "muted")),
        Column("TYPE", lambda e, _: (e.event_type, "WARN" if e.event_type == "Warning" else "ok"), optional=1),
        Column("REASON", lambda e, _: (e.reason, "ERROR" if e.event_type == "Warning" else "accent"), min_width=12),
        Column("CNT", _attr("count", "muted"), optional=2),
        Column("OBJECT", _attr("obj", "white"), min_width=20, tail=13),
        Column("MESSAGE", _attr("message"), min_width=30, fill=True),
    ),
    "routes": (
        Column("NAME", _attr("name"), min_width=16, tail=8),
        Column("HOST", _attr("host", "accent"), min_width=20),
        Column("PATH", _attr("path", "muted"), min_width=6, optional=2),
        Column("SERVICE", _attr("service"), min_width=20),
        Column("TLS", lambda r, _: (r.tls, "ok" if r.tls != "-" else "WARN"), optional=1),
        Column("AGE", _attr("age", "muted"), optional=3),
    ),
    "services": (
        Column("NAME", _attr("name"), min_width=20, tail=12),
        Column("TYPE", _attr("svc_type", "muted"), optional=2),
        Column("CLUSTER-IP", _attr("cluster_ip", "accent"), optional=1),
        Column("PORTS", _attr("ports"), min_width=12),
        Column("AGE", _attr("age", "muted")),
        Column("SELECTOR", _attr("selector", "muted"), min_width=24, tail=16, fill=True),
    ),
    "projects": (
        Column("ACT", _project_mark),
        Column("PROJECT / NAMESPACE", lambda p, tc: (p.name, "ok" if p.name == tc.ns else "white"), min_width=24, tail=10),
        Column("STATUS", _status),
        Column("AGE", _attr("age", "muted")),
        Column("DISPLAY NAME", lambda p, _: (p.display_name or "-", "muted"), min_width=16, optional=1, fill=True),
    ),
    "contexts": (
        Column("CUR", lambda c, tc: ("*" if c.name == tc.ctx else "", "ok")),
        Column("CONTEXT", lambda c, tc: (split_context(c.name)[1], "ok" if c.name == tc.ctx else "white"), min_width=20),
        Column("PROJECT", _attr("namespace", "accent"), min_width=16, tail=8),
        Column("USER", lambda c, _: (split_context(c.name)[2], "text"), min_width=8, optional=1),
        Column("CLUSTER", _attr("cluster", "muted"), min_width=20, optional=2, fill=True),
    ),
    "portforwards": (
        Column("ID", lambda e, _: (f"#{e.entry_id}", "muted")),
        Column("STATUS", _status),
        Column("LOCAL", lambda e, _: (f"127.0.0.1:{e.local_port}", "accent")),
        Column("TARGET", lambda e, _: (f"{e.target}:{e.remote_port}", "text"), min_width=24, tail=18),
        Column("PROJECT", _attr("ns", "muted"), min_width=12, optional=2),
        Column("AGE", _attr("age", "muted")),
        Column("INFO", _attr("message", "muted"), min_width=16, optional=1, fill=True),
    ),
    "commands": (
        Column("TIME", _attr("clock", "muted")),
        Column("TOOK", _attr("took", "muted"), optional=1),
        Column("RESULT", lambda c, _: (c.result, result_style(c.result))),
        Column("BY", _attr("by", "muted"), optional=2),
        Column("COMMAND", lambda c, _: (c.brief, "text" if c.by_user else "muted"), min_width=30, shorten=fit_command, fill=True),
    ),
    "types": (
        Column("TYPE", _attr("name"), min_width=24, share=3),
        Column("SHORT", lambda t, _: (t.cells.get("SHORTNAMES", ""), "accent"), share=9),
        Column("WHAT IT IS", lambda t, _: (t.cells["NOTE"], "text" if type_note(t.name) else "muted"), min_width=40, fill=True),
    ),
}


def columns_for(kind: str, rows: list[Any]) -> tuple[Column, ...]:
    """The hand-made table of a kind, or one built from the columns oc itself printed."""
    if kind in TABLE_COLUMNS or not rows:
        return TABLE_COLUMNS.get(kind, ())
    return tuple(
        Column(
            title,
            _oc_cell(title),
            min_width=max(8, text_width(title)),
            tail=14,
            share=2 if title == "NAME" else 3,
            optional=0 if title in ("NAME", "AGE") else i,  # what does not fit goes from the right
        )
        for i, title in enumerate(rows[0].cells)
    )


def layout_columns(
    columns: tuple[Column, ...], rows: list[Any], tc: TableContext, room: int
) -> list[tuple[Column, int]]:
    """Pick the visible columns and their widths from the real data.

    When rows do not fit, optional columns go first; only then are names shortened.
    """
    needed = [max((text_width(c.cell(r, tc)[0]) for r in rows), default=1) for c in columns]
    want = [
        max(text_width(c.title), c.min_width if c.fill else need) for c, need in zip(columns, needed)
    ]
    full = list(want)
    for i, c in enumerate(columns):
        if c.share:
            want[i] = min(want[i], max(c.min_width, text_width(c.title), room // c.share))
    keep = [i for i, c in enumerate(columns) if needed[i] or not c.optional]  # nothing to show: no column

    def excess() -> int:
        return sum(want[i] for i in keep) + COLUMN_GAP * (len(keep) - 1) - room

    while excess() > 0 and any(columns[i].optional for i in keep):
        keep.remove(max(keep, key=lambda i: columns[i].optional))
    while excess() > 0:
        elastic = [i for i in keep if not columns[i].fill and want[i] > columns[i].min_width > 0]
        if not elastic:
            break
        want[max(elastic, key=lambda i: want[i])] -= 1
    spare = max(0, -excess())
    for i in keep:
        extra = spare if columns[i].fill else min(spare, full[i] - want[i]) if columns[i].share else 0
        want[i] += extra
        spare -= extra
    return [(columns[i], want[i]) for i in keep]


def table_header(layout: list[tuple[Column, int]]) -> list[tuple[str, str]]:
    return [(" " * LEAD_WIDTH + "".join(c.title.ljust(w + COLUMN_GAP) for c, w in layout), "colhead")]


def table_row(
    item: Any, layout: list[tuple[Column, int]], tc: TableContext, *, active: bool, marked: bool, pointer: str, old: bool = False
) -> list[tuple[str, str]]:
    base = "focus" if active else "text"
    row = [(f"{pointer if active else ' '}{'*' if marked else ' '} ", "bar_warn" if active and marked else "WARN" if marked else base)]
    for col, width in layout:
        text, style = col.cell(item, tc)
        style = "muted" if old else style  # a red or green from some time ago would look like news
        text = col.shorten(text, width) if col.shorten else elide_text(text, width, col.tail)
        row.append((text, ON_BAR.get(style, style) if active else style))
        row.append((" " * (width - text_width(text) + COLUMN_GAP), base))
    return row


def row_key(item: Any) -> Any:
    """Identity that survives a refresh, so the cursor can follow the same object."""
    if isinstance(item, CommandRecord):
        return item.number
    if isinstance(item, EventInfo):
        return item.obj, item.reason, item.message
    return item.entry_id if isinstance(item, PortForwardEntry) else item.name


# ==========================================================================
# Module: log_view.py
# ==========================================================================

BY_TIME = operator.attrgetter("order", "num")
WRAP_INDENT = 6


def short_pod_names(pods: list[str]) -> list[str]:
    """Drop the prefix all pods share; what is left (blue/green, pod hash) tells them apart."""
    cut = os.path.commonprefix(pods).rfind("-") + 1 if len(pods) > 1 else 0
    return [p[cut:] for p in pods]


def source_name(target: tuple[str, str]) -> str:
    """What `Event.src` is for a (pod, container)."""
    return "/".join(filter(None, target))


def size_words(size: int) -> str:
    return f"{size:,} bytes" if size < 100_000 else f"{size / 1e6:,.1f} MB"


class PodFollower:
    """Knows the pods of a deployment while its log is on screen.

    They come and go: a restart replaces all of them, scaling adds or removes some, and a crashed
    container starts again. Asking oc takes a moment, so that happens in the background.
    """

    def __init__(self, deployment: DeploymentInfo, pods: list[PodInfo], every: float, restart: bool = False) -> None:
        self.name = deployment.name
        self.selector = deployment.selector_expr
        self.desired = deployment.desired
        self.container = ""  # picked by the user; "" is the app's own
        self.restarting = restart  # until the new pods have taken over
        self.old = {p.name for p in pods} if restart else set()
        self.pods = [] if restart else pods
        self.calm_wait = every  # seconds between two lookups, 0 for never
        self.error = ""
        self._next = time.monotonic() + (0.0 if restart else every)
        self._asking = False
        self._answer: tuple[list[PodInfo], str] | None = None
        self._was_settled = False
        self._without_pods = 0  # answers in a row

    def poll(self, client: OcClient | DemoClient, ctx: str, ns: str) -> bool:
        """Ask when it is time, without waiting for the answer. True when there is a new one."""
        if self._answer is not None:
            self.pods, self.error = self._answer
            self._answer, self._asking = None, False
            alive = any(not p.over for p in self.pods)
            self._without_pods = 0 if alive or self.error else self._without_pods + 1
            return True
        if not self._asking and self._wait() and time.monotonic() >= self._next:
            self._asking = True
            threading.Thread(target=self._ask, args=(client, ctx, ns), daemon=True).start()
        return False

    def _wait(self) -> float:
        return 2.0 if self.restarting else self.calm_wait

    def _ask(self, client: OcClient | DemoClient, ctx: str, ns: str) -> None:
        try:
            with in_background():
                answer = client.list_pods(ctx, ns, self.selector), ""
        except Exception as err:
            answer = self.pods, clean(str(err))
        self._next = time.monotonic() + self._wait()
        self._answer = answer

    def current(self) -> list[PodInfo]:
        """The pods this log is about: during a restart only the new ones."""
        return [p for p in self.pods if p.name not in self.old and p.status != "Terminating" and not p.over]

    def old_left(self) -> int:
        return sum(p.name in self.old and p.status != "Terminating" and not p.over for p in self.pods)

    def wanted(self) -> int:
        return max(self.desired, len(self.current()))  # scaled up meanwhile

    def given_up(self) -> bool:
        """No pod at all for ten seconds: this restart will not finish."""
        return self._without_pods >= 5

    def source(self, pod: PodInfo) -> tuple[str, str]:
        containers = pod.containers + pod.init_containers
        return pod.name, self.container if self.container in containers else next(iter(containers), "")

    def restarts(self, pod: PodInfo) -> int:
        """Restarts of the container whose log is read."""
        return pod.restarts_of(self.source(pod)[1])

    def restart_done(self) -> bool:
        """Ask once per answer: are all new pods ready and the old ones gone?"""
        new = self.current()
        settled = bool(new) and not self.old_left() and all(p.all_ready for p in new)
        # Fewer pods than wanted at first: count that as done only if it stays so (scaled down meanwhile).
        done = settled and (len(new) >= self.desired or self._was_settled)
        self._was_settled = settled
        return done

    def summary(self, reading: int) -> str:
        new = self.current()
        if not self.restarting:
            part = f"{reading} of " if reading < len(new) else ""
            return f"{part}{len(new)} pod" + "s" * (len(new) != 1)
        old = self.old_left()
        return f"{sum(p.all_ready for p in new)}/{self.wanted()} new pods ready" + (f", {old} old left" if old else "")

    def trouble(self) -> tuple[str, str]:
        """(pods that do not run, style). Their silence is easy to miss in a log of many pods."""
        if self.error:
            return f"cannot look up the pods: {self.error}", "ERROR"
        pods = self.current()
        groups: dict[str, list[str]] = {}
        for pod, label in zip(pods, short_pod_names([p.name for p in pods])):
            starting = self.restarting and status_style(pod.status) != "ERROR"
            if pod.status != "Running" and not starting:
                groups.setdefault(pod.status, []).append(label)
        text = ", ".join(
            f"{status}: {' '.join(labels[:2])}" + (f" +{len(labels) - 2}" if len(labels) > 2 else "")
            for status, labels in groups.items()
        )
        return text, "ERROR" if any(status_style(status) == "ERROR" for status in groups) else "WARN"


class LogView:
    """Interactive Java / Spring Boot log stream view with inline search & k9s integration."""

    def __init__(
        self,
        opts: Any,
        user_cfg: dict[str, Any],
        local_mode: bool = False,
        initial_history: History | None = None,
    ) -> None:
        self.opts = opts
        self.user_cfg = user_cfg
        self.local = local_mode
        noise = list(user_cfg.get("noise_patterns") or [])
        self.filters = Filter(
            opts.search,
            "ISSUES" if opts.issues else "ALL",
            hide_noise=False,
            noise_patterns=noise,
        )
        self.back: list[tuple[Filter, int, bool]] = []
        self.hist = initial_history or History(opts.limit)
        self.feed = Feed()
        self.ctx = ""
        self.ns = ""
        self.source_label = ""
        self.targets: list[tuple[str, str]] = []
        self.pod_tags: dict[str, tuple[str, str]] = {}  # every pod seen -> (short label, colour)
        self.tail = int(opts.tail)
        self.follower: PodFollower | None = None  # only for the log of a whole deployment
        self.restarts: dict[str, int] = {}  # pod -> restarts of its container when we began to read it
        self.read_at: dict[str, float] = {}  # pod -> when that was
        self.previous = bool(opts.previous)
        self.since = str(opts.since or "")
        self.full = False  # every line oc has was asked for, not only the last ones
        self.whole: bool | None = None  # are they all here? None as long as it is too early to tell
        self.came_from: tuple[list[tuple[str, str]], PodFollower | None, str, str, bool] | None = None  # before `F`
        self._wanted: Event | None = None  # select it again as soon as it has arrived
        self._arrived = 0.0  # when the last line came in
        self._old_until = ""  # lines from before this moment were there already when we asked
        self.paused = False
        self.follow = not local_mode
        self.merge_sort = False
        self.wrap = False  # show long messages completely, on as many rows as they need
        self.selected = 0
        self.top = 0
        self.index = 0
        self.items: list[Event] = []
        self.nums: list[int] = []
        self.counts: collections.Counter[str] = collections.Counter()
        self.issues = 0
        self.changed = True  # the list has to be made again
        self.fresh = False  # only new lines have to be added to it
        self._by_time = False  # how the list is sorted now
        self._news = False  # lines have come in that are not on screen yet
        self._next_update = 0.0
        self._strip_height = (0, 1)  # window width, rows
        self._page = 20  # events on screen
        self.search_bar: InlineInput | None = None
        self.wait_for: Callable[[str, Callable[[], Any]], Any] = lambda what, job: job()  # the App has a better one

    def close(self) -> None:
        self.follower = None
        self.feed.close()

    def connect(
        self,
        client: OcClient | DemoClient,
        ctx: str,
        ns: str,
        targets: list[tuple[str, str]],
        *,
        previous: bool = False,
        source_label: str = "",
        keep_filters: bool = False,
        follower: PodFollower | None = None,
        full: bool = False,
    ) -> None:
        # All pods share one buffer: with many of them, each gets a smaller part of it. Otherwise
        # the pods that answer last would push the log of the first ones out again.
        pods_expected = max(1, len(targets), follower.desired if follower else 0)
        tail = -1 if full else max(1, min(self.opts.tail, self.opts.limit // min(pods_expected, MAX_PODS)))
        since = "" if full else self.since
        new_feed = Feed()
        try:
            client.read_logs(
                new_feed, ctx, ns, targets, tail=tail, since=since, previous=previous, snapshot=self.opts.snapshot
            )
        except BaseException:
            new_feed.close()
            raise
        self.feed.close()
        self.feed = new_feed
        self.ctx = ctx
        self.ns = ns
        self.targets = list(targets)
        self.tail, self.full = tail, full
        self.follower = follower
        self.restarts = {p.name: follower.restarts(p) for p in follower.pods} if follower else {}
        self.read_at = {pod: time.monotonic() for pod, _ in targets}
        self.pod_tags = {}
        self._tag_pods()
        self.source_label = source_label
        self.previous = previous
        roomy = full or bool(since)  # who asks for more than the last lines gets the room for them
        self.hist = History(max(self.opts.limit, FULL_EVENTS), FULL_CHARS) if roomy else History(self.opts.limit, MAX_CHARS)
        self._wait_for_the_end()
        self._wanted = None
        self.selected = self.top = self.index = 0
        self.follow = not previous and not self.opts.snapshot
        self.paused = False
        self.merge_sort = len(targets) > 1 or follower is not None
        self.changed = True
        if not keep_filters:
            self.back = []
            self.came_from = None
            noise = list(self.user_cfg.get("noise_patterns") or [])
            self.filters = Filter(
                self.opts.search,
                "ISSUES" if self.opts.issues else "ALL",
                hide_noise=False,
                noise_patterns=noise,
            )

    def reconnect(
        self,
        client: OcClient | DemoClient,
        targets: list[tuple[str, str]] | None = None,
        previous: bool | None = None,
        full: bool | None = None,
    ) -> None:
        """Read the same pods again, e.g. with another time window. The filters stay."""
        self.connect(
            client,
            self.ctx,
            self.ns,
            self.targets if targets is None else targets,
            previous=self.previous if previous is None else previous,
            source_label=self.source_label,
            keep_filters=True,
            follower=self.follower,
            full=self.full if full is None else full,
        )

    def _wait_for_the_end(self) -> None:
        """oc has been asked for old lines; `tick` finds out when all of them are here."""
        self.whole, self._arrived = None, time.monotonic()
        # Two minutes less, because the clocks of the cluster and of this computer can differ.
        now = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=2)
        self._old_until = now.isoformat()

    @property
    def loading(self) -> bool:
        """More than the last lines was asked for, and what has come in so far is still old."""
        newest = max(self.hist.read_up_to.values(), default="")
        return (self.full or bool(self.since)) and self.whole is None and newest < self._old_until

    def _open_full(self, client: OcClient | DemoClient, target: tuple[str, str]) -> str:
        """Every line of one pod, instead of the last ones of it or of several pods."""
        alone = len(self.targets) == 1 and not self.follower
        before = self.came_from if alone else (self.targets, self.follower, self.source_label, self.since, self.previous)
        reading = None if self.follow or not self.items else self.items[self.index]
        self.connect(
            client, self.ctx, self.ns, [target], previous=self.previous, source_label=target[0], keep_filters=True, full=True
        )
        self.came_from = before
        if reading:
            self.follow, self._wanted = False, reading
        return "Reading everything oc has of this log. g goes to its first line, G to its end."

    def _go_back(self, client: OcClient | DemoClient) -> str:
        """From the full log of one pod to what was here before it."""
        assert self.came_from is not None
        targets, follower, label, self.since, previous = self.came_from
        self.connect(
            client, self.ctx, self.ns, targets, previous=previous, source_label=label, keep_filters=True, follower=follower
        )
        self.came_from = None
        return f"Back to the log of {label}"

    def _select_wanted(self) -> None:
        e = self._wanted
        if e is not None and self.hist.read_up_to.get(e.src, "").rstrip("Z") >= e.oc_time.rstrip("Z"):
            self._wanted = None
            for same in reversed(self.hist.rows.values()):
                if (same.src, same.oc_time) == (e.src, e.oc_time):
                    self.selected = same.num
                    return

    def _tag_pods(self) -> None:
        # Pods that are gone keep their tag, because their events are still on screen.
        names = list(dict.fromkeys([*self.pod_tags, *(pod for pod, _ in self.targets)]))
        self.pod_tags = {
            pod: (label, POD_STYLES[i % len(POD_STYLES)])
            for i, (pod, label) in enumerate(zip(names, short_pod_names(names)))
        }

    def _forget_errors(self, source: str) -> None:
        for err in [err for err in self.feed.errors if err.startswith(source + " | ")]:
            self.feed.errors.remove(err)

    def _follow_pods(self, client: OcClient | DemoClient) -> str:
        """Read pods that have started, forget those that are gone. Returns what to tell the user."""
        f = self.follower
        if f is None or f.error:
            return ""
        names = {p.name for p in f.pods if not p.over}
        for pod, container in self.targets:
            if pod not in names:
                self._forget_errors(f"{pod}/{container}")
        self.targets = [t for t in self.targets if t[0] in names]
        reading = {src.split("/")[0] for src in self.feed.active}
        joined, news = [], ""
        for pod in f.current():
            known = any(pod.name == name for name, _ in self.targets)
            if not pod.has_logs or pod.name in reading or not known and len(self.targets) >= MAX_PODS:
                continue
            if known and self.opts.snapshot:
                continue
            source, after, restarts = f.source(pod), "", f.restarts(pod)
            if known and restarts <= self.restarts.get(pod.name, 0):
                # The same container still runs, so only the connection broke: go on after the last line.
                # Without any line it may also be that we are not allowed to read: try that once a minute.
                after = self.hist.read_up_to.get("/".join(source), "")
                tried = time.monotonic() - self.read_at.get(pod.name, 0.0) < 60
                if pod.status != "Running" or source[1] in pod.init_containers or not after and tried:
                    continue
            elif known:
                news = f"{pod.name} crashed and has started again (restart {restarts})."
            with in_background():
                client.read_logs(
                    self.feed, self.ctx, self.ns, [source],
                    tail=self.tail, since=self.since, snapshot=self.opts.snapshot, after=after,
                )
            self.restarts[pod.name], self.read_at[pod.name] = restarts, time.monotonic()
            self._wait_for_the_end()
            self._forget_errors("/".join(source))  # it is mended now, or oc will complain again
            if not known:
                self.targets.append(source)
                joined.append(pod.name)
        if joined:
            self._tag_pods()
            news = f"New pod started, its log is included now: {', '.join(joined)}"
        if f.restarting and f.restart_done():
            f.restarting, f.old = False, set()
            count = len(f.current())
            news = f"Restart finished: all {count} new pods of {f.name} are ready." if count > 1 else "Restart finished: the new pod is ready."
        elif f.restarting and f.given_up():
            f.restarting, f.old, f.desired = False, set(), 0
            news = f"{f.name} has no pods any more. Was it scaled to 0?"
        return news

    def tick(self, client: OcClient | DemoClient | None) -> tuple[bool, str]:
        """Take in new log lines and changes of the pods. Returns (dirty, notice).

        A pause only stops the lines. Whether the pods are well must stay true on the screen.
        """
        dirty = False
        notice = ""
        f = self.follower
        if f is not None and client is not None and not self.previous:
            if f.poll(client, self.ctx, self.ns):
                dirty = True
                try:
                    notice = self._follow_pods(client)
                except (OSError, ValueError) as err:
                    notice = str(err)

        if not self.paused and self.feed.pump(self.hist):
            self._news = True
            self._arrived = time.monotonic()
        elif not self.paused and self.whole is None and (time.monotonic() - self._arrived > 2 or not self.feed.active):
            # oc sends what it has without a pause. So this is the end, or lines are missing.
            counts = [self.hist.lines[source_name(t)] for t in self.targets] or [0]
            if min(counts) and not self.feed.errors:
                self.whole = self.full or not self.since and max(counts) < self.tail
                dirty = True
        if self._news and time.monotonic() >= self._next_update:
            self._news = False
            self.fresh = dirty = True
        return dirty, notice

    @property
    def behind(self) -> bool:
        """More lines are waiting already, so waiting for a key now would only make loading slower."""
        return self.feed.behind and not self.paused

    def drawn(self, seconds: float) -> None:
        """New lines get a fifth of the time, the rest is for the keys and for reading more of them."""
        self._next_update = time.monotonic() + min(4 * seconds, 1.0)

    def select_filter(self, new_filt: Filter, reset: bool = False) -> None:
        if reset:
            self.back = []
        else:
            self.back = (self.back + [(self.filters, self.selected, self.follow)])[-25:]
        self.filters = new_filt
        self.follow = False
        self.changed = True

    def update(self) -> None:
        if not (self.changed or self.fresh):
            return
        before = self.index
        if self.changed:
            self._make_list()
        else:
            self._add_to_list()
        self.hist.seen = self.hist.serial
        self.hist.grown.clear()
        self._select_wanted()
        if self.items:
            at = len(self.items) - 1 if self.follow else self._index_of(self.selected)
            if at < 0 and self.filters.trace:
                at = 0
            elif at < 0:
                at = min(len(self.items) - 1, bisect.bisect_left(self.nums, self.selected))
            elif not (self.changed or self.follow):
                self.top += at - before  # lines above it have gone or joined, but what one reads stands still
            self.index, self.selected = at, self.nums[at]
        else:
            self.index = 0
        self.changed = self.fresh = False

    def _make_list(self) -> None:
        self.items = [e for e in self.hist.rows.values() if self.filters.accepts(e)]
        self._by_time = bool(self.filters.trace or self.merge_sort) and not self.local
        if self._by_time:
            self.items.sort(key=BY_TIME)
        self.nums = [e.num for e in self.items]
        self.counts = collections.Counter(e.level for e in self.items)
        self.issues = sum(1 for e in self.items if e.issue)

    def _add_to_list(self) -> None:
        """The same as `_make_list` after new lines, but a full log would take 50 times as long there."""
        rows = self.hist.rows
        for e, level, issue in self.hist.grown.values():  # with more lines it may match the filter now, or no more
            at = self._place_of(e)
            if at < len(self.items) and self.items[at] is e:
                del self.items[at], self.nums[at]
                self.counts[level] -= 1
                self.issues -= issue
            self._add(e)
        oldest = next(iter(rows), self.hist.serial + 1)
        if self._by_time:
            gone = [e for e in self.items if e.num < oldest]
            if gone:
                self.items = [e for e in self.items if e.num >= oldest]
                self.nums = [e.num for e in self.items]
        else:
            count = bisect.bisect_left(self.nums, oldest)
            gone = self.items[:count]
            del self.items[:count], self.nums[:count]
        for e in gone:
            self.counts[e.level] -= 1
            self.issues -= e.issue
        new = list(itertools.takewhile(lambda num: num > self.hist.seen, reversed(rows)))
        for num in reversed(new):
            self._add(rows[num])

    def _add(self, e: Event) -> None:
        if self.filters.accepts(e):
            at = self._place_of(e)
            self.items.insert(at, e)
            self.nums.insert(at, e.num)
            self.counts[e.level] += 1
            self.issues += e.issue

    def _place_of(self, e: Event) -> int:
        """Where in the list the event is, or would have to be."""
        if self._by_time:
            return bisect.bisect_left(self.items, BY_TIME(e), key=BY_TIME)
        return bisect.bisect_left(self.nums, e.num)

    def _index_of(self, num: int) -> int:
        """Where in the list the event with this number is, -1 if it is not there."""
        if self._by_time:
            return self.nums.index(num) if num in self.nums else -1
        at = bisect.bisect_left(self.nums, num)
        return at if at < len(self.nums) and self.nums[at] == num else -1

    def move(self, pos: int) -> None:
        self._wanted = None
        if self.items:
            self.index = max(0, min(pos, len(self.items) - 1))
            self.selected = self.items[self.index].num
            self.follow = False

    def _columns(self, w: int) -> dict[str, int]:
        """Width of each optional column, 0 when hidden. The header and the rows both use this."""
        labels = [len(label) for label, _ in self.pod_tags.values()]
        return {
            "src": min(22, max(3, *labels)) if len(labels) > 1 else 0,  # the top line names a single pod
            "logger": 22 if w >= 90 else 0,
            "trace": 8 if w >= 140 else 0,
        }

    def _rows(self, e: Event, w: int, active: bool, cols: dict[str, int], limit: int) -> list[list[tuple[str, str]]]:
        """One event on screen: one row, or with `wrap` all that its message needs, up to `limit`."""
        base = "focus" if active else "text"
        lead = self._lead_cells(e, active, cols)
        room = max(1, w - sum(text_width(text) for text, _ in lead))
        most = limit * w if self.wrap else w + 1  # more cannot be seen, and a message can have 250,000 characters
        text = clean(self._shown_text(e, room)[:most])

        def styled(line: str) -> list[tuple[str, str]]:
            return highlight_text(line, self.filters.yes, base, self.filters.yes_re)

        if not self.wrap:
            # A cut must be visible: "latencyMs=4" would be a wrong number, "latencyMs=~" is none.
            return [lead + styled(elide_text(text, room)) + [("", base)]]
        rows: list[list[tuple[str, str]]] = []
        for line in text.split("\n"):
            for cells in flow_cells(styled(line), w - WRAP_INDENT - 1, 0 if rows else room - 1):
                joint = [cells.pop(0)] if not cells[0][0] else []
                rows.append(joint + [(" " * WRAP_INDENT, base), *cells, ("", base)] if rows else lead + cells + [("", base)])
        if len(rows) > limit:
            rows[limit - 1][-1:] = [(ELLIPSIS, base)]
        return rows[:limit]

    def _shown_text(self, e: Event, room: int) -> str:
        """The message, or the line with the words one has searched if they are not in it."""
        filt = self.filters
        summary = e.msg if self.wrap else e.msg.split("\n", 1)[0]
        if not (filt.yes or filt.yes_re):
            return summary
        found_str = next((tok for tok in filt.yes if tok in summary.casefold()), None)
        if not found_str and not any(rx.search(summary) for rx in filt.yes_re):
            for line in (e.cause + "\n" + e.stack + "\n" + e.raw).splitlines():
                if any(tok in line.casefold() for tok in filt.yes) or any(rx.search(line) for rx in filt.yes_re):
                    summary = line.strip()
                    found_str = next((tok for tok in filt.yes if tok in summary.casefold()), None)
                    break
        if found_str and not self.wrap:
            offset = summary.casefold().find(found_str)
            if offset > max(12, room - 1 - len(found_str)):
                summary = "... " + summary[max(0, offset - 10) :]
        return summary

    def _lead_cells(self, e: Event, active: bool, cols: dict[str, int]) -> list[tuple[str, str]]:
        """The columns before the message."""
        base = "focus" if active else "text"
        second = "bar_muted" if active else "muted"
        level_style = e.level if e.level in INK else base
        pod = e.src.split("/")[0]
        marker = "*" if e.mark else ("!" if e.issue and e.level not in ("WARN", "ERROR", "FATAL") else " ")
        cells: list[tuple[str, str]] = [
            (">" if active else " ", "tag" if active else "text"),
            (marker, base if marker == " " else "bar_warn" if active else "WARN"),
            (" " + (e.time or "--:--:--").ljust(12) + " ", second),
            (f" {e.level[:5]:<5} ", ON_BAR.get(level_style, level_style) if active else level_style),
        ]
        if cols["src"]:
            src_name, src_style = self.pod_tags.get(pod, (pod, "muted"))
            cells.append((" " + elide_text(src_name, cols["src"], 5, pad=True), "dimbar" if active else src_style))
        if cols["logger"]:
            cells.append((" " + elide_text(event_location(e), 22, 15, pad=True), "dimbar" if active else "accent"))
        if cols["trace"]:
            cells.append((" " + (e.trace[:8] or "-").ljust(8), second))
        flag = f"+{e.lines - 1:<3}" if e.lines > 1 else ("+S  " if e.stack else "    ")
        return cells + [(" " + flag + " ", second)]

    def _body(self, w: int, height: int, cols: dict[str, int]) -> list[list[tuple[str, str]]]:
        """The events that fit on screen from `top` on. Moves `top` so that the selected one is among them."""
        built: dict[int, list[list[tuple[str, str]]]] = {}

        def rows(at: int) -> list[list[tuple[str, str]]]:
            if at not in built:
                built[at] = self._rows(self.items[at], w, at == self.index, cols, height)
            return built[at]

        def tall(at: int) -> int:
            return len(rows(at)) if self.wrap else 1

        def fill_up(end: int, room: int) -> int:
            """The first event from which all up to `end` fit into the room."""
            while end and (room := room - tall(end - 1)) >= 0:
                end -= 1
            return end

        if not self.items:
            return []
        room, at = height, self.top
        while at <= self.index and room >= 0:
            room -= tall(at)
            at += 1
        if self.index < self.top or room < 0:
            self.top = fill_up(self.index, min(height // 2, height - tall(self.index)))
        self.top = min(self.top, fill_up(len(self.items), height))

        body: list[list[tuple[str, str]]] = []
        at = self.top
        while at < len(self.items) and len(body) < height:
            body += rows(at)
            at += 1
        self._page = at - self.top
        if self.top and len(body) < height:  # the end of the list belongs to the end of the screen
            body = rows(self.top - 1)[len(body) - height :] + body
        return body[:height]

    def source_cells(self) -> list[tuple[str, str]]:
        """Where the log comes from. A narrow window cuts the end, so what matters most is first."""
        if self.local:
            missing = self._range() if self.hist.evicted else ""
            return [(", ".join(self.opts.file or ["demo"]), "muted"), (missing, "WARN")]
        cells: list[tuple[str, str]] = []
        if self.follower and not self.previous:
            cells = [(self.follower.summary(len(self.targets)), "accent"), self.follower.trouble()]
        elif len(self.targets) > 1:
            cells = [(f"{len(self.targets)} pods", "accent")]
        elif self.targets:
            cells = [(self.targets[0][0], "muted")]
        if self.targets:
            cells.append((self._range(), "WARN" if self.hist.evicted else "muted"))
        containers = dict.fromkeys(container for _, container in self.targets if container)
        if containers:
            cells.append(("container " + ", ".join(containers), "muted"))
        if self.targets and self.merge_sort and len(self.pod_tags) > 1:
            cells.append(("sorted by time", "muted"))
        return [cell for cell in cells if cell[0]] or [("No pod chosen: press Esc, then Enter on one", "muted")]

    def _range(self) -> str:
        """Which part of the log is here."""
        first = next(iter(self.hist.rows.values()), None)
        # Several pods have begun at different times.
        date = re.search(r"\d\d-\d\d[T ]\d\d:\d\d", first.stamp) if first and len(self.targets) < 2 else None
        begin = f"from {date[0].replace('T', ' ')}" if date else ""
        if self.hist.evicted:
            return (begin + ", " if begin else "") + f"{self.hist.evicted:,} older dropped"
        if self.full or self.whole:
            return "all oc has" + (f", {begin}" if begin else "")
        if self.since:
            return f"since {self.since}"
        each = " per pod" if len(self.targets) > 1 else ""
        return f"last {self.tail} lines{each}, F for all"

    def render(
        self,
        term: Terminal,
        *,
        is_demo: bool,
        is_prod: bool,
        readonly: bool,
        pf_count: int,
        cmd_bar: InlineInput | None,
        notice: str,
        command_line: list[list[tuple[str, str]]],
    ) -> list[list[tuple[str, str]]]:
        self.update()
        w, h = term.size()
        if w < 52 or h < 12:
            return [one("Enlarge terminal to at least 54 x 12. Press q to quit.", "WARN")]

        live = bool(self.feed.active)
        reading = sum(source_name(target) in self.feed.active for target in self.targets)
        tones = {"LIVE": "bar_ok", "ROLLOUT": "pill", "PAUSED": "pill", "LOADING": "pill", "PREVIOUS": "bar_warn", "STOPPED": "bar_warn"}
        restarting = self.follower is not None and self.follower.restarting and not self.previous
        state = (
            "PAUSED"
            if self.paused
            else "ROLLOUT"
            if restarting
            else "LOADING"
            if live and self.loading
            else "PREVIOUS"
            if self.previous
            else ("LIVE" if not self.opts.snapshot else "READING")
            if live
            else "OFFLINE"
            if self.local
            else "SNAPSHOT"
            if self.opts.snapshot
            else "STOPPED"
        )
        tone = tones.get(state, "bar_muted")
        if self.paused:
            pass
        elif restarting:
            state += f" {sum(p.all_ready for p in self.follower.current())}/{self.follower.wanted()}"
        elif live and len(self.targets) > 1:
            state += f" {reading}/{len(self.targets)}"
        mode = "TAIL" if self.follow and not self.paused and live else "READ"

        shown, total = len(self.items), len(self.hist.rows)
        errors, warnings = self.counts["ERROR"] + self.counts["FATAL"], self.counts["WARN"]
        # A narrow window needs the room for the name of the deployment: leave out what says nothing new.
        roomy = w >= 100
        right_extra: list[tuple[str, str]] = [
            (f" {state} {mode} ", tone),
            (f" {shown}/{total} " if roomy or shown != total else f" {total} ", "bar_muted"),
        ]
        if roomy or self.issues > errors + warnings:
            right_extra.append((f" !{self.issues} ", "bar_warn" if self.issues else "bar_muted"))
        for name, count, style in (("ERR", errors, "bar_err"), ("WARN", warnings, "bar_warn")):
            if roomy or count:
                right_extra.append((f" {name} {count} ", style if count else "bar_muted"))
        crumb = self.source_label or ", ".join(os.path.basename(path) for path in self.opts.file or ["demo"])
        badges = 6 * is_demo + 6 * is_prod + 4 * readonly + 6 * bool(pf_count)
        for less in (" WARN ", f" {total} ", f" {shown}/{total} ", " !"):
            # Blue or green matters more than how many lines there are.
            taken = badges + text_width(self.ns) + 8 + sum(text_width(text) for text, _ in right_extra)
            if w - taken < min(20, text_width(crumb)):
                right_extra = [cell for cell in right_extra if not cell[0].startswith(less)]
        shortcuts = [
            ("/", "Search"),
            ("Enter", "Inspect"),
            ("e", "Issues"),
            ("d", "Groups"),
            ("t", "Trace"),
            ("i", "MDC"),
            ("h", "Noise"),
            ("w", "Since"),
            ("F", "Full log"),
            ("z", "Wrap"),
            ("v", "Prev"),
            ("Ctrl+S", "Export"),
            (":", "Menu"),
            ("Esc", "Back"),
            ("?", "Help"),
        ]
        frame = render_k9s_header(
            w,
            h,
            self.ctx or ("offline" if self.local else "-"),
            self.ns,
            f"logs > {crumb}",
            shortcuts,
            is_demo=is_demo,
            is_prod=is_prod,
            readonly=readonly,
            pf_count=pf_count,
            right_extra=right_extra,
        )

        # Inline command bar or search bar or filter summary bar
        if cmd_bar is not None:
            frame.append(cmd_bar.render(w))
        elif self.search_bar is not None:
            frame.append(self.search_bar.render(w))
        else:
            strip = [(" / ", "tag"), (" " + self.filters.label() + "   ", "white")]
            if self.back:
                strip.append((f"Esc undo ({len(self.back)})   ", "muted"))
            room = w - sum(text_width(text) for text, _ in strip)
            for i, (text, style) in enumerate(self.source_cells()):
                if i > 1 and text_width(text) > room:
                    break  # only the first two are worth showing in part
                strip.append((elide_text(text, max(0, room)) + "   ", style))
                room -= text_width(text) + 3
            frame.append(strip)

        cols = self._columns(w)
        col_hdr = "  " + " TIME".ljust(14) + " LEVEL".ljust(7)
        for key, title in (("src", " POD"), ("logger", " LOGGER : LINE"), ("trace", " TRACE")):
            if cols[key]:
                col_hdr += title.ljust(cols[key] + 1)
        frame.append(one(col_hdr + " STK  MESSAGE", "colhead"))

        # Notice line, or the keys the header has no room for
        foot_msg = notice or (("! " + self.feed.errors[-1]) if self.feed.errors else "")
        if foot_msg:
            footer = message_rows(foot_msg, "WARN", w)
        else:
            keys = ["Space pause", "g/G top/tail", "[ ] prev/next issue", "a context", "b/B bookmark", "m merge-sort", "y/T/Y copy", "! diag"]
            footer = [one("  " + fit_words(keys, w - 2), "muted")]
        footer += command_line
        strip_rows = self._selected_rows(w, 4 if h >= 20 else 2)
        # It may grow but not shrink again, or the list would jump while moving through it.
        known = self._strip_height[1] if self._strip_height[0] == w else 1
        self._strip_height = w, max(known, len(strip_rows))
        strip_rows += [[]] * (self._strip_height[1] - len(strip_rows))
        footer_rows = len(strip_rows) + len(footer)
        body_h = max(1, h - len(frame) - footer_rows)
        frame += self._body(w, body_h, cols)

        if not self.items:
            if self.follower and not self.previous and not self.targets:
                states = ", ".join(f"{p.name} {p.status}" for p in self.follower.current()[:3])
                msg = f"Waiting for a pod of {self.follower.name} to start. " + (states or "None there yet.")
            elif self.hist.rows:
                msg = "No matching log events. Press x to clear filters."
            elif live:
                msg = "Waiting for log lines from oc logs..."
            else:
                msg = "No log events. Press ! for diagnostics, v for --previous, or Esc to go back."
            frame.append(one("  " + msg, "WARN"))

        frame += [[]] * max(0, h - footer_rows - len(frame))

        return frame + strip_rows + footer

    def _selected_rows(self, w: int, limit: int) -> list[list[tuple[str, str]]]:
        """Where the selected event comes from. What does not fit in a line goes on in the next one."""
        if not self.items:
            return []
        e = self.items[self.index]
        pod_style = self.pod_tags.get(e.src.partition("/")[0], ("", "white"))[1]
        rows: list[list[tuple[str, str]]] = [[(f" #{self.index + 1}/{len(self.items)} ", "tag")]]
        used = text_width(rows[0][0][0])
        for label, value, style in (
            ("", event_location(e), "white"),
            ("pod ", e.src, pod_style),
            ("trace ", e.trace, "accent"),
            ("biz ", e.fields.get("bizId"), "text"),
            ("auth ", e.fields.get("authId"), "text"),
        ):
            if not value:
                continue
            if used + len(label) + text_width(value) + 2 > w:
                if len(rows) == limit:
                    break
                rows.append([])
                used = 0
            value = elide_text(value, w - 2 - len(label), 22)
            rows[-1] += [(" " + label, "muted"), (value + " ", style)]
            used += len(label) + text_width(value) + 2
        return rows

    def _inspect_event(self, term: Terminal, raw: bool = False) -> str | None:
        """Full-screen event inspector (MDC fields, Root Cause, Stacktrace, pretty JSON)."""
        self.follow = False
        offset = 0
        cache_key = None
        rows: list[list[tuple[str, str]]] = []
        hits: list[int] = []
        notice = ""
        notice_exp = 0.0

        while True:
            e = self.items[self.index]
            w, h = term.size()
            body_h = max(1, h - 3)
            if cache_key != (e.num, w, raw):
                cache_key = (e.num, w, raw)
                rows = format_event_details(e, w, raw, self.filters)
                hits = [i for i, r in enumerate(rows) if any(st == "hit" for _, st in r)]
                offset = 0
            offset = max(0, min(offset, max(0, len(rows) - body_h)))
            frame: list[list[tuple[str, str]]] = [
                [
                    (" EVENT ", "tag"),
                    (f"  {self.index + 1}/{len(self.items)}  {'RAW' if raw else 'PARSED'}  ", "bar"),
                    (f"  lines {offset + 1}-{min(offset + body_h, len(rows))}/{len(rows)}  |  {e.src}", "dimbar"),
                    ("", "bar"),
                ],
                [(f" {e.level} ", e.level if e.level in INK else "bar"), ("  " + (e.cause or e.msg).split("\n")[0], "white")],
            ]
            frame.extend(rows[offset : offset + body_h])
            frame += [[]] * max(0, h - len(frame) - 1)
            foot = notice if (notice and time.monotonic() < notice_exp) else (
                " Esc back   r raw/pretty   n/N hit   Left/Right event   y copy   T traceId   t trace   i MDC   b mark"
            )
            frame.append(one(" " + foot, "pill" if (notice and time.monotonic() < notice_exp) else "bar"))
            term.draw(frame)

            k = term.key(0.25)
            if not k:
                continue
            if k in ("esc", "q", "enter"):
                return None
            if k in ("right", "left"):
                self.move(self.index + (1 if k == "right" else -1))
            elif k == "r":
                raw = not raw
            elif k in ("t", "i", "a", "/"):
                return k
            elif k == "y":
                try:
                    copy_to_clipboard(e.raw)
                    notice, notice_exp = f"Copied event ({e.lines} lines)", time.monotonic() + 3
                except ValueError as err:
                    notice, notice_exp = str(err), time.monotonic() + 4
            elif k == "T":
                if not e.trace:
                    notice, notice_exp = "No traceId on this event", time.monotonic() + 3
                else:
                    try:
                        copy_to_clipboard(e.trace)
                        notice, notice_exp = f"Copied traceId {e.trace}", time.monotonic() + 3
                    except ValueError as err:
                        notice, notice_exp = str(err), time.monotonic() + 4
            elif k == "b":
                e.mark = not e.mark
                self.changed = True
                notice, notice_exp = ("Bookmarked" if e.mark else "Bookmark removed"), time.monotonic() + 2
            elif k in ("n", "N"):
                if not hits:
                    notice, notice_exp = "No highlighted matches here (try r for raw)", time.monotonic() + 3
                elif k == "n":
                    offset = next((i for i in hits if i > offset), hits[0])
                else:
                    offset = next((i for i in reversed(hits) if i < offset), hits[-1])
            else:
                offset += {
                    "up": -1,
                    "down": 1,
                    "k": -1,
                    "j": 1,
                    "pgup": -body_h,
                    "pgdn": body_h,
                    "g": -len(rows),
                    "G": len(rows),
                }.get(k, 0)

    def _export_logs(self, term: Terminal) -> str:
        if not self.items:
            return "No filtered events to export."
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        slug = (self.ns or "local") + "-" + (self.source_label or "logs")
        slug = "".join(c if c.isalnum() or c in "-_" else "_" for c in slug)[:48]
        default_name = f"logscope-{slug}-{ts}.log"
        fname = prompt_input(
            term,
            f"Export {len(self.items)} filtered events",
            default_name,
            "Saves full events (including timestamps, MDC, and stack traces) as UTF-8",
        )
        if not fname:
            return ""
        multi = len({e.src for e in self.items}) > 1
        payload = "\n".join((f"[{e.src}] " if multi else "") + e.raw for e in self.items) + "\n"
        path, nbytes = export_to_file(fname, payload)
        return f"Exported {len(self.items)} events ({nbytes:,} bytes) -> {path}"

    def _full_log(self, term: Terminal, client: OcClient | DemoClient, e: Event | None) -> str:
        """`F`: everything oc has, on screen or as a file."""
        target = next((t for t in self.targets if e and source_name(t) == e.src), None if e else self.targets[0])
        rows: list[tuple[str, str]] = []
        if target and not (self.full and self.whole and not self.hist.evicted):
            rows.append(("Show it here, and go on with new lines", "show"))
        if target:
            rows.append(("Save it to a file, however long it is", "save"))
        if len(self.targets) > 1:
            count = len(self.targets)
            rows.append((f"Save the logs of {'both' if count == 2 else f'all {count}'} pods, one file for each", "all"))
        if not rows:
            return f"{e.src.partition('/')[0]} is gone, and its log with it."
        what = pick_list(
            term,
            f"Full log of {target[0]}" if target else "Full log",
            rows,
            hint="oc has only a pod's newest log file. Older lines may be in Kibana or Splunk.",
        )
        if what == "show":
            return self._open_full(client, target)
        return self._save_full(term, client, [target] if what == "save" else self.targets) if what else ""

    def _save_full(self, term: Terminal, client: OcClient | DemoClient, targets: list[tuple[str, str]]) -> str:
        """A file for each pod. Nothing else can be done meanwhile, but oc is as fast as it can be."""
        several = len(targets) > 1
        label = self.source_label if several else targets[0][0]
        name = "".join(c if c.isalnum() or c in "-_" else "_" for c in label) + ("-previous" if self.previous else "")
        path = prompt_input(
            term,
            f"Save {len(targets)} full logs to a new folder" if several else f"Save the full log of {label}",
            f"{name}-{time.strftime('%Y%m%d-%H%M%S')}" + ("" if several else ".log"),
            "Logs can hold passwords and personal data. Delete the file when you are done.",
            hint_style="WARN",
        )
        if not path:
            return ""
        if several:
            for folder in new_names(path):
                with contextlib.suppress(FileExistsError):
                    folder.mkdir()
                    break
        downloads: list[LogDownload] = []
        try:
            for pod, container in targets:
                file = str(folder / f"{pod}.log") if several else path
                downloads.append(client.save_log(self.ctx, self.ns, pod, container, file, previous=self.previous))
            self._show_progress(term, label, downloads)
        finally:  # also after an error: no oc may go on writing that nobody knows of
            for d in downloads:
                d.stop()
        saved = [d for d in downloads if d.result == WORKED]
        failed = [(pod, d) for (pod, _), d in zip(targets, downloads) if d.result == FAILED]
        where = str(folder if several else downloads[0].path)
        if several and not saved:
            with contextlib.suppress(OSError):  # not empty
                folder.rmdir()
        if len(saved) == len(downloads):
            return f"Saved {size_words(sum(d.size for d in saved))} -> {where}"
        result = f"{len(saved)} of {len(downloads)} logs are in {where}" if saved else "Nothing is complete" if failed else "Nothing is saved"
        if not failed:
            return f"Stopped. {result}"
        pod, first = failed[0]
        more = f"{len(failed)} failed, see :commands. " if len(failed) > 1 else ""
        kept = f" What had come is in {first.part.name}" if first.size else ""
        return f"{result}. {more}{pod}: {first.error}.{kept}"

    def _show_progress(self, term: Terminal, label: str, downloads: list[LogDownload]) -> None:
        begun = time.monotonic()
        while any(d.result == RUNNING for d in downloads):
            _, h = term.size()
            frame: list[list[tuple[str, str]]] = [[(" SAVING ", "pill"), (f"  Full log of {label}  ", "bar"), ("", "bar")], []]
            for d in downloads[: h - 5]:
                state = {RUNNING: "", WORKED: "done"}.get(d.result, d.result)
                frame.append([(f"  {size_words(d.size):>14}   ", "white"), (f"{state:<8}", result_style(d.result)), (d.path.name, "text")])
            total = f"{size_words(sum(d.size for d in downloads))} in {time.monotonic() - begun:.0f} s"
            frame += [[], [(f"  {total}   ", "accent"), ("Esc stops it and deletes what is not complete.", "muted")]]
            term.draw(frame + [[]] * (h - len(frame)))
            if term.key(0.2) == "esc":
                for d in downloads:
                    d.stop()

    def handle_key(
        self,
        k: str,
        term: Terminal,
        client: OcClient | DemoClient | None,
    ) -> tuple[str, str]:
        """Handle a keypress in LogView.

        Returns (action, notice) where action is '' | 'back' | 'quit'.
        """
        # Active inline search bar consumes keys first
        if self.search_bar is not None:
            res = self.search_bar.handle_key(k)
            if res == "changed":
                self.filters = self.filters.with_query(self.search_bar.value)
                self.changed = True
            elif res == "submit":
                q = self.search_bar.value.strip()
                self.search_bar = None
                if self.back and self.back[-1][0].query == q and self.back[-1][0].mode == self.filters.mode:
                    self.back.pop()
                self.filters = self.filters.with_query(q)
                self.follow = False
                self.changed = True
            elif res == "cancel":
                self.search_bar = None
                if self.back:
                    self.filters, self.selected, self.follow = self.back.pop()
                    self.changed = True
            return "", ""

        self.update()  # the last key may have changed the list, and it is not drawn after every key
        e = self.items[self.index] if self.items else None
        f = self.filters

        if k in ("/", "ctrl+f"):
            # Snapshot current filter to back stack so Esc cancels cleanly
            self.back = (self.back + [(self.filters, self.selected, self.follow)])[-25:]
            self.search_bar = InlineInput(
                "/",
                f.query,
                'logger:X line=85 trace:abc -DEBUG re:timeout\\d+  (Enter lock, Esc cancel)',
            )
            return "", ""

        if k == "esc":
            if self.back:
                self.filters, self.selected, self.follow = self.back.pop()
                self.changed = True
                return "", ""
            if f.query or f.mode != "ALL" or f.trace or f.group:
                self.select_filter(Filter(hide_noise=f.hide_noise, noise_patterns=f.noise_patterns), reset=True)
                return "", "Cleared filters (press Esc again to go back)"
            if self.came_from and client:
                return "", self._go_back(client)
            return "back", ""

        if k == "x":
            self.select_filter(Filter(hide_noise=False, noise_patterns=f.noise_patterns), reset=True)
            return "", "Cleared all filters"

        if k == "a":
            self.select_filter(Filter(hide_noise=f.hide_noise, noise_patterns=f.noise_patterns))
            self.top = max(0, self.index - term.size()[1] // 2)
            return "", "Showing surrounding context (Esc restores filter)"

        if k in ("e", "l", "B"):
            target_mode = {
                "e": "ISSUES",
                "B": "BOOKMARKS",
                "l": LOG_MODES[(LOG_MODES.index(f.mode) + 1) % len(LOG_MODES)],
            }[k]
            next_mode = "ALL" if (k in ("e", "B") and target_mode == f.mode) else target_mode
            self.select_filter(f.with_mode(next_mode))
            return "", f"Filter mode: {next_mode}"

        if k == "h":
            new_state = not f.hide_noise
            self.select_filter(f.with_noise(new_state))
            return "", ("Hiding health/noise logs" if new_state else "Showing all logs (noise included)")

        if k == "z":
            self.wrap = not self.wrap
            return "", ("Long messages are shown completely (z: one line each)" if self.wrap else "One line per event")

        if k == "m":
            self.merge_sort = not self.merge_sort
            self.changed = True
            return "", ("Chronological multi-pod sort ON" if self.merge_sort else "Receipt-order sort")

        if k == "d":
            issues = [(evt.reason(), evt.src.split("/")[0]) for evt in self.items if evt.issue]
            if not issues:
                return "", "No warnings, errors or exceptions in current view."
            groups = collections.Counter(reason for reason, _ in issues).most_common()
            hint = "   COUNT  ROOT CAUSE / NORMALIZED MESSAGE"
            rows = [(f"{cnt:5d}  {name}", name) for name, cnt in groups]
            if len(self.pod_tags) > 1:
                # One pod or all of them? That tells a broken pod from a broken app.
                pods_of = collections.defaultdict(set)
                for reason, pod in issues:
                    pods_of[reason].add(pod)
                spread = {
                    name: f"{len(pods)}/{len(self.pod_tags)}"
                    + (f" {self.pod_tags.get(*pods, ('?', ''))[0]}" if len(pods) == 1 else "")
                    for name, pods in pods_of.items()
                }
                wide = max(map(len, spread.values()))
                hint = f"   COUNT  {'PODS':<{wide}}  ROOT CAUSE / NORMALIZED MESSAGE"
                rows = [(f"{cnt:5d}  {spread[name]:<{wide}}  {name}", name) for name, cnt in groups]
            group = pick_list(term, "Issue Groups (Repeated Exceptions / Errors)", rows, hint=hint)
            if group is not None:
                mode = f.mode if f.mode != "ALL" else "ISSUES"
                self.select_filter(Filter(f.query, mode, f.trace, group, f.hide_noise, f.noise_patterns))
            return "", ""

        if k == "t" and e:
            if not e.trace:
                return "", "No traceId on this event. Press i to filter by another MDC field."
            self.select_filter(Filter(trace=e.trace, hide_noise=False, noise_patterns=f.noise_patterns))
            return "", f"Trace view: {e.trace} (chronological across loaded pods)"

        if k == "i" and e:
            fields = [(key, e.fields.get(key)) for key in MDC[1:] + ("app", "thread", "logger", "pod")]
            rows = [(f"{key:<10}  {val}", (key, val)) for key, val in fields if val]
            chosen = pick_list(term, "Filter by MDC / Field Value", rows, hint="Applies across entire log buffer")
            if chosen:
                key, val = chosen
                new_f = Filter(f"{key}={val}", hide_noise=f.hide_noise, noise_patterns=f.noise_patterns)
                self.select_filter(new_f)
            return "", ""

        if k in ("enter", "right", "r") and e:
            follow_up = self._inspect_event(term, raw=(k == "r"))
            if follow_up:
                return self.handle_key(follow_up, term, client)
            return "", ""

        if k == "b" and e:
            e.mark = not e.mark
            self.changed = True
            return "", ("Bookmarked" if e.mark else "Bookmark removed")

        if k in ("[", "]"):
            inc = 1 if k == "]" else -1
            for i in range(self.index + inc, len(self.items) if inc > 0 else -1, inc):
                if self.items[i].issue:
                    self.move(i)
                    return "", ""
            return "", "No further issues in this direction"

        if k in ("up", "down", "j", "k", "pgup", "pgdn", "home", "end", "g", "G"):
            page = max(1, self._page - 2)
            delta = {
                "up": -1,
                "down": 1,
                "k": -1,
                "j": 1,
                "pgup": -page,
                "pgdn": page,
                "home": -len(self.items),
                "end": len(self.items),
                "g": -len(self.items),
                "G": len(self.items),
            }[k]
            self.move(self.index + delta)
            if k in ("G", "end"):
                self.follow = True
            return "", ""

        if k == " ":
            if self.feed.active:
                self.paused = not self.paused
                self.follow = not self.paused
                self.changed = True
                return "", ("Paused live stream" if self.paused else "Resumed live stream")
            return "", "No live stream active."

        if k == "y" and e:
            copy_to_clipboard(e.raw)
            return "", f"Copied event ({e.lines} line(s))"

        if k == "T" and e:
            if not e.trace:
                return "", "No traceId in selected event"
            copy_to_clipboard(e.trace)
            return "", f"Copied traceId: {e.trace}"

        if k == "Y" and e:
            ans = prompt_input(
                term,
                f"Copy all {len(self.items)} filtered events?",
                "",
                "Type 'yes' to copy to clipboard (or use Ctrl+S / W to export file)",
            )
            if ans == "yes":
                multi = len({ev.src for ev in self.items}) > 1
                copy_to_clipboard("\n".join((f"[{ev.src}] " if multi else "") + ev.raw for ev in self.items))
                return "", f"Copied {len(self.items)} events to clipboard"
            return "", ""

        if k in ("ctrl+s", "W"):
            return "", self._export_logs(term)

        if k == "!":
            info_lines = [
                f"Source:   {self.source_label or '-'}   {'   '.join(text for text, _ in self.source_cells())}",
                f"Context:  {self.ctx or '-'}",
                f"Project:  {self.ns or '-'}",
                f"Here:     {len(self.hist.rows):,} events of at most {self.hist.limit:,}. Older ones dropped: {self.hist.evicted:,}. "
                f"Lines longer than {MAX_EVENT:,} characters, shown in parts: {self.hist.splits}",
                "",
                "=== TARGETS ===",
            ]
            for p, c in self.targets:
                info_lines.append("  " + (f"{p}/{c}" if c else p))
            if self.feed.errors:
                info_lines.extend(["", "=== DIAGNOSTICS / STDERR ==="] + list(self.feed.errors))
            show_text_viewer(term, "Source & Diagnostics", "\n".join(info_lines))
            return "", ""

        if self.local or client is None:
            if k in ("v", "f", "w", "c", "F"):
                return "", "Offline file mode — cluster stream controls disabled."
            return "", ""

        if k == "v" and self.targets:
            targets = None
            if self.follower:
                pods = [p for p in self.follower.current() if (p.has_logs if self.previous else self.follower.restarts(p))]
                if not pods:
                    return "", "No pod has crashed, so there is no earlier log."
                targets = [self.follower.source(p) for p in pods[:MAX_PODS]]
            self.reconnect(client, targets, previous=not self.previous)
            return "", ("Showing --previous crashed container logs" if self.previous else "Switched back to current logs")

        if k == "F" and self.targets:
            return "", self._full_log(term, client, e)

        if k == "f" and self.targets:
            self.reconnect(client)
            return "", "Reloaded log stream"

        if k == "w" and self.targets:
            win = prompt_input(
                term,
                "Log Time Window (--since)",
                self.since,
                "e.g. 30s, 15m, 2h or 1d. Leave it empty for the last lines only.",
            )
            if win is not None:
                self.since = duration(win)
                self.reconnect(client, full=False)
                return "", (f"Reading the last {self.since}" if self.since else f"Reading the last {self.tail} lines")
            return "", ""

        if k == "c" and self.targets:
            names = {pod for pod, _ in self.targets}
            known = self.follower.pods if self.follower else None
            pods = known or self.wait_for("Looking up the containers", lambda: client.list_pods(self.ctx, self.ns))
            if pods is None:
                return "", ""
            pods = [p for p in pods if p.name in names]
            containers = list(dict.fromkeys(c for p in pods for c in p.containers + p.init_containers))
            if len(containers) <= 1:
                return "", "There is only one container." if containers else "The pods are gone. Press Esc to go back."
            where = f"{len(pods)} pods" if len(pods) > 1 else pods[0].name
            picked = pick_list(term, f"Select Container ({where})", [(c, c) for c in containers])
            if picked:
                if self.follower:
                    self.follower.container = picked
                self.reconnect(client, [(p.name, picked) for p in pods if picked in p.containers + p.init_containers])
                return "", f"Switched to container {picked}"
            return "", ""

        return "", ""


# ==========================================================================
# Module: app.py
# ==========================================================================

TOO_OLD = "These rows are too old for that."
KEPT_ROWS = 5000  # each pod brings its whole JSON along, about 30 KB of memory


@dataclasses.dataclass
class ViewState:
    kind: str  # one of VIEW_NAMES, or any other resource type oc knows
    label: str = ""
    selector: str = ""
    obj_filter: str = ""
    query: str = ""
    cursor: int = 0
    top: int = 0
    marked: set[str] = dataclasses.field(default_factory=set)
    rows: list[Any] = dataclasses.field(default_factory=list)  # last known rows, for coming back
    rows_at: float = 0.0  # when oc gave them


class App:
    """k9s-style OpenShift TUI hosting resource tables and the Java LogView."""

    def __init__(self, term: Terminal, opts: Any) -> None:
        self.term = term
        self.opts = opts
        self.user_cfg = load_user_config(opts.config or None)
        self.local_file_mode = bool(opts.file)
        self.client: OcClient | DemoClient | None = (
            None if self.local_file_mode else (DemoClient() if opts.demo else OcClient())
        )
        self.pf_manager = PortForwardManager()

        self.ctx = ""
        self.ns = ""
        self.contexts: dict[str, ContextInfo] = {}  # by name, as `oc login` has stored them
        self.readonly = bool(opts.readonly or self.user_cfg.get("readonly", False))
        self.allow_prod_writes = bool(opts.allow_prod_writes)
        self.refresh_seconds = (
            float(opts.refresh)
            if opts.refresh >= 0
            else float(self.user_cfg.get("refresh_seconds", 5.0))
        )

        # Navigation stack
        self.view = ViewState("logs" if self.local_file_mode else (opts.view or "pods"))
        self.view_stack: list[ViewState] = []

        # LogView instance (reused across switches so active stream persists if desired)
        def tell(text: str) -> None:
            term.draw([[(" LOGSCOPE ", "tag"), (f"  {text}", "bar"), ("", "bar")]])

        init_hist = load_offline_history(opts, tell) if self.local_file_mode else None
        self.log_view = LogView(opts, self.user_cfg, local_mode=self.local_file_mode, initial_history=init_hist)

        # Inline input bars
        self.cmd_bar: InlineInput | None = None
        self.table_filter_bar: InlineInput | None = None

        # Async table data state. rows always hold items of self.view.kind: cells are read by kind.
        self.rows: list[Any] = []
        self._layout: tuple[list[Any], tuple[str, int], list[tuple[Column, int]]] | None = None
        self._pf_shown: list[tuple[Any, ...]] = []
        self._commands_shown = 0
        self.table_error = ""
        self.syncing = False
        self._fetch_token = 0
        self._fetch_lock = threading.Lock()
        self._pending_result: tuple[int, str, list[Any], str, float] | None = None
        self._last_refresh = 0.0
        self._known: dict[tuple[str, ...], tuple[list[Any], float]] = {}  # rows of earlier tables, to open them at once
        self.waiting = ""  # for what, while `_wait_for` does
        self.log_view.wait_for = self._wait_for

        # Transient toast notice
        self.notice = ""
        self.notice_expiry = 0.0

    @property
    def is_demo(self) -> bool:
        return bool(self.client and self.client.is_demo)

    @property
    def is_prod(self) -> bool:
        if self.local_file_mode or self.client is None:
            return False
        here = self.contexts.get(self.ctx)
        return is_prod_target(self.ctx, self.ns, self.user_cfg, f"{here.cluster} {here.server}" if here else "")

    @property
    def favorites(self) -> list[str]:
        return list(self.user_cfg.get("favorites") or [])

    def note(self, msg: str, secs: float = 4.0) -> None:
        self.notice = clean(str(msg))
        self.notice_expiry = time.monotonic() + secs

    def active_notice(self) -> str:
        return self.waiting or (self.notice if (self.notice and time.monotonic() < self.notice_expiry) else "")

    def _wait_for(self, what: str, job: Callable[[], Any], stoppable: bool = True) -> Any:
        """The answer of oc, without a frozen screen until it is here. None if Esc was pressed instead."""
        assert self.client is not None
        answer: list[Any] = []
        step = self.client.commands.step

        def work() -> None:
            with in_background(False, step):
                try:
                    answer.append(job())
                except Exception as err:
                    answer.append(err)

        begun, typed = time.monotonic(), []
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        worker.join(0.3)  # mostly it is here before one could read that it is not
        try:
            while worker.is_alive():
                self.waiting = f"{what}, {time.monotonic() - begun:.0f} s" + ("   Esc stops waiting" if stoppable else "")
                self.render()
                k = self.term.key()
                self._consume_fetch()  # of a refresh that was on its way: what is on screen is not older than it says
                if k == "esc" and stoppable:
                    return None
                if k and k != "esc":
                    typed.append(k)
        finally:
            self.waiting = ""
        self.term.queued += typed  # they were meant for what opens now
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]

    def _check_write_allowed(self, action_name: str) -> bool:
        if self.readonly:
            self.note(f"Blocked '{action_name}': Read-only mode is ON (press Ctrl+R to toggle).")
            return False
        if self.ctx not in self.contexts:  # never change a cluster without knowing which one it is
            with in_background():
                self._read_contexts()
        if self.is_prod and not self.allow_prod_writes:
            self.note(
                f"Blocked '{action_name}': {self.ns} on {split_context(self.ctx)[1]} is PROD. "
                "Start Logscope with --allow-prod-writes if you really mean it."
            )
            return False
        return True

    def _resolve_profile(self, env_name: str) -> tuple[str, str]:
        key = env_name.upper()
        prof = (self.user_cfg.get("profiles") or {}).get(key) or {}
        ns = os.environ.get(f"LOGSCOPE_{key}") or str(prof.get("namespace") or "")
        ctx = os.environ.get(f"LOGSCOPE_{key}_CONTEXT") or str(prof.get("context") or "")
        return ns, ctx

    def _read_contexts(self) -> dict[str, ContextInfo]:
        assert self.client is not None
        self.contexts = {c.name: c for c in self.client.list_contexts()}
        return self.contexts

    def start(self) -> bool:
        if self.local_file_mode:
            self.view = ViewState("logs", label="local file")
            return True

        assert self.client is not None
        self.term.draw(
            [
                [(" LOGSCOPE ", "tag"), ("  Connecting to OpenShift...  ", "bar"), ("", "bar")],
                one("  Checking active oc context & project...", "accent"),
            ]
        )
        self.ctx, self.ns = self.opts.context or "", self.opts.namespace or ""
        if self.opts.env:
            self.ns, self.ctx = self._resolve_profile(self.opts.env)
        if self.ns:
            validate_name(self.ns, "namespace")
        # oc knows the current context and project, so the first table need not wait for their names. These two
        # tables load again by themselves, should somebody change the project in this very moment.
        early = self.view.kind in ("pods", "deployments") and not self.opts.pod and not (self.opts.env and not self.ns)
        if early:
            self.trigger_refresh(clear_rows=True)
        with in_background():
            self._read_contexts()
        here = self.contexts.get(self.ctx) if self.ctx else next((c for c in self.contexts.values() if c.current), None)
        if here is None and self.ctx:
            raise ValueError(f"There is no context '{self.ctx}'. This shows all of them: oc config get-contexts")
        if here is None:
            raise ValueError("No active oc context. Run 'oc login' first.")
        self.ctx = here.name
        if self.opts.env and not self.ns:
            hint = f"Context {self.ctx} | Save permanently in ~/.logscope.json"
            ans = prompt_input(self.term, f"{self.opts.env} namespace", "", hint)
            if not ans:
                return False
            self.ns = validate_name(ans, "namespace")
        self.ns = self.ns or here.namespace

        if self.is_demo and not self.favorites:
            self.user_cfg["favorites"] = ["payments-sit", "payments-uat", "payments-prod"]

        # Direct --pod mode opens LogView immediately
        if self.opts.pod:
            targets = [(p, self.opts.container or "") for p in self.opts.pod]
            self.view = ViewState("logs", label=", ".join(self.opts.pod))
            self.log_view.connect(
                self.client,
                self.ctx,
                self.ns,
                targets,
                previous=self.opts.previous,
                source_label=", ".join(self.opts.pod),
            )
            return True

        # --demo --view logs opens demo logs directly
        if self.view.kind == "logs":
            pods = self.client.list_pods(self.ctx, self.ns)
            if pods:
                targets = [(pods[0].name, pods[0].containers[0] if pods[0].containers else "")]
                self.log_view.connect(
                    self.client, self.ctx, self.ns, targets, previous=self.opts.previous, source_label=pods[0].name
                )
            return True

        if self.is_demo:
            self.note(
                "DEMO CLUSTER ready: Enter opens the logs of a pod, :dp shows deployments (R restarts one), "
                ":types shows everything else.",
                secs=7.0,
            )
        if not early:
            self.trigger_refresh(clear_rows=True)
        return True

    def push_view(self, new_view: ViewState) -> None:
        for row in self.rows:
            if isinstance(row, SecretValue):
                row.shown = False  # a password must not be on screen again just by going back
        self.view.rows = self.rows
        self.view_stack = (self.view_stack + [self.view])[-16:]
        self.view = new_view
        self.table_filter_bar = None
        if new_view.rows:  # they came with the table before, like the values of a secret
            self.rows, self.table_error, self.syncing = new_view.rows, "", False
            new_view.rows_at = self.view_stack[-1].rows_at
            self._fetch_token += 1
        elif new_view.kind != "logs":
            self.trigger_refresh(clear_rows=True)

    def pop_view(self, by_itself: bool = False) -> bool:
        """Pop breadcrumb stack. Returns False if already at root."""
        if not self.view_stack:
            return False
        self.view = self.view_stack.pop()
        self.table_filter_bar = None
        if self.view.kind != "logs":
            self.rows = self.view.rows  # its own last rows: Esc is instant even when oc is slow
            self.table_error = ""
            self.trigger_refresh(clear_rows=False, by_itself=by_itself)
        return True

    def switch_root_view(self, kind: str, *, label: str = "", selector: str = "", obj_filter: str = "") -> None:
        if kind == "logs":
            if not self.log_view.targets and not self.log_view.local and not self.log_view.follower:
                self.note("No active log stream yet — press Enter or l on a Pod/Deployment.")
                return
            if self.view.kind != "logs":
                self.push_view(ViewState("logs", label=self.log_view.source_label))
            return
        if self.view.kind != kind or self.view.selector != selector or self.view.obj_filter != obj_filter:
            self.push_view(ViewState(kind, label=label, selector=selector, obj_filter=obj_filter))
        else:
            self.trigger_refresh(clear_rows=False)

    def trigger_refresh(self, clear_rows: bool = False, by_itself: bool = False) -> None:
        if self.local_file_mode or self.client is None or self.view.kind == "logs":
            return
        if self.view.kind in ("portforwards", "commands"):  # known here, no need to ask oc
            commands = self.view.kind == "commands"
            self._replace_rows(self.client.commands.newest_first() if commands else list(self.pf_manager.entries))
            self.table_error = ""
            self.syncing = False
            self._last_refresh = time.monotonic()
            return

        if clear_rows:
            self.rows, self.view.rows_at = self._known.get(self._table_name(), ([], 0.0))
            self.table_error = ""
        self._fetch_token += 1
        token = self._fetch_token
        self.syncing = True
        self._last_refresh = time.monotonic()

        kind = self.view.kind
        ctx = self.ctx
        ns = self.ns
        selector = self.view.selector
        obj_filter = self.view.obj_filter
        client = self.client
        step = client.commands.step

        def worker() -> None:
            with in_background(by_itself, step):
                fetch()

        def fetch() -> None:
            try:
                if kind == "pods":
                    data: list[Any] = client.list_pods(ctx, ns, selector)
                elif kind == "deployments":
                    data = client.list_deployments(ctx, ns)
                elif kind == "configmaps":
                    data = client.list_configmaps(ctx, ns)
                elif kind == "secrets":
                    data = client.list_secrets(ctx, ns)
                elif kind == "secret values":
                    data = [v for s in client.list_secrets(ctx, ns) if s.name == obj_filter for v in s.values()]
                elif kind == "events":
                    data = client.list_events(ctx, ns, obj_filter)
                elif kind == "routes":
                    data = client.list_routes(ctx, ns)
                elif kind == "services":
                    data = client.list_services(ctx, ns)
                elif kind == "projects":
                    data = client.list_projects(ctx)
                elif kind == "contexts":
                    data = client.list_contexts()
                elif kind == "types":
                    data = client.list_types(ctx)
                elif kind == "top":
                    data = client.top_pods(ctx, ns)
                else:
                    data = client.list_any(ctx, ns, kind)
                err = ""
            except Exception as exc:
                data = []
                err = clean(str(exc))
            with self._fetch_lock:
                # A slow, outdated fetch must not replace a newer result nobody has read yet.
                if token == self._fetch_token:
                    self._pending_result = (token, kind, data, err, time.monotonic())

        threading.Thread(target=worker, daemon=True).start()

    def _consume_fetch(self) -> bool:
        with self._fetch_lock:
            res = self._pending_result
            self._pending_result = None
        if res is None:
            return False
        token, kind, data, err, at = res
        if token != self._fetch_token or kind != self.view.kind:
            return False
        self.syncing = False
        if self.notice.startswith(TOO_OLD):
            self.notice = ""  # not any more
        if "resource type" in err and kind not in TABLE_COLUMNS and self.view_stack:
            self.pop_view(by_itself=True)
            self.note(f"There is no type '{kind}' here. Type :types to see them all.")
            return True
        self.table_error = err
        if not err:
            self._replace_rows(data)
            self.view.rows_at = at  # not now: they may have waited behind an open text for minutes
            if kind not in ("secrets", "secret values"):  # passwords stay in memory only while one can go back to them
                self._known.pop(self._table_name(), None)
                self._known[self._table_name()] = data, at
            while len(self._known) > 1 and sum(len(rows) for rows, _ in self._known.values()) > KEPT_ROWS:
                del self._known[next(iter(self._known))]  # the one that was loaded the longest time ago
        return True

    def _table_name(self) -> tuple[str, ...]:
        return self.ctx, self.ns, self.view.kind, self.view.selector, self.view.obj_filter

    @property
    def old_rows(self) -> str:
        """How old the rows are, if they are from an earlier visit or oc does not answer. Otherwise empty."""
        age = time.monotonic() - self.view.rows_at
        usual = self.refresh_seconds + 10  # as old as rows get between two refreshes, also when oc is slow for once
        return age_words(int(age)) if self.rows and (self.syncing or self.table_error) and age > usual else ""

    def _too_old_to_change(self) -> bool:
        """Restart and delete only what is known to be there now."""
        old = bool(self.old_rows)
        if old:
            self.note(f"{TOO_OLD} " + ("Try again when the new ones are here." if self.syncing else "Press r to load new ones first."))
        return old

    def _replace_rows(self, data: list[Any]) -> None:
        """Swap in fresh rows and keep the cursor on the same object, not the same line number."""
        shown, cursor = self._filtered_rows(), self.view.cursor
        # New events arrive on top: a cursor resting there keeps showing the newest one.
        pinned = self.view.kind in ("events", "commands") and cursor == 0
        anchor = row_key(shown[cursor]) if cursor < len(shown) and not pinned else None
        self.rows = data
        if anchor is None:
            return
        for i, item in enumerate(self._filtered_rows()):
            if row_key(item) == anchor:
                if self.view.top:
                    self.view.top = max(0, self.view.top + i - cursor)
                self.view.cursor = i
                return

    def _filtered_rows(self) -> list[Any]:
        q = self.view.query.strip().casefold()
        if not q:
            return self.rows
        tokens = q.split()
        out: list[Any] = []

        def found(term: str, item: Any, hay: str) -> bool:
            if isinstance(item, CommandRecord) and term in ("you", "auto"):
                return term == item.by  # not "You must be logged in" from oc
            return term in hay

        for item in self.rows:
            hay = self._row_search_text(item).casefold()
            if all(not found(t[1:], item, hay) if t.startswith("-") and len(t) > 1 else found(t, item, hay) for t in tokens):
                out.append(item)
        return out

    def _row_search_text(self, item: Any) -> str:
        if isinstance(item, PodInfo):
            return f"{item.name} {item.status} {item.ready} {item.ip} {item.node} {item.last_reason} {' '.join(item.containers)}"
        if isinstance(item, DeploymentInfo):
            return f"{item.name} {item.ready} {item.traffic} {' '.join(item.images)} {item.selector_expr}"
        if isinstance(item, ConfigMapInfo):
            return f"{item.name} {' '.join(item.keys)}"
        if isinstance(item, SecretInfo):
            return f"{item.name} {item.secret_type} {' '.join(item.keys)}"
        if isinstance(item, SecretValue):
            return f"{item.name} {item.what} {item.warning}"  # not the value: a hit would give it away
        if isinstance(item, EventInfo):
            return f"{item.event_type} {item.reason} {item.obj} {item.message}"
        if isinstance(item, RouteInfo):
            return f"{item.name} {item.host} {item.path} {item.service} {item.tls}"
        if isinstance(item, ServiceInfo):
            return f"{item.name} {item.svc_type} {item.cluster_ip} {item.ports} {item.selector}"
        if isinstance(item, ProjectInfo):
            return f"{item.name} {item.display_name} {item.status}"
        if isinstance(item, ContextInfo):
            return f"{item.name} {item.cluster} {item.namespace}"
        if isinstance(item, CommandRecord):
            return f"{item.clock} {item.result} {item.by} {item.brief} {item.error}"
        if isinstance(item, PortForwardEntry):
            return f"{item.entry_id} {item.status} {item.target} {item.local_port} {item.remote_port} {item.ns} {item.message}"
        return " ".join(item.cells.values())

    def _view_shortcuts(self) -> list[tuple[str, str]]:
        k = self.view.kind
        common = [("/", "Filter"), (":", "Menu"), ("r", "Refresh"), ("?", "Help")]
        if k not in VIEW_NOTES:
            common.insert(0, ("x", "Explain"))
        if k == "pods":
            return [
                ("Enter/l", "Logs"),
                ("p", "PrevLog"),
                ("Tab", "Multi"),
                ("d", "Describe"),
                ("y", "YAML"),
                ("v", "Env/Spec"),
                ("e", "Events"),
                ("s", "Shell"),
                ("F", "PortFwd"),
                ("Ctrl+D", "Delete"),
            ] + common
        if k == "deployments":
            return [
                ("Enter", "Pods"),
                ("l", "AllLogs"),
                ("p", "PrevLog"),
                ("R", "Restart+Watch"),
                ("d", "Describe"),
                ("y", "YAML"),
                ("v", "Env/Spec"),
                ("e", "Events"),
            ] + common
        if k == "configmaps":
            return [("Enter", "Inspect"), ("d", "Describe"), ("y", "YAML")] + common
        if k == "secrets":
            return [("Enter", "Values"), ("d", "Describe"), ("y", "YAML")] + common
        if k == "secret values":
            return [("x", "Show/Hide"), ("y", "Copy"), ("Ctrl+S", "SaveFile"), ("Enter", "Open")] + common
        if k == "events":
            return [("Enter", "Detail")] + common
        if k == "routes":
            return [("Enter", "Detail"), ("c", "CopyURL"), ("d", "Describe"), ("y", "YAML")] + common
        if k == "services":
            return [("Enter", "Detail"), ("F", "PortFwd"), ("d", "Describe"), ("y", "YAML")] + common
        if k == "projects":
            return [("Enter", "Switch"), ("a", "Pin 1-9")] + common
        if k == "contexts":
            return [("Enter", "Switch")] + common
        if k == "portforwards":
            return [("Enter", "Detail"), ("Ctrl+D", "Stop")] + common
        if k == "commands":
            return [("Enter", "Detail"), ("y", "Copy")] + common
        if k == "types":
            return [("Enter", "Open"), ("x", "Explain")] + common
        first = [("Enter/l", "Logs"), ("p", "PrevLog"), ("d", "Describe")] if k == "top" else [("Enter", "Describe")]
        return first + [("y", "YAML"), ("e", "Events")] + common

    def _table_layout(self, tc: TableContext, w: int) -> list[tuple[Column, int]]:
        """Column widths, measured over all rows so columns stay put while scrolling and filtering."""
        shape = (self.view.kind, w)
        if self._layout is None or self._layout[0] is not self.rows or self._layout[1] != shape:
            columns = layout_columns(columns_for(self.view.kind, self.rows), self.rows, tc, w - LEAD_WIDTH)
            self._layout = (self.rows, shape, columns)
        return self._layout[2]

    def render(self) -> None:
        if self.view.kind == "logs":
            frame = self.log_view.render(
                self.term,
                is_demo=self.is_demo,
                is_prod=self.is_prod,
                readonly=self.readonly,
                pf_count=self.pf_manager.active_count(),
                cmd_bar=self.cmd_bar,
                notice=self.active_notice(),
                command_line=self._command_line(),
            )
            self._draw(frame)
            return

        w, h = self.term.size()
        if w < 52 or h < 12:
            self.term.draw([one("Enlarge terminal to at least 54 x 12. Press q to quit.", "WARN")])
            return

        filtered = self._filtered_rows()
        if filtered:
            self.view.cursor = max(0, min(self.view.cursor, len(filtered) - 1))
        else:
            self.view.cursor = 0
        old = self.old_rows

        crumb_parts = [v.kind for v in self.view_stack[-2:]] + [
            self.view.kind + (f"({self.view.label})" if self.view.label else "")
        ]
        breadcrumb = " > ".join(crumb_parts)
        right_extra = [(f" {len(self.view.marked)} marked ", "pill")] if self.view.marked else []
        if self.view.kind == "secret values" and any(v.shown for v in self.rows):
            right_extra.append((" SECRET VISIBLE ", "prod_badge" if self.is_prod else "prod_tag"))
        count = f"{len(filtered)}/{len(self.rows)}"
        right_extra.append((f"  {count} items " if w >= 90 else f" {count} ", "dimbar"))
        # Constant width, so nothing shifts when the auto-refresh blinks every few seconds.
        right_extra.append((" sync " if self.syncing else "      ", "bar_muted"))

        frame = render_k9s_header(
            w,
            h,
            self.ctx,
            self.ns,
            breadcrumb,
            self._view_shortcuts(),
            is_demo=self.is_demo,
            is_prod=self.is_prod,
            readonly=self.readonly,
            pf_count=self.pf_manager.active_count(),
            favorites=self.favorites,
            right_extra=right_extra,
        )

        # Inline command / filter / status strip
        if self.cmd_bar is not None:
            frame.append(self.cmd_bar.render(w))
        elif self.table_filter_bar is not None:
            frame.append(self.table_filter_bar.render(w))
        else:
            query = self.view.query
            scope_txt = ""
            if self.view.selector:
                scope_txt = f"   selector: {self.view.selector}"
            elif self.view.obj_filter.startswith("Deployment/"):
                scope_txt = f"   {self.view.obj_filter.partition('/')[2]} and its pods"
            elif self.view.kind == "events" and self.view.obj_filter:
                scope_txt = f"   object: {self.view.obj_filter}"
            about = "" if query or scope_txt else VIEW_NOTES.get(self.view.kind) or type_note(self.view.kind)
            strip = [(" / ", "tag"), (f" /{query}" if query else " no filter", "white" if query else "muted")]
            if old:
                more = "New ones could not be loaded." if self.table_error else "Loading new ones..."
                strip.append((f"   These rows are {old} old. {more}", "WARN"))
            else:
                strip += [(scope_txt, "accent"), (f"   {self.view.kind}: {about}" if about else "", "muted")]
            frame.append(strip)

        tc = TableContext(self.ctx, self.ns, tuple(self.favorites))
        layout = self._table_layout(tc, w)
        frame.append(table_header(layout))

        notice = self.active_notice()
        if notice:
            footer = message_rows(notice, "WARN", w)
        elif self.table_error and filtered:
            footer = message_rows("! " + self.table_error, "ERROR", w)
        else:
            keys = ["Enter open", "Esc back", ": all views", "? help", "Q quit", ":dp :po :cm :sec :ev :rt :svc :ns :ctx :top :types"]
            footer = [one("  " + fit_words(keys, w - 2), "muted")]
        footer += [] if self.view.kind == "commands" else self._command_line()
        body_h = max(1, h - len(frame) - len(footer))
        self.view.top = max(0, min(self.view.top, max(0, len(filtered) - body_h)))
        if not (self.view.top <= self.view.cursor < self.view.top + body_h):
            self.view.top = max(0, min(self.view.cursor - body_h // 2, max(0, len(filtered) - body_h)))

        for idx in range(self.view.top, min(len(filtered), self.view.top + body_h)):
            item = filtered[idx]
            active, marked = idx == self.view.cursor, row_key(item) in self.view.marked
            frame.append(table_row(item, layout, tc, active=active, marked=marked, pointer=self.term.pointer, old=bool(old)))

        if not filtered:
            if self.table_error:
                if "forbidden" in self.table_error.lower():
                    frame.append(one(f"  Your login is not allowed to list {self.view.kind} here.", "WARN"))
                frame += message_rows(self.table_error, "ERROR", w, limit=6)
            elif self.syncing:
                frame.append(one(f"  Loading {self.view.kind} from {self.ns} on {split_context(self.ctx)[1]}...", "accent"))
            elif self.rows:
                frame.append(one("  No items match filter. Press Esc to clear filter.", "WARN"))
            elif self.view.kind == "secret values":
                frame.append(one(f"  There is nothing in the secret {self.view.label}.", "muted"))
            else:
                frame.append(one(f"  No {self.view.kind} found in {self.ns}.", "muted"))

        frame += [[]] * max(0, h - len(footer) - len(frame))
        self._draw(frame + footer)

    def _command_line(self) -> list[list[tuple[str, str]]]:
        """The oc command behind the last key, if the window has room to spare."""
        w, h = self.term.size()
        records = self.client.commands.last_step() if self.client and h >= 20 else []
        return command_rows(records, w) if records else []

    def _draw(self, frame: list[list[tuple[str, str]]]) -> None:
        """Put the frame on the screen, with the ':' menu hanging below its input line."""
        w, h = self.term.size()
        if self.cmd_bar is not None and len(frame) > 1:
            top = 1 + next(i for i, row in enumerate(frame) if row[:1] == [self.cmd_bar.badge])
            menu = self.cmd_bar.menu_rows(w, h - top - 1)
            frame[top : top + len(menu)] = menu
        self.term.draw(frame)

    def _run_command(self, raw: str) -> bool:
        """Execute a ':command' string. Returns True if app should quit."""
        cmd, arg = resolve_command(raw)
        if not cmd:
            return False
        if cmd == "quit":
            return True
        if cmd == "help":
            show_text_viewer(self.term, "Logscope Keyboard Guide", GLOBAL_HELP, syntax="help")
            return False
        if cmd == "readonly":
            self.readonly = not self.readonly
            self.note("Read-only safety mode ON" if self.readonly else "Read-only mode OFF (PROD still protected)")
            return False
        if cmd == "since":
            if self.local_file_mode:
                self.note("--since is only available for cluster log streams.")
                return False
            self.log_view.since = duration(arg)
            if self.log_view.targets and self.client:  # also from a table: the log must be what it says it is
                self.log_view.reconnect(self.client, full=False)
            self.note(f"Log time window set to --since={self.log_view.since or '(off -> --tail)'}")
            return False
        if cmd == "projects" and arg:
            if self.local_file_mode:
                self.note("Offline file mode cannot switch cluster namespaces.")
                return False
            self.ns = validate_name(arg, "namespace")
            self.view_stack.clear()
            self.view = ViewState("pods")
            self.trigger_refresh(clear_rows=True)
            self.note(f"Switched project -> {self.ns}")
            return False
        if cmd == "contexts" and arg:
            if self.local_file_mode or self.client is None:
                self.note("Offline file mode cannot switch contexts.")
                return False
            if self._wait_for("Reading the contexts of oc", self._read_contexts) is None:
                return False
            if arg not in self.contexts:
                raise ValueError(f"There is no context '{arg}'. :ctx shows all of them.")
            self.ctx, self.ns = arg, self.contexts[arg].namespace
            self.view_stack.clear()
            self.view = ViewState("pods")
            self.trigger_refresh(clear_rows=True)
            self.note(f"Switched context -> {self.ctx} ({self.ns})")
            return False
        if self.local_file_mode and cmd != "logs":
            self.note("Offline --file mode only supports Log view.")
        elif NAME_RE.fullmatch(cmd):
            self.switch_root_view(cmd)  # one of our own views, or any type oc knows
        else:
            self.note(f"Unknown command ':{raw}'. Type :types to see what there is, or press ? for help.")
        return False

    def _open_pods_logs(self, pods: list[PodInfo], previous: bool = False) -> None:
        if not pods or self.client is None:
            self.note("No pods to stream logs from.")
            return
        targets: list[tuple[str, str]] = []
        if len(pods) == 1:
            p = pods[0]
            ctrs = p.containers + p.init_containers
            ctr = ""
            if len(ctrs) > 1:
                picked = pick_list(
                    self.term,
                    f"Container for {p.name}",
                    [(c, c) for c in ctrs],
                    hint="Enter selects container (Esc cancels)",
                )
                if picked is None:
                    return
                ctr = picked
            elif ctrs:
                ctr = ctrs[0]
            targets.append((p.name, ctr))
        else:
            for p in pods[:MAX_PODS]:
                targets.append((p.name, p.containers[0] if p.containers else ""))
        label = targets[0][0] if len(targets) == 1 else f"{len(targets)} pods"
        self.log_view.connect(self.client, self.ctx, self.ns, targets, previous=previous, source_label=label)
        self.push_view(ViewState("logs", label=label))

    def _open_deployment_logs(
        self, item: DeploymentInfo, pods: list[PodInfo], previous: bool = False, restart: bool = False
    ) -> None:
        """One log of all pods. It keeps up with the deployment: new pods join, those that are gone leave."""
        assert self.client is not None
        label = f"deploy/{item.name}"
        look_again = max(10.0, self.refresh_seconds) if self.refresh_seconds and not self.opts.snapshot else 0.0
        follower = PodFollower(item, pods, look_again, restart)
        # During a restart the new pods join one by one. oc has an earlier log only of pods that crashed.
        wanted = [p for p in pods if follower.restarts(p)] if previous else [p for p in follower.current() if p.has_logs]
        self.log_view.connect(
            self.client,
            self.ctx,
            self.ns,
            [follower.source(p) for p in wanted[:MAX_PODS]],
            previous=previous,
            source_label=label,
            follower=follower,
        )
        self.push_view(ViewState("logs", label=label))
        if len(wanted) > MAX_PODS:
            self.note(f"{item.name} has {len(wanted)} pods. This is the log of {MAX_PODS}, those with trouble first.", secs=8.0)

    def _open_describe_or_yaml(self, mode: str, item: Any) -> None:
        if self.client is None:
            return
        kind_map = {
            "pods": "pod",
            "deployments": "deployment",
            "configmaps": "configmap",
            "secrets": "secret",
            "routes": "route",
            "services": "service",
            "top": "pod",
        }
        # A general table is named after its type; the own views without an entry above have no object to show.
        res_kind = kind_map.get(self.view.kind) or ("" if self.view.kind in TABLE_COLUMNS else self.view.kind)
        if not res_kind or not hasattr(item, "name"):
            self.note(f"{mode.upper()} is not available for {self.view.kind}.")
            return
        name = item.name
        ask, title, options = {
            "describe": (self.client.describe, "Describe", {"default_filename": f"{name}-describe.txt"}),
            "yaml": (self.client.get_yaml, "YAML", {"default_filename": f"{name}.yaml", "syntax": "yaml"}),
            "env": (self.client.get_env_spec, "Env & Spec", {"default_filename": f"{name}-env.txt"}),
        }[mode]
        txt = self._wait_for(f"{title} {res_kind}/{name}", lambda: ask(self.ctx, self.ns, res_kind, name))
        if txt is None:
            return
        hidden = hide_secret_values(txt) if res_kind.partition(".")[0] in ("secret", "secrets") else txt
        self._show_text(f"{title} {res_kind}/{name}", hidden, txt, **options)

    def _show_text(self, title: str, text: str, other: str, **options: Any) -> None:
        """Text viewer; x switches between `text` and `other`, one of which has the values hidden."""
        if other != text:
            versions = itertools.cycle((other, text))
            options.update(toggle_label="show/hide values", on_toggle=lambda: next(versions))
        show_text_viewer(self.term, title, text, **options)

    def _handle_secret_value_key(self, k: str, item: SecretValue) -> bool:
        """The keys for one value of a secret. False for those that do the same in every table."""
        if k == "x" and item.one_line:
            item.shown = not item.shown
        elif k == "x" and item.text is None:
            self.note(f"{item.name} is a {item.what}, not text. Ctrl+S saves it.")
        elif k in ("x", "enter"):
            shown = item.shown or k == "x"
            self._show_text(
                f"Secret {self.view.label} / {item.name}",
                *(secret_value_text(item, s) for s in (shown, not shown)),
                on_copy=lambda: self._copy_secret_value(item),
                on_save=lambda: self._save_secret_value(item),
            )
        elif k == "y":
            self.note(self._copy_secret_value(item))
        elif k == "ctrl+s":
            self.note(self._save_secret_value(item), secs=8.0)
        else:
            return False
        return True

    def _copy_secret_value(self, item: SecretValue) -> str:
        if item.text is None:
            return f"{item.name} is a {item.what}, so it cannot be pasted. Ctrl+S saves it."
        value = item.text.rstrip("\r\n") if item.one_line else item.text
        copy_to_clipboard(value)
        rest = ", without the line break at its end" if value != item.text else ""
        return f"Copied {item.name} ({len(value)} characters{rest})."

    def _save_secret_value(self, item: SecretValue) -> str:
        name = f"{self.view.label}-{item.name.lstrip('.')}"
        ending = "" if "." in item.name or item.text is None else ".txt"
        warning = "The file is not protected: delete it when you are done."
        path = prompt_input(self.term, f"Save {item.name} to a file", name + ending, warning, hint_style="WARN")
        if not path:
            return ""
        saved, size = export_to_file(path, item.raw)
        return f"Saved {size} bytes -> {saved}"

    def _copy_command(self, item: CommandRecord) -> str:
        copy_to_clipboard(item.text())
        return f"Copied. {item.warning or 'Paste it into PowerShell to run it there.'}"

    def _open_explain(self, item: Any) -> None:
        """What is this? Our own words first, then the official text from the cluster."""
        kind = self.view.kind
        if kind == "types" and item is not None:
            kind = item.name
        if self.client is None or kind in VIEW_NOTES:
            self.note(VIEW_NOTES.get(kind, ""))
            return
        try:
            official = self._wait_for(f"What is this? {kind}", lambda: self.client.explain(self.ctx, kind))
        except ValueError as err:
            official = str(err)
        if official is None:
            return
        note = type_note(kind)
        text = (f"=== IN SHORT ===\n{note}.\n\n" if note else "") + f"=== FROM THE CLUSTER ===\n{official}"
        show_text_viewer(self.term, f"What is this? {kind}", text, default_filename=f"{kind}-explained.txt")

    def _start_port_forward(self, item: Any) -> None:
        if self.client is None:
            return
        if isinstance(item, PodInfo):
            target = item.name
            default_port = item.ports[0] if item.ports else 8080
        elif isinstance(item, ServiceInfo):
            target = f"svc/{item.name}"
            default_port = item.port_nums[0] if item.port_nums else 8080
        else:
            self.note("Port-Forward works on Pods or Services.")
            return
        spec = prompt_input(
            self.term,
            f"Port-Forward {target}",
            f"{default_port}:{default_port}",
            "Format: localPort:remotePort (e.g. 18080:8080). Manage active tunnels in :pf",
        )
        if not spec:
            return
        if ":" in spec:
            l_str, r_str = spec.split(":", 1)
        else:
            l_str = r_str = spec
        try:
            lp, rp = int(l_str.strip()), int(r_str.strip())
            if not (1 <= lp <= 65535 and 1 <= rp <= 65535):
                raise ValueError
        except ValueError:
            self.note("Invalid port mapping. Expected e.g. 8080:8080 or 18080:8080.")
            return
        entry = self.pf_manager.start(self.client, self.ctx, self.ns, target, lp, rp)
        self.note(f"Port-Forward #{entry.entry_id} started: 127.0.0.1:{lp} -> {target}:{rp} (:pf to manage)")

    def _handle_table_key(self, k: str) -> bool:
        """Handle keys in any k9s resource table. Returns True to quit."""
        # Active inline table filter bar
        if self.table_filter_bar is not None:
            res = self.table_filter_bar.handle_key(k)
            if res == "changed":
                self.view.query = self.table_filter_bar.value
                self.view.cursor = 0
            elif res == "submit":
                self.view.query = self.table_filter_bar.value
                self.table_filter_bar = None
            elif res == "cancel":
                self.table_filter_bar = None
            return False

        filtered = self._filtered_rows()
        # A command or tunnel can end between two keys and then no longer match the filter.
        self.view.cursor = max(0, min(self.view.cursor, len(filtered) - 1))
        item = filtered[self.view.cursor] if filtered else None

        if k in ("/", "ctrl+f"):
            self.table_filter_bar = InlineInput("/", self.view.query, "Space-separated terms, -exclude   Enter lock   Esc done")
            return False

        if k == "esc":
            if self.view.query:
                self.view.query = ""
                self.view.cursor = 0
                return False
            if self.view.marked:
                self.view.marked.clear()
                return False
            self.pop_view()
            return False

        if k == "q":
            if not self.pop_view():
                return True
            return False

        if k == "r":
            self.trigger_refresh(clear_rows=False)
            self.note(f"Refreshing {self.view.kind}...")
            return False

        # Quick-switch favorite namespace 1..9
        if len(k) == 1 and "1" <= k <= "9" and not self.local_file_mode:
            idx = int(k) - 1
            if idx < len(self.favorites):
                self.ns = self.favorites[idx]
                self.view_stack.clear()
                kind = {"projects": "pods", "contexts": "pods", "commands": "pods", "secret values": "secrets"}.get(self.view.kind)
                self.view = ViewState(kind or self.view.kind)
                self.trigger_refresh(clear_rows=True)
                self.note(f"Switched project [{k}] -> {self.ns}")
            else:
                self.note(f"Favorite slot {k} empty. Press :ns then 'a' on a project to pin it.")
            return False

        if isinstance(item, SecretValue) and self._handle_secret_value_key(k, item):
            return False

        if isinstance(item, CommandRecord) and k in ("enter", "y"):
            if k == "y":
                self.note(self._copy_command(item), secs=8.0)
            else:
                show_text_viewer(
                    self.term,
                    f"Command {item.clock}",
                    command_details(item),
                    default_filename="oc-command.txt",
                    on_copy=lambda: self._copy_command(item),
                )
            return False

        if k == "x":
            self._open_explain(item)
            return False

        # Navigation
        if k in ("up", "down", "j", "k", "pgup", "pgdn", "home", "end", "g", "G"):
            body_h = max(1, self.term.size()[1] - 8)
            delta = {
                "up": -1,
                "down": 1,
                "k": -1,
                "j": 1,
                "pgup": -body_h,
                "pgdn": body_h,
                "home": -len(filtered),
                "end": len(filtered),
                "g": -len(filtered),
                "G": len(filtered),
            }[k]
            if filtered:
                self.view.cursor = max(0, min(len(filtered) - 1, self.view.cursor + delta))
            return False

        if item is None:
            return False

        # Multi-select Pods with Tab
        if k == "tab" and isinstance(item, PodInfo):
            if item.name in self.view.marked:
                self.view.marked.remove(item.name)
            elif len(self.view.marked) < MAX_PODS:
                self.view.marked.add(item.name)
            else:
                self.note(f"Up to {MAX_PODS} pods can be marked simultaneously.")
            if filtered:
                self.view.cursor = min(len(filtered) - 1, self.view.cursor + 1)
            return False

        if k == "enter" and self.view.kind == "top":
            k = "l"  # these rows are pods, and Enter on a pod opens its logs

        # Enter: drill-down or inspect
        if k == "enter":
            if isinstance(item, ContextInfo) and self.client:
                self.contexts[item.name] = item
                self.ctx, self.ns = item.name, item.namespace
                self.view_stack.clear()
                self.view = ViewState("pods")
                self.trigger_refresh(clear_rows=True)
                self.note(f"Switched context -> {self.ctx} ({self.ns})")
            elif isinstance(item, ProjectInfo):
                self.ns = item.name
                self.view_stack.clear()
                self.view = ViewState("pods")
                self.trigger_refresh(clear_rows=True)
                self.note(f"Switched project -> {self.ns}")
            elif isinstance(item, DeploymentInfo):
                self.push_view(ViewState("pods", label=item.name, selector=item.selector_expr))
            elif isinstance(item, PodInfo):
                chosen = [p for p in self.rows if isinstance(p, PodInfo) and p.name in self.view.marked] or [item]
                self._open_pods_logs(chosen, previous=False)
            elif isinstance(item, ConfigMapInfo):
                show_text_viewer(
                    self.term,
                    f"ConfigMap / {item.name}",
                    format_configmap_text(item),
                    default_filename=f"cm-{item.name}.txt",
                )
            elif isinstance(item, SecretInfo):
                self.push_view(ViewState("secret values", label=item.name, obj_filter=item.name, rows=item.values()))
            elif isinstance(item, EventInfo):
                txt = (
                    f"Type:      {item.event_type}\n"
                    f"Reason:    {item.reason}\n"
                    f"Object:    {item.obj}\n"
                    f"Count:     {item.count}\n"
                    f"Last Seen: {item.last_seen} ({item.timestamp})\n\n"
                    f"=== MESSAGE ===\n{item.message}\n"
                )
                show_text_viewer(self.term, f"Event / {item.reason}", txt)
            elif isinstance(item, RouteInfo):
                txt = (
                    f"Route:   {item.name}\n"
                    f"URL:     {item.url}\n"
                    f"Service: {item.service}:{item.port}\n"
                    f"TLS:     {item.tls}\n"
                    f"Age:     {item.age}\n"
                )
                show_text_viewer(self.term, f"Route / {item.name}", txt)
            elif self.view.kind == "types":
                self.switch_root_view(resolve_command(item.name)[0])
            elif isinstance(item, (ServiceInfo, TableRow)):
                self._open_describe_or_yaml("describe", item)
            elif isinstance(item, PortForwardEntry):
                txt = (
                    f"ID:      #{item.entry_id}\n"
                    f"Status:  {item.status}\n"
                    f"Local:   127.0.0.1:{item.local_port}\n"
                    f"Target:  {item.target}:{item.remote_port}\n"
                    f"Context: {item.ctx}\n"
                    f"Project: {item.ns}\n"
                    f"Age:     {item.age}\n\n"
                    f"=== OUTPUT ===\n{item.message or '(waiting for output)'}\n"
                )
                show_text_viewer(self.term, f"Port-Forward #{item.entry_id}", txt)
            return False

        # Logs / Previous Logs
        if k in ("l", "p"):
            prev = k == "p"
            if isinstance(item, PodInfo):
                chosen = [p for p in self.rows if isinstance(p, PodInfo) and p.name in self.view.marked] or [item]
                self._open_pods_logs(chosen, previous=prev)
            elif isinstance(item, DeploymentInfo) and self.client:
                pods = self._wait_for(
                    f"Looking up the pods of {item.name}", lambda: self.client.list_pods(self.ctx, self.ns, item.selector_expr)
                )
                if pods is None:
                    pass
                elif not pods:
                    self.note(f"No pods found for deployment/{item.name} ({item.selector_expr}).")
                elif prev and not any(p.restarts_of(p.containers[0]) for p in pods if p.containers):
                    self.note(f"No pod of {item.name} has crashed, so there is no earlier log.")
                else:
                    self._open_deployment_logs(item, pods, previous=prev)
            elif self.view.kind == "top" and self.client:
                pods = self._wait_for(f"Looking up {item.name}", lambda: self.client.list_pods(self.ctx, self.ns))
                if pods is not None:
                    self._open_pods_logs([p for p in pods if p.name == item.name], previous=prev)
            return False

        # Describe / YAML / Env & Spec
        if k == "d":
            self._open_describe_or_yaml("describe", item)
            return False
        if k == "y":
            self._open_describe_or_yaml("yaml", item)
            return False
        if k == "v":
            if isinstance(item, (PodInfo, DeploymentInfo)):
                self._open_describe_or_yaml("env", item)
            else:
                self.note("Env & Spec summary is available on Pods and Deployments.")
            return False

        # Copy Route URL
        if k == "c" and isinstance(item, RouteInfo):
            copy_to_clipboard(item.url)
            self.note(f"Copied Route URL: {item.url}")
            return False

        # Pin / Unpin favorite project in :ns view
        if k == "a" and isinstance(item, ProjectInfo):
            favs = list(self.favorites)
            if item.name in favs:
                favs.remove(item.name)
                msg = f"Unpinned '{item.name}' from quick slots"
            elif len(favs) < 9:
                favs.append(item.name)
                msg = f"Pinned '{item.name}' to quick slot [{len(favs)}]"
            else:
                self.note("All 9 favorite slots are full. Unpin one first.")
                return False
            self.user_cfg["favorites"] = favs
            if not self.is_demo:
                try:
                    save_user_config(self.user_cfg, self.opts.config or None)
                    msg += " (saved to ~/.logscope.json)"
                except OSError:
                    pass
            self.note(msg)
            return False

        # Events filtered for selected Pod / Deployment
        if k == "e":
            if isinstance(item, DeploymentInfo):
                self.push_view(ViewState("events", label=item.name, obj_filter=f"Deployment/{item.name}"))
            elif isinstance(item, PodInfo) or self.view.kind not in TABLE_COLUMNS:
                self.push_view(ViewState("events", label=item.name, obj_filter=item.name))
            else:
                self.switch_root_view("events")
            return False

        # Port-Forward
        if k == "F":
            self._start_port_forward(item)
            return False

        # Shell Exec (oc rsh)
        if k == "s" and isinstance(item, PodInfo) and self.client:
            if not self._check_write_allowed("Exec Shell"):
                return False
            ctr = ""
            if len(item.containers) > 1:
                picked = pick_list(self.term, f"Exec container in {item.name}", [(c, c) for c in item.containers])
                if picked is None:
                    return False
                ctr = picked
            elif item.containers:
                ctr = item.containers[0]
            self.term.suspend()
            try:
                code = self.client.run_exec_shell(self.ctx, self.ns, item.name, ctr)
            finally:
                self.term.resume()
            self.note(f"Shell session on {item.name} ended (exit {code})")
            return False

        # Rollout Restart + Auto-Watch New Pod Startup Logs
        if k == "R" and isinstance(item, DeploymentInfo) and self.client:
            if self._too_old_to_change() or not self._check_write_allowed("Rollout Restart"):
                return False
            if item.desired == 0:
                self.note(f"{item.name} is scaled to 0: there is no pod to restart.")
                return False
            live = ", ".join(route + (f" ({percent}%)" if percent < 100 else "") for route, percent in item.live_routes)
            ok = confirm_action(
                self.term,
                f"Rollout Restart deployment/{item.name}",
                [
                    f"Context:    {self.ctx}",
                    f"Project:    {self.ns}",
                    f"Deployment: {item.name} (current ready {item.ready})",
                    *([] if live else [f"Traffic:    {item.traffic or 'unknown, could not check the routes'}"]),
                    "This runs 'oc rollout restart' and shows the logs of the new pods as they start.",
                ],
                confirm_word="yes",
                danger=f"LIVE: users are sent to this deployment right now, through route {live}." if live else "",
            )
            if not ok:
                self.note("Rollout restart cancelled.")
                return False

            def restart() -> tuple[list[PodInfo], str]:
                pods = self.client.list_pods(self.ctx, self.ns, item.selector_expr)
                return pods, self.client.rollout_restart(self.ctx, self.ns, item.name)

            pods, res_msg = self._wait_for(f"Restarting {item.name}", restart, stoppable=False)
            self._open_deployment_logs(item, pods, restart=True)
            self.note(res_msg)
            return False

        # Delete Pod or Stop Port-Forward
        if k == "ctrl+d":
            if isinstance(item, PortForwardEntry):
                self.pf_manager.stop(item.entry_id)
                self.rows = list(self.pf_manager.entries)
                self.note(f"Stopped Port-Forward #{item.entry_id}")
                return False
            if isinstance(item, PodInfo) and self.client:
                if self._too_old_to_change() or not self._check_write_allowed("Delete Pod"):
                    return False
                ok = confirm_action(
                    self.term,
                    f"Delete Pod {item.name}",
                    [
                        f"Project: {self.ns}",
                        f"Pod:     {item.name} ({item.status})",
                        f"Context: {self.ctx}",
                    ],
                    confirm_word="yes",
                )
                if ok:
                    delete = lambda: self.client.delete_pod(self.ctx, self.ns, item.name)
                    msg = self._wait_for(f"Deleting {item.name}", delete, stoppable=False)
                    self.view.marked.discard(item.name)
                    self.trigger_refresh(clear_rows=False, by_itself=True)
                    self.note(msg)
                else:
                    self.note("Delete cancelled.")
            return False

        return False

    def handle_key(self, k: str) -> bool:
        """Top-level key router. Returns True if app should exit."""
        if self.client is not None:
            self.client.commands.step += 1
        # Active ':' command palette takes highest priority
        if self.cmd_bar is not None:
            res = self.cmd_bar.handle_key(k)
            if res == "submit":
                raw = self.cmd_bar.value
                self.cmd_bar = None
                return self._run_command(raw)
            if res == "cancel":
                self.cmd_bar = None
            return False

        # Global keys (when not editing inline search bars)
        in_inline_search = (
            (self.view.kind == "logs" and self.log_view.search_bar is not None)
            or (self.view.kind != "logs" and self.table_filter_bar is not None)
        )
        if not in_inline_search:
            if k == ":":
                self.cmd_bar = InlineInput(":", "")
                return False
            if k == "?":
                show_text_viewer(self.term, "Logscope Keyboard Guide", GLOBAL_HELP, syntax="help")
                return False
            if k == "Q":
                return True
            if k == "ctrl+r":
                self.readonly = not self.readonly
                self.note("Read-only safety mode ON" if self.readonly else "Read-only mode OFF (PROD still protected)")
                return False

        if self.view.kind == "logs":
            if not in_inline_search and k == "q":
                if not self.pop_view():
                    return True
                return False
            action, notice = self.log_view.handle_key(k, self.term, self.client)
            if notice:
                self.note(notice, secs=max(4.0, len(notice) / 12))
            if action == "quit":
                return True
            if action == "back":
                if not self.pop_view():
                    return True
            return False

        return self._handle_table_key(k)

    def run(self) -> None:
        try:
            if not self.start():
                return
            dirty = True
            last_size = None
            while True:
                now = time.monotonic()
                if self._consume_fetch():
                    dirty = True
                if self.view.kind == "logs":
                    lv_dirty, lv_note = self.log_view.tick(self.client)
                    if lv_dirty:
                        dirty = True
                    if lv_note:
                        self.note(lv_note)
                else:
                    if self.view.kind == "portforwards":
                        # Entries change in place (STARTING -> ACTIVE), so compare what is on screen.
                        entries = list(self.pf_manager.entries)
                        shown = [(e.entry_id, e.status, e.message, e.age) for e in entries]
                        if shown != self._pf_shown:
                            self._pf_shown, self.rows = shown, entries
                            dirty = True
                    elif (
                        self.refresh_seconds > 0
                        and not self.syncing
                        and (self.view.kind in ("pods", "deployments", "events") or self.view.kind not in TABLE_COLUMNS)
                        and now - self._last_refresh >= self.refresh_seconds
                    ):
                        self.trigger_refresh(clear_rows=False, by_itself=True)
                        dirty = True

                if self.client is not None and self._commands_shown != self.client.commands.changes:
                    self._commands_shown = self.client.commands.changes
                    dirty = True
                    if self.view.kind == "commands":
                        self.trigger_refresh()

                if self.notice and now >= self.notice_expiry:
                    self.notice = ""
                    dirty = True

                size = self.term.size()
                if dirty or size != last_size:
                    begun = time.monotonic()
                    self.render()
                    self.log_view.drawn(time.monotonic() - begun)
                    last_size = size
                    dirty = False

                k = self.term.key(0.0 if self.view.kind == "logs" and self.log_view.behind else 0.06)
                until = time.monotonic() + 0.1
                while k:
                    dirty = True
                    try:
                        if self.handle_key(k):
                            return
                    except (ValueError, OSError, subprocess.SubprocessError) as err:
                        self.note(str(err), secs=5.0)
                        if self.view.kind == "logs":
                            self.log_view.feed.errors.append(str(err))
                    # Draw once for all the keys that have come meanwhile, or a slow console falls behind.
                    k = self.term.key(0.0) if time.monotonic() < until else ""
        finally:
            self.log_view.close()
            self.pf_manager.stop_all()


def main(argv: list[str] | None = None) -> None:
    opts = parse_options(argv)
    if opts.batch:
        h = load_offline_history(opts)
        filt = Filter(opts.search, "ISSUES" if opts.issues else "ALL")
        for e in h.rows.values():
            if filt.accepts(e):
                print(e.raw)
        if h.evicted:
            print(f"The oldest {h.evicted:,} events are missing. A higher --limit keeps them.", file=sys.stderr)
        if h.splits:
            print(f"Lines too long to keep in one piece: {h.splits}.", file=sys.stderr)
        return

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError(
            "Interactive terminal required (VS Code Terminal, PowerShell, Bash, or 'winpty python'), "
            "or pass --print with --file/--demo."
        )
    with Terminal(mouse=not opts.no_mouse) as term:
        App(term, opts).run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, LookupError, subprocess.SubprocessError) as exc:
        sys.exit("Logscope: " + clean(str(exc)))
