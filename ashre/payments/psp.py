"""Clients for ``ashre-pay-sim`` (``ashre.psp``): wallet, gateway and admin controls.

    wallet = PspWallet("http://localhost:8101", http)                    # buyer: PaymentWallet
    gateway = PspGateway("http://localhost:8101", "acct_kestrel", http)  # vendor: PaymentGateway
    admin = PspAdmin("http://localhost:8101", http)                      # dev stack and tests

Failures surface as ``AshreError``: the simulator's own error codes are passed through; an
unreachable simulator is ``internal_error`` (never ``not_found``, so a vendor can tell "no such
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

ACCOUNT_HEADER = "X-Psp-Account"
PAYER_HEADER = "X-Psp-Payer"
_REFERENCE_RE = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")


def _error_from_response(resp: httpx.Response) -> AshreError:
    """Turn a PSP error body ``{"error": {code, message, details}}`` into an ``AshreError``."""
    try:
        err = resp.json().get("error") or {}
    except (ValueError, AttributeError):
        err = {}
    raw_code = str(err.get("code", ""))
    try:
        code = ErrorCode(raw_code)
    except ValueError:
        code = ErrorCode.NOT_FOUND if resp.status_code == 404 else ErrorCode.INTERNAL_ERROR
    details = err.get("details") if isinstance(err.get("details"), dict) else {}
    message = str(err.get("message") or f"payment processor answered HTTP {resp.status_code}")
    return AshreError(code, message, {**details, "http_status": resp.status_code})


class _PspClient:
    """Shared HTTP plumbing."""

    def __init__(self, base_url: str, http: httpx.AsyncClient) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = http

    async def _request(self, method: str, path: str, *, json: Any = None, params: dict[str, Any] | None = None,
                       headers: dict[str, str] | None = None) -> Any:
        try:
            resp = await self.http.request(method, f"{self.base_url}{path}", json=json, params=params,
                                           headers=headers, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise AshreError(ErrorCode.INTERNAL_ERROR,
                             f"payment processor unreachable at {self.base_url}: {type(exc).__name__}",
                             {"psp_url": self.base_url}) from exc
        if resp.status_code >= 400:
            raise _error_from_response(resp)
        try:
            return resp.json()
        except ValueError as exc:
            raise AshreError(ErrorCode.INTERNAL_ERROR, "payment processor returned a non-JSON response",
                             {"psp_url": self.base_url, "http_status": resp.status_code}) from exc


class PspWallet(_PspClient):
    """Buyer side (``PaymentWallet``): creates and confirms a payment intent in one call.

    Payments go to the simulator at ``base_url``; ``pay_to.psp_url`` from a vendor is not followed
    (the buyer chooses which processor it talks to, a vendor cannot redirect it).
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
        if not _REFERENCE_RE.fullmatch(payment_reference):
            raise AshreError(ErrorCode.NOT_FOUND, f"payment {payment_reference!r} not found")
        data = await self._request("GET", f"/v1/payment_intents/{quote(payment_reference, safe='')}",
                                   headers={PAYER_HEADER: payer_id})
        return PaymentIntent.model_validate(data)


class PspGateway(_PspClient):
    """Vendor side (``PaymentGateway``): retrieves intents destined to ``account_id`` only."""

    def __init__(self, base_url: str, account_id: str, http: httpx.AsyncClient) -> None:
        super().__init__(base_url, http)
        self.account_id = account_id

    async def retrieve(self, payment_reference: str) -> PaymentIntent:
        """The intent, or ``AshreError(NOT_FOUND)`` if unknown or destined to another account."""
        missing = AshreError(ErrorCode.NOT_FOUND, f"payment {payment_reference!r} not found",
                             {"payment_reference": payment_reference})
        if not _REFERENCE_RE.fullmatch(payment_reference or ""):
            raise missing
        try:
            data = await self._request("GET", f"/v1/payment_intents/{quote(payment_reference, safe='')}",
                                       headers={ACCOUNT_HEADER: self.account_id})
        except AshreError as exc:
            if exc.code == ErrorCode.NOT_FOUND:
                raise missing from exc
            raise
        intent = PaymentIntent.model_validate(data)
        if intent.destination != self.account_id:  # defence in depth: never trust a mis-scoped answer
            raise missing
        return intent


class PspAdmin(_PspClient):
    """Processor controls for the dev stack and tests (accounts, settlement, refunds, listings)."""

    async def ensure_account(self, account_id: str, display_name: str | None = None) -> dict[str, str]:
        """Create the account if missing (idempotent)."""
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

    async def refund(self, intent_id: str) -> PaymentIntent:
        """Refund a ``succeeded`` payment."""
        return await self._transition(intent_id, "refund")

    async def list_for(self, account_id: str, *, status: PaymentIntentStatus | str | None = None,
                       limit: int = 100) -> list[PaymentIntent]:
        """Intents destined to ``account_id``, newest first."""
        params: dict[str, Any] = {"destination": account_id, "limit": limit}
        if status is not None:
            params["status"] = str(PaymentIntentStatus(status).value)
        data = await self._request("GET", "/v1/payment_intents", params=params, headers={ACCOUNT_HEADER: account_id})
        return [PaymentIntent.model_validate(i) for i in data["data"]]

    async def healthy(self) -> bool:
        try:
            return (await self._request("GET", "/healthz")).get("status") == "ok"
        except AshreError:
            return False

    async def _transition(self, intent_id: str, action: str) -> PaymentIntent:
        if not _REFERENCE_RE.fullmatch(intent_id):
            raise AshreError(ErrorCode.NOT_FOUND, f"payment intent {intent_id!r} not found")
        data = await self._request("POST", f"/v1/payment_intents/{quote(intent_id, safe='')}/{action}")
        return PaymentIntent.model_validate(data)
