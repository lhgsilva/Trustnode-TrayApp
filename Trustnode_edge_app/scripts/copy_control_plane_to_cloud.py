# -*- coding: utf-8 -*-
"""Copy the portal's LOCAL control-plane rows (cp_*) into the cloud tables,
and prove the copy, before the control-plane target is switched to cloud.

Run ON the portal server, with the service's environment (it needs the cloud
database settings the backend uses):

    cd /opt/trustnode-edge/app/Trustnode_edge_app/backend
    sudo -u trustnode -E python3 ../scripts/copy_control_plane_to_cloud.py           # dry run
    sudo -u trustnode -E python3 ../scripts/copy_control_plane_to_cloud.py --apply   # insert what is missing

Rules, so nothing is ever lost or overwritten:

* Only rows MISSING in the cloud (by primary key) are inserted. A row that
  exists in the cloud is never updated by this script, whatever the local
  copy says - the cloud is about to become the only copy, so what it holds
  wins; rows present in both with different `updated_utc` are LISTED for a
  human to look at.
* Columns the cloud table does not have are dropped from the insert and
  named in the report; columns only the cloud has are left to their
  defaults.
* The dry run prints per-table counts (local, cloud, missing, differing)
  and inserts nothing. --apply inserts and then re-counts: every table's
  cloud count must be >= its local count or the script exits 1.
* The script refuses to run when the resolved control-plane backend is
  already `cloud` (there is no local copy to move then) unless --force.

2026-12-09, owner's design: the portal's credentials and control plane live
in Supabase only; the host only hosts. This is the one-time move.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "backend"))


def _local_conn():
    from app.services.control_plane_store import ControlPlaneStore
    store = ControlPlaneStore()
    conn = store._connect()                                   # noqa: SLF001 - attaches trustnode_config.db as cfg
    conn.row_factory = sqlite3.Row
    return conn


def _cloud_conn():
    import psycopg
    from app.services import control_plane_target as _t
    s = _t.db_settings()
    return psycopg.connect(host=s["host"], port=int(s["port"]), dbname=s["database"],
                           user=s["username"], password=s["password"], sslmode=s["sslmode"],
                           autocommit=False)


def _local_tables(conn) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM cfg.sqlite_master WHERE type='table' AND name LIKE 'cp_%' "
        "UNION SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'cp_%'").fetchall()
    return sorted({r[0] for r in rows})


def _local_schema(conn, table: str):
    for prefix in ("cfg.", ""):
        try:
            info = conn.execute(f"PRAGMA {prefix}table_info({table})").fetchall()
        except Exception:
            info = []
        if info:
            cols = [r[1] for r in info]
            pks = [r[1] for r in sorted((x for x in info if x[5]), key=lambda x: x[5])]
            return cols, pks
    return [], []


def _cloud_schema(cur, table: str):
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=%s "
                "ORDER BY ordinal_position", (table,))
    cols = [r[0] for r in cur.fetchall()]
    cur.execute(
        "SELECT a.attname FROM pg_index i JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=ANY(i.indkey) "
        "WHERE i.indrelid=('public.'||%s)::regclass AND i.indisprimary", (table,))
    pks = [r[0] for r in cur.fetchall()]
    return cols, pks


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="insert the missing rows (default: dry run)")
    ap.add_argument("--force", action="store_true", help="run even when the backend already resolves to cloud")
    args = ap.parse_args()

    from app.services import control_plane_target as _t
    backend = _t.backend()
    if backend == "cloud" and not args.force:
        print("the control-plane backend already resolves to `cloud`; there is no local copy to move (use --force "
              "to copy the local file anyway)")
        return 2

    local = _local_conn()
    cloud = _cloud_conn()
    cur = cloud.cursor()
    tables = _local_tables(local)
    print(f"local tables: {len(tables)}  backend now: {backend}  mode: {'APPLY' if args.apply else 'DRY RUN'}\n")
    problems = []
    plan = {}
    for t in tables:
        lcols, lpks = _local_schema(local, t)
        ccols, cpks = _cloud_schema(cur, t)
        if not ccols:
            problems.append(f"{t}: not in the cloud - create it first (schema migration), nothing copied")
            print(f"  {t:34s} MISSING IN CLOUD")
            continue
        pks = cpks or lpks
        if not pks:
            problems.append(f"{t}: no primary key on either side - cannot match rows")
            print(f"  {t:34s} no primary key")
            continue
        common = [c for c in lcols if c in ccols]
        dropped = [c for c in lcols if c not in ccols]
        lrows = local.execute(f"SELECT * FROM {t}").fetchall()
        cur.execute(f"SELECT COUNT(*) FROM public.{t}")
        ccount = cur.fetchone()[0]
        cur.execute(f"SELECT {', '.join(pks)} FROM public.{t}")
        ckeys = {tuple(str(v) for v in r) for r in cur.fetchall()}
        missing = [r for r in lrows if tuple(str(r[k]) for k in pks) not in ckeys]
        differing = 0
        if "updated_utc" in common:
            cur.execute(f"SELECT {', '.join(pks)}, updated_utc FROM public.{t}")
            cupd = {tuple(str(v) for v in r[:-1]): str(r[-1] or "") for r in cur.fetchall()}
            for r in lrows:
                k = tuple(str(r[x]) for x in pks)
                if k in cupd and str(r["updated_utc"] or "") != cupd[k]:
                    differing += 1
        plan[t] = (common, pks, missing)
        print(f"  {t:34s} local={len(lrows):5d} cloud={ccount:5d} missing-in-cloud={len(missing):5d} "
              f"differ={differing:4d}" + (f"  dropped cols: {dropped}" if dropped else ""))

    if problems:
        print("\nproblems:")
        for p in problems:
            print("  -", p)
    if not args.apply:
        print("\ndry run: nothing written. Re-run with --apply to insert the missing rows.")
        return 1 if problems else 0

    print("\napplying...")
    for t, (common, pks, missing) in plan.items():
        if not missing:
            continue
        cols_sql = ", ".join(common)
        ph = ", ".join(["%s"] * len(common))
        sql = f"INSERT INTO public.{t} ({cols_sql}) VALUES ({ph}) ON CONFLICT ({', '.join(pks)}) DO NOTHING"
        n = 0
        for r in missing:
            cur.execute(sql, [r[c] for c in common])
            n += cur.rowcount
        print(f"  {t:34s} inserted {n}")
    cloud.commit()

    print("\nverifying counts...")
    bad = False
    for t, (common, pks, missing) in plan.items():
        lcount = local.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        cur.execute(f"SELECT COUNT(*) FROM public.{t}")
        ccount = cur.fetchone()[0]
        ok = ccount >= lcount
        bad = bad or not ok
        print(f"  {t:34s} local={lcount:5d} cloud={ccount:5d} {'ok' if ok else 'SHORT'}")
    cloud.close()
    local.close()
    if bad or problems:
        print("\nNOT complete - do not switch the target to cloud yet.")
        return 1
    print("\ncomplete: every local row is in the cloud. The target can be switched to cloud "
          "(Portal -> Infrastructure, or control_plane_target.save).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
