/* Alert triage engine.
 *
 * The problem: a fleet alerting system sends everything with the same weight,
 * so by the second month the fleet manager checks it after something happens
 * instead of before. That is not a notification-settings problem. It is a
 * ranking problem.
 *
 * This ranks. Four factors, stated, with the arithmetic shown for every alert
 * and a named reason for every suppression. Nothing is hidden silently —
 * a triage system people cannot audit is one they stop trusting, which puts
 * them back where they started.
 *
 * Runs unchanged in the browser and in node.
 */
(function (root) {
  "use strict";

  // ---------------------------------------------------------------- profiles
  // A profile is DATA, not code. Each family says:
  //
  //   time        how fast this starts costing something   0-4
  //   consequence what it costs if you never look at it    0-4
  //   actionable  can you do something about it right now  0-2
  //   fp          share of these that turned out to be nothing (the trust penalty)
  //   window      minutes after which looking is pointless
  //   do          what to actually do about one
  //   personal    true if it is about a person's conduct — these are never
  //               ranked into a league table, see below
  //
  // Everything in here is policy you should disagree with and edit. The
  // numbers are not physics. They are your opinion about your own inbox,
  // written down where you can change it.
  //
  // Profiles ship in triage/families/*.json. Pass one as options.profile.
  const GENERIC = {
    urgent_human:  { label: "A person is blocked on you", time: 4, consequence: 3, actionable: 2, fp: 0.05, window: 480,
                     do: "Reply, even if the reply is \"not today\". Someone has stopped working." },
    deadline_today:{ label: "Due today",                  time: 4, consequence: 3, actionable: 2, fp: 0.02, window: 720,
                     do: "Do it or move it. Leaving it is the only wrong answer." },
    broken_thing:  { label: "Something is broken",        time: 4, consequence: 4, actionable: 2, fp: 0.10, window: 240,
                     do: "Look now. If it is not yours, say so loudly and hand it over." },
    mentioned:     { label: "You were mentioned",         time: 2, consequence: 2, actionable: 2, fp: 0.30, window: 1440,
                     do: "Read it. Most mentions want an acknowledgement, not an answer." },
    waiting_on_you:{ label: "Waiting on your review",     time: 2, consequence: 3, actionable: 2, fp: 0.05, window: 2880,
                     do: "Block twenty minutes. Review latency is the cheapest thing to fix." },
    fyi:           { label: "For your information",       time: 1, consequence: 1, actionable: 0, fp: 0.40, window: 10080,
                     do: "Weekly skim. Nothing here needs you today." },
    automated:     { label: "Automated / recurring",      time: 1, consequence: 1, actionable: 0, fp: 0.60, window: 10080,
                     do: "If these never need action, the fix is a filter, not a faster read." },
    marketing:     { label: "Someone wants something",    time: 1, consequence: 0, actionable: 0, fp: 0.85, window: 10080,
                     do: "Unsubscribe. The time you spend deciding is the whole cost." }
  };

  const DEFAULTS = {
    now: null,                 // Date; defaults to real now
    shiftStartHour: 6,
    shiftEndHour: 18,
    dedupeWindowMinutes: 180,
    trustFloor: 0.33,          // above this false-positive rate, never interrupt
    nowThreshold: 8,
    todayThreshold: 5
  };

  function families(opt) {
    return (opt && opt.profile && opt.profile.families) || GENERIC;
  }

  function family(a, opt) {
    const table = families(opt);
    return table[a.family] || {
      label: a.family || "Unknown",
      // An unknown family is treated as low-value but NOT suppressed, because
      // the alternative is silently swallowing the one notification type
      // nobody thought to classify.
      time: 1, consequence: 1, actionable: 1, fp: 0.5, window: 1440,
      do: "Unclassified. If you keep seeing these, add a family for them.",
      unknown: true
    };
  }

  function humanAge(mins) {
    if (mins === null || mins === undefined) return "no timestamp";
    if (mins < 60) return Math.round(mins) + " min";
    if (mins < 1440) return (mins / 60).toFixed(1).replace(/\.0$/, "") + " h";
    return (mins / 1440).toFixed(1).replace(/\.0$/, "") + " d";
  }

  function minutesAgo(a, now) {
    const t = new Date(a.at).getTime();
    if (isNaN(t)) return null;
    return Math.max(0, (now.getTime() - t) / 60000);
  }

  function inShift(now, opt) {
    const h = now.getHours();
    return h >= opt.shiftStartHour && h < opt.shiftEndHour;
  }

  // ------------------------------------------------------------------ dedupe
  // Same vehicle, same family, inside the window = one entry with a count.
  // Repetition nudges urgency up by one, because a fault that keeps firing is
  // a fault that is getting worse — but it does not multiply the noise.
  function collapse(alerts, now, opt) {
    const groups = new Map();
    const order = [];
    alerts.forEach(function (a) {
      const key = (a.thread || a.vehicle || "?") + "|" + a.family;
      const mins = minutesAgo(a, now);
      const g = groups.get(key);
      if (g && mins !== null && g.newestMinutes !== null &&
          Math.abs(mins - g.newestMinutes) <= opt.dedupeWindowMinutes) {
        g.count += 1;
        if (mins < g.newestMinutes) { g.newestMinutes = mins; g.at = a.at; }
        return;
      }
      if (g) { g.count += 1; return; }
      const rec = Object.assign({}, a, { count: 1, newestMinutes: mins });
      groups.set(key, rec);
      order.push(rec);
    });
    return order;
  }

  // ------------------------------------------------------------------ scoring
  function score(a, now, opt) {
    const f = family(a, opt);
    const repeat = a.count > 1 ? 1 : 0;
    const time = Math.min(4, f.time + repeat);
    const consequence = f.consequence;
    const actionable = f.actionable;
    const trustPenalty = f.fp >= opt.trustFloor ? 3 : f.fp >= 0.2 ? 1 : 0;

    const total = time + consequence + actionable - trustPenalty;

    const parts = [
      { name: "time to consequence", value: time, max: 4,
        why: repeat ? "repeat firing on the same unit raises it by one" : null },
      { name: "consequence if ignored", value: consequence, max: 4, why: null },
      { name: "actionable now", value: actionable, max: 2,
        why: actionable === 0 ? "nothing a person can do about this one right now" : null },
      { name: "trust penalty", value: -trustPenalty, max: 0,
        why: trustPenalty ? Math.round(f.fp * 100) + "% of these have been false positives" : null }
    ];

    return { family: f, time: time, consequence: consequence, actionable: actionable,
             trustPenalty: trustPenalty, total: total, parts: parts };
  }

  // ------------------------------------------------------------------ bucket
  function bucket(a, s, now, opt) {
    // An alert whose action window has passed cannot be an interruption — the
    // moment it was useful is gone. It is not escalated either. It is counted,
    // because a pile of these IS alert fatigue, stated as a number instead of
    // as a feeling.
    const age = a.newestMinutes;
    const w = s.family.window;
    if (age !== null && age !== undefined && w && age > w && s.actionable > 0 &&
        s.total >= opt.todayThreshold) {
      return { bucket: "missed",
               reason: "sat " + humanAge(age) + " — past its " + humanAge(w) +
                       " action window, so it is no longer an interruption" };
    }
    if (s.actionable === 0) {
      return { bucket: "suppressed",
               reason: "not actionable — belongs in a weekly report, not an alert" };
    }
    if (s.trustPenalty >= 3) {
      return { bucket: "today",
               reason: "low trust (" + Math.round(s.family.fp * 100) + "% false positives) — never interrupts, reviewed in batch" };
    }
    if (s.total >= opt.nowThreshold && s.time >= 3) {
      if (!inShift(now, opt) && s.consequence < 4) {
        return { bucket: "today",
                 reason: "would interrupt outside shift hours and the consequence is not safety-grade — held to shift start" };
      }
      return { bucket: "now", reason: "high consequence and the clock is already running" };
    }
    if (s.total >= opt.todayThreshold) {
      return { bucket: "today", reason: "worth doing today, not worth an interruption" };
    }
    return { bucket: "week", reason: "scheduled work — goes on the list, not in your pocket" };
  }

  function recommend(a, s) {
    const f = s.family;

    // A suppressed row must not be told to act. The engine used to say
    // "pull the footage and review it" on the same line as "not actionable",
    // which is how you teach someone to stop trusting a tool.
    if (s.actionable === 0) {
      const fp = Math.round(f.fp * 100);
      return "Batch it. " + (fp >= 30
        ? fp + "% of these turn out to be nothing, so one on its own tells you very little."
        : "Nothing here needs a decision today.");
    }

    // A family about a person's conduct is never ranked into a league table
    // and never phrased as an accusation. A tool that sorted people by
    // badness would get switched off, deservedly.
    if (f.personal) {
      return (f.do || "Review it.") + " One flag on its own is not a pattern.";
    }

    return f.do || "Review it when you get to it.";
  }

  function triage(alerts, options) {
    const opt = Object.assign({}, DEFAULTS, options || {});
    const now = opt.now ? new Date(opt.now) : new Date();
    const collapsed = collapse(alerts || [], now, opt);

    const rows = collapsed.map(function (a) {
      const s = score(a, now, opt);
      const b = bucket(a, s, now, opt);
      return {
        alert: a,
        label: s.family.label,
        count: a.count,
        minutesAgo: a.newestMinutes,
        score: s.total,
        parts: s.parts,
        bucket: b.bucket,
        reason: b.reason,
        action: recommend(a, s),
        personal: !!s.family.personal,
        unknownFamily: !!s.family.unknown
      };
    });

    rows.sort(function (x, y) {
      return y.score - x.score || (x.minutesAgo || 0) - (y.minutesAgo || 0);
    });

    const by = { now: [], today: [], week: [], missed: [], suppressed: [] };
    rows.forEach(function (r) { by[r.bucket].push(r); });

    return {
      now: now,
      received: (alerts || []).length,
      afterDedupe: collapsed.length,
      collapsed: (alerts || []).length - collapsed.length,
      buckets: by,
      rows: rows,
      interruptions: by.now.length,
      missedWindow: by.missed.length,
      noiseRemoved: (alerts || []).length - by.now.length
    };
  }

  const api = { triage: triage, score: score, collapse: collapse, bucket: bucket,
                humanAge: humanAge, family: family,
                GENERIC: GENERIC, DEFAULTS: DEFAULTS };

  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.Triage = api;
})(typeof self !== "undefined" ? self : this);
