"""Test-only signed grants; production code never imports this signer."""
import hashlib
import hmac
import json
import os
import time

TEST_AUTH_KEY = "isolated-unit-test-only-not-a-production-key-7f9a42c1"

def signed_grant(project_id, cap_cny, route_names, *, version=1, expires_at=None, confirmation_id="unit-test-confirmation"):
    now = int(time.time())
    routes = {
        route: {"pool": "isolated-test-pool", "billing_class": "pay_per_use"}
        for route in route_names
    }
    payload = {
        "grant_id": "test-" + hashlib.sha256((project_id + confirmation_id + str(version)).encode()).hexdigest()[:20],
        "project_id": project_id,
        "confirmed_by": "isolated-test-actor",
        "confirmation_id": confirmation_id,
        "source": "isolated-unit-test-fixture",
        "version": version,
        "issued_at": now,
        "expires_at": expires_at if expires_at is not None else now + 3600,
        "cash_cap_cny": cap_cny,
        "routes": routes,
    }
    secret = os.environ.get("HERMES_CYBERNETICS_AUTH_HMAC_KEY", "")
    if secret != TEST_AUTH_KEY:
        raise RuntimeError("test-only authorization key was not isolated in this test process")
    message = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return json.dumps({"payload": payload, "signature": signature}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def authorize(policy, project_id, cap_cny, route_names, *, version=1):
    return policy.set_project_authorization(
        project_id, signed_grant(project_id, cap_cny, route_names, version=version)
    )
