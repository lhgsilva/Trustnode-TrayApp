# -*- coding: utf-8 -*-
"""The login screen does not poll, and Diagnostics does not refresh every 4 s.

2026-12-11, measured in a 6 h soak on the real build: the window sat on the
login screen (nobody signed in) and its page process grew ~55 MB an hour,
102 -> 306 MB, again after a reload. Its JS heap and DOM were flat; it painted
nothing. The only work it did: gateway status every 2 s (401 before sign-in),
the startup read retrying every 15 s (401), and the device probe every 10 s
(a TCP connection to every controller). Blocking those three stopped the
growth. None of them has anything to show before sign-in.

Checked in the source, effect by effect:
  * the gateway-status poll returns before its timer when nobody is signed in,
    and re-runs on sign-in (currentUser is a dependency);
  * the device probe likewise;
  * the startup read, refused with 401 while nobody is signed in, waits for
    the sign-in and then runs THE SAME read (the one that opens saving) -
    and keeps retrying when someone IS signed in and is still refused;
  * the bootstrap fetcher carries the HTTP status on its error;
  * the Diagnostics page refreshes at most every 30 s and keeps Refresh.

    python scripts/test_login_screen_quiet.py
"""
from __future__ import annotations

import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC = os.path.join(ROOT, "frontend", "src")
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-70s %s%s" % (name, "PASS" if ok else "FAIL", ("  - " + str(detail)) if (not ok and detail) else ""))


def read(*p):
    with open(os.path.join(SRC, *p), encoding="utf-8") as fh:
        return fh.read()


def effect_around(src: str, marker: str) -> str:
    """The useEffect(...) block that contains `marker`, start to its deps ("" if absent)."""
    if marker not in src:
        return ""
    i = src.index(marker)
    start = src.rfind("useEffect(() => {", 0, i)
    end = src.index("\n  }, [", i)
    end = src.index("]);", end) + 3
    return src[start:end]


def gate_before(body: str, gate: str, first_work: str) -> bool:
    return gate in body and first_work in body and body.index(gate) < body.index(first_work)


print("the login screen is quiet; Diagnostics refreshes on request")
APP = read("App.jsx")
API = read("api.js")
DIAG = read("components", "Diagnostics", "DiagnosticsPage.jsx")
GATE = "if (!currentUser?.username) return"

gw = effect_around(APP, "const intervalMs = endpointMode === \"cloud\" ? GATEWAY_STATUS_POLL_MS_CLOUD")
check("gateway status: no poll before sign-in", gate_before(gw, GATE, "setInterval("))
check("  and it starts on sign-in (currentUser is a dependency)", bool(gw) and "currentUser?.username" in gw[gw.rindex("}, ["):])

probe = effect_around(APP, "const timer = setInterval(runProbe, 10000);")
check("device probe: no probe before sign-in", gate_before(probe, GATE, "setInterval(runProbe"))
check("  and it starts on sign-in", bool(probe) and "currentUser?.username" in probe[probe.rindex("}, ["):])

boot = effect_around(APP, "RETRY UNTIL A READ SUCCEEDS")
m = re.search(r"if \(Number\(err\?\.status\) === 401 && !signedInRef\.current\) \{(.*?)\n\s*\}", boot, re.S)
check("startup read: a 401 before sign-in waits instead of a 15 s retry",
      bool(m) and "bootstrapAfterSignInRef.current" in m.group(1) and "return;" in m.group(1)
      and m.start() < boot.index("retryTimer = setTimeout("))
check("  the waiting read is the SAME read (loadAppStore), which opens saving",
      bool(m) and "loadAppStore()" in m.group(1) and "appStorePayloadEverHydratedRef.current = true" in boot)
resume = effect_around(APP, "const pending = bootstrapAfterSignInRef.current;")
check("  sign-in runs it, and records who is signed in",
      bool(resume) and "signedInRef.current = Boolean(currentUser?.username)" in resume and "pending()" in resume
      and "currentUser?.username" in resume[resume.rindex("}, ["):])
check("  signed in and still refused: it keeps retrying (no lock-out of saving)",
      bool(m) and "!signedInRef.current" in boot)
check("the bootstrap fetcher carries the HTTP status on its error",
      re.search(r"/api/app-store/bootstrap.*?err\.status = res\.status", API, re.S) is not None)

mr = re.search(r"const REFRESH_MS = (\d+);", DIAG)
check("Diagnostics refreshes at most every 30 s", bool(mr) and int(mr.group(1)) >= 30000, mr and mr.group(1))
check("  and the Refresh button reads at once", "onClick={load}" in DIAG)

print()
print("RESULT: %s" % ("PASS" if not FAIL else "FAIL - " + ", ".join(FAIL)))
sys.exit(0 if not FAIL else 2)
