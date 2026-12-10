# -*- coding: utf-8 -*-
"""An Allen-Bradley fault is said once, by name, and the worker backs off.

2026-12-07, from a customer edge (backend.log): a controller answered the
worker with an EMPTY tag table. The read path did not notice - it skipped its
own presence check ("if known_tags:"), asked pycomm3 to read 236 tags that it
could not resolve, and pycomm3 logged a traceback for every one of them,
every second, on two routes, while the worker closed the session and uploaded
the whole symbol table again on the next cycle. ~100 KB/s into backend.log,
a new connection a second, and the only line that said why was pycomm3's.

Each check here fails on the code as it was. A fake pycomm3/pylogix stands in
for the drivers - no PLC, no network - and the worker runs on a throwaway
store, never the live one.

    python scripts/test_ab_fault_path.py
"""
from __future__ import annotations

import io
import logging
import os
import sys
import tempfile
import types
from types import SimpleNamespace

_TMP = tempfile.mkdtemp(prefix="tn_abfault_")
os.environ["TRUSTNODE_APP_STORE_PATH"] = os.path.join(_TMP, "store.db")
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


# ----------------------------------------------------------------- fakes
class FakeLogix:
    """pycomm3.LogixDriver as the worker uses it: constructed per route,
    open() uploads the tag table, read(*tags) answers one Tag per name."""
    instances: list = []
    read_calls: list = []
    tags_table: dict = {}
    info_table: dict = {}
    open_error: Exception | None = None

    def __init__(self, path, init_tags=True, init_program_tags=False):
        self.path = path
        self._cfg = {}
        self._sock = None
        self.tags = {}
        self.info = {}
        FakeLogix.instances.append(self)

    ok_paths: set = set()   # routes that open even while open_error is set (the slot the CPU is in)

    def open(self):
        if FakeLogix.open_error is not None and self.path not in FakeLogix.ok_paths:
            raise FakeLogix.open_error
        self.tags = dict(FakeLogix.tags_table)
        self.info = dict(FakeLogix.info_table)

    def close(self):
        pass

    def read(self, *tags):
        FakeLogix.read_calls.append(list(tags))
        return [SimpleNamespace(tag=t, value=1.5, type="REAL", error=None) for t in tags]


class FakePylogix:
    """pylogix.PLC: Read() fails with a message that names its slot."""
    def __init__(self):
        self.IPAddress = ""
        self.ProcessorSlot = 0

    def Read(self, tags):
        raise RuntimeError("slot %d: Unconnected_Send route failed" % self.ProcessorSlot)

    def Close(self):
        pass


class FakePylogixOK:
    """pylogix.PLC that reads every tag."""
    read_calls: list = []

    def __init__(self):
        self.IPAddress = ""
        self.ProcessorSlot = 0

    def Read(self, tags):
        FakePylogixOK.read_calls.append(list(tags))
        return [SimpleNamespace(TagName=t, Value=2.5, Status="Success", Type="REAL") for t in tags]

    def Close(self):
        pass


def reset_fakes(tags=None, info=None, open_error=None, ok_paths=None):
    FakeLogix.instances = []
    FakeLogix.read_calls = []
    FakeLogix.tags_table = dict(tags or {})
    FakeLogix.info_table = dict(info or {})
    FakeLogix.open_error = open_error
    FakeLogix.ok_paths = set(ok_paths or ())
    FakePylogixOK.read_calls = []


WRONG_SLOT = ConnectionError("Connection failure (see extended status) - Link address not available  (01, 312)")


_pycomm3 = types.ModuleType("pycomm3")
_pycomm3.LogixDriver = FakeLogix
sys.modules["pycomm3"] = _pycomm3
sys.modules["pylogix"] = None  # type: ignore[assignment]   # "pylogix unavailable", cleanly


def atom(dt):
    return {"tag_name": "", "tag_type": "atomic", "data_type": dt, "dim": 0, "dimensions": [0, 0, 0]}


def udt(name, members, dims=None):
    return {"tag_name": "", "tag_type": "struct",
            "data_type": {"name": name, "internal_tags": members},
            "dim": 1 if dims else 0, "dimensions": dims or [0, 0, 0]}


RIG1_INFO = {"name": "RIG1_CPU", "revision": {"major": 33, "minor": 11}, "keyswitch": "REMOTE RUN",
             "programs": {"MainProgram": {}, "Safety": {}}}
RIG1_TAGS = {
    "Trustnode": udt("TN_Status", {
        "Status": atom("DINT"),
        "Result": {"tag_type": "struct", "data_type": {"name": "TN_Result",
                   "internal_tags": {"Value": atom("REAL"), "Ok": atom("BOOL")}}, "array": 0},
    }),
    "SimREAL": {**atom("REAL"), "dim": 1, "dimensions": [10, 0, 0]},
    "R2_TRUNODE_RESULTS": udt("TN_Result", {"Value": atom("REAL")}, dims=[8, 0, 0]),
    "Program:MainProgram.Count": atom("DINT"),
}


def make_worker(tags):
    from app.models import GatewayConfig
    from app.services.plc_manager import GatewayWorker
    cfg = GatewayConfig(gateway_type="allen_bradley", plc_ip="192.168.0.1", interval_ms=1000, tags=list(tags))
    sink = {"id": "local-sqlite-default", "engine": "sqlite",
            "sqlite_path": os.path.join(_TMP, "sink.db"), "table": "plc_readings"}
    return GatewayWorker("gw-rig1", cfg, db_sink=sink, db_sinks=[sink])


def main() -> int:
    print("Allen-Bradley: a fault is said by name, once, and the worker backs off")
    from app.services import plc_manager

    gw_log = logging.getLogger("trustnode.gateway")
    gw_log.setLevel(logging.INFO)
    captured = io.StringIO()
    handler = logging.StreamHandler(captured)
    handler.setLevel(logging.INFO)
    gw_log.addHandler(handler)

    def read_or_error(w):
        try:
            return w._read_from_allen_bradley(), None
        except Exception as exc:                                  # noqa: BLE001
            return None, str(exc)

    # ------------------------------------------------ 1+2: the empty table
    print("\nthe controller answers with no controller-scoped tags")
    reset_fakes(tags={}, info=RIG1_INFO)
    w = make_worker(["Trustnode.Status", "SimREAL[3]", "R2_TRUNODE_RESULTS[0].Value"])
    readings, err = read_or_error(w)
    check("the cycle fails with one clear reason", readings is None and err is not None
          and "returned no controller-scoped tags" in err, err)
    check("  which names the controller and its programs",
          err is not None and "RIG1_CPU" in err and "MainProgram" in err, err)
    check("  before any tag is read (no per-tag traceback storm)",
          FakeLogix.read_calls == [], "%d read call(s)" % len(FakeLogix.read_calls))
    log_text = captured.getvalue()
    check("the connect is logged once, with name, revision, keyswitch, tag count",
          "RIG1_CPU" in log_text and "33.11" in log_text and "REMOTE RUN" in log_text
          and "tags=0" in log_text, log_text[-300:])
    check("  and the program list", "MainProgram" in log_text and "Safety" in log_text, log_text[-300:])

    # ------------------------------------------------ 6: spelling
    print("\nconfigured names in another case than the controller's")
    reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO)
    captured.truncate(0); captured.seek(0)
    want = ["Trustnode.Status", "Trustnode.Result.Value", "SimREAL[3]", "SimREAL[4]",
            "R2_TRUNODE_RESULTS[2].Value", "Program:MainProgram.Count"]
    w = make_worker(["trustnode.status", "TRUSTNODE.result.VALUE", "simreal[3]", "SimREAL[4]",
                     "r2_trunode_results[2].value", "Program:MainProgram.Count"])
    readings, err = read_or_error(w)
    check("the read goes to the controller in the controller's spelling",
          err is None and FakeLogix.read_calls and FakeLogix.read_calls[-1] == want,
          err or (FakeLogix.read_calls[-1] if FakeLogix.read_calls else "no read"))
    check("  and the readings keep the configured names",
          readings is not None and [r.tag_name for r in readings] == w.config.tags,
          [r.tag_name for r in (readings or [])])
    check("  all GOOD", readings is not None and all(r.quality >= 192 for r in readings))

    reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO)
    w = make_worker(want)
    readings, err = read_or_error(w)
    check("names that already match are sent exactly as configured",
          err is None and FakeLogix.read_calls and FakeLogix.read_calls[-1] == want,
          err or FakeLogix.read_calls)

    reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO)
    w = make_worker(["Trustnode.Status", "R2_TRUODE_RESULTS[0].Value"])
    readings, err = read_or_error(w)
    check("a name the controller does not have is still refused, by name",
          err is not None and "R2_TRUODE_RESULTS" in err and "not found" in err, err)
    check("  without a read", FakeLogix.read_calls == [], FakeLogix.read_calls)

    # ------------------------------------------------ 5: pylogix names every slot
    print("\npycomm3 cannot connect and pylogix fails on every slot")
    _pl = types.ModuleType("pylogix")
    _pl.PLC = FakePylogix
    sys.modules["pylogix"] = _pl
    reset_fakes(open_error=ConnectionError("[Errno 10061] connection refused"))
    w = make_worker(["Trustnode.Status"])
    readings, err = read_or_error(w)
    check("the error names the fault on slot 0", err is not None and "slot 0:" in err, err)
    check("  and on slot 1", err is not None and "slot 1:" in err, err)
    check("  and pycomm3's connect error", err is not None and "10061" in err, err)
    sys.modules["pylogix"] = None  # type: ignore[assignment]

    real_time = plc_manager.time
    clock = {"now": 1000.0}
    fake_time = types.SimpleNamespace(**{k: getattr(real_time, k) for k in dir(real_time) if not k.startswith("__")})
    fake_time.monotonic = lambda: clock["now"]
    plc_manager.time = fake_time

    # ------------------------------------------------ 7: the CPU is in slot 2
    print("\nthe controller is in slot 2, not slot 0 or 1 (2026-12-08 customer log)")
    want_probe = plc_manager._ab_slot_probe_wanted
    check("a wrong slot is recognised in the customer's wording",
          want_probe(["192.168.0.1: Failed to get PLC info (Connection failure (see extended status) - "
                      "Link address not available  (01, 312))"]))
    check("  and in the simulator's", want_probe(["x: Failed to get PLC info (Connection failure (see extended "
                                                 "status) - Wrong module  (01, 114))"]))
    check("  a busy controller's timeout is NOT one",
          not want_probe(["x: Connection failure (see extended status) - Unconnected request timed out  (01, 204)"]))
    sys.modules["pylogix"] = _pl                       # pylogix fails on every slot too
    try:
        plc_manager.ab_session_budget_reset()
        reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO, open_error=WRONG_SLOT, ok_paths={"192.168.0.1/2"})
        captured.truncate(0); captured.seek(0)
        w = make_worker(["Trustnode.Status"])
        errors, first_ok = [], None
        for second in range(12):
            clock["now"] = 1000.0 + second
            readings, err = read_or_error(w)
            if err:
                errors.append(err)
            elif first_ok is None:
                first_ok = second
        check("the first fault says the slot is wrong, in plain words",
              errors and "no controller with tags" in errors[0] and "trying slot 2" in errors[0], errors[0][:200] if errors else "")
        check("  and never names a library",
              all("pycomm3" not in e.lower() and "pylogix" not in e.lower() for e in errors),
              next((e for e in errors if "pycomm3" in e.lower() or "pylogix" in e.lower()), "")[:200])
        check("the controller is found within a few seconds", first_ok is not None and first_ok <= 4,
              "first good cycle at %s s; errors: %s" % (first_ok, [e[:80] for e in errors][-2:]))
        check("  and the route is kept", w._ab_preferred_path == "192.168.0.1/2", w._ab_preferred_path)
        check("  and said in the log", "ab-slot" in captured.getvalue() and "192.168.0.1/2" in captured.getvalue(),
              captured.getvalue()[-200:])
        built = len(FakeLogix.instances)
        clock["now"] = 1020.0
        readings, err = read_or_error(w)
        check("later cycles read on that route with no probing",
              err is None and len(FakeLogix.instances) == built and FakeLogix.instances[-1].path == "192.168.0.1/2",
              err or "%d -> %d connects, last %s" % (built, len(FakeLogix.instances), FakeLogix.instances[-1].path))

        print("\nno slot of the chassis holds a controller")
        plc_manager.ab_session_budget_reset()
        reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO, open_error=WRONG_SLOT)
        w = make_worker(["Trustnode.Status"])
        errors = []
        for second in range(40):
            clock["now"] = 1000.0 + second
            _, err = read_or_error(w)
            errors.append(err or "")
        final = [e for e in errors if "slots 0-6" in e]
        check("after slots 2-6 the operator is told to put the slot in the address",
              final and "192.168.0.1/2" in final[0], (final or errors)[-1][:220])
        check("  the probe is not repeated", w._ab_probe_exhausted is True and not w._ab_probe_slots)
        check("  and the usual backoff takes over", "next attempt in" in errors[-1], errors[-1][:160])

        # -------------------------------------------- 8: the other driver reads
        print("\nthe first driver cannot connect, the second reads every tag")
        _ok = types.ModuleType("pylogix")
        _ok.PLC = FakePylogixOK
        sys.modules["pylogix"] = _ok
        plc_manager.ab_session_budget_reset()
        reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO, open_error=WRONG_SLOT)
        captured.truncate(0); captured.seek(0)
        w = make_worker(["Trustnode.Status", "SimREAL[3]"])
        clock["now"] = 2000.0
        readings, err = read_or_error(w)
        check("the cycle succeeds", err is None and readings and all(r.quality >= 192 for r in readings), err)
        built = len(FakeLogix.instances)
        check("  the failed driver's connects are logged, not shown", built > 0 and "ab-driver" in captured.getvalue(),
              captured.getvalue()[-200:])
        for second in range(1, 6):
            clock["now"] = 2000.0 + second
            readings, err = read_or_error(w)
        check("later cycles do not pay the failed driver's connects again",
              err is None and len(FakeLogix.instances) == built and len(FakePylogixOK.read_calls) == 6,
              "%d -> %d connects, %d reads" % (built, len(FakeLogix.instances), len(FakePylogixOK.read_calls)))
        check("  no fault is shown while data flows", w._ab_last_error == "" and w._ab_fail_count == 0,
              w._ab_last_error)

        # -------------------------------------------- 9: the backplane is asked once
        print("\nthe driver says only 'Failed to get PLC info' (a real controller's wording)")

        class FakeCIP:
            opened: list = []

            def __init__(self, path):
                self.path = path
                self._cfg = {}

            def open(self):
                FakeCIP.opened.append(self.path)

            def generic_message(self, **kw):
                return SimpleNamespace(error="Connection failure (see extended status) - Wrong module  (01, 114)")

            def close(self):
                pass

        _pycomm3.CIPDriver = FakeCIP
        _pycomm3.Services = SimpleNamespace(get_attributes_all=1)
        _pycomm3.ClassCode = SimpleNamespace(identity_object=1)
        sys.modules["pylogix"] = _pl                               # fails on every slot
        plc_manager.ab_session_budget_reset()
        reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO, open_error=RuntimeError("Failed to get PLC info"))
        w = make_worker(["Trustnode.Status"])
        errors = []
        for second in range(30):
            clock["now"] = 3000.0 + second
            _, err = read_or_error(w)
            errors.append(err or "")
        check("the fault carries the backplane's status", "Wrong module" in errors[0], errors[0][:200])
        check("  and the slot probe starts from it", "trying slot 2" in errors[0], errors[0][:200])
        check("the backplane is asked once per route, not per attempt",
              len(FakeCIP.opened) <= 8, "%d identity probes in 30 s: %s" % (len(FakeCIP.opened), FakeCIP.opened[:8]))
        del _pycomm3.CIPDriver

        # -------------------------------------------- 10: the controller's connection budget
        print("\nthe dev controller faulted after a burst of sessions (2026-12-08): the budget")
        sys.modules["pylogix"] = None  # type: ignore[assignment]
        plc_manager.ab_session_budget_reset()
        reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO, open_error=ConnectionError("[Errno 10061] connection refused"))
        w = make_worker(["Trustnode.Status"])
        clock["now"] = 5000.0
        refused = ""
        for _ in range(40):                       # a reconnect storm, no backoff in the way
            try:
                w._ensure_ab_pycomm3_client("192.168.0.1", FakeLogix)
            except Exception as exc:              # noqa: BLE001
                if "connection budget" in str(exc):
                    refused = str(exc)
        check("a storm of reconnects is stopped before the controller sees it",
              0 < len(FakeLogix.instances) <= plc_manager._AB_SESSIONS_PER_MIN,
              "%d sessions attempted in one minute" % len(FakeLogix.instances))
        check("  with a reason that names the host and the wait",
              "192.168.0.1" in refused and "next allowed in" in refused, refused[:200])
        clock["now"] = 5061.0
        n = len(FakeLogix.instances)
        try:
            w._ensure_ab_pycomm3_client("192.168.0.1", FakeLogix)
        except Exception:                          # noqa: BLE001
            pass
        check("  a minute later one more is allowed", len(FakeLogix.instances) == n + 1)

        plc_manager.ab_session_budget_reset()
        reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO)
        clock["now"] = 6000.0
        workers = [make_worker(["Trustnode.Status"]) for _ in range(plc_manager._AB_SESSIONS_MAX_OPEN + 1)]
        held, refused = 0, ""
        for i, wk in enumerate(workers):
            clock["now"] = 6000.0 + i * 10          # spread so the per-minute rate is not what refuses
            if i == plc_manager._AB_SESSIONS_PER_MIN:
                clock["now"] += 60
            try:
                wk._ensure_ab_pycomm3_client("192.168.0.1", FakeLogix)
                held += 1
            except Exception as exc:               # noqa: BLE001
                refused = str(exc)
        check("sessions held open to one controller are capped",
              held == plc_manager._AB_SESSIONS_MAX_OPEN and "sessions already open" in refused,
              "%d held; %s" % (held, refused[:160]))
        workers[0]._close_ab_pycomm3_client()
        clock["now"] += 120
        try:
            workers[-1]._ensure_ab_pycomm3_client("192.168.0.1", FakeLogix)
            freed = True
        except Exception:                          # noqa: BLE001
            freed = False
        check("  closing one frees a slot", freed)
        # -------------------------------------------- 11: a watchdog restart releases the budget
        # 2026-12-10, measured on the dev edge: 11:43-16:48 UTC no data at all.
        # Each watchdog restart dropped the worker's sessions without telling
        # the budget; after a few the budget read "8 sessions already open"
        # and refused every read until the app was restarted.
        print("\nthe watchdog restarts a worker: its sessions leave the budget with it")
        import asyncio as _aio
        plc_manager.ab_session_budget_reset()
        reset_fakes(tags=RIG1_TAGS, info=RIG1_INFO)
        mgr = plc_manager.PLCManager.__new__(plc_manager.PLCManager)
        mgr.workers = {}
        mgr._watchdog_burst_threshold = 99
        mgr._watchdog_burst_window_s = 300.0
        mgr._restart_cooldown_s = 300.0
        mgr._restart_history = {}
        mgr._record_restart_attempt = lambda gid: True
        mgr._broadcast = lambda *a, **k: None
        wk = make_worker(["Trustnode.Status"])
        wk.running = True
        mgr.workers["gw-rig1"] = wk
        real_create_task = plc_manager.asyncio.create_task
        plc_manager.asyncio.create_task = lambda coro, *a, **k: (coro.close(), None)[1]
        held = []
        try:
            for n in range(6):
                clock["now"] = 7000.0 + n * 40
                wk._ensure_ab_pycomm3_client("192.168.0.1", FakeLogix)       # the worker holds a session
                _aio.run(mgr._restart_worker_due_to_stall("gw-rig1", 31.0))     # the watchdog drops it
                held.append(int(plc_manager._ab_sessions_open.get("192.168.0.1", 0)))
        finally:
            plc_manager.asyncio.create_task = real_create_task
        check("after six watchdog restarts the budget holds no phantom sessions",
              max(held) == 0, "open count after each restart: %s" % held)
        clock["now"] += 60
        try:
            wk._ensure_ab_pycomm3_client("192.168.0.1", FakeLogix)
            reopened = True
        except Exception as exc:                   # noqa: BLE001
            reopened = str(exc)
        check("  and the gateway can open its session again", reopened is True, reopened)
        plc_manager.ab_session_budget_reset()

        print("\nthe watchdog restarts a loop that is STUCK, not one that iterates and fails")
        wk2 = make_worker(["Trustnode.Status"])
        wk2.running = True
        real_mono = plc_manager.time.monotonic
        now_m = real_mono()
        wk2._last_progress_mono = now_m - 600      # no successful read for 10 min (controller down)
        wk2._last_loop_mono = now_m - 1            # but the loop iterated a second ago
        check("a worker failing cleanly against a down controller is reported as not collecting",
              wk2.is_stalled()[0] is True)
        check("  but it is NOT hung, so the watchdog leaves it to its own backoff", wk2.is_hung()[0] is False)
        wk2._last_loop_mono = now_m - 600
        check("a loop that stopped iterating IS hung", wk2.is_hung()[0] is True)
        pm_src = io.open(os.path.join(ROOT, "backend", "app", "services", "plc_manager.py"), encoding="utf-8").read()
        wl = pm_src.find("async def _watchdog_loop")
        check("  and the watchdog decides on is_hung", "is_hung" in pm_src[wl:wl + 2500])

        check("discovery goes through the same gate",
              "ab_session_attempt(path, \"discovery\")" in
              io.open(os.path.join(ROOT, "backend", "app", "routers", "plc.py"), encoding="utf-8").read())
        plc_manager.ab_session_budget_reset()
    finally:
        sys.modules["pylogix"] = None  # type: ignore[assignment]

    # ------------------------------------------------ 4: backoff
    print("\nthe controller refuses every connection for a minute")
    try:
        reset_fakes(open_error=ConnectionError("[Errno 10061] connection refused"))
        w = make_worker(["Trustnode.Status"])
        errors = []
        for second in range(60):                       # one cycle a second, as the loop runs
            clock["now"] = 1000.0 + second
            _, err = read_or_error(w)
            errors.append(err or "")
        attempts = len(FakeLogix.instances)
        check("connects are attempted a handful of times, not sixty",
              0 < attempts <= 16, "%d LogixDriver(s) built in 60 s (two routes per attempt)" % attempts)
        waiting = [e for e in errors if "next attempt in" in e]
        check("a skipped cycle says it is waiting, and for how long",
              len(waiting) >= 40, "%d of 60 cycles said so; last: %s" % (len(waiting), errors[-1][:160]))
        check("  and still names the device's error", all("10061" in e for e in waiting),
              next((e for e in waiting if "10061" not in e), ""))
        check("the wait never exceeds 30 s",
              all(not e or "next attempt in" not in e or int(e.split("next attempt in")[1].split("s")[0].strip() or 0) <= 30
                  for e in errors), errors[-1][:160])

        # The controller comes back: the next due attempt succeeds and resets the schedule.
        FakeLogix.open_error = None
        FakeLogix.tags_table = dict(RIG1_TAGS)
        FakeLogix.info_table = dict(RIG1_INFO)
        clock["now"] = 1000.0 + 60 + 30
        readings, err = read_or_error(w)
        check("when the controller answers again the cycle succeeds", err is None and readings, err)
        before = len(FakeLogix.instances)
        w._close_ab_pycomm3_client()
        FakeLogix.open_error = ConnectionError("[Errno 10061] connection refused")
        clock["now"] += 1
        read_or_error(w)
        check("  and a new fault is attempted at once (schedule was reset)",
              len(FakeLogix.instances) > before, "%d -> %d" % (before, len(FakeLogix.instances)))
    finally:
        plc_manager.time = real_time

    src = io.open(os.path.join(ROOT, "backend", "app", "services", "plc_manager.py"), encoding="utf-8").read()
    i = src.find("Restarted by supervisor watchdog after")
    check("a watchdog restart keeps the device's error beside its own text",
          i > 0 and "_ab_last_error" in src[i - 600:i + 600], "the restart overwrites last_error with its own line only")

    # ------------------------------------------------ 3: pycomm3's own log
    print("\npycomm3's per-tag tracebacks")
    import app.main  # noqa: F401  - the logging setup lives at import
    root_stream = io.StringIO()
    root_handlers = logging.getLogger().handlers
    saved = [(h, h.stream) for h in root_handlers if isinstance(h, logging.StreamHandler)]
    for h, _ in saved:
        h.stream = root_stream
    try:
        lg = logging.getLogger("pycomm3.logix_driver.LogixDriver")
        try:
            raise KeyError("R2_TRUODE_RESULTS")
        except KeyError:
            lg.exception("Failed to parse tag request: R2_TRUODE_RESULTS[0].Value")
        lg.error("Skipping making request for R2_TRUODE_RESULTS[0].Value, error: Tag doesn't exist")
        logging.getLogger("trustnode.gateway").warning("cycle-error gateway=gw-rig1 still reaches the log")
    finally:
        for h, s in saved:
            h.stream = s
    out = root_stream.getvalue()
    check("pycomm3's per-tag error lines do not reach backend.log",
          "Failed to parse tag request" not in out and "Skipping making request" not in out, out[:200])
    check("  our own warning still does", "cycle-error gateway=gw-rig1" in out, out[:200])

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
