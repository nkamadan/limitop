"""Quota sources. Each one asks a locally installed, logged-in CLI; none spends tokens.

  Claude   claude -p /usage          local slash command (text output, parsed here)
  ChatGPT  codex app-server          JSON-RPC method account/rateLimits/read
  Gemini   agy usage --json          Antigravity CLI
"""
from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Callable, List, Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

H5, WEEK = 5 * 3600, 7 * 86400
TIMEOUT = 45


class QuotaError(Exception):
    """A readable problem with a source, shown in its panel."""


@dataclass
class Bucket:
    label: str                      # "5-hour", "weekly", "weekly · Opus"
    used: float                     # percent used, 0-100
    window: int                     # window length in seconds
    resets: Optional[datetime] = None  # aware datetime

    def to_dict(self):
        return {"label": self.label, "used_percent": round(self.used, 1), "window_seconds": self.window,
                "resets_at": self.resets.isoformat() if self.resets else None}


@dataclass
class Reading:
    plan: str = ""
    buckets: List[Bucket] = field(default_factory=list)


@dataclass
class Provider:
    key: str
    name: str
    color: str
    command: str
    fetch: Callable[[str], Reading]
    hint: str

    def path(self) -> Optional[str]:
        return shutil.which(self.command)


def window_label(sec: int) -> str:
    if sec == H5:
        return "5-hour"
    if sec == WEEK:
        return "weekly"
    return f"{sec // 86400}-day" if sec % 86400 == 0 else f"{sec // 3600}-hour"


def _run(argv: List[str], timeout: int = TIMEOUT) -> str:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, cwd=os.path.expanduser("~"))
    except subprocess.TimeoutExpired:
        raise QuotaError(f"{os.path.basename(argv[0])} did not answer within {timeout}s")
    if p.returncode:
        msg = (p.stderr.strip() or p.stdout.strip()).splitlines()
        raise QuotaError(msg[-1][:200] if msg else f"{os.path.basename(argv[0])} exited {p.returncode}")
    return p.stdout


# ------------------------------------------------------------------ Claude
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_LINE = re.compile(r"^\s*Current (session|week)\s*(\([^)]*\))?\s*:\s*(\d+(?:\.\d+)?)\s*% used(.*)$", re.I)
_RESET_AT = re.compile(
    r"resets\s+(?:(?:on\s+)?([A-Za-z]{3})[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(?:(\d{4}),?\s*)?(?:at\s+)?)?"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*(?:\(([^)]+)\))?", re.I)
_RESET_IN = re.compile(r"resets\s+in\s+(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", re.I)


def _zone(name: Optional[str]) -> tzinfo:
    if name and ZoneInfo:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo


def parse_claude_reset(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    m = _RESET_IN.search(text)
    if m and any(m.groups()):
        d, h, mi = (int(x or 0) for x in m.groups())
        return (now or datetime.now(timezone.utc)) + timedelta(days=d, hours=h, minutes=mi)
    m = _RESET_AT.search(text)
    if not m:
        return None
    mon, day, year, hh, mm, ampm, tz = m.groups()
    zone = _zone(tz)
    now_z = (now or datetime.now(timezone.utc)).astimezone(zone)
    hour = int(hh) % 12 + (12 if ampm.lower() == "pm" else 0)
    month = _MONTHS.get(mon.lower(), now_z.month) if mon else now_z.month
    try:
        dt = now_z.replace(year=int(year) if year else now_z.year, month=month, day=int(day) if day else now_z.day,
                           hour=hour, minute=int(mm or 0), second=0, microsecond=0)
    except ValueError:
        return None
    if not day and dt < now_z:          # time only: the next occurrence
        dt += timedelta(days=1)
    elif not year and dt < now_z - timedelta(days=2):  # "Jan 2" read in late December
        dt = dt.replace(year=dt.year + 1)
    return dt


def parse_claude(text: str, now: Optional[datetime] = None) -> Reading:
    buckets = []
    for line in text.splitlines():
        m = _LINE.match(line)
        if not m:
            continue
        kind, scope, pct, rest = m.groups()
        window = H5 if kind.lower() == "session" else WEEK
        label = window_label(window)
        scope = (scope or "").strip("() ").lower()
        if scope and scope != "all models":
            label += " · " + scope.replace(" only", "").title()
        buckets.append(Bucket(label, float(pct), window, parse_claude_reset(rest, now)))
    if not buckets:
        low = text.lower()
        if "api" in low and "subscription" not in low:
            raise QuotaError("Claude Code is using an API key, which has no 5-hour or weekly limits")
        raise QuotaError("could not read `claude /usage` (output format changed?)")
    return Reading("", buckets)


def fetch_claude(exe: str) -> Reading:
    argv = [exe, "-p", "/usage", "--output-format", "json"]
    try:
        out = _run(argv + ["--no-session-persistence"])
    except QuotaError as e:
        if "no-session-persistence" not in str(e):
            raise
        out = _run(argv)  # older Claude Code without the flag
    try:
        data = json.loads(out)
    except ValueError:
        raise QuotaError("unexpected output from `claude -p /usage`")
    if data.get("is_error"):
        raise QuotaError(str(data.get("result", "claude reported an error"))[:200])
    return parse_claude(str(data.get("result", "")))


# ------------------------------------------------------------------ ChatGPT / Codex
def parse_codex(result: dict) -> Reading:
    rl = result.get("rateLimits") or {}
    buckets = []
    for key in ("primary", "secondary"):
        w = rl.get(key)
        if not w or w.get("usedPercent") is None:
            continue
        sec = int(w.get("windowDurationMins") or 0) * 60
        resets = datetime.fromtimestamp(w["resetsAt"], timezone.utc) if w.get("resetsAt") else None
        buckets.append(Bucket(window_label(sec), float(w["usedPercent"]), sec, resets))
    if not buckets:
        raise QuotaError("no rate limits reported (log in with a ChatGPT plan: `codex login`)")
    return Reading((rl.get("planType") or "").title(), buckets)


def fetch_codex(exe: str) -> Reading:
    p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, cwd=os.path.expanduser("~"))
    lines: "queue.Queue[Optional[str]]" = queue.Queue()

    def reader():
        for line in p.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=reader, daemon=True).start()
    try:
        for msg in ({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"clientInfo": {"name": "limitop", "version": "1"}}},
                    {"jsonrpc": "2.0", "method": "initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"}):
            p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        while True:
            try:
                line = lines.get(timeout=TIMEOUT)
            except queue.Empty:
                raise QuotaError(f"codex app-server did not answer within {TIMEOUT}s")
            if line is None:
                raise QuotaError("codex app-server exited (update Codex: `codex update`)")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") != 2:
                continue
            if "error" in msg:
                raise QuotaError(str(msg["error"].get("message", "codex error"))[:200])
            return parse_codex(msg.get("result") or {})
    except (BrokenPipeError, OSError) as e:
        raise QuotaError(f"codex app-server: {e}")
    finally:
        p.kill()
        p.wait()


# ------------------------------------------------------------------ Gemini / Antigravity
def parse_gemini(data: dict) -> Reading:
    groups = (((data.get("command") or {}).get("data") or {}).get("groups")) or []
    buckets = []
    for g in groups:
        if not str(g.get("name", "")).lower().startswith("gemini"):
            continue  # Antigravity's own Claude/GPT pool is not a Claude or ChatGPT plan
        for b in g.get("buckets", []):
            if b.get("remaining_fraction") is None:
                continue
            sec = H5 if b.get("window") == "5h" else WEEK
            resets = None
            if b.get("reset_time"):
                resets = datetime.fromisoformat(b["reset_time"].replace("Z", "+00:00"))
            buckets.append(Bucket(window_label(sec), 100 * (1 - float(b["remaining_fraction"])), sec, resets))
    if not buckets:
        raise QuotaError("no Gemini quota reported (log in: `agy login`)")
    buckets.sort(key=lambda b: b.window)
    return Reading("", buckets)


def fetch_gemini(exe: str) -> Reading:
    try:
        data = json.loads(_run([exe, "usage", "--json"]))
    except ValueError:
        raise QuotaError("unexpected output from `agy usage --json`")
    if str(data.get("status", "SUCCESS")).upper() != "SUCCESS":
        raise QuotaError(str(data.get("response") or data.get("status"))[:200])
    return parse_gemini(data)


PROVIDERS = [
    Provider("claude", "Claude", "#d97757", "claude", fetch_claude,
             "install Claude Code and log in with a Pro/Max plan"),
    Provider("chatgpt", "ChatGPT", "#10a37f", "codex", fetch_codex,
             "install the Codex CLI and run `codex login` with a ChatGPT plan"),
    Provider("gemini", "Gemini", "#4285f4", "agy", fetch_gemini,
             "install the Antigravity CLI (`agy`) and run `agy login`"),
]
