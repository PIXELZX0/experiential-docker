"""End-to-end smoke test: portal + real gateway + mock provider (see run-smoke.sh).

Signs up an admin, connects a provider and a priced model from the admin UI, then checks
that a customer is refused at zero balance, can call the API after a credit, is charged for
usage, can use the playground, and loses access when the key is revoked.
"""

import html
import json
import os
import re
import sys
import time

import httpx

PORTAL = os.environ.get("PORTAL_URL", "http://portal:3000")
GATEWAY = os.environ.get("GATEWAY_URL", "http://experiential:8000")
MOCK_BASE = os.environ.get("MOCK_BASE_URL", "http://mock:9999/v1")
PASSWORD = "smoke-password-1"


def check(ok: bool, message: str) -> None:
    print(("PASS " if ok else "FAIL ") + message, flush=True)
    if not ok:
        sys.exit(1)


def wait_for(what: str, probe, timeout: float = 180) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if probe():
                print(f"ready: {what}", flush=True)
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    check(False, f"{what} within {timeout:.0f}s")


def csrf(text: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', text).group(1)


def client() -> httpx.Client:
    return httpx.Client(base_url=PORTAL, follow_redirects=True, timeout=60)


def signup(email: str, name: str) -> httpx.Client:
    c = client()
    page = c.get("/signup")
    r = c.post("/signup", data={"csrf": csrf(page.text), "email": email, "name": name, "password": PASSWORD})
    check(r.status_code == 200 and "/dashboard" in str(r.url), f"sign up {email}")
    return c


def post_form(c: httpx.Client, page: str, action: str, data: dict) -> str:
    token = csrf(c.get(page).text)
    r = c.post(action, data={"csrf": token, **data})
    check(r.status_code == 200, f"POST {action} ({r.status_code})")
    return html.unescape(r.text)


def balance(c: httpx.Client) -> int:
    return c.get("/api/me/balance").json()["balance_nano"]


def chat(key: str) -> httpx.Response:
    return httpx.post(
        f"{GATEWAY}/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "smoke-model", "messages": [{"role": "user", "content": "ping"}], "max_tokens": 50},
        timeout=60,
    )


def main() -> None:
    wait_for("portal", lambda: httpx.get(f"{PORTAL}/healthz").json()["gateway_initialized"])

    admin = signup("admin@example.com", "Admin")
    check("관리자" in html.unescape(admin.get("/admin").text), "first sign-up is admin")

    text = post_form(admin, "/admin/models", "/admin/providers", {
        "name": "mock", "provider": "openai-compatible",
        "credential_env": "MOCK_API_KEY", "base_url": MOCK_BASE,
    })
    check("프로바이더 추가 실패" not in text, "provider connected")
    text = post_form(admin, "/admin/models", "/admin/models", {
        "alias": "smoke-model", "connection": "mock", "model": "mock-1",
        "input_price": "1", "output_price": "2", "max_output_tokens": "1000",
        "public": "on", "description": "smoke test",
    })
    check("모델 저장 실패" not in text and "smoke-model" in text, "priced public model registered")

    # The gateway container waits for setup; the first grant lets it start.
    wait_for("gateway", lambda: httpx.get(f"{GATEWAY}/health/ready").status_code == 200)

    user = signup("bob@example.com", "Bob")
    text = post_form(user, "/keys", "/keys", {"name": "smoke"})
    key = re.search(r'id="newkey">([^<]+)<', text).group(1)
    models = httpx.get(f"{GATEWAY}/v1/models", headers={"Authorization": f"Bearer {key}"}).json()
    check([m["id"] for m in models["data"]] == ["smoke-model"], "customer sees the public model")

    r = chat(key)
    check(r.status_code == 429, f"zero balance refused by the gateway ({r.status_code})")

    bob_id = re.search(r'href="/admin/users/(\d+)"><strong>Bob</strong></a><div class="small muted">bob@example.com', admin.get("/admin/users").text)
    check(bob_id is not None, "admin lists the customer")
    post_form(admin, f"/admin/users/{bob_id.group(1)}", f"/admin/users/{bob_id.group(1)}",
              {"action": "credit", "amount": "1", "note": "smoke credit"})
    check(balance(user) == 1_000_000_000, "admin credit applied")

    r = chat(key)
    check(r.status_code == 200, f"call after credit ({r.status_code} {r.text[:200]})")
    check(r.json()["choices"][0]["message"]["content"] == "pong from mock", "reply from provider")

    # 12 input tokens at $1/M + 8 output tokens at $2/M = $0.000028
    wait_for("usage settled", lambda: balance(user) < 1_000_000_000, timeout=60)
    check(balance(user) == 1_000_000_000 - 28_000, f"charged sale price (balance {balance(user)})")

    page = user.get("/playground").text
    token = re.search(r'"X-CSRF-Token": "([^"]+)"', page).group(1)
    with user.stream("POST", "/api/playground/chat", headers={"X-CSRF-Token": token}, json={
        "model": "smoke-model", "messages": [{"role": "user", "content": "ping"}], "max_tokens": 50,
    }) as r:
        body = "".join(r.iter_text())
    content = "".join(
        (json.loads(line[6:])["choices"] or [{}])[0].get("delta", {}).get("content") or ""
        for line in body.splitlines()
        if line.startswith("data: {") and '"choices"' in line
    )
    check(content == "pong from mock", f"playground streams the reply ({content!r})")

    for path in ["/dashboard", "/keys", "/models", "/usage", "/billing", "/account", "/docs", "/pricing"]:
        check(user.get(path).status_code == 200, f"customer page {path}")
    for path in ["/admin", "/admin/users", "/admin/models", "/admin/payments", "/admin/settings"]:
        check(admin.get(path).status_code == 200, f"admin page {path}")
    check(user.get("/admin", follow_redirects=False).status_code in {302, 303, 403}, "customer blocked from admin")

    key_id = re.search(r'action="/keys/([^"/]+)/revoke"', user.get("/keys").text)
    post_form(user, "/keys", f"/keys/{key_id.group(1)}/revoke", {})
    wait_for("revoked key refused", lambda: chat(key).status_code == 401, timeout=30)
    print("smoke test passed", flush=True)


if __name__ == "__main__":
    main()
