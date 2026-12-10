import asyncio
from app.services import historian_filter as _hf
import json
import logging
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set
from urllib.parse import quote_plus

# Operator 2026-06-23: dedicated logger for the gateway worker so every
# operationally-relevant transition lands in backend.log with a stable
# tag. The user invariant is "a healthy gateway never stops without a
# logged reason" — the only way to honor that is to write a log line
# for EVERY stop / error / restart from inside the worker.
_GW_LOG = logging.getLogger("trustnode.gateway")

#: Wait before the next Allen-Bradley connect after 1, 2, 3, 4, 5+ consecutive
#: failed cycles. A single dropped read still retries on the next cycle; a
#: controller that is down is asked twice a minute, not once a second with a
#: full symbol-table upload each time (customer backend.log, 2026-12-07).
_AB_BACKOFF_S = (0.0, 2.0, 5.0, 15.0, 30.0)
#: A failed route's backplane status is asked at most this often per route.
_AB_ROUTE_DETAIL_TTL_S = 300.0

# ---------------------------------------------------------------- session budget
# 2026-12-08: the dev controller (1769-L33ER) took a non-recoverable major
# fault (Type 01 Code 61) after a burst of CIP sessions from a throughput test
# - four workers connecting at once, each uploading the tag table, plus a
# second driver forward-opening on top. Its last answers before the fault were
# "Forward open failed": the connection table was full. A controller's
# connection budget is small and a plant controller must never be driven
# there by this edge. Every CIP session this process opens to a controller
# goes through ONE gate: at most _AB_SESSIONS_PER_MIN new sessions a minute
# to one host, at most _AB_SESSIONS_MAX_OPEN held open at once. A refusal is
# a clear error on our side; it never reaches the controller.
_AB_SESSIONS_PER_MIN = max(2, int(os.environ.get("TRUSTNODE_AB_SESSIONS_PER_MINUTE", "15") or "15"))
_AB_SESSIONS_MAX_OPEN = max(1, int(os.environ.get("TRUSTNODE_AB_SESSIONS_MAX_OPEN", "8") or "8"))
_ab_budget_lock = threading.Lock()
_ab_session_attempts: Dict[str, "deque[float]"] = {}
_ab_sessions_open: Dict[str, int] = {}


def _ab_host(path: str) -> str:
    return str(path or "").split("/", 1)[0].strip().lower()


def ab_session_attempt(path: str, purpose: str = "read") -> None:
    """Call before opening ANY CIP session to `path`'s controller.
    Raises RuntimeError, naming the budget, when this process would exceed
    it. Counts the attempt (a failed open still cost the controller a
    session)."""
    host = _ab_host(path)
    now = time.monotonic()
    with _ab_budget_lock:
        dq = _ab_session_attempts.setdefault(host, deque())
        while dq and now - dq[0] > 60.0:
            dq.popleft()
        held = int(_ab_sessions_open.get(host, 0))
        if held >= _AB_SESSIONS_MAX_OPEN:
            raise RuntimeError(
                f"connection budget: {held} sessions already open to {host} from this edge ({purpose} refused). "
                f"A controller faults when its connection table fills - reduce the gateways polling it."
            )
        if len(dq) >= _AB_SESSIONS_PER_MIN:
            wait = 60.0 - (now - dq[0])
            raise RuntimeError(
                f"connection budget: {len(dq)} new sessions to {host} in the last minute ({purpose} refused); "
                f"next allowed in {int(wait + 0.999)}s"
            )
        dq.append(now)


def ab_session_opened(path: str) -> None:
    host = _ab_host(path)
    with _ab_budget_lock:
        _ab_sessions_open[host] = int(_ab_sessions_open.get(host, 0)) + 1


def ab_session_closed(path: str) -> None:
    host = _ab_host(path)
    with _ab_budget_lock:
        _ab_sessions_open[host] = max(0, int(_ab_sessions_open.get(host, 0)) - 1)


def ab_session_budget_reset() -> None:
    """Tests only."""
    with _ab_budget_lock:
        _ab_session_attempts.clear()
        _ab_sessions_open.clear()


def _ab_slot_probe_wanted(route_errors: List[str]) -> bool:
    """True when the default routes failed the way a wrong SLOT fails: the
    device answered (so it is not unreachable) but held no controller tags,
    or the backplane said the slot is empty / not routable."""
    text = " | ".join(route_errors).lower()
    if "no controller-scoped tags" in text:
        return True
    # Routing statuses only. The bare "Connection failure" prefix also heads
    # "Unconnected request timed out" from a busy controller that IS in slot
    # 0 - probing other slots on that would be a wrong diagnosis.
    return any(k in text for k in ("link address", "path destination unknown", "port not available",
                                   "invalid segment", "wrong module"))


_AB_LIBRARY_NAMES = re.compile(r"pycomm3|pylogix|LogixDriver", re.IGNORECASE)


def _ab_public_error(text: str) -> str:
    """A fault as the operator should read it: what the device said, not
    which library said it. The library names stay in the backend log."""
    return _AB_LIBRARY_NAMES.sub("driver", str(text or ""))


def _ab_controller_spelling(name: str, tag_table: dict, lower_cache: dict):
    """`name` as the controller spells it, or None when its base tag is not in
    `tag_table` under any case.

    Logix tag names are case-insensitive; pycomm3 resolves a read against the
    uploaded table with a plain dict lookup, which is not. So a configured
    'trustnode.status' has to reach it as 'Trustnode.Status' or it fails with
    "Tag doesn't exist". Array subscripts and element counts stay attached to
    their segment, a trailing bit index is kept, and a name that already
    matches comes back unchanged. `lower_cache` is filled only when a segment
    does not match exactly, so the common case costs a dict lookup.
    """
    text = str(name or "").strip()
    if not text:
        return None

    def _split(seg: str):
        cut = min([i for i in (seg.find("["), seg.find("{")) if i >= 0] or [len(seg)])
        return seg[:cut], seg[cut:]

    def _find(key: str, table: dict, cache_key):
        if key in table:
            return key
        idx = lower_cache.get(cache_key)
        if idx is None:
            idx = {}
            for k in table:
                idx.setdefault(str(k).lower(), k)
            lower_cache[cache_key] = idx
        return idx.get(key.lower())

    segs = text.split(".")
    base_n = 2 if (segs[0].lower().startswith("program:") and len(segs) >= 2) else 1
    base_name, base_sub = _split(".".join(segs[:base_n]))
    hit = _find(base_name, tag_table, "")
    if hit is None:
        return None
    out = [hit + base_sub]
    info = tag_table.get(hit) or {}
    rest = segs[base_n:]
    for i, seg in enumerate(rest):
        if seg.isdigit():                       # bit index: Tag.3
            out.append(seg)
            continue
        dt = info.get("data_type") if isinstance(info, dict) else None
        members = dt.get("internal_tags") if isinstance(dt, dict) else None
        if not isinstance(members, dict):
            out.extend(rest[i:])                # not a struct: let the read say so
            break
        m_name, m_sub = _split(seg)
        m_hit = _find(m_name, members, id(members))
        if m_hit is None:
            out.extend(rest[i:])                # unknown member: the read reports it per tag
            break
        out.append(m_hit + m_sub)
        info = members.get(m_hit) or {}
    return ".".join(out)

from app.services import file_sinks as _file_sinks
from app.models import GatewayConfig, GatewayReading, GatewayStatus
from app.opcua_utils import resolve_requested_nodes, split_requested_identifiers
from app.tenant import normalize_tenant_id


class _SafeDict(dict):
    """str.format_map() default: an unknown placeholder renders as the
    literal "{name}" rather than raising KeyError. Lets the custom CSV
    format string survive operator typos without crashing the poll
    cycle — they just see the literal token in their file and fix it."""
    def __missing__(self, key: str) -> str:  # type: ignore[override]
        return "{" + key + "}"


def _utc_str_to_local_iso(ts_utc: str) -> str:
    """Convert a UTC timestamp string into the operator's local ISO string.

    Accepts the formats this codebase emits ("YYYY-MM-DD HH:MM:SS.fff" and
    ISO 8601 with optional "Z"/+00:00). Returns the original string if it
    cannot be parsed so callers always get *something* in the column —
    silently dropping the cell would be worse than printing the UTC value.
    """
    raw = str(ts_utc or "").strip()
    if not raw:
        return ""
    cand = raw.replace("Z", "+00:00") if raw.endswith("Z") else raw
    parsed: datetime | None = None
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            parsed = datetime.strptime(cand.split("+", 1)[0], fmt)
            break
        except Exception:
            continue
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(cand)
        except Exception:
            return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    except Exception:
        return raw


def _dist_health() -> Dict[str, Any]:
    """Distribution-thread health, or an empty dict when the v2 engine is off.

    Cheap (plain attribute reads), so it is safe to touch on every
    /api/plc/gateways/status call."""
    try:
        from app.services.collection_engine import engine_v2, engine_v2_enabled
        if not engine_v2_enabled():
            return {}
        return engine_v2.distribution_health() or {}
    except Exception:
        return {}


def _dist_stalled_s() -> float:
    try:
        return float(_dist_health().get("stalled_s") or 0.0)
    except Exception:
        return 0.0


def _dist_restarts() -> int:
    try:
        return int(_dist_health().get("restarts") or 0)
    except Exception:
        return 0


def _dist_stage():
    try:
        return str(_dist_health().get("stage") or "") or None
    except Exception:
        return None


_FILE_SINK_ENGINES = ("csv_file", "txt_file", "xlsx_file")


def _saved_sink(conn: Dict[str, Any]) -> Dict[str, Any]:
    """A saved connection as the worker receives it - field for field what
    the app's own Start payload sends (App.jsx toSink)."""
    c = conn or {}

    def _num(v: Any) -> float:
        try:
            return float(v or 0) or 0
        except Exception:
            return 0
    return {
        "id": str(c.get("id") or ""), "name": str(c.get("name") or ""), "engine": c.get("engine"),
        "host": str(c.get("host") or ""), "port": int(_num(c.get("port"))),
        "database": str(c.get("database") or ""), "username": str(c.get("username") or ""),
        "password": c.get("password") or "", "sqlite_path": str(c.get("sqlite_path") or ""),
        "file_path": str(c.get("file_path") or ""), "legacy_url": str(c.get("legacy_url") or ""),
        "legacy_api_token": str(c.get("legacy_api_token") or ""), "source": str(c.get("source") or ""),
        "site": str(c.get("site") or ""), "area": str(c.get("area") or ""),
        "equipment": str(c.get("equipment") or ""), "schema": str(c.get("schema") or "public"),
        "table": str(c.get("table") or "plc_readings"), "tls": bool(c.get("tls")),
        "tag_filters": [str(t).strip() for t in (c.get("tag_filters") or []) if str(t or "").strip()],
        "gateway_filters": [str(g).strip() for g in (c.get("gateway_filters") or []) if str(g or "").strip()],
        "csv_format": str(c.get("csv_format") or ""), "csv_header": str(c.get("csv_header") or ""),
        "export_interval_s": _num(c.get("export_interval_s")),
        "rollover": str(c.get("rollover") or "none"), "layout": str(c.get("layout") or "long"),
        "max_file_mb": _num(c.get("max_file_mb")),
        # 2026-11-16: the data filter - a cycle is exported only when other
        # tags read at the same time meet the conditions (historian_filter).
        "data_filter": _hf.parse_filter(c.get("data_filter")),
    }


# 2026-11-16: a sink's data filter may name a tag of ANOTHER gateway; it is
# read from the manager's live cache (the collection gate's own values).
_LIVE_MANAGER: "PLCManager | None" = None


def _live_value_of(gateway_id: str, tag: str) -> Any:
    m = _LIVE_MANAGER
    if m is None:
        return None
    entry = m.global_live_values.get(f"{gateway_id}::{tag}")
    return entry.get("value") if isinstance(entry, dict) else None


def saved_gateway_sinks(gw: Dict[str, Any], db_rows: List[Dict[str, Any]]) -> tuple:
    """(primary_sink, all_sinks) for a gateway restarted from its SAVED config.

    2026-11-16: the boot auto-resume and the supervisor each rebuilt the sink
    by hand - the primary connection only, with layout, filters, row format,
    rate and rollover reset - so after any restart a CSV export lost its
    "one row per timestamp" layout and every PARALLEL export (a second CSV, a
    SQLite copy) stopped receiving rows until someone pressed Start. This is
    the app's own Start rule (buildGatewayRuntimePayload): the gateway's
    connection, else the first SQLite, else the local default; plus every
    enabled connection marked "use for gateways" that is a file or SQLite.
    Each export keeps its own gateway/tag selection and layout."""
    rows = [d for d in (db_rows or []) if isinstance(d, dict)]
    db_id = str((gw or {}).get("database_id") or "")
    primary = next((d for d in rows if str(d.get("id") or "") == db_id), None) if db_id else None
    if primary is None:
        primary = next((d for d in rows if str(d.get("engine") or "").lower() == "sqlite"), None)
    if primary is None:
        primary = {"id": "local-sqlite-default", "name": "Local SQLite", "engine": "sqlite",
                   "sqlite_path": "./data/trustnode_app_store.db", "table": "plc_readings"}
    sinks = [_saved_sink(primary)]
    for d in rows:
        if str(d.get("id") or "") == str(primary.get("id") or ""):
            continue
        if d.get("enabled") is False or d.get("use_gateway") is False:
            continue
        engine = str(d.get("engine") or "").lower()
        if engine in _FILE_SINK_ENGINES or engine == "sqlite":
            sinks.append(_saved_sink(d))
    return sinks[0], sinks


class GatewayWorker:
    def __init__(
        self,
        gateway_id: str,
        config: GatewayConfig,
        db_sink: Dict[str, Any] | None,
        db_sinks: List[Dict[str, Any]] | None = None,
        collection_gate_cb=None,
    ) -> None:
        self.gateway_id = gateway_id
        self.config = config
        self.db_sink = db_sink or None
        self.db_sinks = self._normalize_db_sinks(db_sink, db_sinks)
        self._collection_gate_cb = collection_gate_cb
        self.running = False
        self.last_error: str | None = None
        self.latest_readings: List[GatewayReading] = []
        self._task: asyncio.Task | None = None

        # 2026-07-15 (COLLECTION ISOLATION): a DEDICATED thread pool for this
        # gateway's blocking collection I/O (PLC reads + historian writes). These
        # used to run on asyncio's DEFAULT threadpool, which is SHARED with every
        # other sync route — including control-plane/Supabase calls. When those
        # cloud calls exhausted the shared pool (observed: ~223 threads blocked,
        # health/re-check hung), the PLC read + historian write couldn't get a
        # worker either, so collection STALLED even while the gateway said
        # "Running" (real symptom: historian gaps). Giving collection its own
        # small executor guarantees it can NEVER be starved by unrelated cloud
        # work. Created lazily; a few workers per gateway is plenty (read + write
        # + buffer flush overlap at most).
        self._collection_executor: ThreadPoolExecutor | None = None
        self._collection_executor_lock = threading.Lock()

        # SEPARATE pool for persistence (sink writes / outbox enqueue). Persist
        # must NEVER share slots with the PLC read: if a sink write parks (locked
        # DB, slow remote), a shared pool would starve the read and stall the
        # whole loop — the "running but no data" failure. Keeping persist on its
        # own 2-slot pool means the worst a wedged persist can do is delay the
        # NEXT persist; the read cycle keeps advancing and charts keep updating.
        self._persist_executor: ThreadPoolExecutor | None = None

        self._db_engine = None
        self._db_engine_key = ""
        self._db_schema_ready_key = ""
        self._buffer_engine = None
        self._buffer_engine_key = ""

        self.db_write_count = 0
        self.db_last_write_utc: str | None = None
        # Durable local-historian commits (stamped by StorageWriterV2 / the
        # legacy historian flush) — independent of the distribution path.
        self.historian_write_count = 0
        self.historian_last_write_utc: str | None = None
        # Distribution/sink writes: the same events db_write_count counts.
        self.sink_write_count = 0
        self.sink_last_write_utc: str | None = None
        self.db_last_error: str | None = None
        self.db_pending_count = 0
        self.collection_blocked = False
        self.collection_block_reason: str | None = None
        # Monotonic timestamp captured each time the worker is (re)started.
        # During the first few seconds after start, transient PLC-handshake
        # errors are common and self-recover on the next cycle; we suppress
        # them so the dashboard doesn't paint "Device Fails" for a healthy
        # gateway during normal warm-up.
        self._startup_started_monotonic = 0.0
        self._startup_grace_seconds = float(
            os.environ.get("TRUSTNODE_STARTUP_GRACE_SECONDS", "8.0") or "8.0"
        )
        self._remote_flush_inflight = False
        self._remote_flush_lock = threading.Lock()
        self._remote_last_flush_started_monotonic = 0.0
        self._remote_last_pending_probe_monotonic = 0.0
        self._remote_flush_min_interval_seconds = max(
            0.05, float(os.environ.get("TRUSTNODE_REMOTE_FLUSH_MIN_SECONDS", "0.15") or "0.15")
        )
        self._remote_pending_probe_seconds = max(
            0.25, float(os.environ.get("TRUSTNODE_REMOTE_PENDING_PROBE_SECONDS", "2.0") or "2.0")
        )
        self._ab_preferred_path: str | None = None
        self._ab_pycomm3_client = None
        self._ab_pycomm3_path: str | None = None
        # Guards LogixDriver creation. The startup prewarm thread and the run
        # loop's first cycle both call _ensure_ab_pycomm3_client concurrently;
        # without this they each open a connection and fetch the tag database
        # twice.
        self._ab_connect_lock = threading.Lock()
        # 2026-12-07, from a customer edge: a controller that failed every
        # cycle was reconnected every second, each time with a full symbol
        # table upload. After consecutive failures the next attempt waits
        # (_AB_BACKOFF_S); one successful cycle resets it. The cause is kept
        # so a skipped cycle, and a watchdog restart, can still name it.
        self._ab_fail_count = 0
        self._ab_backoff_until = 0.0
        self._ab_last_error = ""
        # 2026-12-08, from a customer log: the first driver failed to connect
        # on both default routes every cycle, the second read all 54 tags,
        # and because the cycle succeeded nothing remembered that - two
        # failed connects and about a second of read time per cycle, forever.
        # The driver that read last cycle is tried first; the other is the
        # fallback. Whichever reads becomes the preference.
        self._ab_driver_pref = "pycomm3"
        # Both drivers failing the default routes the way a WRONG SLOT fails
        # (the device answers, the backplane has no controller there) starts
        # one probe of slots 2-6, one slot per attempt. The slot that answers
        # becomes the preferred route; when none does, the operator is told to
        # put the slot in the address.
        self._ab_probe_slots: list[int] = []
        self._ab_probe_exhausted = False
        # One-shot flag so we log boot->first-row latency exactly once.
        self._first_row_logged = False
        # Wall-clock cap on a single read cycle. Above a healthy ~0.15s cycle,
        # below the 30s stall watchdog, so a hung read self-heals in seconds
        # rather than tripping a restart. Env-tunable; 0 disables the cap.
        try:
            self._read_timeout_s = float(
                os.environ.get("TRUSTNODE_READ_TIMEOUT_SECONDS", "8.0") or "8.0"
            )
        except Exception:
            self._read_timeout_s = 8.0
        self._ab_pylogix_client = None
        self._ab_pylogix_ip: str | None = None
        self._ab_pylogix_slot: int | None = None
        # Summary of per-tag failures from the last successful read cycle
        # (some tags BAD, others GOOD). Surfaced in get_status().last_error
        # so the operator can see WHICH tags are unhappy without losing
        # the rest of the cycle.
        self._last_partial_error: str = ""
        # 2026-08-29: consecutive cycles in which EVERY tag came back BAD.
        # The read "succeeds" in that the loop completes and rows are written,
        # so nothing else in the worker notices - but the operator has a
        # gateway that is producing nothing but nulls. Surfaced in last_error
        # once it is a streak rather than a blip.
        self._all_bad_cycles: int = 0
        # Cycles that have produced readings. 0 means the worker exists but
        # has not read anything yet - reported as `starting`, so the UI can
        # say "starting" instead of claiming RUNNING or STOPPED.
        self._cycles_with_readings: int = 0
        # Operator 2026-06-19 (L3b): bounded read-timeout. If a driver
        # call hangs indefinitely (e.g. half-open TCP after a NIC flap),
        # the worker would silently stop collecting forever. We wrap the
        # read in asyncio.wait_for and force a driver-session reset on
        # timeout so the next cycle reconnects. The counter is for
        # observability — surfaced via get_status() in last_error.
        self._stalled_read_cycles: int = 0
        # Operator 2026-06-20: cadence observability. _measured_cycle_ms
        # is the wall-clock duration of the most recent cycle; the streak
        # counts consecutive cycles where measured > 1.5× configured. A
        # streak of 3 triggers a cadence warning in last_error.
        self._measured_cycle_ms: float = 0.0
        self._cycle_overrun_streak: int = 0
        # Operator 2026-06-19 (L3c): per-sink circuit breaker. After N
        # consecutive write errors against the SAME sink (by id) we
        # stop attempting writes to that sink for COOLDOWN_S seconds.
        # Local collection continues unchanged — only the failing sink
        # is paused, preventing a broken Postgres / CSV path from
        # eating CPU on every cycle and drowning the audit log. After
        # cooldown one probe write is allowed; success closes the
        # breaker, failure resets the cooldown.
        self._sink_breaker_fails: Dict[str, int] = {}
        self._sink_breaker_open_until_mono: Dict[str, float] = {}
        self._SINK_BREAKER_THRESHOLD = max(2, int(
            os.environ.get("TRUSTNODE_SINK_BREAKER_THRESHOLD", "5") or "5"
        ))
        self._SINK_BREAKER_COOLDOWN_S = max(5.0, float(
            os.environ.get("TRUSTNODE_SINK_BREAKER_COOLDOWN_SECONDS", "60") or "60"
        ))
        self._opc_resolve_cache_key = ""
        self._opc_resolved_targets: list[tuple[str, str]] = []
        # Persistent OPC-UA client. The previous behaviour was to
        # Client.connect()+disconnect() on every poll, costing 6 round-
        # trips per cycle. Now we cache the session like the AB driver.
        self._opc_client = None
        self._opc_endpoint: str = ""
        self._telemetry_runtime_refresh_monotonic = 0.0
        # Operator 2026-06-23: liveness counter. Bumped on every
        # successful read cycle. get_status().running is computed from
        # this rather than from the bare self.running flag, so a worker
        # whose coroutine is wedged (e.g. blocked in a driver socket
        # read with no exception) reports running=False to the UI and
        # to the supervisor watchdog. Previously `self.running` stayed
        # True forever in that case and the UI showed "RUNNING but no
        # data" — the failure mode observed 2026-06-22.
        self._last_progress_mono: float = 0.0
        self._last_loop_mono: float = 0.0
        # Stall threshold: max(3 × interval_ms, 30 s). Computed per
        # cycle from the live config.
        self._stall_threshold_s: float = 30.0
        # Watchdog restart count for the current PlcManager lifetime,
        # exposed via get_status().restart_count for the UI.
        self.restart_count: int = 0
        self._last_restart_utc: str | None = None

    def set_config(self, config: GatewayConfig) -> None:
        if (
            str(getattr(self.config, "plc_ip", "") or "").strip() != str(getattr(config, "plc_ip", "") or "").strip()
            or str(getattr(self.config, "gateway_type", "") or "").strip().lower()
            != str(getattr(config, "gateway_type", "") or "").strip().lower()
        ):
            self._dispose_gateway_clients()
        if (
            str(getattr(self.config, "opc_url", "") or "").strip() != str(getattr(config, "opc_url", "") or "").strip()
            or list(getattr(self.config, "tags", []) or []) != list(getattr(config, "tags", []) or [])
        ):
            self._opc_resolve_cache_key = ""
            self._opc_resolved_targets = []
        self.config = config

    def _normalize_db_sinks(
        self, db_sink: Dict[str, Any] | None, db_sinks: List[Dict[str, Any]] | None
    ) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for sink in [db_sink, *((db_sinks or []))]:
            if not isinstance(sink, dict):
                continue
            engine = str(sink.get("engine") or "").strip().lower()
            if not engine:
                continue
            key = (
                f"{engine}|{str(sink.get('id') or '').strip()}|"
                f"{str(sink.get('host') or '').strip().lower()}|{int(sink.get('port') or 0)}|"
                f"{str(sink.get('database') or '').strip().lower()}|"
                f"{str(sink.get('file_path') or '').strip().lower()}|"
                f"{str(sink.get('sqlite_path') or '').strip().lower()}"
            )
            if key in seen:
                continue
            seen.add(key)
            out.append(dict(sink))
        return out

    def set_db_sink(
        self, db_sink: Dict[str, Any] | None, db_sinks: List[Dict[str, Any]] | None = None
    ) -> None:
        self.db_sink = db_sink or None
        self.db_sinks = self._normalize_db_sinks(db_sink, db_sinks)
        self.db_write_count = 0
        self.db_last_write_utc = None
        self.sink_write_count = 0
        self.sink_last_write_utc = None
        self.db_last_error = None
        self.db_pending_count = 0
        with self._remote_flush_lock:
            self._remote_flush_inflight = False
            self._remote_last_flush_started_monotonic = 0.0
            self._remote_last_pending_probe_monotonic = 0.0
        self._dispose_db_engine()

    def set_collection_gate_cb(self, cb) -> None:
        self._collection_gate_cb = cb

    async def start(self, emit_event) -> None:
        if self.running:
            return
        self.running = True
        # Clear errors and counters from the previous run so the UI doesn't
        # paint a stale "Device Fails" / "DB Fails" badge between this start
        # and the first successful read cycle. The startup_started_monotonic
        # marker lets `_run_loop` suppress transient first-cycle errors for a
        # short grace window (slow PLC handshakes / first OPC session setup).
        self.last_error = None
        self.db_last_error = None
        self.collection_blocked = False
        self.collection_block_reason = None
        self._ab_fail_count = 0
        self._ab_backoff_until = 0.0
        self._ab_last_error = ""
        self._ab_probe_slots = []
        self._ab_probe_exhausted = False
        self._startup_started_monotonic = time.monotonic()
        # Prime the liveness counter so the supervisor doesn't flag a
        # freshly-started worker as stalled before its first cycle
        # completes.
        self._last_progress_mono = time.monotonic()
        _GW_LOG.info(
            "start gateway=%s type=%s ip=%s opc=%s interval=%dms tags=%d",
            self.gateway_id,
            self.config.gateway_type,
            self.config.plc_ip or "",
            self.config.opc_url or "",
            int(self.config.interval_ms or 0),
            len(self.config.tags or []),
        )
        # Operator 2026-06-25: run prewarm in BACKGROUND (was awaited).
        # The user reported the Start button hanging 1-3s, leading to
        # double-clicks that produced AbortError. The prewarm is an
        # optimization (skips the first-cycle handshake cost); it is
        # NOT required for correctness — the run loop's reconnect
        # handles a cold first cycle just fine. Fire-and-forget here
        # so the HTTP /api/plc/gateways/start returns instantly.
        asyncio.create_task(asyncio.to_thread(self._prewarm_client))
        # V2 engine (feature flag): decoupled reader-thread pipeline instead of
        # the asyncio run loop. Requires the manager (for thread-safe WS fanout)
        # — resolved from the bound emit_event callback. Falls back to V1 when
        # the flag is off or the manager can't be resolved.
        try:
            from app.services.collection_engine import engine_v2, engine_v2_enabled
            _mgr = getattr(emit_event, "__self__", None)
            if engine_v2_enabled() and _mgr is not None and hasattr(_mgr, "fanout_threadsafe"):
                _mgr._loop = asyncio.get_running_loop()
                self._task = None
                engine_v2.start_reader(self, _mgr)
                return
        except Exception as exc:
            _GW_LOG.warning("V2 engine start failed (%s) — falling back to V1 loop", exc)
        self._task = asyncio.create_task(self._run_loop(emit_event))

        def _on_run_loop_done(t: "asyncio.Task[Any]", gid: str = self.gateway_id) -> None:
            # Invariant A: a run-loop coroutine that exits — for ANY
            # reason — must leave a log line. Previously a silently-
            # returning loop produced 18 h of zero rows with nothing in
            # the log. With this callback the supervisor, the operator,
            # and the postmortem reader all see the exit cause.
            try:
                if t.cancelled():
                    _GW_LOG.info("run-loop-exit gateway=%s reason=cancelled", gid)
                    return
                exc = t.exception()
                if exc is not None:
                    _GW_LOG.error(
                        "run-loop-exit gateway=%s reason=exception exc=%s: %s",
                        gid, type(exc).__name__, exc,
                    )
                    return
                _GW_LOG.info("run-loop-exit gateway=%s reason=clean-return", gid)
            except Exception:
                # Defensive only — never let the callback itself die
                # silently and rob us of the postmortem.
                pass

        self._task.add_done_callback(_on_run_loop_done)

    async def stop(self) -> None:
        # Operator 2026-06-18: reverted to the original simple stop. The
        # short-lived bounded-join optimization shipped earlier today
        # appeared to interact badly with the AB driver and broke active
        # customer setups. Keeping the original "await self._task" until
        # the start/stop latency issue can be diagnosed against a live
        # machine — correctness wins over speed here.
        if not self.running:
            return
        self.running = False
        # Invariant A: every stop must leave a logged reason. The
        # explicit "operator/manager stop" reason is set here; watchdog
        # restarts log their own reason via the supervisor before they
        # call stop().
        _GW_LOG.info(
            "stop gateway=%s reason=requested last_error=%r writes=%d",
            self.gateway_id, self.last_error, int(self.db_write_count or 0),
        )
        with self._remote_flush_lock:
            self._remote_flush_inflight = False
        # V2 engine: stop the reader thread (no-op when V2 never started).
        try:
            from app.services.collection_engine import engine_v2
            engine_v2.stop_reader(self.gateway_id)
        except Exception:
            pass
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        self._dispose_gateway_clients()
        # 2026-07-15: tear down the dedicated collection executor so a stopped/
        # restarted gateway doesn't leak its thread pool. Non-blocking: don't wait
        # on in-flight writes (they finish on their own daemon threads).
        try:
            ex = self._collection_executor
            self._collection_executor = None
            if ex is not None:
                ex.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass
        try:
            pex = self._persist_executor
            self._persist_executor = None
            if pex is not None:
                pex.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass

    def is_stalled(self) -> tuple[bool, float]:
        """True iff the worker is supposed to be running but hasn't
        made progress within the configured stall window. Returns
        (stalled, idle_seconds).

        A worker that never completed its first cycle (and is still
        inside the startup grace window) is NOT considered stalled —
        the watchdog must not restart a worker that is simply slow to
        connect for the first time.
        """
        if not self.running:
            return (False, 0.0)
        last = self._last_progress_mono or 0.0
        if last <= 0.0:
            return (False, 0.0)
        idle = time.monotonic() - last
        threshold = max(5.0, float(self._stall_threshold_s or 30.0))
        return (idle > threshold, idle)

    def is_hung(self) -> tuple[bool, float]:
        """(hung, seconds) - the RUN LOOP stopped iterating.

        2026-12-10, measured on the dev edge: the watchdog restarted on
        is_stalled() ("no successful read for 30 s"), so a worker cleanly
        failing against a controller that was down - logging the fault every
        cycle and backing off - was torn down 253 times in four hours. Every
        restart reset its backoff and reopened connections, the connection
        budget filled, and the gateway never got back to a normal read. A
        restart helps only a loop that is stuck; a worker that iterates and
        fails is doing its job. is_stalled() still drives the status the
        operator sees ("not collecting")."""
        if not self.running:
            return (False, 0.0)
        last = self._last_loop_mono or 0.0
        if last <= 0.0:
            return self.is_stalled()
        idle = time.monotonic() - last
        threshold = max(5.0, float(self._stall_threshold_s or 30.0))
        return (idle > threshold, idle)

    def get_status(self) -> GatewayStatus:
        # Compute a "healthy-running" flag from the liveness counter so
        # the UI never sees the contradiction "running=True but no fresh
        # rows" that the customer hit on 2026-06-22. The bare
        # self.running flag is now an *intent* flag (the worker is
        # supposed to be running); the supervisor watchdog converts
        # intent + liveness into an honest report.
        stalled, _idle = self.is_stalled()
        effective_running = bool(self.running and not stalled)
        last_error = self.last_error
        if stalled and (not last_error or "stalled" not in last_error.lower()):
            last_error = (
                f"Worker stalled — no read cycle completed for "
                f"{_idle:.0f}s (threshold {self._stall_threshold_s:.0f}s). "
                f"Supervisor will restart it."
            )
        return GatewayStatus(
            running=effective_running,
            gateway_type=self.config.gateway_type,
            plc_ip=self.config.plc_ip,
            interval_ms=self.config.interval_ms,
            tags=self.config.tags,
            last_error=last_error,
            all_bad_cycles=int(getattr(self, "_all_bad_cycles", 0) or 0),
            starting=bool(self.running and int(getattr(self, "_cycles_with_readings", 0) or 0) == 0),
            db_sink_engine=(self.db_sink or {}).get("engine"),
            db_write_count=self.db_write_count,
            db_last_write_utc=self.db_last_write_utc,
            db_last_error=self.db_last_error,
            db_pending_count=self.db_pending_count,
            collection_blocked=self.collection_blocked,
            collection_block_reason=self.collection_block_reason,
            historian_write_count=self.historian_write_count,
            historian_last_write_utc=self.historian_last_write_utc,
            sink_write_count=self.sink_write_count,
            sink_last_write_utc=self.sink_last_write_utc,
            distribution_stalled_s=_dist_stalled_s(),
            distribution_stage=_dist_stage(),
            distribution_restarts=_dist_restarts(),
            last_check_utc=getattr(self, "_last_check_utc", None),
        )

    def _get_collection_executor(self) -> ThreadPoolExecutor:
        """Lazily create this gateway's DEDICATED collection thread pool.
        max_workers=3 covers the overlap of read + write + buffer-flush; kept
        small on purpose so it isn't a resource hog per gateway."""
        if self._collection_executor is None:
            with self._collection_executor_lock:
                if self._collection_executor is None:
                    self._collection_executor = ThreadPoolExecutor(
                        max_workers=3,
                        thread_name_prefix=f"tn-collect-{self.gateway_id[:8]}",
                    )
        return self._collection_executor

    def _record_stage_ms(self, read_ms: float, tel_ms: float, emit_ms: float, per_ms: float) -> None:
        """Phase-1 instrumentation: accumulate per-stage wall times over the
        60-cycle cadence window (sum + max per stage). Read by the cadence
        log line, then reset. Log-only — never raises."""
        try:
            win = getattr(self, "_stage_win", None)
            if win is None:
                win = {"n": 0, "sum": [0.0, 0.0, 0.0, 0.0], "max": [0.0, 0.0, 0.0, 0.0]}
            vals = (read_ms, tel_ms, emit_ms, per_ms)
            win["n"] += 1
            for i, v in enumerate(vals):
                win["sum"][i] += v
                if v > win["max"][i]:
                    win["max"][i] = v
            self._stage_win = win
        except Exception:
            pass

    def _get_persist_executor(self) -> ThreadPoolExecutor:
        """Lazily create this gateway's DEDICATED persistence thread pool,
        SEPARATE from the read pool. A stalled sink write parks a persist
        worker here and NOT a read worker, so the collection cycle keeps
        advancing (and charts keep updating) even while a sink is slow.
        2 workers so one in-flight slow write still leaves room for the next
        batch to enqueue locally without waiting."""
        if self._persist_executor is None:
            with self._collection_executor_lock:
                if self._persist_executor is None:
                    self._persist_executor = ThreadPoolExecutor(
                        max_workers=2,
                        thread_name_prefix=f"tn-persist-{self.gateway_id[:8]}",
                    )
        return self._persist_executor

    async def _run_persist_io(self, fn, *args):
        """Run a blocking persistence call on the DEDICATED persist pool
        (never the read pool). Drop-in async wrapper like `_run_collection_io`."""
        loop = asyncio.get_running_loop()
        executor = self._get_persist_executor()
        if args:
            import functools
            return await loop.run_in_executor(executor, functools.partial(fn, *args))
        return await loop.run_in_executor(executor, fn)

    def _orphan_collection_runtime(self) -> None:
        """Swap in a FRESH executor + connect lock and drop the driver client.

        A hung read/connect thread cannot be cancelled (Python threads), and if
        it hung inside plc.open() it still holds the connect lock. Reusing either
        lets one zombie thread wedge the next cycle — and after 3 they saturate
        the 3-slot pool and the loop can never start again. This retires the
        current pool (the zombie drains into it and dies when its socket finally
        times out) and hands the next cycle a clean slate. Called on read-timeout
        and by the watchdog restart."""
        # FORCE-CLOSE the hung client's socket FIRST. A read stuck in recv()
        # blocks even past the socket timeout in some half-open TCP states, so
        # the zombie thread lives forever — we saw the process reach 237 threads,
        # whose GIL churn starved the event loop so the read-timeout timer and
        # the restarted loop could barely run. shutdown(SHUT_RDWR) makes the
        # blocked recv raise immediately, so the thread exits instead of leaking.
        stale_client = self._ab_pycomm3_client
        stale_opc = self._opc_client
        for label, cli in (("ab", stale_client), ("opc", stale_opc)):
            try:
                raw = getattr(getattr(cli, "_sock", None), "sock", None)
                if raw is not None:
                    import socket as _sk
                    try:
                        raw.shutdown(_sk.SHUT_RDWR)
                    except Exception:
                        pass
                    try:
                        raw.close()
                    except Exception:
                        pass
            except Exception:
                pass
        try:
            with self._collection_executor_lock:
                old_ex = self._collection_executor
                self._collection_executor = None
            if old_ex is not None:
                old_ex.shutdown(wait=False, cancel_futures=False)
        except Exception:
            pass
        # Fresh lock so a zombie still inside plc.open() can't block the next
        # connect; drop the client refs so the next cycle reconnects clean.
        self._ab_connect_lock = threading.Lock()
        try:
            self._ab_pycomm3_client = None
            self._ab_pycomm3_path = None
            self._opc_client = None
        except Exception:
            pass

    async def _run_collection_io(self, fn, *args):
        """Run a BLOCKING collection call (PLC read / historian write) on the
        gateway's DEDICATED executor instead of asyncio's shared default pool, so
        control-plane / cloud slowness can never starve collection. Drop-in
        replacement for `await asyncio.to_thread(fn, *args)`."""
        loop = asyncio.get_running_loop()
        executor = self._get_collection_executor()
        if args:
            import functools
            return await loop.run_in_executor(executor, functools.partial(fn, *args))
        return await loop.run_in_executor(executor, fn)

    async def _run_loop(self, emit_event) -> None:
        # Operator 2026-06-18: reverted the per-cycle asyncio.wait_for
        # wrapper. It was intended as a zombie-defense but the customer
        # reported it broke a previously-working setup (PLCs going
        # offline mid-collection, gateways not advancing
        # last_check_utc). Until we can reproduce and bound the timeout
        # correctly without disturbing healthy reads, we keep the
        # original direct asyncio.to_thread call.
        while self.running:
            cycle_started = time.monotonic()
            # 2026-12-10: the loop is ALIVE while it iterates - a failed read,
            # a backoff wait or a paused gateway included. The watchdog
            # restarts only a loop that stopped iterating (see is_hung).
            self._last_loop_mono = cycle_started
            try:
                # Operator 2026-06-20: matches the 0.0.0.1000 reference exactly.
                # The earlier wait_for wrapper added during L3b had two effects
                # that broke working customer setups: (a) a 30-second floor that
                # was way too long for a sub-second collection cycle to recover
                # from, (b) eager driver-session disposal on timeout that fed
                # back into the next cycle as another timeout. Reference's
                # plain to_thread call is the right shape — the bare `except`
                # at the bottom of the cycle catches any read exception and
                # the next cycle reconnects through `_ensure_ab_pycomm3_client`
                # / `_ensure_opc_client`, which already handle stale sessions.
                # Bound the READ with a wall-clock timeout well above a healthy
                # cycle (~0.15 s) but below the 30 s watchdog, so one hung read
                # self-heals in seconds instead of stalling for 30 s and tripping
                # the restart death-spiral. A prior naive wait_for was reverted
                # because it (a) used a 30 s floor and (b) eagerly disposed the
                # session on EVERY timeout. This version times out fast AND, on
                # timeout, ORPHANS the executor + connect lock so the hung thread
                # can't wedge the next cycle (the same clean-slate the watchdog
                # restart now does), then reconnects. Configurable; 0 disables.
                read_to = self._read_timeout_s
                # Phase-1 instrumentation: wall-clock per pipeline stage, so the
                # cadence log attributes cycle time (read vs telemetry vs emit vs
                # persist) instead of one opaque cycle_ms. Log-only; no behavior.
                _t_read0 = time.monotonic()
                try:
                    if read_to and read_to > 0:
                        readings = await asyncio.wait_for(
                            self._run_collection_io(self._read_from_gateway), timeout=read_to
                        )
                    else:
                        readings = await self._run_collection_io(self._read_from_gateway)
                except asyncio.TimeoutError:
                    # The read thread is hung (half-open socket / slow CIP). Swap
                    # in a fresh executor + connect lock so the zombie thread is
                    # orphaned and drains on its own; drop the client so the next
                    # cycle reconnects. Do NOT stamp progress — this cycle failed.
                    self._orphan_collection_runtime()
                    self.last_error = (
                        f"PLC read exceeded {read_to:.0f}s — session reset, retrying."
                    )
                    _GW_LOG.warning(
                        "read-timeout gateway=%s after=%.0fs — orphaned executor, reconnecting",
                        self.gateway_id, read_to,
                    )
                    # Brief recovery pause scaled to the configured cadence (not a
                    # hard 1s), so a fast gateway retries promptly and a slow one
                    # doesn't spin.
                    _iv = max(0.2, min(2.0, (int(self.config.interval_ms or 1000) / 1000.0)))
                    await asyncio.sleep(_iv)
                    continue
                _read_ms = (time.monotonic() - _t_read0) * 1000.0
                self.latest_readings = readings
                # Liveness stamp — successful read = worker is alive.
                # The supervisor watchdog reads this to decide whether
                # to hard-restart a stalled coroutine. We stamp BEFORE
                # persistence so a slow/dead sink doesn't make a healthy
                # PLC look dead.
                self._last_progress_mono = time.monotonic()
                # ...and the wall-clock "check" the page reads, so a cycle
                # that a trigger then pauses still counts as the worker
                # being alive (status.last_check_utc).
                self._last_check_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                # Surface a non-fatal "some tags are bad" summary from the
                # AB readers, OR clear it on a clean cycle. The UI shows
                # this in the gateway status footer; the historian still
                # records all readings (GOOD + BAD quality).
                partial = getattr(self, "_last_partial_error", "") or ""

                # Every tag BAD, cycle after cycle, means the device is not
                # answering - even though the loop is running and rows are
                # being written. Counting ROWS cannot see this: a BAD row is
                # still a row, which is why historian_write_count climbed past
                # 97 000 on a gateway whose block was physically unplugged.
                if readings:
                    self._cycles_with_readings += 1
                    _good = sum(1 for r in readings
                                if int(getattr(r, "quality", 0) or 0) >= 192)
                    if _good == 0:
                        self._all_bad_cycles += 1
                    else:
                        self._all_bad_cycles = 0
                else:
                    self._all_bad_cycles = 0

                # One bad cycle is a blip - a reboot, a nudged cable, a single
                # timeout. Three in a row is a fault worth naming.
                all_bad_msg = ""
                if self._all_bad_cycles >= 3:
                    _secs = (self._all_bad_cycles
                             * max(0.2, float(self.config.interval_ms or 1000) / 1000.0))
                    _why = ""
                    for r in readings or []:
                        _txt = str(getattr(r, "value_text", "") or "").strip()
                        if _txt:
                            _why = _txt
                            break
                    all_bad_msg = (
                        f"No value read from {self.config.plc_ip or 'the device'} "
                        f"for {self._all_bad_cycles} cycles (~{_secs:.0f}s): every tag is "
                        f"BAD quality. The device may be unreachable - check power, "
                        f"cabling and the network."
                        + (f" Last reason: {_why}" if _why else "")
                    )

                # The all-BAD message wins: "nothing is being read at all" is a
                # bigger fact than "some tags are unhappy".
                self.last_error = all_bad_msg or partial or None
                persisted_local = False
                persisted_edge_record_id: str | None = None
                self._one_time_cycle = False
                if self._collection_gate_cb:
                    collection_allowed, block_reason = self._collection_gate_cb(self.gateway_id, readings)
                    _mgr = getattr(self._collection_gate_cb, "__self__", None)
                    self._one_time_cycle = bool(
                        collection_allowed and _mgr is not None
                        and getattr(_mgr, "one_time_released", {}).get(self.gateway_id))
                else:
                    collection_allowed, block_reason = self._is_collection_allowed(readings)
                self.collection_blocked = not collection_allowed
                self.collection_block_reason = block_reason
                # PAUSED MEANS NOTHING MOVES. 2026-09-03: "when is not
                # running the charts and historian should be paused". A brief
                # 2026-09-02 version published live values while withholding
                # the historian write, so charts scrolled on under a
                # COLLECTION PAUSED badge. The emit_event below still carries
                # collection_block_reason, so the UI can say WHY it stopped -
                # it just carries no new values.
                _t_tel0 = time.monotonic()
                if collection_allowed:
                    # Durable local commit is the definition of successful collection.
                    # If this fails, we keep runtime alive but we do not mark this cycle as collected.
                    try:
                        from app.state import telemetry_service, app_store  # local import avoids circular import timing

                        now_mono = time.monotonic()
                        if now_mono - self._telemetry_runtime_refresh_monotonic >= 10.0:
                            try:
                                # get_bootstrap does a full DB read + JSON decode
                                # and acquires app_store._lock, which a cloud-sync
                                # thread can hold for seconds. Running it INLINE on
                                # the event loop stalled the loop long enough to
                                # trip the wedge-watchdog's "event loop stale" kill
                                # (observed 26 s stalls -> whole process respawned
                                # -> "running but no data"). Offload to a thread.
                                # On the gateway's DEDICATED executor, not the
                                # shared anyio pool — the shared pool is also used
                                # by API handlers + cloud sync and can starve,
                                # queuing this call for 100s of ms and dragging
                                # the cycle over its interval.
                                bootstrap = await self._run_collection_io(
                                    lambda: app_store.get_bootstrap(prefer_cloud_reads=False) or {}
                                )
                                telemetry_service.configure_from_bootstrap(bootstrap)
                            except Exception:
                                pass
                            self._telemetry_runtime_refresh_monotonic = now_mono

                        # DEDICATED executor (not shared anyio pool). This write
                        # gates the chart write below, so shared-pool queuing here
                        # directly delayed every chart update; isolating it keeps
                        # the cycle on-cadence.
                        ok, err, edge_record_id = await self._run_collection_io(
                            lambda: telemetry_service.record_collection_cycle(
                                gateway_id=self.gateway_id,
                                config=self.config,
                                readings=readings,
                                collection_status="ok",
                            )
                        )
                        persisted_local = bool(ok)
                        persisted_edge_record_id = edge_record_id
                        # Metric: time from start() to the FIRST durable row. This
                        # is the true "boot to data" latency — status shows
                        # running well before this, so it's the number that
                        # matters for the "running but no data" complaint.
                        if ok and not self._first_row_logged:
                            self._first_row_logged = True
                            boot0 = self._startup_started_monotonic or 0.0
                            if boot0 > 0:
                                _GW_LOG.info(
                                    "first-row gateway=%s boot_to_first_row=%.2fs",
                                    self.gateway_id, time.monotonic() - boot0,
                                )
                        if not ok:
                            # Telemetry/cloud-outbox write failed. Surface it, but
                            # DO NOT block the cycle: the historian (chart) DB is
                            # independent and healthy, so charts must still get
                            # this sample. Only the cloud outbox missed it (it
                            # re-syncs from the historian). Leaving collection_allowed
                            # True keeps _broadcast writing the chart row.
                            self.last_error = f"Cloud-record write failed: {err}"
                            _GW_LOG.warning(
                                "telemetry-write-fail gateway=%s reason=%s (charts unaffected)",
                                self.gateway_id, err,
                            )
                    except Exception as exc:
                        # Same policy: a telemetry-write exception must not blank
                        # the charts. Log and continue with collection_allowed True.
                        self.last_error = f"Cloud-record write error: {exc}"
                        _GW_LOG.warning(
                            "telemetry-write-exception gateway=%s exc=%s (charts unaffected)",
                            self.gateway_id, exc,
                        )
                _tel_ms = (time.monotonic() - _t_tel0) * 1000.0
                _t_emit0 = time.monotonic()
                await emit_event(
                    {
                        "type": "reading",
                        "gateway_id": self.gateway_id,
                        "collection_allowed": collection_allowed,
                        "persisted_local": persisted_local,
                        "edge_record_id": persisted_edge_record_id,
                        "collection_block_reason": self.collection_block_reason,
                        "status": self.get_status().model_dump(),
                        # PAUSED MEANS NOTHING MOVES (2026-09-03). The event
                        # itself still goes out - the UI needs the status and
                        # the block reason to explain the pause - but it
                        # carries NO readings, so a live chart stops where the
                        # pause began instead of scrolling on underneath a
                        # COLLECTION PAUSED badge.
                        "readings": ([r.model_dump() for r in readings]
                                     if collection_allowed else []),
                    }
                )
                _emit_ms = (time.monotonic() - _t_emit0) * 1000.0
                _per_ms = 0.0
                if collection_allowed:
                    # DB sink writes can be blocking (sqlite/file/remote enqueue).
                    # Execute off-loop AND bound it — a hung sink (locked DB, dead
                    # remote) must not stall the cycle. On timeout we log and move
                    # on; the historian buffer + outbox already retry the data.
                    _t_per0 = time.monotonic()
                    try:
                        # DEDICATED persist pool — a slow/locked sink parks a
                        # persist worker, never a read worker, so the next read
                        # cycle still runs on cadence. On timeout we log and move
                        # on; the persist keeps draining on its own pool and the
                        # historian buffer + outbox already hold the data.
                        await asyncio.wait_for(
                            self._run_persist_io(self._persist_readings, readings,
                                                 bool(getattr(self, "_one_time_cycle", False))),
                            timeout=max(5.0, self._read_timeout_s),
                        )
                    except asyncio.TimeoutError:
                        _GW_LOG.warning(
                            "persist-timeout gateway=%s — sink slow, cycle continues "
                            "(read loop unaffected; persist draining on its own pool)",
                            self.gateway_id,
                        )
                    _per_ms = (time.monotonic() - _t_per0) * 1000.0
                self._record_stage_ms(_read_ms, _tel_ms, _emit_ms, _per_ms)
            except Exception as exc:
                err_text = str(exc)
                # Suppress transient handshake errors during the post-start
                # grace window: many PLC drivers fail the very first read while
                # the session is being negotiated, then recover on the next
                # cycle. Surfacing the error immediately produces a misleading
                # "Device Fails" label even though the gateway is healthy.
                started_at = self._startup_started_monotonic or 0.0
                in_grace = started_at > 0 and (time.monotonic() - started_at) < self._startup_grace_seconds
                if not in_grace:
                    self.last_error = err_text
                    # Invariant A: every non-grace cycle failure goes into
                    # backend.log so the operator can reconstruct what
                    # happened without needing the worker's in-memory
                    # last_error string. We log at warning because the
                    # next cycle will likely recover (driver is
                    # self-healing); a sustained outage manifests as the
                    # watchdog firing, which logs at warning too.
                    _GW_LOG.warning(
                        "cycle-error gateway=%s exc=%s: %s",
                        self.gateway_id, type(exc).__name__, err_text,
                    )
                # Do not keep stale values visible when a read cycle fails.
                self.latest_readings = []
                await emit_event({"type": "error", "gateway_id": self.gateway_id, "message": err_text})
            # Operator 2026-06-20: interval safe-guards.
            #   - Floor at 200 ms. The 100 ms minimum was theoretical — actual
            #     cycles with 4 tags take 500-1000 ms because the per-cycle
            #     work (PLC read + 2-3 SQLite writes + WebSocket emit + 10s
            #     bootstrap refresh) saturates a single worker thread. Cycles
            #     below this floor will sleep ~10 ms and run as fast as the
            #     workload allows; clamping here matches the frontend.
            #   - Ceiling at 60 s. Above 60 s the operator probably meant
            #     "off" — surface as an error rather than silently allow
            #     a 10-minute cycle.
            #   - Track measured cycle duration. When the measured cycle is
            #     consistently > 1.5× the configured interval (3 consecutive
            #     cycles), surface a clear cadence-warning in last_error so
            #     the UI status footer shows "configured 100ms, actual 1010ms"
            #     without silently lying about throughput.
            # Operator 2026-06-25: cap raised to 1 hour (was 60s).
            # Users can legitimately configure 5-min / 30-min / 1-hour
            # cadences (slow process, audit-trail dumps, hourly totals).
            # Silently clamping to 60 s caused those workers to wake up
            # way too often and surface "no readings in 30s" stalls.
            configured_ms = max(200, min(3_600_000, int(self.config.interval_ms or 1000)))
            target_s = configured_ms / 1000.0
            # Stall threshold = max(30 s, 3 × cycle interval). 30 s
            # floor protects sub-second pollers from spurious restarts
            # on a single missed cycle; the multiplier covers slow
            # cadences — a 5-min interval is "stalled" only after 15 min
            # of silence, a 1-hour interval after 3 hours.
            self._stall_threshold_s = max(30.0, 3.0 * target_s)
            elapsed_s = max(0.0, time.monotonic() - cycle_started)
            self._measured_cycle_ms = elapsed_s * 1000.0
            # Structured cadence metric every ~60 cycles: measured cycle vs
            # configured interval, so drift is visible in the log without
            # waiting for an overrun streak.
            self._cycle_metric_count = (getattr(self, "_cycle_metric_count", 0) or 0) + 1
            if self._cycle_metric_count % 60 == 0:
                # Per-stage attribution (avg/max ms over the window) so a slow
                # cycle names its culprit: read (PLC), tel (telemetry+outbox
                # gate), emit (historian write + WS fanout), persist (sinks).
                win = getattr(self, "_stage_win", None) or {}
                n = max(1, int(win.get("n") or 0))
                s = win.get("sum") or [0.0] * 4
                m = win.get("max") or [0.0] * 4
                try:
                    pq = self._persist_executor._work_queue.qsize() if self._persist_executor else 0
                except Exception:
                    pq = -1
                _GW_LOG.info(
                    "cadence gateway=%s cycle_ms=%.0f interval_ms=%d tags=%d "
                    "read_ms=%.0f/%.0f tel_ms=%.0f/%.0f emit_ms=%.0f/%.0f "
                    "persist_ms=%.0f/%.0f persist_q=%d",
                    self.gateway_id, self._measured_cycle_ms, configured_ms,
                    len(self.config.tags or []),
                    s[0] / n, m[0], s[1] / n, m[1], s[2] / n, m[2], s[3] / n, m[3], pq,
                )
                self._stage_win = None  # reset the window
            if elapsed_s * 1000.0 > configured_ms * 1.5:
                self._cycle_overrun_streak = (getattr(self, "_cycle_overrun_streak", 0) or 0) + 1
            else:
                self._cycle_overrun_streak = 0
            if self._cycle_overrun_streak >= 3:
                # Surface a cadence-warning. Doesn't override a real error;
                # the run loop's `last_error` may already carry a partial
                # tag failure, in which case we leave it alone.
                #
                # 2026-08-29: this read `"cadence" not in ...`, which did the
                # exact opposite of the line above it - it overwrote anything
                # that was NOT already a cadence warning, i.e. every real
                # error. A device that has stopped answering makes each read
                # sit until it times out, so the cycle always overruns and this
                # always fired, burying "no value read from <ip>" under "raise
                # the interval or reduce tag count". No interval fixes an
                # unplugged cable. The `in` form keeps the reason for the
                # condition - an existing cadence warning is refreshed with the
                # current measurement - without swallowing faults.
                if not self.last_error or "cadence" in self.last_error.lower():
                    self.last_error = (
                        f"Cadence warning: configured {configured_ms} ms, actual "
                        f"{elapsed_s*1000:.0f} ms — collection is running as fast as "
                        f"the workload allows. Raise the interval or reduce tag count "
                        f"to hit the target."
                    )
            await asyncio.sleep(max(0.01, target_s - elapsed_s))

    def _is_collection_allowed(self, readings: List[GatewayReading]) -> tuple[bool, str | None]:
        triggers = [t for t in (self.config.collection_triggers or []) if bool(t.get("enabled", True))]
        if not triggers:
            return True, None

        latest_by_tag = {str(r.tag_name or "").strip().lower(): r for r in readings}
        from app.services.collection_schedule import condition_true as _cmp

        hit = False
        for tr in triggers:
            tag = str(tr.get("tag_name") or "").strip().lower()
            if not tag:
                continue
            reading = latest_by_tag.get(tag)
            if not reading:
                continue
            # A failed read (value None / BAD quality) must never satisfy a
            # trigger — absence of data is not a threshold crossing. A STRING
            # tag reads as value None with value_text set, and is GOOD.
            if reading.value is None and (reading.value_text is None or int(reading.quality or 0) < 192):
                continue
            try:
                if _cmp(reading.value, reading.value_text, str(tr.get("operator") or ">="), tr.get("value")):
                    hit = True
                    break
            except Exception:
                continue

        if hit:
            return True, None
        return False, "Trigger condition is FALSE (collection/write paused)."

    def _get_read_tags(self) -> List[str]:
        tags: List[str] = []
        seen: Set[str] = set()

        def _add(tag_raw: str) -> None:
            tag = str(tag_raw or "").strip()
            if not tag:
                return
            key = tag.lower()
            if key in seen:
                return
            seen.add(key)
            tags.append(tag)

        for t in (self.config.tags or []):
            _add(t)

        # Always monitor local trigger source tags in real-time, even if user
        # did not include them in the main gateway tag list.
        for tr in (self.config.collection_triggers or []):
            if not bool(tr.get("enabled", True)):
                continue
            trig_gid = str(tr.get("gateway_id") or "").strip()
            if trig_gid and trig_gid != self.gateway_id:
                continue
            _add(str(tr.get("tag_name") or ""))

        return tags

    def _read_from_gateway(self) -> List[GatewayReading]:
        gateway_type = (self.config.gateway_type or "").strip().lower()
        if gateway_type == "siemens_opcua":
            readings = self._read_from_opcua()
        elif gateway_type == "allen_bradley":
            readings = self._read_from_allen_bradley()
        elif gateway_type == "siemens_snap7":
            readings = self._read_from_snap7()
        elif gateway_type == "ifm_iolink":
            readings = self._read_from_ifm_iolink()
        elif gateway_type == "modbus_tcp":
            readings = self._read_from_modbus_tcp()
        elif gateway_type == "ethernet_ip":
            readings = self._read_from_ethernet_ip()
        elif gateway_type == "point_io":
            readings = self._read_from_point_io()
        else:
            raise RuntimeError(f"Gateway type '{self.config.gateway_type}' is not implemented for real-time reads.")
        # AUTOMATED string identification (2026-07-26): when a driver didn't
        # declare a type but the reading is text-only (value None, value_text
        # set, quality GOOD), stamp it STRING so every consumer — historian
        # Type column, dashboards, batches, reports — branches text-vs-numeric
        # from ONE canonical field instead of guessing per page.
        for r in readings or []:
            try:
                if not r.data_type and r.value is None and r.value_text is not None and r.quality >= 192:
                    r.data_type = "STRING"
            except Exception:
                pass
        return readings

    def _prewarm_client(self) -> None:
        """Open the PLC driver session before the run loop starts.

        Called from start() via asyncio.to_thread so the handshake +
        init_tags cost is paid during the Start button click, not on
        the first chart tick. The next `_ensure_*_client()` inside the
        run loop returns the cached instance and the first read cycle
        completes in milliseconds. Failure is non-fatal: the run loop
        will reconnect on its own — we just don't get the speedup.
        """
        gateway_type = (self.config.gateway_type or "").strip().lower()
        if gateway_type == "allen_bradley":
            ip = (self.config.plc_ip or "").strip()
            if not ip:
                return
            try:
                from pycomm3 import LogixDriver  # type: ignore
            except Exception:
                return
            path = ip if "/" in ip else ip
            self._ensure_ab_pycomm3_client(path, LogixDriver)
            return
        if gateway_type == "siemens_opcua":
            url = (self.config.opc_url or "").strip()
            if not url:
                return
            try:
                self._ensure_opc_client(url)
            except Exception:
                return
            return
        # snap7 + others: skip — their driver state machines may not
        # tolerate an out-of-band open here.

    def _coerce_value(self, raw: Any, tag_name: str) -> tuple[float | None, str | None]:
        """Return (numeric_value, text_value).

        Numeric tags return (float, None).

        TEXT-typed values (PLC STRING, OPC-UA String/ByteString, smart-meter
        strings) ALWAYS return their text, and return a numeric ONLY when the
        text genuinely parses as a number:
            'BT-RC2026-002'  -> (None, 'BT-RC2026-002')
            '77'             -> (77.0, '77')
        Two rules matter here:
          * the text is NEVER discarded. Previously a numeric-looking string
            such as '77' was stored as 77.0 with value_text=NULL, so the
            moment it became '77A' the tag silently flipped to 0.0 — a fake
            discontinuity in history.
          * a non-numeric string NEVER fabricates 0.0. It used to, which made
            a status string chart as a flat zero line and dragged AVG/MIN/MAX
            aggregates to meaningless zeros. NULL = "not a number", so charts
            show a gap and aggregates correctly skip it.
        """
        if raw is None:
            raise RuntimeError(f"Tag '{tag_name}' returned null value.")
        if isinstance(raw, bool):
            return (1.0 if raw else 0.0, None)
        if isinstance(raw, (int, float)):
            return (float(raw), None)
        if isinstance(raw, (bytes, bytearray)):
            try:
                txt = bytes(raw).decode("utf-8", errors="replace")
            except Exception:
                txt = repr(raw)
            return (self._opt_float(txt), txt)
        text = str(raw).strip()
        return (self._opt_float(text), text)

    @staticmethod
    def _opt_float(text: str) -> float | None:
        """float(text) when it parses, else None. Never fabricates a zero."""
        try:
            val = float(str(text).strip())
        except Exception:
            return None
        return val if val == val and val not in (float("inf"), float("-inf")) else None

    def _coerce_value_to_float(self, raw: Any, tag_name: str) -> float:
        if raw is None:
            raise RuntimeError(f"Tag '{tag_name}' returned null value.")
        if isinstance(raw, bool):
            return 1.0 if raw else 0.0
        if isinstance(raw, (int, float)):
            return float(raw)
        text = str(raw).strip()
        try:
            return float(text)
        except Exception as exc:
            raise RuntimeError(f"Tag '{tag_name}' is non-numeric: {raw!r}") from exc

    def _read_from_allen_bradley(self) -> List[GatewayReading]:
        ip = (self.config.plc_ip or "").strip()
        if not ip:
            raise RuntimeError("Allen-Bradley read failed: PLC IP is empty.")
        tags = self._get_read_tags()
        if not tags:
            raise RuntimeError("Allen-Bradley read failed: no tags configured.")
        base_ip = ip.split("/", 1)[0]

        # After consecutive failures the next connect waits. A skipped cycle
        # still says what failed and when the next attempt is.
        remaining = self._ab_backoff_until - time.monotonic()
        if remaining > 0 and self._ab_last_error:
            raise RuntimeError(f"{self._ab_last_error} (next attempt in {int(remaining + 0.999)}s)")

        probing_slot: int | None = None
        if self._ab_probe_slots and "/" not in ip:
            # One slot per attempt: a probe of five slots on two drivers in
            # one cycle would overrun the read budget.
            probing_slot = self._ab_probe_slots[0]
            candidate_paths = [f"{base_ip}/{probing_slot}"]
        else:
            candidate_paths = [ip] if "/" in ip else [ip, f"{ip}/1"]
            if self._ab_preferred_path:
                candidate_paths = [self._ab_preferred_path] + [p for p in candidate_paths if p != self._ab_preferred_path]

        # The driver that read last cycle goes first; the other is the
        # fallback for this cycle. Which library each one is stays in the
        # backend log - the operator sees the fault, not the library.
        drivers = [("pycomm3", self._read_from_allen_bradley_pycomm3),
                   ("pylogix", self._read_from_allen_bradley_pylogix)]
        if self._ab_driver_pref == "pylogix":
            drivers.reverse()
        if probing_slot is not None:
            # One session per probed slot: a probe is itself a burst of
            # sessions against a controller that is already refusing us.
            drivers = drivers[:1]
        errors: list[str] = []
        for name, read_fn in drivers:
            try:
                out = read_fn(candidate_paths, tags)
            except Exception as exc:  # noqa: BLE001
                errors.append(_ab_public_error(str(exc)))
                continue
            if name != self._ab_driver_pref:
                _GW_LOG.info("ab-driver gateway=%s reading with %s (the other failed: %s)",
                             self.gateway_id, name, " | ".join(errors)[:300] or "-")
                self._ab_driver_pref = name
            if probing_slot is not None:
                _GW_LOG.info("ab-slot gateway=%s controller found at %s", self.gateway_id, candidate_paths[0])
                self._ab_preferred_path = candidate_paths[0]
                self._ab_probe_slots = []
            self._ab_fail_count = 0
            self._ab_backoff_until = 0.0
            self._ab_last_error = ""
            return out

        # Both drivers failed this attempt.
        self._ab_fail_count += 1
        detail = " | ".join(errors)
        if probing_slot is not None:
            self._ab_probe_slots = self._ab_probe_slots[1:]
            delay = 2.0
            if self._ab_probe_slots:
                self._ab_last_error = (
                    f"Allen-Bradley: the device at {base_ip} answers, but no controller with tags "
                    f"was found in slot {probing_slot}; trying slot {self._ab_probe_slots[0]} next. {detail}"
                )
            else:
                self._ab_probe_exhausted = True
                self._ab_last_error = (
                    f"Allen-Bradley: the device at {base_ip} answers, but no controller with tags "
                    f"was found in slots 0-6. Put the controller's slot in the address "
                    f"(for example {base_ip}/2) or check the chassis. {detail}"
                )
        elif "/" not in ip and not self._ab_probe_exhausted and _ab_slot_probe_wanted(errors):
            self._ab_probe_slots = [2, 3, 4, 5, 6]
            delay = 2.0
            self._ab_last_error = (
                f"Allen-Bradley: the device at {base_ip} answers, but no controller with tags "
                f"was found in slot 0 or 1; trying slot 2 next. {detail}"
            )
        else:
            delay = _AB_BACKOFF_S[min(self._ab_fail_count, len(_AB_BACKOFF_S)) - 1]
            self._ab_last_error = f"Allen-Bradley read failed. {detail}"
        self._ab_backoff_until = time.monotonic() + delay
        raise RuntimeError(self._ab_last_error)

    def _read_from_allen_bradley_pycomm3(self, candidate_paths: List[str], tags: List[str]) -> List[GatewayReading]:
        try:
            from pycomm3 import LogixDriver  # type: ignore
        except Exception as exc:
            raise RuntimeError(f"Allen-Bradley driver unavailable: {exc}") from exc

        per_route_errors: list[str] = []

        def _norm_tag(t: str) -> str:
            return str(t or "").strip().replace(" ", "").lower()

        # Reduce a configured tag name to its controller-tag base so we
        # can validate it against pycomm3's `plc.tags` dict, which only
        # carries base names. A user-configured `SimREAL[3]` needs to
        # match the controller's `SimREAL` (array tag), and
        # `MyStruct.field[2]` should match `MyStruct`. We strip array
        # subscripts from every segment and take the first one.
        import re as _re
        def _tag_base_for_validation(t: str) -> str:
            cleaned = _re.sub(r"\[[^\]]*\]", "", str(t or "").strip())
            # PROGRAM-scoped tags are keyed by pycomm3 as
            # "Program:<ProgName>.<TagName>", so the root is the FIRST TWO
            # segments — splitting on the first '.' would yield the useless
            # "Program:MainProgram". Everything after that is struct members.
            if cleaned.startswith("Program:"):
                parts = cleaned.split(".")
                return ".".join(parts[:2]) if len(parts) >= 2 else cleaned
            # Controller-scoped: the root is everything before the first '.'.
            return cleaned.split(".", 1)[0]

        for path in candidate_paths:
            try:
                ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                out: List[GatewayReading] = []
                # Keep AB cycle lightweight: reuse session between polls.
                plc = self._ensure_ab_pycomm3_client(path, LogixDriver)
                known_tags = set()
                if isinstance(getattr(plc, "tags", None), dict):
                    known_tags = {str(k).strip() for k in plc.tags.keys() if str(k).strip()}
                    if not known_tags:
                        # 2026-12-07, customer backend.log: the controller
                        # accepted the connection and answered the symbol
                        # upload with NOTHING. Every read then failed inside
                        # pycomm3 - 236 tracebacks a cycle - and this check
                        # below was skipped because the table was empty. Say
                        # it once, before any read.
                        info = getattr(plc, "info", None) or {}
                        programs = ", ".join(sorted((info.get("programs") or {}).keys())) or "none"
                        raise RuntimeError(
                            f"controller {info.get('name') or path} returned no controller-scoped tags "
                            f"(programs: {programs}); nothing can be read until the tag table uploads - "
                            f"check the gateway's address and slot, and that the controller is not mid-download"
                        )
                send_tags = list(tags)
                if known_tags:
                    # Compare BASE names (sans [N] subscripts and .members)
                    # against pycomm3's tag dict. The actual read further
                    # below uses the full configured string, so out-of-
                    # range subscripts (e.g. SimDINT[99] when the array
                    # is size 10) still surface as a per-tag read error
                    # — they just don't fail this presence check.
                    # Program-scoped tags ARE validated now that we connect
                    # with init_program_tags=True, so a mistyped program tag
                    # surfaces immediately instead of silently logging 0.0.
                    # Guard: if the controller returned no program tags at all
                    # (older firmware / permission), skip validating them
                    # rather than failing every poll.
                    has_program_tags = any(k.startswith("Program:") for k in known_tags)
                    def _validatable(t: str) -> bool:
                        if str(t or "").strip().startswith("Program:"):
                            return has_program_tags
                        return True
                    # 2026-12-07: a base name in another case than the
                    # controller's is resolved to the controller's spelling
                    # (Logix is case-insensitive, pycomm3's lookup is not) and
                    # the read is sent in that spelling; the readings keep the
                    # configured name. A name that already matches is sent
                    # exactly as configured.
                    lower_cache: dict = {}
                    missing: list[str] = []
                    for i, t in enumerate(tags):
                        if _tag_base_for_validation(t) in known_tags:
                            spelled = _ab_controller_spelling(t, plc.tags, lower_cache)
                        elif _validatable(t):
                            spelled = _ab_controller_spelling(t, plc.tags, lower_cache)
                            if spelled is None:
                                missing.append(t)
                        else:
                            spelled = None
                        if spelled:
                            send_tags[i] = spelled
                    if missing:
                        raise RuntimeError(
                            f"Configured AB tags not found in controller ({len(missing)}): {', '.join(missing[:8])}"
                        )

                # Operator 2026-06-24: benchmark proved single plc.read(
                # *tags) is fastest (~11 ms avg vs 21 ms batched) and
                # never stalls when run in isolation. The stalls we
                # saw in the edge app come from the watchdog restart
                # sequence, not from the driver itself. Keep this
                # simple.
                try:
                    results = plc.read(*send_tags)
                except Exception:
                    # One reconnect attempt on broken/stale session.
                    self._close_ab_pycomm3_client()
                    plc = self._ensure_ab_pycomm3_client(path, LogixDriver)
                    results = plc.read(*send_tags)
                if not isinstance(results, list):
                    results = [results]
                if not results:
                    raise RuntimeError("no responses")
                if len(results) != len(tags):
                    raise RuntimeError(f"requested {len(tags)} tags but got {len(results)} results")
                # Per-tag handling. The previous behaviour was to raise on
                # the FIRST tag with an error, which threw away every good
                # reading in the same batch. Real PLCs often have one or
                # two bad tags in a list (out-of-range subscript, renamed
                # member, etc.) — losing the other 10 readings means the
                # historian shows zero data even though most of the poll
                # succeeded. Now we emit the good readings with quality
                # GOOD and the bad ones with quality BAD + a value_text
                # carrying the error. Operators see the failure in the
                # historian without losing the rest of the cycle.
                tag_errors: list[str] = []
                for idx, res in enumerate(results):
                    requested_tag = tags[idx]
                    reported_tag = str(getattr(res, "tag", "") or "")
                    if reported_tag and _norm_tag(reported_tag) != _norm_tag(send_tags[idx]):
                        # Mismatch is a protocol-level issue, not a per-tag
                        # one — bail out so the legacy diagnostics surface.
                        raise RuntimeError(
                            f"read mismatch on route {path}: requested '{requested_tag}' but got '{reported_tag}'"
                        )
                    status = str(getattr(res, "error", None) or getattr(res, "status", "") or "")
                    if status:
                        tag_errors.append(f"{requested_tag}: {status}")
                        quality, quality_label = self._normalize_quality(self.config.gateway_type, raw_quality=0)
                        out.append(
                            GatewayReading(
                                ts_utc=ts,
                                tag_name=requested_tag,
                                # NULL, never 0.0 — a failed read is ABSENCE of
                                # data, not a real zero. Storing 0.0 made a
                                # broken tag look like a legitimate flat-zero
                                # trend on charts and in reports. The error
                                # text + BAD quality carry the diagnosis.
                                value=None,
                                value_text=status,
                                quality=quality,
                                quality_label=quality_label,
                                source=self.config.gateway_type,
                                site=self.config.site,
                                area=self.config.area,
                                equipment=self.config.equipment,
                            )
                        )
                        continue
                    value, value_text = self._coerce_value(getattr(res, "value", None), requested_tag or "<unknown>")
                    quality, quality_label = self._normalize_quality(self.config.gateway_type, raw_quality=192)
                    out.append(
                        GatewayReading(
                            ts_utc=ts,
                            tag_name=requested_tag,
                            value=value,
                            value_text=value_text,
                            # PLC-declared type from pycomm3 (DINT/REAL/STRING/
                            # BOOL/UDT name). Feeds the historian Type column
                            # and text-vs-numeric branching everywhere.
                            data_type=str(getattr(res, "type", "") or ""),
                            quality=quality,
                            quality_label=quality_label,
                            source=self.config.gateway_type,
                            site=self.config.site,
                            area=self.config.area,
                            equipment=self.config.equipment,
                        )
                    )
                # Surface per-tag errors via the last_error field but keep
                # the GOOD readings. The route is still considered
                # successful as long as at least one tag came back clean.
                good_count = sum(1 for r in out if r.quality >= 192)
                if good_count == 0:
                    raise RuntimeError(
                        f"every tag failed on route {path}: " + "; ".join(tag_errors[:6])
                    )
                if tag_errors:
                    # Stash a one-line summary so it's visible in the
                    # gateway status block without preventing collection.
                    self._last_partial_error = (
                        f"{len(tag_errors)} bad tag(s): " + "; ".join(tag_errors[:4])
                    )
                else:
                    self._last_partial_error = ""
                self._ab_preferred_path = path
                return out
            except Exception as exc:
                if self._ab_pycomm3_path == path:
                    self._close_ab_pycomm3_client()
                # Accumulate per-route errors so the operator sees WHY
                # each route failed instead of just the last one (a
                # later route's "Failed to get PLC info" used to hide
                # the real "Tag doesn't exist" error from route #1).
                per_route_errors.append(f"{path}: {self._ab_route_detail(path, exc)}")
                continue
        self._ab_preferred_path = None
        raise RuntimeError("all route attempts failed -> " + " | ".join(per_route_errors))

    def _ab_route_detail(self, path: str, exc: Exception) -> str:
        """The route's failure with the backplane's own status appended.

        2026-12-08, measured on the dev controller: the driver raises a bare
        "Failed to get PLC info" for an empty slot and keeps the CIP status
        ("Wrong module (01, 114)", a customer's "Link address not available
        (01, 312)") in its own log, which is muted. The identity object is
        asked over the bare CIP driver so the fault can say the slot is
        wrong - and the slot probe can key on it.

        ONCE per route per _AB_ROUTE_DETAIL_TTL_S, never per attempt: the
        same evening the dev controller took a non-recoverable major fault
        after a burst of sessions from the throughput test. A controller that
        is already refusing us gets no extra session from this.
        """
        text = str(exc)
        if "failed to get plc info" not in text.lower():
            return text
        cache = getattr(self, "_ab_route_detail_cache", None)
        if cache is None:
            cache = self._ab_route_detail_cache = {}
        hit = cache.get(path)
        if hit and (time.monotonic() - hit[0]) < _AB_ROUTE_DETAIL_TTL_S:
            return f"{text} ({hit[1]})" if hit[1] else text
        cache[path] = (time.monotonic(), "")
        try:
            from pycomm3 import CIPDriver, ClassCode, Services  # type: ignore
            ip, _, slot = str(path).partition("/")
            ab_session_attempt(ip, "backplane probe")
            drv = CIPDriver(f"{ip}/bp/{(slot or '0').strip()}")
            try:
                drv._cfg["socket_timeout"] = 2.0
            except Exception:
                pass
            drv.open()
            ab_session_opened(ip)
            try:
                tag = drv.generic_message(
                    service=Services.get_attributes_all, class_code=ClassCode.identity_object,
                    instance=1, connected=False, unconnected_send=True, route_path=True,
                    name="ab-route-probe",
                )
            finally:
                drv.close()
                ab_session_closed(ip)
            if getattr(tag, "error", None):
                cache[path] = (time.monotonic(), str(tag.error))
                return f"{text} ({tag.error})"
        except Exception:  # noqa: BLE001
            pass
        return text

    def _read_from_allen_bradley_pylogix(self, candidate_paths: List[str], tags: List[str]) -> List[GatewayReading]:
        try:
            from pylogix import PLC  # type: ignore
        except Exception as exc:
            raise RuntimeError(f"Allen-Bradley fallback driver unavailable: {exc}") from exc

        # Every slot's error, not the last one's: the customer's log showed
        # slot 1's "Link address not available" and hid what slot 0 said.
        slot_errors: list[str] = []
        base_ip = (self.config.plc_ip or "").strip().split("/", 1)[0]
        slots: List[int] = []
        for p in candidate_paths:
            slot = 0
            if "/" in p:
                try:
                    slot = int(str(p).split("/", 1)[1].strip())
                except Exception:
                    slot = 0
            if slot not in slots:
                slots.append(slot)
        if 0 not in slots:
            slots.append(0)

        for slot in slots:
            comm = None
            try:
                comm = self._ensure_ab_pylogix_client(base_ip, slot, PLC)
                ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                out: List[GatewayReading] = []
                results = comm.Read(tags)
                if not isinstance(results, list):
                    results = [results]
                if len(results) != len(tags):
                    raise RuntimeError(f"requested {len(tags)} tags but got {len(results)} results")
                # Same skip-bad-tag treatment as the pycomm3 path: one
                # out-of-range subscript shouldn't poison every other tag
                # in the batch. Bad tags are emitted with quality=0 (BAD)
                # so the historian still records the cycle.
                tag_errors: list[str] = []
                for idx, res in enumerate(results):
                    tag = tags[idx]
                    status = str(getattr(res, "Status", "") or "")
                    status_ok = status.strip().lower() in ("success", "ok", "0")
                    if not status_ok:
                        tag_errors.append(f"{tag}: {status}")
                        quality, quality_label = self._normalize_quality(self.config.gateway_type, raw_quality=0)
                        out.append(
                            GatewayReading(
                                ts_utc=ts,
                                tag_name=tag,
                                # NULL, not 0.0 — a failed read is absence of data.
                                value=None,
                                value_text=status,
                                quality=quality,
                                quality_label=quality_label,
                                source=self.config.gateway_type,
                                site=self.config.site,
                                area=self.config.area,
                                equipment=self.config.equipment,
                            )
                        )
                        continue
                    value, value_text = self._coerce_value(getattr(res, "Value", None), tag)
                    quality, quality_label = self._normalize_quality(self.config.gateway_type, raw_quality=192)
                    out.append(
                        GatewayReading(
                            ts_utc=ts,
                            tag_name=tag,
                            value=value,
                            value_text=value_text,
                            data_type=str(getattr(res, "Type", "") or getattr(res, "type", "") or ""),
                            quality=quality,
                            quality_label=quality_label,
                            source=self.config.gateway_type,
                            site=self.config.site,
                            area=self.config.area,
                            equipment=self.config.equipment,
                        )
                    )
                good_count = sum(1 for r in out if r.quality >= 192)
                if good_count == 0:
                    raise RuntimeError(
                        f"every tag failed on slot {slot}: " + "; ".join(tag_errors[:6])
                    )
                if tag_errors:
                    self._last_partial_error = (
                        f"{len(tag_errors)} bad tag(s): " + "; ".join(tag_errors[:4])
                    )
                else:
                    self._last_partial_error = ""
                return out
            except Exception as exc:
                if self._ab_pylogix_ip == base_ip and self._ab_pylogix_slot == slot:
                    self._close_ab_pylogix_client()
                slot_errors.append(f"slot {slot}: {exc}")
                continue
        raise RuntimeError("all slot attempts failed -> " + " | ".join(slot_errors))

    def _parse_snap7_tag(self, raw_tag: str) -> tuple[str, int, int, str, int]:
        # Supported forms:
        # DB1,REAL0 | DB1,DINT4 | DB1,INT2 | DB1,WORD8 | DB1,BIT10.3 | DB1,BYTE12
        # M10.0 / M10.1, I0.0, Q0.0, MB10, MW12, MD20, IB0, IW2, QB4
        tag = str(raw_tag or "").strip().upper().replace(" ", "")
        if not tag:
            raise ValueError("Empty tag")

        if tag.startswith("DB"):
            left_right = tag.split(",", 1)
            if len(left_right) != 2:
                raise ValueError("DB tag format must be DB<number>,<type><offset>")
            db_no_txt = left_right[0][2:]
            spec = left_right[1]
            db_no = int(db_no_txt)
            if spec.startswith("BIT"):
                rest = spec[3:]
                byte_txt, bit_txt = rest.split(".", 1)
                byte_idx = int(byte_txt)
                bit_idx = int(bit_txt)
                if bit_idx < 0 or bit_idx > 7:
                    raise ValueError("BIT index must be 0..7")
                return ("DB", db_no, byte_idx, "BIT", bit_idx)
            if spec.startswith("REAL"):
                return ("DB", db_no, int(spec[4:]), "REAL", 0)
            if spec.startswith("DINT"):
                return ("DB", db_no, int(spec[4:]), "DINT", 0)
            if spec.startswith("DWORD"):
                return ("DB", db_no, int(spec[5:]), "DWORD", 0)
            if spec.startswith("INT"):
                return ("DB", db_no, int(spec[3:]), "INT", 0)
            if spec.startswith("WORD"):
                return ("DB", db_no, int(spec[4:]), "WORD", 0)
            if spec.startswith("BYTE"):
                return ("DB", db_no, int(spec[4:]), "BYTE", 0)
            raise ValueError("Unsupported DB type; use BIT/REAL/DINT/DWORD/INT/WORD/BYTE")

        area_prefix = tag[0]
        if area_prefix not in ("M", "I", "Q"):
            raise ValueError("Snap7 tag must start with DB, M, I, or Q")
        if "." in tag and len(tag) >= 4:
            byte_txt, bit_txt = tag[1:].split(".", 1)
            return (area_prefix, 0, int(byte_txt), "BIT", int(bit_txt))
        if len(tag) >= 3 and tag[1] in ("B", "W", "D"):
            width = tag[1]
            byte_idx = int(tag[2:])
            if width == "B":
                return (area_prefix, 0, byte_idx, "BYTE", 0)
            if width == "W":
                return (area_prefix, 0, byte_idx, "WORD", 0)
            return (area_prefix, 0, byte_idx, "DWORD", 0)
        # Default M10/I0/Q4 as BYTE.
        return (area_prefix, 0, int(tag[1:]), "BYTE", 0)

    def _ifm_autodiscover_datapoints(self, host: str) -> list:
        """Resolve the gateway's tag NAMES to real block addresses.

        Cached on the worker: the block's layout does not change between cycles,
        so this costs one discovery per gateway start, not one per second.

        Returns the cached datapoints when they are ready and an EMPTY list
        while the background prime is still running - an empty read is a quiet
        "not yet", where an exception would paint a failed gateway during the
        first seconds of every start.
        """
        cached = getattr(self, "_ifm_discovered", None)
        if cached:
            return cached

        # Discovery is SETUP, not a read, and it must not run inside the read
        # cycle's wall-clock cap. Asking a real AL1326 what it offers takes
        # ~11s the first time (the block spends ~9s serialising its 930-node
        # gettree), which blew the 8s cap on the very first cycle: the loop
        # orphaned its executor, logged "PLC read exceeded 8s - session reset",
        # and the operator saw a failed gateway for the first few seconds of
        # every start. Prime it on a background thread and let the early cycles
        # return nothing instead of failing.
        thread = getattr(self, "_ifm_discovery_thread", None)
        if thread is not None and thread.is_alive():
            self._last_partial_error = (
                "Asking the block what it offers - collection starts in a moment.")
            return []
        # A FAILED discovery must not be cached forever. It used to be: a block
        # that was briefly unreachable when the gateway started cached an empty
        # list, and every later cycle short-circuited on it — the gateway stayed
        # dead until someone stopped and started it by hand, long after the
        # block was fine. Retry on a slow cadence instead of every cycle.
        retry_at = getattr(self, "_ifm_discovery_retry_mono", 0.0)
        if cached == [] and time.monotonic() < retry_at:
            return []

        wanted = {str(t).strip().lower() for t in (self.config.tags or []) if str(t).strip()}

        def _discover() -> None:
            self._ifm_run_discovery(host, wanted)

        worker = threading.Thread(target=_discover, name="ifm-discover", daemon=True)
        self._ifm_discovery_thread = worker
        worker.start()
        self._last_partial_error = (
            "Asking the block what it offers - collection starts in a moment.")
        return []

    def _ifm_transport_advice(self, host: str, failed: int, total: int) -> str:
        """When a block keeps refusing IoT reads, say what to do about it.

        Some ifm masters are fieldbus devices whose IoT Core is a side door.
        Measured on an "IO-Link Master DL EIP 8P IP67" (2026-08-27): it refused
        about three quarters of a 1 Hz poll with HTTP 503, while the SAME block
        answered every pin over EtherNet/IP in one 3 ms request. The gateway
        reported RUNNING throughout, because reading badly is not the same as
        failing - which is exactly why this has to be said out loud.

        Only fires after a sustained run of bad cycles, and the EtherNet/IP
        probe happens ONCE per gateway - a diagnostic must not become traffic.
        """
        if total <= 0:
            return ""
        ratio = float(failed) / float(total)
        if ratio < 0.5:
            self._ifm_bad_streak = 0
            return ""
        streak = int(getattr(self, "_ifm_bad_streak", 0) or 0) + 1
        self._ifm_bad_streak = streak
        if streak < 5:
            return ""
        cached = getattr(self, "_ifm_advice_cache", None)
        if cached is not None:
            return cached

        advice = ""
        try:
            from app.drivers.ethernet_ip import EipDeviceClient
            info = EipDeviceClient(host=host, slot=0, timeout_s=2.5).identify() or {}
            vendor = str(info.get("vendor") or "")
            if vendor:
                advice = (
                    f"This block ({info.get('product_name') or vendor}) also answers "
                    f"EtherNet/IP on 44818, which reads every pin in ONE request. "
                    f"Its IoT Core cannot keep up with this interval — switch the "
                    f"protocol to EtherNet/IP, or raise the interval to 5000 ms "
                    f"(measured: every value reads at 5 s, one in five at 1 s).")
        except Exception:
            advice = ""
        if not advice:
            advice = ("The block is refusing most requests on its IoT Core — "
                      "raise the gateway interval (5000 ms is usually enough) "
                      "or collect fewer values.")
        self._ifm_advice_cache = advice
        return advice

    def _ifm_run_discovery(self, host: str, wanted: set) -> None:
        """The actual discovery, run on a background thread by the caller."""
        from app.drivers.ifm_iolink import (
            IfmMasterClient, datapoints_from_config)
        try:
            client = IfmMasterClient(
                host=host, port=int(self.config.ifm_http_port or 80), timeout_s=5.0,
                use_https=bool(self.config.ifm_use_https),
                username=str(self.config.ifm_username or ""),
                password=str(self.config.ifm_password or ""),
                verify_tls=bool(self.config.ifm_verify_tls))
            found = client.discover_datapoints(
                variant=str(self.config.ifm_variant or "auto"),
                port_count=int(self.config.ifm_port_count or 8))
            points = found.get("datapoints") or []
        except Exception as exc:
            _GW_LOG.warning("ifm: auto-discovery failed for %s: %s — retrying in 30s", host, exc)
            self._ifm_discovered = []
            self._ifm_discovery_retry_mono = time.monotonic() + 30.0
            self._last_partial_error = (
                f"Could not ask the block what it offers ({exc}). Retrying every 30s.")
            return

        # Honour the operator's selection when they made one; otherwise collect
        # everything the block offers.
        if wanted:
            points = [p for p in points if str(p.get("name") or "").strip().lower() in wanted]
        resolved = datapoints_from_config(points)
        _GW_LOG.info("ifm: auto-discovered %d datapoint(s) for %s (%d tag(s) requested)",
                  len(resolved), host, len(wanted))
        self._ifm_discovered = resolved
        if not resolved:
            self._ifm_discovery_retry_mono = time.monotonic() + 30.0
            self._last_partial_error = (
                "The block offered no values matching the selected tags.")
        else:
            self._last_partial_error = ""

    def _read_from_ethernet_ip(self) -> List[GatewayReading]:
        """One cycle against a generic EtherNet/IP adapter.

        The protocol work is in app/drivers/ethernet_ip.py; this is only the
        adapter to GatewayReading. ONE explicit CIP read returns the whole input
        assembly, which is then sliced into every mapped signal — so tag count
        does not change the network cost.
        """
        from app.drivers.ethernet_ip import EipDeviceClient, signals_from_config

        host = (self.config.plc_ip or "").strip()
        if not host:
            raise RuntimeError("EtherNet/IP read failed: the device address is empty.")
        from app.drivers.ethernet_ip import parameters_from_config

        instance = int(self.config.eip_input_assembly or 0)
        signals = signals_from_config(list(self.config.eip_signals or []))
        # A drive is configured by PARAMETER number, not by assembly offset, so
        # an assembly is no longer required - only one of the two must exist.
        params = parameters_from_config(list(self.config.eip_parameters or []))
        if not signals and not params:
            raise RuntimeError(
                "EtherNet/IP read failed: nothing is mapped. Import the device's "
                "EDS and map the assembly, or add the drive parameters you want "
                "to collect.")
        if signals and instance <= 0:
            raise RuntimeError(
                "EtherNet/IP read failed: no input assembly is set. Import the "
                "device's EDS, or enter the assembly instance from its manual.")

        interval_s = max(0.2, float(self.config.interval_ms or 1000) / 1000.0)
        client = EipDeviceClient(host=host, slot=int(self.config.eip_slot or 0),
                                 timeout_s=max(1.0, min(interval_s * 0.8, 10.0)))
        wanted = set(self._get_read_tags() or [])
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        common = dict(source=self.config.gateway_type, site=self.config.site,
                      area=self.config.area, equipment=self.config.equipment)
        out: List[GatewayReading] = []
        rows = list(client.read_signals(instance, signals)) if signals else []
        if params:
            # Each parameter is its own CIP request, unlike the single request
            # that fetches a whole assembly. Bound it so a slow drive cannot
            # outlast the collection cycle.
            budget = max(1.0, min(interval_s * 0.7, 6.0))
            rows.extend(client.read_parameters(params, deadline_s=budget))
        for row in rows:
            name = str(row.get("name") or "")
            if not name or (wanted and name not in wanted):
                continue
            if row.get("quality"):
                out.append(GatewayReading(
                    ts_utc=ts, tag_name=name, value=float(row.get("value") or 0.0),
                    value_text=None,
                    data_type="BOOL" if row.get("is_bool") else "REAL",
                    quality=192, quality_label="GOOD", **common))
            else:
                out.append(GatewayReading(
                    ts_utc=ts, tag_name=name, value=None,
                    value_text=str(row.get("error") or "read failed"),
                    data_type="", quality=0, quality_label="BAD", **common))
        return out

    def _read_from_modbus_tcp(self) -> List[GatewayReading]:
        """One cycle against a generic Modbus TCP device.

        The protocol work is in app/drivers/modbus_tcp.py; this is only the
        adapter to GatewayReading. Registers are read in merged blocks, so tag
        count costs far less than one request per tag.

        A register that fails yields a BAD-quality reading for its own tag and
        nothing else - one unreadable address must not take the device down.
        """
        from app.drivers.modbus_tcp import (
            ModbusTcpClientWrapper, points_from_config)

        host = (self.config.plc_ip or "").strip()
        if not host:
            raise RuntimeError("Modbus read failed: the device address is empty.")
        points = points_from_config(list(self.config.modbus_registers or []))
        if not points:
            raise RuntimeError(
                "Modbus read failed: no registers are mapped. Add the values "
                "you want to collect, or import the supplier's register table.")

        # Only what the operator ticked, exactly as the EtherNet/IP path does.
        wanted = set(self._get_read_tags() or [])
        if wanted:
            points = [p for p in points if p.name in wanted] or points

        interval_s = max(0.2, float(self.config.interval_ms or 1000) / 1000.0)
        # Stay inside the loop's own 8 s cap: a driver that can overrun it sits
        # at RUNNING with no error and no progress stamp.
        deadline = max(1.0, min(interval_s * 0.8, 6.0))
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        common = dict(source=self.config.gateway_type, site=self.config.site,
                      area=self.config.area, equipment=self.config.equipment)
        out: List[GatewayReading] = []
        with ModbusTcpClientWrapper(
                host=host, port=int(self.config.modbus_port or 502),
                unit_id=int(self.config.modbus_unit_id or 1),
                timeout_s=deadline) as client:
            rows = client.read_points(points, deadline_s=deadline)
        for row in rows:
            name = str(row.get("name") or "")
            if not name:
                continue
            if row.get("quality"):
                value = row.get("value")
                out.append(GatewayReading(
                    ts_utc=ts, tag_name=name,
                    value=float(value) if not isinstance(value, bool) else float(bool(value)),
                    value_text=None,
                    data_type="BOOL" if row.get("is_bool") else "REAL",
                    quality=192, quality_label="GOOD", **common))
            else:
                out.append(GatewayReading(
                    ts_utc=ts, tag_name=name, value=None,
                    value_text=str(row.get("error") or "read failed"),
                    data_type="", quality=0, quality_label="BAD", **common))
        return out

    def _read_from_point_io(self) -> List[GatewayReading]:
        """One cycle against a POINT I/O rack behind a 1734-AENTR.

        No PLC and no implicit connection: each module is read explicitly,
        routed through the adapter backplane. The protocol lives in
        app/drivers/point_io.py; this is only the adapter to GatewayReading.

        A module that fails yields BAD readings for ITS OWN points and nothing
        else - one dead card must not take the rack down, the same rule the
        ifm driver follows.
        """
        from app.drivers.point_io import PointIoClient, PointIoError, tag_name

        host = (self.config.plc_ip or "").strip()
        modules = list(self.config.point_io_modules or [])
        if not modules:
            raise RuntimeError(
                "POINT I/O gateway has no modules - run discovery on the "
                "adapter so it knows which slots to read")

        # The client holds its TCP session between cycles: re-registering per
        # cycle costs more than the reads themselves (a whole module is ~4 ms).
        cli = getattr(self, "_point_io_client", None)
        if cli is None or getattr(cli, "host", "") != host:
            if cli is not None:
                try:
                    cli.close()
                except Exception:
                    pass
            cli = PointIoClient(host, timeout_s=3.0)
            self._point_io_client = cli

        # Same canonical stamp every other read path uses -
        # "YYYY-MM-DD HH:MM:SS.mmm", UTC. One format across the historian.
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        wanted = set(self.config.tags or [])

        # Per-point configuration, keyed by ADDRESS (Slot<N>_Pt<M>). The
        # terminal never moves even when the operator renames the tag, so the
        # address is what the config is matched on - never the display name.
        cfg_by_addr = {}
        for _p in (self.config.point_io_points or []):
            _a = str(_p.get("address") or _p.get("name") or "").strip()
            if _a:
                cfg_by_addr[_a] = _p

        out: List[GatewayReading] = []
        errors: list[str] = []
        for mod in modules:
            slot = int(mod.get("slot") or 0)
            addrs = [tag_name(slot, i) for i in range(1, int(mod.get("points") or 0) + 1)]
            try:
                bits = cli.read_module(mod)
            except PointIoError as exc:
                errors.append("slot %d: %s" % (slot, exc))
                bits = None
            for idx, addr in enumerate(addrs):
                pcfg = cfg_by_addr.get(addr) or {}
                # An unticked point produces no row at all - that is the whole
                # point of the tick: it must cost nothing downstream.
                if pcfg and not bool(pcfg.get("enabled", True)):
                    continue
                tag = str(pcfg.get("name") or addr).strip() or addr
                if wanted and tag not in wanted and addr not in wanted:
                    continue
                analog = str(mod.get("data")) == "analog"
                dtype = "REAL" if analog else "BOOL"
                if bits is None or idx >= len(bits):
                    quality, label = self._normalize_quality(self.config.gateway_type, raw_quality=0)
                    out.append(GatewayReading(
                        ts_utc=ts, tag_name=tag, value=None,
                        value_text=("slot %d did not answer" % slot),
                        data_type=dtype, quality=quality, quality_label=label,
                        source=self.config.gateway_type, site=self.config.site,
                        area=self.config.area, equipment=self.config.equipment))
                    continue
                # Scale HERE, so the ENGINEERING value is what reaches the
                # historian and therefore the charts. Storing a raw count would
                # make every consumer learn the module's data format; storing
                # 10.0 mA means none of them have to.
                raw = float(bits[idx])
                try:
                    scale = float(pcfg.get("scale", 1.0) or 1.0)
                    offset = float(pcfg.get("offset", 0.0) or 0.0)
                except (TypeError, ValueError):
                    scale, offset = 1.0, 0.0
                value = (raw * scale + offset) if analog else raw
                quality, label = self._normalize_quality(self.config.gateway_type, raw_quality=192)
                out.append(GatewayReading(
                    ts_utc=ts, tag_name=tag, value=value,
                    data_type=dtype, quality=quality, quality_label=label,
                    source=self.config.gateway_type, site=self.config.site,
                    area=self.config.area, equipment=self.config.equipment))
        if errors:
            self._last_partial_error = "; ".join(errors[:4])
        elif getattr(self, "_last_partial_error", ""):
            self._last_partial_error = ""
        if not out:
            raise RuntimeError("no POINT I/O tags selected for collection")
        return out

    def _read_from_ifm_iolink(self) -> List[GatewayReading]:
        """One cycle against an IFM IO-Link master over its IoT Core.

        The protocol work lives in app/drivers/ifm_iolink.py, which knows nothing
        about gateways; this method is only the adapter from decoded fields to
        GatewayReading. A port that fails yields a BAD-quality reading for its own
        tags and nothing else — one unplugged sensor must not take the block down.
        """
        from app.drivers.ifm_iolink import (
            IfmMasterClient, datapoints_from_config, fields_from_config)

        host = (self.config.plc_ip or "").strip()
        if not host:
            raise RuntimeError("IFM read failed: the block address is empty.")
        # The unified datapoint list covers every ifm device kind. ifm_ports is
        # the older IO-Link-master-only shape and still works untouched.
        # A datapoint the operator asked for by NAME must be collected even if
        # discovery offered it switched off. Diagnostics (Port*_Mode,
        # Master_SupervisionStatus) are offered unticked; ticking them in the
        # tag list used to leave them stored as enabled=False, so they appeared
        # on the Tags page and read "-" for ever. Honour the tag list.
        _raw_points = list(self.config.ifm_datapoints or [])
        _wanted_names = {str(t).strip().lower()
                         for t in (self.config.tags or []) if str(t).strip()}
        if _wanted_names:
            _raw_points = [
                (dict(pt, enabled=True)
                 if isinstance(pt, dict)
                 and str(pt.get("name") or "").strip().lower() in _wanted_names
                 else pt)
                for pt in _raw_points
            ]
        datapoints = datapoints_from_config(_raw_points)
        fields = [] if datapoints else fields_from_config(list(self.config.ifm_ports or []))

        # 2026-08-25: a gateway can also be built the FAMILIAR way — "Search
        # Available Tags", tick names, save — which fills `tags` with names and
        # leaves no addresses behind. The block is the authority on where its
        # values live, so ask it once and match the names the operator chose.
        # Without this the gateway ran, reported no error the operator could
        # see, and collected nothing.
        if not datapoints and not fields:
            datapoints = self._ifm_autodiscover_datapoints(host)
        if not datapoints and not fields:
            thread = getattr(self, "_ifm_discovery_thread", None)
            if thread is not None and thread.is_alive():
                # Priming. Not an error - the next cycles will collect.
                return []
            raise RuntimeError(
                "IFM read failed: nothing to collect. The block reported no "
                "readable values — open the gateway, press Scan block and tick "
                "the values you want.")

        # The whole read has to finish inside the collection loop's own cap
        # (_read_timeout_s, 8s by default). When it does not, the loop raises
        # TimeoutError, orphans the executor, and stamps NO progress - so the
        # gateway sits at RUNNING / W:0 and the UI reports "no fresh sample in
        # 90s" with nothing to act on. That is what a 28-tag block did here on
        # 2026-08-26. Budget below BOTH the interval and that cap, and let the
        # driver return partial results rather than overrun.
        interval_s = max(0.2, float(self.config.interval_ms or 1000) / 1000.0)
        loop_cap = float(getattr(self, "_read_timeout_s", 8.0) or 8.0)
        total_budget = min(interval_s * 0.9, (loop_cap * 0.75) if loop_cap > 0 else 6.0)
        total_budget = max(0.5, total_budget)
        # Per-request timeout: several requests must fit inside the total.
        timeout_s = max(0.4, min(total_budget / 2.0, 5.0))

        # Reused across cycles: the opener (and therefore the TCP connection)
        # and the getdatamulti support flag both live on the client. Rebuilding
        # it every cycle meant a fresh handshake per request, every second.
        client = getattr(self, "_ifm_client", None)
        want_key = (host, int(self.config.ifm_http_port or 80),
                    bool(self.config.ifm_use_https))
        if client is None or getattr(self, "_ifm_client_key", None) != want_key:
            client = IfmMasterClient(
                host=host,
                port=int(self.config.ifm_http_port or 80),
                timeout_s=timeout_s,
                use_https=bool(self.config.ifm_use_https),
                username=str(self.config.ifm_username or ""),
                password=str(self.config.ifm_password or ""),
                verify_tls=bool(self.config.ifm_verify_tls),
            )
            self._ifm_client = client
            self._ifm_client_key = want_key
        client.timeout_s = timeout_s

        wanted = set(self._get_read_tags() or [])
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        out: List[GatewayReading] = []
        client.begin_read(total_budget)
        try:
            rows = client.read_datapoints(datapoints) if datapoints else client.read_fields(fields)
        finally:
            client.end_read()
        # Tell the operator what happened. `_last_partial_error` is the channel
        # the run loop copies into last_error every cycle (setting last_error
        # here would just be overwritten), and it is what the gateway footer
        # shows - so a block that half-works stops looking like silence.
        note = str(getattr(client, "last_transport_note", "") or "")
        failed = [r for r in (rows or []) if not r.get("quality")]
        if note or failed:
            detail = note
            if failed and not detail:
                names = ", ".join(str(r.get("name") or "?") for r in failed[:4])
                detail = f"{len(failed)} of {len(rows)} value(s) unreadable: {names}"
            advice = self._ifm_transport_advice(host, len(failed), len(rows or []))
            if advice:
                detail = f"{detail} {advice}"
            self._last_partial_error = detail
            _GW_LOG.warning("ifm gateway=%s %s", self.gateway_id, detail)
        else:
            self._ifm_bad_streak = 0
            self._last_partial_error = ""
        for row in rows:
            name = str(row.get("name") or "")
            if not name:
                continue
            # Honour the gateway's tag selection the same way every other driver
            # does; an empty selection means "everything mapped".
            if wanted and name not in wanted:
                continue
            # source/site/area/equipment are REQUIRED on GatewayReading and are
            # what stamps a row with where it came from; every driver supplies
            # them the same way.
            common = dict(
                source=self.config.gateway_type,
                site=self.config.site,
                area=self.config.area,
                equipment=self.config.equipment,
            )
            if row.get("quality"):
                out.append(GatewayReading(
                    ts_utc=ts, tag_name=name,
                    value=float(row.get("value") or 0.0),
                    value_text=None,
                    data_type="BOOL" if row.get("is_bool") else "REAL",
                    quality=192, quality_label="GOOD", **common,
                ))
            else:
                # NULL, never 0.0 — a failed read is the ABSENCE of data, and a
                # fabricated zero would trend as a real flat line.
                out.append(GatewayReading(
                    ts_utc=ts, tag_name=name, value=None,
                    value_text=str(row.get("error") or "read failed"),
                    data_type="", quality=0, quality_label="BAD", **common,
                ))
        return out

    def _read_from_snap7(self) -> List[GatewayReading]:
        try:
            import snap7  # type: ignore
            from snap7.util import get_bool, get_real, get_dint, get_int, get_word, get_dword  # type: ignore
            from snap7.type import Areas  # type: ignore
        except Exception as exc:
            raise RuntimeError(f"Siemens Snap7 reader unavailable (python-snap7 missing): {exc}") from exc

        ip = (self.config.plc_ip or "").strip()
        if not ip:
            raise RuntimeError("Siemens Snap7 read failed: PLC IP is empty.")
        tags = self._get_read_tags()
        if not tags:
            raise RuntimeError("Siemens Snap7 read failed: no tags configured.")

        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        client = snap7.client.Client()
        # Operator 2026-06-23 (Item 10): bound Snap7 connect+send+recv so
        # a half-open S7 session cannot hang the cycle for >8s. The
        # snap7 ParamNumber.PingTimeout / SendTimeout / RecvTimeout
        # values are in milliseconds.
        try:
            from snap7.type import Parameter  # type: ignore  # newer python-snap7
            client.set_param(Parameter.PingTimeout, 2000)
            client.set_param(Parameter.SendTimeout, 4000)
            client.set_param(Parameter.RecvTimeout, 8000)
        except Exception:
            # older python-snap7 layouts: ParamNumber lives elsewhere or
            # the param ids are exposed as ints. Best-effort only — the
            # watchdog still catches anything that escapes this.
            try:
                client.set_param(3, 2000)   # PingTimeout
                client.set_param(7, 4000)   # SendTimeout
                client.set_param(8, 8000)   # RecvTimeout
            except Exception:
                pass
        out: List[GatewayReading] = []
        try:
            # Standard rack/slot for S7-1200/1500; make env-configurable.
            rack = int(os.environ.get("TRUSTNODE_S7_RACK", "0"))
            slot = int(os.environ.get("TRUSTNODE_S7_SLOT", "1"))
            client.connect(ip, rack, slot)
            if not client.get_connected():
                raise RuntimeError(f"Unable to establish Snap7 session to {ip} (rack={rack}, slot={slot}).")

            for raw_tag in tags:
                try:
                    area, db_no, byte_idx, dtype, bit_idx = self._parse_snap7_tag(raw_tag)
                    if area == "DB":
                        size = 4 if dtype in ("REAL", "DINT", "DWORD") else 2 if dtype in ("INT", "WORD") else 1
                        data = client.db_read(db_no, byte_idx, size)
                    else:
                        area_code = Areas.MK if area == "M" else Areas.PE if area == "I" else Areas.PA
                        size = 4 if dtype == "DWORD" else 2 if dtype == "WORD" else 1
                        data = client.read_area(area_code, 0, byte_idx, size)

                    if dtype == "BIT":
                        val = 1.0 if get_bool(data, 0, bit_idx) else 0.0
                    elif dtype == "REAL":
                        val = float(get_real(data, 0))
                    elif dtype == "DINT":
                        val = float(get_dint(data, 0))
                    elif dtype == "DWORD":
                        val = float(get_dword(data, 0))
                    elif dtype == "INT":
                        val = float(get_int(data, 0))
                    elif dtype == "WORD":
                        val = float(get_word(data, 0))
                    else:
                        val = float(data[0])

                    quality, quality_label = self._normalize_quality(self.config.gateway_type, raw_status=0)
                    out.append(
                        GatewayReading(
                            ts_utc=ts,
                            tag_name=raw_tag,
                            value=val,
                            quality=quality,
                            quality_label=quality_label,
                            source=self.config.gateway_type,
                            site=self.config.site,
                            area=self.config.area,
                            equipment=self.config.equipment,
                        )
                    )
                except Exception as tag_exc:
                    raise RuntimeError(f"Snap7 read failed for '{raw_tag}': {tag_exc}") from tag_exc
        finally:
            try:
                client.disconnect()
            except Exception:
                pass
        if not out:
            raise RuntimeError("Siemens Snap7 read failed: no values were read.")
        return out

    def _read_from_opcua(self) -> List[GatewayReading]:
        try:
            from opcua import Client  # noqa: F401  imported for clear error message  # type: ignore
        except Exception as exc:
            raise RuntimeError(f"OPC-UA client not installed: {exc}") from exc

        endpoint = (self.config.opc_url or "").strip() or f"opc.tcp://{self.config.plc_ip.strip()}:4840"
        requested_ids = split_requested_identifiers(self._get_read_tags())
        if not requested_ids:
            raise RuntimeError("OPC-UA read failed: no node ids/tags configured.")

        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        out: List[GatewayReading] = []

        # Persistent session: connect once, reuse across polls. Reconnect
        # only on failure. Mirrors the AB pycomm3 driver pattern.
        try:
            client = self._ensure_opc_client(endpoint)
        except Exception as exc:
            self._close_opc_client()
            raise RuntimeError(f"OPC-UA connect failed for {endpoint}: {exc}") from exc

        try:
            # Resolve once per (endpoint, tag-set). Cached across polls so
            # the per-tag node lookup doesn't happen every second.
            cache_key = f"{endpoint}|{'|'.join(requested_ids)}"
            resolved_targets: list[tuple[str, str]]
            unresolved_items: list[str] = []
            if self._opc_resolve_cache_key == cache_key and self._opc_resolved_targets:
                resolved_targets = self._opc_resolved_targets
            else:
                resolved, unresolved_items = resolve_requested_nodes(client, requested_ids)
                resolved_targets = [(t.requested, t.resolved_node_id) for t in resolved]
                self._opc_resolved_targets = resolved_targets
                self._opc_resolve_cache_key = cache_key
            for unresolved in unresolved_items:
                out.append(
                    GatewayReading(
                        ts_utc=ts,
                        tag_name=unresolved,
                        # NULL, not 0.0 — a failed read is absence of data.
                        value=None,
                        quality=0,
                        quality_label="BAD",
                        source=self.config.gateway_type,
                        site=self.config.site,
                        area=self.config.area,
                        equipment=self.config.equipment,
                    )
                )
            if not resolved_targets:
                raise RuntimeError("OPC-UA read failed: no variable nodes resolved from configured tags.")

            # Batch read: one OPC-UA Read request for ALL nodes instead of
            # one round-trip per tag. With 2 tags this saves ~20ms; with
            # 50 tags it saves ~1 second per cycle.
            nodes = [client.get_node(node_id) for _, node_id in resolved_targets]
            data_values: list = []
            tag_errors: list[str] = []
            try:
                # The python-opcua API:
                #   Client.get_values(nodes)        -> list[Any]  (values only)
                #   ua_client.get_attributes(...)   -> data_values with StatusCode
                # We need StatusCode for quality, so prefer per-node
                # get_data_value() but in a single batched server call.
                # python-opcua's Node.get_data_value() under the hood
                # round-trips one Read; for true batching we use the
                # internal read helper.
                from opcua import ua  # type: ignore
                params = ua.ReadParameters()
                for node in nodes:
                    rv = ua.ReadValueId()
                    rv.NodeId = node.nodeid
                    rv.AttributeId = ua.AttributeIds.Value
                    params.NodesToRead.append(rv)
                result = client.uaclient.read(params)
                data_values = list(result) if result else []
            except Exception as exc:
                # Server doesn't accept batch read, or we hit a transient
                # protocol error. Fall back to per-node reads — slower
                # but never worse than the old code path. If THIS fails
                # too we'll catch it below and trigger a reconnect.
                data_values = []
                for node in nodes:
                    try:
                        data_values.append(node.get_data_value())
                    except Exception as inner:
                        tag_errors.append(f"{node.nodeid}: {inner}")
                        data_values.append(None)
                if tag_errors and not any(dv for dv in data_values):
                    # Wholesale failure → reconnect on next cycle.
                    self._close_opc_client()
                    raise RuntimeError(
                        f"OPC-UA batch read failed and per-node fallback also failed: {exc}; "
                        + "; ".join(tag_errors[:3])
                    ) from exc

            for (requested_tag, _node_id), data_value in zip(resolved_targets, data_values):
                if data_value is None:
                    out.append(
                        GatewayReading(
                            ts_utc=ts,
                            tag_name=requested_tag,
                            # NULL, not 0.0 — a failed read is absence of data.
                        value=None,
                            quality=0,
                            quality_label="BAD",
                            source=self.config.gateway_type,
                            site=self.config.site,
                            area=self.config.area,
                            equipment=self.config.equipment,
                        )
                    )
                    continue
                try:
                    value = data_value.Value.Value
                    status_name = str(data_value.StatusCode.name) if data_value.StatusCode else ""
                    quality, quality_label = self._normalize_quality(
                        self.config.gateway_type,
                        raw_status=status_name,
                    )
                    if value is None:
                        # No value from the server: absence, not zero.
                        num_val, txt_val = None, None
                    else:
                        try:
                            num_val, txt_val = self._coerce_value(value, requested_tag)
                        except Exception:
                            # Unparseable payload — keep the text, no fake zero.
                            num_val, txt_val = None, str(value)
                    out.append(
                        GatewayReading(
                            ts_utc=ts,
                            tag_name=requested_tag,
                            value=num_val,
                            value_text=txt_val,
                            quality=quality,
                            quality_label=quality_label,
                            source=self.config.gateway_type,
                            site=self.config.site,
                            area=self.config.area,
                            equipment=self.config.equipment,
                        )
                    )
                except Exception as exc:
                    tag_errors.append(f"{requested_tag}: {exc}")
                    out.append(
                        GatewayReading(
                            ts_utc=ts,
                            tag_name=requested_tag,
                            # NULL, not 0.0 — a failed read is absence of data.
                        value=None,
                            value_text=str(exc),
                            quality=0,
                            quality_label="BAD",
                            source=self.config.gateway_type,
                            site=self.config.site,
                            area=self.config.area,
                            equipment=self.config.equipment,
                        )
                    )
            # Surface per-tag failures the same way the AB path does. Do
            # NOT raise — keep the GOOD readings flowing.
            good_count = sum(1 for r in out if r.quality >= 192)
            if good_count == 0:
                # Every tag failed → close the session so next cycle
                # reconnects cleanly.
                self._close_opc_client()
                raise RuntimeError(
                    "Every OPC-UA tag failed: " + "; ".join(tag_errors[:6])
                )
            self._last_partial_error = (
                f"{len(tag_errors)} bad OPC-UA tag(s): " + "; ".join(tag_errors[:4])
            ) if tag_errors else ""
            return out
        except Exception:
            # Any exception that escapes here means the session might be
            # in a bad state. Drop it; next cycle will reconnect.
            self._close_opc_client()
            raise

    def _normalize_quality(self, gateway_type: str, raw_quality: Any = None, raw_status: Any = None) -> tuple[int, str]:
        gt = (gateway_type or "").strip().lower()
        if isinstance(raw_quality, int):
            return self._quality_pair(max(0, min(255, raw_quality)))
        if isinstance(raw_quality, bool):
            return self._quality_pair(192 if raw_quality else 0)
        if gt == "siemens_opcua" and isinstance(raw_status, str):
            s = raw_status.strip().lower()
            if "good" in s:
                return 192, "GOOD"
            if "uncertain" in s:
                return 64, "UNCERTAIN"
            if s:
                return 0, "BAD"
        if isinstance(raw_status, int):
            return self._quality_pair(192 if raw_status == 0 else 0)
        return 192, "GOOD"

    def _quality_pair(self, q: int) -> tuple[int, str]:
        if q >= 192:
            return q, "GOOD"
        if q >= 64:
            return q, "UNCERTAIN"
        return q, "BAD"

    def _mark_db_write_success(self, count: int) -> None:
        self.db_write_count += max(0, int(count))
        self.db_last_write_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        # Same event under an honest name: this is the SINK/distribution write,
        # not proof that the local historian holds the data.
        self.sink_write_count = self.db_write_count
        self.sink_last_write_utc = self.db_last_write_utc
        self.db_last_error = None
        self.last_error = None

    def _mark_historian_commit(self, count: int) -> None:
        """A batch of this gateway's readings is durably committed to the local
        historian. Called from the storage writer (v2) and from the legacy
        historian flush — never from the distribution thread, so a wedged
        distributor can no longer freeze the signal the UI trusts."""
        self.historian_write_count += max(0, int(count))
        self.historian_last_write_utc = datetime.now(timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S.%f")[:-3]

    def _mark_db_write_error(self, msg: str) -> None:
        text = str(msg or "")
        self.db_last_error = text
        # Keep transient remote timeout errors visible for diagnostics, but do not
        # downgrade runtime state to hard "DB fails" while store-forward is active.
        s = text.lower()
        transient = (
            "connectiontimeout" in s
            or "connection timeout" in s
            or "timed out" in s
            or "read timeout" in s
            or "could not connect" in s
            or "network is unreachable" in s
        )
        self.last_error = None if transient else text

    # ----------------------------------------------------------------
    # L3c: sink circuit breaker
    # ----------------------------------------------------------------
    def _sink_breaker_skip(self, sink_id: str) -> bool:
        """Return True if writes to this sink should be skipped right now."""
        sid = str(sink_id or "").strip()
        if not sid:
            return False
        open_until = self._sink_breaker_open_until_mono.get(sid, 0.0)
        if open_until and time.monotonic() < open_until:
            return True
        # Cooldown elapsed (or breaker never opened) — let one probe through.
        if open_until and time.monotonic() >= open_until:
            self._sink_breaker_open_until_mono.pop(sid, None)
            self._sink_breaker_fails[sid] = 0
        return False

    def _sink_breaker_record_success(self, sink_id: str) -> None:
        sid = str(sink_id or "").strip()
        if not sid:
            return
        if sid in self._sink_breaker_fails:
            self._sink_breaker_fails[sid] = 0
        self._sink_breaker_open_until_mono.pop(sid, None)

    def _sink_breaker_record_failure(self, sink_id: str, label: str = "") -> None:
        sid = str(sink_id or "").strip()
        if not sid:
            return
        n = self._sink_breaker_fails.get(sid, 0) + 1
        self._sink_breaker_fails[sid] = n
        if n >= self._SINK_BREAKER_THRESHOLD:
            self._sink_breaker_open_until_mono[sid] = time.monotonic() + self._SINK_BREAKER_COOLDOWN_S
            # Surface so the UI banner picks it up.
            self._mark_db_write_error(
                f"Sink '{label or sid}' circuit-breaker tripped after {n} consecutive errors; "
                f"writes paused for {int(self._SINK_BREAKER_COOLDOWN_S)}s. "
                f"Local collection continues."
            )

    def _dispose_db_engine(self) -> None:
        if self._db_engine is not None:
            try:
                self._db_engine.dispose()
            except Exception:
                pass
        self._db_engine = None
        self._db_engine_key = ""
        self._db_schema_ready_key = ""

    def _needs_program_tags(self) -> bool:
        """True when this gateway actually polls PROGRAM-scoped tags.

        Fetching the program-tag database at connect is expensive (a separate
        CIP request sequence per program), so we only pay it when at least one
        configured tag is "Program:...". Controller-only gateways connect as
        fast as they always did.
        """
        for t in (self.config.tags or []):
            if str(t or "").strip().startswith("Program:"):
                return True
        return False

    def _ensure_ab_pycomm3_client(self, path: str, logix_driver_cls):
        if self._ab_pycomm3_client is not None and self._ab_pycomm3_path == path:
            return self._ab_pycomm3_client
        # Serialise connects. start() fires _prewarm_client in a thread AND the
        # run loop's first cycle calls this from another thread; without a lock
        # they race and BOTH open a LogixDriver, doubling the tag-database
        # fetch against the PLC (and sometimes getting one connection
        # rejected). The loser of the race now waits and reuses the winner's
        # cached client.
        with self._ab_connect_lock:
            if self._ab_pycomm3_client is not None and self._ab_pycomm3_path == path:
                return self._ab_pycomm3_client
            self._close_ab_pycomm3_client()
            # init_tags MUST be True so pycomm3 fetches the controller's tag
            # database at connect. Without it, indexed-tag reads such as
            # `SimREAL[1]` fail with "Tag doesn't exist - SimREAL" because
            # pycomm3 strips the [1] suffix and looks up the bare name in
            # its empty cache.
            #
            # init_program_tags is required to read PROGRAM-scoped tags
            # ("Program:MainProgram.Foo"): pycomm3 resolves every read against
            # the cache built at connect, so without it those reads fail with
            # "Tag doesn't exist" and used to be stored as 0.0/BAD — a tag the
            # operator could watch changing in Studio 5000 showed a flat 0.
            # It is enabled ONLY when this gateway polls such tags, because the
            # extra CIP round-trips measurably slow every connect/reconnect.
            want_program_tags = self._needs_program_tags()
            # Sticky de-escalation: once init_program_tags has caused a buffer/
            # packet-space failure on this controller, stop requesting it. The
            # heavy program-tag TEMPLATE read (pycomm3 _read_template) can exceed
            # a busy ControlLogix's packet buffer ("Insufficient Packet Space" /
            # "No buffer memory"), and retrying it every reconnect turns a
            # transient buffer shortage into a permanent connect-fail spiral.
            # Auto-recover: retry program tags again after a cooldown, in case
            # the buffer shortage was transient (a busy batch run, etc.).
            if getattr(self, "_ab_skip_program_tags", False):
                since = time.monotonic() - getattr(self, "_ab_skip_program_tags_mono", 0.0)
                if since < 300.0:
                    want_program_tags = False
                else:
                    self._ab_skip_program_tags = False  # give the full init another chance
            ab_session_attempt(path, "read")
            plc = logix_driver_cls(path, init_tags=True, init_program_tags=want_program_tags)
            # Operator 2026-06-24: write directly to _cfg["socket_timeout"]
            # BEFORE plc.open(). pycomm3 1.2.14 reads this key when it
            # constructs the underlying Socket(timeout=…). Note the typo
            # in pycomm3's property setter (`socket_timout`) means
            # `plc.socket_timeout = X` doesn't take effect; we have to
            # set the dict key directly.
            # Value 2.0s: each per-fragment recv() will time out in 2s,
            # so a maximally-fragmented response can complete in <30s
            # before the watchdog 30s threshold fires. Combined with the
            # read-batching at the read site, a healthy cycle now
            # completes in ~150ms total.
            try:
                sock_timeout = float(
                    os.environ.get("TRUSTNODE_AB_SOCKET_TIMEOUT_SECONDS", "2.0") or "2.0"
                )
                plc._cfg["socket_timeout"] = sock_timeout
            except Exception:
                pass
            try:
                plc.open()
            except Exception as open_exc:
                msg = str(open_exc).lower()
                buffer_err = (
                    "buffer" in msg or "packet space" in msg
                    or "insufficient" in msg or "no memory" in msg
                )
                if want_program_tags and buffer_err:
                    # The controller couldn't serve the program-tag templates.
                    # Latch it off and reconnect controller-only so collection
                    # recovers instead of spiralling on forward_open failures.
                    self._ab_skip_program_tags = True
                    self._ab_skip_program_tags_mono = time.monotonic()
                    _GW_LOG.warning(
                        "ab-open program-tags too heavy for controller (%s) — "
                        "reconnecting controller-only", type(open_exc).__name__,
                    )
                    try:
                        plc.close()
                    except Exception:
                        pass
                    ab_session_attempt(path, "read")
                    plc = logix_driver_cls(path, init_tags=True, init_program_tags=False)
                    try:
                        plc._cfg["socket_timeout"] = float(
                            os.environ.get("TRUSTNODE_AB_SOCKET_TIMEOUT_SECONDS", "2.0") or "2.0"
                        )
                    except Exception:
                        pass
                    plc.open()
                else:
                    raise
            # Also force-apply the timeout to the live socket after open(),
            # in case the open path cached a socket created with a default
            # value before our _cfg update propagated.
            try:
                sock = getattr(getattr(plc, "_sock", None), "sock", None)
                if sock is not None:
                    sock.settimeout(float(
                        os.environ.get("TRUSTNODE_AB_SOCKET_TIMEOUT_SECONDS", "2.0") or "2.0"
                    ))
            except Exception:
                pass
            # One line per connect saying what answered. 2026-12-07: a
            # customer's log could not say which controller the worker had
            # reached, nor that its tag table had come back empty.
            try:
                info = getattr(plc, "info", None) or {}
                rev = info.get("revision") or {}
                table = getattr(plc, "tags", None)
                _GW_LOG.info(
                    "ab-connect gateway=%s route=%s controller=%s rev=%s.%s keyswitch=%s tags=%s programs=%s",
                    self.gateway_id, path, info.get("name") or "?",
                    rev.get("major", "?"), rev.get("minor", "?"), info.get("keyswitch") or "?",
                    len(table) if isinstance(table, dict) else "?",
                    ", ".join(sorted((info.get("programs") or {}).keys())) or "-",
                )
            except Exception:
                pass
            ab_session_opened(path)
            self._ab_pycomm3_client = plc
            self._ab_pycomm3_path = path
            return plc

    def _close_ab_pycomm3_client(self) -> None:
        if self._ab_pycomm3_client is not None:
            try:
                self._ab_pycomm3_client.close()
            except Exception:
                pass
            ab_session_closed(self._ab_pycomm3_path or "")
        self._ab_pycomm3_client = None
        self._ab_pycomm3_path = None

    def _ensure_ab_pylogix_client(self, ip: str, slot: int, plc_cls):
        if self._ab_pylogix_client is not None and self._ab_pylogix_ip == ip and self._ab_pylogix_slot == slot:
            return self._ab_pylogix_client
        self._close_ab_pylogix_client()
        # The client connects on its first Read; the session is counted from
        # here so the budget sees it before the controller does.
        ab_session_attempt(ip, "read")
        comm = plc_cls()
        comm.IPAddress = ip
        comm.ProcessorSlot = int(slot)
        ab_session_opened(ip)
        self._ab_pylogix_client = comm
        self._ab_pylogix_ip = ip
        self._ab_pylogix_slot = int(slot)
        return comm

    def _close_ab_pylogix_client(self) -> None:
        if self._ab_pylogix_client is not None:
            try:
                self._ab_pylogix_client.Close()
            except Exception:
                pass
            ab_session_closed(self._ab_pylogix_ip or "")
        self._ab_pylogix_client = None
        self._ab_pylogix_ip = None
        self._ab_pylogix_slot = None

    def _dispose_gateway_clients(self) -> None:
        self._close_ab_pycomm3_client()
        self._close_ab_pylogix_client()
        self._close_opc_client()

    def _ensure_opc_client(self, endpoint: str):
        """Connect (or return the cached session) for an OPC-UA endpoint.
        Mirrors `_ensure_ab_pycomm3_client`: the worker keeps the session
        alive across polls so each cycle pays one round-trip (the read),
        not six (connect + Hello + CreateSession + ActivateSession +
        Close + TCP teardown). Reconnect on any cycle that throws."""
        from opcua import Client  # type: ignore
        if self._opc_client is not None and self._opc_endpoint == endpoint:
            return self._opc_client
        self._close_opc_client()
        # Operator 2026-06-23 (Item 10): client-level timeout bounds the
        # OPC-UA protocol response time. We also apply a socket-level
        # timeout AFTER connect so a half-open TCP can't hang a CIP
        # read indefinitely — same defense-in-depth as pycomm3.
        opc_timeout = float(os.environ.get("TRUSTNODE_OPC_TIMEOUT_SECONDS", "4.0") or "4.0")
        client = Client(endpoint, timeout=opc_timeout)
        client.connect()
        try:
            sock = getattr(getattr(client, "uaclient", None), "_uasocket", None)
            real_sock = getattr(sock, "_socket", None) if sock is not None else None
            if real_sock is not None:
                real_sock.settimeout(max(opc_timeout, 8.0))
        except Exception:
            # python-opcua's internals are version-specific; if we
            # can't reach the socket the protocol-level timeout still
            # applies and the watchdog catches the rest.
            pass
        self._opc_client = client
        self._opc_endpoint = endpoint
        return client

    def _close_opc_client(self) -> None:
        if self._opc_client is not None:
            try:
                self._opc_client.disconnect()
            except Exception:
                pass
        self._opc_client = None
        self._opc_endpoint = ""

    def _sqlite_url_from_path(self, sqlite_path: str) -> str:
        path_norm = (sqlite_path or "").strip()
        if not path_norm:
            path_norm = self._default_data_file("trustnode_edge.db")
        if path_norm == ":memory:":
            return "sqlite+pysqlite:///:memory:"

        # Resolve relative paths under a writable user directory.
        #
        # DATA-DIR NESTING BUG (2026-07-16): the stock sink config ships
        # sqlite_path="./data/trustnode_edge.db", but _default_data_dir()
        # ALREADY ends in ".../.trustnode_edge/data". Naively joining them
        # produced ".../.trustnode_edge/data/data/trustnode_edge.db" — a
        # SECOND, nested store. The gateway happily wrote 3M rows there while
        # every reader (batch module, trigger daemon, charts) looked at the
        # canonical store and saw an empty historian: no triggers fired, no
        # series/limits/KPIs rendered. Strip a leading "./data/" (or "data/")
        # when the base dir already ends in "data" so the configured default
        # resolves to the SAME file readers use. Absolute paths are untouched —
        # an operator who deliberately points elsewhere still gets that path.
        if not os.path.isabs(path_norm):
            base = self._default_data_dir()
            rel = path_norm.replace("\\", "/").lstrip("./")
            if os.path.basename(os.path.normpath(base)).lower() == "data":
                low = rel.lower()
                if low.startswith("data/"):
                    rel = rel[len("data/"):]
            path_norm = os.path.join(base, rel)
        path_norm = os.path.abspath(path_norm)
        parent = os.path.dirname(path_norm)
        if parent:
            os.makedirs(parent, exist_ok=True)
        path_norm = path_norm.replace("\\", "/")

        if path_norm == ":memory:":
            return "sqlite+pysqlite:///:memory:"
        if len(path_norm) > 2 and path_norm[1] == ":":
            return f"sqlite+pysqlite:///{path_norm}"
        if path_norm.startswith("/"):
            return f"sqlite+pysqlite:///{path_norm}"
        return f"sqlite+pysqlite:///{path_norm}"

    def _default_data_dir(self) -> str:
        env = os.environ.get("TRUSTNODE_DATA_DIR", "").strip()
        if env:
            os.makedirs(env, exist_ok=True)
            return env
        base = os.path.join(os.path.expanduser("~"), ".trustnode_edge", "data")
        os.makedirs(base, exist_ok=True)
        return base

    def _default_data_file(self, filename: str) -> str:
        return os.path.join(self._default_data_dir(), filename)

    def _is_builtin_local_sqlite_sink(self, sink: Optional[Dict[str, Any]]) -> bool:
        """True when `sink` is the stock "Local SQLite" connection pointing at the
        data-dir default file (./data/trustnode_edge.db).

        Operator 2026-08-21 (retention research, design item D10): every reading
        is ALREADY persisted once by app_store.append_historian_rows — the store
        that feeds charts, batches, reports and the AI tools. Writing it a second
        time into trustnode_edge.db (with a raw_payload JSON copy, in rollback-
        journal mode) cost 1.4–6 s per 1 s cycle once that file reached 4.3 GB and
        starved the V2 distribution queue (backlog 6 -> 314 in the 10-min release
        gate of 2026-08-21). The built-in local sink is therefore an ALIAS of the
        historian: db_write_count / db_last_write_utc still advance, but no
        duplicate file write happens. A sqlite sink pointed at ANY other path
        (USB / NAS export) still gets the physical write. Escape hatch for a
        rollback without rebuild: TRUSTNODE_LOCAL_SQLITE_SINK_DEDUP=0.
        """
        try:
            if not isinstance(sink, dict):
                return False
            if str(sink.get("engine") or "").strip().lower() != "sqlite":
                return False
            if os.environ.get("TRUSTNODE_LOCAL_SQLITE_SINK_DEDUP", "1").strip() == "0":
                return False
            configured = str(sink.get("sqlite_path") or "").strip() or "./data/trustnode_edge.db"
            if configured == ":memory:":
                return False
            resolved = self._sqlite_url_from_path(configured).split(":///", 1)[-1]
            default = self._default_data_file("trustnode_edge.db").replace("\\", "/")
            return os.path.normcase(os.path.abspath(resolved)) == os.path.normcase(os.path.abspath(default))
        except Exception:
            return False

    def _note_builtin_sink_dedup_once(self, label: str) -> None:
        if getattr(self, "_builtin_sink_dedup_noted", False):
            return
        self._builtin_sink_dedup_noted = True
        try:
            _GW_LOG.info(
                "gateway=%s sink '%s' is the built-in Local SQLite (data-dir trustnode_edge.db): "
                "rows are already in the historian, duplicate file write skipped "
                "(set TRUSTNODE_LOCAL_SQLITE_SINK_DEDUP=0 to restore the copy)",
                getattr(self, "gateway_id", "?"), label,
            )
        except Exception:
            pass

    def _ensure_buffer_engine(self):
        from sqlalchemy import create_engine, event, text

        buffer_path = (self.db_sink or {}).get("store_forward_path") or self._default_data_file("trustnode_store_forward.db")
        key = self._sqlite_url_from_path(str(buffer_path))
        if self._buffer_engine is None or self._buffer_engine_key != key:
            if self._buffer_engine is not None:
                try:
                    self._buffer_engine.dispose()
                except Exception:
                    pass
            # WAL + a BOUNDED busy_timeout are the whole ballgame here. The
            # store-forward outbox is written from TWO threads at once: the
            # collection executor (via `_enqueue_outbox`, on the hot cycle
            # path) and the background flush daemon (`_flush_remote_outbox_once`
            # → `_mark_sent`/`_mark_failed`). In SQLite's DEFAULT rollback-journal
            # mode a writer takes an exclusive DB lock, so while the flush thread
            # holds it the enqueue blocks — and with NO busy_timeout set, the
            # default handler could keep the enqueue thread parked long enough to
            # exceed the 5 s persist-timeout in `_run_loop`. That abandons the
            # executor thread (it keeps running, holding 1 of only 3 slots); after
            # a few cycles all 3 slots are wedged and the read loop can't run at
            # all → the exact "first row then stall forever until the 300 s
            # cooldown" signature we saw in the field. WAL lets the reader/flush
            # and the writer proceed concurrently, and busy_timeout caps any
            # residual contention at a few hundred ms (well under the 5 s persist
            # budget) so a lock is a fast retriable error, never an unbounded park.
            self._buffer_engine = create_engine(
                key,
                pool_pre_ping=True,
                connect_args={"check_same_thread": False, "timeout": 3.0},
            )

            @event.listens_for(self._buffer_engine, "connect")
            def _set_buffer_pragmas(dbapi_conn, _rec):  # noqa: ANN001
                try:
                    cur = dbapi_conn.cursor()
                    cur.execute("PRAGMA journal_mode=WAL")
                    cur.execute("PRAGMA synchronous=NORMAL")
                    # 3000 ms: a locked DB retries internally for up to 3 s, still
                    # under the 5 s persist-timeout, then raises OperationalError
                    # (caught by the persist path) instead of parking forever.
                    cur.execute("PRAGMA busy_timeout=3000")
                    cur.close()
                except Exception:
                    pass

            self._buffer_engine_key = key
            with self._buffer_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        CREATE TABLE IF NOT EXISTS outbox_readings (
                          id INTEGER PRIMARY KEY AUTOINCREMENT,
                          gateway_id TEXT NOT NULL,
                          ts_utc TEXT NOT NULL,
                          tag_name TEXT NOT NULL,
                          value REAL NULL,
                          value_text TEXT NULL,
                          quality INTEGER NULL,
                          quality_label TEXT NULL,
                          source TEXT NULL,
                          site TEXT NULL,
                          area TEXT NULL,
                          equipment TEXT NULL,
                          raw_payload TEXT NULL,
                          sent_remote INTEGER NOT NULL DEFAULT 0,
                          retries INTEGER NOT NULL DEFAULT 0,
                          last_error TEXT NULL,
                          created_utc TEXT NOT NULL DEFAULT (datetime('now')),
                          sent_utc TEXT NULL,
                          sink_id TEXT NOT NULL DEFAULT ''
                        )
                        """
                    )
                )
                # Operator 2026-06-17 (M10): legacy installs miss the
                # sink_id column. ADD COLUMN IF NOT EXISTS isn't valid
                # in older SQLite; check the schema directly and ALTER
                # only when the column is missing.
                try:
                    cols = [r[1] for r in conn.execute(text("PRAGMA table_info(outbox_readings)")).fetchall()]
                    if "sink_id" not in cols:
                        conn.execute(text("ALTER TABLE outbox_readings ADD COLUMN sink_id TEXT NOT NULL DEFAULT ''"))
                except Exception:
                    pass
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_outbox_unsent ON outbox_readings(sent_remote, id)"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_outbox_gateway_unsent "
                        "ON outbox_readings(gateway_id, sent_remote, id)"
                    )
                )
                # Per-sink backlog index — keeps the per-sink drain
                # cheap when multiple parallel Postgres sinks coexist.
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_outbox_sink_unsent "
                        "ON outbox_readings(sink_id, sent_remote, id)"
                    )
                )
        return self._buffer_engine

    def _enqueue_outbox(self, readings: List[GatewayReading], sink_id: str = "") -> int:
        """Append a batch to the local outbox buffer.

        Operator 2026-06-17 (M10): `sink_id` lets multiple parallel
        Postgres sinks each keep their own backlog. Default "" means
        "primary sink" — the legacy single-target outbox path.
        """
        from sqlalchemy import text

        engine = self._ensure_buffer_engine()
        rows = []
        for r in readings:
            rows.append(
                {
                    "gateway_id": self.gateway_id,
                    "ts_utc": r.ts_utc,
                    "tag_name": r.tag_name,
                    "value": r.value,
                    "value_text": r.value_text,
                    "quality": r.quality,
                    "quality_label": r.quality_label,
                    "source": r.source,
                    "site": r.site,
                    "area": r.area,
                    "equipment": r.equipment,
                    "raw_payload": json.dumps(r.model_dump()),
                    "sink_id": str(sink_id or ""),
                }
            )
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO outbox_readings
                    (gateway_id, ts_utc, tag_name, value, value_text, quality, quality_label, source, site, area, equipment, raw_payload, sink_id)
                    VALUES (:gateway_id, :ts_utc, :tag_name, :value, :value_text, :quality, :quality_label, :source, :site, :area, :equipment, :raw_payload, :sink_id)
                    """
                ),
                rows,
            )
        return len(rows)

    def _load_pending(self, limit: int = 300) -> List[Dict[str, Any]]:
        from sqlalchemy import text

        engine = self._ensure_buffer_engine()
        with engine.begin() as conn:
            rs = conn.execute(
                text(
                    """
                    SELECT id, ts_utc, tag_name, value, value_text, quality, quality_label, source, site, area, equipment
                    FROM outbox_readings
                    WHERE sent_remote = 0 AND gateway_id = :gid
                    ORDER BY id ASC
                    LIMIT :lim
                    """
                ),
                {"gid": self.gateway_id, "lim": max(1, int(limit))},
            )
            return [dict(r._mapping) for r in rs]

    def _mark_sent(self, ids: List[int]) -> None:
        from sqlalchemy import text

        if not ids:
            return
        engine = self._ensure_buffer_engine()
        sent_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE outbox_readings SET sent_remote = 1, sent_utc = :su, last_error = NULL WHERE id = :id"),
                [{"id": int(i), "su": sent_utc} for i in ids],
            )
        self._prune_sent_outbox()

    def _prune_sent_outbox(self) -> None:
        """Delete acknowledged (sent_remote=1) outbox rows older than the
        retention horizon. Without this the store-and-forward DB grows
        unbounded — it reached 2.37M rows / 1.1 GB of already-sent data, which
        slowed every INSERT/UPDATE. Throttled to at most once per 10 min and
        bounded per run so it never holds a long write lock."""
        now = time.monotonic()
        last = getattr(self, "_outbox_prune_mono", 0.0)
        if now - last < 600.0:
            return
        self._outbox_prune_mono = now
        try:
            from sqlalchemy import text
            days = int(os.environ.get("TRUSTNODE_OUTBOX_KEEP_DAYS", "3") or "3")
            cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, days))).strftime("%Y-%m-%d %H:%M:%S")
            engine = self._ensure_buffer_engine()
            with engine.begin() as conn:
                conn.execute(
                    text("DELETE FROM outbox_readings WHERE sent_remote = 1 "
                         "AND (sent_utc IS NULL OR sent_utc < :cut) "
                         "AND id IN (SELECT id FROM outbox_readings WHERE sent_remote = 1 "
                         "AND (sent_utc IS NULL OR sent_utc < :cut) LIMIT 100000)"),
                    {"cut": cutoff},
                )
        except Exception as exc:
            _GW_LOG.debug("outbox-prune skipped gateway=%s: %s", self.gateway_id, exc)

    def _mark_failed(self, ids: List[int], err: str) -> None:
        from sqlalchemy import text

        if not ids:
            return
        engine = self._ensure_buffer_engine()
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE outbox_readings SET retries = retries + 1, last_error = :err WHERE id = :id"),
                [{"id": int(i), "err": (err or '')[:1000]} for i in ids],
            )

    def _count_pending(self) -> int:
        from sqlalchemy import text

        engine = self._ensure_buffer_engine()
        with engine.begin() as conn:
            rs = conn.execute(
                text("SELECT COUNT(*) AS c FROM outbox_readings WHERE sent_remote = 0 AND gateway_id = :gid"),
                {"gid": self.gateway_id},
            )
            row = rs.first()
            return int(row[0] if row else 0)

    def _persist_readings(self, readings: List[GatewayReading], one_time: bool = False) -> None:
        if not readings or not self.db_sink:
            return
        engine = (self.db_sink.get("engine") or "").strip().lower()
        if engine == "postgresql":
            try:
                # Never block real-time collection loop on remote/cloud roundtrips.
                # Enqueue locally and flush in background thread.
                queued = self._enqueue_outbox(readings)
                if queued:
                    self.db_pending_count = max(0, int(self.db_pending_count or 0)) + int(queued)
                self._mark_db_write_success(len(readings))
                self._schedule_remote_flush(engine)
            except Exception as exc:
                self._mark_db_write_error(f"Store-forward pipeline error: {exc}")
        elif engine == "legacy_http":
            try:
                queued = self._enqueue_outbox(readings)
                if queued:
                    self.db_pending_count = max(0, int(self.db_pending_count or 0)) + int(queued)
                self._schedule_remote_flush(engine)
            except Exception as exc:
                self._mark_db_write_error(f"Store-forward pipeline error: {exc}")
        elif engine == "sqlite":
            # History: an earlier no-op shortcut broke `db_write_count` accounting,
            # so the sqlite sink was made a real write-through to the configured
            # file. Operator 2026-08-21: the STOCK "Local SQLite" sink points at the
            # data-dir trustnode_edge.db — a byte-for-byte duplicate of what
            # _broadcast / StorageWriterV2 already commit to
            # app_store.historian_readings. That second write became the slowest
            # stage of every cycle (see _is_builtin_local_sqlite_sink), so the
            # built-in sink now only ACCOUNTS the write (counters, footer, status)
            # and skips the copy. Any other sqlite path is still written for real.
            if self._is_builtin_local_sqlite_sink(self.db_sink):
                self._mark_db_write_success(len(readings))
                self._note_builtin_sink_dedup_once(str(self.db_sink.get("name") or self.db_sink.get("id") or "sqlite"))
            else:
                self._persist_sqlite(readings)
            self.db_pending_count = 0
        elif engine == "csv_file":
            self._persist_csv_file(readings)
            self.db_pending_count = 0
        elif engine == "txt_file":
            self._persist_txt_file(readings)
            self.db_pending_count = 0
        else:
            self.db_pending_count = 0

        # Fan-out write to ALL configured parallel sinks. The previous
        # implementation skipped any sink whose engine matched the
        # primary (line `if sink_engine == engine: continue`), which
        # broke the common case "primary historian PG + extra CSV mirror
        # + extra PG mirror for daily reports". The new rule:
        #   - Skip by *sink identity* (id), not engine, so multiple
        #     csv_file sinks coexist when they point at different files.
        #   - Skip the primary by id, not by reference equality — the
        #     dict instance comparison hid edge cases where the same
        #     row got passed twice.
        #   - Cover every engine, including postgresql / legacy_http:
        #     queue to the outbox the same way the primary path does,
        #     so the cloud / remote sink receives identical rows.
        #   - "MUST be in the csv file the same data the historian got"
        #     — operator's stated guarantee. Each fan-out failure now
        #     surfaces via _mark_db_write_error so the operator can see
        #     when a mirror is silently lagging.
        primary_id = str((self.db_sink or {}).get("id") or "")
        seen_sink_ids: Set[str] = set()
        if primary_id:
            seen_sink_ids.add(primary_id)
        for sink in (self.db_sinks or []):
            if not isinstance(sink, dict):
                continue
            sink_id = str(sink.get("id") or "")
            if sink_id and sink_id in seen_sink_ids:
                continue
            if sink_id:
                seen_sink_ids.add(sink_id)
            if sink.get("enabled") is False:
                continue
            if sink.get("use_gateway") is False:
                # Operator turned off "feed from gateways" for this
                # connection — same gate the primary sink uses.
                continue
            sink_engine = str(sink.get("engine") or "").strip().lower()
            sink_label = str(sink.get("name") or sink.get("id") or sink_engine)
            # L3c: skip this sink while its breaker is open. Local
            # collection has already succeeded via the primary path —
            # the parallel sinks are best-effort mirrors.
            if self._sink_breaker_skip(sink_id):
                continue
            # 2026-09-02: a file sink can carry an export RATE. Without one
            # it writes every cycle, which at a 1 s interval is a file nobody
            # can open. The throttle keeps the LATEST value per tag and
            # releases one row per tag per interval - a sample, not an
            # average, because an average hides the spike the operator opened
            # the file to find. Rate 0 (the default) passes everything
            # through, so existing sinks are untouched.
            sink_readings = readings
            # 2026-11-16: rows released by a one-time trigger edge are THE
            # rows the operator asked for. An export interval held them, and
            # the next edge then replaced them before they were written.
            if sink_engine in ("csv_file", "txt_file", "xlsx_file") and not one_time:
                sink_readings = _file_sinks.due_rows(
                    str(sink.get("id") or sink_label), sink, readings,
                    key_of=lambda r: (self.gateway_id,
                                      str(getattr(r, "tag_name", "") or "")))
                if not sink_readings:
                    continue
            try:
                if sink_engine == "csv_file":
                    self._persist_csv_file_for_sink(sink, sink_readings)
                elif sink_engine == "txt_file":
                    self._persist_txt_file_for_sink(sink, sink_readings)
                elif sink_engine == "xlsx_file":
                    self._persist_xlsx_file_for_sink(sink, sink_readings)
                elif sink_engine == "sqlite":
                    if self._is_builtin_local_sqlite_sink(sink):
                        # Same rule as the primary path: the built-in Local SQLite
                        # sink is an alias of the historian — no duplicate write.
                        self._note_builtin_sink_dedup_once(sink_label)
                    else:
                        self._persist_sqlite_for_sink(sink, readings)
                elif sink_engine == "postgresql":
                    # Operator 2026-06-17 (M4): parallel Postgres sinks
                    # are now writable via the shared sinks_sql helper.
                    # Schema is bootstrapped on first contact and the
                    # writer uses the same row shape as the primary
                    # historian sink. legacy_http is still unsupported.
                    #
                    # 2026-08-22: bounded. This runs on the shared v2
                    # distribution thread; an unbounded WAN write here stops
                    # distribution for EVERY gateway (observed: 300 s blocked
                    # in stage 'sinks', worker replaced by the supervisor).
                    _deadline = self._sink_write_deadline_s()
                    if not self._run_sink_with_deadline(
                        lambda: self._persist_postgres_parallel(sink, sink_label, readings),
                        _deadline, sink_label,
                    ):
                        self._mark_db_write_error(
                            f"Parallel sink '{sink_label}' exceeded the "
                            f"{_deadline:.0f}s write deadline — rows stay buffered in "
                            f"the outbox and the sink is skipped while it recovers"
                        )
                        self._sink_breaker_record_failure(sink_id, sink_label)
                        continue
                elif sink_engine == "legacy_http":
                    self._mark_db_write_error(
                        f"Parallel sink '{sink_label}' (engine legacy_http) "
                        "is not yet supported."
                    )
                else:
                    # Unknown engine on a parallel sink — log so the
                    # operator can spot a typo in the config doc.
                    self._mark_db_write_error(
                        f"Parallel sink '{sink_label}' has unsupported engine '{sink_engine}'"
                    )
                self._sink_breaker_record_success(sink_id)
            except Exception as exc:
                # Parallel sinks are best-effort and should not block
                # primary flow — but they must NOT be silent. Surface
                # the failure exactly like the primary path does.
                self._mark_db_write_error(
                    f"Parallel sink '{sink_label}' write failed: {type(exc).__name__}: {exc}"
                )
                self._sink_breaker_record_failure(sink_id, sink_label)

        # Operator 2026-06-17 (M11b): mirror PLC rows into the
        # Customer DB when `database_mode = customer_sql`, regardless
        # of whether the operator has explicitly added it as a sink.
        # This matches the symmetric behaviour in power_manager so a
        # single Customer DB activation step in Settings → Database
        # picks up both meter AND PLC data automatically.
        try:
            self._mirror_to_customer_db_if_active(readings)
        except Exception:
            # Mirror is never allowed to block / break the primary
            # collection path — the local sink stays canonical.
            pass

        # Operator 2026-06-17 (Phase 3): outbound publish to OPC UA
        # server / MQTT broker for tags that have opted in. Best-effort,
        # never blocks the primary collection path. Both functions are
        # no-ops when the respective service isn't running.
        try:
            self._publish_to_outbound_connections(readings)
        except Exception:
            pass

    def _mirror_to_customer_db_if_active(self, readings: List[GatewayReading]) -> None:
        """Best-effort PLC → Customer-DB mirror.

        Reads `database_mode` + `customer_sql_target` from the edge's
        local app_settings. When mode is `customer_sql` and a target
        is configured, write the batch to that Postgres using the
        shared sinks_sql helpers. Idempotent across reboots because
        sinks_sql.bootstrap_customer_db short-circuits when the schema
        is already in place.

        2026-07-25: failure backoff — after 3 consecutive write failures the
        mirror pauses for 60 s (see the except block below) so a degraded
        cloud can't tax every distribution cycle with a full timeout wait.

        Important: this path does NOT use the outbox (operator could
        still add the customer DB as an explicit parallel sink to
        get the M10 outbox guarantees). We chose best-effort here
        because every PLC poll already enters the primary outbox
        when the primary sink is Postgres — adding a second outbox
        per parallel sink that the operator didn't ask for would
        double the disk write rate.
        """
        if not readings:
            return
        # Failure backoff active? Skip the whole mirror attempt.
        if time.monotonic() < getattr(self, "_mirror_skip_until_mono", 0.0):
            return
        # Skip mirroring if the customer DB is ALREADY one of the
        # configured parallel sinks — that path uses the M10 outbox
        # and would otherwise produce duplicate rows.
        try:
            settings = None
            # get_bootstrap acquires app_store._lock (a cloud-sync thread can
            # hold it). Calling it EVERY cycle from this hot path added lock
            # contention for a value that changes rarely — cache the mirror
            # settings for 10s.
            now_mono = time.monotonic()
            cached = getattr(self, "_mirror_settings_cache", None)
            cached_at = getattr(self, "_mirror_settings_cache_mono", 0.0)
            if cached is not None and (now_mono - cached_at) < 10.0:
                settings = cached
            else:
                from app.state import app_store as _app_store
                bootstrap = _app_store.get_bootstrap(prefer_cloud_reads=False) or {}
                settings = bootstrap.get("app_settings") if isinstance(bootstrap.get("app_settings"), dict) else {}
                self._mirror_settings_cache = settings
                self._mirror_settings_cache_mono = now_mono
        except Exception:
            return
        if not settings:
            return
        if str(settings.get("database_mode") or "local_sqlite").lower() != "customer_sql":
            return
        target = settings.get("customer_sql_target")
        if not isinstance(target, dict) or not target.get("host"):
            return
        # If any configured sink (primary or parallel) already points
        # at the same Postgres (host + database + schema), let that
        # outbox-backed path own the write to avoid duplicates.
        def _sink_matches_target(sink: Dict[str, Any]) -> bool:
            try:
                return (
                    str(sink.get("engine") or "").strip().lower() == "postgresql"
                    and str(sink.get("host") or "").strip() == str(target.get("host") or "").strip()
                    and int(sink.get("port") or 5432) == int(target.get("port") or 5432)
                    and str(sink.get("database") or "").strip() == str(target.get("database") or "").strip()
                    and str(sink.get("schema") or "public").strip() == str(target.get("schema") or "public").strip()
                )
            except Exception:
                return False
        if self.db_sink and _sink_matches_target(self.db_sink):
            return
        for sink in (self.db_sinks or []):
            if _sink_matches_target(sink):
                return

        try:
            from app.services import customer_sql as _cs
            from app.services import sinks_sql as _ss
        except Exception:
            return
        engine, _err = _cs.get_engine(target)
        if engine is None:
            return
        try:
            boot = _ss.bootstrap_customer_db(
                engine,
                schema=str(target.get("schema") or "public"),
                note=f"plc_manager:{self.gateway_id}",
            )
            if not boot.get("ok"):
                return
        except Exception:
            return
        rows = []
        for r in readings:
            rows.append({
                "tenant_id": "default",
                "ts_utc": str(getattr(r, "ts_utc", "") or ""),
                "gateway_id": self.gateway_id,
                "gateway_name": "",
                "device_name": "",
                "plc_ip": "",
                "database_name": "",
                "tag_name": str(getattr(r, "tag_name", "") or ""),
                "value": getattr(r, "value", None),
                "value_text": getattr(r, "value_text", None),
                "quality": getattr(r, "quality", None),
                "quality_label": str(getattr(r, "quality_label", "") or ""),
                "source": str(getattr(r, "source", "") or ""),
            })
        try:
            _ss.write_historian_batch(engine, rows, schema=str(target.get("schema") or "public"))
            _ss.upsert_live_latest(engine, rows, schema=str(target.get("schema") or "public"))
            self._mirror_fail_streak = 0
        except Exception as exc:
            # Drop — local primary sink already has the rows. The
            # operator can promote the customer DB to an explicit
            # parallel sink for outbox-backed durability.
            #
            # 2026-07-25 backoff: this mirror is a synchronous WAN write on
            # the distribution path (measured ~2.3 s/cycle; with the new
            # statement_timeout a dead cloud costs up to 8 s per attempt).
            # After 3 consecutive failures, skip mirroring for 60 s so a
            # cloud outage degrades distribution by seconds, not by
            # 8 s x every cycle.
            self._mirror_fail_streak = int(getattr(self, "_mirror_fail_streak", 0)) + 1
            if self._mirror_fail_streak >= 3:
                self._mirror_skip_until_mono = time.monotonic() + 60.0
                _GW_LOG.warning(
                    "customer-db mirror failing (%d consecutive: %s) — pausing mirror 60s "
                    "(local historian unaffected)",
                    self._mirror_fail_streak, type(exc).__name__,
                )
            return

    def _publish_to_outbound_connections(self, readings: List[GatewayReading]) -> None:
        """Push each reading to whichever OPC UA / MQTT runtime is active
        via the connections_publish dispatcher. No-op when the chosen
        service isn't running or the tag isn't flagged for that protocol.
        """
        if not readings:
            return
        # 2026-10-30: do not enter the outbound path at all unless a service
        # is actually up. The operator's edge does not even license OPC UA,
        # yet its publish call is what wedged collection: a lock held by a
        # self-deadlocked status poll parked BOTH persist workers, and every
        # cycle then paid the full 8s persist timeout (measured: 1s
        # configured, 8.02s actual, last_error=None).
        #
        # The lock bug is fixed at its source, but a separate service must
        # not be able to reach into the collection loop in the first place.
        # is_running() is a cheap flag read and the only thing standing
        # between a dead side-service and the thing that matters.
        try:
            from app.services import connections_publish as cp
            if not cp.any_outbound_active():
                return
        except Exception:
            return
        gw_name = ""
        device_name = ""
        try:
            cfg = self.config
            gw_name = str(getattr(cfg, "name", "") or self.gateway_id)
            device_name = str(getattr(cfg, "device_name", "") or "device")
        except Exception:
            gw_name = self.gateway_id
            device_name = "device"
        for r in readings:
            cp.publish_opcua(
                gateway_id=self.gateway_id,
                device_name=device_name,
                tag_name=r.tag_name,
                value=r.value,
                ts_utc=r.ts_utc,
                quality=r.quality_label,
            )
            cp.publish_mqtt(
                gateway_id=self.gateway_id,
                gateway_name=gw_name,
                device_name=device_name,
                tag_name=r.tag_name,
                value=r.value if r.value_text is None else r.value_text,
                ts_utc=r.ts_utc,
                quality=r.quality_label,
            )

    def _filter_readings_for_sink(
        self,
        sink: Dict[str, Any],
        readings: List[GatewayReading],
    ) -> List[GatewayReading]:
        """Apply per-sink tag filtering and per-sink gateway filtering.

        Operators told us "the csv file is writing every tag", which is
        what the previous fan-out path did. Now a csv_file / txt_file
        sink can carry:

        * `tag_filters`: list of tag names (case-sensitive). When set
          and non-empty, only readings for those tags get written.
        * `gateway_filters`: list of gateway ids. When set and the
          current gateway's id isn't in the list, the sink writes
          NOTHING for this fan-out call. Lets one CSV sink be reused
          for tags from any gateway while excluding others.

        Backwards compatible: an empty / missing list means "accept
        everything", so existing sinks keep their current behaviour.
        """
        tag_filters = sink.get("tag_filters")
        gateway_filters = sink.get("gateway_filters")
        # The worker knows its own id; GatewayConfig does NOT carry one. This
        # read `self.config.gateway_id or self.config.id`, and GatewayConfig has
        # neither field - so it was always "" and a sink with a gateway filter
        # could never match it, returning [] and writing nothing at all. A CSV
        # or TXT export scoped to its own gateway therefore produced an empty
        # file with no error anywhere. Prefer the worker's id and keep the
        # config lookups as a fallback for any caller that does set them.
        gateway_id = (getattr(self, "gateway_id", "")
                      or getattr(self.config, "gateway_id", None)
                      or getattr(self.config, "id", "")
                      or "")
        if gateway_filters:
            allowed_gws = {str(g or "").strip() for g in gateway_filters if g}
            if allowed_gws and str(gateway_id or "") not in allowed_gws:
                return []
        # 2026-11-16: the data filter decides on the WHOLE cycle (every tag
        # the gateway read this time), before the tag filter narrows what is
        # written. A cycle that fails writes nothing to this sink.
        flt = sink.get("data_filter")
        if isinstance(flt, dict) and flt.get("conditions"):
            cycle = {str(r.tag_name or ""): r.value for r in readings}
            if not _hf.cycle_passes(flt, cycle, str(gateway_id or ""), _live_value_of):
                return []
        if tag_filters:
            allowed_tags = {str(t or "").strip() for t in tag_filters if t}
            if allowed_tags:
                return [r for r in readings if str(r.tag_name or "") in allowed_tags]
        return list(readings)

    def _reading_placeholders(self, r: "GatewayReading") -> Dict[str, str]:
        """Map of placeholder names → string values for one reading.
        Used by the custom CSV/TXT format string so the operator can
        compose column layouts without backend changes. Every value is
        already stringified for safe insertion."""
        return {
            "ts_local": _utc_str_to_local_iso(r.ts_utc),
            "ts_utc": str(r.ts_utc or ""),
            "tag_name": str(r.tag_name or ""),
            "value": str(r.value if r.value is not None else ""),
            "value_text": str(getattr(r, "value_text", "") or ""),
            "quality": str(r.quality if r.quality is not None else ""),
            "quality_label": str(r.quality_label or ""),
            "source": str(r.source or ""),
            "site": str(r.site or ""),
            "area": str(r.area or ""),
            "equipment": str(r.equipment or ""),
        }

    #: What a file sink writes when the operator has not said otherwise.
    #: Deliberately WITHOUT site/area/equipment: plant taxonomy in every row of
    #: an export nobody asked it for is the "hardcoded metadata" an operator
    #: objected to on 2026-08-31.
    DEFAULT_SINK_COLUMNS = ("ts_local", "tag_name", "value", "quality_label")

    def _sink_columns(self, sink: Dict[str, Any]) -> list[str]:
        """The columns this sink writes, in order.

        An explicit list wins; otherwise the minimal default. Unknown names are
        kept rather than dropped - they render empty, which is visible in the
        file, where silently discarding a column the operator asked for is not.
        """
        raw = (sink or {}).get("csv_columns")
        if isinstance(raw, str):
            raw = [c.strip() for c in raw.replace("\n", ",").split(",")]
        if isinstance(raw, (list, tuple)):
            cols = [str(c).strip().lstrip("{").rstrip("}") for c in raw if str(c).strip()]
            if cols:
                return cols
        return list(self.DEFAULT_SINK_COLUMNS)

    def _format_csv_row(self, fmt: str, r: "GatewayReading") -> str:
        """Apply a user-supplied format string with {placeholder} tokens.
        Unknown placeholders are left as literal text rather than blowing
        up the entire write loop. Returns the rendered line WITHOUT a
        trailing newline."""
        try:
            return fmt.format_map(_SafeDict(self._reading_placeholders(r)))
        except Exception:
            # Defensive: never let a malformed format string crash the
            # poll cycle. Fall back to a CSV-safe canonical row.
            ph = self._reading_placeholders(r)
            return ",".join(ph[k] for k in (
                "ts_local", "ts_utc", "tag_name", "value", "value_text",
                "quality", "quality_label", "source", "site", "area", "equipment",
            ))

    def _persist_xlsx_file_for_sink(self, sink: Dict[str, Any], readings: List[GatewayReading]) -> bool:
        """Append this cycle to the sink's Excel workbook.

        Same scoping as the CSV sink. The workbook ROLLS OVER (hourly/daily/
        monthly) because .xlsx is a zip and cannot be appended to - every
        write rewrites the file - so a single ever-growing workbook would get
        slower and could lose the whole history to one bad save. Rollover plus
        the export rate keeps each rewrite small.
        """
        filtered = self._filter_readings_for_sink(sink, readings)
        if not filtered:
            return True
        sink_label = str((sink or {}).get("name") or (sink or {}).get("id") or "xlsx_file")
        try:
            file_path = self._resolve_output_file_path(
                (sink or {}).get("file_path") or "", "trustnode_log.xlsx")
            rows = [
                {
                    "ts_utc": r.ts_utc,
                    "gateway_id": self.gateway_id,
                    "gateway_name": str(getattr(self.config, "name", "") or ""),
                    "tag_name": r.tag_name,
                    "value": r.value,
                    "value_text": getattr(r, "value_text", None),
                    "quality": r.quality,
                    "quality_label": r.quality_label,
                    "source": r.source,
                }
                for r in filtered
            ]
            _file_sinks.write_xlsx(file_path, rows,
                                   str((sink or {}).get("rollover") or "daily"),
                                   _utc_str_to_local_iso,
                                   max_file_mb=(sink or {}).get("max_file_mb") or 0,
                                   sink=sink)
            return True
        except Exception as exc:
            self._mark_db_write_error(
                f"XLSX sink '{sink_label}' write failed: {type(exc).__name__}: {exc}"
            )
            return False

    def _write_csv_wide(self, sink: Dict[str, Any], readings: List[GatewayReading]) -> None:
        """2026-11-16, reported: "arranged by timestamp per row is still not
        showing the tags in different columns". The PLC writers never read
        `layout`; only the power-meter path called file_sinks.write_csv, which
        does. Wide files go through that one writer now (header = tag
        columns, a new tag rotates the file, rollover and size limits apply).
        A STRING tag fills its cell with its text."""
        rows = []
        for r in readings:
            v = getattr(r, "value", None)
            rows.append({"ts_utc": str(r.ts_utc or ""), "gateway_id": str(self.gateway_id or ""),
                         "tag_name": str(r.tag_name or ""),
                         "value": v if v is not None else (getattr(r, "value_text", "") or "")})
        _file_sinks.write_csv(self._resolve_output_file_path((sink or {}).get("file_path") or "", "trustnode_log.csv"),
                              sink or {}, rows, _utc_str_to_local_iso)

    def _persist_csv_file_for_sink(self, sink: Dict[str, Any], readings: List[GatewayReading]) -> bool:
        import csv
        filtered = self._filter_readings_for_sink(sink, readings)
        if not filtered:
            return True  # nothing to write but the sink itself is fine
        sink_label = str((sink or {}).get("name") or (sink or {}).get("id") or "csv_file")
        custom_format = str((sink or {}).get("csv_format") or "").strip()
        custom_header = str((sink or {}).get("csv_header") or "").strip()
        if not custom_format and _file_sinks.layout_of(sink or {}) == "wide":
            try:
                self._write_csv_wide(sink, filtered)
                return True
            except Exception as exc:                                 # noqa: BLE001
                _GW_LOG.warning("csv wide write failed sink=%s: %s", sink_label, exc)
                return False
        try:
            file_path = self._resolve_output_file_path((sink or {}).get("file_path") or "", "trustnode_log.csv")
            write_header = (not os.path.exists(file_path)) or os.path.getsize(file_path) == 0
            with open(file_path, "a", encoding="utf-8", newline="") as f:
                if custom_format:
                    # Custom row template: write the optional custom
                    # header as a single literal line, then format each
                    # reading via _format_csv_row.
                    if write_header and custom_header:
                        f.write(custom_header.rstrip("\r\n") + "\n")
                    for r in filtered:
                        f.write(self._format_csv_row(custom_format, r) + "\n")
                else:
                    # The operator's chosen columns, or the minimal default.
                    # A header only when one was explicitly set - an export
                    # feeding another system should not gain a header row
                    # nobody asked for.
                    cols = self._sink_columns(sink)
                    writer = csv.writer(f)
                    if write_header and custom_header:
                        f.write(custom_header.rstrip("\r\n") + "\n")
                    for r in filtered:
                        ph = self._reading_placeholders(r)
                        writer.writerow([ph.get(c, "") for c in cols])
            return True
        except Exception as exc:
            # Bare `except: return False` here was hiding the actual
            # cause from the operator for months. Surface it via the
            # data-sync state so the UI tile shows what's wrong.
            self._mark_db_write_error(
                f"CSV sink '{sink_label}' write failed: {type(exc).__name__}: {exc}"
            )
            try:
                import logging
                logging.getLogger("trustnode.csv-sink").warning(
                    "csv_file sink '%s' (file=%r) write failed: %s",
                    sink_label, (sink or {}).get("file_path"), exc,
                )
            except Exception:
                pass
            return False

    def _persist_txt_file_for_sink(self, sink: Dict[str, Any], readings: List[GatewayReading]) -> bool:
        filtered = self._filter_readings_for_sink(sink, readings)
        if not filtered:
            return True
        sink_label = str((sink or {}).get("name") or (sink or {}).get("id") or "txt_file")
        try:
            file_path = self._resolve_output_file_path((sink or {}).get("file_path") or "", "trustnode_log.txt")
            # Same rule as the CSV sink: a row template wins, then the
            # chosen columns, then a minimal default. The eleven fields
            # hardcoded here carried site/area/equipment in every line of
            # an export nobody asked to carry them.
            custom_format = str((sink or {}).get("csv_format") or "").strip()
            custom_header = str((sink or {}).get("csv_header") or "").strip()
            cols = self._sink_columns(sink)
            sep = str((sink or {}).get("txt_separator") or "|")
            write_header = (not os.path.exists(file_path)) or os.path.getsize(file_path) == 0
            with open(file_path, "a", encoding="utf-8") as f:
                if write_header and custom_header:
                    f.write(custom_header.rstrip("\r\n") + "\n")
                for r in filtered:
                    if custom_format:
                        f.write(self._format_csv_row(custom_format, r) + "\n")
                    else:
                        ph = self._reading_placeholders(r)
                        f.write(sep.join(str(ph.get(c, "")) for c in cols) + "\n")
            return True
        except Exception as exc:
            self._mark_db_write_error(
                f"TXT sink '{sink_label}' write failed: {type(exc).__name__}: {exc}"
            )
            try:
                import logging
                logging.getLogger("trustnode.txt-sink").warning(
                    "txt_file sink '%s' (file=%r) write failed: %s",
                    sink_label, (sink or {}).get("file_path"), exc,
                )
            except Exception:
                pass
            return False

    def _persist_sqlite_for_sink(self, sink: Dict[str, Any], readings: List[GatewayReading]) -> bool:
        try:
            from sqlalchemy import create_engine, text
        except Exception:
            return False
        sqlite_path = (sink.get("sqlite_path") or "./data/trustnode_edge.db").strip()
        table = (sink.get("table") or "plc_readings").strip() or "plc_readings"
        url = self._sqlite_url_from_path(sqlite_path)
        engine = None
        try:
            engine = create_engine(url, pool_pre_ping=True)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        f"""
                        CREATE TABLE IF NOT EXISTS "{table}" (
                          id INTEGER PRIMARY KEY AUTOINCREMENT,
                          ts_utc TEXT NOT NULL DEFAULT (datetime('now')),
                          tag_name TEXT NOT NULL,
                          value REAL NULL,
                          value_text TEXT NULL,
                          quality INTEGER NULL,
                          source TEXT NULL,
                          site TEXT NULL,
                          area TEXT NULL,
                          equipment TEXT NULL,
                          seq INTEGER NULL,
                          raw_payload TEXT NULL
                        )
                        """
                    )
                )
                # Back-fill value_text on tables provisioned before STRING tags
                # were supported (CREATE TABLE IF NOT EXISTS won't add a column).
                try:
                    _cols = [r[1] for r in conn.execute(text(f'PRAGMA table_info("{table}")')).fetchall()]
                    if "value_text" not in _cols:
                        conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN value_text TEXT NULL'))
                except Exception:
                    pass
                conn.execute(
                    text(
                        f"""
                        INSERT INTO "{table}"
                        (ts_utc, tag_name, value, value_text, quality, source, site, area, equipment, raw_payload)
                        VALUES (:ts_utc, :tag_name, :value, :value_text, :quality, :source, :site, :area, :equipment, :raw_payload)
                        """
                    ),
                    [
                        {
                            "ts_utc": r.ts_utc,
                            "tag_name": r.tag_name,
                            "value": r.value,
                            "value_text": r.value_text,
                            "quality": r.quality,
                            "source": r.source,
                            "site": r.site,
                            "area": r.area,
                            "equipment": r.equipment,
                            "raw_payload": json.dumps(r.model_dump()),
                        }
                        for r in readings
                    ],
                )
            return True
        except Exception:
            return False
        finally:
            if engine is not None:
                try:
                    engine.dispose()
                except Exception:
                    pass

    def _mark_outbox_drained(self, *, sink_id: str, count: int) -> int:
        """Mark the oldest `count` unsent outbox rows for this gateway/sink
        as sent. Returns the number of rows actually updated.

        Operator 2026-06-17 (M10): used by the parallel-PG writer after
        a successful sink write so the outbox tail follows the in-flight
        batch.

        Operator 2026-06-18 (data integrity): the SELECT MUST use ORDER BY
        id ASC. The writer enqueues then flushes FIFO, so the rows just
        written to Postgres are the OLDEST unsent rows. DESC marks the
        newest (not-yet-flushed) rows as sent and leaves the
        just-written rows pending — they'd then be re-sent on the next
        flush cycle, producing duplicate rows in the customer DB and
        leaking unsent rows that never drain. The race is exposed at any
        sustained poll rate where the next batch enqueues before the
        previous flush returns (i.e. the normal 1 Hz case).
        """
        if count <= 0:
            return 0
        from sqlalchemy import text
        engine = self._ensure_buffer_engine()
        with engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT id FROM outbox_readings "
                    "WHERE gateway_id = :gid AND sink_id = :sid AND sent_remote = 0 "
                    "ORDER BY id ASC LIMIT :n"
                ),
                {"gid": self.gateway_id, "sid": str(sink_id or ""), "n": int(count)},
            ).fetchall()
            ids = [r[0] for r in rows]
            if not ids:
                return 0
            conn.execute(
                text(
                    "UPDATE outbox_readings "
                    "SET sent_remote = 1, sent_utc = :su, last_error = NULL "
                    "WHERE id IN (" + ",".join(str(i) for i in ids) + ")"
                ),
                {"su": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
            )
            return len(ids)

    def drain_parallel_sink_outbox(self, sink: Dict[str, Any], sink_label: str, max_batch: int = 500) -> int:
        """Drain pending rows for a parallel Postgres sink that has
        recovered. Called from the existing remote-flush scheduler.

        Returns the number of rows successfully written; 0 on failure.
        """
        from sqlalchemy import text
        sink_id = str(sink.get("id") or sink_label)
        engine_buf = self._ensure_buffer_engine()
        with engine_buf.begin() as conn:
            pending = conn.execute(
                text(
                    "SELECT id, ts_utc, tag_name, value, quality, quality_label, source "
                    "FROM outbox_readings "
                    "WHERE sink_id = :sid AND sent_remote = 0 "
                    "ORDER BY id ASC LIMIT :lim"
                ),
                {"sid": sink_id, "lim": int(max_batch)},
            ).mappings().all()
        if not pending:
            return 0
        try:
            from app.services import customer_sql as _cs
            from app.services import sinks_sql as _ss
        except Exception:
            return 0
        target = {
            "engine": "postgresql",
            "host": str(sink.get("host") or "").strip(),
            "port": int(sink.get("port") or 5432),
            "database": str(sink.get("database") or "").strip(),
            "schema": str(sink.get("schema") or "public").strip(),
            "username": str(sink.get("username") or "").strip(),
            "password": str(sink.get("password") or ""),
            "tls": bool(sink.get("tls") or str(sink.get("ssl") or "").lower() in ("1", "true", "require")),
        }
        engine_pg, err = _cs.get_engine(target)
        if engine_pg is None:
            return 0
        rows = []
        for r in pending:
            rows.append({
                "tenant_id": "default",
                "ts_utc": r["ts_utc"],
                "gateway_id": self.gateway_id,
                "gateway_name": "",
                "device_name": "",
                "plc_ip": "",
                "database_name": str(sink.get("name") or sink_id),
                "tag_name": r["tag_name"],
                "value": r["value"],
                "value_text": None,
                "quality": r["quality"],
                "quality_label": r["quality_label"] or "",
                "source": r["source"] or "",
            })
        try:
            _ss.write_historian_batch(engine_pg, rows, schema=target["schema"])
            _ss.upsert_live_latest(engine_pg, rows, schema=target["schema"])
        except Exception:
            return 0
        # All written — mark sent.
        ids = [r["id"] for r in pending]
        with engine_buf.begin() as conn:
            conn.execute(
                text(
                    "UPDATE outbox_readings "
                    "SET sent_remote = 1, sent_utc = :su, last_error = NULL "
                    "WHERE id IN (" + ",".join(str(i) for i in ids) + ")"
                ),
                {"su": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
            )
        return len(ids)

    def _sink_write_deadline_s(self) -> float:
        try:
            return max(2.0, float(os.environ.get("TRUSTNODE_SINK_WRITE_DEADLINE_S", "20") or 20))
        except Exception:
            return 20.0

    def _run_sink_with_deadline(self, fn, deadline_s: float, label: str) -> bool:
        """Run a network sink write with a HARD ceiling.

        Returns True if it finished inside the deadline (exceptions propagate to
        the caller's handler), False if it did not. On False the call is
        abandoned on its own daemon thread — it cannot be interrupted, but it can
        no longer hold the distribution pipeline. Rows are already in the per-sink
        outbox, so nothing is lost: the flush worker re-sends them.
        """
        done = threading.Event()
        box: Dict[str, BaseException] = {}

        def _runner() -> None:
            try:
                fn()
            except BaseException as exc:      # noqa: BLE001 - re-raised below
                box["exc"] = exc
            finally:
                done.set()

        threading.Thread(target=_runner, daemon=True,
                         name=f"tn-sink-{str(label)[:24]}").start()
        if not done.wait(max(2.0, float(deadline_s))):
            return False
        exc = box.get("exc")
        if exc is not None:
            raise exc
        return True

    def _persist_postgres_parallel(
        self,
        sink: Dict[str, Any],
        sink_label: str,
        readings: List[GatewayReading],
    ) -> None:
        """Write a batch to a parallel Postgres sink via sinks_sql.

        Operator 2026-06-17 (M4): the legacy single-target outbox is
        kept for the primary sink. For parallel Postgres sinks this
        helper is used directly — best-effort, no store-and-forward
        yet (M4 ships the writer; the per-sink outbox is M4b if/when
        an operator complains about row loss during sink downtime).
        """
        try:
            from app.services import customer_sql as _cs
            from app.services import sinks_sql as _ss
        except Exception as exc:
            self._mark_db_write_error(
                f"Parallel sink '{sink_label}' import failed: {exc}"
            )
            return

        # Convert the sink config into the (engine,host,port,...) shape
        # customer_sql expects. sinks may carry `tls` either as bool or
        # as the legacy "ssl" string — normalise both.
        target = {
            "engine": "postgresql",
            "host": str(sink.get("host") or "").strip(),
            "port": int(sink.get("port") or 5432),
            "database": str(sink.get("database") or "").strip(),
            "schema": str(sink.get("schema") or "public").strip(),
            "username": str(sink.get("username") or "").strip(),
            "password": str(sink.get("password") or ""),
            "tls": bool(sink.get("tls") or str(sink.get("ssl") or "").lower() in ("1", "true", "require")),
        }
        engine, err = _cs.get_engine(target)
        if engine is None:
            self._mark_db_write_error(
                f"Parallel sink '{sink_label}' connect failed: {err}"
            )
            return

        # Best-effort schema bootstrap. After the first success the
        # cache short-circuits subsequent calls so this stays cheap.
        try:
            boot = _ss.bootstrap_customer_db(engine, schema=target["schema"], note=f"plc_manager:{sink_label}")
            if not boot.get("ok"):
                self._mark_db_write_error(
                    f"Parallel sink '{sink_label}' schema bootstrap failed: {boot.get('error') or 'unknown'}"
                )
                return
        except Exception as exc:
            self._mark_db_write_error(
                f"Parallel sink '{sink_label}' bootstrap raised: {type(exc).__name__}: {exc}"
            )
            return

        # Convert GatewayReading instances → dict rows matching the
        # historian schema in sinks_sql. The same row shape feeds both
        # historian and live_latest.
        rows: List[Dict[str, Any]] = []
        for r in readings:
            rows.append({
                "tenant_id": str(getattr(r, "tenant_id", "") or "default"),
                "ts_utc": str(getattr(r, "ts_utc", "") or ""),
                "gateway_id": str(getattr(r, "gateway_id", "") or ""),
                "gateway_name": str(getattr(r, "gateway_name", "") or ""),
                "device_name": str(getattr(r, "device_name", "") or ""),
                "plc_ip": str(getattr(r, "plc_ip", "") or ""),
                "database_name": str(sink.get("name") or sink.get("id") or ""),
                "tag_name": str(getattr(r, "tag_name", "") or ""),
                "value": getattr(r, "value", None),
                "value_text": getattr(r, "value_text", None),
                "quality": getattr(r, "quality", None),
                "quality_label": str(getattr(r, "quality_label", "") or ""),
                "source": str(getattr(r, "source", "") or ""),
            })

        # Operator 2026-06-17 (M10): outbox-first semantics. We enqueue
        # to the per-sink backlog before attempting the network write
        # so a transient PG outage doesn't drop rows. On a successful
        # write the matching outbox rows are marked sent.
        sink_id = str(sink.get("id") or sink_label)
        try:
            self._enqueue_outbox(readings, sink_id=sink_id)
        except Exception as exc:
            # If we can't even buffer locally we're in serious trouble —
            # log and bail; the desktop SQLite is still authoritative.
            self._mark_db_write_error(
                f"Parallel sink '{sink_label}' enqueue failed: {type(exc).__name__}: {exc}"
            )
            return

        try:
            written = _ss.write_historian_batch(engine, rows, schema=target["schema"])
            up = _ss.upsert_live_latest(engine, rows, schema=target["schema"])
            # Mark these outbox rows as sent. We can't pinpoint the
            # exact ids without re-querying, so we mark the most recent
            # `len(readings)` unsent rows for this (gateway, sink) —
            # safe because the writer queues + drains FIFO.
            try:
                self._mark_outbox_drained(sink_id=sink_id, count=len(rows))
            except Exception:
                pass
            logger.debug(
                "parallel pg sink '%s' wrote %d historian + %d live_latest",
                sink_label, written, up,
            )
        except Exception as exc:
            # Don't mark the outbox rows as drained; the next flush
            # tick will retry them.
            self._mark_db_write_error(
                f"Parallel sink '{sink_label}' write failed (rows buffered): {type(exc).__name__}: {exc}"
            )

    def _schedule_remote_flush(self, engine_name: str) -> None:
        now_mono = time.monotonic()
        with self._remote_flush_lock:
            if self._remote_flush_inflight:
                return
            if now_mono - self._remote_last_flush_started_monotonic < self._remote_flush_min_interval_seconds:
                return
            self._remote_flush_inflight = True
            self._remote_last_flush_started_monotonic = now_mono
        thread = threading.Thread(
            target=self._flush_remote_outbox_once,
            args=(engine_name,),
            daemon=True,
            name=f"tn-flush-{self.gateway_id}",
        )
        thread.start()

    def _flush_remote_outbox_once(self, engine_name: str) -> None:
        schedule_again = False
        try:
            # Higher defaults reduce pending buildup and cloud lag under multi-tag 1s gateways.
            max_batches = max(1, int(os.environ.get("TRUSTNODE_REMOTE_FLUSH_MAX_BATCHES", "40") or "40"))
            batch_limit = max(50, int(os.environ.get("TRUSTNODE_REMOTE_FLUSH_BATCH_LIMIT", "500") or "500"))
            for _ in range(max_batches):
                pending = self._load_pending(batch_limit)
                if not pending:
                    break
                pending_readings = [
                    GatewayReading(
                        ts_utc=str(r.get("ts_utc") or ""),
                        tag_name=str(r.get("tag_name") or ""),
                        # NULL stays NULL — fabricating 0.0 here turned every
                        # cloud STRING tag into a fake "0.000" (seen on cloud
                        # dashboards/KPIs). value_text carries the string.
                        value=(float(r.get("value")) if r.get("value") is not None else None),
                        value_text=(str(r.get("value_text")) if r.get("value_text") is not None else None),
                        quality=int(r.get("quality") if r.get("quality") is not None else 0),
                        quality_label=str(r.get("quality_label") or "UNKNOWN"),
                        source=str(r.get("source") or ""),
                        site=str(r.get("site") or ""),
                        area=str(r.get("area") or ""),
                        equipment=str(r.get("equipment") or ""),
                    )
                    for r in pending
                ]
                ok = self._persist_postgresql(pending_readings) if engine_name == "postgresql" else self._persist_legacy_http(pending_readings)
                ids = [int(r["id"]) for r in pending if r.get("id") is not None]
                if ok:
                    self._mark_sent(ids)
                else:
                    self._mark_failed(ids, self.db_last_error or "remote write failed")
                    # Avoid tight retry loops on remote outage/timeouts.
                    time.sleep(max(0.2, float(os.environ.get("TRUSTNODE_REMOTE_FLUSH_FAIL_SLEEP_SECONDS", "1.0") or "1.0")))
                    break
            self.db_pending_count = self._count_pending()
            schedule_again = self.db_pending_count > 0
        except Exception as exc:
            self._mark_db_write_error(f"Store-forward flush error: {exc}")
            try:
                self.db_pending_count = self._count_pending()
                schedule_again = self.db_pending_count > 0
            except Exception:
                pass
        finally:
            with self._remote_flush_lock:
                self._remote_flush_inflight = False
        if schedule_again and self.running:
            self._schedule_remote_flush(engine_name)

    def _resolve_output_file_path(self, raw_path: str, fallback_name: str) -> str:
        path_in = (raw_path or "").strip()
        if not path_in:
            path_in = self._default_data_file(fallback_name)
        if not os.path.isabs(path_in):
            path_in = os.path.join(self._default_data_dir(), path_in)
        full = os.path.abspath(path_in)
        parent = os.path.dirname(full)
        if parent:
            os.makedirs(parent, exist_ok=True)
        return full

    def _persist_csv_file(self, readings: List[GatewayReading]) -> bool:
        import csv

        # 2026-11-16: the gateway's OWN CSV connection honours its layout and
        # its tag/gateway selection too (it wrote every tag, one per row).
        _sink = self.db_sink or {}
        if (_file_sinks.layout_of(_sink) == "wide"
                and not str(_sink.get("csv_format") or "").strip()):
            try:
                picked = self._filter_readings_for_sink(_sink, readings)
                if picked:
                    self._write_csv_wide(_sink, picked)
                self._mark_db_write_success(len(readings))
                return True
            except Exception as exc:                                 # noqa: BLE001
                _GW_LOG.warning("csv wide write failed (primary): %s", exc)
                return False
        try:
            file_path = self._resolve_output_file_path((self.db_sink or {}).get("file_path") or "", "trustnode_log.csv")
            write_header = (not os.path.exists(file_path)) or os.path.getsize(file_path) == 0
            with open(file_path, "a", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                if write_header:
                    writer.writerow(["ts_local", "ts_utc", "tag_name", "value", "value_text", "quality", "quality_label", "source", "site", "area", "equipment"])
                # 2026-11-16: the connection's own tag/gateway selection, as
                # every parallel export already does (none set = every row).
                for r in self._filter_readings_for_sink(_sink, readings):
                    writer.writerow([
                        _utc_str_to_local_iso(r.ts_utc),
                        r.ts_utc,
                        r.tag_name,
                        r.value,
                        getattr(r, "value_text", "") or "",
                        r.quality,
                        r.quality_label,
                        r.source,
                        r.site,
                        r.area,
                        r.equipment,
                    ])
            self._mark_db_write_success(len(readings))
            return True
        except Exception as exc:
            self._mark_db_write_error(f"DB write failed (csv_file): {exc}")
            return False

    def _persist_txt_file(self, readings: List[GatewayReading]) -> bool:
        try:
            file_path = self._resolve_output_file_path((self.db_sink or {}).get("file_path") or "", "trustnode_log.txt")
            with open(file_path, "a", encoding="utf-8") as f:
                for r in readings:
                    txt = getattr(r, "value_text", "") or ""
                    f.write(
                        f"{_utc_str_to_local_iso(r.ts_utc)}|{r.ts_utc}|{r.tag_name}|{r.value}|{txt}|"
                        f"{r.quality}|{r.quality_label}|{r.source}|{r.site}|{r.area}|{r.equipment}\n"
                    )
            self._mark_db_write_success(len(readings))
            return True
        except Exception as exc:
            self._mark_db_write_error(f"DB write failed (txt_file): {exc}")
            return False

    def _persist_postgresql(self, readings: List[GatewayReading]) -> bool:
        try:
            from sqlalchemy import create_engine, text
        except Exception as exc:
            self._mark_db_write_error(f"DB writer unavailable (SQLAlchemy missing): {exc}")
            return False

        host = (self.db_sink.get("host") or "").strip()
        port = int(self.db_sink.get("port") or 0)
        database = (self.db_sink.get("database") or "").strip() or "postgres"
        username = (self.db_sink.get("username") or "").strip()
        password = self.db_sink.get("password") or ""
        schema = (self.db_sink.get("schema") or "public").strip() or "public"
        table = (self.db_sink.get("table") or "plc_readings").strip() or "plc_readings"
        tls = bool(self.db_sink.get("tls", True))
        if not host or not port or not username:
            self._mark_db_write_error("DB sink postgresql is missing host/port/username")
            return False

        targets: list[tuple[str, int, str, str]] = [(host, port, username, "primary")]
        try:
            auto_pooler = str(os.environ.get("TRUSTNODE_SUPABASE_POOLER_AUTO", "1") or "1").strip().lower() in {"1", "true", "yes", "on"}
            if auto_pooler and host.startswith("db.") and host.endswith(".supabase.co") and int(port) == 5432:
                project_ref = host[len("db.") : -len(".supabase.co")].strip()
                pooler_host = str(os.environ.get("TRUSTNODE_SUPABASE_POOLER_HOST", "aws-1-eu-west-1.pooler.supabase.com") or "").strip()
                pooler_port = int(os.environ.get("TRUSTNODE_SUPABASE_POOLER_PORT", "6543") or "6543")
                pooler_user = username
                if username == "postgres" and project_ref:
                    pooler_user = f"postgres.{project_ref}"
                if pooler_host:
                    targets.append((pooler_host, pooler_port, pooler_user, "supabase_pooler"))
        except Exception:
            pass

        last_exc: Exception | None = None
        for tgt_host, tgt_port, tgt_user, tgt_kind in targets:
            url = f"postgresql+psycopg://{quote_plus(tgt_user)}:{quote_plus(password)}@{tgt_host}:{tgt_port}/{quote_plus(database)}"
            key = f"pg|{url}|{schema}|{table}|{tls}|{tgt_kind}"
            try:
                if self._db_engine is None or self._db_engine_key != key:
                    self._dispose_db_engine()
                    self._db_engine = create_engine(
                        url,
                        pool_pre_ping=True,
                        pool_recycle=60,
                        connect_args={
                            "sslmode": "require" if tls else "disable",
                            "connect_timeout": max(1, int(os.environ.get("TRUSTNODE_PG_CONNECT_TIMEOUT_SECONDS", "6") or "6")),
                            "options": os.environ.get(
                                "TRUSTNODE_PG_OPTIONS",
                                "-c statement_timeout=5000 -c lock_timeout=1500 -c idle_in_transaction_session_timeout=5000",
                            ),
                            "prepare_threshold": None,
                        },
                    )
                    self._db_engine_key = key
                if self._db_schema_ready_key != key:
                    with self._db_engine.begin() as conn:
                        if schema != "public":
                            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
                        conn.execute(
                            text(
                                f"""
                                CREATE TABLE IF NOT EXISTS "{schema}"."{table}" (
                                  id BIGSERIAL PRIMARY KEY,
                                  ts_utc TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                                  tag_name TEXT NOT NULL,
                                  value DOUBLE PRECISION NULL,
                                  value_text TEXT NULL,
                                  quality INTEGER NULL,
                                  quality_label TEXT NULL,
                                  source TEXT NULL,
                                  gateway_id TEXT NULL,
                                  gateway_name TEXT NULL,
                                  device_name TEXT NULL,
                                  plc_ip TEXT NULL,
                                  database_name TEXT NULL,
                                  site TEXT NULL,
                                  area TEXT NULL,
                                  equipment TEXT NULL,
                                  tenant_id TEXT NULL,
                                  seq BIGINT NULL,
                                  raw_payload JSONB NULL,
                                  created_utc TIMESTAMPTZ NULL
                                )
                                """
                            )
                        )
                        # Keep compatibility with already-provisioned tables that were
                        # created before cloud mirror columns existed.
                        # value_text carries STRING-typed tag values (PLC STRING,
                        # OPC-UA String). Without it a status string would only
                        # survive inside raw_payload JSON — not queryable.
                        conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS value_text TEXT'))
                        conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS quality_label TEXT'))
                        conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS gateway_id TEXT'))
                        conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS gateway_name TEXT'))
                        conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS device_name TEXT'))
                        conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS plc_ip TEXT'))
                        conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS database_name TEXT'))
                        conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS tenant_id TEXT'))
                        conn.execute(text(f'ALTER TABLE "{schema}"."{table}" ADD COLUMN IF NOT EXISTS created_utc TIMESTAMPTZ'))
                        # Keep a lightweight latest-value table hot for cloud clients.
                        conn.execute(
                            text(
                                f"""
                                CREATE TABLE IF NOT EXISTS "{schema}"."live_latest" (
                                  tenant_id TEXT NOT NULL DEFAULT 'default',
                                  gateway_id TEXT NOT NULL,
                                  tag_name TEXT NOT NULL,
                                  ts_utc TIMESTAMPTZ NOT NULL,
                                  source TEXT NULL,
                                  gateway_name TEXT NULL,
                                  device_name TEXT NULL,
                                  plc_ip TEXT NULL,
                                  database_name TEXT NULL,
                                  value DOUBLE PRECISION NULL,
                                  value_text TEXT NULL,
                                  quality INTEGER NULL,
                                  quality_label TEXT NULL,
                                  updated_utc TIMESTAMPTZ NULL,
                                  PRIMARY KEY (tenant_id, gateway_id, tag_name)
                                )
                                """
                            )
                        )
                        conn.execute(text(f'ALTER TABLE "{schema}"."live_latest" ADD COLUMN IF NOT EXISTS value_text TEXT'))
                        conn.execute(text(f'CREATE INDEX IF NOT EXISTS "ix_live_latest_tenant_ts" ON "{schema}"."live_latest"(tenant_id, ts_utc DESC)'))
                        conn.execute(text(f'CREATE INDEX IF NOT EXISTS "ix_live_latest_ts" ON "{schema}"."live_latest"(ts_utc DESC)'))
                        self._db_schema_ready_key = key
                tenant_id = normalize_tenant_id(str(self.db_sink.get("tenant_id") or os.environ.get("TRUSTNODE_TENANT_ID") or "default"))
                db_name = str(self.db_sink.get("name") or database or "").strip()
                now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                rows = [
                    {
                        "ts_utc": r.ts_utc,
                        "tag_name": r.tag_name,
                        "value": r.value,
                        "value_text": r.value_text,
                        "quality": r.quality,
                        "quality_label": r.quality_label,
                        "source": r.source,
                        "gateway_id": self.gateway_id,
                        "gateway_name": str(getattr(self.config, "name", "") or self.gateway_id),
                        "device_name": str(getattr(self.config, "device_name", "") or ""),
                        "plc_ip": self.config.plc_ip,
                        "database_name": db_name,
                        "site": r.site,
                        "area": r.area,
                        "equipment": r.equipment,
                        "tenant_id": tenant_id,
                        "created_utc": now_utc,
                        "raw_payload": json.dumps(r.model_dump()),
                    }
                    for r in readings
                ]
                latest_by_tag: dict[str, dict[str, Any]] = {}
                for row in rows:
                    tag_name = str(row.get("tag_name") or "")
                    if not tag_name:
                        continue
                    prev = latest_by_tag.get(tag_name)
                    if not prev:
                        latest_by_tag[tag_name] = row
                        continue
                    prev_ts = str(prev.get("ts_utc") or "")
                    cur_ts = str(row.get("ts_utc") or "")
                    if cur_ts >= prev_ts:
                        latest_by_tag[tag_name] = row
                live_rows = [
                    {
                        "tenant_id": str(r.get("tenant_id") or tenant_id),
                        "gateway_id": str(r.get("gateway_id") or self.gateway_id),
                        "tag_name": str(r.get("tag_name") or ""),
                        "ts_utc": str(r.get("ts_utc") or now_utc),
                        "source": str(r.get("source") or ""),
                        "gateway_name": str(r.get("gateway_name") or self.gateway_id),
                        "device_name": str(r.get("device_name") or ""),
                        "plc_ip": str(r.get("plc_ip") or self.config.plc_ip),
                        "database_name": str(r.get("database_name") or db_name),
                        "value": r.get("value"),
                        "value_text": r.get("value_text"),
                        "quality": r.get("quality"),
                        "quality_label": str(r.get("quality_label") or ""),
                        "updated_utc": now_utc,
                    }
                    for r in latest_by_tag.values()
                ]
                with self._db_engine.begin() as conn:
                    conn.execute(
                        text(
                            f"""
                            INSERT INTO "{schema}"."{table}"
                            (ts_utc, tag_name, value, value_text, quality, quality_label, source, gateway_id, gateway_name, device_name, plc_ip, database_name, site, area, equipment, tenant_id, created_utc, raw_payload)
                            VALUES (CAST(:ts_utc AS timestamptz), :tag_name, :value, :value_text, :quality, :quality_label, :source, :gateway_id, :gateway_name, :device_name, :plc_ip, :database_name, :site, :area, :equipment, :tenant_id, CAST(:created_utc AS timestamptz), CAST(:raw_payload AS jsonb))
                            """
                        ),
                        rows,
                    )
                    if live_rows:
                        conn.execute(
                            text(
                                f"""
                                INSERT INTO "{schema}"."live_latest"
                                (tenant_id, gateway_id, tag_name, ts_utc, source, gateway_name, device_name, plc_ip, database_name, value, value_text, quality, quality_label, updated_utc)
                                VALUES
                                (:tenant_id, :gateway_id, :tag_name, CAST(:ts_utc AS timestamptz), :source, :gateway_name, :device_name, :plc_ip, :database_name, :value, :value_text, :quality, :quality_label, CAST(:updated_utc AS timestamptz))
                                ON CONFLICT(tenant_id, gateway_id, tag_name) DO UPDATE SET
                                  ts_utc = excluded.ts_utc,
                                  source = excluded.source,
                                  gateway_name = excluded.gateway_name,
                                  device_name = excluded.device_name,
                                  plc_ip = excluded.plc_ip,
                                  database_name = excluded.database_name,
                                  value = excluded.value,
                                  value_text = excluded.value_text,
                                  quality = excluded.quality,
                                  quality_label = excluded.quality_label,
                                  updated_utc = excluded.updated_utc
                                """
                            ),
                            live_rows,
                        )
                    self._mark_db_write_success(len(rows))
                    return True
            except Exception as exc:
                last_exc = exc
                # Retry once with fallback target (e.g. Supabase pooler over IPv4).
                continue

        self._mark_db_write_error(f"DB write failed (postgresql): {last_exc}")
        return False

    def _persist_sqlite(self, readings: List[GatewayReading]) -> bool:
        try:
            from sqlalchemy import create_engine, text
        except Exception as exc:
            self._mark_db_write_error(f"DB writer unavailable (SQLAlchemy missing): {exc}")
            return False
        sqlite_path = (self.db_sink.get("sqlite_path") or "./data/trustnode_edge.db").strip()
        table = (self.db_sink.get("table") or "plc_readings").strip() or "plc_readings"
        url = self._sqlite_url_from_path(sqlite_path)
        key = f"sqlite|{url}|{table}"
        try:
            if self._db_engine is None or self._db_engine_key != key:
                self._dispose_db_engine()
                self._db_engine = create_engine(url, pool_pre_ping=True)
                self._db_engine_key = key
            if self._db_schema_ready_key != key:
                with self._db_engine.begin() as conn:
                    conn.execute(
                        text(
                            f"""
                            CREATE TABLE IF NOT EXISTS "{table}" (
                              id INTEGER PRIMARY KEY AUTOINCREMENT,
                              ts_utc TEXT NOT NULL DEFAULT (datetime('now')),
                              tag_name TEXT NOT NULL,
                              value REAL NULL,
                              value_text TEXT NULL,
                              quality INTEGER NULL,
                              source TEXT NULL,
                              site TEXT NULL,
                              area TEXT NULL,
                              equipment TEXT NULL,
                              seq INTEGER NULL,
                              raw_payload TEXT NULL
                            )
                            """
                        )
                    )
                self._db_schema_ready_key = key
            rows = [
                {
                    "ts_utc": r.ts_utc,
                    "tag_name": r.tag_name,
                    "value": r.value,
                    "value_text": r.value_text,
                    "quality": r.quality,
                    "source": r.source,
                    "site": r.site,
                    "area": r.area,
                    "equipment": r.equipment,
                    "raw_payload": json.dumps(r.model_dump()),
                }
                for r in readings
            ]
            with self._db_engine.begin() as conn:
                # Back-fill value_text on tables provisioned before STRING tags
                # were supported (CREATE TABLE IF NOT EXISTS won't add a column).
                try:
                    _cols = [r[1] for r in conn.execute(text(f'PRAGMA table_info("{table}")')).fetchall()]
                    if "value_text" not in _cols:
                        conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN value_text TEXT NULL'))
                except Exception:
                    pass
                conn.execute(
                    text(
                        f"""
                        INSERT INTO "{table}"
                        (ts_utc, tag_name, value, value_text, quality, source, site, area, equipment, raw_payload)
                        VALUES (:ts_utc, :tag_name, :value, :value_text, :quality, :source, :site, :area, :equipment, :raw_payload)
                        """
                    ),
                    rows,
                )
            self._mark_db_write_success(len(rows))
            return True
        except Exception as exc:
            self._mark_db_write_error(f"DB write failed (sqlite): {exc}")
            return False

    def _persist_legacy_http(self, readings: List[GatewayReading]) -> bool:
        try:
            import requests
        except Exception as exc:
            self._mark_db_write_error(f"Legacy writer unavailable (requests missing): {exc}")
            return False
        url = (self.db_sink.get("legacy_url") or "").strip()
        token = (self.db_sink.get("legacy_api_token") or "").strip()
        if not url or not token:
            self._mark_db_write_error("DB sink legacy_http is missing URL or API token")
            return False
        try:
            payload = {
                "readings": [r.model_dump() for r in readings],
                "source": self.db_sink.get("source") or "",
                "site": self.db_sink.get("site") or "",
                "area": self.db_sink.get("area") or "",
                "equipment": self.db_sink.get("equipment") or "",
            }
            response = requests.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json", "X-API-TOKEN": token},
                timeout=4.0,
            )
            if response.status_code not in (200, 201, 400):
                self._mark_db_write_error(f"DB write failed (legacy_http): HTTP {response.status_code}")
                return False
            self._mark_db_write_success(len(readings))
            return True
        except Exception as exc:
            self._mark_db_write_error(f"DB write failed (legacy_http): {exc}")
            return False


def _safe_put(q: "asyncio.Queue", message: Dict[str, Any]) -> None:
    """Drop the oldest rather than block when a slow viewer falls behind.

    Runs ON the subscriber's own loop, so the queue is touched by its owner.
    """
    try:
        if q.full():
            try:
                q.get_nowait()
            except Exception:
                pass
        q.put_nowait(message)
    except Exception:
        pass


class PLCManager:
    def __init__(self) -> None:
        self.max_gateways = 5
        self.workers: Dict[str, GatewayWorker] = {}
        self.active_gateway_id: str | None = None
        self.legacy_config = GatewayConfig()
        self._subscribers: Set[asyncio.Queue] = set()
        # Event-loop handle for thread-safe WS fanout (V2 readers). Captured
        # lazily the first time a gateway starts on the loop.
        self._loop: asyncio.AbstractEventLoop | None = None
        # 2026-09-02: the trigger set the operator saved, held HERE.
        #
        # _refresh_global_triggers() used to rebuild the set purely by walking
        # self.workers, and apply_collection_triggers() wrote the rules onto
        # each worker and then read them back from those same workers. On a
        # site with a power meter and NO PLC gateway there are no workers, so
        # the rules were written nowhere and read back as nothing - the gate
        # saw an empty set, "empty" means "no gating", and the meter wrote
        # 1600 rows in 20 seconds with its trigger condition false.
        self.applied_collection_triggers: List[Dict[str, Any]] = []
        self.applied_collection_trigger_mode: str = "any"
        self.global_collection_triggers: List[Dict[str, Any]] = []
        self.global_collection_trigger_mode: str = "any"
        self.global_live_values: Dict[str, Dict[str, Any]] = {}
        global _LIVE_MANAGER
        _LIVE_MANAGER = self
        self.global_trigger_latches: Dict[str, bool] = {}
        # gateway id -> "this cycle was released by a one-time trigger edge"
        self.one_time_released: Dict[str, bool] = {}
        self.global_collection_allowed: bool = True
        self.global_collection_reason: str | None = None
        # Operator 2026-06-23: per-gateway watchdog. A single asyncio
        # task scans every running worker every 10 s. If a worker's
        # liveness counter says it has stalled, the watchdog cancels
        # the wedged read coroutine, disposes its driver clients, and
        # spawns a fresh run loop. Tracks restart attempts to back off
        # if the gateway keeps stalling (= the PLC is the problem, not
        # the worker).
        self._watchdog_task: asyncio.Task | None = None
        # Operator 2026-06-26: scan every 5 s (was 10 s) so stalls are
        # caught within ~5 s instead of ~10 s. Negligible CPU cost — the
        # scan just compares timestamps for each worker.
        self._watchdog_interval_s: float = max(
            2.0, float(os.environ.get("TRUSTNODE_WATCHDOG_INTERVAL_SECONDS", "5") or "5")
        )
        # Per-gateway restart history: list of monotonic timestamps of
        # the last N restarts. If more than _watchdog_burst_threshold
        # restarts happen inside _watchdog_burst_window_s, the
        # watchdog enters backoff for that gateway (stops trying until
        # the operator restarts manually).
        self._restart_history: Dict[str, list[float]] = {}
        self._watchdog_burst_threshold: int = max(
            1, int(os.environ.get("TRUSTNODE_WATCHDOG_BURST_THRESHOLD", "5") or "5")
        )
        self._watchdog_burst_window_s: float = max(
            30.0, float(os.environ.get("TRUSTNODE_WATCHDOG_BURST_WINDOW_SECONDS", "300") or "300")
        )
        # Gateways currently in cooldown after a restart burst.
        self._restart_cooldown_until_mono: Dict[str, float] = {}
        self._restart_cooldown_s: float = max(
            60.0, float(os.environ.get("TRUSTNODE_WATCHDOG_COOLDOWN_SECONDS", "300") or "300")
        )
        # Operator 2026-06-25: schedule + auto-recover supervisor.
        # `_user_stopped` tracks gateways the operator explicitly
        # stopped via the Stop button — auto-recover honors this set
        # and does NOT bring them back. Cleared when the operator
        # clicks Start or when the schedule turns the gateway on.
        # `_last_supervisor_action_mono` rate-limits supervisor
        # actions so a flapping start/stop loop can't hammer the PLC.
        self._user_stopped: Set[str] = set()
        #: Gateway ids the operator DELETED from the configuration. Filled by
        #: the config save (which is the only place that knows exactly what was
        #: removed) and drained by the supervisor, which can await a stop.
        self.deleted_gateway_ids: set[str] = set()
        self._last_supervisor_action_mono: Dict[str, float] = {}
        self._supervisor_min_interval_s: float = 30.0
        # Operator 2026-06-23 (Item 1 / no-data-loss): in-memory
        # store-and-forward buffer for historian rows whose write to
        # the local SQLite failed. The previous behaviour was a bare
        # except: pass at the broadcast site that silently dropped
        # the cycle's rows. With this buffer we capture the rows
        # instead and replay them on the next successful write
        # attempt. The buffer is bounded so a sustained DB outage
        # cannot grow memory without limit; once the cap is reached
        # we drop the OLDEST rows (FIFO) and log a single warning
        # per drop event so the operator knows data is being shed.
        from collections import deque
        self._historian_buffer: "deque[list[dict[str, Any]]]" = deque(
            maxlen=max(60, int(os.environ.get("TRUSTNODE_HISTORIAN_BUFFER_CYCLES", "600") or "600"))
        )
        self._historian_buffer_total_rows: int = 0
        self._historian_buffer_dropped: int = 0
        self._historian_buffer_last_drain_mono: float = 0.0
        self._historian_buffer_lock = threading.Lock()
        # 2026-11-03: how many historian flushes are running right now (all
        # gateways). The rollup and other background writers step aside
        # while it is non-zero or the buffer holds cycles.
        self._historian_writes_inflight: int = 0
        self._historian_inflight_lock = threading.Lock()

    def _normalize_tag(self, raw: str) -> str:
        return str(raw or "").strip().lower()

    def _compare_by_operator(self, value: Any, operator: str, threshold: Any, value_text: Any = None) -> bool:
        from app.services.collection_schedule import condition_true
        return condition_true(value, value_text, operator, threshold)

    def note_external_readings(self, source_id: str,
                               values: Dict[str, Any],
                               interval_ms: int = 1000) -> None:
        """Feed a non-worker source's values into the trigger gate.

        The power meter has its own poll loop and is not a GatewayWorker, so
        its tags were invisible to the gate - a trigger written against a
        meter tag could never evaluate. Publishing them here makes a meter
        usable as a trigger SOURCE, the same as any PLC tag.
        """
        now_epoch = time.time()
        sid = str(source_id or "power").strip() or "power"
        for tag, value in (values or {}).items():
            key = self._normalize_tag(tag)
            if not key or value is None:
                continue
            try:
                fval = float(value)
            except (TypeError, ValueError):
                continue
            self.global_live_values[f"{sid}::{key}"] = {
                "value": fval, "ts_epoch": now_epoch,
                # A meter polling every 5 s must not be judged stale against a
                # PLC's 1 s assumption, so it declares its own cadence.
                "interval_ms": max(200, int(interval_ms or 1000)),
            }

    def _load_saved_triggers_once(self) -> None:
        """Deliberately does nothing on the server side.

        A restart leaves this manager with no trigger set until something
        applies one, so it is tempting to read `triggers_limits` from the
        store here. It is the wrong place: the store keeps a document PER
        SCOPE (this machine has seven), `get_domain_fast` reads the unscoped
        legacy row - which is empty - and picking "the most recently updated
        scoped row" would happily apply another customer's rules to this
        edge. That is the cross-customer leak class this product has already
        been bitten by once.

        The client knows its own scope, so the client re-applies the rules it
        hydrated, through /api/plc/collection-triggers/apply. This method
        stays as the place that explains why.
        """
        return

    def collection_allowed_now(self, source_id: str = "") -> tuple[bool, str | None]:
        """The current gate, for a writer that is not a GatewayWorker.

        2026-09-02: the energy meter kept collecting with the trigger
        condition false, because the gate lived inside the worker loop and the
        meter has no worker. Same rule, asked from outside.
        """
        self._load_saved_triggers_once()
        if not [t for t in self.global_collection_triggers
                if bool(t.get("enabled", True))]:
            return True, None
        # Evaluate for THIS source. Reading the cached global flags was wrong:
        # a rule scoped to one gateway deliberately does not touch them, so a
        # meter asking "may I write?" got a verdict about somebody else - and
        # once that cached value went false it never came back, so collection
        # never resumed when the condition was met again.
        if source_id:
            return self._evaluate_global_collection_gate(str(source_id), [])
        return bool(self.global_collection_allowed), self.global_collection_reason

    def apply_collection_triggers(self, triggers: Any, mode: str = "any") -> int:
        """Push a changed trigger set onto workers that are ALREADY running.

        2026-09-02, reported: "we have a trigger to collect the signals but it
        still collects even when the condition was not made."

        A worker holds the configuration it was started with, and
        _refresh_global_triggers() only ever ran on start, stop and stop-all.
        So a trigger added while gateways were running reached nobody: the
        global trigger set stayed EMPTY, and an empty set means "no gating" -
        every reading was written exactly as if no trigger existed. The
        operator had to stop and start every gateway for their own rule to
        take effect, with nothing on screen saying so.

        Called from the app-store save, so it works for the desktop app and a
        browser session alike, and returns how many workers were updated.
        """
        rows = [t for t in (triggers or []) if isinstance(t, dict)]
        m = str(mode or "any").strip().lower()
        if m not in ("any", "all"):
            m = "any"
        # Stored before the workers are touched, so a site with no workers at
        # all still has its rules.
        self.applied_collection_triggers = [dict(t) for t in rows]
        self.applied_collection_trigger_mode = m
        touched = 0
        for gid, w in list(self.workers.items()):
            try:
                # The whole set goes to every worker, exactly as Start does -
                # each trigger carries its own gateway_id and the gate resolves
                # it against live values from all gateways.
                w.config.collection_triggers = [dict(t) for t in rows]
                w.config.collection_trigger_mode = m
                touched += 1
            except Exception:
                continue
        self._refresh_global_triggers()
        return touched

    def _refresh_global_triggers(self) -> None:
        merged: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        keep_latches: Set[str] = set()
        mode = "any"
        # The operator's own set comes first and does not depend on a worker
        # existing. Worker-held rules are merged after it, so a gateway started
        # with rules baked into its start-time config still contributes.
        sources: List[tuple] = [("", self.applied_collection_triggers,
                                 self.applied_collection_trigger_mode)]
        for _gid, _w in self.workers.items():
            sources.append((_gid,
                            list(getattr(_w.config, "collection_triggers", None) or []),
                            str(getattr(_w.config, "collection_trigger_mode", "any") or "any")))
        for gid, _rows, _mode in sources:
            m = str(_mode or "any").strip().lower()
            if m in ("any", "all"):
                mode = m
            for tr in (_rows or []):
                if not bool(tr.get("enabled", True)):
                    continue
                kind = str(tr.get("kind") or "tag").strip().lower()
                tag = self._normalize_tag(str(tr.get("tag_name") or ""))
                if kind != "schedule" and not tag:
                    continue
                # An "all gateways" rule keeps its empty/star scope rather than
                # inheriting the worker it happened to be attached to.
                _scope = str(tr.get("gateway_id") or "").strip()
                trig_gid = _scope if _scope else gid
                op = str(tr.get("operator") or ">=").strip()
                # 2026-12-08: the value is kept as written. float() here
                # DROPPED a rule whose value was text - saved, shown on the
                # page, gating nothing - and "Phase == Heating" is a rule.
                val = tr.get("value")
                if isinstance(val, str):
                    val = val.strip()
                    try:
                        val = float(val)
                    except ValueError:
                        pass
                if val is None or val == "":
                    continue
                trigger_type = str(tr.get("trigger_type") or "continuous").strip().lower()
                if trigger_type not in ("continuous", "one_time"):
                    trigger_type = "continuous"
                key = f"{trig_gid}|{kind}|{tag}|{op}|{val}|{trigger_type}"
                if key in seen:
                    continue
                seen.add(key)
                keep_latches.add(key)
                merged.append(
                    {
                        "gateway_id": trig_gid,
                        # Carried through, or a schedule rule arrives here as
                        # a tag rule with no tag and is skipped forever. This
                        # dict is another hand-written allowlist.
                        "kind": kind,
                        "tag_name": tag,
                        "operator": op,
                        "value": val,
                        "schedule_interval": str(tr.get("schedule_interval") or ""),
                        "schedule_start": str(tr.get("schedule_start") or ""),
                        "schedule_stop": str(tr.get("schedule_stop") or ""),
                        "schedule_day_of_month": tr.get("schedule_day_of_month"),
                        "schedule_date": str(tr.get("schedule_date") or ""),
                        "trigger_type": trigger_type,
                        "trigger_key": key,
                        "enabled": True,
                    }
                )
        self.global_collection_triggers = merged
        self.global_collection_trigger_mode = mode
        # Drop stale latches that do not belong to current trigger set.
        self.global_trigger_latches = {k: v for k, v in self.global_trigger_latches.items()
                                       if k.split("##", 1)[-1] in keep_latches}
        # Recompute gate immediately when trigger set changes.
        self._evaluate_global_collection_gate("", [])

    def _clear_gateway_live_values(self, gateway_id: str) -> None:
        gid = str(gateway_id or "").strip()
        if not gid:
            return
        prefix = f"{gid}::"
        self.global_live_values = {k: v for k, v in self.global_live_values.items() if not k.startswith(prefix)}

    def _evaluate_global_collection_gate(
        self, gateway_id: str, readings: List[GatewayReading]
    ) -> tuple[bool, str | None]:
        now_epoch = time.time()
        for r in readings or []:
            tag = self._normalize_tag(r.tag_name)
            if not tag:
                continue
            # Skip failed reads (value None and no text): a bad read must not
            # overwrite the last known-good live value. A STRING tag arrives
            # as value None + value_text and is kept, so a rule can compare it.
            if r.value is None and (r.value_text is None or int(r.quality or 0) < 192):
                continue
            self.global_live_values[f"{gateway_id}::{tag}"] = {
                "value": (float(r.value) if r.value is not None else None),
                "value_text": (str(r.value_text) if r.value_text is not None else None),
                "ts_epoch": now_epoch}

        all_triggers = [t for t in self.global_collection_triggers
                        if bool(t.get("enabled", True))]

        # 2026-09-02: only the rules that are ABOUT this gateway.
        #
        # The verdict used to be one global yes/no, so a trigger written for
        # one machine paused every gateway on the site - including meters that
        # had nothing to do with it. A rule scoped to a gateway now gates that
        # gateway; a rule scoped to "all gateways" (empty scope, or "*") gates
        # everything, which is what an operator picks for a plant-wide rule.
        from app.services.collection_schedule import (
            applies_to_gateway, schedule_allows)
        gid = str(gateway_id or "").strip()
        triggers = [t for t in all_triggers
                    if (not gid) or applies_to_gateway(t, gid)]
        if not triggers:
            # No rule concerns this gateway, so nothing is gating it. Note the
            # GLOBAL flags stay describing the whole site for the footer.
            if not all_triggers:
                self.global_collection_allowed = True
                self.global_collection_reason = None
            return True, None

        mode = str(self.global_collection_trigger_mode or "any").lower()
        if mode not in ("any", "all"):
            mode = "any"
        evaluated = 0
        satisfied = 0
        one_time_fired = False
        schedule_reasons: List[str] = []
        for tr in triggers:
            trig_gid = str(tr.get("gateway_id") or "").strip()
            # 2026-11-16: "*" / "all" is a scope ("every gateway"), not a
            # gateway id. It was looked up as the key "*::Tag", which never
            # exists, so an All-gateways tag rule never evaluated and kept the
            # gateway paused forever. A wildcard rule reads the tag of the
            # gateway being evaluated, else the first gateway that has it.
            if trig_gid in ("*", "all", "ALL"):
                trig_gid = ""

            # A SCHEDULE rule needs no tag and no live value - it asks the
            # clock. Evaluated through the same gate as a tag rule so both
            # combine under the same ANY/ALL mode; building a second scheduler
            # would mean two systems that can disagree about when a gateway
            # collects.
            if str(tr.get("kind") or "tag").strip().lower() == "schedule":
                evaluated += 1
                ok_now, why = schedule_allows(tr)
                if ok_now:
                    satisfied += 1
                else:
                    schedule_reasons.append(why)
                continue

            tag = self._normalize_tag(str(tr.get("tag_name") or ""))
            if not tag:
                continue
            value = None
            value_text = None
            value_ts = None
            if trig_gid:
                entry = self.global_live_values.get(f"{trig_gid}::{tag}")
                if isinstance(entry, dict):
                    value = entry.get("value")
                    value_text = entry.get("value_text")
                    value_ts = entry.get("ts_epoch")
            elif gid and isinstance(self.global_live_values.get(f"{gid}::{tag}"), dict):
                entry = self.global_live_values.get(f"{gid}::{tag}")
                value = entry.get("value")
                value_text = entry.get("value_text")
                value_ts = entry.get("ts_epoch")
            else:
                for k, entry in self.global_live_values.items():
                    if k.endswith(f"::{tag}"):
                        if isinstance(entry, dict):
                            value = entry.get("value")
                            value_text = entry.get("value_text")
                            value_ts = entry.get("ts_epoch")
                        break
            if value is None and value_text is None:
                continue
            worker = self.workers.get(trig_gid or gid) if (trig_gid or gid) else None
            interval_ms = max(200, int(getattr(worker.config, "interval_ms", 1000) if worker else 1000))
            stale_after_sec = max(5.0, (interval_ms / 1000.0) * 4.0)
            if value_ts is None or (now_epoch - float(value_ts)) > stale_after_sec:
                continue
            evaluated += 1
            cur_ok = self._compare_by_operator(value, str(tr.get("operator") or ">=").strip(), tr.get("value"), value_text)
            trigger_type = str(tr.get("trigger_type") or "continuous").strip().lower()
            trigger_key = str(tr.get("trigger_key") or f"{trig_gid}|{tag}|{tr.get('operator')}|{tr.get('value')}|continuous")
            if trigger_type == "one_time":
                # 2026-11-16: the rising edge belongs to the GATEWAY being
                # evaluated. One shared latch let any other evaluation use the
                # edge up - the dry run on every save/start/stop above all -
                # so the gateway that should log "once when it becomes true"
                # never saw it. A dry run (no gateway) never moves a latch.
                latch_key = f"{gid or '-'}##{trigger_key}"
                was_true = bool(self.global_trigger_latches.get(latch_key, False))
                fired = bool(cur_ok and not was_true)
                if gid:
                    self.global_trigger_latches[latch_key] = bool(cur_ok)
                if fired:
                    satisfied += 1
                    one_time_fired = True
            elif cur_ok:
                satisfied += 1

        if evaluated == 0:
            self.global_collection_allowed = False
            self.global_collection_reason = "Trigger tags not yet available (collection/write paused)."
            return False, self.global_collection_reason

        if mode == "all":
            allowed = satisfied == evaluated
            reason = None if allowed else f"Trigger mode ALL not satisfied ({satisfied}/{evaluated})."
        else:
            allowed = satisfied > 0
            reason = None if allowed else f"Trigger mode ANY not satisfied (0/{evaluated})."
        # A schedule that is simply outside its window is the ordinary case,
        # not a fault - say WHICH window, so the operator is not left deciding
        # whether the gateway is broken.
        if not allowed and schedule_reasons:
            reason = "%s %s" % (reason or "", schedule_reasons[0])
        if gid:
            # Read by the worker for THIS cycle: rows released by a one-time
            # edge are written at once, never held by an export interval.
            _otr = getattr(self, "one_time_released", None)
            if _otr is None:
                _otr = {}
                self.one_time_released = _otr
            _otr[gid] = bool(allowed and one_time_fired)

        # The GLOBAL flags describe the whole site (the footer reads them), so
        # only a rule that gates everything may set them. A rule scoped to one
        # gateway must not make the footer claim the site is paused.
        if not gid or any(not str(t.get("gateway_id") or "").strip()
                          or str(t.get("gateway_id")).strip() in ("*", "all", "ALL")
                          for t in triggers):
            self.global_collection_allowed = allowed
            self.global_collection_reason = reason if not allowed else None
        return allowed, (reason if not allowed else None)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        # 2026-10-27: remember WHICH event loop this subscriber lives on.
        #
        # The LAN surfaces are the same app served by extra uvicorn servers
        # running in their own event loops (lan_socket). A WebSocket accepted
        # there owns a Queue belonging to THAT loop, while both push paths
        # below run on the main loop. asyncio.Queue is not thread-safe:
        # put_nowait appends the item but then wakes a getter future that
        # belongs to the other loop, from the wrong thread - so a LAN client
        # could sit on a stale chart while the desktop updated live.
        #
        # The LAN is meant to be a VIEW of this edge, not a second
        # behaviour, so delivery has to land on the subscriber's own loop.
        try:
            q._tn_loop = asyncio.get_running_loop()   # type: ignore[attr-defined]
        except RuntimeError:
            q._tn_loop = None                         # type: ignore[attr-defined]
        self._subscribers.add(q)
        return q

    @staticmethod
    def _deliver(q: asyncio.Queue, message: Dict[str, Any]) -> None:
        """Put `message` on `q`, on the loop that owns it.

        Same-loop subscribers take the direct path they always did.
        """
        own = getattr(q, "_tn_loop", None)
        here = None
        try:
            here = asyncio.get_running_loop()
        except RuntimeError:
            here = None
        if own is None or own is here:
            q.put_nowait(message)
            return
        if own.is_closed():
            raise RuntimeError("subscriber loop closed")
        own.call_soon_threadsafe(_safe_put, q, message)

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def fanout_threadsafe(self, message: Dict[str, Any]) -> None:
        """Push an event to every WS subscriber from ANY thread (V2 readers).

        asyncio.Queue.put_nowait is not thread-safe, so the actual push hops
        onto the event loop via call_soon_threadsafe. A full queue (slow WS
        client) drops that client's event — same policy as V1's _broadcast.
        Never raises: fanout is best-effort by contract."""
        loop = getattr(self, "_loop", None)
        if loop is None or loop.is_closed():
            return

        def _push() -> None:
            dead = []
            for q in list(self._subscribers):
                try:
                    self._deliver(q, message)
                except asyncio.QueueFull:
                    continue
                except Exception:
                    dead.append(q)
            for q in dead:
                self._subscribers.discard(q)

        try:
            loop.call_soon_threadsafe(_push)
        except RuntimeError:
            pass  # loop shutting down

    async def _broadcast(self, message: Dict[str, Any]) -> None:
        # Persist historian at backend-side so collection does not depend on UI websocket state.
        #
        # The historian (chart) DB is INDEPENDENT of the telemetry/cloud-outbox
        # DB. We deliberately do NOT gate this write on `persisted_local` (the
        # telemetry write result): a transient telemetry.db hiccup must not blank
        # the charts for that cycle. We only require that the collection gate
        # allowed the cycle (a trigger-based block genuinely means "don't record")
        # and that there are readings to write.
        try:
            if (
                isinstance(message, dict)
                and message.get("type") == "reading"
                and message.get("collection_allowed") is not False
                and isinstance(message.get("readings"), list)
            ):
                from app.state import app_store  # local import to avoid circular import timing

                gateway_id = str(message.get("gateway_id") or "")
                worker = self.workers.get(gateway_id)
                db_name = ""
                gateway_name = gateway_id
                device_name = ""
                try:
                    db_name = str((worker.db_sink or {}).get("name") or "")
                    gateway_name = str((worker.config.name if worker else "") or gateway_id)
                    device_name = str((worker.config.device_name if worker else "") or "")
                except Exception:
                    db_name = ""
                rows = []
                for r in message.get("readings") or []:
                    if not isinstance(r, dict):
                        continue
                    tag_name = str(r.get("tag_name") or "").strip()
                    if not tag_name:
                        continue
                    rows.append(
                        {
                            # Same canonical form as every other historian
                            # writer - an isoformat fallback would put a 'T'
                            # row into the middle of a space-formatted table.
                            "ts_utc": str(r.get("ts_utc")
                                          or datetime.now(timezone.utc)
                                          .strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]),
                            "source": str(r.get("source") or ""),
                            "gateway_id": gateway_id,
                            "gateway_name": gateway_name,
                            "device_name": device_name,
                            "plc_ip": str((worker.config.plc_ip if worker else "") or ""),
                            "database_name": db_name,
                            "tag_name": tag_name,
                            "value": r.get("value"),
                            "value_text": r.get("value_text"),
                            "data_type": str(r.get("data_type") or ""),
                            "quality": r.get("quality"),
                            "quality_label": str(r.get("quality_label") or ""),
                        }
                    )
                if rows:
                    # Operator 2026-06-23 (Item 1): drain any previously
                    # buffered rows BEFORE this cycle's rows so we don't
                    # reorder writes. Then attempt the current cycle. If
                    # either fails, the unwritten rows go into the FIFO
                    # buffer for the next attempt. No bare-except drop.
                    #
                    # 2026-07-16 REGRESSION FIX: this used to call
                    # self._run_collection_io(...), but that helper lives on
                    # GatewayWorker — NOT on PLCManager (which owns
                    # _broadcast). Every cycle raised AttributeError, the broad
                    # `except` below swallowed it, and the rows were buffered
                    # forever: app_store.historian_readings stayed EMPTY while
                    # the sink DB filled. That silently broke every historian
                    # reader — batch triggers never fired, and batch views had
                    # no series/limits/charts/KPIs. Run the write on the owning
                    # worker's dedicated collection executor (keeping the
                    # thread-pool isolation), falling back to a plain thread.
                    #
                    # 2026-11-03: and the cycle no longer WAITS for that write.
                    # Measured: an outside connection holding SQLite's write
                    # lock for 3 s held this cycle for 2.86 s (up to the 10 s
                    # busy timeout). The rows go to the gateway's persist pool
                    # and the scan carries on; see _schedule_historian_write.
                    self._schedule_historian_write(rows, worker)
        except Exception as exc:
            # We must NEVER drop rows silently here. If we reached this
            # point with a non-empty rows list it means the helper above
            # threw before it could enqueue — push the rows into the
            # buffer and log so the operator sees what happened.
            try:
                if 'rows' in locals() and rows:
                    self._buffer_historian_rows(rows, f"broadcast exception: {exc}")
            except Exception:
                pass

        dead: List[asyncio.Queue] = []
        for q in list(self._subscribers):
            try:
                own = getattr(q, "_tn_loop", None)
                if own is None or own is asyncio.get_running_loop():
                    if q.full():
                        _ = q.get_nowait()
                    q.put_nowait(message)
                else:
                    # A LAN viewer: its queue belongs to that listener's loop.
                    self._deliver(q, message)
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    # ------------------------------------------------------------------
    # Historian store-and-forward (Item 1, 2026-06-23)
    # ------------------------------------------------------------------
    def _buffer_historian_rows(self, rows: list[dict[str, Any]], reason: str) -> None:
        """Push rows into the in-memory FIFO buffer. Bounded — if full,
        the oldest cycle is dropped and a count of dropped rows is
        tracked. Logs at WARNING the first time we buffer anything in
        a new outage, and again whenever data is shed (rare).
        """
        if not rows:
            return
        with self._historian_buffer_lock:
            buf = self._historian_buffer
            buf_was_empty = (len(buf) == 0)
            at_cap = (len(buf) >= (buf.maxlen or 0) > 0)
            if at_cap:
                # deque.append at maxlen drops the leftmost cycle.
                # Capture its size first so we can record the loss.
                try:
                    dropped_cycle = buf[0]
                    self._historian_buffer_dropped += len(dropped_cycle or [])
                    self._historian_buffer_total_rows -= len(dropped_cycle or [])
                except Exception:
                    pass
            buf.append(list(rows))
            self._historian_buffer_total_rows += len(rows)
            buf_len = len(buf)
            total_rows = self._historian_buffer_total_rows
            dropped = self._historian_buffer_dropped
        try:
            if buf_was_empty:
                _GW_LOG.warning(
                    "historian-buffer-open reason=%s cycles=%d rows=%d",
                    reason, buf_len, total_rows,
                )
            if at_cap:
                _GW_LOG.error(
                    "historian-buffer-overflow reason=%s buffered_cycles=%d total_dropped_rows=%d",
                    reason, buf_len, dropped,
                )
        except Exception:
            pass

    def historian_write_pending(self) -> bool:
        """True while a historian write is in flight or cycles wait in the
        buffer. Background writers (the rollup above all) yield on it."""
        if self._historian_writes_inflight > 0:
            return True
        with self._historian_buffer_lock:
            return len(self._historian_buffer) > 0

    def _schedule_historian_write(self, rows: list[dict[str, Any]], worker: Any = None) -> bool:
        """Hand this cycle's rows to the gateway's persist pool and return
        at once. Store-and-forward collectors never wait for their store:
        the scan continues and a slow store grows the queue.

        One flush per gateway at a time. A cycle that arrives while one is
        in flight goes into the FIFO buffer, and the running flush drains
        the buffer before it returns, so order is kept and nothing waits
        for the next cycle. Returns False when the cycle was buffered
        rather than submitted. Without a worker (no persist pool) the
        write runs on a plain thread, still without waiting."""
        executor = None
        try:
            getter = getattr(worker, "_get_persist_executor", None) if worker is not None else None
            executor = getter() if callable(getter) else None
        except Exception:
            executor = None
        if executor is None:
            threading.Thread(target=self._flush_historian_buffer_then_write, args=(rows, worker),
                             daemon=True, name="tn-hist-flush").start()
            return True
        gate = getattr(worker, "_historian_flush_gate", None)
        if gate is None:
            gate = threading.Lock()
            try:
                worker._historian_flush_gate = gate
            except Exception:
                pass
        if not gate.acquire(blocking=False):
            self._buffer_historian_rows(rows, reason="write-in-flight")
            return False
        with self._historian_inflight_lock:
            self._historian_writes_inflight += 1

        def _run() -> None:
            try:
                self._flush_historian_buffer_then_write(rows, worker)
                # Cycles buffered while that ran: drain them now, in order,
                # rather than leaving them for the next cycle.
                for _ in range(3):
                    with self._historian_buffer_lock:
                        more = len(self._historian_buffer) > 0
                    if not more:
                        break
                    self._flush_historian_buffer_then_write([], worker)
            finally:
                with self._historian_inflight_lock:
                    self._historian_writes_inflight -= 1
                gate.release()

        executor.submit(_run)
        return True

    def _flush_historian_buffer_then_write(
        self,
        current_rows: list[dict[str, Any]],
        worker: Any = None,
    ) -> None:
        """Drain the buffer in FIFO order, then write the current
        cycle. Runs on a worker thread (called via asyncio.to_thread)
        so it can block on SQLite without stalling the event loop.

        Failure modes:
          * A buffered cycle fails to write → we stop draining, push
            the failed cycle BACK to the front of the buffer along
            with the current cycle, and return without raising. The
            next broadcast will retry.
          * The current cycle fails to write (but the buffer drain
            succeeded) → push the current rows into the buffer.

        This ordering preserves chronological insert order across
        recoveries — older rows always commit before newer ones.
        """
        from app.state import app_store  # local import to avoid circular import timing

        # Pop all buffered cycles into a local list so we don't hold
        # the buffer lock during SQLite I/O. If a write fails we'll
        # rebuild the buffer from whatever's left.
        with self._historian_buffer_lock:
            pending = list(self._historian_buffer)
            self._historian_buffer.clear()
            self._historian_buffer_total_rows = 0

        if current_rows:
            pending.append(list(current_rows))

        written_cycles = 0
        for idx, cycle_rows in enumerate(pending):
            try:
                app_store.append_historian_rows(cycle_rows)
                written_cycles += 1
                # The durable write stamp is TELEMETRY. It lives on the
                # GatewayWorker, not here — calling it on the manager raised
                # AttributeError on every cycle, and because the raise landed
                # inside the try below, rows that had ALREADY committed were
                # re-buffered and retried forever. Gateways read fine, reported
                # no error, and showed W:0 with every Last Value blank.
                # A counter must never be able to fail a write again.
                try:
                    if worker is not None:
                        stamp = getattr(worker, "_mark_historian_commit", None)
                        if callable(stamp):
                            stamp(len(cycle_rows or []))
                except Exception:
                    pass
            except Exception as exc:
                # Re-buffer this cycle and everything after it. Order
                # preserved.
                with self._historian_buffer_lock:
                    for remaining in pending[idx:]:
                        self._historian_buffer.append(list(remaining))
                        self._historian_buffer_total_rows += len(remaining or [])
                try:
                    _GW_LOG.warning(
                        "historian-write-fail buffered=%d cycles_drained=%d exc=%s: %s",
                        len(pending) - idx,
                        written_cycles,
                        type(exc).__name__,
                        exc,
                    )
                except Exception:
                    pass
                return

        # All cycles drained successfully. If the buffer was non-empty
        # before this call, log the recovery.
        if len(pending) > 1:
            try:
                self._historian_buffer_last_drain_mono = time.monotonic()
                _GW_LOG.info(
                    "historian-buffer-drained cycles=%d (incl. current); buffer now empty",
                    len(pending),
                )
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Supervisor watchdog
    # ------------------------------------------------------------------
    def _ensure_watchdog_running(self) -> None:
        """Start the watchdog task if it isn't already. Called from
        start_gateway. We use a single task for all gateways so the
        manager can scan them collectively and never spawn duplicates."""
        if self._watchdog_task and not self._watchdog_task.done():
            return
        try:
            self._watchdog_task = asyncio.create_task(self._watchdog_loop())
        except RuntimeError:
            # No running event loop yet — start_gateway is the only
            # caller and it always runs inside the FastAPI loop, so
            # this branch is defensive.
            self._watchdog_task = None

    async def _stop_watchdog(self) -> None:
        task = self._watchdog_task
        self._watchdog_task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def _record_restart_attempt(self, gateway_id: str) -> bool:
        """Record a watchdog-initiated restart for gateway_id. Returns
        True if the restart should proceed, False if the gateway has
        hit the burst threshold and must enter cooldown.
        """
        now_mono = time.monotonic()
        # If we're already in cooldown, refuse.
        until = self._restart_cooldown_until_mono.get(gateway_id, 0.0)
        if until and now_mono < until:
            return False
        history = self._restart_history.setdefault(gateway_id, [])
        history.append(now_mono)
        # Trim to the burst window.
        cutoff = now_mono - self._watchdog_burst_window_s
        self._restart_history[gateway_id] = [t for t in history if t >= cutoff]
        if len(self._restart_history[gateway_id]) > self._watchdog_burst_threshold:
            self._restart_cooldown_until_mono[gateway_id] = now_mono + self._restart_cooldown_s
            return False
        return True

    async def _restart_worker_due_to_stall(self, gateway_id: str, idle_s: float) -> None:
        """Tear down the wedged read loop and spawn a fresh one.

        Steps:
          1. Cancel the running task and wait up to 5 s for it to exit
             (it may be blocked in a driver call — that's fine, we move
             on and let the OS clean up the abandoned thread).
          2. Dispose all driver clients so the next cycle reconnects.
          3. Reset liveness counters and reuse the existing worker
             instance (preserves config, sinks, trigger state).
          4. Spawn a brand new run-loop task and bump restart counters.
        """
        w = self.workers.get(gateway_id)
        if not w:
            return
        if not self._record_restart_attempt(gateway_id):
            try:
                import logging
                logging.getLogger("trustnode.watchdog").warning(
                    "gateway %s exceeded restart burst threshold (%d in %.0fs); "
                    "entering cooldown for %.0fs",
                    gateway_id,
                    self._watchdog_burst_threshold,
                    self._watchdog_burst_window_s,
                    self._restart_cooldown_s,
                )
            except Exception:
                pass
            w.last_error = (
                f"PLC unreachable — paused retries for "
                f"{self._restart_cooldown_s:.0f}s after {self._watchdog_burst_threshold} "
                f"reconnect attempts in {self._watchdog_burst_window_s:.0f}s. "
                f"Will retry automatically; collection resumes when the PLC is back."
            )
            w.running = False
            # 2026-07-19: do NOT clear last_running here. Cooldown is a
            # temporary back-off (the PLC is briefly unreachable / power-
            # cycling), NOT operator intent to stop. Keeping last_running=1
            # means the supervisor's baseline auto-recover retries this
            # gateway once the cooldown window expires — so a PLC that comes
            # back after a long outage self-heals instead of staying dead
            # until someone clicks Start. (Previously we cleared it, which
            # permanently disabled auto-recover after the first burst.)
            #
            # The heartbeat-idle concern that originally motivated clearing
            # it is handled elsewhere: the sidecar tolerates an idle
            # heartbeat while a gateway is legitimately waiting on an
            # offline PLC.
            return
        try:
            import logging
            logging.getLogger("trustnode.watchdog").warning(
                "gateway %s stalled %.0fs (threshold %.0fs) — restarting worker",
                gateway_id,
                idle_s,
                w._stall_threshold_s,
            )
        except Exception:
            pass
        # Operator 2026-06-24: instrumented restart sequence. Every
        # step prints a breadcrumb to stdout BEFORE running. If a
        # stall recurs and we see "trace=N" lines stop at some N,
        # that's exactly the line that wedged. Replaces speculation
        # with measurement. Cheap (printf at most once per ~40 min).
        def _trace(step: str) -> None:
            try:
                print(f"[trustnode][watchdog-restart] gw={gateway_id} {step}", flush=True)
            except Exception:
                pass

        # 1. Cancel the wedged task.
        _trace("1.cancel.begin")
        task = w._task
        w._task = None
        if task and not task.done():
            try:
                task.cancel()
                _trace("1.cancel.done")
            except Exception as exc:
                _trace(f"1.cancel.exc={type(exc).__name__}:{exc}")
        else:
            _trace("1.cancel.skip (no task or done)")

        # 2. Shut down the socket so the worker thread's recv returns.
        import socket as _socket
        def _shutdown_socket(label: str, obj):
            _trace(f"2.shutdown.{label}.begin")
            try:
                sock_wrap = getattr(obj, "_sock", None)
                raw = getattr(sock_wrap, "sock", None) if sock_wrap is not None else None
                if raw is None:
                    _trace(f"2.shutdown.{label}.no_socket")
                    return
                try:
                    raw.shutdown(_socket.SHUT_RDWR)
                    _trace(f"2.shutdown.{label}.shutdown_ok")
                except Exception as exc:
                    _trace(f"2.shutdown.{label}.shutdown_exc={type(exc).__name__}:{exc}")
                # close() releases the fd + the CIP connection. shutdown() alone
                # unblocks a pending recv but leaves the connection allocated on
                # the PLC — leaking one connection slot per restart until the
                # controller's CIP limit is hit and open() starts hanging.
                try:
                    raw.close()
                except Exception:
                    pass
            except Exception as exc:
                _trace(f"2.shutdown.{label}.outer_exc={type(exc).__name__}:{exc}")
        _shutdown_socket("ab_pycomm3", w._ab_pycomm3_client)
        _shutdown_socket("opc", w._opc_client)

        # 3. Null the client references.
        #
        # 2026-12-10, measured on the dev edge: this step dropped the
        # worker's sessions without telling the connection budget. After a
        # few restarts the budget believed "8 sessions already open" while
        # none were, refused every read from 12:20 to 16:48, and only an app
        # restart cleared it. The sockets were shut in step 2; release their
        # count here, before the references go.
        try:
            if w._ab_pycomm3_client is not None:
                ab_session_closed(w._ab_pycomm3_path or w.config.plc_ip or "")
            if w._ab_pylogix_client is not None:
                ab_session_closed(w._ab_pylogix_ip or w.config.plc_ip or "")
            _trace("3.budget_released")
        except Exception as exc:
            _trace(f"3.budget_release.exc={type(exc).__name__}:{exc}")
        _trace("3.null_refs.begin")
        try:
            w._ab_pycomm3_client = None
            w._ab_pycomm3_path = None
            w._ab_pylogix_client = None
            w._ab_pylogix_ip = None
            w._ab_pylogix_slot = None
            w._opc_client = None
            w._opc_endpoint = ""
            _trace("3.null_refs.done")
        except Exception as exc:
            _trace(f"3.null_refs.exc={type(exc).__name__}:{exc}")

        # 3b. CRITICAL — retire the collection executor and the connect lock.
        #
        # A stall means a read/connect thread is HUNG inside the dedicated
        # ThreadPoolExecutor (Python can't cancel it) — and if it hung mid
        # `plc.open()` it still holds `_ab_connect_lock`. The old code reused
        # both across the restart, so every restart added another zombie thread
        # to the 3-slot pool and the new worker blocked on the still-held lock.
        # After ~3 stalls the pool was fully saturated -> the new cycle could
        # never even start -> the event loop went stale -> the whole process was
        # killed (the death-spiral). Swap in a FRESH executor and a FRESH lock so
        # the new worker starts clean; the zombie thread drains into the orphaned
        # pool and dies on its own when its socket finally times out.
        _trace("3b.retire_executor.begin")
        try:
            w._orphan_collection_runtime()
            _trace("3b.retire_executor.done")
        except Exception as exc:
            _trace(f"3b.retire_executor.exc={type(exc).__name__}:{exc}")

        # 4. Operator 2026-06-25 (12h soak finding): the prior
        # asyncio.wait_for(asyncio.shield(task), timeout=2.0) was the
        # wedge point. After the socket shutdown in step 2 (verified
        # by 2.shutdown.ab_pycomm3.shutdown_ok in traces) the
        # cancelled task unwinds asynchronously on its own — the
        # `run-loop-exit reason=cancelled` log line confirms it
        # always finishes. The await on the shielded task NEVER
        # returned in 4 separate stall events across the 12h soak;
        # whether asyncio's shield + cancel ordering deadlocks here
        # or a future state issue, the await is the bug.
        #
        # We don't actually need to wait: the task's own teardown is
        # non-blocking once the socket is closed, and the new run
        # loop we spawn in step 6 doesn't share state with the old
        # one (we nulled all client refs in step 3). Worst case, the
        # cancelled task lingers a few ms before its run-loop-exit
        # callback fires — harmless.
        _trace("4.wait_for.skipped (no-await design)")

        # 5. Reset runtime state.
        _trace("5.reset_state.begin")
        w._last_progress_mono = 0.0
        w._startup_started_monotonic = time.monotonic()
        w._stalled_read_cycles = 0
        w._cycle_overrun_streak = 0
        # Keep the device's own error beside the restart: with the connect
        # backoff a worker whose controller is down completes no cycle for
        # 30 s on purpose, and this line used to replace the cause.
        _cause = str(getattr(w, "_ab_last_error", "") or "")[:300]
        w.last_error = (
            f"Restarted by supervisor watchdog after {idle_s:.0f}s stall."
            + (f" Last device error: {_cause}" if _cause else "")
        )
        w.latest_readings = []
        _trace("5.reset_state.done")

        # 6. Mark restart bookkeeping and spawn fresh task.
        _trace("6.spawn.begin")
        w.restart_count += 1
        w._last_restart_utc = datetime.now(timezone.utc).isoformat()
        w.running = True
        w._last_progress_mono = time.monotonic()
        w._last_loop_mono = time.monotonic()
        try:
            # V2 engine: restart = stop + start a fresh reader thread. The
            # asyncio-task spawn below is the V1 path only.
            from app.services.collection_engine import engine_v2, engine_v2_enabled
            if engine_v2_enabled() and hasattr(self, "fanout_threadsafe"):
                engine_v2.stop_reader(gateway_id)
                w._task = None
                engine_v2.start_reader(w, self)
                _trace("6.spawn.done (v2 reader)")
            else:
                w._task = asyncio.create_task(w._run_loop(self._broadcast))
                _trace("6.spawn.done")
        except Exception as exc:
            _trace(f"6.spawn.exc={type(exc).__name__}:{exc}")
            raise

        def _on_restart_done(t: "asyncio.Task[Any]", gid: str = gateway_id) -> None:
            try:
                if t.cancelled():
                    _GW_LOG.info("run-loop-exit gateway=%s reason=cancelled (watchdog-restarted)", gid)
                    return
                exc = t.exception()
                if exc is not None:
                    _GW_LOG.error(
                        "run-loop-exit gateway=%s reason=exception (watchdog-restarted) exc=%s: %s",
                        gid, type(exc).__name__, exc,
                    )
                    return
                _GW_LOG.info("run-loop-exit gateway=%s reason=clean-return (watchdog-restarted)", gid)
            except Exception:
                pass

        if w._task is not None:  # V1 only — the V2 reader thread has no task
            w._task.add_done_callback(_on_restart_done)

    async def _watchdog_loop(self) -> None:
        try:
            while True:
                try:
                    await asyncio.sleep(self._watchdog_interval_s)
                    # 1. Stall scan over running workers.
                    for gid, w in list(self.workers.items()):
                        try:
                            # 2026-12-10: restart a loop that is STUCK, not one
                            # that iterates and fails (see is_hung). The V2
                            # reader has no loop stamp and keeps is_stalled.
                            _hung_fn = getattr(w, "is_hung", None)
                            stalled, idle = _hung_fn() if callable(_hung_fn) else w.is_stalled()
                            if stalled:
                                await self._restart_worker_due_to_stall(gid, idle)
                        except Exception:
                            continue
                    # 2. Schedule + auto-recover supervisor scan over
                    # the CONFIGURED gateway list (includes stopped
                    # ones). Wrapped so any failure here can't take
                    # down the stall watchdog.
                    try:
                        await self._supervisor_scan()
                    except Exception:
                        try:
                            import logging
                            logging.getLogger("trustnode.supervisor").exception(
                                "supervisor scan failed"
                            )
                        except Exception:
                            pass
                except asyncio.CancelledError:
                    raise
                except Exception:
                    try:
                        import logging
                        logging.getLogger("trustnode.watchdog").exception(
                            "watchdog scan failed"
                        )
                    except Exception:
                        pass
                    await asyncio.sleep(self._watchdog_interval_s)
        except asyncio.CancelledError:
            pass

    async def _supervisor_scan(self) -> None:
        """Schedule + auto-recover supervisor.

        For every CONFIGURED gateway, decide what to do based on the
        per-gateway `schedule_enabled` and `auto_recover_enabled`
        flags + the operator's explicit-stop state.

        Policy:
        - SCHEDULE: if schedule_enabled, the gateway must be running
          inside [schedule_start, schedule_stop] (local time, daily)
          and stopped outside. The start crossing also clears the
          user-stopped flag so auto-recover takes over for the day.
        - AUTO-RECOVER: if auto_recover_enabled and the gateway is
          NOT currently running and was NOT explicitly stopped by
          the operator, restart it. Honors the existing burst
          cooldown so a flapping PLC doesn't get hammered.
        Rate-limited to one action per gateway per 30s.
        """
        now_mono = time.monotonic()
        from datetime import datetime as _dt
        # Local time-of-day for schedule comparison.
        local_now = _dt.now()
        cur_minutes = local_now.hour * 60 + local_now.minute

        # Read configured gateways from the app_store bootstrap.
        # Operator 2026-06-25 (tenant-scoping fix): scan EVERY scope's
        # gateway_configurations doc, not just the unscoped bootstrap.
        # The unscoped bootstrap is often empty for tenants whose
        # gateways live in per-tenant scoped docs (e.g. tenant-cust-*
        # |cust-*|edge-*). Reading directly from SQLite catches every
        # gateway regardless of scope.
        try:
            from app.state import app_store as _store
            db_path = getattr(_store, "_db_path", None)
            if not db_path:
                return

            # This scan runs every _watchdog_interval_s on the EVENT LOOP. The
            # SQLite connect + queries + JSON parse below (timeout 3s) blocked
            # the loop each tick, adding jitter to collection cadence and, on a
            # locked DB, contributing to the "event loop stale" kills. Offload
            # the whole read to a thread; the policy logic after stays on-loop.
            def _read_config_rows():
                import sqlite3 as _sqlite3
                import json as _json
                _gw: list = []
                _db: list = []
                _seen_gw: set = set()
                _seen_db: set = set()
                con = _sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
                from app.services.config_store import attach_config as _attach_cfg
                _attach_cfg(con, db_path)
                try:
                    for (payload,) in con.execute(
                        "SELECT payload_json FROM config_documents_scoped WHERE domain='gateway_configurations'"
                    ):
                        try:
                            data = _json.loads(payload) if isinstance(payload, str) else payload
                        except Exception:
                            continue
                        items = data if isinstance(data, list) else (data.get('gateways') or data.get('items') or [])
                        for g in items:
                            if not isinstance(g, dict): continue
                            gid = str(g.get('id') or '').strip()
                            if not gid or gid in _seen_gw: continue
                            _seen_gw.add(gid)
                            _gw.append(g)
                    for (payload,) in con.execute(
                        "SELECT payload_json FROM config_documents_scoped WHERE domain='database_configurations'"
                    ):
                        try:
                            data = _json.loads(payload) if isinstance(payload, str) else payload
                        except Exception:
                            continue
                        items = data if isinstance(data, list) else (data.get('databases') or data.get('items') or [])
                        for d in items:
                            if not isinstance(d, dict): continue
                            did = str(d.get('id') or '').strip()
                            if not did or did in _seen_db: continue
                            _seen_db.add(did)
                            _db.append(d)
                finally:
                    con.close()
                return _gw, _db

            gw_rows, db_rows = await asyncio.to_thread(_read_config_rows)
        except Exception:
            return

        db_by_id = {str(d.get("id") or ""): d for d in db_rows if isinstance(d, dict)}

        # --- a DELETED gateway must stop collecting ---
        # The list comes from the config save, which knows precisely which ids
        # it removed. Absence from gw_rows is NOT used: a gateway started
        # through the API was never in the configuration and must keep running.
        try:
            deleted = set(self.deleted_gateway_ids)
            self.deleted_gateway_ids -= deleted
            for _gid in [k for k in list(self.workers.keys())
                         if str(k).strip() and str(k).strip() in deleted]:
                try:
                    # user-stopped FIRST: otherwise baseline auto-recover
                    # resurrects it on the next scan.
                    self._user_stopped.add(_gid)
                except Exception:
                    pass
                try:
                    from app.state import telemetry_service as _ts2
                    await asyncio.to_thread(_ts2.mark_gateway_running, _gid, False)
                except Exception:
                    pass
                try:
                    await self.stop_gateway(_gid)
                    _GW_LOG.info("stopped worker %s - its gateway was deleted "
                                 "from the configuration", _gid)
                except Exception:
                    pass
        except Exception:
            pass

        def _hhmm_to_minutes(text: str, default: int) -> int:
            try:
                parts = str(text or "").split(":")
                h = int(parts[0]); m = int(parts[1]) if len(parts) > 1 else 0
                return max(0, min(23 * 60 + 59, h * 60 + m))
            except Exception:
                return default

        # Read the persisted last_running set once per scan — used by
        # the baseline restart policy below. Best-effort: if telemetry
        # is briefly unavailable we just skip baseline recovery this
        # tick (the next 10s scan retries).
        last_running_ids: set[str] = set()
        try:
            from app.state import telemetry_service as _ts
            # list_running_gateways() opens the telemetry DB (2 GB) — if a
            # collection thread holds its write lock, sqlite3.connect blocks up
            # to its timeout ON THE EVENT LOOP. Two such blocks back-to-back
            # tripped the "event loop stale" process-kill. Offload to a thread.
            last_running_ids = set(await asyncio.to_thread(_ts.list_running_gateways) or [])
        except Exception:
            pass

        for gw in gw_rows:
            if not isinstance(gw, dict):
                continue
            gid = str(gw.get("id") or "").strip()
            if not gid:
                continue
            # Rate limit.
            last = self._last_supervisor_action_mono.get(gid, 0.0)
            if now_mono - last < self._supervisor_min_interval_s:
                continue

            schedule_on = bool(gw.get("schedule_enabled"))
            # auto_recover_enabled is now a DISABLE switch (default
            # True). Operator can flip it off to suppress baseline
            # recovery for a specific gateway. The default behavior is
            # "if it was running and isn't, bring it back" — the
            # explicit Stop button is the only way to keep a gateway
            # down by user intent.
            auto_recover = bool(gw.get("auto_recover_enabled", True))
            in_window = True
            if schedule_on:
                start_m = _hhmm_to_minutes(gw.get("schedule_start"), 8 * 60)
                stop_m = _hhmm_to_minutes(gw.get("schedule_stop"), 18 * 60)
                if start_m == stop_m:
                    in_window = False
                elif start_m < stop_m:
                    in_window = start_m <= cur_minutes < stop_m
                else:
                    # Wraps midnight.
                    in_window = cur_minutes >= start_m or cur_minutes < stop_m

            # A STALLED worker (running=True but no read cycle for
            # threshold seconds — e.g. wedged in a driver call after a PLC
            # power-cycle) must count as NOT running for recovery, or the
            # supervisor sees running=True and never brings it back. This is
            # exactly why a gateway stayed dead after the PLC came back.
            _w = self.workers.get(gid)
            _stalled = False
            if _w is not None:
                try:
                    _stalled, _ = _w.is_stalled()
                except Exception:
                    _stalled = False
            running = (_w is not None and _w.running and not _stalled)
            should_run = (not schedule_on) or in_window

            # Decide.
            if schedule_on and not in_window and running:
                try:
                    await self.stop_gateway(gid)
                    self._user_stopped.discard(gid)  # schedule, not user
                    self._last_supervisor_action_mono[gid] = now_mono
                except Exception:
                    pass
                continue

            if schedule_on and in_window and not running:
                # Schedule says go. Clear user-stopped (new shift =
                # fresh state) and start.
                self._user_stopped.discard(gid)
                if await self._supervisor_try_start(gid, gw, db_by_id):
                    self._last_supervisor_action_mono[gid] = now_mono
                continue

            # Baseline recovery: if the gateway was last persisted as
            # running, the operator did NOT explicitly Stop it, the
            # disable-recover switch is OFF, and the schedule (if any)
            # allows it — bring it back. This is the "watchdog
            # restores the gateway that was running" guarantee: a PLC
            # drop, a worker crash, even a backend restart can never
            # leave a previously-running gateway down for more than
            # the next supervisor tick (~10s) + start latency.
            was_running = gid in last_running_ids
            if (
                auto_recover
                and was_running
                and not running
                and gid not in self._user_stopped
                and should_run
            ):
                if await self._supervisor_try_start(gid, gw, db_by_id):
                    self._last_supervisor_action_mono[gid] = now_mono
                continue

    async def _supervisor_try_start(self, gateway_id: str, gw: Dict[str, Any], db_by_id: Dict[str, Dict[str, Any]]) -> bool:
        """Start a gateway from its persisted config + db_sink.
        Returns True on success, False on any failure (logged)."""
        try:
            db_id = str(gw.get("database_id") or "")
            db_cfg = db_by_id.get(db_id) or {}
            # Operator 2026-06-25: same fallback the frontend uses.
            # If the configured database_id can't be resolved in any
            # scope, default to the Local SQLite — historian rows
            # land in app_store. Avoids "DB not found" deadlock when
            # config refers to a deleted/cross-scope DB.
            if not db_cfg:
                for cand in db_by_id.values():
                    if str(cand.get("engine") or "").lower() == "sqlite":
                        db_cfg = cand
                        break
            if not db_cfg:
                db_cfg = {
                    "id": "local-sqlite-default",
                    "name": "Local SQLite",
                    "engine": "sqlite",
                    "sqlite_path": "./data/trustnode_app_store.db",
                    "table": "plc_readings",
                }
            sink = None
            if db_cfg:
                sink = {
                    "id": str(db_cfg.get("id") or ""),
                    "name": str(db_cfg.get("name") or ""),
                    "engine": db_cfg.get("engine"),
                    "host": str(db_cfg.get("host") or ""),
                    "port": int(db_cfg.get("port") or 0),
                    "database": str(db_cfg.get("database") or ""),
                    "username": str(db_cfg.get("username") or ""),
                    "password": db_cfg.get("password") or "",
                    "sqlite_path": str(db_cfg.get("sqlite_path") or ""),
                    "file_path": str(db_cfg.get("file_path") or ""),
                    "legacy_url": str(db_cfg.get("legacy_url") or ""),
                    "legacy_api_token": str(db_cfg.get("legacy_api_token") or ""),
                    "source": str(db_cfg.get("source") or ""),
                    "site": str(db_cfg.get("site") or ""),
                    "area": str(db_cfg.get("area") or ""),
                    "equipment": str(db_cfg.get("equipment") or ""),
                    "schema": str(db_cfg.get("schema") or "public"),
                    "table": str(db_cfg.get("table") or "plc_readings"),
                    "tls": bool(db_cfg.get("tls")),
                    "tag_filters": [],
                    "gateway_filters": [],
                    "csv_format": "",
                    "csv_header": "",
                }
            config = GatewayConfig(
                gateway_type=str(gw.get("gateway_type") or "allen_bradley"),
                plc_ip=str(gw.get("plc_ip") or ""),
                opc_url=str(gw.get("opc_url") or ""),
                tags=list(gw.get("tags") or []),
                interval_ms=int(gw.get("interval_ms") or 1000),
                site=str(gw.get("site") or ""),
                area=str(gw.get("area") or ""),
                equipment=str(gw.get("equipment") or ""),
                collection_triggers=list(gw.get("collection_triggers") or []),
                collection_trigger_mode=str(gw.get("collection_trigger_mode") or "any"),
                ifm_http_port=int(gw.get("ifm_http_port") or 80),
                ifm_use_https=bool(gw.get("ifm_use_https")),
                ifm_verify_tls=bool(gw.get("ifm_verify_tls")),
                ifm_username=str(gw.get("ifm_username") or ""),
                ifm_password=str(gw.get("ifm_password") or ""),
                ifm_port_count=int(gw.get("ifm_port_count") or 8),
                ifm_ports=list(gw.get("ifm_ports") or []),
                ifm_variant=str(gw.get("ifm_variant") or "auto"),
                ifm_datapoints=list(gw.get("ifm_datapoints") or []),
                eip_input_assembly=int(gw.get("eip_input_assembly") or 0),
                eip_output_assembly=int(gw.get("eip_output_assembly") or 0),
                eip_config_assembly=int(gw.get("eip_config_assembly") or 0),
                eip_slot=int(gw.get("eip_slot") or 0),
                eip_signals=list(gw.get("eip_signals") or []),
                eip_device_info=dict(gw.get("eip_device_info") or {}),
                schedule_enabled=bool(gw.get("schedule_enabled")),
                schedule_start=str(gw.get("schedule_start") or "08:00"),
                schedule_stop=str(gw.get("schedule_stop") or "18:00"),
                auto_recover_enabled=bool(gw.get("auto_recover_enabled")),
            )
            # 2026-11-16: the full saved sinks - every parallel export, each
            # with its layout and filters - not the primary alone.
            sink, _all_sinks = saved_gateway_sinks(gw, list(db_by_id.values()))
            await self.start_gateway(
                gateway_id=gateway_id,
                config=config,
                db_sink=sink,
                db_sinks=_all_sinks,
            )
            try:
                import logging
                logging.getLogger("trustnode.supervisor").info(
                    "supervisor-start gateway=%s", gateway_id,
                )
            except Exception:
                pass
            return True
        except Exception as exc:
            try:
                import logging
                logging.getLogger("trustnode.supervisor").warning(
                    "supervisor-start-failed gateway=%s exc=%s: %s",
                    gateway_id, type(exc).__name__, exc,
                )
            except Exception:
                pass
            return False

    def _get_or_create_worker(
        self,
        gateway_id: str,
        config: GatewayConfig,
        db_sink: Dict[str, Any] | None,
        db_sinks: List[Dict[str, Any]] | None = None,
    ) -> GatewayWorker:
        if gateway_id in self.workers:
            w = self.workers[gateway_id]
            w.set_config(config)
            w.set_db_sink(db_sink, db_sinks)
            w.set_collection_gate_cb(self._evaluate_global_collection_gate)
            return w
        if len(self.workers) >= self.max_gateways:
            raise ValueError(f"Gateway limit reached ({self.max_gateways})")
        w = GatewayWorker(
            gateway_id=gateway_id,
            config=config,
            db_sink=db_sink,
            db_sinks=db_sinks,
            collection_gate_cb=self._evaluate_global_collection_gate,
        )
        self.workers[gateway_id] = w
        return w

    @staticmethod
    def _endpoint_key(config: GatewayConfig) -> tuple[str, str]:
        gateway_type = str(getattr(config, "gateway_type", "") or "").strip().lower()
        plc_ip = str(getattr(config, "plc_ip", "") or "").strip().lower()
        opc_url = str(getattr(config, "opc_url", "") or "").strip().lower()
        endpoint = opc_url if gateway_type == "siemens_opcua" else plc_ip
        return gateway_type, endpoint

    async def start_gateway(
        self,
        gateway_id: str,
        config: GatewayConfig,
        db_sink: Dict[str, Any] | None,
        db_sinks: List[Dict[str, Any]] | None = None,
    ) -> None:
        # 2026-11-16, from the owner: two gateways on the SAME PLC address (one
        # exporting to CSV, one to the database) must each have their own
        # start and stop, "even if it would be duplicating some information".
        # Starting one used to silently STOP the other ("only one worker per
        # physical endpoint"), and since the eviction never marked the other
        # as user-stopped, the supervisor restarted it - which evicted the
        # first: the two swapped about every 30 s. Every worker is keyed by
        # its own gateway id and holds its own connection, so two can read
        # one PLC side by side; each writes its rows under its own gateway id.

        # 2026-07-19 RECOVERY FIX: if a worker already exists but is NOT
        # cleanly running (watchdog cooled it down after a PLC power-cycle, a
        # stall left an abandoned task/driver session, or it's a zombie), do a
        # full teardown and recreate a FRESH worker. Reusing a half-dead worker
        # was why a manual Start (and auto-recover) did nothing: GatewayWorker
        # .start() early-returns `if self.running`, and the stale run-loop
        # task + PLC driver client never got disposed. Only reuse a worker that
        # is genuinely, cleanly running (idempotent re-start of a healthy gw).
        existing = self.workers.get(gateway_id)
        if existing is not None:
            stalled, _idle = existing.is_stalled()
            if (not existing.running) or stalled:
                await self.stop_gateway(gateway_id)  # dispose task + drivers, drop from map
        # Clear any prior watchdog cooldown/history so a manual restart frees
        # the gateway from a "gave up" state — BEFORE (re)creating the worker.
        self._restart_cooldown_until_mono.pop(gateway_id, None)
        self._restart_history.pop(gateway_id, None)
        self._user_stopped.discard(gateway_id)
        w = self._get_or_create_worker(gateway_id, config, db_sink, db_sinks)
        self._refresh_global_triggers()
        self.active_gateway_id = gateway_id
        await w.start(self._broadcast)
        # Make sure the supervisor watchdog is running. Cheap no-op if it is.
        self._ensure_watchdog_running()

    async def stop_gateway(self, gateway_id: str) -> None:
        w = self.workers.get(gateway_id)
        if not w:
            return
        await w.stop()
        self.workers.pop(gateway_id, None)
        if self.active_gateway_id == gateway_id:
            self.active_gateway_id = ""
        self._clear_gateway_live_values(gateway_id)
        self._refresh_global_triggers()
        # Operator 2026-06-25: broadcast a status event so the UI knows
        # to flip the pill from RUNNING to STOPPED IMMEDIATELY,
        # without waiting for the 20s "no fresh sample" heuristic that
        # was triggering the "Gateway not collecting" banner after a
        # legitimate Stop.
        try:
            await self._broadcast({
                "type": "gateway_status",
                "gateway_id": gateway_id,
                "running": False,
                "reason": "stopped",
            })
        except Exception:
            pass

    async def stop_all_gateways(self) -> None:
        # Operator 2026-06-18: reverted to the original sequential stop.
        # The asyncio.gather variant shipped this morning sped up bulk
        # shutdown but appears to interact with the AB / OPC-UA drivers
        # in ways the original sequential await never did. Returning to
        # the simple loop until the start/stop UX work can resume on a
        # reproducible test rig.
        for gid, w in list(self.workers.items()):
            await w.stop()
            self.workers.pop(gid, None)
        self.active_gateway_id = ""
        self.global_live_values = {}
        self._refresh_global_triggers()
        # No workers left -> watchdog has nothing to scan.
        await self._stop_watchdog()

    def list_gateway_statuses(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen_ids = set()
        for gid, w in self.workers.items():
            status = w.get_status().model_dump()
            status["gateway_id"] = gid
            out.append(status)
            seen_ids.add(str(gid))
        # Also surface the ACTIVE worker if it runs via the legacy single-gateway
        # path (started before the multi-gateway map, so it isn't in self.workers).
        # Without this, /api/plc/gateways/status returned [] while /api/plc/status
        # showed running:true — a status desync that made the multi-gateway view
        # misreport a collecting gateway as stopped. Read-only; never touches
        # collection. We attach the resolved gateway id (active_gateway_id or the
        # legacy "default") so the row lines up with the configured gateway.
        try:
            active = self.get_status()  # returns the running worker's status if any
            if getattr(active, "running", False):
                aid = str(self.active_gateway_id or "").strip()
                if not aid or aid not in seen_ids:
                    st = active.model_dump()
                    st["gateway_id"] = aid or "default"
                    out.append(st)
        except Exception:
            pass
        return out

    def get_gateway_snapshot(self, gateway_id: str) -> List[GatewayReading]:
        w = self.workers.get(gateway_id)
        return w.latest_readings[:] if w else []

    # Backward compatibility (single-gateway endpoints).
    def set_config(self, new_config: GatewayConfig) -> GatewayConfig:
        self.legacy_config = new_config
        return self.legacy_config

    def get_config(self) -> GatewayConfig:
        if self.active_gateway_id and self.active_gateway_id in self.workers:
            return self.workers[self.active_gateway_id].config
        return self.legacy_config

    def get_status(self) -> GatewayStatus:
        if self.active_gateway_id and self.active_gateway_id in self.workers:
            st = self.workers[self.active_gateway_id].get_status()
            if st.running:
                return st
        for w in self.workers.values():
            st = w.get_status()
            if st.running:
                return st
        return GatewayStatus(
            running=False,
            gateway_type=self.legacy_config.gateway_type,
            plc_ip=self.legacy_config.plc_ip,
            interval_ms=self.legacy_config.interval_ms,
            tags=self.legacy_config.tags,
            last_error=None,
            db_sink_engine=None,
            db_write_count=0,
            db_last_write_utc=None,
            db_last_error=None,
            db_pending_count=0,
            collection_blocked=not self.global_collection_allowed,
            collection_block_reason=self.global_collection_reason,
        )

    def get_snapshot(self) -> List[GatewayReading]:
        if self.active_gateway_id and self.active_gateway_id in self.workers:
            return self.workers[self.active_gateway_id].latest_readings[:]
        return []

    async def start(self) -> None:
        await self.start_gateway("default", self.legacy_config, None)

    async def stop(self) -> None:
        await self.stop_all_gateways()

    def set_db_sink(self, sink: Dict[str, Any] | None) -> None:
        # Keep for legacy database activation flow.
        if "default" in self.workers:
            self.workers["default"].set_db_sink(sink)

    def get_db_sink(self) -> Dict[str, Any] | None:
        if "default" in self.workers and self.workers["default"].db_sink:
            safe = dict(self.workers["default"].db_sink)
            if "password" in safe:
                safe["password"] = "***"
            if "legacy_api_token" in safe:
                safe["legacy_api_token"] = "***"
            return safe
        return None
