# -*- coding: utf-8 -*-
"""A gateway paused by a trigger is alive, and the page says so.

2026-12-08, from a customer edge: with the trigger condition false the
dashboard showed "Gateway not collecting: RIG 1, RIG 2. The backend reported
it as RUNNING, but no fresh sample or check arrived in 90 s. The worker may
have died" - and the operator went looking for a dead worker.

Paused means: the worker reads every cycle (the trigger tag above all),
writes nothing and sends no live points. The page judged liveness from the
WRITE stamp and from live points, and the status never carried the "check"
it also looked for (`last_check_utc` was not set by the worker at all), so a
paused gateway was indistinguishable from a dead one after 90 s.

    python scripts/test_paused_gateway_is_alive.py
"""
from __future__ import annotations

import io
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="tn_paused_")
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
                            ("  - " + str(detail)[:200]) if (not ok and detail) else ""))


def main() -> int:
    print("a paused gateway is alive")
    from app.models import GatewayConfig, GatewayStatus
    from app.services.plc_manager import GatewayWorker

    check("the status carries when the last cycle completed", "last_check_utc" in GatewayStatus.model_fields)

    src = io.open(os.path.join(ROOT, "backend", "app", "services", "plc_manager.py"), encoding="utf-8").read()
    i = src.find("self._last_progress_mono = time.monotonic()\n", src.find("def _run_loop"))
    check("the run loop stamps it with every completed read, written or not",
          i > 0 and "self._last_check_utc = " in src[i:i + 600], "no stamp beside the liveness stamp in the loop")

    cfg = GatewayConfig(gateway_type="allen_bradley", plc_ip="10.0.0.1", interval_ms=1000, tags=["A"])
    w = GatewayWorker("gw-rig1", cfg, db_sink=None, db_sinks=[])
    w.running = True
    w._last_check_utc = "2026-12-08 10:00:00.000"                                # noqa: SLF001
    w.collection_blocked = True
    w.collection_block_reason = "Trigger condition is FALSE (collection/write paused)."
    st = w.get_status()
    check("a paused worker reports the check time", st.last_check_utc == "2026-12-08 10:00:00.000", st.last_check_utc)
    check("  and that it is paused by the rule, not failing",
          st.collection_blocked is True and "Trigger" in str(st.collection_block_reason) and not st.last_error,
          (st.collection_blocked, st.collection_block_reason, st.last_error))

    page = io.open(os.path.join(ROOT, "frontend", "src", "App.jsx"), encoding="utf-8").read()
    z = page.find("const zombies = gatewayConfigsView.filter(")
    check("the 'worker may have died' banner leaves a paused gateway alone",
          z > 0 and "rt.collection_blocked === true) return false" in page[z:z + 1500])
    f = page.find('fault: "Gateway stopped collecting"')
    check("  so does the fault list behind the bell",
          f > 0 and "rt.collection_blocked !== true" in page[f - 900:f])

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
