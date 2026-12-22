"""Stripe rail: ``StripeWallet`` / ``StripeGateway`` over Stripe's REST API with httpx.

Payments are **destination charges** (Stripe Connect): the PaymentIntent is created on the
platform account with ``transfer_data[destination] = <vendor's connected account>``. The vendor's
``StripeGateway`` only accepts intents whose ``transfer_data.destination`` equals its own
``account_id``; anything else is ``not_found`` (same rule as ``ashre-pay-sim``).

Wire format: form-encoded bodies (``metadata[purpose]=order``), ``Authorization: Bearer sk_…``,
amounts in minor units, lower-case currency, ``confirm=true``, idempotency via the
``Idempotency-Key`` header.

Method mapping (test mode; v0.2 moves no real money, PLAN §1.1):

* ``card`` → ``pm_card_visa`` (``pm_card_chargeDeclined`` for a payer id ending ``-decline``).
* ``upi`` → Stripe has no general UPI rail, so it is charged like a card (instant) and the method
  is recorded in ``metadata[ashre_method]`` so retrieval reports ``upi``.
* ``bank_transfer`` → ``sepa_debit`` with Stripe's test IBAN and an offline mandate; it stays
  ``processing`` until the debit clears.

Status mapping: ``succeeded`` → succeeded (``refunded`` once its charge is fully refunded);
``processing`` → processing; ``canceled`` → failed; ``requires_payment_method`` after a failed
attempt (``last_payment_error`` set) → failed; other ``requires_*`` → requires_confirmation.

The payer id and method travel in reserved ``metadata[ashre_*]`` keys and are stripped from
``PaymentIntent.metadata`` on the way back. Idempotency keys are scoped per payer (hashed into the
``Idempotency-Key``). Refunds use ``POST /v1/refunds`` with ``reverse_transfer=true``. An unreachable
Stripe is ``unavailable``. Live keys are refused unless ``allow_live=True``.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from ..protocol import money
from ..protocol.clock import utc_iso
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.models import PaymentIntent, PaymentIntentStatus, PaymentMethod, PayTo

STRIPE_API = "https://api.stripe.com"
RESERVED_METADATA_PREFIX = "ashre_"
PAYER_KEY = "ashre_payer_id"
METHOD_KEY = "ashre_method"
TEST_CARD = "pm_card_visa"
TEST_CARD_DECLINED = "pm_card_chargeDeclined"
TEST_IBAN = "DE89370400440532013000"
DECLINE_SUFFIX = "-decline"
_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,255}$")
_LIVE_PREFIXES = ("sk_live_", "rk_live_")

S = PaymentIntentStatus


def form_encode(params: dict[str, Any]) -> str:
    """Stripe-style form encoding: nested dicts as ``a[b]=…``, lists as ``a[]=…``, booleans as ``true``."""
    pairs: list[tuple[str, str]] = []

    def walk(value: Any, key: str) -> None:
        if value is None:
            return
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, f"{key}[{k}]")
        elif isinstance(value, (list, tuple)):
            for v in value:
                walk(v, f"{key}[]")
        elif isinstance(value, bool):
            pairs.append((key, "true" if value else "false"))
        else:
            pairs.append((key, str(value)))

    for k, v in params.items():
        walk(v, k)
    return urlencode(pairs)


def scoped_idempotency_key(payer_id: str, idempotency_key: str | None) -> str | None:
    """Per-payer idempotency (R0-24): Stripe scopes keys per platform account, so the payer is folded
    into the key. Hashing keeps it within Stripe's 255-character limit and hides the payer id."""
    if not idempotency_key:
        return None
    digest = hashlib.sha256(f"{payer_id}\x00{idempotency_key}".encode()).hexdigest()
    return f"ashre-{digest}"


def intent_from_stripe(obj: dict[str, Any]) -> PaymentIntent:
    """Map a Stripe PaymentIntent object to the ASHRE ``PaymentIntent`` model."""
    raw_md = {str(k): str(v) for k, v in (obj.get("metadata") or {}).items()}
    metadata = {k: v for k, v in raw_md.items() if not k.startswith(RESERVED_METADATA_PREFIX)}
    method = raw_md.get(METHOD_KEY) or _method_from_types(obj.get("payment_method_types") or [])
    status, reason = _status_from_stripe(obj)
    created = obj.get("created")
    created_at = utc_iso(datetime.fromtimestamp(int(created), tz=timezone.utc)) if created is not None else utc_iso(
        datetime.now(timezone.utc))
    return PaymentIntent(
        id=str(obj["id"]),
        amount_minor=int(obj["amount"]),
        currency=str(obj.get("currency", "")).upper(),
        destination=str((obj.get("transfer_data") or {}).get("destination") or ""),
        method=method if method in ("card", "upi", "bank_transfer") else "card",
        payer_id=raw_md.get(PAYER_KEY) or str(obj.get("customer") or ""),
        metadata=metadata,
        status=status,
        created_at=created_at,
        updated_at=created_at,
        failure_reason=reason,
    )


def _method_from_types(types: list[str]) -> str:
    if not types:
        return "card"
    first = types[0]
    if first in ("sepa_debit", "us_bank_account", "bacs_debit", "customer_balance", "acss_debit"):
        return "bank_transfer"
    return "upi" if first == "upi" else "card"


def _status_from_stripe(obj: dict[str, Any]) -> tuple[PaymentIntentStatus, str | None]:
    status = obj.get("status")
    if status == "succeeded":
        charge = obj.get("latest_charge")
        if isinstance(charge, dict) and (
            charge.get("refunded") or int(charge.get("amount_refunded") or 0) >= int(obj.get("amount") or 0) > 0
        ):
            return S.REFUNDED, None
        return S.SUCCEEDED, None
    if status == "processing":
        return S.PROCESSING, None
    if status in ("canceled", "failed"):
        return S.FAILED, str(obj.get("cancellation_reason") or status)
    error = obj.get("last_payment_error")
    if status == "requires_payment_method" and error:
        return S.FAILED, str(error.get("code") or error.get("decline_code") or "payment_failed")
    return S.REQUIRES_CONFIRMATION, None


def _stripe_error(status: int, body: dict[str, Any]) -> AshreError:
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    etype, ecode = err.get("type"), err.get("code")
    if status == 401:
        code = ErrorCode.UNAUTHORIZED
    elif status == 404:
        code = ErrorCode.NOT_FOUND
    elif etype == "idempotency_error":
        code = ErrorCode.IDEMPOTENCY_CONFLICT
    elif status == 429:
        code = ErrorCode.RATE_LIMITED
    elif etype == "card_error" or status == 402:
        code = ErrorCode.PAYMENT_FAILED
    elif status >= 500 or etype == "api_error":
        code = ErrorCode.UNAVAILABLE
    elif ecode in ("charge_already_refunded", "charge_not_refundable", "payment_intent_unexpected_state"):
        code = ErrorCode.CONFLICT
    else:
        code = ErrorCode.INVALID_REQUEST
    details = {"http_status": status, "stripe_type": etype, "stripe_code": ecode, "param": err.get("param")}
    return AshreError(code, str(err.get("message") or f"Stripe answered HTTP {status}"),
                      {k: v for k, v in details.items() if v is not None})


class _StripeClient:
    """Shared plumbing: auth header, form encoding, error mapping."""

    def __init__(self, secret_key: str, http: httpx.AsyncClient, base_url: str = STRIPE_API, *,
                 api_version: str | None = None, allow_live: bool = False) -> None:
        if not secret_key:
            raise ValueError("a Stripe secret key is required")
        if secret_key.startswith(_LIVE_PREFIXES) and not allow_live:
            raise ValueError("refusing a live Stripe key: ASHRE v0.2 moves no real money (pass allow_live=True to override)")
        self._secret_key = secret_key
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version

    def _headers(self, idempotency_key: str | None = None, form: bool = False) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self._secret_key}"}
        if form:
            h["Content-Type"] = "application/x-www-form-urlencoded"
        if idempotency_key:
            h["Idempotency-Key"] = idempotency_key
        if self.api_version:
            h["Stripe-Version"] = self.api_version
        return h

    async def _send(self, method: str, path: str, *, form: dict[str, Any] | None = None,
                    params: list[tuple[str, str]] | None = None,
                    idempotency_key: str | None = None) -> tuple[int, dict[str, Any]]:
        try:
            resp = await self.http.request(
                method, f"{self.base_url}{path}", params=params,
                content=form_encode(form) if form is not None else None,
                headers=self._headers(idempotency_key, form is not None), follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise AshreError(ErrorCode.UNAVAILABLE, f"Stripe unreachable: {type(exc).__name__}",
                             {"base_url": self.base_url}) from exc
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise AshreError(ErrorCode.UNAVAILABLE, f"Stripe returned a non-JSON response (HTTP {resp.status_code})",
                             {"http_status": resp.status_code})
        return resp.status_code, body


class StripeWallet(_StripeClient):
    """Buyer side (``PaymentWallet``): one confirmed destination charge per ``pay``."""

    def __init__(self, secret_key: str, http: httpx.AsyncClient, base_url: str = STRIPE_API, *,
                 card_payment_method: str = TEST_CARD, declined_payment_method: str = TEST_CARD_DECLINED,
                 bank_transfer_iban: str = TEST_IBAN, billing_email: str = "payer@example.com",
                 api_version: str | None = None, allow_live: bool = False) -> None:
        super().__init__(secret_key, http, base_url, api_version=api_version, allow_live=allow_live)
        self.card_payment_method = card_payment_method
        self.declined_payment_method = declined_payment_method
        self.bank_transfer_iban = bank_transfer_iban
        self.billing_email = billing_email

    def build_form(self, *, amount_minor: int, currency: str, destination: str, method: PaymentMethod,
                   payer_id: str, metadata: dict[str, str]) -> dict[str, Any]:
        """The PaymentIntent create parameters (before form encoding)."""
        reserved = sorted(k for k in metadata if k.startswith(RESERVED_METADATA_PREFIX))
        if reserved:
            raise AshreError(ErrorCode.INVALID_REQUEST,
                             f"metadata keys starting with {RESERVED_METADATA_PREFIX!r} are reserved", {"keys": reserved})
        form: dict[str, Any] = {
            "amount": amount_minor,
            "currency": currency.lower(),
            "confirm": True,
            "transfer_data": {"destination": destination},
            "metadata": {**metadata, PAYER_KEY: payer_id, METHOD_KEY: method},
            "expand": ["latest_charge"],
        }
        if method == "bank_transfer":
            form["payment_method_types"] = ["sepa_debit"]
            form["payment_method_data"] = {
                "type": "sepa_debit",
                "sepa_debit": {"iban": self.bank_transfer_iban},
                "billing_details": {"name": payer_id, "email": self.billing_email},
            }
            form["mandate_data"] = {"customer_acceptance": {"type": "offline"}}
        else:
            form["payment_method_types"] = ["card"]
            form["payment_method"] = (
                self.declined_payment_method if payer_id.endswith(DECLINE_SUFFIX) else self.card_payment_method
            )
        return form

    async def pay(
        self,
        *,
        amount: Decimal | str,
        currency: str,
        pay_to: PayTo,
        method: PaymentMethod,
        payer_id: str,
        metadata: dict[str, str],
        idempotency_key: str | None = None,
    ) -> PaymentIntent:
        """Create and confirm a PaymentIntent. A card decline returns a ``failed`` intent (no raise)."""
        try:
            amount_minor = money.to_minor(amount, currency)
        except (ValueError, KeyError) as exc:
            raise AshreError(ErrorCode.INVALID_REQUEST, f"invalid payment request: {exc}") from exc
        if amount_minor <= 0:
            raise AshreError(ErrorCode.INVALID_REQUEST, "amount must be positive")
        form = self.build_form(amount_minor=amount_minor, currency=currency, destination=pay_to.account_id,
                               method=method, payer_id=payer_id, metadata=dict(metadata))
        status, body = await self._send("POST", "/v1/payment_intents", form=form,
                                        idempotency_key=scoped_idempotency_key(payer_id, idempotency_key))
        if status < 400:
            return intent_from_stripe(body)
        err = body.get("error") if isinstance(body.get("error"), dict) else {}
        if status == 402 and isinstance(err.get("payment_intent"), dict):
            return intent_from_stripe(err["payment_intent"])  # declined: the attempt is recorded on the intent
        raise _stripe_error(status, body)


class StripeGateway(_StripeClient):
    """Vendor side (``PaymentGateway``): reads intents whose destination is ``account_id``."""

    def __init__(self, secret_key: str, account_id: str, http: httpx.AsyncClient, base_url: str = STRIPE_API, *,
                 api_version: str | None = None, allow_live: bool = False) -> None:
        super().__init__(secret_key, http, base_url, api_version=api_version, allow_live=allow_live)
        self.account_id = account_id

    async def retrieve(self, payment_reference: str) -> PaymentIntent:
        """The intent, or ``AshreError(NOT_FOUND)`` if unknown or destined to another account."""
        missing = AshreError(ErrorCode.NOT_FOUND, f"payment {payment_reference!r} not found",
                             {"payment_reference": payment_reference})
        if not _ID_RE.fullmatch(payment_reference or ""):
            raise missing
        status, body = await self._send("GET", f"/v1/payment_intents/{quote(payment_reference, safe='')}",
                                        params=[("expand[]", "latest_charge")])
        if status >= 400:
            err = _stripe_error(status, body)
            if err.code == ErrorCode.NOT_FOUND:
                raise missing
            raise err
        intent = intent_from_stripe(body)
        if intent.destination != self.account_id:
            raise missing
        return intent

    async def refund(self, payment_reference: str) -> PaymentIntent:
        """Fully refund a ``succeeded`` destination charge to this account and reverse its transfer.

        ``not_found`` if the intent is unknown or destined elsewhere; ``conflict`` unless it is
        ``succeeded``. Retries are safe: the refund uses a deterministic ``Idempotency-Key``.
        """
        intent = await self.retrieve(payment_reference)  # scope check first
        if intent.status != S.SUCCEEDED:
            raise AshreError(ErrorCode.CONFLICT,
                             f"cannot refund a payment in status {intent.status.value!r} (needs 'succeeded')",
                             {"payment_reference": payment_reference, "status": intent.status.value})
        form = {"payment_intent": payment_reference, "reverse_transfer": True,
                "metadata": {"ashre_account_id": self.account_id}}
        status, body = await self._send("POST", "/v1/refunds", form=form,
                                        idempotency_key=f"ashre-refund-{payment_reference}")
        if status >= 400:
            raise _stripe_error(status, body)
        return await self.retrieve(payment_reference)
