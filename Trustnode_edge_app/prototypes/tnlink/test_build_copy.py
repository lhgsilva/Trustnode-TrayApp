# -*- coding: utf-8 -*-
"""A finished LS-Link build lands where the edge build lands.

Requested 2026-12-07: "make sure that the exe of lslink is also deployed to
onedrive folder in same way we have for trustnode pipeline".

Drives build.copy_outputs with throwaway files and folders - no build, and
nothing is written to the real destinations:

  * every destination receives every exe, whole;
  * a destination that cannot be written is counted and the others still
    get their copy;
  * a missing exe is reported, the built one is still copied;
  * the destinations come from the edge build's own file, with its tokens
    resolved (read only - nothing is copied there).
"""
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("TNLINK_TEST_DIR") or HERE)
import build  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print("  %-58s: %s%s" % (name, "PASS" if ok else "FAIL",
                             (" - " + str(detail)[:100]) if detail else ""))
    if not ok:
        FAILS.append(name)


tmp = tempfile.mkdtemp(prefix="lslink_copy_")
src = os.path.join(tmp, "dist")
os.makedirs(src)
a = os.path.join(src, "lslink.exe")
b = os.path.join(src, "lslink-web.exe")
open(a, "wb").write(b"A" * 5000)
open(b, "wb").write(b"B" * 3000)

d1 = os.path.join(tmp, "one", "071226-0004")
d2 = os.path.join(tmp, "two")
failed = build.copy_outputs([a, b], dests=[d1, d2])
check("two destinations, nothing failed", failed == 0, failed)
for d in (d1, d2):
    for f, size in ((a, 5000), (b, 3000)):
        t = os.path.join(d, os.path.basename(f))
        check("%s in %s" % (os.path.basename(f), os.path.basename(d)),
              os.path.isfile(t) and os.path.getsize(t) == size)

# a FILE where a folder is asked for: makedirs cannot create it
blocker = os.path.join(tmp, "blocker")
open(blocker, "w").write("x")
d3 = os.path.join(tmp, "three")
failed = build.copy_outputs([a, b], dests=[os.path.join(blocker, "sub"), d3])
check("an unwritable destination is counted", failed == 1, failed)
check("the other destination still gets both",
      os.path.isfile(os.path.join(d3, "lslink.exe"))
      and os.path.isfile(os.path.join(d3, "lslink-web.exe")))

d4 = os.path.join(tmp, "four")
failed = build.copy_outputs([a, os.path.join(src, "absent.exe")], dests=[d4])
check("a missing exe does not stop the built one",
      failed == 0 and os.listdir(d4) == ["lslink.exe"], os.listdir(d4))
check("nothing built is a failure",
      build.copy_outputs([os.path.join(src, "absent.exe")], dests=[d4]) == 1)

# the real destinations file, read only
scripts = os.path.join(os.path.dirname(os.path.dirname(HERE)), "scripts")
sys.path.insert(0, scripts)
import copy_build_outputs as cbo  # noqa: E402
from datetime import datetime  # noqa: E402
real = cbo.read_destinations(datetime(2026, 12, 7, 0, 4), cbo.app_version())
check("the edge build's destinations file is readable", len(real) >= 1, real)
check("its tokens are resolved", all("{" not in r for r in real), real)
text = open(build.__file__, encoding="utf-8").read()
check("the build runs the copy after signing",
      re.search(r"\n    sign\(.*\n(.*\n)?    copy_outputs\(", text) is not None)

import shutil  # noqa: E402
shutil.rmtree(tmp, ignore_errors=True)
print()
print("RESULT: %s (%d checks failed)" % ("FAIL" if FAILS else "PASS", len(FAILS)))
sys.exit(1 if FAILS else 0)
