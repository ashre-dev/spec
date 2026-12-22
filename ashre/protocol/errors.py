"""Error codes and exceptions shared by every ASHRE service.

Tool-level failures travel as ``{"error": {"code", "message", "details"}}`` (MCP ``isError``
results) or as REST error bodies. HTTP 402 is reserved for paid access.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    INVALID_REQUEST = "invalid_request"
    NOT_FOUND = "not_found"
    ACCESS_DENIED = "access_denied"
    UNAUTHORIZED = "unauthorized"
    CONFLICT = "conflict"
    PAYMENT_REQUIRED = "payment_required"
    QUOTE_REJECTED = "quote_rejected"
    QUOTE_EXPIRED = "quote_expired"
    QUOTE_NOT_FOUND = "quote_not_found"
    INSUFFICIENT_STOCK = "insufficient_stock"
    NOT_PURCHASABLE = "not_purchasable"
    SHIPS_TO_UNSUPPORTED = "ships_to_unsupported"
    RESERVATION_EXPIRED = "reservation_expired"
    RESERVATION_NOT_FOUND = "reservation_not_found"
    PAYMENT_INVALID = "payment_invalid"
    PAYMENT_NOT_SETTLED = "payment_not_settled"
    PAYMENT_REUSED = "payment_reused"
    PAYMENT_FAILED = "payment_failed"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    RATE_LIMITED = "rate_limited"
    VERIFICATION_FAILED = "verification_failed"
    UNAVAILABLE = "unavailable"
    INTERNAL_ERROR = "internal_error"


HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.INVALID_REQUEST: 400,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.ACCESS_DENIED: 403,
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.CONFLICT: 409,
    ErrorCode.PAYMENT_REQUIRED: 402,
    ErrorCode.QUOTE_REJECTED: 422,
    ErrorCode.QUOTE_EXPIRED: 410,
    ErrorCode.QUOTE_NOT_FOUND: 404,
    ErrorCode.INSUFFICIENT_STOCK: 409,
    ErrorCode.NOT_PURCHASABLE: 409,
    ErrorCode.SHIPS_TO_UNSUPPORTED: 422,
    ErrorCode.RESERVATION_EXPIRED: 410,
    ErrorCode.RESERVATION_NOT_FOUND: 404,
    ErrorCode.PAYMENT_INVALID: 400,
    ErrorCode.PAYMENT_NOT_SETTLED: 409,
    ErrorCode.PAYMENT_REUSED: 409,
    ErrorCode.PAYMENT_FAILED: 422,
    ErrorCode.IDEMPOTENCY_CONFLICT: 409,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.VERIFICATION_FAILED: 422,
    ErrorCode.UNAVAILABLE: 503,
    ErrorCode.INTERNAL_ERROR: 500,
}


class JsonRpcCode:
    """JSON-RPC 2.0 error codes used on the MCP transport."""

    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603
    SESSION_NOT_FOUND = -32001
    PAYMENT_REQUIRED = -32040


class AshreError(Exception):
    """A business error with a stable ``code``, human ``message`` and structured ``details``."""

    def __init__(self, code: ErrorCode | str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        # Known codes become ErrorCode members; unknown strings are kept as-is (forward compatible).
        self.code: ErrorCode | str = ErrorCode(code) if code in ErrorCode._value2member_map_ else str(code)
        self.message = message
        self.details = details or {}

    @property
    def http_status(self) -> int:
        return HTTP_STATUS.get(self.code, 400) if isinstance(self.code, ErrorCode) else 400

    def to_dict(self) -> dict[str, Any]:
        return {"code": str(self.code), "message": self.message, "details": self.details}

    def __repr__(self) -> str:
        return f"AshreError({str(self.code)!r}, {self.message!r})"


class PaymentRequiredError(AshreError):
    """Raised by an authorizer when a gated tool needs paid access. Carries the 402 challenge."""

    def __init__(self, challenge: dict[str, Any], message: str = "Payment Required") -> None:
        super().__init__(ErrorCode.PAYMENT_REQUIRED, message, {"challenge": challenge})
        self.challenge = challenge


class SignatureInvalid(Exception):
    """A signed object failed verification."""
