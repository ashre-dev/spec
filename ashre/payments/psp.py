"""Clients for ``ashre-pay-sim`` (``ashre.psp``): wallet, gateway and admin controls.

    admin = PspAdmin("http://localhost:8101", http, admin_key="…")       # dev stack and tests
    secret = (await admin.ensure_account("acct_kestrel"))["secret_key"]
    gateway = PspGateway("http://localhost:8101", "acct_kestrel", http, secret)  # vendor: PaymentGateway
    wallet = PspWallet("http://localhost:8101", http)                    # buyer: PaymentWallet

Failures surface as ``AshreError``: the simulator's own error codes are passed through; an
unreachable simulator is ``unavailable`` (never ``not_found``, so a vendor can tell "no such
payment" from "processor down").
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from ..protocol import money
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.models import PaymentIntent, PaymentIntentCreate, PaymentIntentStatus, PaymentMethod, PayTo

PAYER_HEADER = "X-Psp-Payer"
ADMIN_HEADER = "X-Psp-Admin"
DEFAULT_ADMIN_KEY = "psp-admin-dev"
"""Matches ``ashre.psp.app.DEFAULT_ADMIN_KEY`` (dev only)."""
_REFERENCE_RE = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")


def _error_from_response(resp: httpx.Response) -> AshreError:
    """Turn a PSP error body ``{"error": {code, message, details}}`` into an ``AshreError``."""
    try:
        err = resp.json().get("error") or {}
    except (ValueError, AttributeError):
        err = {}
    raw_code = str(err.get("code", ""))
    try:
        code: ErrorCode = ErrorCode(raw_code)
    except ValueError:
        if resp.status_code == 404:
            code = ErrorCode.NOT_FOUND
        elif resp.status_code >= 500:
            code = ErrorCode.UNAVAILABLE
        else:
            code = ErrorCode.INTERNAL_ERROR
    details = err.get("details") if isinstance(err.get("details"), dict) else {}
    message = str(err.get("message") or f"payment processor answered HTTP {resp.status_code}")
    return AshreError(code, message, {**details, "http_status": resp.status_code})


def _check_reference(payment_reference: str) -> AshreError | None:
    if _REFERENCE_RE.fullmatch(payment_reference or ""):
        return None
    return AshreError(ErrorCode.NOT_FOUND, f"payment {payment_reference!r} not found",
                      {"payment_reference": payment_reference})


class _PspClient:
    """Shared HTTP plumbing."""

    def __init__(self, base_url: str, http: httpx.AsyncClient) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = http

    def _extra_headers(self) -> dict[str, str]:
        return {}

    async def _request(self, method: str, path: str, *, json: Any = None, params: dict[str, Any] | None = None,
                       headers: dict[str, str] | None = None) -> Any:
        try:
            resp = await self.http.request(method, f"{self.base_url}{path}", json=json, params=params,
                                           headers={**self._extra_headers(), **(headers or {})},
                                           follow_redirects=False)
        except httpx.HTTPError as exc:
            raise AshreError(ErrorCode.UNAVAILABLE,
                             f"payment processor unreachable at {self.base_url}: {type(exc).__name__}",
                             {"psp_url": self.base_url}) from exc
        if resp.status_code >= 400:
            raise _error_from_response(resp)
        try:
            return resp.json()
        except ValueError as exc:
            raise AshreError(ErrorCode.UNAVAILABLE, "payment processor returned a non-JSON response",
                             {"psp_url": self.base_url, "http_status": resp.status_code}) from exc


class PspWallet(_PspClient):
    """Buyer side (``PaymentWallet``): creates and confirms a payment intent in one call.

    Payments go to the simulator at ``base_url``; ``pay_to.psp_url`` from a vendor is not followed
    (the buyer chooses which processor it talks to, a vendor cannot redirect it). Idempotency keys
    are scoped per ``payer_id`` by the simulator.
    """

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
        """Pay ``amount`` (major units) to ``pay_to.account_id``; returns the confirmed intent."""
        try:
            body = PaymentIntentCreate(
                amount_minor=money.to_minor(amount, currency), currency=currency, destination=pay_to.account_id,
                method=method, payer_id=payer_id, metadata=dict(metadata), idempotency_key=idempotency_key,
            )
        except ValueError as exc:  # includes pydantic.ValidationError
            raise AshreError(ErrorCode.INVALID_REQUEST, f"invalid payment request: {exc}") from exc
        data = await self._request("POST", "/v1/payment_intents", json=body.model_dump(mode="json"),
                                   params={"confirm": "true"})
        return PaymentIntent.model_validate(data)

    async def retrieve(self, payment_reference: str, payer_id: str) -> PaymentIntent:
        """A payment the buyer made, read through its payer scope."""
        if (bad := _check_reference(payment_reference)) is not None:
            raise bad
        data = await self._request("GET", f"/v1/payment_intents/{quote(payment_reference, safe='')}",
                                   headers={PAYER_HEADER: payer_id})
        return PaymentIntent.model_validate(data)


class PspGateway(_PspClient):
    """Vendor side (``PaymentGateway``): retrieves and refunds intents destined to ``account_id`` only.

    ``secret_key`` is the account's PSP secret (issued by ``PspAdmin.ensure_account``), sent as
    ``Authorization: Bearer``. The account id alone is public and grants nothing (R1-01).
    """

    def __init__(self, base_url: str, account_id: str, http: httpx.AsyncClient, secret_key: str) -> None:
        if not secret_key:
            raise ValueError("PspGateway needs the account's secret_key")
        super().__init__(base_url, http)
        self.account_id = account_id
        self._secret_key = secret_key

    def _extra_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._secret_key}"}

    def __repr__(self) -> str:  # never print the secret
        return f"PspGateway({self.base_url!r}, {self.account_id!r})"

    async def _scoped(self, method: str, payment_reference: str, suffix: str = "") -> PaymentIntent:
        missing = AshreError(ErrorCode.NOT_FOUND, f"payment {payment_reference!r} not found",
                             {"payment_reference": payment_reference})
        if _check_reference(payment_reference) is not None:
            raise missing
        try:
            data = await self._request(method, f"/v1/payment_intents/{quote(payment_reference, safe='')}{suffix}")
        except AshreError as exc:
            if exc.code == ErrorCode.NOT_FOUND:
                raise missing from exc
            raise
        intent = PaymentIntent.model_validate(data)
        if intent.destination != self.account_id:  # defence in depth: never trust a mis-scoped answer
            raise missing
        return intent

    async def retrieve(self, payment_reference: str) -> PaymentIntent:
        """The intent, or ``AshreError(NOT_FOUND)`` if unknown or destined to another account."""
        return await self._scoped("GET", payment_reference)

    async def list_payments(self, *, purpose: str | None = None, limit: int = 200) -> list[PaymentIntent]:
        """``PaymentLister``: recent intents destined to this account (newest first), optionally by purpose."""
        data = await self._request("GET", "/v1/payment_intents", params={"destination": self.account_id, "limit": limit})
        intents = [PaymentIntent.model_validate(i) for i in data.get("data", [])]
        intents = [i for i in intents if i.destination == self.account_id]  # defence in depth
        return [i for i in intents if purpose is None or (i.metadata or {}).get("purpose") == purpose]

    async def refund(self, payment_reference: str) -> PaymentIntent:
        """Refund a ``succeeded`` payment to this account (``conflict`` otherwise; ``not_found`` if not ours)."""
        return await self._scoped("POST", payment_reference, "/refund")


class PspAdmin(_PspClient):
    """Processor controls for the dev stack and tests (accounts, settlement, refunds, listings).

    Sends the simulator admin key (``X-Psp-Admin``) with every request.
    """

    def __init__(self, base_url: str, http: httpx.AsyncClient, admin_key: str) -> None:
        super().__init__(base_url, http)
        self._admin_key = admin_key

    def _extra_headers(self) -> dict[str, str]:
        return {ADMIN_HEADER: self._admin_key}

    async def ensure_account(self, account_id: str, display_name: str | None = None) -> dict[str, str]:
        """Create the account if missing (idempotent). Returns ``{account_id, display_name, secret_key}``;
        hand ``secret_key`` to the vendor's ``PspGateway`` and to nobody else."""
        body: dict[str, Any] = {"account_id": account_id}
        if display_name:
            body["display_name"] = display_name
        return await self._request("POST", "/v1/accounts", json=body)

    async def accounts(self) -> list[dict[str, str]]:
        return list((await self._request("GET", "/v1/accounts"))["data"])

    async def confirm(self, intent_id: str) -> PaymentIntent:
        return await self._transition(intent_id, "confirm")

    async def settle(self, intent_id: str) -> PaymentIntent:
        """Clear a bank transfer: ``processing`` → ``succeeded``."""
        return await self._transition(intent_id, "settle")

    async def fail(self, intent_id: str, reason: str = "bank_transfer_returned") -> PaymentIntent:
        """Fail a ``processing`` (or unconfirmed) payment, e.g. a returned bank transfer (R1-15)."""
        if (bad := _check_reference(intent_id)) is not None:
            raise bad
        data = await self._request("POST", f"/v1/payment_intents/{quote(intent_id, safe='')}/fail",
                                   json={"failure_reason": reason})
        return PaymentIntent.model_validate(data)

    async def refund(self, intent_id: str) -> PaymentIntent:
        """Refund a ``succeeded`` payment (operator override of the account scope)."""
        return await self._transition(intent_id, "refund")

    async def list_for(self, account_id: str, *, status: PaymentIntentStatus | str | None = None,
                       limit: int = 100) -> list[PaymentIntent]:
        """Intents destined to ``account_id``, newest first (admin read)."""
        params: dict[str, Any] = {"destination": account_id, "limit": limit}
        if status is not None:
            params["status"] = str(PaymentIntentStatus(status).value)
        data = await self._request("GET", "/v1/payment_intents", params=params)
        return [PaymentIntent.model_validate(i) for i in data["data"]]

    async def healthy(self) -> bool:
        try:
            return (await self._request("GET", "/healthz")).get("status") == "ok"
        except AshreError:
            return False

    async def _transition(self, intent_id: str, action: str) -> PaymentIntent:
        if (bad := _check_reference(intent_id)) is not None:
            raise bad
        data = await self._request("POST", f"/v1/payment_intents/{quote(intent_id, safe='')}/{action}")
        return PaymentIntent.model_validate(data)
