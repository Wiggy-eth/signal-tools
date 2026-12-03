# Adapters

An adapter's whole job is to answer two questions about each item:

1. **Which family is this?**
2. **When did it happen?**

Everything else — ranking, bucketing, dedupe, the arithmetic, the UI — is the
engine's problem. That is why an adapter is about thirty lines.

## The shape the engine wants

```js
{
  id:     "any string",
  family: "review_requested",      // must be a key in your profile's families
  at:     "2026-12-03T13:00:00Z",  // anything new Date() accepts
  thread: "https://...",            // things sharing a thread collapse into one row
  title:  "Add retry backoff to the uploader",
  where:  "acme/platform",          // optional, shown in the UI
  url:    "https://..."             // optional
}
```

`thread` is the one people get wrong. Forty comments on one pull request is
**one** thing you have to go and look at, not forty. Give everything about the
same conversation the same `thread` value and the engine collapses them,
counts them, and bumps the score once for the repetition.

## What ships

| Adapter | Input | Status |
|---|---|---|
| [`github.js`](github.js) | `gh api /notifications` output | Tested against a fixture. Run it live with the command below. |
| [`generic.js`](generic.js) | Any JSON array or CSV you can produce | Tested. Use it for anything with an export button. |

GitHub, live, on your own machine:

```bash
gh api "/notifications?all=false&per_page=50" > inbox.json
```

```bash
node triage/adapters/github.js inbox.json
```

## Writing one for an app that isn't here

Copy `generic.js`. You need a `classify(item)` that returns a family name and a
`threadKey(item)`. Then write a profile in `../families/` — that part is
opinions, not code, and it is where the actual thinking goes.

### What to be honest about when you write a profile

The `fp` field is the share of alerts in that family that turned out not to
need you. Shipping a guess is fine to start with. Leaving the guess in place
after six months of evidence is not — and this is the field that does the most
work, because it is the one that decides what never interrupts you.

### One rule

If a family is about a person's conduct, mark it `"personal": true`. Those
rows are never phrased as an accusation and never ranked into a league table.
A tool that sorted people by badness would get switched off, deservedly, and
the person who built it would deserve it too.
