# -*- coding: utf-8 -*-
"""The configuration file beside the store, and how every connection sees it.

2026-12-08, from the owner: "make the separation of databases where it is
needed, like configurations; make sure the app won't break and existing
installations can take the update". CLAUDE.md 12 had named it as the one
structural change worth making: a 2 KB configuration save should never
queue behind the history file's writer.

Mechanism, measured before it was relied on:

  * every connection to trustnode_app_store.db ATTACHes trustnode_config.db
    as `cfg`. Unqualified SQL keeps working unchanged: SQLite resolves a
    table name in `main` first, then in attached files, so a moved table is
    found in `cfg` as long as `main` holds no table of that name;
  * an unqualified CREATE TABLE IF NOT EXISTS creates an empty twin in
    `main` that then SHADOWS the moved table, and an unqualified CREATE
    INDEX on a moved table fails outright - so every CREATE for a moved
    table is written `cfg.`-qualified, and migrate_config_tables() refuses
    to leave a twin behind;
  * ALTER TABLE on an attached table works unqualified; a read-only main
    connection may still attach the file read-write (its callers only read).

This module has no application imports so the small probes (tenant.py, the
boot probes) can use it without a cycle.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import List, Optional

CONFIG_DB_NAME = "trustnode_config.db"
CONFIG_SCHEMA = "cfg"

#: Tables that live in the configuration file. Everything an operator saves
#: or that activation writes; none of them grows with collection.
CONFIG_TABLES = (
    "config_documents", "config_documents_scoped", "config_audit",
    "sync_targets", "sync_outbox", "auth_settings", "tenant_aliases",
    "retention_policy", "retention_policy_v2",
    "scheduled_reports", "report_templates",
    "cp_tenants", "cp_customers", "cp_edges", "cp_licenses", "cp_license_modules",
    "cp_users", "cp_user_tenant_memberships", "cp_edge_activation_codes",
    "cp_password_reset_events", "cp_security_audit_log", "cp_edge_view_links",
    "cp_trial_grants", "cp_infrastructure_config",
)
MOVED_PREFIX = "zz_moved_"
_WAL_SET: set = set()


def config_db_path(main_path: str) -> str:
    """The configuration file for a store: beside it. The app's store gets
    the fixed name; any other store (a test's, a tool's) gets its own
    `<name>.config.db`, so two stores in one folder never share one."""
    base = str(main_path or "")
    if not base or base == ":memory:":
        return ""
    folder = os.path.dirname(os.path.abspath(base))
    name = os.path.basename(base)
    if name == "trustnode_app_store.db":
        return os.path.join(folder, CONFIG_DB_NAME)
    stem = name[:-3] if name.lower().endswith(".db") else name
    return os.path.join(folder, stem + ".config.db")


def attach_config(conn: sqlite3.Connection, main_path: str, timeout_ms: int = 3000) -> None:
    """Attach the configuration file as `cfg` (idempotent, never raises)."""
    path = config_db_path(main_path)
    if not path:
        return
    try:
        for _seq, name, _file in conn.execute("PRAGMA database_list").fetchall():
            if name == CONFIG_SCHEMA:
                return
        # ATTACH needs no lock unless an EXCLUSIVE transaction holds the file;
        # a reader must not spend its whole busy timeout finding that out.
        try:
            conn.execute("PRAGMA busy_timeout=300")
        except Exception:
            pass
        try:
            conn.execute("ATTACH DATABASE ? AS %s" % CONFIG_SCHEMA, (path,))
        finally:
            try:
                conn.execute("PRAGMA busy_timeout=%d" % int(max(0, timeout_ms)))
            except Exception:
                pass
        # WAL is set once per process (it is persistent in the file): the
        # PRAGMA needs the file's write lock, and a reader attaching while
        # a writer holds it would wait its whole busy timeout for nothing.
        if path not in _WAL_SET:
            try:
                conn.execute("PRAGMA %s.journal_mode=WAL" % CONFIG_SCHEMA)
                _WAL_SET.add(path)
            except Exception:
                pass
    except Exception:
        pass


def _qualified(sql: str, table: str) -> str:
    """Rewrite a stored CREATE TABLE statement so the table lands in `cfg`.
    sqlite_master keeps the text as written: with or without IF NOT EXISTS,
    the name bare, "quoted", [bracketed] or `backticked`."""
    import re
    text = str(sql or "").strip()
    m = re.match(r'^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:"[^"]+"|\[[^\]]+\]|`[^`]+`|[A-Za-z_][A-Za-z0-9_]*)',
                 text, re.IGNORECASE)
    if not m:
        return text
    return 'CREATE TABLE IF NOT EXISTS %s."%s"' % (CONFIG_SCHEMA, table) + text[m.end():]


def migrate_config_tables(main_path: str) -> Optional[str]:
    """Move the configuration tables out of the history file, once.

    Called at start, in the moment nothing has the store open. Idempotent and
    resumable: a table already in the configuration file with the same row
    count is skipped; a table still in main is copied (replacing the copy in
    the configuration file - a restored backup made before the split carries
    the operator's chosen configuration inside it, and it must win), then
    renamed to zz_moved_<name> in main as the undo for one release. Returns a
    note when something was moved, else None. Never raises.
    """
    try:
        if not main_path or not os.path.exists(main_path):
            return None
        cfg_path = config_db_path(main_path)
        if not cfg_path:
            return None
        t0 = time.time()
        con = sqlite3.connect(main_path, timeout=60.0)
        try:
            con.execute("ATTACH DATABASE ? AS %s" % CONFIG_SCHEMA, (cfg_path,))
            try:
                con.execute("PRAGMA %s.journal_mode=WAL" % CONFIG_SCHEMA)
            except Exception:
                pass
            in_main = {r[0]: r[1] for r in con.execute(
                "SELECT name, sql FROM main.sqlite_master WHERE type='table' AND sql IS NOT NULL")}
            to_move = [t for t in CONFIG_TABLES if t in in_main]
            if not to_move:
                return None
            moved: List[str] = []
            rows_total = 0
            for table in to_move:
                ddl = in_main[table]
                con.execute("BEGIN IMMEDIATE")
                try:
                    con.execute('DROP TABLE IF EXISTS %s."%s"' % (CONFIG_SCHEMA, table))
                    con.execute(_qualified(ddl, table))
                    cur = con.execute('INSERT INTO %s."%s" SELECT * FROM main."%s"' % (CONFIG_SCHEMA, table, table))
                    n_src = int(con.execute('SELECT COUNT(*) FROM main."%s"' % table).fetchone()[0])
                    n_dst = int(con.execute('SELECT COUNT(*) FROM %s."%s"' % (CONFIG_SCHEMA, table)).fetchone()[0])
                    if n_src != n_dst:
                        raise sqlite3.OperationalError("%s: copied %d of %d rows" % (table, n_dst, n_src))
                    # Indexes of the table, recreated in the configuration file.
                    for (idx_name, idx_sql) in con.execute(
                            "SELECT name, sql FROM main.sqlite_master WHERE type='index' AND tbl_name=? "
                            "AND sql IS NOT NULL", (table,)).fetchall():
                        low = str(idx_sql)
                        i = low.lower().find("index")
                        j = low.lower().find(idx_name.lower(), i)
                        if j > 0:
                            q = low[:i + 5] + " IF NOT EXISTS %s.\"%s\"" % (CONFIG_SCHEMA, idx_name) + low[j + len(idx_name):]
                            q = q.replace("IF NOT EXISTS IF NOT EXISTS", "IF NOT EXISTS")
                            try:
                                con.execute(q)
                            except Exception:
                                pass
                    con.execute('DROP TABLE IF EXISTS main."%s%s"' % (MOVED_PREFIX, table))
                    con.execute('ALTER TABLE main."%s" RENAME TO "%s%s"' % (table, MOVED_PREFIX, table))
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")
                    raise
                moved.append(table)
                rows_total += n_dst
            try:
                con.execute("CREATE TABLE IF NOT EXISTS %s.tn_config_meta (key TEXT PRIMARY KEY, value TEXT)" % CONFIG_SCHEMA)
                con.execute("INSERT OR REPLACE INTO %s.tn_config_meta(key, value) VALUES ('migrated_utc', ?)" % CONFIG_SCHEMA,
                            (time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),))
                con.execute("INSERT OR REPLACE INTO %s.tn_config_meta(key, value) VALUES ('moved', ?)" % CONFIG_SCHEMA,
                            (json.dumps(moved),))
                con.commit()
            except Exception:
                pass
        finally:
            con.close()
        note = ("configuration moved to its own file: %d table(s), %d row(s) in %.1f s"
                % (len(moved), rows_total, time.time() - t0))
        print("[trustnode][boot] " + note, flush=True)
        return note
    except Exception as exc:  # pragma: no cover - defensive
        print("[trustnode][boot] configuration split skipped: %s" % exc, flush=True)
        return None


def drop_moved_twins(conn: sqlite3.Connection) -> List[str]:
    """Names of configuration tables that exist in `main` (shadowing twins).
    Diagnostic for the guard; the boot never leaves one behind."""
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
    except Exception:
        return []
    return [t for t in CONFIG_TABLES if t in names]


_DDL_TABLE_RE = None
_DDL_INDEX_RE = None


def qualify_config_ddl(script: str) -> str:
    """Rewrite a schema script so every CREATE for a configuration table, and
    every CREATE INDEX on one, lands in `cfg`. The DDL text itself is kept
    as written; this is applied where the script is executed."""
    global _DDL_TABLE_RE, _DDL_INDEX_RE
    import re
    if _DDL_TABLE_RE is None:
        names = "|".join(re.escape(t) for t in CONFIG_TABLES)
        _DDL_TABLE_RE = re.compile(r"(CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+)(%s)\b" % names, re.IGNORECASE)
        _DDL_INDEX_RE = re.compile(
            r"(CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+)([A-Za-z_][A-Za-z0-9_]*)(\s+ON\s+)(%s)\b" % names,
            re.IGNORECASE)
    text = str(script or "")
    text = _DDL_TABLE_RE.sub(lambda m: "%s%s.\"%s\"" % (m.group(1), CONFIG_SCHEMA, m.group(2)), text)
    text = _DDL_INDEX_RE.sub(
        lambda m: "%s%s.\"%s\"%s\"%s\"" % (m.group(1), CONFIG_SCHEMA, m.group(2), m.group(3), m.group(4)), text)
    return text
