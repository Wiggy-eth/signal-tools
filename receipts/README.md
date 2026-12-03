# receipts

Read a piece of writing back to yourself before you publish it.

It finds the sentences that assert something about the world, and asks whether
you can back them.

```bash
python3 receipts/receipts.py --scan --explain post.md
python3 receipts/receipts.py --scan --strict draft.md     # also superlatives and absolutes
python3 receipts/receipts.py --stale 180 content/         # gate mode, over a folder
```

## What is this actually for

Anything you publish with your name on it where being wrong is embarrassing or
expensive. A cover letter. A LinkedIn post. A blog post. A README. A pitch.

The specific failure it is built around: you write "conversion went up 34%"
because you remember seeing it somewhere, it ships, and three weeks later
someone asks where that number came from and you cannot answer. Not because you
lied — because you never wrote down where you got it.

## Four things it looks for

| | Example | Why it matters |
|---|---|---|
| **numbers** | `34%`, `$1,200`, `3x`, `12,000 users` | The easiest thing in the world for a reader to catch you on |
| **superlatives** | "the first", "the only", "the fastest" | These are claims about *everyone else*, not about you |
| **absolutes** | "always", "never", "every", "guaranteed" | One counterexample makes it false |
| **hand-waving** | "studies show", "experts say", "it's well known" | An unnamed authority adds no weight and invites "which ones?" |

Numbers and hand-waving are on by default. Superlatives and absolutes need
`--strict`, because in a casual draft they are usually fine.

## Two modes

### Scan — no setup

```bash
python3 receipts/receipts.py --scan post.md
```

Lists what it found and exits 0. No front matter, no config, any `.md` or
`.txt` file. **Nothing it prints is an error.** It is a list of what you are on
the hook for, so you can decide which ones you actually want to defend.

### Gate — for things that must not be wrong

```bash
python3 receipts/receipts.py post.md
```

Every assertion must be declared in front matter, or it exits 1:

```yaml
---
title: Why we switched
claims:
  - text: "Build times dropped 34%"
    source: "https://example.com/ci-dashboard"
    checked: "2026-11-28"
---
```

`claims: none` is a perfectly good answer and passes. What fails is *silence* —
a file with front matter that never mentions claims at all — because silence is
how unsourced numbers get published.

`--stale 180` flags claims you last checked more than 180 days ago. "I checked
it once" decays, and this is the flag that says so.

`--check-sources` fetches every source URL and reports the dead ones. It falls
back to GET when a site refuses HEAD, which plenty do.

## What it refuses to flag

This matters more than what it catches. A checker that cries wolf gets switched
off inside a week, and a switched-off checker is worse than none:

- years (`2019`, `2026`)
- numbers under 100 ("there are 3 of us")
- anything in a code fence or inline backticks
- version numbers and query strings inside URLs
- `34%` counted once, not twice for matching two patterns

And an explicit escape hatch, because sometimes it is genuinely wrong:

```markdown
Trimmed from 340 words. <!-- receipts: ignore word count, not a claim -->
```

## What it cannot do

**It cannot tell you whether a claim is true.** That needs you opening the
source. It checks that every assertion is *accounted for* — that at some point
you looked it up and wrote down where — which is the part a program can own.

Treating a green run as "this is factual" would be exactly the mistake the tool
exists to prevent.

## Tests

38 of them. The interesting ones are in `TestDoesNotCryWolf`, because the
false-positive behaviour is what decides whether anyone keeps using it, and
`TestItCanActuallyFail` — a gate that cannot be made to fail is not a gate.
