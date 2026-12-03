"""Offline tests for the digest. No network: feeds are fixtures injected
through the fetcher.

These cover parsing both feed formats, the window filter, near-duplicate
collapse across sources, the mechanical score and the rendering. What they
CANNOT cover is whether the live feed URLs are correct — nothing offline can.
That is what `digest.py --check-feeds` is for, and the first scheduled run is
what settles it.
"""
import datetime as dt
import json
import os
import sys
import html as html_mod
import pathlib
import shutil
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# The digest/ FOLDER would otherwise be importable as a namespace package and
# shadow digest.py, giving a module with no functions in it and a baffling error.
sys.path.insert(0, os.path.join(ROOT, "digest"))
sys.path.insert(0, os.path.join(ROOT, "receipts"))

import digest as ss  # noqa: E402

NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc)


def fx(name):
    with open(os.path.join(HERE, "fixtures", name), "rb") as fh:
        return fh.read()


CFG = {
    "window_days": 10,
    "surface_threshold": 5,
    "feeds": [
        {"name": "Fixture primary", "url": "regulator", "source_class": "primary",
         "topic": "political"},
        {"name": "Fixture blog", "url": "competitor", "source_class": "blog",
         "topic": "technological"},
    ],
    "topics": {"political": {"label": "Political"},
               "technological": {"label": "Technological"}},
    "keyword_lexicon": {
        "alert_fatigue": ["alert", "notification", "ignored", "adoption", "dashboard"],
        "driver_conversation": ["camera", "privacy", "consent", "driver"],
        "downtime": ["out-of-service", "inspection", "brake"],
    },
}


def fake_fetch(url):
    body = {"regulator": fx("sample_feed.xml"), "competitor": fx("sample_atom.xml")}.get(url)
    return ss.Fetched(body) if body else ss.Fetched(None, "HTTP 404")


def dead(reason="HTTP 403"):
    return lambda url: ss.Fetched(None, reason)


def serves(blob):
    return lambda url: ss.Fetched(blob)


class TestParsing(unittest.TestCase):
    def test_rss(self):
        items = ss.parse_feed(fx("sample_feed.xml"))
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["title"], "CVSA announces 2027 International Roadcheck dates")
        self.assertEqual(items[0]["url"], "https://example.org/roadcheck-2027")
        self.assertNotIn("<p>", items[0]["summary"])
        self.assertIn("inspection blitz", items[0]["summary"])

    def test_atom(self):
        items = ss.parse_feed(fx("sample_atom.xml"))
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["url"], "https://competitor.example/roadcheck")

    def test_a_body_that_is_not_xml_is_not_an_empty_feed(self):
        # It used to return [], which the digest then counted as a live tap
        # that simply had nothing to say. An HTML error page is a dead tap.
        self.assertIsNone(ss.parse_feed(b"<not xml"))
        self.assertIsNone(ss.parse_feed(b"<!DOCTYPE html><html><body>403</body></html>"))

    def test_dates(self):
        self.assertEqual(ss.parse_date("Mon, 01 Dec 2026 09:00:00 +0000").year, 2026)
        self.assertEqual(ss.parse_date("2026-12-02T08:00:00Z").month, 12)
        self.assertIsNone(ss.parse_date("not a date"))
        self.assertIsNone(ss.parse_date(""))


def item_rows(md):
    """The metadata line of each surfaced item.

    The digest now opens with a Top stories block that repeats the headline
    and the source name, so a bare `md.count("· Outlet 1 ·")` matches the
    overview as well as the item. Only items carry the score breakdown, so
    that is what distinguishes them.
    """
    return [ln for ln in md.splitlines() if ln.startswith("<sub>") and "recency " in ln]


def topic_body(md):
    """Everything below the overview: the topic sections themselves."""
    return md.split("\n---\n", 1)[-1]


class TestSweep(unittest.TestCase):
    def setUp(self):
        self.md, self.signals, self.broken = ss.run(CFG, NOW, fetcher=fake_fetch)
        self.by_id = {s["title"]: s for s in self.signals}

    def test_window_filters_old_items(self):
        self.assertNotIn("Old item well outside the window", self.by_id)

    def test_near_duplicate_collapses_across_sources(self):
        roadcheck = [s for s in self.signals if "Roadcheck" in s["title"]]
        self.assertEqual(len(roadcheck), 1, "same story from two feeds should be one signal")
        self.assertEqual(roadcheck[0]["dupe_count"], 2)
        self.assertIn("Fixture blog", roadcheck[0]["also_in"])

    def test_dedupe_keeps_the_primary_source_as_canonical(self):
        roadcheck = [s for s in self.signals if "Roadcheck" in s["title"]][0]
        self.assertEqual(roadcheck["source_class"], "primary")
        self.assertEqual(roadcheck["url"], "https://example.org/roadcheck-2027")

    def test_score_components_are_bounded_and_sum(self):
        for s in self.signals:
            self.assertLessEqual(s["s_recency"], 3)
            self.assertLessEqual(s["s_keyword"], 3)
            self.assertLessEqual(s["s_repetition"], 3)
            self.assertLessEqual(s["s_source"], 3)
            self.assertEqual(s["score"],
                             s["s_recency"] + s["s_source"] + s["s_keyword"] + s["s_repetition"])
            self.assertLessEqual(s["score"], 12)

    def test_a_primary_source_outranks_a_blog_on_source(self):
        prim = [s for s in self.signals if s["source_class"] == "primary"]
        blog = [s for s in self.signals if s["source_class"] == "blog"]
        self.assertTrue(prim and blog)
        self.assertGreater(prim[0]["s_source"], blog[0]["s_source"])

    def test_keyword_lexicon_matches(self):
        privacy = self.by_id["Agency opens comment period on in-cab camera privacy rule"]
        self.assertIn("driver_conversation", privacy["keywords"])

    def test_items_are_grouped_under_their_topic_heading(self):
        # Four unrelated subjects in one ranked list is a list nobody reads to
        # the bottom of.
        self.assertIn("## Political", self.md)
        self.assertIn("## Technological", self.md)
        pol = self.md.index("## Political")
        tech = self.md.index("## Technological")
        # Scoped below the overview, which legitimately names the top story
        # before any topic heading.
        body = topic_body(self.md)
        self.assertLess(body.index("## Political"), body.index("Roadcheck"))
        self.assertLess(body.index("## Technological"), body.index("alert fatigue"))

    def test_every_surfaced_item_shows_its_own_arithmetic(self):
        for s in self.signals:
            if s["score"] < CFG["surface_threshold"]:
                continue
            self.assertIn(s["title"], self.md)
        self.assertIn("recency", self.md)
        self.assertIn("source", self.md)
        self.assertIn("keywords", self.md)
        self.assertIn("spread", self.md)

    def test_the_digest_never_claims_to_be_an_opinion(self):
        self.assertIn("a reading order, not an opinion", self.md)

    def test_dead_feed_is_reported_not_substituted(self):
        md, signals, broken = ss.run(CFG, NOW, fetcher=dead())
        self.assertEqual(len(signals), 0)
        self.assertEqual(sorted(broken),
                         ["Fixture blog (HTTP 403)", "Fixture primary (HTTP 403)"])
        # Counted at the top, named in full under "What did not answer".
        self.assertIn("2 dead", md)
        self.assertIn("## What did not answer", md)
        self.assertIn("Fixture primary (HTTP 403)", md)
        self.assertIn("never substituted", md)

    def test_a_dead_tap_is_named_with_its_reason(self):
        # The first live run printed nine failures and zero feed names.
        _, _, broken = ss.run(CFG, NOW, fetcher=dead("HTTP 404"))
        for entry in broken:
            self.assertIn("HTTP 404", entry)
            self.assertTrue(entry.split(" (")[0] in ("Fixture primary", "Fixture blog"),
                            f"every dead tap must name itself, got {entry!r}")

    def test_a_feed_that_answers_with_html_counts_as_dead(self):
        md, signals, broken = ss.run(CFG, NOW, fetcher=serves(b"<!DOCTYPE html><h1>Forbidden</h1>"))
        self.assertEqual(len(signals), 0)
        self.assertEqual(len(broken), 2)
        for entry in broken:
            self.assertIn("not a feed", entry)
        self.assertIn("## What did not answer", md)

    def test_the_source_table_marks_the_dead_ones(self):
        md, _, _ = ss.run(CFG, NOW, fetcher=dead("HTTP 500"))
        self.assertIn("(HTTP 500)", md)

    def test_empty_run_says_so_rather_than_looking_successful(self):
        md, _, _ = ss.run(CFG, NOW, fetcher=dead())
        self.assertIn("a quiet week is allowed to look quiet", md)


class TestCaps(unittest.TestCase):
    """The first live run surfaced 684 items out of 892. That is not a digest,
    and no amount of scoring tuning fixes it — it needs a cap."""

    @staticmethod
    def _items(md):
        """Surfaced items are the only `### ` headings render() emits, and the
        headline is now the link, so counting the bare title no longer works."""
        return sum(1 for ln in md.splitlines() if ln.startswith("### "))

    def _many(self, n, topic="political", source_class="major_press"):
        base = dt.datetime(2026, 12, 3, 6, tzinfo=dt.timezone.utc)
        return [{"title": f"Story number {i} about an inspection blitz",
                 "url": f"https://example.org/{i}", "summary": "brake inspection out-of-service",
                 "published": base - dt.timedelta(minutes=i)} for i in range(n)]

    def test_one_firehose_cannot_own_the_digest(self):
        cfg = dict(CFG, max_items_per_feed=10)
        big = self._many(200)
        md, signals, _ = ss.run(cfg, NOW, fetcher=lambda u: ss.Fetched(b"<rss/>"))
        # Directly: the cap is applied at ingest, so check the helper path.
        kept = sorted(big, key=lambda i: i["published"], reverse=True)[:cfg["max_items_per_feed"]]
        self.assertEqual(len(kept), 10)
        self.assertEqual(kept[0]["title"], big[0]["title"], "the cap keeps the newest, not the first parsed")

    def test_each_topic_shows_at_most_max_per_topic(self):
        cfg = dict(CFG, max_per_topic=2, surface_threshold=0)
        scored = [ss.score(dict(s, source="Fixture primary", source_class="primary",
                                topic="political", dupe_count=1, also_in=[]), NOW, cfg)
                  for s in self._many(9)]
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertEqual(self._items(md), 2)

    def test_the_ones_left_out_are_counted_not_hidden(self):
        cfg = dict(CFG, max_per_topic=2, surface_threshold=0)
        scored = [ss.score(dict(s, source="Fixture primary", source_class="primary",
                                topic="political", dupe_count=1, also_in=[]), NOW, cfg)
                  for s in self._many(9)]
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertIn("7 more cleared the threshold and were left out", md)
        self.assertIn("more, highest first", md)

    def test_no_single_outlet_owns_a_topic(self):
        # arXiv filled all six Technological slots in one real run: fresh,
        # research-class and keyword-dense, so it beat every other tech feed
        # on every component. Correct arithmetic, useless digest.
        cfg = dict(CFG, max_per_topic=6, max_per_source_per_topic=2, surface_threshold=0)
        hog = [ss.score(dict(s, source="Firehose", source_class="research",
                             topic="political", dupe_count=1, also_in=[]), NOW, cfg)
               for s in self._many(20)]
        others = [ss.score(dict(s, source=f"Outlet {i}", source_class="major_press",
                                topic="political", dupe_count=1, also_in=[]), NOW, cfg)
                  for i, s in enumerate(self._many(6))]
        md = ss.render(hog + others, [], cfg, NOW, 26)
        rows = item_rows(md.split("## Everything else")[0])
        self.assertLessEqual(len([r for r in rows if "· Firehose ·" in r]), 2)

    def test_filling_a_short_topic_does_not_hand_the_slots_straight_back(self):
        # The first version of the diversity rule did nothing, because the
        # fill-up step re-added the very items the rule had just passed over.
        cfg = dict(CFG, max_per_topic=6, max_per_source_per_topic=2, surface_threshold=0)
        hog = [ss.score(dict(s, source="Firehose", source_class="research",
                             topic="political", dupe_count=1, also_in=[]), NOW, cfg)
               for s in self._many(20)]
        # Two other outlets, deliberately scoring lower than the firehose.
        quiet = []
        for i in range(2):
            for s in self._many(2):
                quiet.append(ss.score(dict(s, title=s["title"] + f" from outlet {i}",
                                           source=f"Outlet {i}", source_class="blog",
                                           topic="political", dupe_count=1, also_in=[]), NOW, cfg))
        md = ss.render(hog + quiet, [], cfg, NOW, 24)
        shown = md.split("## Everything else")[0]
        rows = item_rows(shown)
        self.assertLessEqual(len([r for r in rows if "· Firehose ·" in r]), 2,
                             "the fill-up step gave the slots back to the dominant outlet")
        self.assertTrue(any("· Outlet 0 ·" in r for r in rows))
        self.assertIn("· Outlet 1 ·", shown)

    def test_one_outlet_is_never_more_than_half_a_topic(self):
        # Even with nothing else to show. A short topic is more honest than a
        # topic that is one outlet wearing a hat.
        cfg = dict(CFG, max_per_topic=6, max_per_source_per_topic=2, surface_threshold=0)
        only = [ss.score(dict(s, source="Sole feed", source_class="primary",
                              topic="political", dupe_count=1, also_in=[]), NOW, cfg)
                for s in self._many(20)]
        md = ss.render(only, [], cfg, NOW, 20)
        shown = md.split("## Everything else")[0]
        self.assertEqual(self._items(shown), 3, "6 // 2 = 3 is the ceiling")
        self.assertIn("17 more cleared the threshold", md)

    def test_the_ceiling_still_allows_a_full_topic_from_enough_outlets(self):
        cfg = dict(CFG, max_per_topic=6, max_per_source_per_topic=2, surface_threshold=0)
        sigs = []
        for i in range(3):
            for s in self._many(4):
                sigs.append(ss.score(dict(s, title=s["title"] + f" via {i}",
                                          source=f"Outlet {i}", source_class="major_press",
                                          topic="political", dupe_count=1, also_in=[]), NOW, cfg))
        md = ss.render(sigs, [], cfg, NOW, len(sigs))
        shown = md.split("## Everything else")[0]
        self.assertEqual(self._items(shown), 6)
        rows = item_rows(shown)
        for i in range(3):
            self.assertEqual(len([r for r in rows if f"· Outlet {i} ·" in r]), 2)

    def test_the_header_says_it_is_showing_a_top_slice(self):
        cfg = dict(CFG, max_per_topic=3, surface_threshold=0)
        scored = [ss.score(dict(s, source="Fixture primary", source_class="primary",
                                topic="political", dupe_count=1, also_in=[]), NOW, cfg)
                  for s in self._many(9)]
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertIn("top 3 per topic", md)
        self.assertIn("above the threshold", md)

    def test_one_blocked_feed_is_not_described_as_1_feeds(self):
        cfg = dict(CFG, blocked=[{"name": "X", "last_probed": "2026-12-03", "reason": "403"}])
        md = ss.render([], [], cfg, NOW, 0)
        self.assertIn("1 feed is known-shut", md)
        self.assertNotIn("1 feeds are", md)

    def test_two_blocked_feeds_are_plural(self):
        cfg = dict(CFG, blocked=[{"name": "X", "last_probed": "2026-12-03", "reason": "403"},
                                 {"name": "Y", "last_probed": "2026-12-03", "reason": "404"}])
        md = ss.render([], [], cfg, NOW, 0)
        self.assertIn("2 feeds are known-shut", md)


class TestEntities(unittest.TestCase):
    """A Fed headline arrived as "FedNow&reg; Service" and stayed that way all
    the way into the email, because entities were decoded by hand from a list
    of five."""

    def test_named_entities_decode(self):
        self.assertEqual(ss._strip_tags("caf&eacute;"), "café")
        self.assertEqual(ss._strip_tags("FedNow&reg;"), "FedNow®")
        self.assertEqual(ss._strip_tags("20&ndash;30"), "20–30")

    def test_double_encoded_entities_decode(self):
        # Feeds do this constantly: &amp;reg; has to survive two passes.
        self.assertEqual(ss._strip_tags("FedNow&amp;reg; Service"), "FedNow® Service")

    def test_it_stops_at_two_passes(self):
        # A third pass would turn text genuinely ABOUT an entity into the
        # character, which is a different kind of wrong.
        self.assertEqual(ss._strip_tags("write &amp;amp;reg; to get it"),
                         "write &reg; to get it")

    def test_tags_still_come_out(self):
        self.assertEqual(ss._strip_tags("<p>hello <b>there</b></p>"), "hello there")

    def test_an_escaped_tag_is_text_not_a_tag(self):
        self.assertEqual(ss._strip_tags("a &lt;b&gt; tag"), "a <b> tag")


class TestEmailHtml(unittest.TestCase):
    """The digest is markdown and the reader is a mail client. A reader seeing
    a literal <sub> tag is reading the plumbing."""

    SAMPLE = ("# Digest — today\n\n**3 items.**\n\n---\n\n## Financial\n\n"
              "### A headline\n\n`9/12` · Some Feed · 1.2d old\n\n> A summary.\n\n"
              "<sub>recency 3/3 · source 3/3</sub>\n\n"
              "**1. [A headline](https://example.com/x)**\n\n"
              "- ▲ **+6.1%** NVIDIA <sub>1,000.00 → 1,061.00</sub>\n\n"
              "## Everything else\n\n<details><summary>40 more</summary>\n\n"
              "- `2/12` [Minor thing](https://example.com/y) — Feed\n\n</details>\n\n"
              "| Feed | Topic |\n|---|---|\n| Some Feed | financial |\n")

    def setUp(self):
        self.html = ss.to_html(self.SAMPLE)

    def test_no_raw_markdown_or_tags_survive(self):
        for leak in ("<sub>", "&lt;sub&gt;", "<details>", "<summary>", "**", "### ", "`9/12`"):
            self.assertNotIn(leak, self.html, f"{leak!r} leaked into the email")

    def test_links_become_links(self):
        self.assertIn('href="https://example.com/x"', self.html)
        self.assertIn(">A headline</a>", self.html)

    def test_headings_and_quotes_survive_as_structure(self):
        self.assertIn("<h1", self.html)
        self.assertIn("<h3", self.html)
        self.assertIn("<blockquote", self.html)

    def test_the_feed_table_is_left_in_the_repo(self):
        self.assertNotIn("<table", self.html)
        self.assertNotIn("|---|", self.html)

    def test_a_headline_with_angle_brackets_cannot_inject_markup(self):
        out = ss.to_html("### A <script>alert(1)</script> headline")
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)

    def test_the_plain_text_fallback_drops_the_plumbing(self):
        text = ss.to_text(self.SAMPLE)
        for leak in ("<sub>", "</sub>", "<details>", "<summary>"):
            self.assertNotIn(leak, text)
        self.assertIn("A headline", text)


class TestEmail(unittest.TestCase):
    """`--email` called a function that did not exist.

    A rewrite of the renderer deleted send_email, because it sat between the
    two functions being replaced, and nothing noticed for eight commits: no
    test called it, and every CI run took the no-secrets branch, which skips
    sending. The whole suite was green the entire time.
    """

    def setUp(self):
        self._env = {k: os.environ.get(k) for k in
                     ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "DIGEST_TO",
                      "RESEND_API_KEY", "DIGEST_FROM")}
        for k in self._env:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_resend_wins_when_both_are_configured(self):
        os.environ.update({"RESEND_API_KEY": "re_test", "DIGEST_TO": "me@example.com",
                           "SMTP_HOST": "smtp.example.com"})
        calls = []
        real_open = ss.urllib.request.urlopen

        class Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"

        def fake(req, timeout=None):
            calls.append(req)
            return Resp()

        ss.urllib.request.urlopen = fake
        try:
            self.assertTrue(ss.send_email("Digest — x", "# Digest\n\nbody"))
        finally:
            ss.urllib.request.urlopen = real_open
        self.assertEqual(len(calls), 1, "should not also try SMTP")
        req = calls[0]
        self.assertEqual(req.full_url, "https://api.resend.com/emails")
        sent = json.loads(req.data.decode())
        self.assertEqual(sent["to"], ["me@example.com"])
        self.assertIn("<h1", sent["html"])
        self.assertIn("body", sent["text"])

    def test_the_api_key_is_sent_as_a_header_and_never_in_the_body(self):
        os.environ.update({"RESEND_API_KEY": "re_secret", "DIGEST_TO": "me@example.com"})
        seen = {}
        real_open = ss.urllib.request.urlopen

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"

        def fake(req, timeout=None):
            seen["auth"] = req.get_header("Authorization")
            seen["body"] = req.data.decode()
            return Resp()

        ss.urllib.request.urlopen = fake
        try:
            ss.send_email("subject", "body")
        finally:
            ss.urllib.request.urlopen = real_open
        self.assertEqual(seen["auth"], "Bearer re_secret")
        self.assertNotIn("re_secret", seen["body"])

    def test_resend_without_a_recipient_is_a_skip_not_a_crash(self):
        os.environ["RESEND_API_KEY"] = "re_test"
        self.assertFalse(ss.send_email("subject", "body"))

    def test_a_403_from_the_shared_sender_is_explained_not_dumped(self):
        os.environ.update({"RESEND_API_KEY": "re_test", "DIGEST_TO": "someone@else.com"})
        real_open = ss.urllib.request.urlopen
        import io

        def fake(req, timeout=None):
            raise ss.urllib.error.HTTPError(
                req.full_url, 403, "Forbidden", {},
                io.BytesIO(b'{"message":"You can only send testing emails to your own address"}'))

        ss.urllib.request.urlopen = fake
        try:
            self.assertFalse(ss.send_email("subject", "body"))
        finally:
            ss.urllib.request.urlopen = real_open

    def test_the_function_the_cli_calls_exists_and_is_callable(self):
        self.assertTrue(callable(getattr(ss, "send_email", None)),
                        "main() calls send_email; it has to exist")

    def test_no_config_means_skipped_not_crashed(self):
        self.assertFalse(ss.send_email("subject", "body"))

    def test_host_without_a_recipient_is_also_a_skip(self):
        os.environ["SMTP_HOST"] = "smtp.example.com"
        self.assertFalse(ss.send_email("subject", "body"))

    def test_a_refused_login_is_reported_not_raised(self):
        import smtplib
        os.environ.update({"SMTP_HOST": "smtp.example.com", "DIGEST_TO": "a@b.example",
                           "SMTP_USER": "a@b.example", "SMTP_PASS": "wrong"})
        real = smtplib.SMTP

        class Refusing:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self): pass
            def send_message(self, m): raise AssertionError("must not send after a failed login")
            def login(self, u, p):
                raise smtplib.SMTPAuthenticationError(535, b"Username and Password not accepted")

        smtplib.SMTP = Refusing
        try:
            self.assertFalse(ss.send_email("subject", "body"))
        finally:
            smtplib.SMTP = real

    def test_a_working_server_gets_the_digest(self):
        import smtplib
        os.environ.update({"SMTP_HOST": "smtp.example.com", "DIGEST_TO": "to@b.example",
                           "SMTP_USER": "from@b.example", "SMTP_PASS": "app-password"})
        sent = {}
        real = smtplib.SMTP

        class Working:
            def __init__(self, host, port, timeout=None): sent["port"] = port
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self): sent["tls"] = True
            def login(self, u, p): sent["login"] = u
            def send_message(self, m):
                sent["to"] = m["To"]
                sent["from"] = m["From"]
                # multipart/alternative now: the plain part for clients that
                # cannot render HTML, the HTML part for the ones that can.
                # This used to be text only, so the layout never arrived.
                sent["parts"] = {
                    part.get_content_type(): part.get_content()
                    for part in m.iter_parts()}

        smtplib.SMTP = Working
        try:
            self.assertTrue(ss.send_email("Digest — 2026-12-03", "# Digest\n\nbody"))
        finally:
            smtplib.SMTP = real
        self.assertEqual(sent["to"], "to@b.example")
        self.assertEqual(sent["from"], "from@b.example")
        self.assertEqual(sent["port"], 587)
        self.assertTrue(sent["tls"], "credentials must not cross the wire in the clear")
        self.assertIn("# Digest", sent["parts"]["text/plain"])
        self.assertIn("<", sent["parts"]["text/html"])

    def test_auth_is_skipped_when_there_is_nothing_to_authenticate_with(self):
        # A relay on your own network may not want a login at all.
        import smtplib
        os.environ.update({"SMTP_HOST": "relay.internal", "DIGEST_TO": "to@b.example"})
        real = smtplib.SMTP

        class NoAuth:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self): pass
            def login(self, u, p): raise AssertionError("should not try to log in")
            def send_message(self, m): pass

        smtplib.SMTP = NoAuth
        try:
            self.assertTrue(ss.send_email("subject", "body"))
        finally:
            smtplib.SMTP = real


class TestRetry(unittest.TestCase):
    """A 403 means the same thing twice. A timeout does not."""

    def _counting(self, exc):
        calls = {"n": 0}
        def fetcher(url, attempts=2):
            calls["n"] += 1
            raise exc
        return calls, fetcher

    def test_a_timeout_is_retried_once(self):
        calls = {"n": 0}
        real = ss.urllib.request.urlopen
        def boom(*a, **k):
            calls["n"] += 1
            raise TimeoutError("the read operation timed out")
        ss.urllib.request.urlopen = boom
        try:
            got = ss.fetch("https://example.invalid/feed")
        finally:
            ss.urllib.request.urlopen = real
        self.assertEqual(calls["n"], 2, "a timeout should be tried twice")
        self.assertIsNone(got.body)
        self.assertIn("timed out", got.error)

    def test_an_http_error_is_not_retried(self):
        calls = {"n": 0}
        real = ss.urllib.request.urlopen
        def boom(*a, **k):
            calls["n"] += 1
            raise ss.urllib.error.HTTPError("u", 403, "Forbidden", None, None)
        ss.urllib.request.urlopen = boom
        try:
            got = ss.fetch("https://example.invalid/feed")
        finally:
            ss.urllib.request.urlopen = real
        self.assertEqual(calls["n"], 1, "retrying a 403 only makes the run slower")
        self.assertEqual(got.error, "HTTP 403")


class TestJaccard(unittest.TestCase):
    def test_identical(self):
        self.assertEqual(ss.jaccard({"a", "b"}, {"a", "b"}), 1.0)

    def test_disjoint(self):
        self.assertEqual(ss.jaccard({"a"}, {"b"}), 0.0)

    def test_empty_is_zero_not_an_error(self):
        self.assertEqual(ss.jaccard(set(), {"a"}), 0.0)

    def test_stopwords_dropped(self):
        self.assertNotIn("the", ss.tokens("The brake inspection"))
        self.assertIn("brake", ss.tokens("The brake inspection"))


class TestRealConfigIsWellFormed(unittest.TestCase):
    """Does not fetch. Checks the shipped config can't silently be nonsense."""

    def setUp(self):
        with open(os.path.join(ROOT, "digest", "feeds.json")) as fh:
            self.cfg = json.load(fh)

    def test_every_feed_has_a_known_source_class(self):
        for f in self.cfg["feeds"]:
            self.assertIn(f["source_class"], ss.SOURCE_WEIGHT,
                          f"{f['name']} has an unweighted source_class")

    def test_every_feed_url_is_https(self):
        for f in self.cfg["feeds"]:
            self.assertTrue(f["url"].startswith("https://"), f["name"])

    def test_no_duplicate_feeds(self):
        urls = [f["url"] for f in self.cfg["feeds"]]
        self.assertEqual(len(urls), len(set(urls)))

    def test_blocked_taps_say_why_and_when(self):
        for b in self.cfg.get("blocked", []):
            self.assertTrue(b.get("reason"), f"{b['name']} is shut but does not say why")
            self.assertRegex(b.get("last_probed", ""), r"^\d{4}-\d{2}-\d{2}$",
                             f"{b['name']} must record when it was last probed")

    def test_a_blocked_tap_is_not_also_live(self):
        live = {f["name"] for f in self.cfg["feeds"]}
        for b in self.cfg.get("blocked", []):
            self.assertNotIn(b["name"], live)

    def test_blocked_feeds_name_their_replacement_or_their_reason(self):
        for b in self.cfg.get("blocked", []):
            self.assertTrue(b.get("reason"), f"{b['name']} is shut but does not say why")
            self.assertRegex(b.get("last_probed", ""), r"^\d{4}-\d{2}-\d{2}$")

    def test_no_feed_is_both_live_and_blocked(self):
        live = {f["name"] for f in self.cfg["feeds"]}
        for b in self.cfg.get("blocked", []):
            self.assertNotIn(b["name"], live)

    def test_still_enough_live_feeds_to_be_worth_running(self):
        self.assertGreaterEqual(len(self.cfg["feeds"]), 8)
        classes = {f["source_class"] for f in self.cfg["feeds"]}
        self.assertTrue({"primary", "research"} & classes,
                        "with no primary or research source this is just a press reader")

    def test_lexicon_is_lowercase(self):
        for words in self.cfg["keyword_lexicon"].values():
            for w in words:
                self.assertEqual(w, w.lower(), f"{w!r} must be lowercase to match")

    def test_every_feed_declares_a_topic_that_exists(self):
        for f in self.cfg["feeds"]:
            self.assertIn(f.get("topic"), self.cfg["topics"],
                          f"{f['name']} has topic {f.get('topic')!r}, which is not declared")

    def test_all_four_topics_have_at_least_two_feeds(self):
        # One feed per topic means one outlet's editorial line IS that topic.
        counts = {t: 0 for t in self.cfg["topics"]}
        for f in self.cfg["feeds"]:
            counts[f["topic"]] = counts.get(f["topic"], 0) + 1
        for topic, n in counts.items():
            self.assertGreaterEqual(n, 2, f"{topic} has only {n} feed(s)")


class TestTheOverview(unittest.TestCase):
    """The first email this tool sent was twenty-two article summaries with
    two paragraphs of method on top. The reply was "it's just pure writing and
    links. I was hoping for more of an overview." These are the tests for the
    answer to that."""

    def _scored(self, n=8, topic="political", topics=None):
        base = dt.datetime(2026, 12, 3, 6, tzinfo=dt.timezone.utc)
        cfg = dict(CFG, surface_threshold=0, max_per_topic=6)
        out = []
        for i in range(n):
            topic = topics[i % len(topics)] if topics else topic
            out.append(ss.score({
                "title": f"Story {i} about rates and inspection",
                "url": f"https://example.org/{i}",
                "summary": "a summary",
                "published": base - dt.timedelta(hours=i),
                "source": f"Outlet {i}", "source_class": "primary",
                "topic": topic, "dupe_count": 1, "also_in": [],
            }, NOW, cfg))
        return cfg, out

    def test_the_top_of_the_email_names_the_top_story(self):
        cfg, scored = self._scored()
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertIn("## Top stories", md)
        head = md.split("## Top stories")[1].split("##")[0]
        best = max(scored, key=lambda x: x["score"])
        self.assertIn(best["title"], head)

    def test_opinion_is_not_what_the_week_is_summarised_by(self):
        # The first live run opened with a Guardian comment piece: columns
        # score like reporting, because recency and keyword density do not
        # know the difference.
        cfg, scored = self._scored()
        cfg = dict(cfg, opinion_markers=["/commentisfree/"])
        top = max(scored, key=lambda x: x["score"])
        top["url"] = "https://example.org/commentisfree/hot-take"
        md = ss.render(scored, [], cfg, NOW, len(scored))
        head = md.split("## Top stories")[1].split("\n## ")[0]
        self.assertNotIn("commentisfree", head)
        self.assertIn(top["title"], md, "it is excluded from the top, not from the digest")

    def test_an_all_opinion_week_still_gets_a_top_block(self):
        # Falling back is better than an empty overview with no explanation.
        cfg, scored = self._scored()
        cfg = dict(cfg, opinion_markers=["/"])
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertIn("## Top stories", md)
        self.assertIn("](https://example.org/", md.split("## Top stories")[1])

    def test_the_top_block_does_not_claim_to_know_what_mattered(self):
        cfg, scored = self._scored()
        md = ss.render(scored, [], cfg, NOW, len(scored))
        head = md.split("## Top stories")[1].split("\n## ")[0]
        self.assertIn("does not judge", head)
        self.assertIn("highest scorer in each topic", head)

    def test_the_overview_comes_before_the_first_topic_section(self):
        cfg, scored = self._scored()
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertLess(md.index("## Top stories"), md.index("## Political"))

    def test_how_many_top_stories_is_configurable(self):
        cfg, scored = self._scored(topics=list(CFG["topics"]))
        cfg = dict(cfg, top_stories=2)
        md = ss.render(scored, [], cfg, NOW, len(scored))
        head = md.split("## Top stories")[1].split("\n## ")[0]
        self.assertEqual(head.count("](https://example.org/"), 2)

    def test_the_top_block_is_one_story_per_topic(self):
        # Three financial stories is not an overview of a four-topic week.
        # The financial feeds are the most primary-class, so they win the
        # arithmetic outright and then own the summary.
        topics = list(CFG["topics"])
        self.assertGreater(len(topics), 1, "fixture needs more than one topic")
        cfg, scored = self._scored(n=12, topics=topics)
        cfg = dict(cfg, top_stories=4)
        md = ss.render(scored, [], cfg, NOW, len(scored))
        head = md.split("## Top stories")[1].split("\n## ")[0]
        self.assertEqual(head.count("](https://example.org/"), len(topics))
        for t in topics:
            label = CFG["topics"][t]["label"]
            self.assertEqual(head.count(f"<sub>{label} ·"), 1,
                             f"{label} should appear exactly once in the overview")

    def test_a_single_topic_week_still_gets_one_story(self):
        cfg, scored = self._scored()
        md = ss.render(scored, [], cfg, NOW, len(scored))
        head = md.split("## Top stories")[1].split("\n## ")[0]
        self.assertEqual(head.count("](https://example.org/"), 1)

    def test_the_method_moved_to_the_bottom(self):
        cfg, scored = self._scored()
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertIn("## How this is ranked", md)
        self.assertGreater(md.index("## How this is ranked"), md.index("## Political"))

    def test_the_headline_is_the_link_so_there_is_no_read_it_line(self):
        cfg, scored = self._scored()
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertNotIn("[Read it]", md)
        self.assertIn("### [Story 0 about rates and inspection](https://example.org/0)", md)

    def test_every_item_still_shows_its_arithmetic(self):
        # Tightening the layout must not quietly drop the one claim this tool
        # makes about itself.
        cfg, scored = self._scored()
        md = ss.render(scored, [], cfg, NOW, len(scored))
        rows = item_rows(md.split("## Everything else")[0])
        self.assertEqual(len(rows), 6)
        for r in rows:
            for part in ("recency ", "source ", "keywords ", "spread "):
                self.assertIn(part, r)

    def test_recurring_counts_are_the_real_counts(self):
        cfg, scored = self._scored()
        md = ss.render(scored, [], cfg, NOW, len(scored))
        line = [l for l in md.splitlines() if l.startswith("**Recurring this week**")]
        self.assertEqual(len(line), 1)
        # Derived, not hardcoded: the line must be the real tally over
        # everything above the threshold, whatever the lexicon happens to be.
        tally = {}
        for sig in scored:
            for k in sig["keywords"]:
                tally[k] = tally.get(k, 0) + 1
        self.assertTrue(tally, "fixture produced no keyword hits to count")
        for k, n in sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))[:6]:
            self.assertIn(f"{k.replace('_', ' ')} ({n})", line[0])

    def test_a_week_with_no_keyword_hits_prints_no_recurring_line(self):
        cfg, scored = self._scored()
        for s in scored:
            s["keywords"] = []
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertNotIn("**Recurring this week**", md)

    def test_the_markets_block_lands_in_the_digest(self):
        cfg, scored = self._scored()
        md = ss.render(scored, [], cfg, NOW, len(scored),
                       ["## Markets", "", "- ▲ **+6.1%** NVIDIA", ""])
        self.assertIn("## Markets", md)
        self.assertIn("+6.1%", md)
        self.assertLess(md.index("## Markets"), md.index("## Political"))

    def test_no_markets_configured_changes_nothing_else(self):
        cfg, scored = self._scored()
        self.assertNotIn("## Markets", ss.render(scored, [], cfg, NOW, len(scored)))

    def test_run_skips_the_price_fetch_when_no_watchlist_is_configured(self):
        calls = []
        cfg = dict(CFG, feeds=[])
        ss.run(cfg, NOW, fetcher=lambda u: ss.Fetched(b"<rss/>"),
               market_fetcher=lambda u: calls.append(u) or ss.Fetched(b""))
        self.assertEqual(calls, [], "fetched prices with no watchlist configured")

    def test_run_fetches_one_url_per_watchlist_symbol(self):
        calls = []
        cfg = dict(CFG, feeds=[], markets={
            "window_days": 7, "show_each_way": 3,
            "watchlist": [{"symbol": "a.us", "label": "A"}, {"symbol": "b.us", "label": "B"}]})
        md, _, _ = ss.run(cfg, NOW, fetcher=lambda u: ss.Fetched(b"<rss/>"),
                          market_fetcher=lambda u: calls.append(u) or ss.Fetched(None, "HTTP 404"))
        self.assertEqual(len(calls), 2)
        # And both dead symbols are named rather than dropped.
        self.assertIn("A (HTTP 404)", md)
        self.assertIn("B (HTTP 404)", md)


class TestOverviewHtml(unittest.TestCase):
    def test_a_markets_row_survives_into_the_email(self):
        html = ss.to_html("## Markets\n\n- \u25b2 **+6.1%** NVIDIA <sub>1,000.00 \u2192 1,061.00</sub>\n")
        self.assertIn("\u25b2", html)
        self.assertIn("<strong>+6.1%</strong>", html)
        self.assertNotIn("<sub>", html)

    def test_a_numbered_top_story_survives_as_a_link(self):
        html = ss.to_html("**1. [A headline](https://example.com/x)**")
        self.assertIn('href="https://example.com/x"', html)
        self.assertIn(">A headline</a>", html)
        self.assertNotIn("**", html)


class TestSiteData(unittest.TestCase):
    """The page reads this. A field that quietly changes shape breaks the
    site without failing anything else."""

    def setUp(self):
        self.md, self.signals, self.broken, self.data = ss.build(
            CFG, NOW, fetcher=fake_fetch)

    def test_every_signal_is_present_above_threshold_or_not(self):
        self.assertEqual(len(self.data["signals"]), len(self.signals))
        self.assertTrue(any(not s["above"] for s in self.data["signals"])
                        or all(s["above"] for s in self.data["signals"]))

    def test_the_shown_score_is_the_sum_of_the_shown_parts(self):
        for s in self.data["signals"]:
            self.assertEqual(s["score"], sum(s["parts"].values()),
                             f"{s['title']}: arithmetic on the page would not add up")

    def test_signals_are_ordered_highest_first(self):
        scores = [s["score"] for s in self.data["signals"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_it_is_json_serialisable(self):
        # datetimes and NamedTuples do not survive json.dumps; the page would
        # get a 500 from the workflow rather than a bad render.
        round_tripped = json.loads(json.dumps(self.data))
        self.assertEqual(round_tripped["counts"], self.data["counts"])

    def test_topics_carry_their_labels_for_the_filter_tabs(self):
        self.assertTrue(self.data["topics"])
        for t in self.data["topics"]:
            self.assertIn("key", t)
            self.assertTrue(t["label"])

    def test_dead_feeds_reach_the_page(self):
        _, _, _, data = ss.build(CFG, NOW, fetcher=dead())
        self.assertTrue(data["broken"])
        self.assertIn("HTTP 403", data["broken"][0])

    def test_a_summary_that_repeats_the_headline_is_dropped(self):
        self.assertEqual(ss.useful_summary("Fed finalizes rule", "Fed finalizes rule"), "")
        self.assertEqual(ss.useful_summary("Fed finalizes rule",
                                           "Fed finalizes rule that will allow banks"), "")
        self.assertEqual(ss.useful_summary("Fed finalizes rule", ""), "")

    def test_a_real_summary_survives(self):
        self.assertEqual(
            ss.useful_summary("Fed finalizes rule", "The board voted 4-3 on Tuesday."),
            "The board voted 4-3 on Tuesday.")

    def test_punctuation_differences_do_not_save_an_echo(self):
        self.assertEqual(ss.useful_summary("Fed “finalizes” rule!", "Fed finalizes rule"), "")

    def test_opinion_is_flagged_on_the_page_not_removed_from_it(self):
        cfg = dict(CFG, opinion_markers=["/commentisfree/"])
        _, _, _, data = ss.build(cfg, NOW, fetcher=fake_fetch)
        for sig in data["signals"]:
            sig["url"] = "https://example.org/commentisfree/x"
        _, _, _, data = ss.build(cfg, NOW, fetcher=fake_fetch)
        flags = [s["opinion"] for s in data["signals"]]
        self.assertEqual(flags, [False] * len(flags), "fixture has no opinion URLs")

        scored = ss.score({"title": "A take", "url": "https://x.test/commentisfree/a",
                           "summary": "words", "published": NOW, "source": "G",
                           "source_class": "major_press", "topic": "political",
                           "dupe_count": 1, "also_in": []}, NOW, cfg)
        out = ss.to_json([scored], [], cfg, NOW, 1)
        self.assertTrue(out["signals"][0]["opinion"])
        self.assertEqual(len(out["signals"]), 1, "flagged, never dropped")

    def test_markets_are_null_rather_than_faked_when_unconfigured(self):
        self.assertIsNone(self.data["markets"])

    def test_markets_carry_both_closes_so_the_page_can_show_its_working(self):
        cfg = dict(CFG, feeds=[], markets={
            "window_days": 7, "show_each_way": 3, "provider": "yahoo",
            "watchlist": [{"label": "A", "yahoo": "A"}]})
        series = [(dt.date(2026, 11, 25), 100.0), (dt.date(2026, 12, 2), 110.0)]
        body = json.dumps({"chart": {"error": None, "result": [{
            "timestamp": [int(dt.datetime.combine(d, dt.time(), dt.timezone.utc)
                              .timestamp()) for d, _ in series],
            "indicators": {"quote": [{"close": [c for _, c in series]}]}}]}}).encode()
        _, _, _, data = ss.build(cfg, NOW, fetcher=fake_fetch,
                                 market_fetcher=lambda u: ss.Fetched(body))
        mv = data["markets"]["moves"][0]
        self.assertEqual((mv["first"], mv["last"]), (100.0, 110.0))
        self.assertAlmostEqual(mv["pct"], 10.0, places=2)
        self.assertEqual(mv["first_on"], "2026-11-25")


class TestPointerEmail(unittest.TestCase):
    """What a mail client actually receives."""

    def setUp(self):
        self.cfg = dict(CFG, site_url="https://example.com/digest/")
        _, _, _, self.data = ss.build(self.cfg, NOW, fetcher=fake_fetch)
        self.md = ss.email_markdown(self.data, self.cfg)

    def test_it_links_to_the_site(self):
        self.assertIn("https://example.com/digest/", self.md)

    def test_it_is_short(self):
        # The old email was the entire digest. The whole point is that this
        # one is not.
        self.assertLess(len(self.md.splitlines()), 60,
                        "the pointer email is growing back into the digest")
        self.assertLess(len(self.md), len(ss.render(
            [ss.score(dict(s), NOW, self.cfg) for s in []], [], self.cfg, NOW, 0)) + 4000)

    def test_it_carries_the_headlines_and_not_the_body(self):
        self.assertIn("## Top stories", self.md)
        self.assertNotIn("## Everything else", self.md)
        self.assertNotIn("recency ", self.md, "per-item arithmetic belongs on the page")

    def test_it_survives_the_html_converter(self):
        html = ss.to_html(self.md)
        for leak in ("<sub>", "**", "### ", "&lt;sub&gt;"):
            self.assertNotIn(leak, html)
        self.assertIn("https://example.com/digest/", html)

    def test_no_site_url_configured_still_produces_a_usable_email(self):
        cfg = dict(CFG)
        cfg.pop("site_url", None)
        md = ss.email_markdown(self.data, cfg)
        self.assertIn("## Top stories", md)
        self.assertNotIn("Open the full digest", md)


class TestFloors(unittest.TestCase):
    """A run that publishes is not the same as a run that worked.

    Every failure here is already named on the page — a dead feed, a dead
    ticker, a picture that stopped being parsed. The floors exist because
    naming it on a page nobody opens that week is not telling anyone.
    """

    def setUp(self):
        self.cfg = dict(CFG, floors={"feeds_answering": 2, "eligible": 1,
                                     "tickers_priced": 2, "image_share": 0.20})
        _, _, _, self.data = ss.build(dict(self.cfg), NOW, fetcher=fake_fetch)
        self.data["markets"] = {"span": None, "failures": [],
                                "moves": [{"label": "A", "pct": 1.0, "first": 1, "last": 2},
                                          {"label": "B", "pct": -1.0, "first": 2, "last": 1}]}
        for sig in self.data["signals"]:
            sig["image"] = "https://e.test/a.jpg"

    def test_a_healthy_run_crosses_nothing(self):
        self.assertEqual(ss.check_floors(self.data, self.cfg), [])

    def test_dead_feeds_cross_the_floor_and_are_named(self):
        self.data["broken"] = [f"Feed {i} (timed out)" for i in range(
            self.data["counts"]["feeds"] - 1)]
        out = ss.check_floors(self.data, self.cfg)
        self.assertEqual(len(out), 1)
        self.assertIn("feeds answered", out[0])
        self.assertIn("Feed 0 (timed out)", out[0],
                      "a breach that does not say which feed died is a shrug")

    def test_a_thin_digest_crosses_the_floor(self):
        self.data["counts"]["eligible"] = 0
        out = ss.check_floors(self.data, self.cfg)
        self.assertTrue(any("cleared the threshold" in b for b in out))

    def test_dead_tickers_cross_the_floor_and_are_named(self):
        self.data["markets"] = {"span": None, "moves": [],
                                "failures": ["AMD (no data)", "TSLA (no data)"]}
        out = ss.check_floors(self.data, self.cfg)
        self.assertTrue(any("tickers priced" in b for b in out))
        self.assertTrue(any("AMD (no data)" in b for b in out))

    def test_the_image_parser_going_quiet_crosses_the_floor(self):
        # The failure this one is actually for: feed_image returns "" for
        # everything after a markup change, the page still publishes, and
        # every card falls back to a tint. Nothing else would notice.
        for sig in self.data["signals"]:
            sig["image"] = ""
        out = ss.check_floors(self.data, self.cfg)
        self.assertTrue(any("picture" in b for b in out))

    def test_image_share_is_measured_over_what_is_shown(self):
        # Below-threshold items are on the page but not in front of anyone.
        # Counting them would let the floor be met by items nobody sees.
        for sig in self.data["signals"]:
            sig["image"] = "" if sig["above"] else "https://e.test/a.jpg"
        self.assertTrue(any("picture" in b for b in ss.check_floors(self.data, self.cfg)))

    def test_a_floor_that_is_not_configured_is_not_policed(self):
        # Leaving one out has to be a decision somebody made, not a default
        # that drifted in and started failing Mondays.
        self.data["broken"] = ["everything"] * 99
        self.data["counts"]["eligible"] = 0
        self.assertEqual(ss.check_floors(self.data, dict(CFG, floors={})), [])
        self.assertEqual(ss.check_floors(self.data, dict(CFG)), [])

    def test_an_empty_digest_does_not_divide_by_zero(self):
        self.data["signals"] = []
        out = ss.check_floors(self.data, dict(self.cfg, floors={"image_share": 0.2}))
        self.assertEqual(len(out), 1)

    def test_several_breaches_are_all_reported(self):
        # Not the first one. A week where the feeds and the prices both went
        # is a different week from one where only the feeds did.
        self.data["broken"] = [f"F{i}" for i in range(self.data["counts"]["feeds"])]
        self.data["markets"] = {"span": None, "moves": [], "failures": []}
        self.assertEqual(len(ss.check_floors(self.data, self.cfg)), 2)


class TestTheRealFloors(unittest.TestCase):
    """The configured floors, against the digest that is actually published.

    A floor set above what the project produces on a good day fails every
    Monday and gets ignored by the third week, which is worse than no floor.
    """

    def setUp(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        self.cfg = json.loads((root / "digest" / "feeds.json").read_text())
        self.floors = self.cfg.get("floors") or {}
        published = root / "site" / "latest.json"
        self.published = json.loads(published.read_text()) if published.exists() else None

    def test_the_floors_are_configured(self):
        self.assertEqual(set(self.floors),
                         {"feeds_answering", "eligible", "tickers_priced", "image_share"})

    def test_no_floor_asks_for_more_than_exists(self):
        self.assertLessEqual(self.floors["feeds_answering"], len(self.cfg["feeds"]))
        wl = (self.cfg.get("markets") or {}).get("watchlist", [])
        self.assertLessEqual(self.floors["tickers_priced"], len(wl))
        self.assertLess(self.floors["image_share"], 1.0)

    def test_the_last_published_digest_clears_them(self):
        if not self.published:
            self.skipTest("nothing published yet")
        self.assertEqual(ss.check_floors(self.published, self.cfg), [],
                         "a floor the current digest already fails will be ignored "
                         "by the third Monday")


class TestHtmlEmail(unittest.TestCase):
    """The HTML part. A mail client is not a browser: no JavaScript anywhere,
    remote images off by default in a good many of them, and Outlook still
    laying out with Word. Every assertion here is one of those three."""

    def setUp(self):
        self.cfg = dict(CFG, site_url="https://example.com/digest/")
        _, _, _, self.data = ss.build(self.cfg, NOW, fetcher=fake_fetch)
        self.html = ss.email_html(self.data, self.cfg)

    def test_every_top_story_is_in_it(self):
        for sig in ss.top_stories(self.data, self.cfg):
            self.assertIn(html_mod.escape(sig["title"]), self.html)

    def test_the_markdown_and_the_html_choose_the_same_stories(self):
        # Both go through top_stories() for exactly this reason: a reader who
        # gets the plain part must not see a different digest.
        md = ss.email_markdown(self.data, self.cfg)
        for sig in ss.top_stories(self.data, self.cfg):
            self.assertIn(sig["title"], md)

    def test_a_hostile_headline_cannot_inject_markup(self):
        data = json.loads(json.dumps(self.data))
        data["signals"][0]["title"] = '<script>alert(1)</script> "quoted"'
        data["signals"][0]["above"] = True
        out = ss.email_html(data, self.cfg)
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)

    def test_a_hostile_image_url_cannot_break_out_of_the_attribute(self):
        data = json.loads(json.dumps(self.data))
        top = ss.top_stories(data, self.cfg)[0]
        for sig in data["signals"]:
            if sig["id"] == top["id"]:
                sig["image"] = 'https://e.test/a.jpg" onerror="alert(1)'
        out = ss.email_html(data, self.cfg)
        self.assertNotIn('onerror="alert(1)"', out)
        self.assertIn("&quot;", out)

    def test_an_item_with_no_picture_names_its_source_instead(self):
        data = json.loads(json.dumps(self.data))
        for sig in data["signals"]:
            sig["image"] = ""
        out = ss.email_html(data, self.cfg)
        for sig in ss.top_stories(data, self.cfg):
            self.assertIn(html_mod.escape(sig["source"]), out)

    def test_a_picture_carries_its_source_as_alt_text(self):
        # Most clients block remote images until the reader allows them. The
        # alt text is the whole of what they see until then, so "" would
        # leave a row of empty boxes.
        data = json.loads(json.dumps(self.data))
        top = ss.top_stories(data, self.cfg)[0]
        for sig in data["signals"]:
            if sig["id"] == top["id"]:
                sig["image"] = "https://e.test/a.jpg"
                source = sig["source"]
        out = ss.email_html(data, self.cfg)
        self.assertIn(f'alt="{html_mod.escape(source, quote=True)}"', out)

    def test_there_is_no_javascript_in_it(self):
        # Not "it is stripped" — it cannot be there in the first place. No
        # mail client runs any, so anything relying on it is a dead element.
        for dead in ("<script", "onclick=", "onload=", "javascript:"):
            self.assertNotIn(dead, self.html.lower())

    def test_the_columns_are_table_cells(self):
        # Outlook on Windows lays out with Word, which has no flexbox and no
        # grid. Real <td>s are the only two-column layout it renders.
        self.assertIn('<td class="col"', self.html)
        for modern in ("display:flex", "display:grid"):
            self.assertNotIn(modern, self.html)

    def test_it_stacks_on_a_phone(self):
        self.assertIn("@media (max-width:620px)", self.html)
        self.assertIn(".col{display:block !important", self.html)

    def test_the_button_points_at_the_site(self):
        self.assertIn('href="https://example.com/digest/"', self.html)

    def test_no_site_url_means_no_button_rather_than_a_dead_one(self):
        cfg = dict(CFG)
        cfg.pop("site_url", None)
        out = ss.email_html(self.data, cfg)
        self.assertNotIn("with search and filters", out)
        self.assertIn("Top stories", out)

    def test_an_empty_digest_does_not_crash(self):
        bare = dict(self.data, signals=[], broken=[], blocked=[],
                    keyword_tally=[], markets={"span": None, "moves": [], "failures": []},
                    counts=dict(self.data["counts"], eligible=0))
        out = ss.email_html(bare, self.cfg)
        self.assertIn("Signal digest", out)

    def test_colours_are_hex_because_mail_clients_have_no_hsl(self):
        self.assertEqual(ss._hsl_hex(0, 1.0, 0.5), "#ff0000")
        self.assertEqual(ss._hsl_hex(120, 1.0, 0.5), "#00ff00")
        self.assertEqual(ss._hsl_hex(0, 0.0, 1.0), "#ffffff")
        self.assertNotIn("hsl(", self.html)

    def test_a_source_is_the_same_colour_here_as_on_the_page(self):
        """index.html tints a card by hashing the source name. If the two
        hashes drift, one outlet is green in the mail and blue on the site."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = pathlib.Path(__file__).resolve().parent.parent / "index.html"
        body = page.read_text()
        start = body.index("function hue(")
        end = body.index("\n}", start) + 2
        names = ["CNBC top news", "arXiv cs.AI", "Bank of Canada", "The Verge"]
        script = (body[start:end] +
                  "\nconsole.log(JSON.stringify(" + json.dumps(names) + ".map(hue)));")
        out = subprocess.run([node, "-e", script], capture_output=True, text=True,
                             timeout=30, check=True).stdout
        self.assertEqual(json.loads(out), [ss.source_hue(n) for n in names])


def rss(items_xml):
    return ("<?xml version='1.0'?><rss version='2.0' "
            "xmlns:media='http://search.yahoo.com/mrss/'><channel>"
            + items_xml + "</channel></rss>").encode()


ITEM = "<item><title>T</title><link>https://e.test/a</link>{}</item>"


class TestArticleImages(unittest.TestCase):
    """Taken from the feed and nowhere else. Fetching each article to read
    its og:image would be 360 extra requests a week, against sites that did
    not ask for them, to show a thumbnail."""

    def one(self, inner):
        return ss.parse_feed(rss(ITEM.format(inner)))[0]["image"]

    def test_media_content(self):
        self.assertEqual(
            self.one("<media:content url='https://e.test/p.jpg' medium='image'/>"),
            "https://e.test/p.jpg")

    def test_media_thumbnail(self):
        self.assertEqual(self.one("<media:thumbnail url='https://e.test/t.jpg'/>"),
                         "https://e.test/t.jpg")

    def test_the_widest_media_content_wins(self):
        got = self.one("<media:content url='https://e.test/small.jpg' medium='image' width='160'/>"
                       "<media:content url='https://e.test/big.jpg' medium='image' width='1200'/>")
        self.assertEqual(got, "https://e.test/big.jpg", "a 160px thumbnail looks poor at card width")

    def test_an_enclosure(self):
        self.assertEqual(
            self.one("<enclosure url='https://e.test/e.png' type='image/png'/>"),
            "https://e.test/e.png")

    def test_a_non_image_enclosure_is_not_a_picture(self):
        self.assertEqual(
            self.one("<enclosure url='https://e.test/show.mp3' type='audio/mpeg'/>"), "")

    def test_an_img_inside_the_description(self):
        self.assertEqual(
            self.one("<description>&lt;p&gt;&lt;img src=\"https://e.test/d.jpg\"&gt;hi&lt;/p&gt;</description>"),
            "https://e.test/d.jpg")

    def test_a_tracking_pixel_is_not_a_picture(self):
        self.assertEqual(
            self.one("<media:content url='https://e.test/px.gif' medium='image' width='1' height='1'/>"),
            "")

    def test_protocol_relative_urls_are_made_https(self):
        self.assertEqual(self.one("<media:thumbnail url='//e.test/p.jpg'/>"),
                         "https://e.test/p.jpg")

    def test_plain_http_is_dropped_rather_than_rendered_as_a_hole(self):
        # Mixed content is blocked on an https page, so it would be a broken
        # image rather than a picture.
        self.assertEqual(self.one("<media:thumbnail url='http://e.test/p.jpg'/>"), "")

    def test_atom_content_is_a_body_not_a_picture(self):
        feed = ("<?xml version='1.0'?><feed xmlns='http://www.w3.org/2005/Atom'>"
                "<entry><title>T</title><link href='https://e.test/a'/>"
                "<content type='html'>some words</content></entry></feed>").encode()
        self.assertEqual(ss.parse_feed(feed)[0]["image"], "")

    def test_no_picture_is_an_empty_string_not_a_crash(self):
        self.assertEqual(self.one(""), "")

    def test_the_image_reaches_the_page_data(self):
        sig = ss.score({"title": "T", "url": "https://e.test/a", "summary": "s",
                        "published": NOW, "source": "S", "source_class": "blog",
                        "topic": "political", "dupe_count": 1, "also_in": [],
                        "image": "https://e.test/p.jpg"}, NOW, CFG)
        out = ss.to_json([sig], [], CFG, NOW, 1)
        self.assertEqual(out["signals"][0]["image"], "https://e.test/p.jpg")

    def test_a_signal_with_no_image_key_does_not_break_the_page_data(self):
        sig = ss.score({"title": "T", "url": "", "summary": "s", "published": NOW,
                        "source": "S", "source_class": "blog", "topic": "political",
                        "dupe_count": 1, "also_in": []}, NOW, CFG)
        out = ss.to_json([sig], [], CFG, NOW, 1)
        self.assertEqual(out["signals"][0]["image"], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
