"""Run the whole ASHRE network in one process — the shared harness for end-to-end tests and demos.

``InProcessStack.start()`` builds the PSP simulator, the registry and one vendor agent per seed
catalog, mounts them on a single ``RoutingTransport`` (``http://psp.test``, ``http://registry.test``,
``http://kestrel.test``, ``http://voltline.test`` …), creates the vendors' PSP accounts, registers
every vendor with the registry and verifies it (well-known match + key challenge). Every request
between services goes over real HTTP semantics through in-process ASGI apps, so tests exercise the
actual agent-to-agent protocol without sockets.

    stack = await InProcessStack.start(clock=FrozenClock())
    records = (await stack.http.get(stack.registry_url + "/v2/vendors")).json()
    ...
    await stack.aclose()

Vendors can be given as seed ids (``"kestrel-outdoor"``) or as ready ``VendorConfig`` objects (for
small fixture catalogs).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

import httpx

from .payments.psp import PspAdmin, PspGateway, PspWallet
from .protocol.clock import Clock, SystemClock
from .psp.app import create_psp_app
from .registry.app import create_registry_app
from .testing import RoutingTransport

PSP_URL = "http://psp.test"
REGISTRY_URL = "http://registry.test"
REGISTRY_ID = "ashre-registry"
VENDOR_ADMIN_KEY = "vendor-admin-dev-key"
PSP_ADMIN_KEY = "psp-admin-dev"
DEFAULT_VENDORS = ("kestrel-outdoor", "voltline-components")

_SHORT_HOSTS = {"kestrel-outdoor": "kestrel", "voltline-components": "voltline"}


def vendor_origin(vendor_id: str) -> str:
    """In-process origin for a vendor id (``kestrel-outdoor`` → ``http://kestrel.test``)."""
    return f"http://{_SHORT_HOSTS.get(vendor_id, vendor_id)}.test"


@dataclass
class VendorHandle:
    """One running in-process vendor agent."""

    vendor_id: str
    origin: str
    app: Any
    config: Any
    admin_key: str

    @property
    def mcp_endpoint(self) -> str:
        return self.config.mcp_endpoint

    @property
    def service(self) -> Any:
        return self.app.state.service

    @property
    def admin_headers(self) -> dict[str, str]:
        return {"X-Admin-Key": self.admin_key}


@dataclass
class InProcessStack:
    """The running network. Use ``start()`` to build one; ``aclose()`` when done."""

    clock: Clock
    transport: RoutingTransport
    http: httpx.AsyncClient
    psp_app: Any
    registry_app: Any
    vendors: dict[str, VendorHandle] = field(default_factory=dict)
    psp_secrets: dict[str, str] = field(default_factory=dict, repr=False)
    """Vendor id → PSP account secret (bearer for the vendor's gateway). Test harness only."""
    psp_url: str = PSP_URL
    registry_url: str = REGISTRY_URL
    registry_id: str = REGISTRY_ID

    # ----------------------------------------------------------------- construction

    @classmethod
    async def start(
        cls,
        *,
        clock: Clock | None = None,
        vendors: Iterable[Any] = DEFAULT_VENDORS,
        verify: bool = True,
        raise_app_exceptions: bool = True,
        db_dir: str | None = None,
        txt_resolver: Any = None,
    ) -> "InProcessStack":
        """Build, wire, register and (by default) verify the whole network.

        ``vendors`` items are seed vendor ids or ``VendorConfig`` instances (catalog-profile configs get no PSP
        account). ``db_dir`` persists every service's SQLite file there instead of in memory. ``txt_resolver``
        is handed to the registry for DNS shop-ownership proofs.
        """
        from .vendor.config import VendorConfig

        clock = clock or SystemClock()
        transport = RoutingTransport(raise_app_exceptions=raise_app_exceptions)
        http = httpx.AsyncClient(transport=transport, timeout=30.0)

        def db(name: str) -> str:
            return f"{db_dir}/{name}.db" if db_dir else ":memory:"

        psp_app = create_psp_app(db("psp"), clock=clock, admin_key=PSP_ADMIN_KEY)
        transport.mount(PSP_URL, psp_app)
        # Dev harness: vendors live on *.test hosts and use derivable dev keys, so the registry is told
        # to allow private URLs and dev keys (both refused by default, PLAN §4.13.15-16).
        registry_app = create_registry_app(db("registry"), clock=clock, http_client=http, registry_id=REGISTRY_ID,
                                           allow_private_urls=True, allow_dev_keys=True, txt_resolver=txt_resolver)
        transport.mount(REGISTRY_URL, registry_app)

        stack = cls(clock=clock, transport=transport, http=http, psp_app=psp_app, registry_app=registry_app)

        for item in vendors:
            if isinstance(item, VendorConfig):
                config = item
            else:
                config = VendorConfig.from_seed(
                    str(item), vendor_origin(str(item)), admin_key=VENDOR_ADMIN_KEY, db_path=db(str(item)),
                    psp_url=PSP_URL, allow_private_callbacks=True,
                )
            stack.add_vendor_app(config, await stack._gateway_for(config))

        for handle in stack.vendors.values():
            await stack.register(handle.vendor_id, verify=verify)
        return stack

    # ----------------------------------------------------------------- helpers

    async def _gateway_for(self, config: Any) -> Any:
        """A PSP gateway on the vendor's own account, created on demand; ``None`` for the catalog profile."""
        if config.payment is None:
            return None
        account = await self.psp_admin().ensure_account(config.payment.account_id, config.name)
        secret = account["secret_key"]
        self.psp_secrets[config.vendor_id] = secret
        return PspGateway(self.psp_url, config.payment.account_id, self.http, secret)

    def add_vendor_app(self, config: Any, gateway: Any = None, keypair: Any = None) -> VendorHandle:
        """Build a vendor app for ``config``, mount it at its origin and track it (not yet registered)."""
        from .vendor.app import create_vendor_app

        # The stack is a dev/test harness: it injects the vendor's key explicitly (the derivable development
        # key for seed configs without a seed; vendors refuse to *default* to it outside dev mode, §4.13.15).
        app = create_vendor_app(config, clock=self.clock, http_client=self.http, gateway=gateway,
                                keypair=keypair or config.keypair())
        self.transport.mount(config.base_url, app)
        handle = VendorHandle(config.vendor_id, config.base_url, app, config, config.admin_key)
        self.vendors[config.vendor_id] = handle
        return handle

    def psp_admin(self) -> PspAdmin:
        return PspAdmin(self.psp_url, self.http, admin_key=PSP_ADMIN_KEY)

    def wallet(self) -> PspWallet:
        """A buyer-side ``PaymentWallet`` talking to the in-process PSP."""
        return PspWallet(self.psp_url, self.http)

    def mount(self, origin: str, app: Any) -> None:
        """Add another in-process app (e.g. the console) to the network."""
        self.transport.mount(origin, app)

    async def register(self, vendor_id: str, *, verify: bool = True) -> dict[str, Any]:
        """Register a vendor's served manifest with the registry and optionally verify it."""
        handle = self.vendors[vendor_id]
        manifest = (await self.http.get(f"{handle.origin}/.well-known/ashre.json")).raise_for_status().json()
        resp = await self.http.post(f"{self.registry_url}/v2/vendors", json=manifest)
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"registering {vendor_id} failed: {resp.status_code} {resp.text}")
        record = resp.json()
        if verify:
            vr = await self.http.post(f"{self.registry_url}/v2/vendors/{vendor_id}/verify")
            if vr.status_code != 200:
                raise RuntimeError(f"verifying {vendor_id} failed: {vr.status_code} {vr.text}")
            record = vr.json()
        return record

    async def admin(self, vendor_id: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Call a vendor's merchant admin API (``path`` starts with ``/admin``)."""
        handle = self.vendors[vendor_id]
        headers = {**handle.admin_headers, **kwargs.pop("headers", {})}
        return await self.http.request(method, f"{handle.origin}{path}", headers=headers, **kwargs)

    async def aclose(self) -> None:
        """Close the shared HTTP client and every service's SQLite store (best effort, R2-14)."""
        await self.http.aclose()
        apps = [self.psp_app, self.registry_app, *(h.app for h in self.vendors.values())]
        for app in apps:
            for name in ("service", "store", "registry", "psp"):
                obj = getattr(app.state, name, None)
                for target in (obj, getattr(obj, "store", None), getattr(obj, "db", None)):
                    close = getattr(target, "close", None)
                    if callable(close):
                        try:
                            result = close()
                            if hasattr(result, "__await__"):
                                await result
                        except Exception:
                            pass

    async def __aenter__(self) -> "InProcessStack":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()
