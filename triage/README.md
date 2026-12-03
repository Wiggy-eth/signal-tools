# triage

Ranks notifications so the ones that matter are at the top and the ones that
never mattered are visibly, accountably, not in your pocket.

**[Open the live tool →](https://wiggy-eth.github.io/signal-tools/triage/)**

```bash
gh api "/notifications?all=false&per_page=50" > inbox.json
node triage/adapters/github.js inbox.json
```

## The idea

Every app lets you turn notifications off or leave them on. Almost none let you
say *this kind matters more than that kind, and here is why*. So people either
drown or mute everything and miss the one that counted.

Four questions about each one:

| | 0–4 | |
|---|---|---|
| **time** | how fast this starts costing something |
| **consequence** | what it costs if you never look |
| **actionable** | 0–2 | can you do anything about it right now |
| **trust penalty** | −3 | how often this kind has turned out to be nothing |

Plus two rules that do most of the real work:

- **A window.** Every family has a number of minutes after which looking is
  pointless. Past that it moves to **missed** rather than sitting at the top
  pretending to be urgent. The score does not change; only the bucket does.
- **A thread key.** Forty comments on one pull request is one thing you have to
  go and look at, not forty.

## Five buckets

`now` · `today` · `missed` · `week` · `suppressed`

Every row shows its arithmetic, every suppression states its reason, and
collapsed duplicates are still counted. A ranking you cannot audit is one you
stop trusting, which puts you back where you started.

## Profiles are data, not code

The weights live in [`families/`](families/) as JSON. They are opinions about
your own inbox, written where you can change them:

```json
"ci_failed": {
  "label": "CI failed on your branch",
  "time": 4, "consequence": 3, "actionable": 2, "fp": 0.20, "window": 480,
  "do": "Read the first failing step, not the last. One in five of these is flake."
}
```

`fp` is the field that does the most work, because it is the one that decides
what never interrupts you. Shipping a guess is fine to start with. Leaving the
guess there after six months of evidence is not.

Two profiles ship: `github.json` and `email.json`. A test asserts the engine
hardcodes none of their family names, because the moment it does, the tool only
works for one app.

## Adapters

About thirty lines each. They answer two questions — which family is this, and
when did it happen — and the engine does the rest.
[The contract is here](adapters/).

| | Input | Status |
|---|---|---|
| [`github.js`](adapters/github.js) | `gh api /notifications` | Tested against a fixture; run it live yourself |
| [`generic.js`](adapters/generic.js) | Any JSON or CSV export, with rules you supply | Tested |

```bash
node triage/adapters/generic.js inbox.csv \
  --map at=received,title=subject,where=from \
  --rule 'family=newsletter if from~substack|mailchimp' \
  --rule 'family=reply_awaited if subject~^re:' \
  --default-family notification
```

## An unclassified notification is surfaced, not swallowed

An item whose family is not in the profile gets low scores but is **not**
suppressed, and the UI tags it. The alternative is silently eating the one
notification type nobody thought to classify, which is the failure mode that
makes people distrust the whole thing.

## One rule about people

A family marked `"personal": true` is never ranked into a league table and
never phrased as an accusation. A tool that sorted people by badness would get
switched off, deservedly, and the person who built it would deserve it. That is
enforced in the tests, not only in the copy.

## Tests

31, covering the engine and both adapters. The ones worth reading:

- a suppressed row is never told to go and act — it once said *not actionable*
  in the reason and *pull it up and review it* in the recommendation
- buckets partition the rows, so nothing is lost or double-counted
- repetition raises a score by exactly one, not once per duplicate
- the engine hardcodes no family names
- the suite can actually fail

## Running it locally

`fetch` is blocked when you open an HTML file straight off disk, so:

```bash
python3 -m http.server 8000
```

Then open `http://localhost:8000/triage/`.
