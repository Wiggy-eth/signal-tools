# digest

A weekly email instead of forty open tabs.

```bash
python3 digest/digest.py --dry-run        # print it, write nothing
python3 digest/digest.py                  # write archive/YYYY-MM-DD.md
python3 digest/digest.py --email          # ...and send it
python3 digest/digest.py --check-feeds    # probe every URL, report by name
```

Standard library only. No `pip install`, nothing to keep up to date.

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

Set five repository secrets and the Monday workflow sends it:

All five are optional. With none of them set the workflow still runs and still
commits the digest — it just does not send it. `SMTP_PASS` is only required if
your server wants a login, which every hosted provider does.

| Secret | Example |
|---|---|
| `SMTP_HOST` | `smtp.gmail.com` |
| `SMTP_PORT` | `587` |
| `SMTP_USER` | your address |
| `SMTP_PASS` | **an app password, never your account password** |
| `DIGEST_TO` | where to send it |

Without them the workflow still runs and commits the digest to `archive/`. It
just does not send.

## What the tests cover, and what they cannot

51 tests: both feed formats, the window, cross-source dedupe, canonical-source
selection, the score arithmetic, topic grouping, dead-feed reporting, and that
the shipped config is internally consistent.

**They cannot tell you whether a feed URL is right.** Nothing offline can. That
is what `--check-feeds` and the first scheduled run are for.
