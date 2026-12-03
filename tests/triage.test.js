/* Tests for the triage engine and its adapters. Zero dependencies: node's
 * own assert is a perfectly good test framework for something this size.
 *
 *   node tests/triage.test.js
 */
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");

const T = require("../triage/triage.js");
const gh = require("../triage/adapters/github.js");
const generic = require("../triage/adapters/generic.js");

const HERE = __dirname;
const profile = (name) =>
  JSON.parse(fs.readFileSync(path.join(HERE, "..", "triage", "families", name), "utf8"));

const GH = profile("github.json");
const EMAIL = profile("email.json");
const FIXTURE = JSON.parse(
  fs.readFileSync(path.join(HERE, "fixtures", "github-notifications.json"), "utf8"));

const NOW = "2026-12-03T14:20:00Z";
let passed = 0;
function test(name, fn) {
  try { fn(); passed++; }
  catch (e) { console.error("FAIL: " + name + "\n  " + e.message); process.exitCode = 1; }
}

const run = (alerts, prof, extra) =>
  T.triage(alerts, Object.assign({ profile: prof, now: NOW }, (prof && prof.defaults) || {}, extra || {}));

const at = (hoursAgo) => new Date(Date.parse(NOW) - hoursAgo * 3600000).toISOString();
const alert = (family, hoursAgo, thread) =>
  ({ id: family + hoursAgo, family, at: at(hoursAgo), thread: thread || family + hoursAgo, title: family });

// ------------------------------------------------------------------ scoring

test("score is the sum of its stated parts", () => {
  const out = run([alert("review_requested", 1)], GH);
  const r = out.rows[0];
  const sum = r.parts.reduce((a, p) => a + p.value, 0);
  assert.strictEqual(r.score, sum, "the shown arithmetic must equal the score");
});

test("every row can explain itself", () => {
  const out = run(gh.toAlerts(FIXTURE.notifications), GH);
  out.rows.forEach((r) => {
    assert.ok(r.parts.length >= 4, "fewer than four components for " + r.label);
    assert.ok(r.reason && r.reason.length > 10, "no reason given for " + r.label);
    assert.ok(r.action && r.action.length > 10, "no recommendation for " + r.label);
  });
});

test("a low-trust family never interrupts", () => {
  const out = run([alert("bot_noise", 0.2)], GH);
  assert.notStrictEqual(out.rows[0].bucket, "now");
});

test("high consequence plus a running clock does interrupt", () => {
  const out = run([alert("security_alert", 0.5)], GH);
  assert.strictEqual(out.rows[0].bucket, "now");
});

// ------------------------------------------------------------------ windows

test("something past its window is missed, not urgent", () => {
  const fresh = run([alert("ci_failed", 0.5)], GH).rows[0];
  const stale = run([alert("ci_failed", 40)], GH).rows[0];
  assert.strictEqual(fresh.bucket, "now");
  assert.strictEqual(stale.bucket, "missed");
  assert.strictEqual(fresh.score, stale.score, "the score is the same; only the window moved it");
});

test("missed is counted, because a pile of missed things IS the problem", () => {
  const out = run([alert("ci_failed", 40), alert("review_requested", 200, "x")], GH);
  assert.ok(out.missedWindow >= 1);
});

// ------------------------------------------------------------------- dedupe

test("one conversation is one row, however many notifications it sent", () => {
  const out = run([
    alert("review_comment", 1, "pr/441"),
    alert("review_comment", 1.2, "pr/441"),
    alert("review_comment", 1.5, "pr/441")
  ], GH);
  assert.strictEqual(out.afterDedupe, 1);
  assert.strictEqual(out.rows[0].count, 3);
});

test("repetition raises the score by exactly one, not by three", () => {
  const one = run([alert("review_comment", 1, "a")], GH).rows[0];
  const many = run([
    alert("review_comment", 1, "b"), alert("review_comment", 1.1, "b"),
    alert("review_comment", 1.2, "b"), alert("review_comment", 1.3, "b")
  ], GH).rows[0];
  assert.strictEqual(many.score - one.score, 1);
});

test("different conversations do not collapse into each other", () => {
  const out = run([alert("review_comment", 1, "pr/1"), alert("review_comment", 1, "pr/2")], GH);
  assert.strictEqual(out.afterDedupe, 2);
});

// -------------------------------------------------------------- consistency

test("a suppressed row is never told to go and act", () => {
  const out = run(gh.toAlerts(FIXTURE.notifications), GH);
  out.buckets.suppressed.forEach((r) => {
    assert.doesNotMatch(r.action, /\b(reply|call|look now|do it|open the)\b/i,
      "suppressed row tells you to act: " + r.action);
  });
});

test("nothing claims to be both unactionable and urgent", () => {
  const out = run(gh.toAlerts(FIXTURE.notifications), GH);
  out.rows.forEach((r) => {
    if (/not actionable|no action/i.test(r.reason)) {
      assert.notStrictEqual(r.bucket, "now", r.label + " is in NOW but says it is not actionable");
    }
  });
});

test("buckets partition the rows — nothing is lost or counted twice", () => {
  const out = run(gh.toAlerts(FIXTURE.notifications), GH);
  const total = Object.keys(out.buckets).reduce((a, k) => a + out.buckets[k].length, 0);
  assert.strictEqual(total, out.rows.length);
  assert.strictEqual(out.rows.length, out.afterDedupe);
});

// ---------------------------------------------------------------- profiles

test("the engine has no families of its own baked into its logic", () => {
  const src = fs.readFileSync(path.join(HERE, "..", "triage", "triage.js"), "utf8");
  ["review_requested", "ci_failed", "newsletter", "dtc_critical"].forEach((f) => {
    assert.ok(!src.includes('"' + f + '"'),
      "engine hardcodes the family " + f + " — families belong in a profile");
  });
});

test("two profiles rank the same stream differently, which is the point", () => {
  const a = run([alert("newsletter", 1)], EMAIL).rows[0];
  assert.strictEqual(a.bucket, "suppressed");
  const b = run([alert("reply_awaited", 1)], EMAIL).rows[0];
  assert.ok(b.score > a.score);
});

test("an unknown family is surfaced, not silently swallowed", () => {
  const out = run([alert("something_nobody_classified", 1)], GH);
  assert.strictEqual(out.rows.length, 1);
  assert.ok(out.rows[0].unknownFamily);
  assert.notStrictEqual(out.rows[0].bucket, "suppressed",
    "an unclassified notification must not vanish");
});

test("a personal family is never phrased as an accusation", () => {
  const prof = { families: { conduct: {
    label: "Conduct flag", time: 2, consequence: 2, actionable: 2,
    fp: 0.4, window: 1440, personal: true, do: "Have a conversation about it." } } };
  const r = run([alert("conduct", 1)], prof).rows[0];
  assert.match(r.action, /not a pattern/i);
});

// ---------------------------------------------------------------- the shift

test("outside working hours, only safety-grade things interrupt", () => {
  const night = "2026-12-03T03:00:00Z";
  const quiet = T.triage([{ id: "x", family: "review_requested", at: night, thread: "x" }],
    Object.assign({ profile: GH, now: night }, GH.defaults));
  assert.notStrictEqual(quiet.rows[0].bucket, "now");
});

// --------------------------------------------------------- github adapter

test("github reasons map onto families", () => {
  assert.strictEqual(gh.classify({ reason: "review_requested", subject: {} }), "review_requested");
  assert.strictEqual(gh.classify({ reason: "security_alert", subject: {} }), "security_alert");
  assert.strictEqual(gh.classify({ reason: "mention", subject: {} }), "mentioned");
  assert.strictEqual(gh.classify({ reason: "team_mention", subject: {} }), "mentioned");
  assert.strictEqual(gh.classify({ reason: "assign", subject: {} }), "assigned");
});

test("a failing check suite is read as a failing check suite", () => {
  assert.strictEqual(
    gh.classify({ reason: "subscribed", subject: { type: "CheckSuite", title: "CI failed" } }),
    "ci_failed");
});

test("dependency bots are recognised by their title, which is all GitHub gives you", () => {
  assert.strictEqual(
    gh.classify({ reason: "subscribed", subject: { type: "PullRequest", title: "Bump lodash from 4.17.20 to 4.17.21" } }),
    "bot_noise");
});

test("every family the adapter can emit exists in the shipped profile", () => {
  const emitted = new Set(gh.toAlerts(FIXTURE.notifications).map((a) => a.family));
  emitted.forEach((f) => assert.ok(GH.families[f], "adapter emits " + f + ", profile has no such family"));
});

test("notifications about one thread share a thread key", () => {
  const alerts = gh.toAlerts(FIXTURE.notifications);
  const uploader = alerts.filter((a) => /retry backoff/.test(a.title));
  assert.ok(uploader.length > 1);
  assert.strictEqual(new Set(uploader.map((a) => a.thread)).size, 1);
});

test("the fixture is labelled as invented", () => {
  assert.match(FIXTURE._note, /synthetic/i);
  FIXTURE.notifications.forEach((n) => assert.strictEqual(n._synthetic, true));
});

test("the whole fixture inbox reduces to a handful of interruptions", () => {
  const out = run(gh.toAlerts(FIXTURE.notifications), GH);
  assert.strictEqual(out.received, 20);
  assert.ok(out.interruptions <= 4, "got " + out.interruptions + " interruptions from 20 items");
  assert.ok(out.buckets.suppressed.length >= 5);
});

// -------------------------------------------------------- generic adapter

test("csv parsing survives quotes and embedded commas", () => {
  const rows = generic.parseCSV('subject,from\n"Hello, world",a@b.com\n"He said ""hi""",c@d.com\n');
  assert.strictEqual(rows.length, 2);
  assert.strictEqual(rows[0].subject, "Hello, world");
  assert.strictEqual(rows[1].subject, 'He said "hi"');
});

test("csv parsing ignores a trailing blank line", () => {
  assert.strictEqual(generic.parseCSV("a,b\n1,2\n\n").length, 1);
});

test("rules match in order and the first one wins", () => {
  const rules = ["family=newsletter if from~substack", "family=personal if from~.*"].map(generic.parseRule);
  assert.strictEqual(generic.applyRules({ from: "x@substack.com" }, rules, "fyi"), "newsletter");
  assert.strictEqual(generic.applyRules({ from: "mum@example.com" }, rules, "fyi"), "personal");
  assert.strictEqual(generic.applyRules({ nope: "" }, [], "fyi"), "fyi");
});

test("a malformed rule fails loudly rather than matching nothing quietly", () => {
  assert.throws(() => generic.parseRule("newsletter when from is substack"), /cannot parse rule/);
});

test("column mapping reaches the engine", () => {
  const alerts = generic.toAlerts(
    [{ received: at(1), subject: "Invoice 42 due Friday", sender: "billing@acme.com" }],
    { map: { at: "received", title: "subject", where: "sender" },
      rules: ["family=money if sender~billing@"], defaultFamily: "notification" });
  assert.strictEqual(alerts[0].family, "money");
  assert.strictEqual(alerts[0].title, "Invoice 42 due Friday");
  const out = run(alerts, EMAIL);
  assert.ok(out.rows[0].score > 0);
});

test("with no thread column, the same subject from the same sender is one thread", () => {
  const alerts = generic.toAlerts([
    { at: at(1), title: "Re: budget", where: "a@b.com" },
    { at: at(1.5), title: "Re: budget", where: "a@b.com" },
    { at: at(1), title: "Re: budget", where: "someone-else@b.com" }
  ], { defaultFamily: "personal" });
  assert.strictEqual(new Set(alerts.map((a) => a.thread)).size, 2);
});

// ------------------------------------------------------------------- guard

test("the suite can actually fail", () => {
  // A test file that cannot go red is decoration.
  let caught = false;
  try { assert.strictEqual(1, 2); } catch (e) { caught = true; }
  assert.ok(caught);
});

if (!process.exitCode) console.log(passed + " triage tests passed");
