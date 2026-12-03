/* Adapter: GitHub notifications -> the triage engine's alert shape.
 *
 * Input is exactly what `gh api /notifications` gives you. No token handling
 * here on purpose — the gh CLI already solved that, and an adapter that asks
 * for your credentials is an adapter you should not run.
 *
 *   gh api "/notifications?all=false&per_page=50" > inbox.json
 *   node triage/adapters/github.js inbox.json
 *
 * An adapter's whole job is to answer two questions about each item:
 *   which family is this, and when did it happen.
 * Everything else — ranking, bucketing, dedupe — is the engine's problem.
 * That is the contract, and it is about thirty lines per app.
 */
"use strict";

/** GitHub's `reason` is close to a family, but not close enough to use raw. */
function classify(n) {
  const reason = n.reason || "";
  const subject = (n.subject && n.subject.type) || "";
  const title = ((n.subject && n.subject.title) || "").toLowerCase();
  const actor = ((n.subject && n.subject.title) || "");

  if (reason === "security_alert") return "security_alert";
  if (reason === "review_requested") return "review_requested";
  if (reason === "mention" || reason === "team_mention") return "mentioned";
  if (reason === "assign") return "assigned";

  if (subject === "CheckSuite" || /\b(ci|build|workflow|pipeline)\b.*\b(fail|failing|failed|broke)\b/.test(title)) {
    return "ci_failed";
  }
  if (subject === "Release") return "release";

  // Dependency bots announce themselves in the title far more reliably than
  // in any field GitHub gives you.
  if (/\b(dependabot|renovate|snyk|bump .+ from .+ to )\b/i.test(actor)) return "bot_noise";

  if (reason === "comment" || reason === "review") return "review_comment";
  if (reason === "author") return "author_activity";
  if (reason === "state_change") return "state_change";
  if (reason === "subscribed") return "subscribed";
  return "subscribed";
}

/** The thread key is what dedupe collapses on: forty comments on one PR is
 *  one thing you have to go and look at, not forty. */
function threadKey(n) {
  const url = (n.subject && n.subject.url) || "";
  return url || ((n.repository && n.repository.full_name) || "?") + "|" +
                ((n.subject && n.subject.title) || "?");
}

function toAlerts(notifications) {
  return (notifications || []).map(function (n) {
    return {
      id: n.id,
      family: classify(n),
      at: n.updated_at || n.last_read_at || null,
      thread: threadKey(n),
      title: (n.subject && n.subject.title) || "(no title)",
      where: (n.repository && n.repository.full_name) || "",
      url: (n.subject && n.subject.url) || "",
      raw_reason: n.reason || ""
    };
  });
}

module.exports = { toAlerts: toAlerts, classify: classify, threadKey: threadKey };

// Run directly: node triage/adapters/github.js inbox.json
if (require.main === module) {
  const fs = require("fs");
  const path = require("path");
  const file = process.argv[2];
  if (!file) {
    console.error("usage: node triage/adapters/github.js <notifications.json>");
    console.error("  get one with: gh api \"/notifications?all=false&per_page=50\" > inbox.json");
    process.exit(2);
  }
  const Triage = require("../triage.js");
  const profile = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "families", "github.json"), "utf8"));
  const alerts = toAlerts(JSON.parse(fs.readFileSync(file, "utf8")));
  const out = Triage.triage(alerts, Object.assign({ profile: profile }, profile.defaults || {}));

  const LABEL = { now: "NOW", today: "TODAY", missed: "MISSED THE WINDOW",
                  week: "THIS WEEK", suppressed: "SUPPRESSED" };
  console.log("\n" + out.received + " notifications -> " + out.interruptions +
              " worth interrupting you.\n");
  ["now", "today", "missed", "week", "suppressed"].forEach(function (b) {
    const rows = out.buckets[b];
    if (!rows.length) return;
    console.log("== " + LABEL[b] + " (" + rows.length + ")");
    rows.forEach(function (r) {
      console.log("  [" + r.score + "] " + r.label + " — " + r.alert.where);
      console.log("      " + r.alert.title.slice(0, 90));
      console.log("      why: " + r.reason);
      console.log("      do:  " + r.action);
    });
    console.log("");
  });
}
