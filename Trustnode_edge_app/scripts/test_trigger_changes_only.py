# -*- coding: utf-8 -*-
"""A trigger chart finds the SAME run from the changes-only read as from raw.

2026-12-10, measured on a customer-shaped store: each trigger chart read the
newest 5 000 raw readings of its trigger tag (1.66 MB of JSON) on every
profile switch, only to see where the value changed. The range route now
takes `changes_only=1` and returns each series' first row, every row whose
value or text differs from the one before it, and its newest row.

This drives the chart's own reducer (applyTriggerRows, bundled from
DashboardWidgets.jsx) over the raw rows and over the changes-only rows of a
real (throwaway) store, for every operator the editor offers, numbers and
text, "runs until the next start" and "ends when the condition goes away",
two gateways with the same tag, and a run longer than the read reaches.
Every window and the reducer's whole state must be identical.

    python scripts/test_trigger_changes_only.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "backend"))
_TMP = tempfile.mkdtemp(prefix="tn-trigchg-")
os.environ.update(TRUSTNODE_SKIP_DOTENV="1", TRUSTNODE_DATA_DIR=_TMP,
                  TRUSTNODE_APP_STORE_PATH=os.path.join(_TMP, "s.db"),
                  TRUSTNODE_BOOT_INTEGRITY_CHECK="never", TRUSTNODE_TENANT_ID="tenant-cust-tc")

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-70s %s%s" % (name, "PASS" if ok else "FAIL", ("  - " + str(detail)[:300]) if (not ok and detail) else ""))


NODE_DRIVER = r"""
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
const [SRC, IN] = process.argv.slice(2);
const toUrl = (p) => "file:///" + p.replace(/\\/g, "/");
const esbuild = await import(toUrl(path.join(SRC, "..", "node_modules", "esbuild", "lib", "main.js")));
const out = path.join(os.tmpdir(), `tn_trigchg_${process.pid}.mjs`);
await esbuild.build({
  stdin: { contents: `export { applyTriggerRows, SAME_TAG_STOP } from ${JSON.stringify(path.join(SRC, "components", "Dashboard", "DashboardWidgets.jsx").replace(/\\/g, "/"))};`,
           resolveDir: SRC, loader: "js" },
  bundle: true, format: "esm", platform: "node", outfile: out,
  loader: { ".js": "jsx", ".jsx": "jsx", ".css": "empty", ".png": "empty", ".svg": "empty" },
  define: { "import.meta.env": "{}" }, logLevel: "silent",
});
const { applyTriggerRows, SAME_TAG_STOP } = await import(toUrl(out));
const cases = JSON.parse(fs.readFileSync(IN, "utf8"));
const results = [];
for (const c of cases) {
  const cfg = { ...c.cfg, stopTag: c.cfg.stopTag === "__SAME__" ? SAME_TAG_STOP : c.cfg.stopTag };
  const run = (rows) => {
    const ref = { current: null };
    let win = { start: 0, end: 0 };
    applyTriggerRows(rows, cfg, ref, (w) => { win = w; });
    // and then the live rows that follow, as the chart does
    applyTriggerRows(c.live, cfg, ref, (w) => { win = w; });
    return { win, state: ref.current };
  };
  results.push({ name: c.name, raw: run(c.raw), changes: run(c.changes) });
}
fs.writeFileSync(IN + ".out", JSON.stringify(results));
// a module of the bundle starts a timer at import; nothing else is pending
process.exit(0);
"""


def main() -> int:
    print("trigger charts: the changes-only read gives the same run as raw")
    from app.state import app_store
    from app.tenant import set_current_tenant
    from app.routers.app_store import get_historian_range
    set_current_tenant("tenant-cust-tc")
    check("the test runs on its own store", os.path.abspath(app_store._db_path).startswith(os.path.abspath(_TMP)))

    base = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None) - timedelta(hours=1, minutes=10)
    rows = []

    def add(t, gw, tag, value, text=None):
        ts = (base + timedelta(milliseconds=500 * t)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        r = {"ts_utc": ts, "gateway_id": gw, "tag_name": tag, "value": value, "quality": 192, "quality_label": "GOOD"}
        if text is not None:
            r["value_text"] = text
        rows.append(r)

    N = 8000                                     # 66 min at 0.5 s: more than one 5 000-row read
    for t in range(N):
        # a run that starts before the read reaches, then two short runs
        run = (t < 3500) or (4200 <= t < 4600) or (5000 <= t < 7990)
        add(t, "gw-a", "Running", 1.0 if run else 0.0)
        add(t, "gw-b", "Running", 0.0 if run else 1.0)        # same tag, other gateway, inverted
        speed = 20 + (t // 300) * 7 % 90                       # a stepped analog for > / <=
        add(t, "gw-a", "Speed", float(speed))
        state = "RUNNING" if (t // 700) % 3 == 0 else ("Idle" if (t // 700) % 3 == 1 else "fault ")
        add(t, "gw-a", "State", None, state)
        if t % 400 == 399:
            add(t, "gw-a", "Stop", 1.0)
        elif t % 400 == 0:
            add(t, "gw-a", "Stop", 0.0)
    for i in range(0, len(rows), 20000):
        app_store.append_historian_rows(rows[i:i + 20000])

    def read(gw, tag, changes):
        out = get_historian_range(None, limit=5000, gateway=gw, tag=tag, changes_only="1" if changes else "")
        return out["rows"]

    raw = read("gw-a", "Running", False)
    chg = read("gw-a", "Running", True)
    check("raw read is the newest 5 000 rows", len(raw) == 5000, len(raw))
    check("the changes-only read is a small fraction of it", 0 < len(chg) <= 12, len(chg))
    raw_bytes, chg_bytes = len(json.dumps(raw)), len(json.dumps(chg))
    check("and a small fraction of the bytes", chg_bytes * 100 < raw_bytes, f"{chg_bytes} of {raw_bytes}")
    check("rows keep the raw rows' fields and order",
          all(r in raw for r in chg) and [raw.index(r) for r in chg] == sorted(raw.index(r) for r in chg))
    check("without the flag the route is unchanged", read("gw-a", "Running", False) == raw)

    live_t = N
    def live(gw, tag, value, text=None):
        ts = (base + timedelta(milliseconds=500 * live_t)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        return {"ts": ts, "gateway_id": gw, "tag": tag, "value": value, "value_text": text}

    cases = []
    combos = [
        ("Running == 1, runs until next start", "gw-a", "Running", {"op": "==", "value": "1", "stopTag": ""}),
        ("Running == 1, ends when it goes away", "gw-a", "Running", {"op": "==", "value": "1", "stopTag": "__SAME__"}),
        ("Running != 0, ends when it goes away", "gw-a", "Running", {"op": "!=", "value": "0", "stopTag": "__SAME__"}),
        ("other gateway, same tag name", "gw-b", "Running", {"op": "==", "value": "1", "stopTag": "__SAME__"}),
        ("Speed > 60", "gw-a", "Speed", {"op": ">", "value": "60", "stopTag": "__SAME__"}),
        ("Speed <= 40", "gw-a", "Speed", {"op": "<=", "value": "40", "stopTag": ""}),
        ("State == running (text, any case)", "gw-a", "State", {"op": "==", "value": "running", "stopTag": "__SAME__"}),
        ("State != idle (text)", "gw-a", "State", {"op": "!=", "value": "Idle", "stopTag": "__SAME__"}),
        ("State == fault (text with a trailing space)", "gw-a", "State", {"op": "==", "value": "fault", "stopTag": ""}),
    ]
    for name, gw, tag, extra in combos:
        cfg = {"tag": tag, "gatewayId": gw, **extra}
        last_val = read(gw, tag, False)[0]
        cases.append({"name": name, "cfg": cfg, "raw": read(gw, tag, False), "changes": read(gw, tag, True),
                      "live": [live(gw, tag, last_val.get("value"), last_val.get("value_text"))]})
    # A separate stop tag stays RAW (its first matching row after the start
    # closes the window, repeats included); only the start tag is compressed.
    stop_raw = read("gw-a", "Stop", False)
    cases.append({"name": "Running == 1 with a separate Stop tag (raw)", "cfg": {
        "tag": "Running", "gatewayId": "gw-a", "op": "==", "value": "1", "stopTag": "Stop", "stopOp": "==", "stopValue": "1"},
        "raw": read("gw-a", "Running", False) + stop_raw, "changes": read("gw-a", "Running", True) + stop_raw,
        "live": [live("gw-a", "Running", 0.0)]})

    # The chart asks for it: the START tag changes-only, a stop tag raw,
    # and the page's fetcher hands the flag to the API.
    src = lambda *p: open(os.path.join(ROOT, "frontend", "src", *p), encoding="utf-8").read()  # noqa: E731
    w, app, api = src("components", "Dashboard", "DashboardWidgets.jsx"), src("App.jsx"), src("api.js")
    check("the trigger chart asks changes-only for the start tag only", "changesOnly: t === trigCfg.tag," in w)
    check("the dashboard's row fetcher passes the flag on",
          'changesOnly = false }) => {' in app and "dataFilter, changesOnly," in app)
    check("the range request sends it", 'params.set("changes_only", "1")' in api)

    inp = os.path.join(_TMP, "cases.json")
    with open(inp, "w", encoding="utf-8") as fh:
        json.dump(cases, fh)
    drv = os.path.join(_TMP, "drive.mjs")
    with open(drv, "w", encoding="utf-8") as fh:
        fh.write(NODE_DRIVER)
    p = subprocess.run(["node", drv, os.path.join(ROOT, "frontend", "src"), inp], capture_output=True, text=True, timeout=180)
    check("the chart's reducer ran", p.returncode == 0 and os.path.exists(inp + ".out"), (p.stderr or p.stdout)[-400:])
    if p.returncode == 0:
        with open(inp + ".out", encoding="utf-8") as fh:
            results = json.load(fh)
        some_window = False
        for r in results:
            some_window |= bool(r["raw"]["win"]["start"])
            check(f"  {r['name']}: same window and state", r["raw"] == r["changes"],
                  f"raw {r['raw']} vs changes {r['changes']}")
        check("the cases really open windows", some_window)
    print()
    print("RESULT: %s" % ("PASS" if not FAIL else "FAIL - " + ", ".join(FAIL)))
    return 0 if not FAIL else 2


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print("  the test itself failed: %r" % (exc,))
        print("\nRESULT: FAIL")
        code = 2
    sys.exit(code)
