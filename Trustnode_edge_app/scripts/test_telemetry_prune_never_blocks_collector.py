# -*- coding: utf-8 -*-
"""The telemetry prune never scans the telemetry file, and the collection
cycle never waits long for it.

2026-12-07, caught by the release gate's 10-minute stage: four holes of
5-11 s in collection at 23:23, exactly while retention run #1248 pruned
telemetry_samples_raw. Its subquery "WHERE sample_ts_utc<? LIMIT ?" had no
index to use - the file indexes (gateway_id, sample_ts_utc) - so every chunk
and the final "nothing left" probe scanned the 2.4 GB file inside a write
transaction, and the cycle's own telemetry write sat behind that lock for
its full 10 s busy timeout (tel_ms max 11,016 in the cadence log).

Each check fails on the code as it was. Throwaway data dir; nothing live.

    python scripts/test_telemetry_prune_never_blocks_collector.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

_TMP = tempfile.mkdtemp(prefix="tn_telprune_")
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


def main() -> int:
    print("telemetry prune: index searches only, and the collector never waits for it")
    from app.models import GatewayConfig, GatewayReading
    from app.services import retention_engine as re_mod
    from app.state import retention_engine as eng, telemetry_service as tel

    tdb = str(tel.db_path)
    check("the test runs on its own telemetry file", tdb.startswith(_TMP), tdb)
    if not tdb.startswith(_TMP):
        return 1

    cfg = GatewayConfig(gateway_type="allen_bradley", plc_ip="10.0.0.1", interval_ms=1000, tags=["A"])
    now = datetime.now(timezone.utc)

    def cycle(gw, ts):
        r = GatewayReading(ts_utc=ts.strftime("%Y-%m-%d %H:%M:%S.000"), tag_name="A", value=1.0,
                           quality=192, quality_label="GOOD", source="allen_bradley",
                           site="S", area="A", equipment="E")
        return tel.record_collection_cycle(gateway_id=gw, config=cfg, readings=[r])

    # Two gateways, 400 cycles each: half older than 7 days, half from today.
    for gw in ("gw-a", "gw-b"):
        for i in range(200):
            cycle(gw, now - timedelta(days=9, seconds=i))
            cycle(gw, now - timedelta(seconds=i))
    conn = sqlite3.connect(tdb)
    before = conn.execute("SELECT COUNT(*) FROM telemetry_samples_raw").fetchone()[0]
    conn.close()
    check("the fixture has rows on both sides of the cutoff", before == 800, before)

    # Trace every statement the prune runs against the telemetry file.
    seen: list[str] = []
    real_connect = re_mod.sqlite3.connect

    def traced(*a, **k):
        c = real_connect(*a, **k)
        if str(a[0]).replace("/", "\\").endswith("trustnode_telemetry.db"):
            c.set_trace_callback(seen.append)
        return c

    re_mod.sqlite3.connect = traced
    # 2026-12-09, from a 6 h soak: the app store's adaptive batch had grown to
    # 20,000 and the telemetry prune reused it - one chunk held the 2.4 GB
    # file 2.2 s, past the collector's 1 s write timeout. Grow it here and
    # make sure the telemetry file never sees it.
    eng._batch_size = 50000                                                           # noqa: SLF001
    try:
        pruned = eng._prune_other_data({"other_data": {"telemetry_cycles_keep": "7d"}})   # noqa: SLF001
    finally:
        re_mod.sqlite3.connect = real_connect

    print("\nthe prune")
    check("deletes the old rows and keeps today's",
          pruned.get("telemetry_samples_raw") == 400, pruned)
    deletes = [s for s in seen if s.lstrip().upper().startswith("DELETE") and "telemetry_samples_raw" in s]
    check("  ran at least one delete chunk", len(deletes) >= 2, len(deletes))
    plans = []
    conn = sqlite3.connect("file:%s?mode=ro" % tdb.replace("\\", "/"), uri=True)
    for s in deletes:
        try:
            plans.append(" | ".join(str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + s)))
        except Exception as exc:                                  # noqa: BLE001
            plans.append("plan failed: %s" % exc)
    conn.close()
    scanning = [p for p in plans if "SCAN telemetry_samples_raw" in p]
    check("  every chunk is an index search, never a scan of the file",
          plans and not scanning, (scanning or plans)[:1])
    check("  including the probe that finds nothing left",
          all("USING INDEX" in p or "USING COVERING INDEX" in p for p in plans), plans[-1:])
    import re as _re
    limits = [int(m) for s in deletes for m in _re.findall(r"LIMIT\s+(\d+)", s)]
    check("  a telemetry chunk is at most %d rows whatever the app store's batch grew to"
          % re_mod.TELEMETRY_PRUNE_CHUNK_ROWS,
          limits and max(limits) <= re_mod.TELEMETRY_PRUNE_CHUNK_ROWS, "LIMITs seen: %s" % sorted(set(limits)))

    print("\nwhile another writer holds the telemetry file")
    holder = sqlite3.connect(tdb, timeout=30)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO telemetry_metrics(key, value_real, updated_utc) VALUES ('hold', 1, 'now')")
    t0 = time.monotonic()
    ok, err, _ = cycle("gw-a", now)
    waited = time.monotonic() - t0
    holder.rollback()
    holder.close()
    check("the cycle's telemetry write gives up within about a second",
          not ok and waited < 2.5, "%.1f s, ok=%s err=%s" % (waited, ok, err))
    check("  and says the file was locked", "locked" in str(err).lower(), err)
    ok2, _, _ = cycle("gw-a", now)
    check("  the next cycle writes again once the lock is gone", bool(ok2))

    print()
    print("RESULT: %s" % ("PASS" if not FAIL else "FAIL - " + ", ".join(FAIL)))
    return 0 if not FAIL else 2


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:                                       # noqa: BLE001
        import traceback
        traceback.print_exc()
        print("  the test itself failed: %r" % (exc,))
        print("\nRESULT: FAIL")
        code = 2
    sys.exit(code)
