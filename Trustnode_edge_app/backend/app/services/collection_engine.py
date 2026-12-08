"""TrustNode Collection Engine V2 — decoupled reader/writer pipeline.

Feature flag: TRUSTNODE_ENGINE_V2=1  (default OFF — V1 asyncio run-loop runs).

Shape (docs/collection-engine-research-and-plan.md, Phase 2):

    ReaderThread (per gateway)      StorageWriter (ONE per process)
    ─ plain thread, absolute-tick   ─ plain thread
    ─ pycomm3/OPC read (sync)       ─ drains ALL gateways' cycle batches
    ─ WS fanout IMMEDIATELY         ─ historian: ONE txn per flush window
    ─ bounded queue → writer        ─ telemetry + sinks per cycle batch
    ─ OFFLINE state w/ backoff      ─ failure → bounded re-buffer, retry

Why: in V1 the asyncio event loop chains read → telemetry → emit → persist,
so any storage stall (or a frozen event loop) stalls acquisition. Here the
reader NEVER touches a database and the charts' WebSocket feed never waits
on storage. A frozen event loop can no longer stop collection — readers and
the writer are plain threads; only the WS fanout callback hops to the loop.

Contracts kept identical to V1 (other modules see no difference):
  * historian_readings rows — same shape, written via app_store.append_historian_rows
  * telemetry — telemetry_service.record_collection_cycle per cycle
  * sinks/outbox — worker._persist_readings per cycle (WAL store-forward)
  * WS event dict — same keys as V1's `reading` event (persisted_local is
    None: durability is now asynchronous; the frontend never reads it)
  * worker.get_status() / latest_readings / progress stamps — updated the
    same way, so the existing status API and supervisor keep working.

Supervisor interplay: the reader stamps `_last_progress_mono` on every
successful read AND on every clean OFFLINE backoff tick (the thread is
demonstrably alive and managing its own reconnect — a calm "PLC offline"
must not trigger restart storms). The watchdog therefore only fires when
the reader thread itself is hung/dead — its correct backstop role.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

_LOG = logging.getLogger("trustnode.engine_v2")

_TRUTHY = ("1", "true", "on", "yes")


def engine_v2_enabled() -> bool:
    return str(os.environ.get("TRUSTNODE_ENGINE_V2", "")).strip().lower() in _TRUTHY


def _flush_interval_s() -> float:
    try:
        ms = int(os.environ.get("TRUSTNODE_V2_FLUSH_MS", "250") or "250")
    except Exception:
        ms = 250
    return max(0.05, min(5.0, ms / 1000.0))


class _CycleBatch:
    __slots__ = ("worker", "gateway_id", "readings", "wall_ts")

    def __init__(self, worker, gateway_id: str, readings: list, wall_ts: float) -> None:
        self.worker = worker
        self.gateway_id = gateway_id
        self.readings = readings
        self.wall_ts = wall_ts


class ReaderV2(threading.Thread):
    """Absolute-tick PLC reader. Never touches a database."""

    BACKOFF_S = (1.0, 2.0, 5.0, 10.0, 30.0)

    def __init__(self, worker, manager, engine: "CollectionEngineV2") -> None:
        super().__init__(daemon=True, name=f"tn-v2-read-{worker.gateway_id[:12]}")
        self.worker = worker
        self.manager = manager
        self.engine = engine
        self._stop_evt = threading.Event()
        self._state = "CONNECTING"  # CONNECTING | ONLINE | OFFLINE
        self._backoff_idx = 0
        self.missed_ticks = 0

    def stop(self) -> None:
        self._stop_evt.set()

    # -- helpers ---------------------------------------------------------
    def _sleep_until(self, deadline_mono: float) -> None:
        """Interruptible sleep in ≤250 ms slices so stop() is prompt."""
        while not self._stop_evt.is_set():
            remain = deadline_mono - time.monotonic()
            if remain <= 0:
                return
            self._stop_evt.wait(timeout=min(0.25, remain))

    def _set_state(self, new_state: str, detail: str = "") -> None:
        if new_state != self._state:
            _LOG.info(
                "v2-reader gateway=%s %s -> %s%s",
                self.worker.gateway_id, self._state, new_state,
                f" ({detail})" if detail else "",
            )
            self._state = new_state

    # -- main loop -------------------------------------------------------
    def run(self) -> None:  # noqa: C901 — one linear loop, kept together on purpose
        w = self.worker
        interval_s = max(0.2, min(3600.0, (int(w.config.interval_ms or 1000)) / 1000.0))
        next_tick = time.monotonic()
        cycle_count = 0
        read_ms_sum = 0.0
        read_ms_max = 0.0
        while not self._stop_evt.is_set() and w.running:
            self._sleep_until(next_tick)
            if self._stop_evt.is_set() or not w.running:
                break
            now = time.monotonic()
            # Absolute schedule: never drift. If we fell behind by whole
            # intervals (slow read / backoff), skip the missed ticks and
            # COUNT them — a silent catch-up burst would fake the cadence.
            next_tick += interval_s
            if now > next_tick:
                skipped = int((now - next_tick) / interval_s) + 1
                self.missed_ticks += skipped
                next_tick = now + interval_s

            t0 = time.monotonic()
            try:
                readings = w._read_from_gateway()
            except Exception as exc:
                # OFFLINE path: calm, bounded backoff. The reader is alive and
                # managing itself — stamp progress so the supervisor doesn't
                # storm-restart a gateway whose PLC is simply unreachable.
                self._set_state("OFFLINE", f"{type(exc).__name__}")
                w.last_error = f"PLC read failed: {exc}"
                w._last_progress_mono = time.monotonic()
                backoff = self.BACKOFF_S[min(self._backoff_idx, len(self.BACKOFF_S) - 1)]
                self._backoff_idx += 1
                next_tick = time.monotonic() + backoff
                continue

            read_ms = (time.monotonic() - t0) * 1000.0
            self._backoff_idx = 0
            self._set_state("ONLINE")
            w.latest_readings = readings
            w._last_progress_mono = time.monotonic()
            w._last_check_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            partial = getattr(w, "_last_partial_error", "") or ""
            w.last_error = partial or None

            if w._collection_gate_cb:
                allowed, block_reason = w._collection_gate_cb(w.gateway_id, readings)
            else:
                allowed, block_reason = w._is_collection_allowed(readings)
            w.collection_blocked = not allowed
            w.collection_block_reason = block_reason

            # WS fanout FIRST — charts get the sample immediately; durability
            # happens in the writer. Same event shape as V1 (persisted_local
            # is None here: commit is asynchronous; frontend never reads it).
            try:
                event = {
                    "type": "reading",
                    "gateway_id": w.gateway_id,
                    "collection_allowed": allowed,
                    "persisted_local": None,
                    "edge_record_id": None,
                    "collection_block_reason": block_reason,
                    "status": w.get_status().model_dump(),
                    "readings": [r.model_dump() for r in readings],
                }
                self.manager.fanout_threadsafe(event)
            except Exception:
                pass  # fanout must never stop acquisition

            if allowed and readings:
                self.engine.enqueue(_CycleBatch(w, w.gateway_id, readings, time.time()))

            # cadence attribution every 60 cycles (mirrors V1's cadence line)
            cycle_count += 1
            read_ms_sum += read_ms
            read_ms_max = max(read_ms_max, read_ms)
            w._measured_cycle_ms = read_ms
            if cycle_count % 60 == 0:
                q_len, dropped = self.engine.queue_stats()
                _LOG.info(
                    "cadence-v2 gateway=%s read_ms=%.0f/%.0f interval_ms=%d tags=%d "
                    "missed_ticks=%d q=%d dropped=%d",
                    w.gateway_id, read_ms_sum / 60.0, read_ms_max,
                    int(interval_s * 1000), len(w.config.tags or []),
                    self.missed_ticks, q_len, dropped,
                )
                read_ms_sum = 0.0
                read_ms_max = 0.0
        _LOG.info("v2-reader gateway=%s exited (stop=%s running=%s)",
                  w.gateway_id, self._stop_evt.is_set(), w.running)


class StorageWriterV2(threading.Thread):
    """HISTORIAN committer (V2.1): local WAL-SQLite commits ONLY — never
    touches a network. Committed batches are handed to DistributionV2 on a
    second bounded queue, so a hung cloud write can lag distribution but can
    NEVER freeze the local historian again.

    V2.0 lesson (2026-07-25, live): one thread did historian + telemetry +
    sinks; a cloud-PG INSERT with no statement_timeout parked it for 59+ min.
    Charts (fed by the reader) stayed at 100%, but the historian froze and
    ~3.5k cycles piled up in RAM. Splitting the pipeline + statement_timeout
    on the PG engine removes both failure modes."""

    MAX_QUEUE_CYCLES = 4096          # bounded: ~68 min of 1 s cycles
    MAX_REBUFFER_ROWS = 50_000       # historian retry buffer bound
    # Distribution supervision (2026-08-21). Observed live: the dist thread
    # stopped 6 min after boot and nothing noticed for 5.6 h — cloud telemetry
    # and every extra sink silently stopped, last_error stayed None, and the
    # only trace was a "queue FULL" line once per 100 drops.
    DIST_WARN_S = float(os.environ.get("TRUSTNODE_V2_DIST_WARN_S", "120") or 120)
    DIST_RESTART_S = float(os.environ.get("TRUSTNODE_V2_DIST_RESTART_S", "300") or 300)

    def __init__(self) -> None:
        super().__init__(daemon=True, name="tn-v2-writer")
        self._queue: deque = deque(maxlen=self.MAX_QUEUE_CYCLES)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop_evt = threading.Event()
        self.dropped_cycles = 0
        self._hist_rebuffer: list[dict] = []
        self._last_bootstrap_refresh = 0.0
        self._distributor = DistributionV2()
        self._dist_lock = threading.Lock()
        self._dist_warn_mono = 0.0
        self._dist_restarts = 0
        self._dist_restart_times: list[float] = []
        self._dist_giveup_logged = 0.0

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake.set()
        self._distributor.stop()

    def enqueue(self, batch: _CycleBatch) -> None:
        with self._lock:
            if len(self._queue) == self._queue.maxlen:
                self.dropped_cycles += 1
                if self.dropped_cycles % 100 == 1:
                    _LOG.warning(
                        "v2-writer queue FULL — dropped %d cycle(s) so far "
                        "(storage persistently slower than acquisition)",
                        self.dropped_cycles,
                    )
            self._queue.append(batch)
        self._wake.set()

    def queue_stats(self) -> tuple[int, int]:
        with self._lock:
            hist_q, hist_drop = len(self._queue), self.dropped_cycles
        dist_q, dist_drop = self._distributor.stats()
        return hist_q + dist_q, hist_drop + dist_drop

    # -- row building (same shape _broadcast produced in V1) -------------
    @staticmethod
    def _rows_for(batch: _CycleBatch) -> list[dict]:
        w = batch.worker
        try:
            db_name = str((w.db_sink or {}).get("name") or "")
        except Exception:
            db_name = ""
        gateway_name = str(getattr(w.config, "name", "") or batch.gateway_id)
        device_name = str(getattr(w.config, "device_name", "") or "")
        plc_ip = str(getattr(w.config, "plc_ip", "") or "")
        rows = []
        for r in batch.readings:
            tag = str(getattr(r, "tag_name", "") or "").strip()
            if not tag:
                continue
            rows.append(
                {
                    "ts_utc": str(getattr(r, "ts_utc", "") or ""),
                    "source": str(getattr(r, "source", "") or ""),
                    "gateway_id": batch.gateway_id,
                    "gateway_name": gateway_name,
                    "device_name": device_name,
                    "plc_ip": plc_ip,
                    "database_name": db_name,
                    "tag_name": tag,
                    "value": getattr(r, "value", None),
                    "value_text": getattr(r, "value_text", None),
                    "data_type": str(getattr(r, "data_type", "") or ""),
                    "quality": getattr(r, "quality", None),
                    "quality_label": str(getattr(r, "quality_label", "") or ""),
                }
            )
        return rows

    def _write_historian(self, batches: list[_CycleBatch]) -> None:
        """ALL cycles from ALL gateways in ONE append call (one txn)."""
        from app.state import app_store

        rows = list(self._hist_rebuffer)
        self._hist_rebuffer = []
        for b in batches:
            rows.extend(self._rows_for(b))
        if not rows:
            return
        try:
            app_store.append_historian_rows(rows)
        except Exception as exc:
            # Keep (bounded) for next flush — chronological order preserved.
            keep = rows[-self.MAX_REBUFFER_ROWS:]
            lost = len(rows) - len(keep)
            self._hist_rebuffer = keep
            _LOG.warning(
                "v2-writer historian write failed (%s: %s) — re-buffered %d rows%s",
                type(exc).__name__, exc, len(keep),
                f", DROPPED {lost} oldest" if lost > 0 else "",
            )
            return
        # Durable: the rows are committed to the local historian. Stamp each
        # contributing worker HERE (2026-08-21). Before this, the only writer of
        # db_write_count/db_last_write_utc was the distribution thread, so a
        # wedged distributor froze the gateway footer's "Database Writing
        # Status" for hours while collection was perfectly healthy.
        for b in batches:
            try:
                b.worker._mark_historian_commit(len(b.readings or []))
            except Exception:
                pass

    def run(self) -> None:
        flush_s = _flush_interval_s()
        if not self._distributor.is_alive():
            self._distributor.start()
        _LOG.info("v2-writer started (flush=%.0fms, queue cap=%d cycles, "
                  "distribution split off)", flush_s * 1000, self.MAX_QUEUE_CYCLES)
        while not self._stop_evt.is_set():
            self._wake.wait(timeout=flush_s)
            self._wake.clear()
            with self._lock:
                batches = list(self._queue)
                self._queue.clear()
            if not batches and not self._hist_rebuffer:
                continue
            t0 = time.monotonic()
            self._write_historian(batches)
            hist_ms = (time.monotonic() - t0) * 1000.0
            # Hand the committed batches to distribution (telemetry + cloud +
            # parallel sinks). Never inline — a slow cloud write must not delay
            # the NEXT historian commit.
            for b in batches:
                self._distributor.submit(b)
            self._supervise_distribution()
            if hist_ms > 2000:
                _LOG.warning(
                    "v2-writer slow HISTORIAN flush: %d cycle(s) in %.0f ms "
                    "(local DB lagging)", len(batches), hist_ms,
                )
        _LOG.info("v2-writer exited")

    # -- distribution supervision -------------------------------------------
    def distribution_health(self) -> Dict[str, Any]:
        with self._dist_lock:
            d = self._distributor
        h = d.health()
        h["restarts"] = self._dist_restarts
        return h

    MAX_DIST_RESTARTS_PER_HOUR = 5

    def _dist_restart_budget_left(self) -> bool:
        """Bound the self-heal: if a replacement wedges too, restarting every
        DIST_RESTART_S would leak one blocked thread per attempt for as long as
        the downstream stays stuck. After the budget is spent we keep the
        gateway collecting and keep shouting, but stop spawning threads."""
        now = time.monotonic()
        self._dist_restart_times = [t for t in self._dist_restart_times if now - t < 3600.0]
        return len(self._dist_restart_times) < self.MAX_DIST_RESTARTS_PER_HOUR

    def _replace_distributor(self, reason: str) -> None:
        if not self._dist_restart_budget_left():
            now = time.monotonic()
            if now - self._dist_giveup_logged > 600.0:
                self._dist_giveup_logged = now
                msg = (f"distribution is still stuck after "
                       f"{self.MAX_DIST_RESTARTS_PER_HOUR} restarts in the last hour "
                       f"({reason}) — no further automatic restarts; collection and the "
                       f"local historian keep running, cloud/extra sinks need attention")
                _LOG.error("v2-dist %s", msg)
                self._customer_log("error", msg)
            return
        self._dist_restart_times.append(time.monotonic())
        with self._dist_lock:
            old = self._distributor
            new = DistributionV2()
            self._distributor = new
        try:
            old.abandon()
        except Exception:
            pass
        new.start()
        self._dist_restarts += 1
        self._dist_warn_mono = 0.0
        msg = (f"distribution worker replaced ({reason}); cloud records and "
               f"extra database sinks resume now. The local historian was "
               f"never affected and the store-forward outbox re-syncs the gap.")
        _LOG.error("v2-dist %s", msg)
        self._customer_log("warning", msg)

    @staticmethod
    def _customer_log(level: str, message: str) -> None:
        """Best-effort line in the customer log so this is visible in the app,
        not only in backend.log."""
        try:
            from app.state import app_store
            app_store.append_log_rows([{
                "level": level, "category": "engine",
                "message": f"Collection distribution: {message}",
            }])
        except Exception:
            pass

    def _supervise_distribution(self) -> None:
        if self._stop_evt.is_set():
            return
        with self._dist_lock:
            d = self._distributor
        try:
            h = d.health()
        except Exception:
            return
        if not h.get("alive"):
            self._replace_distributor("thread is dead")
            return
        stalled = float(h.get("stalled_s") or 0.0)
        if stalled <= 0:
            self._dist_warn_mono = 0.0
            return
        if stalled >= self.DIST_RESTART_S:
            self._replace_distributor(
                f"no progress for {stalled:.0f}s while blocked in stage "
                f"'{h.get('stage')}' ({h.get('stage_age_s')}s), "
                f"{h.get('queue')} cycle(s) waiting, {h.get('dropped')} dropped"
            )
            return
        now = time.monotonic()
        if stalled >= self.DIST_WARN_S and (now - self._dist_warn_mono) > 60.0:
            self._dist_warn_mono = now
            msg = (f"STALLED {stalled:.0f}s in stage '{h.get('stage')}' "
                   f"(queue={h.get('queue')}, dropped={h.get('dropped')}) — "
                   f"cloud records and extra sinks are NOT being written; the "
                   f"local historian is unaffected")
            _LOG.error("v2-dist %s", msg)
            self._customer_log("error", msg)


class DistributionV2(threading.Thread):
    """Telemetry + sinks/outbox distribution, decoupled from the historian.

    Consumes committed cycle batches; every stage is TIMED and logged when
    slow so a blocking call names itself in the log (the V2.0 park was only
    attributable after the fact — never again). Bounded queue: if the cloud
    stays stuck past ~2h of 1s cycles, oldest DISTRIBUTION work drops (the
    local historian already holds the data; the store-forward outbox re-syncs
    cloud gaps from it on recovery)."""

    MAX_QUEUE_CYCLES = 8192

    def __init__(self) -> None:
        super().__init__(daemon=True, name="tn-v2-dist")
        self._queue: deque = deque(maxlen=self.MAX_QUEUE_CYCLES)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop_evt = threading.Event()
        self.dropped = 0
        self._last_bootstrap_refresh = 0.0
        # Config-change detector for the bootstrap refresh above (2026-08-23).
        self._last_config_fingerprint = ""
        self._config_applied = False
        self._slow_log_mono = 0.0
        # -- wedge detection (2026-08-21). A blocked stage cannot be
        # interrupted, so the supervisor needs to know WHICH stage is stuck and
        # for how long; `abandoned` lets a replacement take over while the old
        # thread waits for its I/O to return.
        self._last_progress_mono = time.monotonic()
        self._stage = "starting"
        self._stage_started_mono = time.monotonic()
        self._abandoned = threading.Event()
        self.started_utc_mono = time.monotonic()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake.set()

    def abandon(self) -> None:
        """Retire a wedged distributor. It exits at the next stage boundary;
        the stage it is blocked in cannot be interrupted, so the thread may
        linger until that I/O returns (at most one already-started cycle is
        completed by it — a duplicate telemetry record is possible and is the
        deliberate trade for restoring distribution)."""
        self._abandoned.set()
        self._stop_evt.set()
        self._wake.set()

    def _set_stage(self, name: str) -> None:
        self._stage = name
        self._stage_started_mono = time.monotonic()

    def health(self) -> Dict[str, Any]:
        """Lock-free snapshot for the supervisor and the status API.

        `stalled_s` is only non-zero when there is work WAITING: an idle
        distributor with an empty queue is not stalled, it has nothing to do."""
        now = time.monotonic()
        with self._lock:
            q = len(self._queue)
        idle = now - self._last_progress_mono
        return {
            "alive": self.is_alive(),
            "queue": q,
            "dropped": self.dropped,
            "stage": self._stage,
            "stage_age_s": round(now - self._stage_started_mono, 1),
            "stalled_s": round(idle, 1) if q > 0 else 0.0,
            "idle_s": round(idle, 1),
        }

    def submit(self, batch: _CycleBatch) -> None:
        with self._lock:
            if len(self._queue) == self._queue.maxlen:
                self.dropped += 1
                if self.dropped % 100 == 1:
                    _LOG.warning(
                        "v2-dist queue FULL — dropped %d cycle(s) of DISTRIBUTION "
                        "work (historian already durable; outbox re-syncs cloud)",
                        self.dropped,
                    )
            self._queue.append(batch)
        self._wake.set()

    def stats(self) -> tuple[int, int]:
        with self._lock:
            return len(self._queue), self.dropped

    def _distribute_one(self, batch: _CycleBatch) -> None:
        from app.state import telemetry_service, app_store

        w = batch.worker
        boot_ms = tel_ms = sink_ms = 0.0
        t = time.monotonic()
        if t - self._last_bootstrap_refresh >= 10.0:
            self._set_stage("bootstrap")
            self._last_bootstrap_refresh = t
            # 2026-08-23: this used to re-read and re-parse EVERY config document
            # every 10 s, on the thread that also writes cloud records and sinks,
            # to hand telemetry a dict it only reads app_settings from. On a real
            # install that is ~1.5 s of JSON parsing under the store lock — the
            # "v2-dist slow cycle (bootstrap=1360ms)" warnings. Ask the cheap
            # question first; the full read still happens on every real change,
            # and on the first cycle, so telemetry is never configured from
            # stale config.
            try:
                fingerprint = app_store.config_fingerprint()
            except Exception:
                fingerprint = ""
            if fingerprint != self._last_config_fingerprint or not self._config_applied:
                try:
                    bootstrap = app_store.get_bootstrap(prefer_cloud_reads=False) or {}
                    telemetry_service.configure_from_bootstrap(bootstrap)
                    self._last_config_fingerprint = fingerprint
                    self._config_applied = True
                except Exception:
                    # Leave the fingerprint unchanged so the next tick retries.
                    pass
            boot_ms = (time.monotonic() - t) * 1000.0
        t = time.monotonic()
        self._set_stage("telemetry")
        try:
            ok, err, _rec_id = telemetry_service.record_collection_cycle(
                gateway_id=batch.gateway_id,
                config=w.config,
                readings=batch.readings,
                collection_status="ok",
            )
            if ok and not getattr(w, "_first_row_logged", False):
                w._first_row_logged = True
                boot0 = getattr(w, "_startup_started_monotonic", 0.0) or 0.0
                if boot0 > 0:
                    _LOG.info(
                        "first-row gateway=%s boot_to_first_row=%.2fs (v2)",
                        batch.gateway_id, time.monotonic() - boot0,
                    )
            if not ok:
                w.last_error = f"Cloud-record write failed: {err}"
        except Exception as exc:
            w.last_error = f"Cloud-record write error: {exc}"
        tel_ms = (time.monotonic() - t) * 1000.0
        t = time.monotonic()
        self._set_stage("sinks")
        try:
            w._persist_readings(batch.readings)
        except Exception as exc:
            _LOG.warning(
                "v2-dist sink persist failed gateway=%s: %s: %s",
                batch.gateway_id, type(exc).__name__, exc,
            )
        sink_ms = (time.monotonic() - t) * 1000.0
        total = boot_ms + tel_ms + sink_ms
        # Name the culprit when distribution is slow — rate-limited to one
        # line per 30 s so a degraded cloud doesn't flood the log.
        if total > 1000.0 and (time.monotonic() - self._slow_log_mono) > 30.0:
            self._slow_log_mono = time.monotonic()
            q_len, _ = self.stats()
            _LOG.warning(
                "v2-dist slow cycle gateway=%s total=%.0fms "
                "(bootstrap=%.0f tel=%.0f sinks=%.0f) backlog=%d",
                batch.gateway_id, total, boot_ms, tel_ms, sink_ms, q_len,
            )

    def run(self) -> None:
        _LOG.info("v2-dist started (queue cap=%d cycles)", self.MAX_QUEUE_CYCLES)
        self._last_progress_mono = time.monotonic()
        self._set_stage("idle")
        while not self._stop_evt.is_set():
            self._wake.wait(timeout=0.5)
            self._wake.clear()
            # An idle-but-alive distributor is making progress: without this the
            # stall clock would keep running through quiet periods.
            self._last_progress_mono = time.monotonic()
            while not self._stop_evt.is_set():
                with self._lock:
                    batch = self._queue.popleft() if self._queue else None
                if batch is None:
                    break
                try:
                    self._distribute_one(batch)
                except Exception as exc:
                    _LOG.warning("v2-dist cycle failed: %s: %s",
                                 type(exc).__name__, exc)
                self._last_progress_mono = time.monotonic()
                self._set_stage("idle")
        self._set_stage("exited")
        _LOG.info("v2-dist exited%s", " (abandoned)" if self._abandoned.is_set() else "")


class CollectionEngineV2:
    """Process-wide singleton: reader registry + the single writer."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._writer: Optional[StorageWriterV2] = None
        self._readers: Dict[str, ReaderV2] = {}

    def _ensure_writer(self) -> StorageWriterV2:
        with self._lock:
            if self._writer is None or not self._writer.is_alive():
                self._writer = StorageWriterV2()
                self._writer.start()
            return self._writer

    def enqueue(self, batch: _CycleBatch) -> None:
        self._ensure_writer().enqueue(batch)

    def queue_stats(self) -> tuple[int, int]:
        w = self._writer
        return w.queue_stats() if w else (0, 0)

    def distribution_health(self) -> Dict[str, Any]:
        """Health of the distribution stage (telemetry + cloud + extra sinks).
        Surfaced per gateway in /api/plc/gateways/status so the UI can tell
        "nothing is being distributed" from "nothing is being collected"."""
        w = self._writer
        if w is None:
            return {"alive": False, "queue": 0, "dropped": 0, "stage": "",
                    "stage_age_s": 0.0, "stalled_s": 0.0, "restarts": 0}
        try:
            return w.distribution_health()
        except Exception:
            return {}

    def start_reader(self, worker, manager) -> None:
        self._ensure_writer()
        with self._lock:
            old = self._readers.get(worker.gateway_id)
        if old is not None:
            old.stop()
            old.join(timeout=2.0)
        reader = ReaderV2(worker, manager, self)
        with self._lock:
            self._readers[worker.gateway_id] = reader
        reader.start()
        _LOG.info("v2 engine: reader started for gateway=%s", worker.gateway_id)

    def stop_reader(self, gateway_id: str, join_timeout: float = 2.0) -> None:
        with self._lock:
            reader = self._readers.pop(gateway_id, None)
        if reader is not None:
            reader.stop()
            reader.join(timeout=join_timeout)


engine_v2 = CollectionEngineV2()
