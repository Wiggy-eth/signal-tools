#!/usr/bin/env python3
"""Receipts — read a piece of writing back to yourself before you publish it.

It finds the sentences that assert something about the world and asks whether
you can back them. Four kinds:

  numbers       "conversion went up 34%", "$1.2M in pipeline", "3x faster"
  superlatives  "the first", "the only", "the largest", "the fastest"
  absolutes     "always", "never", "every", "guaranteed", "no one"
  hand-waving   "studies show", "experts say", "it is widely known"

Two ways to run it.

  SCAN  — `receipts.py --scan post.md`
          Lists every assertion it found and shuts up. No setup, no front
          matter, works on any text file. Use it as a last read before you
          hit publish: these are the sentences someone could ask you about.

  GATE  — `receipts.py post.md`
          Requires the file to declare its claims in front matter, and exits
          non-zero if an assertion is not accounted for. Use it in CI on a
          blog, a docs site, anything where being wrong in public is costly.

What it CANNOT do is tell you whether a claim is true. That needs you opening
the source. This checks that every assertion is *accounted for* — that you
looked it up at some point and wrote down where — which is the part a program
can own. The `--stale` flag exists because "I checked it once" decays.

Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request

# --------------------------------------------------------------- structure

FM = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)
FENCE = re.compile(r"^\s*(```|~~~)")
IGNORE = re.compile(r"<!--\s*receipts:\s*ignore\s+(?P<reason>[^>]+?)\s*-->")
INLINE_CODE = re.compile(r"`[^`]*`")
URL = re.compile(r"https?://[^\s)\]<>\"']+")

# --------------------------------------------------------------- assertions

NUMBER_SHAPES = [
    ("percentage", re.compile(r"\b\d{1,3}(?:\.\d+)?\s?%")),
    ("currency",   re.compile(r"[$£€]\s?\d[\d,]*(?:\.\d+)?\s?(?:k|m|bn|b|million|billion)?", re.I)),
    ("multiple",   re.compile(r"\b\d{1,3}(?:\.\d+)?x\b", re.I)),
    ("count",      re.compile(r"\b\d{1,3}(?:,\d{3})+\b|\b\d{3,}\b")),
]

SUPERLATIVE = re.compile(
    r"\b(?:the\s+)?(?:first|only|best|worst|largest|biggest|smallest|fastest|"
    r"slowest|cheapest|leading|number\s+one|#1|most\s+\w+|least\s+\w+)\b", re.I)

ABSOLUTE = re.compile(
    r"\b(?:always|never|every\s+\w+|all\s+\w+|none\s+of|no\s+one|nobody|"
    r"everyone|guaranteed|impossible|zero\s+\w+|100\s?%\s+of)\b", re.I)

HANDWAVE = re.compile(
    r"\b(?:studies\s+show|research\s+shows?|experts?\s+(?:say|agree)|"
    r"it(?:'s|\s+is)\s+(?:well[\s-]known|widely\s+(?:known|believed|accepted))|"
    r"sources\s+say|many\s+(?:people|companies|experts)|most\s+(?:people|companies)|"
    r"data\s+shows?|science\s+says?|everyone\s+knows)\b", re.I)

# Things that look like assertions but are not. A checker that cries wolf gets
# switched off inside a week, and a switched-off checker is worse than none.
YEARISH = re.compile(r"^(?:1[89]|20)\d{2}$")
NOT_SUPERLATIVE = re.compile(r"\bfirst\s+(?:draft|pass|time\s+i|thing|step|person\s+singular)\b", re.I)

KINDS = {
    "percentage": "number", "currency": "number",
    "multiple": "number", "count": "number",
    "superlative": "superlative", "absolute": "absolute", "handwave": "hand-waving",
}

ADVICE = {
    "number": "Say where it came from, or cut it. A number with no source is "
              "the single easiest thing for a reader to catch you on.",
    "superlative": "\"First\" and \"only\" are claims about everyone else, not "
                   "about you. Either you have checked, or you should soften it.",
    "absolute": "One counterexample makes this false. \"Usually\" costs you "
                "nothing and cannot be disproved by a single reply.",
    "hand-waving": "Name the study, or drop the appeal. An unnamed authority "
                   "adds no weight and invites \"which ones?\".",
}


# --------------------------------------------------------------- extraction

def strip_noise(line: str) -> str:
    """Code and URLs are not prose. Version numbers and query strings are not
    claims about the world."""
    line = INLINE_CODE.sub(" ", line)
    return URL.sub(" ", line)


def normalise(token: str) -> str:
    n = re.sub(r"[^\d.]", "", token)
    return n[:-2] if n.endswith(".0") else n


def numbers(text: str) -> set[str]:
    """Every number in a blob, normalised, so '$1,840' and '1840' match."""
    out = set()
    for raw in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
        n = raw.replace(",", "")
        out.add(n[:-2] if n.endswith(".0") else n)
    return out


def assertions(body: str, start_line: int, strict: bool) -> list[dict]:
    """Every checkable assertion in the prose, with its line."""
    found: list[dict] = []
    in_fence = False

    for i, raw in enumerate(body.splitlines(), start=start_line):
        if FENCE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence or IGNORE.search(raw):
            continue
        line = strip_noise(raw)

        for kind, rx in NUMBER_SHAPES:
            for tok in rx.findall(line):
                n = normalise(tok)
                if not n or (kind == "count" and YEARISH.match(n)):
                    continue
                found.append({"line": i, "shape": kind, "kind": "number",
                              "token": tok.strip(), "value": n, "text": raw.strip()[:140]})

        for shape, rx in (("superlative", SUPERLATIVE), ("absolute", ABSOLUTE)):
            if not strict:
                continue
            for tok in rx.findall(line):
                if NOT_SUPERLATIVE.search(line):
                    continue
                found.append({"line": i, "shape": shape, "kind": KINDS[shape],
                              "token": tok.strip(), "value": None, "text": raw.strip()[:140]})

        for tok in HANDWAVE.findall(line):
            found.append({"line": i, "shape": "handwave", "kind": "hand-waving",
                          "token": tok.strip(), "value": None, "text": raw.strip()[:140]})

    # One finding per line per kind. Three percentages in one sentence is one
    # thing to go and check, not three.
    seen, deduped = set(), []
    for f in found:
        key = (f["line"], f["kind"], f["value"] or f["token"].lower())
        if key in seen:
            continue
        seen.add(key)
        deduped.append(f)
    return deduped


# --------------------------------------------------------------- the gate

def split_front_matter(src: str) -> tuple[str, str, int]:
    m = FM.match(src)
    if not m:
        return "", src, 1
    return m.group(1), src[m.end():], src[: m.end()].count("\n") + 1


def declared_claims(front: str) -> list[dict]:
    """Pull `- text: ... / source: ... / checked: ...` entries out of the front
    matter without needing a YAML library."""
    claims: list[dict] = []
    cur: dict | None = None
    in_claims = False
    for line in front.splitlines():
        if re.match(r"^\s*claims\s*:", line):
            in_claims = True
            continue
        if in_claims and re.match(r"^\S", line):
            break
        if not in_claims:
            continue
        if re.match(r"^\s*-\s", line):
            cur = {}
            claims.append(cur)
            line = re.sub(r"^\s*-\s", "  ", line)
        m = re.match(r"^\s+(text|source|checked|note)\s*:\s*(.+?)\s*$", line)
        if m and cur is not None:
            cur[m.group(1)] = m.group(2).strip().strip('"\'')
    return [c for c in claims if c]


def declares_none(front: str) -> bool:
    return bool(re.search(r"^\s*claims\s*:\s*none\b", front, re.M | re.I))


def has_claims_key(front: str) -> bool:
    return bool(re.search(r"^\s*claims\s*:", front, re.M))


def backed_values(claims: list[dict]) -> set[str]:
    out: set[str] = set()
    for c in claims:
        out |= numbers(f"{c.get('text', '')} {c.get('note', '')}")
    return out


def source_age(claim: dict, today: dt.date) -> int | None:
    raw = claim.get("checked", "")
    try:
        return (today - dt.date.fromisoformat(raw)).days
    except ValueError:
        return None


def head(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(url, method="HEAD", headers={
        "User-Agent": "receipts/1.0 (link check; +https://github.com/)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return "ok" if r.status < 400 else f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        # Plenty of sites refuse HEAD but serve GET perfectly well.
        if e.code in (403, 405):
            try:
                g = urllib.request.Request(url, headers={"User-Agent": "receipts/1.0"})
                with urllib.request.urlopen(g, timeout=timeout) as r:
                    return "ok" if r.status < 400 else f"HTTP {r.status}"
            except Exception:
                return f"HTTP {e.code}"
        return f"HTTP {e.code}"
    except Exception as e:
        return f"{type(e).__name__}"


def check_file(path: str, strict: bool, stale_days: int | None,
               check_sources: bool, scan_only: bool) -> dict:
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    front, body, start = split_front_matter(src)
    rel = os.path.relpath(path)
    today = dt.date.today()

    found = assertions(body, start, strict)
    result = {"file": rel, "assertions": found, "unaccounted": [],
              "stale": [], "dead_sources": [], "structural": []}

    if scan_only:
        return result

    if not front.strip():
        result["structural"].append(
            {"line": 1, "kind": "no-front-matter",
             "detail": "no front matter, so nothing is declared"})
        result["unaccounted"] = found
        return result

    claims = declared_claims(front)

    if not has_claims_key(front):
        result["structural"].append(
            {"line": 1, "kind": "no-claims-key",
             "detail": "declares neither a claims: list nor claims: none — "
                       "silence is how unsourced lines get published"})

    if not declares_none(front):
        backed = backed_values(claims)
        declared_text = " ".join(c.get("text", "").lower() for c in claims)
        for f in found:
            if f["kind"] == "number":
                if f["value"] not in backed:
                    result["unaccounted"].append(f)
            else:
                if f["token"].lower() not in declared_text:
                    result["unaccounted"].append(f)

    if stale_days is not None:
        for c in claims:
            age = source_age(c, today)
            if age is None:
                result["stale"].append({"claim": c.get("text", "?"),
                                        "detail": "no valid checked: date (use YYYY-MM-DD)"})
            elif age > stale_days:
                result["stale"].append({"claim": c.get("text", "?"),
                                        "detail": f"last checked {age} days ago"})

    if check_sources:
        for c in claims:
            for u in URL.findall(c.get("source", "")):
                verdict = head(u)
                if verdict != "ok":
                    result["dead_sources"].append({"url": u, "verdict": verdict,
                                                   "claim": c.get("text", "?")})
    return result


# --------------------------------------------------------------- reporting

def collapse_repeats(found: list[dict]) -> list[tuple[dict, int]]:
    """One habit is one finding, not nine.

    Running this on its own documentation turned up the word "never" thirty-three
    times, which reads as a broken tool rather than as the one note it actually
    is. Numbers are never collapsed: two different figures are two different
    things to go and check, even on the same page.
    """
    out: list[tuple[dict, int]] = []
    index: dict[tuple[str, str], int] = {}
    for a in found:
        if a["kind"] == "number":
            out.append((a, 0))
            continue
        # "every row" and "every suppression" are the same habit: the pattern
        # captures a trailing word, so collapse on the leading one.
        key = (a["kind"], a["token"].lower().split()[0] if a["token"].split() else a["token"])
        if key in index:
            i = index[key]
            out[i] = (out[i][0], out[i][1] + 1)
            continue
        index[key] = len(out)
        out.append((a, 0))
    return out


def report(results: list[dict], strict: bool, scan_only: bool, explain: bool) -> int:
    total = sum(len(r["assertions"]) for r in results)

    if scan_only:
        print(f"receipts — scan of {len(results)} file(s)\n")
        if not total:
            print("Nothing that asserts a fact about the world. Either it is pure "
                  "opinion, or it is vaguer than you meant it to be.")
            return 0
        for r in results:
            if not r["assertions"]:
                continue
            print(f"  {r['file']}")
            for a, repeats in collapse_repeats(r["assertions"]):
                more = f"   (+{repeats} more like it)" if repeats else ""
                print(f"    line {a['line']:>4}  {a['kind']:<12} {a['token']}{more}")
                print(f"              {a['text']}")
                if explain:
                    print(f"              → {ADVICE[a['kind']]}")
            print()
        by_kind: dict[str, int] = {}
        for r in results:
            for a in r["assertions"]:
                by_kind[a["kind"]] = by_kind.get(a["kind"], 0) + 1
        distinct = sum(len(collapse_repeats(r["assertions"])) for r in results)
        print(f"{total} assertion(s)"
              + (f", {distinct} distinct" if distinct != total else "")
              + ": " + ", ".join(f"{n} {k}" for k, n in sorted(by_kind.items())))
        print("\nThese are the sentences a reader could ask you to back up.")
        print("Nothing here is wrong. It is a list of what you are on the hook for.")
        return 0

    problems = sum(len(r["unaccounted"]) + len(r["structural"])
                   + len(r["stale"]) + len(r["dead_sources"]) for r in results)
    print(f"receipts — {len(results)} file(s), {total} assertion(s) found\n")

    if not problems:
        print("Everything is accounted for.\n")
        print("That means every assertion traces to a declared claim. It does NOT")
        print("mean the claims are true — that still needs you opening the source.")
        return 0

    for r in results:
        bits = r["structural"] + r["unaccounted"] + r["stale"] + r["dead_sources"]
        if not bits:
            continue
        print(f"  {r['file']}")
        for s in r["structural"]:
            print(f"    FAIL  line {s['line']:>4}  {s['kind']}")
            print(f"              {s['detail']}")
        for a in r["unaccounted"]:
            print(f"    FAIL  line {a['line']:>4}  undeclared {a['kind']}: {a['token']}")
            print(f"              {a['text']}")
            if explain:
                print(f"              → {ADVICE[a['kind']]}")
        for s in r["stale"]:
            print(f"    STALE       {s['detail']}")
            print(f"              {s['claim'][:100]}")
        for d in r["dead_sources"]:
            print(f"    DEAD        {d['verdict']}  {d['url']}")
            print(f"              backs: {d['claim'][:90]}")
        print()

    print(f"{problems} thing(s) to resolve.\n")
    print("For each one, pick a real option — rewording the sentence so the")
    print("checker stops seeing it is not one of them:")
    print("  1. declare it, with where you got it and the date you checked")
    print("  2. cut it")
    print("  3. soften it until it is no longer a factual claim")
    print("  4. if it genuinely is not a claim, put this at the end of the line:")
    print("     <!-- receipts: ignore <why> -->")
    if not strict:
        print("\n(Running without --strict, so superlatives and absolutes were skipped.)")
    return 1


def collect(roots: list[str]) -> list[str]:
    files: list[str] = []
    for root in roots:
        if os.path.isfile(root):
            files.append(root)
            continue
        for dirpath, dirnames, names in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            files += [os.path.join(dirpath, n) for n in sorted(names)
                      if n.endswith((".md", ".markdown", ".txt"))]
    return sorted(files)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Find the sentences in a piece of writing that assert "
                    "something about the world, and check you can back them.")
    ap.add_argument("paths", nargs="*", default=["."],
                    help="files or directories (default: the current one)")
    ap.add_argument("--scan", action="store_true",
                    help="just list the assertions; require no declarations")
    ap.add_argument("--strict", action="store_true",
                    help="also flag superlatives and absolutes, not only numbers")
    ap.add_argument("--explain", action="store_true",
                    help="say why each one is worth a second look")
    ap.add_argument("--stale", type=int, metavar="DAYS",
                    help="flag declared claims last checked more than DAYS ago")
    ap.add_argument("--check-sources", action="store_true",
                    help="fetch every source URL and report the dead ones")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    files = collect(args.paths)
    if not files:
        print("No .md or .txt files found in: " + ", ".join(args.paths), file=sys.stderr)
        return 2

    results = [check_file(f, args.strict, args.stale, args.check_sources, args.scan)
               for f in files]

    if args.json:
        problems = sum(len(r["unaccounted"]) + len(r["structural"])
                       + len(r["stale"]) + len(r["dead_sources"]) for r in results)
        print(json.dumps({"files": results, "problems": problems}, indent=2))
        return 0 if args.scan else (1 if problems else 0)

    return report(results, args.strict, args.scan, args.explain)


if __name__ == "__main__":
    raise SystemExit(main())
