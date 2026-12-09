# -*- coding: utf-8 -*-
"""Recover the developer master login of the portal and the cloud Lite.

Run this ON the portal server (the VPS), from the backend's own checkout, as
the service's user so it sees the same TRUSTNODE_* environment and data dir:

    cd /opt/trustnode-edge/app/Trustnode_edge_app/backend
    sudo -u trustnode -E python3 ../scripts/portal_master_recover.py

It asks for the master's REAL e-mail and a new password at the prompt (never
on the command line, never in a file) and then makes every link of the
chain true, in this order:

    cp_tenants  default            the developer tenant (_is_global_admin
                                   needs role=admin AND tenant_id=default)
    cp_users    master @ default   role admin, status active, the real e-mail
    Supabase Auth user             the same e-mail, confirmed, unbanned, the
                                   new password (the portal and the cloud
                                   Lite sign in against this)
    lite_profiles                  so the cloud Lite resolves the tenant
    lockout                        cleared for `master`

2026-12-09: the master had only the placeholder master@trustnode.local, which
"Forgot password?" refuses by design, and its password lived in two scripts
in the repo. With a real address the recovery-code flow reaches the owner;
this script is the path that works even without e-mail.
"""
from __future__ import annotations

import getpass
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "backend"))

USERNAME = "master"
TENANT = "default"
ROLE = "admin"
PLACEHOLDER = f"{USERNAME}@trustnode.local"
ADMIN_MODULES = ["dashboard", "historian", "reporting", "alarms", "interface", "tags",
                 "gateway_configuration", "gateway_runtime_control", "database",
                 "users_and_access_control"]


def _admin_headers(key: str) -> dict:
    return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _find_auth_user(url: str, key: str, email: str) -> dict | None:
    import requests
    r = requests.get(f"{url}/auth/v1/admin/users", headers=_admin_headers(key),
                     params={"page": 1, "per_page": 200}, timeout=15)
    r.raise_for_status()
    body = r.json() if r.content else {}
    users = body.get("users") if isinstance(body, dict) else body
    for u in users or []:
        if str(u.get("email") or "").strip().lower() == email.strip().lower():
            return u
    return None


def main() -> int:
    url = (os.environ.get("TRUSTNODE_SUPABASE_URL") or "").strip().rstrip("/")
    key = (os.environ.get("TRUSTNODE_SUPABASE_SERVICE_KEY") or "").strip()
    if not url or not key:
        print("TRUSTNODE_SUPABASE_URL and TRUSTNODE_SUPABASE_SERVICE_KEY must be in the environment "
              "(run with the service's environment, e.g. sudo -E as the service user).")
        return 2
    import requests

    # 2026-12-09, owner: the login name is a username or a login e-mail; the
    # RECOVERY e-mail is a separate field and is what Supabase Auth holds.
    login_name = (input(f"Master's login name [{USERNAME}]: ").strip() or USERNAME)
    email = input("Master's recovery e-mail (where codes and resets go): ").strip()
    if "@" not in email or email.lower().endswith("@trustnode.local"):
        print("a real, deliverable address is required")
        return 2
    pw1 = getpass.getpass("New master password (min 8): ")
    pw2 = getpass.getpass("Repeat: ")
    if pw1 != pw2 or len(pw1) < 8:
        print("passwords differ or too short")
        return 2

    # The store the PORTAL reads - cloud when the control-plane target says
    # so. 2026-12-09, measured: ControlPlaneStore() here wrote a local SQLite
    # file the portal never looks at, and the login stayed 401.
    from app.state import control_plane_store as store
    from app.services.auth_store import AuthStore
    print("control plane:", type(store).__name__)

    # 1. the developer tenant
    store.upsert_tenant(tenant_id=TENANT, name="TrustNode developers", status="active")
    print(f"cp_tenants: {TENANT} ok")

    # 2. the control-plane row (role, tenant, e-mail; the hash here lets the
    #    local path verify too, so the account is never blank-hashed)
    row = store.upsert_user(tenant_id=TENANT, customer_id="", username=login_name, password=pw1,
                            role=ROLE, status="active", email="", mfa_enabled=False,
                            modules=ADMIN_MODULES, permissions={"__all__": True},
                            recovery_email=email)
    print("cp_users:", json.dumps({k: row.get(k) for k in ("tenant_id", "username", "role", "status", "email", "recovery_email")}))

    # 3. Supabase Auth: the user under the real e-mail, or the placeholder
    #    renamed to it; confirmed, unbanned, new password
    user = _find_auth_user(url, key, email) or _find_auth_user(url, key, PLACEHOLDER)
    meta = {"username": login_name, "role": ROLE, "tenant_id": TENANT}
    if user:
        r = requests.put(f"{url}/auth/v1/admin/users/{user['id']}", headers=_admin_headers(key),
                         json={"email": email, "password": pw1, "email_confirm": True,
                               "ban_duration": "none", "user_metadata": meta}, timeout=15)
        print(f"supabase auth: updated {user.get('email')} -> {email}: HTTP {r.status_code}")
    else:
        r = requests.post(f"{url}/auth/v1/admin/users", headers=_admin_headers(key),
                          json={"email": email, "password": pw1, "email_confirm": True,
                                "user_metadata": meta}, timeout=15)
        print(f"supabase auth: created {email}: HTTP {r.status_code}")
    if r.status_code not in (200, 201):
        print("  ", (r.text or "")[:300])
        return 1
    user_id = str((r.json() or {}).get("id") or (user or {}).get("id") or "")

    # 4. the Lite profile the cloud RLS consults
    try:
        from app.services import lite_user_mirror as lum
        ok = lum._upsert_lite_profile(user_id=user_id, tenant_id=TENANT, username=login_name,
                                      email=email, role=ROLE)
        if not ok:
            # The portal host has no customer data database target, so the
            # engine path has nothing to open. The same row over PostgREST
            # with the service key (bypasses RLS) does the job.
            r2 = requests.post(f"{url}/rest/v1/lite_profiles?on_conflict=user_id",
                               headers={**_admin_headers(key), "Prefer": "resolution=merge-duplicates,return=minimal"},
                               json={"user_id": user_id, "tenant_id": TENANT, "username": login_name,
                                     "email": email, "role": ROLE}, timeout=15)
            ok = r2.status_code in (200, 201, 204)
            if not ok:
                print("   rest:", r2.status_code, (r2.text or "")[:200])
        print("lite_profiles:", "ok" if ok else "FAILED")
    except Exception as exc:  # noqa: BLE001
        print("lite_profiles: FAILED", exc)

    # 5. the lockout
    try:
        AuthStore().clear_failed_attempts(login_name)
        print("lockout: cleared")
    except Exception as exc:  # noqa: BLE001
        print("lockout: could not clear:", exc)

    print(f"\nSign in: portal with username `{USERNAME}`, cloud Lite with `{email}`. "
          f"'Forgot password?' now reaches {email}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
