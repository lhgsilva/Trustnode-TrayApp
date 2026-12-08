# -*- coding: utf-8 -*-
"""Retention policies: what the page could not do on 2026-12-07.

Reported from a customer: "the policy did not take, did not save", the delete
card "is not working", and a request for an installation default of "full
detail for 1 week".

  1. the installation default: ACTIVE on a new store, switched OFF on a store
     that already holds history, never added beside a customer's own policy,
     never brought back after it was deleted
  2. a policy with no aggregate levels still builds the chart grains, and they
     are removed with the raw window instead of growing for ever
  3. "also delete from the cloud" survives a save (it was dropped on the way in)
  4. "Summarised history" can be deleted (the table has no rowid; it was a 500)
  5. a save that cannot get the database says so inside the page's window and
     changes nothing

Parts 1-2 run on a throwaway SQLite file. Parts 3-5 start a THROWAWAY backend
on a temp store. Nothing here touches the live install.

Usage:  python scripts/test_retention_policy_page.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "backend"))

from app.services import retention_engine as R  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    print(f"  {name:62s}: {'PASS' if ok else 'FAIL'}{(' - ' + str(detail)[:140]) if detail != '' else ''}")
    if not ok:
        FAILS.append(name)


def ms_text(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


HIST_DDL = """
CREATE TABLE historian_readings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_utc TEXT NOT NULL, gateway_id TEXT, gateway_name TEXT, device_name TEXT,
  plc_ip TEXT, database_name TEXT, tag_name TEXT NOT NULL, value REAL,
  quality INTEGER, quality_label TEXT, source TEXT, created_utc TEXT NOT NULL,
  tenant_id TEXT NOT NULL DEFAULT 'default', value_text TEXT, data_type TEXT);
CREATE INDEX idx_hist_tenant_ts ON historian_readings(tenant_id, ts_utc DESC);
CREATE TABLE app_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_utc TEXT, message TEXT);
CREATE TABLE retention_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_utc TEXT NOT NULL,
  dry_run INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, details_json TEXT NOT NULL);
"""
TENANT = "tenant-test"
DAY = 86400000


def add_readings(path: str, start_ms: int, end_ms: int, step_s: int = 5) -> int:
    conn = sqlite3.connect(path)
    rows = []
    for ts in range(start_ms, end_ms, step_s * 1000):
        t = ms_text(ts)
        rows.append((t, "gw-1", "Temp", float(ts % 97), 192, t, TENANT))
    conn.executemany(
        "INSERT INTO historian_readings (ts_utc, gateway_id, tag_name, value, quality,"
        " created_utc, tenant_id) VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return len(rows)


def scalar(path: str, sql: str, args: tuple = ()) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute(sql, args).fetchone()[0] or 0)
    finally:
        conn.close()


# ------------------------------------------------------------------ part 1
def part_default_policy(tmp: str) -> None:
    print("\n[1. the installation default]")
    new = os.path.join(tmp, "new.db")
    s = R.RetentionStore(new)
    got = s.seed_default_policy()
    pols = s.list_policies()
    check("a NEW store gets the default", got == "active" and len(pols) == 1, (got, len(pols)))
    active = s.get_active_policy() or {}
    check("  and it is ACTIVE", active.get("id") == R.DEFAULT_POLICY_ID, active.get("id"))
    check("  full detail for one week, no aggregate levels",
          int((active.get("raw") or {}).get("keep_s") or 0) == 7 * 86400
          and not (active.get("tiers") or []),
          ((active.get("raw") or {}), active.get("tiers")))
    check("  offered once: a second start adds nothing",
          s.seed_default_policy() is None and len(s.list_policies()) == 1)
    s.activate_policy("", "test")
    check("  it can be deleted like any other policy", s.delete_policy(R.DEFAULT_POLICY_ID) is True)
    check("  and a deleted default does not come back",
          s.seed_default_policy() is None and len(s.list_policies()) == 0, len(s.list_policies()))
    # the edited default keeps the operator's edit
    again = os.path.join(tmp, "edit.db")
    s2 = R.RetentionStore(again)
    s2.seed_default_policy()
    doc = dict(s2.get_active_policy() or {})
    doc["raw"] = {"keep": "30d"}
    s2.save_policy(R.validate_policy(doc), actor="test")
    R.RetentionEngine(again, backup_dir_fn=lambda: tmp)        # a restart
    kept = [p for p in s2.list_policies() if p.get("id") == R.DEFAULT_POLICY_ID]
    check("  an edited default keeps the edit across a restart",
          len(kept) == 1 and int((kept[0].get("raw") or {}).get("keep_s") or 0) == 30 * 86400,
          [(p.get("raw") or {}).get("keep_s") for p in kept])

    old = os.path.join(tmp, "existing.db")
    conn = sqlite3.connect(old)
    conn.executescript(HIST_DDL)
    conn.close()
    now = int(time.time() * 1000)
    add_readings(old, now - 40 * DAY, now - 40 * DAY + 600000)
    before = scalar(old, "SELECT COUNT(*) FROM historian_readings")
    eng = R.RetentionEngine(old, backup_dir_fn=lambda: tmp)
    pols = eng.store.list_policies()
    check("a store that already holds history gets it too", len(pols) == 1, len(pols))
    check("  but switched OFF", eng.store.get_active_policy() is None)
    eng.run_once(reason="test", force=True)
    check("  so an update deletes nothing by itself",
          scalar(old, "SELECT COUNT(*) FROM historian_readings") == before,
          (before, scalar(old, "SELECT COUNT(*) FROM historian_readings")))

    own = os.path.join(tmp, "own.db")
    s3 = R.RetentionStore(own)
    s3.save_policy(R.validate_policy({"name": "Customer's own", "raw": {"keep": "90d"}, "tiers": []}),
                   actor="test")
    check("a store with its own policy is left exactly as it is",
          s3.seed_default_policy() is None
          and [p.get("name") for p in s3.list_policies()] == ["Customer's own"],
          [p.get("name") for p in s3.list_policies()])


# ------------------------------------------------------------------ part 2
def part_full_detail_only(tmp: str) -> None:
    print("\n[2. a policy with no aggregate levels]")
    path = os.path.join(tmp, "tierless.db")
    conn = sqlite3.connect(path)
    conn.executescript(HIST_DDL)
    conn.close()
    now = int(time.time() * 1000)
    add_readings(path, now - 3 * 3600000, now - 600000)            # last 3 h, live
    eng = R.RetentionEngine(path, backup_dir_fn=lambda: tmp)
    eng.store.save_policy(R.validate_policy(
        {"id": "pol-t", "name": "Full detail only", "raw": {"keep": "7d"}, "tiers": []}), actor="t")
    eng.store.activate_policy("pol-t", "t")
    check("the policy is active and has no levels",
          (eng.store.get_active_policy() or {}).get("id") == "pol-t")

    eng.rollup_once(reason="test")
    minute = scalar(path, "SELECT COUNT(*) FROM historian_rollup WHERE resolution_s=60")
    check("the minute tick still builds what the charts read", minute > 100, f"{minute} minute rows")
    floor = now - R.NO_POLICY_BACKFILL_S * 1000
    check("  from the last week only, not the archive",
          scalar(path, "SELECT COUNT(*) FROM historian_rollup WHERE bucket_ms < ?", (floor,)) == 0)

    # readings and chart rows older than the raw window, as a store that ran
    # with no policy has
    old_n = add_readings(path, now - 20 * DAY, now - 20 * DAY + 3600000)
    conn = sqlite3.connect(path)
    for res in (60, 3600, 86400):
        for i in range(50):
            conn.execute(
                "INSERT OR IGNORE INTO historian_rollup (resolution_s, tenant_id, gateway_id, "
                "tag_name, bucket_ms, n, sum_v) VALUES (?,?,?,?,?,?,?)",
                (res, TENANT, "gw-1", "Temp",
                 ((now - 30 * DAY) // (res * 1000) - i) * res * 1000, 1, 1.0))
    conn.commit()
    conn.close()
    stale = scalar(path, "SELECT COUNT(*) FROM historian_rollup WHERE bucket_ms < ?", (now - 8 * DAY,))
    check("  (fixture) old chart rows exist", stale == 150, stale)

    summary = eng.run_once(reason="test", force=True)
    check("a full pass runs", isinstance(summary, dict) and "prunes" in summary, str(summary)[:120])
    check("readings older than the week are removed",
          scalar(path, "SELECT COUNT(*) FROM historian_readings WHERE ts_utc < ?",
                 (ms_text(now - 8 * DAY),)) == 0, f"{old_n} were there")
    check("  the last three hours are all still there",
          scalar(path, "SELECT COUNT(*) FROM historian_readings WHERE ts_utc >= ?",
                 (ms_text(now - 4 * 3600000),)) > 1500)
    left = scalar(path, "SELECT COUNT(*) FROM historian_rollup WHERE bucket_ms < ?", (now - 8 * DAY,))
    check("the chart rows older than the week go with them", left == 0, f"{left} left of 150")
    check("  and the recent chart rows stay",
          scalar(path, "SELECT COUNT(*) FROM historian_rollup WHERE resolution_s=60 "
                       "AND bucket_ms >= ?", (now - 4 * 3600000,)) >= minute, minute)


# --------------------------------------------------------------- parts 3-5
PORT = "8076"
API = "http://127.0.0.1:" + PORT


def call(method, path, token=None, body=None, timeout=60):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, headers=h, method=method)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return time.time() - t0, r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        raw = e.read()[:600].decode("utf-8", "replace")
        try:
            return time.time() - t0, e.code, json.loads(raw)
        except Exception:
            return time.time() - t0, e.code, raw
    except Exception as e:  # noqa: BLE001
        return time.time() - t0, 0, str(e)[:300]


def part_http(tmp: str) -> None:
    store = os.path.join(tmp, "s.db")
    env = dict(os.environ, TRUSTNODE_SKIP_DOTENV="1", TRUSTNODE_DATA_DIR=tmp,
               TRUSTNODE_APP_STORE_PATH=store, TRUSTNODE_BOOT_INTEGRITY_CHECK="never",
               TRUSTNODE_PORT=PORT, TRUSTNODE_RETENTION_BOOT_DELAY_S="600")
    env.pop("ELECTRON_RUN_AS_NODE", None)
    out = open(os.path.join(tmp, "backend.out"), "w")
    proc = subprocess.Popen([sys.executable, "-m", "app"], cwd=os.path.join(ROOT, "backend"),
                            env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(API + "/api/health", timeout=3).read()
                break
            except Exception:
                time.sleep(2)
        _, st, b = call("POST", "/api/auth/login", body={"username": "admin", "password": "admin"})
        tok = b.get("token") if isinstance(b, dict) else None
        check("throwaway backend answers and logs in", st == 200 and bool(tok), st)
        if not tok:
            return
        P = "/api/app-store/retention/v2"

        print("\n[1b. the default, as the page sees it on a new installation]")
        _, st, pol = call("GET", P + "/policies", tok)
        listed = (pol or {}).get("policies") or [] if isinstance(pol, dict) else []
        check("the policy list shows it, active",
              [(p.get("id"), bool(p.get("is_active"))) for p in listed] == [(R.DEFAULT_POLICY_ID, True)],
              [(p.get("id"), p.get("is_active")) for p in listed])
        _, st, stt = call("GET", P + "/status", tok)
        sp = ((stt or {}).get("status") or {}).get("policy") if isinstance(stt, dict) else None
        check("  and status names it", bool(sp) and (sp or {}).get("id") == R.DEFAULT_POLICY_ID, sp and sp.get("id"))

        print("\n[3. cloud deletion survives a save]")
        doc = {"id": "", "name": "With cloud", "raw": {"keep": "2d"},
               "tiers": [{"keep": "30d", "resolution": "1m", "aggregate": "avg"}],
               "cloud": {"enabled": True, "keep": "90d"}, "activate": False}
        _, st, saved = call("PUT", P + "/policies", tok, doc)
        cloud = ((saved or {}).get("policy") or {}).get("cloud") if isinstance(saved, dict) else None
        check("the save is accepted", st == 200, f"{st} {str(saved)[:100]}")
        check("  and cloud deletion is stored ON", bool((cloud or {}).get("enabled")), cloud)
        check("  with the 90 days that were typed",
              int((cloud or {}).get("keep_s") or 0) == 90 * 86400, cloud)
        pid = ((saved or {}).get("policy") or {}).get("id") if isinstance(saved, dict) else ""

        print("\n[4. deleting summarised history]")
        _, st, dry = call("POST", "/api/app-store/data/purge", tok,
                          {"targets": ["historian_rollups"], "before_utc": "2026-06-01 00:00:00",
                           "scope": "local", "dry_run": True})
        tenant = (dry or {}).get("tenant_id") if isinstance(dry, dict) else None
        check("the preview answers and names this edge's tenant", st == 200 and bool(tenant), f"{st} {tenant}")
        old_ms = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        edge_ms = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp() * 1000)
        conn = sqlite3.connect(store, timeout=30)
        for i in range(12000):                      # more than two delete batches
            conn.execute(
                "INSERT INTO historian_rollup (resolution_s, tenant_id, gateway_id, tag_name, "
                "bucket_ms, n, sum_v) VALUES (60,?,?,?,?,1,1.0)",
                (tenant, "gw-1", "Temp", old_ms + i * 60000))
        # one minute BEFORE the cutoff in UTC and one AFTER it: the cutoff is UTC
        conn.execute("INSERT INTO historian_rollup (resolution_s, tenant_id, gateway_id, tag_name, "
                     "bucket_ms, n, sum_v) VALUES (60,?,?,?,?,1,1.0)", (tenant, "gw-1", "Edge", edge_ms - 60000))
        conn.execute("INSERT INTO historian_rollup (resolution_s, tenant_id, gateway_id, tag_name, "
                     "bucket_ms, n, sum_v) VALUES (60,?,?,?,?,1,1.0)", (tenant, "gw-1", "Edge", edge_ms + 60000))
        # another tenant's rows must never be touched
        conn.execute("INSERT INTO historian_rollup (resolution_s, tenant_id, gateway_id, tag_name, "
                     "bucket_ms, n, sum_v) VALUES (60,?,?,?,?,1,1.0)", ("tenant-other", "gw-1", "Temp", old_ms))
        conn.commit()
        conn.close()
        _, st, dry = call("POST", "/api/app-store/data/purge", tok,
                          {"targets": ["historian_rollups"], "before_utc": "2026-06-01 00:00:00",
                           "scope": "local", "dry_run": True})
        n = (((dry or {}).get("results") or {}).get("historian_rollups") or {}).get("local") if isinstance(dry, dict) else None
        check("the preview counts the rows before the UTC cutoff", n == 12001, n)
        dt, st, res = call("POST", "/api/app-store/data/purge", tok,
                           {"targets": ["historian_raw", "historian_rollups", "app_logs"],
                            "before_utc": "2026-06-01 00:00:00", "scope": "local",
                            "dry_run": False, "confirm": True}, timeout=120)
        results = (res or {}).get("results") or {} if isinstance(res, dict) else {}
        check("the delete answers 200 (it was a 500)", st == 200, f"{st} {str(res)[:120]}")
        check("  and reports what it removed",
              (results.get("historian_rollups") or {}).get("local") == 12001, results.get("historian_rollups"))
        check("  no target reports an error",
              not any((v or {}).get("error") for v in results.values()), results)
        check("  the rows are gone from the file",
              scalar(store, "SELECT COUNT(*) FROM historian_rollup WHERE tenant_id=? AND bucket_ms < ?",
                     (tenant, edge_ms)) == 0)
        check("  the row after the cutoff is kept",
              scalar(store, "SELECT COUNT(*) FROM historian_rollup WHERE tenant_id=? AND bucket_ms > ?",
                     (tenant, edge_ms)) == 1)
        check("  another tenant's rows are not touched",
              scalar(store, "SELECT COUNT(*) FROM historian_rollup WHERE tenant_id='tenant-other'") == 1)

        print("\n[5. a save while the database is held by another writer]")
        _, st, before = call("GET", P + "/policies", tok)
        names_before = sorted(p.get("name") for p in (before or {}).get("policies") or [])
        holder = sqlite3.connect(store, timeout=30)
        holder.isolation_level = None
        holder.execute("BEGIN IMMEDIATE")
        try:
            dt, st, res = call("PUT", P + "/policies", tok,
                               {"id": "", "name": "Saved while busy", "raw": {"keep": "3d"},
                                "tiers": [], "activate": False}, timeout=40)
            dt2, st2, res2 = call("DELETE", P + "/policies/" + str(pid), tok, timeout=40)
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        # 2026-12-08: the policy lives in trustnode_config.db now, so a
        # writer holding the HISTORY file no longer gates it - the save and
        # the delete go through at once (CLAUDE.md 12: "a 2 KB save should
        # never queue behind a 7 GB table"). Before the split this section
        # proved the refusal was a clean 503; now it proves there is nothing
        # to refuse.
        check("the save goes through while the history file is held", st == 200, f"{st} {str(res)[:90]}")
        check("  at once, not after a lock wait", dt < 2.0, f"{dt:.1f}s")
        check("the delete goes through the same way", st2 == 200 and dt2 < 2.0, f"{st2} in {dt2:.1f}s")
        time.sleep(1.0)
        _, st, after = call("GET", P + "/policies", tok)
        names_after = sorted(p.get("name") for p in (after or {}).get("policies") or [])
        check("  and the list shows exactly that",
              "Saved while busy" in names_after and len(names_after) == len(names_before),
              (names_before, names_after))
        dt, st, res = call("PUT", P + "/policies", tok,
                           {"id": "", "name": "Saved after", "raw": {"keep": "3d"},
                            "tiers": [], "activate": False})
        check("once the database is free the same save goes through", st == 200, f"{st} {str(res)[:90]}")
    finally:
        proc.kill()
        out.close()


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="tn-retpage-")
    part_default_policy(tmp)
    part_full_detail_only(tmp)
    part_http(tmp)
    print("\nRESULT: %s" % ("PASS" if not FAILS else "FAIL - " + ", ".join(FAILS)))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
