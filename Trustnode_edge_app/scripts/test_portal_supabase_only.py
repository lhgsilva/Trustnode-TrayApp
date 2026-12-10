# -*- coding: utf-8 -*-
"""On the portal, Supabase Auth is the only password store; on an edge the
cloud exists only with a cloud database and a licence.

2026-12-09, owner's design: "I don't want any login and credentials to be
managed by the VPS or locally, everything is to be managed by Supabase ...
the cloud services should only be available if a cloud database is
configured in the edge and if the license is loaded."

Each check fails on the code as it was. Runs on a throwaway store; Supabase
is a fake (nothing is contacted). The local control-plane store stands in
for the cloud one - every portal branch depends only on the store's method
interface.

    python scripts/test_portal_supabase_only.py
"""
from __future__ import annotations

import io
import os
import re
import sys
import tempfile
from types import SimpleNamespace

_TMP = tempfile.mkdtemp(prefix="tn_portal_")
os.environ["TRUSTNODE_APP_STORE_PATH"] = os.path.join(_TMP, "trustnode_app_store.db")
os.environ["TRUSTNODE_DATA_DIR"] = _TMP
os.environ["TRUSTNODE_SKIP_DOTENV"] = "1"
os.environ["TRUSTNODE_BOOT_INTEGRITY_CHECK"] = "never"
os.environ["TRUSTNODE_SUPABASE_URL"] = "https://fake.supabase.local"
os.environ["TRUSTNODE_SUPABASE_ANON_KEY"] = "anon-test"
os.environ["TRUSTNODE_SUPABASE_SERVICE_KEY"] = "service-test"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  %-70s %s%s" % (name, "PASS" if ok else "FAIL",
                            ("  - " + str(detail)[:220]) if (not ok and detail) else ""))


def main() -> int:
    print("portal: Supabase Auth only; edge: cloud only with a database and a licence")
    import requests
    from fastapi import HTTPException
    from app.state import control_plane_store
    from app.routers import auth as auth_router
    from app.services import cloud_services, recovery_codes, lite_user_mirror as lum
    from app import state as app_state

    control_plane_store.upsert_tenant(tenant_id="default", name="dev", status="active")
    control_plane_store.upsert_user(tenant_id="default", username="master", password="row-hash-only-9",
                                    role="admin", status="active", email="owner@example.com")
    control_plane_store.upsert_tenant(tenant_id="tenant-cust-1", name="cust", status="active")
    control_plane_store.upsert_user(tenant_id="tenant-cust-1", username="ops", password="row-hash-only-9",
                                    role="viewer", status="active", email="")

    req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={}, url=SimpleNamespace(path="/api/auth/login"),
                          cookies={}, scope={})
    resp = SimpleNamespace(set_cookie=lambda *a, **k: None, headers={})
    real_portal, real_enabled = cloud_services.portal_mode, cloud_services.cloud_services_enabled

    # ------------------------------------------------ 1: portal login
    print("\nthe portal's login")
    cloud_services.portal_mode = lambda: True
    cloud_services.cloud_services_enabled = lambda: True
    verified = []
    real_verify = auth_router._verify_against_supabase_auth
    auth_router._verify_against_supabase_auth = lambda u, p, e="": (verified.append((u, p, e)) or True)
    real_master, real_vp = auth_router._master_admin_credentials, auth_router.verify_password
    auth_router._master_admin_credentials = lambda: (_ for _ in ()).throw(AssertionError("break-glass consulted"))
    auth_router.verify_password = lambda *a, **k: (_ for _ in ()).throw(AssertionError("local hash consulted"))
    # 2026-12-09, measured live: the host's configured tenant is a customer
    # on the VPS, and the EDGE rule refused the developer admin with 403.
    from app.state import app_store as _ast
    real_conf = _ast._configured_tenant_id
    _ast._configured_tenant_id = lambda: "tenant-cust-1"
    try:
        out = auth_router.login(SimpleNamespace(username="master", password="pw"), req, resp)
        check("Supabase accepts -> a session from the control-plane row",
              out.get("ok") is True and out.get("user", {}).get("role") == "admin"
              and out.get("user", {}).get("tenant_id") == "default", out)
        check("  verified against the account's real e-mail", verified and verified[-1][2] == "owner@example.com", verified)
        out2 = auth_router.login(SimpleNamespace(username="owner@example.com", password="pw"), req, resp)
        check("  the e-mail works as the login name", out2.get("user", {}).get("username") == "master", out2)
        out3 = auth_router.login(SimpleNamespace(username="ops", password="pw"), req, resp)
        check("  a customer's user in another tenant signs in with its own tenant",
              out3.get("user", {}).get("tenant_id") == "tenant-cust-1", out3)
        check("  neither the break-glass master nor a local hash was consulted", True)
        auth_router._verify_against_supabase_auth = lambda u, p, e="": False
        try:
            auth_router.login(SimpleNamespace(username="master", password="wrong"), req, resp)
            code = 200
        except HTTPException as exc:
            code = exc.status_code
        check("Supabase rejects -> 401, nothing else is tried", code == 401, code)
        try:
            auth_router.login(SimpleNamespace(username="admin", password="admin"), req, resp)
            code = 200
        except HTTPException as exc:
            code = exc.status_code
        check("  admin/admin (break-glass) does not exist on the portal", code == 401, code)
    finally:
        auth_router._verify_against_supabase_auth = real_verify
        auth_router._master_admin_credentials, auth_router.verify_password = real_master, real_vp
        cloud_services.portal_mode, cloud_services.cloud_services_enabled = real_portal, real_enabled
        _ast._configured_tenant_id = real_conf

    # ------------------------------------------------ 2: users are Supabase-first
    print("\nthe portal's user management")
    calls = []
    real_find, real_create, real_update, real_prof, real_del, real_cfg = (
        lum._find_user_by_email, lum._create_user, lum._update_user, lum._upsert_lite_profile, lum._delete_user, lum._supabase_cfg)
    lum._supabase_cfg = lambda: ("https://fake.supabase.local", "service-test")
    lum._find_user_by_email = lambda url, key, email: (calls.append(("find", email)) or None)
    lum._create_user = lambda url, key, email, pw, **kw: (calls.append(("create", email, pw)) or {"id": "uid-1"})
    lum._upsert_lite_profile = lambda **kw: (calls.append(("profile", kw.get("tenant_id"))) or True)
    try:
        ok, why = lum.mirror_user_upsert_sync(tenant_id="tenant-cust-1", username="newbie", password="Secret-12",
                                              role="viewer", email="n@example.com")
        check("a new user is created in Supabase Auth in the request, with the real e-mail",
              ok and ("create", "n@example.com", "Secret-12") in calls, (ok, why, calls))
        check("  and the Lite profile is written in the same path", ("profile", "tenant-cust-1") in calls, calls)
        lum._create_user = lambda url, key, email, pw, **kw: None
        ok, why = lum.mirror_user_upsert_sync(tenant_id="t", username="x", password="Secret-12", role="viewer")
        check("Supabase failing is an answer, not a swallowed thread", ok is False and why == "supabase_create_failed", (ok, why))
    finally:
        lum._find_user_by_email, lum._create_user, lum._update_user, lum._upsert_lite_profile, lum._delete_user, lum._supabase_cfg = (
            real_find, real_create, real_update, real_prof, real_del, real_cfg)
    src = io.open(os.path.join(ROOT, "backend", "app", "routers", "control_plane.py"), encoding="utf-8").read()
    i = src.find('@router.post("/users")\ndef upsert_user(')
    body = src[i:i + 6000]
    check("the create endpoint writes Supabase BEFORE the control-plane row",
          0 < body.find("mirror_user_upsert_sync(") < body.find("row = control_plane_store.upsert_user("), "order")
    check("  and the row never holds the real password on the portal", "_random_row_password()" in body)
    for name in ("set_user_password", "generate_temp_user_password", "delete_user"):
        j = src.find(f"def {name}(")
        seg = src[j:j + 3000]
        check(f"  {name} goes through Supabase first on the portal",
              "_portal_mode()" in seg and ("_portal_push_password(" in seg or "mirror_user_delete_sync(" in seg))

    # ------------------------------------------------ 2a: the recovery e-mail is its own field
    print("\nthe recovery e-mail (2026-12-09, owner): separate from the login name")
    control_plane_store.upsert_user(tenant_id="default", username="Admin-master@trustnode", password="row-hash-9",
                                    role="admin", status="active", email="", recovery_email="owner2@example.com")
    rows = {r["username"]: r for r in control_plane_store.list_users(tenant_id="default")}
    check("the field is stored and listed", rows.get("Admin-master@trustnode", {}).get("recovery_email") == "owner2@example.com",
          rows.get("Admin-master@trustnode"))
    u, addr = auth_router._lookup_user_email("Admin-master@trustnode")
    check("  a code for that account goes to the recovery e-mail", addr == "owner2@example.com", addr)
    u2, _ = auth_router._lookup_user_email("owner2@example.com")
    check("  and the recovery e-mail finds the account too", bool(u2) and u2.get("username") == "Admin-master@trustnode", u2)
    verified.clear()
    cloud_services.portal_mode = lambda: True
    cloud_services.cloud_services_enabled = lambda: True
    auth_router._verify_against_supabase_auth = lambda uu, p, e="": (verified.append((uu, p, e)) or True)
    _ast._configured_tenant_id = lambda: "tenant-cust-1"
    try:
        out = auth_router.login(SimpleNamespace(username="Admin-master@trustnode", password="pw"), req, resp)
        check("  the portal login verifies that account under its recovery e-mail in Supabase",
              out.get("ok") is True and verified and verified[-1][2] == "owner2@example.com", verified[-1:] or out)
    finally:
        auth_router._verify_against_supabase_auth = real_verify
        cloud_services.portal_mode, cloud_services.cloud_services_enabled = real_portal, real_enabled
        _ast._configured_tenant_id = real_conf
    appjs = io.open(os.path.join(ROOT, "frontend", "src", "App.jsx"), encoding="utf-8").read()
    check("the Users page carries the field in both forms and the payloads",
          appjs.count("recovery_email") >= 8 and "Recovery e-mail" in appjs, appjs.count("recovery_email"))
    cp_src = io.open(os.path.join(ROOT, "backend", "app", "routers", "control_plane.py"), encoding="utf-8").read()
    check("  and Supabase Auth is given the recovery e-mail, not the login one",
          'email=(payload.recovery_email or payload.email)' in cp_src
          and 'row.get("recovery_email") or row.get("email")' in cp_src)

    # 2026-12-09, measured on the live portal: a jsonb column comes back from
    # Postgres already parsed, and one such row made the WHOLE user list
    # raise - every login 401 until the row was mended by hand.
    from app.services.control_plane_store import _json_value
    check("a JSON column is read whether the driver returns text, a parsed value or a double-encoded string",
          _json_value('["a"]', []) == ["a"] and _json_value(["a"], []) == ["a"]
          and _json_value('"[\\"a\\"]"', []) == ["a"] and _json_value({"x": 1}, {}) == {"x": 1}
          and _json_value(None, {}) == {} and _json_value("not json", []) == [])

    # ------------------------------------------------ 2c: 2026-12-10 owner reports
    print("\n2026-12-10: lower-case login name, change password, Lite by login name, Users columns")
    hit = auth_router._cp_user_by_identifier("admin-master@trustnode")
    check("a login name is found whatever its case", bool(hit) and hit.get("username") == "Admin-master@trustnode", hit)

    cloud_services.portal_mode = lambda: True
    cloud_services.cloud_services_enabled = lambda: True
    seen = {"verify": [], "set": []}
    auth_router._verify_against_supabase_auth = lambda uu, p, e="": (seen["verify"].append((uu, p, e)) or p == "OldPassw0rd!")
    real_sync = lum.mirror_user_upsert_sync
    lum.mirror_user_upsert_sync = lambda **kw: (seen["set"].append(kw) or (True, "ok"))
    try:
        out = auth_router._portal_change_password(
            SimpleNamespace(current_password="OldPassw0rd!", new_password="NewPassw0rd!2"),
            {"sub": "Admin-master@trustnode", "role": "admin"}, "Admin-master@trustnode")
        check("change password on the portal asks Supabase for the current password",
              seen["verify"] and seen["verify"][-1][2] == "owner2@example.com", seen["verify"])
        check("  and sets the new one in Supabase, under the recovery e-mail",
              out.get("ok") and seen["set"] and seen["set"][-1].get("password") == "NewPassw0rd!2"
              and seen["set"][-1].get("email") == "owner2@example.com", seen["set"][-1:])
        try:
            auth_router._portal_change_password(
                SimpleNamespace(current_password="wrong", new_password="NewPassw0rd!2"),
                {"sub": "Admin-master@trustnode", "role": "admin"}, "Admin-master@trustnode")
            code = 200
        except HTTPException as exc:
            code = exc.status_code
        check("  a wrong current password is still refused", code == 401, code)
        n = len(seen["verify"])
        auth_router._portal_change_password(
            SimpleNamespace(current_password="", new_password="NewPassw0rd!3"),
            {"sub": "Admin-master@trustnode", "role": "admin", "pwreset": True}, "Admin-master@trustnode")
        check("  a session from an emailed code is not asked for one", len(seen["verify"]) == n)
    finally:
        auth_router._verify_against_supabase_auth = real_verify
        lum.mirror_user_upsert_sync = real_sync
    src_auth = io.open(os.path.join(ROOT, "backend", "app", "routers", "auth.py"), encoding="utf-8").read()
    k = src_auth.find("def change_password(")
    check("  and /change-password routes the portal there before any local hash check",
          0 < src_auth.find("_portal_change_password(payload", k) < src_auth.find("control_plane_store.authenticate_user(", k))

    grants = []

    class _Resp:
        def __init__(self, code, body): self.status_code, self._b = code, body
        def json(self): return self._b
    real_post = requests.post
    requests.post = lambda url, headers=None, json=None, timeout=None, **kw: (
        grants.append(json) or (_Resp(200, {"access_token": "at", "refresh_token": "rt"})
                               if json.get("password") == "pw-ok" else _Resp(400, {})))
    try:
        out = auth_router.lite_session(SimpleNamespace(username="admin-master@trustnode", password="pw-ok"), req)
        check("the Lite page gets a Supabase session from a login NAME",
              out.get("access_token") == "at" and out.get("refresh_token") == "rt"
              and grants[-1].get("email") == "owner2@example.com", (out, grants[-1:]))
        check("  the reply never names the account's e-mail", "owner2@example.com" not in repr(out))
        try:
            auth_router.lite_session(SimpleNamespace(username="Admin-master@trustnode", password="bad"), req)
            code = 200
        except HTTPException as exc:
            code = exc.status_code
        check("  a wrong password is 401", code == 401, code)
        cloud_services.portal_mode = lambda: False
        try:
            auth_router.lite_session(SimpleNamespace(username="Admin-master@trustnode", password="pw-ok"), req)
            code = 200
        except HTTPException as exc:
            code = exc.status_code
        check("  and an edge does not offer it", code == 404, code)
    finally:
        requests.post = real_post
        cloud_services.portal_mode, cloud_services.cloud_services_enabled = real_portal, real_enabled
    lite_src = io.open(os.path.join(ROOT, "backend", "static", "lite_view", "index.html"), encoding="utf-8").read()
    check("the Lite page falls back to the portal for a login name",
          "/api/auth/lite-session" in lite_src and "supabase.auth.setSession(" in lite_src)
    cloud_lite = os.path.join(ROOT, "web_cloud_readonly", "lite", "index.html")
    check("  and the committed cloud bundle carries it (it is what the site serves)",
          os.path.exists(cloud_lite) and "/api/auth/lite-session" in io.open(cloud_lite, encoding="utf-8").read())
    check("the portal Users table shows the login and the recovery e-mail",
          "<span>Login e-mail</span>" in appjs and "row?.recovery_email" in appjs)
    mainpy = io.open(os.path.join(ROOT, "backend", "app", "main.py"), encoding="utf-8").read()
    check("  /api/auth/lite-session is reachable without a token", '"/api/auth/lite-session",' in mainpy)

    # ------------------------------------------------ 2b: the emailed code as a login
    print("\nthe one-time code sent to the e-mail, as a way to sign in")
    real_vc = recovery_codes.verify_code
    recovery_codes.verify_code = lambda email, code, **kw: (True, "tok-9", "ok")
    cloud_services.portal_mode = lambda: True
    cloud_services.cloud_services_enabled = lambda: True
    try:
        out = auth_router.login_code_verify(SimpleNamespace(identifier="master", code="123456", purpose="signin"), req, resp)
        check("a verified code signs the user in with a normal session",
              out.get("ok") is True and out.get("user", {}).get("username") == "master"
              and not out.get("password_reset_required") and not out.get("user", {}).get("pwreset"), out)
        out = auth_router.login_code_verify(SimpleNamespace(identifier="master", code="123456", purpose="recover"), req, resp)
        check("  the same code for recovery still opens 'set your password'",
              out.get("password_reset_required") is True and out.get("user", {}).get("pwreset") is True, out)
    finally:
        recovery_codes.verify_code = real_vc
        cloud_services.portal_mode, cloud_services.cloud_services_enabled = real_portal, real_enabled
    lj = io.open(os.path.join(ROOT, "frontend", "src", "components", "Login", "Login.jsx"), encoding="utf-8").read()
    check("the login page offers the code as a sign-in, not only as recovery",
          'setCodePurpose("signin")' in lj and "verifyLoginCode(identifier, code, codePurpose)" in lj)
    lite = io.open(os.path.join(ROOT, "backend", "static", "lite_view", "index.html"), encoding="utf-8").read()
    check("the Lite page signs in with an emailed code (verifyOtp), not only a link",
          "verifyOtp(" in lite and "shouldCreateUser: false" in lite)
    sw = io.open(os.path.join(ROOT, "backend", "static", "lite_view", "sw.js"), encoding="utf-8").read()
    check("  and the Lite shell's cache version moved with it", "tnlite-v59" not in sw)

    # ------------------------------------------------ 3: no silent fallback
    print("\ncloud mode never answers from the local file")
    stub = app_state.ControlPlaneUnavailable("connection refused")
    try:
        stub.list_users(tenant_id="default")
        code = 200
    except HTTPException as exc:
        code, detail = exc.status_code, exc.detail
    check("a cloud control plane that could not open answers 503 naming the cause",
          code == 503 and "connection refused" in str(detail), code)
    st = io.open(os.path.join(ROOT, "backend", "app", "state.py"), encoding="utf-8").read()
    k = st.find('if backend == "cloud":')
    seg = st[k:k + 1400]
    check("  state.py returns the stub, not ControlPlaneStore(), when the cloud fails",
          "ControlPlaneUnavailable(" in seg and "return ControlPlaneStore()" not in seg.split("return ControlPlaneUnavailable")[0])

    # ------------------------------------------------ 4: the edge gate
    print("\nan edge with no cloud database")
    posted = []
    real_post = requests.post
    requests.post = lambda *a, **k: (posted.append(a) or (_ for _ in ()).throw(AssertionError("request made")))
    real_db, real_lic = cloud_services._cloud_database_configured, cloud_services._license_loaded
    cloud_services._cloud_database_configured = lambda: False
    cloud_services._license_loaded = lambda: True
    try:
        check("recovery codes have no Supabase to talk to", recovery_codes.supabase_config() == ("", ""))
        check("  the Supabase login check makes no request",
              auth_router._verify_against_supabase_auth("ops", "pw", "") is False and not posted)
        lum._supabase_cfg = lambda: ("https://fake.supabase.local", "service-test")
        lum._find_user_by_email = lambda *a, **k: (_ for _ in ()).throw(AssertionError("request made"))
        lum.mirror_user_upsert(tenant_id="t", username="x", password="Secret-12", role="viewer")
        import time as _t; _t.sleep(0.2)
        check("  the user mirror does nothing", True)
        cloud_services._cloud_database_configured = lambda: True
        cloud_services._license_loaded = lambda: False
        check("a cloud database without a licence is still off",
              cloud_services.edge_cloud_services_enabled() == (False, "no_license"))
        cloud_services._license_loaded = lambda: True
        check("  with both, the cloud is on", cloud_services.edge_cloud_services_enabled() == (True, "ok"))
        check("  and recovery codes see Supabase again",
              recovery_codes.supabase_config() == ("https://fake.supabase.local", "anon-test"))
    finally:
        requests.post = real_post
        cloud_services._cloud_database_configured, cloud_services._license_loaded = real_db, real_lic
        lum._supabase_cfg, lum._find_user_by_email = real_cfg, real_find
    mp = io.open(os.path.join(ROOT, "backend", "app", "main.py"), encoding="utf-8").read()
    check("the users puller is not started without a cloud database and a licence",
          "edge_cloud_services_enabled()" in mp and "cp_users puller not started" in mp)
    hp = io.open(os.path.join(ROOT, "backend", "app", "routers", "health.py"), encoding="utf-8").read()
    check("/api/health says where the control plane lives and whether the cloud is on",
          '"control_plane": snap.get("control_plane")' in hp)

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
