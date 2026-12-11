import json
from app.services import historian_filter as _hf
import os
import sqlite3
import sys
import threading
import shutil
import hashlib
import secrets
import time
import socket
import math
from urllib.parse import quote_plus

#: When this module was imported - i.e. roughly when the process started.
#: time.monotonic() alone counts from SYSTEM boot, so it cannot distinguish a
#: freshly-launched app from one running on a machine that has been up a week.
_MODULE_LOAD_MONO = time.monotonic()
from contextlib import contextmanager
from datetime import timedelta
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.tenant import get_current_tenant, normalize_tenant_id
from app.services import config_store as _cfg_store


#: One SQLite connection per thread, per database path.
#:
#: Opening this store costs 1-3 s (15.9 GB, a large WAL), so a connection is
#: opened once per thread and reused. Bounded by thread count, which is what
#: closing-every-time was trying to achieve, without paying the open cost on
#: every query.
_CONN_TLS = threading.local()

#: Store inspector (get_inspector_snapshot). A table whose highest rowid is
#: at most this many is counted exactly; above it the rowid span is reported
#: as an approximate figure. The snapshot is kept for the TTL so the pages
#: that poll it share one walk. A table without a rowid is counted under the
#: budget and reported as unknown when that runs out.
INSPECTOR_EXACT_COUNT_MAX_ID = 100_000
INSPECTOR_CACHE_TTL_S = 5.0
#: How long a caller waits for a snapshot walk already in progress when there
#: is no earlier answer to give, before it answers "measuring" instead.
INSPECTOR_WAIT_S = 2.0
INSPECTOR_COUNT_BUDGET_S = 0.5


class StoreBusy(sqlite3.OperationalError):
    """A write could not reach the store's writer within the time a caller
    can wait. An OperationalError, so every existing handler still catches
    it; the API maps it to a 503 that names the lock watchdog."""


def _thread_connection(db_path: str, *, readonly: bool = False,
                       timeout: float = 10.0) -> sqlite3.Connection:
    """This thread's connection to `db_path`, opening it the first time.

    A connection that has gone bad (closed elsewhere, database replaced) is
    discarded and reopened rather than raising at the call site.
    """
    key = ("ro:" if readonly else "rw:") + str(db_path)
    cache = getattr(_CONN_TLS, "conns", None)
    if cache is None:
        cache = {}
        _CONN_TLS.conns = cache
    conn = cache.get(key)
    if conn is not None:
        try:
            conn.execute("SELECT 1")
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            cache.pop(key, None)
    if readonly:
        uri = "file:%s?mode=ro" % str(db_path).replace(chr(92), "/")
        conn = sqlite3.connect(uri, uri=True, timeout=timeout, check_same_thread=False)
    else:
        conn = sqlite3.connect(db_path, timeout=timeout)
    conn.row_factory = sqlite3.Row
    # 2026-12-08: the configuration tables live in trustnode_config.db beside
    # the store; every connection sees them as `cfg` (config_store).
    _cfg_store.attach_config(conn, str(db_path))
    cache[key] = conn
    return conn


def _store_is_writable(db_path: str) -> bool:
    """Can SQLite actually WRITE this database?

    Not the directory, and not the file's read-only attribute. In WAL mode
    SQLite must also write the -wal and -shm sidecars, and on 2026-10-19
    those two were the ones refusing the tray user while the directory AND
    the .db itself both accepted writes:

        create a file in the dir : ok
        open the .db   r+b       : ok
        open -wal/-shm r+b       : PermissionError [Errno 13]
        sqlite write             : attempt to write a readonly database

    os.access() saw none of it - on Windows it reports the read-only
    attribute and ignores the ACL. BEGIN IMMEDIATE takes a real write lock
    and changes nothing, which is the honest question to ask.
    """
    folder = os.path.dirname(db_path)
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return False
    if not os.path.exists(db_path):
        # Nothing there yet, so the directory is the only thing that decides.
        probe = os.path.join(folder, ".tn_write_probe")
        try:
            with open(probe, "wb") as fh:
                fh.write(b"x")
            os.remove(probe)
            return True
        except OSError:
            return False
    # 2026-12-06, customer edge: this probe is the FIRST open of the store, and
    # on a 72 GB store it took 13 s to 9 min on some starts and under 1 s on
    # others, with nothing saying which part. Time each part (open, write lock,
    # page write, close) and the WAL left behind, and print them when slow, so
    # the next slow start names its own cause. Measurement only.
    t0 = time.monotonic()
    marks = []
    try:
        wal_mb = os.path.getsize(db_path + "-wal") / 1048576.0
    except OSError:
        wal_mb = 0.0

    def _mark(label: str) -> None:
        marks.append((label, time.monotonic()))

    def _report(outcome: str) -> None:
        total = time.monotonic() - t0
        if total < 1.0:
            return
        parts, prev = [], t0
        for label, at in marks:
            parts.append("%s %.1fs" % (label, at - prev))
            prev = at
        try:
            size_gb = os.path.getsize(db_path) / 1073741824.0
        except OSError:
            size_gb = 0.0
        try:
            print("[trustnode][boot] app_store: first open of the store took %.1fs (%s) - "
                  "%s; store %.1f GB, WAL at open %.1f MB"
                  % (total, ", ".join(parts) or "no step finished", outcome, size_gb, wal_mb),
                  flush=True)
        except Exception:
            pass

    step = "open"
    try:
        con = sqlite3.connect(db_path, timeout=5.0)
        _mark("open")
        step = "write lock"
        try:
            # 2026-10-30: BEGIN IMMEDIATE alone was NOT the honest question.
            # Measured on %ProgramData%\TrustNode\edge under the installer's
            # "Authenticated Users:(OI)(CI)RX":
            #
            #   BEGIN IMMEDIATE ............ OK
            #   CREATE TABLE / PRAGMA write . attempt to write a readonly database
            #
            # The lock is granted and the first real page write is refused, so
            # this guard passed and the process then died in _ensure_schema on
            # an ALTER TABLE - which the launcher shows as "Backend service did
            # not respond within 120 seconds. The service may have failed to
            # start." Only a write that touches a page answers the question.
            #
            # The ROLLBACK is what keeps it honest in the other direction:
            # nothing is left behind on a database that IS writable.
            con.execute("BEGIN IMMEDIATE")
            _mark("write lock")
            step = "page write"
            con.execute("CREATE TABLE IF NOT EXISTS _tn_write_probe(x)")
            con.execute("ROLLBACK")
            _mark("page write")
            step = "close"
        except Exception:
            _mark(step + " (failed)")
            raise
        finally:
            con.close()
            _mark("close")
        _report("writable")
        return True
    except Exception as exc:
        _report("NOT writable, stopped at %s: %s" % (step, exc))
        return False


class AppStore:
    REQUIRED_CONFIG_DOMAINS: Dict[str, Any] = {
        "app_settings": {},
        "users_access": {"users": [], "current_user": ""},
        "devices": [],
        "gateway_configurations": [],
        "database_configurations": [],
        "triggers_limits": {"collection_triggers": [], "collection_trigger_mode": "any", "trigger_rules": []},
        "dashboard_configurations": {"widgets": [], "mode": "kpi", "per_row": 2},
        "alarms_setup": {"alarms": []},
        "reporting_setup": {"filters": {}, "documents": [], "templates": [], "schedules": []},
        "tags": {"alarm_prefs": {}},
        "email_notifications": {"settings": {}, "profiles": [], "active_profile_id": ""},
        "metadata": {},
    }
    DEFAULT_LOCAL_DB_ID = "local-sqlite-default"

    def __init__(self) -> None:
        _t_ctor = time.time()
        # 2026-07-26: RLock (was Lock). With a plain Lock, any method that
        # holds the lock and calls another method that re-acquires it
        # SELF-DEADLOCKS FOREVER — the exact signature of the 11.5h overnight
        # park (lock never released, zero open sockets). RLock makes
        # same-thread re-entry legal; cross-thread semantics are unchanged.
        self._lock = threading.RLock()
        # The store inspector runs one walk at a time and keeps its last
        # answer for a moment (get_inspector_snapshot).
        self._inspector_lock = threading.Lock()
        self._inspector_cache: Dict[str, Any] = {"at": 0.0, "value": None, "lim": 0}
        # Historian telemetry (PLC writes + cloud-outbox reads + the live
        # latest-value cache) runs on a SEPARATE lock from config/scope/DB
        # state. The PLC writes ~5 rows/sec and the outbox flush fires every
        # ~0.08s; if those held self._lock, /api/health and every config read
        # would queue behind telemetry I/O (the 1.2s health stall + wedge
        # pattern). historian_readings/app_logs touch a disjoint set of rows
        # from config_documents, so they need no coordination with config —
        # only SQLite's own WAL write serialization, which this preserves.
        # 2026-07-26: RLock for the same reason as self._lock above.
        self._hist_lock = threading.RLock()
        self._cloud_schema_lock = threading.Lock()
        self._cloud_engine_lock = threading.Lock()
        self._cloud_schema_ready_keys: set[str] = set()
        self._cloud_engine_cache: dict[str, Any] = {}
        # 17 different code paths call _get_cloud_database_target on every
        # request; without a cache the lookup ran two SQL queries under the
        # global lock for every /api/* call and serialized the backend under
        # load (cloud client view spam-polling). Cache for 5 s.
        self._cloud_target_cache_lock = threading.Lock()
        self._cloud_target_cache_value: Dict[str, Any] | None = None
        self._cloud_target_cache_ts: float = 0.0
        self._cloud_target_cache_ttl: float = max(
            1.0,
            float(os.environ.get("TRUSTNODE_CLOUD_TARGET_CACHE_SECONDS", "5") or "5"),
        )
        # Operator 2026-06-23 (canonical-customer-DB routing): cache for
        # the customer-DB read target. When a customer DB is configured
        # AND verified ready, historian reads go there first; SQLite
        # only fills the "spill window" of rows newer than the last
        # successful push. See customer_database_read_target() below.
        # _customer_read_fail_counter implements the auto-fallback rail:
        # 3 consecutive read failures -> 60s SQLite-only window.
        self._customer_read_target_cache_lock = threading.Lock()
        self._customer_read_target_cache_value: Dict[str, Any] | None = None
        self._customer_read_target_cache_ts: float = 0.0
        self._customer_read_target_cache_ttl: float = max(
            1.0,
            float(os.environ.get("TRUSTNODE_CUSTOMER_READ_CACHE_SECONDS", "5") or "5"),
        )
        self._customer_read_fail_counter: int = 0
        self._customer_read_circuit_open_until_mono: float = 0.0
        # Operator override: when True, ALL historian reads stay on
        # SQLite regardless of customer DB readiness. Surfaced as an
        # admin toggle for emergencies. Persisted via app_settings.
        self._force_sqlite_reads_env = str(
            os.environ.get("TRUSTNODE_FORCE_SQLITE_READS", "")
        ).strip().lower() in {"1", "true", "yes", "on"}
        _t_path = time.time()
        self._db_path = self._resolve_db_path()
        _ms_path = (time.time() - _t_path) * 1000.0
        if _ms_path >= 250.0:
            try:
                print("[trustnode][boot] app_store: _resolve_db_path took %.1fs"
                      % (_ms_path / 1000.0), flush=True)
            except Exception:
                pass
        # Repeated-failure collapse for append_log_rows(). See
        # _throttle_log_rows: one message was writing 3,600 rows an hour.
        self._log_repeat: Dict[tuple, Dict[str, Any]] = {}
        self._log_repeat_lock = threading.Lock()

        self._stop_event = threading.Event()
        self._sync_wakeup_event = threading.Event()
        self._live_sync_wakeup_event = threading.Event()
        self._cloud_live_cache_lock = threading.Lock()
        # Fast default cadence for cloud/live products; tunable via env.
        self._sync_interval_seconds = max(
            0.2,
            float(os.environ.get("TRUSTNODE_CONFIG_SYNC_SECONDS", "0.2") or "0.2"),
        )
        self._config_pull_interval_seconds = max(
            self._sync_interval_seconds,
            float(os.environ.get("TRUSTNODE_CONFIG_PULL_SECONDS", "20") or "20"),
        )
        self._disable_config_push = str(os.environ.get("TRUSTNODE_DISABLE_CONFIG_PUSH", "")).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self._data_sync_batch_size = max(
            200,
            min(20000, int(os.environ.get("TRUSTNODE_DATA_SYNC_BATCH_SIZE", "2000") or "2000")),
        )
        self._data_sync_log_batch_size = max(
            50,
            min(5000, int(os.environ.get("TRUSTNODE_LOG_SYNC_BATCH_SIZE", "400") or "400")),
        )
        self._data_sync_log_every_n = max(
            1,
            min(20, int(os.environ.get("TRUSTNODE_LOG_SYNC_EVERY_N", "4") or "4")),
        )
        self._data_bulk_sync_interval_seconds = max(
            0.05,
            float(os.environ.get("TRUSTNODE_DATA_BULK_SYNC_SECONDS", "0.08") or "0.08"),
        )
        self._data_sync_burst_batches = max(
            1,
            min(24, int(os.environ.get("TRUSTNODE_DATA_SYNC_BURST_BATCHES", "12") or "12")),
        )
        self._data_sync_burst_seconds = max(
            0.1,
            float(os.environ.get("TRUSTNODE_DATA_SYNC_BURST_SECONDS", "1.8") or "1.8"),
        )
        self._live_fast_batch_size = max(
            500,
            min(20000, int(os.environ.get("TRUSTNODE_LIVE_FAST_BATCH_SIZE", "6000") or "6000")),
        )
        self._live_fast_initial_rows = max(
            self._live_fast_batch_size,
            min(40000, int(os.environ.get("TRUSTNODE_LIVE_FAST_INITIAL_ROWS", "12000") or "12000")),
        )
        self._live_sync_interval_seconds = max(
            0.08,
            float(os.environ.get("TRUSTNODE_LIVE_SYNC_SECONDS", "0.1") or "0.1"),
        )
        self._live_sync_burst_batches = max(
            1,
            min(24, int(os.environ.get("TRUSTNODE_LIVE_SYNC_BURST_BATCHES", "8") or "8")),
        )
        self._live_sync_burst_seconds = max(
            0.05,
            float(os.environ.get("TRUSTNODE_LIVE_SYNC_BURST_SECONDS", "0.25") or "0.25"),
        )
        self._live_source_switch_threshold_ms = max(
            500,
            int(os.environ.get("TRUSTNODE_LIVE_SOURCE_SWITCH_MS", "1500") or "1500"),
        )
        self._live_source_max_stale_ms = max(
            1200,
            int(os.environ.get("TRUSTNODE_LIVE_SOURCE_MAX_STALE_MS", "2000") or "2000"),
        )
        self._live_data_catchup_interval_seconds = max(
            0.1,
            float(os.environ.get("TRUSTNODE_LIVE_DATA_CATCHUP_SECONDS", "0.15") or "0.15"),
        )
        self._live_fast_last_local_id = 0
        self._live_fast_pending_latest: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._local_live_latest_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
        # 2026-11-03: the cache has its OWN lock. It used to share _hist_lock
        # with the historian writer, which holds that lock across its SQLite
        # wait (up to 10 s when something else holds the write lock) - so the
        # live view and the WebSocket read queued behind a blocked persist.
        self._live_cache_lock = threading.Lock()
        self._data_sync_tick = 0
        # IMPORTANT: cache MUST be keyed by tenant_id. Previously it was a
        # single shared list, so the cloud cache loop populated it under
        # one tenant context and every other tenant's HTTP read returned
        # those rows (with their own tenant_id stamped on the response).
        self._cloud_live_cache_rows_by_tenant: dict[str, list[dict[str, Any]]] = {}
        self._cloud_live_cache_updated_utc_by_tenant: dict[str, str] = {}
        self._cloud_live_cache_limit = max(
            200,
            min(5000, int(os.environ.get("TRUSTNODE_CLOUD_LIVE_CACHE_LIMIT", "1200") or "1200")),
        )
        self._cloud_live_cache_interval_seconds = max(
            0.05,
            float(os.environ.get("TRUSTNODE_CLOUD_LIVE_CACHE_SECONDS", "0.1") or "0.1"),
        )
        # Strict mirror mode keeps cloud reads sourced only from canonical mirrored
        # tables filtered by tenant_id (no unscoped fallback, no mixed-table merge).
        self._strict_cloud_mirror = str(
            os.environ.get("TRUSTNODE_STRICT_CLOUD_MIRROR", "1")
        ).strip().lower() in {"1", "true", "yes", "on"}
        self._edge_config_isolation_enabled = str(
            os.environ.get("TRUSTNODE_EDGE_CONFIG_ISOLATION", "1")
        ).strip().lower() in {"1", "true", "yes", "on"}
        # 2026-10-23: boot spent ~18s between "instantiating
        # TelemetryService" and the line below, and the log said nothing
        # about WHICH step. Timing each one costs microseconds and turns a
        # day of guessing into one boot - the WAL and the telemetry store
        # were both blamed and measured innocent before this existed.
        _t_boot = time.time()
        try:
            print("[trustnode][boot] app_store: prologue took %.1fs"
                  % (_t_boot - _t_ctor), flush=True)
        except Exception:
            pass

        def _step(name, fn):
            _t = time.time()
            try:
                fn()
            finally:
                _ms = (time.time() - _t) * 1000.0
                if _ms >= 250.0:
                    try:
                        print("[trustnode][boot] app_store: %s took %.1fs"
                              % (name, _ms / 1000.0), flush=True)
                    except Exception:
                        pass

        self._local_edge_id = self._derive_local_edge_id()
        _step("_ensure_schema", self._ensure_schema)
        _step("_ensure_required_config_domains", self._ensure_required_config_domains)
        _step("_ensure_local_edge_profile", self._ensure_local_edge_profile)
        _step("_ensure_default_database_configuration",
              self._ensure_default_database_configuration)
        try:
            print("[trustnode][boot] app_store: construction took %.1fs"
                  % (time.time() - _t_boot), flush=True)
        except Exception:
            pass
        # Operator diagnostics: when a portable EXE runs with a different
        # working directory than expected, two app_store DBs can exist
        # in parallel. Logging the absolute path on every startup makes
        # the active DB unambiguous in support sessions.
        try:
            print(f"[trustnode] app_store_db = {os.path.abspath(self._db_path)}", flush=True)
        except Exception:
            pass
        # Boot perf (2026-06-18): the four operations below (outbox compaction,
        # outbox backfill, sync-target reconciliation, lite-mirror reconciliation,
        # and report-template seeding) are all idempotent and post-schema.
        # None is needed before the first HTTP request (/api/health or otherwise)
        # — they are therefore moved to a background daemon thread so uvicorn
        # binds and starts accepting connections sooner.  The config-sync loop
        # already handles any gaps they would have filled (it runs every ~0.2 s).
        _disable_push = self._disable_config_push

        def _deferred_init(store: "AppStore") -> None:
            try:
                if not _disable_push:
                    store._compact_sync_outbox_for_domains()
                    store._backfill_outbox_for_existing_domains()
            except Exception:
                pass
            try:
                store._reconcile_sync_targets_with_config()
            except Exception:
                pass
            try:
                store._reconcile_lite_mirror_tables_once()
            except Exception:
                pass
            try:
                store._seed_and_reconcile_report_templates_once()
            except Exception:
                pass

        threading.Thread(
            target=_deferred_init,
            args=(self,),
            name="tn-appstore-deferred-init",
            daemon=True,
        ).start()
        # Boot-time mirror: republish every Lite-visible scoped doc so an
        # edge that just upgraded to a build with cloud-mirror support
        # backfills its history into Supabase WITHOUT requiring the
        # operator to open and save each dashboard / alarm / trigger one
        # by one. Idempotent (re-mirror is a versioned UPSERT) and runs in
        # a background thread so it never delays boot.
        try:
            threading.Thread(
                target=self._boot_remirror_scoped_docs_safe,
                name="tn-boot-remirror",
                daemon=True,
            ).start()
        except Exception:
            pass
        # 2026-10-30: named, so py-spy, Task Manager and a crash dump all say
        # what the thread is for. `_retention_scheduler_loop` has not run
        # retention since 2026-08-21 - it only keeps the WAL checkpointed -
        # so the name said the opposite of what it does and made it look like
        # a duplicate of tn-retention-engine.
        self._scheduler_thread = threading.Thread(
            target=self._retention_scheduler_loop, daemon=True,
            name="tn-wal-checkpoint")
        self._live_sync_thread = threading.Thread(
            target=self._live_sync_loop, daemon=True, name="tn-cloud-live-sync")
        self._cloud_live_cache_thread = threading.Thread(
            target=self._cloud_live_cache_loop, daemon=True, name="tn-cloud-cache")
        self._sync_thread = threading.Thread(
            target=self._config_sync_loop, daemon=True, name="tn-cloud-config-sync")
        self._scheduler_thread.start()
        self._live_sync_thread.start()
        self._cloud_live_cache_thread.start()
        self._sync_thread.start()
        # 2026-07-26: lock-starvation detector. A 12h soak caught app_store's
        # lock held for 11.5 HOURS (historian writer + distribution + all API
        # handlers parked; zero open network sockets => an internal deadlock,
        # not a slow cloud call) — and nothing in the process could say WHO
        # held it. This thread probes the lock every 60 s; if it can't acquire
        # within 45 s it dumps EVERY thread's stack to the log (rate-limited
        # to one dump per 10 min), so the next starvation names its holder.
        threading.Thread(target=self._lock_starvation_watchdog,
                         name="tn-lock-watchdog", daemon=True).start()

    def _lock_starvation_watchdog(self) -> None:
        # Operator 2026-08-21: the old probe (start +120 s, 45 s acquire timeout,
        # 10-min dump rate limit) never caught the holds that actually hurt —
        # the 30-40 s boot lock storm nor the 3-6 s burst holds that, with the
        # UI polling, exhausted the threadpool (231 threads) and made the
        # backend look dead. Now: start +45 s, probe every 10 s with a 6 s
        # acquire timeout, dump at most every 120 s, and name the HOLDER
        # candidates first (threads inside app_store that are not themselves
        # waiting at a `with self._lock` line), then the waiters.
        import sys as _sys
        import traceback as _tb
        last_dump = 0.0
        try:
            probe_s = float(os.environ.get("TRUSTNODE_LOCK_WATCHDOG_PROBE_S", "10") or "10")
            starve_s = float(os.environ.get("TRUSTNODE_LOCK_WATCHDOG_STARVE_S", "6") or "6")
        except Exception:
            probe_s, starve_s = 10.0, 6.0
        time.sleep(45)  # let boot settle
        while True:
            try:
                starved = None
                for label, lk in (("config._lock", self._lock),
                                  ("historian._hist_lock", self._hist_lock)):
                    got = lk.acquire(timeout=starve_s)
                    if got:
                        lk.release()
                    else:
                        starved = label
                        break
                if starved is None:
                    time.sleep(probe_s)
                    continue
                now = time.monotonic()
                if now - last_dump < 120:
                    time.sleep(probe_s)
                    continue
                last_dump = now
                names = {t.ident: t.name for t in threading.enumerate()}
                holders, waiters = [], []
                for tid, frame in _sys._current_frames().items():
                    try:
                        frames = _tb.extract_stack(frame, limit=14)
                    except Exception:
                        continue
                    in_store = any("app_store" in (f.filename or "") for f in frames)
                    if not in_store:
                        continue
                    last = frames[-1]
                    waiting = "with self._lock" in (last.line or "") or "with self._hist_lock" in (last.line or "") \
                        or (last.name == "acquire") or ("_lock.acquire" in (last.line or ""))
                    desc = " <- ".join(f"{os.path.basename(f.filename)}:{f.lineno}:{f.name}" for f in reversed(frames[-8:]))
                    (waiters if waiting else holders).append(f"{names.get(tid, tid)}: {desc}")
                print(f"[trustnode][lock-watchdog] {starved} STARVED >{starve_s:.0f}s — "
                      f"{len(holders)} holder candidate(s), {len(waiters)} waiter(s), "
                      f"{threading.active_count()} threads total", flush=True)
                for h in holders[:6]:
                    print(f"[trustnode][lock-watchdog] HOLDER? {h}", flush=True)
                for w in waiters[:8]:
                    print(f"[trustnode][lock-watchdog] waiter  {w}", flush=True)
            except Exception:
                time.sleep(probe_s)

    def _cloud_target_schema_key(self, cloud: dict[str, Any], schema: str) -> str:
        return "|".join(
            [
                str(cloud.get("host") or "").strip().lower(),
                str(cloud.get("port") or "").strip(),
                str(cloud.get("database") or "").strip().lower(),
                str(cloud.get("username") or "").strip().lower(),
                str(schema or "public").strip().lower(),
            ]
        )

    def _canonical_json(self, payload: Any) -> str:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def _strip_runtime_fields_for_config_sync(self, payload: Any) -> Any:
        transient_keys = {
            "saved_utc",
            "connection_ok",
            "ping_ok",
            "port_ok",
            "protocol_ok",
            "last_test",
            "last_check_utc",
            "db_write_count",
            "db_pending_count",
            "db_last_write_utc",
            "db_last_error",
            "last_error",
            "running",
            "transient",
            "collection_blocked",
            "collection_block_reason",
        }
        if isinstance(payload, dict):
            out: Dict[str, Any] = {}
            for k, v in payload.items():
                key = str(k)
                if key in transient_keys:
                    continue
                out[key] = self._strip_runtime_fields_for_config_sync(v)
            return out
        if isinstance(payload, list):
            return [self._strip_runtime_fields_for_config_sync(v) for v in payload]
        return payload

    def _load_previous_scoped_payload(self, scope_key: str, domain: str) -> Any:
        """Read the previous payload for (scope_key, domain) without mutating
        anything. Returns parsed JSON or None when there's no prior row.
        Used by stabilisers that need to compare new-vs-old shape before
        committing a write."""
        try:
            # 2026-11-03: a READ. It used to take the store's global lock, so it waited behind every write - and a write waits up to 10 s for SQLite. Reads run on the read-only handle and never wait for a writer (WAL).
            with self._connect_readonly() as conn:
                row = conn.execute(
                    "SELECT payload_json FROM config_documents_scoped "
                    "WHERE scope_key = ? AND domain = ?",
                    (str(scope_key or ""), str(domain or "")),
                ).fetchone()
            if not row:
                return None
            return json.loads(str(row["payload_json"] or "null"))
        except Exception:
            return None

    def _stabilise_gateway_ids_by_plc_ip(
        self,
        *,
        new_payload: Any,
        prev_payload: Any,
    ) -> Any:
        """When the operator deletes a gateway and adds one back at the same
        plc_ip (+ gateway_type), reuse the previous id. Widgets, alarms and
        triggers reference gateways by id; without this, every re-create
        leaves dashboards pointing at a dead id.

        Conservative — only rewrites the id when there's exactly one
        unambiguous match on (plc_ip, gateway_type). Same-id passthrough is
        preserved, so editing an existing gateway never triggers a rewrite.
        """
        if not isinstance(new_payload, list) or not isinstance(prev_payload, list):
            return new_payload
        prev_by_id: Dict[str, Dict[str, Any]] = {}
        for g in prev_payload:
            if isinstance(g, dict):
                gid = str(g.get("id") or "").strip()
                if gid:
                    prev_by_id[gid] = g
        new_ids = {str(g.get("id") or "").strip() for g in new_payload if isinstance(g, dict)}
        # A "removed" gateway is one whose id is in prev but not in new.
        removed: list[Dict[str, Any]] = []
        for gid, g in prev_by_id.items():
            if gid not in new_ids:
                removed.append(g)
        if not removed:
            return new_payload

        def _norm_ip(x: Any) -> str:
            return str(x or "").strip()

        def _norm_type(x: Any) -> str:
            return str(x or "").strip().lower()

        # Group removed by (plc_ip, gateway_type) for ambiguity check.
        removed_by_key: Dict[Tuple[str, str], list[str]] = {}
        for g in removed:
            ip = _norm_ip(g.get("plc_ip"))
            gt = _norm_type(g.get("gateway_type"))
            if not ip:
                continue
            removed_by_key.setdefault((ip, gt), []).append(str(g.get("id") or "").strip())

        # Walk new entries; for each one whose id is NOT in prev (truly new),
        # check whether a single removed gateway matches the same key.
        result: list[Any] = []
        for g in new_payload:
            if not isinstance(g, dict):
                result.append(g)
                continue
            gid = str(g.get("id") or "").strip()
            if gid and gid in prev_by_id:
                result.append(g)
                continue
            ip = _norm_ip(g.get("plc_ip"))
            gt = _norm_type(g.get("gateway_type"))
            if not ip:
                result.append(g)
                continue
            candidates = removed_by_key.get((ip, gt)) or []
            if len(candidates) == 1:
                stable_id = candidates[0]
                rewritten = dict(g)
                rewritten["id"] = stable_id
                # Drop the consumed removed id so we don't re-use it twice.
                removed_by_key[(ip, gt)] = []
                result.append(rewritten)
            else:
                result.append(g)
        return result

    def _get_or_create_cloud_engine(self, cloud: dict[str, Any], schema: str) -> tuple[Any, str]:
        from sqlalchemy import create_engine  # type: ignore

        key = self._cloud_target_schema_key(cloud, schema)
        with self._cloud_engine_lock:
            cached = self._cloud_engine_cache.get(key)
            if cached is not None:
                return cached, key
            url = self._build_pg_sqlalchemy_url(
                str(cloud.get("host") or ""),
                int(cloud.get("port") or 5432),
                str(cloud.get("database") or "postgres"),
                str(cloud.get("username") or ""),
                str(cloud.get("password") or ""),
            )
            connect_args = {
                "sslmode": "require" if cloud.get("tls", True) else "disable",
                "connect_timeout": max(1, int(os.environ.get("TRUSTNODE_CLOUD_DB_CONNECT_TIMEOUT_SECONDS", "6") or "6")),
                "prepare_threshold": None,
                "options": os.environ.get(
                    "TRUSTNODE_CLOUD_DB_OPTIONS",
                    "-c lock_timeout=1200ms -c statement_timeout=4500ms",
                ),
            }
            # Pool sizing: the data-sync workers + control-plane reads
            # (when running in cloud-canonical mode) + the Lite mirror
            # all share this engine. Bumped from 4+4 to 8+12 (max 20)
            # to ride out portal-page-load bursts that fire ~10 cp_*
            # endpoints in parallel without exhausting the pool.
            #
            # 2026-10-20: the previous comment here said "the Supabase Pooler
            # can comfortably hold ~30 concurrent connections per project;
            # we're well under that" at 8 + 12 = 20. The pooler disagreed:
            #
            #   FATAL: (EMAXCONNSESSION) max clients reached in session mode
            #          max clients are limited to pool_size: 15
            #
            # So the edge alone could ask for more than the project allows,
            # and once it did the forwarder could not get a connection at
            # all: it pushed ZERO rows while collection produced 110/s, the
            # failures surfaced as deadlocks, and the operator got a backlog
            # warning every cycle on a growing queue.
            #
            # 4 + 4 leaves most of the 15 for everything else that shares the
            # project - Lite, the portal, the report mirror, an operator with
            # psql. A forwarder doing batched inserts is sequential; it has
            # never needed eight connections, and running out of them costs
            # far more than queueing for one.
            pool_size = int(os.environ.get("TRUSTNODE_CLOUD_DB_POOL_SIZE", "4") or "4")
            max_overflow = int(os.environ.get("TRUSTNODE_CLOUD_DB_MAX_OVERFLOW", "4") or "4")
            engine = create_engine(
                url,
                pool_pre_ping=True,
                pool_size=pool_size,
                max_overflow=max_overflow,
                pool_recycle=300,
                pool_timeout=10,  # don't wait forever if pool is exhausted
                connect_args=connect_args,
            )
            stale_keys = [k for k in self._cloud_engine_cache.keys() if k != key]
            for stale_key in stale_keys:
                stale_engine = self._cloud_engine_cache.pop(stale_key, None)
                if stale_engine is None:
                    continue
                try:
                    stale_engine.dispose()
                except Exception:
                    pass
            self._cloud_engine_cache[key] = engine
            return engine, key

    def _configured_tenant_id(self) -> str:
        forced = normalize_tenant_id(str(os.environ.get("TRUSTNODE_TENANT_ID") or "").strip())
        if forced and forced != "default":
            return forced
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT payload_json FROM config_documents WHERE domain = 'app_settings' LIMIT 1"
                ).fetchone()
            payload = json.loads(str(row["payload_json"] or "{}")) if row else {}
            if isinstance(payload, dict):
                realm = str(payload.get("tenant_login_realm") or payload.get("tenant_id") or "").strip()
                normalized = normalize_tenant_id(realm)
                if normalized and normalized != "default":
                    return normalized
        except Exception:
            pass
        return "default"

    def _current_tenant_id(self) -> str:
        request_tenant = normalize_tenant_id(get_current_tenant())
        if request_tenant and request_tenant != "default":
            return request_tenant
        configured_tenant = self._configured_tenant_id()
        if configured_tenant and configured_tenant != "default":
            return configured_tenant
        return request_tenant or "default"

    def _prefer_cloud_reads(self) -> bool:
        env_value = str(os.environ.get("TRUSTNODE_PREFER_CLOUD_READS", "")).strip().lower()
        if env_value in {"1", "true", "yes", "on"}:
            return True
        if env_value in {"0", "false", "no", "off"}:
            return False
        try:
            # 2026-11-02: this went through get_config_domain - the global
            # lock and the writer handle - 47 times in one report render.
            # The cached read is the same document.
            settings = self._get_app_settings()
            endpoint_mode = str((settings or {}).get("endpoint_mode") or "").strip().lower()
            if endpoint_mode == "cloud":
                return True
        except Exception:
            pass
        return False

    def _derive_local_edge_id(self) -> str:
        raw_host = (
            str(os.environ.get("COMPUTERNAME") or "").strip()
            or str(os.environ.get("HOSTNAME") or "").strip()
            or str(socket.gethostname() or "").strip()
            or "local"
        )
        safe = "".join(ch.lower() if ch.isalnum() else "-" for ch in raw_host).strip("-")
        safe = safe or "local"
        if not safe.startswith("edge-"):
            safe = f"edge-{safe}"
        return safe[:64]

    # Weighted byte-count for one scope. Used to compare scopes when
    # deciding whether to adopt the richer one. Higher = more
    # operator-configured data.
    _SCOPE_DOMAIN_WEIGHTS = {
        "gateway_configurations":   4.0,
        "devices":                  4.0,
        "triggers_limits":          3.0,
        "alarms_setup":             2.0,
        "dashboard_configurations": 2.0,
        "users_access":             2.0,
        "database_configurations":  1.0,
        "power_management_config":  1.0,
        "reporting_setup":          1.0,
    }

    def _score_edge_scope(self, conn: sqlite3.Connection,
                          tenant_id: str, customer_id: str, edge_id: str) -> float:
        """Return a weighted byte-count for the scope (tenant, customer,
        edge). Used to compare two candidate scopes and pick the richer
        one. Returns 0.0 when the scope has no shared-domain rows.
        """
        skey = f"{tenant_id}|{customer_id}|{edge_id}"
        try:
            rows = conn.execute(
                "SELECT domain, length(payload_json) AS bytes "
                "FROM config_documents_scoped WHERE scope_key = ?",
                (skey,),
            ).fetchall()
        except Exception:
            return 0.0
        total = 0.0
        for r in rows:
            d = str(r["domain"] or "")
            b = int(r["bytes"] or 0)
            if b <= 4:  # "[]" or "{}" trivial
                continue
            total += b * self._SCOPE_DOMAIN_WEIGHTS.get(d, 0.5)
        return total

    def _find_richest_existing_edge_scope(self, conn: sqlite3.Connection) -> tuple[str, str, str] | None:
        """Operator 2026-06-18 (data-loss fix): when this edge starts up
        with a stale or empty edge_id, scan config_documents_scoped for
        ANY existing scope-key whose (tenant, customer, edge) triple
        carries real data for the SHARED edge domains (devices,
        gateway_configurations, triggers_limits, etc.).

        Returns (tenant_id, customer_id, edge_id) of the richest such
        scope, or None if no usable existing data was found. The caller
        adopts that edge_id so the customer sees their existing
        configuration instead of an empty workspace.

        Without this, a customer with months of configured gateways +
        devices + triggers had them silently invisibilized whenever the
        edge_id flipped (activation refresh, hostname change, schema
        migration) — the data was still in SQLite at the OLD scope key
        but the running app only looked at the NEW scope key.
        """
        try:
            shared_domains = tuple(self._SCOPE_DOMAIN_WEIGHTS.keys())
            placeholders = ",".join(["?"] * len(shared_domains))
            rows = conn.execute(
                f"""
                SELECT scope_key, domain, length(payload_json) AS bytes
                FROM config_documents_scoped
                WHERE domain IN ({placeholders})
                """,
                shared_domains,
            ).fetchall()
            score_by_scope: dict[str, float] = {}
            for row in rows:
                skey = str(row["scope_key"] or "")
                domain = str(row["domain"] or "")
                # Only consider shared (3-segment) scope keys here.
                if skey.count("|") != 2:
                    continue
                b = int(row["bytes"] or 0)
                if b <= 4:  # "[]" / "{}" trivial
                    continue
                score_by_scope[skey] = (
                    score_by_scope.get(skey, 0.0)
                    + b * self._SCOPE_DOMAIN_WEIGHTS.get(domain, 0.5)
                )
            if not score_by_scope:
                return None
            best_scope = max(score_by_scope.items(), key=lambda kv: kv[1])[0]
            parts = best_scope.split("|")
            if len(parts) != 3:
                return None
            return parts[0], parts[1], parts[2]
        except Exception:
            return None

    def _ensure_local_edge_profile(self) -> None:
        """Set edge_id on first run. CRITICAL: never silently REPLACE
        an existing edge_id, because the per-edge scope_key carries
        every device / gateway / trigger / alarm config — flipping the
        id strands the customer's data at the old scope. Two cases:

          1. edge_id already set (anything non-empty, INCLUDING the
             legacy 'edge-01') → keep it untouched. We do NOT rewrite
             customer state from this function anymore.
          2. Empty DB / no app_settings row yet (truly first run) →
             try to ADOPT an existing edge_id from another scope in
             the SAME SQLite (so users who imported a workspace see
             their data at the right scope), else fall back to the
             hostname-derived self._local_edge_id.

        The read-time fallback (find_visible_scope_with_data, used by
        get_bootstrap_scoped) is responsible for finding the customer's
        actual configuration when scope_key shape changed across
        versions. That path is purely read-only — never modifies the
        SQLite. This keeps "the software must never delete or modify
        the customer's data" as a hard invariant.
        """
        now = self._utc_now()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT payload_json, version FROM config_documents WHERE domain = ?",
                    ("app_settings",),
                ).fetchone()
                payload: Dict[str, Any] = {}
                version = 1
                if row:
                    version = int(row["version"] or 1)
                    try:
                        raw = json.loads(str(row["payload_json"] or "{}"))
                        if isinstance(raw, dict):
                            payload = raw
                    except Exception:
                        payload = {}
                edge_profile = payload.get("edge_profile")
                if not isinstance(edge_profile, dict):
                    edge_profile = {}
                current_edge_id = str(edge_profile.get("edge_id") or "").strip()
                # Case 1: any existing edge_id — leave it untouched.
                # The read-time scope fallback handles cross-version
                # scope mismatches without writes.
                if current_edge_id:
                    return
                # Case 2: empty edge_id, try to recover by adopting the
                # richest existing scope.
                adopted: tuple[str, str, str] | None = self._find_richest_existing_edge_scope(conn)
                if adopted:
                    adopted_tenant, adopted_customer, adopted_edge = adopted
                    try:
                        print(
                            f"[trustnode][boot] adopting existing edge_id={adopted_edge!r} "
                            f"(tenant={adopted_tenant!r} customer={adopted_customer!r}) "
                            f"so prior gateway/device/trigger data stays visible",
                            flush=True,
                        )
                    except Exception:
                        pass
                    edge_profile["edge_id"] = adopted_edge
                    # Mirror customer_id into the canonical fields so
                    # _build_scope_key resolves to the same scope.
                    if adopted_customer and adopted_customer != "-":
                        edge_profile["linked_customer_id"] = adopted_customer
                        if not payload.get("customer_id"):
                            payload["customer_id"] = adopted_customer
                # Case 3: empty DB — first-ever boot. Use hostname id.
                else:
                    edge_profile["edge_id"] = self._local_edge_id
                edge_profile["edge_name"] = str(edge_profile.get("edge_name") or edge_profile["edge_id"])
                edge_profile["description"] = str(edge_profile.get("description") or "")
                edge_profile["location"] = str(edge_profile.get("location") or "")
                edge_profile["machine_group"] = str(edge_profile.get("machine_group") or "")
                payload["edge_profile"] = edge_profile
                next_version = max(1, version + 1)
                conn.execute(
                    """
                    INSERT INTO config_documents(domain, payload_json, version, updated_utc)
                    VALUES(?, ?, ?, ?)
                    ON CONFLICT(domain) DO UPDATE SET
                      payload_json = excluded.payload_json,
                      version = excluded.version,
                      updated_utc = excluded.updated_utc
                    """,
                    ("app_settings", json.dumps(payload), next_version, now),
                )

    def get_config_domain(self, domain: str, default: Any | None = None) -> Any:
        name = str(domain or "").strip()
        if not name:
            return {} if default is None else default
        # 2026-11-03: a READ. It used to take the store's global lock, so it waited behind every write - and a write waits up to 10 s for SQLite. Reads run on the read-only handle and never wait for a writer (WAL).
        with self._connect_readonly() as conn:
            row = conn.execute(
                "SELECT payload_json FROM config_documents WHERE domain = ?",
                (name,),
            ).fetchone()
        if not row:
            return {} if default is None else default
        try:
            payload = json.loads(str(row["payload_json"] or "null"))
        except Exception:
            return {} if default is None else default
        return payload if payload is not None else ({} if default is None else default)

    def _ensure_cloud_schema_once(self, engine: Any, schema: str, target_key: str) -> None:
        if target_key in self._cloud_schema_ready_keys:
            return
        with self._cloud_schema_lock:
            if target_key in self._cloud_schema_ready_keys:
                return
            from sqlalchemy import text  # type: ignore

            # 2026-10-20: skip the whole DDL pass when the schema is already
            # current. This set is per PROCESS, so every restart re-ran the
            # bootstrap - and `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` takes
            # an AccessExclusiveLock EVEN WHEN THE COLUMN EXISTS. Against a
            # 51 GB plc_readings that collided with our own forwarder:
            #
            #   deadlock detected
            #   Process A waits for RowExclusiveLock   ... INSERT plc_readings
            #   Process B waits for AccessExclusiveLock ... blocked by A
            #
            # The deadlock aborts the whole data-sync transaction, so the
            # forwarder pushed ZERO rows while collection produced 110/s and
            # the backlog grew without bound.
            #
            # Reading the catalogue takes no lock at all, so the common case
            # (schema already correct) now costs one cheap SELECT and cannot
            # block anything.
            try:
                with engine.connect() as probe:
                    have_cols = set(probe.execute(text(
                        "SELECT table_name || '.' || column_name "
                        "FROM information_schema.columns WHERE table_schema = :s"),
                        {"s": schema}).scalars().all())
                required = {
                    "historian_readings.local_id", "historian_readings.tenant_id",
                    "historian_readings.tag_name", "historian_readings.ts_utc",
                    "plc_readings.local_id", "plc_readings.tenant_id",
                    "plc_readings.tag_name", "plc_readings.ts_utc",
                    "live_latest.tenant_id", "live_latest.tag_name",
                }
                if required.issubset(have_cols):
                    self._cloud_schema_ready_keys.add(target_key)
                    return
            except Exception:
                pass            # cannot tell -> fall through and do the DDL

            with engine.begin() as conn:
                if schema != "public":
                    conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
                conn.execute(
                    text(
                        f"""
                        CREATE TABLE IF NOT EXISTS "{schema}"."historian_readings" (
                          id BIGSERIAL PRIMARY KEY,
                          local_id BIGINT NOT NULL,
                          tenant_id TEXT NOT NULL DEFAULT 'default',
                          ts_utc TIMESTAMPTZ NOT NULL,
                          gateway_id TEXT NULL,
                          gateway_name TEXT NULL,
                          device_name TEXT NULL,
                          plc_ip TEXT NULL,
                          database_name TEXT NULL,
                          tag_name TEXT NOT NULL,
                          value DOUBLE PRECISION NULL,
                          quality INTEGER NULL,
                          quality_label TEXT NULL,
                          source TEXT NULL,
                          created_utc TIMESTAMPTZ NULL
                        )
                        """
                    )
                )
                conn.execute(
                    text(
                        f"""
                        CREATE TABLE IF NOT EXISTS "{schema}"."plc_readings" (
                          id BIGSERIAL PRIMARY KEY,
                          local_id BIGINT NOT NULL,
                          tenant_id TEXT NOT NULL DEFAULT 'default',
                          ts_utc TIMESTAMPTZ NOT NULL,
                          gateway_id TEXT NULL,
                          gateway_name TEXT NULL,
                          device_name TEXT NULL,
                          plc_ip TEXT NULL,
                          database_name TEXT NULL,
                          tag_name TEXT NOT NULL,
                          value DOUBLE PRECISION NULL,
                          quality INTEGER NULL,
                          quality_label TEXT NULL,
                          source TEXT NULL,
                          created_utc TIMESTAMPTZ NULL
                        )
                        """
                    )
                )
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS local_id BIGINT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS tenant_id TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS gateway_id TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS gateway_name TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS device_name TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS plc_ip TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS database_name TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS tag_name TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS quality INTEGER'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS quality_label TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS source TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" ADD COLUMN IF NOT EXISTS created_utc TIMESTAMPTZ'))
                # 2026-07-26: STRING-typed tags + PLC-declared type in the cloud
                # historian tables (the data-sync INSERTs now carry both).
                for _tbl in ("historian_readings", "plc_readings"):
                    conn.execute(text(f'ALTER TABLE "{schema}"."{_tbl}" ADD COLUMN IF NOT EXISTS value_text TEXT'))
                    conn.execute(text(f'ALTER TABLE "{schema}"."{_tbl}" ADD COLUMN IF NOT EXISTS data_type TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."historian_readings" DROP CONSTRAINT IF EXISTS "historian_readings_local_id_key"'))
                conn.execute(text(f'ALTER TABLE "{schema}"."plc_readings" DROP CONSTRAINT IF EXISTS "plc_readings_local_id_key"'))
                conn.execute(text(f'ALTER TABLE "{schema}"."app_logs" DROP CONSTRAINT IF EXISTS "app_logs_local_id_key"'))
                conn.execute(text(f'DROP INDEX IF EXISTS "{schema}"."ux_plc_local_id"'))
                conn.execute(text(f'DROP INDEX IF EXISTS "{schema}"."ux_hist_local_id"'))
                conn.execute(text(f'DROP INDEX IF EXISTS "{schema}"."ux_logs_local_id"'))
                conn.execute(
                    text(
                        f'CREATE UNIQUE INDEX IF NOT EXISTS "ux_plc_tenant_gateway_local_id" ON "{schema}"."plc_readings"(tenant_id, gateway_id, local_id)'
                    )
                )
                conn.execute(text(f'CREATE INDEX IF NOT EXISTS "ix_plc_tenant_ts" ON "{schema}"."plc_readings"(tenant_id, ts_utc DESC)'))

                # Compatibility migration for pre-local_id deployments.
                conn.execute(text(f'ALTER TABLE "{schema}"."historian_readings" ADD COLUMN IF NOT EXISTS tenant_id TEXT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."historian_readings" ADD COLUMN IF NOT EXISTS local_id BIGINT'))
                conn.execute(
                    text(
                        f'CREATE UNIQUE INDEX IF NOT EXISTS "ux_hist_tenant_gateway_local_id" ON "{schema}"."historian_readings"(tenant_id, gateway_id, local_id)'
                    )
                )
                conn.execute(text(f'CREATE INDEX IF NOT EXISTS "ix_hist_tenant_ts" ON "{schema}"."historian_readings"(tenant_id, ts_utc DESC)'))
                conn.execute(
                    text(
                        f'CREATE INDEX IF NOT EXISTS "ix_hist_tenant_gw_tag_localid" ON "{schema}"."historian_readings"(tenant_id, gateway_id, tag_name, local_id DESC, id DESC)'
                    )
                )

                conn.execute(
                    text(
                        f"""
                        CREATE TABLE IF NOT EXISTS "{schema}"."app_logs" (
                          id BIGSERIAL PRIMARY KEY,
                          local_id BIGINT NOT NULL,
                          tenant_id TEXT NOT NULL DEFAULT 'default',
                          ts_utc TIMESTAMPTZ NOT NULL,
                          level TEXT NOT NULL,
                          category TEXT NOT NULL,
                          message TEXT NOT NULL,
                          gateway_id TEXT NULL,
                          gateway_name TEXT NULL,
                          device_name TEXT NULL,
                          database_name TEXT NULL,
                          created_utc TIMESTAMPTZ NULL
                        )
                        """
                    )
                )
                conn.execute(text(f'ALTER TABLE "{schema}"."app_logs" ADD COLUMN IF NOT EXISTS local_id BIGINT'))
                conn.execute(text(f'ALTER TABLE "{schema}"."app_logs" ADD COLUMN IF NOT EXISTS tenant_id TEXT'))
                conn.execute(
                    text(
                        f'CREATE UNIQUE INDEX IF NOT EXISTS "ux_logs_tenant_gateway_local_id" ON "{schema}"."app_logs"(tenant_id, gateway_id, local_id)'
                    )
                )
                conn.execute(text(f'CREATE INDEX IF NOT EXISTS "ix_logs_tenant_ts" ON "{schema}"."app_logs"(tenant_id, ts_utc DESC)'))

                conn.execute(
                    text(
                        f"""
                        CREATE TABLE IF NOT EXISTS "{schema}"."live_latest" (
                          tenant_id TEXT NOT NULL DEFAULT 'default',
                          gateway_id TEXT NOT NULL DEFAULT '',
                          tag_name TEXT NOT NULL,
                          ts_utc TIMESTAMPTZ NOT NULL,
                          source TEXT NULL,
                          gateway_name TEXT NULL,
                          device_name TEXT NULL,
                          plc_ip TEXT NULL,
                          database_name TEXT NULL,
                          value DOUBLE PRECISION NULL,
                          quality INTEGER NULL,
                          quality_label TEXT NULL,
                          updated_utc TIMESTAMPTZ NULL,
                          PRIMARY KEY(tenant_id, gateway_id, tag_name)
                        )
                        """
                    )
                )
                conn.execute(text(f'ALTER TABLE "{schema}"."live_latest" ADD COLUMN IF NOT EXISTS tenant_id TEXT'))
                try:
                    conn.execute(text(f'ALTER TABLE "{schema}"."live_latest" DROP CONSTRAINT IF EXISTS live_latest_pkey'))
                except Exception:
                    pass
                try:
                    conn.execute(text(f'ALTER TABLE "{schema}"."live_latest" ADD PRIMARY KEY (tenant_id, gateway_id, tag_name)'))
                except Exception:
                    pass
                conn.execute(text(f'CREATE UNIQUE INDEX IF NOT EXISTS "ux_live_latest_tenant_gateway_tag" ON "{schema}"."live_latest"(tenant_id, gateway_id, tag_name)'))
                conn.execute(text(f'CREATE INDEX IF NOT EXISTS "ix_live_latest_ts" ON "{schema}"."live_latest"(ts_utc DESC)'))
                conn.execute(text(f'CREATE INDEX IF NOT EXISTS "ix_live_latest_tenant_ts" ON "{schema}"."live_latest"(tenant_id, ts_utc DESC)'))
            self._cloud_schema_ready_keys.add(target_key)

    #: A legacy store larger than this is USED WHERE IT IS rather than
    #: copied into %ProgramData%. Override with TRUSTNODE_MIGRATE_MAX_MB.
    _MIGRATE_MAX_MB = 512

    def _adopt_legacy_store(self, new_path: str) -> str:
        """Decide what to do about a pre-%ProgramData% database.

        Returns the path the store should actually open.

        2026-10-07, reported: the new build "fail to start, backend did not
        started" on a computer that had an older version. This is why. The
        old shape was a bare `shutil.copy2(legacy, new)` run at IMPORT time,
        so nothing answered /api/health until the whole file had been
        duplicated. Measured on a 4.96 GB store: 36 s to first health on a
        warm NVMe, against 5 s once migrated. The desktop shell gives up at
        120 s with "Backend service did not respond", and on a plant PC with
        slower storage - and Defender scanning a 5 GB write - that copy runs
        for minutes. A fresh machine has no legacy store and never does any
        of this, which is why it only ever broke on upgrades. The packaged
        --boot-probe sets TRUSTNODE_APP_STORE_PATH, so it takes the branch
        above and never saw this at all.

        Three rules now:

        * A big store is ADOPTED IN PLACE. Nothing is copied, boot is
          instant, and no data moves - which is also the safest thing to do
          with the only copy of a customer's history. Fresh installs still
          start life in %ProgramData% under the installer's ACL.
        * A small one is still copied, but ATOMICALLY: into `.migrating`,
          then os.replace(). The old code could leave a half-written file
          that EXISTS, so the next boot skipped the migration and opened a
          TRUNCATED database. That is silent corruption, not a slow start.
        * Anything unexpected - no space, no permission, a failed copy -
          falls back to the legacy file. An app that boots on its real data
          beats one that boots on a partial copy, or not at all.
        """
        legacy = os.path.join(os.path.expanduser("~"), ".trustnode_edge",
                              "data", "trustnode_app_store.db")
        try:
            if not os.path.exists(legacy) or os.path.exists(new_path):
                return new_path
            size = os.path.getsize(legacy)
        except OSError:
            return new_path

        try:
            cap_mb = float(os.environ.get("TRUSTNODE_MIGRATE_MAX_MB", "")
                           or self._MIGRATE_MAX_MB)
        except ValueError:
            cap_mb = float(self._MIGRATE_MAX_MB)
        size_mb = size / 1048576.0

        if size_mb > cap_mb:
            print("[trustnode] app store: using the existing database at %s "
                  "(%.0f MB). Copying it into %s would delay startup past "
                  "the launcher's budget, so it stays where it is."
                  % (legacy, size_mb, os.path.dirname(new_path)), flush=True)
            return legacy

        try:
            free = shutil.disk_usage(os.path.dirname(new_path)).free
            if free < size * 1.2:
                print("[trustnode] WARN: app store migration skipped - %s has "
                      "%.0f MB free and the database needs %.0f MB. Using %s."
                      % (os.path.dirname(new_path), free / 1048576.0,
                         size_mb * 1.2, legacy), flush=True)
                return legacy
        except Exception as exc:                        # noqa: BLE001
            print("[trustnode] WARN: could not check free space (%s); using %s"
                  % (exc, legacy), flush=True)
            return legacy

        staging = new_path + ".migrating"
        try:
            if os.path.exists(staging):
                os.remove(staging)
            shutil.copy2(legacy, staging)
            os.replace(staging, new_path)
            print("[trustnode] migrated app store from %s -> %s (%.0f MB)"
                  % (legacy, new_path, size_mb), flush=True)
            return new_path
        except Exception as exc:                        # noqa: BLE001
            print("[trustnode] WARN: app store migration failed (%s); using %s"
                  % (exc, legacy), flush=True)
            try:
                if os.path.exists(staging):
                    os.remove(staging)
            except OSError:
                pass
            return legacy

    def _resolve_db_path(self) -> str:
        # Resolution order (operator 2026-06-18):
        #   1. TRUSTNODE_APP_STORE_PATH env var (explicit override)
        #   2. TRUSTNODE_DATA_DIR env var (legacy)
        #   3. Windows: %ProgramData%\TrustNode\edge\trustnode_app_store.db
        #      (set by the installer with restrictive ACL so casual users
        #      can't open the DB in a SQLite editor)
        #   4. Linux/Mac: ~/.trustnode_edge/data/trustnode_app_store.db
        #
        # The %ProgramData% move + ACL is the Phase 2b protection — it
        # stops a customer's regular Windows user from editing the SQLite
        # to flip license flags. An Administrator can still get in; the
        # license SIGNATURE (Phase 2a) catches tampering even at that level.
        env_path = os.environ.get("TRUSTNODE_APP_STORE_PATH", "").strip()
        if env_path:
            base = env_path
        else:
            data_dir = os.environ.get("TRUSTNODE_DATA_DIR", "").strip()
            # Whether this location is the DEFAULT or one the operator named.
            # Only a defaulted location may adopt a legacy database: an
            # explicit TRUSTNODE_DATA_DIR means "use this workspace", never
            # "copy my old data into it" - and a test or a build probe that
            # points at a scratch dir must never pull in a multi-gigabyte
            # production store.
            defaulted = not data_dir
            if not data_dir:
                if sys.platform == "win32":
                    program_data = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
                    data_dir = os.path.join(program_data, "TrustNode", "edge")
                else:
                    data_dir = os.path.join(os.path.expanduser("~"), ".trustnode_edge", "data")
            # 2026-10-19: the installer creates %ProgramData%\TrustNode\edge
            # with "Authenticated Users:(OI)(CI)RX" so a customer's regular
            # user cannot edit the SQLite. The tray app RUNS as that user, so
            # that store path is one it can read but never write: the process
            # died in _ensure_schema with "attempt to write a readonly
            # database" before serving anything.
            #
            # os.access() cannot see this - on Windows it reports the
            # read-only ATTRIBUTE, not the ACL, and answers True for a
            # directory that refuses every write.
            #
            # 2026-10-30: and this check used to run ONLY for the defaulted
            # location. The desktop shell ALWAYS sets TRUSTNODE_DATA_DIR
            # (main.js passes the workspace detector's choice), and that
            # detector lists %ProgramData%\TrustNode\edge FIRST - so the one
            # path that needed the guard was the one path that skipped it.
            # main.js's own note says as much: "app_store._resolve_db_path
            # has a fallback for this, but it is gated on the variable being
            # UNSET, so it never fired here."
            #
            # A workspace nobody can write is not a workspace. Whoever chose
            # it, fall back to one that works and say so - an app that boots
            # on its real data beats one that does not boot.
            if not _store_is_writable(
                    os.path.join(data_dir, "trustnode_app_store.db")):
                fallback = os.path.join(os.path.expanduser("~"),
                                        ".trustnode_edge", "data")
                if os.path.abspath(fallback) != os.path.abspath(data_dir):
                    print("[trustnode] WARN: store dir %s is not writable "
                          "(installer ACL); using %s instead"
                          % (data_dir, fallback), flush=True)
                    data_dir = fallback
                    # Every store resolves its own path. Moving only this
                    # one left ControlPlaneStore opening the unwritable
                    # directory and dying in ITS _ensure_schema instead -
                    # the same crash, two files further on, caught by the
                    # unwritable-database boot self-test. AppStore is built
                    # first, so recording the decision here is what makes it
                    # the whole process's decision.
                    os.environ["TRUSTNODE_DATA_DIR"] = data_dir
            os.makedirs(data_dir, exist_ok=True)
            base = os.path.join(data_dir, "trustnode_app_store.db")
            if sys.platform == "win32" and defaulted:
                base = self._adopt_legacy_store(base)
        base = os.path.abspath(base)
        os.makedirs(os.path.dirname(base), exist_ok=True)
        # Operator 2026-08-21 (retention/backup): a staged restore or a
        # compacted copy is swapped in HERE, because resolving the path is the
        # last moment in the process where nothing has the database open yet.
        # Never raises: a failed swap must still leave a bootable app.
        try:
            from app.services.retention_engine import apply_pending_db_swap
            apply_pending_db_swap(base)
        except Exception as _exc:  # pragma: no cover - defensive
            print(f"[trustnode] WARN: pending db swap check failed: {_exc}", flush=True)
        # 2026-12-08: configuration tables move to trustnode_config.db here,
        # for the same reason - nothing has the store open yet. A store that
        # has already been split, and a fresh one, pass through untouched; a
        # restored backup made before the split is split again (it wins).
        try:
            _cfg_store.migrate_config_tables(base)
        except Exception as _exc:  # pragma: no cover - defensive
            print(f"[trustnode] WARN: configuration split failed: {_exc}", flush=True)
        return base

    def _get_backup_dir(self) -> str:
        backup_dir = os.path.join(os.path.dirname(self._db_path), "backups")
        os.makedirs(backup_dir, exist_ok=True)
        return backup_dir

    # How much page cache each write connection gets, in KB. The default of
    # 2 MB is a SQLite default, not a decision: with five indexes on
    # `historian_readings` it means an INSERT re-reads from disk nearly every
    # index page it touches. Raising it is pure performance - no durability
    # meaning whatsoever.
    # Read at connect time, not at class-definition time: main.py loads the
    # operator's .env into os.environ before importing app.state today, but
    # that is an import-ORDER dependency, and an ordering that has to stay
    # right for a setting to work is one that will eventually be wrong. A
    # dict lookup is nothing beside opening a SQLite connection.
    #: Page cache per connection, in KB. Was 131072 (128 MB): with connections
    #: that were never explicitly closed and a 15.9 GB store, those caches
    #: filled and the service grew ~700 MB/hour until the app froze. 32 MB is
    #: still 16x SQLite's default; TRUSTNODE_SQLITE_CACHE_KB overrides it.
    #: Page cache per connection, in KB. There is now ONE connection per
    #: thread rather than one per operation, so this is multiplied by tens of
    #: threads, not by nothing: 16 MB is a budget, 128 MB was not.
    _CACHE_KB_DEFAULT = 16384
    # FULL (the SQLite default) fsyncs on every commit; at one commit per
    # collection cycle that is a disk sync every second. NORMAL, in WAL mode,
    # CANNOT corrupt the database - a power cut can lose only the most recent
    # commits, which the store-and-forward outbox re-sends. Left at FULL because
    # that is what this install has been running and losing data is the one
    # thing the operator has ruled out; set TRUSTNODE_SQLITE_SYNCHRONOUS=NORMAL
    # to take the measured speed-up.
    _SYNCHRONOUS_DEFAULT = "FULL"

    @classmethod
    def _write_pragmas(cls) -> tuple[int, str]:
        try:
            cache_kb = max(2_000, int(
                os.environ.get("TRUSTNODE_SQLITE_CACHE_KB") or cls._CACHE_KB_DEFAULT))
        except Exception:
            cache_kb = cls._CACHE_KB_DEFAULT
        sync = str(os.environ.get("TRUSTNODE_SQLITE_SYNCHRONOUS")
                   or cls._SYNCHRONOUS_DEFAULT).strip().upper()
        if sync not in ("OFF", "NORMAL", "FULL", "EXTRA"):
            sync = cls._SYNCHRONOUS_DEFAULT
        return cache_kb, sync

    def _connect(self) -> sqlite3.Connection:
        # Reused for the life of this thread: opening costs seconds on a
        # large store, and paying that per query is what wedged the app.
        conn = _thread_connection(self._db_path, timeout=10.0)
        # PER-CONNECTION pragmas. Setting these in the schema bootstrap looked
        # like it configured the database; it configured one short-lived
        # connection. Only `journal_mode` persists in the file.
        try:
            cache_kb, sync = self._write_pragmas()
            conn.execute("PRAGMA cache_size=-%d" % cache_kb)
            conn.execute("PRAGMA synchronous=%s" % sync)
        except Exception:
            # A pragma that will not apply is not a reason to fail the write.
            pass
        return conn

    #: 2026-11-03: a configuration write waits this long for the global lock
    #: and this long per statement for SQLite's write lock, then refuses.
    #: Six saves queued behind a held writer used to answer at 10, 20, 30,
    #: 40, 50 and 60 s - and the page had given up at 20.
    WRITE_LOCK_WAIT_S = 6.0
    WRITE_BUSY_MS = 4000

    @contextmanager
    def _bounded_write(self, what: str):
        why = (f"{what} was not applied: the edge's configuration store is busy - another "
               f"task has been holding its writer. Nothing was changed; try again in a moment. "
               f"If it keeps happening, the backend.log lines tagged [trustnode][lock-watchdog] "
               f"name the task holding it.")
        if not self._lock.acquire(timeout=self.WRITE_LOCK_WAIT_S):
            raise StoreBusy(why)
        try:
            conn = self._connect()
            try:
                conn.execute("PRAGMA busy_timeout=%d" % int(self.WRITE_BUSY_MS))
            except Exception:
                pass
            try:
                with conn:
                    yield conn
            except StoreBusy:
                raise
            except sqlite3.OperationalError as exc:
                low = str(exc).lower()
                if "locked" in low or "busy" in low:
                    raise StoreBusy(why) from exc
                raise
            finally:
                try:
                    conn.execute("PRAGMA busy_timeout=10000")
                except Exception:
                    pass
        finally:
            self._lock.release()

    #: Tables whose `default` rows are developer/portal data, never this edge's.
    _REHOME_SKIP = ("tenant_aliases", "retention_runs")

    def rehome_default_content(self, tenant: str, *, batch: int = 20000, budget_s: float = 600.0) -> dict:
        """Move rows filed under `default` into this edge's tenant.

        2026-11-04, from the owner: the developer tenant is never linked to a
        customer edge. Content seeded before activation (the built-in report
        templates, OEE reasons) and rows written before the 2026-11-02 fix
        stayed under `default` for good, invisible to the customer. Control-
        plane tables (cp_*) are left alone - they are the portal's.

        Small batches, each its own short transaction with a pause at least
        as long as it held the lock, so collection is never held up (see
        CLAUDE.md 11). A row that would collide with one the edge already
        has is left where it is; a template whose NAME the edge already has
        is skipped. Nothing is deleted. Returns {table: rows_moved}."""
        tid = str(tenant or "").strip()
        if not tid or tid == "default":
            return {}
        moved: dict = {}
        deadline = time.time() + float(budget_s)
        try:
            con = self._connect_readonly()
            # 2026-12-08: the configuration tables live in the attached
            # configuration file (report_templates above all); list both.
            tables = [str(r[0]) for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "UNION ALL SELECT name FROM cfg.sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name <> 'tn_config_meta'").fetchall()]
            todo = []
            for t in tables:
                if t.startswith("cp_") or t in self._REHOME_SKIP:
                    continue
                cols = [str(c[1]) for c in con.execute('PRAGMA table_info("%s")' % t).fetchall()]
                if "tenant_id" not in cols:
                    continue
                if con.execute('SELECT 1 FROM "%s" WHERE tenant_id = \'default\' LIMIT 1' % t).fetchone():
                    ddl = (con.execute("SELECT sql FROM sqlite_master WHERE name = ?", (t,)).fetchone()
                           or con.execute("SELECT sql FROM cfg.sqlite_master WHERE name = ?", (t,)).fetchone())
                    no_rowid = "WITHOUT ROWID" in str((ddl or [""])[0] or "").upper()
                    todo.append((t, "name" in cols, no_rowid))
        except Exception as exc:                                  # noqa: BLE001
            print("[trustnode][boot] tenant rehome: could not list tables (%r)" % (exc,), flush=True)
            return {}
        for t, has_name, no_rowid in todo:
            n_total = 0
            while time.time() < deadline:
                where = "tenant_id = 'default'"
                params: tuple = (tid,)
                if t == "report_templates" and has_name:
                    where += " AND name NOT IN (SELECT name FROM report_templates WHERE tenant_id = ?)"
                    # 2026-11-16, the owner: an update never adds templates the
                    # customer did not make. Built-in seeds (tpl-demo-*,
                    # tpl-batch-*) and the empty shells the legacy migration
                    # wrote stay under `default`; a template somebody actually
                    # built still moves.
                    where += (" AND id NOT LIKE 'tpl-demo-%' AND id NOT LIKE 'tpl-batch-%'"
                              " AND definition_json NOT LIKE '{\"sections\":[]%'")
                    params = (tid, tid)
                t0 = time.time()
                try:
                    with self._bounded_write("moving %s into this edge" % t) as conn:
                        if no_rowid:
                            # A WITHOUT ROWID table (historian_rollup) cannot be
                            # batched by rowid; its `default` rows are pre-fix
                            # leftovers, so one statement is small.
                            cur = conn.execute('UPDATE OR IGNORE "%s" SET tenant_id = ? WHERE %s'
                                               % (t, where), params)
                        else:
                            cur = conn.execute(
                                'UPDATE OR IGNORE "%s" SET tenant_id = ? WHERE rowid IN '
                                '(SELECT rowid FROM "%s" WHERE %s LIMIT %d)' % (t, t, where, int(batch)),
                                params)
                        n = int(cur.rowcount or 0)
                except StoreBusy as exc:
                    # The writer is busy: wait, then try this batch again.
                    print("[trustnode][boot] tenant rehome: %s waiting for the writer (%s)" % (t, exc), flush=True)
                    time.sleep(5.0)
                    continue
                except Exception as exc:                          # noqa: BLE001
                    # Anything else will not fix itself by retrying: skip the table.
                    print("[trustnode][boot] tenant rehome: %s skipped (%r)" % (t, exc), flush=True)
                    break
                n_total += n
                time.sleep(max(0.05, min(5.0, time.time() - t0)))
                if no_rowid or n < batch:
                    break
            if n_total:
                moved[t] = n_total
        return moved

    def _connect_readonly(self) -> sqlite3.Connection:
        # Invariant B (2026-06-23): the Historian Export tab MUST NOT
        # be able to slow or stop the gateway. In WAL mode, readers
        # don't block writers — but a long-running read that holds a
        # shared snapshot can delay the writer's WAL checkpoint, and
        # an Export Load that errors mid-flight on the SAME connection
        # the writer uses risks a cross-thread sqlite handle issue.
        # Solution: a per-query read-only connection with a short
        # busy_timeout so Export can never wedge for more than ~3s
        # waiting on the writer. URI mode also tells SQLite the
        # connection is read-only at the driver level (no upgrade to
        # write lock possible).
        uri = f"file:{self._db_path}?mode=ro"
        conn = _thread_connection(self._db_path, readonly=True, timeout=3.0)
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=3000")
        except Exception:
            pass
        return conn

    def _utc_now(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    def _normalize_utc_filter(self, value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            iso = text.replace("Z", "+00:00")
            if " " in iso and "T" not in iso:
                iso = iso.replace(" ", "T")
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            # Operator 2026-06-23: the actual historian writer emits
            # `YYYY-MM-DD HH:MM:SS.fff` (space separator, no timezone
            # suffix, milliseconds — see PLC worker / app_store
            # append_historian_rows). The previous L906-912 comment
            # claimed `T`+`+00:00`, which is true for SOME tables in
            # this DB but NOT for `historian_readings`. Returning the
            # T-form here made lexicographic `ts_utc >= :from_utc`
            # filter out 100% of rows (because space < T), and the
            # Export tab always rendered "No rows in the selected
            # range." Emit the space-separated form so the range
            # filter actually hits the stored rows.
            return dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        except Exception:
            return ""

    def _hash_password_if_needed(self, password_value: Any) -> str:
        raw = str(password_value or "")
        if raw.startswith("pbkdf2_sha256$"):
            return raw
        salt = secrets.token_bytes(16)
        iterations = 120_000
        digest = hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), salt, iterations)
        salt_b64 = json.dumps(salt.hex()).strip('"')
        dig_b64 = json.dumps(digest.hex()).strip('"')
        return f"pbkdf2_sha256${iterations}${salt_b64}${dig_b64}"

    def _normalize_users_access_payload(self, payload: Any) -> Any:
        if not isinstance(payload, dict):
            return payload
        users = payload.get("users")
        if not isinstance(users, list):
            return payload
        out_users = []
        for u in users:
            if not isinstance(u, dict):
                continue
            row = dict(u)
            row["password"] = self._hash_password_if_needed(u.get("password"))
            out_users.append(row)
        out = dict(payload)
        out["users"] = out_users
        return out

    def _normalize_database_configurations_payload(self, payload: Any, previous_payload: Any) -> Any:
        incoming = payload if isinstance(payload, list) else []
        previous = previous_payload if isinstance(previous_payload, list) else []
        prev_by_id: Dict[str, Dict[str, Any]] = {}
        for item in previous:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "").strip()
            if item_id:
                prev_by_id[item_id] = item

        out: list[Any] = []
        for item in incoming:
            if not isinstance(item, dict):
                out.append(item)
                continue
            next_item = dict(item)
            item_id = str(next_item.get("id") or "").strip()
            prev_item = prev_by_id.get(item_id) if item_id else None
            if isinstance(prev_item, dict):
                # Preserve existing connection fields when stale/partial clients
                # save a row without sensitive fields (for example password).
                for key in ("host", "port", "username", "password", "database", "schema", "table", "tls"):
                    prev_val = prev_item.get(key)
                    next_val = next_item.get(key)
                    if prev_val not in (None, "") and next_val in (None, ""):
                        next_item[key] = prev_val
                prev_engine = str(prev_item.get("engine") or "").strip().lower()
                prev_host = str(prev_item.get("host") or "").strip().lower()
                prev_port = int(prev_item.get("port") or 0)
                next_host = str(next_item.get("host") or "").strip().lower()
                next_port = int(next_item.get("port") or 0)
                # Guard against stale clients reverting known-good direct Supabase
                # credentials back to pooler host/port.
                prev_is_direct_supabase = (
                    prev_engine == "postgresql"
                    and prev_host.startswith("db.")
                    and prev_host.endswith(".supabase.co")
                    and prev_port == 5432
                )
                next_is_pooler_supabase = (
                    next_host.endswith(".pooler.supabase.com")
                    and next_port in (5432, 6543)
                )
                if prev_is_direct_supabase and next_is_pooler_supabase:
                    for key in ("host", "port", "username", "password", "database", "schema", "table", "tls"):
                        if key in prev_item:
                            next_item[key] = prev_item.get(key)
            out.append(next_item)
        return out

    def _normalize_app_settings_payload(self, payload: Any, previous_payload: Any) -> Any:
        next_payload = payload if isinstance(payload, dict) else {}
        prev_payload = previous_payload if isinstance(previous_payload, dict) else {}

        # App settings writes are often partial patches from UI.
        # Merge with previous payload to avoid dropping activation/link fields
        # (edge_id/customer_id/license_id/tenant scope) on unrelated saves.
        out: Dict[str, Any] = dict(prev_payload)
        for key, value in dict(next_payload).items():
            if isinstance(value, dict) and isinstance(out.get(key), dict):
                merged_child = dict(out.get(key) or {})
                merged_child.update(value)
                out[key] = merged_child
            else:
                out[key] = value

        for key in ("cloud_url", "cloud_api_url", "endpoint_mode"):
            prev_val = prev_payload.get(key)
            next_val = out.get(key)
            if prev_val not in (None, "") and next_val in (None, ""):
                out[key] = prev_val
        if "cloud_auto_sync_enabled" not in out and "cloud_auto_sync_enabled" in prev_payload:
            out["cloud_auto_sync_enabled"] = bool(prev_payload.get("cloud_auto_sync_enabled"))
        return out

    def _build_pg_sqlalchemy_url(self, host: str, port: int, database: str, username: str, password: str) -> str:
        user = quote_plus(username or "")
        pwd = quote_plus(password or "")
        db = quote_plus(database or "postgres")
        return f"postgresql+psycopg://{user}:{pwd}@{host}:{port}/{db}"

    def _backfill_outbox_for_existing_domains(self) -> None:
        now = self._utc_now()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO sync_outbox(domain, entity_key, payload_json, status, retries, last_error, created_utc, updated_utc)
                    SELECT c.domain, c.domain, c.payload_json, 'pending', 0, NULL, ?, ?
                    FROM config_documents c
                    WHERE NOT EXISTS (SELECT 1 FROM sync_outbox s WHERE s.domain = c.domain)
                    """,
                    (now, now),
                )

    def _upsert_sync_target_state(
        self,
        *,
        enabled: bool,
        config: Dict[str, Any] | None = None,
        last_sync_utc: str | None = None,
        last_error: str | None = None,
    ) -> None:
        now = self._utc_now()
        cfg_json = json.dumps(config or {})
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO sync_targets(id, name, target_type, config_json, enabled, last_sync_utc, last_error, updated_utc)
                    VALUES('auto_cloud_config', 'Automatic Cloud Config Sync', 'postgresql', ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      config_json = excluded.config_json,
                      enabled = excluded.enabled,
                      last_sync_utc = excluded.last_sync_utc,
                      last_error = excluded.last_error,
                      updated_utc = excluded.updated_utc
                    """,
                    (cfg_json, 1 if enabled else 0, last_sync_utc, last_error, now),
                )

    def _invalidate_cloud_target_cache(self) -> None:
        with self._cloud_target_cache_lock:
            self._cloud_target_cache_value = None
            self._cloud_target_cache_ts = 0.0

    def _seed_and_reconcile_report_templates_once(self) -> None:
        """Boot-time helper: install the demo templates for the locally-
        active tenant if missing, then push every report_templates row to
        Supabase so the Lite app sees them.

        Runs on a daemon thread because app.state.reports_store is created
        AFTER app_store during module import — importing it synchronously
        here would form a cycle. The seed work doesn't need to block boot.
        """
        def _do_seed() -> None:
            try:
                # state module finishes initialising shortly after
                # app_store; a short sleep avoids racing the singleton
                # creation. We don't busy-wait because import order is
                # deterministic — 0.5s is comfortably enough.
                import time as _t
                _t.sleep(0.5)
                from app.state import reports_store as _rs  # late import
            except Exception:
                return
            settings = {}
            try:
                settings = self._get_app_settings()
            except Exception:
                settings = {}
            tenant_id = str(settings.get("tenant_id") or "").strip() or "default"
            # 2026-11-16, from the owner: "when we are updating existing installations,
            # we should not create new templates in the customer, and never change the
            # existing templates on the customer database."
            # The demo set ran on EVERY start and put back any demo template
            # the customer had deleted. It is for a fresh install only: a
            # tenant that has any template at all is left exactly as it is.
            try:
                if not _rs.list_templates(tenant_id=tenant_id):
                    _rs.seed_demo_templates(tenant_id=tenant_id, created_by="system_demo_seed")
            except Exception:
                pass
            try:
                _rs.reconcile_templates_to_cloud()
            except Exception:
                pass
        try:
            threading.Thread(target=_do_seed, name="tn-demo-templates-seed", daemon=True).start()
        except Exception:
            pass

    def _reconcile_sync_targets_with_config(self) -> None:
        """Align the sync_targets row with whatever database_configurations
        currently resolves to. Two failure modes this fixes:

        1. A previous boot recorded `last_error="No enabled PostgreSQL cloud
           target configured"` and `enabled=0`. The UI later saved a valid
           cloud DB row, but `_set_data_sync_state` never cleared the
           sync_targets row, so the worker kept short-circuiting.
        2. The UI list-DBs view and the sync worker read different sources
           (UI may show ENABLED while sync_targets.enabled=0).

        Cheap and idempotent. Safe to call from startup and from the sync
        loop every few seconds.
        """
        # Force a fresh read — caller is recovering from a possibly-stale
        # cache state.
        self._invalidate_cloud_target_cache()
        try:
            cloud = self._get_cloud_database_target()
        except Exception:
            cloud = None
        if cloud:
            self._upsert_sync_target_state(
                enabled=True,
                config={
                    "name": str(cloud.get("name") or ""),
                    "host": str(cloud.get("host") or ""),
                    "schema": str(cloud.get("schema") or "public"),
                },
                last_error="",
            )
        else:
            self._upsert_sync_target_state(
                enabled=False,
                config={},
                last_error="No enabled PostgreSQL cloud target configured",
            )

    def _mirror_config_doc_to_customer_db(
        self,
        *,
        domain: str,
        scope_key: str,
        payload_json: str,
        version: int,
        updated_utc: str,
        actor: str = "system",
    ) -> None:
        """Mirror a config document into the customer Postgres.

        Operator 2026-06-17 (M5): every config domain (dashboards,
        alarms, gateway configs, power_management_config, users_access,
        triggers_limits, app_settings, etc.) lands in
        customer DB ``config_documents`` / ``config_documents_scoped``
        so the LAN Lite has a single read source for everything that
        is NOT timeseries data.

        Best-effort: failures never block the local save. If
        ``database_mode`` is not ``customer_sql`` the call is a
        no-op so this hook is cheap on default installs.
        """
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT payload_json FROM config_documents WHERE domain = ?",
                    ("app_settings",),
                ).fetchone()
        except Exception:
            return
        if not row:
            return
        try:
            settings = json.loads(str(row["payload_json"] or "{}")) or {}
        except Exception:
            return
        if str(settings.get("database_mode") or "local_sqlite").lower() != "customer_sql":
            return
        target = settings.get("customer_sql_target")
        if not isinstance(target, dict) or not target.get("host"):
            return
        try:
            from app.services import customer_sql as _cs
            from app.services import sinks_sql as _ss
            from sqlalchemy import text as _text
        except Exception:
            return
        engine, _err = _cs.get_engine(target)
        if engine is None:
            return
        try:
            _ss.bootstrap_customer_db(engine, schema=str(target.get("schema") or "public"), note="config-mirror")
        except Exception:
            return
        s = str(target.get("schema") or "public") or "public"
        tenant = self._current_tenant_id()
        try:
            if scope_key:
                sql = _text(
                    f'INSERT INTO "{s}"."config_documents_scoped" '
                    f'(domain, scope_key, tenant_id, version, payload_json, updated_utc, updated_by) '
                    f'VALUES (:domain, :scope_key, :tenant, :version, CAST(:payload AS JSONB), :updated_utc, :actor) '
                    f'ON CONFLICT (tenant_id, scope_key, domain) DO UPDATE SET '
                    f'  version = EXCLUDED.version, '
                    f'  payload_json = EXCLUDED.payload_json, '
                    f'  updated_utc = EXCLUDED.updated_utc, '
                    f'  updated_by = EXCLUDED.updated_by'
                )
                params = {
                    "domain": domain,
                    "scope_key": scope_key,
                    "tenant": tenant,
                    "version": int(version or 1),
                    "payload": payload_json or "null",
                    "updated_utc": updated_utc,
                    "actor": actor,
                }
            else:
                sql = _text(
                    f'INSERT INTO "{s}"."config_documents" '
                    f'(domain, tenant_id, version, payload_json, updated_utc, updated_by) '
                    f'VALUES (:domain, :tenant, :version, CAST(:payload AS JSONB), :updated_utc, :actor) '
                    f'ON CONFLICT (tenant_id, domain) DO UPDATE SET '
                    f'  version = EXCLUDED.version, '
                    f'  payload_json = EXCLUDED.payload_json, '
                    f'  updated_utc = EXCLUDED.updated_utc, '
                    f'  updated_by = EXCLUDED.updated_by'
                )
                params = {
                    "domain": domain,
                    "tenant": tenant,
                    "version": int(version or 1),
                    "payload": payload_json or "null",
                    "updated_utc": updated_utc,
                    "actor": actor,
                }
            with engine.begin() as conn:
                conn.execute(sql, params)
        except Exception:
            return

    def _mirror_config_doc_to_cloud(
        self,
        table_name: str,
        *,
        tenant_id: str,
        scope_key: str,
        payload_json: str,
        version: int,
        updated_utc: str,
    ) -> None:
        """Best-effort generic upsert into a (tenant_id, scope_key, payload_json,
        version, updated_utc) mirror table on Supabase. Used by both
        dashboard_configurations and alarms_setup so the Lite app can read
        them via RLS. Silent on any failure — never block the local save.

        IMPORTANT: dispatches to a background thread. Synchronous mirroring
        was blocking the bootstrap-save HTTP request for the entire round-trip
        to Supabase (often 200–800 ms), and because the edge frontend re-saves
        the bootstrap every time `alarms` changes (alarms fire on every poll
        cycle while active), the request thread serialized into a queue that
        starved live-data and gateway-control endpoints. The mirror itself
        is non-essential to the local save, so it never has to block.
        """
        # Cheap pre-check on the request thread — avoid spawning a thread
        # at all when no cloud target is configured.
        try:
            cloud = self._get_cloud_database_target()
        except Exception:
            cloud = None
        if not cloud:
            return

        # Snapshot the args (small, immutable) and run the upsert off-thread.
        kwargs = dict(
            tenant_id=tenant_id,
            scope_key=scope_key or "",
            payload_json=payload_json,
            version=int(version),
            updated_utc=updated_utc,
        )

        # Track the most recent mirror error per table so the operator can
        # see what's wrong from a diagnostic endpoint. Background threads
        # were swallowing every exception before this, which is why the
        # operator stared at an empty cloud table for a week without
        # knowing the upsert was being rejected.
        mirror_state = getattr(self, "_mirror_state", None)
        if mirror_state is None:
            mirror_state = {"last_error": {}, "last_success_utc": {}, "attempts": {}}
            setattr(self, "_mirror_state", mirror_state)

        def _do_upsert() -> None:
            import logging
            log = logging.getLogger("trustnode.mirror")
            mirror_state["attempts"][table_name] = mirror_state["attempts"].get(table_name, 0) + 1
            try:
                from sqlalchemy import text  # type: ignore
                engine, _ = self._get_or_create_cloud_engine(
                    cloud, str(cloud.get("schema") or "public")
                )
                schema = str(cloud.get("schema") or "public")
                # Auto-provision the mirror table the first time we write to
                # it from this process. Lets an edge come online with a fresh
                # Supabase project without requiring the DBA to run every
                # migration up-front. Cheap idempotent DDL; cached in a per-
                # process set so subsequent writes skip it.
                ensured_set = getattr(self, "_mirror_tables_ensured", None)
                if ensured_set is None:
                    ensured_set = set()
                    setattr(self, "_mirror_tables_ensured", ensured_set)
                if table_name not in ensured_set:
                    try:
                        with engine.begin() as conn:
                            conn.execute(
                                text(
                                    f'CREATE TABLE IF NOT EXISTS "{schema}"."{table_name}" ('
                                    f"  tenant_id    text NOT NULL,"
                                    f"  scope_key    text NOT NULL DEFAULT '',"
                                    f"  payload_json jsonb NOT NULL DEFAULT '[]'::jsonb,"
                                    f"  version      integer NOT NULL DEFAULT 1,"
                                    f"  updated_utc  timestamptz NOT NULL DEFAULT now(),"
                                    f"  PRIMARY KEY (tenant_id, scope_key)"
                                    f")"
                                )
                            )
                        ensured_set.add(table_name)
                    except Exception as ddl_exc:
                        log.warning("mirror %s: table-ensure failed: %s", table_name, ddl_exc)
                        # If we can't create it (e.g. permissions), let the
                        # upsert below try anyway — the DBA may have created
                        # it manually with a different shape we can still
                        # write to.
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."{table_name}"
                              (tenant_id, scope_key, payload_json, version, updated_utc)
                            VALUES (:tenant_id, :scope_key, CAST(:payload_json AS jsonb), :version, :updated_utc)
                            ON CONFLICT (tenant_id, scope_key) DO UPDATE SET
                              payload_json = EXCLUDED.payload_json,
                              version      = EXCLUDED.version,
                              updated_utc  = EXCLUDED.updated_utc
                            """
                        ),
                        kwargs,
                    )
                mirror_state["last_success_utc"][table_name] = self._utc_now()
                mirror_state["last_error"].pop(table_name, None)
                log.info("mirror %s: ok tenant=%s scope=%s", table_name,
                         kwargs.get("tenant_id"), kwargs.get("scope_key"))
            except Exception as exc:
                mirror_state["last_error"][table_name] = f"{type(exc).__name__}: {exc}"
                log.warning("mirror %s: upsert failed tenant=%s scope=%s err=%s",
                            table_name, kwargs.get("tenant_id"), kwargs.get("scope_key"), exc)

        try:
            import threading
            threading.Thread(target=_do_upsert, name=f"tn-mirror-{table_name}",
                             daemon=True).start()
        except Exception:
            pass

    # Backwards-compatible wrapper used by the existing call sites.
    def _mirror_dashboard_configurations_to_cloud(self, **kwargs) -> None:
        self._mirror_config_doc_to_cloud("dashboard_configurations", **kwargs)

    def _repair_scope_keys_with_customer_id(self) -> None:
        """One-time repair: scoped docs saved when customer_id was missing
        from app_settings ended up with a scope_key shaped 'tenant|-|edge[|user]'.
        Once customer_id is populated, rewrite those rows to the correct
        'tenant|customer|edge[|user]' shape so Lite's customer view finds them.

        Only repairs rows where the customer segment is literally '-'. Safe
        to run on every force_sync_now() — it's a no-op once repaired.
        """
        settings = self._get_app_settings()
        customer_id = str(settings.get("customer_id") or "").strip().lower()
        if not customer_id:
            return
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT scope_key, domain FROM config_documents_scoped"
                ).fetchall()
                for r in rows or []:
                    old_key = str(r["scope_key"] or "")
                    domain = str(r["domain"] or "")
                    parts = old_key.split("|")
                    if len(parts) < 3 or parts[1] != "-":
                        continue
                    parts[1] = customer_id
                    new_key = "|".join(parts)
                    if new_key == old_key:
                        continue
                    # If a row already exists at the repaired key, drop the
                    # old one (the new one is canonical). Otherwise rename.
                    exists = conn.execute(
                        "SELECT 1 FROM config_documents_scoped WHERE scope_key=? AND domain=?",
                        (new_key, domain),
                    ).fetchone()
                    if exists:
                        conn.execute(
                            "DELETE FROM config_documents_scoped WHERE scope_key=? AND domain=?",
                            (old_key, domain),
                        )
                    else:
                        conn.execute(
                            "UPDATE config_documents_scoped SET scope_key=? WHERE scope_key=? AND domain=?",
                            (new_key, old_key, domain),
                        )

    def _boot_remirror_scoped_docs_safe(self) -> None:
        """Background task: wait for the cloud target to be resolvable,
        then republish every Lite-visible scoped doc. Lets a freshly
        upgraded edge backfill dashboards/alarms/triggers/gateways/
        devices without the operator having to save them again.

        The previous edge_app build only mirrored on save, so an edge
        that ran for weeks without a config change had nothing in cloud
        even though it was happily publishing live_latest. This boot
        pulse closes that gap.
        """
        try:
            # Wait up to ~30 s for the cloud target + sync_targets row to
            # come up. The sync worker hasn't booted yet on this thread,
            # so we just poll _get_cloud_database_target.
            import time as _t
            import logging
            log = logging.getLogger("trustnode.boot-mirror")
            cloud = None
            for _ in range(30):
                try:
                    cloud = self._get_cloud_database_target()
                    if cloud is not None:
                        break
                except Exception:
                    pass
                _t.sleep(1.0)
            if cloud is None:
                # No cloud target configured locally — dashboards / alarms
                # will only ever be local. Log this so the operator can see
                # WHY the Lite view isn't picking them up.
                log.warning(
                    "boot-mirror: no cloud database target resolvable after 30 s; "
                    "Lite view will not receive dashboards or configs until a "
                    "postgresql sink with cloud_sync_enabled=true is configured."
                )
                return
            # Count what we're about to push so the log line is actionable.
            try:
                with self._lock:
                    with self._connect() as conn:
                        rows = conn.execute(
                            "SELECT domain, COUNT(*) AS n FROM config_documents_scoped "
                            "WHERE domain IN "
                            "('dashboard_configurations','alarms_setup','triggers_limits',"
                            " 'gateway_configurations','devices') "
                            "GROUP BY domain"
                        ).fetchall()
                summary = ", ".join(
                    f"{r['domain']}={int(r['n'])}" for r in (rows or [])
                ) or "(no scoped docs to mirror)"
                log.info(
                    "boot-mirror: cloud target reachable (%s:%s/%s); republishing %s",
                    cloud.get("host"), cloud.get("port"), cloud.get("database"), summary,
                )
            except Exception:
                pass
            self._remirror_scoped_docs_to_cloud()
            log.info("boot-mirror: republish pass complete.")
        except Exception:
            # Best-effort; the periodic reconciler will catch anything we miss.
            return

    def _remirror_scoped_docs_to_cloud(self) -> None:
        """Walk every config_documents_scoped row whose domain is mirrored to
        Supabase and re-publish it. Called from force_sync_now() so the
        operator's manual "push sync" actually re-uploads existing dashboards/
        alarms/triggers — not only the ones edited since boot.

        Synchronous on this thread (push sync is a foreground operator action)
        but each row is upserted in its own short transaction so a single
        failure doesn't abort the batch.
        """
        mirrored_domains = (
            "dashboard_configurations",
            "alarms_setup",
            "triggers_limits",
            "gateway_configurations",
            "devices",
            # Operator 2026-06-16: cloud Lite needs tariff config,
            # meter list and downtime rules to render Power widgets.
            "power_management_config",
        )
        cloud = self._get_cloud_database_target()
        if not cloud:
            return
        try:
            from sqlalchemy import text  # type: ignore
        except Exception:
            return
        schema = str(cloud.get("schema") or "public")
        engine, _ = self._get_or_create_cloud_engine(cloud, schema)
        placeholders = ",".join("?" * len(mirrored_domains))
        with self._lock:
            with self._connect() as conn:
                rows = list(conn.execute(
                    f"SELECT scope_key, domain, payload_json, version, updated_utc "
                    f"FROM config_documents_scoped WHERE domain IN ({placeholders})",
                    mirrored_domains,
                ).fetchall())
                # ─── Fallback: pick up unscoped configs too ───────────────────
                # Older edge builds (or any path that hit upsert_domain instead
                # of upsert_domain_scoped) wrote dashboards / alarms / triggers
                # / gateways / devices into config_documents WITHOUT a scope
                # key. The Lite mirror only reads scoped rows, so those edges
                # stayed invisible. Build a synthetic scope_key from
                # app_settings (tenant | customer | edge) so the unscoped doc
                # can finally land in cloud. If no edge_id is known we skip —
                # there's nothing meaningful to push a config under.
                covered_domains = {str(r["domain"] or "") for r in rows}
                missing_domains = [d for d in mirrored_domains if d not in covered_domains]
                if missing_domains:
                    try:
                        settings_row = conn.execute(
                            "SELECT payload_json FROM config_documents WHERE domain='app_settings'"
                        ).fetchone()
                        settings = {}
                        if settings_row and settings_row["payload_json"]:
                            settings = json.loads(str(settings_row["payload_json"] or "{}")) or {}
                        edge_profile = settings.get("edge_profile") if isinstance(settings.get("edge_profile"), dict) else {}
                        edge_id = (
                            str(edge_profile.get("edge_id") or "").strip().lower()
                            or str(settings.get("edge_id") or "").strip().lower()
                            or str(getattr(self, "_local_edge_id", "") or "").strip().lower()
                        )
                        tenant_id = str(settings.get("tenant_id") or "default").strip().lower() or "default"
                        customer_id = (
                            str(edge_profile.get("linked_customer_id") or "").strip().lower()
                            or str(settings.get("customer_id") or "").strip().lower()
                            or "-"
                        )
                        synthetic_scope = f"{tenant_id}|{customer_id}|{edge_id}" if edge_id else ""
                        if synthetic_scope:
                            qmark = ",".join("?" * len(missing_domains))
                            unscoped_rows = conn.execute(
                                f"SELECT domain, payload_json, version, updated_utc "
                                f"FROM config_documents WHERE domain IN ({qmark})",
                                missing_domains,
                            ).fetchall()
                            for ur in unscoped_rows or []:
                                rows.append({
                                    "scope_key": synthetic_scope,
                                    "domain": ur["domain"],
                                    "payload_json": ur["payload_json"],
                                    "version": ur["version"],
                                    "updated_utc": ur["updated_utc"],
                                })
                    except Exception:
                        # Best-effort fallback; the upgraded edge will start
                        # producing scoped rows once the operator saves once.
                        pass
        # Mirror-state tracking so a failed batch shows up in the diagnostic
        # endpoint exactly like the daemon-thread mirror does. Without this
        # a boot-remirror failure was invisible.
        mirror_state = getattr(self, "_mirror_state", None)
        if mirror_state is None:
            mirror_state = {"last_error": {}, "last_success_utc": {}, "attempts": {}}
            setattr(self, "_mirror_state", mirror_state)
        import logging
        log = logging.getLogger("trustnode.boot-mirror")
        batch_ok = 0
        batch_err = 0
        for r in rows or []:
            scope_key = str(r["scope_key"] or "")
            domain = str(r["domain"] or "")
            payload_json = str(r["payload_json"] or "null")
            version = int(r["version"] or 1)
            updated_utc = str(r["updated_utc"] or self._utc_now())
            tenant_from_scope = (scope_key.split("|") or ["default"])[0] or "default"
            mirror_state["attempts"][domain] = mirror_state["attempts"].get(domain, 0) + 1
            try:
                with engine.begin() as conn:
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."{domain}"
                              (tenant_id, scope_key, payload_json, version, updated_utc)
                            VALUES (:tenant_id, :scope_key, CAST(:payload_json AS jsonb), :version, :updated_utc)
                            ON CONFLICT (tenant_id, scope_key) DO UPDATE SET
                              payload_json = EXCLUDED.payload_json,
                              version      = EXCLUDED.version,
                              updated_utc  = EXCLUDED.updated_utc
                            """
                        ),
                        {
                            "tenant_id": tenant_from_scope,
                            "scope_key": scope_key,
                            "payload_json": payload_json,
                            "version": version,
                            "updated_utc": updated_utc,
                        },
                    )
                mirror_state["last_success_utc"][domain] = self._utc_now()
                mirror_state["last_error"].pop(domain, None)
                batch_ok += 1
            except Exception as exc:
                mirror_state["last_error"][domain] = f"{type(exc).__name__}: {exc}"
                log.warning("boot-mirror upsert failed domain=%s scope=%s tenant=%s err=%s",
                            domain, scope_key, tenant_from_scope, exc)
                batch_err += 1
                continue
        log.info("boot-mirror batch complete: ok=%d err=%d (total_rows=%d)",
                 batch_ok, batch_err, len(rows or []))

    def _cloud_target_from_env(self) -> Dict[str, Any] | None:
        """Build a cloud target dict purely from environment variables.

        Cloud-only deployments (the VPS) never go through the desktop UI and
        therefore never get a `database_configurations` row written to their
        local SQLite. Without this fallback the VPS silently fell through to
        its empty local historian and served stale test data instead of
        Supabase, regardless of TRUSTNODE_PREFER_CLOUD_READS=true.

        Returns None when the required keys aren't present so callers keep
        their existing branch behavior on the edge (which DOES configure the
        target through the UI / config doc).
        """
        host = str(os.environ.get("TRUSTNODE_CLOUD_DB_HOST", "") or "").strip()
        user = str(os.environ.get("TRUSTNODE_CLOUD_DB_USER", "") or "").strip()
        password = str(os.environ.get("TRUSTNODE_CLOUD_DB_PASSWORD", "") or "")
        if not (host and user and password):
            return None
        try:
            port = int(os.environ.get("TRUSTNODE_CLOUD_DB_PORT", "5432") or "5432")
        except Exception:
            port = 5432
        database = str(os.environ.get("TRUSTNODE_CLOUD_DB_NAME", "postgres") or "postgres").strip() or "postgres"
        schema = str(os.environ.get("TRUSTNODE_CLOUD_DB_SCHEMA", "public") or "public").strip() or "public"
        sslmode = str(os.environ.get("TRUSTNODE_CLOUD_DB_SSLMODE", "require") or "require").strip().lower()
        return {
            "id": "env",
            "name": "Cloud DB (env)",
            "engine": "postgresql",
            "host": host,
            "port": port,
            "database": database,
            "username": user,
            "password": password,
            "schema": schema,
            "tls": sslmode != "disable",
        }

    def prune_cloud_historian(self, before_utc: str, *, batch_rows: int = 20000,
                              max_batches: int = 50) -> Dict[str, Any]:
        """Delete cloud historian rows older than `before_utc` for THIS tenant.

        Returns {ok, deleted, batches, message}. Never raises: retention must
        not fail a maintenance pass because the cloud was briefly unreachable.

        The tenant predicate is not optional. Several edges can share one
        Supabase database, and a prune that forgot it would delete somebody
        else's history.
        """
        out: Dict[str, Any] = {"ok": False, "deleted": 0, "batches": 0, "message": ""}
        before = str(before_utc or "").strip()
        if not before:
            out["message"] = "no cutoff given"
            return out
        cloud = self._get_cloud_database_target()
        if not cloud:
            out["message"] = "no cloud database is configured"
            return out
        tenant = self._current_tenant_id()
        schema = str(cloud.get("schema") or "public")
        try:
            from sqlalchemy import text  # type: ignore
            engine, _ = self._get_or_create_cloud_engine(cloud, schema)
        except Exception as exc:  # noqa: BLE001
            out["message"] = "cloud engine unavailable: %s" % exc
            return out

        deleted = 0
        batches = 0
        try:
            with engine.begin() as conn:
                for _ in range(max(1, int(max_batches))):
                    # ctid-limited delete: bounded work per statement, so a
                    # multi-million-row prune never becomes one long lock.
                    res = conn.execute(
                        text('DELETE FROM "%s"."historian_readings" WHERE ctid IN ('
                             'SELECT ctid FROM "%s"."historian_readings" '
                             'WHERE tenant_id = :tenant AND ts_utc < :before '
                             'LIMIT :batch)' % (schema, schema)),
                        {"tenant": tenant, "before": before,
                         "batch": max(1, int(batch_rows))},
                    )
                    n = int(getattr(res, "rowcount", 0) or 0)
                    batches += 1
                    deleted += max(0, n)
                    if n <= 0:
                        break
            out.update(ok=True, deleted=deleted, batches=batches,
                       message="deleted %d cloud row(s) older than %s" % (deleted, before))
        except Exception as exc:  # noqa: BLE001
            out["message"] = "cloud prune failed: %s: %s" % (type(exc).__name__, exc)
        return out

    def _get_cloud_database_target(self) -> Dict[str, Any] | None:
        # Cache the resolved target for a few seconds. The function reads two
        # SQL tables under the global lock; calling it on every API request
        # serializes the whole backend under load.
        now = time.time()
        with self._cloud_target_cache_lock:
            if self._cloud_target_cache_ts > 0 and (now - self._cloud_target_cache_ts) < self._cloud_target_cache_ttl:
                cached = self._cloud_target_cache_value
                if cached is not None:
                    return dict(cached)
                # Negative result was cached — return None without re-hitting DB.
                return None
        # Operator 2026-06-29 (bug B fix): the sync worker has no request
        # context, so it must read scope-by-itself. Previously this walked
        # EVERY scope_key — which meant a stale legacy scope from a
        # previous edge_id could keep providing a cloud target after the
        # current scope had been emptied (e.g. mari's edge reactivation
        # left edge-01 holding the Supabase row, the new edge-74... scope
        # held [], the worker kept syncing against the legacy row anyway).
        # New behaviour: only consider scope_keys that match this edge's
        # own (tenant_id, customer_id). Cross-tenant or cross-customer
        # rows are ignored — they belong to a different deployment and
        # must never be picked up here.
        try:
            settings = self._get_app_settings()
        except Exception:
            settings = {}
        active_tenant = str(settings.get("tenant_id") or "").strip()
        active_customer = str(settings.get("customer_id") or "").strip()

        def _scope_matches_active(sk: str) -> bool:
            # Accept the unscoped sentinel and the cross-tenant fallback
            # scopes used elsewhere in this file:
            #   tenant|customer|edge|[user]
            #   tenant|-|edge|[user]               (legacy 2-segment fallback)
            #   default|customer|edge|[user]       (cross-tenant fallback)
            # Anything else (different tenant AND different customer) is
            # treated as foreign and skipped.
            if not sk:
                return False
            parts = sk.split("|")
            if len(parts) < 3:
                return False
            sk_tenant = parts[0]
            sk_customer = parts[1]
            tenant_ok = (
                not active_tenant
                or sk_tenant == active_tenant
                or sk_tenant == "default"
            )
            customer_ok = (
                not active_customer
                or sk_customer == active_customer
                or sk_customer == "-"
            )
            return tenant_ok and customer_ok

        payloads: list[list] = []
        # 2026-11-03: a READ. It used to take the store's global lock, so it waited behind every write - and a write waits up to 10 s for SQLite. Reads run on the read-only handle and never wait for a writer (WAL).
        with self._connect_readonly() as conn:
            row = conn.execute(
                "SELECT payload_json FROM config_documents WHERE domain = ?",
                ("database_configurations",),
            ).fetchone()
            if row:
                try:
                    p = json.loads(str(row["payload_json"] or "[]"))
                    if isinstance(p, list):
                        payloads.append(p)
                except Exception:
                    pass
            try:
                scoped_rows = conn.execute(
                    "SELECT scope_key, payload_json, updated_utc FROM config_documents_scoped WHERE domain = ? ORDER BY updated_utc DESC",
                    ("database_configurations",),
                ).fetchall()
            except Exception:
                scoped_rows = []
            for srow in scoped_rows:
                sk = str(srow["scope_key"] or "")
                if not _scope_matches_active(sk):
                    continue
                try:
                    p = json.loads(str(srow["payload_json"] or "[]"))
                    if isinstance(p, list):
                        payloads.append(p)
                except Exception:
                    continue
        if not payloads:
            # Cloud deployment path: no UI ever wrote a DB config row to the
            # local SQLite. Fall back to env vars before giving up.
            env_target = self._cloud_target_from_env()
            with self._cloud_target_cache_lock:
                self._cloud_target_cache_value = dict(env_target) if env_target else None
                self._cloud_target_cache_ts = now
            return env_target

        def _is_enabled(item: Dict[str, Any]) -> bool:
            if "enabled" in item:
                return bool(item.get("enabled"))
            return True

        merged: list[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        for payload in payloads:
            for item in payload:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("id") or "")
                if key and key in seen_ids:
                    continue
                if key:
                    seen_ids.add(key)
                merged.append(item)

        candidates: list[Dict[str, Any]] = []
        for item in merged:
            if not isinstance(item, dict):
                continue
            engine = str(item.get("engine") or "").strip().lower()
            if engine != "postgresql":
                continue
            if not _is_enabled(item):
                continue
            if bool(item.get("cloud_sync_enabled", False)) is False and "cloud_sync_enabled" in item:
                continue
            host = str(item.get("host") or "").strip()
            username = str(item.get("username") or "").strip()
            password = str(item.get("password") or "")
            port = int(item.get("port") or 5432)
            database = str(item.get("database") or "postgres").strip() or "postgres"
            schema = str(item.get("schema") or "public").strip() or "public"
            if not host or not username or not password:
                continue
            candidates.append(
                {
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "engine": "postgresql",
                    "host": host,
                    "port": port,
                    "database": database,
                    "username": username,
                    "password": password,
                    "schema": schema,
                    "tls": bool(item.get("tls", True)),
                }
            )
        if not candidates:
            env_target = self._cloud_target_from_env()
            with self._cloud_target_cache_lock:
                self._cloud_target_cache_value = dict(env_target) if env_target else None
                self._cloud_target_cache_ts = now
            return env_target
        supabase = [c for c in candidates if "supabase.co" in c["host"].lower()]
        chosen = supabase[0] if supabase else candidates[0]
        with self._cloud_target_cache_lock:
            self._cloud_target_cache_value = dict(chosen)
            self._cloud_target_cache_ts = now
        return chosen

    # ------------------------------------------------------------------
    # Customer database READ routing (canonical-DB architecture, 2026-06-23)
    # ------------------------------------------------------------------
    # When a Postgres/MySQL/MSSQL row in database_configurations is enabled
    # (regardless of cloud_sync_enabled), we treat it as the customer's
    # canonical historian. After a one-time backfill, all historian reads
    # come from there, with any SQLite rows newer than last_pushed_id
    # unioned in to cover the sync-lag window.
    #
    # A customer DB is "ready" when:
    #   - configured + enabled
    #   - engine connectable
    #   - schema bootstrapped (historian_readings table exists)
    #   - backfill_complete=True in its config (set by the one-time job)
    # Until ready, reads stay on SQLite — no behavior change for the
    # operator.
    def _customer_database_targets(self) -> list[Dict[str, Any]]:
        """Return every enabled database_configurations entry. Includes both
        cloud_sync_enabled=True (the cloud mirror) and =False (a local
        LAN customer DB). Caller filters by use case."""
        targets: list[Dict[str, Any]] = []
        try:
            configs = self.get_config_domain("database_configurations") or []
        except Exception:
            return []
        if not isinstance(configs, list):
            return []
        for item in configs:
            if not isinstance(item, dict):
                continue
            if item.get("enabled") is False:
                continue
            engine = str(item.get("engine") or "").strip().lower()
            # Only Postgres is supported as a READ target today; other engines
            # remain WRITE-only sinks (CSV/MySQL/MSSQL come later).
            if engine != "postgresql":
                continue
            host = str(item.get("host") or "").strip()
            username = str(item.get("username") or "").strip()
            password = str(item.get("password") or "")
            if not host or not username or not password:
                continue
            targets.append({
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "engine": "postgresql",
                "host": host,
                "port": int(item.get("port") or 5432),
                "database": str(item.get("database") or "postgres") or "postgres",
                "username": username,
                "password": password,
                "schema": str(item.get("schema") or "public") or "public",
                "tls": bool(item.get("tls", True)),
                "cloud_sync_enabled": bool(item.get("cloud_sync_enabled", False)),
                "backfill_complete": bool(item.get("backfill_complete", False)),
                "_raw_item": item,
            })
        return targets

    def customer_database_read_target(self) -> Dict[str, Any] | None:
        """Return the customer DB to route reads through, or None if reads
        should stay on SQLite. Implements:
          - admin force-sqlite override
          - circuit breaker after 3 failures
          - readiness probe (configured + backfill_complete)
          - 5s cache so 60+ requests/sec don't re-probe
        The returned dict carries fields _get_or_create_cloud_engine
        understands, so the same engine factory serves both the cloud
        mirror and the customer DB.
        """
        if self._force_sqlite_reads_env:
            return None
        # App-settings toggle: operator can flip this in the UI without
        # restarting the backend. Cached read inside _get_app_settings.
        try:
            settings = self._get_app_settings() or {}
            if bool(settings.get("force_sqlite_reads")) is True:
                return None
        except Exception:
            pass

        # Circuit breaker — if recent reads failed, force-fallback to
        # SQLite for the cooldown window.
        if self._customer_read_circuit_open_until_mono > time.monotonic():
            return None

        now = time.time()
        with self._customer_read_target_cache_lock:
            if self._customer_read_target_cache_ts > 0 and (now - self._customer_read_target_cache_ts) < self._customer_read_target_cache_ttl:
                cached = self._customer_read_target_cache_value
                return dict(cached) if cached else None

        # Prefer a non-cloud (LAN customer) target over the cloud mirror —
        # if both exist, the customer's local DB is the canonical store
        # they wired up; cloud is for off-site visibility.
        targets = self._customer_database_targets()
        # Operator 2026-06-24 (cleanup pass): when NO customer DB is
        # configured at all, cache the "no target" decision for 60 s
        # instead of 5 s. The overwhelming majority of installs have
        # no canonical DB configured; the previous 5 s cache walked
        # the bootstrap every 5 s for no reason and added steady
        # SQLite read pressure to the hot historian-read path.
        if not targets:
            with self._customer_read_target_cache_lock:
                self._customer_read_target_cache_value = None
                self._customer_read_target_cache_ts = now
                # Extend the cache TTL to 60s for this empty-result case.
                # The cache check above still uses _customer_read_target_cache_ttl
                # but we offset the timestamp so the next check falls inside the
                # long window.
                # Simpler: just stamp 55s in the future so the next call
                # short-circuits at the cache check.
                self._customer_read_target_cache_ts = now + 55.0
            return None
        non_cloud = [t for t in targets if not t.get("cloud_sync_enabled")]
        cloud = [t for t in targets if t.get("cloud_sync_enabled")]
        candidates = non_cloud + cloud

        chosen: Dict[str, Any] | None = None
        for c in candidates:
            # backfill_complete is either an explicit flag (set by the
            # one-shot job once it confirms historical parity) OR an
            # implicit probe: if the data-sync watermark has caught up
            # to within 90% of the local row count, the customer DB
            # carries enough history to serve reads. The probe is cheap
            # — one SELECT MAX(id) on a unique-index column.
            if c.get("backfill_complete"):
                chosen = c
                break
            if self._customer_db_backfill_caught_up(c):
                # Stamp the config so subsequent calls skip the probe.
                self._mark_customer_db_backfill_complete(c)
                chosen = c
                break

        with self._customer_read_target_cache_lock:
            self._customer_read_target_cache_value = dict(chosen) if chosen else None
            self._customer_read_target_cache_ts = now
        return chosen

    def _customer_db_backfill_caught_up(self, target: dict[str, Any]) -> bool:
        """Probe: is the data-sync watermark close enough to the local
        row count to consider the customer DB authoritative for reads?
        Threshold is intentionally lenient (90%) because new writes
        flow into BOTH SQLite and the customer DB on every cycle, so a
        small running gap is normal and won't cause data loss thanks
        to the spill-merge."""
        try:
            with self._connect_readonly() as c:
                row = c.execute("SELECT MAX(id), COUNT(*) FROM historian_readings").fetchone()
                local_max = int(row[0] or 0) if row else 0
                local_count = int(row[1] or 0) if row else 0
                if local_count == 0:
                    # No local rows yet — nothing to backfill, customer DB
                    # immediately authoritative.
                    return True
                state_row = c.execute(
                    "SELECT last_historian_id FROM data_sync_state WHERE id = 1"
                ).fetchone()
                watermark = int(state_row[0] or 0) if state_row else 0
        except Exception:
            return False
        if local_max <= 0:
            return True
        # 90% threshold so we don't bounce between "ready" and "not ready"
        # while the worker is mid-burst pushing thousands of rows.
        return watermark >= int(local_max * 0.9)

    def _mark_customer_db_backfill_complete(self, target: dict[str, Any]) -> None:
        """Persist `backfill_complete=True` on the database_configurations
        row so the readiness probe doesn't run on every call. Idempotent."""
        target_id = str(target.get("id") or "").strip()
        if not target_id:
            return
        try:
            configs = self.get_config_domain("database_configurations") or []
            if not isinstance(configs, list):
                return
            modified = False
            for item in configs:
                if not isinstance(item, dict):
                    continue
                if str(item.get("id") or "") == target_id and not item.get("backfill_complete"):
                    item["backfill_complete"] = True
                    item["backfill_complete_utc"] = self._utc_now()
                    modified = True
                    break
            if modified:
                self.upsert_domain("database_configurations", configs, actor="system:backfill-probe")
        except Exception:
            # Non-fatal: the probe will simply run again next call.
            pass

    def _record_customer_read_failure(self, exc: Exception) -> None:
        """Called by read paths when a customer-DB query throws. After 3
        consecutive failures opens a 60s SQLite-only window so a sick
        customer DB doesn't take the whole UI down."""
        self._customer_read_fail_counter += 1
        if self._customer_read_fail_counter >= 3:
            self._customer_read_circuit_open_until_mono = time.monotonic() + 60.0
            self._customer_read_fail_counter = 0
            try:
                import logging
                logging.getLogger("trustnode.read-routing").warning(
                    "customer DB read failed 3x; falling back to SQLite for 60s. Last error: %s: %s",
                    type(exc).__name__, exc,
                )
            except Exception:
                pass

    def _record_customer_read_success(self) -> None:
        if self._customer_read_fail_counter:
            self._customer_read_fail_counter = 0

    def invalidate_customer_read_target_cache(self) -> None:
        """Force a re-probe — call after the operator saves a new DB
        config or after the backfill job completes."""
        with self._customer_read_target_cache_lock:
            self._customer_read_target_cache_value = None
            self._customer_read_target_cache_ts = 0.0

    def get_historian_read_routing_status(self) -> dict[str, Any]:
        """Diagnostic — exposed via /api/health and the Database
        Overview page so operators can see where reads currently go."""
        target = self.customer_database_read_target()
        reason = None
        if target is None:
            if self._force_sqlite_reads_env:
                reason = "env_force_sqlite"
            elif self._customer_read_circuit_open_until_mono > time.monotonic():
                reason = "circuit_open"
            else:
                tgts = self._customer_database_targets()
                if not tgts:
                    reason = "no_customer_db_configured"
                elif not any(t.get("backfill_complete") for t in tgts):
                    reason = "backfill_pending"
                else:
                    reason = "fallback"
        return {
            "target": "customer_db" if target else "sqlite",
            "customer_db_id": target.get("id") if target else None,
            "customer_db_name": target.get("name") if target else None,
            "reason": reason,
            "fail_counter": self._customer_read_fail_counter,
            "circuit_open_seconds_remaining": max(0.0, self._customer_read_circuit_open_until_mono - time.monotonic()),
        }

    _APP_SETTINGS_CACHE_TTL_S = 5.0

    def _get_app_settings(self) -> Dict[str, Any]:
        # 2026-11-02, measured on a customer-shaped store: ONE report render
        # called this 200 times - every historian read asks "prefer cloud?",
        # "customer DB target?", "cloud sync possible?" and each answer was a
        # fresh SELECT under the GLOBAL lock on the WRITER handle. Under
        # collection load that lock is what everything waits on, so the cost
        # scaled with load, not with the report. Cached for 5 s; a save of
        # app_settings drops the cache at once.
        cached = getattr(self, "_app_settings_cache", None)
        now = time.time()
        if cached is not None and (now - cached[0]) < self._APP_SETTINGS_CACHE_TTL_S:
            return cached[1]
        with self._connect_readonly() as conn:
            row = conn.execute(
                "SELECT payload_json FROM config_documents WHERE domain = ?",
                ("app_settings",),
            ).fetchone()
        payload: Dict[str, Any] = {}
        if row:
            try:
                loaded = json.loads(str(row["payload_json"] or "{}"))
                payload = loaded if isinstance(loaded, dict) else {}
            except Exception:
                payload = {}
        self._app_settings_cache = (now, payload)
        return payload

    def _is_cloud_auto_sync_enabled(self) -> bool:
        """Does the operator WANT cloud sync? Intent only - see below."""
        settings = self._get_app_settings()
        if "cloud_auto_sync_enabled" in settings:
            return bool(settings.get("cloud_auto_sync_enabled"))
        return True

    def _cloud_sync_possible(self) -> bool:
        """Does the operator want it AND is there a cloud to sync into?

        2026-10-30, reported: "the edge is a local app with a local database,
        the cloud should be only when the cloud database is enabled,
        otherwise the app should not struggle with this basic thing."

        Quite right. The reconcilers were gated on intent alone, and intent
        defaults to True - so an edge that has never been given a cloud
        database still ran the Lite mirror reconcile every 2 s and the
        report-template reconcile every 30 s, for ever, against a Supabase
        that was never configured. Measured on this machine: the flag reads
        True while /api/health reports `no_customer_db_configured`. That is
        work which cannot succeed, taking threads from the same pool the
        UI's own requests use, and the visible symptom was the reports
        module reporting that the edge was busy.

        Nothing is lost by skipping it: with no target there is nothing to
        sync. `_reconcile_sync_targets_with_config` still runs every 10 s
        UNGATED, so the moment a cloud database is added this turns true by
        itself and the mirrors catch up - no restart, no setting to find.

        The resolver is the one the historian routing uses, so the loop and
        the UI can never disagree about whether a cloud exists.
        """
        if not self._is_cloud_auto_sync_enabled():
            return False
        try:
            return bool(self._get_cloud_database_target())
        except Exception:
            return False

    # Runtime-control flags that the background sync worker reads from the
    # unscoped app_settings doc. The UI saves these into a user-scoped doc,
    # so the scoped writer mirrors them into the unscoped doc to keep the
    # two views in sync without disturbing UI-only preferences (theme,
    # palette, ui-source mode, etc.).
    _RUNTIME_FLAGS_MIRRORED = (
        "cloud_auto_sync_enabled",
        "endpoint_mode",
        "cloud_url",
        "tenant_login_realm",
        "tenant_web_client_url",
    )

    def _mirror_runtime_flags_to_unscoped_app_settings(self, scoped_payload: Any) -> None:
        if not isinstance(scoped_payload, dict):
            return
        diff: Dict[str, Any] = {}
        for k in self._RUNTIME_FLAGS_MIRRORED:
            if k in scoped_payload:
                diff[k] = scoped_payload.get(k)
        if not diff:
            return
        # Read unscoped, merge, write back only if changed.
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT version, payload_json FROM config_documents WHERE domain = ?",
                    ("app_settings",),
                ).fetchone()
                current: Dict[str, Any] = {}
                old_version = 0
                if row:
                    old_version = int(row["version"] or 0)
                    try:
                        loaded = json.loads(str(row["payload_json"] or "{}"))
                        if isinstance(loaded, dict):
                            current = loaded
                    except Exception:
                        current = {}
                changed = False
                for k, v in diff.items():
                    if current.get(k) != v:
                        current[k] = v
                        changed = True
                if not changed:
                    return
                payload_json = self._canonical_json(current)
                now = self._utc_now()
                new_version = old_version + 1
                conn.execute(
                    """
                    INSERT INTO config_documents(domain, payload_json, version, updated_utc)
                    VALUES(?, ?, ?, ?)
                    ON CONFLICT(domain) DO UPDATE SET
                      payload_json = excluded.payload_json,
                      version = excluded.version,
                      updated_utc = excluded.updated_utc
                    """,
                    ("app_settings", payload_json, new_version, now),
                )
                conn.execute(
                    """
                    INSERT INTO config_audit(domain, actor, old_version, new_version, changed_utc)
                    VALUES('app_settings', 'runtime_flag_mirror', ?, ?, ?)
                    """,
                    (old_version if old_version > 0 else None, new_version, now),
                )
        # Wake the sync worker so the new flag (often cloud_auto_sync_enabled)
        # takes effect on the next tick instead of after the next interval.
        self._sync_wakeup_event.set()

    def _mark_outbox_row_sent(self, row_id: int, when_utc: str) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE sync_outbox
                    SET status = 'sent', retries = retries, last_error = NULL, updated_utc = ?
                    WHERE id = ?
                    """,
                    (when_utc, int(row_id)),
                )

    def _mark_outbox_row_failed(self, row_id: int, error_message: str) -> None:
        now = self._utc_now()
        safe_error = (error_message or "unknown error")[:800]
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE sync_outbox
                    SET status = 'failed', retries = retries + 1, last_error = ?, updated_utc = ?
                    WHERE id = ?
                    """,
                    (safe_error, now, int(row_id)),
                )

    def _flush_config_outbox_once(self) -> None:
        cloud = self._get_cloud_database_target()
        if not cloud:
            self._upsert_sync_target_state(enabled=False, config={}, last_error="No enabled PostgreSQL cloud target configured")
            return
        tenant_id = self._current_tenant_id()
        tenant_prefix = f"{tenant_id}::"

        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, domain, payload_json, retries
                    FROM sync_outbox
                    WHERE status IN ('pending', 'failed')
                    ORDER BY id ASC
                    LIMIT 50
                    """
                ).fetchall()
        if not rows:
            self._upsert_sync_target_state(enabled=True, config={"name": cloud.get("name"), "host": cloud.get("host")})
            return

        try:
            from sqlalchemy import create_engine, text  # type: ignore
        except Exception as exc:
            self._upsert_sync_target_state(enabled=True, config={"name": cloud.get("name"), "host": cloud.get("host")}, last_error=f"SQLAlchemy unavailable: {exc}")
            return

        schema = str(cloud.get("schema") or "public")
        url = self._build_pg_sqlalchemy_url(
            str(cloud.get("host") or ""),
            int(cloud.get("port") or 5432),
            str(cloud.get("database") or "postgres"),
            str(cloud.get("username") or ""),
            str(cloud.get("password") or ""),
        )
        connect_args = {
            "sslmode": "require" if cloud.get("tls", True) else "disable",
            "connect_timeout": max(1, int(os.environ.get("TRUSTNODE_CLOUD_DB_CONNECT_TIMEOUT_SECONDS", "6") or "6")),
            # Supabase/PgBouncer transaction pooling is incompatible with
            # psycopg auto-prepared statements.
            "prepare_threshold": None,
            "options": os.environ.get(
                "TRUSTNODE_CLOUD_DB_OPTIONS",
                "-c lock_timeout=1200ms -c statement_timeout=4500ms",
            ),
        }
        engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
        try:
            with engine.begin() as conn:
                if schema != "public":
                    conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
                conn.execute(
                    text(
                        f"""
                        CREATE TABLE IF NOT EXISTS "{schema}"."config_documents" (
                          domain TEXT PRIMARY KEY,
                          payload_json JSONB NOT NULL,
                          version INTEGER NOT NULL DEFAULT 1,
                          updated_utc TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )
                        """
                    )
                )
                conn.execute(
                    text(
                        f"""
                        CREATE TABLE IF NOT EXISTS "{schema}"."config_audit" (
                          id BIGSERIAL PRIMARY KEY,
                          domain TEXT NOT NULL,
                          actor TEXT NULL,
                          old_version INTEGER NULL,
                          new_version INTEGER NOT NULL,
                          changed_utc TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )
                        """
                    )
                )
        except Exception as exc:
            self._upsert_sync_target_state(enabled=True, config={"name": cloud.get("name"), "host": cloud.get("host")}, last_error=f"Cloud provisioning failed: {exc}")
            engine.dispose()
            return

        success_count = 0
        for row in rows:
            row_id = int(row["id"])
            domain = str(row["domain"] or "")
            cloud_domain = f"{tenant_prefix}{domain}"
            payload_json = str(row["payload_json"] or "null")
            try:
                with engine.begin() as conn:
                    old_v_row = conn.execute(
                        text(f'SELECT version FROM "{schema}"."config_documents" WHERE domain = :domain'),
                        {"domain": cloud_domain},
                    ).fetchone()
                    old_version = int(old_v_row[0]) if old_v_row else 0
                    new_version = old_version + 1
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."config_documents"(domain, payload_json, version, updated_utc)
                            VALUES(:domain, CAST(:payload_json AS JSONB), :new_version, NOW())
                            ON CONFLICT(domain) DO UPDATE SET
                              payload_json = excluded.payload_json,
                              version = excluded.version,
                              updated_utc = excluded.updated_utc
                            """
                        ),
                        {"domain": cloud_domain, "payload_json": payload_json, "new_version": new_version},
                    )
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."config_audit"(domain, actor, old_version, new_version, changed_utc)
                            VALUES(:domain, 'local_sync', :old_version, :new_version, NOW())
                            """
                        ),
                        {"domain": cloud_domain, "old_version": old_version if old_version > 0 else None, "new_version": new_version},
                    )
                now = self._utc_now()
                self._mark_outbox_row_sent(row_id, now)
                success_count += 1
            except Exception as exc:
                self._mark_outbox_row_failed(row_id, str(exc))

        engine.dispose()
        now = self._utc_now()
        sync_error = None if success_count == len(rows) else f"{len(rows) - success_count} config item(s) failed in last batch"
        self._upsert_sync_target_state(
            enabled=True,
            config={"name": cloud.get("name"), "host": cloud.get("host"), "schema": schema},
            last_sync_utc=now if success_count > 0 else None,
            last_error=sync_error,
        )

    def _pull_config_from_cloud_once(self) -> None:
        """SINGLE-FLIGHT + TTL gate (2026-07-25).

        This used to run a full WAN Postgres round-trip PER CALL — and
        get_bootstrap calls it in hosted mode, so EVERY UI/API request
        pulled the cloud. At boot the frontend fires dozens of bootstrap
        reads at once: 200 anyio workers each doing a 1-10 s cloud pull
        exhausted the thread pool, hung every API (including /api/health),
        and starved the historian writer behind the lock convoy — the
        "running but no data for minutes after boot" wedge observed live
        three times on 2026-07-25 (14:42, 16:02, 22:01 boots).

        Now: at most ONE pull in flight process-wide and at most one per
        TTL window; every other caller returns immediately and reads the
        (≤ TTL-stale) local config cache. Config freshness ≤ 5 s is far
        better than the previous behavior under load (minutes of nothing).
        """
        ttl = 5.0
        try:
            ttl = max(1.0, float(os.environ.get("TRUSTNODE_CONFIG_PULL_TTL_SECONDS", "5") or "5"))
        except Exception:
            pass
        if time.monotonic() - getattr(self, "_config_pull_done_mono", 0.0) < ttl:
            return
        gate = getattr(self, "_config_pull_gate", None)
        if gate is None:
            # Benign race: two threads may each build a Lock on the very
            # first call — worst case one extra pull, then one instance wins.
            gate = threading.Lock()
            self._config_pull_gate = gate
        if not gate.acquire(blocking=False):
            return  # a pull is already in flight — use the local cache
        try:
            self._pull_config_from_cloud_once_inner()
            self._config_pull_done_mono = time.monotonic()
        finally:
            gate.release()

    def _pull_config_from_cloud_once_inner(self) -> None:
        cloud = self._get_cloud_database_target()
        if not cloud:
            return
        tenant_id = self._current_tenant_id()
        tenant_prefix = f"{tenant_id}::"
        try:
            from sqlalchemy import create_engine, text  # type: ignore
        except Exception:
            return

        schema = str(cloud.get("schema") or "public")
        url = self._build_pg_sqlalchemy_url(
            str(cloud.get("host") or ""),
            int(cloud.get("port") or 5432),
            str(cloud.get("database") or "postgres"),
            str(cloud.get("username") or ""),
            str(cloud.get("password") or ""),
        )
        connect_args = {
            "sslmode": "require" if cloud.get("tls", True) else "disable",
            "connect_timeout": max(1, int(os.environ.get("TRUSTNODE_CLOUD_DB_CONNECT_TIMEOUT_SECONDS", "6") or "6")),
            "prepare_threshold": None,
            "options": os.environ.get(
                "TRUSTNODE_CLOUD_DB_OPTIONS",
                "-c lock_timeout=1200ms -c statement_timeout=4500ms",
            ),
        }
        engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
        try:
            with engine.begin() as conn:
                rows = conn.execute(
                    text(
                        f"""
                        SELECT domain, payload_json::text AS payload_json_text, version, updated_utc
                        FROM "{schema}"."config_documents"
                        WHERE domain LIKE :prefix
                        ORDER BY domain
                        """
                    ),
                    {"prefix": f"{tenant_prefix}%"},
                ).fetchall()
                # Backward compatibility for legacy global config rows.
                if not rows and tenant_id == "default":
                    rows = conn.execute(
                        text(
                            f"""
                            SELECT domain, payload_json::text AS payload_json_text, version, updated_utc
                            FROM "{schema}"."config_documents"
                            WHERE domain NOT LIKE '%::%'
                            ORDER BY domain
                            """
                        )
                    ).fetchall()
        except Exception:
            engine.dispose()
            return
        finally:
            try:
                engine.dispose()
            except Exception:
                pass

        now = self._utc_now()
        allow_cloud_control_domains = (not self._edge_config_isolation_enabled) or self._prefer_cloud_reads()
        applied = 0
        with self._lock:
            with self._connect() as conn:
                for r in rows or []:
                    raw_domain = str(r[0] or "").strip()
                    domain = raw_domain[len(tenant_prefix):] if raw_domain.startswith(tenant_prefix) else raw_domain
                    if not domain:
                        continue
                    if (not allow_cloud_control_domains) and domain in {
                        "devices",
                        "gateway_configurations",
                        "database_configurations",
                        "power_management_config",
                    }:
                        # Edge runtime keeps local control configs isolated per machine.
                        # Cloud/web mode still pulls these domains for shared web clients.
                        continue
                    payload_text = str(r[1] or "null")
                    remote_version = int(r[2] or 0)
                    remote_updated = str(r[3] or now)

                    def _ts_ms(value: Any) -> int:
                        txt = str(value or "").strip()
                        if not txt:
                            return 0
                        try:
                            return int(datetime.fromisoformat(txt.replace("Z", "+00:00")).timestamp() * 1000)
                        except Exception:
                            return 0

                    local = conn.execute(
                        "SELECT version, payload_json, updated_utc FROM config_documents WHERE domain = ?",
                        (domain,),
                    ).fetchone()
                    local_version = int(local["version"] or 0) if local else 0
                    local_payload_text = str(local["payload_json"] or "null") if local else "null"
                    local_updated = str(local["updated_utc"] or "") if local else ""
                    remote_updated_ms = _ts_ms(remote_updated)
                    local_updated_ms = _ts_ms(local_updated)
                    should_apply = (
                        (not local)
                        or (remote_version > local_version)
                        or (remote_updated_ms > local_updated_ms)
                        or (payload_text != local_payload_text and remote_updated_ms >= local_updated_ms)
                    )
                    if not should_apply:
                        continue
                    # Operator 2026-06-30: app_settings has a `license`
                    # field that is the authoritative output of the
                    # edge-link/license-check flow (modules + module_configs
                    # for bolt-on features like trustnode_intelligence's AI
                    # endpoint). The cloud `config_documents` mirror is a
                    # stale duplicate written by the Lite reconcile path
                    # and lacks module_configs entirely. Preserve the
                    # local `license` block when overwriting app_settings
                    # so cloud-pull doesn't blow away the freshly-fetched
                    # license bundle. Same protection for grandfathered_modules.
                    final_payload_text = payload_text
                    if domain == "app_settings":
                        try:
                            local_obj = json.loads(local_payload_text) if local_payload_text and local_payload_text != "null" else {}
                            remote_obj = json.loads(payload_text) if payload_text and payload_text != "null" else {}
                            local_license = local_obj.get("license") if isinstance(local_obj, dict) else None
                            local_grand = local_obj.get("grandfathered_modules") if isinstance(local_obj, dict) else None
                            local_sig_status = local_obj.get("license_signature_status") if isinstance(local_obj, dict) else None
                            if isinstance(remote_obj, dict):
                                # Preserve license bundle if local has one
                                # that looks populated (has modules).
                                if isinstance(local_license, dict) and local_license.get("modules"):
                                    remote_obj["license"] = local_license
                                if local_grand is not None:
                                    remote_obj["grandfathered_modules"] = local_grand
                                if local_sig_status is not None:
                                    remote_obj["license_signature_status"] = local_sig_status
                                final_payload_text = json.dumps(remote_obj)
                        except Exception:
                            # On any parse error, fall back to the
                            # original behavior (use remote payload as-is).
                            pass
                    conn.execute(
                        """
                        INSERT INTO config_documents(domain, payload_json, version, updated_utc)
                        VALUES(?, ?, ?, ?)
                        ON CONFLICT(domain) DO UPDATE SET
                          payload_json = excluded.payload_json,
                          version = excluded.version,
                          updated_utc = excluded.updated_utc
                        """,
                        (domain, final_payload_text, remote_version, remote_updated),
                    )
                    conn.execute(
                        """
                        INSERT INTO config_audit(domain, actor, old_version, new_version, changed_utc)
                        VALUES(?, ?, ?, ?, ?)
                        """,
                        (domain, "cloud_pull", local_version if local_version > 0 else None, remote_version, now),
                    )
                    applied += 1
        if applied:
            self._upsert_sync_target_state(
                enabled=True,
                config={"name": cloud.get("name"), "host": cloud.get("host"), "schema": schema},
                last_sync_utc=now,
            )

    def _config_sync_loop(self) -> None:
        next_config_pull_mono = 0.0
        next_bulk_sync_mono = 0.0
        next_mirror_reconcile_mono = 0.0
        next_target_reconcile_mono = 0.0
        next_report_templates_reconcile_mono = 0.0
        # Log "pushed nothing" once per outage, not every 30s for ever.
        self._report_templates_zero_logged = False
        while not self._stop_event.is_set():
            try:
                if self._cloud_sync_possible():
                    now_mono = time.monotonic()
                    if now_mono >= next_bulk_sync_mono:
                        self._flush_data_outbox_burst()
                        next_bulk_sync_mono = now_mono + float(self._data_bulk_sync_interval_seconds)
                # Keep config operations on a slower cadence so they do not block
                # continuous data sync and cloud live updates.
                now_mono = time.monotonic()
                if now_mono >= next_config_pull_mono:
                    self._pull_config_from_cloud_once()
                    if not self._disable_config_push:
                        self._flush_config_outbox_once()
                    next_config_pull_mono = now_mono + float(self._config_pull_interval_seconds)
                # Reconcile Lite-readable mirror tables (alarms_setup,
                # triggers_limits, dashboard_configurations, gateway_configurations,
                # devices). The per-save daemon-thread mirror occasionally
                # drops writes; this idempotent catch-up compares local vs
                # cloud version and re-pushes anything stale. Cheap when
                # nothing has changed (one SELECT per domain).
                #
                # Cadence: every 2 s. The previous 5 s window meant a
                # dashboard edit on the desktop could lag the Lite view by
                # up to 5 s even when the per-save mirror landed
                # immediately. 2 s is fast enough to feel "live" without
                # turning the reconcile into a hot loop (each tick is one
                # SELECT per domain on Supabase + at most one UPSERT per
                # stale row, plus the historical-data sync is unaffected
                # because it runs on its own thread).
                if self._cloud_sync_possible() and now_mono >= next_mirror_reconcile_mono:
                    try:
                        self._reconcile_lite_mirror_tables_once()
                    except Exception:
                        # Reconciler is best-effort; never poison the loop.
                        pass
                    next_mirror_reconcile_mono = now_mono + 2.0  # every 2s
                # Re-align sync_targets row with database_configurations.
                # Picks up UI toggles without a backend restart and clears
                # stale "no target" errors after the user adds a cloud DB.
                if now_mono >= next_target_reconcile_mono:
                    try:
                        self._reconcile_sync_targets_with_config()
                    except Exception:
                        pass
                    next_target_reconcile_mono = now_mono + 10.0  # every 10s
                # Bulk re-push of report_templates to Supabase. The per-save
                # mirror handles the steady-state case, but a one-shot
                # startup hook can miss the window if the cloud target
                # wasn't resolvable yet. Periodic reconcile guarantees
                # eventual consistency for Lite — we cap the cadence at
                # 30 s because each invocation reads + upserts every local
                # template row (only a few KB), and Lite reads cache for
                # the operator session anyway.
                if self._cloud_sync_possible() and now_mono >= next_report_templates_reconcile_mono:
                    # 2026-10-17: this was `except Exception: pass`, and the
                    # function it calls returns 0 just as silently when there
                    # is no cloud target. Measured that day: Supabase held ONE
                    # report_template while two edges held 15 and 269 - and
                    # nothing anywhere said why. A mirror that can stop
                    # without saying so is a mirror nobody can trust.
                    try:
                        from app.state import reports_store as _rs  # late import
                        pushed = _rs.reconcile_templates_to_cloud()
                        if pushed == 0 and not self._report_templates_zero_logged:
                            self._report_templates_zero_logged = True
                            import logging
                            logging.getLogger("trustnode.mirror").warning(
                                "report template mirror pushed 0 templates - "
                                "no cloud target resolved, or every row failed. "
                                "Lite will show an empty Templates tab.")
                        elif pushed:
                            self._report_templates_zero_logged = False
                    except Exception as exc:  # noqa: BLE001
                        import logging
                        logging.getLogger("trustnode.mirror").warning(
                            "report template mirror failed: %s: %s",
                            type(exc).__name__, exc)
                    next_report_templates_reconcile_mono = now_mono + 30.0  # every 30s
            except Exception as exc:
                self._upsert_sync_target_state(enabled=True, config={}, last_error=f"Config sync loop error: {exc}")
            self._sync_wakeup_event.wait(timeout=self._sync_interval_seconds)
            self._sync_wakeup_event.clear()

    def _reconcile_lite_mirror_tables_once(self) -> None:
        """Catch-up reconciliation between local config_documents_scoped
        and the cloud mirror tables Lite reads from. Fixes the gap where
        _mirror_config_doc_to_cloud's daemon thread silently dropped a
        write — without this, an operator clearing alarms on the edge
        would see Lite stuck on the old list until the next bootstrap
        save accidentally re-mirrored it.

        Idempotent: if cloud version >= local version we skip. If a
        domain isn't represented in the cloud mirror table at all we
        upsert it. Runs ~every 5s from the config sync loop."""
        cloud = self._get_cloud_database_target()
        if not cloud:
            return
        domains = (
            "alarms_setup",
            "triggers_limits",
            "dashboard_configurations",
            "gateway_configurations",
            "devices",
        )
        # Pull local rows for all mirrored domains in one trip. SQLite expects
        # one '?' per element, so we build the placeholders dynamically rather
        # than hard-coding a 3-tuple as before.
        placeholders = ",".join("?" * len(domains))
        with self._lock:
            with self._connect() as conn:
                rows = list(conn.execute(
                    f"SELECT scope_key, domain, payload_json, version, updated_utc "
                    f"FROM config_documents_scoped WHERE domain IN ({placeholders})",
                    domains,
                ).fetchall())
                # Fallback for older edges that only ever wrote unscoped
                # config_documents rows. Resolve a synthetic scope_key from
                # app_settings so the missing domains can finally land in
                # cloud. Once the operator hits Save in the new UI the
                # scoped writer takes over and this branch is a no-op.
                covered = {str(r["domain"] or "") for r in rows}
                missing = [d for d in domains if d not in covered]
                if missing:
                    try:
                        srow = conn.execute(
                            "SELECT payload_json FROM config_documents WHERE domain='app_settings'"
                        ).fetchone()
                        settings = {}
                        if srow and srow["payload_json"]:
                            settings = json.loads(str(srow["payload_json"] or "{}")) or {}
                        edge_profile = settings.get("edge_profile") if isinstance(settings.get("edge_profile"), dict) else {}
                        edge_id = (
                            str(edge_profile.get("edge_id") or "").strip().lower()
                            or str(settings.get("edge_id") or "").strip().lower()
                            or str(getattr(self, "_local_edge_id", "") or "").strip().lower()
                        )
                        tenant_id = str(settings.get("tenant_id") or "default").strip().lower() or "default"
                        customer_id = (
                            str(edge_profile.get("linked_customer_id") or "").strip().lower()
                            or str(settings.get("customer_id") or "").strip().lower()
                            or "-"
                        )
                        synthetic_scope = f"{tenant_id}|{customer_id}|{edge_id}" if edge_id else ""
                        if synthetic_scope:
                            qmark = ",".join("?" * len(missing))
                            for ur in conn.execute(
                                f"SELECT domain, payload_json, version, updated_utc "
                                f"FROM config_documents WHERE domain IN ({qmark})",
                                missing,
                            ).fetchall() or []:
                                rows.append({
                                    "scope_key": synthetic_scope,
                                    "domain": ur["domain"],
                                    "payload_json": ur["payload_json"],
                                    "version": ur["version"],
                                    "updated_utc": ur["updated_utc"],
                                })
                    except Exception:
                        pass
        if not rows:
            return
        try:
            from sqlalchemy import text  # type: ignore
        except Exception:
            return
        schema = str(cloud.get("schema") or "public")
        try:
            engine, _ = self._get_or_create_cloud_engine(cloud, schema)
        except Exception:
            return
        # Group by domain so we can do one SELECT per domain to discover
        # the cloud versions, then upsert what's stale.
        local_by_domain: Dict[str, List[Tuple[str, str, int, str]]] = {}
        for r in rows:
            scope_key = str(r["scope_key"] or "")
            domain = str(r["domain"] or "")
            payload = str(r["payload_json"] or "")
            version = int(r["version"] or 0)
            updated = str(r["updated_utc"] or "")
            local_by_domain.setdefault(domain, []).append((scope_key, payload, version, updated))
        try:
            with engine.connect() as conn:
                for domain, entries in local_by_domain.items():
                    scope_keys = [e[0] for e in entries]
                    if not scope_keys:
                        continue
                    placeholders = ",".join([f":k{i}" for i in range(len(scope_keys))])
                    params = {f"k{i}": k for i, k in enumerate(scope_keys)}
                    cloud_versions: Dict[str, int] = {}
                    try:
                        result = conn.execute(
                            text(
                                f'SELECT scope_key, version FROM "{schema}"."{domain}" '
                                f"WHERE scope_key IN ({placeholders})"
                            ),
                            params,
                        )
                        for row in result:
                            cloud_versions[str(row[0] or "")] = int(row[1] or 0)
                    except Exception:
                        # Table missing or permission error — skip this domain.
                        continue
                    for scope_key, payload, version, updated in entries:
                        if cloud_versions.get(scope_key, 0) >= version:
                            continue
                        tenant_from_scope = (scope_key.split("|") or ["default"])[0] or "default"
                        try:
                            with engine.begin() as wconn:
                                wconn.execute(
                                    text(
                                        f"""
                                        INSERT INTO "{schema}"."{domain}"
                                          (tenant_id, scope_key, payload_json, version, updated_utc)
                                        VALUES (:tenant_id, :scope_key, CAST(:payload_json AS jsonb), :version, :updated_utc)
                                        ON CONFLICT (tenant_id, scope_key) DO UPDATE SET
                                          payload_json = EXCLUDED.payload_json,
                                          version      = EXCLUDED.version,
                                          updated_utc  = EXCLUDED.updated_utc
                                        """
                                    ),
                                    dict(
                                        tenant_id=tenant_from_scope,
                                        scope_key=scope_key,
                                        payload_json=payload,
                                        version=version,
                                        updated_utc=updated,
                                    ),
                                )
                        except Exception:
                            # Don't let one bad row block the others.
                            continue
        except Exception:
            return

    def _live_sync_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if self._cloud_sync_possible():
                    # Keep this loop focused on low-latency live snapshots only.
                    # Full historian/log batch sync runs in the config/bulk loop;
                    # mixing both paths here causes multi-second stalls.
                    started = time.monotonic()
                    for _ in range(int(self._live_sync_burst_batches)):
                        self._flush_live_outbox_once()
                        if (time.monotonic() - started) >= float(self._live_sync_burst_seconds):
                            break
                    # Nudge bulk/config sync worker after every live flush so
                    # historian catch-up can run immediately without blocking live.
                    self._sync_wakeup_event.set()
            except Exception as exc:
                self._set_data_sync_state(last_data_error=f"Live sync loop error: {exc}")
            self._live_sync_wakeup_event.wait(timeout=self._live_sync_interval_seconds)
            self._live_sync_wakeup_event.clear()

    def _flush_data_outbox_burst(self) -> int:
        total_rows = 0
        started = time.monotonic()
        for _ in range(int(self._data_sync_burst_batches)):
            synced_rows = int(self._flush_data_outbox_once() or 0)
            if synced_rows <= 0:
                break
            total_rows += synced_rows
            if (time.monotonic() - started) >= float(self._data_sync_burst_seconds):
                break
        return total_rows

    def _cloud_live_cache_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                prefer_cloud = self._prefer_cloud_reads()
                if prefer_cloud:
                    rows = self._fetch_live_rows_from_cloud_fast(self._cloud_live_cache_limit)
                    if not rows:
                        rows = self._fetch_live_rows_from_cloud(self._cloud_live_cache_limit)
                    if rows:
                        # The background loop runs under whichever tenant
                        # context was active when it last ticked. Cache the
                        # rows under that tenant key so we never serve them
                        # to a different tenant's API call.
                        cache_tenant = self._current_tenant_id() or "default"
                        with self._cloud_live_cache_lock:
                            self._cloud_live_cache_rows_by_tenant[cache_tenant] = rows
                            self._cloud_live_cache_updated_utc_by_tenant[cache_tenant] = self._utc_now()
            except Exception:
                pass
            self._stop_event.wait(timeout=self._cloud_live_cache_interval_seconds)

    def _fetch_live_rows_from_cloud_fast(self, limit: int) -> list[dict[str, Any]]:
        if self._strict_cloud_mirror:
            return self._fetch_live_rows_from_cloud(limit)
        cloud = self._get_cloud_database_target()
        if not cloud:
            return []
        tenant_id = self._current_tenant_id()
        try:
            from sqlalchemy import text  # type: ignore
        except Exception:
            return []

        schema = str(cloud.get("schema") or "public")
        lim = max(50, min(int(limit or 1000), 5000))
        try:
            engine, _ = self._get_or_create_cloud_engine(cloud, schema)
        except Exception:
            return []
        try:
            def _top_ts_ms(rows_in: list[Any]) -> int:
                if not rows_in:
                    return 0
                raw = str(rows_in[0][0] or "").strip()
                if not raw:
                    return 0
                try:
                    txt = raw.replace("Z", "+00:00")
                    if " " in txt and "T" not in txt:
                        txt = txt.replace(" ", "T")
                    return int(datetime.fromisoformat(txt).timestamp() * 1000)
                except Exception:
                    return 0

            gateway_configs: list[dict[str, Any]] | None = None

            def _infer_gateway_id(source: str, tag: str, plc_ip: str) -> str:
                nonlocal gateway_configs
                if gateway_configs is None:
                    gateway_configs_raw = self.get_config_domain("gateway_configurations")
                    gateway_configs = gateway_configs_raw if isinstance(gateway_configs_raw, list) else []
                candidates: list[str] = []
                for g in gateway_configs:
                    if not isinstance(g, dict):
                        continue
                    gid = str(g.get("id") or "").strip()
                    if not gid:
                        continue
                    g_type = str(g.get("gateway_type") or "").strip()
                    g_ip = str(g.get("plc_ip") or "").strip()
                    g_tags_raw = g.get("tags")
                    g_tags = [str(t or "").strip() for t in g_tags_raw] if isinstance(g_tags_raw, list) else []
                    if source and g_type and source != g_type:
                        continue
                    if plc_ip and g_ip and plc_ip != g_ip:
                        continue
                    if tag and g_tags and tag not in g_tags:
                        continue
                    candidates.append(gid)
                if len(candidates) == 1:
                    return candidates[0]
                return ""

            with engine.begin() as conn:
                try:
                    conn.execute(text("SET LOCAL lock_timeout = '1200ms'"))
                    conn.execute(text("SET LOCAL statement_timeout = '3000ms'"))
                except Exception:
                    pass
                def _fetch_rows_with_freshness_fallback(table_name: str, fetch_limit: int) -> list[Any]:
                    # IMPORTANT: tenant-scoped reads only. The previous fallback to an
                    # unscoped query leaked other tenants' rows whenever the caller's
                    # tenant happened to have no live_latest entries yet (the route
                    # then relabeled the rows as the caller's tenant_id).
                    try:
                        return conn.execute(
                            text(
                                f"""
                                SELECT ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                                       tag_name, value, quality, quality_label
                                FROM "{schema}"."{table_name}"
                                WHERE tenant_id = :tenant
                                ORDER BY ts_utc DESC
                                LIMIT :lim
                                """
                            ),
                            {"tenant": tenant_id, "lim": fetch_limit},
                        ).fetchall()
                    except Exception:
                        return []

                live_rows = _fetch_rows_with_freshness_fallback("live_latest", lim)
                sample_limit = min(max(lim * 4, 500), 4000)
                plc_rows = _fetch_rows_with_freshness_fallback("plc_readings", sample_limit)

            now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            # Merge sources by (gateway, tag) and keep strictly freshest row.
            # This avoids backward jumps caused by source switching between
            # live_latest and plc_readings snapshots.
            latest_row_by_key: dict[tuple[str, str], tuple[int, Any]] = {}
            for r in [*(live_rows or []), *(plc_rows or [])]:
                source = str(r[1] or "")
                gateway_id_raw = str(r[2] or "").strip()
                gateway_name_raw = str(r[3] or "").strip()
                plc_ip_raw = str(r[5] or "").strip()
                database_name_raw = str(r[6] or "").strip()
                tag_name = str(r[7] or "")
                if not tag_name:
                    continue
                inferred_id = ""
                if not gateway_id_raw and not gateway_name_raw:
                    inferred_id = _infer_gateway_id(source, tag_name, plc_ip_raw)
                fallback_gateway = "|".join([x for x in [source, plc_ip_raw, database_name_raw] if x]) or "unknown_gateway"
                gateway_id = gateway_id_raw or gateway_name_raw or inferred_id or fallback_gateway
                ts_ms = _top_ts_ms([r])
                if ts_ms > 0 and max(0, now_ms - ts_ms) > int(self._live_source_max_stale_ms * 4):
                    # Drop very stale rows from either source.
                    continue
                key = (gateway_id, tag_name)
                prev = latest_row_by_key.get(key)
                if prev and ts_ms <= int(prev[0]):
                    continue
                latest_row_by_key[key] = (ts_ms, r)

            merged = sorted(latest_row_by_key.values(), key=lambda x: int(x[0] or 0), reverse=True)
            out: list[dict[str, Any]] = []
            for _, r in merged[:lim]:
                source = str(r[1] or "")
                gateway_id_raw = str(r[2] or "").strip()
                gateway_name_raw = str(r[3] or "").strip()
                plc_ip_raw = str(r[5] or "").strip()
                database_name_raw = str(r[6] or "").strip()
                tag_name = str(r[7] or "")
                inferred_id = ""
                if not gateway_id_raw and not gateway_name_raw:
                    inferred_id = _infer_gateway_id(source, tag_name, plc_ip_raw)
                fallback_gateway = "|".join([x for x in [source, plc_ip_raw, database_name_raw] if x]) or "unknown_gateway"
                gateway_id = gateway_id_raw or gateway_name_raw or inferred_id or fallback_gateway
                out.append(
                    {
                        "ts": str(r[0] or ""),
                        "tenant_id": tenant_id,
                        "source": source,
                        "gateway_id": gateway_id,
                        "gateway_name": gateway_name_raw or gateway_id_raw or inferred_id or fallback_gateway,
                        "device_name": str(r[4] or ""),
                        "plc_ip": plc_ip_raw,
                        "database_name": database_name_raw,
                        "tag": tag_name,
                        "value": r[8],
                        "quality": r[9],
                        "quality_label": str(r[10] or ""),
                    }
                )
            return out
        except Exception:
            return []

    def _fetch_historian_rows_from_cloud(
        self,
        limit: int,
        gateway: str = "",
        device: str = "",
        tag: str = "",
        from_utc: str = "",
        to_utc: str = "",
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        cloud = self._get_cloud_database_target()
        if not cloud:
            return []
        tenant_id = self._current_tenant_id()
        try:
            from sqlalchemy import text  # type: ignore
        except Exception:
            return []
        schema = str(cloud.get("schema") or "public")
        lim = max(1, min(int(limit or 1000), 50000))
        off = max(0, int(offset or 0))
        gateway_txt = str(gateway or "").strip()
        device_txt = str(device or "").strip()
        tag_txt = str(tag or "").strip()
        from_txt = self._normalize_utc_filter(from_utc)
        to_txt = self._normalize_utc_filter(to_utc)
        filters_sql = ""
        params: dict[str, Any] = {"lim": lim, "off": off, "tenant": tenant_id}
        if gateway_txt:
            filters_sql += " AND (COALESCE(gateway_name,'') = :gateway OR COALESCE(gateway_id,'') = :gateway)"
            params["gateway"] = gateway_txt
        if device_txt:
            filters_sql += " AND LOWER(COALESCE(device_name,'')) LIKE LOWER(:device_like)"
            params["device_like"] = f"%{device_txt}%"
        if tag_txt:
            filters_sql += " AND LOWER(COALESCE(tag_name,'')) LIKE LOWER(:tag_like)"
            params["tag_like"] = f"%{tag_txt}%"
        if from_txt:
            filters_sql += " AND ts_utc >= :from_utc"
            params["from_utc"] = from_txt
        if to_txt:
            filters_sql += " AND ts_utc <= :to_utc"
            params["to_utc"] = to_txt
        try:
            engine, _ = self._get_or_create_cloud_engine(cloud, schema)
        except Exception:
            return []
        try:
            if self._strict_cloud_mirror:
                with engine.begin() as conn:
                    rows = conn.execute(
                        text(
                            f"""
                            SELECT local_id, tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                                   tag_name, value, quality, quality_label
                            FROM "{schema}"."historian_readings"
                            WHERE tenant_id = :tenant AND local_id IS NOT NULL{filters_sql}
                            ORDER BY ts_utc DESC, COALESCE(local_id, 0) DESC, id DESC
                            LIMIT :lim
                            OFFSET :off
                            """
                        ),
                        params,
                    ).fetchall()
                out: list[dict[str, Any]] = []
                for r in rows:
                    out.append(
                        {
                            "local_id": int(r[0] or 0),
                            "ts": str(r[2] or ""),
                            "tenant_id": str(r[1] or tenant_id),
                            "source": str(r[3] or ""),
                            "gateway_id": str(r[4] or ""),
                            "gateway_name": str(r[5] or ""),
                            "device_name": str(r[6] or ""),
                            "plc_ip": str(r[7] or ""),
                            "database_name": str(r[8] or ""),
                            "tag": str(r[9] or ""),
                            "value": r[10],
                            "quality": r[11],
                            "quality_label": str(r[12] or ""),
                        }
                    )
                return out
            with engine.begin() as conn:
                hist_rows: list[Any] = []
                plc_rows: list[Any] = []
                def _top_ts_ms(rows_in: list[Any]) -> int:
                    if not rows_in:
                        return 0
                    raw = str(rows_in[0][0] or "").strip()
                    if not raw:
                        return 0
                    try:
                        txt = raw.replace("Z", "+00:00")
                        if " " in txt and "T" not in txt:
                            txt = txt.replace(" ", "T")
                        return int(datetime.fromisoformat(txt).timestamp() * 1000)
                    except Exception:
                        return 0

                def _fetch_rows_with_freshness_fallback(table_name: str) -> list[Any]:
                    # IMPORTANT: tenant-scoped reads only. The previous fallback to an
                    # unscoped query leaked other tenants' historian rows whenever the
                    # caller's tenant had no rows yet on a given table.
                    try:
                        return conn.execute(
                            text(
                                f"""
                                SELECT ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                                       tag_name, value, quality, quality_label
                                FROM "{schema}"."{table_name}"
                                WHERE tenant_id = :tenant{filters_sql}
                                ORDER BY ts_utc DESC
                                LIMIT :lim
                                OFFSET :off
                                """
                            ),
                            params,
                        ).fetchall()
                    except Exception:
                        return []

                hist_rows = _fetch_rows_with_freshness_fallback("historian_readings")
                plc_rows = _fetch_rows_with_freshness_fallback("plc_readings")

                hist_top = _top_ts_ms(hist_rows)
                plc_top = _top_ts_ms(plc_rows)
                # Prefer the freshest data source. This avoids stale historian pages
                # when deployments actively write to plc_readings.
                if hist_rows and (hist_top >= plc_top or not plc_rows):
                    rows = hist_rows
                elif plc_rows:
                    rows = plc_rows
                else:
                    rows = []
            out: list[dict[str, Any]] = []
            gateway_configs_raw = self.get_config_domain("gateway_configurations")
            gateway_configs = gateway_configs_raw if isinstance(gateway_configs_raw, list) else []

            def _infer_gateway_id(source: str, tag: str, plc_ip: str) -> str:
                candidates: list[str] = []
                for g in gateway_configs:
                    if not isinstance(g, dict):
                        continue
                    gid = str(g.get("id") or "").strip()
                    if not gid:
                        continue
                    g_type = str(g.get("gateway_type") or "").strip()
                    g_ip = str(g.get("plc_ip") or "").strip()
                    g_tags_raw = g.get("tags")
                    g_tags = [str(t or "").strip() for t in g_tags_raw] if isinstance(g_tags_raw, list) else []
                    if source and g_type and source != g_type:
                        continue
                    if plc_ip and g_ip and plc_ip != g_ip:
                        continue
                    if tag and g_tags and tag not in g_tags:
                        continue
                    candidates.append(gid)
                if len(candidates) == 1:
                    return candidates[0]
                return ""

            for r in rows:
                source = str(r[1] or "")
                gateway_id_raw = str(r[2] or "").strip()
                gateway_name_raw = str(r[3] or "").strip()
                plc_ip_raw = str(r[5] or "").strip()
                database_name_raw = str(r[6] or "").strip()
                tag_name = str(r[7] or "")
                inferred_id = _infer_gateway_id(source, tag_name, plc_ip_raw)
                fallback_gateway = "|".join(
                    [x for x in [source, plc_ip_raw, database_name_raw] if x]
                ) or "unknown_gateway"
                gateway_id = gateway_id_raw or gateway_name_raw or inferred_id or fallback_gateway
                gateway_name = gateway_name_raw or gateway_id_raw or inferred_id or fallback_gateway
                out.append(
                    {
                        "ts": str(r[0] or ""),
                        "tenant_id": tenant_id,
                        "source": source,
                        "gateway_id": gateway_id,
                        "gateway_name": gateway_name,
                        "device_name": str(r[4] or ""),
                        "plc_ip": plc_ip_raw,
                        "database_name": database_name_raw,
                        "tag": tag_name,
                        "value": r[8],
                        "quality": r[9],
                        "quality_label": str(r[10] or ""),
                    }
                )
            return out
        except Exception:
            return []
    def _fetch_log_rows_from_cloud(self, limit: int) -> list[dict[str, Any]]:
        cloud = self._get_cloud_database_target()
        if not cloud:
            return []
        tenant_id = self._current_tenant_id()
        try:
            from sqlalchemy import text  # type: ignore
        except Exception:
            return []
        schema = str(cloud.get("schema") or "public")
        lim = max(1, min(int(limit or 2000), 10000))
        try:
            engine, _ = self._get_or_create_cloud_engine(cloud, schema)
        except Exception:
            return []
        try:
            with engine.begin() as conn:
                rows = conn.execute(
                    text(
                        f"""
                        SELECT local_id, ts_utc, level, category, message, gateway_id, gateway_name, device_name, database_name
                        FROM "{schema}"."app_logs"
                        WHERE tenant_id = :tenant AND local_id IS NOT NULL
                        ORDER BY COALESCE(local_id, 0) DESC, id DESC
                        LIMIT :lim
                        """
                    ),
                    {"lim": lim, "tenant": tenant_id},
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "local_id": int(r[0] or 0),
                        "ts": str(r[1] or ""),
                        "tenant_id": tenant_id,
                        "level": str(r[2] or "info"),
                        "category": str(r[3] or "system"),
                        "message": str(r[4] or ""),
                        "gateway_id": str(r[5] or ""),
                        "gateway_name": str(r[6] or ""),
                        "device_name": str(r[7] or ""),
                        "database_name": str(r[8] or ""),
                    }
                )
            return out
        except Exception:
            return []

    def _fetch_live_rows_from_cloud(self, limit: int) -> list[dict[str, Any]]:
        cloud = self._get_cloud_database_target()
        if not cloud:
            return []
        tenant_id = self._current_tenant_id()
        try:
            from sqlalchemy import text  # type: ignore
        except Exception:
            return []
        schema = str(cloud.get("schema") or "public")
        lim = max(1, min(int(limit or 1000), 20000))
        try:
            engine, _ = self._get_or_create_cloud_engine(cloud, schema)
        except Exception:
            return []
        try:
            if self._strict_cloud_mirror:
                with engine.begin() as conn:
                    def _row_ts_ms(raw_ts: str) -> int:
                        txt = str(raw_ts or "").strip()
                        if not txt:
                            return 0
                        try:
                            txt = txt.replace("Z", "+00:00")
                            if " " in txt and "T" not in txt:
                                txt = txt.replace(" ", "T")
                            return int(datetime.fromisoformat(txt).timestamp() * 1000)
                        except Exception:
                            return 0

                    # Fast path: use cloud live snapshot table first.
                    live_rows = conn.execute(
                        text(
                            f"""
                            SELECT tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                                   tag_name, value, quality, quality_label
                            FROM "{schema}"."live_latest"
                            WHERE tenant_id = :tenant
                            ORDER BY ts_utc DESC
                            LIMIT :lim
                            """
                        ),
                        {"lim": lim, "tenant": tenant_id},
                    ).fetchall()
                    live_top_ms = _row_ts_ms(str(live_rows[0][1] if live_rows else ""))
                    hist_top_row = conn.execute(
                        text(
                            f"""
                            SELECT ts_utc
                            FROM "{schema}"."historian_readings"
                            WHERE tenant_id = :tenant AND local_id IS NOT NULL
                            ORDER BY COALESCE(local_id, 0) DESC, id DESC
                            LIMIT 1
                            """
                        ),
                        {"tenant": tenant_id},
                    ).fetchone()
                    hist_top_ms = _row_ts_ms(str(hist_top_row[0] if hist_top_row else ""))
                    # Keep strict mirror, but avoid serving stale live_latest when
                    # historian has newer mirrored rows already available.
                    prefer_live_rows = bool(live_rows) and (
                        hist_top_ms <= 0 or live_top_ms >= (hist_top_ms - 1200)
                    )
                    if prefer_live_rows:
                        out_live: list[dict[str, Any]] = []
                        for r in live_rows:
                            out_live.append(
                                {
                                    "tenant_id": str(r[0] or tenant_id),
                                    "ts": str(r[1] or ""),
                                    "source": str(r[2] or ""),
                                    "gateway_id": str(r[3] or ""),
                                    "gateway_name": str(r[4] or ""),
                                    "device_name": str(r[5] or ""),
                                    "plc_ip": str(r[6] or ""),
                                    "database_name": str(r[7] or ""),
                                    "tag": str(r[8] or ""),
                                    "value": r[9],
                                    "quality": r[10],
                                    "quality_label": str(r[11] or ""),
                                }
                            )
                        return out_live

                    # Fallback: derive latest per (gateway, tag) from historian.
                    rows = conn.execute(
                        text(
                            f"""
                            SELECT local_id, tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                                   tag_name, value, quality, quality_label
                            FROM (
                              SELECT DISTINCT ON (gateway_id, tag_name)
                                     local_id, tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                                     tag_name, value, quality, quality_label
                              FROM "{schema}"."historian_readings"
                              WHERE tenant_id = :tenant AND local_id IS NOT NULL
                              ORDER BY gateway_id, tag_name, COALESCE(local_id, 0) DESC, id DESC
                            ) latest
                            ORDER BY ts_utc DESC
                            LIMIT :lim
                            """
                        ),
                        {"lim": lim, "tenant": tenant_id},
                    ).fetchall()
                out: list[dict[str, Any]] = []
                for r in rows:
                    out.append(
                        {
                            "local_id": int(r[0] or 0),
                            "tenant_id": str(r[1] or tenant_id),
                            "ts": str(r[2] or ""),
                            "source": str(r[3] or ""),
                            "gateway_id": str(r[4] or ""),
                            "gateway_name": str(r[5] or ""),
                            "device_name": str(r[6] or ""),
                            "plc_ip": str(r[7] or ""),
                            "database_name": str(r[8] or ""),
                            "tag": str(r[9] or ""),
                            "value": r[10],
                            "quality": r[11],
                            "quality_label": str(r[12] or ""),
                        }
                    )
                return out
            def _top_ts_ms(rows_in: list[Any]) -> int:
                if not rows_in:
                    return 0
                raw = str(rows_in[0][0] or "").strip()
                if not raw:
                    return 0
                try:
                    txt = raw.replace("Z", "+00:00")
                    if " " in txt and "T" not in txt:
                        txt = txt.replace(" ", "T")
                    return int(datetime.fromisoformat(txt).timestamp() * 1000)
                except Exception:
                    return 0

            def _fetch_rows_with_freshness_fallback(conn: Any, table_name: str, order_clause: str, fetch_limit: int) -> list[Any]:
                scoped_rows: list[Any] = []
                unscoped_rows: list[Any] = []
                base_sql = f"""
                            SELECT ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                                   tag_name, value, quality, quality_label
                            FROM "{schema}"."{table_name}"
                        """
                try:
                    scoped_rows = conn.execute(
                        text(
                            base_sql
                            + f"""
                            WHERE tenant_id = :tenant
                            ORDER BY {order_clause}
                            LIMIT :lim
                            """
                        ),
                        {"lim": fetch_limit, "tenant": tenant_id},
                    ).fetchall()
                except Exception:
                    scoped_rows = []
                try:
                    unscoped_rows = conn.execute(
                        text(
                            base_sql
                            + f"""
                            ORDER BY {order_clause}
                            LIMIT :lim
                            """
                        ),
                        {"lim": fetch_limit},
                    ).fetchall()
                except Exception:
                    unscoped_rows = []
                if scoped_rows:
                    return scoped_rows
                return unscoped_rows

            with engine.begin() as conn:
                live_rows: list[Any] = []
                hist_rows: list[Any] = []
                plc_rows: list[Any] = []
                live_rows = _fetch_rows_with_freshness_fallback(conn, "live_latest", "ts_utc DESC", lim)

                # Fetch historian/plc rows and prefer whichever source is freshest.
                # This prevents stale cloud live widgets when live_latest lags behind.
                sample_limit = min(max(lim * 2, 500), 3000)
                hist_rows = _fetch_rows_with_freshness_fallback(conn, "historian_readings", "ts_utc DESC", sample_limit)
                plc_rows = _fetch_rows_with_freshness_fallback(conn, "plc_readings", "ts_utc DESC", sample_limit)

                live_top = _top_ts_ms(live_rows)
                hist_top = _top_ts_ms(hist_rows)
                plc_top = _top_ts_ms(plc_rows)
                freshest = max(hist_top, plc_top)
                if live_rows and live_top >= freshest - 400:
                    rows = live_rows
                elif hist_rows and hist_top >= plc_top:
                    rows = hist_rows
                elif plc_rows:
                    rows = plc_rows
                else:
                    rows = live_rows
            out: list[dict[str, Any]] = []
            gateway_configs_raw = self.get_config_domain("gateway_configurations")
            gateway_configs = gateway_configs_raw if isinstance(gateway_configs_raw, list) else []

            def _infer_gateway_id(source: str, tag: str, plc_ip: str) -> str:
                candidates: list[str] = []
                for g in gateway_configs:
                    if not isinstance(g, dict):
                        continue
                    gid = str(g.get("id") or "").strip()
                    if not gid:
                        continue
                    g_type = str(g.get("gateway_type") or "").strip()
                    g_ip = str(g.get("plc_ip") or "").strip()
                    g_tags_raw = g.get("tags")
                    g_tags = [str(t or "").strip() for t in g_tags_raw] if isinstance(g_tags_raw, list) else []
                    if source and g_type and source != g_type:
                        continue
                    if plc_ip and g_ip and plc_ip != g_ip:
                        continue
                    if tag and g_tags and tag not in g_tags:
                        continue
                    candidates.append(gid)
                if len(candidates) == 1:
                    return candidates[0]
                return ""

            seen: set[tuple[str, str]] = set()
            for r in rows:
                source = str(r[1] or "")
                gateway_id_raw = str(r[2] or "").strip()
                gateway_name_raw = str(r[3] or "").strip()
                plc_ip_raw = str(r[5] or "").strip()
                database_name_raw = str(r[6] or "").strip()
                tag_name = str(r[7] or "")
                inferred_id = _infer_gateway_id(source, tag_name, plc_ip_raw)
                fallback_gateway = "|".join(
                    [x for x in [source, plc_ip_raw, database_name_raw] if x]
                ) or "unknown_gateway"
                gateway_id = gateway_id_raw or gateway_name_raw or inferred_id or fallback_gateway
                if not tag_name:
                    continue
                key = (gateway_id, tag_name)
                if key in seen:
                    continue
                seen.add(key)
                out.append(
                    {
                        "ts": str(r[0] or ""),
                        "tenant_id": tenant_id,
                        "source": source,
                        "gateway_id": gateway_id,
                        "gateway_name": gateway_name_raw or gateway_id_raw or inferred_id or fallback_gateway,
                        "device_name": str(r[4] or ""),
                        "plc_ip": plc_ip_raw,
                        "database_name": database_name_raw,
                        "tag": tag_name,
                        "value": r[8],
                        "quality": r[9],
                        "quality_label": str(r[10] or ""),
                    }
                )
                if len(out) >= lim:
                    break
            return out
        except Exception:
            return []

    def _get_data_sync_state(self) -> dict[str, Any]:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT last_historian_id, last_log_id, last_data_sync_utc, last_data_error,
                           total_historian_synced, total_logs_synced
                    FROM data_sync_state WHERE id = 1
                    """
                ).fetchone()
                if not row:
                    return {
                        "last_historian_id": 0,
                        "last_log_id": 0,
                        "last_data_sync_utc": "",
                        "last_data_error": "",
                        "total_historian_synced": 0,
                        "total_logs_synced": 0,
                    }
                return {
                    "last_historian_id": int(row["last_historian_id"] or 0),
                    "last_log_id": int(row["last_log_id"] or 0),
                    "last_data_sync_utc": str(row["last_data_sync_utc"] or ""),
                    "last_data_error": str(row["last_data_error"] or ""),
                    "total_historian_synced": int(row["total_historian_synced"] or 0),
                    "total_logs_synced": int(row["total_logs_synced"] or 0),
                }

    def _set_data_sync_state(
        self,
        *,
        last_historian_id: int | None = None,
        last_log_id: int | None = None,
        last_data_sync_utc: str | None = None,
        last_data_error: str | None = None,
        total_historian_synced_delta: int = 0,
        total_logs_synced_delta: int = 0,
    ) -> None:
        now = self._utc_now()
        state = self._get_data_sync_state()
        hist_id = int(last_historian_id if last_historian_id is not None else state.get("last_historian_id", 0))
        log_id = int(last_log_id if last_log_id is not None else state.get("last_log_id", 0))
        sync_utc = str(
            last_data_sync_utc
            if last_data_sync_utc is not None
            else state.get("last_data_sync_utc", "")
        )
        sync_err = str(
            last_data_error
            if last_data_error is not None
            else state.get("last_data_error", "")
        )
        total_hist = int(state.get("total_historian_synced", 0)) + max(0, int(total_historian_synced_delta or 0))
        total_logs = int(state.get("total_logs_synced", 0)) + max(0, int(total_logs_synced_delta or 0))
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO data_sync_state
                    (id, last_historian_id, last_log_id, last_data_sync_utc, last_data_error, total_historian_synced, total_logs_synced, updated_utc)
                    VALUES(1, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      last_historian_id = excluded.last_historian_id,
                      last_log_id = excluded.last_log_id,
                      last_data_sync_utc = excluded.last_data_sync_utc,
                      last_data_error = excluded.last_data_error,
                      total_historian_synced = excluded.total_historian_synced,
                      total_logs_synced = excluded.total_logs_synced,
                      updated_utc = excluded.updated_utc
                    """,
                    (hist_id, log_id, sync_utc, sync_err, total_hist, total_logs, now),
                )

    def _upsert_cloud_live_latest_rows(self, conn: Any, schema: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        from sqlalchemy import text  # type: ignore
        ordered_rows = sorted(
            rows,
            key=lambda r: (
                str(r.get("tenant_id") or ""),
                str(r.get("gateway_id") or ""),
                str(r.get("tag_name") or ""),
            ),
        )

        conn.execute(
            text(
                f"""
                INSERT INTO "{schema}"."live_latest"
                (tenant_id, gateway_id, tag_name, ts_utc, source, gateway_name, device_name, plc_ip, database_name, value, quality, quality_label, updated_utc)
                VALUES
                (:tenant_id, :gateway_id, :tag_name, CAST(:ts_utc AS timestamptz), :source, :gateway_name, :device_name, :plc_ip, :database_name, :value, :quality, :quality_label, CAST(:updated_utc AS timestamptz))
                ON CONFLICT(tenant_id, gateway_id, tag_name) DO UPDATE SET
                  tenant_id = excluded.tenant_id,
                  ts_utc = excluded.ts_utc,
                  source = excluded.source,
                  gateway_name = excluded.gateway_name,
                  device_name = excluded.device_name,
                  plc_ip = excluded.plc_ip,
                  database_name = excluded.database_name,
                  value = excluded.value,
                  quality = excluded.quality,
                  quality_label = excluded.quality_label,
                  updated_utc = excluded.updated_utc
                """
            ),
            ordered_rows,
        )

    def _enqueue_live_fast_pending(self, rows: list[dict[str, Any]], max_local_id: int | None = None) -> None:
        if not rows:
            return
        with self._lock:
            for row in rows:
                tenant_id = normalize_tenant_id(str(row.get("tenant_id") or "default"))
                gateway_id = str(row.get("gateway_id") or "")
                tag_name = str(row.get("tag_name") or "")
                if not gateway_id or not tag_name:
                    continue
                self._live_fast_pending_latest[(tenant_id, gateway_id, tag_name)] = {
                    "tenant_id": tenant_id,
                    "gateway_id": gateway_id,
                    "tag_name": tag_name,
                    "ts_utc": str(row.get("ts_utc") or ""),
                    "source": str(row.get("source") or ""),
                    "gateway_name": str(row.get("gateway_name") or ""),
                    "device_name": str(row.get("device_name") or ""),
                    "plc_ip": str(row.get("plc_ip") or ""),
                    "database_name": str(row.get("database_name") or ""),
                    "value": row.get("value"),
                    "quality": row.get("quality"),
                    "quality_label": str(row.get("quality_label") or ""),
                    "updated_utc": str(row.get("updated_utc") or self._utc_now()),
                }
            if max_local_id and int(max_local_id) > 0:
                self._live_fast_last_local_id = max(self._live_fast_last_local_id, int(max_local_id))

    def _drain_live_fast_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._live_fast_pending_latest:
                return []
            rows = list(self._live_fast_pending_latest.values())
            self._live_fast_pending_latest.clear()
            return rows

    def _collect_live_latest_incremental_rows(self) -> tuple[list[dict[str, Any]], int]:
        now = self._utc_now()
        latest_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        latest_id_by_key: dict[tuple[str, str, str], int] = {}
        max_id = int(self._live_fast_last_local_id or 0)
        pending_rows = self._drain_live_fast_pending()
        if pending_rows:
            for row in pending_rows:
                key = (
                    normalize_tenant_id(str(row.get("tenant_id") or "default")),
                    str(row.get("gateway_id") or ""),
                    str(row.get("tag_name") or ""),
                )
                if not key[1] or not key[2]:
                    continue
                latest_by_key[key] = {
                    "tenant_id": key[0],
                    "gateway_id": key[1],
                    "tag_name": key[2],
                    "ts_utc": str(row.get("ts_utc") or ""),
                    "source": str(row.get("source") or ""),
                    "gateway_name": str(row.get("gateway_name") or ""),
                    "device_name": str(row.get("device_name") or ""),
                    "plc_ip": str(row.get("plc_ip") or ""),
                    "database_name": str(row.get("database_name") or ""),
                    "value": row.get("value"),
                    "quality": row.get("quality"),
                    "quality_label": str(row.get("quality_label") or ""),
                    "updated_utc": now,
                }

        # When we already have fresh per-tag deltas from append_historian_rows,
        # skip extra local DB scans in the hot path.
        if latest_by_key:
            return list(latest_by_key.values()), max_id

        with self._lock:
            with self._connect() as conn:
                if max_id <= 0:
                    # Operator 2026-08-21 (BOOT LOCK-STORM FIX): the previous
                    # comment had it backwards. `id` is INTEGER PRIMARY KEY
                    # AUTOINCREMENT (the rowid), so ORDER BY id DESC LIMIT n is a
                    # reverse rowid walk (2 ms on an 8 GB store). ORDER BY ts_utc
                    # DESC has NO usable index without a tenant predicate
                    # (idx_hist_tenant_ts is (tenant_id, ts_utc)): EXPLAIN showed
                    # "SCAN ... COVERING INDEX idx_hist_tenant_ts | USE TEMP
                    # B-TREE FOR ORDER BY" — a full scan + sort of the whole
                    # table, ~38 s while HOLDING self._lock, and it re-ran every
                    # live-sync tick while the cursor was still 0. Every other
                    # _lock user (health refresh, config loops, deferred boot
                    # init, UI handlers) queued behind it -> gateways resumed
                    # 30-40 s late and, with the UI open, the sync handlers
                    # exhausted the threadpool (231 threads) and the backend
                    # looked dead. Same rows either way: ts_utc and id increase
                    # monotonically together.
                    db_rows = conn.execute(
                        """
                        SELECT id, tenant_id, ts_utc, gateway_id, gateway_name, device_name, plc_ip, database_name,
                               tag_name, value, value_text, data_type, quality, quality_label, source
                        FROM historian_readings
                        ORDER BY id DESC
                        LIMIT ?
                        """,
                        (self._live_fast_initial_rows,),
                    ).fetchall()
                else:
                    db_rows = conn.execute(
                        """
                        SELECT id, tenant_id, ts_utc, gateway_id, gateway_name, device_name, plc_ip, database_name,
                               tag_name, value, value_text, data_type, quality, quality_label, source
                        FROM historian_readings
                        WHERE id > ?
                        ORDER BY id ASC
                        LIMIT ?
                        """,
                        (max_id, self._live_fast_batch_size),
                    ).fetchall()

        if not db_rows:
            return [], max_id

        for r in db_rows:
            row_id = int(r["id"] or 0)
            if row_id > max_id:
                max_id = row_id
            tenant_id = normalize_tenant_id(str(r["tenant_id"] or "default"))
            gateway_id = str(r["gateway_id"] or "")
            tag_name = str(r["tag_name"] or "")
            if not tag_name or not gateway_id:
                continue
            key = (tenant_id, gateway_id, tag_name)
            prev_row_id = int(latest_id_by_key.get(key) or 0)
            # Keep only the newest row per (tenant, gateway, tag), regardless of
            # scan direction (initial DESC or incremental ASC).
            if prev_row_id and row_id <= prev_row_id:
                continue
            latest_id_by_key[key] = row_id
            latest_by_key[key] = {
                "tenant_id": tenant_id,
                "gateway_id": gateway_id,
                "tag_name": tag_name,
                "ts_utc": str(r["ts_utc"] or ""),
                "source": str(r["source"] or ""),
                "gateway_name": str(r["gateway_name"] or ""),
                "device_name": str(r["device_name"] or ""),
                "plc_ip": str(r["plc_ip"] or ""),
                "database_name": str(r["database_name"] or ""),
                "value": r["value"],
                "value_text": r["value_text"] if "value_text" in r.keys() else None,
                "data_type": (r["data_type"] if "data_type" in r.keys() else None) or "",
                "quality": r["quality"],
                "quality_label": str(r["quality_label"] or ""),
                "updated_utc": now,
            }

        return list(latest_by_key.values()), max_id

    def _flush_live_outbox_once(self) -> None:
        cloud = self._get_cloud_database_target()
        if not cloud:
            return
        live_rows, max_local_id = self._collect_live_latest_incremental_rows()
        if not live_rows:
            return
        try:
            from sqlalchemy import text  # type: ignore
        except Exception as exc:
            self._set_data_sync_state(last_data_error=f"Live sync unavailable: {exc}")
            return

        schema = str(cloud.get("schema") or "public")
        try:
            engine, target_key = self._get_or_create_cloud_engine(cloud, schema)
            try:
                self._ensure_cloud_schema_once(engine, schema, target_key)
            except Exception:
                pass
            with engine.begin() as conn:
                try:
                    conn.execute(text("SET LOCAL lock_timeout = '1800ms'"))
                    conn.execute(text("SET LOCAL statement_timeout = '4000ms'"))
                except Exception:
                    pass
                self._upsert_cloud_live_latest_rows(conn, schema, live_rows)
            self._live_fast_last_local_id = max(self._live_fast_last_local_id, int(max_local_id or 0))
        except Exception as exc:
            self._enqueue_live_fast_pending(live_rows, max_local_id=max_local_id)
            self._set_data_sync_state(last_data_error=f"Live sync failed: {exc}")

    def _flush_data_outbox_once(self) -> int:
        cloud = self._get_cloud_database_target()
        if not cloud:
            self._set_data_sync_state(last_data_error="No enabled PostgreSQL cloud target configured")
            return 0
        try:
            from sqlalchemy import text  # type: ignore
        except Exception as exc:
            self._set_data_sync_state(last_data_error=f"SQLAlchemy unavailable: {exc}")
            return 0

        schema = str(cloud.get("schema") or "public")
        try:
            engine, target_key = self._get_or_create_cloud_engine(cloud, schema)
        except Exception as exc:
            self._set_data_sync_state(last_data_error=f"Cloud engine setup failed: {exc}")
            return 0
        state = self._get_data_sync_state()
        last_hist_id = int(state.get("last_historian_id", 0))
        last_log_id = int(state.get("last_log_id", 0))
        batch_size = int(self._data_sync_batch_size)
        log_batch_size = int(self._data_sync_log_batch_size)
        self._data_sync_tick = int(self._data_sync_tick) + 1
        sync_logs_this_tick = (self._data_sync_tick % int(self._data_sync_log_every_n)) == 0

        try:
            with self._hist_lock:
                with self._connect() as conn:
                    hist_rows = conn.execute(
                        """
                        SELECT id, tenant_id, ts_utc, gateway_id, gateway_name, device_name, plc_ip, database_name,
                               tag_name, value, value_text, data_type, quality, quality_label, source, created_utc
                        FROM historian_readings
                        WHERE id > ?
                        ORDER BY id ASC
                        LIMIT ?
                        """,
                        (last_hist_id, batch_size),
                    ).fetchall()
                    log_rows = []
                    if sync_logs_this_tick or not hist_rows:
                        log_rows = conn.execute(
                            """
                            SELECT id, tenant_id, ts_utc, level, category, message, gateway_id, gateway_name, device_name, database_name, created_utc
                            FROM app_logs
                            WHERE id > ?
                            ORDER BY id ASC
                            LIMIT ?
                            """,
                            (last_log_id, log_batch_size),
                        ).fetchall()
            if not hist_rows and not log_rows:
                # Don't clear last_data_error on a no-op tick. The error
                # from a failed real sync needs to stay visible until the
                # next SUCCESSFUL sync actually pushes rows, otherwise it
                # vanishes within a second and operators can't see why
                # their backlog isn't draining.
                # 2026-11-03: nothing to send is not worth a write. This ran
                # on every 80 ms tick AND on every historian append - five
                # or more fsyncs a second under the global lock on an idle
                # forwarder, competing with collection for the write lock.
                now_mono = time.monotonic()
                if now_mono - float(getattr(self, "_idle_sync_stamp_mono", 0.0) or 0.0) >= 60.0:
                    self._idle_sync_stamp_mono = now_mono
                    self._set_data_sync_state(last_data_sync_utc=self._utc_now())
                return 0

            try:
                self._ensure_cloud_schema_once(engine, schema, target_key)
            except Exception:
                # Do not block data flow on transient DDL deadlocks/locks.
                # Writes below will still work if schema already exists.
                pass

            with engine.begin() as conn:
                if hist_rows:
                    hist_payload_rows = [
                        {
                            "local_id": int(r["id"]),
                            "tenant_id": normalize_tenant_id(str(r["tenant_id"] or "default")),
                            "ts_utc": str(r["ts_utc"] or ""),
                            "gateway_id": str(r["gateway_id"] or ""),
                            "gateway_name": str(r["gateway_name"] or ""),
                            "device_name": str(r["device_name"] or ""),
                            "plc_ip": str(r["plc_ip"] or ""),
                            "database_name": str(r["database_name"] or ""),
                            "tag_name": str(r["tag_name"] or ""),
                            "value": r["value"],
                            "value_text": r["value_text"] if "value_text" in r.keys() else None,
                            "data_type": (r["data_type"] if "data_type" in r.keys() else None) or "",
                            "quality": r["quality"],
                            "quality_label": str(r["quality_label"] or ""),
                            "source": str(r["source"] or ""),
                            "created_utc": str(r["created_utc"] or ""),
                            "updated_utc": str(r["created_utc"] or self._utc_now()),
                        }
                        for r in hist_rows
                    ]
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."historian_readings"
                            (local_id, tenant_id, ts_utc, gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name, value, value_text, data_type, quality, quality_label, source, created_utc)
                            VALUES
                            (:local_id, :tenant_id, CAST(:ts_utc AS timestamptz), :gateway_id, :gateway_name, :device_name, :plc_ip, :database_name, :tag_name, :value, :value_text, :data_type, :quality, :quality_label, :source, CAST(:created_utc AS timestamptz))
                            ON CONFLICT(tenant_id, gateway_id, local_id) DO NOTHING
                            """
                        ),
                        hist_payload_rows,
                    )
                    # Keep legacy/default table in sync for compatibility.
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."plc_readings"
                            (local_id, tenant_id, ts_utc, gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name, value, value_text, data_type, quality, quality_label, source, created_utc)
                            VALUES
                            (:local_id, :tenant_id, CAST(:ts_utc AS timestamptz), :gateway_id, :gateway_name, :device_name, :plc_ip, :database_name, :tag_name, :value, :value_text, :data_type, :quality, :quality_label, :source, CAST(:created_utc AS timestamptz))
                            ON CONFLICT(tenant_id, gateway_id, local_id) DO NOTHING
                            """
                        ),
                        hist_payload_rows,
                    )
                    # Optional compatibility path: keep this disabled by default
                    # to avoid lock contention with the dedicated fast live lane.
                    if str(os.environ.get("TRUSTNODE_DATA_SYNC_UPSERT_LIVE_LATEST", "")).strip().lower() in {
                        "1",
                        "true",
                        "yes",
                        "on",
                    }:
                        live_latest_rows = {}
                        for row in hist_payload_rows:
                            key = (
                                str(row.get("tenant_id") or "default"),
                                str(row.get("gateway_id") or ""),
                                str(row.get("tag_name") or ""),
                            )
                            if not key[1] or not key[2]:
                                continue
                            prev = live_latest_rows.get(key)
                            if not prev:
                                live_latest_rows[key] = row
                                continue
                            prev_id = int(prev.get("local_id") or 0)
                            curr_id = int(row.get("local_id") or 0)
                            if curr_id >= prev_id:
                                live_latest_rows[key] = row
                        if live_latest_rows:
                            self._upsert_cloud_live_latest_rows(conn, schema, list(live_latest_rows.values()))
                if log_rows:
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."app_logs"
                            (local_id, tenant_id, ts_utc, level, category, message, gateway_id, gateway_name, device_name, database_name, created_utc)
                            VALUES
                            (:local_id, :tenant_id, CAST(:ts_utc AS timestamptz), :level, :category, :message, :gateway_id, :gateway_name, :device_name, :database_name, CAST(:created_utc AS timestamptz))
                            ON CONFLICT(tenant_id, gateway_id, local_id) DO NOTHING
                            """
                        ),
                        [
                            {
                                "local_id": int(r["id"]),
                                "tenant_id": normalize_tenant_id(str(r["tenant_id"] or "default")),
                                "ts_utc": str(r["ts_utc"] or ""),
                                "level": str(r["level"] or "info"),
                                "category": str(r["category"] or "system"),
                                "message": str(r["message"] or ""),
                                "gateway_id": str(r["gateway_id"] or ""),
                                "gateway_name": str(r["gateway_name"] or ""),
                                "device_name": str(r["device_name"] or ""),
                                "database_name": str(r["database_name"] or ""),
                                "created_utc": str(r["created_utc"] or ""),
                            }
                            for r in log_rows
                        ],
                    )

            if hist_rows:
                last_hist_id = max(int(r["id"]) for r in hist_rows)
            if log_rows:
                last_log_id = max(int(r["id"]) for r in log_rows)
            self._set_data_sync_state(
                last_historian_id=last_hist_id,
                last_log_id=last_log_id,
                last_data_sync_utc=self._utc_now(),
                last_data_error="",
                total_historian_synced_delta=len(hist_rows),
                total_logs_synced_delta=len(log_rows),
            )
            self._upsert_sync_target_state(
                enabled=True,
                config={"name": cloud.get("name"), "host": cloud.get("host"), "schema": schema},
                last_sync_utc=self._utc_now(),
                last_error="",
            )
            return len(hist_rows) + len(log_rows)
        except Exception as exc:
            # Persist the failure to app_logs as well as data_sync_state.
            # The state row is cleared on the next no-op tick, so without a
            # log entry there's no breadcrumb to diagnose why a backlog
            # stops draining when nothing is visible in the UI.
            err_msg = f"Data sync failed: {exc}"
            self._set_data_sync_state(last_data_error=err_msg)
            self._upsert_sync_target_state(
                enabled=True,
                config={"name": cloud.get("name"), "host": cloud.get("host"), "schema": schema},
                last_error=err_msg,
            )
            try:
                self.append_log_rows([
                    {
                        "ts_utc": self._utc_now(),
                        "level": "error",
                        "category": "cloud_sync",
                        "message": err_msg[:800],
                        "gateway_id": "",
                        "gateway_name": "",
                        "device_name": "",
                        "database_name": str(cloud.get("name") or ""),
                    }
                ])
            except Exception:
                pass
            return 0

    def _pre_migrate_tenant_columns(self, conn) -> None:
        """Add tenant_id to legacy tables before the schema script's indexes run.

        On the first launch of a newer build against an older app-store DB the
        executescript below creates CREATE INDEX statements that reference
        tenant_id on historian_readings / app_logs. SQLite's
        CREATE TABLE IF NOT EXISTS is a no-op when the table already exists, so
        the column never gets added inside the script — the index then fails
        with "no such column: tenant_id" and the entire backend aborts at
        startup. Run the ALTERs up front when the legacy tables exist without
        the column.
        """
        def _table_exists(name: str) -> bool:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            return row is not None

        def _column_exists(table: str, column: str) -> bool:
            for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall():
                try:
                    if str(row["name"]) == column:
                        return True
                except Exception:
                    if column in tuple(row):
                        return True
            return False

        for table in ("historian_readings", "app_logs"):
            if _table_exists(table) and not _column_exists(table, "tenant_id"):
                try:
                    conn.execute(
                        f'ALTER TABLE {table} ADD COLUMN tenant_id TEXT NOT NULL DEFAULT "default"'
                    )
                except Exception:
                    # Older SQLite builds disallow NOT NULL ADD COLUMN in
                    # some edge cases; fall back to nullable + backfill.
                    try:
                        conn.execute(f'ALTER TABLE {table} ADD COLUMN tenant_id TEXT')
                        conn.execute(f"UPDATE {table} SET tenant_id='default' WHERE tenant_id IS NULL")
                    except Exception:
                        pass

        # 2026-05-14: support string-typed tags (PLC text registers, OPC
        # String/ByteString, smart-meter strings). The numeric `value` column
        # stays for backward compat; text values go into `value_text`.
        if _table_exists("historian_readings") and not _column_exists("historian_readings", "value_text"):
            try:
                conn.execute("ALTER TABLE historian_readings ADD COLUMN value_text TEXT NULL")
            except Exception:
                pass

        # 2026-07-26: PLC-declared tag type (DINT/REAL/STRING/BOOL/UDT...).
        # "" = unknown (legacy rows). Feeds the historian Type column and
        # text-vs-numeric branching in dashboards / batches / reports.
        if _table_exists("historian_readings") and not _column_exists("historian_readings", "data_type"):
            try:
                conn.execute("ALTER TABLE historian_readings ADD COLUMN data_type TEXT NULL")
            except Exception:
                pass

    def _ensure_incremental_autovacuum(self) -> None:
        """Make a NEW store reclaim deleted pages. No-op on a populated one."""
        try:
            path = self._db_path
            if not path or path == ":memory:":
                return
            conn = sqlite3.connect(path, timeout=10.0, isolation_level=None)
            try:
                tables = int(conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                ).fetchone()[0] or 0)
                if tables:
                    return          # populated: the compaction path owns it
                if int(conn.execute("PRAGMA auto_vacuum").fetchone()[0] or 0) == 2:
                    return
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("VACUUM")
            finally:
                conn.close()
        except Exception:
            # Never let this stop the store opening.
            pass

    def _ensure_schema(self) -> None:
        # 2026-10-17: a BRAND-NEW database is created with
        # auto_vacuum=INCREMENTAL so deletes give their pages back. Without
        # it SQLite parks every deleted page on a freelist for ever and only
        # a full rewrite reclaims them - which is how a live install reached
        # 14.87 GB with 13.23 GB of free pages and a pegged backend.
        #
        # This runs on its OWN connection, before the schema transaction:
        #   * `with self._connect()` is a TRANSACTION context and VACUUM
        #     cannot run inside one - it raises and the setting never sticks;
        #   * journal_mode=WAL takes the file to one page, after which SQLite
        #     ACCEPTS the auto_vacuum pragma and silently IGNORES it. The
        #     VACUUM is what makes it stick, and on an empty file it is
        #     instant.
        # Existing installs get INCREMENTAL from the retention engine's
        # compaction, which sets it on the copy it builds.
        self._ensure_incremental_autovacuum()
        with self._lock:
            with self._connect() as conn:
                # OEE module tables (2026-08-27). Created in the SAME
                # transaction as the rest of the schema so a boot can never
                # leave the store half-migrated. The module owns its own DDL;
                # this file just calls it. See app/modules/oee/schema.py.
                try:
                    from app.modules.oee.schema import ensure_oee_schema
                    ensure_oee_schema(conn)
                except Exception as _oee_exc:  # never brick boot on a module
                    print("[trustnode][boot] OEE schema skipped: %r" % (_oee_exc,),
                          flush=True)
                # Pre-migrate columns that the executescript below references in
                # its CREATE INDEX statements. CREATE TABLE IF NOT EXISTS skips
                # column additions on pre-existing tables, so when an older DB
                # is opened the indexes would otherwise crash with
                # "no such column: tenant_id". Run these ALTERs first so the
                # whole executescript can assume tenant_id is always present.
                self._pre_migrate_tenant_columns(conn)
                # 2026-10-17: a BRAND-NEW database is created with
                # auto_vacuum=INCREMENTAL so deletes can give their pages
                # back. Without it SQLite keeps every deleted page on a
                # freelist for ever and only a full rewrite reclaims them -
                # which is how a live install reached 14.87 GB with 13.23 GB
                # of free pages and a backend pegged servicing it.
                #
                # auto_vacuum can ONLY be set before the first table exists;
                # on a populated file the PRAGMA is silently ignored, so this
                # is deliberately a new-file-only measure. Existing installs
                # get INCREMENTAL from the retention engine's compaction,
                # which sets it on the copy it builds.
                conn.executescript(_cfg_store.qualify_config_ddl(
                    """
                    PRAGMA journal_mode=WAL;
                    PRAGMA synchronous=NORMAL;
                    PRAGMA foreign_keys=ON;

                    CREATE TABLE IF NOT EXISTS config_documents (
                      domain TEXT PRIMARY KEY,
                      payload_json TEXT NOT NULL,
                      version INTEGER NOT NULL DEFAULT 1,
                      updated_utc TEXT NOT NULL
                    );
                    
                    CREATE TABLE IF NOT EXISTS config_documents_scoped (
                      scope_key TEXT NOT NULL,
                      domain TEXT NOT NULL,
                      payload_json TEXT NOT NULL,
                      version INTEGER NOT NULL DEFAULT 1,
                      updated_utc TEXT NOT NULL,
                      PRIMARY KEY (scope_key, domain)
                    );
                    CREATE INDEX IF NOT EXISTS idx_cfg_scoped_scope ON config_documents_scoped(scope_key);

                    CREATE TABLE IF NOT EXISTS config_audit (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      domain TEXT NOT NULL,
                      actor TEXT NULL,
                      old_version INTEGER NULL,
                      new_version INTEGER NOT NULL,
                      changed_utc TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS historian_readings (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      ts_utc TEXT NOT NULL,
                      gateway_id TEXT NULL,
                      gateway_name TEXT NULL,
                      device_name TEXT NULL,
                      plc_ip TEXT NULL,
                      database_name TEXT NULL,
                      tag_name TEXT NOT NULL,
                      value REAL NULL,
                      value_text TEXT NULL,
                      data_type TEXT NULL,      -- PLC-declared type (2026-07-26)
                      quality INTEGER NULL,
                      quality_label TEXT NULL,
                      source TEXT NULL,
                      created_utc TEXT NOT NULL
                    );
                    -- Indexes — kept minimal. Earlier revisions also created
                    -- idx_hist_ts / idx_hist_tag / idx_hist_gateway /
                    -- idx_hist_tenant_gw_tag_ts, all of which were subsumed
                    -- by the (tenant_id, ...) composites below. Carrying
                    -- duplicates roughly doubled per-row disk cost on a
                    -- busy edge (8 indexes × 50 tags × 1 Hz → +2.5 GB/month).
                    CREATE INDEX IF NOT EXISTS idx_hist_tenant_tag_ts
                      ON historian_readings(tenant_id, tag_name, ts_utc DESC);
                    -- Operator 2026-06-17: queries without a tag filter
                    -- (e.g. dashboard "all-tag" historian fetches and
                    -- the new /historian/agg endpoint's untagged path)
                    -- otherwise fall back to a TEMP B-TREE sort over
                    -- the entire tenant slice. (tenant_id, ts_utc DESC)
                    -- lets the planner walk the index in order.
                    CREATE INDEX IF NOT EXISTS idx_hist_tenant_ts
                      ON historian_readings(tenant_id, ts_utc DESC);
                    -- Same problem when filtering by gateway_id without a
                    -- tag (Power Overview's per-meter charts hit this).
                    CREATE INDEX IF NOT EXISTS idx_hist_tenant_gw_ts
                      ON historian_readings(tenant_id, gateway_id, ts_utc DESC);

                    -- Operator 2026-06-19: tenant aliases for data continuity
                    -- across re-activations. When the edge is re-activated to
                    -- a new company in the portal, app_settings.tenant_id
                    -- changes. Historian rows under the OLD tenant_id become
                    -- invisible to the new admin because /historian/range
                    -- filters WHERE tenant_id = :tenant. We never rewrite
                    -- those rows (audit-trail integrity) — instead the
                    -- operator opts into bridging via a Data Continuity
                    -- decision. Each bridge is one row in this table.
                    -- The chart read path widens its WHERE to
                    -- tenant_id IN (primary, ...alias WHERE archived=0).
                    CREATE TABLE IF NOT EXISTS tenant_aliases (
                      primary_tenant_id TEXT NOT NULL,
                      alias_tenant_id   TEXT NOT NULL,
                      reason            TEXT NULL,
                      created_utc       TEXT NOT NULL,
                      created_by_user   TEXT NULL,
                      archived          INTEGER NOT NULL DEFAULT 0,
                      PRIMARY KEY (primary_tenant_id, alias_tenant_id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_tenant_aliases_primary
                      ON tenant_aliases(primary_tenant_id, archived);

                    CREATE TABLE IF NOT EXISTS app_logs (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      ts_utc TEXT NOT NULL,
                      level TEXT NOT NULL,
                      category TEXT NOT NULL,
                      message TEXT NOT NULL,
                      gateway_id TEXT NULL,
                      gateway_name TEXT NULL,
                      device_name TEXT NULL,
                      database_name TEXT NULL,
                      created_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_logs_ts ON app_logs(ts_utc DESC);
                    CREATE INDEX IF NOT EXISTS idx_logs_level ON app_logs(level);
                    CREATE INDEX IF NOT EXISTS idx_logs_category ON app_logs(category);

                    CREATE TABLE IF NOT EXISTS sync_targets (
                      id TEXT PRIMARY KEY,
                      name TEXT NOT NULL,
                      target_type TEXT NOT NULL,
                      config_json TEXT NOT NULL,
                      enabled INTEGER NOT NULL DEFAULT 0,
                      last_sync_utc TEXT NULL,
                      last_error TEXT NULL,
                      updated_utc TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS sync_outbox (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      domain TEXT NOT NULL,
                      entity_key TEXT NOT NULL,
                      payload_json TEXT NOT NULL,
                      status TEXT NOT NULL DEFAULT 'pending',
                      retries INTEGER NOT NULL DEFAULT 0,
                      last_error TEXT NULL,
                      created_utc TEXT NOT NULL,
                      updated_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_sync_outbox_status ON sync_outbox(status, id);

                    CREATE TABLE IF NOT EXISTS data_sync_state (
                      id INTEGER PRIMARY KEY CHECK (id = 1),
                      last_historian_id INTEGER NOT NULL DEFAULT 0,
                      last_log_id INTEGER NOT NULL DEFAULT 0,
                      updated_utc TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS historian_agg_minute (
                      bucket_utc TEXT NOT NULL,
                      gateway_id TEXT NULL,
                      gateway_name TEXT NULL,
                      device_name TEXT NULL,
                      plc_ip TEXT NULL,
                      database_name TEXT NULL,
                      tag_name TEXT NOT NULL,
                      avg_value REAL NULL,
                      min_value REAL NULL,
                      max_value REAL NULL,
                      sample_count INTEGER NOT NULL DEFAULT 0,
                      quality_min INTEGER NULL,
                      quality_max INTEGER NULL,
                      created_utc TEXT NOT NULL,
                      updated_utc TEXT NOT NULL,
                      PRIMARY KEY (bucket_utc, gateway_id, tag_name, database_name)
                    );
                    CREATE INDEX IF NOT EXISTS idx_hist_agg_minute_bucket ON historian_agg_minute(bucket_utc DESC);

                    CREATE TABLE IF NOT EXISTS historian_agg_hour (
                      bucket_utc TEXT NOT NULL,
                      gateway_id TEXT NULL,
                      gateway_name TEXT NULL,
                      device_name TEXT NULL,
                      plc_ip TEXT NULL,
                      database_name TEXT NULL,
                      tag_name TEXT NOT NULL,
                      avg_value REAL NULL,
                      min_value REAL NULL,
                      max_value REAL NULL,
                      sample_count INTEGER NOT NULL DEFAULT 0,
                      quality_min INTEGER NULL,
                      quality_max INTEGER NULL,
                      created_utc TEXT NOT NULL,
                      updated_utc TEXT NOT NULL,
                      PRIMARY KEY (bucket_utc, gateway_id, tag_name, database_name)
                    );
                    CREATE INDEX IF NOT EXISTS idx_hist_agg_hour_bucket ON historian_agg_hour(bucket_utc DESC);

                    CREATE TABLE IF NOT EXISTS historian_agg_day (
                      bucket_utc TEXT NOT NULL,
                      gateway_id TEXT NULL,
                      gateway_name TEXT NULL,
                      device_name TEXT NULL,
                      plc_ip TEXT NULL,
                      database_name TEXT NULL,
                      tag_name TEXT NOT NULL,
                      avg_value REAL NULL,
                      min_value REAL NULL,
                      max_value REAL NULL,
                      sample_count INTEGER NOT NULL DEFAULT 0,
                      quality_min INTEGER NULL,
                      quality_max INTEGER NULL,
                      created_utc TEXT NOT NULL,
                      updated_utc TEXT NOT NULL,
                      PRIMARY KEY (bucket_utc, gateway_id, tag_name, database_name)
                    );
                    CREATE INDEX IF NOT EXISTS idx_hist_agg_day_bucket ON historian_agg_day(bucket_utc DESC);

                    CREATE TABLE IF NOT EXISTS retention_policy (
                      id INTEGER PRIMARY KEY CHECK (id = 1),
                      enabled INTEGER NOT NULL DEFAULT 0,
                      schedule_minutes INTEGER NOT NULL DEFAULT 60,
                      raw_keep_days INTEGER NOT NULL DEFAULT 7,
                      minute_keep_days INTEGER NOT NULL DEFAULT 30,
                      hour_keep_days INTEGER NOT NULL DEFAULT 180,
                      day_keep_days INTEGER NOT NULL DEFAULT 730,
                      -- Operator 2026-06-20: sub-day TTLs. When any of these
                      -- *_keep_minutes column is > 0 it OVERRIDES the
                      -- corresponding *_keep_days field. Lets the operator
                      -- pick "keep last hour" (raw_keep_minutes=60) without
                      -- a schema rebuild. Defaulting to 0 keeps the existing
                      -- days-based behavior for installs that don't migrate.
                      raw_keep_minutes INTEGER NOT NULL DEFAULT 0,
                      minute_keep_minutes INTEGER NOT NULL DEFAULT 0,
                      hour_keep_minutes INTEGER NOT NULL DEFAULT 0,
                      day_keep_minutes INTEGER NOT NULL DEFAULT 0,
                      backup_before_cleanup INTEGER NOT NULL DEFAULT 0,
                      max_delete_rows_per_run INTEGER NOT NULL DEFAULT 50000,
                      updated_utc TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS retention_runs (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      run_utc TEXT NOT NULL,
                      dry_run INTEGER NOT NULL DEFAULT 0,
                      status TEXT NOT NULL,
                      details_json TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_retention_runs_utc ON retention_runs(run_utc DESC);

                    CREATE TABLE IF NOT EXISTS auth_settings (
                      id INTEGER PRIMARY KEY CHECK (id = 1),
                      secret TEXT NOT NULL,
                      updated_utc TEXT NOT NULL
                    );

                    -- Reporting module: templates persist the saved configuration
                    -- (sections + filters) that drives PDF generation. `definition_json`
                    -- holds the ordered list of sections (header/text/kpi/chart/pie/table)
                    -- each referencing the dashboard widget schema for queries.
                    CREATE TABLE IF NOT EXISTS report_templates (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      name TEXT NOT NULL,
                      description TEXT NULL,
                      definition_json TEXT NOT NULL,
                      created_utc TEXT NOT NULL,
                      updated_utc TEXT NOT NULL,
                      created_by TEXT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_report_templates_tenant ON report_templates(tenant_id);
                    CREATE INDEX IF NOT EXISTS idx_report_templates_updated ON report_templates(updated_utc DESC);

                    -- Schedules wrap a template with a trigger (time/tag/both) and
                    -- delivery settings (email recipients, attach PDF).
                    CREATE TABLE IF NOT EXISTS scheduled_reports (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      name TEXT NOT NULL,
                      template_id TEXT NOT NULL,
                      enabled INTEGER NOT NULL DEFAULT 1,
                      trigger_mode TEXT NOT NULL DEFAULT 'time',
                      recurrence TEXT NOT NULL DEFAULT 'daily',
                      hour INTEGER NOT NULL DEFAULT 8,
                      minute INTEGER NOT NULL DEFAULT 0,
                      day_of_week INTEGER NULL,
                      day_of_month INTEGER NULL,
                      tag_conditions_json TEXT NOT NULL DEFAULT '[]',
                      condition_logic TEXT NOT NULL DEFAULT 'all',
                      deliver_email INTEGER NOT NULL DEFAULT 0,
                      recipients_json TEXT NOT NULL DEFAULT '[]',
                      email_subject TEXT NULL,
                      email_body TEXT NULL,
                      email_profile_id TEXT NULL,
                      format TEXT NOT NULL DEFAULT 'pdf',
                      attach_pdf INTEGER NOT NULL DEFAULT 1,
                      attach_csv INTEGER NOT NULL DEFAULT 0,
                      attach_txt INTEGER NOT NULL DEFAULT 0,
                      require_gateway_running INTEGER NOT NULL DEFAULT 0,
                      created_utc TEXT NOT NULL,
                      updated_utc TEXT NOT NULL,
                      last_run_utc TEXT NULL,
                      next_run_utc TEXT NULL,
                      last_status TEXT NULL,
                      last_error TEXT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_scheduled_reports_tenant ON scheduled_reports(tenant_id, enabled);
                    CREATE INDEX IF NOT EXISTS idx_scheduled_reports_next_run ON scheduled_reports(next_run_utc);

                    -- One row per generated PDF. The actual file lives on disk at
                    -- `<TRUSTNODE_DATA_DIR>/reports/<id>.pdf`. `email_status` records
                    -- delivery state when a schedule asked for email.
                    CREATE TABLE IF NOT EXISTS generated_reports (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      template_id TEXT NULL,
                      template_name TEXT NULL,
                      schedule_id TEXT NULL,
                      schedule_name TEXT NULL,
                      triggered_by TEXT NOT NULL DEFAULT 'manual',
                      file_path TEXT NOT NULL,
                      file_name TEXT NOT NULL,
                      file_bytes INTEGER NOT NULL DEFAULT 0,
                      file_sha256 TEXT NULL,
                      created_utc TEXT NOT NULL,
                      email_status TEXT NULL,
                      email_message TEXT NULL,
                      email_recipients_json TEXT NULL,
                      meta_json TEXT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_generated_reports_tenant_created ON generated_reports(tenant_id, created_utc DESC);
                    CREATE INDEX IF NOT EXISTS idx_generated_reports_schedule ON generated_reports(schedule_id, created_utc DESC);

                    /* ============================================================
                       Batch Management & Traceability module (2026-06-23)
                       Lives behind license module "batch_management". Tables are
                       always created (CREATE IF NOT EXISTS is idempotent and
                       costs nothing) so a customer who later activates the
                       license never needs a schema migration. Read/write of
                       these tables is gated at the router layer by
                       require_module("batch_management").
                       ============================================================ */
                    CREATE TABLE IF NOT EXISTS batch_types (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      name TEXT NOT NULL,
                      description TEXT NULL,
                      parent_type_id TEXT NULL,
                      start_method TEXT NOT NULL DEFAULT 'manual',
                      end_method TEXT NOT NULL DEFAULT 'manual',
                      start_config_json TEXT NULL,
                      end_config_json TEXT NULL,
                      collection_profile TEXT NOT NULL DEFAULT 'continuous',
                      report_template_id TEXT NULL,
                      identifier_method TEXT NOT NULL DEFAULT 'auto',
                      identifier_prefix TEXT NULL,
                      summary_tags_json TEXT NULL,
                      enabled INTEGER NOT NULL DEFAULT 1,
                      created_utc TEXT NOT NULL,
                      updated_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_batch_types_tenant ON batch_types(tenant_id);

                    CREATE TABLE IF NOT EXISTS batches (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      batch_type_id TEXT NULL,
                      parent_batch_id TEXT NULL,
                      identifier TEXT NULL,
                      identifier_method TEXT NULL,
                      status TEXT NOT NULL DEFAULT 'created',
                      started_utc TEXT NULL,
                      ended_utc TEXT NULL,
                      operator TEXT NULL,
                      source TEXT NULL,
                      gateway_id TEXT NULL,
                      product TEXT NULL,
                      recipe TEXT NULL,
                      notes TEXT NULL,
                      metadata_json TEXT NULL,
                      created_utc TEXT NOT NULL,
                      updated_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_batches_tenant_status ON batches(tenant_id, status);
                    CREATE INDEX IF NOT EXISTS idx_batches_parent ON batches(parent_batch_id);
                    CREATE INDEX IF NOT EXISTS idx_batches_type ON batches(batch_type_id);
                    CREATE INDEX IF NOT EXISTS idx_batches_started ON batches(tenant_id, started_utc DESC);
                    CREATE INDEX IF NOT EXISTS idx_batches_identifier ON batches(identifier);

                    /* Side table: historian rows are NEVER modified. We join on
                       (gateway_id, ts_utc) within [ts_utc_start, ts_utc_end]. */
                    CREATE TABLE IF NOT EXISTS batch_membership (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      batch_id TEXT NOT NULL,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      gateway_id TEXT NULL,
                      ts_utc_start TEXT NOT NULL,
                      ts_utc_end TEXT NULL,
                      created_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_batch_membership_batch ON batch_membership(batch_id);
                    CREATE INDEX IF NOT EXISTS idx_batch_membership_window
                        ON batch_membership(tenant_id, gateway_id, ts_utc_start, ts_utc_end);

                    CREATE TABLE IF NOT EXISTS batch_events (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      batch_id TEXT NOT NULL,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      ts_utc TEXT NOT NULL,
                      kind TEXT NOT NULL,
                      severity TEXT NOT NULL DEFAULT 'info',
                      actor TEXT NULL,
                      source TEXT NULL,
                      message TEXT NULL,
                      meta_json TEXT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_batch_events_batch ON batch_events(batch_id, ts_utc DESC);

                    CREATE TABLE IF NOT EXISTS batch_summaries (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      batch_id TEXT NOT NULL,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      tag_name TEXT NOT NULL,
                      gateway_id TEXT NULL,
                      sample_count INTEGER NOT NULL DEFAULT 0,
                      min_value REAL NULL,
                      max_value REAL NULL,
                      avg_value REAL NULL,
                      first_value REAL NULL,
                      last_value REAL NULL,
                      stdev_value REAL NULL,
                      computed_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_batch_summaries_batch ON batch_summaries(batch_id, tag_name);

                    CREATE TABLE IF NOT EXISTS batch_validation (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      batch_id TEXT NOT NULL,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      decision TEXT NOT NULL,
                      actor TEXT NOT NULL,
                      decided_utc TEXT NOT NULL,
                      notes TEXT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_batch_validation_batch ON batch_validation(batch_id, decided_utc DESC);

                    /* Immutable audit trail. Application code never updates or
                       deletes rows in this table. */
                    CREATE TABLE IF NOT EXISTS batch_audit_log (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      batch_id TEXT NULL,
                      batch_type_id TEXT NULL,
                      ts_utc TEXT NOT NULL,
                      actor TEXT NULL,
                      action TEXT NOT NULL,
                      before_json TEXT NULL,
                      after_json TEXT NULL,
                      meta_json TEXT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_batch_audit_tenant_ts
                        ON batch_audit_log(tenant_id, ts_utc DESC);
                    CREATE INDEX IF NOT EXISTS idx_batch_audit_batch ON batch_audit_log(batch_id);
                    """
                ))
                # Operator 2026-06-30: batch_types gained per-type email
                # delivery + PLC auto-trigger config. Additive ALTERs so
                # existing rows survive.
                bt_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(batch_types)").fetchall()}
                if "email_on_close" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN email_on_close INTEGER NOT NULL DEFAULT 0")
                if "email_recipients" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN email_recipients TEXT NULL")
                if "trigger_start_json" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN trigger_start_json TEXT NULL")
                if "trigger_stop_json" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN trigger_stop_json TEXT NULL")
                # Operator 2026-07-06: time-based scheduling for start/stop and a
                # per-type scheduled PDF/CSV report. Schedules are simple presets
                # ({freq: daily|weekly|hourly|every_minutes, time:"HH:MM", ...}).
                # last_*_utc columns are the daemon's dedupe cursors so a schedule
                # fires at most once per due window even across restarts.
                if "start_schedule_json" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN start_schedule_json TEXT NULL")
                if "stop_schedule_json" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN stop_schedule_json TEXT NULL")
                if "report_schedule_json" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN report_schedule_json TEXT NULL")
                if "last_scheduled_start_utc" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN last_scheduled_start_utc TEXT NULL")
                if "last_scheduled_stop_utc" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN last_scheduled_stop_utc TEXT NULL")
                if "last_report_utc" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN last_report_utc TEXT NULL")
                # Operator 2026-07-06: simplified Single/Multiple model.
                #   batch_kind = 'single'  -> one continuous collection run (start->stop)
                #   batch_kind = 'multiple'-> a parent that auto-spawns 'single' children
                #                             (child_type_id) between its start and stop.
                # last_child_batch_id tracks the currently-open child of a running
                # multiple parent so the spawn loop knows when to roll to the next.
                if "batch_kind" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN batch_kind TEXT NOT NULL DEFAULT 'single'")
                if "child_type_id" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN child_type_id TEXT NULL")
                # Track the open child batch per running multiple-parent batch.
                b_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(batches)").fetchall()}
                if "open_child_batch_id" not in b_cols:
                    conn.execute("ALTER TABLE batches ADD COLUMN open_child_batch_id TEXT NULL")
                # Operator 2026-07-09 (LIMITS / PASS-FAIL / KPIs / MANUAL / CHARTS).
                # All additive — never touches historian_readings or the collection
                # path; the batch module reads the historian by time-window only.
                #   batch_types.pass_rule: 'any_out_of_spec' | 'in_spec_pct'
                #     (how a batch's overall PASS/FAIL is decided from its tags).
                #   manual_fields_json: [{key,label,type,unit}] operator fields to
                #     fill per batch of this type.
                #   chart_config_json: default trend-chart layout for the detail page.
                if "pass_rule" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN pass_rule TEXT NOT NULL DEFAULT 'any_out_of_spec'")
                if "manual_fields_json" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN manual_fields_json TEXT NULL")
                if "chart_config_json" not in bt_cols:
                    conn.execute("ALTER TABLE batch_types ADD COLUMN chart_config_json TEXT NULL")
                # batches: rolled-up result so lists/KPIs read one row, no re-scan.
                if "result" not in b_cols:
                    conn.execute("ALTER TABLE batches ADD COLUMN result TEXT NULL")  # pass|fail|na
                if "pass_tag_count" not in b_cols:
                    conn.execute("ALTER TABLE batches ADD COLUMN pass_tag_count INTEGER NOT NULL DEFAULT 0")
                if "fail_tag_count" not in b_cols:
                    conn.execute("ALTER TABLE batches ADD COLUMN fail_tag_count INTEGER NOT NULL DEFAULT 0")
                # batch_summaries: per-tag limit results (computed in the SAME scan
                # compute_summaries already does over the batch window).
                bs_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(batch_summaries)").fetchall()}
                for _col, _ddl in (
                    ("lower_limit", "REAL NULL"), ("upper_limit", "REAL NULL"),
                    ("in_spec_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("out_of_spec_count", "INTEGER NOT NULL DEFAULT 0"),
                    ("in_spec_pct", "REAL NULL"), ("pass_fail", "TEXT NULL"),  # pass|fail|na
                    ("p95_value", "REAL NULL"), ("duration_s", "REAL NULL"),
                ):
                    if _col not in bs_cols:
                        conn.execute(f"ALTER TABLE batch_summaries ADD COLUMN {_col} {_ddl}")
                # Per-type spec limits: one row per (type, tag). Defines the pass/fail
                # window applied to every batch of that type.
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS batch_type_limits (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      batch_type_id TEXT NOT NULL,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      tag_name TEXT NOT NULL,
                      lower_limit REAL NULL,
                      upper_limit REAL NULL,
                      warn_lower REAL NULL,
                      warn_upper REAL NULL,
                      in_spec_pct_min REAL NULL,   -- for pass_rule='in_spec_pct' (per-tag threshold)
                      unit TEXT NULL,
                      enabled INTEGER NOT NULL DEFAULT 1,
                      created_utc TEXT NOT NULL,
                      updated_utc TEXT NOT NULL
                    );
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_batch_type_limits_type ON batch_type_limits(batch_type_id)")
                # Operator-entered summary fields per batch (manual entry).
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS batch_manual_entries (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      batch_id TEXT NOT NULL,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      field_key TEXT NOT NULL,
                      field_label TEXT NULL,
                      value_text TEXT NULL,
                      value_num REAL NULL,
                      entered_by TEXT NULL,
                      entered_utc TEXT NOT NULL
                    );
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_batch_manual_batch ON batch_manual_entries(batch_id)")
                # ============================================================
                #  Batch Management v2 — CLEAN REBUILD (2026-07-14)
                #  Spec-named tables for the redesigned module. ADDITIVE and
                #  idempotent (CREATE IF NOT EXISTS) — the legacy batch_* tables
                #  above are left UNTOUCHED as a data backup. The new module reads
                #  the historian by time-window only (batch_data_window), and never
                #  writes to or alters historian_readings / the collection path.
                #  Every table is tenant-scoped. IDs are '{prefix}-{12hex}'.
                #  Guide: docs/BATCH_MANAGEMENT_REDESIGN_2026-07-14.md
                # ============================================================
                conn.executescript(
                    """
                    /* -- Batch Definition (spec 'Batch Definition') ---------- */
                    CREATE TABLE IF NOT EXISTS batch_definition (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      code TEXT NULL,
                      name TEXT NOT NULL,
                      description TEXT NULL,
                      plant TEXT NULL,
                      area TEXT NULL,
                      equipment_id TEXT NULL,           -- gateway id (equipment ~= gateway in v1)
                      product TEXT NULL,
                      owner TEXT NULL,
                      status TEXT NOT NULL DEFAULT 'draft',   -- draft|published|retired
                      current_version_id TEXT NULL,     -- FK -> batch_definition_version.id (published)
                      created_utc TEXT NOT NULL,
                      created_by TEXT NULL,
                      updated_utc TEXT NOT NULL,
                      updated_by TEXT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_bdef_tenant ON batch_definition(tenant_id, status);
                    CREATE INDEX IF NOT EXISTS idx_bdef_equip ON batch_definition(equipment_id);

                    /* -- Batch Definition Version (immutable when published) -- */
                    CREATE TABLE IF NOT EXISTS batch_definition_version (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      batch_definition_id TEXT NOT NULL,
                      version_number INTEGER NOT NULL DEFAULT 1,
                      status TEXT NOT NULL DEFAULT 'draft',   -- draft|published|retired
                      effective_from TEXT NULL,
                      configuration_json TEXT NULL,     -- full frozen snapshot of the definition config
                      batch_mode TEXT NOT NULL DEFAULT 'individual',  -- individual|group|both
                      group_config_json TEXT NULL,      -- expected child count, naming, completion rule
                      identification_json TEXT NULL,    -- reference rules (batch + group)
                      start_config_json TEXT NULL,      -- start condition (manual|trigger ref|edge/threshold...)
                      stop_config_json TEXT NULL,       -- stop condition
                      report_config_json TEXT NULL,     -- included tags/trends/kpis/events/excursions/pdf/csv
                      batch_report_template_id TEXT NULL,
                      batch_group_report_template_id TEXT NULL,
                      auto_generate_batch_report INTEGER NOT NULL DEFAULT 0,
                      auto_generate_batch_group_report INTEGER NOT NULL DEFAULT 0,
                      auto_email_batch_report INTEGER NOT NULL DEFAULT 0,
                      auto_email_batch_group_report INTEGER NOT NULL DEFAULT 0,
                      email_config_json TEXT NULL,      -- recipients/cc/subject/body/attach flags
                      created_utc TEXT NOT NULL,
                      created_by TEXT NULL,
                      published_utc TEXT NULL,
                      published_by TEXT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_bdefver_def ON batch_definition_version(batch_definition_id, version_number DESC);
                    CREATE INDEX IF NOT EXISTS idx_bdefver_tenant ON batch_definition_version(tenant_id, status);

                    /* -- Batch Definition Tag (selected historian tags) ------- */
                    CREATE TABLE IF NOT EXISTS batch_definition_tag (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      definition_version_id TEXT NOT NULL,
                      gateway_id TEXT NULL,
                      historian_tag_id TEXT NULL,       -- registry tag id if known
                      tag_name TEXT NOT NULL,           -- historian tag name (the join key)
                      display_name TEXT NULL,
                      engineering_unit TEXT NULL,
                      data_type TEXT NULL,
                      tag_category TEXT NULL,           -- process_value|setpoint|count|energy|flow|pressure|temperature|electrical|machine_state|alarm|status|test_result
                      required INTEGER NOT NULL DEFAULT 0,
                      report_enabled INTEGER NOT NULL DEFAULT 1,
                      trend_enabled INTEGER NOT NULL DEFAULT 1,
                      chart_group TEXT NULL,
                      expected_sample_rate_s REAL NULL,
                      sort_order INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS idx_bdeftag_ver ON batch_definition_tag(definition_version_id, sort_order);

                    /* -- Batch Trigger Reference (references existing triggers) */
                    CREATE TABLE IF NOT EXISTS batch_trigger_reference (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      definition_version_id TEXT NOT NULL,
                      trigger_scope TEXT NOT NULL,      -- BATCH_START|BATCH_STOP|BATCH_GROUP_START|BATCH_GROUP_STOP|HOLD|RESUME|ABORT
                      gateway_id TEXT NULL,
                      existing_trigger_id TEXT NULL,    -- reference to an existing trigger config, if any
                      condition_json TEXT NULL,         -- {operator: AND|OR, rules:[{tag,kind,value,op,hysteresis}]} (reused evaluator shape)
                      enabled INTEGER NOT NULL DEFAULT 1
                    );
                    CREATE INDEX IF NOT EXISTS idx_btrig_ver ON batch_trigger_reference(definition_version_id, trigger_scope);

                    /* -- Batch Limit Definition (per definition-tag limits) --- */
                    CREATE TABLE IF NOT EXISTS batch_limit_definition (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      definition_tag_id TEXT NOT NULL,
                      limit_type TEXT NOT NULL,         -- operating_lower|operating_upper|warning_lower|warning_upper|spec_lower|spec_upper
                      limit_value REAL NULL,
                      severity TEXT NOT NULL DEFAULT 'warning',   -- info|warning|error|critical
                      persistence_seconds REAL NOT NULL DEFAULT 0,
                      enabled INTEGER NOT NULL DEFAULT 1
                    );
                    CREATE INDEX IF NOT EXISTS idx_blimit_tag ON batch_limit_definition(definition_tag_id);

                    /* -- KPI Definition (per definition version) -------------- */
                    CREATE TABLE IF NOT EXISTS kpi_definition (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      definition_version_id TEXT NOT NULL,
                      code TEXT NOT NULL,               -- cycle_time|running_time|hold_time|min|max|avg|first|last|total|count|time_above|time_below|time_within|time_outside|excursion_count|total_energy|total_flow|production_qty
                      name TEXT NOT NULL,
                      scope TEXT NOT NULL DEFAULT 'batch',   -- batch|group
                      calculation_type TEXT NULL,
                      configuration_json TEXT NULL,     -- {tag_name, gateway_id, limit refs, ...}
                      engineering_unit TEXT NULL,
                      enabled INTEGER NOT NULL DEFAULT 1,
                      sort_order INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS idx_kpidef_ver ON kpi_definition(definition_version_id, sort_order);

                    /* -- Batch Group (spec 'Batch Group') --------------------- */
                    CREATE TABLE IF NOT EXISTS batch_group (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      reference TEXT NULL,
                      external_reference TEXT NULL,
                      definition_id TEXT NULL,
                      definition_version_id TEXT NULL,
                      equipment_id TEXT NULL,
                      status TEXT NOT NULL DEFAULT 'planned',   -- planned|active|completed|aborted
                      expected_child_count INTEGER NULL,
                      actual_child_count INTEGER NOT NULL DEFAULT 0,
                      started_utc TEXT NULL,
                      completed_utc TEXT NULL,
                      created_utc TEXT NOT NULL,
                      created_by TEXT NULL,
                      updated_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_bgroup_tenant ON batch_group(tenant_id, status);
                    CREATE INDEX IF NOT EXISTS idx_bgroup_ref ON batch_group(reference);

                    /* -- Batch (spec 'Batch') -------------------------------- */
                    CREATE TABLE IF NOT EXISTS batch (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      reference TEXT NULL,
                      batch_group_id TEXT NULL,
                      definition_id TEXT NULL,
                      definition_version_id TEXT NULL,
                      equipment_id TEXT NULL,           -- gateway id scoping historian reads
                      status TEXT NOT NULL DEFAULT 'planned',   -- planned|ready|running|held|completed|aborted|invalid
                      quality_status TEXT NOT NULL DEFAULT 'not_evaluated',   -- not_evaluated|within_specification|with_warnings|out_of_specification|data_incomplete
                      data_quality_status TEXT NOT NULL DEFAULT 'not_evaluated', -- good|good_with_warnings|incomplete|invalid|not_evaluated
                      sequence_number INTEGER NULL,
                      trigger_mode TEXT NULL,           -- manual|gateway_trigger|scheduled|barcode|api
                      started_utc TEXT NULL,
                      ended_utc TEXT NULL,
                      start_reason TEXT NULL,
                      stop_reason TEXT NULL,
                      idempotency_key TEXT NULL,        -- dup-trigger guard
                      product TEXT NULL,
                      notes TEXT NULL,
                      metadata_json TEXT NULL,
                      created_utc TEXT NOT NULL,
                      created_by TEXT NULL,
                      updated_utc TEXT NOT NULL,
                      updated_by TEXT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_batch_tenant_status ON batch(tenant_id, status);
                    CREATE INDEX IF NOT EXISTS idx_batch_group ON batch(batch_group_id);
                    CREATE INDEX IF NOT EXISTS idx_batch_defver ON batch(definition_version_id);
                    CREATE INDEX IF NOT EXISTS idx_batch_equip ON batch(equipment_id);
                    CREATE INDEX IF NOT EXISTS idx_batch_started ON batch(tenant_id, started_utc DESC);
                    CREATE INDEX IF NOT EXISTS idx_batch_ref ON batch(reference);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_batch_idem ON batch(tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;

                    /* -- Batch Data Window (historian join window) ----------- */
                    CREATE TABLE IF NOT EXISTS batch_data_window (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      batch_id TEXT NOT NULL,
                      historian_source_id TEXT NULL,
                      gateway_id TEXT NULL,
                      window_start TEXT NOT NULL,
                      window_end TEXT NULL,             -- NULL while running
                      pre_buffer_seconds REAL NOT NULL DEFAULT 0,
                      post_buffer_seconds REAL NOT NULL DEFAULT 0,
                      query_metadata_json TEXT NULL,
                      created_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_bwindow_batch ON batch_data_window(batch_id);
                    CREATE INDEX IF NOT EXISTS idx_bwindow_scope ON batch_data_window(tenant_id, gateway_id, window_start, window_end);

                    /* -- Batch Event (lifecycle + timeline) ------------------ */
                    CREATE TABLE IF NOT EXISTS batch_event (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      batch_id TEXT NULL,
                      batch_group_id TEXT NULL,
                      event_type TEXT NOT NULL,
                      event_utc TEXT NOT NULL,
                      severity TEXT NOT NULL DEFAULT 'info',   -- info|warning|error
                      source TEXT NULL,                 -- manual|gateway|scheduler|system|api
                      source_reference TEXT NULL,
                      message TEXT NULL,
                      metadata_json TEXT NULL,
                      created_by TEXT NULL,
                      created_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_bevent_batch ON batch_event(batch_id, event_utc DESC);
                    CREATE INDEX IF NOT EXISTS idx_bevent_group ON batch_event(batch_group_id, event_utc DESC);

                    /* -- Batch KPI Result ------------------------------------ */
                    CREATE TABLE IF NOT EXISTS batch_kpi_result (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      batch_id TEXT NULL,
                      batch_group_id TEXT NULL,
                      kpi_definition_id TEXT NULL,
                      kpi_code TEXT NOT NULL,
                      label TEXT NULL,
                      numeric_value REAL NULL,
                      text_value TEXT NULL,
                      unit TEXT NULL,
                      quality_status TEXT NOT NULL DEFAULT 'valid',   -- valid|incomplete|invalid|not_applicable
                      calculated_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_bkpi_batch ON batch_kpi_result(batch_id);
                    CREATE INDEX IF NOT EXISTS idx_bkpi_group ON batch_kpi_result(batch_group_id);

                    /* -- Batch Excursion ------------------------------------- */
                    CREATE TABLE IF NOT EXISTS batch_excursion (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      batch_id TEXT NOT NULL,
                      batch_group_id TEXT NULL,
                      definition_tag_id TEXT NULL,
                      tag_name TEXT NOT NULL,
                      gateway_id TEXT NULL,
                      limit_type TEXT NOT NULL,         -- spec_lower|spec_upper|operating_lower|... (matches batch_limit_definition)
                      limit_value REAL NULL,
                      actual_minimum REAL NULL,
                      actual_maximum REAL NULL,
                      started_utc TEXT NULL,
                      ended_utc TEXT NULL,
                      duration_seconds REAL NULL,
                      severity TEXT NOT NULL DEFAULT 'warning',
                      acknowledged INTEGER NOT NULL DEFAULT 0,
                      acknowledged_by TEXT NULL,
                      acknowledged_utc TEXT NULL,
                      comment TEXT NULL,
                      created_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_bexc_batch ON batch_excursion(batch_id);
                    CREATE INDEX IF NOT EXISTS idx_bexc_group ON batch_excursion(batch_group_id);

                    /* -- Batch Report Reference (links to generated_reports) - */
                    CREATE TABLE IF NOT EXISTS batch_report_reference (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      batch_id TEXT NULL,
                      batch_group_id TEXT NULL,
                      generated_report_id TEXT NULL,    -- FK -> generated_reports.id (existing Report module)
                      report_template_id TEXT NULL,
                      report_kind TEXT NULL,            -- batch_summary|batch_detailed|group_summary|group_detailed
                      report_status TEXT NOT NULL DEFAULT 'pending',   -- pending|generating|generated|failed
                      email_status TEXT NOT NULL DEFAULT 'not_configured', -- not_configured|pending|sent|failed
                      report_error TEXT NULL,
                      email_error TEXT NULL,
                      generated_utc TEXT NULL,
                      emailed_utc TEXT NULL,
                      created_utc TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_brepref_batch ON batch_report_reference(batch_id);
                    CREATE INDEX IF NOT EXISTS idx_brepref_group ON batch_report_reference(batch_group_id);
                    CREATE INDEX IF NOT EXISTS idx_brepref_status ON batch_report_reference(tenant_id, report_status, email_status);

                    /* -- Batch Property Value (2026-07-15) -------------------- */
                    /* Custom batch metadata (barcode, order #, equipment, ...). */
                    /* The property SCHEMA lives in the definition config_json     */
                    /* (config.properties[]); captured VALUES live here, one row   */
                    /* per (batch, property). A LINKED property snapshots a single */
                    /* value from the historian at batch start/end (NOT trended) — */
                    /* the gateway already collects the tag once; this just reads   */
                    /* the last value in the window. A MANUAL property is typed per */
                    /* batch at create/start. */
                    CREATE TABLE IF NOT EXISTS batch_property_value (
                      id TEXT PRIMARY KEY,
                      tenant_id TEXT NOT NULL DEFAULT 'default',
                      batch_id TEXT NOT NULL,
                      batch_group_id TEXT NULL,
                      prop_key TEXT NOT NULL,           -- stable key from the definition property
                      label TEXT NULL,                  -- display name at capture time
                      source TEXT NOT NULL DEFAULT 'manual',  -- manual|linked
                      capture_at TEXT NULL,             -- start|end (linked only)
                      gateway_id TEXT NULL,             -- linked source
                      tag_name TEXT NULL,               -- linked source
                      value_text TEXT NULL,             -- captured/typed value (string form)
                      value_numeric REAL NULL,          -- captured numeric (if the tag was numeric)
                      captured_utc TEXT NULL,           -- when the snapshot/entry was recorded
                      captured_source TEXT NULL,        -- system|api|operator
                      created_utc TEXT NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_bprop_batch_key ON batch_property_value(tenant_id, batch_id, prop_key);
                    CREATE INDEX IF NOT EXISTS idx_bprop_batch ON batch_property_value(batch_id);
                    CREATE INDEX IF NOT EXISTS idx_bprop_group ON batch_property_value(batch_group_id);
                    """
                )
                hist_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(historian_readings)").fetchall()}
                if "tenant_id" not in hist_cols:
                    conn.execute('ALTER TABLE historian_readings ADD COLUMN tenant_id TEXT NOT NULL DEFAULT "default"')
                log_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(app_logs)").fetchall()}
                if "tenant_id" not in log_cols:
                    conn.execute('ALTER TABLE app_logs ADD COLUMN tenant_id TEXT NOT NULL DEFAULT "default"')
                # 2026-05-13: schedules grew an opt-in "only when a gateway is running" gate.
                # Older DBs need the column added on the fly so the daemon and CRUD code
                # don't crash on a missing field.
                sched_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(scheduled_reports)").fetchall()}
                if "require_gateway_running" not in sched_cols:
                    conn.execute("ALTER TABLE scheduled_reports ADD COLUMN require_gateway_running INTEGER NOT NULL DEFAULT 0")
                # 2026-05-14: schedules can attach multiple file types (PDF/CSV/TXT)
                # to the scheduled email. Backfill defaults so old schedules keep
                # delivering just the PDF as they always did.
                if "attach_pdf" not in sched_cols:
                    conn.execute("ALTER TABLE scheduled_reports ADD COLUMN attach_pdf INTEGER NOT NULL DEFAULT 1")
                if "attach_csv" not in sched_cols:
                    conn.execute("ALTER TABLE scheduled_reports ADD COLUMN attach_csv INTEGER NOT NULL DEFAULT 0")
                if "attach_txt" not in sched_cols:
                    conn.execute("ALTER TABLE scheduled_reports ADD COLUMN attach_txt INTEGER NOT NULL DEFAULT 0")
                # 2026-09-29: CYCLE reports. A schedule can carry a STOP
                # condition as well as a start one, so a report covers exactly
                # the window between them - "everytime we have a new start and
                # end time a new report is generated". The two cycle_* columns
                # hold the in-flight cycle so a restart mid-cycle does not lose
                # it, and id_tag captures the batch/serial number at the start
                # so the report can be named and filtered by it.
                for _col, _ddl in (
                    ("stop_conditions_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("stop_condition_logic", "TEXT NOT NULL DEFAULT 'all'"),
                    ("id_tag", "TEXT NOT NULL DEFAULT ''"),
                    ("file_name_pattern", "TEXT NOT NULL DEFAULT ''"),
                    ("cycle_started_utc", "TEXT NOT NULL DEFAULT ''"),
                    ("cycle_report_id", "TEXT NOT NULL DEFAULT ''"),
                    # 2026-09-30: a run is divided into SEGMENTS - one per
                    # value of segment_tag while the cycle is open, e.g. each
                    # cycle of a repeated test. segment_tag names the tag to
                    # watch; cycle_segments_json holds the segments closed so
                    # far, in the row for the same reason the cycle is: a
                    # restart mid-run must not silently lose them.
                    ("segment_tag", "TEXT NOT NULL DEFAULT ''"),
                    ("segment_gateway", "TEXT NOT NULL DEFAULT ''"),
                    ("cycle_segments_json", "TEXT NOT NULL DEFAULT '[]'"),
                    # 2026-10-01: one trigger may produce several reports, and
                    # the file may be written to a chosen folder (a synced
                    # OneDrive folder is just a local path).
                    ("template_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("output_path", "TEXT NOT NULL DEFAULT ''"),
                    # 2026-10-11: a cycle must not re-open while its START
                    # condition is still true - one physical run was producing
                    # a report on every 15s tick. 1 = wait for a new rising
                    # edge (the default); 0 = the old level-triggered
                    # behaviour, for a start tag the PLC clears itself.
                    ("start_edge", "INTEGER NOT NULL DEFAULT 1"),
                    # 2026-10-23: ordered rules that send a report to a
                    # different folder or file name depending on what a tag
                    # holds. Empty by default, so a schedule that has none
                    # resolves its destination exactly as it always did.
                    ("destination_rules_json", "TEXT NOT NULL DEFAULT '[]'"),
                    # 2026-10-27: columns the operator wants beside each
                    # generated report (a work order read from a tag, say).
                    ("report_columns_json", "TEXT NOT NULL DEFAULT '[]'"),
                    # 2026-11-17: how a cycle ends, and what a start dropping
                    # before the stop means. Empty = the rule the schedule
                    # always had (stop conditions if any, else the start
                    # going false; a dropping start is ignored).
                    ("cycle_end", "TEXT NOT NULL DEFAULT ''"),
                    ("start_drop", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if _col not in sched_cols:
                        conn.execute("ALTER TABLE scheduled_reports ADD COLUMN %s %s"
                                     % (_col, _ddl))
                # 2026-05-18: generated_reports gained a `storage_path` column so the
                # edge can remember where each PDF was uploaded inside the Lite
                # Storage bucket (lets the Lite app render signed-URL downloads).
                gen_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(generated_reports)").fetchall()}
                if "storage_path" not in gen_cols:
                    conn.execute("ALTER TABLE generated_reports ADD COLUMN storage_path TEXT NULL")
                conn.execute('CREATE INDEX IF NOT EXISTS idx_hist_tenant_ts ON historian_readings(tenant_id, ts_utc DESC)')
                conn.execute('CREATE INDEX IF NOT EXISTS idx_hist_tenant_gwid_tag_ts ON historian_readings(tenant_id, gateway_id, tag_name, ts_utc DESC)')
                # idx_hist_tenant_gwname_tag_ts is NOT created any more - see the
                # drop list below for why.
                conn.execute('CREATE INDEX IF NOT EXISTS idx_logs_tenant_ts ON app_logs(tenant_id, ts_utc DESC)')
                # 2026-05-18: drop the 4 redundant historian indexes on boot so
                # upgrading installs don't keep paying for them. They were
                # subsumed by the composites above. Idempotent — DROP IF EXISTS.
                #
                # 2026-08-28 adds idx_hist_tenant_gwname_tag_ts to that list.
                # MEASURED on the live 13.4 GB store: no query plan selects it.
                # It exists for gateway-NAME lookups, but the only query that
                # wants one is written as
                #     COALESCE(gateway_name,'')=? OR COALESCE(gateway_id,'')=?
                # which SQLite cannot answer from an index - so it was pure
                # write cost. Benchmark (scripts/bench_historian_write.py,
                # 4M rows, live 152-tag shape): dropping this ONE index took the
                # median flush from 54.7 ms to 8.6 ms. That was a bigger win
                # than the connection and PRAGMA fixes combined.
                #
                # DROP INDEX is cheap - measured 0.2 s on a 3M-row index with a
                # concurrent writer seeing a 239 ms worst commit and zero
                # errors - and it is idempotent, so only the first boot after
                # upgrading pays anything at all.
                for _legacy_ix in (
                    "idx_hist_ts", "idx_hist_tag", "idx_hist_gateway", "idx_hist_tenant_gw_tag_ts",
                    "idx_hist_tenant_gwname_tag_ts",
                ):
                    try:
                        conn.execute(f'DROP INDEX IF EXISTS {_legacy_ix}')
                    except Exception:
                        pass
                # 2026-06-20: sub-day TTLs. Existing installs predate the
                # *_keep_minutes columns; add them with DEFAULT 0 so the
                # engine continues to fall back to the *_keep_days values
                # until the operator explicitly picks a minute-grained TTL.
                ret_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(retention_policy)").fetchall()}
                for col in ("raw_keep_minutes", "minute_keep_minutes", "hour_keep_minutes", "day_keep_minutes"):
                    if col not in ret_cols:
                        try:
                            conn.execute(f"ALTER TABLE retention_policy ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
                        except Exception:
                            pass
                now = self._utc_now()
                # Retention defaults: enabled by default with 7d raw / 30d
                # minute / 180d hour / 730d day. Without retention the
                # historian grows unbounded (~250 GB/month at 50 tags @ 1 Hz),
                # so we ship enabled=1 out of the box. Users can tune or
                # disable from Settings → Retention.
                conn.execute(
                    """
                    INSERT INTO retention_policy
                    (id, enabled, schedule_minutes, raw_keep_days, minute_keep_days, hour_keep_days, day_keep_days, backup_before_cleanup, max_delete_rows_per_run, updated_utc)
                    VALUES (1, 1, 60, 7, 30, 180, 730, 1, 50000, ?)
                    ON CONFLICT(id) DO NOTHING
                    """,
                    (now,),
                )
                secret = os.environ.get("TRUSTNODE_AUTH_SECRET", "").strip() or secrets.token_hex(32)
                conn.execute(
                    """
                    INSERT INTO auth_settings(id, secret, updated_utc)
                    VALUES(1, ?, ?)
                    ON CONFLICT(id) DO NOTHING
                    """,
                    (secret, now),
                )
                conn.execute(
                    """
                    INSERT INTO data_sync_state(id, last_historian_id, last_log_id, updated_utc)
                    VALUES(1, 0, 0, ?)
                    ON CONFLICT(id) DO NOTHING
                    """,
                    (now,),
                )
                self._ensure_data_sync_state_columns(conn)

    def _ensure_data_sync_state_columns(self, conn: sqlite3.Connection) -> None:
        cols = {
            "last_data_sync_utc": "TEXT NULL",
            "last_data_error": "TEXT NULL",
            "total_historian_synced": "INTEGER NOT NULL DEFAULT 0",
            "total_logs_synced": "INTEGER NOT NULL DEFAULT 0",
        }
        existing = {
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(data_sync_state)").fetchall()
        }
        for col_name, col_type in cols.items():
            if col_name in existing:
                continue
            conn.execute(f'ALTER TABLE data_sync_state ADD COLUMN "{col_name}" {col_type}')

    def _ensure_required_config_domains(self) -> None:
        now = self._utc_now()
        with self._lock:
            with self._connect() as conn:
                for domain, payload in self.REQUIRED_CONFIG_DOMAINS.items():
                    conn.execute(
                        """
                        INSERT INTO config_documents(domain, payload_json, version, updated_utc)
                        VALUES(?, ?, 1, ?)
                        ON CONFLICT(domain) DO NOTHING
                        """,
                        (domain, json.dumps(payload), now),
                    )

    def _default_local_database_configuration(self) -> Dict[str, Any]:
        # First-run safe local sink so gateway setup has a selectable database immediately.
        return {
            "id": self.DEFAULT_LOCAL_DB_ID,
            "name": "Local SQLite",
            "engine": "sqlite",
            "location": "local",
            "enabled": True,
            "use_gateway": True,
            "use_app": False,
            "use_backup": False,
            "cloud_sync_enabled": False,
            "sqlite_path": "./data/trustnode_edge.db",
            "table": "historian_readings",
            "schema": "",
            "tls": False,
        }

    def _ensure_default_database_configuration(self) -> None:
        should_seed = False
        merged_payload: list[Dict[str, Any]] | None = None
        seeded_utc = self._utc_now()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT payload_json FROM config_documents WHERE domain = ?",
                    ("database_configurations",),
                ).fetchone()
                if not row:
                    should_seed = True
                else:
                    try:
                        payload = json.loads(str(row["payload_json"] or "[]"))
                    except Exception:
                        payload = []
                    if isinstance(payload, list) and len(payload) == 0:
                        should_seed = True
                    elif isinstance(payload, list):
                        has_default_id = any(
                            isinstance(item, dict) and str(item.get("id") or "").strip() == self.DEFAULT_LOCAL_DB_ID
                            for item in payload
                        )
                        has_any_local_db = any(
                            isinstance(item, dict)
                            and str(item.get("engine") or "").strip().lower() in ("sqlite", "csv_file", "txt_file", "legacy_http")
                            for item in payload
                        )
                        if (not has_default_id) and (not has_any_local_db):
                            merged_payload = [*payload, self._default_local_database_configuration()]
                            should_seed = True

        if should_seed:
            self.upsert_domain(
                "database_configurations",
                merged_payload if isinstance(merged_payload, list) else [self._default_local_database_configuration()],
                actor="system",
            )
            self._mark_default_local_database_seeded(seeded_utc)

    def _mark_default_local_database_seeded(self, seeded_utc: str) -> None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT payload_json FROM config_documents WHERE domain = ?",
                    ("metadata",),
                ).fetchone()
                metadata: Dict[str, Any] = {}
                if row:
                    try:
                        raw = json.loads(str(row["payload_json"] or "{}"))
                        if isinstance(raw, dict):
                            metadata = raw
                    except Exception:
                        metadata = {}
        metadata["default_local_db_seeded"] = True
        metadata["default_local_db_seeded_utc"] = str(seeded_utc or self._utc_now())
        self.upsert_domain("metadata", metadata, actor="system")

    def _compact_sync_outbox_for_domains(self) -> None:
        # Keep only latest unsent row per domain so config sync backlog does not
        # grow unbounded when UI persists frequently.
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    DELETE FROM sync_outbox
                    WHERE status IN ('pending', 'failed')
                      AND id NOT IN (
                        SELECT MAX(id)
                        FROM sync_outbox
                        WHERE status IN ('pending', 'failed')
                        GROUP BY domain
                      )
                    """
                )

    def get_or_create_auth_secret(self) -> str:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT secret FROM auth_settings WHERE id = 1").fetchone()
                if row and str(row["secret"] or "").strip():
                    return str(row["secret"])
                now = self._utc_now()
                secret = secrets.token_hex(32)
                conn.execute(
                    """
                    INSERT INTO auth_settings(id, secret, updated_utc)
                    VALUES(1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET secret = excluded.secret, updated_utc = excluded.updated_utc
                    """,
                    (secret, now),
                )
                return secret

    def _checkpoint_wal_truncate(self) -> None:
        """PRAGMA wal_checkpoint(TRUNCATE) - reset the WAL file to zero.

        Only safe when nothing else is reading or writing, which is why this
        is called from shutdown() and nowhere else. TRUNCATE waits for readers
        to finish; during normal operation there is always another one, so it
        would block. Best-effort: if it cannot run, the WAL simply stays as it
        is and the data is durable regardless.
        """
        try:
            con = sqlite3.connect(self._db_path, timeout=5.0)
            try:
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                con.close()
        except Exception:
            pass

    def shutdown(self) -> None:
        self._stop_event.set()
        self._sync_wakeup_event.set()
        self._live_sync_wakeup_event.set()
        try:
            if self._scheduler_thread.is_alive():
                self._scheduler_thread.join(timeout=1.5)
        except Exception:
            pass
        try:
            if self._live_sync_thread.is_alive():
                self._live_sync_thread.join(timeout=2.0)
        except Exception:
            pass
        try:
            if self._cloud_live_cache_thread.is_alive():
                self._cloud_live_cache_thread.join(timeout=1.5)
        except Exception:
            pass
        try:
            if self._sync_thread.is_alive():
                self._sync_thread.join(timeout=2.0)
        except Exception:
            pass
        # Every writer thread is joined by now, so this is the one moment a
        # TRUNCATE can actually succeed. A 1.6 GB WAL left behind is a slow
        # next start-up for the operator.
        self._checkpoint_wal_truncate()
        with self._cloud_engine_lock:
            for key, engine in list(self._cloud_engine_cache.items()):
                if engine is None:
                    continue
                try:
                    engine.dispose()
                except Exception:
                    pass
            self._cloud_engine_cache.clear()

    def _retention_scheduler_loop(self) -> None:
        # Operator 2026-06-20: sleep FIRST so the very first retention run
        # doesn't fire while the rest of the backend is still finishing boot.
        # On a multi-GB historian the rollup queries take 5-30 s under
        # self._lock; if that lands during boot it blocks every API endpoint
        # for that window and the desktop supervisor sees a health-check
        # failure + restart, then the new boot fires the immediate run
        # again — a livelock that masquerades as "backend won't boot".
        # The deferred-first-run shape matches the report scheduler.
        first_delay = 30  # 30 s — long enough for uvicorn to be serving
        self._stop_event.wait(timeout=first_delay)
        while not self._stop_event.is_set():
            # Operator 2026-08-21: this loop NO LONGER runs retention.
            #
            # The legacy job was measured destroying history on a live edge: in
            # 706 scheduled runs it produced ZERO rollup rows (its rollup window
            # `[minute_cutoff, raw_cutoff)` is empty whenever minute_keep ==
            # raw_keep) while still deleting raw readings, its 50k-row cap could
            # not keep up with ingest, and it held the GLOBAL self._lock while
            # scanning a multi-GB table 30 s after boot — which is what stalled
            # /api/health and produced the "backend did not respond" splash.
            #
            # Retention now lives in services/retention_engine.py: tiered
            # rollups, watermark-guarded deletes, paced batches, its own
            # connection, and it never takes this lock. This thread keeps only
            # the cheap WAL hygiene below.
            sleep_s = 60
            # Keep the WAL small regardless of retention. An un-checkpointed WAL
            # (seen at 5.3 MB / 941 pages) makes every read page through it and
            # lets it grow without bound. A PASSIVE checkpoint never blocks
            # writers, so it's safe to run each tick.
            try:
                self._checkpoint_wal_passive()
            except Exception:
                pass
            self._stop_event.wait(timeout=sleep_s)

    def cloud_forward_cursor_ms(self) -> Optional[int]:
        """Timestamp (ms) of the newest historian row the cloud mirror has taken.

        The retention engine refuses to delete raw rows past this point, so a
        cloud outage can never turn into permanent data loss (invariant I1).
        Returns None when no cloud target is configured — then there is nothing
        to wait for. Uses its own short-lived connection: never this class's lock.
        """
        try:
            target = self._get_cloud_database_target()
        except Exception:
            target = None
        if not target:
            return None
        try:
            con = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=3.0)
            try:
                con.execute("PRAGMA busy_timeout=3000")
                row = con.execute("SELECT last_historian_id FROM data_sync_state WHERE id=1").fetchone()
                last_id = int(row[0]) if row and row[0] is not None else 0
                if last_id <= 0:
                    return 0  # nothing forwarded yet -> hold everything
                ts = con.execute("SELECT ts_utc FROM historian_readings WHERE id<=? ORDER BY id DESC LIMIT 1",
                                 (last_id,)).fetchone()
                if not ts or not ts[0]:
                    return None
            finally:
                con.close()
        except Exception:
            return None
        from app.services.retention_engine import _sql_ts_to_ms
        return _sql_ts_to_ms(str(ts[0]))

    def config_fingerprint(self) -> str:
        """A cheap, LOCK-FREE token that changes whenever unscoped config changes.

        2026-08-23: the v2 distribution thread called get_bootstrap() every 10 s
        purely to hand app_settings to telemetry_service.configure_from_bootstrap().
        That is only ~6 ms of work — but it takes the GLOBAL store lock, and on a
        live edge the wait behind the historian writer committing a batch is what
        produced "v2-dist slow cycle total=1391ms (bootstrap=1360)". The cost was
        never the reading; it was queueing behind the writer, on the same thread
        that then has to write cloud records and sinks.

        So this deliberately does NOT take self._lock. It opens its own read-only
        connection with a short busy_timeout — the same shape as
        _checkpoint_wal_passive — because WAL mode lets readers run concurrently
        with the writer. Three aggregates over a 13-row table, no payload read,
        no JSON. Callers compare the token and only pay for the full locked read
        when something actually changed.
        """
        try:
            con = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=2.0)
            try:
                con.execute("PRAGMA busy_timeout=1500")
                _cfg_store.attach_config(con, self._db_path, timeout_ms=1500)   # config_documents lives there
                row = con.execute(
                    "SELECT COUNT(*), COALESCE(SUM(version),0), "
                    "COALESCE(MAX(updated_utc),'') FROM config_documents"
                ).fetchone()
            finally:
                con.close()
            return f"{row[0]}:{row[1]}:{row[2]}" if row else ""
        except Exception:
            # Unknown -> a unique value, so the caller refreshes through the
            # normal locked path rather than trusting a stale config.
            return f"unknown:{time.time()}"

    def _checkpoint_wal_passive(self) -> None:
        """PRAGMA wal_checkpoint(PASSIVE) — reclaim WAL frames without ever
        blocking a concurrent writer. Best-effort + short timeout."""
        try:
            con = sqlite3.connect(self._db_path, timeout=2.0)
            try:
                con.execute("PRAGMA wal_checkpoint(PASSIVE)")
            finally:
                con.close()
        except Exception:
            pass

    def get_retention_policy(self) -> Dict[str, Any]:
        # NOTE: superseded by services/retention_engine.py (see the comment in
        # _retention_scheduler_loop). Kept so the legacy endpoint keeps
        # answering; the value is no longer acted on by any scheduler.
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM retention_policy WHERE id = 1").fetchone()
                if not row:
                    return {
                        "enabled": False,
                        "schedule_minutes": 60,
                        "raw_keep_days": 7,
                        "minute_keep_days": 30,
                        "hour_keep_days": 180,
                        "day_keep_days": 730,
                        "raw_keep_minutes": 0,
                        "minute_keep_minutes": 0,
                        "hour_keep_minutes": 0,
                        "day_keep_minutes": 0,
                        "backup_before_cleanup": False,
                        "max_delete_rows_per_run": 50000,
                    }
                # Tolerate older rows that predate the *_keep_minutes columns
                # (the schema migration adds them with DEFAULT 0; this guard
                # protects against a partial-migration race during boot).
                row_keys = set(row.keys())
                def _int_or(col: str, default: int = 0) -> int:
                    return int(row[col]) if col in row_keys and row[col] is not None else default
                return {
                    "enabled": bool(row["enabled"]),
                    "schedule_minutes": int(row["schedule_minutes"]),
                    "raw_keep_days": int(row["raw_keep_days"]),
                    "minute_keep_days": int(row["minute_keep_days"]),
                    "hour_keep_days": int(row["hour_keep_days"]),
                    "day_keep_days": int(row["day_keep_days"]),
                    "raw_keep_minutes": _int_or("raw_keep_minutes"),
                    "minute_keep_minutes": _int_or("minute_keep_minutes"),
                    "hour_keep_minutes": _int_or("hour_keep_minutes"),
                    "day_keep_minutes": _int_or("day_keep_minutes"),
                    "backup_before_cleanup": bool(row["backup_before_cleanup"]),
                    "max_delete_rows_per_run": int(row["max_delete_rows_per_run"]),
                    "updated_utc": row["updated_utc"],
                }

    def set_retention_policy(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        now = self._utc_now()
        current = self.get_retention_policy()
        # Sub-day TTLs: allow 0 (the "fall back to days" sentinel) or any
        # positive integer. We DON'T floor these to 1 like the days field
        # because 0 has a real meaning here.
        def _nonneg(name: str, dflt: int = 0) -> int:
            return max(0, int(payload.get(name, current.get(name, dflt))))
        merged = {
            **current,
            **{
                "enabled": bool(payload.get("enabled", current.get("enabled", False))),
                "schedule_minutes": max(5, int(payload.get("schedule_minutes", current.get("schedule_minutes", 60)))),
                "raw_keep_days": max(1, int(payload.get("raw_keep_days", current.get("raw_keep_days", 7)))),
                "minute_keep_days": max(1, int(payload.get("minute_keep_days", current.get("minute_keep_days", 30)))),
                "hour_keep_days": max(1, int(payload.get("hour_keep_days", current.get("hour_keep_days", 180)))),
                "day_keep_days": max(1, int(payload.get("day_keep_days", current.get("day_keep_days", 730)))),
                "raw_keep_minutes": _nonneg("raw_keep_minutes"),
                "minute_keep_minutes": _nonneg("minute_keep_minutes"),
                "hour_keep_minutes": _nonneg("hour_keep_minutes"),
                "day_keep_minutes": _nonneg("day_keep_minutes"),
                "backup_before_cleanup": bool(payload.get("backup_before_cleanup", current.get("backup_before_cleanup", False))),
                "max_delete_rows_per_run": max(1000, int(payload.get("max_delete_rows_per_run", current.get("max_delete_rows_per_run", 50000)))),
            },
        }
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE retention_policy
                    SET enabled = ?, schedule_minutes = ?, raw_keep_days = ?, minute_keep_days = ?, hour_keep_days = ?, day_keep_days = ?,
                        raw_keep_minutes = ?, minute_keep_minutes = ?, hour_keep_minutes = ?, day_keep_minutes = ?,
                        backup_before_cleanup = ?, max_delete_rows_per_run = ?, updated_utc = ?
                    WHERE id = 1
                    """,
                    (
                        1 if merged["enabled"] else 0,
                        merged["schedule_minutes"],
                        merged["raw_keep_days"],
                        merged["minute_keep_days"],
                        merged["hour_keep_days"],
                        merged["day_keep_days"],
                        merged["raw_keep_minutes"],
                        merged["minute_keep_minutes"],
                        merged["hour_keep_minutes"],
                        merged["day_keep_minutes"],
                        1 if merged["backup_before_cleanup"] else 0,
                        merged["max_delete_rows_per_run"],
                        now,
                    ),
                )
        merged["updated_utc"] = now
        return merged

    def _save_retention_run(self, run_utc: str, dry_run: bool, status: str, details: Dict[str, Any]) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO retention_runs(run_utc, dry_run, status, details_json) VALUES (?, ?, ?, ?)",
                    (run_utc, 1 if dry_run else 0, status, json.dumps(details)),
                )

    def list_backups(self, limit: int = 200) -> list[Dict[str, Any]]:
        lim = max(1, min(int(limit or 200), 1000))
        backup_dir = self._get_backup_dir()
        rows: list[Dict[str, Any]] = []
        try:
            for name in os.listdir(backup_dir):
                if not name.lower().endswith(".db"):
                    continue
                path = os.path.join(backup_dir, name)
                if not os.path.isfile(path):
                    continue
                st = os.stat(path)
                rows.append(
                    {
                        "filename": name,
                        "path": path,
                        "size_bytes": int(st.st_size),
                        "modified_utc": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                )
        except Exception:
            return []
        rows.sort(key=lambda r: str(r.get("modified_utc", "")), reverse=True)
        return rows[:lim]

    def create_backup(self, actor: str = "manual", label: str = "") -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M%S")
        safe_label = "".join(ch for ch in str(label or "").strip() if ch.isalnum() or ch in ("_", "-"))[:32]
        suffix = f"_{safe_label}" if safe_label else ""
        filename = f"trustnode_app_store_{stamp}{suffix}.db"
        backup_dir = self._get_backup_dir()
        backup_path = os.path.join(backup_dir, filename)
        # Operator 2026-08-21: was `shutil.copy2` of the LIVE database while the
        # PLC writer held a transaction — it copied the .db but never the -wal,
        # so the "backup" could be torn, and it held self._lock for the whole
        # multi-GB copy. SQLite's online backup API is consistent by design and
        # yields between page batches, so collection keeps its cadence.
        try:
            src_conn = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=30.0)
            try:
                dst_conn = sqlite3.connect(backup_path)
                try:
                    src_conn.backup(dst_conn, pages=2048, sleep=0.02)
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()
        except Exception:
            # Last resort only: a file copy is better than no backup at all.
            with self._lock:
                shutil.copy2(self._db_path, backup_path)
        # Operator 2026-06-18: backup retention. Customer's C: drive
        # filled to 100% (0.1 GB free) because 132 backups of ~2.4 GB
        # each accumulated unbounded over 4 months — the EXE build then
        # failed because NSIS couldn't allocate temp space. Cap to the
        # N most recent so disk usage stays bounded. ENV-overridable:
        #   TRUSTNODE_BACKUP_RETENTION_MAX (default 10)
        try:
            keep_n = max(1, int(os.environ.get("TRUSTNODE_BACKUP_RETENTION_MAX", "10") or "10"))
        except Exception:
            keep_n = 10
        try:
            entries = []
            for name in os.listdir(backup_dir):
                if not name.lower().endswith(".db"):
                    continue
                p = os.path.join(backup_dir, name)
                try:
                    entries.append((os.path.getmtime(p), p))
                except Exception:
                    pass
            entries.sort(key=lambda r: r[0], reverse=True)  # newest first
            for _ts, path in entries[keep_n:]:
                try:
                    os.remove(path)
                except Exception:
                    pass
        except Exception:
            # Never let retention failure block the backup itself.
            pass
        return {
            "ok": True,
            "actor": actor,
            "filename": filename,
            "path": backup_path,
            "created_utc": now.strftime("%Y-%m-%d %H:%M:%S"),
        }

    def restore_backup(self, filename: str, actor: str = "manual") -> Dict[str, Any]:
        clean = os.path.basename(str(filename or "").strip())
        if not clean or clean in (".", ".."):
            return {"ok": False, "message": "Invalid backup filename."}
        source = os.path.join(self._get_backup_dir(), clean)
        if not os.path.isfile(source):
            return {"ok": False, "message": f"Backup not found: {clean}"}
        before = self.create_backup(actor=actor, label="before_restore")
        with self._lock:
            tmp = f"{self._db_path}.restore_tmp"
            shutil.copy2(source, tmp)
            os.replace(tmp, self._db_path)
        return {
            "ok": True,
            "message": f"Backup restored: {clean}",
            "restored_filename": clean,
            "safety_backup": before.get("filename"),
            "actor": actor,
        }

    def delete_backup(self, filename: str) -> Dict[str, Any]:
        clean = os.path.basename(str(filename or "").strip())
        if not clean or clean in (".", ".."):
            return {"ok": False, "message": "Invalid backup filename."}
        target = os.path.join(self._get_backup_dir(), clean)
        if not os.path.isfile(target):
            return {"ok": False, "message": f"Backup not found: {clean}"}
        try:
            os.remove(target)
            return {"ok": True, "message": f"Backup deleted: {clean}"}
        except Exception as exc:
            return {"ok": False, "message": f"Delete failed: {exc}"}

    def get_retention_runs(self, limit: int = 50) -> list[Dict[str, Any]]:
        lim = max(1, min(int(limit or 50), 500))
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT id, run_utc, dry_run, status, details_json FROM retention_runs ORDER BY id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        out: list[Dict[str, Any]] = []
        for r in rows:
            try:
                details = json.loads(str(r["details_json"] or "{}"))
            except Exception:
                details = {}
            out.append(
                {
                    "id": int(r["id"]),
                    "run_utc": str(r["run_utc"]),
                    "dry_run": bool(r["dry_run"]),
                    "status": str(r["status"]),
                    "details": details,
                }
            )
        return out

    def run_retention(self, dry_run: bool = True, actor: str = "manual") -> Dict[str, Any]:
        now_dt = datetime.now(timezone.utc)
        run_utc = now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        policy = self.get_retention_policy()
        raw_keep_days = int(policy.get("raw_keep_days", 7))
        minute_keep_days = int(policy.get("minute_keep_days", 30))
        hour_keep_days = int(policy.get("hour_keep_days", 180))
        day_keep_days = int(policy.get("day_keep_days", 730))
        # Operator 2026-06-20: sub-day TTLs. When > 0 the *_keep_minutes
        # value OVERRIDES the *_keep_days for that tier — lets the customer
        # set "keep raw for 60 minutes" without redesigning the schema.
        # 0 means "fall back to days" (the prior behavior).
        raw_keep_minutes = int(policy.get("raw_keep_minutes", 0) or 0)
        minute_keep_minutes = int(policy.get("minute_keep_minutes", 0) or 0)
        hour_keep_minutes = int(policy.get("hour_keep_minutes", 0) or 0)
        day_keep_minutes = int(policy.get("day_keep_minutes", 0) or 0)
        max_delete = int(policy.get("max_delete_rows_per_run", 50000))

        def _cutoff(keep_minutes: int, keep_days: int) -> str:
            if keep_minutes and keep_minutes > 0:
                delta = timedelta(minutes=keep_minutes)
            else:
                delta = timedelta(days=keep_days)
            return (now_dt - delta).strftime("%Y-%m-%d %H:%M:%S")

        raw_cutoff = _cutoff(raw_keep_minutes, raw_keep_days)
        minute_cutoff = _cutoff(minute_keep_minutes, minute_keep_days)
        hour_cutoff = _cutoff(hour_keep_minutes, hour_keep_days)
        day_cutoff = _cutoff(day_keep_minutes, day_keep_days)

        details: Dict[str, Any] = {
            "actor": actor,
            "policy": policy,
            "cutoffs": {
                "raw_cutoff": raw_cutoff,
                "minute_cutoff": minute_cutoff,
                "hour_cutoff": hour_cutoff,
                "day_cutoff": day_cutoff,
            },
            "rollups": {},
            "deletes": {},
        }

        try:
            with self._lock:
                # 2026-10-19: this copied the ENTIRE database before every
                # cleanup unless the policy explicitly said otherwise - the
                # opposite of what an operator expects, and the default was
                # True in four separate places. A backup is now something you
                # ask for, so an absent flag means NO.
                if not dry_run and bool(policy.get("backup_before_cleanup", False)):
                    backup_dir = os.path.join(os.path.dirname(self._db_path), "backups")
                    os.makedirs(backup_dir, exist_ok=True)
                    backup_path = os.path.join(backup_dir, f"trustnode_app_store_{now_dt.strftime('%Y%m%d_%H%M%S')}.db")
                    try:
                        shutil.copy2(self._db_path, backup_path)
                        details["backup_path"] = backup_path
                    except Exception as exc:
                        details["backup_error"] = str(exc)

                with self._connect() as conn:
                    # Rollup raw -> minute window [minute_cutoff, raw_cutoff)
                    rollup_minute_sql = """
                        INSERT OR REPLACE INTO historian_agg_minute
                        (bucket_utc, gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name,
                         avg_value, min_value, max_value, sample_count, quality_min, quality_max, created_utc, updated_utc)
                        SELECT
                          strftime('%Y-%m-%d %H:%M:00', ts_utc) AS bucket_utc,
                          gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name,
                          AVG(value), MIN(value), MAX(value), COUNT(*),
                          MIN(COALESCE(quality,0)), MAX(COALESCE(quality,0)),
                          ?, ?
                        FROM historian_readings
                        WHERE ts_utc >= ? AND ts_utc < ?
                        GROUP BY bucket_utc, gateway_id, database_name, tag_name
                    """
                    cur = conn.execute(rollup_minute_sql, (run_utc, run_utc, minute_cutoff, raw_cutoff))
                    details["rollups"]["minute_upserts"] = int(cur.rowcount if cur.rowcount is not None else 0)

                    # Rollup minute -> hour window [hour_cutoff, minute_cutoff)
                    rollup_hour_sql = """
                        INSERT OR REPLACE INTO historian_agg_hour
                        (bucket_utc, gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name,
                         avg_value, min_value, max_value, sample_count, quality_min, quality_max, created_utc, updated_utc)
                        SELECT
                          strftime('%Y-%m-%d %H:00:00', bucket_utc) AS bucket_utc,
                          gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name,
                          AVG(avg_value), MIN(min_value), MAX(max_value), SUM(sample_count),
                          MIN(COALESCE(quality_min,0)), MAX(COALESCE(quality_max,0)),
                          ?, ?
                        FROM historian_agg_minute
                        WHERE bucket_utc >= ? AND bucket_utc < ?
                        GROUP BY bucket_utc, gateway_id, database_name, tag_name
                    """
                    cur = conn.execute(rollup_hour_sql, (run_utc, run_utc, hour_cutoff, minute_cutoff))
                    details["rollups"]["hour_upserts"] = int(cur.rowcount if cur.rowcount is not None else 0)

                    # Rollup hour -> day window [day_cutoff, hour_cutoff)
                    rollup_day_sql = """
                        INSERT OR REPLACE INTO historian_agg_day
                        (bucket_utc, gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name,
                         avg_value, min_value, max_value, sample_count, quality_min, quality_max, created_utc, updated_utc)
                        SELECT
                          strftime('%Y-%m-%d 00:00:00', bucket_utc) AS bucket_utc,
                          gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name,
                          AVG(avg_value), MIN(min_value), MAX(max_value), SUM(sample_count),
                          MIN(COALESCE(quality_min,0)), MAX(COALESCE(quality_max,0)),
                          ?, ?
                        FROM historian_agg_hour
                        WHERE bucket_utc >= ? AND bucket_utc < ?
                        GROUP BY bucket_utc, gateway_id, database_name, tag_name
                    """
                    cur = conn.execute(rollup_day_sql, (run_utc, run_utc, day_cutoff, hour_cutoff))
                    details["rollups"]["day_upserts"] = int(cur.rowcount if cur.rowcount is not None else 0)

                    # Preview counts
                    raw_del_count = int(conn.execute("SELECT COUNT(*) c FROM historian_readings WHERE ts_utc < ?", (raw_cutoff,)).fetchone()["c"])
                    minute_del_count = int(conn.execute("SELECT COUNT(*) c FROM historian_agg_minute WHERE bucket_utc < ?", (minute_cutoff,)).fetchone()["c"])
                    hour_del_count = int(conn.execute("SELECT COUNT(*) c FROM historian_agg_hour WHERE bucket_utc < ?", (hour_cutoff,)).fetchone()["c"])
                    day_del_count = int(conn.execute("SELECT COUNT(*) c FROM historian_agg_day WHERE bucket_utc < ?", (day_cutoff,)).fetchone()["c"])
                    details["deletes"] = {
                        "raw_candidates": raw_del_count,
                        "minute_candidates": minute_del_count,
                        "hour_candidates": hour_del_count,
                        "day_candidates": day_del_count,
                    }

                    if not dry_run:
                        conn.execute(
                            "DELETE FROM historian_readings WHERE id IN (SELECT id FROM historian_readings WHERE ts_utc < ? LIMIT ?)",
                            (raw_cutoff, max_delete),
                        )
                        conn.execute(
                            "DELETE FROM historian_agg_minute WHERE rowid IN (SELECT rowid FROM historian_agg_minute WHERE bucket_utc < ? LIMIT ?)",
                            (minute_cutoff, max_delete),
                        )
                        conn.execute(
                            "DELETE FROM historian_agg_hour WHERE rowid IN (SELECT rowid FROM historian_agg_hour WHERE bucket_utc < ? LIMIT ?)",
                            (hour_cutoff, max_delete),
                        )
                        conn.execute(
                            "DELETE FROM historian_agg_day WHERE rowid IN (SELECT rowid FROM historian_agg_day WHERE bucket_utc < ? LIMIT ?)",
                            (day_cutoff, max_delete),
                        )
                        details["delete_batch_limit"] = max_delete
                        details["vacuum_recommended"] = True

            self._save_retention_run(run_utc, dry_run=dry_run, status="ok", details=details)
            return {"ok": True, "run_utc": run_utc, "dry_run": dry_run, "details": details}
        except Exception as exc:
            details["error"] = str(exc)
            self._save_retention_run(run_utc, dry_run=dry_run, status="error", details=details)
            return {"ok": False, "run_utc": run_utc, "dry_run": dry_run, "details": details, "message": str(exc)}

    def get_bootstrap(self, prefer_cloud_reads: bool | None = None) -> Dict[str, Any]:
        tenant_id = self._current_tenant_id()
        if prefer_cloud_reads is None:
            prefer_cloud = self._prefer_cloud_reads()
        else:
            prefer_cloud = bool(prefer_cloud_reads)
        if prefer_cloud:
            try:
                # In hosted mode, refresh local config cache from cloud first so
                # web clients see the latest edge-pushed configuration.
                self._pull_config_from_cloud_once()
            except Exception:
                pass
        out: Dict[str, Any] = {}
        # 2026-11-03: a READ. It used to take the store's global lock, so it waited behind every write - and a write waits up to 10 s for SQLite. Reads run on the read-only handle and never wait for a writer (WAL).
        with self._connect_readonly() as conn:
            rows = conn.execute("SELECT domain, payload_json FROM config_documents").fetchall()
        # 2026-08-21: parse OUTSIDE the lock — json.loads of every document
        # (dashboards etc.) is the expensive part; the lock only guards the read.
        for row in rows:
            domain = str(row["domain"])
            payload_text = str(row["payload_json"] or "null")
            try:
                out[domain] = json.loads(payload_text)
            except Exception:
                out[domain] = None
        if not out:
            try:
                self._pull_config_from_cloud_once()
            except Exception:
                pass
            # 2026-11-03: a READ. It used to take the store's global lock, so it waited behind every write - and a write waits up to 10 s for SQLite. Reads run on the read-only handle and never wait for a writer (WAL).
            with self._connect_readonly() as conn:
                rows = conn.execute("SELECT domain, payload_json FROM config_documents").fetchall()
            # 2026-08-21: parse OUTSIDE the lock — json.loads of every document
            # (dashboards etc.) is the expensive part; the lock only guards the read.
            for row in rows:
                domain = str(row["domain"])
                payload_text = str(row["payload_json"] or "null")
                try:
                    out[domain] = json.loads(payload_text)
                except Exception:
                    out[domain] = None
        out.setdefault("metadata", {})
        if isinstance(out.get("metadata"), dict):
            out["metadata"]["tenant_id"] = tenant_id
        if prefer_cloud:
            try:
                out = self._apply_live_config_overrides(out)
            except Exception:
                pass
        out["tenant_context"] = {
            "tenant_id": tenant_id,
            "base_host": "trustnode.lsapps.app",
        }
        return out

    def _build_read_fallback_scope_keys(self, conn: sqlite3.Connection, skey: str) -> list[str]:
        """READ-ONLY: build an ordered list of candidate scope_keys to
        probe when serving get_bootstrap_scoped. The requested skey is
        always first; alternates from the same SQLite are appended so
        the customer never sees an empty workspace when the scope key
        shape changed between EXE versions.

        Operator 2026-06-18: customer reported that after a version
        update, gateways/devices/triggers disappeared from the UI even
        though the SQLite still held them — at a DIFFERENT scope key.
        The previous mitigation re-wrote app_settings.edge_id, which
        the customer explicitly forbade ("the software should never
        delete or modify the customer data"). This function is the
        pure-read replacement: we find the alternate scopes and let
        the caller overlay their rows on top of the requested-scope
        rows. SQLite is read-only throughout.

        Candidates in priority order (later overlays earlier so the
        requested scope, when populated, takes precedence over alts):

          1. Legacy 2-segment shape: tenant|-|edge
          2. Same (customer, edge) under any other tenant — fixes
             tenant_id changes between login and persistence.
          3. Same customer, any edge — fixes the "we have data at
             customer/edge-A and the running app asks for
             customer/edge-B" case the customer hit.
          4. Any 3-segment scope that holds richer data than what we
             have so far (last-resort safety net).
        """
        parts = skey.split("|")
        candidates: list[str] = []
        # 1. Legacy 2-segment shape.
        if len(parts) >= 3 and parts[1] and parts[1] != "-":
            legacy = "|".join([parts[0], "-", *parts[2:]])
            if legacy != skey:
                candidates.append(legacy)
        if len(parts) != 3:
            return candidates + [skey]
        tenant, customer, edge = parts[0], parts[1], parts[2]
        try:
            seen: set[str] = {skey, *candidates}
            # 2. Same (customer, edge) under any other tenant.
            for r in conn.execute(
                "SELECT DISTINCT scope_key FROM config_documents_scoped "
                "WHERE scope_key LIKE ? AND scope_key != ?",
                (f"%|{customer}|{edge}", skey),
            ).fetchall():
                k = str(r["scope_key"] or "")
                # 3-segment only (no user-scoped).
                if k.count("|") == 2 and k not in seen:
                    candidates.append(k)
                    seen.add(k)
            # 3. Same customer, any edge — pick the richest first.
            scope_scores: list[tuple[float, str]] = []
            for r in conn.execute(
                "SELECT scope_key, domain, length(payload_json) AS L "
                "FROM config_documents_scoped WHERE scope_key LIKE ?",
                (f"%|{customer}|%",),
            ).fetchall():
                k = str(r["scope_key"] or "")
                if k.count("|") != 2 or k in seen:
                    continue
                weight = self._SCOPE_DOMAIN_WEIGHTS.get(str(r["domain"] or ""), 0.0)
                if weight <= 0 or int(r["L"] or 0) <= 4:
                    continue
                scope_scores.append((int(r["L"]) * weight, k))
            scope_scores.sort(reverse=True)
            seen_in_3 = set()
            for _score, k in scope_scores:
                if k in seen_in_3:
                    continue
                seen_in_3.add(k)
                if k not in seen:
                    candidates.append(k)
                    seen.add(k)
            # 4. NEVER-LOSE-SCOPE (operator 2026-07-03): also match by the
            #    EDGE id alone (any tenant, any customer) and by the TENANT
            #    alone. This rescues configs saved under a DIFFERENT customer
            #    segment than the running app resolves — e.g. a Supabase DB
            #    saved under `tenant|-|edge-01` while the app is now
            #    `tenant|customer|edge-B`. Without this, the customer's online
            #    database / gateways / license would silently vanish from the
            #    UI after a re-link even though the data is safe on disk.
            #    Read-only; richest scopes ranked first; current scope still
            #    overlays last so it wins when populated.
            extra_scores: list[tuple[float, str]] = []
            # A PLACEHOLDER tenant identifies nothing. "default|%|%" matches
            # every legacy default-scoped document on the machine - including
            # other customers' - and the richest of them then overlays the
            # operator's own configuration. Measured on a live install
            # 2026-08-31: a smoke-test scope under cust-09ab9941 was being
            # served to cust-e5916328 as their gateway. The edge-id pattern
            # stays: an edge id does identify one edge.
            _tenant_is_identity = str(tenant or "").strip().lower() not in (
                "", "-", "default", "none", "null")
            _likes = [f"%|%|{edge}"]
            if _tenant_is_identity:
                _likes.append(f"{tenant}|%|%")
            for like in _likes:
                for r in conn.execute(
                    "SELECT scope_key, domain, length(payload_json) AS L "
                    "FROM config_documents_scoped WHERE scope_key LIKE ?",
                    (like,),
                ).fetchall():
                    k = str(r["scope_key"] or "")
                    if k.count("|") != 2 or k in seen:
                        continue
                    weight = self._SCOPE_DOMAIN_WEIGHTS.get(str(r["domain"] or ""), 0.0)
                    if weight <= 0 or int(r["L"] or 0) <= 4:
                        continue
                    extra_scores.append((int(r["L"]) * weight, k))
            extra_scores.sort(reverse=True)
            for _score, k in extra_scores:
                if k not in seen:
                    candidates.append(k)
                    seen.add(k)
        except Exception:
            pass
        # Always probe the requested scope LAST so its rows overlay the
        # fallback rows (current scope wins when populated).
        candidates.append(skey)
        return candidates

    def get_bootstrap_scoped(self, scope_key: str, prefer_cloud_reads: bool | None = None) -> Dict[str, Any]:
        skey = str(scope_key or "").strip()
        if not skey:
            return self.get_bootstrap(prefer_cloud_reads=prefer_cloud_reads)
        out = self.get_bootstrap(prefer_cloud_reads=prefer_cloud_reads)
        # Legacy-key fallback: edges activated before linked_customer_id was
        # threaded into edge_profile saved scoped docs under
        # `tenant|-|edge` (2-segment). After the fix the running EXE
        # resolves scope to `tenant|customer|edge` (3-segment) and an
        # otherwise-unmigrated install would see empty arrays for the
        # picker dropdowns. Probe both and overlay so the operator never
        # loses data because of a scope-key shape change.
        legacy_skey = ""
        parts = skey.split("|")
        if len(parts) >= 3 and parts[1] and parts[1] != "-":
            # 3-segment shared scope: legacy is the same with '-' for customer.
            legacy_skey = "|".join([parts[0], "-", *parts[2:]])
        candidate_keys = [skey]
        if legacy_skey and legacy_skey != skey:
            # Read legacy FIRST so the current-scope row overlays it.
            candidate_keys.insert(0, legacy_skey)
        # Operator 2026-06-18: cross-tenant fallback. The same (customer,
        # edge) may have data saved under tenant 'default' from an
        # earlier session before activation upgraded the tenant id to
        # tenant-customer style. Try that scope FIRST so the customer
        # sees their existing gateway/device/db configs after an update
        # without modifying any saved state. The requested scope, when
        # populated, still overlays the fallback at the end.
        if len(parts) >= 3 and parts[0] and parts[0] != "default" and parts[1] and parts[1] != "-":
            cross_tenant_skey = "|".join(["default", *parts[1:]])
            if cross_tenant_skey != skey and cross_tenant_skey not in candidate_keys:
                candidate_keys.insert(0, cross_tenant_skey)
        # Operator 2026-07-03 (NEVER-LOSE-SCOPE): also fold in the widened
        # fallback (match by edge_id OR tenant). This rescues configs saved
        # under a DIFFERENT customer segment than the running app resolves —
        # e.g. a Supabase DB stored at `tenant|-|edge-01` while the app is now
        # `tenant|customer|edge-B`. Inserted BEFORE skey so the current scope
        # still overlays (wins) when it has its own value. Read-only; never
        # moves data. The requested scope is appended last inside the helper.
        try:
            # No global lock - that was the contention behind the 6 s p95 on
            # /api/plc/gateways/status, and in WAL a reader needs no mutex.
            # But a WRITE-CAPABLE connection, for its 10 s timeout: the
            # read-only handle's 3 s bound is right for a historian page and
            # wrong for a config read against a 13 GB store at boot. It timed
            # out, and the caller turns any exception into "no gateways".
            with self._connect() as _c:
                widened = self._build_read_fallback_scope_keys(_c, skey)
            # `candidate_keys` is read in order; the LAST occurrence of skey
            # overlays (wins). Rebuild as: [all fallbacks..., skey] with skey
            # only at the end. widened already ends with skey.
            merged = []
            for k in (candidate_keys[:-1] + widened):
                if k != skey and k not in merged:
                    merged.append(k)
            merged.append(skey)
            candidate_keys = merged
        except Exception:
            pass
        # Same again: no lock, but the write-capable connection's longer
        # timeout. If this raises, the callers in routers/app_store.py turn it
        # into a bootstrap with NO gateways and NO devices - silently - so a
        # failure here has to be impossible to miss in the log.
        with self._connect() as conn:
            for k in candidate_keys:
                rows = conn.execute(
                    "SELECT domain, payload_json FROM config_documents_scoped WHERE scope_key = ?",
                    (k,),
                ).fetchall()
                for row in rows:
                    domain = str(row["domain"] or "").strip()
                    if not domain:
                        continue
                    payload_text = str(row["payload_json"] or "null")
                    try:
                        parsed = json.loads(payload_text)
                    except Exception:
                        parsed = None
                    # Operator 2026-07-03 (NEVER-LOSE-SCOPE): a later scope
                    # normally overlays an earlier one. But an EMPTY value
                    # (e.g. the current scope has database_configurations=[]
                    # while a fallback scope holds the real Supabase config)
                    # must NOT wipe a populated fallback. Only overwrite
                    # when the new value is non-empty, OR nothing is set yet.
                    prev = out.get(domain)
                    def _empty(v):
                        return v is None or v == [] or v == {} or v == ""
                    if domain not in out or not _empty(parsed) or _empty(prev):
                        if _empty(parsed) and not _empty(prev):
                            # keep the populated fallback; skip the empty.
                            continue
                        out[domain] = parsed
        if isinstance(out.get("metadata"), dict):
            out["metadata"]["scope_key"] = skey
        return out

    def get_bootstrap_scoped_or_shout(self, scope_key: str,
                                      prefer_cloud_reads: bool | None = None):
        """`get_bootstrap_scoped`, but a failure is never mistaken for empty.

        The callers wrap this read in `except Exception: pass`, which turns a
        locked or slow database into "the operator has no gateways". That is
        indistinguishable from a wiped config and it is how an hour was lost on
        2026-08-28. The read still raises - the callers' fallback behaviour is
        deliberate - but it can no longer do so quietly.
        """
        try:
            return self.get_bootstrap_scoped(scope_key, prefer_cloud_reads=prefer_cloud_reads)
        except Exception as exc:
            try:
                print("[trustnode][config] SCOPED CONFIG READ FAILED for scope %r: %r. "
                      "Gateways and devices will appear EMPTY until this succeeds - "
                      "nothing has been deleted." % (scope_key, exc), flush=True)
            except Exception:
                pass
            raise

    def _apply_live_config_overrides(self, bootstrap: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(bootstrap or {})
        live_rows = self._fetch_live_rows_from_cloud(limit=5000)
        if not live_rows:
            return out
        live_gateway_ids = {str(r.get("gateway_id") or "").strip() for r in live_rows if str(r.get("gateway_id") or "").strip()}
        if not live_gateway_ids:
            return out

        existing_gateways = out.get("gateway_configurations")
        configured_ids = set()
        if isinstance(existing_gateways, list):
            configured_ids = {str(g.get("id") or "").strip() for g in existing_gateways if isinstance(g, dict)}
            configured_ids.discard("")
        if configured_ids and configured_ids.intersection(live_gateway_ids):
            return out

        db_configs = out.get("database_configurations")
        db_lookup: Dict[str, str] = {}
        if isinstance(db_configs, list):
            for db in db_configs:
                if not isinstance(db, dict):
                    continue
                db_name = str(db.get("name") or "").strip().lower()
                db_id = str(db.get("id") or "").strip()
                if db_name and db_id:
                    db_lookup[db_name] = db_id

        by_gateway: Dict[str, Dict[str, Any]] = {}
        for row in live_rows:
            gid = str(row.get("gateway_id") or "").strip()
            if not gid:
                continue
            gw = by_gateway.get(gid)
            if not gw:
                source = str(row.get("source") or "").strip().lower()
                gw = {
                    "id": gid,
                    "name": str(row.get("gateway_name") or gid),
                    "tags": [],
                    "plc_ip": str(row.get("plc_ip") or ""),
                    "opc_url": "",
                    "device_id": f"dev-auto-{gid}",
                    "database_id": "",
                    "interval_ms": 1000,
                    "gateway_type": "siemens_opcua" if "siemens" in source else "allen_bradley",
                    "last_check_utc": str(row.get("ts") or ""),
                }
                by_gateway[gid] = gw
            tag = str(row.get("tag") or row.get("tag_name") or "").strip()
            if tag and tag not in gw["tags"]:
                gw["tags"].append(tag)
            db_name = str(row.get("database_name") or "").strip().lower()
            if db_name and not gw.get("database_id"):
                gw["database_id"] = db_lookup.get(db_name, "")

        inferred_gateways = list(by_gateway.values())
        inferred_devices = [
            {
                "id": g["device_id"],
                "name": g["name"] or g["id"],
                "notes": "Auto-inferred from live cloud rows",
                "plc_ip": g.get("plc_ip", ""),
                "opc_url": g.get("opc_url", ""),
                "ping_ok": True,
                "port_ok": True,
                "last_test": "Live cloud reading",
                "opc_node_id": "",
                "protocol_ok": True,
                "gateway_type": g.get("gateway_type", "allen_bradley"),
                "opc_node_ids": [],
                "connection_ok": True,
                "opc_node_ids_text": "",
                "last_check_utc": g.get("last_check_utc", ""),
            }
            for g in inferred_gateways
        ]
        inferred_widgets = []
        for g in inferred_gateways:
            for tag in list(g.get("tags") or [])[:4]:
                inferred_widgets.append(
                    {
                        "id": f"dw-auto-{g['id']}-{hashlib.md5(tag.encode('utf-8')).hexdigest()[:8]}",
                        "color": "#16a34a",
                        "title": tag,
                        "tag_name": tag,
                        "chart_type": "line",
                        "gateway_id": g["id"],
                        "readings_count": 120,
                    }
                )
                if len(inferred_widgets) >= 12:
                    break
            if len(inferred_widgets) >= 12:
                break

        out["devices"] = inferred_devices
        out["gateway_configurations"] = inferred_gateways
        dash = out.get("dashboard_configurations")
        if not isinstance(dash, dict):
            dash = {}
        dash["widgets"] = inferred_widgets
        dash["mode"] = dash.get("mode") or "chart"
        dash["per_row"] = int(dash.get("per_row") or 2)
        out["dashboard_configurations"] = dash
        return out

    def _normalize_edge_filter(self, edge_id: str) -> str:
        return str(edge_id or "").strip().lower()

    def _build_edge_selector_maps(self) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        gateway_to_edge_ids: dict[str, set[str]] = {}
        db_name_to_edge_ids: dict[str, set[str]] = {}
        try:
            db_configs_raw = self.get_config_domain("database_configurations")
            db_configs = db_configs_raw if isinstance(db_configs_raw, list) else []
            db_id_to_name: dict[str, str] = {}
            for db in db_configs:
                if not isinstance(db, dict):
                    continue
                if db.get("enabled") is False:
                    continue
                if db.get("cloud_sync_enabled") is False:
                    continue
                db_id = str(db.get("id") or "").strip()
                db_name = str(db.get("name") or "").strip()
                source = str(db.get("source") or "").strip() or "unknown-source"
                site = str(db.get("site") or "").strip() or "unknown-site"
                area = str(db.get("area") or "").strip() or "unknown-area"
                equipment = str(db.get("equipment") or "").strip() or "unknown-equipment"
                composite = f"{source}||{site}||{area}||{equipment}".lower()
                configured_edge = str(db.get("edge_id") or "").strip().lower()
                edge_ids = {composite}
                if configured_edge:
                    edge_ids.add(configured_edge)
                if db_name:
                    db_name_to_edge_ids.setdefault(db_name.lower(), set()).update(edge_ids)
                if db_id and db_name:
                    db_id_to_name[db_id] = db_name.lower()

            gw_configs_raw = self.get_config_domain("gateway_configurations")
            gw_configs = gw_configs_raw if isinstance(gw_configs_raw, list) else []
            for gw in gw_configs:
                if not isinstance(gw, dict):
                    continue
                gid = str(gw.get("id") or "").strip()
                if not gid:
                    continue
                db_id = str(gw.get("database_id") or "").strip()
                db_name_key = db_id_to_name.get(db_id, "")
                if not db_name_key:
                    continue
                edge_ids = db_name_to_edge_ids.get(db_name_key, set())
                if edge_ids:
                    gateway_to_edge_ids.setdefault(gid, set()).update(edge_ids)
        except Exception:
            return {}, {}
        return gateway_to_edge_ids, db_name_to_edge_ids

    def _row_matches_edge_filter(
        self,
        row: dict[str, Any],
        edge_filter: str,
        gateway_to_edge_ids: dict[str, set[str]],
        db_name_to_edge_ids: dict[str, set[str]],
    ) -> bool:
        if not edge_filter:
            return True
        source = str(row.get("source") or "").strip() or "unknown-source"
        site = str(row.get("site") or "").strip() or "unknown-site"
        area = str(row.get("area") or "").strip() or "unknown-area"
        equipment = str(row.get("equipment") or "").strip() or "unknown-equipment"
        row_composite = f"{source}||{site}||{area}||{equipment}".lower()
        if row_composite == edge_filter:
            return True
        gid = str(row.get("gateway_id") or "").strip()
        if gid and edge_filter in gateway_to_edge_ids.get(gid, set()):
            return True
        db_name = str(row.get("database_name") or "").strip().lower()
        if db_name and edge_filter in db_name_to_edge_ids.get(db_name, set()):
            return True
        return False

    def _filter_rows_by_tenant(self, rows: list[dict[str, Any]], tenant_id: str) -> list[dict[str, Any]]:
        """Drop any row whose tenant_id doesn't match the caller's tenant.

        Belt-and-braces against bugs in upstream fetchers — even if a code
        path forgets to scope its SQL query (or pulls from a shared cache),
        this filter ensures the route never returns another tenant's data.
        Rows missing tenant_id are kept (legacy local-only data); explicit
        mismatches are dropped.
        """
        tid = str(tenant_id or "").strip().lower()
        if not tid:
            return rows
        out: list[dict[str, Any]] = []
        for row in rows or []:
            row_tenant = str((row or {}).get("tenant_id") or "").strip().lower()
            if not row_tenant or row_tenant == tid:
                out.append(row)
        return out

    def _filter_rows_by_edge(self, rows: list[dict[str, Any]], edge_id: str) -> list[dict[str, Any]]:
        edge_filter = self._normalize_edge_filter(edge_id)
        if not edge_filter:
            return rows
        gateway_to_edge_ids, db_name_to_edge_ids = self._build_edge_selector_maps()
        return [
            row
            for row in rows
            if self._row_matches_edge_filter(
                row=row,
                edge_filter=edge_filter,
                gateway_to_edge_ids=gateway_to_edge_ids,
                db_name_to_edge_ids=db_name_to_edge_ids,
            )
        ]

    def force_sync_now(self, actor: str = "manual") -> Dict[str, Any]:
        started_utc = self._utc_now()
        errors: list[str] = []
        try:
            self._compact_sync_outbox_for_domains()
        except Exception:
            pass
        try:
            self._pull_config_from_cloud_once()
        except Exception as exc:
            errors.append(f"pull_config: {exc}")
        try:
            self._flush_config_outbox_once()
        except Exception as exc:
            errors.append(f"push_config: {exc}")
        # One-time repair: scope_keys stuck at 'tenant|-|edge' get rewritten
        # to 'tenant|customer|edge' once customer_id is back in app_settings.
        try:
            self._repair_scope_keys_with_customer_id()
        except Exception as exc:
            errors.append(f"repair_scope: {exc}")
        # Re-mirror every scoped config_documents_scoped row that targets the
        # Lite-visible tables. The fire-and-forget mirror only triggers on
        # save; a manual "push sync" must republish historical rows too —
        # otherwise edges that lost their scope (customer_id missing) won't
        # appear in Lite even after the scope key is repaired.
        try:
            self._remirror_scoped_docs_to_cloud()
        except Exception as exc:
            errors.append(f"remirror_scoped: {exc}")
        try:
            self._flush_live_outbox_once()
        except Exception as exc:
            errors.append(f"push_live: {exc}")
        try:
            self._flush_data_outbox_once()
        except Exception as exc:
            errors.append(f"push_data: {exc}")

        snap = self.get_inspector_snapshot(preview_limit=20)
        outbox = (snap.get("sync_outbox_status") or {}) if isinstance(snap, dict) else {}
        data_sync = (snap.get("data_sync") or {}) if isinstance(snap, dict) else {}
        sync_target = (snap.get("sync_target") or {}) if isinstance(snap, dict) else {}
        last_error = str(sync_target.get("last_error") or "")
        if last_error:
            errors.append(last_error)
        data_error = str(data_sync.get("last_data_error") or "")
        if data_error:
            errors.append(data_error)

        summary = {
            "config_pending": int(outbox.get("pending") or 0),
            "config_failed": int(outbox.get("failed") or 0),
            "config_sent_total": int(outbox.get("sent") or 0),
            "historian_backlog": int(data_sync.get("historian_backlog") or 0),
            "logs_backlog": int(data_sync.get("logs_backlog") or 0),
            "historian_synced_total": int(data_sync.get("total_historian_synced") or 0),
            "logs_synced_total": int(data_sync.get("total_logs_synced") or 0),
            "last_config_sync_utc": str(sync_target.get("last_sync_utc") or ""),
            "last_data_sync_utc": str(data_sync.get("last_data_sync_utc") or ""),
        }
        return {
            "ok": len(errors) == 0,
            "actor": actor,
            "started_utc": started_utc,
            "finished_utc": self._utc_now(),
            "errors": errors,
            "summary": summary,
            "inspector": snap,
        }

    def clear_sync_queue(self, actor: str = "manual", include_sent: bool = False) -> Dict[str, Any]:
        now = self._utc_now()
        with self._lock:
            with self._connect() as conn:
                if include_sent:
                    deleted = int(conn.execute("DELETE FROM sync_outbox").rowcount or 0)
                else:
                    deleted = int(conn.execute("DELETE FROM sync_outbox WHERE status IN ('pending','failed')").rowcount or 0)
        return {
            "ok": True,
            "actor": actor,
            "run_utc": now,
            "include_sent": bool(include_sent),
            "deleted_rows": deleted,
        }

    def drop_data_backlog(self, actor: str = "manual") -> Dict[str, Any]:
        now = self._utc_now()
        with self._lock:
            with self._connect() as conn:
                row_hist = conn.execute("SELECT COALESCE(MAX(id), 0) AS v FROM historian_readings").fetchone()
                row_logs = conn.execute("SELECT COALESCE(MAX(id), 0) AS v FROM app_logs").fetchone()
        max_hist = int((row_hist["v"] if row_hist else 0) or 0)
        max_logs = int((row_logs["v"] if row_logs else 0) or 0)
        self._set_data_sync_state(
            last_historian_id=max_hist,
            last_log_id=max_logs,
            last_data_sync_utc=now,
            last_data_error="",
        )
        return {
            "ok": True,
            "actor": actor,
            "run_utc": now,
            "last_historian_id": max_hist,
            "last_log_id": max_logs,
        }

    def manual_sync_data_period(
        self,
        from_utc: str,
        to_utc: str,
        actor: str = "manual",
        max_rows: int = 20000,
        include_logs: bool = False,
    ) -> Dict[str, Any]:
        cloud = self._get_cloud_database_target()
        if not cloud:
            return {"ok": False, "message": "No enabled PostgreSQL cloud target configured"}

        try:
            from_dt = datetime.fromisoformat(str(from_utc).replace("Z", "+00:00")).astimezone(timezone.utc)
            to_dt = datetime.fromisoformat(str(to_utc).replace("Z", "+00:00")).astimezone(timezone.utc)
        except Exception:
            return {"ok": False, "message": "Invalid period format. Use UTC datetime values."}
        if to_dt <= from_dt:
            return {"ok": False, "message": "Invalid period: 'to' must be greater than 'from'."}

        lim = max(100, min(int(max_rows or 20000), 200000))
        tenant_id = self._current_tenant_id()
        from_txt = from_dt.strftime("%Y-%m-%d %H:%M:%S")
        to_txt = to_dt.strftime("%Y-%m-%d %H:%M:%S")
        run_utc = self._utc_now()

        try:
            from sqlalchemy import create_engine, text  # type: ignore
        except Exception as exc:
            return {"ok": False, "message": f"SQLAlchemy unavailable: {exc}"}

        with self._lock:
            with self._connect() as conn:
                hist_rows = conn.execute(
                    """
                    SELECT id, tenant_id, ts_utc, gateway_id, gateway_name, device_name, plc_ip, database_name,
                           tag_name, value, quality, quality_label, source, created_utc
                    FROM historian_readings
                    WHERE tenant_id = ? AND ts_utc >= ? AND ts_utc <= ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (tenant_id, from_txt, to_txt, lim),
                ).fetchall()
                log_rows = []
                if include_logs:
                    log_rows = conn.execute(
                        """
                        SELECT id, tenant_id, ts_utc, level, category, message, gateway_id, gateway_name, device_name, database_name, created_utc
                        FROM app_logs
                        WHERE tenant_id = ? AND ts_utc >= ? AND ts_utc <= ?
                        ORDER BY id ASC
                        LIMIT ?
                        """,
                        (tenant_id, from_txt, to_txt, lim),
                    ).fetchall()

        if not hist_rows and not log_rows:
            return {
                "ok": True,
                "actor": actor,
                "run_utc": run_utc,
                "hist_rows": 0,
                "log_rows": 0,
                "message": "No local rows found in selected period.",
            }

        schema = str(cloud.get("schema") or "public")
        url = self._build_pg_sqlalchemy_url(
            str(cloud.get("host") or ""),
            int(cloud.get("port") or 5432),
            str(cloud.get("database") or "postgres"),
            str(cloud.get("username") or ""),
            str(cloud.get("password") or ""),
        )
        connect_args = {
            "sslmode": "require" if cloud.get("tls", True) else "disable",
            "connect_timeout": max(1, int(os.environ.get("TRUSTNODE_CLOUD_DB_CONNECT_TIMEOUT_SECONDS", "6") or "6")),
            "prepare_threshold": None,
            "options": os.environ.get(
                "TRUSTNODE_CLOUD_DB_OPTIONS",
                "-c lock_timeout=1200ms -c statement_timeout=4500ms",
            ),
        }
        engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
        target_key = self._cloud_target_schema_key(cloud, schema)
        try:
            try:
                self._ensure_cloud_schema_once(engine, schema, target_key)
            except Exception:
                pass

            live_latest_rows: list[dict[str, Any]] = []
            seen_latest: set[tuple[str, str, str]] = set()
            for r in reversed(hist_rows):
                t_id = normalize_tenant_id(str(r["tenant_id"] or "default"))
                gateway_id = str(r["gateway_id"] or "")
                tag_name = str(r["tag_name"] or "")
                if not tag_name:
                    continue
                key = (t_id, gateway_id, tag_name)
                if key in seen_latest:
                    continue
                seen_latest.add(key)
                live_latest_rows.append(
                    {
                        "tenant_id": t_id,
                        "gateway_id": gateway_id,
                        "tag_name": tag_name,
                        "ts_utc": str(r["ts_utc"] or ""),
                        "source": str(r["source"] or ""),
                        "gateway_name": str(r["gateway_name"] or ""),
                        "device_name": str(r["device_name"] or ""),
                        "plc_ip": str(r["plc_ip"] or ""),
                        "database_name": str(r["database_name"] or ""),
                        "value": r["value"],
                        "quality": r["quality"],
                        "quality_label": str(r["quality_label"] or ""),
                        "updated_utc": run_utc,
                    }
                )

            hist_payload = [
                {
                    "local_id": int(r["id"]),
                    "tenant_id": normalize_tenant_id(str(r["tenant_id"] or "default")),
                    "ts_utc": str(r["ts_utc"] or ""),
                    "gateway_id": str(r["gateway_id"] or ""),
                    "gateway_name": str(r["gateway_name"] or ""),
                    "device_name": str(r["device_name"] or ""),
                    "plc_ip": str(r["plc_ip"] or ""),
                    "database_name": str(r["database_name"] or ""),
                    "tag_name": str(r["tag_name"] or ""),
                    "value": r["value"],
                    "quality": r["quality"],
                    "quality_label": str(r["quality_label"] or ""),
                    "source": str(r["source"] or ""),
                    "created_utc": str(r["created_utc"] or ""),
                }
                for r in hist_rows
            ]
            logs_payload = [
                {
                    "local_id": int(r["id"]),
                    "tenant_id": normalize_tenant_id(str(r["tenant_id"] or "default")),
                    "ts_utc": str(r["ts_utc"] or ""),
                    "level": str(r["level"] or "info"),
                    "category": str(r["category"] or "system"),
                    "message": str(r["message"] or ""),
                    "gateway_id": str(r["gateway_id"] or ""),
                    "gateway_name": str(r["gateway_name"] or ""),
                    "device_name": str(r["device_name"] or ""),
                    "database_name": str(r["database_name"] or ""),
                    "created_utc": str(r["created_utc"] or ""),
                }
                for r in log_rows
            ]

            with engine.begin() as conn:
                if live_latest_rows:
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."live_latest"
                            (tenant_id, gateway_id, tag_name, ts_utc, source, gateway_name, device_name, plc_ip, database_name, value, quality, quality_label, updated_utc)
                            VALUES
                            (:tenant_id, :gateway_id, :tag_name, CAST(:ts_utc AS timestamptz), :source, :gateway_name, :device_name, :plc_ip, :database_name, :value, :quality, :quality_label, CAST(:updated_utc AS timestamptz))
                            ON CONFLICT(tenant_id, gateway_id, tag_name) DO UPDATE SET
                              ts_utc = excluded.ts_utc,
                              source = excluded.source,
                              gateway_name = excluded.gateway_name,
                              device_name = excluded.device_name,
                              plc_ip = excluded.plc_ip,
                              database_name = excluded.database_name,
                              value = excluded.value,
                              quality = excluded.quality,
                              quality_label = excluded.quality_label,
                              updated_utc = excluded.updated_utc
                            """
                        ),
                        live_latest_rows,
                    )
                if hist_payload:
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."historian_readings"
                            (local_id, tenant_id, ts_utc, gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name, value, value_text, data_type, quality, quality_label, source, created_utc)
                            VALUES
                            (:local_id, :tenant_id, CAST(:ts_utc AS timestamptz), :gateway_id, :gateway_name, :device_name, :plc_ip, :database_name, :tag_name, :value, :value_text, :data_type, :quality, :quality_label, :source, CAST(:created_utc AS timestamptz))
                            ON CONFLICT(tenant_id, gateway_id, local_id) DO NOTHING
                            """
                        ),
                        hist_payload,
                    )
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."plc_readings"
                            (local_id, tenant_id, ts_utc, gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name, value, value_text, data_type, quality, quality_label, source, created_utc)
                            VALUES
                            (:local_id, :tenant_id, CAST(:ts_utc AS timestamptz), :gateway_id, :gateway_name, :device_name, :plc_ip, :database_name, :tag_name, :value, :value_text, :data_type, :quality, :quality_label, :source, CAST(:created_utc AS timestamptz))
                            ON CONFLICT(tenant_id, gateway_id, local_id) DO NOTHING
                            """
                        ),
                        hist_payload,
                    )
                if logs_payload:
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."app_logs"
                            (local_id, tenant_id, ts_utc, level, category, message, gateway_id, gateway_name, device_name, database_name, created_utc)
                            VALUES
                            (:local_id, :tenant_id, CAST(:ts_utc AS timestamptz), :level, :category, :message, :gateway_id, :gateway_name, :device_name, :database_name, CAST(:created_utc AS timestamptz))
                            ON CONFLICT(tenant_id, gateway_id, local_id) DO NOTHING
                            """
                        ),
                        logs_payload,
                    )

            self._set_data_sync_state(last_data_sync_utc=run_utc, last_data_error="")
            return {
                "ok": True,
                "actor": actor,
                "run_utc": run_utc,
                "from_utc": from_txt,
                "to_utc": to_txt,
                "hist_rows": len(hist_rows),
                "log_rows": len(log_rows),
                "truncated": bool(len(hist_rows) >= lim or len(log_rows) >= lim),
            }
        except Exception as exc:
            self._set_data_sync_state(last_data_error=f"Manual sync failed: {exc}")
            return {"ok": False, "message": f"Manual sync failed: {exc}"}
        finally:
            try:
                engine.dispose()
            except Exception:
                pass

    def reset_all_data_and_config(self, actor: str = "manual", clear_cloud_data: bool = True) -> Dict[str, Any]:
        now = self._utc_now()
        cloud_result: Dict[str, Any] = {"attempted": False, "ok": True, "message": ""}
        if clear_cloud_data:
            cloud = self._get_cloud_database_target()
            if cloud:
                cloud_result["attempted"] = True
                try:
                    from sqlalchemy import create_engine, text  # type: ignore

                    schema = str(cloud.get("schema") or "public")
                    url = self._build_pg_sqlalchemy_url(
                        str(cloud.get("host") or ""),
                        int(cloud.get("port") or 5432),
                        str(cloud.get("database") or "postgres"),
                        str(cloud.get("username") or ""),
                        str(cloud.get("password") or ""),
                    )
                    connect_args = {
                        "sslmode": "require" if cloud.get("tls", True) else "disable",
                        "connect_timeout": max(1, int(os.environ.get("TRUSTNODE_CLOUD_DB_CONNECT_TIMEOUT_SECONDS", "6") or "6")),
                        "prepare_threshold": None,
                        "options": os.environ.get(
                            "TRUSTNODE_CLOUD_DB_OPTIONS",
                            "-c lock_timeout=1200ms -c statement_timeout=4500ms",
                        ),
                    }
                    engine = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
                    try:
                        with engine.begin() as conn:
                            for table_name in (
                                "live_latest",
                                "historian_readings",
                                "plc_readings",
                                "app_logs",
                                "config_audit",
                                "config_documents",
                                "sync_outbox",
                                "sync_targets",
                            ):
                                try:
                                    conn.execute(text(f'DELETE FROM "{schema}"."{table_name}"'))
                                except Exception:
                                    pass
                    finally:
                        try:
                            engine.dispose()
                        except Exception:
                            pass
                except Exception as exc:
                    cloud_result["ok"] = False
                    cloud_result["message"] = str(exc)

        with self._lock:
            with self._connect() as conn:
                for table_name in (
                    "historian_readings",
                    "app_logs",
                    "historian_agg_minute",
                    "historian_agg_hour",
                    "historian_agg_day",
                    "sync_outbox",
                    "config_audit",
                    "retention_runs",
                ):
                    try:
                        conn.execute(f"DELETE FROM {table_name}")
                    except Exception:
                        pass
                try:
                    conn.execute("DELETE FROM config_documents")
                except Exception:
                    pass
                conn.execute(
                    """
                    INSERT INTO data_sync_state
                    (id, last_historian_id, last_log_id, last_data_sync_utc, last_data_error, total_historian_synced, total_logs_synced, updated_utc)
                    VALUES(1, 0, 0, ?, '', 0, 0, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      last_historian_id = 0,
                      last_log_id = 0,
                      last_data_sync_utc = excluded.last_data_sync_utc,
                      last_data_error = '',
                      total_historian_synced = 0,
                      total_logs_synced = 0,
                      updated_utc = excluded.updated_utc
                    """,
                    (now, now),
                )

        # Re-seed required docs/default local DB after wipe.
        self._ensure_required_config_domains()
        self._ensure_default_database_configuration()
        self._backfill_outbox_for_existing_domains()

        return {
            "ok": bool(cloud_result.get("ok", True)),
            "actor": actor,
            "run_utc": now,
            "cloud": cloud_result,
            "message": "Reset completed. Local data/config cleared and defaults re-seeded.",
        }

    def get_inspector_snapshot(self, preview_limit: int = 10) -> Dict[str, Any]:
        """The Database Overview's picture of the store: one walk at a time.

        2026-12-07, from a customer edge with 95M readings: this counted every
        table with COUNT(*) for every caller - the overview page, /sync/status
        every few seconds, the sync health probe - with nothing stopping four
        of them walking the historian at once. The page showed 0 B and
        /sync/status answered after 40 minutes. Measured on a 15M-row store:
        COUNT(*) 1.7 s, one MIN/MAX statement 3.0 s; the id seeks 0.00 s.

        Now the figures are built once, kept for INSPECTOR_CACHE_TTL_S, and a
        caller who arrives while another is measuring gets the last answer
        instead of starting a second walk. Only the first caller ever waits.
        """
        lim = max(1, min(int(preview_limit or 10), 100))

        def _fresh() -> Dict[str, Any] | None:
            c = self._inspector_cache
            v = c.get("value")
            if (v is not None and int(c.get("lim") or 0) >= lim
                    and (time.monotonic() - float(c.get("at") or 0.0)) < INSPECTOR_CACHE_TTL_S):
                return dict(v, tenant_id=self._current_tenant_id())
            return None

        hit = _fresh()
        if hit is not None:
            return hit
        if not self._inspector_lock.acquire(timeout=0.0):
            if self._inspector_cache.get("value") is not None:
                return dict(self._inspector_cache["value"], tenant_id=self._current_tenant_id())
            # 2026-12-08, from a customer log: before the FIRST snapshot
            # exists there is no last answer to give, and every caller waited
            # here for the whole first walk - /sync/status answered after
            # 5,541 s, holding a browser socket each. A caller waits a moment
            # for the walk in progress and then says "measuring" instead.
            if not self._inspector_lock.acquire(timeout=INSPECTOR_WAIT_S):
                return self._inspector_measuring()
        try:
            hit = _fresh()
            if hit is not None:
                return hit
            value = self._build_inspector_snapshot(lim)
            self._inspector_cache = {"at": time.monotonic(), "value": value, "lim": lim}
            return dict(value)
        finally:
            self._inspector_lock.release()

    def _inspector_measuring(self) -> Dict[str, Any]:
        """The snapshot's shape with nothing measured yet. Every consumer reads
        its sections with defaults, so a backlog shows as 0 and the Database
        Overview keeps what it has until the first walk finishes."""
        return {
            "measuring": True,
            "tenant_id": self._current_tenant_id(),
            "db_path": self._db_path,
            "db_exists": os.path.exists(self._db_path),
            "db_size_bytes": 0,
            "db_main_size_bytes": 0,
            "db_files": [],
            "disk_total_bytes": 0,
            "disk_free_bytes": 0,
            "disk_used_pct": None,
            "table_count": 0,
            "tables": [],
            "config_domains_preview": [],
            "sync_outbox_status": {},
            "data_sync": {},
            "cloud_target": None,
            "sync_target": {},
        }

    @staticmethod
    def _inspector_rows(conn: sqlite3.Connection, table: str) -> tuple[int | None, bool]:
        """(rows, approximate) for one table, without walking a big one.

        A rowid table's highest rowid is one seek. Below
        INSPECTOR_EXACT_COUNT_MAX_ID the table is small enough to count
        exactly; above it the rowid span stands in (it over-counts only by
        rows a prune has removed). A table with no rowid is counted under a
        time budget and reported as unknown when that runs out.
        """
        try:
            hi = conn.execute(f'SELECT MAX(rowid) FROM "{table}"').fetchone()[0]
        except sqlite3.Error:
            hi = None                                   # WITHOUT ROWID
        if hi is not None and int(hi) > INSPECTOR_EXACT_COUNT_MAX_ID:
            lo = conn.execute(f'SELECT MIN(rowid) FROM "{table}"').fetchone()[0]
            return (int(hi) - int(lo) + 1 if lo is not None else 0), True
        deadline = time.monotonic() + INSPECTOR_COUNT_BUDGET_S
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 20000)
        try:
            return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]), False
        except sqlite3.OperationalError:
            return None, True                           # interrupted: too big to count here
        finally:
            conn.set_progress_handler(None, 0)

    def _build_inspector_snapshot(self, lim: int) -> Dict[str, Any]:
        tenant_id = self._current_tenant_id()
        db_exists = os.path.exists(self._db_path)
        # 2026-12-07, reported: "the database overview page is not showing
        # the real size of the local databases". It reported the main file
        # alone. Measured on a dev install: 836 MB shown, 3,130 MB on disk -
        # the collection telemetry file (2,261 MB) and the write-ahead logs
        # were not counted. Every file the local databases keep is listed,
        # and the size is their sum. (Same telemetry path rule as the
        # retention usage view: beside the store.)
        telemetry_path = os.path.join(os.path.dirname(self._db_path), "trustnode_telemetry.db")
        db_files: list[Dict[str, Any]] = []
        for label, path in (
            ("App store (configuration, history, logs, reports)", self._db_path),
            ("App store - write-ahead log", self._db_path + "-wal"),
            ("App store - shared memory", self._db_path + "-shm"),
            ("Configuration (settings, users, licence, templates)", _cfg_store.config_db_path(self._db_path)),
            ("Configuration - write-ahead log", _cfg_store.config_db_path(self._db_path) + "-wal"),
            ("Collection telemetry", telemetry_path),
            ("Collection telemetry - write-ahead log", telemetry_path + "-wal"),
            ("Collection telemetry - shared memory", telemetry_path + "-shm"),
        ):
            try:
                db_files.append({"label": label, "path": path,
                                 "size_bytes": int(os.path.getsize(path))})
            except OSError:
                pass                      # not there (a WAL after a clean close)
        db_main_size = os.path.getsize(self._db_path) if db_exists else 0
        db_size = sum(f["size_bytes"] for f in db_files) or db_main_size
        tables: list[Dict[str, Any]] = []
        domains: list[Dict[str, Any]] = []
        outbox_status: Dict[str, int] = {"pending": 0, "failed": 0, "sent": 0, "other": 0}
        sync_target: Dict[str, Any] | None = None
        data_sync: Dict[str, Any] = {
            "last_historian_id": 0,
            "last_log_id": 0,
            "last_data_sync_utc": "",
            "last_data_error": "",
            "total_historian_synced": 0,
            "total_logs_synced": 0,
            "local_historian_rows": 0,
            "local_log_rows": 0,
            "historian_backlog": 0,
            "logs_backlog": 0,
        }

        # 2026-11-03: a READ. It used to take the store's global lock, so it waited behind every write - and a write waits up to 10 s for SQLite. Reads run on the read-only handle and never wait for a writer (WAL).
        with self._connect_readonly() as conn:
            table_rows = conn.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type='table' AND name NOT LIKE 'sqlite_%'
                ORDER BY name
                """
            ).fetchall()
            # The configuration file's tables are listed too (2026-12-08).
            try:
                table_rows = list(table_rows) + conn.execute(
                    "SELECT name FROM cfg.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                    "ORDER BY name").fetchall()
            except Exception:
                pass
            for r in table_rows:
                table_name = str(r["name"])
                try:
                    row_count, approximate = self._inspector_rows(conn, table_name)
                except Exception:
                    row_count, approximate = -1, False
                entry: Dict[str, Any] = {"name": table_name, "rows": row_count}
                if approximate:
                    entry["rows_estimated"] = True
                tables.append(entry)
                if table_name == "historian_readings":
                    data_sync["local_historian_rows"] = max(0, row_count or 0)
                if table_name == "app_logs":
                    data_sync["local_log_rows"] = max(0, row_count or 0)

            domain_rows = conn.execute(
                """
                SELECT domain, version, updated_utc
                FROM config_documents
                ORDER BY updated_utc DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
            for r in domain_rows:
                domains.append(
                    {
                        "domain": str(r["domain"] or ""),
                        "version": int(r["version"] or 0),
                        "updated_utc": str(r["updated_utc"] or ""),
                    }
                )

            status_rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM sync_outbox GROUP BY status"
            ).fetchall()
            for r in status_rows:
                status = str(r["status"] or "").lower()
                count = int(r["c"] or 0)
                if status in outbox_status:
                    outbox_status[status] = count
                else:
                    outbox_status["other"] += count

            sync_row = conn.execute(
                """
                SELECT id, name, target_type, enabled, last_sync_utc, last_error, updated_utc, config_json
                FROM sync_targets
                WHERE id = 'auto_cloud_config'
                """
            ).fetchone()
            if sync_row:
                cfg_raw = str(sync_row["config_json"] or "{}")
                try:
                    cfg = json.loads(cfg_raw)
                except Exception:
                    cfg = {}
                sync_target = {
                    "id": str(sync_row["id"] or ""),
                    "name": str(sync_row["name"] or ""),
                    "target_type": str(sync_row["target_type"] or ""),
                    "enabled": bool(sync_row["enabled"]),
                    "last_sync_utc": str(sync_row["last_sync_utc"] or ""),
                    "last_error": str(sync_row["last_error"] or ""),
                    "updated_utc": str(sync_row["updated_utc"] or ""),
                    "config": cfg,
                }
            ds_row = conn.execute(
                """
                SELECT last_historian_id, last_log_id, last_data_sync_utc, last_data_error, total_historian_synced, total_logs_synced
                FROM data_sync_state
                WHERE id = 1
                """
            ).fetchone()
            if ds_row:
                data_sync.update(
                    {
                        "last_historian_id": int(ds_row["last_historian_id"] or 0),
                        "last_log_id": int(ds_row["last_log_id"] or 0),
                        "last_data_sync_utc": str(ds_row["last_data_sync_utc"] or ""),
                        "last_data_error": str(ds_row["last_data_error"] or ""),
                        "total_historian_synced": int(ds_row["total_historian_synced"] or 0),
                        "total_logs_synced": int(ds_row["total_logs_synced"] or 0),
                    }
                )
            # Backlog must compare apples to apples: data_sync_state stores
            # the LAST AUTO-INCREMENT id we pushed, not a row count. After
            # retention deletes old rows, COUNT(*) drops below that id and
            # the old formula went negative, getting clamped to 0 — which
            # was the "backlog always 0" the operator saw. Use MAX(id)
            # (the current high-water-mark on the table) instead. Cheap:
            # SQLite reads it via the PK index in O(log N).
            max_hist_id = 0
            max_log_id = 0
            try:
                row_max = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM historian_readings").fetchone()
                max_hist_id = int(row_max["m"] if row_max else 0)
            except Exception:
                max_hist_id = 0
            try:
                row_max_l = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM app_logs").fetchone()
                max_log_id = int(row_max_l["m"] if row_max_l else 0)
            except Exception:
                max_log_id = 0
            data_sync["max_historian_id"] = max_hist_id
            data_sync["max_log_id"] = max_log_id
            data_sync["historian_backlog"] = max(0, max_hist_id - int(data_sync["last_historian_id"]))
            data_sync["logs_backlog"] = max(0, max_log_id - int(data_sync["last_log_id"]))

        cloud = self._get_cloud_database_target()
        if cloud:
            cloud = {
                "id": cloud.get("id"),
                "name": cloud.get("name"),
                "engine": cloud.get("engine"),
                "host": cloud.get("host"),
                "port": cloud.get("port"),
                "database": cloud.get("database"),
                "schema": cloud.get("schema"),
                "tls": cloud.get("tls"),
            }

        # Real disk figures for the Database Overview: the page used to derive
        # "usage" from a hard-coded 300 MB baseline, so every install showed
        # "High 100%" regardless of the actual free space (2026-08-22).
        disk_total = disk_free = 0
        try:
            import shutil as _shutil
            _usage = _shutil.disk_usage(os.path.dirname(self._db_path) or ".")
            disk_total, disk_free = int(_usage.total), int(_usage.free)
        except Exception:
            pass

        return {
            "tenant_id": tenant_id,
            "db_path": self._db_path,
            "db_exists": db_exists,
            "db_size_bytes": int(db_size),
            "db_main_size_bytes": int(db_main_size),
            "db_files": db_files,
            "disk_total_bytes": disk_total,
            "disk_free_bytes": disk_free,
            "disk_used_pct": (round((disk_total - disk_free) / disk_total * 100, 1)
                              if disk_total else None),
            "table_count": len(tables),
            "tables": tables,
            "config_domains_preview": domains,
            "sync_outbox_status": outbox_status,
            "data_sync": data_sync,
            "cloud_target": cloud,
            "sync_target": sync_target,
        }

    def get_domain_fast(self, domain: str) -> Any:
        """One config domain, read WITHOUT the global lock or a full bootstrap.

        2026-08-26: the Power page came up empty for minutes after a restart.
        The manager loaded its configuration through get_bootstrap(), which
        builds EVERY domain (and can take a cloud path), behind the same
        app_store lock that deferred outbox init, cloud sync and the retention
        scheduler all contend for at boot. The meters were in the database the
        whole time; nothing could read them.

        A settings domain is one row. Read it on a private read-only connection
        with a short busy timeout so start-up contention cannot delay it, and
        so this can never block a writer.

        Returns the decoded payload, or None when the domain does not exist or
        cannot be read - the caller must treat None as "unknown", never as
        "empty" (see config_wipe_on_failed_read).
        """
        name = str(domain or "").strip()
        if not name:
            return None
        try:
            conn = self._connect_readonly()
        except Exception:
            return None
        try:
            row = conn.execute(
                "SELECT payload_json FROM config_documents WHERE domain = ?",
                (name,),
            ).fetchone()
        except Exception:
            return None
        finally:
            try:
                conn.close()
            except Exception:
                pass
        if not row or row["payload_json"] is None:
            return None
        try:
            return json.loads(str(row["payload_json"] or "null"))
        except Exception:
            return None

    def site_scope_key(self) -> str:
        """`tenant|customer|edge` - the scope SITE-level domains are saved under.

        Delegates to routers.app_store.shared_edge_scope_key(), which is THE
        implementation of this key and is already used to overlay the shared
        domains. Reproducing the rule here looked simpler and was wrong: a
        fresh edge with no customer is saved under `default|-|edge-...`, and a
        second copy of the logic that treated a missing customer as "no scope"
        read the wrong document. One rule, one place.

        Imported lazily - the router imports this service, so a module-level
        import would be circular.
        """
        try:
            from app.routers.app_store import shared_edge_scope_key
            return str(shared_edge_scope_key() or "")
        except Exception:
            return ""

    def get_domain_scoped_fast(self, domain: str) -> Any:
        """One domain from the SCOPED store, off the global lock.

        2026-09-03: the power meter loaded its configuration with
        get_domain_fast(), which reads `config_documents` - the LEGACY
        unscoped table. The UI saves to `config_documents_scoped`. The two
        happened to agree for months, so nothing looked wrong; then the
        operator's export sinks were written to the scoped document alone and
        the running meter carried on with a copy from the previous evening.

        Scoped first, unscoped only when this edge has no scoped document at
        all (a fresh install, or a config written before scoping existed).
        Returns None for "unknown" - never treat that as "empty" (see
        config_wipe_on_failed_read).
        """
        name = str(domain or "").strip()
        if not name:
            return None
        scope_key = self.site_scope_key()
        if scope_key:
            conn = None
            try:
                conn = self._connect_readonly()
                row = conn.execute(
                    "SELECT payload_json FROM config_documents_scoped "
                    "WHERE scope_key = ? AND domain = ?",
                    (scope_key, name),
                ).fetchone()
                if row and row["payload_json"] is not None:
                    return json.loads(str(row["payload_json"] or "null"))
            except Exception:
                pass
            finally:
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
            # SCOPE IS NOT OPTIONAL. This edge HAS an identity, so it must
            # never be served the unscoped document as if it were its own:
            # one SQLite can hold rows for several customers and edges (a
            # re-activated install has both), and handing back the unscoped
            # copy would leak another customer's configuration into this one.
            #
            # A miss here goes through the VETTED fallback instead - the same
            # ordered candidate list get_bootstrap_scoped uses for configs
            # written under an older scope shape. It costs a full bootstrap,
            # which is why it is only on the miss path and never per cycle.
            try:
                scoped = self.get_bootstrap_scoped(scope_key, prefer_cloud_reads=False) or {}
                if isinstance(scoped, dict) and name in scoped:
                    return scoped.get(name)
            except Exception:
                pass
            return None
        # No identity yet: saves go to the unscoped store too, so reading it is
        # consistent rather than a cross-scope read.
        return self.get_domain_fast(name)

    def get_domain_for_scope_fast(self, scope_key: str, domain: str) -> Any:
        """One domain for an EXPLICIT scope, off the global lock.

        2026-10-02: saving a config ran three separate
        get_bootstrap_scoped_or_shout() calls - the blank guard, the
        omitted-key preserver and the secret restorer - and each reads EVERY
        domain and takes the global lock. On a 5 GB store under 41 writes/s
        that queued behind the historian writer, so PUT /api/app-store/domain
        passed the UI's 20 s timeout and every page showed "Database
        connections could not be saved".

        Reads the one document, read-only, so it cannot wait on the writer.
        Returns None for "unknown" - never treat that as "empty"; the caller
        falls back to the vetted path.
        """
        key = str(scope_key or "").strip()
        name = str(domain or "").strip()
        if not key or not name:
            return None
        conn = None
        try:
            conn = self._connect_readonly()
            row = conn.execute(
                "SELECT payload_json FROM config_documents_scoped "
                "WHERE scope_key = ? AND domain = ?",
                (key, name),
            ).fetchone()
            if row and row["payload_json"] is not None:
                return json.loads(str(row["payload_json"] or "null"))
        except Exception:
            return None
        finally:
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
        return None

    def upsert_domain(self, domain: str, payload: Any, actor: str = "system") -> Dict[str, Any]:
        now = self._utc_now()
        domain_name = str(domain or "").strip()
        payload_to_store = payload
        if domain_name == "users_access":
            payload_to_store = self._normalize_users_access_payload(payload)
        # 2026-11-03: bounded - see _bounded_write. Twenty routes write through here.
        with self._bounded_write("the save of %r" % domain_name) as conn:
            prev = conn.execute(
                "SELECT version, payload_json, updated_utc FROM config_documents WHERE domain = ?",
                (domain,),
            ).fetchone()
            old_version = int(prev["version"]) if prev else 0
            prev_payload_obj: Any = None
            if prev and prev["payload_json"] is not None:
                try:
                    prev_payload_obj = json.loads(str(prev["payload_json"] or "null"))
                except Exception:
                    prev_payload_obj = None
            if domain_name == "database_configurations":
                prev_payload: Any = prev_payload_obj if isinstance(prev_payload_obj, list) else []
                payload_to_store = self._normalize_database_configurations_payload(payload_to_store, prev_payload)
            elif domain_name == "app_settings":
                payload_to_store = self._normalize_app_settings_payload(payload_to_store, prev_payload_obj)
                self._app_settings_cache = None      # readers see this save at once
            elif domain_name in {
                "metadata",
                "devices",
                "gateway_configurations",
                "database_configurations",
                "power_management_config",
            }:
                payload_to_store = self._strip_runtime_fields_for_config_sync(payload_to_store)
            if domain_name == "gateway_configurations":
                # Same stabiliser as scoped path: re-create at same plc_ip
                # keeps the previous gateway id so widgets/alarms/triggers
                # don't go blank.
                try:
                    payload_to_store = self._stabilise_gateway_ids_by_plc_ip(
                        new_payload=payload_to_store,
                        prev_payload=prev_payload_obj,
                    )
                except Exception:
                    pass
            payload_json = self._canonical_json(payload_to_store)
            prev_payload_json = ""
            if prev:
                prev_raw = str(prev["payload_json"] or "")
                try:
                    prev_payload_json = self._canonical_json(json.loads(prev_raw))
                except Exception:
                    prev_payload_json = prev_raw
            # No-op write: avoid audit/outbox churn when payload is unchanged.
            if prev and prev_payload_json == payload_json:
                # Still fire the cloud mirror even on no-op — same
                # reason as the scoped path above. Older edges saved
                # configs to the unscoped table before the mirror
                # existed; once they upgrade, every save is a no-op
                # and nothing reaches Lite. Synthesize a scope_key
                # from app_settings so the mirror lands in a row
                # Lite can actually read.
                if domain in (
                    "dashboard_configurations",
                    "alarms_setup",
                    "triggers_limits",
                    "gateway_configurations",
                    "devices",
                    "power_management_config",
                ):
                    try:
                        settings_row = conn.execute(
                            "SELECT payload_json FROM config_documents WHERE domain='app_settings'"
                        ).fetchone()
                        settings = {}
                        if settings_row and settings_row["payload_json"]:
                            settings = json.loads(str(settings_row["payload_json"] or "{}")) or {}
                        edge_profile = settings.get("edge_profile") if isinstance(settings.get("edge_profile"), dict) else {}
                        edge_id = (
                            str(edge_profile.get("edge_id") or "").strip().lower()
                            or str(settings.get("edge_id") or "").strip().lower()
                            or str(getattr(self, "_local_edge_id", "") or "").strip().lower()
                        )
                        tenant_id = str(settings.get("tenant_id") or "default").strip().lower() or "default"
                        customer_id = (
                            str(edge_profile.get("linked_customer_id") or "").strip().lower()
                            or str(settings.get("customer_id") or "").strip().lower()
                            or "-"
                        )
                        if edge_id:
                            synthetic_scope = f"{tenant_id}|{customer_id}|{edge_id}"
                            self._mirror_config_doc_to_cloud(
                                domain,
                                tenant_id=tenant_id,
                                scope_key=synthetic_scope,
                                payload_json=str(prev["payload_json"] or "null"),
                                version=int(old_version),
                                updated_utc=str(prev["updated_utc"] or now),
                            )
                    except Exception:
                        pass
                return {
                    "domain": domain,
                    "tenant_id": self._current_tenant_id(),
                    "version": old_version,
                    "updated_utc": str(prev["updated_utc"] or now),
                    "unchanged": True,
                }
            new_version = old_version + 1
            conn.execute(
                """
                INSERT INTO config_documents(domain, payload_json, version, updated_utc)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(domain) DO UPDATE SET
                  payload_json = excluded.payload_json,
                  version = excluded.version,
                  updated_utc = excluded.updated_utc
                """,
                (domain, payload_json, new_version, now),
            )
            conn.execute(
                """
                INSERT INTO config_audit(domain, actor, old_version, new_version, changed_utc)
                VALUES(?, ?, ?, ?, ?)
                """,
                (domain, actor, old_version if old_version > 0 else None, new_version, now),
            )
            if not self._disable_config_push:
                pending_row = conn.execute(
                    """
                    SELECT id
                    FROM sync_outbox
                    WHERE domain = ? AND status IN ('pending', 'failed')
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (domain,),
                ).fetchone()
                if pending_row:
                    conn.execute(
                        """
                        UPDATE sync_outbox
                        SET payload_json = ?, status = 'pending', retries = 0, last_error = NULL, updated_utc = ?
                        WHERE id = ?
                        """,
                        (payload_json, now, int(pending_row["id"])),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO sync_outbox(domain, entity_key, payload_json, status, retries, last_error, created_utc, updated_utc)
                        VALUES(?, ?, ?, 'pending', 0, NULL, ?, ?)
                        """,
                        (domain, domain, payload_json, now, now),
                    )
        self._sync_wakeup_event.set()
        if domain == "database_configurations":
            self._invalidate_cloud_target_cache()
            # Reflect the new config into sync_targets immediately so the
            # sync worker doesn't have to wait up to 10s for the periodic
            # reconcile to pick it up.
            try:
                self._reconcile_sync_targets_with_config()
            except Exception:
                pass
        if domain in (
            "dashboard_configurations",
            "alarms_setup",
            "triggers_limits",
            "gateway_configurations",
            "devices",
        ):
            self._mirror_config_doc_to_cloud(
                domain,
                tenant_id=self._current_tenant_id(),
                scope_key="",
                payload_json=payload_json,
                version=new_version,
                updated_utc=now,
            )
        # Operator 2026-06-17 (M5): mirror EVERY config domain into the
        # customer DB when database_mode=customer_sql, so the LAN Lite
        # and any fresh-edge re-install can re-hydrate from there.
        try:
            self._mirror_config_doc_to_customer_db(
                domain=domain,
                scope_key="",
                payload_json=payload_json,
                version=new_version,
                updated_utc=now,
                actor=actor,
            )
        except Exception:
            pass
        return {"domain": domain, "tenant_id": self._current_tenant_id(), "version": new_version, "updated_utc": now}

    def carry_forward_scope_configs(
        self,
        *,
        tenant_id: str,
        customer_id: str,
        new_edge_id: str,
        actor: str = "system:edge_reactivation_carry_forward",
    ) -> Dict[str, Any]:
        """When an edge re-activates with a new edge_id under the SAME
        (tenant, customer), copy any per-domain scoped configs from the
        previous edge_id(s) into the new scope.

        Strict safety rules (per operator 2026-06-29):
          * Only copy across scope_keys whose tenant AND customer match
            EXACTLY the new edge's identity. Cross-tenant or
            cross-customer rows are NEVER touched (other customer's
            config must never leak into this edge).
          * Skip any domain that the new scope ALREADY has with
            non-empty data (operator may have configured it intentionally).
          * Copy the MOST RECENTLY updated peer row when more than one
            old edge_id has data for the same domain.
          * Idempotent. Re-running is a no-op once the new scope is
            populated.
          * Best-effort. Failures never block activation.

        Returns a summary dict {ok, copied: [domain, ...], skipped: [...],
        peers_considered: int} for audit/logging.
        """
        out: Dict[str, Any] = {"ok": True, "copied": [], "skipped": [], "peers_considered": 0}
        tid = str(tenant_id or "").strip()
        cid = str(customer_id or "").strip()
        eid_new = str(new_edge_id or "").strip()
        if not tid or not cid or not eid_new:
            out["ok"] = False
            out["reason"] = "missing_identity"
            return out
        new_scope_prefix = f"{tid}|{cid}|{eid_new}"
        now = self._utc_now()
        try:
            with self._lock:
                with self._connect() as conn:
                    # Find every scoped row for THIS (tenant, customer).
                    # We accept both 3-segment (tenant|customer|edge) and
                    # 4-segment (tenant|customer|edge|user) shapes. The
                    # legacy `tenant|-|edge*` shape is also accepted only
                    # when the customer matches the active customer's
                    # cross-tenant fallback identity ('-' wildcard).
                    rows = conn.execute(
                        """
                        SELECT scope_key, domain, payload_json, version, updated_utc
                        FROM config_documents_scoped
                        WHERE domain != 'metadata'
                          AND (scope_key LIKE ? OR scope_key LIKE ?)
                        ORDER BY updated_utc DESC
                        """,
                        (f"{tid}|{cid}|%", f"{tid}|-|%"),
                    ).fetchall()
                    # Group by (domain, edge_part). Skip rows that belong
                    # to the new_edge_id itself — they are the destination,
                    # not a source.
                    peers_by_domain: Dict[str, list] = {}
                    new_scope_state: Dict[str, Any] = {}
                    for r in rows:
                        sk = str(r["scope_key"] or "")
                        dom = str(r["domain"] or "")
                        parts = sk.split("|")
                        if len(parts) < 3:
                            continue
                        sk_edge = parts[2]
                        try:
                            payload_obj = json.loads(str(r["payload_json"] or "null"))
                        except Exception:
                            payload_obj = None
                        if sk_edge == eid_new:
                            # Track the new scope's current state per domain
                            # to decide whether copy is needed.
                            if dom not in new_scope_state or new_scope_state[dom] in (None, [], {}):
                                new_scope_state[dom] = payload_obj
                            continue
                        peers_by_domain.setdefault(dom, []).append({
                            "scope_key": sk,
                            "payload_json": str(r["payload_json"] or "null"),
                            "payload_obj": payload_obj,
                            "updated_utc": str(r["updated_utc"] or ""),
                        })
                    out["peers_considered"] = sum(len(v) for v in peers_by_domain.values())
                    if not peers_by_domain:
                        return out
                    # For each domain present on a peer scope but missing
                    # or empty on the new scope, copy the most-recent peer
                    # payload forward.
                    for dom, peers in peers_by_domain.items():
                        new_val = new_scope_state.get(dom)
                        new_is_empty = (
                            new_val is None
                            or new_val == []
                            or new_val == {}
                        )
                        if not new_is_empty:
                            out["skipped"].append(dom)
                            continue
                        # peers already sorted DESC by updated_utc.
                        source = peers[0]
                        # Get current version on the new scope (if any) so
                        # the audit log + version bump are correct.
                        cur_row = conn.execute(
                            "SELECT version FROM config_documents_scoped WHERE scope_key=? AND domain=?",
                            (new_scope_prefix, dom),
                        ).fetchone()
                        prev_v = int(cur_row["version"]) if cur_row else 0
                        new_v = prev_v + 1
                        try:
                            conn.execute(
                                """
                                INSERT INTO config_documents_scoped
                                    (scope_key, domain, payload_json, version, updated_utc)
                                VALUES(?, ?, ?, ?, ?)
                                ON CONFLICT(scope_key, domain) DO UPDATE SET
                                    payload_json = excluded.payload_json,
                                    version      = excluded.version,
                                    updated_utc  = excluded.updated_utc
                                """,
                                (new_scope_prefix, dom, source["payload_json"], new_v, now),
                            )
                            try:
                                conn.execute(
                                    "INSERT INTO config_audit(domain, actor, old_version, new_version, changed_utc) VALUES(?, ?, ?, ?, ?)",
                                    (dom, f"{actor}:from={source['scope_key']}", prev_v, new_v, now),
                                )
                            except Exception:
                                pass
                            out["copied"].append(dom)
                        except Exception as exc:
                            out["skipped"].append(f"{dom} (write failed: {type(exc).__name__})")
                    conn.commit()
        except Exception as exc:
            out["ok"] = False
            out["reason"] = f"{type(exc).__name__}: {exc}"
        return out


    # ------------------------------------------------------------------ guard
    #: Config documents that are LISTS of configured things. A write that drops
    #: several of them at once is destructive and is refused - see
    #: _refuse_bulk_removal.
    _LIST_CONFIG_DOMAINS = ("gateway_configurations", "devices",
                            "database_configurations")

    @staticmethod
    def _config_ids(payload: Any) -> set:
        """The ids in a list-shaped config document."""
        out = set()
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict):
                    ident = str(item.get("id") or item.get("gateway_id") or "").strip()
                    if ident:
                        out.add(ident)
        return out

    def _refuse_bulk_removal(self, domain: str, previous: Any, incoming: Any) -> None:
        """Raise when a write would drop two or more configured items.

        The 2026-08-30 incident: a save replaced a two-gateway document with a
        single new gateway, destroying a PLC that had 49 tags. Nothing was
        empty, so the blank-write guard never fired.

        One removal is an ordinary delete. Two or more in a single write is a
        page that did not know what it was overwriting.
        """
        if domain not in self._LIST_CONFIG_DOMAINS:
            return
        before = self._config_ids(previous)
        after = self._config_ids(incoming)
        if len(before) < 2:
            return                      # nothing worth protecting yet
        removed = before - after
        if after and not (before & after):
            # Not one id in common. An edit keeps the id it opened and an
            # addition sends the existing entries back with it, so a fully
            # disjoint list means the writer never saw what was stored. This
            # is the 2026-08-30 shape: [PLC, IFM] -> [something-else].
            raise ValueError(
                "refusing to save %s: none of the %d incoming item(s) match the "
                "%d already stored (%s). A page that has not loaded your "
                "configuration cannot replace it. Reload and try again - "
                "nothing has been changed."
                % (domain, len(after), len(before), ", ".join(sorted(before))[:160])
            )
        if len(removed) < 2:
            return                      # a normal one-at-a-time delete
        raise ValueError(
            "refusing to save %s: it would remove %d configured item(s) (%s) "
            "in one write. Deleting one at a time is allowed; losing several "
            "at once is what a partially-loaded page does. Reload the page and "
            "try again - nothing has been changed."
            % (domain, len(removed), ", ".join(sorted(removed))[:160])
        )

    #: Computed scope key -> the scope key that actually holds this install's
    #: configuration. Resolved once per process; see canonical_scope_key.
    _canonical_scope_cache: dict[str, str] | None = None

    def canonical_scope_key(self, scope_key: str) -> str:
        """The scope this install's configuration really lives under.

        The tenant segment is not stable across runs (JWT tenant_id vs
        get_current_tenant(), and the break-glass login has neither), so the
        same edge can compute `default|cust|edge` today and
        `tenant-cust|cust|edge` tomorrow. Writing to one while reading the
        other is why deleted devices came back.

        If the computed key already holds documents it is returned untouched.
        Otherwise, a sibling with the SAME (customer, edge) and any tenant is
        adopted - the newest one, if several exist. With no sibling (a genuine
        fresh install) the computed key stands.

        Read-only: nothing is moved, copied or rewritten.
        """
        skey = str(scope_key or "").strip()
        if not skey:
            return skey
        if self._canonical_scope_cache is None:
            self._canonical_scope_cache = {}
        cached = self._canonical_scope_cache.get(skey)
        if cached is not None:
            return cached

        resolved = skey
        try:
            parts = skey.split("|")
            # 3 segments = shared-edge scope, 4 = per-user scope.
            if len(parts) in (3, 4) and parts[1] and parts[2]:
                customer, edge = parts[1], parts[2]
                tail = "|" + parts[3] if len(parts) == 4 else ""
                with self._connect() as conn:
                    mine = conn.execute(
                        "SELECT COUNT(*) AS n FROM config_documents_scoped "
                        "WHERE scope_key = ?", (skey,)).fetchone()
                    # 2026-10-30: adoption used to happen ONLY when our own
                    # key was empty, so once BOTH forms held documents the
                    # split was permanent and fed itself. Measured on the
                    # operator's store - one edge, one customer, two homes:
                    #
                    #   tenant-cust-11e164d2|cust-11e164d2|edge-7e86b73f66|admin  (23 keys)
                    #   tenant-cust-11e164d2|-|edge-7e86b73f66|admin             (18 keys)
                    #
                    # The second was written LAST, at 19:46:14, during a LAN
                    # login - a moment when the bootstrap identity read came
                    # back without the customer. _build_scope_key degrades to
                    # `-` when that happens, the `-` key already had rows, so
                    # canonicalisation returned it untouched and the session
                    # ran on the wrong document.
                    #
                    # `-` is a MISSING value, not an identity. An edge belongs
                    # to exactly one customer, so a document filed under a
                    # known customer for this edge is always the better answer
                    # than one filed under "we did not know yet" - whether or
                    # not the placeholder has rows. A key that DOES name a
                    # customer keeps the old strict rule and never adopts
                    # another customer's document.
                    if customer == "-":
                        sibs = conn.execute(
                            "SELECT scope_key, COUNT(*) AS n, MAX(updated_utc) AS last "
                            "FROM config_documents_scoped "
                            "WHERE scope_key LIKE ? AND scope_key != ? "
                            "GROUP BY scope_key ORDER BY last DESC",
                            ("%|%|" + edge + tail, skey)).fetchall()
                        named = [
                            r for r in sibs
                            if str(r["scope_key"] or "").count("|") == skey.count("|")
                            and len(str(r["scope_key"] or "").split("|")) > 1
                            and str(r["scope_key"]).split("|")[1] not in ("", "-")
                            and int(r["n"] or 0) > 0
                        ]
                        if named:
                            resolved = str(named[0]["scope_key"])
                            print("[trustnode][config] scope %r names no customer; "
                                  "using %r instead (same edge, %d document(s)). "
                                  "The placeholder rows are left on disk."
                                  % (skey, resolved, int(named[0]["n"] or 0)), flush=True)
                            self._canonical_scope_cache[skey] = resolved
                            return resolved
                    if not mine or int(mine["n"] or 0) == 0:
                        # 2026-10-30: the CUSTOMER segment moves too, not just
                        # the tenant. Measured on the operator's store, the
                        # same edge holds documents under
                        #   tenant-cust-e5916328|cust-e5916328|edge-74d903ffcd
                        # and
                        #   tenant-cust-e5916328|-|edge-74d903ffcd
                        # because customer_id resolves from the bootstrap and
                        # is sometimes not known yet. With customer pinned in
                        # the LIKE, neither key could ever adopt the other, so
                        # one login wrote one document while another read the
                        # second - "when I change from one user to another the
                        # dashboards are lost or get messy", and a restart
                        # could land on the empty side.
                        #
                        # When OUR customer segment is the placeholder we do
                        # not know the customer, so any sibling on this EDGE
                        # is the same install - an edge belongs to exactly one
                        # customer. When we DO know it, the old strict rule
                        # stands: a known customer never adopts another's.
                        # Which siblings may this key adopt, in order of
                        # preference. Each is a LIKE over the SAME edge id,
                        # which is what makes it this install and not
                        # somebody else's.
                        if customer == "-":
                            # We do not know the customer, so any sibling on
                            # this edge is us - an edge has exactly one.
                            patterns = ["%|%|" + edge + tail]
                        else:
                            patterns = [
                                # Same customer, any tenant: the tenant
                                # segment moves between logins.
                                "%|" + customer + "|" + edge + tail,
                                # 2026-10-30, the NEW-INSTALL case. Before an
                                # edge is activated it has no tenant and no
                                # customer, so its configuration is written
                                # under `default|-|edge-x`. Activation gives
                                # it both and the key becomes
                                # `tenant-A|cust-B|edge-x` - and everything
                                # the customer set up during commissioning
                                # became invisible at that moment.
                                #
                                # Adopting the placeholder form of THIS edge
                                # is adopting our own earlier life, not
                                # another customer's data: `-` means nobody
                                # had claimed it yet. A sibling carrying a
                                # DIFFERENT known customer is never matched
                                # by either pattern.
                                "%|-|" + edge + tail,
                            ]
                        rows = []
                        for like in patterns:
                            rows = conn.execute(
                                "SELECT scope_key, COUNT(*) AS n, MAX(updated_utc) AS last "
                                "FROM config_documents_scoped "
                                "WHERE scope_key LIKE ? AND scope_key != ? "
                                "GROUP BY scope_key ORDER BY last DESC", (like, skey)).fetchall()
                            if rows:
                                break
                        for r in rows:
                            cand = str(r["scope_key"] or "")
                            # Same shape only: a 3-segment scope must not adopt
                            # a 4-segment (per-user) document or vice versa.
                            if cand.count("|") == skey.count("|") and int(r["n"] or 0) > 0:
                                resolved = cand
                                print("[trustnode][config] scope %r is empty; adopting %r "
                                      "(same edge%s, %d document(s))"
                                      % (skey, cand,
                                         "" if customer == "-" else " and customer",
                                         int(r["n"] or 0)), flush=True)
                                break
        except Exception:
            resolved = skey
        self._canonical_scope_cache[skey] = resolved
        return resolved

    def get_scoped_domain_payload(self, scope_key: str, domain: str) -> Any:
        """The payload currently stored for this exact (scope, domain), or None.

        None means "nothing stored or could not read" - deliberately
        indistinguishable, because both mean the caller must not draw
        conclusions from it.
        """
        skey = str(scope_key or "").strip()
        dom = str(domain or "").strip()
        if not skey or not dom:
            return None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT payload_json FROM config_documents_scoped "
                    "WHERE scope_key = ? AND domain = ?", (skey, dom)).fetchone()
            if not row:
                return None
            return json.loads(row["payload_json"])
        except Exception:
            return None

    def get_scoped_domain_version(self, scope_key: str, domain: str) -> int:
        """The version currently stored for this exact (scope, domain).

        This is the number a client must echo back to prove it is editing what
        is actually saved. 0 means nothing is stored yet, which a first write
        legitimately matches.
        """
        skey = str(scope_key or "").strip()
        dom = str(domain or "").strip()
        if not skey or not dom:
            return 0
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT version FROM config_documents_scoped "
                    "WHERE scope_key = ? AND domain = ?", (skey, dom)).fetchone()
                return int(row["version"]) if row else 0
        except Exception:
            # Unknown is NOT zero: returning 0 here would let a stale client
            # look current. Signal "cannot tell" with -1 so the caller skips
            # the check rather than approving on bad information.
            return -1

    def upsert_domain_scoped(self, scope_key: str, domain: str, payload: Any, actor: str = "system", *, allow_replace: bool = False) -> Dict[str, Any]:
        skey = str(scope_key or "").strip()
        if not skey:
            return self.upsert_domain(domain, payload, actor=actor)
        now = self._utc_now()
        domain_name = str(domain or "").strip()
        payload_to_store = payload
        if domain_name == "users_access":
            payload_to_store = self._normalize_users_access_payload(payload)
        if domain_name in {
            "metadata",
            "devices",
            "gateway_configurations",
            "database_configurations",
            "power_management_config",
        }:
            payload_to_store = self._strip_runtime_fields_for_config_sync(payload_to_store)
        # app_settings on the scoped path is also partial-patched from the UI
        # (e.g. Edge Identity saves only { edge_profile }). Merge with the
        # previous scoped doc so activation fields — customer_id, license_id,
        # edge_linked — survive unrelated saves. Without this the 3-segment
        # scope key collapses back to 'tenant|-|edge' on reopen and cloud
        # mirror writes drop out of the Lite customer view.
        if domain_name == "app_settings":
            try:
                prev_for_merge = self._load_previous_scoped_payload(skey, domain_name)
            except Exception:
                prev_for_merge = None
            payload_to_store = self._normalize_app_settings_payload(payload_to_store, prev_for_merge)
        # Stabilise gateway ids across re-create. If the operator deletes a
        # gateway and re-adds one at the same plc_ip + gateway_type, reuse
        # the old id so dashboards/widgets that reference it keep working
        # instead of going blank.
        if domain_name == "gateway_configurations":
            try:
                prev_payload_for_stab = self._load_previous_scoped_payload(skey, domain_name)
                payload_to_store = self._stabilise_gateway_ids_by_plc_ip(
                    new_payload=payload_to_store,
                    prev_payload=prev_payload_for_stab,
                )
            except Exception:
                pass

        # No destructive-write heuristics here any more. Whether a write is
        # legitimate is decided by the CALLER matching the stored version
        # (see get_scoped_domain_version and the router's base_version check):
        # a client editing current state may make any change, including
        # deleting everything. Guessing from the shape of the payload produced
        # false refusals - "Refused to clear 1 saved item(s)" when an operator
        # deliberately deleted their devices - and false confidence, because
        # the 2026-08-30 loss removed only ONE gateway and passed every count.
        # `allow_replace` is kept in the signature for callers that still pass
        # it; it is now a no-op.
        payload_json = self._canonical_json(payload_to_store)
        # 2026-11-03: bounded - see _bounded_write. Twenty routes write through here.
        with self._bounded_write("the save of %r" % domain_name) as conn:
            prev = conn.execute(
                "SELECT version, payload_json, updated_utc FROM config_documents_scoped WHERE scope_key = ? AND domain = ?",
                (skey, domain_name),
            ).fetchone()
            old_version = int(prev["version"]) if prev else 0
            prev_payload_json = ""
            if prev:
                prev_raw = str(prev["payload_json"] or "")
                try:
                    prev_payload_json = self._canonical_json(json.loads(prev_raw))
                except Exception:
                    prev_payload_json = prev_raw
            if prev and prev_payload_json == payload_json:
                # No-op local write — BUT we still need to fire the
                # cloud mirror for Lite-visible domains. Older edges
                # saved dashboards locally before the mirror code
                # existed; once they upgraded, every save was a no-op
                # and the dashboard never reached cloud because the
                # mirror was wired AFTER this early-return. The mirror
                # is itself idempotent (versioned UPSERT), so firing
                # it here is safe and finally lets historical edges
                # backfill on the next operator save.
                if domain_name in (
                    "dashboard_configurations",
                    "alarms_setup",
                    "triggers_limits",
                    "gateway_configurations",
                    "devices",
                ):
                    try:
                        tenant_from_scope = (skey.split("|") or ["default"])[0] or "default"
                        self._mirror_config_doc_to_cloud(
                            domain_name,
                            tenant_id=tenant_from_scope,
                            scope_key=skey,
                            payload_json=str(prev["payload_json"] or "null"),
                            version=int(old_version),
                            updated_utc=str(prev["updated_utc"] or now),
                        )
                    except Exception:
                        pass
                return {
                    "domain": domain_name,
                    "scope_key": skey,
                    "tenant_id": self._current_tenant_id(),
                    "version": old_version,
                    "updated_utc": str(prev["updated_utc"] or now),
                    "unchanged": True,
                }
            new_version = old_version + 1
            conn.execute(
                """
                INSERT INTO config_documents_scoped(scope_key, domain, payload_json, version, updated_utc)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, domain) DO UPDATE SET
                  payload_json = excluded.payload_json,
                  version = excluded.version,
                  updated_utc = excluded.updated_utc
                """,
                (skey, domain_name, payload_json, new_version, now),
            )
            conn.execute(
                """
                INSERT INTO config_audit(domain, actor, old_version, new_version, changed_utc)
                VALUES(?, ?, ?, ?, ?)
                """,
                (f"{domain_name}#{skey}", actor, old_version if old_version > 0 else None, new_version, now),
            )
        if domain_name == "database_configurations":
            self._invalidate_cloud_target_cache()
            try:
                self._reconcile_sync_targets_with_config()
            except Exception:
                pass
        if domain_name == "app_settings":
            # Runtime-control flags live on the user-scoped app_settings doc
            # (because the UI saves there), but the background sync worker
            # reads from the unscoped doc. Without mirroring, the user can
            # tick "Auto Sync" in the UI and the worker never sees it.
            #
            # Mirror only the small set of flags the worker actually reads;
            # leave UI-only preferences (theme, palette, ui-source) alone.
            try:
                self._mirror_runtime_flags_to_unscoped_app_settings(payload_to_store)
            except Exception:
                pass
        if domain_name in (
            "dashboard_configurations",
            "alarms_setup",
            "triggers_limits",
            # 2026-06-10: extend mirror to the operational config domains
            # so Lite can label widgets with the gateway's friendly name,
            # show device metadata, and the portal can review what's
            # actually deployed at each edge. The historian view already
            # needs gateway_id → gateway_name resolution and was falling
            # back to the raw id when the local edge moved offline.
            "gateway_configurations",
            "devices",
        ):
            # scope_key shape on the edge is 'tenant|-|edge_id|user'; the
            # leading segment is the tenant. RLS in Supabase uses tenant_id,
            # so we propagate it. The scope_key is preserved as-is so the
            # Lite app can pick the right row for the signed-in user.
            tenant_from_scope = (skey.split("|") or ["default"])[0] or "default"
            self._mirror_config_doc_to_cloud(
                domain_name,
                tenant_id=tenant_from_scope,
                scope_key=skey,
                payload_json=payload_json,
                version=new_version,
                updated_utc=now,
            )
        try:
            self._mirror_config_doc_to_customer_db(
                domain=domain_name,
                scope_key=skey,
                payload_json=payload_json,
                version=new_version,
                updated_utc=now,
                actor=actor,
            )
        except Exception:
            pass
        return {
            "domain": domain_name,
            "scope_key": skey,
            "tenant_id": self._current_tenant_id(),
            "version": new_version,
            "updated_utc": now,
        }

    def save_bootstrap(self, data: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        versions: Dict[str, Any] = {}
        for domain, payload in data.items():
            if not isinstance(domain, str) or not domain.strip():
                continue
            versions[domain] = self.upsert_domain(domain.strip(), payload, actor=actor)
        return versions

    def save_bootstrap_scoped(self, scope_key: str, data: Dict[str, Any], actor: str = "system") -> Dict[str, Any]:
        skey = str(scope_key or "").strip()
        if not skey:
            return self.save_bootstrap(data=data, actor=actor)
        versions: Dict[str, Any] = {}
        for domain, payload in data.items():
            if not isinstance(domain, str) or not domain.strip():
                continue
            versions[domain] = self.upsert_domain_scoped(skey, domain.strip(), payload, actor=actor)
        return versions

    def append_historian_rows(self, rows: list[dict[str, Any]]) -> int:
        now = self._utc_now()
        tenant_id = self._current_tenant_id()
        safe_rows = []
        pending_live_rows: list[dict[str, Any]] = []
        for r in rows or []:
            row_tenant = normalize_tenant_id(str(r.get("tenant_id") or tenant_id))
            ts_utc = str(r.get("ts_utc") or r.get("ts") or now)
            gateway_id = str(r.get("gateway_id") or "")
            gateway_name = str(r.get("gateway_name") or "")
            device_name = str(r.get("device_name") or "")
            plc_ip = str(r.get("plc_ip") or "")
            database_name = str(r.get("database_name") or "")
            tag_name = str(r.get("tag_name") or r.get("tag") or "")
            value = float(r.get("value")) if r.get("value") is not None else None
            value_text_raw = r.get("value_text")
            value_text = str(value_text_raw) if value_text_raw is not None and value_text_raw != "" else None
            data_type = str(r.get("data_type") or "") or None
            quality = int(r.get("quality")) if r.get("quality") is not None else None
            quality_label = str(r.get("quality_label") or "")
            source = str(r.get("source") or "")
            safe_rows.append(
                (
                    row_tenant,
                    ts_utc,
                    gateway_id,
                    gateway_name,
                    device_name,
                    plc_ip,
                    database_name,
                    tag_name,
                    value,
                    value_text,
                    data_type,
                    quality,
                    quality_label,
                    source,
                    now,
                )
            )
            if gateway_id and tag_name:
                pending_live_rows.append(
                    {
                        "tenant_id": row_tenant,
                        "gateway_id": gateway_id,
                        "tag_name": tag_name,
                        "ts_utc": ts_utc,
                        "source": source,
                        "gateway_name": gateway_name,
                        "device_name": device_name,
                        "plc_ip": plc_ip,
                        "database_name": database_name,
                        "value": value,
                        "value_text": value_text,
                        "quality": quality,
                        "quality_label": quality_label,
                        "updated_utc": now,
                    }
                )
        if not safe_rows:
            return 0
        max_local_id = 0
        # Single _hist_lock scope for BOTH the DB write and the live-latest cache
        # update, so a reader can never see the committed row without the cache
        # (the old double-acquire left a stale-cache window) and we pay one lock
        # round-trip per cycle instead of two.
        with self._hist_lock:
            with self._connect() as conn:
                conn.executemany(
                    """
                    INSERT INTO historian_readings
                    (tenant_id, ts_utc, gateway_id, gateway_name, device_name, plc_ip, database_name, tag_name, value, value_text, data_type, quality, quality_label, source, created_utc)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    safe_rows,
                )
                try:
                    row = conn.execute("SELECT last_insert_rowid() AS id").fetchone()
                    max_local_id = int(row["id"] or 0) if row else 0
                except Exception:
                    max_local_id = 0
            if pending_live_rows:
                with self._live_cache_lock:
                    for row in pending_live_rows:
                        key = (
                            normalize_tenant_id(str(row.get("tenant_id") or tenant_id)),
                            str(row.get("gateway_id") or ""),
                            str(row.get("tag_name") or ""),
                        )
                        if key[1] and key[2]:
                            self._local_live_latest_cache[key] = dict(row)
        if pending_live_rows:
            self._enqueue_live_fast_pending(pending_live_rows, max_local_id=max_local_id)
        self._sync_wakeup_event.set()
        self._live_sync_wakeup_event.set()
        return len(safe_rows)

    #: A repeating failure is written at most once per this many seconds.
    #: Override with TRUSTNODE_LOG_REPEAT_WINDOW_S.
    _LOG_REPEAT_WINDOW_S = 60.0

    def _log_repeat_window(self) -> float:
        try:
            v = float(os.environ.get("TRUSTNODE_LOG_REPEAT_WINDOW_S", "")
                      or self._LOG_REPEAT_WINDOW_S)
        except ValueError:
            return float(self._LOG_REPEAT_WINDOW_S)
        return max(0.0, v)

    def _throttle_log_rows(self, safe_rows: list[tuple]) -> list[tuple]:
        """Keep the first of a repeating message, then one summary a minute.

        2026-10-08: app_logs held 1,589,193 rows on the operator's machine.
        One message - "Power meter EM1 read failed: Unable to connect" - was
        written every second for days (3,600 rows an hour, 35% of the whole
        table), and a four-day Supabase outage in September added 1,027,988
        copies of "Data sync failed: connection failed". The operator sees
        this as "multiple messages with problems with database connection or
        gateways"; the store sees it as gigabytes of identical text that
        then has to be compacted.

        A failure that repeats every second is ONE fault, not 3,600 events
        an hour. The first occurrence is written immediately - nothing is
        hidden - and while it keeps repeating a single line per window
        carries the count, so the Logs page says "still failing, 3,600 times
        since 09:00" instead of burying everything else.

        Keyed on what makes a message the SAME fault: level, category,
        message text and the device it came from.
        """
        window = self._log_repeat_window()
        if window <= 0:
            return safe_rows
        import time as _time
        now_mono = _time.monotonic()
        out: list[tuple] = []
        with self._log_repeat_lock:
            for row in safe_rows:
                level, category, message, gw = row[2], row[3], row[4], row[5]
                # Only failures repeat like this; info is low-volume and a
                # suppressed info line would be a surprise.
                if str(level).lower() not in ("warning", "warn", "error"):
                    out.append(row)
                    continue
                key = (level, category, message, gw)
                state = self._log_repeat.get(key)
                if state is None or (now_mono - state["at"]) >= window:
                    suppressed = int(state["n"]) if state else 0
                    if suppressed:
                        row = list(row)
                        row[4] = ("%s  [repeated %d more time(s) in the previous "
                                  "%.0fs]" % (message, suppressed, window))
                        row = tuple(row)
                    self._log_repeat[key] = {"at": now_mono, "n": 0}
                    out.append(row)
                else:
                    state["n"] = int(state["n"]) + 1
            # The map is keyed by message text, so a flood of DISTINCT
            # messages must not become a leak of its own.
            if len(self._log_repeat) > 2000:
                cutoff = now_mono - (window * 10)
                for k in [k for k, v in self._log_repeat.items()
                          if v["at"] < cutoff]:
                    self._log_repeat.pop(k, None)
        return out

    def append_log_rows(self, rows: list[dict[str, Any]]) -> int:
        now = self._utc_now()
        tenant_id = self._current_tenant_id()
        safe_rows = []
        for r in rows or []:
            row_tenant = normalize_tenant_id(str(r.get("tenant_id") or tenant_id))
            safe_rows.append(
                (
                    row_tenant,
                    str(r.get("ts") or r.get("ts_utc") or now),
                    str(r.get("level") or "info"),
                    str(r.get("category") or "system"),
                    str(r.get("message") or ""),
                    str(r.get("gateway_id") or ""),
                    str(r.get("gateway_name") or ""),
                    str(r.get("device_name") or ""),
                    str(r.get("database_name") or ""),
                    now,
                )
            )
        safe_rows = self._throttle_log_rows(safe_rows)
        if not safe_rows:
            return 0
        # 2026-11-03: a log line never queues behind a wedged writer. This
        # used to wait for the global lock without limit and then up to 10 s
        # for SQLite - and it runs on the way OUT of every slow request and
        # every failed save, so a held writer turned each refusal into a 20 s
        # stall of its own. Now: two seconds for the lock, two for SQLite,
        # and past that the line is dropped and said so on stdout (which the
        # desktop shell keeps in backend.log).
        if not self._lock.acquire(timeout=2.0):
            print("[trustnode][logs] dropped %d log row(s): the store's writer has been held "
                  "for more than 2 s (see [trustnode][lock-watchdog])" % len(safe_rows), flush=True)
            return 0
        try:
            conn = self._connect()
            try:
                conn.execute("PRAGMA busy_timeout=2000")
            except Exception:
                pass
            try:
                with conn:
                    conn.executemany(
                        """
                        INSERT INTO app_logs
                        (tenant_id, ts_utc, level, category, message, gateway_id, gateway_name, device_name, database_name, created_utc)
                        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        safe_rows,
                    )
            except sqlite3.OperationalError as exc:
                low = str(exc).lower()
                if "locked" in low or "busy" in low:
                    print("[trustnode][logs] dropped %d log row(s): SQLite's write lock was held for "
                          "more than 2 s (see [trustnode][lock-watchdog])" % len(safe_rows), flush=True)
                    return 0
                raise
            finally:
                try:
                    conn.execute("PRAGMA busy_timeout=10000")
                except Exception:
                    pass
        finally:
            self._lock.release()
        self._sync_wakeup_event.set()
        return len(safe_rows)

    # -----------------------------------------------------------------------
    # Tenant aliases (Data Continuity, operator 2026-06-19)
    # -----------------------------------------------------------------------
    # The chart / live / log read paths historically filtered
    # `WHERE tenant_id = :tenant`. After an edge is re-activated to a new
    # company, app_settings.tenant_id changes and the operator silently
    # loses visibility of prior historian rows. Rewriting tenant_id on
    # those rows would compromise the audit trail; instead we widen the
    # read clause to `tenant_id IN (primary, ...aliases)` and let the
    # operator opt in to bridging from the Data Continuity page.
    #
    # The helpers below are read-side; writes never use them, so new
    # collection cycles always go in under the CURRENT tenant_id.

    def list_tenant_aliases(self, primary_tenant_id: str, include_archived: bool = False) -> list[dict[str, Any]]:
        """Return alias rows for one primary tenant. UI uses this on the
        Data Continuity page; the read path uses _tenant_alias_ids."""
        primary = normalize_tenant_id(str(primary_tenant_id or "").strip() or self._current_tenant_id())
        out: list[dict[str, Any]] = []
        try:
            with self._connect() as conn:
                if include_archived:
                    rows = conn.execute(
                        "SELECT primary_tenant_id, alias_tenant_id, reason, created_utc, created_by_user, archived "
                        "FROM tenant_aliases WHERE primary_tenant_id = ? ORDER BY created_utc DESC",
                        (primary,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT primary_tenant_id, alias_tenant_id, reason, created_utc, created_by_user, archived "
                        "FROM tenant_aliases WHERE primary_tenant_id = ? AND archived = 0 ORDER BY created_utc DESC",
                        (primary,),
                    ).fetchall()
                for r in rows:
                    out.append(dict(r))
        except Exception:
            pass
        return out

    def _tenant_alias_ids(self, primary_tenant_id: str) -> list[str]:
        """Active alias tenant_ids for the given primary, or [] on error.
        Hot path — called on every historian read — so this stays small."""
        primary = normalize_tenant_id(str(primary_tenant_id or ""))
        if not primary:
            return []
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT alias_tenant_id FROM tenant_aliases "
                    "WHERE primary_tenant_id = ? AND archived = 0",
                    (primary,),
                ).fetchall()
                return [str(r[0]) for r in rows if r and r[0]]
        except Exception:
            return []

    @staticmethod
    def _utc_text_to_ms(norm: str) -> int | None:
        """'YYYY-MM-DD HH:MM:SS.fff' (what _normalize_utc_filter emits) -> epoch ms."""
        if not norm:
            return None
        try:
            return int(datetime.strptime(norm, "%Y-%m-%d %H:%M:%S.%f")
                       .replace(tzinfo=timezone.utc).timestamp() * 1000)
        except Exception:
            return None

    @staticmethod
    def _ms_to_utc_text(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    def _rollup_window_stats(
        self,
        conn: sqlite3.Connection,
        tenant_clause: str,
        tenant_params: dict[str, Any],
        gateway_id: str,
        tag: str,
        from_txt: str,
        to_txt: str,
    ) -> dict[str, dict[str, Any]] | None:
        """{tag: {n, sum, min, max}} over [from, to], exact, mostly from the rollup.

        2026-11-02. A KPI or pie aggregated RAW readings for its whole window
        - 0.28 s per cell at 2M rows and seconds at a customer collecting
        8.5M rows a day, per cell, queued behind the collection writer. The
        retention engine already keeps n/sum/min/max per minute in
        historian_rollup, exact by construction. So: whole minute buckets
        inside the window come from the rollup (an index seek), and only the
        two edges - the partial first minute, and the tail the rollup has not
        reached yet - are read raw. The partition is exact: a bucket covers
        [bucket, bucket+60s) and the raw edges are [from, lo) and [hi, to].

        Returns None when the rollup cannot serve it (no watermark yet, a
        window under three minutes, a gateway given by name rather than id),
        and the caller runs its original raw query.
        """
        from_ms = self._utc_text_to_ms(from_txt)
        if from_ms is None:
            return None
        to_ms = self._utc_text_to_ms(to_txt) if to_txt else int(time.time() * 1000)
        if to_ms is None or to_ms - from_ms < 180_000:
            return None
        gw = str(gateway_id or "").strip()
        if gw and not gw.lower().startswith("gw-"):
            return None
        try:
            st = conn.execute(
                "SELECT materialized_to_ms FROM historian_retention_state "
                "WHERE target_id='local' AND tier_key='r60' AND tenant_id='*'"
            ).fetchone()
        except Exception:
            return None
        if not st or st[0] is None:
            return None
        lo = -(-from_ms // 60000) * 60000                      # first whole minute >= from
        hi = min((to_ms // 60000) * 60000, int(st[0]))         # buckets end before hi
        if hi <= lo:
            return None
        where = f"WHERE resolution_s = 60 AND {tenant_clause} AND bucket_ms >= :lo AND bucket_ms < :hi"
        params: dict[str, Any] = {**tenant_params, "lo": lo, "hi": hi}
        if gw:
            where += " AND gateway_id = :gw"
            params["gw"] = gw
        if tag:
            where += " AND tag_name = :tag"
            params["tag"] = tag
        out: dict[str, dict[str, Any]] = {}
        for r in conn.execute(
                f"SELECT tag_name, SUM(n) AS n, SUM(sum_v) AS s, MIN(min_v) AS mn, MAX(max_v) AS mx "
                f"FROM historian_rollup {where} GROUP BY tag_name", params):
            out[str(r["tag_name"] or "")] = {"n": int(r["n"] or 0), "sum": float(r["s"] or 0.0),
                                             "min": r["mn"], "max": r["mx"]}
        # The two raw edges, same filters, same text compare as the raw path.
        raw_where = f"WHERE {tenant_clause}"
        raw_params: dict[str, Any] = dict(tenant_params)
        if gw:
            raw_where += " AND gateway_id = :gw"
            raw_params["gw"] = gw
        if tag:
            raw_where += " AND tag_name = :tag"
            raw_params["tag"] = tag
        edges = [(" AND ts_utc >= :a AND ts_utc < :b", {"a": from_txt, "b": self._ms_to_utc_text(lo)})]
        tail_to = " AND ts_utc <= :b" if to_txt else ""
        edges.append((" AND ts_utc >= :a" + tail_to, {"a": self._ms_to_utc_text(hi), "b": to_txt}))
        for clause, ep in edges:
            for r in conn.execute(
                    f"SELECT tag_name, COUNT(value) AS n, SUM(value) AS s, MIN(value) AS mn, MAX(value) AS mx "
                    f"FROM historian_readings {raw_where}{clause} GROUP BY tag_name",
                    {**raw_params, **{k: v for k, v in ep.items() if v}}):
                t = str(r["tag_name"] or "")
                n = int(r["n"] or 0)
                if not n:
                    continue
                cur = out.setdefault(t, {"n": 0, "sum": 0.0, "min": None, "max": None})
                cur["n"] += n
                cur["sum"] += float(r["s"] or 0.0)
                cur["min"] = r["mn"] if cur["min"] is None else min(cur["min"], r["mn"])
                cur["max"] = r["mx"] if cur["max"] is None else max(cur["max"], r["mx"])
        return out

    def _tenant_filter_clause(self, column: str = "tenant_id") -> tuple[str, dict[str, Any]]:
        """Return (sql_fragment, params) for `column IN (primary, ...aliases)`.

        Single-tenant installs (no aliases configured — i.e. 99% of the
        time) collapse to `column = :tenant` so we don't disturb the
        composite indexes. Only when the operator has bridged tenants
        does the IN list expand."""
        primary = self._current_tenant_id()
        aliases = self._tenant_alias_ids(primary)
        if not aliases:
            return f"{column} = :tenant", {"tenant": primary}
        all_ids = [primary, *aliases]
        # Named placeholders — avoid positional/?, this is mixed with other
        # named params elsewhere in the queries.
        named = {f"tnt_{i}": tid for i, tid in enumerate(all_ids)}
        placeholders = ", ".join(f":{k}" for k in named.keys())
        return f"{column} IN ({placeholders})", named

    def upsert_tenant_alias(
        self,
        primary_tenant_id: str,
        alias_tenant_id: str,
        reason: str = "",
        actor: str = "",
        archived: bool = False,
    ) -> dict[str, Any]:
        """Operator chose to bridge / archive an alias. Persisted in one row."""
        primary = normalize_tenant_id(str(primary_tenant_id or ""))
        alias = normalize_tenant_id(str(alias_tenant_id or ""))
        if not primary or not alias or primary == alias:
            return {"ok": False, "error": "invalid_tenant_ids"}
        now = self._utc_now()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO tenant_aliases(primary_tenant_id, alias_tenant_id, reason, created_utc, created_by_user, archived)
                    VALUES(?, ?, ?, ?, ?, ?)
                    ON CONFLICT(primary_tenant_id, alias_tenant_id) DO UPDATE SET
                      reason = excluded.reason,
                      archived = excluded.archived,
                      created_by_user = COALESCE(NULLIF(excluded.created_by_user,''), tenant_aliases.created_by_user)
                    """,
                    (primary, alias, str(reason or ""), now, str(actor or ""), 1 if archived else 0),
                )
        return {"ok": True, "primary_tenant_id": primary, "alias_tenant_id": alias, "archived": bool(archived)}

    def delete_tenant_alias(self, primary_tenant_id: str, alias_tenant_id: str) -> dict[str, Any]:
        """Hard-remove an alias. Reverts visibility instantly. Idempotent."""
        primary = normalize_tenant_id(str(primary_tenant_id or ""))
        alias = normalize_tenant_id(str(alias_tenant_id or ""))
        if not primary or not alias:
            return {"ok": False, "error": "invalid_tenant_ids"}
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM tenant_aliases WHERE primary_tenant_id = ? AND alias_tenant_id = ?",
                    (primary, alias),
                )
        return {"ok": True}

    #: Cached tenant inventory: (monotonic_stamp, rows). The query behind it
    #: is a FULL historian scan - 17 s on a live install in 2026-08 - so it is
    #: computed at most once per _TENANT_INVENTORY_TTL_S and never on a path a
    #: user is waiting on. See peek_historian_tenant_inventory.
    _TENANT_INVENTORY_TTL_S = 900.0
    #: Do not scan during start-up. The scan is 17 s on a 16 M-row historian,
    #: and start-up is when every other connection is being opened: a bootstrap
    #: issued while it ran measured 20.57 s against 0.16 s once it finished.
    _TENANT_INVENTORY_BOOT_QUIET_S = 240.0
    _tenant_inventory_cache: tuple[float, list[dict[str, Any]]] | None = None
    _tenant_inventory_refreshing = False

    def peek_historian_tenant_inventory(self) -> list[dict[str, Any]]:
        """The inventory if it is already known, else [] - never blocking.

        Used by the bootstrap path. A missing or stale entry schedules a
        background refresh, so the Data Continuity banner appears a moment
        after start-up instead of delaying it by a full historian scan.
        """
        import threading
        import time as _time

        cached = self._tenant_inventory_cache
        fresh = bool(cached and (_time.monotonic() - cached[0]) < self._TENANT_INVENTORY_TTL_S)
        # How long has the PROCESS been up - not the machine.
        booting = (_time.monotonic() - _MODULE_LOAD_MONO) < self._TENANT_INVENTORY_BOOT_QUIET_S
        if not fresh and not booting and not self._tenant_inventory_refreshing:
            self._tenant_inventory_refreshing = True

            def _refresh() -> None:
                try:
                    self.list_historian_tenant_inventory()
                except Exception:
                    pass
                finally:
                    self._tenant_inventory_refreshing = False

            try:
                threading.Thread(target=_refresh, name="tenant-inventory",
                                 daemon=True).start()
            except Exception:
                self._tenant_inventory_refreshing = False
        # Serve a stale answer rather than none: an out-of-date row count is
        # still a useful banner, and the refresh is already on its way.
        return list(cached[1]) if cached else []

    def list_historian_tenant_inventory(self) -> list[dict[str, Any]]:
        """Per-tenant row count + ts range across the LOCAL historian.
        Used by /api/app-store/tenants/inventory and the Data Continuity
        page. NOT tenant-scoped — explicitly returns every tenant_id.

        This is a full scan of historian_readings. Callers that a user is
        waiting on must use peek_historian_tenant_inventory() instead.
        """
        import time as _time
        out: list[dict[str, Any]] = []
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT tenant_id,
                           COUNT(*) AS row_count,
                           MIN(ts_utc) AS min_ts,
                           MAX(ts_utc) AS max_ts
                    FROM historian_readings
                    GROUP BY tenant_id
                    ORDER BY row_count DESC
                    """
                ).fetchall()
                for r in rows:
                    out.append({
                        "tenant_id": str(r["tenant_id"] or ""),
                        "row_count": int(r["row_count"] or 0),
                        "min_ts": str(r["min_ts"] or ""),
                        "max_ts": str(r["max_ts"] or ""),
                    })
            self._tenant_inventory_cache = (_time.monotonic(), list(out))
        except Exception:
            pass
        return out

    # ------------------------------------------------------------------
    # Read routing helpers (2026-06-23, canonical-customer-DB architecture)
    # ------------------------------------------------------------------
    def _fetch_historian_from_target(
        self,
        target: dict[str, Any],
        limit: int,
        *,
        gateway: str = "",
        device: str = "",
        tag: str = "",
        from_utc: str = "",
        to_utc: str = "",
        offset: int = 0,
        source: str = "",
    ) -> list[dict[str, Any]]:
        """Query the canonical historian_readings table on an arbitrary
        Postgres target (cloud OR customer LAN DB). Mirrors the schema
        the mirror writer creates. Returns [] on any error and records
        a failure for the circuit breaker."""
        try:
            from sqlalchemy import text  # type: ignore
        except Exception:
            return []
        schema = str(target.get("schema") or "public")
        lim = max(1, min(int(limit or 1000), 50000))
        off = max(0, int(offset or 0))
        tenant_id = self._current_tenant_id()
        params: dict[str, Any] = {"tenant": tenant_id, "lim": lim, "off": off}
        filters_sql = ""
        gtxt = str(gateway or "").strip()
        dtxt = str(device or "").strip()
        ttxt = str(tag or "").strip()
        from_txt = self._normalize_utc_filter(from_utc)
        to_txt = self._normalize_utc_filter(to_utc)
        if gtxt:
            filters_sql += " AND (COALESCE(gateway_name,'') = :gateway OR COALESCE(gateway_id,'') = :gateway)"
            params["gateway"] = gtxt
        if dtxt:
            filters_sql += " AND LOWER(COALESCE(device_name,'')) LIKE LOWER(:device_like)"
            params["device_like"] = f"%{dtxt}%"
        if ttxt:
            filters_sql += " AND LOWER(COALESCE(tag_name,'')) LIKE LOWER(:tag_like)"
            params["tag_like"] = f"%{ttxt}%"
        if from_txt:
            filters_sql += " AND ts_utc >= :from_utc"
            params["from_utc"] = from_txt
        if to_txt:
            filters_sql += " AND ts_utc <= :to_utc"
            params["to_utc"] = to_txt
        source_txt = str(source or "").strip()
        if source_txt:
            source_values = [s.strip() for s in source_txt.split(",") if s.strip()]
            if source_values:
                placeholders = []
                for idx, sv in enumerate(source_values):
                    key = f"src{idx}"
                    placeholders.append(f":{key}")
                    params[key] = sv
                filters_sql += f" AND source IN ({', '.join(placeholders)})"
        try:
            engine, _ = self._get_or_create_cloud_engine(target, schema)
            with engine.begin() as conn:
                rs = conn.execute(
                    text(
                        f"""
                        SELECT local_id, tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                               tag_name, value, value_text, quality, quality_label
                        FROM "{schema}"."historian_readings"
                        WHERE tenant_id = :tenant{filters_sql}
                        ORDER BY ts_utc DESC
                        LIMIT :lim OFFSET :off
                        """
                    ),
                    params,
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rs:
                out.append({
                    "id": int(r[0] or 0),
                    "ts": str(r[2] or ""),
                    "tenant_id": str(r[1] or tenant_id),
                    "source": r[3] or "",
                    "gateway_id": r[4] or "",
                    "gateway_name": r[5] or "",
                    "device_name": r[6] or "",
                    "plc_ip": r[7] or "",
                    "database_name": r[8] or "",
                    "tag_name": r[9] or "",
                    "value": r[10],
                    "value_text": r[11],
                    "quality": r[12],
                    "quality_label": r[13] or "",
                    "_origin": "customer_db",
                })
            self._record_customer_read_success()
            return out
        except Exception as exc:
            self._record_customer_read_failure(exc)
            return []

    def _fetch_sqlite_spill_rows(
        self,
        last_pushed_id: int,
        *,
        gateway: str = "",
        device: str = "",
        tag: str = "",
        from_utc: str = "",
        to_utc: str = "",
        source: str = "",
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        """Return rows that exist locally but have not yet been pushed to
        the customer DB. Used to union with customer-DB query results so
        the user sees data as live as the edge has it."""
        tenant_clause, tenant_params = self._tenant_filter_clause("tenant_id")
        where = f"WHERE {tenant_clause} AND id > :last_pushed_id"
        params: dict[str, Any] = {**tenant_params, "last_pushed_id": int(last_pushed_id or 0), "lim": max(1, min(int(limit or 5000), 50000))}
        gtxt = str(gateway or "").strip()
        dtxt = str(device or "").strip()
        ttxt = str(tag or "").strip()
        from_txt = self._normalize_utc_filter(from_utc)
        to_txt = self._normalize_utc_filter(to_utc)
        if gtxt:
            if gtxt.lower().startswith("gw-"):
                where += " AND gateway_id = :gateway"
            else:
                where += " AND (COALESCE(gateway_name,'') = :gateway OR COALESCE(gateway_id,'') = :gateway)"
            params["gateway"] = gtxt
        if dtxt:
            where += " AND LOWER(COALESCE(device_name,'')) LIKE LOWER(:device_like)"
            params["device_like"] = f"%{dtxt}%"
        if ttxt:
            where += " AND LOWER(COALESCE(tag_name,'')) LIKE LOWER(:tag_like)"
            params["tag_like"] = f"%{ttxt}%"
        if from_txt:
            where += " AND ts_utc >= :from_utc"
            params["from_utc"] = from_txt
        if to_txt:
            where += " AND ts_utc <= :to_utc"
            params["to_utc"] = to_txt
        source_txt = str(source or "").strip()
        if source_txt:
            source_values = [s.strip() for s in source_txt.split(",") if s.strip()]
            if source_values:
                placeholders = []
                for idx, sv in enumerate(source_values):
                    key = f"src{idx}"
                    placeholders.append(f":{key}")
                    params[key] = sv
                where += f" AND source IN ({', '.join(placeholders)})"
        try:
            with self._connect_readonly() as conn:
                rs = conn.execute(
                    f"""
                    SELECT id, tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                           tag_name, value, value_text, quality, quality_label
                    FROM historian_readings
                    {where}
                    ORDER BY ts_utc DESC
                    LIMIT :lim
                    """,
                    params,
                ).fetchall()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for r in rs:
            out.append({
                "id": int(r["id"] or 0),
                "ts": r["ts_utc"],
                "tenant_id": str(r["tenant_id"] or ""),
                "source": r["source"] or "",
                "gateway_id": r["gateway_id"] or "",
                "gateway_name": r["gateway_name"] or "",
                "device_name": r["device_name"] or "",
                "plc_ip": r["plc_ip"] or "",
                "database_name": r["database_name"] or "",
                "tag_name": r["tag_name"] or "",
                "value": r["value"],
                "value_text": r["value_text"],
                "quality": r["quality"],
                "quality_label": r["quality_label"] or "",
                "_origin": "sqlite_spill",
            })
        return out

    def _last_pushed_id_for_target(self, target: dict[str, Any]) -> int:
        """Watermark of the most recent SQLite row that has reached the
        customer DB. Today the data-sync worker tracks one watermark
        (data_sync_state.last_historian_id) shared with the cloud
        mirror; we re-use it since the same writer feeds both targets.
        Under the canonical-DB model the customer DB is at least as
        up-to-date as the cloud, so any row id <= watermark is
        guaranteed already present in the customer DB too."""
        try:
            with self._connect_readonly() as c:
                row = c.execute(
                    "SELECT last_historian_id FROM data_sync_state WHERE id = 1"
                ).fetchone()
                return int(row[0] or 0) if row else 0
        except Exception:
            return 0

    def _route_historian_read_with_spill(
        self,
        target: dict[str, Any],
        *,
        limit: int,
        gateway: str = "",
        device: str = "",
        tag: str = "",
        from_utc: str = "",
        to_utc: str = "",
        offset: int = 0,
        source: str = "",
    ) -> list[dict[str, Any]]:
        """Top-level entry: try customer DB, union SQLite spill, return
        the most-recent rows up to limit. Returns [] only on full
        failure — in which case the caller falls back to the SQLite
        path."""
        primary = self._fetch_historian_from_target(
            target, limit=limit, gateway=gateway, device=device, tag=tag,
            from_utc=from_utc, to_utc=to_utc, offset=offset, source=source,
        )
        if not primary and self._customer_read_circuit_open_until_mono > time.monotonic():
            # Circuit just opened; return [] so caller falls back to SQLite.
            return []
        watermark = self._last_pushed_id_for_target(target)
        spill = self._fetch_sqlite_spill_rows(
            watermark, gateway=gateway, device=device, tag=tag,
            from_utc=from_utc, to_utc=to_utc, source=source, limit=limit,
        )
        # Merge: spill rows are strictly newer than primary's most recent
        # synced row (by definition: id > watermark). Sort by ts_utc DESC
        # and trim to limit.
        merged = spill + primary
        merged.sort(key=lambda r: str(r.get("ts") or ""), reverse=True)
        return merged[: max(1, int(limit or 1000))]

    def get_historian_rows(
        self,
        limit: int = 1000,
        prefer_cloud_reads: bool | None = None,
        gateway: str = "",
        device: str = "",
        tag: str = "",
        edge_id: str = "",
        source: str = "",
    ) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit or 1000), 10000))
        edge_filter = self._normalize_edge_filter(edge_id)
        fetch_lim = lim if not edge_filter else max(lim, min(50000, lim * 6))
        tenant_id = self._current_tenant_id()
        gateway_txt = str(gateway or "").strip()
        device_txt = str(device or "").strip()
        tag_txt = str(tag or "").strip()
        # Hosted/web deployments should prefer cloud-backed historian reads so the
        # website mirrors edge-collected data even when no local gateways run on VPS.
        prefer_cloud = self._prefer_cloud_reads() if prefer_cloud_reads is None else bool(prefer_cloud_reads)
        if prefer_cloud:
            cloud_rows = self._fetch_historian_rows_from_cloud(
                fetch_lim,
                gateway=gateway_txt,
                device=device_txt,
                tag=tag_txt,
            )
            if cloud_rows:
                return self._filter_rows_by_edge(cloud_rows, edge_filter)[:lim]

        # Canonical-customer-DB routing (2026-06-23): if a ready customer
        # DB is configured, route the read through it with SQLite spill
        # merge. Returns [] only if the customer DB is unreachable AND
        # the circuit breaker has opened — in which case we fall through
        # to the SQLite path below.
        ct = self.customer_database_read_target() if not prefer_cloud else None
        if ct:
            merged = self._route_historian_read_with_spill(
                ct, limit=fetch_lim,
                gateway=gateway_txt, device=device_txt, tag=tag_txt,
                source=source,
            )
            if merged:
                return self._filter_rows_by_edge(merged, edge_filter)[:lim]

        # Data Continuity: when the operator has bridged a prior tenant
        # via tenant_aliases, expand the filter to IN (primary, ...aliases).
        tenant_clause, tenant_params = self._tenant_filter_clause("tenant_id")
        where = f"WHERE {tenant_clause}"
        params: dict[str, Any] = {**tenant_params, "lim": fetch_lim}
        if gateway_txt:
            if gateway_txt.lower().startswith("gw-"):
                where += " AND gateway_id = :gateway"
            else:
                where += " AND (COALESCE(gateway_name,'') = :gateway OR COALESCE(gateway_id,'') = :gateway)"
            params["gateway"] = gateway_txt
        if device_txt:
            where += " AND LOWER(COALESCE(device_name,'')) LIKE LOWER(:device_like)"
            params["device_like"] = f"%{device_txt}%"
        if tag_txt:
            where += " AND LOWER(COALESCE(tag_name,'')) LIKE LOWER(:tag_like)"
            params["tag_like"] = f"%{tag_txt}%"
        # Operator 2026-06-16: push the source filter into SQL so the
        # Power Overview's /api/power/history call (which only ever
        # wants power_modbus + power_insight rows) doesn't fetch 8x
        # the data only to throw most of it away on the Python side.
        source_txt = str(source or "").strip()
        if source_txt:
            source_values = [s.strip() for s in source_txt.split(",") if s.strip()]
            if source_values:
                placeholders = []
                for idx, sv in enumerate(source_values):
                    key = f"src{idx}"
                    placeholders.append(f":{key}")
                    params[key] = sv
                where += f" AND source IN ({', '.join(placeholders)})"
        # Read-only path: parallel readers via WAL, no global lock.
        # IMPORTANT: ORDER BY ts_utc DESC (not id DESC) so SQLite can walk
        # the (tenant_id, ts_utc DESC) covering index in order — otherwise
        # it falls back to "USE TEMP B-TREE FOR ORDER BY" and full-sorts the
        # entire tenant slice (~1.4M rows on a busy edge = ~400ms per call).
        # Snapshot the last id the cloud-sync worker has pushed so each
        # returned row can be tagged "pushed" vs "pending cloud forward".
        # The Historian page exposes this so the operator can see at a
        # glance which rows are still buffered locally — exactly the
        # store-and-forward semantics that exist if the cloud goes down.
        last_pushed_id = 0
        try:
            with self._connect() as conn_state:
                state_row = conn_state.execute(
                    "SELECT last_historian_id FROM data_sync_state WHERE id = 1"
                ).fetchone()
                if state_row is not None:
                    last_pushed_id = int(state_row[0] or 0)
        except Exception:
            last_pushed_id = 0
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                       tag_name, value, value_text, data_type, quality, quality_label
                FROM historian_readings
                {where}
                ORDER BY ts_utc DESC
                LIMIT :lim
                """,
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            row_id = int(r["id"] or 0)
            out.append(
                {
                    "id": row_id,
                    "ts": r["ts_utc"],
                    "tenant_id": str(r["tenant_id"] or tenant_id),
                    "source": r["source"] or "",
                    "gateway_id": r["gateway_id"] or "",
                    "gateway_name": r["gateway_name"] or "",
                    "device_name": r["device_name"] or "",
                    "plc_ip": r["plc_ip"] or "",
                    "database_name": r["database_name"] or "",
                    "tag": r["tag_name"] or "",
                    "value": r["value"],
                    "value_text": r["value_text"] if "value_text" in r.keys() else None,
                    "data_type": (r["data_type"] if "data_type" in r.keys() else None) or "",
                    "quality": r["quality"],
                    "quality_label": r["quality_label"] or "",
                    # True until the cloud sync worker advances last_historian_id
                    # past this row. While the cloud is unreachable or sync is
                    # paused, the count of "pending" rows is the store-forward
                    # buffer the operator can watch grow/drain.
                    "pending_cloud_push": row_id > last_pushed_id,
                }
            )
        out = self._filter_rows_by_edge(out, edge_filter)
        return out[:lim]

    def _bucket_series_from_rollup(self, from_utc: str, to_utc: str, gateway: str, tag: str,
                                   n: int, lim: int) -> "list[dict[str, Any]] | None":
        """bucket_series_rows for a whole-minute bucket, read from historian_rollup.

        2026-12-10, measured: dashboard charts with "aggregate every N s" group
        RAW readings in SQL, so the cost grows with every reading in the window
        - ~0.2 s per series per 6 h on a fast disk, and four such charts on the
        dev edge took 4.5-6.4 s each. The minute rollup already holds n, sum,
        min, max and last per minute, so a bucket that is a whole number of
        minutes is EXACT from it: avg = sum / n over the bucket's minutes.
        The partial minutes at the window's edges and anything newer than the
        rollup has reached are read raw and merged in time order. Returns None
        (= use the raw path) when the rollup does not cover the window's start.
        """
        from datetime import datetime as _dt, timezone as _tz
        f_txt = self._normalize_utc_filter(from_utc)
        t_txt = self._normalize_utc_filter(to_utc) if str(to_utc or "").strip() else ""
        try:
            f_epoch = int(_dt.strptime(f_txt[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S").replace(tzinfo=_tz.utc).timestamp())
            t_epoch = (int(_dt.strptime(t_txt[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S").replace(tzinfo=_tz.utc).timestamp())
                       if t_txt else None)
        except Exception:
            return None
        first_min = ((f_epoch + 59) // 60) * 60                      # first whole minute inside the window
        tenant_clause, tenant_params = self._tenant_filter_clause("tenant_id")
        params: dict[str, Any] = {**tenant_params, "tag": str(tag).strip(), "lo": first_min * 1000}
        gw_sql = ""
        if str(gateway or "").strip():
            gw_sql = " AND gateway_id = :gateway"
            params["gateway"] = str(gateway).strip()
        hi_sql = ""
        if t_epoch is not None:
            # whole minutes that END at or before the window's end
            params["hi"] = ((t_epoch // 60) * 60 - 60) * 1000
            hi_sql = " AND bucket_ms <= :hi"
        try:
            with self._connect_readonly() as conn:
                rows = conn.execute(
                    "SELECT gateway_id, tag_name, bucket_ms, n, sum_v, min_v, max_v, last_v, last_ms "
                    f"FROM historian_rollup WHERE resolution_s = 60 AND {tenant_clause}{gw_sql} "
                    f"AND tag_name = :tag AND bucket_ms >= :lo{hi_sql} ORDER BY bucket_ms",
                    params).fetchall()
        except Exception:
            return None
        if not rows or int(rows[0]["bucket_ms"]) > first_min * 1000:
            return None                                              # the rollup does not start at the window
        last_rolled = int(rows[-1]["bucket_ms"]) // 1000 + 60      # end of the last rolled-up minute
        fmt = lambda e: _dt.fromtimestamp(e, _tz.utc).strftime("%Y-%m-%d %H:%M:%S")  # noqa: E731
        head = self.bucket_series_rows(from_utc=f_txt, to_utc=fmt(first_min - 1), gateway=gateway, tag=tag,
                                       bucket_seconds=n, limit=lim, _raw_only=True) if first_min > f_epoch else []
        tail_from = fmt(last_rolled)
        tail = self.bucket_series_rows(from_utc=tail_from, to_utc=t_txt, gateway=gateway, tag=tag,
                                       bucket_seconds=n, limit=lim, _raw_only=True)             if (t_epoch is None or last_rolled <= t_epoch) else []
        # Combine in time order: head (earliest) < rollup < tail (latest).
        acc: dict[tuple, dict[str, Any]] = {}
        order: list[tuple] = []

        def add(key, cnt, ssum, mn, mx, last):
            if not cnt:
                return
            a = acc.get(key)
            if a is None:
                acc[key] = a = {"n": 0, "sum": 0.0, "min": None, "max": None, "last": None}
                order.append(key)
            a["n"] += cnt
            a["sum"] += float(ssum or 0.0)
            a["min"] = mn if a["min"] is None or (mn is not None and mn < a["min"]) else a["min"]
            a["max"] = mx if a["max"] is None or (mx is not None and mx > a["max"]) else a["max"]
            if last is not None:
                a["last"] = last                                     # later portions overwrite
        for r in head:
            add((r["ts"], r["gateway_id"], r["tag_name"]), int(r["sample_count"] or 0), r["value_sum"],
                r["value_min"], r["value_max"], r["value_last"])
        for r in rows:
            b = (int(r["bucket_ms"]) // 1000 // n) * n
            add((fmt(b), r["gateway_id"] or "", r["tag_name"] or ""), int(r["n"] or 0), r["sum_v"],
                r["min_v"], r["max_v"], r["last_v"])
        for r in tail:
            add((r["ts"], r["gateway_id"], r["tag_name"]), int(r["sample_count"] or 0), r["value_sum"],
                r["value_min"], r["value_max"], r["value_last"])
        out: list[dict[str, Any]] = []
        for key in sorted(order):
            a = acc[key]
            out.append({
                "ts": key[0], "gateway_id": key[1] or "", "tag": key[2] or "", "tag_name": key[2] or "",
                "source": "bucket_%ds" % n, "value": a["sum"] / a["n"], "value_min": a["min"],
                "value_max": a["max"], "value_last": a["last"], "value_sum": a["sum"],
                "sample_count": a["n"], "quality": 192, "quality_label": "GOOD",
            })
        return out[:lim]

    def bucket_series_rows(
        self,
        from_utc: str = "",
        to_utc: str = "",
        gateway: str = "",
        tag: str = "",
        bucket_seconds: int = 60,
        limit: int = 100000,
        data_filter: Any = None,
        _raw_only: bool = False,
    ) -> list[dict[str, Any]]:
        """One row per N-second bucket per tag: avg, min, max, last, sum, count.

        2026-11-02, asked: "a chart that prints temp, pressure and flow for
        2-3 hours could be aggregated every 2 seconds with the average". The
        fixed grains (minute/hour/day) could not express that, and a report
        section's own bucket was applied AFTER a fetch that had already been
        capped at 5 000 raw rows or switched to minutes. This groups in SQL on
        the epoch, so any N works and the cost is one index-bound range read
        per tag: 3 hours at 1 Hz is ~10 800 rows in, 5 400 rows out, tens of
        milliseconds.

        `ts` is the bucket start, 'YYYY-MM-DD HH:MM:SS' - the same text the
        other bucketed readers emit.
        """
        n = max(1, int(bucket_seconds or 60))
        lim = max(1, min(int(limit or 100000), 200000))
        # 2026-12-10: whole-minute buckets come from the minute rollup, exact.
        if (not _raw_only and n % 60 == 0 and str(tag or "").strip() and data_filter in (None, "", {})
                and str(from_utc or "").strip()):
            via_rollup = self._bucket_series_from_rollup(from_utc, to_utc, gateway, tag, n, lim)
            if via_rollup is not None:
                return via_rollup
        tenant_clause, tenant_params = self._tenant_filter_clause("tenant_id")
        norm = "replace(substr(ts_utc, 1, 19), 'T', ' ')"
        epoch = f"CAST(strftime('%s', {norm}) AS INTEGER)"
        where = f"WHERE {tenant_clause}"
        params: dict[str, Any] = {**tenant_params, "lim": lim, "n": n}
        from_txt = self._normalize_utc_filter(from_utc)
        to_txt = self._normalize_utc_filter(to_utc)
        if from_txt:
            where += f" AND {norm} >= :from_norm AND ts_utc >= :from_coarse"
            params["from_norm"] = from_txt[:19]
            params["from_coarse"] = from_txt[:19]
        if to_txt:
            where += f" AND {norm} <= :to_norm AND ts_utc < :to_coarse"
            params["to_norm"] = to_txt[:19]
            try:
                from datetime import date as _date, timedelta as _td
                params["to_coarse"] = (_date.fromisoformat(to_txt[:10]) + _td(days=1)).isoformat()
            except Exception:
                params["to_coarse"] = "9999-12-31"
        gw_txt = str(gateway or "").strip()
        if gw_txt:
            where += " AND gateway_id = :gateway"
            params["gateway"] = gw_txt
        tag_txt = str(tag or "").strip()
        if tag_txt:
            where += " AND tag_name = :tag_exact"
            params["tag_exact"] = tag_txt
        # 2026-11-16: the data filter (other tags' values at the same time).
        _df_sql, _df_params = _hf.sql_fragment(_hf.parse_filter(data_filter), query_gateway=gw_txt)
        where += _df_sql
        params.update(_df_params)
        # `last` = the value with the greatest timestamp in the bucket, via the
        # printf/char(31) ordering trick the rollup engine uses.
        # 2026-12-11, measured in a 6 h soak: the key was the whole SECOND, so
        # two readings in a bucket's last second (any interval under 1 s) were
        # ordered by their value TEXT - "156.8" beat a later "113.12". 391 of
        # 7,977 buckets at 0.5 s. The key is now the millisecond (same cost).
        last_key = "CAST(round((julianday(ts_utc) - 2440587.5) * 86400000) AS INTEGER)"
        sql = f"""
            SELECT strftime('%Y-%m-%d %H:%M:%S', ({epoch} / :n) * :n, 'unixepoch') AS bucket_utc,
                   gateway_id, tag_name,
                   AVG(value) AS avg_value, MIN(value) AS min_value, MAX(value) AS max_value,
                   SUM(value) AS sum_value, COUNT(value) AS n_value,
                   CAST(NULLIF(substr(MAX(printf('%020d', {last_key})||char(31)||IFNULL(CAST(value AS TEXT),'')), 22), '') AS REAL) AS last_value
            FROM historian_readings
            {where}
            GROUP BY ({epoch} / :n), gateway_id, tag_name
            ORDER BY bucket_utc ASC
            LIMIT :lim
        """
        with self._connect_readonly() as conn:
            try:
                rows = conn.execute(sql, params).fetchall()
                if not rows and tag_txt:
                    rows = conn.execute(
                        sql.replace("tag_name = :tag_exact", "tag_name = :tag_exact COLLATE NOCASE", 1),
                        params).fetchall()
            except Exception as exc:
                import logging
                logging.getLogger("trustnode.historian").warning("bucket_series_rows failed: %s", exc)
                return []
        out: list[dict[str, Any]] = []
        for r in rows:
            cnt = int(r["n_value"] or 0)
            if not cnt:
                continue
            out.append({
                "ts": r["bucket_utc"], "gateway_id": r["gateway_id"] or "", "tag": r["tag_name"] or "",
                "tag_name": r["tag_name"] or "", "source": "bucket_%ds" % n,
                "value": r["avg_value"], "value_min": r["min_value"], "value_max": r["max_value"],
                "value_last": r["last_value"], "value_sum": r["sum_value"], "sample_count": cnt,
                "quality": 192, "quality_label": "GOOD",
            })
        return out

    def bucket_raw_historian_rows(
        self,
        bucket: str = "minute",
        from_utc: str = "",
        to_utc: str = "",
        gateway: str = "",
                tag: str = "",
        tags: "list[str] | None" = None, limit: int = 50000,
        source: str = "",
    ) -> list[dict[str, Any]]:
        """Bucket RAW historian rows on the fly, in the agg tables' shape.

        The pre-aggregated tables are built by the retention worker, and only
        for the window it is about to delete from raw - everything NEWER than
        the raw cutoff has no buckets at all, and an edge with no retention
        policy has none whatsoever. So the Power Overview asking for "last 24
        hours" got an empty agg result, fell back to a capped raw pull, and
        showed a few minutes of data on a 24 hour axis (2026-08-26).

        Grouping in SQL keeps this bounded no matter how dense the raw data is:
        a day at 1 Hz is 1440 points per tag out, not 86 400.
        """
        fmt = {
            # 2026-08-29: a SECOND grain, for a 1 Hz meter over a short window.
            # Without it the finest the power chart could ask for was a minute,
            # so a chart of the last two minutes drew two points.
            "second": "%Y-%m-%d %H:%M:%S",
            "minute": "%Y-%m-%d %H:%M:00",
            "hour": "%Y-%m-%d %H:00:00",
            "day": "%Y-%m-%d 00:00:00",
        }.get(str(bucket or "minute").strip().lower(), "%Y-%m-%d %H:%M:00")
        lim = max(1, min(int(limit or 50000), 100000))
        tenant_id = self._current_tenant_id()

        # ts_utc is compared as TEXT, and the historian holds TWO encodings:
        # "YYYY-MM-DD HH:MM:SS.mmm" from the PLC/meter writers and, historically,
        # "YYYY-MM-DDTHH:MM:SS.ffffff+00:00" from the power manager. 'T' sorts
        # after ' ', so a plain `ts_utc <= :to` excluded EVERY power row - which
        # is why a power chart over any range came back empty. Compare on a
        # normalised prefix instead, and keep a coarse date-level bound so the
        # ts_utc index still does the heavy lifting on a multi-million row table.
        norm = "replace(substr(ts_utc, 1, 19), 'T', ' ')"
        where = "WHERE tenant_id = :tenant"
        params: dict[str, Any] = {"lim": lim, "tenant": tenant_id, "fmt": fmt}

        def _norm_bound(txt: str) -> str:
            return str(txt or "").strip().replace("T", " ")[:19]

        from_txt = str(from_utc or "").strip()
        if from_txt:
            fn = _norm_bound(from_txt)
            where += f" AND {norm} >= :from_norm AND ts_utc >= :from_coarse"
            params["from_norm"] = fn
            # 2026-08-29: this was fn[:10] - a DATE. It kept the index seek
            # legal for both timestamp encodings, but it made every short
            # window scan the whole day: measured 4 648 ms for a 2-minute
            # power chart on the 13.4 GB store, against 85 ms with the full
            # bound. Same 10 527 rows. 55x.
            #
            # Full precision is still correct for both encodings, because 'T'
            # (0x54) sorts AFTER ' ' (0x20): a T-encoded row on the same date
            # always passes a space-encoded lower bound and is then filtered by
            # the normalised predicate above. No T row can be wrongly excluded -
            # at worst a few extra rows of that date are read and discarded.
            params["from_coarse"] = fn
        to_txt = str(to_utc or "").strip()
        if to_txt:
            tn = _norm_bound(to_txt)
            where += f" AND {norm} <= :to_norm AND ts_utc < :to_coarse"
            params["to_norm"] = tn
            try:
                from datetime import date as _date, timedelta as _td
                nxt = _date.fromisoformat(tn[:10]) + _td(days=1)
                params["to_coarse"] = nxt.isoformat()
            except Exception:
                params["to_coarse"] = "9999-12-31"
        gw_txt = str(gateway or "").strip()
        if gw_txt:
            where += " AND gateway_id = :gateway"
            params["gateway"] = gw_txt
        # An EXACT list beats a substring on both counts: it says what the
        # caller actually wants, and `tag_name IN (...)` can use
        # idx_hist_tenant_tag_ts. The LIKE below wraps tag_name in LOWER() and
        # COALESCE() behind a leading wildcard, which no index can serve - it
        # cost 38 s on a 24-hour power window (2026-08-30).
        tag_list = [str(t).strip() for t in (tags or []) if str(t or "").strip()]
        if tag_list:
            keys = []
            for n, t in enumerate(tag_list[:200]):
                k = f"tag_in_{n}"
                keys.append(f":{k}")
                params[k] = t
            where += f" AND tag_name IN ({', '.join(keys)})"
        else:
            tag_txt = str(tag or "").strip()
            if tag_txt:
                # 2026-11-02: exact first (index); the substring match only
                # when the exact name has no rows - see get_historian_agg_rows.
                where += " AND tag_name = :tag_exact"
                params["tag_exact"] = tag_txt
        src_txt = str(source or "").strip()
        if src_txt:
            # raw DOES carry `source`, so this filters exactly rather than
            # going through database_name the way the agg tables must.
            srcs = [s.strip() for s in src_txt.split(",") if s.strip()]
            if srcs:
                keys = []
                for i, s in enumerate(srcs):
                    key = f"src{i}"
                    keys.append(f":{key}")
                    params[key] = s
                where += f" AND COALESCE(source,'') IN ({', '.join(keys)})"

        sql = f"""
            SELECT strftime(:fmt, replace(substr(ts_utc, 1, 19), 'T', ' ')) AS bucket_utc,
                   gateway_id, gateway_name, device_name, plc_ip,
                   database_name, tag_name,
                   AVG(value)  AS avg_value,
                   MIN(value)  AS min_value,
                   MAX(value)  AS max_value,
                   COUNT(*)    AS sample_count,
                   MIN(COALESCE(quality,0)) AS quality_min,
                   MAX(COALESCE(quality,0)) AS quality_max
            FROM historian_readings
            {where} AND value IS NOT NULL
            GROUP BY bucket_utc, gateway_id, database_name, tag_name
            ORDER BY bucket_utc DESC
            LIMIT :lim
        """
        # 2026-10-31, THE root cause. The pre-aggregated tables are empty on
        # any edge without a retention policy, so EVERY chart lands here and
        # buckets 500k raw rows live. That is ~2s of real work - survivable
        # once, fatal seven times at once, because _connect() hands back a
        # PER-THREAD WRITER connection: concurrent charts serialised behind
        # each other and behind the historian writer, and the dashboard's
        # seven widgets turned 2s into the 12-14s the operator's Logs page
        # recorded. Everything else - templates, scheduled reports, Run-now,
        # DB recovery - then timed out behind them.
        #
        # _connect_readonly() is a per-query read-only handle with a short
        # busy_timeout, so these run side by side and can never wait on the
        # writer. Measured: 7 concurrent calls went from ~10s wall to ~2s.
        with self._connect_readonly() as conn:
            try:
                rows = conn.execute(sql, params).fetchall()
            except Exception as exc:
                # 2026-10-17: `logger` is not bound at module scope in this
                # file - this handler would have raised NameError and turned
                # a handled failure into a crash. Found while making the
                # template mirror say why it pushed nothing.
                import logging
                logging.getLogger("trustnode.historian").warning(
                    "bucket_raw_historian_rows failed: %s", exc)
                return []
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "ts": r["bucket_utc"],
                    "tenant_id": tenant_id,
                    "source": "historian_agg_live",
                    "gateway_id": r["gateway_id"] or "",
                    "gateway_name": r["gateway_name"] or "",
                    "device_name": r["device_name"] or "",
                    "plc_ip": r["plc_ip"] or "",
                    "database_name": r["database_name"] or "",
                    "tag": r["tag_name"] or "",
                    "value": r["avg_value"],
                    "value_min": r["min_value"],
                    "value_max": r["max_value"],
                    "sample_count": int(r["sample_count"] or 0),
                    "quality": r["quality_max"],
                    "quality_label": "GOOD" if int(r["quality_max"] or 0) >= 192 else "",
                }
            )
        return out

    def get_historian_agg_rows(
        self,
        bucket: str = "minute",
        from_utc: str = "",
        to_utc: str = "",
        gateway: str = "",
        tag: str = "",
        limit: int = 50000,
        source: str = "",
    ) -> list[dict[str, Any]]:
        """Read from the pre-aggregated `historian_agg_<bucket>` tables.

        Operator 2026-06-17: the Power Overview and any wide-window
        dashboard widget used to pull raw 1 Hz rows and bucket them in
        the browser. For a 24 h × Minute view that was ~17 000 rows
        every refresh. The retention worker has been writing the agg
        tables since the schema was added (see
        `_compute_retention_run` rolling buckets into
        historian_agg_minute/hour/day). This endpoint exposes them.

        Returns rows shaped like the raw historian:
            { ts, gateway_id, gateway_name, device_name, plc_ip,
              database_name, tag, value (= avg), value_min, value_max,
              sample_count, quality, quality_label }
        so the frontend can drop the response into the same memo
        pipeline without rewriting bucket logic.
        """
        bkt = str(bucket or "minute").strip().lower()
        if bkt not in {"minute", "hour", "day"}:
            bkt = "minute"
        lim = max(1, min(int(limit or 50000), 100000))
        tenant_id = self._current_tenant_id()
        # 2026-11-02: read `historian_rollup`, which the retention engine
        # actually writes. `historian_agg_<bucket>` was only ever filled by
        # the retired legacy retention path, so on every edge measured it
        # had 0 rows and this function answered the WHOLE window from raw -
        # 2.2 s per call for 24 h on a 514k-row store, seven widgets at once
        # ~10 s, which over a tunnel is "the edge did not answer in time".
        res_s = {"minute": 60, "hour": 3600, "day": 86400}[bkt]
        from_txt = self._normalize_utc_filter(from_utc)
        to_txt = self._normalize_utc_filter(to_utc)
        tenant_clause, tenant_params = self._tenant_filter_clause("tenant_id")
        where = f"WHERE resolution_s = :res AND {tenant_clause}"
        params: dict[str, Any] = {"lim": lim, "res": res_s, **tenant_params}

        def _ms(norm: str) -> int | None:
            if not norm:
                return None
            try:
                return int(datetime.strptime(norm, "%Y-%m-%d %H:%M:%S.%f")
                           .replace(tzinfo=timezone.utc).timestamp() * 1000)
            except Exception:
                return None

        from_ms, to_ms = _ms(from_txt), _ms(to_txt)
        if from_ms is not None:
            where += " AND bucket_ms >= :from_ms"
            params["from_ms"] = from_ms
        if to_ms is not None:
            where += " AND bucket_ms <= :to_ms"
            params["to_ms"] = to_ms
        gw_txt = str(gateway or "").strip()
        if gw_txt:
            where += " AND gateway_id = :gateway"
            params["gateway"] = gw_txt
        tag_txt = str(tag or "").strip()
        if tag_txt:
            # 2026-11-02: exact match - the primary key covers it. LIKE could
            # not use the tag index and scanned every bucket of the window
            # (0.05 s vs 0.00 s on rollups, 1.7 s vs 0.5 s on raw, PER
            # SERIES). A caller that really passes a pattern gets the LIKE
            # path only when the exact name matched nothing (see below).
            where += " AND tag_name = :tag_exact"
            params["tag_exact"] = tag_txt
        source_txt = str(source or "").strip()
        if source_txt:
            # The rollup carries no `source`, so it cannot answer this
            # filter and would return rows from every source. Raw does carry
            # it: serve the whole window live rather than answer wrongly but
            # fast. (This is what every source-filtered call did anyway while
            # the agg tables were empty.)
            return self.bucket_raw_historian_rows(
                bucket=bkt, from_utc=from_txt, to_utc=to_txt,
                gateway=gw_txt, tag=tag_txt, limit=lim, source=source_txt,
            )

        # 2026-10-31, ROOT CAUSE of "the edge did not answer in time".
        #
        # Measured on a live collecting edge, from the operator's own Logs
        # page once slow requests became visible there:
        #
        #   Slow request: GET /api/app-store/historian/agg took 13.9s (200)
        #   Slow request: GET /api/app-store/historian/agg took 13.4s (200)
        #   Slow request: GET /api/app-store/historian/agg took 12.4s (200)
        #   ... seven of them inside six seconds
        #
        # This is a pure READ and it was using _connect() - the WRITER
        # connection, whose timeout is 10s. On a machine collecting at 500 ms
        # it queued behind the historian writer and burned most of that
        # timeout before returning 200. Seven dashboard widgets doing it at
        # once exhausted the six connections a browser allows per origin AND
        # the thread pool, so everything else - templates, scheduled reports,
        # generated reports, DB recovery - timed out behind it. The edge was
        # never broken; it was waiting on its own writer.
        #
        # _connect_readonly() exists for exactly this: a read-only handle
        # with a short busy_timeout that "can never wedge for more than ~3s
        # waiting on the writer". get_historian_rows_range already uses it,
        # which is why that one measures 20 ms warm while this measured 14s.
        names: dict[str, dict[str, str]] = {}
        with self._connect_readonly() as conn:
            try:
                rows = conn.execute(
                    f"""
                    SELECT strftime('%Y-%m-%d %H:%M:%S', bucket_ms / 1000, 'unixepoch') AS bucket_utc,
                           gateway_id, tag_name, n, sum_v, min_v, max_v, q_max
                    FROM historian_rollup
                    {where}
                    ORDER BY bucket_ms DESC
                    LIMIT :lim
                    """,
                    params,
                ).fetchall()
                if not rows and tag_txt and "tag_exact" in params:
                    # Pattern caller (e.g. 'insight.'): the old substring match.
                    rows = conn.execute(
                        f"""
                        SELECT strftime('%Y-%m-%d %H:%M:%S', bucket_ms / 1000, 'unixepoch') AS bucket_utc,
                               gateway_id, tag_name, n, sum_v, min_v, max_v, q_max
                        FROM historian_rollup
                        {where.replace("tag_name = :tag_exact", "LOWER(COALESCE(tag_name,'')) LIKE LOWER(:tag_like)")}
                        ORDER BY bucket_ms DESC
                        LIMIT :lim
                        """,
                        {**params, "tag_like": f"%{tag_txt}%"},
                    ).fetchall()
                # The rollup keys on gateway_id + tag only. The display names
                # come from any one raw row of that gateway - an index-prefix
                # seek, one per gateway in the answer.
                for gw in {str(r["gateway_id"] or "") for r in rows}:
                    nr = conn.execute(
                        f"SELECT gateway_name, device_name, plc_ip, database_name "
                        f"FROM historian_readings WHERE {tenant_clause} AND gateway_id = :gw LIMIT 1",
                        {**tenant_params, "gw": gw},
                    ).fetchone()
                    names[gw] = {k: str((nr[k] if nr else "") or "")
                                 for k in ("gateway_name", "device_name", "plc_ip", "database_name")}
            except Exception as exc:
                import logging
                logging.getLogger("trustnode.historian").warning(
                    "get_historian_agg_rows failed: %s", exc)
                return []
        out: list[dict[str, Any]] = []
        for r in rows:
            n = int(r["n"] or 0)
            nm = names.get(str(r["gateway_id"] or ""), {})
            q_max = int(r["q_max"] or 0)
            out.append(
                {
                    "ts": r["bucket_utc"],
                    "tenant_id": tenant_id,
                    "source": "historian_rollup",
                    "gateway_id": r["gateway_id"] or "",
                    "gateway_name": nm.get("gateway_name", ""),
                    "device_name": nm.get("device_name", ""),
                    "plc_ip": nm.get("plc_ip", ""),
                    "database_name": nm.get("database_name", ""),
                    "tag": r["tag_name"] or "",
                    # `value` is the avg so the frontend bucket builder
                    # can carry it forward; min/max travel alongside
                    # for chart band rendering when needed.
                    "value": (float(r["sum_v"]) / n) if (n and r["sum_v"] is not None) else None,
                    "value_min": r["min_v"],
                    "value_max": r["max_v"],
                    "sample_count": n,
                    "quality": q_max,
                    "quality_label": "GOOD" if q_max >= 192 else "",
                }
            )

        # The rollup only covers what retention has already aged out of raw, so
        # the RECENT part of any window has no buckets - and an edge with no
        # retention policy has none at all. Bucket the raw rows for whatever the
        # rollup did NOT cover and merge. Without this a 24 h Power Overview
        # rendered a few minutes of data on a 24 h axis.
        #
        # Scan only the UNCOVERED tail: on a multi-million-row historian,
        # re-bucketing a week of raw on every chart refresh would be its own
        # outage. When the rollup already reaches the end of the window there is
        # nothing to do at all.
        newest_agg = max((str(r.get("ts") or "") for r in out), default="")
        oldest_agg = min((str(r.get("ts") or "") for r in out), default="")
        live_from = from_txt
        live: list[dict[str, Any]] = []
        if newest_agg:
            # 2026-11-02 review: the rollup may also start AFTER the window
            # does - the first materialisation is bounded to the last week -
            # so the head of the window is read live too, not only the tail.
            if from_txt and oldest_agg and from_txt < oldest_agg:
                live.extend(self.bucket_raw_historian_rows(
                    bucket=bkt, from_utc=from_txt, to_utc=oldest_agg, gateway=gw_txt,
                    tag=tag_txt, limit=lim, source=source_txt))
            # 2026-11-03: the newest rollup bucket is CLOSED and complete, so
            # the live tail starts where it ENDS. It started where it began,
            # so the raw re-bucketing of that same hour produced a partial
            # row with the same timestamp - and live won the merge below, so
            # a full hour was replaced by a partial one. Measured on a 3 h
            # hour chart: one of three rollup hours served, none when a raw
            # sample sat exactly on the older boundary. The rollup row now
            # wins any tie as well.
            try:
                newest_end = (datetime.strptime(newest_agg[:19], "%Y-%m-%d %H:%M:%S")
                              + timedelta(seconds=res_s)).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                newest_end = newest_agg
            if not to_txt or newest_end >= to_txt:
                if not live:
                    return out[:lim]
                live_from = ""
            else:
                live_from = max(from_txt, newest_end) if from_txt else newest_end
        if live_from or not newest_agg:
            live.extend(self.bucket_raw_historian_rows(
                bucket=bkt, from_utc=live_from, to_utc=to_txt, gateway=gw_txt,
                tag=tag_txt, limit=lim, source=source_txt,
            ))
        if live:
            merged: dict[tuple, dict[str, Any]] = {}
            for row in live:
                merged[(row.get("ts"), row.get("gateway_id"), row.get("tag"))] = row
            for row in out:
                merged[(row.get("ts"), row.get("gateway_id"), row.get("tag"))] = row
            out = sorted(merged.values(), key=lambda r: str(r.get("ts") or ""),
                         reverse=True)[:lim]
        return out

    def get_historian_rows_range(
        self,
        from_utc: str = "",
        to_utc: str = "",
        limit: int = 5000,
        offset: int = 0,
        prefer_cloud_reads: bool | None = None,
        gateway: str = "",
        device: str = "",
        tag: str = "",
        edge_id: str = "",
        data_filter: Any = None,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit or 5000), 50000))
        off = max(0, int(offset or 0))
        # 2026-11-16: a data filter is answered by the local store (the
        # correlated predicate is SQLite's); the cloud / customer-DB routes
        # are skipped for it.
        flt = _hf.parse_filter(data_filter)
        edge_filter = self._normalize_edge_filter(edge_id)
        tenant_id = self._current_tenant_id()
        gateway_txt = str(gateway or "").strip()
        device_txt = str(device or "").strip()
        tag_txt = str(tag or "").strip()
        from_txt = self._normalize_utc_filter(from_utc)
        to_txt = self._normalize_utc_filter(to_utc)
        prefer_cloud = (self._prefer_cloud_reads() if prefer_cloud_reads is None else bool(prefer_cloud_reads)) and not flt
        if prefer_cloud:
            cloud_rows = self._fetch_historian_rows_from_cloud(
                limit=lim,
                gateway=gateway_txt,
                device=device_txt,
                tag=tag_txt,
                from_utc=from_txt,
                to_utc=to_txt,
                offset=off,
            )
            if cloud_rows:
                return self._filter_rows_by_edge(cloud_rows, edge_filter)[:lim]

        # Canonical-customer-DB routing (2026-06-23) — same shape as
        # get_historian_rows but carries the range filter through.
        ct = self.customer_database_read_target() if (not prefer_cloud and not flt) else None
        if ct:
            merged = self._route_historian_read_with_spill(
                ct, limit=lim,
                gateway=gateway_txt, device=device_txt, tag=tag_txt,
                from_utc=from_txt, to_utc=to_txt, offset=off,
            )
            if merged:
                return self._filter_rows_by_edge(merged, edge_filter)[:lim]

        # Data Continuity: expand `tenant_id = :tenant` to IN list when
        # the operator has bridged a prior tenant.
        tenant_clause, tenant_params = self._tenant_filter_clause("tenant_id")
        where = f"WHERE {tenant_clause}"
        where_unscoped = "WHERE 1=1"
        params: dict[str, Any] = {**tenant_params, "lim": lim, "off": off}
        params_unscoped: dict[str, Any] = {"lim": lim, "off": off}
        # 2026-08-28: ALWAYS ask for the id first. This used to branch on a
        # "gw-" prefix, on the assumption that only those are ids - but a power
        # meter's id is its name (`EM1`), so every meter chart took the OR
        # branch, whose plan is
        #     SEARCH historian_readings USING INDEX idx_hist_tenant_ts (tenant_id=?)
        # i.e. a walk of the WHOLE tenant timeline, discarding every row that
        # belongs to another gateway. The id form uses idx_hist_tenant_gw_ts.
        # If the caller really passed a display name, the fallback below runs.
        GW_CLAUSE_BY_ID = " AND gateway_id = :gateway"
        GW_CLAUSE_BY_NAME = " AND (gateway_name = :gateway OR gateway_id = :gateway)"
        if gateway_txt:
            where += GW_CLAUSE_BY_ID
            where_unscoped += GW_CLAUSE_BY_ID
            params["gateway"] = gateway_txt
            params_unscoped["gateway"] = gateway_txt
        if device_txt:
            where += " AND LOWER(COALESCE(device_name,'')) LIKE LOWER(:device_like)"
            where_unscoped += " AND LOWER(COALESCE(device_name,'')) LIKE LOWER(:device_like)"
            params["device_like"] = f"%{device_txt}%"
            params_unscoped["device_like"] = f"%{device_txt}%"
        if tag_txt:
            # ONLY "%" asks for a wildcard search.
            #
            # 2026-10-01: this also took the LIKE path when the name merely
            # CONTAINED an underscore - which is nearly every industrial tag.
            # SQL LIKE reads "_" as "any one character" and the pattern was
            # wrapped in %...%, so a chart, KPI or report trigger on
            # `cycle_started` silently also read `cycle_started1` and
            # `cycle_started2`, and `active_power_w` also read
            # `active_power_w_raw`. It cost correctness and the index with it.
            # Where a wildcard IS wanted, "_" is escaped so it stays literal.
            if "%" in tag_txt:
                # "!" is the escape character - it needs no backslash of its
                # own, which keeps this readable in both Python and SQL.
                like = (tag_txt.replace("!", "!!")
                               .replace("_", "!_"))
                clause = (" AND LOWER(COALESCE(tag_name,'')) LIKE"
                          " LOWER(:tag_like) ESCAPE '!'")
                where += clause
                where_unscoped += clause
                params["tag_like"] = like
                params_unscoped["tag_like"] = like
            else:
                # Index-friendly direct equality (case-sensitive). Tag names are
                # stored exactly as configured, so this aligns with the composite
                # historian indexes for O(log N) seeks.
                where += " AND tag_name = :tag_exact"
                where_unscoped += " AND tag_name = :tag_exact"
                params["tag_exact"] = tag_txt
                params_unscoped["tag_exact"] = tag_txt
        if from_txt:
            where += " AND ts_utc >= :from_utc"
            where_unscoped += " AND ts_utc >= :from_utc"
            params["from_utc"] = from_txt
            params_unscoped["from_utc"] = from_txt
        if to_txt:
            where += " AND ts_utc <= :to_utc"
            where_unscoped += " AND ts_utc <= :to_utc"
            params["to_utc"] = to_txt
            params_unscoped["to_utc"] = to_txt
        _df_sql, _df_params = _hf.sql_fragment(flt, query_gateway=gateway_txt)
        where += _df_sql
        where_unscoped += _df_sql
        params.update(_df_params)
        params_unscoped.update(_df_params)

        # Read-only path: SQLite WAL allows concurrent readers without serializing.
        # We deliberately do NOT acquire self._lock here so dashboard widgets and
        # other queries can run in parallel instead of queueing on a single mutex.
        # Same store-and-forward visibility as get_historian_rows: tag each
        # row pending vs pushed against the cloud-sync watermark.
        last_pushed_id = 0
        try:
            with self._connect() as conn_state:
                state_row = conn_state.execute(
                    "SELECT last_historian_id FROM data_sync_state WHERE id = 1"
                ).fetchone()
                if state_row is not None:
                    last_pushed_id = int(state_row[0] or 0)
        except Exception:
            last_pushed_id = 0
        # Invariant B (2026-06-23): use the read-only connection so a
        # heavy Export Load cannot share a write-capable handle with
        # the worker. mode=ro at the URI level prevents lock upgrades;
        # busy_timeout=3s prevents indefinite waiting on the writer.
        with self._connect_readonly() as conn:
            # ORDER BY ts_utc DESC alone matches idx_hist_tenant_gw_tag_ts so
            # SQLite can stream the LIMIT N most recent rows in index order
            # (no temp B-tree). The trailing `id DESC` tie-breaker was only
            # meaningful for rows sharing an identical ts_utc — rare in
            # practice and visually identical on the chart.
            _sql = f"""
                SELECT id, tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                       tag_name, value, value_text, data_type, quality, quality_label
                FROM historian_readings
                {where}
                ORDER BY ts_utc DESC
                LIMIT :lim OFFSET :off
                """
            rows = conn.execute(_sql, params).fetchall()
            # The caller passed a display NAME rather than an id. Rare - every
            # widget emits the id - so it costs a second query only when the
            # indexed one legitimately found nothing, never on the hot path.
            if not rows and gateway_txt and GW_CLAUSE_BY_ID in where:
                rows = conn.execute(
                    _sql.replace(GW_CLAUSE_BY_ID, GW_CLAUSE_BY_NAME, 1), params
                ).fetchall()
            if not rows and "tag_name = :tag_exact" in where:
                # 2026-11-02, from a customer template: a trigger spelled
                # R1_TRUSTNODE_RESULTS.TEST_CYCLE_STARTED[4] against a gateway
                # whose tag list says R1_Trustnode_Results.… - the PLC does
                # not care about case, the operator typed it from memory, and
                # the exact match found nothing, so "section trigger did not
                # fire" was printed under every chart. Same name in any case,
                # only after an exact miss, inside the same window: the
                # gateway+time index bounds it.
                rows = conn.execute(
                    _sql.replace("tag_name = :tag_exact", "tag_name = :tag_exact COLLATE NOCASE", 1),
                    params,
                ).fetchall()
            # 2026-11-02: the unscoped retry has no usable index (every
            # historian index leads with tenant_id) - a window with no rows
            # cost a scan of the whole table, and read other scopes. Only an
            # edge with no identity, whose rows may still sit unscoped, keeps it.
            if not rows and self._current_tenant_id() == "default":
                rows = conn.execute(
                    f"""
                    SELECT id, tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                           tag_name, value, value_text, data_type, quality, quality_label
                    FROM historian_readings
                    {where_unscoped}
                    ORDER BY ts_utc DESC
                    LIMIT :lim OFFSET :off
                    """,
                    params_unscoped,
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            row_id = int(r["id"] or 0)
            out.append(
                {
                    "id": row_id,
                    "ts": r["ts_utc"],
                    "tenant_id": str(r["tenant_id"] or tenant_id),
                    "source": r["source"] or "",
                    "gateway_id": r["gateway_id"] or "",
                    "gateway_name": r["gateway_name"] or "",
                    "device_name": r["device_name"] or "",
                    "plc_ip": r["plc_ip"] or "",
                    "database_name": r["database_name"] or "",
                    "tag": r["tag_name"] or "",
                    "value": r["value"],
                    "value_text": r["value_text"] if "value_text" in r.keys() else None,
                    "data_type": (r["data_type"] if "data_type" in r.keys() else None) or "",
                    "quality": r["quality"],
                    "quality_label": r["quality_label"] or "",
                    "pending_cloud_push": row_id > last_pushed_id,
                }
            )
        out = self._filter_rows_by_edge(out, edge_filter)
        return out[:lim]

    def get_historian_stats(
        self,
        from_utc: str = "",
        to_utc: str = "",
        gateway: str = "",
        device: str = "",
        tag: str = "",
        edge_id: str = "",
        prefer_cloud_reads: bool | None = None,
        data_filter: Any = None,
    ) -> list[dict[str, Any]]:
        edge_filter = self._normalize_edge_filter(edge_id)
        tenant_id = self._current_tenant_id()
        gateway_txt = str(gateway or "").strip()
        device_txt = str(device or "").strip()
        tag_txt = str(tag or "").strip()
        from_txt = self._normalize_utc_filter(from_utc)
        to_txt = self._normalize_utc_filter(to_utc)
        flt = _hf.parse_filter(data_filter)   # 2026-11-16: local store, raw path only

        prefer_cloud = (self._prefer_cloud_reads() if prefer_cloud_reads is None else bool(prefer_cloud_reads)) and not flt
        if prefer_cloud:
            cloud_stats = self._fetch_historian_stats_from_cloud(
                gateway=gateway_txt,
                device=device_txt,
                tag=tag_txt,
                from_utc=from_txt,
                to_utc=to_txt,
            )
            if cloud_stats:
                return cloud_stats

        # Data Continuity: stats span all bridged tenants too.
        tenant_clause, tenant_params = self._tenant_filter_clause("tenant_id")
        where = f"WHERE {tenant_clause}"
        where_unscoped = "WHERE 1=1"
        params: dict[str, Any] = dict(tenant_params)
        params_unscoped: dict[str, Any] = {}
        if gateway_txt:
            # Index-friendly direct equality when caller passes a canonical gw-* id.
            # Falls back to OR over both columns for legacy/non-canonical names.
            if gateway_txt.lower().startswith("gw-"):
                where += " AND gateway_id = :gateway"
                where_unscoped += " AND gateway_id = :gateway"
            else:
                where += " AND (COALESCE(gateway_name,'') = :gateway OR COALESCE(gateway_id,'') = :gateway)"
                where_unscoped += " AND (COALESCE(gateway_name,'') = :gateway OR COALESCE(gateway_id,'') = :gateway)"
            params["gateway"] = gateway_txt
            params_unscoped["gateway"] = gateway_txt
        if device_txt:
            where += " AND LOWER(COALESCE(device_name,'')) LIKE LOWER(:device_like)"
            where_unscoped += " AND LOWER(COALESCE(device_name,'')) LIKE LOWER(:device_like)"
            params["device_like"] = f"%{device_txt}%"
            params_unscoped["device_like"] = f"%{device_txt}%"
        if tag_txt:
            if "%" in tag_txt:
                # Only "%" is a wildcard. See get_historian_rows_range: an
                # underscore is a literal in nearly every tag name, and SQL
                # LIKE reads it as "any character", so stats for one tag
                # silently folded in its neighbours.
                like = (tag_txt.replace("!", "!!")
                               .replace("_", "!_"))
                clause = (" AND LOWER(COALESCE(tag_name,'')) LIKE"
                          " LOWER(:tag_like) ESCAPE '!'")
                where += clause
                where_unscoped += clause
                params["tag_like"] = like
                params_unscoped["tag_like"] = like
            else:
                # Index-friendly direct equality. Tag names are stored exactly as
                # configured, so case-sensitive match aligns with the composite
                # historian indexes (idx_hist_tenant_gw_tag_ts / idx_hist_tenant_tag_ts).
                where += " AND tag_name = :tag_exact"
                where_unscoped += " AND tag_name = :tag_exact"
                params["tag_exact"] = tag_txt
                params_unscoped["tag_exact"] = tag_txt
        if from_txt:
            where += " AND ts_utc >= :from_utc"
            where_unscoped += " AND ts_utc >= :from_utc"
            params["from_utc"] = from_txt
            params_unscoped["from_utc"] = from_txt
        if to_txt:
            where += " AND ts_utc <= :to_utc"
            where_unscoped += " AND ts_utc <= :to_utc"
            params["to_utc"] = to_txt
            params_unscoped["to_utc"] = to_txt
        _df_sql, _df_params = _hf.sql_fragment(flt, query_gateway=gateway_txt)
        where += _df_sql
        where_unscoped += _df_sql
        params.update(_df_params)
        params_unscoped.update(_df_params)

        def _fetch_aggregates(conn: sqlite3.Connection, where_sql: str, params_sql: dict[str, Any]) -> list[sqlite3.Row]:
            return conn.execute(
                f"""
                SELECT
                  COALESCE(tag_name,'') AS tag_name,
                  COUNT(*) AS row_count,
                  SUM(COALESCE(value, 0)) AS sum_value,
                  AVG(value) AS avg_value,
                  MIN(value) AS min_value,
                  MAX(value) AS max_value
                FROM historian_readings
                {where_sql}
                GROUP BY tag_name
                ORDER BY tag_name ASC
                """,
                params_sql,
            ).fetchall()

        def _fetch_latest_per_tag(
            conn: sqlite3.Connection, tag_names: list[str], where_sql: str, params_sql: dict[str, Any]
        ) -> dict[str, float]:
            # Per-tag most recent value within the same filter window. One query per
            # tag (small N — bounded by distinct tags returned in the aggregates).
            # Avoids the ambiguity of a JOIN where outer/inner share unqualified
            # column names in the dynamic WHERE clause.
            latest_map: dict[str, float] = {}
            for tag in tag_names:
                if not tag:
                    continue
                local_where = where_sql + " AND COALESCE(tag_name,'') = :__latest_tag"
                local_params = dict(params_sql)
                local_params["__latest_tag"] = tag
                row = conn.execute(
                    f"""
                    SELECT value
                    FROM historian_readings
                    {local_where}
                    ORDER BY ts_utc DESC, id DESC
                    LIMIT 1
                    """,
                    local_params,
                ).fetchone()
                try:
                    if row is not None and row["value"] is not None:
                        latest_map[tag] = float(row["value"])
                except Exception:
                    continue
            return latest_map

        # Read-only path: parallelize via WAL instead of serializing on self._lock.
        # 2026-11-02: a pure read, on the read-only handle (the writer's 10 s
        # timeout queued every pie behind collection); whole minutes from the
        # rollup; and NO unscoped retry on an edge with an identity - that
        # retry had no usable index and scanned the entire historian whenever
        # a tag had no rows in the window, besides reading other scopes.
        with self._connect_readonly() as conn:
            rows: list[Any] = []
            fast = None
            if from_txt and not device_txt and "%" not in tag_txt and (
                    not gateway_txt or gateway_txt.lower().startswith("gw-")):
                try:
                    fast = self._rollup_window_stats(conn, tenant_clause, tenant_params,
                                                     gateway_txt, tag_txt, from_txt, to_txt)
                except Exception:
                    fast = None
            if fast is not None and not flt:
                rows = [{"tag_name": t, "row_count": v["n"], "sum_value": v["sum"],
                         "avg_value": (v["sum"] / v["n"]) if v["n"] else None,
                         "min_value": v["min"], "max_value": v["max"]}
                        for t, v in sorted(fast.items()) if v["n"]]
            else:
                rows = _fetch_aggregates(conn, where, params)
            if rows:
                tags_for_latest = [str(r["tag_name"] or "") for r in rows if str(r["tag_name"] or "").strip()]
                latest_by_tag = _fetch_latest_per_tag(conn, tags_for_latest, where, params)
            elif self._current_tenant_id() == "default":
                rows = _fetch_aggregates(conn, where_unscoped, params_unscoped)
                tags_for_latest = [str(r["tag_name"] or "") for r in rows if str(r["tag_name"] or "").strip()]
                latest_by_tag = _fetch_latest_per_tag(conn, tags_for_latest, where_unscoped, params_unscoped) if rows else {}
            else:
                latest_by_tag = {}
        out = [
            {
                "tag": str(r["tag_name"] or ""),
                "count": int(r["row_count"] or 0),
                "sum": float(r["sum_value"] or 0.0),
                "avg": float(r["avg_value"] or 0.0) if r["avg_value"] is not None else None,
                "min": float(r["min_value"] or 0.0) if r["min_value"] is not None else None,
                "max": float(r["max_value"] or 0.0) if r["max_value"] is not None else None,
                "latest": latest_by_tag.get(str(r["tag_name"] or "")),
            }
            for r in rows
            if str(r["tag_name"] or "").strip()
        ]
        return out

    def get_historian_rule_stats(
        self,
        rules: list[dict[str, Any]] | None = None,
        from_utc: str = "",
        to_utc: str = "",
        gateway: str = "",
        edge_id: str = "",
        prefer_cloud_reads: bool | None = None,
        data_filter: Any = None,
    ) -> list[dict[str, Any]]:
        del edge_id  # rule stats are tenant-scoped historian aggregates
        flt = _hf.parse_filter(data_filter)   # 2026-11-16
        del prefer_cloud_reads  # local edge must remain local-source-of-truth for widget rules
        tenant_id = self._current_tenant_id()
        from_txt = self._normalize_utc_filter(from_utc)
        to_txt = self._normalize_utc_filter(to_utc)
        request_gateway = str(gateway or "").strip()
        safe_rules = list(rules or [])[:64]
        out: list[dict[str, Any]] = []

        def _add_gateway_filter(where_sql: str, params_sql: dict[str, Any], gw: str) -> tuple[str, dict[str, Any]]:
            gw_txt = str(gw or "").strip()
            if not gw_txt:
                return where_sql, params_sql
            # Gateway ids in TrustNode are canonical `gw-*`; prefer exact id lookups
            # to keep queries index-friendly and deterministic.
            if gw_txt.lower().startswith("gw-"):
                where_sql += " AND COALESCE(gateway_id,'') = :gateway_id"
                params_sql["gateway_id"] = gw_txt
            else:
                where_sql += " AND (COALESCE(gateway_id,'') = :gateway_name OR COALESCE(gateway_name,'') = :gateway_name)"
                params_sql["gateway_name"] = gw_txt
            return where_sql, params_sql

        def _add_operator_filter(
            where_sql: str,
            params_sql: dict[str, Any],
            op_raw: str,
            v1_raw: Any,
            v2_raw: Any,
        ) -> tuple[str, dict[str, Any]]:
            op = str(op_raw or "any").strip().lower()
            op = {
                ">": "gt",
                ">=": "gte",
                "<": "lt",
                "<=": "lte",
                "=": "eq",
                "==": "eq",
                "!=": "ne",
                "<>": "ne",
            }.get(op, op)
            if op in {"any", ""}:
                return where_sql, params_sql

            def _to_float(value: Any) -> float | None:
                try:
                    n = float(value)
                    if math.isfinite(n):
                        return n
                except Exception:
                    return None
                return None

            v1 = _to_float(v1_raw)
            v2 = _to_float(v2_raw)
            if op in {"eq", "ne", "lt", "lte", "gt", "gte"} and v1 is None:
                # Invalid threshold means rule matches nothing.
                where_sql += " AND 1=0"
                return where_sql, params_sql
            if op == "between" and (v1 is None or v2 is None):
                where_sql += " AND 1=0"
                return where_sql, params_sql

            if op == "eq":
                where_sql += " AND value = :rule_v1"
                params_sql["rule_v1"] = v1
            elif op == "ne":
                where_sql += " AND value <> :rule_v1"
                params_sql["rule_v1"] = v1
            elif op == "lt":
                where_sql += " AND value < :rule_v1"
                params_sql["rule_v1"] = v1
            elif op == "lte":
                where_sql += " AND value <= :rule_v1"
                params_sql["rule_v1"] = v1
            elif op == "gt":
                where_sql += " AND value > :rule_v1"
                params_sql["rule_v1"] = v1
            elif op == "gte":
                where_sql += " AND value >= :rule_v1"
                params_sql["rule_v1"] = v1
            elif op == "between":
                lo = min(v1, v2)
                hi = max(v1, v2)
                where_sql += " AND value >= :rule_v1 AND value <= :rule_v2"
                params_sql["rule_v1"] = lo
                params_sql["rule_v2"] = hi
            return where_sql, params_sql

        # Normalize each rule into a dict the SQL helper can consume in one pass.
        # Grouping rules by (gateway, tag, from, to) lets us run a *single*
        # multi-rule aggregate SQL per group, instead of one query per rule.
        # That keeps total latency flat as rules are added — critical so the
        # computed-pie refresh can keep up with a 1s gateway interval.
        def _to_float(value: Any) -> float | None:
            try:
                n = float(value)
                if math.isfinite(n):
                    return n
            except Exception:
                return None
            return None

        op_alias = {
            ">": "gt", ">=": "gte", "<": "lt", "<=": "lte",
            "=": "eq", "==": "eq", "!=": "ne", "<>": "ne",
        }

        normalized: list[dict[str, Any]] = []
        for idx, rule in enumerate(safe_rules):
            tag_txt = str((rule or {}).get("tag_name") or "").strip()
            rule_gateway = str((rule or {}).get("gateway_id") or "").strip() or request_gateway
            op_raw = str((rule or {}).get("operator") or "any").strip().lower()
            op = op_alias.get(op_raw, op_raw)
            if op == "" or op not in {"any", "eq", "ne", "lt", "lte", "gt", "gte", "between"}:
                op = "any"
            aggregation = str((rule or {}).get("aggregation") or "count").strip().lower()
            if aggregation not in {"count", "sum", "avg", "min", "max", "latest"}:
                aggregation = "count"
            normalized.append({
                "idx": idx,
                "id": str((rule or {}).get("id") or f"rule-{idx + 1}"),
                "label": str((rule or {}).get("label") or f"Item {idx + 1}"),
                "color": str((rule or {}).get("color") or "#14a89a"),
                "tag_name": tag_txt,
                "gateway_id": rule_gateway,
                "operator": op,
                "aggregation": aggregation,
                "v1": _to_float((rule or {}).get("value1")),
                "v2": _to_float((rule or {}).get("value2")),
            })

        # Group rules with the same base scope so each group's data is scanned once.
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in normalized:
            key = (r["gateway_id"], r["tag_name"].lower())
            groups.setdefault(key, []).append(r)

        def _build_group_where(gw: str, tag: str, scoped: bool) -> tuple[str, dict[str, Any]]:
            params_g: dict[str, Any] = {}
            if scoped:
                # Data Continuity: aggregates span bridged tenants too.
                tnt_clause, tnt_params = self._tenant_filter_clause("tenant_id")
                where_g = f"WHERE {tnt_clause}"
                params_g.update(tnt_params)
            else:
                where_g = "WHERE 1=1"
            gw_txt = (gw or "").strip()
            if gw_txt:
                # Direct equality (no COALESCE wrapper) so SQLite can use the
                # composite index idx_hist_tenant_gw_tag_ts for a seek instead of
                # a full index scan. Historian rows always populate gateway_id;
                # the COALESCE fallback was only for legacy rows that no longer exist.
                if gw_txt.lower().startswith("gw-"):
                    where_g += " AND gateway_id = :gateway_id"
                    params_g["gateway_id"] = gw_txt
                else:
                    # Non-canonical gateway names: keep the COALESCE/OR fallback
                    # for backward compat. This path is rare and will still scan
                    # via the secondary tag index.
                    where_g += " AND (COALESCE(gateway_id,'') = :gateway_name OR COALESCE(gateway_name,'') = :gateway_name)"
                    params_g["gateway_name"] = gw_txt
            if tag:
                # Direct equality (case-sensitive) on tag_name. TrustNode stores
                # tag names exactly as the user typed them, so we don't need
                # LOWER() wrapping — that wrapping disabled index usage and
                # slowed every rule-stats query by ~4x.
                where_g += " AND tag_name = :tag_exact"
                params_g["tag_exact"] = tag
            if from_txt:
                where_g += " AND ts_utc >= :from_utc"
                params_g["from_utc"] = from_txt
            if to_txt:
                where_g += " AND ts_utc <= :to_utc"
                params_g["to_utc"] = to_txt
            _df_sql, _df_params = _hf.sql_fragment(flt, query_gateway=gw_txt)
            where_g += _df_sql
            params_g.update(_df_params)
            return where_g, params_g

        def _rule_predicate(r: dict[str, Any], param_prefix: str) -> tuple[str, dict[str, Any]]:
            op = r["operator"]
            v1, v2 = r["v1"], r["v2"]
            if op in {"any"}:
                return "1=1", {}
            if op in {"eq", "ne", "lt", "lte", "gt", "gte"} and v1 is None:
                return "1=0", {}
            if op == "between" and (v1 is None or v2 is None):
                return "1=0", {}
            key1 = f"{param_prefix}_v1"
            key2 = f"{param_prefix}_v2"
            if op == "eq":
                return f"value = :{key1}", {key1: v1}
            if op == "ne":
                return f"value <> :{key1}", {key1: v1}
            if op == "lt":
                return f"value < :{key1}", {key1: v1}
            if op == "lte":
                return f"value <= :{key1}", {key1: v1}
            if op == "gt":
                return f"value > :{key1}", {key1: v1}
            if op == "gte":
                return f"value >= :{key1}", {key1: v1}
            if op == "between":
                lo, hi = min(v1, v2), max(v1, v2)
                return f"value >= :{key1} AND value <= :{key2}", {key1: lo, key2: hi}
            return "1=1", {}

        # Read-only path: one connection for the whole batch, no global lock
        # (SQLite WAL handles reader concurrency).
        results_by_id: dict[str, dict[str, Any]] = {}
        _tenant_clause, _tenant_params = self._tenant_filter_clause("tenant_id")
        # 2026-11-02: read-only handle, rollup-backed aggregates, and no
        # unscoped retry on an edge with an identity. See get_historian_stats.
        with self._connect_readonly() as conn:
            if True:
                for (gw, _tag_lower), group_rules in groups.items():
                    base_tag = group_rules[0]["tag_name"]
                    scoped_where, scoped_params = _build_group_where(gw, base_tag, scoped=True)
                    select_exprs: list[str] = []
                    extra_params: dict[str, Any] = {}
                    for r in group_rules:
                        prefix = f"r{r['idx']}"
                        pred_sql, pred_params = _rule_predicate(r, prefix)
                        extra_params.update(pred_params)
                        select_exprs.extend([
                            f"SUM(CASE WHEN {pred_sql} THEN 1 ELSE 0 END) AS {prefix}_cnt",
                            f"SUM(CASE WHEN {pred_sql} THEN value ELSE 0 END) AS {prefix}_sum",
                            f"AVG(CASE WHEN {pred_sql} THEN value END) AS {prefix}_avg",
                            f"MIN(CASE WHEN {pred_sql} THEN value END) AS {prefix}_min",
                            f"MAX(CASE WHEN {pred_sql} THEN value END) AS {prefix}_max",
                        ])
                    select_sql = ",\n                  ".join(select_exprs)
                    row: Any = None
                    fast = None
                    if (base_tag and from_txt and all(r["operator"] == "any" for r in group_rules)
                            and (not gw or str(gw).lower().startswith("gw-"))):
                        try:
                            fast = self._rollup_window_stats(conn, _tenant_clause, _tenant_params,
                                                             gw, base_tag, from_txt, to_txt)
                        except Exception:
                            fast = None
                    if fast is not None and not flt:
                        st = fast.get(base_tag) or {"n": 0, "sum": 0.0, "min": None, "max": None}
                        row = {}
                        for r in group_rules:
                            prefix = f"r{r['idx']}"
                            row[f"{prefix}_cnt"] = st["n"]
                            row[f"{prefix}_sum"] = st["sum"]
                            row[f"{prefix}_avg"] = (st["sum"] / st["n"]) if st["n"] else None
                            row[f"{prefix}_min"] = st["min"]
                            row[f"{prefix}_max"] = st["max"]
                    else:
                        row = conn.execute(
                            f"""
                            SELECT {select_sql}
                            FROM historian_readings
                            {scoped_where}
                            """,
                            {**scoped_params, **extra_params},
                        ).fetchone()
                    # If the scoped query returned zero rows for every rule in the
                    # group, retry without the tenant predicate (preserves the
                    # original backward-compat fallback semantics).
                    if self._current_tenant_id() == "default" and (row is None or all(
                        int((row[f"r{r['idx']}_cnt"] if row else 0) or 0) == 0 for r in group_rules
                    )):
                        unscoped_where, unscoped_params = _build_group_where(gw, base_tag, scoped=False)
                        row = conn.execute(
                            f"""
                            SELECT {select_sql}
                            FROM historian_readings
                            {unscoped_where}
                            """,
                            {**unscoped_params, **extra_params},
                        ).fetchone()
                        active_where, active_params = unscoped_where, {**unscoped_params, **extra_params}
                    else:
                        active_where, active_params = scoped_where, {**scoped_params, **extra_params}

                    # Latest per rule only when needed (rare in pie configs).
                    latest_by_idx: dict[int, float | None] = {}
                    for r in group_rules:
                        if r["aggregation"] != "latest":
                            continue
                        prefix = f"r{r['idx']}"
                        pred_sql, _ = _rule_predicate(r, prefix)
                        if pred_sql == "1=0":
                            latest_by_idx[r["idx"]] = None
                            continue
                        lrow = conn.execute(
                            f"""
                            SELECT value FROM historian_readings
                            {active_where} AND ({pred_sql})
                            ORDER BY ts_utc DESC, id DESC
                            LIMIT 1
                            """,
                            active_params,
                        ).fetchone()
                        try:
                            latest_by_idx[r["idx"]] = (
                                float(lrow["value"]) if lrow is not None and lrow["value"] is not None else None
                            )
                        except Exception:
                            latest_by_idx[r["idx"]] = None

                    for r in group_rules:
                        prefix = f"r{r['idx']}"
                        row_count = int((row[f"{prefix}_cnt"] if row else 0) or 0)
                        sum_value = float((row[f"{prefix}_sum"] if row else 0.0) or 0.0)
                        avg_value = float(row[f"{prefix}_avg"]) if row and row[f"{prefix}_avg"] is not None else None
                        min_value = float(row[f"{prefix}_min"]) if row and row[f"{prefix}_min"] is not None else None
                        max_value = float(row[f"{prefix}_max"]) if row and row[f"{prefix}_max"] is not None else None
                        latest_value = latest_by_idx.get(r["idx"])
                        agg = r["aggregation"]
                        if agg == "count":
                            metric = float(row_count)
                        elif agg == "sum":
                            metric = sum_value
                        elif agg == "avg":
                            metric = float(avg_value if avg_value is not None else 0.0)
                        elif agg == "min":
                            metric = float(min_value if min_value is not None else 0.0)
                        elif agg == "max":
                            metric = float(max_value if max_value is not None else 0.0)
                        else:
                            metric = float(latest_value if latest_value is not None else 0.0)
                        results_by_id[r["id"]] = {
                            "id": r["id"],
                            "label": r["label"],
                            "value": metric,
                            "color": r["color"],
                            "tag_name": r["tag_name"],
                            "gateway_id": r["gateway_id"],
                            "aggregation": agg,
                            "operator": r["operator"],
                            "sample_count": row_count,
                            "count": row_count,
                            "sum": sum_value,
                            "avg": avg_value,
                            "min": min_value,
                            "max": max_value,
                            "latest": latest_value,
                        }

        # Preserve original rule order in the response.
        return [results_by_id[r["id"]] for r in normalized if r["id"] in results_by_id]

    def _fetch_historian_stats_from_cloud(
        self,
        gateway: str = "",
        device: str = "",
        tag: str = "",
        from_utc: str = "",
        to_utc: str = "",
    ) -> list[dict[str, Any]]:
        try:
            cloud = self._resolve_active_cloud_database()
        except Exception:
            cloud = None
        if not cloud:
            return []
        try:
            from sqlalchemy import text  # type: ignore
            schema = str(cloud.get("schema") or "public").strip() or "public"
            tenant_id = self._current_tenant_id()
            engine, key = self._get_or_create_cloud_engine(cloud, schema)
            self._ensure_cloud_schema_once(engine, schema, key)

            conditions = ["tenant_id = :tenant"]
            params: dict[str, Any] = {"tenant": tenant_id}

            gateway_txt = str(gateway or "").strip()
            device_txt = str(device or "").strip()
            tag_txt = str(tag or "").strip()
            from_txt = self._normalize_utc_filter(from_utc)
            to_txt = self._normalize_utc_filter(to_utc)

            if gateway_txt:
                conditions.append("(COALESCE(gateway_name,'') = :gateway OR COALESCE(gateway_id,'') = :gateway)")
                params["gateway"] = gateway_txt
            if device_txt:
                conditions.append("LOWER(COALESCE(device_name,'')) LIKE LOWER(:device_like)")
                params["device_like"] = f"%{device_txt}%"
            if tag_txt:
                conditions.append("LOWER(COALESCE(tag_name,'')) LIKE LOWER(:tag_like)")
                params["tag_like"] = f"%{tag_txt}%"
            if from_txt:
                conditions.append("ts_utc >= :from_utc")
                params["from_utc"] = from_txt
            if to_txt:
                conditions.append("ts_utc <= :to_utc")
                params["to_utc"] = to_txt

            where_sql = " AND ".join(conditions)
            sql = text(
                f"""
                SELECT
                  COALESCE(tag_name,'') AS tag_name,
                  COUNT(*) AS row_count,
                  SUM(COALESCE(value, 0)) AS sum_value,
                  AVG(value) AS avg_value,
                  MIN(value) AS min_value,
                  MAX(value) AS max_value
                FROM "{schema}"."historian_readings"
                WHERE {where_sql}
                GROUP BY tag_name
                ORDER BY tag_name ASC
                """
            )
            with engine.begin() as conn:
                rows = conn.execute(sql, params).mappings().all()

            return [
                {
                    "tag": str(r.get("tag_name") or ""),
                    "count": int(r.get("row_count") or 0),
                    "sum": float(r.get("sum_value") or 0.0),
                    "avg": float(r.get("avg_value") or 0.0) if r.get("avg_value") is not None else None,
                    "min": float(r.get("min_value") or 0.0) if r.get("min_value") is not None else None,
                    "max": float(r.get("max_value") or 0.0) if r.get("max_value") is not None else None,
                }
                for r in rows
                if str(r.get("tag_name") or "").strip()
            ]
        except Exception:
            return []

    def get_live_rows(self, limit: int = 5000, prefer_cloud_reads: bool | None = None, edge_id: str = "") -> list[dict[str, Any]]:
        lim = max(100, min(int(limit or 5000), 50000))
        edge_filter = self._normalize_edge_filter(edge_id)
        fetch_lim = lim if not edge_filter else max(lim, min(50000, lim * 6))
        tenant_id = self._current_tenant_id()
        prefer_cloud = self._prefer_cloud_reads() if prefer_cloud_reads is None else bool(prefer_cloud_reads)
        def _row_ts_ms(row: dict[str, Any]) -> int:
            raw = str(row.get("ts") or row.get("ts_utc") or "").strip()
            if not raw:
                return 0
            try:
                text = raw.replace("Z", "+00:00")
                if " " in text and "T" not in text:
                    text = text.replace(" ", "T")
                return int(datetime.fromisoformat(text).timestamp() * 1000)
            except Exception:
                return 0

        def _latest_per_gateway_tag(rows: list[dict[str, Any]], take: int) -> list[dict[str, Any]]:
            out_latest: dict[tuple[str, str], dict[str, Any]] = {}
            for row in rows:
                gateway_id = str(row.get("gateway_id") or "").strip()
                tag = str(row.get("tag") or row.get("tag_name") or "").strip()
                if not tag:
                    continue
                key = (gateway_id, tag)
                if key in out_latest:
                    continue
                out_latest[key] = {
                    "ts": str(row.get("ts") or row.get("ts_utc") or ""),
                    "source": str(row.get("source") or ""),
                    "gateway_id": gateway_id,
                    "gateway_name": str(row.get("gateway_name") or ""),
                    "device_name": str(row.get("device_name") or ""),
                    "plc_ip": str(row.get("plc_ip") or ""),
                    "database_name": str(row.get("database_name") or ""),
                    "tag": tag,
                    "value": row.get("value"),
                    "quality": row.get("quality"),
                    "quality_label": str(row.get("quality_label") or ""),
                }
                if len(out_latest) >= take:
                    break
            return list(out_latest.values())

        if prefer_cloud:
            # Tenant-scoped cache lookup — never serve another tenant's
            # cached live rows even if the underlying caller is the same
            # process. _filter_rows_by_tenant below is belt-and-braces.
            with self._cloud_live_cache_lock:
                cached_rows = list(self._cloud_live_cache_rows_by_tenant.get(tenant_id) or [])
                cache_updated = str(self._cloud_live_cache_updated_utc_by_tenant.get(tenant_id) or "")
            if cached_rows and cache_updated:
                try:
                    cached_dt = datetime.fromisoformat(cache_updated.replace("Z", "+00:00"))
                    if cached_dt.tzinfo is None:
                        cached_dt = cached_dt.replace(tzinfo=timezone.utc)
                    age_ms = int((datetime.now(timezone.utc) - cached_dt).total_seconds() * 1000)
                except Exception:
                    age_ms = 999999
                if age_ms <= int(max(1200, self._cloud_live_cache_interval_seconds * 2500)):
                    return self._filter_rows_by_tenant(self._filter_rows_by_edge(cached_rows, edge_filter), tenant_id)[:lim]
            cloud_live_fast = self._fetch_live_rows_from_cloud_fast(fetch_lim)
            if cloud_live_fast:
                now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                newest_fast_ms = max((_row_ts_ms(r) for r in cloud_live_fast), default=0)
                if newest_fast_ms > 0 and max(0, now_ms - newest_fast_ms) <= int(self._live_source_max_stale_ms):
                    return self._filter_rows_by_tenant(self._filter_rows_by_edge(cloud_live_fast, edge_filter), tenant_id)[:lim]
            cloud_live = self._fetch_live_rows_from_cloud(fetch_lim)
            if cloud_live:
                now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                latest_live_ms = max((_row_ts_ms(r) for r in cloud_live), default=0)
                live_age_ms = max(0, now_ms - latest_live_ms) if latest_live_ms > 0 else 999999
                # Fast path: avoid expensive historian reads on every live request.
                if live_age_ms <= int(max(1500, self._live_source_max_stale_ms)):
                    return self._filter_rows_by_tenant(self._filter_rows_by_edge(cloud_live, edge_filter), tenant_id)[:lim]
                cloud_hist = self._fetch_historian_rows_from_cloud(min(max(fetch_lim * 2, 500), 1500))
                if cloud_hist:
                    latest_hist_ms = max((_row_ts_ms(r) for r in cloud_hist), default=0)
                    # If live_latest lags materially behind historian, serve latest rows
                    # derived from historian so web charts remain visibly live.
                    if latest_hist_ms > 0 and latest_hist_ms > latest_live_ms + 1500:
                        hist_live = _latest_per_gateway_tag(cloud_hist, fetch_lim)
                        if hist_live:
                            return self._filter_rows_by_tenant(self._filter_rows_by_edge(hist_live, edge_filter), tenant_id)[:lim]
                return self._filter_rows_by_tenant(self._filter_rows_by_edge(cloud_live, edge_filter), tenant_id)[:lim]
            cloud_hist = self._fetch_historian_rows_from_cloud(min(max(fetch_lim * 2, 500), 1500))
            if cloud_live:
                return self._filter_rows_by_tenant(self._filter_rows_by_edge(cloud_live, edge_filter), tenant_id)[:lim]
            if cloud_hist:
                hist_live = _latest_per_gateway_tag(cloud_hist, fetch_lim)
                if hist_live:
                    return self._filter_rows_by_tenant(self._filter_rows_by_edge(hist_live, edge_filter), tenant_id)[:lim]

        # Local fast path: serve latest-per-tag rows from in-memory cache first.
        # 2026-11-03: under the cache's own lock, never the writer's - a persist
        # waiting on SQLite must not stall the live view (measured: 9-10 s).
        with self._live_cache_lock:
            cache_rows = [
                {
                    "ts": str(v.get("ts_utc") or ""),
                    "tenant_id": str(v.get("tenant_id") or tenant_id),
                    "source": str(v.get("source") or ""),
                    "gateway_id": str(v.get("gateway_id") or ""),
                    "gateway_name": str(v.get("gateway_name") or ""),
                    "device_name": str(v.get("device_name") or ""),
                    "plc_ip": str(v.get("plc_ip") or ""),
                    "database_name": str(v.get("database_name") or ""),
                    "tag": str(v.get("tag_name") or ""),
                    "value": v.get("value"),
                    "quality": v.get("quality"),
                    "quality_label": str(v.get("quality_label") or ""),
                }
                for (tnt, _gw, _tag), v in self._local_live_latest_cache.items()
                if tnt == tenant_id
            ]
        if cache_rows:
            cache_rows.sort(key=lambda r: _row_ts_ms(r), reverse=True)
            local_rows = self._filter_rows_by_edge(cache_rows, edge_filter)
            if local_rows:
                return local_rows[:lim]

        # 2026-11-03: a READ. It used to take the store's global lock, so it waited behind every write - and a write waits up to 10 s for SQLite. Reads run on the read-only handle and never wait for a writer (WAL).
        with self._connect_readonly() as conn:
            # ORDER BY ts_utc DESC uses idx_hist_tenant_ts; ORDER BY id DESC
            # falls back to a temp B-tree sort over the full tenant slice.
            rows = conn.execute(
                """
                SELECT tenant_id, ts_utc, source, gateway_id, gateway_name, device_name, plc_ip, database_name,
                       tag_name, value, quality, quality_label
                FROM historian_readings
                WHERE tenant_id = ?
                ORDER BY ts_utc DESC
                LIMIT ?
                """,
                (tenant_id, max(fetch_lim, 20000)),
            ).fetchall()

        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            gateway_id = str(r["gateway_id"] or "").strip()
            tag = str(r["tag_name"] or "").strip()
            if not tag:
                continue
            key = (gateway_id, tag)
            if key in latest:
                continue
            latest[key] = {
                "ts": str(r["ts_utc"] or ""),
                "tenant_id": str(r["tenant_id"] or tenant_id),
                "source": str(r["source"] or ""),
                "gateway_id": gateway_id,
                "gateway_name": str(r["gateway_name"] or ""),
                "device_name": str(r["device_name"] or ""),
                "plc_ip": str(r["plc_ip"] or ""),
                "database_name": str(r["database_name"] or ""),
                "tag": tag,
                "value": r["value"],
                "value_text": r["value_text"] if "value_text" in r.keys() else None,
                "data_type": (r["data_type"] if "data_type" in r.keys() else None) or "",
                "quality": r["quality"],
                "quality_label": str(r["quality_label"] or ""),
            }
            if len(latest) >= fetch_lim:
                break

        if latest:
            local_rows = self._filter_rows_by_edge(list(latest.values()), edge_filter)
            return local_rows[:lim]
        cloud_live = self._fetch_live_rows_from_cloud(fetch_lim)
        if cloud_live:
            return self._filter_rows_by_edge(cloud_live, edge_filter)[:lim]
        return []

    def build_gateway_statuses_from_live_rows(
        self,
        live_rows: list[dict[str, Any]] | None,
        freshness_ms: int = 12000,
    ) -> list[dict[str, Any]]:
        rows = live_rows if isinstance(live_rows, list) else []
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        min_fresh_ms = max(3000, int(freshness_ms or 12000))

        def _parse_ts_ms(raw: Any) -> int:
            text = str(raw or "").strip()
            if not text:
                return 0
            try:
                iso = text.replace("Z", "+00:00")
                if " " in iso and "T" not in iso:
                    iso = iso.replace(" ", "T")
                return int(datetime.fromisoformat(iso).timestamp() * 1000)
            except Exception:
                return 0

        gateway_rows: dict[str, dict[str, Any]] = {}
        gateway_counts: dict[str, int] = {}
        for row in rows:
            gateway_id = str(row.get("gateway_id") or "").strip()
            if not gateway_id:
                continue
            gateway_counts[gateway_id] = int(gateway_counts.get(gateway_id, 0)) + 1
            ts_txt = str(row.get("ts") or row.get("ts_utc") or "")
            ts_ms = _parse_ts_ms(ts_txt)
            prev = gateway_rows.get(gateway_id)
            if prev and int(prev.get("_ts_ms", 0)) >= ts_ms:
                continue
            gateway_rows[gateway_id] = {
                "_ts_ms": ts_ms,
                "last_check_utc": ts_txt,
                "source": str(row.get("source") or ""),
                "plc_ip": str(row.get("plc_ip") or ""),
                "gateway_name": str(row.get("gateway_name") or gateway_id),
            }

        gateway_cfg_raw = self.get_config_domain("gateway_configurations")
        gateway_cfgs = gateway_cfg_raw if isinstance(gateway_cfg_raw, list) else []
        gateway_cfg_by_id = {
            str(g.get("id") or "").strip(): g
            for g in gateway_cfgs
            if isinstance(g, dict) and str(g.get("id") or "").strip()
        }

        db_cfg_raw = self.get_config_domain("database_configurations")
        db_cfgs = db_cfg_raw if isinstance(db_cfg_raw, list) else []
        db_cfg_by_id = {
            str(d.get("id") or "").strip(): d
            for d in db_cfgs
            if isinstance(d, dict) and str(d.get("id") or "").strip()
        }

        statuses: list[dict[str, Any]] = []
        all_gateway_ids = set(gateway_cfg_by_id.keys()) | set(gateway_rows.keys())
        for gateway_id in sorted(all_gateway_ids):
            cfg = gateway_cfg_by_id.get(gateway_id) if gateway_id in gateway_cfg_by_id else {}
            cfg = cfg if isinstance(cfg, dict) else {}
            row = gateway_rows.get(gateway_id, {})
            ts_ms = int(row.get("_ts_ms", 0))
            interval_ms = int(cfg.get("interval_ms") or 1000)
            adaptive_fresh_ms = max(min_fresh_ms, min(60000, max(1, interval_ms) * 8))
            running = ts_ms > 0 and max(0, now_ms - ts_ms) <= adaptive_fresh_ms
            db_cfg = db_cfg_by_id.get(str(cfg.get("database_id") or "").strip(), {})
            db_cfg = db_cfg if isinstance(db_cfg, dict) else {}

            statuses.append(
                {
                    "running": bool(running),
                    "gateway_type": str(cfg.get("gateway_type") or row.get("source") or ""),
                    "plc_ip": str(cfg.get("plc_ip") or row.get("plc_ip") or ""),
                    "interval_ms": interval_ms,
                    "tags": cfg.get("tags") if isinstance(cfg.get("tags"), list) else [],
                    "last_error": None,
                    "db_sink_engine": str(db_cfg.get("engine") or ""),
                    "db_write_count": int(gateway_counts.get(gateway_id, 0)),
                    "db_last_write_utc": str(row.get("last_check_utc") or ""),
                    "db_last_error": None,
                    "db_pending_count": 0,
                    "collection_blocked": False,
                    "collection_block_reason": None,
                    "gateway_id": gateway_id,
                    "gateway_name": str(cfg.get("name") or row.get("gateway_name") or gateway_id),
                    "last_check_utc": str(row.get("last_check_utc") or ""),
                }
            )

        statuses.sort(key=lambda r: str(r.get("last_check_utc") or ""), reverse=True)
        return statuses

    def get_log_rows(self, limit: int = 2000, prefer_cloud_reads: bool | None = None, edge_id: str = "") -> list[dict[str, Any]]:
        lim = max(1, min(int(limit or 2000), 10000))
        edge_filter = self._normalize_edge_filter(edge_id)
        fetch_lim = lim if not edge_filter else max(lim, min(50000, lim * 6))
        tenant_id = self._current_tenant_id()
        # Hosted/web deployments should prefer cloud-backed log reads.
        prefer_cloud = self._prefer_cloud_reads() if prefer_cloud_reads is None else bool(prefer_cloud_reads)
        if prefer_cloud:
            cloud_rows = self._fetch_log_rows_from_cloud(fetch_lim)
            if cloud_rows:
                return self._filter_rows_by_edge(cloud_rows, edge_filter)[:lim]

        # 2026-11-03: a READ. It used to take the store's global lock, so it waited behind every write - and a write waits up to 10 s for SQLite. Reads run on the read-only handle and never wait for a writer (WAL).
        with self._connect_readonly() as conn:
            # ORDER BY ts_utc DESC walks idx_logs_tenant_ts in order.
            rows = conn.execute(
                """
                SELECT tenant_id, ts_utc, level, category, message, gateway_id, gateway_name, device_name, database_name
                FROM app_logs
                WHERE tenant_id = ?
                ORDER BY ts_utc DESC
                LIMIT ?
                """,
                (tenant_id, fetch_lim),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "ts": r["ts_utc"],
                    "tenant_id": str(r["tenant_id"] or tenant_id),
                    "level": r["level"] or "info",
                    "category": r["category"] or "system",
                    "message": r["message"] or "",
                    "gateway_id": r["gateway_id"] or "",
                    "gateway_name": r["gateway_name"] or "",
                    "device_name": r["device_name"] or "",
                    "database_name": r["database_name"] or "",
                }
            )
        out = self._filter_rows_by_edge(out, edge_filter)
        if not out:
            cloud_rows = self._fetch_log_rows_from_cloud(fetch_lim)
            if cloud_rows:
                return self._filter_rows_by_edge(cloud_rows, edge_filter)[:lim]
        return out[:lim]

    def get_mirror_check(self) -> dict[str, Any]:
        tenant_id = self._current_tenant_id()
        now = self._utc_now()
        result: dict[str, Any] = {
            "tenant_id": tenant_id,
            "checked_utc": now,
            "strict_cloud_mirror": bool(self._strict_cloud_mirror),
            "local": {},
            "cloud": {},
            "ok": False,
            "message": "",
        }

        with self._lock:
            with self._connect() as conn:
                l_hist = conn.execute(
                    """
                    SELECT COALESCE(MAX(id),0) AS max_id,
                           COALESCE(MAX(ts_utc),'') AS max_ts,
                           COUNT(*) AS c
                    FROM historian_readings
                    WHERE tenant_id = ?
                    """,
                    (tenant_id,),
                ).fetchone()
                l_logs = conn.execute(
                    """
                    SELECT COALESCE(MAX(id),0) AS max_id,
                           COALESCE(MAX(ts_utc),'') AS max_ts,
                           COUNT(*) AS c
                    FROM app_logs
                    WHERE tenant_id = ?
                    """,
                    (tenant_id,),
                ).fetchone()
        result["local"] = {
            "historian": {
                "max_local_id": int(l_hist["max_id"] or 0),
                "rows": int(l_hist["c"] or 0),
                "latest_ts": str(l_hist["max_ts"] or ""),
            },
            "logs": {
                "max_local_id": int(l_logs["max_id"] or 0),
                "rows": int(l_logs["c"] or 0),
                "latest_ts": str(l_logs["max_ts"] or ""),
            },
        }

        cloud = self._get_cloud_database_target()
        if not cloud:
            result["message"] = "No cloud target configured."
            return result

        try:
            from sqlalchemy import text  # type: ignore
        except Exception as exc:
            result["message"] = f"SQLAlchemy unavailable: {exc}"
            return result

        schema = str(cloud.get("schema") or "public")
        try:
            engine, target_key = self._get_or_create_cloud_engine(cloud, schema)
            try:
                self._ensure_cloud_schema_once(engine, schema, target_key)
            except Exception:
                pass
            with engine.begin() as c:
                c_hist = c.execute(
                    text(
                        f"""
                        SELECT COALESCE(MAX(local_id),0) AS max_local_id,
                               COALESCE(MAX(ts_utc)::text,'') AS max_ts,
                               COUNT(*) AS c
                        FROM "{schema}"."historian_readings"
                        WHERE tenant_id = :tenant
                        """
                    ),
                    {"tenant": tenant_id},
                ).mappings().first()
                c_logs = c.execute(
                    text(
                        f"""
                        SELECT COALESCE(MAX(local_id),0) AS max_local_id,
                               COALESCE(MAX(ts_utc)::text,'') AS max_ts,
                               COUNT(*) AS c
                        FROM "{schema}"."app_logs"
                        WHERE tenant_id = :tenant
                        """
                    ),
                    {"tenant": tenant_id},
                ).mappings().first()
                c_plc = c.execute(
                    text(
                        f"""
                        SELECT COALESCE(MAX(local_id),0) AS max_local_id,
                               COALESCE(MAX(ts_utc)::text,'') AS max_ts,
                               COUNT(*) AS c
                        FROM "{schema}"."plc_readings"
                        WHERE tenant_id = :tenant
                        """
                    ),
                    {"tenant": tenant_id},
                ).mappings().first()
        except Exception as exc:
            result["message"] = f"Cloud mirror check failed: {exc}"
            return result

        cloud_hist_max = int((c_hist or {}).get("max_local_id") or 0)
        cloud_logs_max = int((c_logs or {}).get("max_local_id") or 0)
        local_hist_max = int(result["local"]["historian"]["max_local_id"])
        local_logs_max = int(result["local"]["logs"]["max_local_id"])
        hist_gap = max(0, local_hist_max - cloud_hist_max)
        logs_gap = max(0, local_logs_max - cloud_logs_max)

        result["cloud"] = {
            "historian": {
                "max_local_id": cloud_hist_max,
                "rows": int((c_hist or {}).get("c") or 0),
                "latest_ts": str((c_hist or {}).get("max_ts") or ""),
            },
            "logs": {
                "max_local_id": cloud_logs_max,
                "rows": int((c_logs or {}).get("c") or 0),
                "latest_ts": str((c_logs or {}).get("max_ts") or ""),
            },
            "plc_readings": {
                "max_local_id": int((c_plc or {}).get("max_local_id") or 0),
                "rows": int((c_plc or {}).get("c") or 0),
                "latest_ts": str((c_plc or {}).get("max_ts") or ""),
            },
        }
        result["gaps"] = {
            "historian_local_minus_cloud": hist_gap,
            "logs_local_minus_cloud": logs_gap,
        }
        result["ok"] = hist_gap <= int(self._data_sync_batch_size) and logs_gap <= int(self._data_sync_batch_size)
        result["message"] = (
            "Mirror healthy."
            if result["ok"]
            else f"Mirror lag detected: historian gap={hist_gap}, logs gap={logs_gap}"
        )
        return result

    def cleanup_data(self, mode: str, actor: str = "manual") -> Dict[str, Any]:
        mode_clean = str(mode or "").strip().lower()
        now_dt = datetime.now(timezone.utc)
        cutoff: datetime | None
        if mode_clean == "last_hours":
            cutoff = now_dt - timedelta(hours=1)
        elif mode_clean == "last_day":
            cutoff = now_dt - timedelta(days=1)
        elif mode_clean == "last_week":
            cutoff = now_dt - timedelta(days=7)
        elif mode_clean == "last_month":
            cutoff = now_dt - timedelta(days=30)
        elif mode_clean == "period":
            cutoff = now_dt - timedelta(days=90)
        elif mode_clean == "all":
            cutoff = None
        else:
            return {"ok": False, "message": f"Unsupported cleanup mode: {mode}"}

        deleted = {
            "historian_readings": 0,
            "app_logs": 0,
            "historian_agg_minute": 0,
            "historian_agg_hour": 0,
            "historian_agg_day": 0,
        }

        # Operator 2026-06-24: cleanup operates across ALL tenants on
        # this edge — it's a local admin action, not a tenant-scoped
        # one. The previous tenant-scoped DELETE left rows owned by
        # other tenants (e.g. a previous activation under
        # tenant-cust-XXXX, or rows tagged 'default' before scope was
        # introduced) untouched, so a user-reported "wipe" left 692k
        # historian rows in place. For "all" we drop the tenant
        # filter; for time-based modes we still drop it because the
        # cutoff alone is the right scope for "clean up old data".
        with self._lock:
            with self._connect() as conn:
                if cutoff is None:
                    deleted["historian_readings"] = int(conn.execute("DELETE FROM historian_readings").rowcount or 0)
                    deleted["app_logs"] = int(conn.execute("DELETE FROM app_logs").rowcount or 0)
                    deleted["historian_agg_minute"] = int(conn.execute("DELETE FROM historian_agg_minute").rowcount or 0)
                    deleted["historian_agg_hour"] = int(conn.execute("DELETE FROM historian_agg_hour").rowcount or 0)
                    deleted["historian_agg_day"] = int(conn.execute("DELETE FROM historian_agg_day").rowcount or 0)
                else:
                    cutoff_text = cutoff.strftime("%Y-%m-%d %H:%M:%S")
                    deleted["historian_readings"] = int(conn.execute("DELETE FROM historian_readings WHERE ts_utc < ?", (cutoff_text,)).rowcount or 0)
                    deleted["app_logs"] = int(conn.execute("DELETE FROM app_logs WHERE ts_utc < ?", (cutoff_text,)).rowcount or 0)
                    deleted["historian_agg_minute"] = int(conn.execute("DELETE FROM historian_agg_minute WHERE bucket_utc < ?", (cutoff_text,)).rowcount or 0)
                    deleted["historian_agg_hour"] = int(conn.execute("DELETE FROM historian_agg_hour WHERE bucket_utc < ?", (cutoff_text,)).rowcount or 0)
                    deleted["historian_agg_day"] = int(conn.execute("DELETE FROM historian_agg_day WHERE bucket_utc < ?", (cutoff_text,)).rowcount or 0)
                # Reclaim the freed pages so the file shrinks on disk.
                # Without VACUUM the SQLite file stays the same size
                # even after a full delete, which makes "Delete Data"
                # look like a no-op to anyone watching disk usage.
                try:
                    conn.execute("VACUUM")
                except Exception:
                    pass

        summary = (
            f"Cleanup '{mode_clean}' complete by {actor}. "
            f"Deleted readings={deleted['historian_readings']}, logs={deleted['app_logs']}, "
            f"agg_min={deleted['historian_agg_minute']}, agg_hour={deleted['historian_agg_hour']}, agg_day={deleted['historian_agg_day']}."
        )
        return {"ok": True, "message": summary, "deleted": deleted}
