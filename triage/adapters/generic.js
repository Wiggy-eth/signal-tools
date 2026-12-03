/* Adapter: anything with an export button -> the triage engine.
 *
 * Takes a JSON array or a CSV and maps columns onto the engine's shape using
 * rules you supply, so an app nobody has written an adapter for still works
 * as long as it can produce a file.
 *
 *   node triage/adapters/generic.js data.csv --profile triage/families/email.json \
 *        --map at=received,title=subject,where=from \
 *        --rule 'family=newsletter if from~substack|mailchimp' \
 *        --rule 'family=reply_awaited if subject~^re:' \
 *        --default-family notification
 *
 * Rules are evaluated in order and the first match wins, which is the only
 * behaviour anyone can hold in their head.
 */
"use strict";

function parseCSV(text) {
  // Small but correct: handles quoted fields, embedded commas and "" escapes.
  const rows = [];
  let row = [], field = "", quoted = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted) {
      if (c === '"' && text[i + 1] === '"') { field += '"'; i++; }
      else if (c === '"') quoted = false;
      else field += c;
      continue;
    }
    if (c === '"') { quoted = true; continue; }
    if (c === ",") { row.push(field); field = ""; continue; }
    if (c === "\n") { row.push(field); rows.push(row); row = []; field = ""; continue; }
    if (c === "\r") continue;
    field += c;
  }
  if (field.length || row.length) { row.push(field); rows.push(row); }
  if (!rows.length) return [];
  const head = rows.shift().map(function (h) { return h.trim(); });
  return rows.filter(function (r) { return r.some(function (c) { return c !== ""; }); })
             .map(function (r) {
    const o = {};
    head.forEach(function (h, i) { o[h] = (r[i] || "").trim(); });
    return o;
  });
}

/** 'family=newsletter if from~substack|mailchimp' */
function parseRule(spec) {
  const m = /^family=(\S+)\s+if\s+(\w+)\s*([~=])\s*(.+)$/.exec(spec.trim());
  if (!m) throw new Error("cannot parse rule: " + spec +
    "\n  expected: family=<name> if <field>~<regex>   (or = for exact match)");
  return {
    family: m[1], field: m[2], op: m[3],
    test: m[3] === "~" ? new RegExp(m[4], "i") : null,
    value: m[4]
  };
}

function applyRules(item, rules, fallback) {
  for (const r of rules) {
    const v = String(item[r.field] === undefined ? "" : item[r.field]);
    if (r.op === "~" ? r.test.test(v) : v.toLowerCase() === r.value.toLowerCase()) {
      return r.family;
    }
  }
  return fallback;
}

function toAlerts(items, opts) {
  const map = Object.assign({ at: "at", title: "title", where: "where",
                              thread: "thread", url: "url", id: "id" },
                            (opts && opts.map) || {});
  const rules = ((opts && opts.rules) || []).map(parseRule);
  const fallback = (opts && opts.defaultFamily) || "fyi";

  return (items || []).map(function (it, i) {
    const title = it[map.title] || "(no title)";
    return {
      id: it[map.id] || String(i),
      family: it.family || applyRules(it, rules, fallback),
      at: it[map.at] || null,
      // With no thread column, same title + same sender is the same conversation.
      thread: it[map.thread] || (title + "|" + (it[map.where] || "")),
      title: title,
      where: it[map.where] || "",
      url: it[map.url] || ""
    };
  });
}

module.exports = { toAlerts: toAlerts, parseCSV: parseCSV,
                   parseRule: parseRule, applyRules: applyRules };

if (require.main === module) {
  const fs = require("fs");
  const argv = process.argv.slice(2);
  const file = argv.shift();
  if (!file) {
    console.error("usage: node triage/adapters/generic.js <file.csv|file.json> [options]");
    console.error("  --profile <path>         families file (default: triage/families/email.json)");
    console.error("  --map at=received,title=subject,where=from");
    console.error("  --rule 'family=newsletter if from~substack'   (repeatable, first match wins)");
    console.error("  --default-family <name>");
    process.exit(2);
  }
  const opt = { rules: [], map: {} };
  let profilePath = require("path").join(__dirname, "..", "families", "email.json");
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "--rule") opt.rules.push(argv[++i]);
    else if (argv[i] === "--profile") profilePath = argv[++i];
    else if (argv[i] === "--default-family") opt.defaultFamily = argv[++i];
    else if (argv[i] === "--map") {
      argv[++i].split(",").forEach(function (pair) {
        const kv = pair.split("=");
        opt.map[kv[0].trim()] = kv[1].trim();
      });
    }
  }

  const raw = fs.readFileSync(file, "utf8");
  const items = file.endsWith(".json") ? JSON.parse(raw) : parseCSV(raw);
  const profile = JSON.parse(fs.readFileSync(profilePath, "utf8"));
  const Triage = require("../triage.js");
  const out = Triage.triage(toAlerts(items, opt),
                            Object.assign({ profile: profile }, profile.defaults || {}));

  console.log("\n" + out.received + " items -> " + out.interruptions + " worth interrupting you.\n");
  ["now", "today", "missed", "week", "suppressed"].forEach(function (b) {
    const rows = out.buckets[b];
    if (!rows.length) return;
    console.log("== " + b.toUpperCase() + " (" + rows.length + ")");
    rows.forEach(function (r) {
      console.log("  [" + r.score + "] " + r.label + "  " + r.alert.title.slice(0, 80));
      console.log("      " + r.reason);
    });
    console.log("");
  });
}
