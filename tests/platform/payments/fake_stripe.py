"""A small in-process emulation of the Stripe endpoints the ASHRE Stripe rail uses.

Never talks to the network. Mount ``FakeStripe().app`` on a ``RoutingTransport`` at
``https://api.stripe.com`` so ``StripeWallet`` / ``StripeGateway`` run with their defaults.

Emulated: ``POST /v1/payment_intents`` (form-encoded, confirm=true, destination charges,
``Idempotency-Key`` replay, ``expand[]``), ``GET /v1/payment_intents/{id}``. Behaviour follows Stripe's
test mode: ``pm_card_visa`` succeeds, ``pm_card_chargeDeclined`` answers 402 ``card_error`` and leaves
the intent in ``requires_payment_method`` with ``last_payment_error``, ``sepa_debit`` stays
``processing`` until ``settle()``. ``refund()`` marks the latest charge refunded.
"""

from __future__ import annotations

import copy
import secrets
from typing import Any
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ashre.protocol.clock import Clock, SystemClock

CURRENCIES = {"eur", "usd", "gbp", "inr"}


def _err(status: int, etype: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": {"type": etype, "message": message, **extra}}, status_code=status)


class FakeStripe:
    def __init__(self, secret_key: str = "sk_test_ashre_fake", clock: Clock | None = None) -> None:
        self.secret_key = secret_key
        self.clock = clock or SystemClock()
        self.intents: dict[str, dict[str, Any]] = {}
        self.charges: dict[str, dict[str, Any]] = {}
        self.requests: list[dict[str, Any]] = []
        self._idem: dict[str, tuple[str, int, dict[str, Any]]] = {}
        self.app = self._build()

    # ------------------------------------------------------------------ test controls

    def settle(self, pi_id: str) -> None:
        """The SEPA debit cleared: processing → succeeded."""
        pi = self.intents[pi_id]
        assert pi["status"] == "processing", pi["status"]
        pi["status"] = "succeeded"
        pi["latest_charge"] = self._charge(pi)

    def refund(self, pi_id: str, amount: int | None = None) -> None:
        pi = self.intents[pi_id]
        charge = self.charges[pi["latest_charge"]]
        charge["amount_refunded"] = pi["amount"] if amount is None else amount
        charge["refunded"] = charge["amount_refunded"] >= pi["amount"]

    def set(self, pi_id: str, **fields: Any) -> None:
        self.intents[pi_id].update(fields)

    def add_intent(self, **fields: Any) -> dict[str, Any]:
        pi = {"id": f"pi_{secrets.token_hex(12)}", "object": "payment_intent", "amount": 100, "currency": "eur",
              "status": "succeeded", "created": int(self.clock.now().timestamp()), "metadata": {},
              "transfer_data": None, "payment_method_types": ["card"], "latest_charge": None,
              "last_payment_error": None, "cancellation_reason": None, "livemode": False}
        pi.update(fields)
        self.intents[pi["id"]] = pi
        return pi

    # ------------------------------------------------------------------ internals

    def _charge(self, pi: dict[str, Any]) -> str:
        ch = {"id": f"ch_{secrets.token_hex(12)}", "object": "charge", "amount": pi["amount"], "refunded": False,
              "amount_refunded": 0, "payment_intent": pi["id"]}
        self.charges[ch["id"]] = ch
        return ch["id"]

    def _render(self, pi: dict[str, Any], expand: list[str]) -> dict[str, Any]:
        out = copy.deepcopy(pi)
        if "latest_charge" in expand and out.get("latest_charge"):
            out["latest_charge"] = copy.deepcopy(self.charges[out["latest_charge"]])
        return out

    def _authorized(self, request: Request) -> bool:
        return request.headers.get("authorization") == f"Bearer {self.secret_key}"

    def _build(self) -> FastAPI:
        app = FastAPI()

        @app.post("/v1/payment_intents")
        async def create(request: Request) -> JSONResponse:
            raw = (await request.body()).decode()
            pairs = parse_qsl(raw, keep_blank_values=True)
            self.requests.append({"method": "POST", "path": "/v1/payment_intents", "headers": dict(request.headers),
                                  "form": pairs, "raw": raw})
            if not self._authorized(request):
                return _err(401, "invalid_request_error", "Invalid API Key provided")
            if request.headers.get("content-type") != "application/x-www-form-urlencoded":
                return _err(400, "invalid_request_error", "body must be form-encoded")
            idem = request.headers.get("idempotency-key")
            if idem and idem in self._idem:
                fingerprint, status, body = self._idem[idem]
                if fingerprint != raw:
                    return _err(400, "idempotency_error",
                                "Keys for idempotent requests can only be used with the same parameters")
                return JSONResponse(body, status_code=status, headers={"Idempotent-Replayed": "true"})
            status, body = self._create(pairs)
            if idem and status < 500:
                self._idem[idem] = (raw, status, body)
            return JSONResponse(body, status_code=status)

        @app.get("/v1/payment_intents/{pi_id}")
        async def retrieve(pi_id: str, request: Request) -> JSONResponse:
            self.requests.append({"method": "GET", "path": f"/v1/payment_intents/{pi_id}",
                                  "headers": dict(request.headers), "query": list(request.query_params.multi_items())})
            if not self._authorized(request):
                return _err(401, "invalid_request_error", "Invalid API Key provided")
            pi = self.intents.get(pi_id)
            if pi is None:
                return _err(404, "invalid_request_error", f"No such payment_intent: '{pi_id}'",
                            code="resource_missing", param="intent")
            return JSONResponse(self._render(pi, request.query_params.getlist("expand[]")))

        @app.post("/v1/refunds")
        async def refund(request: Request) -> JSONResponse:
            raw = (await request.body()).decode()
            pairs = parse_qsl(raw, keep_blank_values=True)
            self.requests.append({"method": "POST", "path": "/v1/refunds", "headers": dict(request.headers),
                                  "form": pairs, "raw": raw})
            if not self._authorized(request):
                return _err(401, "invalid_request_error", "Invalid API Key provided")
            idem = request.headers.get("idempotency-key")
            if idem and idem in self._idem:
                fingerprint, status, body = self._idem[idem]
                if fingerprint != raw:
                    return _err(400, "idempotency_error", "Keys for idempotent requests can only be used with the same parameters")
                return JSONResponse(body, status_code=status, headers={"Idempotent-Replayed": "true"})
            form = dict(pairs)
            pi = self.intents.get(form.get("payment_intent", ""))
            if pi is None:
                status, body = 400, {"error": {"type": "invalid_request_error", "code": "resource_missing",
                                               "message": "No such payment_intent", "param": "payment_intent"}}
            elif not pi.get("latest_charge"):
                status, body = 400, {"error": {"type": "invalid_request_error", "code": "charge_not_refundable",
                                               "message": "This PaymentIntent has no successful charge"}}
            elif self.charges[pi["latest_charge"]]["refunded"]:
                status, body = 400, {"error": {"type": "invalid_request_error", "code": "charge_already_refunded",
                                               "message": "Charge has already been refunded."}}
            else:
                self.refund(pi["id"])
                status, body = 200, {"id": f"re_{secrets.token_hex(12)}", "object": "refund", "amount": pi["amount"],
                                     "payment_intent": pi["id"], "charge": pi["latest_charge"], "status": "succeeded",
                                     "reverse_transfer": form.get("reverse_transfer") == "true"}
            if idem:
                self._idem[idem] = (raw, status, body)
            return JSONResponse(body, status_code=status)

        return app

    def _create(self, pairs: list[tuple[str, str]]) -> tuple[int, dict[str, Any]]:
        single = dict(pairs)
        try:
            amount = int(single.get("amount", ""))
        except ValueError:
            return 400, {"error": {"type": "invalid_request_error", "message": "Missing amount", "param": "amount"}}
        if amount <= 0:
            return 400, {"error": {"type": "invalid_request_error", "message": "Invalid amount", "param": "amount"}}
        currency = single.get("currency", "")
        if currency not in CURRENCIES:
            return 400, {"error": {"type": "invalid_request_error", "message": "Invalid currency", "param": "currency"}}
        if single.get("confirm") != "true":
            return 400, {"error": {"type": "invalid_request_error", "message": "fake supports confirm=true only"}}
        destination = single.get("transfer_data[destination]")
        if not destination:
            return 400, {"error": {"type": "invalid_request_error", "message": "destination required",
                                   "param": "transfer_data[destination]"}}
        metadata = {k[len("metadata["):-1]: v for k, v in pairs if k.startswith("metadata[") and k.endswith("]")}
        types = [v for k, v in pairs if k == "payment_method_types[]"] or ["card"]
        expand = [v for k, v in pairs if k == "expand[]"]
        pi = {"id": f"pi_{secrets.token_hex(12)}", "object": "payment_intent", "amount": amount, "currency": currency,
              "status": "requires_payment_method", "created": int(self.clock.now().timestamp()), "metadata": metadata,
              "transfer_data": {"destination": destination}, "payment_method_types": types, "latest_charge": None,
              "last_payment_error": None, "cancellation_reason": None, "livemode": False}

        if "sepa_debit" in types:
            if (single.get("payment_method_data[type]") != "sepa_debit"
                    or not single.get("payment_method_data[sepa_debit][iban]")
                    or not single.get("payment_method_data[billing_details][email]")
                    or single.get("mandate_data[customer_acceptance][type]") not in ("offline", "online")):
                return 400, {"error": {"type": "invalid_request_error", "message": "incomplete sepa_debit details"}}
            pi["status"] = "processing"
        else:
            pm = single.get("payment_method")
            if pm == "pm_card_chargeDeclined":
                pi["last_payment_error"] = {"type": "card_error", "code": "card_declined",
                                            "decline_code": "generic_decline", "message": "Your card was declined."}
                self.intents[pi["id"]] = pi
                return 402, {"error": {"type": "card_error", "code": "card_declined", "decline_code": "generic_decline",
                                       "message": "Your card was declined.", "payment_intent": copy.deepcopy(pi)}}
            if pm != "pm_card_visa":
                return 400, {"error": {"type": "invalid_request_error", "message": f"No such PaymentMethod: '{pm}'",
                                       "code": "resource_missing", "param": "payment_method"}}
            pi["status"] = "succeeded"
            pi["latest_charge"] = self._charge(pi)
        self.intents[pi["id"]] = pi
        return 200, self._render(pi, expand)
