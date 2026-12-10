"""Drive the REAL desktop shell through the start-up cases that failed on a
customer edge on 2026-12-05, with a FAKE backend (no database, no data dir).

  S1 slow   - the backend takes longer than the splash budget to open its
              database. The splash must say it is still starting (not "failed"),
              must NOT kill or replace it, and must carry on by itself once the
              backend answers.
  S2 dies   - the backend exits during boot. Exactly one restart, and only when
              the operator presses "Try again" (the crash-respawn used to start
              one on its own as well).
  S3 open   - the operator chooses "Open the app now" while it is still
              starting. The supervisor must not start a second backend beside
              the one that is still opening the database.
  S4 stale  - a leftover trustnode-service.exe from an earlier run is ended at
              launch and the new start goes ahead normally.

The fake backend is a few lines of Python started through
TRUSTNODE_BACKEND_CMD; it prints the same boot-state lines the real one prints.
The splash is read and clicked over the DevTools protocol. Results are taken
from the shell's own backend.log (only the part written by this run).

Needs: desktop/dist/win-unpacked/TrustNode.exe, no TrustNode running, and a
shell WITHOUT ELECTRON_RUN_AS_NODE (removed here for the child).
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXE = Path(os.environ.get("TN_TEST_EXE") or (ROOT / "desktop" / "dist" / "win-unpacked" / "TrustNode.exe"))
LOG = Path(os.environ.get("APPDATA", "")) / "trustnode-edge-desktop" / "backend.log"
CDP_PORT = 9333
BUDGET_MS = 30000

FAKE_BACKEND = r'''
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
mode, delay, state_dir = sys.argv[1], float(sys.argv[2]), sys.argv[3]
open(os.path.join(state_dir, "pid-%d" % os.getpid()), "w").close()
runs_file = os.path.join(state_dir, "runs")
runs = int(open(runs_file).read()) + 1 if os.path.exists(runs_file) else 1
open(runs_file, "w").write(str(runs))
print("[trustnode][boot] state: instantiating TelemetryService", flush=True)
print("[trustnode][boot] state: instantiating AppStore", flush=True)
if mode == "die-once" and runs == 1:
    time.sleep(delay)
    sys.exit(3)
time.sleep(delay if mode != "die-once" else 2)
print("[trustnode][boot] state: AppStore ready, instantiating AuthStore", flush=True)
class H(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        if self.path.startswith("/api/health"):
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"detail": "fake backend"})
    def do_POST(self):
        self._send(404, {"detail": "fake backend"})
    def log_message(self, *a):
        pass
ThreadingHTTPServer((os.environ.get("TRUSTNODE_HOST", "127.0.0.1"), int(os.environ["TRUSTNODE_PORT"])), H).serve_forever()
'''


def log_size() -> int:
    try:
        return LOG.stat().st_size
    except OSError:
        return 0


def log_since(offset: int) -> str:
    try:
        with open(LOG, "rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def running(image: str) -> list[int]:
    out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    pids = []
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) > 1 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


def kill_app() -> None:
    subprocess.run(["taskkill", "/F", "/T", "/IM", "TrustNode.exe"], capture_output=True)
    for _ in range(40):
        if not running("TrustNode.exe"):
            break
        time.sleep(0.25)


async def splash_eval(expr: str):
    import websockets
    targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json", timeout=3).read())
    splash = [t for t in targets if t.get("type") == "page" and str(t.get("url", "")).startswith("data:text/html")]
    if not splash:
        return None
    async with websockets.connect(splash[0]["webSocketDebuggerUrl"], max_size=None) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                  "params": {"expression": expr, "returnByValue": True}}))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1:
                return msg.get("result", {}).get("result", {}).get("value")


def splash(expr: str):
    try:
        return asyncio.run(splash_eval(expr))
    except Exception:
        return None


PROMPT = ("(function(){var b=document.getElementById('failbox');"
          "if(!b||!b.classList.contains('visible'))return null;"
          "return {text:b.innerText, primary:document.getElementById('btnRetry').textContent,"
          " secondary:document.getElementById('btnSkip').textContent, info:b.classList.contains('info')};})()")


def wait_prompt(timeout_s: float):
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        p = splash(PROMPT)
        if p:
            return p
        time.sleep(0.5)
    return None


def click(button_id: str) -> None:
    splash(f"document.getElementById('{button_id}').click(); true")


def launch(mode: str, delay: float, state_dir: Path) -> subprocess.Popen:
    fake = state_dir / "fake_backend.py"
    fake.write_text(FAKE_BACKEND, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "ELECTRON_RUN_AS_NODE"}
    env["TRUSTNODE_BACKEND_CMD"] = f'"{sys.executable}" "{fake}" {mode} {delay} "{state_dir}"'
    env["TRUSTNODE_BOOT_HEALTH_BUDGET_MS"] = str(BUDGET_MS)
    return subprocess.Popen([str(EXE), f"--remote-debugging-port={CDP_PORT}"], cwd=str(EXE.parent), env=env)


def wait_log(offset: int, needle: str, timeout_s: float) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if needle in log_since(offset):
            return True
        time.sleep(0.5)
    return False


def fake_pids_alive(state_dir: Path) -> list[int]:
    alive = set(running("python.exe")) | set(running("python3.exe"))
    out = []
    for f in state_dir.glob("pid-*"):
        pid = int(f.name.split("-")[1])
        if pid in alive:
            out.append(pid)
    return out


def scenario(name: str, mode: str, delay: float, body) -> list[tuple[str, bool]]:
    state_dir = Path(tempfile.mkdtemp(prefix=f"tn-boot-{name}-"))
    offset = log_size()
    proc = launch(mode, delay, state_dir)
    try:
        checks = body(offset, state_dir)
    finally:
        kill_app()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        time.sleep(1.5)
    left = fake_pids_alive(state_dir)
    for pid in left:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    checks.append(("no backend left running after the app closed", not left))
    print(f"\n[{name}]")
    for label, ok in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    if not all(ok for _, ok in checks):
        print("  ---- shell log for this scenario ----")
        for line in log_since(offset).splitlines()[-40:]:
            print("   ", line[:220])
    return checks


def s1_slow(offset: int, state_dir: Path):
    prompt = wait_prompt(BUDGET_MS / 1000 + 25)
    ok_health = wait_log(offset, "[wait]", 60)
    text = log_since(offset)
    return [
        ("splash says it is still starting (not failed)", bool(prompt) and prompt["info"]
         and "still starting" in prompt["text"].lower() and "opening the database" in prompt["text"].lower()),
        ("buttons are Keep waiting / Open the app now", bool(prompt) and prompt["primary"] == "Keep waiting"
         and prompt["secondary"] == "Open the app now"),
        ("carried on by itself once the backend answered", ok_health),
        ("exactly one backend was started", text.count("Backend spawned") == 1),
        ("nothing was treated as a crash", "CRASHED" not in text and "attempting restart" not in text),
    ]


def s2_dies(offset: int, state_dir: Path):
    prompt = wait_prompt(30)
    time.sleep(6)  # long enough for the old crash-respawn (350 ms + 2 s) to have fired
    spawned_before_click = log_since(offset).count("Backend spawned")
    if prompt:
        click("btnRetry")
    ok_health = wait_log(offset, "[retry]", 40)
    text = log_since(offset)
    return [
        ("splash reports the exit with Try again", bool(prompt) and not prompt["info"]
         and "exit code 3" in prompt["text"] and prompt["primary"] == "Try again"),
        ("no automatic second backend while the splash owns it", spawned_before_click == 1),
        ("Try again started exactly one new backend", text.count("Backend spawned") == 2),
        ("the new backend became healthy", ok_health),
    ]


def s3_open_now(offset: int, state_dir: Path):
    prompt = wait_prompt(BUDGET_MS / 1000 + 25)
    if prompt:
        click("btnSkip")
    time.sleep(25)  # two supervisor ticks while the backend is still "opening"
    text_mid = log_since(offset)
    ok_health = wait_log(offset, "AppStore ready", 40)
    text = log_since(offset)
    return [
        ("prompt was offered", bool(prompt)),
        ("no second backend while the first was still starting", text_mid.count("Backend spawned") == 1),
        ("no supervisor restart of a starting backend", "attempting restart" not in text),
        ("the backend finished starting", ok_health),
        ("still exactly one backend", text.count("Backend spawned") == 1),
    ]


def s4_stale(offset: int, state_dir: Path):
    return []  # body runs before launch, see main()


def _app_children(kind: str) -> list:
    """TrustNode.exe child processes of one Chromium type ('renderer', 'gpu-process')."""
    import psutil
    out = []
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if str(p.info.get("name") or "").lower() != "trustnode.exe":
                continue
            cmd = " ".join(p.info.get("cmdline") or [])
            if f"--type={kind}" in cmd and "--extension-process" not in cmd:
                out.append(p)
        except Exception:
            continue
    return out


def s5_window_recovers(offset: int, state_dir: Path):
    """2026-12-10, reported from existing installations: after a few hours the
    window was black and the app had to be restarted. The shell had no handler
    for its page or graphics process going away. Kill each and require that
    the shell says so and the window comes back by itself."""
    gpu_marker = Path(os.environ.get("APPDATA", "")) / "trustnode-edge-desktop" / "gpu-unsafe"
    marker_before = gpu_marker.exists()
    healthy = wait_log(offset, "Backend health OK", 60)
    # The fake backend has no connection check, so the splash asks the
    # operator; skip it as an operator would, then wait for the MAIN window
    # (killing the splash's page process proves nothing).
    if wait_prompt(30):
        click("btnSkip")
    shown = False
    end = time.monotonic() + 40
    import urllib.request
    while time.monotonic() < end and not shown:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json", timeout=3) as r:
                targets = json.loads(r.read() or b"[]")
            shown = any(t.get("type") == "page" and "index.html" in str(t.get("url") or "") for t in targets)
        except Exception:
            pass
        if not shown:
            time.sleep(1)
    shown = healthy and shown
    time.sleep(6)                                   # the splash closes after the main window paints
    pages = _app_children("renderer")
    for p in pages:
        try:
            p.kill()
        except Exception:
            pass
    gone = wait_log(offset, "[window] page process gone", 20)
    reload_said = wait_log(offset, "[window] page process", 5) and wait_log(offset, "reloading the page", 5)
    time.sleep(6)
    pages_after = _app_children("renderer")
    still_up = bool(running("TrustNode.exe"))

    gpus = _app_children("gpu-process")
    gpu_checks = []
    if gpus:
        for p in gpus[:1]:
            try:
                p.kill()
            except Exception:
                pass
        gpu_logged = wait_log(offset, "GPU process gone", 20)
        repainted = wait_log(offset, "[window] repaint", 15)
        gpu_checks = [
            ("the graphics process loss is logged", gpu_logged),
            ("  and the window is repainted", repainted),
            ("  one loss does not switch the next launch to software rendering",
             gpu_marker.exists() == marker_before),
        ]
    else:
        gpu_checks = [("(no graphics process on this machine - software rendering; GPU step skipped)", True)]
    if gpu_marker.exists() and not marker_before:
        try:
            gpu_marker.unlink()                      # never leave this test's marker behind
        except Exception:
            pass
    return [
        ("the main window came up", shown and bool(pages)),
        ("killing the page process is logged with its reason", gone),
        ("  and the shell says it reloads the page", reload_said),
        ("  a page process is running again", bool(pages_after)),
        ("  and the app itself never went down", still_up),
    ] + gpu_checks


def main() -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    if not EXE.exists():
        print(f"missing {EXE}")
        return 2
    if running("TrustNode.exe") or running("trustnode-service.exe"):
        print("TrustNode is running - close it first (this test must not run beside a live app).")
        return 2
    results = []
    if os.environ.get("TN_ONLY_S5") == "1":
        results += scenario("S5 the window recovers when its page or graphics process dies", "slow", 2, s5_window_recovers)
        ok = all(v for _, v in results)
        print()
        print("RESULT: " + ("PASS" if ok else "FAIL"))
        return 0 if ok else 1
    results += scenario("S1 slow database open", "slow", 50, s1_slow)
    results += scenario("S2 backend dies during boot", "die-once", 2, s2_dies)
    results += scenario("S3 open the app while still starting", "slow", 75, s3_open_now)

    # S4: a leftover trustnode-service.exe (a renamed ping.exe) from "an earlier run".
    stale_dir = Path(tempfile.mkdtemp(prefix="tn-boot-stale-"))
    stale_exe = stale_dir / "trustnode-service.exe"
    shutil.copy(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "PING.EXE", stale_exe)
    stale = subprocess.Popen([str(stale_exe), "-n", "600", "127.0.0.1"], stdout=subprocess.DEVNULL)
    time.sleep(1)

    def s4(offset, state_dir):
        ok_health = wait_log(offset, "Backend health OK", 40)
        text = log_since(offset)
        return [
            ("leftover service was ended at launch", stale.poll() is not None),
            ("no 'still running' warning for a process that could be ended", "could not be stopped" not in text),
            ("new backend started and answered", ok_health and text.count("Backend spawned") == 1),
        ]
    results += scenario("S4 leftover service from an earlier run", "slow", 2, s4)
    if stale.poll() is None:
        stale.kill()
    results += scenario("S5 the window recovers when its page or graphics process dies", "slow", 2, s5_window_recovers)

    ok = all(v for _, v in results)
    print("\nRESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
