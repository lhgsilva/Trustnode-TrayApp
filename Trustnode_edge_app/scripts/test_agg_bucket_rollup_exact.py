# -*- coding: utf-8 -*-
"""A whole-minute "aggregate every N s" bucket from the minute rollup is
EXACTLY the raw grouping.

2026-12-10, measured: dashboard charts with "aggregate every N s" grouped RAW
readings in SQL, so their cost grew with every reading in the window (four
such charts took 4.5-6.4 s each on the dev edge). Buckets that are whole
minutes now come from historian_rollup (n, sum, min, max, last per minute),
with the window's partial edge minutes and the not-yet-rolled tail read raw.
Every bucket must equal the raw path: count, sum, avg, min, max, last.
Runs on a throwaway store.

    python scripts/test_agg_bucket_rollup_exact.py
"""
from __future__ import annotations

import math
import os
import random
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

_TMP = tempfile.mkdtemp(prefix="tn_aggroll_")
os.environ["TRUSTNODE_APP_STORE_PATH"] = os.path.join(_TMP, "trustnode_app_store.db")
os.environ["TRUSTNODE_DATA_DIR"] = _TMP
os.environ["TRUSTNODE_SKIP_DOTENV"] = "1"
os.environ["TRUSTNODE_BOOT_INTEGRITY_CHECK"] = "never"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-70s %s%s" % (name, "PASS" if ok else "FAIL", ("  - " + str(detail)[:240]) if (not ok and detail) else ""))


def main() -> int:
    print("whole-minute aggregate buckets from the rollup equal the raw grouping")
    from app.state import app_store
    from app.tenant import set_current_tenant
    set_current_tenant("default")
    check("the test runs on its own store", os.path.abspath(app_store._db_path).startswith(os.path.abspath(_TMP)))
    rnd = random.Random(3)
    base = (datetime.now(timezone.utc) - timedelta(hours=3, minutes=7)).replace(microsecond=0, tzinfo=None)
    rows = []
    for i in range(3 * 3600 * 2):                       # 3 h at 0.5 s
        t = base + timedelta(milliseconds=500 * i)
        if 4000 <= i < 4300:                            # a 150 s hole
            continue
        v = round(40 + 25 * math.sin(i / 300.0) + rnd.uniform(-2, 2), 3)
        rows.append(dict(ts_utc=t.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], gateway_id="gw", gateway_name="GW",
                         device_name="d", plc_ip="1", database_name="db", tag_name="P", value=v,
                         quality=192, quality_label="GOOD", source="t"))
    for i in range(0, len(rows), 20000):
        app_store.append_historian_rows(rows[i:i + 20000])
    from app.routers.retention import _engine
    eng = _engine()
    for _ in range(50):
        if not eng.rollup_once(reason="test"):
            break
    import sqlite3
    c = sqlite3.connect(app_store._db_path)
    rolled = c.execute("SELECT COUNT(*), MAX(bucket_ms) FROM historian_rollup WHERE resolution_s=60 AND tag_name='P'").fetchone()
    c.close()
    check("the fixture is rolled up", rolled[0] > 100, rolled)

    end = base + timedelta(hours=3)
    fmt = lambda d: d.strftime("%Y-%m-%d %H:%M:%S")      # noqa: E731
    windows = [
        ("aligned 2 h, closed", fmt(base + timedelta(minutes=30)), fmt(base + timedelta(minutes=150))),
        ("misaligned start and end", fmt(base + timedelta(minutes=17, seconds=23)), fmt(base + timedelta(minutes=131, seconds=41))),
        ("open end (rollup + raw tail)", fmt(base + timedelta(minutes=45, seconds=7)), ""),
        ("across the hole", fmt(base + timedelta(minutes=30)), fmt(base + timedelta(minutes=40))),
    ]
    used_rollup = 0
    for label, f, t in windows:
        for n in (60, 120, 300, 600):
            raw = app_store.bucket_series_rows(from_utc=f, to_utc=t, gateway="gw", tag="P", bucket_seconds=n, _raw_only=True)
            got = app_store.bucket_series_rows(from_utc=f, to_utc=t, gateway="gw", tag="P", bucket_seconds=n)
            via = app_store._bucket_series_from_rollup(f, t, "gw", "P", n, 200000)
            used_rollup += via is not None
            ok = len(raw) == len(got) and all(
                a["ts"] == b["ts"] and a["sample_count"] == b["sample_count"]
                and abs(a["value_sum"] - b["value_sum"]) < 1e-6 and abs(a["value"] - b["value"]) < 1e-9
                and a["value_min"] == b["value_min"] and a["value_max"] == b["value_max"]
                and a["value_last"] == b["value_last"] for a, b in zip(raw, got))
            diff = next(((a, b) for a, b in zip(raw, got) if a != b), None)
            check(f"  {label}, every {n // 60} min: identical buckets", ok,
                  f"{len(raw)} raw vs {len(got)}; first diff {diff}")
    check("the rollup path was actually used", used_rollup >= 12, used_rollup)
    # 2026-12-11: raw and rollup agreed with EACH OTHER and were both wrong -
    # "last" was ordered by the second, then by the value's text. Compare with
    # the truth: the reading with the greatest timestamp in the bucket.
    def ep(t):
        return datetime.strptime(t, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp()
    f, t = windows[0][1], windows[0][2]
    for n in (60, 300):
        truth = {}
        for r in rows:
            e = ep(r["ts_utc"])
            if fmt(datetime.fromtimestamp(e, timezone.utc)) < f or r["ts_utc"][:19] > t:
                continue
            b = int(e // n * n)
            if b not in truth or e >= truth[b][0]:
                truth[b] = (e, r["value"])
        for label, raw_only in (("raw", True), ("rollup", False)):
            got = app_store.bucket_series_rows(from_utc=f, to_utc=t, gateway="gw", tag="P", bucket_seconds=n, _raw_only=raw_only)
            wrong = [(g["ts"], g["value_last"], truth.get(int(ep(g["ts"] + ".000")), (0, None))[1]) for g in got
                     if abs(float(g["value_last"]) - float(truth.get(int(ep(g["ts"] + ".000")), (0, 1e18))[1])) > 1e-6]
            check(f"  every {n // 60} min, {label}: 'last' is the LATEST reading of the bucket", not wrong,
                  f"{len(wrong)} of {len(got)} wrong, e.g. {wrong[:2]}")
    raw = app_store.bucket_series_rows(from_utc=windows[0][1], to_utc=windows[0][2], gateway="gw", tag="P", bucket_seconds=30, _raw_only=True)
    got = app_store.bucket_series_rows(from_utc=windows[0][1], to_utc=windows[0][2], gateway="gw", tag="P", bucket_seconds=30)
    check("a bucket that is not whole minutes stays on the raw path, unchanged", raw == got)
    check("a window older than the rollup falls back to raw",
          app_store._bucket_series_from_rollup(fmt(base - timedelta(days=30)), "", "gw", "P", 60, 1000) is None)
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
