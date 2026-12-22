"""``HostError``: a console failure reported with the ASHRE error envelope."""

from __future__ import annotations

from typing import Any

from ..protocol.errors import HTTP_STATUS, ErrorCode


class HostError(Exception):
    """A failure the API answers with ``{"error": {code, message, details}}`` and ``status``."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None,
                 status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.status = status or (HTTP_STATUS.get(ErrorCode(code), 400) if code in ErrorCode._value2member_map_ else 400)

    def body(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}
