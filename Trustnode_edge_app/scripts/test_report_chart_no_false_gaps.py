# -*- coding: utf-8 -*-
"""A report trend has no gaps - unless asked to break where collection stopped.

2026-12-10, reported at a customer: "when generating the pdf of reports with
charts, some gaps on the line charts were noticed - we should not have gaps
when reporting the trends". The line broke where two DRAWN points were more
than 3x the usual drawn spacing apart, measured AFTER thinning - and thinning
keeps each slice's low and high, so the drawn spacing is irregular by design
and the line broke with no reading missing. Holes are now decided on the
readings as fetched, with a 10 s floor.

Drawn on a real chart from a real (throwaway) store, 2 h of 1 s readings:
  * continuous, "Max samples" 200 and the default cap -> ONE line per series;
  * with a real 5-minute stop                        -> TWO lines, split there;
  * a 3 s late cycle is not a hole.
Fails on the code as it was (the continuous series broke into many pieces).

    python scripts/test_report_chart_no_false_gaps.py
"""
from __future__ import annotations

import math
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "backend"))
_TMP = tempfile.mkdtemp(prefix="tn-nogaps-")
os.environ.update(TRUSTNODE_SKIP_DOTENV="1", TRUSTNODE_DATA_DIR=_TMP,
                  TRUSTNODE_APP_STORE_PATH=os.path.join(_TMP, "s.db"),
                  TRUSTNODE_BOOT_INTEGRITY_CHECK="never", TRUSTNODE_TENANT_ID="tenant-cust-ng")
from app.state import app_store                                   # noqa: E402
from app.tenant import set_current_tenant                         # noqa: E402
from app.services.report_renderer import (                        # noqa: E402
    _build_styles, _section_chart, apply_text_tokens)
from reportlab.graphics.shapes import Drawing, Group, PolyLine    # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-70s %s%s" % (name, "PASS" if ok else "FAIL", ("  - " + str(detail)) if (not ok and detail) else ""))


set_current_tenant("tenant-cust-ng")
base = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None) - timedelta(hours=2, minutes=5)
HOLE = (3600, 3600 + 300)              # a real 5-minute stop, an hour in
LATE = 1800                            # one late cycle: 3 s instead of 1 s
rows = []
t = 0
while t < 7200:
    ts = (base + timedelta(seconds=t)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    v = 50 + 30 * math.sin(t / 240.0) + (7 if t % 97 == 0 else 0)
    rows.append({"ts_utc": ts, "gateway_id": "gw", "tag_name": "Cont", "value": v, "quality": 192, "quality_label": "GOOD"})
    if not (HOLE[0] <= t < HOLE[1]):
        rows.append({"ts_utc": ts, "gateway_id": "gw", "tag_name": "Stop", "value": v, "quality": 192, "quality_label": "GOOD"})
    t += 3 if t == LATE else 1
for i in range(0, len(rows), 20000):
    app_store.append_historian_rows(rows[i:i + 20000])
frm = base.strftime("%Y-%m-%d %H:%M:%S")
to = (base + timedelta(seconds=7200)).strftime("%Y-%m-%d %H:%M:%S")


def lines(tag, **extra):
    sec = {"type": "line_chart", "title": "Trend", "gateway_id": "gw",
           "time_range": {"preset": "custom", "from_utc": frm, "to_utc": to},
           "series": [{"id": "s1", "label": tag, "gateway_id": "gw", "tag_name": tag, "axis": "left1"}]}
    sec.update(extra)
    tpl = apply_text_tokens({"name": "t", "definition": {"sections": [sec]}})
    story: list = []
    _section_chart(dict(tpl["definition"]["sections"][0]), _build_styles(), story)
    n = [0]

    def walk(obj):
        for sh in getattr(obj, "contents", []) or []:
            if isinstance(sh, PolyLine):
                n[0] += 1
            elif isinstance(sh, (Group, Drawing)):
                walk(sh)
    for f in story:
        if isinstance(f, Drawing):
            walk(f)
        else:
            for sub in getattr(f, "_content", []) or []:
                if isinstance(sub, Drawing):
                    walk(sub)
    return n[0]


print("report trends break only where collection stopped")
for label, extra in (("default cap", {}), ("Max samples 200", {"readings_count": 200}), ("Max samples 60", {"readings_count": 60})):
    n = lines("Cont", **extra)
    check(f"continuous 2 h of 1 s readings, {label}: one unbroken line", n == 1, f"{n} line pieces")
    n = lines("Stop", **extra)
    check(f"  a real 5-minute stop, {label}: still one line (no gaps by default)", n == 1, f"{n} line pieces")
    n = lines("Stop", show_gaps=True, **extra)
    check(f"  with 'break where collection stopped' on: split there, nowhere else", n == 2, f"{n} line pieces")
    n = lines("Cont", show_gaps=True, **extra)
    check(f"  and a 3 s late cycle is not a stop", n == 1, f"{n} line pieces")

print()
print("RESULT: %s" % ("PASS" if not FAIL else "FAIL - " + ", ".join(FAIL)))
sys.exit(0 if not FAIL else 2)
