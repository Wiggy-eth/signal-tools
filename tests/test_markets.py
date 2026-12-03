"""Tests for the markets block.

The one that matters is test_a_prose_error_is_not_a_quiet_market. Stooq
answers "Exceeded the daily hits limit" as a bare line of text with HTTP
200. A parser that shrugs at that reports a flat week, which is a lie that
looks exactly like the truth. The feed side of this tool shipped that exact
bug once already — a 403 served as a well-formed HTML page parsed as a
valid feed with zero items — so it is tested for here before it can.
"""
import datetime as dt
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "digest"))

import markets as m  # noqa: E402

NOW = dt.datetime(2026, 12, 3, 13, 0, tzinfo=dt.timezone.utc)

CSV = b"""Date,Open,High,Low,Close,Volume
2026-11-24,100.00,101.00,99.00,100.00,1000
2026-11-25,100.00,101.00,99.00,101.00,1000
2026-11-27,101.00,106.00,99.00,106.00,1000
2026-12-02,106.00,112.00,99.00,110.00,1000
"""


def cfg(watchlist, **kw):
    out = {"markets": {"window_days": 7, "show_each_way": 3, "watchlist": watchlist}}
    out["markets"].update(kw)
    return out


def ok(body):
    return lambda url: m.Fetched(body)


class TestParsing(unittest.TestCase):
    def test_a_normal_series_parses_oldest_first(self):
        got = m.parse_history(CSV)
        self.assertEqual(len(got), 4)
        self.assertEqual(got[0][0], dt.date(2026, 11, 24))
        self.assertEqual(got[-1][1], 110.0)

    def test_an_html_page_is_not_a_price_series(self):
        self.assertIsNone(m.parse_history(b"<!DOCTYPE html><html><body>Blocked</body></html>"))

    def test_a_prose_error_is_not_a_quiet_market(self):
        # Stooq's rate limit, served with HTTP 200 and no CSV header at all.
        self.assertIsNone(m.parse_history(b"Exceeded the daily hits limit\n"))

    def test_an_empty_body_is_not_a_price_series(self):
        self.assertIsNone(m.parse_history(b""))

    def test_a_header_only_body_is_a_real_answer_with_no_trading_days(self):
        # Distinct from None: the tap works, the window was empty.
        self.assertEqual(m.parse_history(b"Date,Open,High,Low,Close,Volume\n"), [])

    def test_holes_in_the_series_are_skipped_not_fatal(self):
        blob = CSV.replace(b"2026-11-25,100.00,101.00,99.00,101.00,1000",
                           b"2026-11-25,N/D,N/D,N/D,N/D,N/D")
        got = m.parse_history(blob)
        self.assertEqual(len(got), 3)

    def test_the_url_bounds_the_request_by_date(self):
        url = m.history_url("aapl.us", dt.date(2026, 11, 26), dt.date(2026, 12, 3))
        self.assertIn("s=aapl.us", url)
        self.assertIn("d1=20261126", url)
        self.assertIn("d2=20261203", url)


class TestMovers(unittest.TestCase):
    WL = [{"symbol": "x.us", "label": "Example"}]

    def test_the_baseline_is_the_last_close_before_the_window(self):
        # Window is 7 days from 3 Dec, so it opens 26 Nov. The 25 Nov close
        # is the baseline, which is the point of fetching further back: a
        # Monday digest still has something to compare against.
        moves, failed = m.movers(cfg(self.WL), NOW, ok(CSV))
        self.assertEqual(failed, [])
        self.assertEqual(moves[0].first_on, dt.date(2026, 11, 25))
        self.assertEqual(moves[0].first, 101.0)
        self.assertEqual(moves[0].last_on, dt.date(2026, 12, 2))

    def test_the_percentage_is_the_arithmetic_it_prints(self):
        move = m.movers(cfg(self.WL), NOW, ok(CSV))[0][0]
        self.assertAlmostEqual(move.pct, (110.0 - 101.0) / 101.0 * 100.0, places=9)

    def test_a_dead_symbol_is_named_not_dropped(self):
        moves, failed = m.movers(cfg(self.WL), NOW, lambda u: m.Fetched(None, "HTTP 404"))
        self.assertEqual(moves, [])
        self.assertEqual(failed, ["Example (HTTP 404)"])

    def test_a_non_series_body_is_named_too(self):
        moves, failed = m.movers(cfg(self.WL), NOW, ok(b"Exceeded the daily hits limit"))
        self.assertEqual(moves, [])
        self.assertIn("not a price series", failed[0])

    def test_one_close_is_not_a_change(self):
        thin = b"Date,Close\n2026-12-02,110.00\n"
        moves, failed = m.movers(cfg(self.WL), NOW, ok(thin))
        self.assertEqual(moves, [])
        self.assertTrue(failed)

    def test_results_are_sorted_best_first(self):
        up = CSV
        down = CSV.replace(b"2026-12-02,106.00,112.00,99.00,110.00", b"2026-12-02,106.00,112.00,90.00,90.00")
        bodies = {"up.us": up, "down.us": down}
        moves, failed = m.movers(
            cfg([{"symbol": "up.us", "label": "Up"}, {"symbol": "down.us", "label": "Down"}]),
            NOW, lambda url: m.Fetched(bodies["up.us" if "up.us" in url else "down.us"]))
        self.assertEqual([x.label for x in moves], ["Up", "Down"])
        self.assertGreater(moves[0].pct, 0)
        self.assertLess(moves[1].pct, 0)


class TestRendering(unittest.TestCase):
    def _moves(self, pcts):
        out = []
        for i, pct in enumerate(pcts):
            base = 100.0
            out.append(m.Move(f"s{i}.us", f"Sym {i}", base, base * (1 + pct / 100.0),
                              dt.date(2026, 11, 25), dt.date(2026, 12, 2)))
        out.sort(key=lambda x: -x.pct)
        return out

    def test_it_shows_at_most_n_each_way(self):
        md = "\n".join(m.render(self._moves([9, 7, 5, 3, -3, -5, -7, -9]), [], cfg([])))
        self.assertIn("Up most", md)
        self.assertIn("Down most", md)
        self.assertEqual(md.count("▲"), 3)
        self.assertEqual(md.count("▼"), 3)

    def test_the_worst_performer_is_listed_first_under_down(self):
        md = "\n".join(m.render(self._moves([5, -3, -9]), [], cfg([])))
        down = md.split("Down most")[1]
        self.assertLess(down.index("-9.0%"), down.index("-3.0%"))

    def test_every_row_prints_the_two_closes_behind_it(self):
        md = "\n".join(m.render(self._moves([10]), [], cfg([])))
        self.assertIn("100.00", md)
        self.assertIn("110.00", md)

    def test_failures_are_named_in_the_email(self):
        md = "\n".join(m.render(self._moves([5]), ["TSX Composite (HTTP 404)"], cfg([])))
        self.assertIn("TSX Composite (HTTP 404)", md)
        self.assertIn("1 of 2 on the watchlist answered", md)

    def test_nothing_answering_says_so_rather_than_printing_an_empty_table(self):
        md = "\n".join(m.render([], ["Apple (timed out after 20s)"], cfg([])))
        self.assertIn("nothing answered", md)
        self.assertIn("Apple (timed out after 20s)", md)

    def test_no_markets_configured_renders_nothing_at_all(self):
        self.assertEqual(m.render([], [], cfg([])), [])

    def test_an_all_flat_week_does_not_invent_movers(self):
        md = "\n".join(m.render(self._moves([0, 0]), [], cfg([])))
        self.assertNotIn("▲", md)
        self.assertNotIn("▼", md)
        self.assertIn("2 unchanged", md)


if __name__ == "__main__":
    unittest.main()
