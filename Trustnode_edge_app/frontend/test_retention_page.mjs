/**
 * Backup & Retention: the page says what happened, and its fields can be used.
 *
 * 2026-12-07, reported from a customer edge: "I am trying to set up a policy
 * and it did not take, did not save", "parts of the page show one minute and
 * not the next", "the delete option is only shown sometimes", "it does not
 * let me change the configuration of each group".
 *
 * None of that was one broken control. On a busy edge three calls can fail
 * or be slow independently (status, options, the save itself), and the page
 * turned each into something that looked like a different fault:
 *   - status not answered  -> "No retention policy is active", no "Turn off"
 *   - options not answered -> every "one value every" list EMPTY
 *   - save refused         -> message on the page BEHIND the editor
 *   - estimate timed out   -> both Save buttons dead
 *   - a cleared number     -> snapped back to 1
 *
 * This mounts the real RetentionPanel (the harness built by
 * vite.designer.config.mjs) in jsdom with those calls failing, and drives it.
 * No TrustNode needs to be running and nothing is contacted.
 *
 *   npx vite build --config vite.designer.config.mjs     (in frontend/)
 *   node frontend/test_retention_page.mjs
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { JSDOM, VirtualConsole } from "jsdom";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const BUNDLE = path.join(HERE, "dist_designer", "designer.js");

const fails = [];
const check = (name, ok, detail = "") => {
  console.log(`  ${name.padEnd(64)}: ${ok ? "PASS" : "FAIL"}${detail ? ` - ${String(detail).slice(0, 160)}` : ""}`);
  if (!ok) fails.push(name);
};

if (!fs.existsSync(BUNDLE)) {
  console.log(`  harness bundle missing at ${BUNDLE}`);
  console.log("  build it: npx vite build --config vite.designer.config.mjs (in frontend/)");
  process.exit(2);
}

const virtualConsole = new VirtualConsole();
const thrown = [];
virtualConsole.on("jsdomError", (e) => thrown.push(String(e?.message || e)));

const dom = new JSDOM(
  `<!doctype html><html><body><div id="root"></div></body></html>`,
  { runScripts: "outside-only", pretendToBeVisual: true, virtualConsole, url: "http://localhost/" },
);
const { window } = dom;

const LEAN = {
  id: "pol-lean", name: "Lean", is_active: true, raw: { keep: "2d" },
  tiers: [{ keep: "30d", resolution: "1m", aggregate: "avg" }],
  backups: { enabled: true, config_daily_keep: 14, historian_weekly_keep: 0 },
};
const SPARE = { id: "pol-spare", name: "Spare", is_active: false, raw: { keep: "7d" }, tiers: [] };

const sent = [];            // every request, for the checks below
const reply = (status, body) => ({
  ok: status >= 200 && status < 300, status,
  json: async () => body, text: async () => JSON.stringify(body),
});
window.fetch = async (url, opts = {}) => {
  const u = String(url);
  const method = String(opts.method || "GET").toUpperCase();
  let body = null;
  try { body = opts.body ? JSON.parse(opts.body) : null; } catch (_) { /* not JSON */ }
  sent.push({ u, method, body });
  // The three calls a busy edge does not answer.
  if (u.includes("/retention/v2/status")) return reply(503, { detail: "the store is busy" });
  if (u.includes("/retention/v2/options")) return reply(503, { detail: "the store is busy" });
  if (u.includes("/retention/v2/estimate")) return reply(503, { detail: "estimate timed out" });
  if (u.includes("/retention/v2/policies") && method === "PUT") {
    return reply(503, { detail: "The database is busy with another write." });
  }
  if (u.includes("/retention/v2/policies")) return reply(200, { ok: true, policies: [LEAN, SPARE] });
  if (u.includes("/data/purge") && method === "POST") {
    return reply(200, {
      ok: false, dry_run: true, tenant_id: "t1",
      results: { historian_rollups: { error: "no such column: rowid" }, app_logs: { local: 12 } },
    });
  }
  if (u.includes("/backups/v2")) return reply(200, { ok: true, rows: [] });
  if (u.includes("/retention/v2/runs")) return reply(200, { ok: true, runs: [] });
  return reply(200, {});
};
window.matchMedia = window.matchMedia || (() => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
window.localStorage.clear();
window.__harness = "retention";

console.log("TrustNode - Backup & Retention on an edge that is slow to answer");
console.log();

try {
  window.eval(fs.readFileSync(BUNDLE, "utf8"));
} catch (err) {
  check("the retention page mounted", false, String(err?.message || err));
  console.log(`\nRESULT: FAIL - ${fails.join(", ")}`);
  process.exit(2);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const doc = window.document;
const text = () => doc.body.textContent || "";
const buttons = (label, root = doc) => Array.from(root.querySelectorAll("button"))
  .filter((b) => (b.textContent || "").trim() === label);
const click = (el) => el.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
function typeInto(el, value) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
  setter.call(el, value);
  el.dispatchEvent(new window.Event("input", { bubbles: true }));
}
async function until(fn, ms = 4000) {
  const end = Date.now() + ms;
  while (Date.now() < end) { if (fn()) return true; await sleep(50); }
  return Boolean(fn());
}

await until(() => text().includes("Lean"));
check("the retention page mounted", window.__mounted === true && text().includes("Lean"));

console.log("\nthe status call has not answered; the policy list has");
await until(() => /have not answered/.test(text()));
check("it does not claim that no policy is active",
      !text().includes("No retention policy is active"));
check("it says the figures have not answered, and why",
      /storage figures have not answered yet \(the store is busy\)/.test(text()));
check("it still names the active policy", text().includes('"Lean" is the active policy'));
check("\"Turn off\" is offered", buttons("Turn off").length === 1);
check("automatic backups are not reported OFF", !text().includes("Automatic backups are OFF"));

console.log("\nthe policy list");
const policyCard = Array.from(doc.querySelectorAll("section.card"))
  .find((s) => (s.querySelector("h3")?.textContent || "") === "Retention policy");
check("Delete is offered on every policy, the active one included",
      buttons("Delete", policyCard).length === 2, `${buttons("Delete", policyCard).length} of 2`);
check("a failed presets call is said, with a way to retry",
      /presets could not be loaded \(the store is busy\)/.test(text())
      && buttons("Try again", policyCard).length === 1);

console.log("\nthe editor, with options and the estimate both failing");
click(buttons("New policy…")[0]);
await until(() => doc.querySelector(".modal-card-wide"));
const modal = doc.querySelector(".modal-card-wide");
check("the editor opened", Boolean(modal));
const selects = Array.from(modal.querySelectorAll("select"));
const resolution = selects.find((s) => Array.from(s.options).some((o) => o.value === "15m"));
check("\"one value every\" has its choices without the options call",
      Boolean(resolution) && resolution.options.length >= 15,
      resolution ? `${resolution.options.length} choices` : "no list with any choice in it");
check("  and shows the level's own value", resolution?.value === "1m", resolution?.value);
check("the first row says why it has no Remove", /always first/.test(modal.textContent || ""));

const keepInputs = () => Array.from(doc.querySelectorAll('.modal-card-wide .trow input[type="number"]'));
typeInto(keepInputs()[0], "");
await sleep(80);
check("a keep-for number can be cleared to retype it", keepInputs()[0].value === "",
      `shows "${keepInputs()[0].value}"`);
typeInto(keepInputs()[0], "14");
await until(() => sent.some((r) => r.u.includes("/estimate") && r.body?.raw?.keep === "14d"), 2500);
check("  and the number typed is the one used",
      keepInputs()[0].value === "14"
      && sent.some((r) => r.u.includes("/estimate") && r.body?.raw?.keep === "14d"));

await until(() => /could not be estimated/.test(doc.querySelector(".modal-card-wide")?.textContent || ""));
const saveOnly = () => buttons("Save only", doc.querySelector(".modal-card-wide"))[0];
check("a failed size estimate is shown", /could not be estimated: estimate timed out/
  .test(doc.querySelector(".modal-card-wide")?.textContent || ""));
check("  and does not disable Save", saveOnly() && !saveOnly().disabled);

click(saveOnly());
await until(() => /Not saved/.test(doc.querySelector(".modal-card-wide")?.textContent || ""));
const afterSave = doc.querySelector(".modal-card-wide");
check("the save was sent", sent.some((r) => r.method === "PUT" && r.body?.raw?.keep === "14d"));
check("a refused save keeps the editor open", Boolean(afterSave));
check("  and says so INSIDE it, with the server's reason",
      /Not saved: The database is busy with another write\./.test(afterSave?.textContent || ""));
click(buttons("Cancel", afterSave)[0]);
await until(() => !doc.querySelector(".modal-card-wide"));

console.log("\ndelete data: one target that fails");
const purgeCard = Array.from(doc.querySelectorAll("section.card"))
  .find((s) => (s.querySelector("h3")?.textContent || "") === "Delete data");
check("the Delete data card is there for an admin", Boolean(purgeCard));
if (purgeCard) {
  typeInto(purgeCard.querySelector('input[type="date"]'), "2026-01-01");
  click(purgeCard.querySelector('input[type="checkbox"]'));
  await sleep(80);
  click(buttons("Preview", purgeCard)[0]);
  await until(() => /could not be done/.test(purgeCard.textContent || ""));
  check("the target that failed says why", /could not be done: no such column: rowid/
    .test(purgeCard.textContent || ""));
  check("  beside the one that worked", /12/.test(purgeCard.querySelector("table")?.textContent || ""));
}

check("\nnothing threw while the page was driven", thrown.length === 0, thrown[0] || "");

console.log();
console.log(fails.length ? `RESULT: FAIL - ${fails.join(", ")}` : "RESULT: PASS");
process.exit(fails.length ? 2 : 0);
