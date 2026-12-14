"""limitop: 5-hour and weekly quota of Claude, ChatGPT and Gemini in one terminal view."""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import List, Optional

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__
from .providers import PROVIDERS, Provider, QuotaError, Reading


class Source:
    """One provider plus its latest reading, refreshed in the background."""

    def __init__(self, provider: Provider, exe: str):
        self.p, self.exe = provider, exe
        self.reading: Optional[Reading] = None
        self.error: Optional[str] = None
        self.at: Optional[float] = None
        self.busy = False
        self.wake = threading.Event()

    def refresh(self):
        self.busy = True
        try:
            self.reading = self.p.fetch(self.exe)
            self.error, self.at = None, time.time()
        except QuotaError as e:
            self.error = str(e)
        except Exception as e:  # keep the last good numbers, show what went wrong
            self.error = f"{type(e).__name__}: {e}"[:200]
        finally:
            self.busy = False

    def loop(self, interval: int):
        while True:
            self.refresh()
            self.wake.wait(interval)
            self.wake.clear()


# ------------------------------------------------------------------ rendering
def colour(pct: float) -> str:
    return "green" if pct < 50 else "yellow" if pct < 80 else "red"


def countdown(dt: Optional[datetime], short: bool = False) -> str:
    if not dt:
        return ""
    s = int((dt - datetime.now(timezone.utc)).total_seconds())
    if s <= 0:
        return "resetting…"
    d, rem = divmod(s, 86400)
    h, m = rem // 3600, rem % 3600 // 60
    span = f"{d}d {h}h" if d else f"{h}h {m:02d}m" if h else f"{m}m"
    if short:
        return span
    local = dt.astimezone()
    when = local.strftime("%H:%M") if local.date() == datetime.now().date() else local.strftime("%a %H:%M")
    return f"resets in {span} ({when})"


def bar(b, width: int) -> Text:
    """Used share of the window; '│' marks how much of the window's time has passed."""
    filled = round(width * min(max(b.used, 0), 100) / 100)
    pos = -1
    if b.resets and b.window:
        left = (b.resets - datetime.now(timezone.utc)).total_seconds()
        pos = min(max(round(width * (1 - left / b.window)), 0), width - 1)
    t = Text()
    for i in range(width):
        if i == pos:
            t.append("│", style="bold bright_white")
        elif i < filled:
            t.append("█", style=colour(b.used))
        else:
            t.append("░", style="grey30")
    return t


def panel(src: Source, width: int, interval: int) -> Panel:
    short = width < 78
    bar_w = max(8, min(48, width - (16 + 5 + (8 if short else 26) + 10)))
    body = []
    if src.reading and src.reading.buckets:
        grid = Table.grid(padding=(0, 1))
        grid.add_column(width=16, no_wrap=True)
        grid.add_column(width=bar_w, no_wrap=True)
        grid.add_column(width=5, justify="right")
        grid.add_column(no_wrap=True)
        for b in src.reading.buckets:
            grid.add_row(Text(b.label, style="bold"), bar(b, bar_w), Text(f"{b.used:.0f}%", style=colour(b.used)),
                         Text(countdown(b.resets, short), style="grey62"))
        body.append(grid)
    if src.error:
        body.append(Text(f"⚠ {src.error}", style="red"))
    if not body:
        body.append(Text("loading…", style="grey50"))

    title = Text(f" {src.p.name}", style=f"bold {src.p.color}")
    if src.reading and src.reading.plan:
        title.append(f" · {src.reading.plan}", style="grey62")
    title.append(" ")
    if src.busy:
        sub = Text(" refreshing… ", style="grey50")
    elif src.at:
        age = int(time.time() - src.at)
        stale = age > 3 * interval + 60
        sub = Text(f" {'stale · ' if stale else ''}updated {age // 60}m ago " if age >= 120 else f" updated {age}s ago ",
                   style="red" if stale else "grey50")
    else:
        sub = Text("")
    return Panel(Group(*body), title=title, title_align="left", subtitle=sub, subtitle_align="right",
                 border_style=src.p.color, padding=(0, 1))


def view(sources: List[Source], console: Console, interval: int, live: bool):
    width = console.width
    parts = [panel(s, width, interval) for s in sources]
    hint = "│ = time elapsed in window: usage left of it is on pace"
    if live:
        hint = "q quit · r refresh · " + hint
    parts.append(Text(" " + hint, style="grey50"))
    return Group(*parts)


# ------------------------------------------------------------------ keys
@contextmanager
def raw_keys():
    """Yield a function returning a pressed key (or None) without blocking longer than the timeout."""
    if not sys.stdin.isatty():
        yield lambda timeout: (time.sleep(timeout), None)[1]
        return
    if os.name == "nt":  # pragma: no cover
        import msvcrt

        def get(timeout):
            end = time.time() + timeout
            while time.time() < end:
                if msvcrt.kbhit():
                    return msvcrt.getwch()
                time.sleep(0.05)
            return None
        yield get
        return
    import select
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        yield lambda timeout: os.read(fd, 1).decode(errors="ignore") if select.select([fd], [], [], timeout)[0] else None
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


# ------------------------------------------------------------------ main
def pick_sources(only: Optional[str], console: Console) -> List[Source]:
    wanted = None
    if only:
        wanted = {w.strip().lower() for w in only.split(",") if w.strip()}
        known = {p.key for p in PROVIDERS} | {p.command for p in PROVIDERS}
        bad = wanted - known
        if bad:
            sys.exit(f"limitop: unknown provider {', '.join(sorted(bad))} (choose from claude, chatgpt, gemini)")
    sources = []
    for p in PROVIDERS:
        if wanted is not None and p.key not in wanted and p.command not in wanted:
            continue
        exe = p.path()
        if exe:
            sources.append(Source(p, exe))
        elif wanted is not None:
            console.print(f"[yellow]limitop: `{p.command}` not found: {p.hint}[/]")
    if not sources:
        lines = "\n".join(f"  {p.name:8} needs `{p.command}`: {p.hint}" for p in PROVIDERS)
        sys.exit(f"limitop: none of the supported CLIs is installed.\n{lines}")
    return sources


def status_line(sources: List[Source]) -> str:
    """'Claude 56/6% · ChatGPT 38/6% · Gemini 8/23%': 5-hour/weekly percent used, '?' on error."""
    parts = []
    for s in sources:
        if s.reading and s.reading.buckets and not s.error:
            main = [b for b in s.reading.buckets if " · " not in b.label]  # skip per-model extras
            parts.append(f"{s.p.name} " + "/".join(f"{b.used:.0f}" for b in main) + "%")
        else:
            parts.append(f"{s.p.name} ?")
    return " · ".join(parts)


def cached_line(sources: List[Source], max_age: int) -> str:
    """Status bars call --line often; reuse the last line for max_age seconds instead of asking every CLI."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    key = ",".join(s.p.key for s in sources)
    path = os.path.join(base, "limitop", "line.json")
    try:
        with open(path) as f:
            c = json.load(f)
        if c.get("key") == key and time.time() - c.get("at", 0) < max_age:
            return c["line"]
    except (OSError, ValueError, KeyError):
        pass
    refresh_all(sources)
    line = status_line(sources)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump({"key": key, "at": time.time(), "line": line}, f)
        os.replace(tmp, path)
    except OSError:
        pass
    return line


def refresh_all(sources: List[Source]):
    threads = [threading.Thread(target=s.refresh) for s in sources]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="limitop", description="Show the 5-hour and weekly usage limits of Claude, ChatGPT (Codex) and Gemini "
                                 "(Antigravity), read from their own CLIs. No tokens are spent.")
    ap.add_argument("-i", "--interval", type=int, default=120, metavar="SEC",
                    help="seconds between refreshes (default 120, minimum 30)")
    ap.add_argument("-o", "--only", metavar="LIST", help="comma-separated providers: claude,chatgpt,gemini")
    ap.add_argument("-1", "--once", action="store_true", help="print once and exit")
    ap.add_argument("--json", action="store_true", help="print the readings as JSON and exit")
    ap.add_argument("--line", action="store_true",
                    help="print one plain line for status bars (5-hour/weekly percent used; cached 2 minutes) and exit")
    ap.add_argument("-V", "--version", action="version", version=f"limitop {__version__}")
    args = ap.parse_args(argv)
    interval = max(30, args.interval)
    console = Console()
    sources = pick_sources(args.only, console)

    if args.line:
        print(cached_line(sources, 120), flush=True)
        return 0

    if args.json:
        refresh_all(sources)
        out = {s.p.key: {"plan": s.reading.plan if s.reading else None,
                         "limits": [b.to_dict() for b in s.reading.buckets] if s.reading else [],
                         "error": s.error} for s in sources}
        print(json.dumps(out, indent=2))
        return 1 if any(s.error for s in sources) else 0

    if args.once or not console.is_terminal:
        refresh_all(sources)
        console.print(view(sources, console, interval, live=False))
        return 1 if any(s.error for s in sources) else 0

    for s in sources:
        threading.Thread(target=s.loop, args=(interval,), daemon=True).start()
    try:
        with raw_keys() as key, Live(view(sources, console, interval, True), console=console, screen=True,
                                     auto_refresh=False) as live:
            while True:
                k = key(1.0)
                if k in ("q", "Q", "\x1b"):
                    break
                if k in ("r", "R"):
                    for s in sources:
                        if not s.busy:
                            s.wake.set()
                live.update(view(sources, console, interval, True), refresh=True)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
