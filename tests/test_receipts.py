"""Tests for receipts.

The interesting ones are the false-positive tests. A checker that flags the
year 2026, a version number, or a figure inside a code block gets switched off
inside a week, and a switched-off checker is worse than no checker at all.
"""
import datetime as dt
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "receipts"))

import receipts as r  # noqa: E402


def write(text):
    fh = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8")
    fh.write(text)
    fh.close()
    return fh.name


def check(text, **kw):
    path = write(text)
    try:
        return r.check_file(path, kw.get("strict", True), kw.get("stale"),
                            kw.get("check_sources", False), kw.get("scan", False))
    finally:
        os.unlink(path)


def kinds(result, key="unaccounted"):
    return sorted({f["kind"] for f in result[key]})


# ------------------------------------------------------------ what it finds

class TestFindsRealAssertions(unittest.TestCase):
    def test_percentage(self):
        self.assertIn("number", kinds(check("Conversion rose 34% last quarter.")))

    def test_currency_including_suffixes(self):
        for s in ("$1,200", "£450", "€90.50", "$3.2M"):
            with self.subTest(s=s):
                self.assertTrue(check(f"We spent {s} on it.")["unaccounted"])

    def test_multiples(self):
        self.assertTrue(check("It is 4x faster now.")["unaccounted"])

    def test_large_counts(self):
        self.assertTrue(check("We have 12,000 users.")["unaccounted"])

    def test_superlatives(self):
        self.assertIn("superlative", kinds(check("We are the only vendor doing this.")))

    def test_absolutes(self):
        self.assertIn("absolute", kinds(check("It never fails.")))

    def test_hand_waving(self):
        for s in ("Studies show it works.", "Experts agree.",
                  "It is widely known that this helps.", "Research shows otherwise."):
            with self.subTest(s=s):
                self.assertIn("hand-waving", kinds(check(s)))


# ------------------------------------------------------- what it leaves alone

class TestDoesNotCryWolf(unittest.TestCase):
    """Each of these would make the tool annoying enough to switch off."""

    def test_years_are_not_claims(self):
        self.assertFalse(check("We started in 2019 and shipped in 2026.")["unaccounted"])

    def test_small_numbers_are_not_claims(self):
        self.assertFalse(check("There are 3 of us and 12 repos.")["unaccounted"])

    def test_code_blocks_are_not_prose(self):
        res = check("Text.\n\n```\nTHRESHOLD = 95\nrate = 0.34\n```\n")
        self.assertFalse(res["unaccounted"])

    def test_inline_code_is_not_prose(self):
        self.assertFalse(check("Set `timeout = 30000` in the config.")["unaccounted"])

    def test_urls_are_not_claims(self):
        self.assertFalse(check("See https://example.com/report?id=48271&v=2 for more.")["unaccounted"])

    def test_superlatives_are_off_unless_strict(self):
        self.assertFalse(check("We are the best at this.", strict=False)["unaccounted"])
        self.assertTrue(check("We are the best at this.", strict=True)["unaccounted"])

    def test_an_explicit_ignore_is_honoured(self):
        res = check("Trimmed from 340 words. <!-- receipts: ignore word count, not a claim -->")
        self.assertFalse(res["unaccounted"])

    def test_one_finding_per_number_per_line(self):
        # "34%" matches both the percentage shape and the count shape.
        res = check("Up 34% this year.")
        self.assertEqual(len(res["unaccounted"]), 1)


# --------------------------------------------------------------- the gate

DECLARED = """---
title: Test
claims:
  - text: "Conversion rose 34 percent in Q3"
    source: "https://example.com/dashboard"
    checked: "{checked}"
---

Conversion rose 34% in Q3.
"""


class TestTheGate(unittest.TestCase):
    def test_a_declared_number_passes(self):
        doc = DECLARED.format(checked=dt.date.today().isoformat())
        self.assertFalse(check(doc)["unaccounted"])

    def test_an_undeclared_number_fails(self):
        doc = DECLARED.format(checked=dt.date.today().isoformat()).replace("34%", "58%")
        self.assertTrue(check(doc)["unaccounted"])

    def test_commas_and_currency_normalise_to_the_same_value(self):
        doc = ('---\nclaims:\n  - text: "Bill is 1200 a month"\n'
               '    source: "https://example.com"\n    checked: "2026-11-01"\n---\n\n'
               'The bill is $1,200 a month.\n')
        self.assertFalse(check(doc)["unaccounted"])

    def test_no_front_matter_is_itself_a_finding(self):
        res = check("We grew 90% last year.")
        self.assertEqual(res["structural"][0]["kind"], "no-front-matter")

    def test_claims_none_is_an_accepted_answer(self):
        doc = "---\ntitle: Notes\nclaims: none\n---\n\nWe grew 90% last year.\n"
        self.assertFalse(check(doc)["unaccounted"])

    def test_front_matter_without_a_claims_key_is_flagged(self):
        doc = "---\ntitle: Notes\n---\n\nJust prose, no numbers.\n"
        res = check(doc)
        self.assertEqual(res["structural"][0]["kind"], "no-claims-key")

    def test_line_numbers_point_at_the_body_not_the_front_matter(self):
        doc = DECLARED.format(checked="2026-11-01").replace("34%", "77%")
        line = res_line = check(doc)["unaccounted"][0]["line"]
        self.assertGreater(line, 5, "line number ignores the front matter offset")
        self.assertEqual(res_line, line)


class TestStaleness(unittest.TestCase):
    def test_an_old_check_is_flagged(self):
        doc = DECLARED.format(checked="2020-01-01")
        self.assertTrue(check(doc, stale=180)["stale"])

    def test_a_recent_check_is_not(self):
        doc = DECLARED.format(checked=dt.date.today().isoformat())
        self.assertFalse(check(doc, stale=180)["stale"])

    def test_a_missing_date_is_flagged_as_loudly_as_an_old_one(self):
        doc = DECLARED.format(checked="last summer")
        self.assertTrue(check(doc, stale=180)["stale"])

    def test_staleness_is_off_by_default(self):
        doc = DECLARED.format(checked="2020-01-01")
        self.assertFalse(check(doc)["stale"])


class TestScanMode(unittest.TestCase):
    def test_scan_needs_no_declarations_at_all(self):
        res = check("We grew 90% and are the first to do it.", scan=True)
        self.assertTrue(res["assertions"])
        self.assertFalse(res["unaccounted"])
        self.assertFalse(res["structural"])

    def test_scan_still_reports_what_it_found(self):
        res = check("Studies show we are 3x faster.", scan=True)
        self.assertEqual(sorted({a["kind"] for a in res["assertions"]}),
                         ["hand-waving", "number"])


class TestParsingClaims(unittest.TestCase):
    def test_reads_text_source_and_checked(self):
        front = ('title: x\nclaims:\n  - text: "A"\n    source: "https://a.example"\n'
                 '    checked: "2026-01-01"\n  - text: "B"\n    source: "https://b.example"\n'
                 '    checked: "2026-02-02"\n')
        got = r.declared_claims(front)
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["text"], "A")
        self.assertEqual(got[1]["checked"], "2026-02-02")

    def test_stops_at_the_next_top_level_key(self):
        front = 'claims:\n  - text: "A"\n    checked: "2026-01-01"\nstatus: draft\n'
        self.assertEqual(len(r.declared_claims(front)), 1)

    def test_numbers_normalise(self):
        self.assertEqual(r.numbers("$1,200 and 3.0 and 45.5"), {"1200", "3", "45.5"})


class TestCollapsingRepeats(unittest.TestCase):
    """Running the tool on its own documentation reported the word "never"
    thirty-three times, which reads as a broken tool rather than as the one
    note it actually is."""

    def test_the_same_habit_reports_once_with_a_count(self):
        res = check("It never breaks.\nIt never leaks.\nIt never stalls.")
        pairs = r.collapse_repeats(res["assertions"])
        never = [p for p in pairs if p[0]["token"].lower().startswith("never")]
        self.assertEqual(len(never), 1)
        self.assertEqual(never[0][1], 2, "should say '+2 more like it'")

    def test_every_row_and_every_column_are_one_habit(self):
        res = check("Every row is shown. Every column is shown.")
        pairs = [p for p in r.collapse_repeats(res["assertions"]) if p[0]["kind"] == "absolute"]
        self.assertEqual(len(pairs), 1)

    def test_numbers_are_never_collapsed(self):
        # Two different figures are two different things to go and check,
        # even on the same page.
        res = check("We grew 90%.\nThey grew 70%.\nWe charge $4,500.")
        nums = [p for p in r.collapse_repeats(res["assertions"]) if p[0]["kind"] == "number"]
        self.assertEqual(len(nums), 3)
        self.assertTrue(all(p[1] == 0 for p in nums))

    def test_collapsing_does_not_change_what_the_gate_fails_on(self):
        res = check("It never breaks.\nIt never leaks.")
        self.assertEqual(len(res["unaccounted"]), 2,
                         "collapsing is a reporting choice, not a detection one")


class TestItCanActuallyFail(unittest.TestCase):
    """A gate that cannot be made to fail is not a gate."""

    def test_exit_code_is_nonzero_when_something_is_unaccounted(self):
        res = [check("We grew 90%.")]
        self.assertEqual(r.report(res, True, False, False), 1)

    def test_exit_code_is_zero_when_everything_is_declared(self):
        doc = DECLARED.format(checked=dt.date.today().isoformat())
        self.assertEqual(r.report([check(doc)], True, False, False), 0)

    def test_scan_never_fails_the_build(self):
        res = [check("We grew 90%.", scan=True)]
        self.assertEqual(r.report(res, True, True, False), 0)


if __name__ == "__main__":
    unittest.main()
