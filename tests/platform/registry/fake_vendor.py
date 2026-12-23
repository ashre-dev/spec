"""A configurable test double of an ASHRE v0.2 vendor origin (PLAN §4.3, §4.4).

Serves ``/mcp`` (``McpServer`` with ``catalog_info``; ``ping`` is built in), ``/.well-known/ashre.json``
and ``/.well-known/ashre/challenge`` (signed with ``ashre.testing.test_keypair(vendor_id)``). Knobs
let a test make it misbehave in exactly one way.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from ashre.mcp import McpServer
from ashre.protocol import models as m
from ashre.protocol.clock import Clock, utc_iso
from ashre.protocol.crypto import KeyPair
from ashre.protocol.tools import TOOLS
from ashre.testing import test_keypair


class FakeVendor:
    def __init__(
        self,
        vendor_id: str,
        origin: str,
        clock: Clock,
        *,
        name: str | None = None,
        description: str = "",
        categories: list[str] | None = None,
        ships_to: list[str] | None = None,
        currency: str = "EUR",
        product_count: int = 120,
    ) -> None:
        self.vendor_id = vendor_id
        self.origin = origin
        self.clock = clock
        self.key: KeyPair = test_keypair(vendor_id)
        self.endpoint_override: str | None = None
        self.fields: dict[str, Any] = {
            "name": name or vendor_id.replace("-", " ").title(),
            "description": description,
            "categories": categories or ["general"],
            "ships_to": ships_to or ["FI"],
            "currency": currency,
        }
        self.catalog_version = 1
        self.catalog_updated_at = utc_iso(clock.now())
        self.product_count = product_count
        # --- misbehaviour knobs
        self.well_known_patch: dict[str, Any] = {}
        self.well_known_status = 200
        self.well_known_raw: bytes | None = None
        self.signing_key: KeyPair = self.key
        self.challenge_patch: dict[str, Any] = {}
        self.post_sign_patch: dict[str, Any] = {}
        self.echo_nonce: str | None = None
        self.signed_at_offset = 0.0
        self.sign_challenge = True
        self.mcp_status: int | None = None
        self.after_well_known: Any = None  # callable run after serving the well-known file (e.g. "restart")
        self.nonces: list[str] = []
        self.audiences: list[str | None] = []
        self.app = self._build()

    @property
    def mcp_endpoint(self) -> str:
        """The endpoint from the vendor's own configuration (``endpoint_override`` simulates a move)."""
        return self.endpoint_override or f"{self.origin}/mcp"

    def catalog(self) -> dict[str, Any]:
        return {"version": self.catalog_version, "product_count": self.product_count,
                "active_count": self.product_count, "digest": "sha256:" + f"{self.catalog_version:064x}",
                "updated_at": self.catalog_updated_at}

    def manifest(self, **overrides: Any) -> dict[str, Any]:
        """The vendor's true manifest JSON (what it registers by default)."""
        cur = self.fields["currency"]
        body = {
            "schema_version": "0.2.0",
            "vendor_id": self.vendor_id,
            **self.fields,
            "mcp_endpoint": self.mcp_endpoint,
            "access": {"price": "0.05", "currency": cur, "token_ttl_seconds": 3600},
            "payment": {"provider": "ashre-pay-sim", "account_id": f"acct_{self.vendor_id.replace('-', '_')}",
                        "methods": ["card", "bank_transfer"], "psp_url": "http://psp.test"},
            "public_key": self.key.public_jwk(),
            "catalog": self.catalog(),
            "contact_email": f"ops@{self.vendor_id}.example",
            "verified": False,
        }
        body.update(overrides)
        return body

    def rotate_key(self, label: str = "rotated") -> KeyPair:
        """The vendor switches keys on its origin (registry still holds the old one)."""
        return self.use_key(test_keypair(self.vendor_id, label))

    def use_key(self, key: KeyPair) -> KeyPair:
        """Publish and sign with ``key`` from now on."""
        self.key = key
        self.signing_key = key
        return key

    def _build(self) -> FastAPI:
        server = McpServer(name=self.vendor_id, version="0.2.0",
                           experimental={"ashre": {"version": "0.2.0", "vendor_id": self.vendor_id}})

        @server.tool(TOOLS["catalog_info"])
        async def catalog_info(params, ctx):
            return m.CatalogInfo(vendor_id=self.vendor_id, name=self.fields["name"], currency=self.fields["currency"],
                                 ships_to=self.fields["ships_to"], catalog=m.CatalogStats(**self.catalog()),
                                 access=m.AccessTerms(price="0.05", currency=self.fields["currency"]),
                                 payment=m.PaymentTerms(account_id="acct_x"), policies=m.Policies())

        app = FastAPI()

        @app.middleware("http")
        async def broken_mcp(request: Request, call_next):
            if request.url.path == "/mcp" and self.mcp_status is not None:
                return PlainTextResponse("upstream exploded", status_code=self.mcp_status)
            return await call_next(request)

        app.include_router(server.router("/mcp"))

        @app.get("/.well-known/ashre.json")
        async def well_known() -> Response:
            if self.after_well_known is not None:
                self.after_well_known()
            if self.well_known_raw is not None:
                return Response(self.well_known_raw, media_type="application/json", status_code=self.well_known_status)
            body = self.manifest(**self.well_known_patch)
            return JSONResponse(body, status_code=self.well_known_status)

        @app.post("/.well-known/ashre/challenge")
        async def challenge(req: m.ChallengeRequest) -> JSONResponse:
            self.nonces.append(req.nonce)
            self.audiences.append(req.audience)
            signed_at = self.clock.now() + timedelta(seconds=self.signed_at_offset)
            # mcp_endpoint comes from the vendor's own configuration, never from the request (PLAN §4.3).
            body: dict[str, Any] = {"object": "challenge_response", "vendor_id": self.vendor_id,
                                    "nonce": self.echo_nonce or req.nonce, "purpose": "ashre-registry-verification",
                                    "mcp_endpoint": self.mcp_endpoint, "audience": req.audience,
                                    "signed_at": utc_iso(signed_at)}
            body.update(self.challenge_patch)
            if self.sign_challenge:
                body = self.signing_key.sign(body)
            body.update(self.post_sign_patch)
            return JSONResponse(body)

        return app
