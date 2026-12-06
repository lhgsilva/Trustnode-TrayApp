"""A backend stuck opening its database must still exit with the desktop app.

2026-12-05, customer edge: the backend opened a 72 GB store for minutes. The
parent-watch (exit when the desktop app dies) was only armed in the startup
event, AFTER that open, so a backend whose app had gone kept running, held the
database, and every later start waited behind it.

This starts the real backend (`python -m app`) against a THROWAWAY data dir and
a throwaway home directory, holds the store's write lock so the first open has
to wait, kills the fake "desktop" parent while the backend is inside
"instantiating AppStore", and asserts the backend exits before the store is
ever ready.

Nothing here can reach a real workspace: TRUSTNODE_DATA_DIR, USERPROFILE and
HOME all point into a temp dir, no .env is loaded, cloud variables are removed.
"""
from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"


def main() -> int:
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    tmp = Path(tempfile.mkdtemp(prefix="tn-pw-"))
    data_dir = tmp / "data"
    home = tmp / "home"
    data_dir.mkdir()
    home.mkdir()
    store = data_dir / "trustnode_app_store.db"
    con = sqlite3.connect(store)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE t(x)")
    con.commit()
    con.close()
    # Hold the write lock: the backend's first open now waits (busy timeout).
    holder = sqlite3.connect(store, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")

    parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("TRUSTNODE_", "SUPABASE_", "DATABASE_URL"))}
    env.update({
        "TRUSTNODE_DATA_DIR": str(data_dir),
        "USERPROFILE": str(home),
        "HOME": str(home),
        "TRUSTNODE_SKIP_DOTENV": "1",
        "TRUSTNODE_DISABLE_CONFIG_PUSH": "1",
        "TRUSTNODE_BOOT_INTEGRITY_CHECK": "never",
        "TRUSTNODE_INTELLIGENCE": "off",
        "TRUSTNODE_HOST": "127.0.0.1",
        "TRUSTNODE_PORT": str(port),
        "TRUSTNODE_PARENT_PID": str(parent.pid),
        "PYTHONUNBUFFERED": "1",
    })
    backend = subprocess.Popen(
        [sys.executable, "-m", "app"], cwd=str(BACKEND), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
    )
    lines: list[str] = []
    killed_parent_at = [0.0]

    def pump() -> None:
        assert backend.stdout is not None
        for line in backend.stdout:
            lines.append(line.rstrip())
            if "state: instantiating AppStore" in line and not killed_parent_at[0]:
                parent.kill()
                killed_parent_at[0] = time.monotonic()

    threading.Thread(target=pump, daemon=True).start()
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and backend.poll() is None:
            time.sleep(0.2)
        exited = backend.poll() is not None
    finally:
        if backend.poll() is None:
            backend.kill()
        if parent.poll() is None:
            parent.kill()
        holder.execute("ROLLBACK")
        holder.close()
    time.sleep(0.5)

    text = "\n".join(lines)
    reached_store = "state: instantiating AppStore" in text
    store_ready = "AppStore ready" in text
    watch_fired = "[trustnode][parent-watch] parent process" in text
    armed_idx = text.find("parent-watch armed")
    store_idx = text.find("state: instantiating AppStore")

    checks = [
        ("backend reached the store open", reached_store),
        ("parent-watch armed BEFORE the store open", armed_idx != -1 and (store_idx == -1 or armed_idx < store_idx)),
        ("backend exited after the parent died", exited),
        ("it exited because of the parent-watch", watch_fired),
        ("it exited before the store was ready", not store_ready),
    ]
    ok = all(v for _, v in checks)
    for name, v in checks:
        print(f"  {'PASS' if v else 'FAIL'}  {name}")
    if not ok:
        print("---- backend output ----")
        print("\n".join(lines[-40:]))
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
