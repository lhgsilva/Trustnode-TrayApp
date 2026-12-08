# -*- coding: utf-8 -*-
"""Configuration lives in its own small file; the history file never gates it.

2026-12-08, from the owner: "make the separation of databases where it is
needed, like configurations; make sure the app won't break and existing
installations can take the update". CLAUDE.md 12 had named it: "a 2 KB save
should never queue behind a 7 GB table".

The mechanism: every connection to the store ATTACHes trustnode_config.db;
unqualified SQL keeps working because SQLite resolves a name in main first,
then in attached files. The trap, measured: an unqualified
CREATE TABLE IF NOT EXISTS creates an empty twin in main that shadows the
moved table - so every CREATE for a moved table is qualified, and this
checks that main holds none of them.

Each check fails on the code as it was. Throwaway store; nothing live.

    python scripts/test_config_store_split.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time

_TMP = tempfile.mkdtemp(prefix="tn_cfgsplit_")
os.environ["TRUSTNODE_APP_STORE_PATH"] = os.path.join(_TMP, "trustnode_app_store.db")
os.environ["TRUSTNODE_DATA_DIR"] = _TMP
os.environ["TRUSTNODE_SKIP_DOTENV"] = "1"
os.environ["TRUSTNODE_BOOT_INTEGRITY_CHECK"] = "never"
os.environ["TRUSTNODE_TENANT_ID"] = "tenant-cust-split"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-66s %s%s" % (name, "PASS" if ok else "FAIL",
                            ("  - " + str(detail)[:220]) if (not ok and detail) else ""))


def tables_in(path):
    c = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
    try:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        c.close()


def main() -> int:
    print("configuration store: its own file, never behind the history writer")
    from app.services import config_store as mod
    from app.state import app_store, control_plane_store, reports_store

    main_path = app_store._db_path                                                # noqa: SLF001
    cfg_path = mod.config_db_path(main_path)
    check("the test runs on its own store", main_path.startswith(_TMP), main_path)
    check("the configuration file sits beside the store",
          os.path.exists(cfg_path) and os.path.dirname(cfg_path) == os.path.dirname(main_path), cfg_path)

    moved = set(mod.CONFIG_TABLES)
    in_main = tables_in(main_path)
    in_cfg = tables_in(cfg_path)
    print("\na fresh install")
    check("every configuration table is in the configuration file",
          moved <= in_cfg, sorted(moved - in_cfg)[:6])
    check("  and none of them is in the history file (no shadowing twin)",
          not (moved & in_main), sorted(moved & in_main)[:6])
    check("  history, logs and reports stay in the history file",
          {"historian_readings", "app_logs", "generated_reports"} <= in_main)

    # A save goes to the configuration file.
    app_store.upsert_domain("split_probe", {"hello": "world"})
    c = sqlite3.connect("file:%s?mode=ro" % cfg_path.replace("\\", "/"), uri=True)
    n = c.execute("SELECT COUNT(*) FROM config_documents_scoped WHERE domain='split_probe'").fetchone()[0] \
        + c.execute("SELECT COUNT(*) FROM config_documents WHERE domain='split_probe'").fetchone()[0]
    c.close()
    check("a configuration save lands in the configuration file", n >= 1, n)
    check("  and reads back", (app_store.get_domain_fast("split_probe") or {}).get("hello") == "world")

    print("\nwhile the history file's write lock is held for 3 s")
    holder = sqlite3.connect(main_path, timeout=30, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO app_logs(ts_utc, level, category, message, tenant_id, created_utc) "
                   "VALUES ('2026-12-08 00:00:00', 'info', 'test', 'hold', 'default', '2026-12-08 00:00:00')")
    release = threading.Timer(3.0, lambda: (holder.rollback(), holder.close()))
    release.start()
    t0 = time.monotonic()
    app_store.upsert_domain("split_probe", {"hello": "again"})
    took = time.monotonic() - t0
    release.join()
    check("a configuration save completes at once", took < 0.5, "%.2f s" % took)
    check("  with the new value", (app_store.get_domain_fast("split_probe") or {}).get("hello") == "again")

    print("\nthe control plane and the report templates")
    try:
        control_plane_store.upsert_tenant(tenant_id="tenant-cust-split", name="Split")
        cp_ok = True
    except Exception as exc:                                                       # noqa: BLE001
        cp_ok = False
        print("    control plane write failed: %s" % exc)
    c = sqlite3.connect("file:%s?mode=ro" % cfg_path.replace("\\", "/"), uri=True)
    cp_rows = c.execute("SELECT COUNT(*) FROM cp_tenants WHERE tenant_id='tenant-cust-split'").fetchone()[0]
    c.close()
    check("a tenant row lands in the configuration file", cp_ok and cp_rows == 1, cp_rows)
    tpl = reports_store.list_templates(tenant_id="tenant-cust-split") if hasattr(reports_store, "list_templates") else []
    check("report templates list without error", isinstance(tpl, list))

    print("\nan existing installation (configuration still inside the history file)")
    old_dir = os.path.join(_TMP, "old")
    os.makedirs(old_dir)
    old_main = os.path.join(old_dir, "trustnode_app_store.db")
    # Build the old shape from this install: history file + the config tables
    # copied INTO it, no configuration file.
    src = sqlite3.connect(main_path)
    src.execute("VACUUM INTO ?", (old_main,))
    src.close()
    con = sqlite3.connect(old_main)
    con.execute("ATTACH DATABASE ? AS cfg", (cfg_path,))
    for name, sql in con.execute("SELECT name, sql FROM cfg.sqlite_master WHERE type='table' AND sql IS NOT NULL "
                                 "AND name NOT LIKE 'sqlite_%' AND name <> 'tn_config_meta'").fetchall():
        con.execute(sql)
        con.execute(f'INSERT INTO main."{name}" SELECT * FROM cfg."{name}"')
    con.commit()
    con.execute("DETACH DATABASE cfg")
    before = {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in moved if t in tables_in(old_main)}
    con.close()
    check("the old-shape store has its configuration inside", "config_documents_scoped" in tables_in(old_main)
          and not os.path.exists(mod.config_db_path(old_main)))

    note = mod.migrate_config_tables(old_main)
    old_cfg = mod.config_db_path(old_main)
    after_cfg = tables_in(old_cfg) if os.path.exists(old_cfg) else set()
    after_main = tables_in(old_main)
    check("the update moves every configuration table out", moved <= after_cfg, sorted(moved - after_cfg)[:6])
    check("  and leaves no twin behind in the history file", not (moved & after_main), sorted(moved & after_main)[:6])
    c = sqlite3.connect("file:%s?mode=ro" % old_cfg.replace("\\", "/"), uri=True)
    counts_ok = all(c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] == n for t, n in before.items())
    c.close()
    check("  every row came across", counts_ok, before)
    check("  the originals are kept as an undo for one release",
          any(t.startswith("zz_moved_") for t in after_main), sorted(after_main)[:5])
    check("  and the start said so", bool(note) and "configuration" in str(note).lower(), note)
    note2 = mod.migrate_config_tables(old_main)
    check("a second start does nothing", not note2, note2)

    print("\na restored backup made before the update (configuration inside again)")
    con = sqlite3.connect(old_main)
    con.execute("CREATE TABLE config_documents (domain TEXT PRIMARY KEY, payload_json TEXT, version INTEGER, updated_utc TEXT)")
    con.execute("INSERT INTO config_documents VALUES ('from_backup', '{\"x\": 1}', 1, '2026-12-08')")
    con.commit(); con.close()
    note3 = mod.migrate_config_tables(old_main)
    c = sqlite3.connect("file:%s?mode=ro" % old_cfg.replace("\\", "/"), uri=True)
    row = c.execute("SELECT payload_json FROM config_documents WHERE domain='from_backup'").fetchone()
    c.close()
    check("the restored configuration wins and is moved out", bool(row) and "config_documents" not in tables_in(old_main)
          and bool(note3), (row, note3))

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
