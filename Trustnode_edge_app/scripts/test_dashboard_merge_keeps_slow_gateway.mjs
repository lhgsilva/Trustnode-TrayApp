// A slow gateway's live rows reach the dashboard - every cycle the historian has.
//
// 2026-12-10, reported from existing installations: "the dashboard widgets
// are skipping a few seconds here and there; the historian and the charts
// must match". mergeHistorianRowsStable (App.jsx) dropped a whole incoming
// batch when its newest row was more than 1.5 s older than the newest row
// already held - newest across ALL gateways. An Allen-Bradley read stamps its
// rows at the START of a read that took 0.3-3.4 s at a customer, so beside a
// faster gateway its batches were thrown away while the historian kept them.
// Measured by replaying this function with each gateway reading in sequence,
// as one worker does: 176 of 323 cycles reached the chart (old) vs 323/323.
//
// No app, no browser: the function is cut out of App.jsx and run in node.
//     node scripts/test_dashboard_merge_keeps_slow_gateway.mjs
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SRC = fs.readFileSync(path.join(HERE, "..", "frontend", "src", "App.jsx"), "utf8");
const NL = String.fromCharCode(10);
function grab(name) {
  const i = SRC.indexOf(NL + "function " + name + "(") + 1;
  if (i <= 0) throw new Error("function not found in App.jsx: " + name);
  const j = SRC.indexOf(NL + "}" + NL, i);
  return SRC.slice(i, j + 2);
}
const merge = new Function(grab("parseTimestampMs") + NL + grab("rowTsMs") + NL +
  grab("mergeHistorianRowsStable") + NL + "return mergeHistorianRowsStable;")();

function rnd(seed) { let s = seed >>> 0; return () => ((s = (s * 1664525 + 1013904223) >>> 0) / 4294967296); }

function run(gateways, seconds) {
  const T0 = Date.UTC(2026, 11, 10, 8, 0, 0);
  const events = [];
  const sent = {};
  for (const g of gateways) {
    const r = rnd(g.seed);
    let end = T0;
    sent[g.id] = 0;
    for (let i = 0; ; i++) {
      const start = Math.max(T0 + i * g.intervalMs, end);
      if (start >= T0 + seconds * 1000) break;
      end = start + g.lat(r);
      events.push({ at: end, gw: g.id, ts: start, tags: g.tags });
      sent[g.id]++;
    }
  }
  events.sort((a, b) => a.at - b.at);
  let log = [];
  const kept = {};
  for (const g of gateways) kept[g.id] = 0;
  for (const e of events) {
    const iso = new Date(e.ts).toISOString();
    const rows = [];
    for (let i = 0; i < e.tags; i++) rows.push({ ts: iso, gateway_id: e.gw, tag: "T" + i, value: 1 });
    log = merge(rows, log, 5000);
    if (log.some((x) => x.gateway_id === e.gw && x.ts === iso)) kept[e.gw]++;
  }
  return { kept, sent };
}

let fail = 0;
function check(name, ok, detail) {
  console.log(`  ${name.padEnd(74)} ${ok ? "PASS" : "FAIL"}${!ok && detail ? "  - " + detail : ""}`);
  if (!ok) fail++;
}

console.log("live rows of a slow gateway reach the dashboard");
let r = run([
  { id: "AB", intervalMs: 1000, tags: 54, seed: 3, lat: (x) => 300 + x() * 3090 },
  { id: "FAST", intervalMs: 1000, tags: 20, seed: 5, lat: () => 30 },
], 600);
check("an AB gateway with 0.3-3.4 s reads beside a fast one: every cycle kept",
      r.kept.AB === r.sent.AB && r.kept.FAST === r.sent.FAST, JSON.stringify(r));
r = run([
  { id: "AB", intervalMs: 1000, tags: 54, seed: 11, lat: (x) => (x() < 0.05 ? 3390 : 600 + x() * 700) },
  { id: "FAST", intervalMs: 500, tags: 5, seed: 13, lat: () => 20 },
], 600);
check("  with 3.4 s spikes beside a 0.5 s gateway: every cycle kept",
      r.kept.AB === r.sent.AB && r.kept.FAST === r.sent.FAST, JSON.stringify(r));
r = run([
  { id: "G1", intervalMs: 500, tags: 5, seed: 1, lat: (x) => 5 + x() * 150 },
  { id: "G2", intervalMs: 500, tags: 5, seed: 2, lat: (x) => 5 + x() * 150 },
], 600);
check("two healthy 0.5 s gateways: every cycle kept",
      r.kept.G1 === r.sent.G1 && r.kept.G2 === r.sent.G2, JSON.stringify(r));

// Time order is still kept per gateway::tag: an OLDER row for a tag never
// goes back into the buffer behind a newer one (the reason the old rule existed).
let log = merge([{ ts: "2026-12-10T08:00:05.000Z", gateway_id: "G", tag: "T", value: 2 }], [], 5000);
log = merge([{ ts: "2026-12-10T08:00:01.000Z", gateway_id: "G", tag: "T", value: 1 }], log, 5000);
check("a stale row for the same gateway::tag is still refused",
      log.length === 1 && log[0].value === 2, JSON.stringify(log));
log = merge([{ ts: "2026-12-10T08:00:01.000Z", gateway_id: "G", tag: "T", value: 1 }], log, 5000, { allowBackfill: true });
check("  and a backfill may still fill history in", log.length === 2, JSON.stringify(log));

console.log(`\nRESULT: ${fail ? "FAIL" : "PASS"}`);
process.exit(fail ? 2 : 0);
