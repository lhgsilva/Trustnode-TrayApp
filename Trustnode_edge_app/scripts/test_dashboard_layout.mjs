// Dashboard layout: does a drop leave the rest of the board alone?
//
// 2026-10-30, reported: "when we are automatically rearranging the widgets,
// now it goes totally wrong messing with what was already in placed and
// really hard to make it organized again."
//
// The layout helpers are pure functions, so this needs no browser: build a
// board, move one widget, and count how many OTHERS moved. A drop may push a
// neighbour out of the way; it may not rewrite the board.
//
//     node scripts/test_dashboard_layout.mjs

import {
  compactWidgets as fineCompact,
  normalizeWidgets as fineNormalize,
  packWidgetsReadingOrder as finePack,
  clampCarouselSeconds,
  findFirstFreeSpot as fineFreeSpot,
  previewDropRect as finePreview,
  reflowWidgetsForResize as fineResize,
  reflowWidgetsForMoveToPoint as fineMoveToPoint,
  toFineWidgets,
  fromFineWidgets,
  LAYOUT_GRID_SUBDIV,
  LAYOUT_GRID_COLS,
} from "../frontend/src/components/Dashboard/layoutUtils.js";
import { readFileSync } from "node:fs";

// 2026-12-10: the layout engine runs on a grid LAYOUT_GRID_SUBDIV times finer
// than the saved 40 x 40 cell (the designer converts at its boundary). The
// contract below is written in SAVED cells - what an operator's dashboard
// holds - so every engine call goes through the same conversion the designer
// does: saved -> fine -> engine -> saved. Every assertion is unchanged.
const S = LAYOUT_GRID_SUBDIV;
const rectToSaved = (r) => (r ? { ...r, x: r.x / S, y: r.y / S, w: r.w / S, h: r.h / S } : r);
const normalizeWidgets = (list) => fromFineWidgets(fineNormalize(toFineWidgets(list)));
const compactWidgets = (list) => fromFineWidgets(fineCompact(toFineWidgets(list)));
const packWidgetsReadingOrder = (list) => fromFineWidgets(finePack(toFineWidgets(list)));
const findFirstFreeSpot = (size, placed, sy = 0, sx = 0) =>
  rectToSaved(fineFreeSpot({ w: size.w * S, h: size.h * S }, toFineWidgets(placed), sy * S, sx * S));
const previewDropRect = (list, id, x, y) => rectToSaved(finePreview(toFineWidgets(list), id, x * S, y * S));
const reflowWidgetsForResize = (list, id, w, h) => fromFineWidgets(fineResize(toFineWidgets(list), id, w * S, h * S));
const reflowWidgetsForMoveToPoint = (list, id, x, y) => fromFineWidgets(fineMoveToPoint(toFineWidgets(list), id, x * S, y * S));

let pass = 0;
const fail = [];

function check(name, ok, detail = "") {
  if (ok) { pass += 1; } else { fail.push(name); }
  console.log(`  ${ok ? "PASS" : "FAIL"}  ${name}${detail ? "  - " + detail : ""}`);
}

function board() {
  // Four widgets in two tidy rows, the shape an operator actually arranges.
  return normalizeWidgets([
    { id: "a", type: "value", x: 0, y: 0, w: 3, h: 2, config: {} },
    { id: "b", type: "value", x: 3, y: 0, w: 3, h: 2, config: {} },
    { id: "c", type: "value", x: 0, y: 2, w: 3, h: 2, config: {} },
    { id: "d", type: "value", x: 3, y: 2, w: 3, h: 2, config: {} },
  ]);
}

const at = (list, id) => list.find((w) => String(w.id) === id);
const moved = (before, after, id) => {
  const x = at(before, id), y = at(after, id);
  return x.x !== y.x || x.y !== y.y;
};

// every widget but the dragged one, as an operator reads the board
const readingOrder = (list, skip) => list.filter((w) => String(w.id) !== skip)
  .slice().sort((a, b) => (a.y !== b.y ? a.y - b.y : a.x - b.x))
  .map((w) => String(w.id)).join(" ");
const overlap = (list) => {
  for (const p of list) {
    for (const q of list) {
      if (p.id < q.id && p.x < q.x + q.w && q.x < p.x + p.w && p.y < q.y + q.h && q.y < p.y + p.h) {
        return p.id + " over " + q.id;
      }
    }
  }
  return "";
};

console.log("dashboard layout");

// 1. A drop into EMPTY space must disturb nobody.
{
  const before = board();
  const after = reflowWidgetsForMoveToPoint(before, "a", 6, 6);
  const others = ["b", "c", "d"].filter((id) => moved(before, after, id));
  check("a drop into free space moves nothing else", others.length === 0,
        others.length ? `these moved too: ${others.join(", ")}` : "");
  check("  and the dragged widget lands where it was dropped",
        at(after, "a").x === 6 && at(after, "a").y === 6,
        `landed at ${at(after, "a").x},${at(after, "a").y}`);
}

// 2. A drop ONTO a neighbour may move that neighbour - and no one else.
{
  const before = board();
  const after = reflowWidgetsForMoveToPoint(before, "a", 3, 2);   // onto d
  const others = ["b", "c"].filter((id) => moved(before, after, id));
  check("a drop onto a neighbour leaves the far side alone", others.length === 0,
        others.length ? `these moved too: ${others.join(", ")}` : "");
}

// 3. Nothing may ever overlap, whatever the drop.
{
  const after = reflowWidgetsForMoveToPoint(board(), "d", 0, 0);
  let clash = "";
  for (const p of after) {
    for (const q of after) {
      if (p.id === q.id) continue;
      const hit = !(p.x + p.w - 1 < q.x || p.x > q.x + q.w - 1
                 || p.y + p.h - 1 < q.y || p.y > q.y + q.h - 1);
      if (hit) clash = `${p.id} overlaps ${q.id}`;
    }
  }
  check("no two widgets ever overlap after a drop", !clash, clash);
}

// 4. A displaced neighbour steps DOWN, never jumps to the top of the board.
{
  const before = normalizeWidgets([
    { id: "top", type: "value", x: 0, y: 0, w: 6, h: 2, config: {} },
    { id: "gap", type: "value", x: 0, y: 8, w: 3, h: 2, config: {} },
    { id: "low", type: "value", x: 3, y: 8, w: 3, h: 2, config: {} },
  ]);
  const after = reflowWidgetsForMoveToPoint(before, "top", 3, 8);  // onto low
  check("a displaced widget is not thrown to the top",
        at(after, "low").y >= at(before, "low").y,
        `low went from y=${at(before, "low").y} to y=${at(after, "low").y}`);
}

// 5. Tidy packs in reading order with no holes, and keeps every widget.
{
  const messy = normalizeWidgets([
    { id: "a", type: "value", x: 6, y: 9, w: 3, h: 2, config: {} },
    { id: "b", type: "value", x: 0, y: 4, w: 3, h: 2, config: {} },
    { id: "c", type: "value", x: 3, y: 4, w: 3, h: 2, config: {} },
  ]);
  const tidy = packWidgetsReadingOrder(messy);
  check("tidy keeps every widget", tidy.length === messy.length,
        `${messy.length} in, ${tidy.length} out`);
  check("tidy starts at the top-left corner",
        tidy.some((w) => w.x === 0 && w.y === 0));
  check("tidy is deterministic",
        JSON.stringify(packWidgetsReadingOrder(messy)) === JSON.stringify(tidy));
  const sizesKept = tidy.every((t) => {
    const m = at(messy, String(t.id));
    return m.w === t.w && m.h === t.h;
  });
  check("tidy changes positions only, never sizes", sizesKept);
}

// 6. The preview must predict the real landing spot, or it lies to the operator.
{
  const before = board();
  for (const [x, y] of [[6, 6], [3, 2], [0, 0], [9, 1]]) {
    const pre = previewDropRect(before, "a", x, y);
    const real = at(reflowWidgetsForMoveToPoint(before, "a", x, y), "a");
    check(`preview matches the drop at ${x},${y}`,
          pre && pre.x === real.x && pre.y === real.y,
          pre ? `preview ${pre.x},${pre.y} vs real ${real.x},${real.y}` : "no preview");
  }
}

// ---------------------------------------------------------------------------
// 2026-10-30, reported verbatim: "I have 6 widgets on the first row completing
// the full width and two in the second row completing the full width, now I am
// adding and arranging widgets in the third row and it is moving components
// from the first two rows."
//
// A row that is already full has no reason to change. This builds that exact
// board (the grid is 40 columns wide) and checks the settled rows survive.
function settledBoard() {
  const list = [];
  const widths = [6, 7, 7, 7, 7, 6];           // 40 columns exactly
  let x = 0;
  widths.forEach((w, i) => { list.push({ id: "r1_" + i, type: "value", x, y: 0, w, h: 4, config: {} }); x += w; });
  list.push({ id: "r2_0", type: "value", x: 0, y: 4, w: 20, h: 4, config: {} });
  list.push({ id: "r2_1", type: "value", x: 20, y: 4, w: 20, h: 4, config: {} });
  return normalizeWidgets(list);
}

const settledIds = (w) => String(w.id).startsWith("r1_") || String(w.id).startsWith("r2_");
const snapshot = (list) => JSON.stringify(list.filter(settledIds)
  .slice().sort((a, b) => String(a.id).localeCompare(String(b.id)))
  .map((w) => [String(w.id), w.x, w.y, w.w, w.h]));

console.log("");
console.log("settled rows must survive work in a later row");

{
  const before = settledBoard();
  const spot = findFirstFreeSpot({ w: 8, h: 4 }, before);
  const after = compactWidgets([...before, { id: "new1", type: "value", ...spot, w: 8, h: 4, config: {} }]);
  check("adding a widget leaves the two full rows alone",
        snapshot(after) === snapshot(before),
        snapshot(after) === snapshot(before) ? "" : "settled rows moved");
  check("  and the new widget lands below them",
        (at(after, "new1") || {}).y >= 8,
        "new widget at y=" + (at(after, "new1") || {}).y);
}

{
  const base = settledBoard();
  const withThird = normalizeWidgets([...base,
    { id: "t1", type: "value", x: 0, y: 8, w: 10, h: 4, config: {} },
    { id: "t2", type: "value", x: 10, y: 8, w: 10, h: 4, config: {} }]);
  const after = reflowWidgetsForMoveToPoint(withThird, "t2", 22, 8);
  check("moving a widget within the third row leaves the first two alone",
        snapshot(after) === snapshot(withThird),
        snapshot(after) === snapshot(withThird) ? "" : "settled rows moved");
}

{
  const base = settledBoard();
  const withThird = normalizeWidgets([...base,
    { id: "t1", type: "value", x: 0, y: 8, w: 10, h: 4, config: {} }]);
  const after = reflowWidgetsForMoveToPoint(withThird, "t1", 0, 0);
  // 2026-12-07: this used to allow "at most 6 moved". On a board whose rows
  // are FULL, the two widgets under the drop then had nowhere to go but
  // below everything - behind the six that used to follow them. The owner's
  // rule replaces the count: "to the right then down, never lose the order".
  // Every widget may step along; none may change places.
  check("a deliberate drop onto row 1 pushes, it does not scatter",
        readingOrder(after, "t1") === readingOrder(withThird, "t1"),
        "order now: " + readingOrder(after, "t1"));
  check("  and nothing overlaps", overlap(after) === "", overlap(after));
}

console.log("");
console.log("a drop pushes right, then down, and never changes the order");

function row(n) {
  // n widgets side by side, the row an operator fills before adding one more
  const list = [];
  for (let i = 0; i < n; i += 1) {
    list.push({ id: "w" + i, type: "value", x: i * 8, y: 0, w: 8, h: 4, config: {} });
  }
  return list;
}

{
  // five widgets fill the top row; a new one is dropped on the top-left
  const before = normalizeWidgets([...row(5),
    { id: "new", type: "value", x: 0, y: 4, w: 8, h: 4, config: {} }]);
  const after = reflowWidgetsForMoveToPoint(before, "new", 0, 0);
  check("top-left drop: the new widget is where it was dropped",
        at(after, "new").x === 0 && at(after, "new").y === 0);
  check("top-left drop: the others keep their order",
        readingOrder(after, "new") === "w0 w1 w2 w3 w4", readingOrder(after, "new"));
  check("top-left drop: each steps one place right, the last goes down",
        ["w0", "w1", "w2", "w3"].every((id, i) => at(after, id).x === (i + 1) * 8 && at(after, id).y === 0)
        && at(after, "w4").x === 0 && at(after, "w4").y === 4,
        after.map((w) => w.id + "@" + w.x + "," + w.y).join(" "));
  check("top-left drop: nothing overlaps", overlap(after) === "", overlap(after));
}

{
  // the same row, dropped on the top-RIGHT: only the last widget is in the way
  const before = normalizeWidgets([...row(5),
    { id: "new", type: "value", x: 0, y: 4, w: 8, h: 4, config: {} }]);
  const after = reflowWidgetsForMoveToPoint(before, "new", 32, 0);
  check("top-right drop: the four on the left do not move",
        ["w0", "w1", "w2", "w3"].every((id) => !moved(before, after, id)));
  check("top-right drop: the last one goes down to the start of the next row",
        at(after, "w4").x === 0 && at(after, "w4").y === 4,
        "w4@" + at(after, "w4").x + "," + at(after, "w4").y);
  check("top-right drop: the others keep their order",
        readingOrder(after, "new") === "w0 w1 w2 w3 w4", readingOrder(after, "new"));
}

{
  // two rows; a drop in the MIDDLE of the first must not let anything from
  // row 1 land behind row 2
  const before = normalizeWidgets([...row(5),
    ...row(3).map((w) => ({ ...w, id: "s" + w.id.slice(1), y: 4 })),
    { id: "new", type: "value", x: 0, y: 8, w: 8, h: 4, config: {} }]);
  const after = reflowWidgetsForMoveToPoint(before, "new", 16, 0);
  check("mid-row drop: widgets before the drop do not move",
        !moved(before, after, "w0") && !moved(before, after, "w1"));
  check("mid-row drop: both rows keep their order",
        readingOrder(after, "new") === "w0 w1 w2 w3 w4 s0 s1 s2", readingOrder(after, "new"));
  check("mid-row drop: nothing overlaps", overlap(after) === "", overlap(after));
}

{
  // mixed sizes, every cell of a small area: the rule holds wherever it lands
  const base = normalizeWidgets([
    { id: "a", type: "value", x: 0, y: 0, w: 10, h: 4, config: {} },
    { id: "b", type: "value", x: 10, y: 0, w: 20, h: 8, config: {} },
    { id: "c", type: "value", x: 30, y: 0, w: 10, h: 4, config: {} },
    { id: "d", type: "value", x: 0, y: 4, w: 10, h: 4, config: {} },
    { id: "e", type: "value", x: 30, y: 4, w: 10, h: 6, config: {} },
    { id: "f", type: "value", x: 0, y: 10, w: 40, h: 4, config: {} },
    { id: "new", type: "value", x: 0, y: 14, w: 12, h: 5, config: {} }]);
  const want = readingOrder(base, "new");
  let bad = "";
  let n = 0;
  for (let y = 0; y <= 12 && !bad; y += 1) {
    for (let x = 0; x <= 28 && !bad; x += 1) {
      const after = reflowWidgetsForMoveToPoint(base, "new", x, y);
      n += 1;
      if (overlap(after)) bad = "overlap at drop " + x + "," + y + ": " + overlap(after);
      else if (readingOrder(after, "new") !== want) bad = "order at drop " + x + "," + y + ": " + readingOrder(after, "new");
      else if (after.length !== base.length) bad = "a widget was lost at drop " + x + "," + y;
    }
  }
  check("mixed sizes: order and no overlap at every drop cell (" + n + " drops)", bad === "", bad);
}

{
  // Resizing a third-row widget must not disturb the finished rows either -
  // it is the other way an operator "changes something".
  const base = settledBoard();
  const withThird = normalizeWidgets([...base,
    { id: "t1", type: "value", x: 0, y: 8, w: 10, h: 4, config: {} },
    { id: "t2", type: "value", x: 10, y: 8, w: 10, h: 4, config: {} }]);
  const after = reflowWidgetsForResize(withThird, "t1", 18, 6);
  check("resizing in the third row leaves the first two alone",
        snapshot(after) === snapshot(withThird),
        snapshot(after) === snapshot(withThird) ? "" : "settled rows moved");
  check("  and the resize actually applied",
        (at(after, "t1") || {}).w === 18);
}

{
  // 2026-10-30: a chart's settings must survive the normaliser, which runs
  // on every load, drag and reflow. interpolation was being dropped, so a
  // restart redrew every series with the widget default - reported as
  // "configurations of charts including the interpolation are being lost".
  const widget = {
    id: "c1", type: "line_chart", x: 0, y: 0, w: 10, h: 6,
    config: {
      interpolation: "monotone",
      series_extra: [
        { id: "s1", tag_name: "T1", interpolation: "step", line_width: 3 },
        { id: "s2", tag_name: "T2", interpolation: "linear", y_min: "0", y_max: "50" },
        { id: "s3", tag_name: "T3", interpolation: "" },
      ],
    },
  };
  // Twice: once is a load, twice is a load followed by a drag.
  const once = normalizeWidgets([widget]);
  const twice = normalizeWidgets(once);
  const series = (list) => (at(list, "c1") || {}).config.series_extra || [];
  check("the widget keeps its own interpolation",
        (at(twice, "c1") || {}).config.interpolation === "monotone",
        (at(twice, "c1") || {}).config.interpolation);
  check("each series keeps its own line shape",
        series(twice).map((s) => s.interpolation).join(",") === "step,linear,",
        "got: " + JSON.stringify(series(twice).map((s) => s.interpolation)));
  check("  and the other series settings survive too",
        series(twice)[0].line_width === 3 && series(twice)[1].y_max === "50");
}

{
  // 2026-12-07: the carousel accepted nothing under 5 s, in four places.
  const designer = readFileSync(new URL("../frontend/src/components/Dashboard/DashboardDesigner.jsx", import.meta.url), "utf8");
  check("carousel: 2 s is accepted", clampCarouselSeconds(2) === 2 && clampCarouselSeconds("3") === 3,
        clampCarouselSeconds(2) + ", " + clampCarouselSeconds("3"));
  check("carousel: under 2 s is raised to 2", clampCarouselSeconds(1) === 2 && clampCarouselSeconds(0.5) === 2);
  check("carousel: nothing usable is the 30 s default",
        [undefined, null, "", "abc", 0, -4].every((v) => clampCarouselSeconds(v) === 30));
  check("carousel: capped at an hour", clampCarouselSeconds(99999) === 3600);
  check("carousel: the page has no limit of its own",
        !/Math[.]max[(]5,|raw >= 5/.test(designer)
        && /min=[{]DASHBOARD_CAROUSEL_MIN_S[}]/.test(designer)
        && designer.split("clampCarouselSeconds(").length - 1 >= 4,
        "uses of the shared rule: " + (designer.split("clampCarouselSeconds(").length - 1));
}

{
  // 2026-12-10, requested: "the grid step is too coarse". The saved unit did
  // NOT change (the LAN/Lite view draws x/y/w/h on a 40-column grid); the
  // designer works on a finer sub-grid and keeps the fine position in
  // config.grid_fine. Existing dashboards must come back byte-identical.
  check("fine grid: the designer's grid is finer than the saved one",
        S >= 2 && LAYOUT_GRID_COLS === 40 * S, "subdiv " + S + ", cols " + LAYOUT_GRID_COLS);
  const saved = [
    { id: "k1", type: "value_kpi", title: "KPI", color: "#16a34a", x: 0, y: 0, w: 6, h: 4, config: { tag_name: "T" } },
    { id: "c1", type: "line_chart", title: "Chart", color: "#16a34a", x: 6, y: 0, w: 10, h: 8, config: {} },
  ];
  const round = fromFineWidgets(toFineWidgets(saved));
  check("fine grid: a saved board round-trips unchanged (no new key)",
        JSON.stringify(round) === JSON.stringify(saved), JSON.stringify(round));
  const fine = toFineWidgets(saved);
  check("fine grid: a saved widget scales exactly (same pixels)",
        fine[0].x === 0 && fine[0].w === 6 * S && fine[1].x === 6 * S && fine[1].h === 8 * S);
  // An operator nudges the chart a quarter cell right and makes it a bit wider.
  const nudged = fine.map((w) => (w.id === "c1" ? { ...w, x: 6 * S + 1, w: 10 * S + 2 } : w));
  const out = fromFineWidgets(nudged);
  const c1 = out.find((w) => w.id === "c1");
  check("fine grid: a fine position is kept in config.grid_fine",
        c1.config.grid_fine && c1.config.grid_fine.x === 6 * S + 1 && c1.config.grid_fine.w === 10 * S + 2,
        JSON.stringify(c1.config.grid_fine));
  check("fine grid: x/y/w/h stay whole saved cells for every other reader",
        [c1.x, c1.y, c1.w, c1.h].every(Number.isInteger) && c1.x + c1.w <= 40, `${c1.x},${c1.y},${c1.w},${c1.h}`);
  const back = toFineWidgets(out).find((w) => w.id === "c1");
  check("fine grid: the fine position comes back on load", back.x === 6 * S + 1 && back.w === 10 * S + 2);
  check("fine grid: the KPI next to it saved without the new key",
        !("grid_fine" in out.find((w) => w.id === "k1").config));
  // Something that does not know grid_fine (an older build) moved the widget:
  // its saved cell no longer matches, so the cell wins and the stale key is ignored.
  const moved2 = out.map((w) => (w.id === "c1" ? { ...w, x: 20, y: 10 } : w));
  const reloaded = toFineWidgets(moved2).find((w) => w.id === "c1");
  check("fine grid: a stale grid_fine is ignored when the cell changed",
        reloaded.x === 20 * S && reloaded.y === 10 * S, `${reloaded.x},${reloaded.y}`);
  // And snapping back to a whole cell drops the key again.
  const snapped = fromFineWidgets(toFineWidgets(out).map((w) => (w.id === "c1" ? { ...w, x: 6 * S, w: 10 * S } : w)));
  check("fine grid: back on a whole cell, the key is removed",
        !("grid_fine" in snapped.find((w) => w.id === "c1").config));
  // The fine engine places a moved widget on the fine cell it was dropped on.
  const dropFine = fineMoveToPoint(toFineWidgets(saved), "k1", 20 * S + 3, 12 * S + 1);
  const k1 = dropFine.find((w) => w.id === "k1");
  check("fine grid: a drop lands on the exact fine cell", k1.x === 20 * S + 3 && k1.y === 12 * S + 1, `${k1.x},${k1.y}`);
}

console.log("");
console.log("  " + pass + " passed, " + fail.length + " failed");
for (const f of fail) console.log("    FAILED: " + f);
process.exit(fail.length ? 1 : 0);
