# -*- coding: utf-8 -*-
"""What this machine is doing, and how much of it is TrustNode.

2026-08-28, for "one dashboard diagnostics that shows the computer status in
terms of memory and cpu and network use, details of how much of this is from
TrustNode services, and diagnostics of data being collected and transferred".

Three questions, answered side by side, because in isolation each one lies:

  machine   - what the box has and what is left of it;
  trustnode - what OUR processes take of that. "The CPU is at 80%" means
              something quite different when 5% of it is ours;
  pipeline  - what the data path is doing: read, store, distribute, forward.

Two rules this module exists to obey.

**Never block the event loop.** `/api/health` was once an `async def` that used
`to_thread`, and it starved the shared anyio pool - historian gaps and a slow
UI followed. Everything here is plain sync, called from a plain `def` route so
FastAPI runs it in the threadpool, and it is cached so a dashboard polling every
second cannot turn into a load source of its own.

**Never scan the historian.** The app store is 13 GB on this install; a
`COUNT(*)` to answer "how many rows have we written" would cost more than the
collection it is reporting on. Counters come from the workers' own in-memory
stamps and from file sizes.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any

try:  # bundled with the backend (see trustnode-service.spec)
    import psutil  # type: ignore
except Exception:  # pragma: no cover - psutil missing is not fatal
    psutil = None  # type: ignore

_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
_CACHE_TTL_S = 2.0

# 2026-12-07, reported from a customer edge: "the diagnostics page is not
# loading at all, just saying measuring".
#
# A snapshot was all or nothing. The machine and process figures cost nothing
# and touch no database, but they were returned only after the parts that DO
# read the stores (retention status, the forwarding queue). On a large or busy
# store those took longer than the page's 20 s, so the page never received
# even the CPU figure - and with no single-flight, each 4 s poll started
# another full snapshot behind the one still running.
#
# Now: one snapshot at a time; the store-reading parts each run on their own
# thread, never two of the same part, and the snapshot waits for them only
# briefly - past that it serves the part's last answer and says how long the
# new one has been running. A part that is slow is named in the log, and is
# not started again until ten times its own duration has passed, so the page
# can never turn a slow read into a continuous one.
_SNAP_LOCK = threading.Lock()
_PARTS: dict[str, dict[str, Any]] = {}
_PART_WAIT_S = 1.5
_PART_SLOW_S = 2.0

# Per-process CPU is a delta between two calls, so the Process objects have to
# survive between requests - a fresh psutil.Process() always reports 0.0%.
_PROCS: dict[int, Any] = {}
_NET_PREV: dict[str, Any] = {"at": 0.0, "sent": 0, "recv": 0}
# Machine CPU is computed from cpu_times() deltas WE keep, not from psutil's
# implicit "since the last call" baseline. That baseline is a module global
# whose first read is documented as a meaningless 0.0, and it did not survive
# the hop from the warm-up thread to the request thread here - the page showed
# "0.0% CPU" on the first load, which is the one thing a diagnostics page must
# never say by accident. cpu_times() is stateless, so this is deterministic.
_CPU_PREV: dict[str, float] = {"busy": 0.0, "total": 0.0}

# Finding our processes means walking EVERY process on the box - measured at
# 1.75 s on this machine. Sampling the ones we already know costs ~0. So the
# discovery is cached far longer than the snapshot: a new TrustNode process is
# worth noticing within half a minute, not within two seconds.
_DISCOVERY: dict[str, Any] = {"at": 0.0, "pids": {}}
_DISCOVERY_TTL_S = 30.0

# Which processes are "TrustNode". Matched on the executable name, lowercased.
_OURS = {
    "trustnode-service.exe": "backend service",
    "trustnode-service": "backend service",
    "trustnode.exe": "desktop app",
    "trustnode": "desktop app",
    "electron.exe": "desktop app (dev)",
}


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _machine() -> dict[str, Any]:
    if psutil is None:
        return {"available": False, "reason": "psutil is not available in this build"}

    vm = _safe(psutil.virtual_memory)
    # Busy fraction between this call and the last one. Blocking for an
    # interval instead would hold a threadpool slot for that whole time.
    # None, not 0.0, until there IS a previous call to measure against. The
    # first snapshot after a restart has no baseline, so it reported a
    # confident "0%" on a box that was in fact pegged - the operator opened
    # Diagnostics, saw zeros everywhere and read it as "nothing is loading"
    # (2026-10-02). "We have not measured yet" and "idle" must not look the
    # same. The next poll, 2 s later, has a baseline and shows the real
    # number.
    cpu = None
    times = _safe(psutil.cpu_times)
    if times is not None:
        total = float(sum(times))
        idle = float(getattr(times, "idle", 0.0) or 0.0)
        # Time stolen by other VMs, and time waiting on I/O, are not this
        # machine doing work. Absent on Windows, hence the getattr.
        idle += float(getattr(times, "iowait", 0.0) or 0.0)
        busy = total - idle
        d_total = total - float(_CPU_PREV["total"])
        d_busy = busy - float(_CPU_PREV["busy"])
        if _CPU_PREV["total"] and d_total > 0:
            cpu = max(0.0, min(100.0, 100.0 * d_busy / d_total))
        _CPU_PREV["total"] = total
        _CPU_PREV["busy"] = busy
    # psutil keeps its OWN baseline for this call, so the first snapshot after
    # a restart reads eight zeros and every later one is a real delta against
    # the previous snapshot. Do NOT call it twice in one snapshot "to prime
    # it": the second call deltas against the first microseconds earlier and
    # returns zeros forever (tried 2026-10-02).
    per_cpu = _safe(lambda: psutil.cpu_percent(interval=None, percpu=True), []) or []

    data_dir = os.environ.get("TRUSTNODE_DATA_DIR") or os.path.expanduser("~/.trustnode_edge/data")
    disk = _safe(lambda: psutil.disk_usage(data_dir if os.path.isdir(data_dir) else os.path.abspath(os.sep)))

    net = _safe(psutil.net_io_counters)
    now = time.monotonic()
    rate_sent = rate_recv = 0.0
    if net is not None:
        prev_at = float(_NET_PREV.get("at") or 0.0)
        span = now - prev_at
        if prev_at and span > 0.05:
            rate_sent = max(0.0, (net.bytes_sent - int(_NET_PREV["sent"])) / span)
            rate_recv = max(0.0, (net.bytes_recv - int(_NET_PREV["recv"])) / span)
        _NET_PREV.update({"at": now, "sent": net.bytes_sent, "recv": net.bytes_recv})

    boot = _safe(psutil.boot_time, 0.0) or 0.0
    return {
        "available": True,
        "cpu": {
            # null while unmeasured - the UI renders that as "measuring",
            # never as 0%.
            "percent": (None if cpu is None else round(float(cpu), 1)),
            "cores_logical": _safe(lambda: psutil.cpu_count(logical=True), 0),
            "cores_physical": _safe(lambda: psutil.cpu_count(logical=False), 0),
            "per_core": [round(float(x), 1) for x in per_cpu],
        },
        "memory": {
            "total_bytes": int(getattr(vm, "total", 0) or 0),
            "used_bytes": int(getattr(vm, "used", 0) or 0),
            "available_bytes": int(getattr(vm, "available", 0) or 0),
            "percent": round(float(getattr(vm, "percent", 0.0) or 0.0), 1),
        },
        "disk": {
            "path": data_dir,
            "total_bytes": int(getattr(disk, "total", 0) or 0),
            "used_bytes": int(getattr(disk, "used", 0) or 0),
            "free_bytes": int(getattr(disk, "free", 0) or 0),
            "percent": round(float(getattr(disk, "percent", 0.0) or 0.0), 1),
        },
        "network": {
            "bytes_sent": int(getattr(net, "bytes_sent", 0) or 0),
            "bytes_recv": int(getattr(net, "bytes_recv", 0) or 0),
            "send_bytes_per_s": round(rate_sent, 1),
            "recv_bytes_per_s": round(rate_recv, 1),
        },
        "uptime_s": int(max(0.0, time.time() - boot)) if boot else 0,
    }


# 2026-10-31, asked for: "would it be possible to have the data here more
# realistic, showing what each role is doing, for better diagnostics".
#
# Nine rows and seven of them said "desktop app". That is what stopped us
# naming the process burning 74.6% of a core: every candidate had the same
# label and the same image name. Electron tags every child it spawns on the
# command line - the main process has no --type at all, everything else says
# what it is - so the real role was recoverable the whole time.
#
# Cached per pid: a command line never changes, and reading it costs a
# handle open per process per sample.
_ROLE_CACHE: dict[int, str] = {}

#: Sidecars and helpers that are ours but are not the shell or the backend.
_ROLE_BY_IMAGE = {
    "trustnodeopcua.exe": "OPC UA server (sidecar)",
    "mosquitto.exe": "MQTT broker (sidecar)",
    "conhost.exe": "console host (Windows)",
}

#: Chromium's own words for its child process types, in ours.
_ELECTRON_TYPES = {
    "renderer": "app window (UI)",
    "gpu-process": "graphics / rendering",
    "utility": "helper",
    "crashpad-handler": "crash reporter",
    "zygote": "process spawner",
    "ppapi": "plugin host",
}

#: The utility children worth naming on their own - these are the ones that
#: show up with real CPU when something is wrong.
_UTILITY_SUBTYPES = {
    "network.mojom.networkservice": "network service",
    "storage.mojom.storageservice": "storage service",
    "audio.mojom.audioservice": "audio service",
    "video_capture.mojom.videocaptureservice": "video capture",
}


def _refine_role(proc: Any, base: str) -> str:
    """A role that says what the process is actually for.

    Falls back to `base` whenever the command line cannot be read - a role
    guess is never worth an exception on a diagnostics page.
    """
    pid = getattr(proc, "pid", 0)
    hit = _ROLE_CACHE.get(pid)
    if hit:
        return hit

    role = base
    try:
        image = str(_safe(proc.name, "") or "").lower()
    except Exception:
        image = ""
    if image in _ROLE_BY_IMAGE:
        role = _ROLE_BY_IMAGE[image]
        _ROLE_CACHE[pid] = role
        return role

    if base.startswith("desktop app"):
        argv = _safe(proc.cmdline, []) or []
        ptype, subtype = "", ""
        for arg in argv:
            a = str(arg)
            if a.startswith("--type="):
                ptype = a.split("=", 1)[1].strip().lower()
            elif a.startswith("--utility-sub-type="):
                subtype = a.split("=", 1)[1].strip().lower()
        if not argv:
            return base                      # unreadable: do not cache a guess
        if not ptype:
            role = "desktop app (main)"
        elif ptype == "utility":
            role = "desktop app - " + _UTILITY_SUBTYPES.get(subtype, "helper")
        else:
            role = "desktop app - " + _ELECTRON_TYPES.get(ptype, ptype)

    _ROLE_CACHE[pid] = role
    return role


def _trustnode_processes() -> dict[str, Any]:
    """Our own footprint: this backend, its children, and the desktop shell."""
    if psutil is None:
        return {"available": False, "processes": [], "totals": {}}

    me = _safe(lambda: psutil.Process(os.getpid()))
    wanted: dict[int, tuple[Any, str]] = {}

    if me is not None:
        wanted[me.pid] = (me, "backend service")
        for child in _safe(lambda: me.children(recursive=True), []) or []:
            wanted.setdefault(child.pid, (child, "backend child"))

    # The desktop shell is a separate process tree, so it has to be found by
    # name - the expensive part. Re-use the last scan until it goes stale, and
    # drop any of its pids that have since exited.
    now = time.monotonic()
    fresh = (now - float(_DISCOVERY.get("at") or 0.0)) < _DISCOVERY_TTL_S
    if fresh:
        for pid, (proc, role) in dict(_DISCOVERY["pids"]).items():
            if not _safe(proc.is_running, False):
                _DISCOVERY["pids"].pop(pid, None)
                continue
            wanted.setdefault(pid, (proc, role))
    else:
        found: dict[int, tuple[Any, str]] = {}
        for proc in _safe(lambda: psutil.process_iter(["name"]), []) or []:
            try:
                name = str((proc.info or {}).get("name") or "").lower()
            except Exception:
                continue
            role = _OURS.get(name)
            if role:
                found[proc.pid] = (proc, role)
                wanted.setdefault(proc.pid, (proc, role))
        _DISCOVERY["pids"] = found
        _DISCOVERY["at"] = now

    # Drop Process objects for processes that have gone away, so the cache of
    # CPU baselines cannot grow without bound over a 24/7 run.
    for pid in list(_PROCS):
        if pid not in wanted:
            _PROCS.pop(pid, None)
            _ROLE_CACHE.pop(pid, None)

    rows: list[dict[str, Any]] = []
    total_cpu = 0.0
    total_rss = 0
    for pid, (proc, role) in wanted.items():
        handle = _PROCS.setdefault(pid, proc)
        role = _refine_role(handle, role)
        try:
            cpu = float(handle.cpu_percent(interval=None) or 0.0)
            mem = handle.memory_info()
            rows.append({
                "pid": pid,
                "name": _safe(handle.name, "?"),
                "role": role,
                "cpu_percent": round(cpu, 1),
                "rss_bytes": int(getattr(mem, "rss", 0) or 0),
                "threads": _safe(handle.num_threads, 0),
                "started_utc": _safe(
                    lambda: time.strftime("%Y-%m-%d %H:%M:%S",
                                          time.gmtime(handle.create_time())), ""),
            })
            total_cpu += cpu
            total_rss += int(getattr(mem, "rss", 0) or 0)
        except Exception:
            _PROCS.pop(pid, None)

    rows.sort(key=lambda r: (-r["cpu_percent"], -r["rss_bytes"]))
    cores = _safe(lambda: psutil.cpu_count(logical=True), 1) or 1
    return {
        "available": True,
        "processes": rows,
        "totals": {
            "process_count": len(rows),
            # psutil reports per-process CPU against ONE core, so a 4-core box
            # can legitimately show 400%. Normalise so it is comparable with
            # the machine figure, which is already 0-100 across all cores.
            "cpu_percent": round(total_cpu / max(1, int(cores)), 1),
            "cpu_percent_of_one_core": round(total_cpu, 1),
            "rss_bytes": total_rss,
        },
    }


def _part_start(name: str, fn) -> None:
    """Start reading one store-backed part, unless it is running or fresh."""
    with _LOCK:
        st = _PARTS.setdefault(
            name, {"data": None, "at": 0.0, "since": 0.0, "took_s": 0.0, "done": None})
        now = time.monotonic()
        if st["since"]:
            return                    # still running: never a second one
        if st["data"] is not None and (now - float(st["at"])) < 10.0 * float(st["took_s"]):
            return                    # slow last time: not again this soon
        st["since"] = now
        done = st["done"] = threading.Event()

    def _run() -> None:
        t0 = time.monotonic()
        try:
            data = fn()
        except Exception as exc:
            data = {"error": str(exc)[:200]}
        took = time.monotonic() - t0
        with _LOCK:
            st.update(data=data, at=time.monotonic(), since=0.0, took_s=took)
        if took >= _PART_SLOW_S:
            print("[trustnode][diagnostics] slow: %s took %.1f s" % (name, took), flush=True)
        done.set()

    try:
        threading.Thread(target=_run, name="tn-diag-" + name, daemon=True).start()
    except Exception:
        with _LOCK:
            st["since"] = 0.0
        done.set()


def _part_take(name: str, deadline: float) -> dict[str, Any]:
    """The part's answer if it lands before `deadline`, else its last one,
    marked with how long the new read has been running."""
    st = _PARTS.get(name) or {}
    done = st.get("done")
    if done is not None:
        done.wait(max(0.0, deadline - time.monotonic()))
    with _LOCK:
        out = dict(st.get("data") or {})
        if st.get("since"):
            out["pending_s"] = round(time.monotonic() - float(st["since"]), 1)
        return out


def _file_bytes(path: str) -> int:
    try:
        return int(os.path.getsize(path))
    except Exception:
        return 0


def _storage() -> dict[str, Any]:
    """How big the stores are. File sizes only - never a row scan."""
    try:
        from app.state import app_store as _store
        db_path = str(getattr(_store, "_db_path", "") or "")
    except Exception:
        db_path = ""
    out = {"app_store_path": db_path}
    if db_path:
        out["app_store_bytes"] = _file_bytes(db_path)
        # A WAL that keeps growing is the visible symptom of a reader holding a
        # snapshot open, or of checkpoints not completing.
        out["wal_bytes"] = _file_bytes(db_path + "-wal")

    # Is anything ever deleted? Measured on this install 2026-08-28: NO
    # retention policy existed, so the store had grown to 13.4 GB in 4.7 days
    # and would have filled the disk in about 30 days with no warning anywhere.
    # A store that only grows is the failure mode that ends collection outright,
    # so it belongs on the page, not in a log.
    try:
        from app.state import retention_engine as _ret
        status = _ret.status() if hasattr(_ret, "status") else {}
        policy = (status or {}).get("policy")
        out["retention_policy"] = (policy or {}).get("name") if isinstance(policy, dict) else None
        out["retention_active"] = bool(policy)
        levels = (status or {}).get("levels") or []
        out["retention_levels"] = [
            {"key": l.get("key"), "rows": l.get("rows"), "keep": l.get("keep")}
            for l in levels if isinstance(l, dict)
        ]
        db = (status or {}).get("database") or {}
        out["oldest_raw_utc"] = db.get("oldest_raw_utc")
        out["raw_rows"] = db.get("raw_rows")
    except Exception as exc:
        out["retention_error"] = str(exc)[:200]
    return out


def _pipeline() -> dict[str, Any]:
    """Collected, stored, distributed, forwarded - per gateway and per meter.

    Every figure is a stamp the worker already keeps. Nothing here queries the
    historian: the durable truth for "is it storing" is
    `historian_write_count`, which is stamped on the commit path itself.
    """
    out: dict[str, Any] = {"gateways": [], "meters": []}

    try:
        from app.state import plc_manager
        for row in (plc_manager.list_gateway_statuses() or []):
            if not isinstance(row, dict):
                continue
            out["gateways"].append({
                "gateway_id": row.get("gateway_id"),
                "name": row.get("gateway_name") or row.get("name"),
                "gateway_type": row.get("gateway_type"),
                "running": bool(row.get("running")),
                "interval_ms": row.get("interval_ms"),
                "tag_count": row.get("tag_count"),
                "read_count": row.get("read_count"),
                # The durable stamp. `db_*` measures the LOSSY distribution
                # path and read as "no writes" for 5.6 h while the historian
                # was taking 48 rows/s - see the 2026-08-21 distribution wedge.
                "historian_write_count": row.get("historian_write_count"),
                "historian_last_write_utc": row.get("historian_last_write_utc"),
                "sink_write_count": row.get("sink_write_count"),
                "sink_last_write_utc": row.get("sink_last_write_utc"),
                "distribution_stage": row.get("distribution_stage"),
                "distribution_stalled_s": row.get("distribution_stalled_s"),
                "last_error": row.get("last_error"),
            })
    except Exception as exc:
        out["gateways_error"] = str(exc)[:200]

    try:
        from app.state import power_manager
        diag = power_manager.get_diagnostics() or {}
        status = diag.get("devices_status") or {}
        metrics = diag.get("devices_metrics") or {}
        meters = []
        for did in sorted(set(list(status.keys()) + list(metrics.keys()))):
            st = status.get(did) or {}
            mt = metrics.get(did) or {}
            meters.append({"device_id": did, "status": st, "metrics": mt})
        out["meters"] = meters
        out["meters_summary"] = {
            "enabled": diag.get("enabled"),
            "worker_count": diag.get("worker_count"),
            # The writer queue is the meter path's own back-pressure signal:
            # a depth that keeps climbing means storage is slower than polling.
            "writer_queue_depth": diag.get("writer_queue_depth"),
            "writer_dropped_rows": diag.get("writer_dropped_rows"),
            "writer_batches": diag.get("writer_batches"),
        }
    except Exception as exc:
        out["meters_error"] = str(exc)[:200]

    return out


def _transfer() -> dict[str, Any]:
    """Store-and-forward depth: how much is waiting to reach the cloud.

    This opens the telemetry DB and counts its outbox. That file was assumed
    small; a customer's was 13.5 GB (2026-12-06), which is why this is its
    own part - neither a failure nor a slow answer here may cost the rest of
    the snapshot.
    """
    out: dict[str, Any] = {}
    try:
        from app.state import telemetry_service
        diag = telemetry_service.diagnostics() or {}
        out["transfer"] = {
            "outbox_depth": diag.get("outbox_depth"),
            "oldest_pending_utc": diag.get("oldest_unsynced_sample_ts_utc"),
            "by_gateway": diag.get("outbox_by_gateway"),
            "ingest_enabled": diag.get("ingest_enabled"),
            "last_outbox_error": diag.get("last_outbox_error"),
        }
    except Exception as exc:
        out["transfer_error"] = str(exc)[:200]

    return out


def snapshot(force: bool = False) -> dict[str, Any]:
    """The whole picture, cached for a couple of seconds.

    A diagnostics page polling once a second must not itself become load - and
    the CPU deltas are meaningless below about a second anyway.
    """
    now = time.monotonic()
    with _LOCK:
        if not force and _CACHE["data"] is not None and (now - float(_CACHE["at"])) < _CACHE_TTL_S:
            return _CACHE["data"]

    # One snapshot at a time: the CPU and network figures are deltas against
    # the previous call, so two overlapping ones measure each other.
    with _SNAP_LOCK:
        with _LOCK:
            if (not force and _CACHE["data"] is not None
                    and (time.monotonic() - float(_CACHE["at"])) < _CACHE_TTL_S):
                return _CACHE["data"]

        _part_start("storage", _storage)
        _part_start("pipeline", _pipeline)
        _part_start("transfer", _transfer)
        deadline = time.monotonic() + _PART_WAIT_S

        machine = _machine()
        ours = _trustnode_processes()

        pipeline = _part_take("pipeline", deadline)
        pipeline.setdefault("gateways", [])
        pipeline.setdefault("meters", [])
        transfer = _part_take("transfer", deadline)
        if "pending_s" in transfer:
            pipeline["transfer_pending_s"] = transfer.pop("pending_s")
        if "error" in transfer:
            pipeline["transfer_error"] = transfer.pop("error")
        pipeline.update(transfer)
        pipeline.setdefault("transfer", {})

        data = {
            "ok": True,
            "ts_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
            "machine": machine,
            "trustnode": ours,
            "storage": _part_take("storage", deadline),
            "pipeline": pipeline,
        }

        with _LOCK:
            _CACHE["at"] = time.monotonic()
            _CACHE["data"] = data
        return data


def _warm_up() -> None:
    """Pay the expensive parts once, in the background, before anyone asks.

    Two costs, both of which would otherwise land on the operator's first page
    load:

    * `process_iter` walks every process on the box - measured at ~2.2 s here;
    * psutil reports CPU as a delta since the previous call, so a first call
      with no baseline always answers 0.0% - which reads as "idle", the one
      thing a diagnostics page must not say by accident.

    Done on a daemon thread after a short delay so it competes with nothing
    during boot: the splash gives the backend 30 s to answer /api/health, and
    this must not eat into it.
    """
    if psutil is None:
        return

    def _run():
        time.sleep(5.0)
        # Run the REAL code paths, not stand-ins for them: `_machine` is what
        # seeds both psutil's CPU baseline and `_NET_PREV`, and seeding those
        # any other way is a second implementation that can drift from the one
        # that matters.
        _safe(_machine)
        _safe(_trustnode_processes)   # fills the discovery cache

    try:
        threading.Thread(target=_run, name="tn-diag-warmup", daemon=True).start()
    except Exception:
        pass


_warm_up()
