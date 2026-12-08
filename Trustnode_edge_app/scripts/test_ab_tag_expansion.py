# -*- coding: utf-8 -*-
"""Allen-Bradley discovery offers every member the operator can tick.

2026-12-07, reported: "on the gateways when I search for tags it is still not
showing all the tags and groups when it is a UDT or array. I have UDTs like
trustnode.status, trustnode.result and others like trustnode_started[0],
trustnode_started[1], trustnode_started[2] - it should show individual tags
for selection."

Two gaps, both read off pycomm3 1.2.14's own source rather than guessed:

  * a MEMBER of a UDT carries "array": N, not "dimensions" (only a controller
    tag has those). The 2026-10-09 expansion read "dimensions" on members, so
    an array inside a UDT stayed one row;
  * members were added "only for a SCALAR struct", so an array of UDTs showed
    Tag[0], Tag[1], Tag[2] and nothing under them.

This runs the SHIPPING helpers and the SHIPPING candidate loop, lifted out of
the route, over a tag list in pycomm3's real shape. No PLC, no store.

    python scripts/test_ab_tag_expansion.py
"""
from __future__ import annotations

import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILS: list[str] = []


def check(name, ok, detail=""):
    print("  {0:60s}: {1}{2}".format(name, "PASS" if ok else "FAIL",
                                     (" - " + str(detail)[:150]) if (detail and not ok) else ""))
    if not ok:
        FAILS.append(name)


SRC = io.open(os.path.join(ROOT, "backend", "app", "routers", "plc.py"),
              encoding="utf-8", errors="replace").read().replace("\r\n", "\n")
start = SRC.index("                ARRAY_ELEMENT_CAP = 256")
end = SRC.index("                if not candidates:", start)
BLOCK = "\n".join(line[16:] if line.startswith(" " * 16) else line
                  for line in SRC[start:end].split("\n"))


def discover(tag_defs, max_tags=5000):
    ns: dict = {"tag_defs": tag_defs, "max_tags": max_tags}
    exec(compile(BLOCK, "plc_discovery_block", "exec"), ns)      # noqa: S102
    return ns["candidates"]


def atom(dtype, array=0):
    """A UDT member exactly as pycomm3 describes it."""
    return {"tag_type": "atomic", "data_type": dtype, "data_type_name": dtype,
            "array": array, "offset": 0}


def struct_member(name, internal, array=0):
    return {"tag_type": "struct", "data_type": {"name": name, "internal_tags": internal},
            "data_type_name": name, "array": array, "offset": 0}


STRING = {"LEN": atom("DINT"), "DATA": atom("SINT", 82)}
TN = {
    "status": atom("DINT"),
    "result": atom("REAL"),
    "name": struct_member("STRING", STRING),
    "steps": atom("DINT", 4),
    "ZZZZZZZZZZpad": atom("SINT"),
}


def controller_tag(name, dims=None, udt=None, dtype="DINT"):
    """A controller-scope tag exactly as pycomm3 describes it."""
    dims = list(dims or [])
    tag = {"tag_name": name, "dim": len(dims), "dimensions": (dims + [0, 0, 0])[:3]}
    if udt is not None:
        tag.update(tag_type="struct", data_type={"name": "TN_T", "internal_tags": udt},
                   data_type_name="TN_T")
    else:
        tag.update(tag_type="atomic", data_type=dtype, data_type_name=dtype)
    return tag


print("TrustNode - Allen-Bradley discovery: UDT members and arrays of UDTs")

print("\n[a single UDT: trustnode.status, trustnode.result]")
got = discover([controller_tag("trustnode", udt=TN)])
for want in ("trustnode", "trustnode.status", "trustnode.result", "trustnode.name"):
    check(want, want in got, got)
check("an array INSIDE the UDT offers its elements",
      all("trustnode.steps[%d]" % i in got for i in range(4)), got)
check("  and not the bare array name", "trustnode.steps" not in got)
check("a STRING member stays one row",
      not any(n.startswith("trustnode.name.") for n in got), got)
check("padding is not offered", not any("ZZZZ" in n.upper() for n in got))

print("\n[an array of UDTs: trustnode_started[0], [1], [2]]")
got = discover([controller_tag("trustnode_started", dims=[3], udt=TN)])
check("the whole array and each element are still offered",
      all(n in got for n in ("trustnode_started", "trustnode_started[0]",
                             "trustnode_started[1]", "trustnode_started[2]")), got)
for i in range(3):
    check("trustnode_started[%d].status and .result" % i,
          "trustnode_started[%d].status" % i in got
          and "trustnode_started[%d].result" % i in got, got)
check("  with the arrays inside each element", "trustnode_started[2].steps[3]" in got, got)
pos = [got.index(n) if n in got else -1 for n in (
    "trustnode_started[0].result", "trustnode_started[1].status", "trustnode_started[2].status")]
check("  in element order", -1 < pos[0] < pos[1] < pos[2], pos)
check("nothing is offered twice", len(got) == len(set(got)))

print("\n[an array of plain values: unchanged]")
got = discover([controller_tag("started", dims=[3], dtype="BOOL"),
                controller_tag("speed", dtype="REAL")])
check("started[0..2] and the scalar, nothing else",
      got == ["started[0]", "started[1]", "started[2]", "speed"], got)

print("\n[bounded]")
big = discover([controller_tag("big", dims=[200], udt=TN)])
members = [n for n in big if "]." in n]
check("a large array of UDTs is capped per tag", 0 < len(members) <= 512, len(members))
check("  and every element is still listed", "big[199]" in big)
capped = discover([controller_tag("big", dims=[200], udt=TN),
                   controller_tag("after", dtype="REAL")], max_tags=50)
check("the overall limit still holds", len(capped) <= 50, len(capped))

# 2026-12-08, reported: "multiple programs and routines that were available
# before are not shown any more". The members offered for every element of an
# array of UDTs were emitted tag by tag and spent the whole budget on the first
# controller tags; the program tags, listed after them, never appeared.
print("\n[a plant-sized controller: 40 UDT arrays [8] x 40 members, then 150 program tags]")
plant = [{"tag_name": "Ctrl%02d" % i, "tag_type": "struct", "dim": 1, "dimensions": [8, 0, 0],
          "data_type": {"name": "U", "internal_tags": {"M%02d" % m: atom("REAL") for m in range(40)}}}
         for i in range(40)]
plant += [{"tag_name": "Tag%02d" % j, "program_name": "Prog%d" % p, "tag_type": "atomic",
           "data_type": "DINT", "dim": 0, "dimensions": [0, 0, 0]} for p in range(3) for j in range(50)]
big = discover(plant, 5000)
check("every program tag is offered", sum(1 for n in big if n.startswith("Program:")) == 150,
      "%d of 150" % sum(1 for n in big if n.startswith("Program:")))
check("every controller tag is offered",
      all(("Ctrl%02d" % i) in big for i in range(40)))
check("  and their elements", all(("Ctrl%02d[7]" % i) in big for i in range(40)))
check("members fill the rest of the budget", len(big) == 5000 and any("]." in n for n in big), len(big))
check("the message says when the list stopped at the limit",
      "stopped at the limit of {max_tags}" in SRC)

print()
print("RESULT: {0}".format("PASS" if not FAILS else "FAIL - " + ", ".join(FAILS)))
sys.exit(0 if not FAILS else 2)
