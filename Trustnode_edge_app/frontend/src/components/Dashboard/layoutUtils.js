import { cleanDataFilter } from "../DataFilter/dataFilter.js";
import {
  DASHBOARD_GRID_COLS as SAVED_GRID_COLS,
  DASHBOARD_GRID_ROWS as SAVED_GRID_ROWS,
  DASHBOARD_GRID_VIRTUAL_ROWS as SAVED_GRID_VIRTUAL_ROWS,
  DASHBOARD_GRID_SUBDIV,
  WIDGET_TYPES,
  getWidgetMeta,
  newWidgetId,
} from "./widgetRegistry.js";

// 2026-12-10: every layout function in this file works on the FINE grid
// (DASHBOARD_GRID_SUBDIV x the saved 40 x 40 cell). Saved widgets are turned
// into fine units by toFineWidgets() and back by fromFineWidgets(); the
// designer does both at its boundary, so nothing that READS a saved layout
// (the Lite view, older builds, the widget cards) ever sees a fine unit.
const GRID_SUBDIV = Math.max(1, Math.floor(Number(DASHBOARD_GRID_SUBDIV) || 1));
const DASHBOARD_GRID_COLS = SAVED_GRID_COLS * GRID_SUBDIV;
const DASHBOARD_GRID_ROWS = SAVED_GRID_ROWS * GRID_SUBDIV;
const DASHBOARD_GRID_VIRTUAL_ROWS = SAVED_GRID_VIRTUAL_ROWS * GRID_SUBDIV;
export const LAYOUT_GRID_SUBDIV = GRID_SUBDIV;
export const LAYOUT_GRID_COLS = DASHBOARD_GRID_COLS;
export const LAYOUT_GRID_ROWS = DASHBOARD_GRID_ROWS;
export const LAYOUT_GRID_VIRTUAL_ROWS = DASHBOARD_GRID_VIRTUAL_ROWS;

function _num(v) {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

// The whole saved cell a fine rectangle is nearest to. Width/height are at
// least one cell and the column span never runs past the 40th column, so a
// reader of the saved layout always gets something it can draw.
export function coarseRectOfFine(f) {
  const S = GRID_SUBDIV;
  const w = Math.max(1, Math.min(SAVED_GRID_COLS, Math.round((Number(f?.w) || S) / S)));
  const h = Math.max(1, Math.round((Number(f?.h) || S) / S));
  const x = Math.max(0, Math.min(SAVED_GRID_COLS - w, Math.round((Number(f?.x) || 0) / S)));
  const y = Math.max(0, Math.round((Number(f?.y) || 0) / S));
  return { x, y, w, h };
}

function _fineIsCurrent(widget) {
  const f = widget?.config?.grid_fine;
  if (!f || typeof f !== "object") return false;
  const fx = _num(f.x), fy = _num(f.y), fw = _num(f.w), fh = _num(f.h);
  if (fx === null || fy === null || fw === null || fh === null || fw < 1 || fh < 1) return false;
  // Trusted only while it still agrees with the saved cell. A widget moved by
  // something that does not know about grid_fine (an older build, a re-place
  // on collision) has a different cell, and then the cell wins.
  const c = coarseRectOfFine({ x: fx, y: fy, w: fw, h: fh });
  return c.x === Number(widget.x) && c.y === Number(widget.y)
    && c.w === Number(widget.w) && c.h === Number(widget.h);
}

// Saved list -> fine units. A widget never fine-tuned scales exactly by
// SUBDIV, so it lands on the same pixels it always did.
export function toFineWidgets(list) {
  if (!Array.isArray(list)) return [];
  const S = GRID_SUBDIV;
  return list.map((w) => {
    if (!w || typeof w !== "object" || !("type" in w)) return w;
    if (_fineIsCurrent(w)) {
      const f = w.config.grid_fine;
      return { ...w, x: Number(f.x), y: Number(f.y), w: Number(f.w), h: Number(f.h) };
    }
    const scale = (v) => (_num(v) === null ? v : Number(v) * S);
    return { ...w, x: scale(w.x), y: scale(w.y), w: scale(w.w), h: scale(w.h) };
  });
}

// Fine list -> saved shape: x/y/w/h in whole cells, plus config.grid_fine ONLY
// when the widget is not on a whole cell. A layout nobody fine-tuned is saved
// exactly as before - no new key at all.
export function fromFineWidgets(list) {
  if (!Array.isArray(list)) return [];
  const S = GRID_SUBDIV;
  return list.map((w) => {
    if (!w || typeof w !== "object" || !("type" in w)) return w;
    const fx = _num(w.x), fy = _num(w.y), fw = _num(w.w), fh = _num(w.h);
    if (fx === null || fy === null || fw === null || fh === null) return w;
    const c = coarseRectOfFine({ x: fx, y: fy, w: fw, h: fh });
    const aligned = c.x * S === fx && c.y * S === fy && c.w * S === fw && c.h * S === fh;
    const cfg = w.config && typeof w.config === "object" ? w.config : null;
    let config = cfg;
    if (aligned) {
      if (cfg && "grid_fine" in cfg) {
        config = { ...cfg };
        delete config.grid_fine;
      }
    } else {
      config = { ...(cfg || {}), grid_fine: { x: fx, y: fy, w: fw, h: fh } };
    }
    const out = { ...w, x: c.x, y: c.y, w: c.w, h: c.h };
    if (config !== cfg) out.config = config;
    return out;
  });
}

// Size in fine units of a type's default (WIDGET_TYPES sizes are saved cells).
export function fineDefaultSize(type) {
  const d = getWidgetMeta(type)?.defaultSize || { w: 10, h: 8 };
  return { w: d.w * GRID_SUBDIV, h: d.h * GRID_SUBDIV };
}

// Normalize a series' axis to one of the FOUR canonical axes. Legacy configs
// stored only "left"/"right"; the multi-axis UI stores left1/left2/right1/
// right2. This MUST keep the 4-way value or Left 2 / Right 2 assignments are
// silently flattened to Left 1 every time a widget is normalized (save, load,
// live preview) — the root cause of "4-axis config doesn't persist".
function normSeriesAxis4(a) {
  const s = String(a || "left1").toLowerCase();
  if (s === "left2") return "left2";
  if (s === "right2") return "right2";
  if (s === "right" || s === "right1") return "right1";
  return "left1";
}

const CHART_INTERPOLATION_VALUES = new Set(["stepAfter", "linear", "monotone", "natural", "stepBefore"]);
const QUERY_GROUP_VALUES = new Set(["none", "1s", "5s", "10s", "30s", "1m", "5m", "15m", "1h", "1d"]);
const QUERY_AGG_VALUES = new Set(["count", "sum", "avg", "min", "max", "latest"]);
const QUERY_SELECTION_VALUES = new Set(["all", "last_n"]);
const QUERY_TIME_PRESET_VALUES = new Set(["none", "5m", "15m", "1h", "6h", "24h", "7d", "30d", "custom"]);
const TABLE_COL_VALUES = new Set(["ts", "gateway", "tag", "value"]);
const VALUE_FORMAT_VALUES = new Set(["auto", "int", "2dp", "3dp", "scientific"]);

function clamp(n, min, max) {
  return Math.max(min, Math.min(max, Number(n) || min));
}

function canPlace(candidate, placed) {
  return blockerOf(candidate, placed) === null;
}

// What stops a candidate from going where it is: false when it is outside the
// grid, the first overlapping widget, or null when it fits. canPlace is
// exactly "blockerOf is null"; the scan below also uses the blocker to skip
// every column it still covers (same answer as stepping one column at a
// time, without the cost a 4x finer grid would add).
function blockerOf(candidate, placed) {
  const x1 = candidate.x;
  const y1 = candidate.y;
  const x2 = x1 + candidate.w - 1;
  const y2 = y1 + candidate.h - 1;
  // Columns are hard-bounded; rows extend into the scrolling virtual space
  // so a full first screen can NEVER force an overlap.
  if (x1 < 0 || y1 < 0 || x2 >= DASHBOARD_GRID_COLS || y2 >= DASHBOARD_GRID_VIRTUAL_ROWS) return false;
  for (const p of placed) {
    const px1 = p.x;
    const py1 = p.y;
    const px2 = px1 + p.w - 1;
    const py2 = py1 + p.h - 1;
    const overlap = !(x2 < px1 || x1 > px2 || y2 < py1 || y1 > py2);
    if (overlap) return p;
  }
  return null;
}

function placeAtOrNextFree(widget, preferred, placed) {
  const candidate = {
    ...widget,
    x: clamp(preferred?.x ?? widget.x ?? 0, 0, DASHBOARD_GRID_COLS - widget.w),
    y: clamp(preferred?.y ?? widget.y ?? 0, 0, DASHBOARD_GRID_VIRTUAL_ROWS - widget.h),
  };
  if (canPlace(candidate, placed)) return candidate;
  const free = findFirstFreeSpot({ w: widget.w, h: widget.h }, placed);
  return { ...widget, x: free.x, y: free.y };
}

export function compactWidgets(widgets) {
  const current = normalizeWidgets(widgets);
  const ordered = [...current].sort((a, b) => {
    if (a.y !== b.y) return a.y - b.y;
    if (a.x !== b.x) return a.x - b.x;
    return String(a.id).localeCompare(String(b.id));
  });
  const placed = [];
  for (const item of ordered) {
    const nextPlaced = placeAtOrNextFree({ ...item }, { x: item.x, y: item.y }, placed);
    placed.push(nextPlaced);
  }
  return placed;
}

// Carousel: how long one profile stays on screen. 2026-12-07, requested:
// "the minimum is of 5 sec, the minimum should be anything from 2 s". One
// rule for the stored value, the timer and the field, so they cannot differ.
export const DASHBOARD_CAROUSEL_MIN_S = 2;
export const DASHBOARD_CAROUSEL_MAX_S = 3600;
export function clampCarouselSeconds(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return 30;       // nothing usable: the default
  return Math.max(DASHBOARD_CAROUSEL_MIN_S, Math.min(DASHBOARD_CAROUSEL_MAX_S, n));
}

export function findFirstFreeSpot(widgetSize, placed, startY = 0, startX = 0) {
  const w = clamp(widgetSize?.w ?? 3, 1, DASHBOARD_GRID_COLS);
  const h = clamp(widgetSize?.h ?? 2, 1, DASHBOARD_GRID_ROWS);
  // Scan from startY (0 = top; an item's own row during resize so displaced
  // neighbours push DOWN, never jump upward) past the lowest placed widget —
  // the grid grows vertically, so there is always room further down.
  const lowest = placed.reduce((m, p) => Math.max(m, (p.y || 0) + (p.h || 1)), 0);
  const scanMaxY = Math.min(DASHBOARD_GRID_VIRTUAL_ROWS - h, lowest + h + 4 * GRID_SUBDIV);
  // startX applies to the FIRST row only: "from this cell onward, in reading
  // order". Every caller but the drop passes 0 and scans whole rows as before.
  const firstY = Math.max(0, Math.floor(startY));
  // After the first row, rows step a whole saved cell (GRID_SUBDIV fine
  // rows): a widget the board has to move lands on a cell boundary, never a
  // quarter of the way into one. Only the operator places things finer.
  const nextRow = (y) => (Math.floor(y / GRID_SUBDIV) + 1) * GRID_SUBDIV;
  for (let y = firstY; y <= scanMaxY; y = nextRow(y)) {
    for (let x = (y === firstY ? Math.max(0, Math.floor(startX)) : 0); x <= DASHBOARD_GRID_COLS - w; ) {
      const candidate = { x, y, w, h };
      const blocker = blockerOf(candidate, placed);
      if (blocker === null) return candidate;
      // Every column up to the blocker's right edge overlaps it too.
      x = blocker ? Math.max(x + 1, blocker.x + blocker.w) : x + 1;
    }
  }
  // Absolute fallback: directly BELOW everything at column 0. The old
  // fallback returned {0,0} which STACKED widgets on top of each other at
  // the origin — the "dashboard keeps overlapping" bug.
  return { x: 0, y: Math.min(lowest, DASHBOARD_GRID_VIRTUAL_ROWS - h), w, h };
}

function migrateLegacyWidget(old, placed) {
  const legacyType = String(old?.chart_type || "line") === "bar" ? "bar_chart" : "line_chart";
  const meta = getWidgetMeta(legacyType);
  const pos = findFirstFreeSpot(fineDefaultSize(legacyType), placed);
  return {
    id: String(old?.id || newWidgetId()),
    type: legacyType,
    title: String(old?.title || old?.tag_name || meta.label),
    color: String(old?.color || "#16a34a"),
    x: pos.x,
    y: pos.y,
    w: pos.w,
    h: pos.h,
    config: {
      gateway_id: String(old?.gateway_id || ""),
      tag_name: String(old?.tag_name || ""),
      readings_count: clamp(old?.readings_count ?? 120, 20, 500),
      interpolation: "stepAfter",
      data_source_type: "tag_direct",
      color_mode: "default",
      text: "",
      source_url: "",
      camera_url: "",
      list_limit: 8,
      query_group_interval: "none",
      query_result_aggregation: "count",
      query_row_selection: "all",
      query_row_limit: 200,
      query_rule_logic: "any",
      query_time_filter_preset: "none",
      query_time_filter_from: "",
      query_time_filter_to: "",
      query_table_columns: ["ts", "tag", "value"],
      compute_rules: [],
      pie_show_legend: true,
      pie_show_labels: true,
      pie_show_count: true,
      pie_show_percent: true,
      pie_legend_layout: "side",
      pie_size: 100,
      data_filter: null,
      chart_show_legend: false,
      chart_show_point_labels: false,
      chart_value_format: "auto",
      text_font_scale: 1,
      table_filter_tags: [],
    },
  };
}

export function normalizeWidgets(rawWidgets) {
  const input = Array.isArray(rawWidgets) ? rawWidgets : [];
  const normalized = [];
  for (const raw of input) {
    if (!raw || typeof raw !== "object") continue;
    // Legacy model: { gateway_id, tag_name, chart_type, ... }.
    if (!("type" in raw)) {
      const migrated = migrateLegacyWidget(raw, normalized);
      normalized.push(migrated);
      continue;
    }
    const type = WIDGET_TYPES.some((x) => x.key === raw.type) ? raw.type : "line_chart";
    const meta = getWidgetMeta(type);
    const w = clamp(raw.w ?? meta.defaultSize.w * GRID_SUBDIV, 1, DASHBOARD_GRID_COLS);
    const h = clamp(raw.h ?? meta.defaultSize.h * GRID_SUBDIV, 1, DASHBOARD_GRID_ROWS);
    const x = clamp(raw.x ?? 0, 0, DASHBOARD_GRID_COLS - w);
    const y = clamp(raw.y ?? 0, 0, DASHBOARD_GRID_VIRTUAL_ROWS - h);
    const candidate = { x, y, w, h };
    const pos = canPlace(candidate, normalized) ? candidate : findFirstFreeSpot({ w, h }, normalized);
    normalized.push({
      id: String(raw.id || newWidgetId()),
      type,
      title: String(raw.title || meta.label),
      color: String(raw.color || "#16a34a"),
      x: pos.x,
      y: pos.y,
      w: pos.w,
      h: pos.h,
      config: {
        // CRITICAL: spread the raw config first so any operator-set
        // field that the explicit allowlist below DOESN'T enumerate
        // survives normalization. Without this spread the allowlist
        // below quietly DROPPED y_axis_mode / y_min / y_max /
        // y_tick_step / y_right_* / chart_x_time_format /
        // chart_x_tick_angle / hide_widget_header / multiplier /
        // offset every time the widgets array passed through here —
        // which happens on EVERY load, EVERY save, EVERY drag,
        // EVERY layout reflow, EVERY memoized render. The save
        // path already did the spread; this load/normalize path
        // didn't, which is why the operator's axis settings showed
        // for ~120 ms in the live preview (the debounced apply)
        // then vanished the moment any UI operation re-ran
        // normalizeWidgets. The explicit overrides BELOW the
        // spread still validate, clamp, and default the known
        // fields.
        ...(raw?.config && typeof raw.config === "object" ? raw.config : {}),
        gateway_id: String(raw?.config?.gateway_id || raw?.gateway_id || ""),
        tag_name: String(raw?.config?.tag_name || raw?.tag_name || ""),
        // Aligned with the editor's 5..5000 range — this clamp used to cap
        // at 500 and silently shrank bigger configured windows on every
        // reflow.
        readings_count: clamp(raw?.config?.readings_count ?? raw?.readings_count ?? 120, 5, 5000),
        // 2026-11-02: the allowlist trap - a key missing here is stripped on
        // every reflow. See dashboard_widget_conventions.
        bucket_interval: ["none", "1s", "2s", "5s", "10s", "30s", "1m", "5m", "15m", "1h", "1d", "custom"].includes(String(raw?.config?.bucket_interval || ""))
          ? String(raw?.config?.bucket_interval) : "none",
        bucket_aggregation: ["avg", "min", "max", "last"].includes(String(raw?.config?.bucket_aggregation || ""))
          ? String(raw?.config?.bucket_aggregation) : "avg",
        interpolation: CHART_INTERPOLATION_VALUES.has(String(raw?.config?.interpolation || ""))
          ? String(raw?.config?.interpolation)
          : "stepAfter",
        data_source_type: String(raw?.config?.data_source_type || "tag_direct") === "computed" ? "computed" : "tag_direct",
        color_mode: String(raw?.config?.color_mode || "default") === "custom" ? "custom" : "default",
        text: String(raw?.config?.text || ""),
        source_url: String(raw?.config?.source_url || ""),
        camera_url: String(raw?.config?.camera_url || ""),
        list_limit: clamp(raw?.config?.list_limit ?? 8, 1, 500),
        query_group_interval: QUERY_GROUP_VALUES.has(String(raw?.config?.query_group_interval || ""))
          ? String(raw?.config?.query_group_interval)
          : "none",
        query_result_aggregation: QUERY_AGG_VALUES.has(String(raw?.config?.query_result_aggregation || ""))
          ? String(raw?.config?.query_result_aggregation)
          : "count",
        query_row_selection: QUERY_SELECTION_VALUES.has(String(raw?.config?.query_row_selection || ""))
          ? String(raw?.config?.query_row_selection)
          : "all",
        query_row_limit: clamp(raw?.config?.query_row_limit ?? 200, 10, 5000),
        query_rule_logic: String(raw?.config?.query_rule_logic || "any") === "all" ? "all" : "any",
        query_time_filter_preset: QUERY_TIME_PRESET_VALUES.has(String(raw?.config?.query_time_filter_preset || ""))
          ? String(raw?.config?.query_time_filter_preset)
          : "none",
        query_time_filter_from: String(raw?.config?.query_time_filter_from || ""),
        query_time_filter_to: String(raw?.config?.query_time_filter_to || ""),
        data_filter: cleanDataFilter(raw?.config?.data_filter),
        query_table_columns: Array.isArray(raw?.config?.query_table_columns)
          ? raw.config.query_table_columns.filter((c) => TABLE_COL_VALUES.has(String(c)))
          : ["ts", "tag", "value"],
        compute_rules: Array.isArray(raw?.config?.compute_rules) ? raw.config.compute_rules : [],
        pie_show_legend: raw?.config?.pie_show_legend !== false,
        pie_show_labels: raw?.config?.pie_show_labels !== false,
        pie_show_count: raw?.config?.pie_show_count !== false,
        pie_show_percent: raw?.config?.pie_show_percent !== false,
        pie_legend_layout: String(raw?.config?.pie_legend_layout || "side") === "bottom" ? "bottom" : "side",
        pie_size: Number.isFinite(Number(raw?.config?.pie_size)) && Number(raw?.config?.pie_size) > 0 ? Math.max(40, Math.min(100, Number(raw.config.pie_size))) : 100,
        chart_show_legend: raw?.config?.chart_show_legend === true,
        chart_show_point_labels: raw?.config?.chart_show_point_labels === true,
        chart_value_format: VALUE_FORMAT_VALUES.has(String(raw?.config?.chart_value_format || ""))
          ? String(raw?.config?.chart_value_format)
          : "auto",
        text_font_scale: clamp(raw?.config?.text_font_scale ?? 1, 0.3, 4),
        table_filter_tags: Array.isArray(raw?.config?.table_filter_tags)
          ? raw.config.table_filter_tags.map((t) => String(t || "")).filter(Boolean)
          : [],
        // Advanced table-builder + multi-series chart fields. These were
        // previously dropped here, causing series_extra (and primary unit /
        // axis labels) to vanish on every dashboard reflow / drag / save.
        query_where_conditions: Array.isArray(raw?.config?.query_where_conditions)
          ? raw.config.query_where_conditions
          : [],
        query_advanced_columns: Array.isArray(raw?.config?.query_advanced_columns)
          ? raw.config.query_advanced_columns
          : [],
        series_extra: Array.isArray(raw?.config?.series_extra)
          ? raw.config.series_extra
              .filter((s) => s && typeof s === "object")
              .map((s) => ({
                id: String(s.id || ""),
                gateway_id: String(s.gateway_id || ""),
                tag_name: String(s.tag_name || ""),
                label: String(s.label || ""),
                color: String(s.color || ""),
                axis: normSeriesAxis4(s.axis),
                chart_type: String(s.chart_type || ""),
                unit: String(s.unit || ""),
                suffix: String(s.suffix || ""),
                multiplier: Number(s.multiplier ?? 1) || 1,
                offset: Number(s.offset ?? 0) || 0,
                limit_value: s.limit_value === undefined || s.limit_value === null ? "" : String(s.limit_value),
                // Per-lane Y bounds (Stacked Trend) — normalization runs on
                // EVERY load/drag/reflow and used to strip these.
                y_min: s.y_min === undefined || s.y_min === null ? "" : String(s.y_min),
                y_max: s.y_max === undefined || s.y_max === null ? "" : String(s.y_max),
                y_tick_step: s.y_tick_step === undefined || s.y_tick_step === null ? "" : String(s.y_tick_step),
                y_decimals: s.y_decimals === undefined || s.y_decimals === null ? "" : String(s.y_decimals),
                value_format: ["auto", "int", "2dp", "3dp", "scientific"].includes(String(s.value_format || ""))
                  ? String(s.value_format) : "",
                value_decimals: s.value_decimals === undefined || s.value_decimals === null ? "" : String(s.value_decimals),
                text_scale: s.text_scale === undefined || s.text_scale === null ? "" : String(s.text_scale),
                line_width: clamp(s.line_width ?? 2, 1, 8),
                line_dot: ["none", "small", "medium", "large"].includes(String(s.line_dot || ""))
                  ? String(s.line_dot)
                  : "none",
                bar_width: clamp(s.bar_width ?? 0, 0, 120),
                bar_pattern: ["solid", "stripes-diag", "stripes-vert", "dots"].includes(String(s.bar_pattern || ""))
                  ? String(s.bar_pattern)
                  : "solid",
                limit_dash: ["dashed", "solid", "dotted"].includes(String(s.limit_dash || ""))
                  ? String(s.limit_dash)
                  : "dashed",
                // 2026-10-30, reported: "when the app is restarted the
                // configurations of dashboard and charts including the
                // interpolation are being lost".
                //
                // This list is the allowlist trap the comment above warns
                // about, and interpolation was the one field missing from
                // it. The editor offers a per-series line shape and keeps
                // it on save, but normalizeWidgets runs on EVERY load, drag
                // and reflow - and silently dropped it every time, so the
                // chart redrew with the widget default. Found by diffing
                // the editor's own allowlist against this mapping; it was
                // the only field that differed.
                //
                // "" means inherit the widget's setting, which is why the
                // empty string is a legal value here and the default.
                interpolation: ["linear", "monotone", "natural", "step",
                                "stepBefore", "stepAfter"]
                  .includes(String(s.interpolation || ""))
                  ? String(s.interpolation)
                  : "",
              }))
          : [],
        primary_unit: String(raw?.config?.primary_unit || ""),
        primary_suffix: String(raw?.config?.primary_suffix || ""),
        y_axis_label: String(raw?.config?.y_axis_label || ""),
        y_axis_right_label: String(raw?.config?.y_axis_right_label || ""),
        chart_line_width: clamp(raw?.config?.chart_line_width ?? 2, 1, 8),
        chart_line_dot: ["none", "small", "medium", "large"].includes(String(raw?.config?.chart_line_dot || ""))
          ? String(raw?.config?.chart_line_dot)
          : "none",
        chart_bar_opacity: clamp(raw?.config?.chart_bar_opacity ?? 100, 10, 100),
        chart_bar_pattern: ["solid", "stripes-diag", "stripes-vert", "dots"].includes(String(raw?.config?.chart_bar_pattern || ""))
          ? String(raw?.config?.chart_bar_pattern)
          : "solid",
        chart_bar_width: clamp(raw?.config?.chart_bar_width ?? 0, 0, 120),
        meter_show_legend: raw?.config?.meter_show_legend !== false,
        meter_legend_layout: String(raw?.config?.meter_legend_layout || "side") === "bottom" ? "bottom" : "side",
      },
    });
  }
  return normalized;
}

export function swapWidgetPositions(widgets, draggedId, targetId) {
  if (!draggedId || !targetId || draggedId === targetId) return widgets;
  const next = [...widgets];
  const a = next.find((w) => w.id === draggedId);
  const b = next.find((w) => w.id === targetId);
  if (!a || !b) return widgets;
  const ax = a.x;
  const ay = a.y;
  a.x = b.x;
  a.y = b.y;
  b.x = ax;
  b.y = ay;
  return next;
}

export function reflowWidgetsForMove(widgets, draggedId, targetId) {
  if (!draggedId || !targetId || draggedId === targetId) return widgets;
  const current = normalizeWidgets(widgets);
  const dragged = current.find((w) => w.id === draggedId);
  const target = current.find((w) => w.id === targetId);
  if (!dragged || !target) return current;

  const placed = [];
  const draggedPlaced = placeAtOrNextFree(
    { ...dragged },
    { x: target.x, y: target.y },
    placed
  );
  placed.push(draggedPlaced);

  for (const item of current) {
    if (item.id === draggedId) continue;
    const preferred = item.id === targetId ? { x: dragged.x, y: dragged.y } : { x: item.x, y: item.y };
    const nextPlaced = placeAtOrNextFree({ ...item }, preferred, placed);
    placed.push(nextPlaced);
  }

  return compactWidgets(placed);
}

export function reflowWidgetsForMoveToPoint(widgets, draggedId, targetX, targetY) {
  if (!draggedId) return normalizeWidgets(widgets);
  const current = normalizeWidgets(widgets);
  const dragged = current.find((w) => w.id === draggedId);
  if (!dragged) return current;

  const placed = [];
  const draggedPlaced = placeAtOrNextFree(
    { ...dragged },
    { x: clamp(targetX, 0, DASHBOARD_GRID_COLS - dragged.w), y: clamp(targetY, 0, DASHBOARD_GRID_ROWS - dragged.h) },
    placed
  );
  placed.push(draggedPlaced);

  // 2026-10-30, reported: "when we are automatically rearranging the widgets
  // it goes totally wrong, messing with what was already in place and really
  // hard to make it organized again."
  //
  // This is why. Every OTHER widget was re-placed with placeAtOrNextFree,
  // whose fallback is findFirstFreeSpot scanning from the TOP of the grid.
  // So a widget the drop happened to displace did not step aside - it flew
  // to whatever hole existed anywhere above, and the widgets displaced by
  // THAT moved too. One drop could rewrite the whole board.
  //
  // reflowWidgetsForResize already learned this: "colliding neighbours are
  // PUSHED DOWN ... the previous version relocated widgets UPWARD". The move
  // path never got the same treatment. It does now:
  //
  //   * neighbours are considered in READING ORDER (top to bottom, then left
  //     to right), so the result is the same every time;
  //   * a neighbour that still fits where it is does not move at all;
  //   * one that does not is searched for from ITS OWN ROW downward, so it
  //     steps out of the way instead of jumping to the top of the board.
  const others = current
    .filter((w) => w.id !== draggedId)
    .sort((a, b) => (a.y !== b.y ? a.y - b.y : (a.x !== b.x ? a.x - b.x
                                                : String(a.id).localeCompare(String(b.id)))));

  // TWO PASSES, and the order is the whole point.
  //
  // 2026-10-30, reported: "I have 6 widgets on the first row completing the
  // full width and two in the second row ... now I am adding and arranging
  // widgets in the third row and it is moving components from the first two
  // rows." Reproduced in test_dashboard_layout.mjs: a drop onto row 1 moved
  // all EIGHT settled widgets.
  //
  // The single pass was the cause. It walked the widgets in order and placed
  // each one against only those handled SO FAR - so a widget the drop pushed
  // aside could be dropped onto a cell that a later, perfectly settled widget
  // still owned. That widget then had to move too, onto someone else, and the
  // board unravelled one widget at a time.
  //
  // Pass 1 reserves every widget that does NOT collide with the drop. They
  // are staying, so their cells are spoken for before anything is relocated.
  // Pass 2 then has the truth to work with, and only the genuinely displaced
  // widgets move.
  //
  // 2026-12-07, reported: "when adding a new widget and drag and drop it to
  // the top or top right the existing widgets should be arranged without
  // losing the order, to the right then down, never lose the order."
  //
  // The two passes kept settled widgets still, and that is what lost the
  // order: a widget pushed off a full row could not step right (its
  // neighbour was reserved), so it jumped PAST its neighbours to the first
  // hole further down - a b c d became b c d ... a. Measured in
  // test_dashboard_layout.mjs: a drop on the first cell of a full row sent
  // the first widget behind the three that used to follow it.
  //
  // One pass again, in reading order, with the rule that makes it safe:
  //   * a widget that still fits where it is, and is not overtaken, stays -
  //     so a drop on row 3 still cannot touch rows 1 and 2;
  //   * a pushed widget is searched for from ITS OWN cell onward (right,
  //     then the start of the next row) and never before the widget pushed
  //     just ahead of it;
  //   * whoever it lands on is pushed the same way in turn. The push runs
  //     only as far as it has to and nobody changes places.
  const after = (y, x, mark) => !mark || y > mark.y || (y === mark.y && x > mark.x);
  let mark = null;                     // where the last pushed widget landed
  for (const item of others) {
    if (after(item.y, item.x, mark) && canPlace(item, placed)) {
      placed.push({ ...item });        // stays exactly where it was
      continue;
    }
    const from = after(item.y, item.x, mark) ? { y: item.y, x: item.x } : mark;
    const free = findFirstFreeSpot({ w: item.w, h: item.h }, placed, from.y, from.x);
    mark = { y: free.y, x: free.x };
    placed.push({ ...item, x: free.x, y: free.y });
  }
  return placed;
}

//: An explicit, predictable tidy: everything packed in reading order, left to
//: right and top to bottom, with no holes. 2026-10-30, requested: "check if
//: is better trying to align from left to right from top to bottom".
//:
//: It is - but only when the operator ASKS for it. Doing this on every drop
//: is what made the board feel like it had a mind of its own, so this is a
//: button, not a side effect. Widget sizes are preserved; only positions
//: change, and the order follows where things already were.
export function packWidgetsReadingOrder(widgets) {
  const current = normalizeWidgets(widgets);
  const ordered = [...current].sort((a, b) => {
    if (a.y !== b.y) return a.y - b.y;
    if (a.x !== b.x) return a.x - b.x;
    return String(a.id).localeCompare(String(b.id));
  });
  const placed = [];
  for (const item of ordered) {
    const free = findFirstFreeSpot({ w: item.w, h: item.h }, placed, 0);
    placed.push({ ...item, x: free.x, y: free.y });
  }
  return placed;
}

//: Where a drop would actually land, without changing anything. The canvas
//: draws this as a placeholder so the operator can see the result BEFORE
//: letting go - requested 2026-10-30: "when we drag it shows a preview of
//: what would happen".
export function previewDropRect(widgets, draggedId, targetX, targetY) {
  const current = normalizeWidgets(widgets);
  const dragged = current.find((w) => w.id === draggedId);
  if (!dragged) return null;
  // The dragged widget is placed FIRST by reflowWidgetsForMoveToPoint, into
  // an empty board - so it always takes the cell it was dropped on, and the
  // others move around it. The preview must say the same thing.
  //
  // The first version asked placeAtOrNextFree against the other widgets,
  // which meant that dropping ONTO a neighbour previewed some far-away free
  // hole while the real drop landed under the cursor. Caught by
  // test_dashboard_layout.mjs: "preview 0,0 vs real 3,2". A preview that
  // disagrees with the drop is worse than no preview at all.
  return {
    x: clamp(targetX, 0, DASHBOARD_GRID_COLS - dragged.w),
    y: clamp(targetY, 0, DASHBOARD_GRID_VIRTUAL_ROWS - dragged.h),
    w: dragged.w,
    h: dragged.h,
  };
}

export function reflowWidgetsForResize(widgets, resizedId, nextW, nextH) {
  // 2026-07-28 (operator): resizing must feel like every professional grid —
  // the widget GROWS DOWN/RIGHT from its own anchored corner and colliding
  // neighbours are PUSHED DOWN. The previous version ran the result through
  // compaction with a top-down free-spot search, which relocated widgets
  // UPWARD mid-drag ("growing to the top").
  if (!resizedId) return normalizeWidgets(widgets);
  const current = normalizeWidgets(widgets);
  const resized = current.find((w) => w.id === resizedId);
  if (!resized) return current;

  const patched = {
    ...resized,
    w: clamp(nextW, 1, DASHBOARD_GRID_COLS),
    h: clamp(nextH, 1, DASHBOARD_GRID_ROWS),
  };
  // Anchor: keep the widget's own x/y. Only the column edge can force a
  // shift; rows extend into the virtual space so y never has to move.
  patched.x = clamp(patched.x, 0, DASHBOARD_GRID_COLS - patched.w);
  patched.y = clamp(patched.y, 0, DASHBOARD_GRID_VIRTUAL_ROWS - patched.h);

  const placed = [patched];
  // Neighbours in reading order; anyone the grown widget now overlaps is
  // re-placed scanning DOWN from their own row — push-down, never upward.
  const others = current
    .filter((w) => w.id !== resizedId)
    .sort((a, b) => (a.y !== b.y ? a.y - b.y : a.x - b.x));
  // Reserve the widgets that are staying BEFORE relocating any, for the same
  // reason as reflowWidgetsForMoveToPoint: deciding against a half-built
  // board lets a pushed widget land on a cell a settled one still owns, and
  // the displacement spreads from there. Measured on the operator's board, a
  // single drop moved all eight widgets of two finished rows.
  const resizeMovers = [];
  for (const item of others) {
    if (canPlace(item, placed)) {
      placed.push(item);              // untouched by the resize
    } else {
      resizeMovers.push(item);
    }
  }
  for (const item of resizeMovers) {
    // TRUE push-down: first try the widget's OWN column, sliding down row
    // by row (keeps the visual rhythm); only if the column is blocked all
    // the way down fall back to the general scan from its row.
    let spot = null;
    for (let y = item.y; y <= DASHBOARD_GRID_VIRTUAL_ROWS - item.h; y += 1) {
      const candidate = { x: item.x, y, w: item.w, h: item.h };
      if (canPlace(candidate, placed)) { spot = candidate; break; }
    }
    if (!spot) spot = findFirstFreeSpot({ w: item.w, h: item.h }, placed, item.y);
    placed.push({ ...item, x: spot.x, y: spot.y });
  }
  return placed;
}
