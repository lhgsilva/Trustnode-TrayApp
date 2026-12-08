# -*- coding: utf-8 -*-
"""Compaction hands the disk back and never loses a row.

2026-12-08, from a customer edge (79.6 GB store, 21.5 GB free pages, "the
compact button is not working, this should be automatic", starts of more
than 120 s). What the code did:

  * "Compact" ran VACUUM INTO on the request thread - an hour on that file -
    so the page reported a timeout while the copy went on behind it;
  * the copy was a SNAPSHOT. Collection kept writing to the live file, and
    the next start replaced the live file with the snapshot: everything
    recorded in between went to a `.pre_compaction_*` file and never came
    back;
  * before that swap the start ran PRAGMA quick_check over the whole copy -
    minutes on 58 GB, on every start that found one waiting.

Each check fails on the code as it was. Throwaway files only.

    python scripts/test_compaction_never_loses_data.py
"""
from __future__ import annotations

import io
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import redirect_stdout

_TMP = tempfile.mkdtemp(prefix="tn_compact_")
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
                            ("  - " + str(detail)[:200]) if (not ok and detail) else ""))


SCHEMA = """
CREATE TABLE historian_readings (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_utc TEXT, tag_name TEXT, value REAL, pad TEXT);
CREATE TABLE app_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_utc TEXT, message TEXT);
CREATE TABLE config_documents_scoped (scope TEXT, domain TEXT, version INTEGER, payload TEXT);
"""


def make_store(path, rows):
    c = sqlite3.connect(path)
    c.executescript(SCHEMA)
    c.executemany("INSERT INTO historian_readings(ts_utc, tag_name, value, pad) VALUES (?,?,?,?)",
                  [("2026-12-08 10:%02d:%02d" % ((i // 60) % 60, i % 60), "T", float(i), "x" * 400) for i in range(rows)])
    c.execute("INSERT INTO app_logs(ts_utc, message) VALUES ('2026-12-08', 'boot')")
    c.execute("INSERT INTO config_documents_scoped VALUES ('t|c|e', 'gateways', 3, '{}')")
    c.commit()
    c.close()


def rows_of(path, table="historian_readings"):
    c = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
    try:
        return int(c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        c.close()


def main() -> int:
    print("compaction: no stale copy ever replaces the live database")
    from app.services import retention_engine as re_mod

    folder = os.path.join(_TMP, "a")
    os.makedirs(folder)
    live = os.path.join(folder, "trustnode_app_store.db")
    make_store(live, 2000)

    print("\na compacted copy made before collection carried on")
    c = sqlite3.connect(live)
    c.execute("VACUUM INTO ?", (live + ".compacted",))
    c.executemany("INSERT INTO historian_readings(ts_utc, tag_name, value, pad) VALUES (?,?,?,?)",
                  [("2026-12-08 11:00:00", "T", 9.0, "y") for _ in range(500)])
    c.commit()
    c.close()
    seen: list[str] = []
    real_connect = re_mod.sqlite3.connect

    def traced(*a, **k):
        con = real_connect(*a, **k)
        con.set_trace_callback(seen.append)
        return con

    re_mod.sqlite3.connect = traced
    out = io.StringIO()
    try:
        with redirect_stdout(out):
            re_mod.apply_pending_db_swap(live)
    finally:
        re_mod.sqlite3.connect = real_connect
    check("the stale copy is NOT swapped in", rows_of(live) == 2500, rows_of(live))
    check("  it is discarded, with the reason", not os.path.exists(live + ".compacted")
          and "newer historian_readings" in out.getvalue(), out.getvalue()[-200:])
    check("  no safety copy was made (nothing changed)",
          not [n for n in os.listdir(folder) if ".pre_" in n], os.listdir(folder))
    check("  and no quick_check was run on either file",
          not any("quick_check" in s.lower() for s in seen), [s for s in seen if "quick" in s.lower()][:1])

    print("\na compaction requested for the next start")
    c = sqlite3.connect(live)
    c.execute("DELETE FROM historian_readings WHERE id <= 1500")
    c.commit()
    c.close()
    before = os.path.getsize(live)
    with open(live + re_mod.COMPACT_REQUEST_SUFFIX, "w") as fh:
        fh.write("{}")
    out = io.StringIO()
    t0 = time.monotonic()
    with redirect_stdout(out):
        note = re_mod.apply_pending_db_swap(live)
    took = time.monotonic() - t0
    after = os.path.getsize(live)
    check("the start compacts the database", after < before * 0.6, "%d -> %d bytes" % (before, after))
    check("  every row is still there", rows_of(live) == 1000 and rows_of(live, "app_logs") == 1,
          (rows_of(live), rows_of(live, "app_logs")))
    con = sqlite3.connect(live)
    av = int(con.execute("PRAGMA auto_vacuum").fetchone()[0])
    con.close()
    check("  the file is now incremental, so later space goes back online", av == 2, av)
    check("  the request is consumed", not os.path.exists(live + re_mod.COMPACT_REQUEST_SUFFIX)
          and not os.path.exists(live + ".compacted"))
    check("  and the start said what it did", "compacting the database at start" in out.getvalue()
          and note and "compaction" in note, (note, out.getvalue()[-200:]))

    print("\nwhat a stale swap once left behind comes back")
    folder2 = os.path.join(_TMP, "b")
    os.makedirs(folder2)
    live2 = os.path.join(folder2, "trustnode_app_store.db")
    make_store(live2, 100)                       # the snapshot that was swapped in
    old = live2 + ".pre_compaction_20261207_120000"
    make_store(old, 100)
    c = sqlite3.connect(old)                     # ...and what was collected after it
    c.executemany("INSERT INTO historian_readings(ts_utc, tag_name, value, pad) VALUES (?,?,?,?)",
                  [("2026-12-08 12:00:00", "T", 1.0, "z") for _ in range(250)])
    c.execute("INSERT INTO app_logs(ts_utc, message) VALUES ('2026-12-08', 'later')")
    c.commit()
    c.close()
    out = io.StringIO()
    with redirect_stdout(out):
        re_mod.apply_pending_db_swap(live2)
    check("the newer rows are merged into the live database", rows_of(live2) == 350, rows_of(live2))
    check("  logs too", rows_of(live2, "app_logs") == 2, rows_of(live2, "app_logs"))
    check("  the copy is kept (renamed) until the live database is proven healthy",
          not os.path.exists(old) and os.path.exists(live2 + ".merged_compaction_20261207_120000"),
          os.listdir(folder2))
    check("  and the start said so", "merged 250 historian_readings" in out.getvalue(), out.getvalue()[-200:])

    print("\nthe button")
    from app.state import retention_engine as eng
    t0 = time.monotonic()
    res = eng.compact()
    took = time.monotonic() - t0
    check("answers at once", took < 1.0 and res.get("ok") and res.get("requested"), (round(took, 2), res))
    check("  says it happens at the next start", "next time TrustNode starts" in str(res.get("message")), res)
    st = eng.status()
    check("  the page can see the request", st.get("compaction_requested") is True)
    eng.cancel_compaction()
    check("  and cancel it", eng.status().get("compaction_requested") is False)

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
