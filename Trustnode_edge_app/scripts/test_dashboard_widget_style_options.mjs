/**
 * Widget text / title / divider options - and a widget saved BEFORE them
 * renders exactly as it did.
 *
 * 2026-12-10, from the owner (a dashboard with two test stations, KPI cards,
 * line/area charts and fixed-text headers):
 *   - hiding the title bar, the value, the tag or the title did not work for
 *     every widget type;
 *   - the displayed value / text and the title needed colour, size, bold and
 *     italic;
 *   - a divider needed a vertical form; a text widget needed to drop its card;
 *   - small charts wasted space beside a fixed-width Y axis.
 * Every option is a NEW config key whose default is today's look, so the
 * first half of this test renders widgets with NO new key and compares the
 * DOM literally with what the previous build produced.
 *
 * Renders the REAL DashboardWidgetCard (and the title-bar text the designer
 * shows, DashboardWidgetHeaderTitle) in jsdom with recharts stubbed, using the
 * harness of test_dashboard_charts_draw_window.mjs.
 *
 *   node scripts/test_dashboard_widget_style_options.mjs
 *   TN_WIDGETS_FILE=<path> ... renders another copy of DashboardWidgets.jsx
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
  globalThis.__rec.push({ kind, props: rest });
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
const out = path.join(os.tmpdir(), "tn_style_probe_" + process.pid + ".mjs");
await esbuild.build({
  stdin: {
    // A namespace, not named imports: an older DashboardWidgets.jsx without the
    // new exports still builds, and its checks FAIL instead of crashing.
    contents: "export * as W from " + JSON.stringify(WIDGETS.replace(/\\/g, "/")) + ";\n"
      + "export { default as React } from \"react\"; export { createRoot } from \"react-dom/client\";"
      + "export { renderToStaticMarkup } from \"react-dom/server\";",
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
const { W, React, createRoot, renderToStaticMarkup } = await import("file:///" + out.replace(/\\/g, "/"));
const { DashboardWidgetCard } = W;

let fails = 0;
const check = (name, ok, detail = "") => {
  console.log("  %s %s%s", (name + " ".repeat(78)).slice(0, 78), ok ? "PASS" : "FAIL", (!ok && detail) ? "  - " + detail : "");
  if (!ok) fails += 1;
};

const NOW = Date.now();
const live = [{ ts: new Date(NOW - 500).toISOString(), gateway_id: "gw1", tag: "Flow", tag_name: "Flow", value: 12.345 }];

async function render(widget) {
  const host = document.getElementById("root");
  const root = createRoot(host);
  root.render(React.createElement(DashboardWidgetCard, {
    widget, dataLogView: live, tagRows: [], tagRowsByGateway: { gw1: live },
    gatewayIntervalsById: { gw1: 500 }, formatTagForDisplay: (t) => t,
    fetchWidgetRows: async () => [], fetchWidgetStats: async () => null, fetchWidgetRuleStats: async () => null,
  }));
  await sleep(60);
  const html = host.innerHTML;
  const el = (sel) => host.querySelector(sel);
  const snap = {
    html,
    kpiValue: el(".dashboard-kpi-value")?.outerHTML || "",
    kpiText: el(".dashboard-kpi-text")?.outerHTML || "",
    fixed: el(".dashboard-fixed-text")?.outerHTML || "",
    divider: el(".dashboard-divider-block")?.outerHTML || "",
    meter: el(".dashboard-meter-caption-value")?.outerHTML || "",
  };
  root.unmount();
  await sleep(10);
  return snap;
}
const kpi = (extra) => ({ id: "k1", type: "value_kpi", title: "Flow KPI", color: "#16a34a", x: 0, y: 0, w: 6, h: 4,
  config: { gateway_id: "gw1", tag_name: "Flow", value_decimals: 2, unit_suffix: "A", ...extra } });
const textKpi = (extra) => ({ id: "t1", type: "text_kpi", title: "Text KPI", color: "#16a34a", x: 0, y: 0, w: 6, h: 4,
  config: { gateway_id: "gw1", tag_name: "Flow", ...extra } });
const fixed = (extra) => ({ id: "f1", type: "fixed_text", title: "Station A", color: "#16a34a", x: 0, y: 0, w: 8, h: 4,
  config: { text: "TEST STATION 1", ...extra } });
const divider = (extra) => ({ id: "d1", type: "divider", title: "Divider", color: "#16a34a", x: 0, y: 0, w: 40, h: 2,
  config: { text: "Section", ...extra } });
const meter = (extra) => ({ id: "m1", type: "meter_chart", title: "Meter", color: "#16a34a", x: 0, y: 0, w: 8, h: 6,
  config: { gateway_id: "gw1", tag_name: "Flow", ...extra } });

console.log("widget style options - saved widgets unchanged, new options applied");

// ---------------------------------------------------------------- 1. unchanged
// Literal DOM the build before these options produced (recorded by rendering
// HEAD's DashboardWidgets.jsx with this harness, 2026-12-10). A widget that
// carries none of the new keys must give back exactly this.
const LEGACY = {
  kpiValue: '<div class="dashboard-kpi-value" style="color: rgb(20, 168, 154); font-size: 46px;"><span>12.35<span class="dashboard-kpi-unit" style="font-size: 1em;">A</span></span></div>',
  kpiText: '<div class="dashboard-kpi-text" style="font-size: 34px;" title="12.345"><span>12.345</span></div>',
  fixed: '<div class="dashboard-fixed-text" style="font-size: 30px;">TEST STATION 1</div>',
  divider: '<div class="dashboard-divider-block"><span>Section</span></div>',
  meter: '<div class="dashboard-meter-caption-value">12.35</div>',
};
{
  const a = await render(kpi({}));
  check("saved Value KPI: value element identical to before", a.kpiValue === LEGACY.kpiValue, a.kpiValue);
  const t = await render(textKpi({}));
  check("saved Text KPI: text element identical to before", t.kpiText === LEGACY.kpiText, t.kpiText);
  const f = await render(fixed({}));
  check("saved Fixed Text: text element identical to before", f.fixed === LEGACY.fixed, f.fixed);
  const d = await render(divider({}));
  check("saved Divider: identical to before (horizontal)", d.divider === LEGACY.divider, d.divider);
  const m = await render(meter({}));
  check("saved Meter: readout identical to before", m.meter === LEGACY.meter, m.meter);
}

// The title-bar text the designer draws (extracted to DashboardWidgetHeaderTitle).
// Literal markup of the inline JSX it replaced, for the same inputs.
const H = W.DashboardWidgetHeaderTitle;
const header = (widget, parts) => (typeof H === "function"
  ? renderToStaticMarkup(React.createElement("strong", null, React.createElement(H, { widget, parts })))
  : "(DashboardWidgetHeaderTitle missing)");
const kpiParts = { latestValue: "12.35 A", plcTag: "Flow", typeLabel: "Flow KPI", liveLatencyMs: 0,
  seriesItems: [{ value: "12.35 A", tag: "Flow", color: "#16a34a" }] };
const singleParts = { ...kpiParts, seriesItems: [] };
{
  check("saved KPI title bar: value | tag | title, as before",
    header(kpi({}), kpiParts) === '<strong><span class="dashboard-widget-head-text"><span class="dashboard-widget-head-value" style="color:#16a34a">12.35 A</span><span class="dashboard-widget-head-sep">|</span><span>Flow</span><span class="dashboard-widget-head-sep">|</span><span>Flow KPI</span></span></strong>',
    header(kpi({}), kpiParts));
  check("saved single-series title bar: as before",
    header(kpi({}), singleParts) === '<strong><span class="dashboard-widget-head-text"><span class="dashboard-widget-head-value" style="color:#16a34a">12.35 A</span><span class="dashboard-widget-head-sep">|</span><span>Flow</span><span class="dashboard-widget-head-sep">|</span><span>Flow KPI</span></span></strong>',
    header(kpi({}), singleParts));
  check("saved Fixed Text title bar: the bare title, as before",
    header(fixed({}), null) === "<strong>Station A</strong>", header(fixed({}), null));
  check("saved widget with an EMPTY tick list keeps the old reading (all three)",
    header(kpi({ header_parts: [] }), singleParts).includes(">Flow KPI<") && header(kpi({ header_parts: [] }), singleParts).includes(">12.35 A<"),
    header(kpi({ header_parts: [] }), singleParts));
  check("saved Fixed Text with title unticked (old editor) still shows it",
    header(fixed({ header_parts: ["value", "tag"] }), null) === "<strong>Station A</strong>");
  check("saved widget with the bar hidden: title not hidden elsewhere",
    typeof W.widgetTitleHidden === "function" && W.widgetTitleHidden({ hide_widget_header: true }) === false);
}

// ---------------------------------------------------------------- 2. new options
{
  const style = { value_font_px: 40, value_bold: false, value_italic: true, value_color: "#ff0000" };
  const a = await render(kpi(style));
  check("Value KPI: value size / weight / italic / colour applied",
    /font-size: 40px/.test(a.kpiValue) && /font-weight: 400/.test(a.kpiValue) && /font-style: italic/.test(a.kpiValue)
    && /color: rgb\(255, 0, 0\)/.test(a.kpiValue), a.kpiValue);
  const t = await render(textKpi({ value_bold: true, value_font_px: 22 }));
  check("Text KPI: value bold and size applied", /font-weight: 700/.test(t.kpiText) && /font-size: 22px/.test(t.kpiText), t.kpiText);
  const f = await render(fixed({ value_font_px: 18, value_italic: true, value_bold: true, value_color: "#00ff00" }));
  check("Fixed Text: text size / bold / italic / colour applied",
    /font-size: 18px/.test(f.fixed) && /font-weight: 700/.test(f.fixed) && /font-style: italic/.test(f.fixed)
    && /color: rgb\(0, 255, 0\)/.test(f.fixed), f.fixed);
  const m = await render(meter({ value_color: "#0000ff", value_bold: true }));
  check("Meter readout: value colour and bold applied",
    /color: rgb\(0, 0, 255\)/.test(m.meter) && /font-weight: 700/.test(m.meter), m.meter);
  const dv = await render(divider({ divider_orientation: "vertical" }));
  check("Divider: vertical orientation", /class="dashboard-divider-block is-vertical"/.test(dv.divider), dv.divider);
  const dl = await render(divider({ value_italic: true, value_color: "#123456" }));
  check("Divider: label colour / italic applied, still horizontal",
    /^<div class="dashboard-divider-block"><span style="[^"]*font-style: italic/.test(dl.divider) && /rgb\(18, 52, 86\)/.test(dl.divider), dl.divider);
}
{
  const rules = { header_rules: 2 };
  const none = header(kpi({ ...rules, header_parts: [] }), singleParts);
  check("current editor: no tick = nothing in the title bar",
    none === '<strong><span class="dashboard-widget-head-text"></span></strong>', none);
  const valueOnly = header(kpi({ ...rules, header_parts: ["value"] }), singleParts);
  check("current editor: value only",
    valueOnly.includes(">12.35 A<") && !valueOnly.includes(">Flow<") && !valueOnly.includes("Flow KPI"), valueOnly);
  const tagOnly = header(kpi({ ...rules, header_parts: ["tag"] }), kpiParts);
  check("current editor: tag only (multi-series path)",
    tagOnly.includes(">Flow<") && !tagOnly.includes("12.35") && !tagOnly.includes("Flow KPI"), tagOnly);
  const noTitle = header(fixed({ ...rules, header_parts: ["value", "tag"] }), null);
  check("current editor: title unticked hides a Fixed Text title too", noTitle === "<strong></strong>", noTitle);
  const styled = header(fixed({ ...rules, title_font_px: 18, title_color: "#ff8800", title_bold: false, title_italic: true }), null);
  check("title size / colour / weight / italic on a title-only widget",
    /font-size:18px/.test(styled) && /color:#ff8800/.test(styled) && /font-weight:400/.test(styled) && /font-style:italic/.test(styled)
    && styled.includes(">Station A<"), styled);
  const styledChart = header(kpi({ ...rules, title_color: "#ff8800", title_bold: true }), singleParts);
  check("title style on a value | tag | title bar touches the title only",
    /<span style="color:#ff8800;font-weight:700">Flow KPI<\/span>/.test(styledChart)
    && /style="color:#16a34a">12.35 A</.test(styledChart), styledChart);
  const th = W.widgetTitleHidden;
  check("hide title bar (current editor) also hides a module widget's own title",
    typeof th === "function" && th({ ...rules, hide_widget_header: true }) === true
    && th({ ...rules, header_parts: ["value"] }) === true && th({ ...rules }) === false);
}

// ---------------------------------------------------------------- 3. chart axis width
{
  const fit = W.fitYAxisWidth;
  const fmt = (v) => new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 }).format(v);
  const small = typeof fit === "function" ? fit([0, 4.2, 9.7, 12.5], fmt, 10, 60) : 60;
  check("small values: the Y axis is narrower than the old fixed 60 px", small < 50, String(small));
  const big = typeof fit === "function" ? fit([-1234567.891, 2345678.123], fmt, 10, 60) : 0;
  check("long labels: never wider than the old width", big === 60, String(big));
  const nice = typeof fit === "function" ? fit([0, 97], fmt, 10, 60) : 0;
  const nice3 = typeof fit === "function" ? fit([0, 100], fmt, 10, 60) : -1;
  check("a 'nice' tick past the data (97 -> 100) is allowed for", nice >= nice3, `${nice} vs ${nice3}`);
}

// ---------------------------------------------------------------- 4. the designer wiring
// The shell, toolbar and grid live in DashboardDesigner.jsx / App.jsx, which
// need the whole app to render; their wiring is checked in the source.
{
  const fs = await import("node:fs");
  const designer = fs.readFileSync(path.join(SRC, "components", "Dashboard", "DashboardDesigner.jsx"), "utf8");
  const app = fs.readFileSync(path.join(SRC, "App.jsx"), "utf8");
  const css = fs.readFileSync(path.join(SRC, "components", "Dashboard", "dashboard.css"), "utf8");
  check("designer draws the title bar with DashboardWidgetHeaderTitle",
    /<DashboardWidgetHeaderTitle widget=\{widget\} parts=\{widgetHeaderParts\(widget\)\} \/>/.test(designer));
  check("designer marks a hidden title on the shell (module widgets' own titles)",
    designer.includes("widgetTitleHidden(widget?.config)") && designer.includes("is-title-hidden"));
  check("Fixed Text 'text only' drops the card and the title bar",
    designer.includes('widget?.config?.text_hide_card === true') && designer.includes('" is-bare"'));
  check("the editor saves header_rules: 2", /header_rules: 2,/.test(designer));
  check("the canvas works on the fine grid through one boundary",
    designer.includes("toFineWidgets(savedWidgets)") && designer.includes("fromFineWidgets(out)")
    && /gap: 0;\s*margin: -4px;/.test(css));
  check("Dashboard: footer hidden, status in the toolbar after Historical",
    (app.match(/!isPortalOnly && activePage !== "dashboard" \? \(/g) || []).length === 2
    && /collectionStatus=\{/.test(app)
    && designer.indexOf("dashboard-collection-pill") > designer.indexOf(">\n              Historical\n"));
}

console.log(fails ? "\nRESULT: FAIL (" + fails + ")" : "\nRESULT: PASS");
process.exit(fails ? 1 : 0);
