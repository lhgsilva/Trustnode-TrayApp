# -*- coding: utf-8 -*-
"""Collection triggers: every operator, text values, one gateway at a time.

2026-12-08, from the owner: "for now we are missing more conditions, like ==
<> and value in text, the value field should be changeable. We need to
guarantee that each gateway's trigger behaves separately and the collection
of data resumes when the condition is true."

On the code as it was: the gate knew < <= > >= only; a rule whose value was
text was DROPPED on apply (float() failed -> `continue`) - saved, shown on
the page, gating nothing; and a STRING tag never reached the gate at all.

Drives the manager's gate and a worker's gate directly - no PLC, no store.

    python scripts/test_collection_trigger_operators.py
"""
from __future__ import annotations

import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="tn_trigops_")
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
    print("collection triggers: == <> text, per gateway, and resume")
    from app.models import GatewayConfig, GatewayReading
    from app.services.plc_manager import GatewayWorker, PLCManager

    mgr = PLCManager.__new__(PLCManager)
    mgr.workers = {}
    mgr.applied_collection_triggers = []
    mgr.applied_collection_trigger_mode = "any"
    mgr.global_collection_triggers = []
    mgr.global_collection_trigger_mode = "any"
    mgr.global_live_values = {}
    mgr.global_trigger_latches = {}
    mgr.global_collection_allowed = True
    mgr.global_collection_reason = None
    mgr._saved_triggers_loaded = True

    def reading(gw, tag, value=None, text=None, quality=192):
        return GatewayReading(ts_utc="2026-12-08 10:00:00.000", tag_name=tag, value=value, value_text=text,
                              quality=quality, quality_label="GOOD" if quality >= 192 else "BAD",
                              source="allen_bradley", site="S", area="A", equipment="E")

    def gate(gw, *rs):
        return mgr._evaluate_global_collection_gate(gw, list(rs))[0]            # noqa: SLF001

    print("\nrules of every shape are kept on apply")
    rules = [
        {"gateway_id": "RIG1", "tag_name": "Cycle_Started", "operator": "==", "value": 1, "enabled": True},
        {"gateway_id": "RIG2", "tag_name": "Phase", "operator": "==", "value": "Heating", "enabled": True},
        {"gateway_id": "RIG3", "tag_name": "State", "operator": "<>", "value": "Idle", "enabled": True},
        {"gateway_id": "RIG4", "tag_name": "Run", "operator": "==", "value": "true", "enabled": True},
    ]
    mgr.apply_collection_triggers(rules, "any")
    kept = {t["gateway_id"] for t in mgr.global_collection_triggers}
    check("a rule with a text value is not dropped", kept == {"RIG1", "RIG2", "RIG3", "RIG4"}, kept)

    print("\n== on a number")
    check("Cycle_Started = 0 pauses RIG1", not gate("RIG1", reading("RIG1", "Cycle_Started", 0.0)))
    check("Cycle_Started = 1 resumes RIG1", gate("RIG1", reading("RIG1", "Cycle_Started", 1.0)))
    check("  a BOOL True reads as 1", gate("RIG1", reading("RIG1", "Cycle_Started", True)))
    check("  back to 0 pauses again", not gate("RIG1", reading("RIG1", "Cycle_Started", 0.0)))

    print("\n== and <> on text (a STRING tag: value None, value_text set)")
    check("Phase = Cooling pauses RIG2", not gate("RIG2", reading("RIG2", "Phase", None, "Cooling")))
    check("Phase = heating (any case, spaces) resumes RIG2", gate("RIG2", reading("RIG2", "Phase", None, " heating ")))
    check("State = Idle pauses RIG3", not gate("RIG3", reading("RIG3", "State", None, "Idle")))
    check("State = Running resumes RIG3 (<>)", gate("RIG3", reading("RIG3", "State", None, "Running")))
    check("Run == 'true' matches a BOOL True", gate("RIG4", reading("RIG4", "Run", True)))
    check("  and not False", not gate("RIG4", reading("RIG4", "Run", False)))
    mgr.global_live_values = {k: v for k, v in mgr.global_live_values.items() if not k.startswith("RIG2::")}
    check("a BAD read never satisfies a rule (and leaves no live value behind)",
          not gate("RIG2", reading("RIG2", "Phase", None, "Heating", quality=0))
          and "RIG2::phase" not in mgr.global_live_values)

    print("\neach gateway on its own")
    check("RIG1 true does not open RIG2", gate("RIG1", reading("RIG1", "Cycle_Started", 1.0))
          and not gate("RIG2", reading("RIG2", "Phase", None, "Cooling")))
    check("RIG2 true does not open RIG1", gate("RIG2", reading("RIG2", "Phase", None, "Heating"))
          and not gate("RIG1", reading("RIG1", "Cycle_Started", 0.0)))
    check("a gateway with no rule is not gated", gate("RIG9", reading("RIG9", "X", 5.0)))

    print("\nthe worker's own gate (used when the manager is not wired)")
    cfg = GatewayConfig(gateway_type="allen_bradley", plc_ip="10.0.0.1", interval_ms=1000, tags=["Phase"],
                        collection_triggers=[{"gateway_id": "RIG2", "tag_name": "Phase", "operator": "!=",
                                              "value": "Idle", "enabled": True}])
    w = GatewayWorker("RIG2", cfg, db_sink=None, db_sinks=[])
    check("text <> rule pauses on Idle", not w._is_collection_allowed([reading("RIG2", "Phase", None, "Idle")])[0])  # noqa: SLF001
    check("  and resumes on Heating", w._is_collection_allowed([reading("RIG2", "Phase", None, "Heating")])[0])      # noqa: SLF001

    print("\nthe page offers the same")
    page = open(os.path.join(ROOT, "frontend", "src", "App.jsx"), encoding="utf-8").read()
    check("the editor lists == and <>", '<option value="==">' in page and '<option value="!=">' in page)
    check("the value field accepts text", "function triggerConditionTrue(" in page
          and 'setError("Trigger condition value must be numeric.")' not in page)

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
