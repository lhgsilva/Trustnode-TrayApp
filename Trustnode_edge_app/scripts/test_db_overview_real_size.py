# -*- coding: utf-8 -*-
"""The Database Overview reports what the local databases really take.

2026-12-07, reported: "the database overview page is not showing the real
size of the local databases". The inspector measured the main store file
alone. On a dev install it showed 836 MB while the folder held 3,130 MB:
the collection telemetry file and both write-ahead logs were not counted.

Runs on a throwaway store - never the live workspace.

    python scripts/test_db_overview_real_size.py
"""
from __future__ import annotations

import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="tn_dbsize_")
os.environ["TRUSTNODE_APP_STORE_PATH"] = os.path.join(_TMP, "trustnode_app_store.db")
os.environ["TRUSTNODE_DATA_DIR"] = _TMP
os.environ["TRUSTNODE_SKIP_DOTENV"] = "1"
os.environ["TRUSTNODE_BOOT_INTEGRITY_CHECK"] = "never"

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-62s %s%s" % (name, "PASS" if ok else "FAIL",
                            ("  - " + str(detail)) if detail else ""))


def main() -> int:
    print("database overview: the size is every local database file")
    from app.state import app_store

    store = app_store._db_path                                    # noqa: SLF001
    check("the test runs on its own store, not the live one",
          os.path.abspath(store).startswith(os.path.abspath(_TMP)), store)
    if not os.path.abspath(store).startswith(os.path.abspath(_TMP)):
        return 1

    # A telemetry file and its WAL of a known size, beside the store - what a
    # collecting edge has. The contents do not matter to a size.
    tele = os.path.join(os.path.dirname(store), "trustnode_telemetry.db")
    with open(tele, "wb") as fh:
        fh.write(b"\0" * 3_000_000)
    with open(tele + "-wal", "wb") as fh:
        fh.write(b"\0" * 700_000)

    snap = app_store.get_inspector_snapshot()
    files = {os.path.basename(f["path"]): int(f["size_bytes"]) for f in snap.get("db_files") or []}
    on_disk = sum(os.path.getsize(os.path.join(os.path.dirname(store), n))
                  for n in os.listdir(os.path.dirname(store))
                  if n.startswith(("trustnode_app_store.db", "trustnode_telemetry.db", "trustnode_config.db")))
    main_file = os.path.getsize(store)

    check("the telemetry file is counted",
          files.get("trustnode_telemetry.db") == 3_000_000, files)
    check("its write-ahead log is counted",
          files.get("trustnode_telemetry.db-wal") == 700_000, files)
    check("the store file is listed", files.get("trustnode_app_store.db") == main_file, files)
    check("the size shown is the sum of the files listed",
          int(snap["db_size_bytes"]) == sum(files.values()),
          "%s vs %s" % (snap["db_size_bytes"], sum(files.values())))
    check("  and that is what is on the disk",
          abs(int(snap["db_size_bytes"]) - on_disk) <= 65536,       # a WAL can grow between the two looks
          "%s shown, %s on disk" % (snap["db_size_bytes"], on_disk))
    check("  not the first file alone",
          int(snap["db_size_bytes"]) >= main_file + 3_700_000,
          "%s shown, main file %s" % (snap["db_size_bytes"], main_file))
    check("the main file's own size is still reported",
          int(snap.get("db_main_size_bytes") or 0) == main_file)
    check("a file that is not there is left out, not listed as 0",
          "trustnode_telemetry.db-shm" not in files, files)

    page = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                             "frontend", "src", "App.jsx"), encoding="utf-8").read()
    check("the page lists the files", "databaseInspector.db_files.map(" in page)

    print()
    print("  %d passed, %d failed" % (len(PASS), len(FAIL)))
    for f in FAIL:
        print("    FAILED: %s" % f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
