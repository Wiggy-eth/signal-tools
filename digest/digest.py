#!/usr/bin/env python3
"""A weekly digest of what several dozen feeds published, in one email.

Reads the feeds in feeds.json, drops anything older than the window, collapses
near-duplicate headlines so four outlets running the same story become one
entry, ranks what is left, groups it by topic, and writes a dated markdown
file. Optionally mails it.

The ranking is deliberately mechanical and shows its working on every item:
recency, how primary the source is, how many of your own keywords it hit, and
how many independent outlets carried it. Nothing here is a judgement about
whether a story is good. It is a reading queue in a sensible order, not an
editor.

Standard library only, so CI needs no install step and nothing to maintain.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import NamedTuple
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

# Sibling module, same directory. Prices are a different kind of tap from
# feeds — CSV, numeric, one request per symbol — so they live apart.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import markets  # noqa: E402

UA = "feed-digest/1.0 (+https://github.com/Wiggy-eth/signal-tools)"
TIMEOUT = 25

# How close a source is to the thing itself. A central bank announcing a rate
# decision outranks four newspapers reporting that it did.
SOURCE_WEIGHT = {
    "primary": 3,       # the body that did the thing: a central bank, an agency, a filing
    "research": 3,      # a paper, a dataset, a statistical release
    "major_press": 2,   # a newsroom with a corrections policy
    "trade_press": 1,   # covers one industry closely
    "blog": 1,          # one person with an opinion, sometimes the best source there is
    "aggregator": 1,    # a feed of other people's links
}

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how", "in",
    "is", "it", "its", "new", "of", "on", "or", "that", "the", "this", "to",
    "what", "when", "why", "with", "you", "your",
}


# ---------------------------------------------------------------- fetch/parse

class Fetched(NamedTuple):
    """Body, or the reason there is no body.

    The first live run printed nine failures and not one feed name, because
    progress went to stdout and errors went to stderr and CI interleaved them
    into two useless blocks. A diagnostic that does not name its subject is
    not a diagnostic.
    """
    body: bytes | None
    error: str = ""


def fetch(url: str, attempts: int = 2) -> Fetched:
    """One retry, but only for timeouts.

    A 403 or a 404 means the same thing the second time and retrying it just
    makes the run slower. A timeout does not: CBC's feed timed out on one probe
    and answered fine on the next, and losing a whole tap to one slow response
    is a worse failure than waiting another twenty seconds.
    """
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"})
    last = Fetched(None, "not attempted")
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return Fetched(r.read())
        except urllib.error.HTTPError as e:
            return Fetched(None, f"HTTP {e.code}")
        except TimeoutError as e:
            last = Fetched(None, f"timed out after {TIMEOUT}s"
                                 + (f", {attempts} attempts" if attempt else ""))
        except (urllib.error.URLError, OSError, ValueError) as e:
            msg = f"{type(e).__name__}: {e}".split(chr(10))[0][:80]
            if "timed out" not in msg:
                return Fetched(None, msg)
            last = Fetched(None, f"timed out after {TIMEOUT}s"
                                 + (f", {attempts} attempts" if attempt else ""))
    return last


def _text(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def first(kids: dict, *names: str):
    """An ElementTree element with no children is FALSY, so `a or b` silently
    drops a populated <description>. Always pick by explicit None check."""
    for n in names:
        if kids.get(n) is not None:
            return kids[n]
    return None


def _strip_tags(s: str) -> str:
    """Tags out, entities decoded, whitespace collapsed.

    Decoding by hand missed everything outside a list of five, so a Federal
    Reserve headline arrived as "FedNow&reg; Service" and stayed that way into
    the email. Feeds also double-encode: &amp;reg; has to become &reg; and then
    ®, which is why this unescapes twice and no further — a third pass would
    start turning text that is genuinely about an entity into the character.
    """
    s = re.sub(r"<[^>]+>", " ", s)
    once = html.unescape(s)
    s = html.unescape(once) if "&" in once else once
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def parse_date(raw: str) -> dt.datetime | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        d = parsedate_to_datetime(raw)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
        try:
            d = dt.datetime.strptime(raw.replace("Z", "+0000") if fmt.endswith("%z") else raw, fmt)
            return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
    return None


IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")


def _img_url(raw: str) -> str:
    """Normalise a URL found in a feed, or return "" if it is unusable."""
    u = (raw or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    if not u.startswith("https://"):
        # http:// images are blocked as mixed content on an https page, so
        # they would render as holes in the grid. Treat them as absent.
        return ""
    return u


def feed_image(el, kids: dict) -> str:
    """The article's own picture, taken from the feed and nowhere else.

    Fetching each article to read its og:image would mean 360 extra requests
    a week against sites that did not ask for them, to show a thumbnail. If
    a publisher puts the image in the feed, it is offering it; if it does
    not, the card gets a generated placeholder instead.
    """
    def t(x):
        return x.tag.split("}")[-1]

    # Media RSS, largest first — publishers often ship several sizes, and
    # the smallest is usually a thumbnail that looks poor at card width.
    best, best_w = "", -1
    for k in el.iter():
        if t(k) not in ("content", "thumbnail"):
            continue
        # Media RSS puts the address in url=. Atom's <content> is the article
        # body and carries no url, so requiring one excludes it without
        # having to guess at namespace spellings — the first version tested
        # for "media" in the tag and missed every feed, because the Media RSS
        # namespace is spelled mrss.
        url = _img_url(k.get("url", ""))
        if not url:
            continue
        kind = (k.get("medium") or k.get("type") or "")
        if kind and not kind.startswith("image") and kind != "image":
            continue
        if not kind and not url.lower().split("?")[0].endswith(IMG_EXT):
            continue
        try:
            w = int(k.get("width") or 0)
        except ValueError:
            w = 0
        if w == 1:
            continue  # tracking pixel
        if w > best_w:
            best, best_w = url, w
    if best:
        return best

    for k in el.iter():
        if t(k) != "enclosure":
            continue
        if (k.get("type") or "").startswith("image/"):
            url = _img_url(k.get("url", ""))
            if url:
                return url

    # Last resort: the first <img> inside the description or content body.
    body = _text(first(kids, "encoded", "content", "description", "summary"))
    m = re.search(r"""<img[^>]+src=["']([^"']+)["']""", body or "", re.I)
    if m:
        return _img_url(m.group(1))
    return ""


def parse_feed(blob: bytes) -> list[dict] | None:
    """Handle RSS 2.0 and Atom without a third-party parser.

    Returns None when the body is not a feed at all. A tap that answers with
    an HTML error page is dead; before this returned [], and the digest
    counted it among the living.
    """
    try:
        root = ET.fromstring(blob)
    except ET.ParseError:
        return None

    # A well-formed HTML error page parses as XML perfectly happily and yields
    # zero items, which is indistinguishable from a quiet feed unless you look
    # at the root tag. <rss>, <feed> (Atom) and <RDF> (RSS 1.0) are feeds.
    if root.tag.split("}")[-1] not in ("rss", "feed", "RDF"):
        return None

    def tag(el):
        return el.tag.split("}")[-1]

    items: list[dict] = []
    for el in root.iter():
        t = tag(el)
        if t not in ("item", "entry"):
            continue
        kids = {tag(k): k for k in el}
        title = _text(kids.get("title"))
        if not title:
            continue
        link = ""
        for k in el:
            if tag(k) == "link":
                link = (k.get("href") or _text(k) or "").strip()
                if link:
                    break
        summary = _strip_tags(_text(first(kids, "description", "summary", "content", "encoded")))
        raw_date = _text(first(kids, "pubDate", "published", "updated", "date"))
        items.append({
            "title": _strip_tags(title),
            "url": link,
            "summary": summary[:600],
            "published": parse_date(raw_date),
            "image": feed_image(el, kids),
        })
    return items


# ------------------------------------------------------------------ dedupe

def tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in STOPWORDS and len(w) > 2}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def dedupe(signals: list[dict], threshold: float = 0.6) -> list[dict]:
    """Collapse near-duplicate headlines. Repetition across sources is evidence,
    so the surviving record counts how many distinct sources carried it."""
    clusters: list[dict] = []
    for s in signals:
        tk = tokens(s["title"])
        for c in clusters:
            same_url = s["url"] and s["url"] == c["url"]
            if same_url or jaccard(tk, c["_tokens"]) >= threshold:
                c["dupe_count"] += 1
                if s["source"] not in c["also_in"] and s["source"] != c["source"]:
                    c["also_in"].append(s["source"])
                # keep the most authoritative copy as the canonical one
                if SOURCE_WEIGHT.get(s["source_class"], 0) > SOURCE_WEIGHT.get(c["source_class"], 0):
                    c.update({k: s[k] for k in ("title", "url", "summary", "source", "source_class", "topic", "published")})
                    c["_tokens"] = tk
                break
        else:
            c = dict(s)
            c["_tokens"] = tk
            c["dupe_count"] = 1
            c["also_in"] = []
            clusters.append(c)
    return clusters


# ------------------------------------------------------------------- scoring

def lexicon_hits(text: str, lexicon: dict[str, list[str]]) -> list[str]:
    low = text.lower()
    return sorted({name for name, words in lexicon.items() if any(w in low for w in words)})


def score(sig: dict, now: dt.datetime, cfg: dict) -> dict:
    """Mechanical pre-score out of 12. Four components, each stated."""
    hay = f"{sig['title']} {sig['summary']}"
    keywords = lexicon_hits(hay, cfg["keyword_lexicon"])

    age_days = None
    if sig["published"]:
        age_days = max(0.0, (now - sig["published"]).total_seconds() / 86400)
    recency = 3 if age_days is not None and age_days <= 2 else \
              2 if age_days is not None and age_days <= 5 else \
              1 if age_days is not None and age_days <= 10 else 0

    src = SOURCE_WEIGHT.get(sig["source_class"], 1)
    keyword = min(3, len(keywords) * 2)
    repetition = min(3, sig["dupe_count"] - 1 + len(sig["also_in"]))

    sig.update({
        "keywords": keywords,
        "age_days": round(age_days, 1) if age_days is not None else None,
        "s_recency": recency,
        "s_source": src,
        "s_keyword": keyword,
        "s_repetition": repetition,
        "score": recency + src + keyword + repetition,
        "id": "#" + hashlib.sha1(sig["title"].lower().encode()).hexdigest()[:6].upper(),
    })
    return sig


# ------------------------------------------------------------------ rendering

def age_label(days) -> str:
    """"0.4d old" is a machine talking. Readers want today / 2d / undated."""
    if days is None:
        return "undated"
    if days < 1:
        return "today"
    return f"{round(days)}d"


def render(signals: list[dict], broken: list[str], cfg: dict, now: dt.datetime,
           total_seen: int, market_lines: list[str] | None = None) -> str:
    thr = cfg.get("surface_threshold", 5)
    per_topic = cfg.get("max_per_topic", 6)
    topics = cfg.get("topics", {})

    # Above the threshold is "worth reading". The top few per topic is what
    # actually fits in an email someone reads on a Monday. The first live run
    # surfaced 684 items, which is not a digest.
    # And no single outlet may own a topic. arXiv cs.AI filled all six
    # Technological slots in one run — fresh, primary-class and keyword-dense,
    # so it beat Hacker News and The Verge on every component. Correct by the
    # arithmetic, useless as a digest.
    per_source = cfg.get("max_per_source_per_topic", 2)

    eligible = [s for s in signals if s["score"] >= thr]
    surfaced, overflow = [], []
    for t in (list(topics) or sorted({s.get("topic", "other") for s in eligible})):
        here = sorted([s for s in eligible if s.get("topic") == t], key=lambda x: -x["score"])
        picked, seen, passed_over = [], {}, []
        for sig in here:
            if len(picked) >= per_topic:
                break
            src = sig["source"]
            if seen.get(src, 0) >= per_source:
                passed_over.append(sig)
                continue
            seen[src] = seen.get(src, 0) + 1
            picked.append(sig)
        rest = [x for x in here if x not in picked]
        # If the diversity rule left the topic short, fill it back up — but
        # preferring outlets that are not represented yet, then the least
        # represented, and only then by score. Filling by score alone just
        # hands the slots straight back to the outlet the rule excluded, which
        # is exactly what happened the first time this shipped.
        # ...but never past the hard ceiling: no outlet may be more than half a
        # topic, even when nothing else qualifies. arXiv is research-class, so
        # every preprint starts two source points ahead of The Verge, and on a
        # normal day it is the only tech feed with items above the threshold.
        # A short topic is more honest than a topic that is one outlet wearing
        # a hat.
        ceiling = max(1, per_topic // 2)
        if len(picked) < per_topic:
            for sig in sorted(rest, key=lambda x: (seen.get(x["source"], 0), -x["score"])):
                if len(picked) >= per_topic:
                    break
                if seen.get(sig["source"], 0) >= ceiling:
                    continue
                seen[sig["source"]] = seen.get(sig["source"], 0) + 1
                picked.append(sig)
            rest = [x for x in here if x not in picked]
        surfaced += picked
        overflow += rest
    quiet = [s for s in signals if s["score"] < thr]
    L: list[str] = []
    A = L.append

    A(f"# Digest — {now:%A %-d %B %Y}")
    A("")
    # Counted at the top, named in full at the bottom. Three stacked failure
    # notices between the overview and the first story put the plumbing
    # ahead of the news; moving them down keeps the rule (nothing is ever
    # quietly substituted) without spending the first screen on it.
    misses = []
    if broken:
        misses.append(f"{len(broken)} dead")
    if cfg.get("blocked"):
        misses.append(f"{len(cfg['blocked'])} shut")
    miss = f" ({', '.join(misses)}, named below)" if misses else ""
    A(f"<sub>{total_seen} items from {len(cfg['feeds'])} feeds{miss} · "
      f"{len(signals)} after collapsing duplicates · "
      f"{len(eligible)} above the threshold · top {per_topic} per topic below</sub>")
    A("")

    # ---------------------------------------------------- the ten-second read
    # The first version of this email opened with two paragraphs of method and
    # then twenty-two article summaries. That is a reading list, not a digest:
    # you cannot tell from the top of it whether anything happened. Whatever
    # is further down, the first screen now answers that. The method moved to
    # the bottom, where it is still stated in full and no longer in the way.
    # Opinion columns score like reporting — recent, keyword-dense, from a
    # major outlet — and the first live run put a Guardian comment piece at
    # number one. The marker is the URL, which is the only honest signal
    # available: a paper that files commentary under /commentisfree/ has
    # labelled it for us. They still appear in their topic; they are just
    # not the thing the week is summarised by.
    markers = cfg.get("opinion_markers", [])
    ranked = sorted(surfaced, key=lambda x: -x["score"])
    reported = [s for s in ranked
                if not any(mk in (s["url"] or "") for mk in markers)]
    pool = reported or ranked
    # One per topic, best first. Taking the top three overall gave an
    # overview of a four-topic week that was three financial stories: the
    # financial feeds are the most primary-class, so they win the arithmetic
    # and then own the summary. The same failure the per-topic cap fixed
    # further down, in a block that did not have one yet.
    best_per_topic, seen_topics = [], set()
    for sig in pool:
        t = sig.get("topic")
        if t in seen_topics:
            continue
        seen_topics.add(t)
        best_per_topic.append(sig)
    headline = best_per_topic[:cfg.get("top_stories", 4)]
    if headline:
        A("## Top stories")
        A("")
        # Named for what it is. The ranking counts recency, proximity,
        # keywords and spread. It has no way to know what mattered, and
        # saying so costs one line.
        A("<sub>The highest scorer in each topic. The ranking counts; it "
          "does not judge.</sub>")
        A("")
        for i, s in enumerate(headline, 1):
            link = f"[{s['title']}]({s['url']})" if s["url"] else s["title"]
            age = age_label(s["age_days"])
            tl = topics.get(s.get("topic"), {}).get("label", str(s.get("topic", "—")))
            A(f"**{i}. {link}**")
            A(f"<sub>{tl} · {s['source']} · {age} · {s['score']}/12</sub>")
            A("")

    if market_lines:
        L.extend(market_lines)

    # Countable, not clever. How often each configured keyword turned up
    # across everything above the threshold — the one summary line this tool
    # can write without inventing a judgement it has no way to make.
    tally: dict[str, int] = {}
    for sig in eligible:
        for k in sig.get("keywords", []):
            tally[k] = tally.get(k, 0) + 1
    top_k = sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
    if top_k:
        A("**Recurring this week** — "
          + " · ".join(f"{k.replace('_', ' ')} ({n})" for k, n in top_k))
        A("")

    blocked = cfg.get("blocked", [])

    A("---")
    A("")

    if not surfaced:
        A("_Nothing cleared the threshold this week. That is a real answer, not "
          "a failure — a quiet week is allowed to look quiet._")
        A("")

    # Grouped by topic, because four unrelated subjects in one ranked list is
    # a list nobody reads to the bottom of.
    order = list(topics) or sorted({s.get("topic", "other") for s in surfaced})
    for topic in order:
        here = [s for s in surfaced if s.get("topic") == topic]
        if not here:
            continue
        spare = len([s for s in overflow if s.get("topic") == topic])
        A(f"## {topics.get(topic, {}).get('label', topic.title())}")
        A("")
        if spare:
            A(f"<sub>{spare} more cleared the threshold and were left out. "
              f"Raise <code>max_per_topic</code> if you want them.</sub>")
            A("")
        # Three lines an item, not six. The headline IS the link, so the
        # twenty-two standalone "Read it" lines are gone, and the score has
        # moved in with the rest of the metadata. The per-component breakdown
        # stays: it is the one claim this tool makes about itself, and an
        # email that hides its working to look tidier is the wrong trade.
        for s in sorted(here, key=lambda x: -x["score"]):
            link = f"[{s['title']}]({s['url']})" if s["url"] else s["title"]
            A(f"### {link}")
            bits = [
                f"**{s['score']}/12**",
                s["source"],
                age_label(s["age_days"]),
                f"recency {s['s_recency']}/3",
                f"source {s['s_source']}/3 ({s['source_class']})",
                f"keywords {s['s_keyword']}/3"
                + (f" ({', '.join(k.replace('_', ' ') for k in s['keywords'])})"
                   if s["keywords"] else " (none)"),
                f"spread {s['s_repetition']}/3"
                + (f" (also: {', '.join(s['also_in'])})" if s["also_in"] else " (one outlet)"),
            ]
            A("<sub>" + " · ".join(bits) + "</sub>")
            A("")
            if s["summary"]:
                A(f"> {s['summary'][:200]}")
                A("")
        A("")

    A("---")
    A("")
    A("## Everything else")
    A("")
    rest = overflow + quiet
    shown = cfg.get("max_rest_shown", 40)
    if rest:
        A(f"<details><summary>{len(rest)} more, highest first</summary>")
        A("")
        for s in sorted(rest, key=lambda x: -x["score"])[:shown]:
            link = f"[{s['title']}]({s['url']})" if s["url"] else s["title"]
            A(f"- `{s['score']}/12` {link} — {s['source']}")
        if len(rest) > shown:
            A(f"- _…and {len(rest) - shown} more. They are in the feeds, not lost._")
        A("")
        A("</details>")
    else:
        A("_None._")
    A("")

    A("## Feeds")
    A("")
    by_src: dict[str, int] = {}
    for s in signals:
        by_src[s["source"]] = by_src.get(s["source"], 0) + 1
    A("| Feed | Topic | Items | Surfaced |")
    A("|---|---|---|---|")
    for f in cfg["feeds"]:
        note = next((f" ({b.split('(', 1)[1]}" for b in broken
                     if b.startswith(f["name"] + " (")), "")
        n = by_src.get(f["name"], 0)
        up = len([s for s in surfaced if s["source"] == f["name"]])
        A(f"| {f['name']}{note} | {f.get('topic', '—')} | {n} | {up} |")
    A("")
    if broken or blocked:
        A("## What did not answer")
        A("")
        if broken:
            A(f"**This run:** {', '.join(broken)}. "
              "Reported, never substituted — a digest that quietly shrinks is "
              "worse than one that says what it missed.")
            A("")
        if blocked:
            n = len(blocked)
            A(f"**{n} feed{'s are' if n != 1 else ' is'} known-shut and "
              f"{'were' if n != 1 else 'was'} not attempted:** "
              + ", ".join(b["name"] for b in blocked)
              + f" (last probed {max(b.get('last_probed', '?') for b in blocked)}).")
            A("")

    A("## How this is ranked")
    A("")
    A("Four things, all of them shown on every item: how recent it is, how "
      "close the source is to the thing itself, how many of your keywords it "
      "hit, and how many independent outlets carried it. Three points each, "
      f"twelve in all, {thr} to be surfaced. That is the whole ranking — a "
      "reading order, not an opinion. Nothing here tries to tell you what is "
      "interesting, and the market numbers are a thermometer, not advice.")
    A("")
    A(f"<sub>Built by <code>digest/digest.py</code> at {now:%Y-%m-%d %H:%M} UTC. "
      "Window: last "
      f"{cfg.get('window_days', 10)} days. Threshold: {thr}/12.</sub>")
    A("")
    return "\n".join(L)


# --------------------------------------------------------------------- site

# The email is the pointer; the page is the thing you read. A mail client
# strips most of the CSS the renderer emits, so the layout that looks right
# in a browser arrives flattened — which is exactly what happened. The page
# has no such constraint, and it can filter, search and sort, which an email
# cannot do at all.
def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def useful_summary(title: str, summary: str) -> str:
    """Several feeds set <description> to the headline again.

    Printing it twice fills the card with nothing. Dropping it leaves the
    card shorter and no less informative, which is the better trade.
    """
    if not summary:
        return ""
    a, b = _norm(title), _norm(summary)
    if not b or b == a or b.startswith(a) or a.startswith(b):
        return ""
    return summary


def to_json(signals: list[dict], broken: list[str], cfg: dict, now: dt.datetime,
            total_seen: int, moves=None, market_fail=None) -> dict:
    thr = cfg.get("surface_threshold", 5)
    markers = cfg.get("opinion_markers", [])
    topics = cfg.get("topics", {})
    eligible = [s for s in signals if s["score"] >= thr]

    tally: dict[str, int] = {}
    for sig in eligible:
        for k in sig.get("keywords", []):
            tally[k] = tally.get(k, 0) + 1

    def one(s: dict) -> dict:
        return {
            "id": s.get("id"),
            "title": s["title"],
            "url": s["url"],
            "summary": useful_summary(s["title"], s["summary"]),
            "image": s.get("image") or "",
            "source": s["source"],
            "source_class": s["source_class"],
            "topic": s.get("topic", "other"),
            "score": s["score"],
            "parts": {
                "recency": s["s_recency"],
                "source": s["s_source"],
                "keywords": s["s_keyword"],
                "spread": s["s_repetition"],
            },
            "keywords": s.get("keywords", []),
            "also_in": s.get("also_in", []),
            "age_days": s.get("age_days"),
            "published": s["published"].isoformat() if s.get("published") else None,
            "above": s["score"] >= thr,
            # Flagged, not hidden. A column is a legitimate thing to read;
            # it is just not evidence that something happened, and it scores
            # like reporting because recency and keyword density cannot tell
            # the difference.
            "opinion": any(m in (s["url"] or "") for m in markers),
        }

    markets = None
    if moves is not None:
        markets = {
            "span": ({"from": moves[0].first_on.isoformat(),
                      "to": moves[0].last_on.isoformat()} if moves else None),
            "moves": [{"symbol": m.symbol, "label": m.label, "pct": round(m.pct, 2),
                       "first": m.first, "last": m.last,
                       "first_on": m.first_on.isoformat(),
                       "last_on": m.last_on.isoformat()} for m in moves],
            "failures": market_fail or [],
        }

    return {
        "date": f"{now:%Y-%m-%d}",
        "generated_at": now.isoformat(),
        "window_days": cfg.get("window_days", 7),
        "threshold": thr,
        "max_score": 12,
        "counts": {"seen": total_seen, "deduped": len(signals),
                   "eligible": len(eligible), "feeds": len(cfg["feeds"])},
        "topics": [{"key": k, "label": v.get("label", k.title())}
                   for k, v in topics.items()],
        "keyword_tally": sorted(tally.items(), key=lambda kv: (-kv[1], kv[0])),
        "markets": markets,
        # Every signal, above the threshold or not. The page decides what to
        # show; hiding it here would mean a reader cannot ask "what did you
        # leave out" without cloning the repo.
        "signals": [one(s) for s in sorted(signals, key=lambda x: -x["score"])],
        "broken": broken,
        "blocked": [{"name": b["name"], "last_probed": b.get("last_probed")}
                    for b in cfg.get("blocked", [])],
    }


def email_markdown(data: dict, cfg: dict) -> str:
    """A short pointer, not the whole digest.

    Mail clients strip most of the CSS the renderer emits, so the layout
    that looks right in a browser arrives flattened — which is what the
    full-length email actually did. What survives a mail client is a few
    headlines, a few numbers and a link, so that is what gets sent. The
    page is where the reading happens: it can filter, search and sort,
    and an email cannot do any of those.
    """
    url = cfg.get("site_url")
    topics = {t["key"]: t["label"] for t in data["topics"]}
    L: list[str] = []
    A = L.append

    A(f"# Digest — {dt.date.fromisoformat(data['date']):%A %-d %B %Y}")
    A("")
    c = data["counts"]
    A(f"<sub>{c['seen']} items from {c['feeds']} feeds · "
      f"{c['eligible']} above the threshold</sub>")
    A("")
    if url:
        A(f"**[Open the full digest →]({url})**")
        A("")

    top = top_stories(data, cfg)
    if top:
        A("## Top stories")
        A("")
        A("<sub>The highest scorer in each topic. The ranking counts; it "
          "does not judge.</sub>")
        A("")
        for i, sig in enumerate(top, 1):
            link = f"[{sig['title']}]({sig['url']})" if sig["url"] else sig["title"]
            A(f"**{i}. {link}**")
            A(f"<sub>{topics.get(sig['topic'], sig['topic'])} · {sig['source']} · "
              f"{age_label(sig['age_days'])} · {sig['score']}/{data['max_score']}</sub>")
            A("")

    m = data.get("markets")
    if m and m["moves"]:
        n = (cfg.get("markets") or {}).get("show_each_way", 3)
        A("## Markets")
        A("")
        if m["span"]:
            A(f"<sub>Close on {dt.date.fromisoformat(m['span']['from']):%-d %b} → "
              f"{dt.date.fromisoformat(m['span']['to']):%-d %b}</sub>")
            A("")
        ups = [x for x in m["moves"] if x["pct"] > 0][:n]
        downs = [x for x in m["moves"] if x["pct"] < 0][-n:][::-1]
        for label, rows, arrow in (("Up most", ups, "▲"), ("Down most", downs, "▼")):
            if not rows:
                continue
            A(f"**{label}**")
            A("")
            for x in rows:
                A(f"- {arrow} **{x['pct']:+.1f}%** {x['label']} "
                  f"<sub>{x['first']:,.2f} → {x['last']:,.2f}</sub>")
            A("")
        if m["failures"]:
            A(f"<sub>Did not answer: {', '.join(m['failures'])}.</sub>")
            A("")

    tally = data.get("keyword_tally") or []
    if tally:
        A("**Recurring this week** — "
          + " · ".join(f"{k.replace('_', ' ')} ({n})" for k, n in tally[:6]))
        A("")

    rest = c["eligible"] - len(top)
    if rest > 0 and url:
        A(f"[{rest} more above the threshold, with search and filters →]({url})")
        A("")
    if data["broken"] or data["blocked"]:
        bits = []
        if data["broken"]:
            bits.append(f"{len(data['broken'])} feed(s) did not answer")
        if data["blocked"]:
            bits.append(f"{len(data['blocked'])} known-shut")
        A(f"<sub>{', '.join(bits)} — named on the site. Reported, never "
          f"substituted.</sub>")
        A("")
    return "\n".join(L)


# -------------------------------------------------------------------- email

# The digest is written in markdown and read in a mail client, and the two do
# not get on: a reader seeing a literal <sub> tag or a row of hashes is reading
# the plumbing. Small on purpose — it handles what render() actually emits and
# nothing else, because a general markdown parser is a dependency and a whole
# class of bugs for a document whose author is the function upstairs.
# ----------------------------------------------------------------- the floor

def check_floors(data: dict, cfg: dict) -> list[str]:
    """What has to still be true for a run to count as a good one.

    A run that publishes is not the same as a run that worked. Every failure
    this project can have is already named somewhere — a dead feed in
    `broken`, a dead ticker in `markets.failures`, a broken image parser in a
    coverage that quietly goes to nothing — but naming it on a page nobody
    is reading that week is not telling anyone. These are the lines that,
    once crossed, make the run go red, so a slow decay has to announce
    itself instead of waiting to be noticed.

    Returns the breaches, in the order a reader would want them. Empty is
    healthy. A floor that is not configured is not policed: leaving one out
    has to be a decision somebody made, not a default that drifted in.
    """
    floors = cfg.get("floors") or {}
    out: list[str] = []

    answering = data["counts"]["feeds"] - len(data["broken"])
    want = floors.get("feeds_answering")
    if want is not None and answering < want:
        named = ", ".join(data["broken"]) or "none named"
        out.append(f"only {answering} of {data['counts']['feeds']} feeds answered, "
                   f"floor is {want} — {named}")

    want = floors.get("eligible")
    if want is not None and data["counts"]["eligible"] < want:
        out.append(f"only {data['counts']['eligible']} items cleared the threshold of "
                   f"{data['threshold']}/{data['max_score']}, floor is {want}")

    m = data.get("markets") or {}
    want = floors.get("tickers_priced")
    if want is not None:
        priced = len(m.get("moves") or [])
        if priced < want:
            named = ", ".join(m.get("failures") or []) or "none named"
            out.append(f"only {priced} tickers priced, floor is {want} — {named}")

    want = floors.get("image_share")
    if want is not None:
        shown = [s for s in data["signals"] if s["above"]]
        share = (sum(1 for s in shown if s.get("image")) / len(shown)) if shown else 0.0
        if share < want:
            # Half of these feeds carry no picture and never will, so this
            # floor is low on purpose: it is here to catch the parser
            # breaking, not to argue with the feeds.
            out.append(f"only {share:.0%} of the items above the threshold have a "
                       f"picture, floor is {want:.0%} — the image parser may have broken")

    return out


# ------------------------------------------------------------- the HTML mail

# A mail client is not a browser. There is no JavaScript in any of them, so
# the page's tabs, search, sort and why-panel cannot exist here at all; and
# most clients block remote images until the reader asks for them, so every
# picture has to degrade to something readable. What does survive, in every
# client worth naming, is a table with inline styles. So that is what this
# builds: real <td>s for the columns, which Outlook's Word engine handles
# natively, and one media query to stack them on a phone, which Outlook
# ignores and does not need, being wide.
EMAIL_WIDTH = 600
EMAIL_CARD = 268          # (600 - 2*16 padding - 2*16 gutter) / 2, near enough

MAIL = {
    "ink": "#1a1a1a", "mute": "#767676", "line": "#e4e1dc",
    "accent": "#c4740b", "page": "#f2f0ec", "card": "#ffffff",
    "tint": "#faf9f7", "up": "#17713e", "down": "#a52121",
}


def _hsl_hex(h: int, s: float, l: float) -> str:
    """HSL to #rrggbb. Mail clients have no hsl(), and no custom properties."""
    c = (1 - abs(2 * l - 1)) * s
    x = c * (1 - abs(((h / 60) % 2) - 1))
    m = l - c / 2
    r, g, b = [(c, x, 0), (x, c, 0), (0, c, x),
               (0, x, c), (x, 0, c), (c, 0, x)][int(h / 60) % 6]
    return "#" + "".join(f"{round((v + m) * 255):02x}" for v in (r, g, b))


def source_hue(name: str) -> int:
    """The same hash index.html uses, so an outlet is one colour in both."""
    h = 0
    for ch in name:
        h = (h * 31 + ord(ch)) % 360
    return h


def _link(url: str, text: str, style: str) -> str:
    safe = html.escape(text)
    if not url:
        return f'<span style="{style}">{safe}</span>'
    return f'<a href="{html.escape(url, quote=True)}" style="{style}">{safe}</a>'


def _shot(sig: dict) -> str:
    """The card's picture, or a tinted stand-in carrying the source name.

    Roughly half the items have no picture and never will — the feeds do not
    carry one. The stand-in keeps the card from looking broken, and it is
    also what a reader sees for a real picture before they allow remote
    images, which is why the source name is in the markup and not in the
    file.
    """
    hue = source_hue(sig["source"])
    bg, fg = _hsl_hex(hue, .34, .93), _hsl_hex(hue, .28, .34)
    # Both the picture and the stand-in are pinned to the same 2:1 box, so the
    # headlines in a row start on the same line. object-fit crops rather than
    # squashes, and the clients that ignore it (Outlook's Word engine) stretch
    # the picture instead — a worse picture, never a broken row.
    tall = EMAIL_CARD // 2
    if not sig.get("image"):
        return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"'
                f' border="0"><tr><td class="shotph" height="{tall}" valign="middle"'
                f' style="height:{tall}px;background:{bg};color:{fg};'
                f'font:600 13px -apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,'
                f'Arial,sans-serif;text-align:center;padding:0 12px;'
                f'border-radius:8px 8px 0 0">{html.escape(sig["source"])}</td>'
                f'</tr></table>')
    # alt= carries the source name too: with images off, which is the default
    # in a good many clients, that is the whole of what the reader gets, and
    # "" would leave a bare broken-image box.
    return (f'<img class="shotimg" src="{html.escape(sig["image"], quote=True)}"'
            f' width="{EMAIL_CARD}" height="{tall}"'
            f' alt="{html.escape(sig["source"], quote=True)}"'
            f' style="display:block;width:100%;max-width:{EMAIL_CARD}px;'
            f'height:{tall}px;object-fit:cover;border:0;'
            f'border-radius:8px 8px 0 0;background:{bg}">')


def _card(sig: dict, data: dict, topics: dict) -> str:
    meta = " &middot; ".join(html.escape(x) for x in (
        topics.get(sig["topic"], sig["topic"]), sig["source"],
        age_label(sig["age_days"]), f'{sig["score"]}/{data["max_score"]}'))
    title = _link(sig["url"], sig["title"],
                  f'color:{MAIL["ink"]};text-decoration:underline;'
                  f'text-decoration-color:{MAIL["accent"]};text-underline-offset:2px')
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"'
        f' style="border:1px solid {MAIL["line"]};border-radius:9px">'
        f'<tr><td>{_shot(sig)}</td></tr>'
        f'<tr><td style="padding:11px 13px 14px">'
        f'<div style="font:700 15px/1.32 -apple-system,BlinkMacSystemFont,Segoe UI,'
        f'Helvetica,Arial,sans-serif;margin:0 0 7px">{title}</div>'
        f'<div style="font:400 12px/1.4 -apple-system,BlinkMacSystemFont,Segoe UI,'
        f'Helvetica,Arial,sans-serif;color:{MAIL["mute"]}">{meta}</div>'
        f'</td></tr></table>')


def _heading(text: str) -> str:
    return (f'<tr><td style="padding:26px 16px 10px">'
            f'<div style="font:700 12px/1 -apple-system,BlinkMacSystemFont,Segoe UI,'
            f'Helvetica,Arial,sans-serif;letter-spacing:.1em;text-transform:uppercase;'
            f'color:{MAIL["accent"]}">{html.escape(text)}</div></td></tr>')


def top_stories(data: dict, cfg: dict) -> list[dict]:
    """The highest scorer in each topic, opinion set aside where there is a
    choice. Shared by the page's overview, the markdown and the HTML, so the
    three cannot drift apart."""
    markers = cfg.get("opinion_markers", [])
    pool = [s for s in data["signals"] if s["above"]]
    reported = [s for s in pool if not any(m in (s["url"] or "") for m in markers)]
    seen: set = set()
    out = []
    for sig in (reported or pool):
        if sig["topic"] in seen:
            continue
        seen.add(sig["topic"])
        out.append(sig)
    return out[:cfg.get("top_stories", 4)]


def email_html(data: dict, cfg: dict) -> str:
    """The digest as a two-column card layout that survives a mail client."""
    url = cfg.get("site_url") or ""
    topics = {t["key"]: t["label"] for t in data["topics"]}
    c = data["counts"]
    fam = ("-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif")
    R: list[str] = []
    A = R.append

    # --- header
    A(f'<tr><td style="padding:22px 16px 0">'
      f'<div style="font:700 25px/1.15 {fam};color:{MAIL["ink"]}">Signal digest</div>'
      f'<div style="font:400 13px/1.5 {fam};color:{MAIL["mute"]};padding-top:5px">'
      f'{dt.date.fromisoformat(data["date"]):%A %-d %B %Y} &middot; '
      f'last {data["window_days"]} days &middot; {c["seen"]} items from {c["feeds"]} '
      f'feeds, {c["eligible"]} above the threshold</div></td></tr>')

    # --- movers
    m = data.get("markets") or {}
    if m.get("moves"):
        n = (cfg.get("markets") or {}).get("show_each_way", 3)
        ups = [x for x in m["moves"] if x["pct"] > 0][:n]
        downs = [x for x in m["moves"] if x["pct"] < 0][-n:][::-1]

        def side(label, rows, colour, arrow):
            if not rows:
                return ""
            out = (f'<div style="font:600 11px/1 {fam};letter-spacing:.07em;'
                   f'text-transform:uppercase;color:{MAIL["mute"]};padding-bottom:7px">'
                   f'{label}</div>')
            for x in rows:
                out += (f'<div style="font:400 13px/1.65 {fam};color:{MAIL["ink"]}">'
                        f'<span style="color:{colour};font-weight:700">{arrow}&nbsp;'
                        f'{x["pct"]:+.1f}%</span> {html.escape(x["label"])}'
                        f'<span style="color:{MAIL["mute"]}"> &middot; '
                        f'{x["first"]:,.2f} &rarr; {x["last"]:,.2f}</span></div>')
            return out

        span = ""
        if m.get("span"):
            span = (f'<div style="font:400 12px/1 {fam};color:{MAIL["mute"]};'
                    f'padding-bottom:11px">Close on '
                    f'{dt.date.fromisoformat(m["span"]["from"]):%-d %b} &rarr; '
                    f'{dt.date.fromisoformat(m["span"]["to"]):%-d %b}</div>')
        A(f'<tr><td style="padding:18px 16px 0"><table role="presentation" width="100%"'
          f' cellpadding="0" cellspacing="0" border="0" style="background:{MAIL["tint"]};'
          f'border:1px solid {MAIL["line"]};border-radius:9px">'
          f'<tr><td style="padding:13px 15px 15px">{span}'
          f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"'
          f' border="0"><tr>'
          f'<td class="col" width="50%" valign="top" style="padding-right:10px">'
          f'{side("Up most", ups, MAIL["up"], "&#9650;")}</td>'
          f'<td class="col" width="50%" valign="top">'
          f'{side("Down most", downs, MAIL["down"], "&#9660;")}</td>'
          f'</tr></table></td></tr></table></td></tr>')

    # --- top stories, two to a row
    top = top_stories(data, cfg)
    if top:
        A(_heading("Top stories"))
        A(f'<tr><td style="padding:0 16px 2px"><div style="font:400 12px/1.5 {fam};'
          f'color:{MAIL["mute"]};padding-bottom:12px">The highest scorer in each '
          f'topic. The ranking counts; it does not judge.</div></td></tr>')
        for i in range(0, len(top), 2):
            pair = top[i:i + 2]
            cells = (f'<td class="col" width="50%" valign="top" style="padding:0 8px 16px 0">'
                     f'{_card(pair[0], data, topics)}</td>')
            if len(pair) > 1:
                cells += (f'<td class="col" width="50%" valign="top" style="padding:0 0 16px 8px">'
                          f'{_card(pair[1], data, topics)}</td>')
            else:
                cells += '<td class="col" width="50%"></td>'
            A(f'<tr><td class="pad" style="padding:0 16px"><table role="presentation"'
              f' width="100%" cellpadding="0" cellspacing="0" border="0">'
              f'<tr>{cells}</tr></table></td></tr>')

    # --- the next few, as text: pictures for forty headlines is a megabyte of
    #     mail and a slower open, and the page is where the long list lives.
    chosen = {s["id"] for s in top}
    rest = [s for s in data["signals"] if s["above"] and s["id"] not in chosen]
    if rest:
        A(_heading("Also above the threshold"))
        rows = ""
        quiet = (f'color:{MAIL["ink"]};text-decoration:underline;'
                 f'text-decoration-color:{MAIL["line"]};text-underline-offset:2px')
        for sig in rest[:8]:
            rows += (
                f'<tr><td style="padding:0 0 11px">'
                f'<div style="font:600 14px/1.35 {fam}">'
                f'{_link(sig["url"], sig["title"], quiet)}'
                f'</div>'
                f'<div style="font:400 12px/1.5 {fam};color:{MAIL["mute"]};padding-top:3px">'
                f'{html.escape(topics.get(sig["topic"], sig["topic"]))} &middot; '
                f'{html.escape(sig["source"])} &middot; {html.escape(age_label(sig["age_days"]))}'
                f' &middot; {sig["score"]}/{data["max_score"]}</div></td></tr>')
        A(f'<tr><td class="pad" style="padding:0 16px"><table role="presentation"'
          f' width="100%" cellpadding="0" cellspacing="0" border="0">{rows}</table></td></tr>')

    # --- recurring
    tally = data.get("keyword_tally") or []
    if tally:
        words = " &middot; ".join(
            f'{html.escape(k.replace("_", " "))} ({n})' for k, n in tally[:6])
        A(f'<tr><td style="padding:14px 16px 0"><div style="font:400 13px/1.6 {fam};'
          f'color:{MAIL["ink"]}"><strong>Recurring this week</strong> &mdash; '
          f'<span style="color:{MAIL["mute"]}">{words}</span></div></td></tr>')

    # --- the button, table-built so it is a button in Outlook too
    if url:
        more = c["eligible"] - len(top)
        label = (f"Open all {c['eligible']} on the site" if more <= 0 else
                 f"{more} more, with search and filters")
        A(f'<tr><td align="center" style="padding:24px 16px 4px">'
          f'<table role="presentation" cellpadding="0" cellspacing="0" border="0">'
          f'<tr><td style="background:{MAIL["accent"]};border-radius:8px">'
          f'<a href="{html.escape(url, quote=True)}" style="display:inline-block;'
          f'padding:12px 22px;font:700 14px/1 {fam};color:#ffffff;'
          f'text-decoration:none">{html.escape(label)} &rarr;</a>'
          f'</td></tr></table></td></tr>')

    # --- footer
    note = ""
    if data["broken"] or data["blocked"]:
        bits = []
        if data["broken"]:
            bits.append(f'{len(data["broken"])} feed(s) did not answer')
        if data["blocked"]:
            bits.append(f'{len(data["blocked"])} known-shut')
        note = (f'{" &middot; ".join(bits)} &mdash; named on the site. '
                f'Reported, never substituted.<br>')
    A(f'<tr><td style="padding:20px 16px 22px">'
      f'<div style="border-top:1px solid {MAIL["line"]};padding-top:13px;'
      f'font:400 11px/1.6 {fam};color:{MAIL["mute"]}">{note}'
      f'Scored out of {data["max_score"]} on recency, source, keywords and '
      f'spread. Every feed that failed is named, never quietly dropped.'
      f'</div></td></tr>')

    pre = (f'{c["eligible"]} above the threshold from {c["feeds"]} feeds '
           f'&mdash; top stories, movers and what recurred.')
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        '<style>@media (max-width:620px){'
        '.col{display:block !important;width:100% !important;'
        'padding:0 0 16px 0 !important}'
        '.pad{padding-left:12px !important;padding-right:12px !important}'
        # Stacked, the card is wider than one column, so the picture has to
        # grow with it or it sits in a corner of its own box.
        '.shotimg{width:100% !important;max-width:100% !important;'
        'height:auto !important}'
        '.shotph{height:150px !important}}'
        '</style></head>'
        f'<body style="margin:0;padding:0;background:{MAIL["page"]}">'
        f'<div style="display:none;max-height:0;overflow:hidden;opacity:0">{pre}</div>'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"'
        f' border="0" style="background:{MAIL["page"]}"><tr>'
        f'<td align="center" style="padding:22px 10px">'
        f'<table role="presentation" width="{EMAIL_WIDTH}" cellpadding="0" cellspacing="0"'
        f' border="0" style="width:{EMAIL_WIDTH}px;max-width:{EMAIL_WIDTH}px;'
        f'background:{MAIL["card"]};border:1px solid {MAIL["line"]};border-radius:12px">'
        + "".join(R) +
        '</table></td></tr></table></body></html>')


def to_html(md: str) -> str:
    def esc(t: str) -> str:
        return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    out, in_details = [], False
    for raw in md.splitlines():
        line = raw.rstrip()
        if line.startswith("<details>"):
            in_details = True
            out.append('<p style="color:#767676;font-size:13px">'
                       "Everything below the threshold is in the repository.</p>")
            continue
        if line.startswith("</details>"):
            in_details = False
            continue
        if in_details or line.startswith("<summary>"):
            continue
        if not line:
            continue
        if line == "---":
            out.append('<hr style="border:none;border-top:1px solid #ddd;margin:28px 0">')
            continue

        # Inline, in order: code, links, bold, the <sub> wrapper render() uses.
        def inline(t: str) -> str:
            t = esc(t)
            t = re.sub(r"&lt;sub&gt;(.*?)&lt;/sub&gt;",
                       r'<span style="color:#767676;font-size:12px">\1</span>', t)
            t = re.sub(r"&lt;code&gt;(.*?)&lt;/code&gt;", r"<code>\1</code>", t)
            t = re.sub(r"`([^`]+)`", r'<code style="background:#f3f3f3;padding:1px 4px">\1</code>', t)
            # Default link blue in a mail client reads as a web page, not a
            # digest. Ink-coloured text with a warm underline keeps the
            # headline readable as a headline and still obviously clickable.
            t = re.sub(
                r"\[([^\]]+)\]\(([^)]+)\)",
                r'<a href="\2" style="color:#1a1a1a;text-decoration:underline;'
                r'text-decoration-color:#c4740b;text-underline-offset:2px">\1</a>', t)
            t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
            t = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", t)
            return t

        if line.startswith("### "):
            out.append(f'<h3 style="margin:22px 0 4px;font-size:17px;line-height:1.3">{inline(line[4:])}</h3>')
        elif line.startswith("## "):
            out.append('<h2 style="margin:34px 0 10px;font-size:13px;letter-spacing:.1em;'
                       f'text-transform:uppercase;color:#c4740b">{inline(line[3:])}</h2>')
        elif line.startswith("# "):
            out.append(f'<h1 style="margin:0 0 12px;font-size:26px">{inline(line[2:])}</h1>')
        elif line.startswith("> "):
            out.append('<blockquote style="margin:8px 0;padding:0 0 0 12px;'
                       f'border-left:2px solid #ddd;color:#444">{inline(line[2:])}</blockquote>')
        elif line.startswith("| ") or set(line) <= set("|-: "):
            continue  # the feed table belongs in the repo, not in the email
        elif line.startswith("- "):
            out.append(f'<p style="margin:4px 0">• {inline(line[2:])}</p>')
        else:
            out.append(f'<p style="margin:8px 0">{inline(line)}</p>')

    return ('<div style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,'
            'Arial,sans-serif;line-height:1.55;color:#1a1a1a;max-width:640px;margin:0 auto;'
            'padding:24px 16px">' + "\n".join(out) + "</div>")


def to_text(md: str) -> str:
    """Plain-text fallback: the markdown with its HTML plumbing taken out."""
    text = re.sub(r"</?(?:details|summary|sub|code)>", "", md)
    return re.sub(r"\n{3,}", "\n\n", text)


def send_via_resend(subject: str, body: str, html_body: str | None = None) -> bool:
    """Send through Resend's HTTP API.

    This exists because app passwords need 2-Step Verification on the Google
    account, and that page simply is not offered to every account. An API key
    also grants less: it sends mail and nothing else, and deleting it touches
    nothing you own elsewhere.
    """
    key, to = os.environ["RESEND_API_KEY"], os.environ.get("DIGEST_TO")
    if not to:
        print("email: RESEND_API_KEY is set but DIGEST_TO is not — skipped. "
              "The digest is still written and committed.")
        return False

    sender = os.environ.get("DIGEST_FROM", "onboarding@resend.dev")
    payload = json.dumps({"from": sender, "to": [to], "subject": subject,
                          "html": html_body or to_html(body),
                          "text": to_text(body)}).encode()
    req = urllib.request.Request(
        "https://api.resend.com/emails", data=payload, method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode()).get("message", "")
        except Exception:
            pass
        if e.code == 403 and sender.endswith("@resend.dev"):
            print("email: Resend refused this recipient. The shared resend.dev sender can "
                  f"only send to the address your Resend account is registered under, and "
                  f"DIGEST_TO is {to}. Either make those match, or verify a domain and set "
                  "DIGEST_FROM to an address on it.", file=sys.stderr)
        else:
            print(f"email: Resend returned HTTP {e.code}. {detail}", file=sys.stderr)
        return False
    except (urllib.error.URLError, OSError) as e:
        print(f"email: not sent — {type(e).__name__}: {e}", file=sys.stderr)
        return False

    print(f"email: sent to {to} via Resend")
    return True


def send_email(subject: str, body: str, html_body: str | None = None) -> bool:
    """Send the digest, or say clearly why it did not.

    Two routes, because neither suits everyone. Resend wants an API key and no
    mail account at all; SMTP wants a mailbox you can log into, which on Gmail
    means an app password, which means 2-Step Verification, which is not
    offered to every account.

    All of it is optional. With nothing configured this skips and says so, and
    the digest is still written and committed either way.
    """
    if os.environ.get("RESEND_API_KEY"):
        return send_via_resend(subject, body, html_body)

    host, to = os.environ.get("SMTP_HOST"), os.environ.get("DIGEST_TO")
    if not host or not to:
        print("email: no RESEND_API_KEY, and no SMTP_HOST/DIGEST_TO either — skipped. "
              "The digest is still written and committed.")
        return False

    import smtplib
    from email.message import EmailMessage

    user, password = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASS")
    if user and not password:
        print(f"email: SMTP_USER is set but SMTP_PASS is not, so {host} will almost "
              "certainly refuse the connection. Trying anyway rather than guessing.",
              file=sys.stderr)

    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user or to, to
    # Text first, then the HTML alternative: a client that cannot render the
    # second shows the first, and this route used to send only the first.
    msg.set_content(to_text(body))
    msg.add_alternative(html_body or to_html(body), subtype="html")

    port = int(os.environ.get("SMTP_PORT", "587"))
    try:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls()
            if user and password:
                smtp.login(user, password)
            smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError as e:
        # The single most common cause, worth naming instead of dumping a code.
        print(f"email: {host} rejected the login ({e.smtp_code}). With Gmail this is "
              "almost always a normal account password where an app password is "
              "needed — see myaccount.google.com/apppasswords.", file=sys.stderr)
        return False
    except (smtplib.SMTPException, OSError) as e:
        print(f"email: not sent — {type(e).__name__}: {e}", file=sys.stderr)
        return False

    print(f"email: sent to {to}")
    return True


# ----------------------------------------------------------------------- main

def build(cfg: dict, now: dt.datetime, fetcher=fetch,
          market_fetcher=None) -> tuple[str, list[dict], list[str], dict]:
    window = dt.timedelta(days=cfg.get("window_days", 10))
    raw: list[dict] = []
    broken: list[str] = []
    for f in cfg["feeds"]:
        got = fetcher(f["url"])
        if got.body is None:
            broken.append(f"{f['name']} ({got.error or 'unreachable'})")
            print(f"  DEAD  {f['name']:<24} {got.error or 'unreachable'}", file=sys.stderr)
            continue
        items = parse_feed(got.body)
        if items is None:
            broken.append(f"{f['name']} (not a feed)")
            print(f"  DEAD  {f['name']:<24} answered, but not with XML", file=sys.stderr)
            continue
        # A firehose drowns everything else. arXiv cs.AI returned 581 items in
        # one run against 10 from Bank of Canada; without a cap, one feed owns
        # the digest no matter how the scoring is tuned.
        cap = cfg.get("max_items_per_feed", 30)
        kept = sorted(items, key=lambda i: i["published"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
                      reverse=True)[:cap]
        note = f" (capped from {len(items)})" if len(kept) < len(items) else ""
        print(f"  ok    {f['name']:<24} {len(kept)} items{note}", file=sys.stderr)
        for item in kept:
            if item["published"] and (now - item["published"]) > window:
                continue
            item.update(source=f["name"], source_class=f.get("source_class", "trade_press"),
                        topic=f.get("topic", "other"))
            raw.append(item)
    signals = [score(s, now, cfg) for s in dedupe(raw)]

    market_lines: list[str] = []
    moves, failed = None, None
    if cfg.get("markets", {}).get("watchlist"):
        moves, failed = markets.movers(cfg, now, market_fetcher or markets.fetch)
        for m in moves:
            print(f"  ok    {m.label:<24} {m.pct:+.2f}%", file=sys.stderr)
        for f in failed:
            print(f"  DEAD  {f}", file=sys.stderr)
        market_lines = markets.render(moves, failed, cfg)

    md = render(signals, broken, cfg, now, len(raw), market_lines)
    data = to_json(signals, broken, cfg, now, len(raw), moves, failed)
    return md, signals, broken, data


def run(cfg: dict, now: dt.datetime, fetcher=fetch,
        market_fetcher=None) -> tuple[str, list[dict], list[str]]:
    """The markdown view. build() is the whole result, site data included."""
    md, signals, broken, _ = build(cfg, now, fetcher, market_fetcher)
    return md, signals, broken


def check_feeds(cfg: dict) -> int:
    """Probe every configured feed, and every candidate under test, by name.

    The point is to replace a dead URL with one that has been observed to
    work, rather than with another guess. Candidates live in the config under
    "candidates" and are deleted once one of them has been promoted.
    """
    rows: list[tuple[str, str, str]] = []
    targets = ([(f["name"], f["url"], "live") for f in cfg["feeds"]]
               + [(c["name"], c["url"], "candidate") for c in cfg.get("candidates", [])])

    for name, url, kind in targets:
        got = fetch(url)
        if got.body is None:
            rows.append((kind, name, f"DEAD    {got.error}"))
            continue
        items = parse_feed(got.body)
        if items is None:
            rows.append((kind, name, "DEAD    answered, but not with a feed"))
        elif not items:
            rows.append((kind, name, "EMPTY   parsed as a feed, zero items"))
        else:
            newest = max((i["published"] for i in items if i["published"]), default=None)
            days = (dt.datetime.now(dt.timezone.utc) - newest).days if newest else None
            age = f", newest {days}d old" if days is not None else ""
            # A feed that parses but has not published in months is dead in the
            # way that matters. One probe turned up a WSJ feed whose newest item
            # was 674 days old; it would have passed as healthy forever.
            verdict = "STALE  " if days is not None and days > 90 else "OK     "
            rows.append((kind, name, f"{verdict} {len(items)} items{age}"))

    width = max(len(n) for _, n, _ in rows)
    for kind in ("live", "candidate"):
        subset = [r for r in rows if r[0] == kind]
        if not subset:
            continue
        print(f"\n{kind.upper()} FEEDS")
        for _, name, verdict in subset:
            print(f"  {name:<{width}}  {verdict}")

    live_rows = [r for r in rows if r[0] == "live"]
    dead = [n for k, n, v in live_rows if not v.startswith("OK")]
    stale = [n for k, n, v in live_rows if v.startswith("STALE")]
    print(f"\n{len(live_rows) - len(dead)} of {len(live_rows)} live feeds answered.")
    if dead:
        print("Not answering: " + ", ".join(dead))
    if stale:
        print("Answering but not publishing (>90d): " + ", ".join(stale))
    return 0


def check_images(cfg: dict) -> int:
    """Per feed: how many items yield a picture, and for those that yield
    none, the first item's raw XML.

    53% coverage on the first live run, with CNBC, Al Jazeera and TechCrunch
    at zero — which looks less like "these feeds carry no pictures" and more
    like a format the extractor does not read yet. Printing the XML is how
    that gets settled instead of guessed at.
    """
    for f in cfg["feeds"]:
        got = fetch(f["url"])
        if got.body is None:
            print(f"  DEAD  {f['name']:<26} {got.error}")
            continue
        items = parse_feed(got.body)
        if items is None:
            print(f"  DEAD  {f['name']:<26} not a feed")
            continue
        hits = [i for i in items if i["image"]]
        print(f"  {'ok  ' if hits else 'NONE'}  {f['name']:<26} "
              f"{len(hits)}/{len(items)} items have a picture")
        if not hits and items:
            try:
                root = ET.fromstring(got.body)
                for el in root.iter():
                    if el.tag.split("}")[-1] in ("item", "entry"):
                        raw = ET.tostring(el, encoding="unicode")[:1100]
                        print("        " + raw.replace("\n", " ")[:1100])
                        break
            except ET.ParseError:
                pass
    return 0


def check_markets(cfg: dict) -> int:
    """Probe every watchlist symbol against every provider and report.

    Same reason --check-feeds exists. The first live run of this probe found
    0 of 17 symbols usable: Stooq serves GitHub's runners a browser HTML page
    instead of CSV. No offline test could have known that, and without the
    probe it would have arrived as a Monday email claiming nothing answered.
    """
    now = dt.datetime.now(dt.timezone.utc)
    mk = cfg.get("markets") or {}
    wl = mk.get("watchlist", [])
    if not wl:
        print("no watchlist configured")
        return 0
    chosen = mk.get("provider", "stooq")
    end = now.date()
    start = end - dt.timedelta(days=int(mk.get("window_days", 7)) + 6)

    for name in sorted(markets.PROVIDERS):
        prov = markets.PROVIDERS[name]
        mark = "  <- configured" if name == chosen else ""
        print(f"\n=== {name} ==={mark}")
        live = 0
        for entry in wl:
            sym = entry.get(prov.key) or entry.get("symbol")
            label = entry.get("label", sym or "?")
            if not sym:
                print(f"  ----  {label:<16} no {name} symbol configured")
                continue
            got = markets.fetch(prov.url(sym, start, end))
            if got.body is None:
                print(f"  DEAD  {label:<16} {sym:<10} {got.error}")
                continue
            series = prov.parse(got.body)
            if series is None:
                peek = got.body.decode("utf-8", "replace").strip().replace("\n", " ")[:70]
                print(f"  DEAD  {label:<16} {sym:<10} not a price series: {peek!r}")
                continue
            if len(series) < 2:
                print(f"  THIN  {label:<16} {sym:<10} {len(series)} close(s) in the window")
                continue
            live += 1
            pct = (series[-1][1] - series[0][1]) / series[0][1] * 100
            print(f"  ok    {label:<16} {sym:<10} {len(series)} closes, "
                  f"{series[0][0]} {series[0][1]:,.2f} -> {series[-1][0]} "
                  f"{series[-1][1]:,.2f} ({pct:+.1f}%)")
        print(f"  -- {live} of {len(wl)} usable via {name}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(os.path.dirname(__file__), "feeds.json"))
    ap.add_argument("--out-dir", default=os.path.join(os.path.dirname(__file__), "..", "archive"))
    ap.add_argument("--site-dir", default=os.path.join(os.path.dirname(__file__), "..", "site"))
    ap.add_argument("--email", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="print, write nothing")
    ap.add_argument("--check-feeds", action="store_true",
                    help="probe every feed and candidate URL and report, fetch nothing else")
    ap.add_argument("--check-markets", action="store_true",
                    help="probe every watchlist symbol and report, fetch nothing else")
    ap.add_argument("--check-floors", action="store_true",
                    help="re-read the published digest and fail if it decayed")
    ap.add_argument("--check-images", action="store_true",
                    help="report picture coverage per feed, and the raw XML of those with none")
    args = ap.parse_args()

    with open(args.config) as fh:
        cfg = json.load(fh)
    if args.check_feeds:
        return check_feeds(cfg)
    if args.check_markets:
        return check_markets(cfg)
    if args.check_images:
        return check_images(cfg)
    if args.check_floors:
        # Reads what was published rather than rebuilding it, so the thing
        # being judged is the thing that went out. Runs after the commit, so
        # a bad week is still recorded; the run going red is the point.
        site = os.path.join(args.site_dir, "latest.json")
        try:
            with open(site) as fh:
                published = json.load(fh)
        except OSError as e:
            print(f"floors: cannot read {site} — {e}", file=sys.stderr)
            return 1
        breaches = check_floors(published, cfg)
        if not breaches:
            print("floors: all clear")
            return 0
        for line in breaches:
            print(f"floors: {line}", file=sys.stderr)
        print(f"\n{len(breaches)} floor(s) crossed. The digest was still written "
              f"and committed — this is the alarm, not a rollback.", file=sys.stderr)
        return 1

    now = dt.datetime.now(dt.timezone.utc)
    md, signals, broken, data = build(cfg, now)

    if args.dry_run:
        print(md)
        return 0

    os.makedirs(args.out_dir, exist_ok=True)
    path = os.path.join(args.out_dir, f"{now:%Y-%m-%d}.md")
    with open(path, "w") as fh:
        fh.write(md)

    # The page reads these. latest.json is what index.html loads on open;
    # the dated copy is so an old week keeps working after a new one lands,
    # and index.json is the archive picker.
    os.makedirs(args.site_dir, exist_ok=True)
    for name in (f"{now:%Y-%m-%d}.json", "latest.json"):
        with open(os.path.join(args.site_dir, name), "w") as fh:
            json.dump(data, fh, separators=(",", ":"))
    dated = sorted(f[:-5] for f in os.listdir(args.site_dir)
                   if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", f))
    with open(os.path.join(args.site_dir, "index.json"), "w") as fh:
        json.dump({"editions": list(reversed(dated))}, fh)

    print(f"\nwrote {path} — {len(signals)} signals, {len(broken)} feeds unreachable")
    print(f"wrote {args.site_dir}/latest.json — {len(dated)} edition(s) on the site")

    if args.email:
        send_email(f"Digest — {now:%Y-%m-%d}", email_markdown(data, cfg),
                   email_html(data, cfg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
