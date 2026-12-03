# digest

A weekly email instead of forty open tabs.

```bash
python3 digest/digest.py --dry-run        # print it, write nothing
python3 digest/digest.py                  # write archive/YYYY-MM-DD.md
python3 digest/digest.py --email          # ...and send it
python3 digest/digest.py --check-feeds    # probe every URL, report by name
python3 digest/digest.py --check-markets  # probe every ticker, every provider
```

Standard library only. No `pip install`, nothing to keep up to date.

The email opens with an overview — the three highest-scoring stories, the
watchlist's best and worst movers for the week, and a count of which
configured keywords recurred — then the ranked rest grouped by topic. The
method and the dead-feed report sit at the bottom.

## What it does

1. Fetches every feed in [`feeds.json`](feeds.json) — RSS and Atom, no parser library.
2. Keeps the newest `max_items_per_feed` from each (30), so one firehose cannot
   own the digest. arXiv cs.AI returned 581 items in one run against 10 from the
   Bank of Canada; no amount of scoring tuning fixes that.
3. Drops anything outside the window (7 days).
4. Collapses near-duplicate headlines using Jaccard similarity on stopword-stripped
   tokens, so four outlets running the same story become one entry — and keeps the
   **most primary** source as the canonical one.
5. Scores what it can count honestly.
6. Groups by topic and shows the top `max_per_topic` (6) in each, because the
   first live run put 684 items above the threshold and that is not a digest.
   No more than `max_per_source_per_topic` (2) from one outlet, and never more
   than **half a topic** from one outlet even when nothing else qualifies —
   because the run after that filled all six Technological slots with arXiv
   papers. arXiv is research-class, so every preprint starts two source points
   ahead of The Verge, and on a normal day it is the only tech feed with
   anything above the threshold. Correct by the arithmetic, useless as a
   digest. A short topic is more honest than a topic that is one outlet
   wearing a hat.
   Everything left out is counted and listed, never silently dropped.

## The score, and what it deliberately is not

Four components, out of 12, shown on every item:

| | |
|---|---|
| **recency** 0–3 | ≤2 days, ≤5 days, ≤10 days |
| **source** 0–3 | how close the source is to the thing itself |
| **keywords** 0–3 | hits against your own lexicon |
| **spread** 0–3 | how many independent outlets carried it |

That is the whole ranking. It is a reading order, not an opinion. There is no
"importance" score, because importance needs judgement and a number that
pretended to have judgement would be worse than no number.

`source_class` is about **proximity, not prestige**:

| class | weight | what it means |
|---|---|---|
| `primary` | 3 | the body that did the thing — a central bank, an agency, a filing |
| `research` | 3 | a paper, a dataset, a statistical release |
| `major_press` | 2 | a newsroom with a corrections policy |
| `trade_press` | 1 | covers one subject closely |
| `blog` | 1 | one person with an opinion, sometimes the best source there is |
| `aggregator` | 1 | a feed of other people's links |

## Making it yours

Edit [`feeds.json`](feeds.json). Add feeds with a `topic` and a `source_class`; add topics to
the `topics` map; put words you care about in `keyword_lexicon`. The lexicon is
the knob that actually changes what surfaces — the rest is plumbing.

Then check your URLs actually work, because about half of the ones you would
guess do not:

```bash
python3 digest/digest.py --check-feeds
```

```
LIVE FEEDS
  Federal Reserve press     OK      20 items, newest 1d old
  BLS releases              DEAD    HTTP 403
  CBC Politics              DEAD    timed out after 25s, 2 attempts
CANDIDATE FEEDS
  SEC press releases        OK      25 items, newest 0d old
  WSJ markets               STALE   20 items, newest 674d old
```

`STALE` matters as much as `DEAD`. A feed that parses perfectly but has not
published in two years would pass as healthy forever — the real probe turned
up exactly that, which is why the verdict exists.

Timeouts get one retry; a 403 does not, because it means the same thing the
second time and retrying it only makes the run slower.

Put candidate URLs in a `candidates` array to test replacements before
promoting one. A feed with no working URL goes in `blocked` with the reason and
the date probed — **listed, not deleted**, because a source you cannot reach is
a known gap and a gap you have written down is not the same as one you forgot.

## Email

All of this is optional. With nothing set the workflow still runs and still
commits the digest to `archive/` — it just does not send it.

Two routes, because neither suits everyone.

### Resend (no mail account needed)

| Secret | Value |
|---|---|
| `RESEND_API_KEY` | from [resend.com](https://resend.com) |
| `DIGEST_TO` | where to send it |
| `DIGEST_FROM` | optional; defaults to `onboarding@resend.dev` |

The default sender is Resend's shared test address, which **can only send to
the address your Resend account is registered under**. That is fine if you are
mailing yourself. To send anywhere else, verify a domain and set `DIGEST_FROM`
to an address on it. A 403 for this reason says so in the log rather than
printing a status code.

Use this route if `myaccount.google.com/apppasswords` tells you the setting is
not available for your account — Google only offers app passwords once
2-Step Verification is on, and not to every account even then. An API key also
grants strictly less: it sends mail and nothing else, and deleting it touches
nothing else you own.

### SMTP

| Secret | Example |
|---|---|
| `SMTP_HOST` | `smtp.gmail.com` |
| `SMTP_PORT` | `587` |
| `SMTP_USER` | your address |
| `SMTP_PASS` | **an app password, never your account password** |
| `DIGEST_TO` | where to send it |

`SMTP_PASS` is only needed if the server wants a login — a relay on your own
network may not. Every hosted provider does, and Gmail will refuse the
connection without one. A rejected login names that as the likely cause
instead of printing a bare 535.

`RESEND_API_KEY` wins if both are configured.

### What the email looks like

The digest is markdown and your mail client is not a markdown reader, so it is
converted: headings, links and quotes survive, the per-item arithmetic becomes
small grey text, and the feed table and the below-threshold list stay in the
repository where they belong. A plain-text alternative goes in the same
message for clients that want one.

The converter is about sixty lines and handles exactly what `render()` emits,
because a general markdown parser is a dependency and a whole class of bugs
for a document whose author is the function upstairs. It escapes before it
formats, so a headline containing `<script>` arrives as text.

## What the tests cover, and what they cannot

66 tests: both feed formats, the window, cross-source dedupe, canonical-source
selection, the score arithmetic, topic grouping, dead-feed reporting, and that
the shipped config is internally consistent.

**They cannot tell you whether a feed URL is right.** Nothing offline can. That
is what `--check-feeds` and the first scheduled run are for.

## Markets

A 17-ticker watchlist, in [`feeds.json`](feeds.json) under `markets`. Each
entry carries one symbol per provider, because they disagree:

```json
{ "label": "S&P 500", "stooq": "^spx", "yahoo": "^GSPC" }
```

`provider` picks one. `--check-markets` probes **every** provider for every
ticker and prints what each returned, so the choice is made from observed
behaviour rather than a guess — which matters, because the first provider
chosen here returned 0 of 17 from CI while passing every offline test.

The change is computed from two closes: the last close before the window
opens, and the last close inside it. Both are printed next to the
percentage. Reaching back past the window is deliberate — a Monday digest
still needs something to compare against across a long weekend.

`parse_yahoo` and `parse_history` both return `None` for a body that is not
a price series and `[]` for a real answer with no trading days in it. Those
two are not the same thing, and collapsing them is how a blocked endpoint
turns into a week where every stock was flat.
