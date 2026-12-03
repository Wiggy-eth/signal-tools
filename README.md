# signal-tools

Three small automations I built because I wanted them, not because anything
asked for them.

[![tests](https://github.com/Wiggy-eth/signal-tools/actions/workflows/tests.yml/badge.svg)](https://github.com/Wiggy-eth/signal-tools/actions/workflows/tests.yml)
[![digest](https://github.com/Wiggy-eth/signal-tools/actions/workflows/digest.yml/badge.svg)](https://github.com/Wiggy-eth/signal-tools/actions/workflows/digest.yml)

| | What it does | Run it |
|---|---|---|
| **[digest](digest/)** | Reads 24 feeds across finance, politics, environment and tech plus a 17-ticker watchlist, ranks what it finds and publishes it as a searchable page. A short email on Monday points at it. | [Live page](https://wiggy-eth.github.io/signal-tools/) |
| **[receipts](receipts/)** | Reads a piece of writing back to you and finds every sentence that asserts something about the world — numbers, superlatives, absolutes, "studies show". | CLI, or a CI check |
| **[triage](triage/)** | Ranks notifications by how fast they start costing something, what they cost, whether you can act, and how often that kind has been nothing. 20 notifications → 3 interruptions. | [Live tool](https://wiggy-eth.github.io/signal-tools/triage/), CLI, or an adapter |

**240 tests.** No dependencies — Python standard library and plain Node, so
there is nothing to install and nothing to keep up to date.

```bash
cd tests && python3 -m unittest discover    # 209
node tests/triage.test.js                   # 31
```

---

## digest

[**wiggy-eth.github.io/signal-tools**](https://wiggy-eth.github.io/signal-tools/) —
one page instead of forty open tabs, rebuilt every Monday.

Filter by topic, search, sort by score or by date, and open any item's score
to see the four numbers behind it. Below-threshold items are one toggle away
rather than hidden, because "what did you leave out" should not require
cloning the repo.

The email was the first attempt at this and it was the wrong shape: it was
the whole digest, and a mail client cannot filter, search or sort any of it.
It is now the overview and nothing more — the top story in each topic with
its picture, the biggest movers, the next eight headlines, and a link to the
page for the rest.

It is built as its own thing rather than converted from the markdown, because
a mail client is not a browser and the differences are not cosmetic. There is
no JavaScript in any of them, so everything interactive lives on the page and
only on the page. Most of them block remote images until the reader asks for
them, so every picture carries its source as alt text and every item without
one gets a tinted block instead — the same tint the page uses, which a test
checks by running the page's own hash under Node and comparing. And Outlook
on Windows still lays out with Word, so the two columns are real table cells
and stack through one media query, not flexbox or grid.

```bash
python3 digest/digest.py --dry-run
```

The ranking is four things it can count honestly, shown on every single item:

```
recency 3/3 · source 3/3 (primary) · keywords 2/3 (rates_inflation, canada) · spread 2/3 (also: CNBC, The Hill)
```

It does **not** try to tell you what is interesting. It gives you a reading
order and shows its working. Anything that would require judgement is left
out rather than faked.

The page and the email both open with the highest scorer in each topic and the watchlist's
best and worst movers over the week, so there is something to read in ten
seconds. One per topic, not the top four overall — the financial feeds are
the most primary-class, so taking the top four outright gave an overview of
a four-topic week that was four financial stories. The first version of it opened with two paragraphs of method and
then twenty-two article summaries, which is a reading list, not a digest.

Prices come from Yahoo's chart endpoint — no key, no account, no
dependency — and every row prints the two closing prices the percentage was
computed from, so the arithmetic is checkable. It does not say why anything
moved. `--check-markets` probes every provider for every ticker and prints
what each returned, which is how Yahoo got chosen over the first attempt.

Three decisions worth knowing about:

- **A feed that fails is named, never substituted.** A digest that quietly
  shrinks is worse than one that says what it missed.
- **The source class is about proximity, not prestige.** A central bank
  announcing a rate decision outranks four newspapers reporting that it did.
- **A ticker that does not answer is named too.** A movers table that
  silently shrinks to whatever worked is a table that lies by omission.

Naming it is not the same as reporting it, though. All three of those
land on a page, and nobody opens the page in the week where the point is
that the page is empty. So the run has floors — how many feeds answered,
how many items cleared the threshold, how many tickers priced, what share
of the shown items still have a picture — and crossing one turns the run
red after the digest has been written, committed and pushed. The alarm is
not a rollback: a bad week is still a week, and it is still recorded.

```bash
python3 digest/digest.py --check-floors    # the step CI runs last
```

The floors live in `digest/feeds.json` and a floor left out is not
policed, so dropping one has to be a decision somebody made rather than a
default that drifted in. A test runs them against the digest that is
actually published, because a floor set above what a good day produces
fails every Monday and gets ignored by the third week.

[More →](digest/)

## receipts

Run this before you publish anything with a number in it.

```bash
python3 receipts/receipts.py --scan --explain post.md
```

```
line   11  hand-waving   Studies show
           Studies show that developers context-switch less when CI is fast.
           → Name the study, or drop the appeal. An unnamed authority adds no
             weight and invites "which ones?".
line   15  number        $1,200
           Our bill went from $1,200 to $340 a month.
           → Say where it came from, or cut it. A number with no source is the
             single easiest thing for a reader to catch you on.
```

That is **scan mode**: no setup, no config, works on any text file. It tells
you which sentences someone could ask you to back up. Nothing is wrong — it is
a list of what you are on the hook for.

There is also a **gate mode** that requires each claim to be declared with a
source and a date, and exits non-zero otherwise, for anywhere that being wrong
in public is expensive.

What it cannot do is tell you whether a claim is *true*. That needs you opening
the source. It checks that every assertion is accounted for, which is the part
a program can own. `--stale 180` exists because "I checked it once" decays.

[More →](receipts/)

## triage

Four questions about every notification: how fast does this start costing
something, what does it cost, can you actually do anything about it, and how
often has this kind turned out to be nothing.

The sample GitHub inbox: **20 notifications in, 3 worth interrupting you,
3 that you missed the window on, 7 held back with a reason each.**

The weights live in [`triage/families/*.json`](triage/families/), not in the
code — they are opinions about your own inbox, written where you can change
them. Adapters map a real app onto the engine in about thirty lines; GitHub
and a generic CSV/JSON one ship, and
[the contract is documented](triage/adapters/).

```bash
gh api "/notifications?all=false&per_page=50" > inbox.json
```

```bash
node triage/adapters/github.js inbox.json
```

[Live tool](https://wiggy-eth.github.io/signal-tools/triage/) · [More →](triage/)

---

## Things that went wrong, which is the interesting part

**An ElementTree element with no children is falsy in Python.** So
`kids.get("description") or kids.get("summary")` returned nothing for every
item in every feed — empty summaries, no dates, a date window filtering on
nothing. The code looked fine. A test asserting that one known fixture item had
a summary is what found it.

**The first live run disagreed with the entire offline suite.** Eight of
sixteen feeds in the first version of this were shut to automated clients. No
offline test could have known. Worse, the ones answering 403 with a well-formed
HTML page were *parsing as valid XML with zero items* — indistinguishable from a
feed having a quiet week. The parser now requires a `<rss>`, `<feed>` or `<RDF>`
root, and `--check-feeds` probes every URL so a dead one gets replaced with a
URL observed to work rather than with another guess.

**The price source I picked did not survive contact with CI.** Stooq looked
ideal — keyless CSV over HTTPS — and the whole markets feature was written
and tested against it. Its first live probe returned `0 of 17 symbols
usable`: Stooq serves GitHub's runners a browser HTML page instead of CSV.
Every offline test still passed, because every offline test was fed CSV.

The reason that cost an afternoon and not a wrong email is that
`parse_history` returns `None` for a body with no CSV header rather than an
empty list, so an HTML page could never be read as a week where every stock
happened to be flat. That distinction was written in before the probe ran,
on the strength of the HTML-served-as-a-feed bug above — the same mistake,
in a different tool, one month earlier. Prices now come from Yahoo
(17 of 17), markets.py takes a provider, and `--check-markets` reports
every provider so the next swap is one config line.

**The triage engine shipped a row that contradicted itself**, saying *not
actionable* in the reason and *pull it up and review it* in the recommendation.
A test that reads the engine's own output looking for contradictions caught it.
That test is still there.

## Licence

MIT. Take any of it.
