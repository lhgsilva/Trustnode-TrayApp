# -*- coding: utf-8 -*-
"""The Database Overview and the retention pages never walk a big table.

2026-12-07, from a customer edge (95M readings): the Database Overview showed
"0 B" and the Backup & Retention page "measuring..." for the whole evening,
and /api/app-store/sync/status answered after 40 minutes. The store inspector
ran SELECT COUNT(*) on every table - a full walk of the historian's smallest
index - for every caller, with no single-flight, so each poll queued another
walk behind the one still running. The retention census and the storage
endpoint did the same with "SELECT MIN(id), MAX(id)" (one statement: a full
scan, measured 0.19 s on 700k rows and 15M-row figures in the scratchpad),
COUNT(*) and MIN/MAX(ts_utc).

Each check fails on the code as it was. Runs on a throwaway store - never the
live workspace; nothing is contacted.

    python scripts/test_inspector_never_counts_big_tables.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time

_TMP = tempfile.mkdtemp(prefix="tn_inspector_")
os.environ["TRUSTNODE_APP_STORE_PATH"] = os.path.join(_TMP, "trustnode_app_store.db")
os.environ["TRUSTNODE_DATA_DIR"] = _TMP
os.environ["TRUSTNODE_SKIP_DOTENV"] = "1"
os.environ["TRUSTNODE_BOOT_INTEGRITY_CHECK"] = "never"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-66s %s%s" % (name, "PASS" if ok else "FAIL",
                            ("  - " + str(detail)[:220]) if (not ok and detail) else ""))


def scans(sql_log, table):
    """Statements that walk `table` end to end."""
    out = []
    for s in sql_log:
        u = " ".join(s.upper().split())
        if table.upper() not in u:
            continue
        if "COUNT(*)" in u or ("MIN(" in u and "MAX(" in u) or "MIN(TS_UTC)" in u or "MAX(TS_UTC)" in u:
            out.append(s.strip()[:120])
    return out


def main() -> int:
    print("store inspector: row counts without walking the historian")
    from app.state import app_store
    from app.services import app_store as app_store_mod

    store_path = app_store._db_path                                      # noqa: SLF001
    check("the test runs on its own store, not the live one",
          os.path.abspath(store_path).startswith(os.path.abspath(_TMP)), store_path)
    if not os.path.abspath(store_path).startswith(os.path.abspath(_TMP)):
        return 1

    # A historian with ids 1..3000, 500 of them pruned from the middle - what a
    # store looks like after retention has run. The exact count is 2500; the
    # id span says 3000. On 95M rows only the span is affordable.
    import sqlite3
    conn = sqlite3.connect(store_path)
    rows = [("default", "2026-12-0%d 10:%02d:%02d.000" % (1 + i // 3600, (i // 60) % 60, i % 60),
             "gw1", "Rig 1", "Tag%02d" % (i % 24), float(i), 192) for i in range(3000)]
    conn.executemany(
        "INSERT INTO historian_readings(tenant_id, ts_utc, gateway_id, gateway_name, tag_name, value, quality, "
        "created_utc) VALUES (?,?,?,?,?,?,?,?)", [r + (r[1],) for r in rows])
    conn.execute("DELETE FROM historian_readings WHERE id BETWEEN 1001 AND 1500")
    conn.commit()
    first_ts = conn.execute("SELECT ts_utc FROM historian_readings ORDER BY id LIMIT 1").fetchone()[0]
    last_ts = conn.execute("SELECT ts_utc FROM historian_readings ORDER BY id DESC LIMIT 1").fetchone()[0]
    conn.close()

    # Count exactly only below this many ids; the test lowers the bar so 3000
    # rows stand in for 95 million.
    app_store_mod.INSPECTOR_EXACT_COUNT_MAX_ID = 1000

    sql_log: list[str] = []
    opened = {"n": 0}
    slow = {"s": 0.0}
    real_connect = app_store._connect_readonly

    def traced_connect(*a, **k):
        c = real_connect(*a, **k)
        opened["n"] += 1
        c.set_trace_callback(sql_log.append)
        if slow["s"]:
            time.sleep(slow["s"])
        return c

    app_store._connect_readonly = traced_connect
    try:
        print("\nthe Database Overview")
        snap = app_store.get_inspector_snapshot()
        tables = {t["name"]: t for t in snap.get("tables") or []}
        hist = tables.get("historian_readings") or {}
        check("historian_readings is not counted with COUNT(*)",
              not scans(sql_log, "historian_readings"), scans(sql_log, "historian_readings")[:2])
        check("  its row figure is the id span, marked as approximate",
              hist.get("rows") == 3000 and hist.get("rows_estimated") is True, hist)
        small = tables.get("config_documents") or {}
        check("a small table is still counted exactly",
              isinstance(small.get("rows"), int) and not small.get("rows_estimated"), small)
        check("the backlog figures are still there",
              (snap.get("data_sync") or {}).get("max_historian_id") == 3000, snap.get("data_sync"))

        print("\nfour pages poll it at once while the store is slow")
        app_store_mod.INSPECTOR_CACHE_TTL_S = 0.5
        app_store._inspector_cache = {"at": 0.0, "value": None, "lim": 0}           # noqa: SLF001
        time.sleep(0.6)
        slow["s"] = 0.8
        opened["n"] = 0
        results: list = [None] * 4

        def poll(i):
            results[i] = app_store.get_inspector_snapshot(preview_limit=0)

        threads = [threading.Thread(target=poll, args=(i,)) for i in range(4)]
        t0 = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        took = time.monotonic() - t0
        check("one walk serves all of them", opened["n"] == 1, "%d connection(s) opened" % opened["n"])
        check("  and none of them queued behind another walk", took < 2.0, "%.1f s for four" % took)
        check("  all four got the answer", all(isinstance(r, dict) and r.get("tables") for r in results))
        slow["s"] = 0.0
        time.sleep(0.6)
        opened["n"] = 0
        app_store.get_inspector_snapshot(preview_limit=0)
        check("a later call measures again", opened["n"] == 1, "%d connection(s) opened" % opened["n"])

        # 2026-12-08, from a customer log: /sync/status answered after 5,541 s.
        # Before the first snapshot exists there is no last answer, and every
        # caller waited for the whole first walk of an 80 GB store.
        print("\nthe first walk after boot takes minutes")
        app_store._inspector_cache = {"at": 0.0, "value": None, "lim": 0}           # noqa: SLF001
        app_store_mod.INSPECTOR_WAIT_S = 0.5
        slow["s"] = 3.0
        walker = threading.Thread(target=lambda: app_store.get_inspector_snapshot(preview_limit=0))
        walker.start()
        time.sleep(0.2)
        t0 = time.monotonic()
        early = app_store.get_inspector_snapshot(preview_limit=0)
        took = time.monotonic() - t0
        check("a caller arriving during it does not wait for it", took < 1.5, "%.1f s" % took)
        check("  and is told the store is still being measured",
              isinstance(early, dict) and early.get("measuring") is True and early.get("tables") == []
              and isinstance(early.get("data_sync"), dict), early)
        walker.join()
        slow["s"] = 0.0
        check("  the walk's answer is kept for the next caller",
              (app_store.get_inspector_snapshot(preview_limit=0) or {}).get("measuring") is None)
        router_src = open(os.path.join(ROOT, "backend", "app", "routers", "app_store.py"), encoding="utf-8").read()
        i = router_src.find('@router.get("/inspector")')
        check("the overview route sends no inspector while measuring",
              i > 0 and 'get("measuring")' in router_src[i:i + 900], "the page would draw an empty overview")

        print("\nthe retention storage endpoint")
        sql_log.clear()
        from app.routers.retention import retention_storage
        out = retention_storage()
        local = out.get("local") or {}
        check("it does not count or scan the historian",
              not scans(sql_log, "historian_readings"), scans(sql_log, "historian_readings")[:2])
        check("  the row figure is the id span", local.get("historian_rows") == 3000, local)
        check("  oldest and newest come from the first and last row by id",
              local.get("oldest") == first_ts and local.get("newest") == last_ts,
              (local.get("oldest"), local.get("newest"), first_ts, last_ts))
    finally:
        app_store._connect_readonly = real_connect

    print("\nthe retention census")
    from app.routers.retention import _engine
    eng = _engine()
    census_sql: list[str] = []
    real_store_connect = eng.store.connect

    def traced_store_connect(*a, **k):
        c = real_store_connect(*a, **k)
        c.set_trace_callback(census_sql.append)
        return c

    eng.store.connect = traced_store_connect
    try:
        eng._refresh_db_stats()                                                  # noqa: SLF001
        census = eng._db_stats_cached()                                          # noqa: SLF001
        check("the census is two seeks, not one MIN/MAX scan",
              not scans(census_sql, "historian_readings"), scans(census_sql, "historian_readings")[:2])
        check("  and still gives the span", census.get("raw_rows") == 3000, census)
        census_sql.clear()
        eng._db_stats = {}                                                        # noqa: SLF001
        eng.measured_row_costs()
        check("the row-cost measurement does not scan either",
              not scans(census_sql, "historian_readings"), scans(census_sql, "historian_readings")[:2])
    finally:
        eng.store.connect = real_store_connect

    page = open(os.path.join(ROOT, "frontend", "src", "App.jsx"), encoding="utf-8").read()
    check("the page says when a row figure is approximate", "rows_estimated" in page)

    print()
    print("RESULT: %s" % ("PASS" if not FAIL else "FAIL - " + ", ".join(FAIL)))
    return 0 if not FAIL else 2


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:                                                     # noqa: BLE001
        import traceback
        traceback.print_exc()
        print("  the test itself failed: %r" % (exc,))
        print("\nRESULT: FAIL")
        code = 2
    sys.exit(code)
