# -*- coding: utf-8 -*-
"""The Diagnostics page answers even when the stores are slow to read.

2026-12-07, reported from a customer edge: "the diagnostics page is not
loading at all, just saying measuring".

A snapshot was all or nothing: the CPU, memory and process figures - which
touch no database - were returned only after the retention status and the
forwarding queue had been read. On a large or busy store those took longer
than the page waits, so the page never received anything, and every 4 s poll
started another full snapshot behind the one still running.

This makes the two store-reading parts slow and checks that the snapshot
still answers at once with the machine figures, says which part is still
being read, never runs two reads of the same part, and shows the value when
it arrives. Nothing is contacted and no TrustNode needs to be running.

    python scripts/test_diagnostics_never_waits.py
"""
from __future__ import annotations
import contextlib, io, os, sys, tempfile, threading, time

_TMP = tempfile.mkdtemp(prefix="tn_diagwait_")
os.environ["TRUSTNODE_APP_STORE_PATH"] = os.path.join(_TMP, "store.db")
os.environ["TRUSTNODE_DATA_DIR"] = _TMP
os.environ["TRUSTNODE_SKIP_DOTENV"] = "1"
os.environ["TRUSTNODE_BOOT_INTEGRITY_CHECK"] = "never"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))

PASS, FAIL = [], []
SLOW_S = 5.0


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-62s %s%s" % (name, "PASS" if ok else "FAIL",
                            ("  - " + str(detail)[:150]) if (not ok and detail) else ""))


def main() -> int:
    print("diagnostics: a slow store never costs the page its answer")
    from app.services import diagnostics as d

    starts = {"storage": 0, "transfer": 0}
    running = {"storage": 0, "max": 0}
    guard = threading.Lock()

    def slow_storage():
        with guard:
            starts["storage"] += 1
            running["storage"] += 1
            running["max"] = max(running["max"], running["storage"])
        time.sleep(SLOW_S)
        with guard:
            running["storage"] -= 1
        return {"db_bytes": 123}

    def slow_transfer():
        with guard:
            starts["transfer"] += 1
        time.sleep(SLOW_S)
        return {"transfer": {"outbox_depth": 7}}

    d._storage = slow_storage
    d._transfer = slow_transfer
    d._pipeline = lambda: {"gateways": [{"id": "gw1"}], "meters": []}
    d._trustnode_processes = lambda: {"processes": []}

    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        t0 = time.monotonic()
        first = d.snapshot(force=True)
        took = time.monotonic() - t0
        # The page polls while the read is still running.
        polls = [d.snapshot(force=True) for _ in range(3)]
        polls_took = time.monotonic() - t0 - took
        time.sleep(SLOW_S + 1.0)
        later = d.snapshot(force=True)
        again = d.snapshot(force=True)

    print("\nwhile the stores are slow")
    check("the snapshot answers without waiting for them", took < 3.0, "%.1f s" % took)
    check("  with the machine figures", isinstance(first.get("machine"), dict)
          and bool(first.get("machine")))
    check("  and the gateways, which were not slow",
          (first.get("pipeline") or {}).get("gateways") == [{"id": "gw1"}])
    storage = first.get("storage") or {}
    pipeline = first.get("pipeline") or {}
    check("storage says it is still being read", "pending_s" in storage, storage)
    check("the forwarding queue says it is still being read",
          "transfer_pending_s" in pipeline, sorted(pipeline))
    check("  and keeps its place in the answer", pipeline.get("transfer") == {})
    check("three more polls answer as fast", polls_took < 6.0, "%.1f s" % polls_took)
    check("  and none of them started a second read",
          starts == {"storage": 1, "transfer": 1} and running["max"] == 1, (starts, running))
    nxt = (polls[0].get("storage") or {}).get("pending_s") or 0
    check("  the wait shown grows", nxt > (storage.get("pending_s") or 0), nxt)

    print("\nonce they have answered")
    check("the storage figures are there", (later.get("storage") or {}).get("db_bytes") == 123,
          later.get("storage"))
    check("  no longer marked as pending", "pending_s" not in (later.get("storage") or {}))
    check("the forwarding queue is there",
          ((later.get("pipeline") or {}).get("transfer") or {}).get("outbox_depth") == 7,
          later.get("pipeline"))
    check("the slow part is named in the log",
          "[trustnode][diagnostics] slow: storage took" in printed.getvalue(),
          printed.getvalue()[-150:])
    check("a part that was slow is not read again at once",
          starts == {"storage": 1, "transfer": 1}
          and (again.get("storage") or {}).get("db_bytes") == 123, starts)

    print("\na part that fails")
    getattr(d, "_PARTS", {}).clear()

    def broken():
        raise RuntimeError("database disk image is malformed")

    d._storage = broken
    d._transfer = lambda: {"transfer": {"outbox_depth": 0}}
    failed = d.snapshot(force=True)
    check("says why", "malformed" in str((failed.get("storage") or {}).get("error")),
          failed.get("storage"))
    check("  and costs nothing else", isinstance(failed.get("machine"), dict)
          and (failed.get("pipeline") or {}).get("gateways") == [{"id": "gw1"}])

    print()
    print("RESULT: %s" % ("PASS" if not FAIL else "FAIL - " + ", ".join(FAIL)))
    return 0 if not FAIL else 2


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:
        print("  the test itself failed: %r" % (exc,))
        print("\nRESULT: FAIL")
        code = 2
    sys.exit(code)
