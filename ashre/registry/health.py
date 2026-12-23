"""Live vendor health probes over MCP (``initialize`` + ``ping``).

* ``healthy``     — both calls answered with 2xx JSON-RPC results.
* ``degraded``    — the endpoint answered, but with a JSON-RPC error, a non-2xx status or a
  non-JSON body.
* ``unreachable`` — transport failure (connection refused, DNS, timeout), or the endpoint failed the
  outbound URL policy (``detail`` starts with ``unsafe_url``) and was never contacted.

``latency_ms`` is wall-clock time for ``initialize`` + ``ping``; ``checked_at`` comes from the
injected clock. The HTTP client must not follow redirects (the registry app enforces this).
"""

from __future__ import annotations

import time

import httpx

from .. import __version__
from ..mcp import McpClient, McpError, McpTransportError, WireRecord
from ..protocol.clock import Clock, utc_iso
from ..protocol.models import HealthReport
from .verify import UrlCheck, VerificationFailed

PROBE_TIMEOUT_SECONDS = 5.0


async def probe_health(endpoint: str, http: httpx.AsyncClient, clock: Clock, *,
                       timeout: float = PROBE_TIMEOUT_SECONDS, url_check: UrlCheck | None = None) -> HealthReport:
    """Probe ``endpoint`` and classify the result. Never raises."""
    if url_check is not None:
        try:
            await url_check(endpoint)
        except VerificationFailed as refused:
            return HealthReport(status="unreachable", latency_ms=None, checked_at=utc_iso(clock.now()),
                                detail=str(refused))
    statuses: list[int | None] = []

    def on_wire(record: WireRecord) -> None:
        statuses.append(record.http_status)

    client = McpClient(endpoint, http, client_name="ashre-registry", client_version=__version__,
                       on_wire=on_wire, timeout=timeout, clock=clock)
    started = time.perf_counter()

    def report(status: str, detail: str | None, *, latency: bool = True) -> HealthReport:
        elapsed = round((time.perf_counter() - started) * 1000, 2) if latency else None
        return HealthReport(status=status, latency_ms=elapsed, checked_at=utc_iso(clock.now()), detail=detail)

    try:
        await client.initialize()
        await client.ping()
    except McpTransportError as exc:
        if exc.http_status is None:
            return report("unreachable", str(exc), latency=False)
        return report("degraded", f"HTTP {exc.http_status}: {exc}")
    except McpError as exc:
        return report("degraded", f"protocol error: {exc}")
    except Exception as exc:  # an in-process vendor crashing mid-request
        return report("degraded", f"vendor error: {type(exc).__name__}")
    else:
        bad = [s for s in statuses if s is None or not 200 <= s < 300]
        if bad:
            return report("degraded", f"non-2xx responses: {bad}")
        return report("healthy", None)
    finally:
        try:
            await client.close()
        except Exception:  # best effort session cleanup
            pass
