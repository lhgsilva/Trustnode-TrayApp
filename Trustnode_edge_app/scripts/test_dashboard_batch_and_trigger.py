# -*- coding: utf-8 -*-
"""One request for a whole dashboard profile, and a trigger start that does
not read 20,000 rows - with the same answers as before.

2026-12-10, measured on a customer-shaped store: a dashboard profile switch
sent 70 requests (27 MB) through the page's 4-at-a-time gate and the trigger
charts drew last, after 5.5-5.7 s on a fast PC; /historian/trigger-window
read and sorted 20,000 readings per call (2.2 s avg). Now:
  * POST /historian/batch runs each item through the SAME route function as
    the single GET, with the caller's request - every answer must be equal;
  * the trigger start is found newest-first in chunks and stops at the first
    false reading; it must equal the old rule (last rising edge among the
    newest `lookback` readings, a longer run starting at its oldest reading)
    for every pattern.
Runs on a throwaway store; nothing is contacted.

    python scripts/test_dashboard_batch_and_trigger.py
"""
from __future__ import annotations

import os
import random
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

_TMP = tempfile.mkdtemp(prefix="tn_dashbatch_")
os.environ["TRUSTNODE_APP_STORE_PATH"] = os.path.join(_TMP, "trustnode_app_store.db")
os.environ["TRUSTNODE_DATA_DIR"] = _TMP
os.environ["TRUSTNODE_SKIP_DOTENV"] = "1"
os.environ["TRUSTNODE_BOOT_INTEGRITY_CHECK"] = "never"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-72s %s%s" % (name, "PASS" if ok else "FAIL",
                            ("  - " + str(detail)[:220]) if (not ok and detail) else ""))


def main() -> int:
    print("dashboard batch + trigger start")
    from app.state import app_store
    from app.tenant import set_current_tenant
    from app.routers import app_store as r
    set_current_tenant("default")
    check("the test runs on its own store", os.path.abspath(app_store._db_path).startswith(os.path.abspath(_TMP)))

    base = datetime(2026, 12, 10, 6, 0, 0, tzinfo=timezone.utc)
    patterns = {}
    rnd = random.Random(7)
    # name -> list of values, oldest first
    patterns["run crosses a 2000-row chunk"] = [0] * 25000 + [1] * 3100
    patterns["run longer than the lookback"] = [0] * 2000 + [1] * 23000
    patterns["all true"] = [1] * 5000
    patterns["all false"] = [0] * 5000
    patterns["ended run then false"] = [0] * 3000 + [1] * 800 + [0] * 1500
    patterns["random runs"] = [1 if (i // rnd.randint(50, 900)) % 2 else 0 for i in range(26000)]
    patterns["text values"] = ["IDLE"] * 4000 + ["RUNNING"] * 2500
    rows = []
    for gi, (name, vals) in enumerate(patterns.items()):
        for i, v in enumerate(vals):
            ts = (base + timedelta(seconds=i)).strftime("%Y-%m-%d %H:%M:%S.000")
            row = dict(ts_utc=ts, gateway_id=f"gw{gi}", gateway_name=f"GW{gi}", device_name="d", plc_ip="1",
                       database_name="db", tag_name="Run", quality=192, quality_label="GOOD", source="t")
            if isinstance(v, str):
                row.update(value=None, value_text=v)
            else:
                row.update(value=float(v))
            rows.append(row)
    for i in range(0, len(rows), 20000):
        app_store.append_historian_rows(rows[i:i + 20000])

    def old_rule(vals, want, lookback=20000):
        newest = vals[-lookback:]
        offset = len(vals) - len(newest)
        start, prev = "", False
        for i, v in enumerate(newest):
            now_true = (str(v).strip().lower() == str(want).strip().lower()) if isinstance(v, str) else (float(v) == float(want))
            if now_true and not prev:
                start = (base + timedelta(seconds=offset + i)).strftime("%Y-%m-%d %H:%M:%S.000")
            prev = now_true
        return start

    req = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"), url=SimpleNamespace(path="/"),
                          query_params={}, cookies={}, scope={})
    print("\nthe trigger start equals the old rule")
    for gi, (name, vals) in enumerate(patterns.items()):
        want = "RUNNING" if name == "text values" else "1"
        r._TRIGGER_WINDOW_CACHE.clear()
        got = r.get_historian_trigger_window(req, gateway=f"gw{gi}", tag="Run", operator="==", value=want)
        exp = old_rule(vals, want)
        check(f"  {name}", str(got.get("from_utc") or "")[:19] == exp[:19], f"got {got.get('from_utc')!r} want {exp!r}")

    print("\nthe batch answers exactly what the single requests answer")
    reqs = [
        {"id": "a", "path": "range", "params": {"gateway": "gw0", "tag": "Run", "limit": "300", "offset": "0"}},
        {"id": "b", "path": "agg", "params": {"gateway": "gw1", "tag": "Run", "bucket": "minute", "bucket_seconds": "60", "limit": "500"}},
        {"id": "c", "path": "trigger-window", "params": {"gateway": "gw4", "tag": "Run", "operator": "==", "value": "1"}},
        {"id": "d", "path": "stats", "params": {"gateway": "gw2", "tag": "Run"}},
        {"id": "e", "path": "nope", "params": {}},
    ]
    r._TRIGGER_WINDOW_CACHE.clear()
    out = r.historian_batch(req, {"requests": reqs})["results"]
    r._TRIGGER_WINDOW_CACHE.clear()
    single = {
        "a": r.get_historian_range(req, gateway="gw0", tag="Run", limit=300, offset=0),
        "b": r.get_historian_agg(req, gateway="gw1", tag="Run", bucket="minute", bucket_seconds=60, limit=500),
        "c": r.get_historian_trigger_window(req, gateway="gw4", tag="Run", operator="==", value="1"),
        "d": r.get_historian_stats(req, gateway="gw2", tag="Run"),
    }
    for k in ("a", "b", "c", "d"):
        a, b = out.get(k, {}).get("body"), single[k]
        if isinstance(a, dict) and isinstance(b, dict):
            a = {kk: vv for kk, vv in a.items() if kk not in ("generated_utc", "took_ms", "now_utc")}
            b = {kk: vv for kk, vv in b.items() if kk not in ("generated_utc", "took_ms", "now_utc")}
        check(f"  {reqs['abcd'.index(k)]['path']} item equals the single request", out.get(k, {}).get("status") == 200 and a == b,
              (out.get(k, {}).get("status"), str(a)[:120], str(b)[:120]))
    check("  an unknown path is a 404 item, not a failed batch", out.get("e", {}).get("status") == 404, out.get("e"))
    many = r.historian_batch(req, {"requests": [{"id": str(i), "path": "range", "params": {"gateway": "gw0", "tag": "Run", "limit": "1"}} for i in range(70)]})["results"]
    check("  a batch is capped and the rest is asked to come again",
          sum(1 for v in many.values() if v.get("status") == 200) == r._BATCH_MAX_ITEMS
          and sum(1 for v in many.values() if v.get("status") == 413) == 70 - r._BATCH_MAX_ITEMS)

    print("\nit is a read for every role, on the LAN too")
    from app.services import access_policy as ap
    check("  any role may POST the batch", ap._required_roles("POST", "/api/app-store/historian/batch") is None)
    check("  the remote-change rule treats it as a read", ap._is_read("POST", "/api/app-store/historian/batch"))
    check("  and nothing else became a read", not ap._is_read("POST", "/api/app-store/config/app_settings")
          and ap._required_roles("POST", "/api/app-store/config/app_settings") is not None)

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
