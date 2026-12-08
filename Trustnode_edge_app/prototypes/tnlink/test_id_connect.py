# -*- coding: utf-8 -*-
"""Connect by plant ID + fixed password, then by ID alone until revoked.

2026-11-04, requested: "ID + fixed plant password" - the AnyDesk shape.
The engineer types the plant's ID; the first time it also types the
plant's password (or pairs once with a code); after that it reconnects by
ID with nothing to type, across restarts of either end, until the plant
revokes it.

The plant runs as its OWN process with its own settings folder, so the two
ends have different unit ids and "restart" is a real process restart. The
relay runs in this process.

    python prototypes/tnlink/test_id_connect.py
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = tempfile.mkdtemp(prefix="tnlink_id_")
PLANT_DIR = os.path.join(ROOT, "plant")
ENG_A = os.path.join(ROOT, "eng_a")
ENG_B = os.path.join(ROOT, "eng_b")
ENG_C = os.path.join(ROOT, "eng_c")
ENG_D = os.path.join(ROOT, "eng_d")
for d in (PLANT_DIR, ENG_A, ENG_B, ENG_C, ENG_D):
    os.makedirs(d, exist_ok=True)
os.environ["APPDATA"] = ENG_A

import tnlink as T                                              # noqa: E402
import tnlink_relay as R                                        # noqa: E402

RELAY_PORT = int(os.environ.get("TNLINK_ID_TEST_PORT", "51893"))
RELAY = "127.0.0.1:%d" % RELAY_PORT
PASSWORD = "plant-pass-1234"
PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-68s %s%s" % (name, "PASS" if ok else "FAIL",
                            ("  - " + str(detail)[:200]) if (not ok and detail) else ""))
    return bool(ok)


def as_engineer(folder):
    os.environ["APPDATA"] = folder


def plant_py(code):
    """Run a snippet against the PLANT's settings, the way its UI would."""
    env = dict(os.environ, APPDATA=PLANT_DIR)
    r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r); "
                        "import tnlink as T; %s" % (HERE, code)],
                       env=env, capture_output=True, text=True, timeout=60)
    return (r.stdout or "").strip()


_plant = {"p": None, "n": 0}


def start_plant(code):
    _plant["n"] += 1
    env = dict(os.environ, APPDATA=PLANT_DIR, PYTHONUNBUFFERED="1")
    out = open(os.path.join(ROOT, "plant_%d.log" % _plant["n"]), "w")
    _plant["p"] = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "tnlink.py"), "--role", "server",
         "--relay", RELAY, "--code", code, "--minutes", "0", "--no-firewall"],
        env=env, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    time.sleep(2.5)                     # dial both rooms


def stop_plant():
    p = _plant["p"]
    if p is not None:
        p.kill()
        p.wait(10)
    _plant["p"] = None


def by_id(plant, password=""):
    c = T.Client("", 0, "")
    c.relay = RELAY
    c.plant_id = plant
    c.password = password
    c.connect()
    return c


def by_code(code):
    c = T.Client("", 0, code)
    c.relay = RELAY
    c.connect()
    return c


def refused(fn):
    """The IdRefused reason, or 'ok' / the exception type."""
    try:
        c = fn()
    except T.IdRefused as exc:
        return exc.reason
    except Exception as exc:                                    # noqa: BLE001
        return "%s: %s" % (type(exc).__name__, exc)
    try:
        c.sec.close()
    except Exception:
        pass
    return "ok"


def alive(c):
    """The session still answers - ping is refused for loopback, hello is not."""
    try:
        c.sec.send(T.pack_ctrl({"op": "hello"}))
        return bool(c._await("hello", 6))
    except Exception:
        return False


def main() -> int:
    print("LS-Link: connect by plant ID + fixed password")

    # ---- 1. the ID itself -------------------------------------------------
    uid = "TNU-1A2B-3C4D-5E6F"
    check("an ID survives spaces, case and typographed dashes",
          T.normalise_unit_id(" tnu—1a2b 3c4d-5e6f ") == uid)
    check("  and an ID typed without its prefix",
          T.normalise_unit_id("1A2B3C4D5E6F") == uid)
    check("  a connection code is never mistaken for an ID",
          T.normalise_unit_id(T.new_code()) == "")
    check("  the ID room is not the code room for the same text",
          T.id_room(uid) != T.room_id(uid))
    check("a password shorter than the minimum is refused",
          plant_py("print(T.set_access_password('short')[0])") == "False")

    # ---- 2. the plant, with a password -----------------------------------
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", RELAY_PORT))
    srv.listen(64)

    def relay_accept():
        while True:
            try:
                c, a = srv.accept()
            except OSError:
                return
            threading.Thread(target=R.handle, args=(c, a), daemon=True).start()
    threading.Thread(target=relay_accept, daemon=True).start()

    plant = plant_py("print(T.unit_id())")
    check("the plant has a unit id", bool(T.normalise_unit_id(plant)), plant)
    check("the plant's password is set",
          plant_py("print(T.set_access_password(%r)[0])" % PASSWORD) == "True")
    check("  and only its scrypt key is stored, never the password",
          PASSWORD not in open(os.path.join(PLANT_DIR, "TrustNodeLink",
                                            "settings.json")).read())
    code1 = T.new_code()
    start_plant(code1)

    # ---- 3. engineer A: first contact by password -------------------------
    as_engineer(ENG_A)
    eng_a = T.unit_id()
    check("by ID with no key and no password asks for the password",
          refused(lambda: by_id(plant)) == "need_password")
    check("a wrong password is refused",
          refused(lambda: by_id(plant, "wrong-password-xx")) == "bad_password")
    # A stranger posing as an engineer must get NOTHING made from the
    # password: in password mode the engineer proves first, so the plant
    # sends its proof only after a right one.
    s = T.relay_dial(RELAY, "", is_agent=False, room=T.id_room(plant))
    s.settimeout(10)
    T._id_hello_send(s, "p", "TNU-0000-0000-0000")
    ok_byte = T._recv_exact(s, 1)
    T._recv_exact(s, 56)                     # plant's version + public key
    s.sendall(T.VERSION.encode().ljust(24, b"\0") + os.urandom(32))
    s.settimeout(2.0)
    got = b""
    try:
        got = s.recv(64)
    except socket.timeout:
        got = b""
    s.close()
    check("a fake engineer receives no password-derived proof to guess against",
          ok_byte == T.ID_OK and got == b"", "%d bytes" % len(got))
    a = by_id(plant, PASSWORD)
    check("the right password pairs by ID",
          a.sec is not None and str(a.info.get("unit") or "").upper() == plant)
    time.sleep(0.5)
    check("  and the engineer now holds a per-pair key for that plant",
          bool(T.trust_token_for(plant)))
    check("  and the plant lists it as a trusted engineer",
          eng_a in plant_py("print([r['unit'] for r in T.trusted_units()])"))
    check("  and the password is not kept in the client", a.password == "")
    time.sleep(3.0)          # the plant waits in its ID room again meanwhile
    check("the plant waiting again by ID does not cut the live session",
          alive(a))
    a.sec.close()
    time.sleep(1.0)

    # ---- 4. by ID alone, then across restarts -----------------------------
    a2 = by_id(plant)
    check("it reconnects by ID with nothing typed", a2.sec is not None)
    check("  the code was not spent by an ID pairing",
          refused(lambda: by_code(code1)) in ("ok",))
    a2.sec.close()
    stop_plant()
    code2 = T.new_code()
    start_plant(code2)
    as_engineer(ENG_A)
    check("after the plant restarts it still reconnects by ID",
          refused(lambda: by_id(plant)) == "ok")
    # A "restarted" engineer is a fresh Client reading the same settings.
    check("  and a fresh engineer process does too (key read from disk)",
          refused(lambda: by_id(plant)) == "ok")

    # ---- 5. pairing by code also makes the engineer trusted ---------------
    as_engineer(ENG_B)
    b = by_code(code2)
    time.sleep(0.5)
    check("engineer B pairs with the code, as an old build would",
          b.sec is not None)
    b.sec.close()
    time.sleep(1.0)
    check("  and is then trusted: reconnects by ID with no password",
          refused(lambda: by_id(plant)) == "ok")

    # ---- 6. revoke ---------------------------------------------------------
    as_engineer(ENG_A)
    plant_py("print(T.forget_trust(%r))" % eng_a)
    check("a revoked engineer is refused by ID",
          refused(lambda: by_id(plant)) == "not_trusted")
    check("  and stops presenting the dead key", T.trust_token_for(plant) == "")
    check("  but the password still lets it back in",
          refused(lambda: by_id(plant, PASSWORD)) == "ok")

    # ---- 6b. a CUT is not a refusal ---------------------------------------
    # 2026-11-04, reported against the live relay (still the old one): a
    # correct password said "the plant refused the password", and a saved
    # connection lost its key. Reproduced here the way it happened - a relay
    # that never frees a paired room, so the plant waiting again cuts the
    # pairing in the middle of the handshake.
    class _OldRelayRooms(dict):
        def __delitem__(self, key):
            pass
    R._rooms = _OldRelayRooms(R._rooms)
    as_engineer(ENG_A)
    reasons = [refused(lambda: by_id(plant)) for _ in range(3)]
    check("old relay: a trusted reconnect that is cut says 'cut', not 'not trusted'",
          set(reasons) == {"cut"}, reasons)
    check("  and the engineer KEEPS its key", bool(T.trust_token_for(plant)))
    as_engineer(ENG_D)
    reasons = [refused(lambda: by_id(plant, PASSWORD)) for _ in range(T.PW_FAIL_MAX + 1)]
    check("old relay: a correct password that is cut says 'cut', not 'refused'",
          set(reasons) == {"cut"}, reasons)
    R._rooms = dict(R._rooms)
    time.sleep(3.0)                      # the plant is waiting in its rooms again

    # Locally the plant re-dials so fast that the cut above lands BEFORE the
    # handshake. On the live relay it landed IN it (the plant logged the
    # handshake failing) - the branch that wiped the key and counted the
    # lock. So cut there on purpose: forward the plant's answer and its
    # public key (57 bytes), then close both ends mid-handshake.
    real_pump = R.pump

    def cutting_pump(src, dst, counter, limit=57):
        sent = 0
        try:
            while sent < limit:
                data = src.recv(65536)
                if not data:
                    break
                data = data[:limit - sent]
                dst.sendall(data)
                sent += len(data)
        except OSError:
            pass
        for sk in (src, dst):
            try:
                sk.close()
            except OSError:
                pass
    R.pump = cutting_pump
    as_engineer(ENG_A)
    reasons = [refused(lambda: by_id(plant)) for _ in range(3)]
    check("cut mid-handshake: a trusted reconnect says 'cut'", set(reasons) == {"cut"}, reasons)
    check("  and the engineer still KEEPS its key", bool(T.trust_token_for(plant)))
    as_engineer(ENG_D)
    reasons = [refused(lambda: by_id(plant, PASSWORD)) for _ in range(T.PW_FAIL_MAX + 1)]
    check("cut mid-handshake: a correct password says 'cut'", set(reasons) == {"cut"}, reasons)
    R.pump = real_pump
    time.sleep(3.0)
    # The plant is NOT restarted: its lock counter lives in memory, and a
    # restart would make the next check prove nothing.
    as_engineer(ENG_A)
    check("fixed relay: the kept key reconnects", refused(lambda: by_id(plant)) == "ok")
    as_engineer(ENG_D)
    check("  and the cut attempts were not counted as wrong passwords",
          refused(lambda: by_id(plant, PASSWORD)) == "ok")

    # ---- 7. wrong passwords lock password mode, not trusted engineers ------
    as_engineer(ENG_C)
    for _ in range(T.PW_FAIL_MAX):
        refused(lambda: by_id(plant, "guess-guess-guess"))
    check("after %d wrong passwords password access is locked" % T.PW_FAIL_MAX,
          refused(lambda: by_id(plant, PASSWORD)) == "locked")
    as_engineer(ENG_B)
    check("  while a trusted engineer still connects",
          refused(lambda: by_id(plant)) == "ok")

    # ---- 8. no password: new engineers need a code -----------------------
    plant_py("T.clear_access_password()")
    as_engineer(ENG_C)
    check("with the password removed, a new engineer is told to use a code",
          refused(lambda: by_id(plant, PASSWORD)) == "no_password")
    as_engineer(ENG_B)
    check("  and a trusted one still connects",
          refused(lambda: by_id(plant)) == "ok")

    # ---- 9. an older plant has no ID room ---------------------------------
    stop_plant()
    as_engineer(ENG_B)
    t0 = time.time()
    r = refused(lambda: by_id(plant))
    check("a plant that is not waiting by ID says so (older build / not running)",
          r == "not_waiting", r)
    check("  after the relay retry window, not forever", time.time() - t0 < 40,
          "%.0fs" % (time.time() - t0))

    # ---- 10. unattended keeps the plant up; the cap is per session --------
    s = T.Server(T.new_code(), ["127.0.0.0/8"], 0, 1, "127.0.0.1", firewall=False)
    s.deadline = time.time() - 1                    # the plant's own time is up
    sec = type("S", (), {})()
    sec.paired_at = time.time()
    s._unattended = lambda: True
    check("unattended: the session cap counts from its own pairing",
          s._session_deadline(sec) > time.time() + 50)
    s._unattended = lambda: False
    check("  attended: the plant's deadline applies, as before",
          s._session_deadline(sec) == s.deadline)

    print()
    print("  %d passed, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        stop_plant()
    sys.stdout.flush()                 # os._exit skips it, and so the summary
    os._exit(rc)
