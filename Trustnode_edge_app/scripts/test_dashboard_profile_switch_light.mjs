/**
 * A dashboard profile switch is light, and a chart never flicks between
 * "Loading", empty and data.
 *
 * 2026-12-10, reported at a customer (two machines, several dashboard
 * profiles of 2-, 3- and 5-series charts, some with a test start/stop
 * trigger, carousel on): switching profile was "incredibly slow", widgets
 * loaded one by one and charts went Loading -> empty -> data. Measured on a
 * customer-shaped store: one switch = 70 requests, 27 MB, last chart 5.7 s.
 * Causes guarded here, each failing on the code as it was:
 *   1. a chart drawn by LiveTagChart still ran the card's own primary and
 *      extra-series fetches, whose rows were thrown away;
 *   2. a trigger chart loaded 5000 raw readings per series BEFORE its window
 *      was known, then everything again from the run's start;
 *   3. a chart coming back (profile switch, carousel) started empty and
 *      showed "Loading" while it fetched everything again.
 *
 * Renders the REAL DashboardWidgetCard in jsdom (same harness as
 * test_dashboard_charts_draw_window.mjs); recharts is a recorder.
 *   node scripts/test_dashboard_profile_switch_light.mjs
 */
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
const HERE = path.dirname(fileURLToPath(import.meta.url));
const SRC = path.join(HERE, "..", "frontend", "src");
const WIDGETS = process.env.TN_WIDGETS_FILE || path.join(SRC, "components", "Dashboard", "DashboardWidgets.jsx");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const { JSDOM } = await import("file:///" + path.join(SRC, "..", "node_modules", "jsdom", "lib", "api.js").replace(/\\/g, "/"));
const dom = new JSDOM("<!doctype html><html><body><div id=\"root\"></div></body></html>", { pretendToBeVisual: true });
const w = dom.window;
for (const k of ["window", "document", "navigator", "HTMLElement", "Element", "Node", "SVGElement", "getComputedStyle",
  "requestAnimationFrame", "cancelAnimationFrame", "localStorage", "sessionStorage", "MutationObserver", "Event", "CustomEvent"]) {
  try { globalThis[k] = w[k]; } catch (_) { /* read-only */ }
}
globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
globalThis.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} });
globalThis.__rec = [];
const STUB = `
import React from "react";
const rec = (kind) => (props) => {
  const { children, ...rest } = props || {};
  globalThis.__rec.push({ kind, props: rest, at: Date.now() });
  return React.createElement("div", { "data-kind": kind }, children);
};
export const ResponsiveContainer = (p) => React.createElement("div", null, typeof p.children === "function" ? p.children({ width: 600, height: 300 }) : p.children);
export const LineChart = rec("LineChart"), AreaChart = rec("AreaChart"), BarChart = rec("BarChart"),
  ComposedChart = rec("ComposedChart"), PieChart = rec("PieChart");
export const Line = rec("Line"), Area = rec("Area"), Bar = rec("Bar"), Pie = rec("Pie"), Cell = rec("Cell"),
  XAxis = rec("XAxis"), YAxis = rec("YAxis"), Tooltip = rec("Tooltip"), Legend = rec("Legend"),
  CartesianGrid = rec("CartesianGrid"), ReferenceLine = rec("ReferenceLine"), Sector = rec("Sector"),
  Brush = rec("Brush"), ReferenceArea = rec("ReferenceArea"), Scatter = rec("Scatter"), ScatterChart = rec("ScatterChart"),
  RadialBarChart = rec("RadialBarChart"), RadialBar = rec("RadialBar"), PolarAngleAxis = rec("PolarAngleAxis"),
  Label = rec("Label"), LabelList = rec("LabelList"), ReferenceDot = rec("ReferenceDot"), ZAxis = rec("ZAxis");
`;
const esbuild = await import("file:///" + path.join(SRC, "..", "node_modules", "esbuild", "lib", "main.js").replace(/\\/g, "/"));
const out = path.join(os.tmpdir(), "tn_switch_" + process.pid + ".mjs");
await esbuild.build({
  stdin: {
    contents: "export { DashboardWidgetCard } from " + JSON.stringify(WIDGETS.replace(/\\/g, "/")) + ";\n"
      + "export { default as React } from \"react\"; export { createRoot } from \"react-dom/client\";",
    resolveDir: SRC, loader: "js",
  },
  bundle: true, format: "esm", platform: "browser", outfile: out,
  absWorkingDir: path.join(SRC, ".."), nodePaths: [path.join(SRC, "..", "node_modules")],
  loader: { ".js": "jsx", ".jsx": "jsx", ".css": "empty", ".png": "empty", ".svg": "empty" },
  define: { "import.meta.env": "{}", "process.env.NODE_ENV": "\"production\"" }, logLevel: "silent",
  plugins: [{
    name: "recharts-recorder",
    setup(b) {
      b.onResolve({ filter: /^recharts$/ }, () => ({ path: "recharts-stub", namespace: "stub" }));
      b.onLoad({ filter: /.*/, namespace: "stub" }, () => ({ contents: STUB, loader: "js", resolveDir: SRC }));
    },
  }],
});
const { DashboardWidgetCard, React, createRoot } = await import("file:///" + out.replace(/\\/g, "/"));

const NOW = Date.now();
const RUN_START = NOW - 12 * 60 * 1000;
const stamp = (ms, frac) => new Date(ms).toISOString().slice(0, frac ? 23 : 19).replace("T", " ");
const valueAt = (tag, t) => tag === "Run" ? (t >= RUN_START ? 1 : 0) : (tag === "Flow" ? 10 : tag === "Temp" ? 20 : 30) + (t / 1000 % 60);
const calls = [];
const fetchWidgetRows = async ({ fromUtc, toUtc, limit, tag, bucketSeconds }) => {
  calls.push({ tag, fromUtc, toUtc, limit, bucketSeconds });
  await sleep(120);
  const a = Date.parse(fromUtc) || NOW - 8 * 3600 * 1000;
  const b = Math.min(Date.parse(toUtc) || Date.now(), Date.now());
  const bs = Number(bucketSeconds) || 0;
  const rows = [];
  if (bs > 0) {
    const step = bs * 1000;
    for (let t = Math.floor(a / step) * step; t <= b; t += step) rows.push({ ts: stamp(t), gateway_id: "gw1", tag_name: tag, tag, value: valueAt(tag, t) });
  } else {
    for (let t = b; t >= a && rows.length < (limit || 2000); t -= 500) rows.unshift({ ts: stamp(t, true), gateway_id: "gw1", tag_name: tag, tag, value: valueAt(tag, t) });
  }
  return rows.reverse();
};
const live = [];
for (let t = NOW - 60000; t <= NOW; t += 500) for (const tag of ["Flow", "Temp", "Press", "Run"]) live.push({ ts: new Date(t).toISOString(), gateway_id: "gw1", tag, tag_name: tag, value: valueAt(tag, t) });

const widgetFor = (id, extra) => ({
  id, type: "line_chart", title: "three series",
  config: Object.assign({
    gateway_id: "gw1", tag_name: "Flow", readings_count: 100,
    series_extra: [
      { id: "s2", gateway_id: "gw1", tag_name: "Temp", chart_type: "line", color: "#c00" },
      { id: "s3", gateway_id: "gw1", tag_name: "Press", chart_type: "line", color: "#0c0" },
    ],
  }, extra),
});
const TRIGGER = { window_mode: "trigger", window_tag_name: "Run", window_gateway_id: "gw1", window_operator: "==", window_value: "1" };

let fails = 0;
const check = (name, ok, detail = "") => {
  console.log("  %s %s%s", (name + " ".repeat(76)).slice(0, 76), ok ? "PASS" : "FAIL", (!ok && detail) ? "  - " + detail : "");
  if (!ok) fails += 1;
};

// Mount, sample what is on screen every 20 ms, unmount. Returns the samples.
async function mount(widget, ms) {
  const root = createRoot(document.getElementById("root"));
  globalThis.__rec = [];
  calls.length = 0;
  root.render(React.createElement(DashboardWidgetCard, {
    widget, dataLogView: live, tagRows: [], tagRowsByGateway: { gw1: [] },
    gatewayIntervalsById: { gw1: 500 }, fetchWidgetRows, formatTagForDisplay: (t) => t,
  }));
  const samples = [];
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    await sleep(20);
    const text = document.getElementById("root").textContent || "";
    const charts = globalThis.__rec.filter((r) => /Chart$/.test(r.kind) && Array.isArray(r.props.data));
    const last = charts.length ? charts[charts.length - 1].props.data.length : 0;
    samples.push({ ms: Date.now() - t0, loading: /Loading/i.test(text), points: last });
  }
  const callsMade = calls.slice();
  root.unmount();
  await sleep(30);
  return { samples, calls: callsMade };
}

console.log("a dashboard profile switch is light and never flicks");

// 1. a live chart: only its own seeds, no card fetches
let r = await mount(widgetFor("live-1", {}), 1500);
const seriesTags = ["Flow", "Temp", "Press"];
check("a live 3-series chart asks for its 3 series once - no card fetches beside them",
      r.calls.length === 3 && seriesTags.every((t) => r.calls.some((c) => c.tag === t)),
      JSON.stringify(r.calls.map((c) => `${c.tag}:${c.limit}`)));

// 2. a trigger chart: the trigger tag, then every series from the run's start - once
r = await mount(widgetFor("trig-1", TRIGGER), 2500);
const rawBeforeWindow = r.calls.filter((c) => seriesTags.includes(c.tag) && !c.fromUtc);
// (a fetch "since the last reading" by the stall check is not a load of the run)
const fromStart = r.calls.filter((c) => seriesTags.includes(c.tag) && c.fromUtc && Math.abs(Date.parse(c.fromUtc) - RUN_START) < 60000);
check("a trigger chart does not load raw readings before its window is known",
      rawBeforeWindow.length === 0, JSON.stringify(rawBeforeWindow.map((c) => `${c.tag}:${c.limit}`)));
check("  it loads each series once, from the run's start",
      fromStart.length === 3 && fromStart.every((c) => Math.abs(Date.parse(c.fromUtc) - RUN_START) < 2000),
      JSON.stringify(fromStart.map((c) => `${c.tag}@${c.fromUtc}`)));
check("  and the trigger tag is read once", r.calls.filter((c) => c.tag === "Run").length === 1,
      JSON.stringify(r.calls.map((c) => c.tag)));

// 3. coming back to a profile: drawn at once, never "Loading", never empty
for (const [label, id, extra] of [["live", "live-1", {}], ["trigger", "trig-1", TRIGGER]]) {
  r = await mount(widgetFor(id, extra), 900);
  const first = r.samples[0];
  check(`back to a ${label} chart: it draws at once (first frame has points)`, first && first.points > 0 && !first.loading,
        JSON.stringify(r.samples.slice(0, 3)));
  check(`  and it never shows Loading or an empty chart while it refreshes`,
        r.samples.every((s) => s.points > 0 && !s.loading),
        JSON.stringify(r.samples.filter((s) => s.points === 0 || s.loading).slice(0, 3)));
  check(`  it still refreshes its history behind the picture`, r.calls.length > 0);
}

// 4. a changed configuration is NOT served from the old picture
r = await mount(widgetFor("live-1", { readings_count: 50 }), 900);
check("a chart whose configuration changed loads its NEW settings, not the old picture",
      r.calls.some((c) => c.limit === 50) && r.samples[0].points <= 50,
      JSON.stringify({ first: r.samples[0], calls: r.calls.map((c) => `${c.tag}:${c.limit}`) }));

console.log(`\nRESULT: ${fails ? "FAIL" : "PASS"}`);
process.exit(fails ? 2 : 0);
