"""Discovery endpoints: the vendor manifest, the registry key challenge and liveness (PLAN §4.3)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from ..protocol.models import ChallengeRequest
from .service import VendorService


def well_known_router(service: VendorService) -> APIRouter:
    """``/.well-known/ashre.json``, ``/.well-known/ashre/challenge`` and ``/healthz``."""
    r = APIRouter()

    @r.get("/.well-known/ashre.json")
    async def manifest() -> dict[str, Any]:
        return service.manifest().model_dump(mode="json")

    @r.post("/.well-known/ashre/challenge")
    async def challenge(body: ChallengeRequest) -> dict[str, Any]:
        return service.challenge_response(body.nonce, body.audience)

    @r.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "vendor_id": service.config.vendor_id, "catalog_version": service.catalog.version()}

    return r
