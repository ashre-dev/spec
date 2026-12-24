"""One-command dev stack (``ashre up``): the whole ASHRE network as separate processes on real sockets.

================  =====  ===================================================  =====================
service           port   app factory (``uvicorn --factory``)                  persistence
================  =====  ===================================================  =====================
PSP simulator     8101   ``ashre.devstack:psp_app_from_env``                   ``var/psp.db``
Registry v2       8100   ``ashre.devstack:registry_app_from_env``              ``var/registry.db``
Kestrel Outdoor   8201   ``ashre.devstack:vendor_app_from_env``                ``var/kestrel-outdoor.db``
Voltline          8202   ``ashre.devstack:vendor_app_from_env``                ``var/voltline-components.db``
Console           8000   ``ashre.console.app:create_app_from_env``             ``var/console.db``
================  =====  ===================================================  =====================

``up()`` starts the PSP and the registry, waits for their health checks, creates each vendor's PSP
account (its **secret key** goes only to that vendor process, as ``PSP_SECRET_KEY``), starts the
vendors and the console, registers and verifies both vendors with the registry, prints the URLs and
then waits. Ctrl-C stops every process (SIGTERM, then SIGKILL after a grace period).

Secrets live under ``var/keys/`` (mode 0600) and survive restarts: the vendor admin key, the PSP
admin key and one persisted Ed25519 signing seed per vendor (so vendor keys, and therefore registry
verification, survive restarts; no derivable development key is used). Vendors run with
``ASHRE_DEV_MODE=1`` and ``ALLOW_PRIVATE_CALLBACKS=1`` (everything is on localhost); the registry
is created with ``allow_private_urls=True, allow_dev_keys=True``. ``--reset`` wipes ``var/``.

The plan (ports, environment, commands) is built by ``build_plan`` without starting anything, which
is what the unit tests check.
"""

from __future__ import annotations

import inspect
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import httpx

DEFAULT_PORTS: dict[str, int] = {
    "console": 8000, "registry": 8100, "psp": 8101, "kestrel-outdoor": 8201, "voltline-components": 8202,
    "operator": 8300, "demo-shop": 8400,
}
VENDORS: tuple[str, ...] = ("kestrel-outdoor", "voltline-components")
REGISTRY_ID = "ashre-registry-dev"


# --------------------------------------------------------------------------- plan


@dataclass(frozen=True)
class ServiceSpec:
    """One process of the dev stack."""

    name: str
    port: int
    factory: str
    env: dict[str, str]
    health_path: str
    host: str = "127.0.0.1"

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def health_url(self) -> str:
        return f"{self.url}{self.health_path}"

    def command(self, python: str | None = None) -> list[str]:
        return [python or sys.executable, "-m", "uvicorn", "--factory", self.factory, "--host", self.host,
                "--port", str(self.port), "--log-level", "warning", "--no-access-log"]

    def __repr__(self) -> str:  # environments carry secrets: never print them
        return f"ServiceSpec(name={self.name!r}, port={self.port}, factory={self.factory!r})"


@dataclass
class StackSecrets:
    """Persisted dev-stack secrets (``var/keys``)."""

    vendor_admin_key: str
    psp_admin_key: str
    signing_seeds: dict[str, str]
    psp_secrets: dict[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:
        return "StackSecrets(***)"


@dataclass
class StackPlan:
    """Everything ``up()`` will start, in start order (PSP, registry, vendors, console)."""

    var_dir: Path
    host: str
    services: list[ServiceSpec]

    def service(self, name: str) -> ServiceSpec:
        return next(s for s in self.services if s.name == name)

    @property
    def urls(self) -> dict[str, str]:
        return {s.name: s.url for s in self.services}


def _secret_file(path: Path, make: Callable[[], str]) -> str:
    """Read a persisted secret, creating it (mode 0600) on first use."""
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    path.parent.mkdir(parents=True, exist_ok=True)
    value = make()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")
    return value


def load_secrets(var_dir: Path | str, vendors: Iterable[str] = VENDORS) -> StackSecrets:
    """The stack's persisted secrets under ``var_dir/keys`` (created on first use)."""
    from .protocol.crypto import b64url_encode

    keys = Path(var_dir) / "keys"
    return StackSecrets(
        vendor_admin_key=_secret_file(keys / "vendor-admin.key", lambda: secrets.token_urlsafe(24)),
        psp_admin_key=_secret_file(keys / "psp-admin.key", lambda: secrets.token_urlsafe(24)),
        signing_seeds={v: _secret_file(keys / f"{v}.seed", lambda: b64url_encode(secrets.token_bytes(32))) for v in vendors},
    )


def build_plan(var_dir: Path | str = "var", *, host: str = "127.0.0.1", ports: dict[str, int] | None = None,
               stack_secrets: StackSecrets | None = None, vendors: Iterable[str] = VENDORS) -> StackPlan:
    """The processes, ports and environments of the dev stack (nothing is started)."""
    var = Path(var_dir).resolve()
    ports = {**DEFAULT_PORTS, **(ports or {})}
    vendors = tuple(vendors)
    sec = stack_secrets or load_secrets(var, vendors)
    url = {name: f"http://{host}:{port}" for name, port in ports.items()}

    services = [
        ServiceSpec("psp", ports["psp"], "ashre.devstack:psp_app_from_env",
                    {"ASHRE_PSP_DB": str(var / "psp.db"), "ASHRE_PSP_ADMIN_KEY": sec.psp_admin_key}, "/healthz", host),
        ServiceSpec("registry", ports["registry"], "ashre.devstack:registry_app_from_env",
                    {"ASHRE_REGISTRY_DB": str(var / "registry.db"), "ASHRE_REGISTRY_ID": REGISTRY_ID,
                     "ASHRE_ALLOW_PRIVATE_URLS": "1", "ASHRE_ALLOW_DEV_KEYS": "1"}, "/healthz", host),
    ]
    for vendor in vendors:
        env = {
            "VENDOR": vendor, "PORT": str(ports[vendor]), "BASE_URL": url[vendor],
            "DB_PATH": str(var / f"{vendor}.db"), "PSP_URL": url["psp"], "ASHRE_ADMIN_KEY": sec.vendor_admin_key,
            "SIGNING_SEED": sec.signing_seeds[vendor], "ASHRE_DEV_MODE": "1", "ALLOW_PRIVATE_CALLBACKS": "1",
        }
        if vendor in sec.psp_secrets:
            env["PSP_SECRET_KEY"] = sec.psp_secrets[vendor]
        services.append(ServiceSpec(vendor, ports[vendor], "ashre.devstack:vendor_app_from_env", env, "/healthz", host))
    merchants = {v: {"origin": url[v], "admin_key": sec.vendor_admin_key} for v in vendors}
    # v0.3 draft, listing level 1: the hosted operator (every hosted shop on its own *.shops.localhost origin) and
    # Kuura Knitwear, a demo webshop to onboard with `ashre onboard http://127.0.0.1:8400`.
    services.append(ServiceSpec("operator", ports["operator"], "ashre.devstack:operator_app_from_env", {
        "ASHRE_REGISTRY_URL": url["registry"], "ASHRE_OPERATOR_DIR": str(var / "operator"),
        "ASHRE_OPERATOR_ORIGIN": f"http://{{vendor_id}}.shops.localhost:{ports['operator']}",
        "ASHRE_ALLOW_PRIVATE_URLS": "1",
    }, "/healthz", host))
    services.append(ServiceSpec("demo-shop", ports["demo-shop"], "ashre.onboard.demo_shop:create_app_from_env", {
        "DEMO_SHOP_URL": url["demo-shop"], "DEMO_SHOP_PLATFORM": "shopify",
    }, "/", host))
    services.append(ServiceSpec("console", ports["console"], "ashre.console.app:create_app_from_env", {
        "ASHRE_REGISTRY_URL": url["registry"], "ASHRE_PSP_URL": url["psp"], "ASHRE_CONSOLE_URL": url["console"],
        "ASHRE_CONSOLE_DB": str(var / "console.db"), "ASHRE_MIRROR_DB": str(var / "console-mirror.db"),
        "ASHRE_MERCHANTS": json.dumps(merchants), "ASHRE_ALLOW_PRIVATE_URLS": "1",
    }, "/api/healthz", host))
    return StackPlan(var_dir=var, host=host, services=services)


# --------------------------------------------------------------------------- app factories (uvicorn --factory)


def _flag(name: str) -> bool:
    return os.environ.get(name, "").lower() in ("1", "true", "yes")


def _supported(fn: Callable[..., Any], **kwargs: Any) -> dict[str, Any]:
    params = inspect.signature(fn).parameters
    return {k: v for k, v in kwargs.items() if k in params}


def psp_app_from_env() -> Any:
    """PSP simulator: ``ASHRE_PSP_DB``, ``ASHRE_PSP_ADMIN_KEY``."""
    from .psp.app import create_psp_app

    db = os.environ.get("ASHRE_PSP_DB", "var/psp.db")
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    return create_psp_app(db, admin_key=os.environ["ASHRE_PSP_ADMIN_KEY"])


def operator_app_from_env() -> Any:
    """Hosted operator (v0.3 draft, listing level 1): ``ASHRE_REGISTRY_URL``, ``ASHRE_OPERATOR_DIR``,
    ``ASHRE_OPERATOR_ORIGIN`` (with ``{vendor_id}``), ``ASHRE_ALLOW_PRIVATE_URLS``, ``ASHRE_OPERATOR_KEY`` (optional).
    Hosted shops saved in ``<dir>/tenants.json`` are restored on start."""
    import httpx

    from .onboard.app import HostRouter, create_operator_app
    from .onboard.operator import Operator
    from .registry.verify import url_policy

    var = Path(os.environ.get("ASHRE_OPERATOR_DIR", "var/operator"))
    var.mkdir(parents=True, exist_ok=True)
    router = HostRouter(None)
    operator = Operator(
        http=httpx.AsyncClient(timeout=30.0), registry_url=os.environ["ASHRE_REGISTRY_URL"], mount=router.mount,
        origin_template=os.environ.get("ASHRE_OPERATOR_ORIGIN", "http://{vendor_id}.shops.localhost:8300"),
        db_dir=str(var), url_check=url_policy(allow_private=_flag("ASHRE_ALLOW_PRIVATE_URLS")),
        state_path=str(var / "tenants.json"))
    router.default = create_operator_app(operator, admin_key=os.environ.get("ASHRE_OPERATOR_KEY") or None)
    operator.restore()
    return router


def registry_app_from_env() -> Any:
    """Registry: ``ASHRE_REGISTRY_DB``, ``ASHRE_REGISTRY_ID``, ``ASHRE_ALLOW_PRIVATE_URLS``, ``ASHRE_ALLOW_DEV_KEYS``."""
    from .registry.app import create_registry_app

    db = os.environ.get("ASHRE_REGISTRY_DB", "var/registry.db")
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    http = httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    return create_registry_app(db, http_client=http, registry_id=os.environ.get("ASHRE_REGISTRY_ID", REGISTRY_ID),
                               **_supported(create_registry_app, allow_private_urls=_flag("ASHRE_ALLOW_PRIVATE_URLS"),
                                            allow_dev_keys=_flag("ASHRE_ALLOW_DEV_KEYS")))


def vendor_app_from_env() -> Any:
    """A seed vendor with a persisted signing seed and its PSP account secret.

    Environment: ``VENDOR``, ``BASE_URL``, ``DB_PATH``, ``PSP_URL``, ``ASHRE_ADMIN_KEY``, ``SIGNING_SEED``,
    ``PSP_SECRET_KEY``, ``ASHRE_DEV_MODE``, ``ALLOW_PRIVATE_CALLBACKS``.
    """
    from .payments.psp import PspGateway
    from .protocol.crypto import KeyPair
    from .vendor.app import create_vendor_app
    from .vendor.config import VendorConfig

    vendor_id = os.environ["VENDOR"]
    db = os.environ.get("DB_PATH", f"var/{vendor_id}.db")
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    psp_url = os.environ["PSP_URL"]
    seed = os.environ.get("SIGNING_SEED") or None
    dev_mode = _flag("ASHRE_DEV_MODE")
    config = VendorConfig.from_seed(
        vendor_id, os.environ.get("BASE_URL", f"http://127.0.0.1:{os.environ.get('PORT', '8201')}"),
        admin_key=os.environ["ASHRE_ADMIN_KEY"], db_path=db, signing_seed_b64=seed, psp_url=psp_url,
        allow_private_callbacks=_flag("ALLOW_PRIVATE_CALLBACKS"),
    )
    extra = {k: v for k, v in {"dev_mode": dev_mode, "psp_secret_key": os.environ.get("PSP_SECRET_KEY")}.items()
             if k in VendorConfig.model_fields and v is not None}
    if extra:  # fields added by the R1 vendor changes, when present
        config = config.model_copy(update=extra)
    if seed:
        keypair = KeyPair.from_seed_b64(seed, vendor_id)
    elif dev_mode:
        keypair = KeyPair.deterministic(vendor_id)
    else:
        raise RuntimeError("SIGNING_SEED is required outside dev mode (PLAN §4.13.15)")
    http = httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    secret = os.environ.get("PSP_SECRET_KEY")
    gateway = PspGateway(psp_url, config.payment.account_id, http, secret) if secret else None
    return create_vendor_app(config, http_client=http, keypair=keypair,
                             **({"gateway": gateway} if gateway is not None else {}))


# --------------------------------------------------------------------------- running


class StackError(RuntimeError):
    """The dev stack could not start."""


def reset(var_dir: Path | str = "var") -> bool:
    """Delete ``var_dir`` (all SQLite files, logs and persisted keys). Returns True if it existed."""
    path = Path(var_dir)
    if not path.exists():
        return False
    shutil.rmtree(path)
    return True


class DevStack:
    """Starts, supervises and stops the processes of a ``StackPlan``."""

    def __init__(self, plan: StackPlan, *, out: Callable[[str], None] = print, python: str | None = None,
                 health_timeout: float = 60.0) -> None:
        self.plan = plan
        self.out = out
        self.python = python or sys.executable
        self.health_timeout = health_timeout
        self.procs: dict[str, subprocess.Popen[bytes]] = {}
        self._logs: dict[str, Any] = {}

    def _log_path(self, name: str) -> Path:
        return self.plan.var_dir / "logs" / f"{name}.log"

    def start(self, spec: ServiceSpec) -> None:
        log_path = self._log_path(spec.name)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(log_path, "ab")  # noqa: SIM115 — kept open for the process lifetime
        self._logs[spec.name] = log
        env = {**os.environ, **spec.env, "PYTHONUNBUFFERED": "1"}
        self.procs[spec.name] = subprocess.Popen(spec.command(self.python), env=env, stdout=log, stderr=subprocess.STDOUT,
                                                 cwd=os.getcwd(), start_new_session=True)

    def wait_healthy(self, specs: Iterable[ServiceSpec]) -> None:
        deadline = time.monotonic() + self.health_timeout
        pending = list(specs)
        with httpx.Client(timeout=2.0) as client:
            while pending:
                for spec in list(pending):
                    proc = self.procs.get(spec.name)
                    if proc is not None and proc.poll() is not None:
                        raise StackError(f"{spec.name} exited with code {proc.returncode}; see {self._log_path(spec.name)}\n"
                                         f"{self._tail(spec.name)}")
                    try:
                        if client.get(spec.health_url).status_code == 200:
                            pending.remove(spec)
                    except httpx.HTTPError:
                        pass
                if pending:
                    if time.monotonic() > deadline:
                        raise StackError(f"timed out waiting for {', '.join(s.name for s in pending)}")
                    time.sleep(0.2)

    def _tail(self, name: str, lines: int = 15) -> str:
        try:
            return "\n".join(self._log_path(name).read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
        except OSError:
            return ""

    def create_psp_accounts(self, stack_secrets: StackSecrets) -> dict[str, str]:
        """Create (idempotently) each vendor's PSP account and return its secret key."""
        from .seed import load_catalog

        psp = self.plan.service("psp")
        out: dict[str, str] = {}
        with httpx.Client(timeout=5.0) as client:
            for vendor in (s.name for s in self.plan.services if s.factory.endswith("vendor_app_from_env")):
                profile = load_catalog(vendor).profile
                resp = client.post(f"{psp.url}/v1/accounts", json={"account_id": profile.account_id, "display_name": profile.name},
                                   headers={"X-Psp-Admin": stack_secrets.psp_admin_key})
                if resp.status_code not in (200, 201):
                    raise StackError(f"creating the PSP account for {vendor} failed: HTTP {resp.status_code}")
                secret = resp.json().get("secret_key")
                if secret:
                    out[vendor] = secret
        return out

    def register_vendors(self) -> list[dict[str, Any]]:
        """Register each vendor's served manifest with the registry and verify it."""
        registry = self.plan.service("registry")
        records = []
        with httpx.Client(timeout=15.0) as client:
            for spec in (s for s in self.plan.services if s.factory.endswith("vendor_app_from_env")):
                manifest = client.get(f"{spec.url}/.well-known/ashre.json").raise_for_status().json()
                resp = client.post(f"{registry.url}/v2/vendors", json=manifest)
                if resp.status_code not in (200, 201):
                    raise StackError(f"registering {spec.name} failed: HTTP {resp.status_code} {resp.text[:300]}")
                verify = client.post(f"{registry.url}/v2/vendors/{spec.name}/verify")
                if verify.status_code != 200:
                    raise StackError(f"verifying {spec.name} failed: HTTP {verify.status_code} {verify.text[:300]}")
                records.append(verify.json())
        return records

    def stop(self, grace: float = 5.0) -> None:
        """SIGTERM every process (newest first), then SIGKILL whatever is still running."""
        for name, proc in reversed(list(self.procs.items())):
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    proc.terminate()
        deadline = time.monotonic() + grace
        for proc in self.procs.values():
            try:
                proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except (subprocess.TimeoutExpired, KeyboardInterrupt):  # a second Ctrl-C: stop waiting, force it
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    proc.kill()
                proc.wait()
        for log in self._logs.values():
            log.close()
        self.procs.clear()
        self._logs.clear()

    def running(self) -> bool:
        return bool(self.procs) and all(p.poll() is None for p in self.procs.values())


def up(var_dir: Path | str = "var", *, do_reset: bool = False, host: str = "127.0.0.1",
       ports: dict[str, int] | None = None, out: Callable[[str], None] = print, block: bool = True) -> DevStack:
    """Start the dev stack. With ``block`` (the CLI), wait until Ctrl-C, then stop everything."""
    if do_reset and reset(var_dir):
        out(f"Reset: removed {Path(var_dir).resolve()}")
    Path(var_dir).mkdir(parents=True, exist_ok=True)
    stack_secrets = load_secrets(var_dir)
    plan = build_plan(var_dir, host=host, ports=ports, stack_secrets=stack_secrets)
    stack = DevStack(plan, out=out)
    try:
        out("Starting the PSP simulator and the registry…")
        stack.start(plan.service("psp"))
        stack.start(plan.service("registry"))
        stack.wait_healthy([plan.service("psp"), plan.service("registry")])
        stack_secrets.psp_secrets = stack.create_psp_accounts(stack_secrets)
        plan = build_plan(var_dir, host=host, ports=ports, stack_secrets=stack_secrets)  # vendors get PSP secrets
        stack.plan = plan
        out("Starting the vendor agents and the console…")
        vendor_specs = [s for s in plan.services if s.factory.endswith("vendor_app_from_env")]
        extra_specs = [s for s in plan.services if s.name in ("operator", "demo-shop")]
        for spec in vendor_specs + extra_specs:
            stack.start(spec)
        stack.start(plan.service("console"))
        stack.wait_healthy(vendor_specs + extra_specs + [plan.service("console")])
        out("Registering and verifying the vendors with the registry…")
        records = stack.register_vendors()
    except BaseException:
        stack.stop()
        raise
    width = max(len(s.name) for s in plan.services)
    out("")
    out("ASHRE dev stack is up:")
    for spec in plan.services:
        label = {"console": "console (open this)", "psp": "psp simulator", "operator": "operator (hosting)",
                 "demo-shop": "demo webshop"}.get(spec.name, spec.name)
        out(f"  {label:<{width + 14}} {spec.url}")
    out("")
    for record in records:
        catalog = record.get("catalog") or {}
        out(f"  ✓ {record['manifest']['name']} verified · catalog v{catalog.get('version')} · {catalog.get('product_count')} products")
    shop = next((sp.url for sp in plan.services if sp.name == "demo-shop"), None)
    if shop:
        out(f"\n  Onboard the demo webshop in seconds:  uv run ashre onboard {shop} --ships-to FI,SE")
    out(f"\n  Data and logs: {plan.var_dir}   ·   Ctrl-C stops everything")
    if not block:
        return stack
    try:
        while stack.running():
            time.sleep(0.5)
        crashed = [n for n, p in stack.procs.items() if p.poll() is not None]
        out(f"\n{', '.join(crashed)} stopped unexpectedly; see {plan.var_dir / 'logs'}. Stopping the stack…")
    except KeyboardInterrupt:
        out("\nStopping the ASHRE dev stack…")
    finally:
        stack.stop()
        out("Stopped.")
    return stack
