# -*- coding: utf-8 -*-
"""The direct route: same network as the plant, no relay in the middle.

2026-12-06, asked for: "sometimes the computer that I am connecting [to] ...
is connected to the same WiFi that I am connected ... would not be better to
... make the connection faster to download the software to the plc like point
to point ... identify if there [is] a faster route ... toggle auto ... Has to
be smart to identify when this is possible or not."

Pairing still goes through the relay. Once paired, the plant hands over a
one-time key, the engineer tries the plant's own address, and the session
moves only if that connection opens, is faster, and proves it is this plant.

What this pins:

  * on the same network the session moves to the direct route and keeps
    working - and the relay session being dropped does not read as a lost link,
  * the session's identity carries over (no second code burnt, same time cap),
  * the plant's listener accepts ONLY a key it handed to the live session:
    garbage, an unknown key and a key from a replaced session are refused,
  * every "not possible" case stays on the relay, working, and says why:
    nobody answers (client isolation / another site), something else holds
    the address, the address answers but is not this plant, the plant is an
    older build, the plant has it switched off, the local network is slower,
  * "Always relay" never tries,
  * a direct route that pairs and then fails comes back through the relay,
  * which plant addresses count as reachable (pure function).

Loopback stands in for the shared network; the candidate list and the relay's
cost are fixed by the test so the outcome does not depend on this machine.

    python prototypes/tnlink/test_direct_route.py

TNLINK_TEST_DIR points the import at another copy of the module (used to
prove each guard fails when its bug is put back).
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
if os.environ.get("TNLINK_TEST_DIR"):
    sys.path.insert(0, os.environ["TNLINK_TEST_DIR"])
_TMP = tempfile.mkdtemp(prefix="tnlink_dr_")
os.environ["APPDATA"] = _TMP

import tnlink as T                                              # noqa: E402
import tnlink_relay as R                                        # noqa: E402

PASS, FAIL = [], []
RELAY_PORT = 51990
RELAY = "127.0.0.1:%d" % RELAY_PORT
_next_port = [52001]


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-68s %s%s" % (name, "PASS" if ok else "FAIL",
                            ("  - " + str(detail)[:160]) if (not ok and detail) else ""))


class Eng(T.Client):
    """An engineer on 'the same network' (loopback), relay cost fixed."""
    hosts = ["127.0.0.1"]
    relay_cost = 40.0          # ms; None = whatever is measured
    drop_offer = False         # behave as if the plant were an older build
    never = False              # do not attempt at all (keeps the key unused)
    asked = 0

    def detect_same_lan(self):
        self.same_lan = ["127.0.0.0/8"]
        return self.same_lan

    def _direct_hosts(self):
        self.asked += 1
        return list(self.hosts)

    def measure_link(self, samples=3):
        ms = super().measure_link(samples)
        if self.route != "direct" and self.relay_cost is not None:
            self.link_ms = self.relay_cost
        return self.link_ms

    def _try_direct(self):
        if self.never:
            self.route = "relay"
            return
        if self.drop_offer:
            self.info.pop("direct", None)
        return super()._try_direct()


def plant(cls=T.Server):
    port = _next_port[0]
    _next_port[0] += 1
    code = T.new_code()
    srv = cls(code, ["127.0.0.0/8"], port, 0, "127.0.0.1",
              firewall=False, relay=RELAY)
    threading.Thread(target=srv.serve, daemon=True).start()
    end = time.time() + 5
    while time.time() < end and srv._direct is None and not srv._direct_why:
        time.sleep(0.05)
    time.sleep(0.6)                    # let it reach the relay
    return srv, code, port


def engineer(code, **kw):
    c = Eng("", T.DEFAULT_PORT, code)
    c.__init_relay__(RELAY)
    for k, v in kw.items():
        setattr(c, k, v)
    c.connect()
    return c


def works(c) -> bool:
    try:
        c.sec.send(T.pack_ctrl({"op": "hello"}))
        return c._await("hello", 5) is not None
    except Exception:
        return False


def raw_direct(port, key_hex, host="127.0.0.1"):
    key = bytes.fromhex(key_hex)
    s = socket.create_connection((host, port), 3)
    s.settimeout(4)
    s.sendall(T.DIRECT_MAGIC + T._direct_key_id(key))
    return T._handshake_key(s, key, is_server=False)


def refused(fn) -> bool:
    try:
        fn()
        return False
    except Exception:
        return True


def main() -> int:
    print("LS-Link: the direct route")
    rs = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    rs.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    rs.bind(("127.0.0.1", RELAY_PORT))
    rs.listen(64)

    def relay_accept():
        while True:
            try:
                c, a = rs.accept()
            except OSError:
                return
            threading.Thread(target=R.handle, args=(c, a), daemon=True).start()
    threading.Thread(target=relay_accept, daemon=True).start()

    # ---- 1. same network: the session moves, and keeps working -----------
    print("\n[1. on the plant's network the session leaves the relay]")
    srv, code, port = plant()
    check("the plant listens on its own network in relay mode", srv._direct is not None,
          srv._direct_why)
    c = engineer(code)
    check("the engineer is on the direct route", c.route == "direct", c.route_note)
    check("  the plant's live session is the direct one",
          getattr(srv.sec, "route", "") == "direct")
    time.sleep(1.0)
    check("  the dropped relay session is not a lost link", c.alive is True)
    check("  the session answers", works(c))
    check("  the relay's cost is kept for comparison", c.relay_ms == 40.0, c.relay_ms)
    check("  the direct exchange is faster than it", 0 < c.link_ms < c.relay_ms, c.link_ms)
    check("  the note states both numbers", "instead of 40" in c.route_note, c.route_note)
    check("  no second code was burnt by the move",
          srv.code == c.info.get("next_code"), (srv.code, c.info.get("next_code")))
    check("  the plant knows who is connected",
          (srv.peer or {}).get("unit") == T.unit_id().upper(), srv.peer)
    used_key = (c.info.get("direct") or {}).get("key") or ""
    live = srv.sec
    check("  a hello on the direct session offers no new key",
          (lambda: (c.sec.send(T.pack_ctrl({"op": "hello"})),
                    c._await("hello", 5) or {})[1].get("direct") == {"on": True})())

    # ---- 2. the listener takes nothing but its own key --------------------
    print("\n[2. the plant's listener accepts only a key it handed out]")
    check("a used key is refused", refused(lambda: raw_direct(port, used_key)))
    check("an unknown key is refused",
          refused(lambda: raw_direct(port, os.urandom(32).hex())))

    def garbage():
        s = socket.create_connection(("127.0.0.1", port), 3)
        s.settimeout(4)
        s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        if s.recv(64) == b"":
            raise ConnectionError("closed")
    check("something that is not LS-Link is refused", refused(garbage))
    check("  the engineer's session was not disturbed",
          srv.sec is live and works(c))

    # ---- 3. the key belongs to ONE live session ---------------------------
    print("\n[3. a key dies with the session it was handed to]")
    srv3, code3, port3 = plant()
    a = engineer(code3, never=True)
    key_a = (a.info.get("direct") or {}).get("key") or ""
    check("an engineer who stays on the relay still holds a key", len(key_a) == 64)
    b = engineer(str(a.info.get("next_code")), never=True)
    key_b = (b.info.get("direct") or {}).get("key") or ""
    time.sleep(0.5)
    check("a newer pairing replaced that session", works(b) and key_b != key_a)
    check("the replaced session's key is refused",
          refused(lambda: raw_direct(port3, key_a)))
    check("  and the live session is still the newer one, on the relay",
          getattr(srv3.sec, "route", "") != "direct" and works(b))
    ok = False
    try:
        sec = raw_direct(port3, key_b)
        time.sleep(0.4)
        ok = getattr(srv3.sec, "route", "") == "direct"
        sec.close()
    except Exception as exc:
        ok = False
        print("    (%s)" % exc)
    check("the live session's own key IS accepted (the refusals mean something)", ok)

    # ---- 4. not possible: stay on the relay and say why -------------------
    print("\n[4. when it is not possible the relay carries on, with the reason]")
    srv4, code4, port4 = plant()
    t0 = time.time()
    c4 = engineer(code4, hosts=["10.255.255.1"])
    took = time.time() - t0
    check("nobody answers: stays on the relay", c4.route == "relay" and works(c4))
    check("  says it did not answer", "did not answer" in c4.route_note, c4.route_note)
    check("  and the attempt cost about DIRECT_CONNECT_S, not a hang", took < 8, took)
    nxt = str(c4.info.get("next_code"))

    c5 = engineer(nxt, hosts=["127.0.0.2"])
    check("nothing listens at that address: stays on the relay",
          c5.route == "relay" and works(c5))
    check("  says so", "did not answer" in c5.route_note
          or "could not be reached" in c5.route_note, c5.route_note)
    nxt = str(c5.info.get("next_code"))

    # Something else listening at "the plant's address" on the same port.
    other = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    other.bind(("127.0.0.3", port4))
    other.listen(4)

    def other_accept():
        while True:
            try:
                k, _ = other.accept()
            except OSError:
                return
            try:
                k.settimeout(3)
                k.recv(64)
                k.sendall(b"\x00" * 200)
            except OSError:
                pass
            finally:
                k.close()
    threading.Thread(target=other_accept, daemon=True).start()
    c6 = engineer(nxt, hosts=["127.0.0.3"])
    check("another machine answers there: stays on the relay",
          c6.route == "relay" and c6.alive and works(c6), c6.route_note)
    check("  says it could not prove it is this plant",
          "could not prove" in c6.route_note, c6.route_note)
    check("  the plant's session is still the relay one",
          getattr(srv4.sec, "route", "") != "direct")
    nxt = str(c6.info.get("next_code"))
    other.close()

    c7 = engineer(nxt, drop_offer=True)
    check("an older plant build: stays on the relay", c7.route == "relay" and works(c7))
    check("  says the plant is older", "older LS-Link" in c7.route_note, c7.route_note)
    nxt = str(c7.info.get("next_code"))

    c8 = engineer(nxt, relay_cost=0.01)
    check("the local network is not faster: stays on the relay",
          c8.route == "relay" and works(c8))
    check("  says so with both numbers", "no faster than the relay" in c8.route_note,
          c8.route_note)
    nxt = str(c8.info.get("next_code"))

    # ---- 5. the setting ----------------------------------------------------
    print("\n[5. Route: Auto / Always relay]")
    check("the default is auto", T.route_setting() == T.ROUTE_AUTO)
    check("a value that is neither is refused", T.set_route("fastest") is False
          and T.route_setting() == T.ROUTE_AUTO)
    check("'relay' is saved", T.set_route("relay") is True
          and T.route_setting() == T.ROUTE_RELAY)
    c9 = engineer(nxt)
    check("Always relay: stays on the relay", c9.route == "relay" and works(c9))
    check("  without trying anything", c9.asked == 0, c9.asked)
    check("  and says it is the setting", "always use the relay" in c9.route_note,
          c9.route_note)
    srv_off, code_off, _ = plant()          # a plant started under 'relay'
    check("a plant set to Always relay does not listen", srv_off._direct is None)
    T.set_route("auto")
    c10 = engineer(code_off)
    check("  an engineer on Auto stays on the relay with it",
          c10.route == "relay" and works(c10))
    check("  and is told the plant has it switched off",
          "switched off at the plant" in c10.route_note, c10.route_note)

    # ---- 6. direct pairs, then fails ---------------------------------------
    print("\n[6. a direct route that pairs and then fails comes back by the relay]")

    class Flaky(T.Server):
        def _run_session(self, sec, who):
            if getattr(sec, "route", "") == "direct":
                self._adopt_session(sec, who)      # the relay session is dropped
                self._release_session(sec)         # ...and the direct one dies
                return
            return super()._run_session(sec, who)
    srv11, code11, _ = plant(Flaky)
    c11 = engineer(code11)
    check("the engineer is connected, through the relay",
          c11.route == "relay" and c11.alive and works(c11), c11.route_note)
    check("  and says the direct route failed", "tried and failed" in c11.route_note,
          c11.route_note)

    # ---- 7. which plant addresses count ------------------------------------
    print("\n[7. which of the plant's addresses this PC can reach]")
    wifi = {"ip": "192.168.1.50", "cidr": "192.168.1.0/24", "kind": "lan", "gateway": "192.168.1.1"}
    plc = {"ip": "10.10.0.5", "cidr": "10.10.0.0/24", "kind": "lan", "gateway": ""}
    vpn = {"ip": "192.168.1.77", "cidr": "192.168.1.0/24", "kind": "vpn"}
    dc = T.direct_candidates
    check("the plant's address on the shared Wi-Fi is a candidate",
          dc([plc, wifi], ["192.168.1.0/24"], ["192.168.1.23"]) == ["192.168.1.50"])
    check("its PLC network, which this PC is not on, is not",
          dc([plc], ["192.168.1.0/24"], ["192.168.1.23"]) == [])
    check("an address this PC itself holds is not (another site, same range)",
          dc([wifi], ["192.168.1.0/24"], ["192.168.1.50"]) == [])
    check("a VPN or virtual adapter at the plant is not",
          dc([vpn], ["192.168.1.0/24"], ["192.168.1.23"]) == [])
    check("the card with a gateway is tried first",
          dc([dict(plc, ip="192.168.1.9"), wifi], ["192.168.1.0/24"], [])
          == ["192.168.1.50", "192.168.1.9"])
    check("nothing shared, nothing to try",
          dc([wifi, plc], ["172.16.0.0/16"], ["172.16.0.4"]) == [])
    check("bad rows are skipped, not fatal",
          dc([None, {"ip": "x"}, wifi], ["bad", "192.168.1.0/24"], []) == ["192.168.1.50"])

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    for name in FAIL:
        print("  FAILED: " + name)
    print("RESULT: " + ("PASS" if not FAIL else "FAIL"))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
