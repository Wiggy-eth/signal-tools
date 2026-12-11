# signal-tools

Three small automations (digest, receipts, triage), kept as portfolio pieces. README.md says what each does and how
to run it. The repo is public and GitHub Pages serves `main` from the root, so anything merged to `main` is published.

## Where things go

- `digest/`: the weekly digest code and its feed list. `digest/feeds.json` holds the failure floors that turn the
  Monday run red when coverage decays; record a dead feed there with the date and reason rather than deleting it.
- `archive/` and `site/`: written only by the Monday digest workflow (`.github/workflows/digest.yml`). Don't edit by
  hand. `site/latest.json` is a copy of the newest dated file on purpose: the page loads it on open.
- `receipts/`: the claim checker. `triage/`: the notification triage tool (served on Pages) and its adapters.
- `tests/`: every test and fixture for all three tools.

## Tests

GitHub Actions runs these on every push and pull request (`.github/workflows/tests.yml`). Run them before pushing:

```bash
(cd tests && python3 -W error::ResourceWarning -m unittest discover -s . -p "test_*.py")
node tests/triage.test.js
```

No dependencies: Python standard library and plain Node only. Keep it that way.
