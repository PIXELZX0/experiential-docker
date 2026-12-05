"""Customer and admin web portal for the Experiential gateway."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from .billing import Billing
from .config import load_config
from .db import NANO, Database
from .gateway import Gateway, GatewayError
from .payments import DodoPayments, PaymentError, Stripe
from .security import RateLimiter, csrf_token, csrf_valid, hash_password, verify_password

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("portal")

BASE_DIR = Path(__file__).parent
config = load_config()
db = Database(config.db_path)
gateway = Gateway(config.exp_root, exp_bin=config.exp_bin)
billing = Billing(db, gateway)
stripe = (
    Stripe(config.stripe_secret_key, config.stripe_webhook_secret)
    if config.stripe_enabled
    else None
)
dodo = (
    DodoPayments(
        config.dodo_api_key,
        config.dodo_webhook_secret,
        config.dodo_product_id,
        config.dodo_environment,
    )
    if config.dodo_enabled
    else None
)
payment_providers: dict[str, Stripe | DodoPayments] = {
    provider.name: provider for provider in (stripe, dodo) if provider is not None
}
login_limiter = RateLimiter(limit=10, window=300)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")


# --------------------------------------------------------------------------- lifecycle
async def _sync_loop() -> None:
    while True:
        await run_in_threadpool(billing.sync)
        await asyncio.sleep(config.sync_seconds)


def _bootstrap() -> None:
    gateway.ensure_initialized()
    if config.admin_email and config.admin_password:
        existing = db.user_by_email(config.admin_email)
        if existing is None:
            user_id = db.create_user(
                email=config.admin_email,
                name="Admin",
                password_hash=hash_password(config.admin_password),
                role="admin",
            )
            billing.provision_user(user_id)
            log.info("created admin account %s", config.admin_email)
        elif existing["role"] != "admin":
            db.update_user(int(existing["id"]), role="admin")


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    await run_in_threadpool(_bootstrap)
    task = asyncio.create_task(_sync_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=config.secret_key,
    session_cookie="gw_session",
    max_age=14 * 24 * 3600,
    same_site="lax",
    https_only=config.cookie_secure,
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


# --------------------------------------------------------------------------- formatting
def usd(nano: int | None, digits: int | None = None) -> str:
    if nano is None:
        return "—"
    value = nano / NANO
    if digits is None:
        digits = 2 if abs(value) >= 1 or value == 0 else 4
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.{digits}f}"


def per_million(nano: int | None) -> str:
    if nano is None:
        return "—"
    value = nano / NANO
    return f"${value:,.2f}" if value >= 0.1 else f"${value:,.3f}"


def number(value: int | float | None) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.0f}"
    return f"{value:,}"


def compact(value: int | None) -> str:
    if value is None:
        return "—"
    for unit, size in (("B", 10**9), ("M", 10**6), ("K", 10**3)):
        if abs(value) >= size:
            return f"{value / size:.1f}{unit}"
    return str(value)


def localtime(text: Any) -> str:
    if not text:
        return "—"
    if isinstance(text, datetime):
        moment = text
    else:
        try:
            moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        except ValueError:
            return str(text)
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


templates.env.filters.update(usd=usd, per_million=per_million, number=number, compact=compact)
templates.env.filters["time"] = localtime


# --------------------------------------------------------------------------- helpers
def current_user(request: Request):
    user_id = request.session.get("uid")
    if not user_id:
        return None
    user = db.user(int(user_id))
    if user is None or user["status"] == "deleted":
        request.session.clear()
        return None
    return user


class Redirect(Exception):
    def __init__(self, url: str) -> None:
        self.url = url


@app.exception_handler(Redirect)
async def _redirect_handler(_: Request, exc: Redirect):
    return RedirectResponse(exc.url, status_code=303)


def require_user(request: Request):
    user = current_user(request)
    if user is None:
        raise Redirect(f"/login?next={request.url.path}")
    return user


def require_admin(request: Request):
    user = require_user(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="관리자 권한이 필요합니다.")
    return user


async def read_form(request: Request) -> dict[str, str]:
    form = await request.form()
    data = {k: str(v) for k, v in form.items()}
    if not csrf_valid(request.session, data.get("csrf")):
        raise HTTPException(status_code=400, detail="세션이 만료되었습니다. 페이지를 새로고침 후 다시 시도하세요.")
    return data


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session.setdefault("flash", []).append({"message": message, "kind": kind})


def public_base(request: Request) -> str:
    return config.public_url or str(request.base_url).rstrip("/")


def api_base(request: Request, settings: dict[str, str]) -> str:
    if settings.get("api_base_url"):
        return settings["api_base_url"].rstrip("/")
    if config.api_base_url:
        return config.api_base_url
    host = urlsplit(str(request.base_url)).hostname or "localhost"
    return f"{request.url.scheme}://{host}:8000/v1"


def render(request: Request, template: str, status_code: int = 200, **context: Any):
    settings = db.settings()
    user = current_user(request)
    messages = request.session.pop("flash", [])
    base = {
        "request": request,
        "user": user,
        "settings": settings,
        "site_name": settings.get("site_name") or "Gateway Cloud",
        "csrf": csrf_token(request.session),
        "messages": messages,
        "api_base": api_base(request, settings),
        "path": request.url.path,
        "stripe_enabled": stripe is not None,
        "dodo_enabled": dodo is not None,
        "payment_providers": [(p.name, p.label) for p in payment_providers.values()],
    }
    base.update(context)
    return templates.TemplateResponse(request, template, base, status_code=status_code)


def month_start() -> str:
    return datetime.now(UTC).strftime("%Y-%m-01")


def public_models() -> list[Any]:
    meta = db.model_meta()
    return [
        model
        for model in gateway.models()
        if model.active and model.priced and meta.get(model.alias_id) and meta[model.alias_id]["public"]
    ]


def model_descriptions() -> dict[str, str]:
    return {alias: row["description"] for alias, row in db.model_meta().items()}


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith(("/api/", "/webhooks/")):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
    return render(request, "error.html", status_code=exc.status_code, detail=exc.detail)


# --------------------------------------------------------------------------- public
@app.get("/healthz")
async def healthz():
    return {"ok": True, "gateway_initialized": gateway.initialized(), "sync_error": billing.last_error}


@app.get("/", response_class=HTMLResponse)
async def landing(request: Request):
    models = await run_in_threadpool(public_models)
    return render(request, "landing.html", models=models, descriptions=model_descriptions())


@app.get("/pricing", response_class=HTMLResponse)
async def pricing(request: Request):
    models = await run_in_threadpool(public_models)
    return render(request, "pricing.html", models=models, descriptions=model_descriptions())


@app.get("/docs", response_class=HTMLResponse)
async def docs(request: Request):
    models = await run_in_threadpool(public_models)
    return render(request, "docs.html", models=models)


@app.get("/signup", response_class=HTMLResponse)
async def signup_page(request: Request):
    if current_user(request):
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "signup.html")


@app.post("/signup")
async def signup(request: Request):
    form = await read_form(request)
    settings = db.settings()
    first_user = db.user_count() == 0
    if settings.get("allow_signup") != "1" and not first_user:
        flash(request, "현재 신규 가입을 받지 않습니다.", "error")
        return RedirectResponse("/signup", status_code=303)
    email = form.get("email", "").strip().lower()
    name = form.get("name", "").strip()[:80] or email.split("@")[0]
    password = form.get("password", "")
    error = None
    if not EMAIL_RE.match(email):
        error = "올바른 이메일 주소를 입력하세요."
    elif len(password) < 8:
        error = "비밀번호는 8자 이상이어야 합니다."
    elif db.user_by_email(email):
        error = "이미 가입된 이메일입니다."
    if error:
        return render(request, "signup.html", status_code=400, error=error, email=email, name=name)
    role = "admin" if first_user and not config.admin_email else "user"
    password_hash = await run_in_threadpool(hash_password, password)
    user_id = db.create_user(email=email, name=name, password_hash=password_hash, role=role)
    try:
        await run_in_threadpool(billing.provision_user, user_id)
    except Exception as exc:  # gateway not reachable/initialized: keep account, retry later
        log.exception("provisioning user %s failed", user_id)
        flash(request, f"계정은 만들어졌지만 게이트웨이 연결에 실패했습니다: {exc}", "error")
    request.session.clear()
    request.session["uid"] = user_id
    if role == "admin":
        flash(request, "첫 번째 계정이므로 관리자 권한이 부여되었습니다. 관리자 메뉴에서 모델을 등록하세요.")
    return RedirectResponse("/dashboard", status_code=303)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if current_user(request):
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "login.html", next=request.query_params.get("next", ""))


@app.post("/login")
async def login(request: Request):
    form = await read_form(request)
    client = request.client.host if request.client else "unknown"
    email = form.get("email", "").strip().lower()
    next_url = form.get("next") or "/dashboard"
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/dashboard"
    if not login_limiter.allow(f"{client}:{email}"):
        return render(request, "login.html", status_code=429, error="로그인 시도가 너무 많습니다. 잠시 후 다시 시도하세요.", email=email)
    user = db.user_by_email(email)
    ok = user is not None and await run_in_threadpool(verify_password, form.get("password", ""), user["password_hash"])
    if not ok:
        return render(request, "login.html", status_code=400, error="이메일 또는 비밀번호가 올바르지 않습니다.", email=email, next=next_url)
    if user["status"] != "active":
        return render(request, "login.html", status_code=403, error="정지된 계정입니다. 관리자에게 문의하세요.", email=email)
    request.session.clear()
    request.session["uid"] = int(user["id"])
    if not user["identity_id"]:
        with contextlib.suppress(Exception):
            await run_in_threadpool(billing.provision_user, int(user["id"]))
    return RedirectResponse(next_url, status_code=303)


@app.post("/logout")
async def logout(request: Request):
    await read_form(request)
    request.session.clear()
    return RedirectResponse("/", status_code=303)


# --------------------------------------------------------------------------- console
def _user_usage(user) -> Any:
    usage = gateway.usage()
    return usage.get(user["identity_id"]) if user["identity_id"] else None


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    user = require_user(request)
    usage = await run_in_threadpool(_user_usage, user)
    uid = int(user["id"])
    since = (datetime.now(UTC) - timedelta(days=13)).strftime("%Y-%m-%d")
    daily = db.daily_usage(uid, since)
    return render(
        request,
        "dashboard.html",
        balance=db.balance(uid),
        month_spend=db.spent_since(uid, month_start()),
        usage=usage,
        ledger=db.ledger(uid, 8),
        chart=_chart_series(daily, 14),
        key_count=sum(1 for k in db.api_keys(uid) if not k["revoked_at"]),
        models=await run_in_threadpool(public_models),
    )


def _chart_series(daily: dict[str, int], days: int) -> list[dict[str, Any]]:
    today = datetime.now(UTC).date()
    series = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        key = day.strftime("%Y-%m-%d")
        series.append({"day": key, "label": day.strftime("%m/%d"), "value": daily.get(key, 0)})
    peak = max((item["value"] for item in series), default=0)
    for item in series:
        item["pct"] = 0 if peak == 0 else max(2, round(item["value"] / peak * 100))
    return series


@app.get("/keys", response_class=HTMLResponse)
async def keys_page(request: Request):
    user = require_user(request)
    return await _render_keys(request, user)


async def _render_keys(request: Request, user, **extra: Any):
    views = await run_in_threadpool(gateway.keys, user["identity_id"]) if user["identity_id"] else {}
    rows = []
    for key in db.api_keys(int(user["id"])):
        view = views.get(key["key_id"])
        rows.append(
            {
                "key_id": key["key_id"],
                "name": key["name"],
                "prefix": key["prefix"],
                "created_at": key["created_at"],
                "revoked": bool(key["revoked_at"]) or (view is not None and not view.active),
                "last_used_at": view.last_used_at if view else None,
            }
        )
    return render(request, "keys.html", keys=rows, **extra)


@app.post("/keys")
async def create_key(request: Request):
    user = require_user(request)
    form = await read_form(request)
    if user["status"] != "active":
        raise HTTPException(403, "정지된 계정은 키를 만들 수 없습니다.")
    if not user["identity_id"]:
        await run_in_threadpool(billing.provision_user, int(user["id"]))
        user = db.user(int(user["id"]))
    name = form.get("name", "").strip()[:60] or "API key"
    active = [k for k in db.api_keys(int(user["id"])) if not k["revoked_at"]]
    if len(active) >= 20:
        flash(request, "활성 키는 최대 20개까지 만들 수 있습니다.", "error")
        return RedirectResponse("/keys", status_code=303)
    key_id = f"{user['identity_id']}-{secrets.token_hex(4)}"
    try:
        raw, prefix = await run_in_threadpool(gateway.issue_key, user["identity_id"], key_id)
    except GatewayError as exc:
        flash(request, f"키 발급 실패: {exc}", "error")
        return RedirectResponse("/keys", status_code=303)
    db.add_api_key(key_id=key_id, user_id=int(user["id"]), name=name, prefix=prefix)
    # Rendered directly (not via redirect) so the secret never lands in the session cookie.
    return await _render_keys(request, user, new_key=raw, new_key_name=name)


@app.post("/keys/{key_id}/revoke")
async def revoke_key(request: Request, key_id: str):
    user = require_user(request)
    await read_form(request)
    key = db.api_key(key_id)
    if key is None or int(key["user_id"]) != int(user["id"]):
        raise HTTPException(404, "키를 찾을 수 없습니다.")
    await run_in_threadpool(gateway.revoke_key, key_id)
    db.revoke_api_key(key_id)
    flash(request, f"'{key['name']}' 키를 폐기했습니다.")
    return RedirectResponse("/keys", status_code=303)


@app.get("/models", response_class=HTMLResponse)
async def models_page(request: Request):
    require_user(request)
    models = await run_in_threadpool(public_models)
    return render(request, "models.html", models=models, descriptions=model_descriptions())


@app.get("/playground", response_class=HTMLResponse)
async def playground_page(request: Request):
    user = require_user(request)
    models = await run_in_threadpool(public_models)
    return render(request, "playground.html", models=models, balance=db.balance(int(user["id"])))


def _playground_key(user) -> str:
    """Return the user's portal-held playground key, issuing a fresh one if needed."""
    identity = user["identity_id"]
    key_id = user["playground_key_id"]
    if key_id and user["playground_key"]:
        view = gateway.keys(identity).get(key_id)
        if view is not None and view.active:
            return str(user["playground_key"])
    key_id = f"{identity}-playground-{secrets.token_hex(3)}"
    raw, _ = gateway.issue_key(identity, key_id)
    db.update_user(int(user["id"]), playground_key=raw, playground_key_id=key_id)
    return raw


@app.post("/api/playground/chat")
async def playground_chat(request: Request):
    user = current_user(request)
    if user is None:
        raise HTTPException(401, "로그인이 필요합니다.")
    if not csrf_valid(request.session, request.headers.get("x-csrf-token")):
        raise HTTPException(400, "세션이 만료되었습니다. 새로고침하세요.")
    if user["status"] != "active" or not user["identity_id"]:
        raise HTTPException(403, "사용할 수 없는 계정입니다.")
    body = await request.json()
    model = str(body.get("model", ""))
    allowed = {m.alias_id: m for m in await run_in_threadpool(public_models)}
    if model not in allowed:
        raise HTTPException(400, "사용할 수 없는 모델입니다.")
    messages = [
        {"role": str(m.get("role")), "content": str(m.get("content", ""))}
        for m in body.get("messages", [])
        if m.get("role") in {"system", "user", "assistant"}
    ][-50:]
    max_tokens = allowed[model].max_output_tokens or 4096
    try:
        max_tokens = max(1, min(int(body.get("max_tokens") or 1024), max_tokens))
    except (TypeError, ValueError):
        max_tokens = min(1024, max_tokens)
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": max_tokens,
    }
    if body.get("temperature") not in (None, ""):
        with contextlib.suppress(TypeError, ValueError):
            payload["temperature"] = max(0.0, min(2.0, float(body["temperature"])))
    key = await run_in_threadpool(_playground_key, user)
    uid = int(user["id"])

    async def relay():
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10)) as client:
                async with client.stream(
                    "POST",
                    f"{config.gateway_url}/v1/chat/completions",
                    json=payload,
                    headers={"Authorization": f"Bearer {key}"},
                ) as response:
                    if response.status_code >= 400:
                        raw = await response.aread()
                        try:
                            message = json.loads(raw)["error"]["message"]
                        except (ValueError, KeyError, TypeError):
                            message = raw.decode(errors="replace")[:500]
                        error = {"error": {"message": message, "status": response.status_code}}
                        yield f"data: {json.dumps(error, ensure_ascii=False)}\n\n".encode()
                        return
                    async for chunk in response.aiter_raw():
                        yield chunk
        except httpx.HTTPError as exc:
            error = {"error": {"message": f"게이트웨이에 연결할 수 없습니다: {exc}", "status": 502}}
            yield f"data: {json.dumps(error, ensure_ascii=False)}\n\n".encode()
        finally:
            with contextlib.suppress(Exception):
                await run_in_threadpool(billing.sync, {uid})

    return StreamingResponse(relay(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.get("/api/me/balance")
async def my_balance(request: Request):
    user = current_user(request)
    if user is None:
        raise HTTPException(401, "로그인이 필요합니다.")
    balance = db.balance(int(user["id"]))
    return {"balance_nano": balance, "balance": usd(balance)}


@app.get("/usage", response_class=HTMLResponse)
async def usage_page(request: Request):
    user = require_user(request)
    uid = int(user["id"])
    usage = await run_in_threadpool(_user_usage, user)
    since = (datetime.now(UTC) - timedelta(days=29)).strftime("%Y-%m-%d")
    daily = db.daily_usage(uid, since)
    series = _chart_series(daily, 30)
    return render(
        request,
        "usage.html",
        usage=usage,
        chart=series,
        period_total=sum(item["value"] for item in series),
        month_spend=db.spent_since(uid, month_start()),
        rows=[item for item in reversed(series) if item["value"]],
    )


@app.get("/billing", response_class=HTMLResponse)
async def billing_page(request: Request):
    user = require_user(request)
    uid = int(user["id"])
    session_id = request.query_params.get("session_id")
    if session_id and stripe is not None:
        payment = db.payment(session_id)
        if payment is not None and int(payment["user_id"]) == uid and payment["status"] == "pending":
            try:
                session = await run_in_threadpool(stripe.retrieve_checkout, session_id)
                if session.get("payment_status") == "paid" and db.complete_payment(session_id):
                    await run_in_threadpool(billing.sync, {uid})
                    flash(request, f"{usd(payment['credits_nano'])} 크레딧이 충전되었습니다.")
            except PaymentError as exc:
                flash(request, str(exc), "error")
        return RedirectResponse("/billing", status_code=303)
    if request.query_params.get("canceled"):
        flash(request, "결제가 취소되었습니다.", "error")
        return RedirectResponse("/billing", status_code=303)
    return render(
        request,
        "billing.html",
        balance=db.balance(uid),
        month_spend=db.spent_since(uid, month_start()),
        ledger=db.ledger(uid, 100),
        payments=db.payments(uid, 20),
    )


@app.post("/billing/checkout")
async def checkout(request: Request):
    user = require_user(request)
    form = await read_form(request)
    if not payment_providers:
        raise HTTPException(400, "온라인 결제가 설정되어 있지 않습니다.")
    provider_name = form.get("provider") or next(iter(payment_providers))
    if provider_name not in payment_providers:
        raise HTTPException(400, "지원하지 않는 결제 수단입니다.")
    settings = db.settings()
    try:
        amount = round(float(form.get("amount", "0")), 2)
    except ValueError:
        amount = 0
    low, high = float(settings["min_topup_usd"]), float(settings["max_topup_usd"])
    if not low <= amount <= high:
        flash(request, f"충전 금액은 ${low:,.0f} ~ ${high:,.0f} 사이여야 합니다.", "error")
        return RedirectResponse("/billing", status_code=303)
    base = public_base(request)
    if provider_name == "dodo":
        return await _dodo_checkout(request, user, amount, base)
    assert stripe is not None
    try:
        session = await run_in_threadpool(
            lambda: stripe.create_checkout(
                amount_minor=round(amount * 100),
                product_name=f"{settings['site_name']} API 크레딧",
                user_id=int(user["id"]),
                email=user["email"],
                success_url=f"{base}/billing?session_id={{CHECKOUT_SESSION_ID}}",
                cancel_url=f"{base}/billing?canceled=1",
            )
        )
    except PaymentError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/billing", status_code=303)
    db.create_payment(
        user_id=int(user["id"]),
        provider="stripe",
        session_id=session["id"],
        amount_minor=round(amount * 100),
        currency="usd",
        credits_nano=round(amount * NANO),
    )
    return RedirectResponse(session["url"], status_code=303)


async def _dodo_checkout(request: Request, user: Any, amount: float, base: str):
    assert dodo is not None
    ref = f"dodo_{secrets.token_urlsafe(18)}"
    amount_minor = round(amount * 100)
    try:
        session = await run_in_threadpool(
            lambda: dodo.create_checkout(
                amount_minor=amount_minor,
                ref=ref,
                user_id=int(user["id"]),
                email=user["email"],
                name=user["name"],
                return_url=f"{base}/billing/return/dodo",
                cancel_url=f"{base}/billing?canceled=1",
            )
        )
    except PaymentError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/billing", status_code=303)
    if not session.get("checkout_url"):
        flash(request, "Dodo Payments가 결제 페이지 주소를 돌려주지 않았습니다.", "error")
        return RedirectResponse("/billing", status_code=303)
    db.create_payment(
        user_id=int(user["id"]),
        provider="dodo",
        session_id=ref,
        amount_minor=amount_minor,
        currency="usd",
        credits_nano=round(amount * NANO),
    )
    return RedirectResponse(session["checkout_url"], status_code=303)


def _settle_dodo_payment(paid: dict) -> tuple[Any, int] | None:
    """Apply a Dodo payment object (from GET /payments/{id}). Returns (row, credits) if newly paid.

    The ledger is credited with what was asked at checkout, or with the amount actually paid
    if that is smaller (the customer can edit a pay-what-you-want amount on the checkout page).
    """
    metadata = paid.get("metadata") or {}
    ref = str(metadata.get("portal_ref") or "")
    row = db.payment(ref) if ref.startswith("dodo_") else None
    if row is None or row["provider"] != "dodo":
        return None
    status = paid.get("status")
    if status == "succeeded":
        credits = int(row["credits_nano"])
        if str(paid.get("currency", "")).upper() == "USD":
            credits = min(credits, int(paid.get("total_amount") or 0) * (NANO // 100))
        else:
            log.warning("dodo payment %s settled in %s", paid.get("payment_id"), paid.get("currency"))
        completed = db.complete_payment(ref, credits)
        return (completed, credits) if completed is not None else None
    if status in {"failed", "cancelled"}:
        db.mark_payment(ref, "failed")
    return None


@app.get("/billing/return/dodo")
async def dodo_return(request: Request):
    user = require_user(request)
    payment_id = request.query_params.get("payment_id", "")
    if dodo is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", payment_id):
        return RedirectResponse("/billing", status_code=303)
    try:
        paid = await run_in_threadpool(dodo.retrieve_payment, payment_id)
    except PaymentError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/billing", status_code=303)
    if str((paid.get("metadata") or {}).get("portal_user_id")) != str(user["id"]):
        return RedirectResponse("/billing", status_code=303)
    result = _settle_dodo_payment(paid)
    if result is not None:
        await run_in_threadpool(billing.sync, {int(user["id"])})
        flash(request, f"{usd(result[1])} 크레딧이 충전되었습니다.")
    elif paid.get("status") == "succeeded":
        flash(request, "결제가 완료되었습니다.")
    elif paid.get("status") in {"failed", "cancelled"}:
        flash(request, "결제가 완료되지 않았습니다.", "error")
    else:
        flash(request, "결제를 확인하는 중입니다. 완료되면 잔액에 자동으로 반영됩니다.")
    return RedirectResponse("/billing", status_code=303)


@app.post("/webhooks/dodo")
async def dodo_webhook(request: Request):
    if dodo is None:
        raise HTTPException(404, "not configured")
    payload = await request.body()
    headers = request.headers
    valid = dodo.verify_webhook(
        payload,
        headers.get("webhook-id", ""),
        headers.get("webhook-timestamp", ""),
        headers.get("webhook-signature", ""),
    )
    if not valid:
        raise HTTPException(400, "invalid signature")
    try:
        event = json.loads(payload)
    except ValueError as exc:
        raise HTTPException(400, "invalid payload") from exc
    data = event.get("data") if isinstance(event, dict) else None
    payment_id = data.get("payment_id") if isinstance(data, dict) else None
    if str(event.get("type", "")).startswith("payment.") and isinstance(payment_id, str):
        # Re-read the payment from the API rather than trusting the event body's shape.
        try:
            paid = await run_in_threadpool(dodo.retrieve_payment, payment_id)
        except PaymentError as exc:
            log.warning("dodo webhook: cannot fetch payment %s: %s", payment_id, exc)
            raise HTTPException(502, "payment lookup failed") from exc  # Dodo retries
        result = _settle_dodo_payment(paid)
        if result is not None:
            await run_in_threadpool(billing.sync, {int(result[0]["user_id"])})
    return {"received": True}


@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    if stripe is None:
        raise HTTPException(404, "not configured")
    payload = await request.body()
    if not stripe.verify_webhook(payload, request.headers.get("stripe-signature", "")):
        raise HTTPException(400, "invalid signature")
    event = json.loads(payload)
    obj = event.get("data", {}).get("object", {})
    kind = event.get("type")
    if kind in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        if obj.get("payment_status") == "paid":
            payment = db.complete_payment(obj.get("id", ""))
            if payment is not None:
                await run_in_threadpool(billing.sync, {int(payment["user_id"])})
    elif kind in {"checkout.session.expired", "checkout.session.async_payment_failed"}:
        db.mark_payment(obj.get("id", ""), "failed" if "failed" in kind else "expired")
    return {"received": True}


@app.get("/account", response_class=HTMLResponse)
async def account_page(request: Request):
    require_user(request)
    return render(request, "account.html")


@app.post("/account")
async def account_update(request: Request):
    user = require_user(request)
    form = await read_form(request)
    action = form.get("action")
    if action == "profile":
        name = form.get("name", "").strip()[:80]
        if name:
            db.update_user(int(user["id"]), name=name)
            if user["identity_id"]:
                await run_in_threadpool(gateway.update_identity, user["identity_id"], f"{name} <{user['email']}>")
            flash(request, "프로필을 저장했습니다.")
    elif action == "password":
        ok = await run_in_threadpool(verify_password, form.get("current", ""), user["password_hash"])
        new = form.get("new", "")
        if not ok:
            flash(request, "현재 비밀번호가 올바르지 않습니다.", "error")
        elif len(new) < 8:
            flash(request, "새 비밀번호는 8자 이상이어야 합니다.", "error")
        else:
            db.update_user(int(user["id"]), password_hash=await run_in_threadpool(hash_password, new))
            flash(request, "비밀번호를 변경했습니다.")
    return RedirectResponse("/account", status_code=303)


# --------------------------------------------------------------------------- admin
@app.get("/admin", response_class=HTMLResponse)
async def admin_home(request: Request):
    require_admin(request)
    status = await run_in_threadpool(gateway.status) if gateway.initialized() else {}
    health = None
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            response = await client.get(f"{config.gateway_url}/health/ready")
            health = response.status_code == 200
    except httpx.HTTPError:
        health = False
    users = db.users()
    since = (datetime.now(UTC) - timedelta(days=29)).strftime("%Y-%m-%d")
    return render(
        request,
        "admin/home.html",
        status=status,
        health=health,
        totals=db.totals(),
        user_total=len(users),
        active_users=sum(1 for u in users if u["status"] == "active"),
        chart=_chart_series(db.daily_usage(None, since), 30),
        payments=db.payments(None, 8),
        sync_error=billing.last_error,
    )


@app.get("/admin/users", response_class=HTMLResponse)
async def admin_users(request: Request):
    require_admin(request)
    usage = await run_in_threadpool(gateway.usage)
    return render(request, "admin/users.html", users=db.users(), usage=usage)


@app.post("/admin/users/{user_id}")
async def admin_user_action(request: Request, user_id: int):
    admin = require_admin(request)
    form = await read_form(request)
    target = db.user(user_id)
    if target is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")
    action = form.get("action")
    if action == "credit":
        try:
            amount = round(float(form.get("amount", "0")) * NANO)
        except ValueError:
            amount = 0
        if amount == 0:
            flash(request, "금액을 입력하세요.", "error")
        else:
            note = form.get("note", "").strip()[:120] or ("관리자 지급" if amount > 0 else "관리자 차감")
            db.add_credit(user_id, kind="adjustment", amount_nano=amount, description=note,
                          ref=f"admin:{admin['id']}:{secrets.token_hex(6)}")
            await run_in_threadpool(billing.sync, {user_id})
            flash(request, f"{target['email']}: {usd(amount)} 반영했습니다.")
    elif action in {"suspend", "activate"}:
        if user_id == int(admin["id"]):
            flash(request, "자기 자신은 정지할 수 없습니다.", "error")
        else:
            db.update_user(user_id, status="suspended" if action == "suspend" else "active")
            await run_in_threadpool(billing.sync, {user_id})
            flash(request, f"{target['email']} 상태를 변경했습니다.")
    elif action in {"make_admin", "make_user"}:
        if user_id == int(admin["id"]):
            flash(request, "자기 자신의 권한은 바꿀 수 없습니다.", "error")
        else:
            db.update_user(user_id, role="admin" if action == "make_admin" else "user")
            flash(request, f"{target['email']} 권한을 변경했습니다.")
    return RedirectResponse(f"/admin/users#u{user_id}", status_code=303)


@app.get("/admin/users/{user_id}", response_class=HTMLResponse)
async def admin_user_detail(request: Request, user_id: int):
    require_admin(request)
    target = db.user(user_id)
    if target is None:
        raise HTTPException(404, "사용자를 찾을 수 없습니다.")
    usage = await run_in_threadpool(_user_usage, target)
    return render(
        request,
        "admin/user.html",
        target=target,
        balance=db.balance(user_id),
        usage=usage,
        ledger=db.ledger(user_id, 100),
        keys=db.api_keys(user_id),
        payments=db.payments(user_id, 50),
    )


@app.get("/admin/models", response_class=HTMLResponse)
async def admin_models(request: Request):
    require_admin(request)
    models = await run_in_threadpool(gateway.models)
    providers = await run_in_threadpool(gateway.providers)
    return render(request, "admin/models.html", models=models, providers=providers, meta=db.model_meta())


def _price(form: dict[str, str], key: str, required: bool = True) -> int | None:
    raw = form.get(key, "").strip()
    if not raw:
        if required:
            raise ValueError("가격을 입력하세요.")
        return None
    value = float(raw)
    if value < 0:
        raise ValueError("가격은 0 이상이어야 합니다.")
    return round(value * NANO)


@app.post("/admin/models")
async def admin_model_upsert(request: Request):
    require_admin(request)
    form = await read_form(request)
    alias = form.get("alias", "").strip()
    connection = form.get("connection", "").strip()
    model_id = form.get("model", "").strip()
    update = form.get("mode") == "update"
    try:
        if not NAME_RE.match(alias):
            raise ValueError("모델 이름은 영문/숫자/.-_ 만 사용할 수 있습니다.")
        if not connection or not model_id:
            raise ValueError("프로바이더와 업스트림 모델 ID를 입력하세요.")
        max_output = int(form.get("max_output_tokens") or 0)
        if max_output <= 0:
            raise ValueError("최대 출력 토큰을 입력하세요. (선불 차감 예약에 필요)")
        await run_in_threadpool(
            lambda: gateway.upsert_model(
                alias=alias,
                deployment=f"{connection}:{model_id}",
                exact_model=model_id,
                input_price=_price(form, "input_price"),
                output_price=_price(form, "output_price"),
                cached_input_price=_price(form, "cached_input_price", required=False),
                max_output_tokens=max_output,
                supports_tools=form.get("tools") == "on",
                supports_vision=form.get("vision") == "on",
                update=update,
            )
        )
    except (ValueError, GatewayError) as exc:
        flash(request, f"모델 저장 실패: {exc}", "error")
        return RedirectResponse("/admin/models", status_code=303)
    db.set_model(alias, public=form.get("public") == "on", description=form.get("description", "").strip()[:200])
    await run_in_threadpool(billing.sync)
    flash(request, f"모델 '{alias}'을(를) 저장했습니다.")
    return RedirectResponse("/admin/models", status_code=303)


@app.post("/admin/models/{alias}/meta")
async def admin_model_meta(request: Request, alias: str):
    require_admin(request)
    form = await read_form(request)
    if form.get("action") == "disable":
        try:
            await run_in_threadpool(gateway.disable_model, alias)
            flash(request, f"모델 '{alias}'을(를) 비활성화했습니다.")
        except GatewayError as exc:
            flash(request, f"비활성화 실패: {exc}", "error")
    else:
        db.set_model(alias, public=form.get("public") == "on", description=form.get("description", "").strip()[:200])
        flash(request, f"모델 '{alias}' 공개 설정을 저장했습니다.")
    await run_in_threadpool(billing.sync)
    return RedirectResponse("/admin/models", status_code=303)


@app.post("/admin/providers")
async def admin_provider_add(request: Request):
    require_admin(request)
    form = await read_form(request)
    name = form.get("name", "").strip()
    provider = form.get("provider", "").strip()
    credential_env = form.get("credential_env", "").strip()
    base_url = form.get("base_url", "").strip() or None
    try:
        if not NAME_RE.match(name):
            raise ValueError("연결 이름은 영문/숫자/.-_ 만 사용할 수 있습니다.")
        if not re.match(r"^[A-Z_][A-Z0-9_]*$", credential_env):
            raise ValueError("키 환경변수 이름은 대문자/숫자/_ 형식이어야 합니다. (예: OPENAI_API_KEY)")
        await run_in_threadpool(gateway.add_provider, name, provider, credential_env, base_url)
    except (ValueError, GatewayError) as exc:
        flash(request, f"프로바이더 추가 실패: {exc}", "error")
        return RedirectResponse("/admin/models", status_code=303)
    flash(request, f"프로바이더 '{name}'을(를) 추가했습니다. 키 값({credential_env})은 게이트웨이 컨테이너의 .env에 넣고 재시작하세요.")
    return RedirectResponse("/admin/models", status_code=303)


@app.get("/admin/payments", response_class=HTMLResponse)
async def admin_payments(request: Request):
    require_admin(request)
    return render(request, "admin/payments.html", payments=db.payments(None, 500))


SETTING_FIELDS = (
    "site_name",
    "announcement",
    "api_base_url",
    "signup_credit_usd",
    "min_topup_usd",
    "max_topup_usd",
)


@app.get("/admin/settings", response_class=HTMLResponse)
async def admin_settings(request: Request):
    require_admin(request)
    return render(request, "admin/settings.html", config=config)


@app.post("/admin/settings")
async def admin_settings_save(request: Request):
    require_admin(request)
    form = await read_form(request)
    values = {key: form.get(key, "").strip() for key in SETTING_FIELDS}
    for key in ("signup_credit_usd", "min_topup_usd", "max_topup_usd"):
        try:
            if float(values[key] or 0) < 0:
                raise ValueError
        except ValueError:
            flash(request, "금액 설정은 0 이상의 숫자여야 합니다.", "error")
            return RedirectResponse("/admin/settings", status_code=303)
    if float(values["min_topup_usd"] or 0) > float(values["max_topup_usd"] or 0):
        flash(request, "최소 충전 금액이 최대 충전 금액보다 큽니다.", "error")
        return RedirectResponse("/admin/settings", status_code=303)
    values["allow_signup"] = "1" if form.get("allow_signup") == "on" else "0"
    values["auto_publish_models"] = "1" if form.get("auto_publish_models") == "on" else "0"
    db.set_settings(values)
    flash(request, "설정을 저장했습니다.")
    return RedirectResponse("/admin/settings", status_code=303)
