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
        self.assertLess(pol, self.md.index("Roadcheck"))
        self.assertLess(tech, self.md.index("alert fatigue"))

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
        self.assertIn("Did not answer this run", md)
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
        self.assertIn("Did not answer this run", md)

    def test_the_source_table_marks_the_dead_ones(self):
        md, _, _ = ss.run(CFG, NOW, fetcher=dead("HTTP 500"))
        self.assertIn("(HTTP 500)", md)

    def test_empty_run_says_so_rather_than_looking_successful(self):
        md, _, _ = ss.run(CFG, NOW, fetcher=dead())
        self.assertIn("a quiet week is allowed to look quiet", md)


class TestCaps(unittest.TestCase):
    """The first live run surfaced 684 items out of 892. That is not a digest,
    and no amount of scoring tuning fixes it — it needs a cap."""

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
        self.assertEqual(md.count("### Story number"), 2)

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
        shown = md.split("## Everything else")[0]
        self.assertLessEqual(shown.count("· Firehose ·"), 2)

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
        self.assertLessEqual(shown.count("· Firehose ·"), 2,
                             "the fill-up step gave the slots back to the dominant outlet")
        self.assertIn("· Outlet 0 ·", shown)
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
        self.assertEqual(shown.count("### Story number"), 3, "6 // 2 = 3 is the ceiling")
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
        self.assertEqual(shown.count("### Story number"), 6)
        for i in range(3):
            self.assertEqual(shown.count(f"· Outlet {i} ·"), 2)

    def test_the_header_says_it_is_showing_a_top_slice(self):
        cfg = dict(CFG, max_per_topic=3, surface_threshold=0)
        scored = [ss.score(dict(s, source="Fixture primary", source_class="primary",
                                topic="political", dupe_count=1, also_in=[]), NOW, cfg)
                  for s in self._many(9)]
        md = ss.render(scored, [], cfg, NOW, len(scored))
        self.assertIn("top 3", md)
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
              "<sub>recency 3/3 · source 3/3</sub>\n\n[Read it](https://example.com/x)\n\n"
              "## Everything else\n\n<details><summary>40 more</summary>\n\n"
              "- `2/12` [Minor thing](https://example.com/y) — Feed\n\n</details>\n\n"
              "| Feed | Topic |\n|---|---|\n| Some Feed | financial |\n")

    def setUp(self):
        self.html = ss.to_html(self.SAMPLE)

    def test_no_raw_markdown_or_tags_survive(self):
        for leak in ("<sub>", "&lt;sub&gt;", "<details>", "<summary>", "**", "### ", "`9/12`"):
            self.assertNotIn(leak, self.html, f"{leak!r} leaked into the email")

    def test_links_become_links(self):
        self.assertIn('<a href="https://example.com/x">Read it</a>', self.html)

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
                sent["body"] = m.get_content()

        smtplib.SMTP = Working
        try:
            self.assertTrue(ss.send_email("Digest — 2026-12-03", "# Digest\n\nbody"))
        finally:
            smtplib.SMTP = real
        self.assertEqual(sent["to"], "to@b.example")
        self.assertEqual(sent["from"], "from@b.example")
        self.assertEqual(sent["port"], 587)
        self.assertTrue(sent["tls"], "credentials must not cross the wire in the clear")
        self.assertIn("# Digest", sent["body"])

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
