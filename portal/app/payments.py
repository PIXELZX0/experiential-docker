"""Payment providers for credit top-ups: Stripe Checkout and Dodo Payments.

Both are called through their REST APIs with httpx, so no SDK is needed.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time
from typing import Any

import httpx

STRIPE_API = "https://api.stripe.com/v1"
DODO_API = {
    "test_mode": "https://test.dodopayments.com",
    "live_mode": "https://live.dodopayments.com",
}


class PaymentError(RuntimeError):
    pass


class Stripe:
    name = "stripe"
    label = "Stripe"
    currency = "usd"

    def __init__(self, secret_key: str, webhook_secret: str) -> None:
        self.secret_key = secret_key
        self.webhook_secret = webhook_secret

    def _request(self, method: str, path: str, data: dict[str, Any] | None = None) -> dict:
        try:
            response = httpx.request(
                method,
                f"{STRIPE_API}{path}",
                data=data,
                auth=(self.secret_key, ""),
                timeout=20,
            )
        except httpx.HTTPError as exc:
            raise PaymentError(f"Stripe 연결 실패: {exc}") from exc
        body = response.json()
        if response.status_code >= 400:
            raise PaymentError(body.get("error", {}).get("message", "Stripe 요청 실패"))
        return body

    def create_checkout(
        self,
        *,
        amount_minor: int,
        product_name: str,
        user_id: int,
        email: str,
        success_url: str,
        cancel_url: str,
    ) -> dict:
        return self._request(
            "POST",
            "/checkout/sessions",
            {
                "mode": "payment",
                "success_url": success_url,
                "cancel_url": cancel_url,
                "client_reference_id": str(user_id),
                "customer_email": email,
                "metadata[user_id]": str(user_id),
                "line_items[0][quantity]": "1",
                "line_items[0][price_data][currency]": self.currency,
                "line_items[0][price_data][unit_amount]": str(amount_minor),
                "line_items[0][price_data][product_data][name]": product_name,
            },
        )

    def retrieve_checkout(self, session_id: str) -> dict:
        return self._request("GET", f"/checkout/sessions/{session_id}")

    def verify_webhook(self, payload: bytes, signature_header: str, tolerance: int = 300) -> bool:
        if not self.webhook_secret or not signature_header:
            return False
        parts: dict[str, list[str]] = {}
        for item in signature_header.split(","):
            key, _, value = item.partition("=")
            parts.setdefault(key.strip(), []).append(value.strip())
        try:
            timestamp = int(parts["t"][0])
        except (KeyError, ValueError):
            return False
        if abs(time.time() - timestamp) > tolerance:
            return False
        signed = f"{timestamp}.".encode() + payload
        expected = hmac.new(self.webhook_secret.encode(), signed, hashlib.sha256).hexdigest()
        return any(hmac.compare_digest(expected, sig) for sig in parts.get("v1", []))


class DodoPayments:
    """Dodo Payments checkout sessions for a pay-what-you-want USD product.

    The product (created in the Dodo dashboard) has "Pay What You Want" enabled; each
    session sets the cart amount to the requested top-up. Our own payment reference rides
    along in the session metadata, which Dodo copies onto the resulting payment.
    """

    name = "dodo"
    label = "Dodo Payments"
    currency = "usd"

    def __init__(self, api_key: str, webhook_secret: str, product_id: str, environment: str) -> None:
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.product_id = product_id
        self.base_url = DODO_API.get(environment, DODO_API["live_mode"])

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict:
        try:
            response = httpx.request(
                method,
                f"{self.base_url}{path}",
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=20,
            )
        except httpx.HTTPError as exc:
            raise PaymentError(f"Dodo Payments 연결 실패: {exc}") from exc
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code >= 400 or not isinstance(body, dict):
            message = body.get("message") if isinstance(body, dict) else None
            raise PaymentError(message or f"Dodo Payments 요청 실패 (HTTP {response.status_code})")
        return body

    def create_checkout(
        self,
        *,
        amount_minor: int,
        ref: str,
        user_id: int,
        email: str,
        name: str,
        return_url: str,
        cancel_url: str,
    ) -> dict:
        """Returns {"session_id": ..., "checkout_url": ...}."""
        return self._request(
            "POST",
            "/checkouts",
            {
                "product_cart": [
                    {"product_id": self.product_id, "quantity": 1, "amount": amount_minor}
                ],
                "customer": {"email": email, "name": name},
                "return_url": return_url,
                "cancel_url": cancel_url,
                "metadata": {"portal_ref": ref, "portal_user_id": str(user_id)},
            },
        )

    def retrieve_payment(self, payment_id: str) -> dict:
        return self._request("GET", f"/payments/{payment_id}")

    def verify_webhook(
        self,
        payload: bytes,
        webhook_id: str,
        timestamp: str,
        signature_header: str,
        tolerance: int = 300,
    ) -> bool:
        """Standard Webhooks: base64 HMAC-SHA256 of "{id}.{timestamp}.{body}"."""
        if not (self.webhook_secret and webhook_id and timestamp and signature_header):
            return False
        try:
            stamp = int(timestamp)
        except ValueError:
            return False
        if abs(time.time() - stamp) > tolerance:
            return False
        secret = self.webhook_secret.removeprefix("whsec_")
        try:
            key = base64.b64decode(secret, validate=True)
        except (binascii.Error, ValueError):
            return False
        signed = f"{webhook_id}.{stamp}.".encode() + payload
        expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        for item in signature_header.split():
            version, _, signature = item.partition(",")
            if version == "v1" and hmac.compare_digest(expected, signature):
                return True
        return False
