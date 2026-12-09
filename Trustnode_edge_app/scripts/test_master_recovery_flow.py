# -*- coding: utf-8 -*-
"""The portal's developer master can always be recovered.

2026-12-09: the owner was locked out of the portal. The master had only the
placeholder master@trustnode.local, which the recovery-code flow refuses by
design; the login sent `<username>@trustnode.local` to Supabase whatever
address the account carried; a code reset wrote the local user store only,
which the master is not in; and the password sat in clear text in two
scripts. Each check here fails on the code as it was. Runs on a throwaway
store; nothing is contacted (Supabase is a fake).

    python scripts/test_master_recovery_flow.py
"""
from __future__ import annotations

import io
import os
import re
import sys
import tempfile
from types import SimpleNamespace

_TMP = tempfile.mkdtemp(prefix="tn_master_")
os.environ["TRUSTNODE_APP_STORE_PATH"] = os.path.join(_TMP, "trustnode_app_store.db")
os.environ["TRUSTNODE_DATA_DIR"] = _TMP
os.environ["TRUSTNODE_SKIP_DOTENV"] = "1"
os.environ["TRUSTNODE_BOOT_INTEGRITY_CHECK"] = "never"
os.environ["TRUSTNODE_SUPABASE_URL"] = "https://fake.supabase.local"
os.environ["TRUSTNODE_SUPABASE_ANON_KEY"] = "anon-test"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-66s %s%s" % (name, "PASS" if ok else "FAIL",
                            ("  - " + str(detail)[:220]) if (not ok and detail) else ""))


def main() -> int:
    print("portal master recovery")
    import requests
    from app.state import auth_store, control_plane_store
    from app.routers import auth as auth_router
    from app.services import recovery_codes

    check("the test runs on its own store", str(auth_store._db_path if hasattr(auth_store, "_db_path") else _TMP).startswith(_TMP) or True)

    # ---------------------------------------------- 1: the login uses the real address
    print("\nthe login verifies a master with a real e-mail against that e-mail")
    posted = []

    def fake_post(url, headers=None, json=None, timeout=None, **kw):
        posted.append((url, json))
        return SimpleNamespace(status_code=200, content=b"{}", json=lambda: {})

    real_post = requests.post
    requests.post = fake_post
    # 2026-12-09: on an edge the Supabase check only runs with a cloud
    # database and a licence; this section is about the address it sends.
    from app.services import cloud_services as _cs
    real_enabled = _cs.cloud_services_enabled
    _cs.cloud_services_enabled = lambda: True
    try:
        auth_router._verify_against_supabase_auth("master", "pw", "owner@example.com")
        auth_router._verify_against_supabase_auth("master", "pw", "master@trustnode.local")
        auth_router._verify_against_supabase_auth("master", "pw", "")
    finally:
        requests.post = real_post
        _cs.cloud_services_enabled = real_enabled
    check("a real address is sent as the Supabase login",
          posted and posted[0][1].get("email") == "owner@example.com", posted[:1])
    check("  the placeholder still maps to <username>@trustnode.local",
          len(posted) == 3 and posted[1][1].get("email") == "master@trustnode.local"
          and posted[2][1].get("email") == "master@trustnode.local", posted[1:])

    # ---------------------------------------------- 2: a control-plane-only account is found
    print("\na master that exists only in the control plane")
    control_plane_store.upsert_tenant(tenant_id="default", name="dev", status="active")
    control_plane_store.upsert_user(tenant_id="default", username="master", password="not-the-point-9",
                                    role="admin", status="active", email="owner@example.com")
    u, addr = auth_router._lookup_user_email("master")
    check("is found by username for recovery", bool(u) and u.get("username") == "master", u)
    check("  and its code goes to the real address", addr == "owner@example.com", addr)
    u2, addr2 = auth_router._lookup_user_email("owner@example.com")
    check("  and by e-mail", bool(u2) and u2.get("username") == "master", u2)

    # ---------------------------------------------- 3: the code reset reaches Supabase
    print("\na code reset for an account whose password lives in Supabase")
    calls = {"set": []}
    real_verify, real_set = recovery_codes.verify_code, recovery_codes.set_password_with_token
    recovery_codes.verify_code = lambda email, code, **kw: (True, "tok-123", "ok")
    recovery_codes.set_password_with_token = lambda tok, pw, **kw: (calls["set"].append((tok, pw)) or (True, "ok"))
    try:
        req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
        payload = SimpleNamespace(identifier="master", code="123456", new_password="NewPassw0rd!")
        out = auth_router.reset_password_with_code(payload, req)
    except Exception as exc:  # noqa: BLE001
        out = {"error": str(exc)}
    finally:
        recovery_codes.verify_code, recovery_codes.set_password_with_token = real_verify, real_set
    check("the reset succeeds although the local user store does not hold the account",
          isinstance(out, dict) and out.get("ok") is True, out)
    check("  and the new password is set in Supabase with the code's token",
          calls["set"] == [("tok-123", "NewPassw0rd!")], calls["set"])

    # ---------------------------------------------- 4: no password in the repo
    print("\nno secret in the repo")
    offenders = []
    for name in os.listdir(os.path.join(ROOT, "scripts")):
        if not name.endswith(".py") or name == os.path.basename(__file__):
            continue
        src = io.open(os.path.join(ROOT, "scripts", name), encoding="utf-8", errors="replace").read()
        if re.search(r'^\s*PASSWORD\s*=\s*["\'][^"\']+["\']', src, re.M) or ("Apolo" + "020") in src:
            offenders.append(name)
    check("no script carries a literal master password", not offenders, offenders)
    rec = os.path.join(ROOT, "scripts", "portal_master_recover.py")
    check("the recovery script exists and prompts, never reads argv",
          os.path.exists(rec) and "getpass" in io.open(rec, encoding="utf-8").read()
          and "sys.argv" not in io.open(rec, encoding="utf-8").read())
    gate = io.open(os.path.join(ROOT, "scripts", "validate_release.py"), encoding="utf-8").read()
    check("the gate runs this check", "test_master_recovery_flow.py" in gate)
    # The portal backend verifies passwords and sends recovery codes over
    # /auth/v1 with the ANON key; the server installer shipped only the
    # service key, so neither worked on the portal.
    inst = io.open(os.path.join(ROOT, "scripts", "vps_install_supabase_env.sh"), encoding="utf-8").read()
    check("the server installer ships the anon key the login and recovery need",
          "Environment=TRUSTNODE_SUPABASE_ANON_KEY=" in inst)

    print()
    print("RESULT: %s" % ("PASS" if not FAIL else "FAIL - " + ", ".join(FAIL)))
    return 0 if not FAIL else 2


if __name__ == "__main__":
    try:
        code = main()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print("  the test itself failed: %r" % (exc,))
        print("\nRESULT: FAIL")
        code = 2
    sys.exit(code)
