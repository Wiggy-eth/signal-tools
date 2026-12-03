"""Market prices for the digest, from Stooq's CSV endpoints.

No API key, no dependency, no account. Stooq serves plain CSV over HTTPS,
which is the only reason this is in here at all — every alternative wanted
a key, and a key in a weekly personal digest is a thing to rotate forever.

Two rules carried over from the feed side of this tool:

  * A ticker that does not answer is NAMED, never dropped. A movers table
    that quietly shrinks to the tickers that happened to work is a table
    that lies by omission.
  * Every number shows its working. The percentage is computed from two
    closing prices and both of those closes, with their dates, are printed
    next to it. If the arithmetic looks wrong you can check it.

What this deliberately does NOT do is say why anything moved, or what to
do about it. It is a thermometer, not a broker.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple

TIMEOUT = 20
UA = "signal-tools/1.0 (personal weekly digest; +https://github.com/Wiggy-eth/signal-tools)"

# Two providers, because the first one chosen did not survive contact with
# CI. Stooq serves a browser HTML page to GitHub's runners instead of CSV —
# 0 of 17 symbols on the first live probe — which is the same failure the
# feed side of this tool hit and the reason --check-markets exists at all.
# Both are keyless. The config picks one; the probe tries every one.
STOOQ_HISTORY = "https://stooq.com/q/d/l/"
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"


class Fetched(NamedTuple):
    """Either a body or the reason there isn't one. Same shape the feed
    fetcher uses, for the same reason: the first version of that returned
    None on failure and the digest could not say what had broken."""
    body: bytes | None
    error: str = ""


def fetch(url: str, attempts: int = 2) -> Fetched:
    last = Fetched(None, "not attempted")
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return Fetched(r.read())
        except urllib.error.HTTPError as e:
            # Deterministic. Asking again wastes a round trip.
            return Fetched(None, f"HTTP {e.code}")
        except urllib.error.URLError as e:
            last = Fetched(None, f"{getattr(e, 'reason', e)}")
        except TimeoutError:
            last = Fetched(None, f"timed out after {TIMEOUT}s")
        except Exception as e:  # noqa: BLE001
            return Fetched(None, f"{type(e).__name__}")
    return last


def stooq_url(symbol: str, start: dt.date, end: dt.date) -> str:
    q = urllib.parse.urlencode({
        "s": symbol,
        "i": "d",
        "d1": start.strftime("%Y%m%d"),
        "d2": end.strftime("%Y%m%d"),
    })
    return f"{STOOQ_HISTORY}?{q}"


def yahoo_url(symbol: str, start: dt.date, end: dt.date) -> str:
    # Inclusive of the end day: Yahoo's period2 is exclusive.
    p1 = int(dt.datetime.combine(start, dt.time()).replace(tzinfo=dt.timezone.utc).timestamp())
    p2 = int(dt.datetime.combine(end + dt.timedelta(days=1), dt.time())
             .replace(tzinfo=dt.timezone.utc).timestamp())
    q = urllib.parse.urlencode({"period1": p1, "period2": p2, "interval": "1d"})
    return f"{YAHOO_CHART}{urllib.parse.quote(symbol)}?{q}"


def parse_yahoo(blob: bytes) -> list[tuple[dt.date, float]] | None:
    """Yahoo's chart JSON -> [(date, close)], oldest first.

    Same contract as parse_history: None means "this is not a price series",
    [] means "a real answer with no trading days in the window".
    """
    try:
        doc = json.loads(blob.decode("utf-8", "replace"))
    except (ValueError, AttributeError):
        return None
    if not isinstance(doc, dict) or "chart" not in doc:
        return None
    chart = doc.get("chart") or {}
    if chart.get("error"):
        return None
    results = chart.get("result")
    if not results:
        return None
    r = results[0] or {}
    stamps = r.get("timestamp") or []
    try:
        closes = r["indicators"]["quote"][0]["close"]
    except (KeyError, IndexError, TypeError):
        return None if stamps else []
    out: list[tuple[dt.date, float]] = []
    for ts, c in zip(stamps, closes):
        if c is None:
            continue  # a hole in the series, not a reason to give up
        out.append((dt.datetime.fromtimestamp(ts, dt.timezone.utc).date(), float(c)))
    out.sort(key=lambda x: x[0])
    return out


class Provider(NamedTuple):
    name: str
    key: str          # which field of a watchlist entry holds its symbol
    url: object
    parse: object


PROVIDERS = {
    "stooq": Provider("stooq", "stooq", stooq_url, lambda b: parse_history(b)),
    "yahoo": Provider("yahoo", "yahoo", yahoo_url, lambda b: parse_yahoo(b)),
}


def provider_for(cfg: dict) -> Provider:
    name = (cfg.get("markets") or {}).get("provider", "stooq")
    if name not in PROVIDERS:
        raise SystemExit(f"unknown markets provider {name!r}; "
                         f"known: {', '.join(sorted(PROVIDERS))}")
    return PROVIDERS[name]


def parse_history(blob: bytes) -> list[tuple[dt.date, float]] | None:
    """Stooq daily CSV -> [(date, close)], oldest first.

    Returns None — not [] — when the body is not a Stooq CSV at all. An
    empty list means "answered, but no trading days in that window", which
    is a real answer on a short holiday week. None means the tap is broken.
    That distinction is the whole reason the feed parser was rewritten once
    already: a 403 served as a well-formed HTML page parsed as a valid feed
    with zero items, and looked exactly like a quiet week.
    """
    try:
        text = blob.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None
    head = text.lstrip()[:200].lower()
    if head.startswith("<"):
        return None
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return None
    header = [c.strip().lower() for c in rows[0]]
    if "date" not in header or "close" not in header:
        # Stooq answers "Exceeded the daily hits limit" and similar as a
        # bare line of prose with a 200. That is not a CSV and must not be
        # read as a quiet week.
        return None
    di, ci = header.index("date"), header.index("close")
    out: list[tuple[dt.date, float]] = []
    for row in rows[1:]:
        if len(row) <= max(di, ci):
            continue
        try:
            d = dt.datetime.strptime(row[di].strip(), "%Y-%m-%d").date()
            c = float(row[ci].strip())
        except ValueError:
            continue  # "N/D" and other holes in the series
        if c > 0:
            out.append((d, c))
    out.sort(key=lambda x: x[0])
    return out


class Move(NamedTuple):
    symbol: str
    label: str
    first: float
    last: float
    first_on: dt.date
    last_on: dt.date

    @property
    def pct(self) -> float:
        return (self.last - self.first) / self.first * 100.0

    @property
    def sessions(self) -> int:
        return (self.last_on - self.first_on).days


def movers(cfg: dict, now: dt.datetime, fetcher=fetch) -> tuple[list[Move], list[str]]:
    """Returns (moves, failures). Failures are human-readable and get printed."""
    mk = cfg.get("markets") or {}
    window = int(mk.get("window_days", cfg.get("window_days", 7)))
    end = now.date()
    # Reach back past the window so a Monday still has a prior close to
    # compare against across a long weekend or a holiday.
    start = end - dt.timedelta(days=window + 6)

    prov = provider_for(cfg)
    moves: list[Move] = []
    failures: list[str] = []
    for entry in mk.get("watchlist", []):
        sym = entry.get(prov.key) or entry.get("symbol")
        label = entry.get("label", sym or "?")
        if not sym:
            failures.append(f"{label} (no {prov.name} symbol configured)")
            continue
        got = fetcher(prov.url(sym, start, end))
        if got.body is None:
            failures.append(f"{label} ({got.error})")
            continue
        series = prov.parse(got.body)
        if series is None:
            failures.append(f"{label} (not a price series)")
            continue
        # Only closes inside the window count toward the change, but the
        # baseline may be the last close *before* it — that is the point of
        # reaching back.
        cutoff = end - dt.timedelta(days=window)
        inside = [p for p in series if p[0] >= cutoff]
        if len(series) < 2 or not inside:
            failures.append(f"{label} (no trading days in the window)")
            continue
        before = [p for p in series if p[0] < cutoff]
        base = before[-1] if before else inside[0]
        last = inside[-1]
        if base[0] == last[0]:
            failures.append(f"{label} (only one close to compare)")
            continue
        moves.append(Move(sym, label, base[1], last[1], base[0], last[0]))

    moves.sort(key=lambda m: -m.pct)
    return moves, failures


def render(moves: list[Move], failures: list[str], cfg: dict) -> list[str]:
    """Markdown lines for the markets block. Top n up, bottom n down."""
    mk = cfg.get("markets") or {}
    n = int(mk.get("show_each_way", 3))
    L: list[str] = []
    A = L.append

    if not moves and not failures:
        return L

    A("## Markets")
    A("")
    if not moves:
        A(f"_No prices this week — nothing answered. {', '.join(failures)}._")
        A("")
        return L

    span = f"{moves[0].first_on:%-d %b} → {moves[0].last_on:%-d %b}"
    A(f"<sub>Close on {span}. {len(moves)} of "
      f"{len(moves) + len(failures)} on the watchlist answered.</sub>")
    A("")

    up = [m for m in moves if m.pct > 0][:n]
    down = [m for m in moves if m.pct < 0][-n:][::-1] if any(m.pct < 0 for m in moves) else []
    flat = len(moves) - len([m for m in moves if m.pct > 0]) - len([m for m in moves if m.pct < 0])

    def row(m: Move) -> str:
        arrow = "▲" if m.pct > 0 else ("▼" if m.pct < 0 else "–")
        return (f"- {arrow} **{m.pct:+.1f}%** {m.label} "
                f"<sub>{m.first:,.2f} → {m.last:,.2f}</sub>")

    if up:
        A(f"**Up most**")
        A("")
        for m in up:
            A(row(m))
        A("")
    if down:
        A(f"**Down most**")
        A("")
        for m in down:
            A(row(m))
        A("")
    if flat:
        A(f"<sub>{flat} unchanged.</sub>")
        A("")
    if failures:
        # Named, not explained. The reasoning behind the rule belongs in the
        # README; in a weekly email it is a lecture you receive 52 times.
        A(f"<sub>Did not answer: {', '.join(failures)}.</sub>")
        A("")
    return L
