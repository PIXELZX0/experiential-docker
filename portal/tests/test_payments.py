"""Webhook signature checks for Stripe and Dodo Payments (no network).

Run inside the portal image: python tests/test_payments.py
"""

import base64
import hashlib
import hmac
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.payments import DodoPayments, Stripe  # noqa: E402

BODY = b'{"type":"payment.succeeded","data":{"payment_id":"pay_1"}}'


def stripe_header(secret: str, t: int) -> str:
    digest = hmac.new(secret.encode(), f"{t}.".encode() + BODY, hashlib.sha256).hexdigest()
    return f"t={t},v1={digest}"


def dodo_headers(key: bytes, t: int, wid: str = "msg_1") -> tuple[str, str, str]:
    signed = f"{wid}.{t}.".encode() + BODY
    signature = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return wid, str(t), f"v1a,ignored v1,{signature}"


def main() -> None:
    now = int(time.time())

    stripe = Stripe("sk_test", "whsec_stripe")
    assert stripe.verify_webhook(BODY, stripe_header("whsec_stripe", now))
    assert not stripe.verify_webhook(BODY, stripe_header("wrong", now))
    assert not stripe.verify_webhook(BODY, stripe_header("whsec_stripe", now - 1000))
    assert not stripe.verify_webhook(BODY + b" ", stripe_header("whsec_stripe", now))
    assert not stripe.verify_webhook(BODY, "")

    key = b"dodo-webhook-secret"
    dodo = DodoPayments("key", "whsec_" + base64.b64encode(key).decode(), "pdt_1", "test_mode")
    assert dodo.base_url == "https://test.dodopayments.com"
    assert dodo.verify_webhook(BODY, *dodo_headers(key, now))
    assert not dodo.verify_webhook(BODY, *dodo_headers(b"wrong", now))
    assert not dodo.verify_webhook(BODY, *dodo_headers(key, now - 1000))
    assert not dodo.verify_webhook(BODY + b" ", *dodo_headers(key, now))
    wid, stamp, signature = dodo_headers(key, now)
    assert not dodo.verify_webhook(BODY, "msg_other", stamp, signature)
    assert not dodo.verify_webhook(BODY, wid, stamp, "")
    assert not DodoPayments("key", "whsec_!!notbase64", "pdt_1", "live_mode").verify_webhook(
        BODY, *dodo_headers(key, now)
    )
    print("payments: webhook signature checks passed")


if __name__ == "__main__":
    main()
