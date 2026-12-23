"""Merchant demo scenarios behind ``POST /admin/scenarios/{name}`` (console-ux §6.6, §12.7).

``seasonal-refresh`` computes ``ashre.seed.scenarios.refresh_plan(vendor_id, current products)``
against the **live** catalog and, unless ``dry_run``, applies it through ``Catalog.apply_plan``
(additions → price changes → deprecations → discontinuations, one versioned event per change).

Because the plan is recomputed from the current catalog every time, re-running it is always
valid: additions already present, products already retired and successors are skipped, so a
second apply adds no products and retires nothing again (the seed generator may still pick fresh
price changes).
"""

from __future__ import annotations

from typing import Any, Callable

from ..protocol.errors import AshreError, ErrorCode
from ..seed.models import RefreshPlan
from .catalog import Catalog

SEASONAL_REFRESH = "seasonal-refresh"

_SNAPSHOT_FIELDS = ("sku", "status", "price", "category", "family", "replaced_by")


def plan_counts(plan: RefreshPlan) -> dict[str, int]:
    """Operation counts of a plan, in the shape the console shows."""
    return {"additions": len(plan.additions), "price_changes": len(plan.price_changes),
            "deprecations": len(plan.deprecations), "discontinuations": len(plan.discontinuations)}


def seasonal_refresh_plan(catalog: Catalog) -> RefreshPlan:
    """The vendor's seasonal refresh plan computed against its current catalog (``not_found`` if none)."""
    from ..seed.scenarios import refresh_plan

    snapshot = [{k: row.get(k) for k in _SNAPSHOT_FIELDS} for row in catalog.rows()]
    try:
        return refresh_plan(catalog.config.vendor_id, snapshot)
    except KeyError:
        raise AshreError(ErrorCode.NOT_FOUND, f"no {SEASONAL_REFRESH} scenario for {catalog.config.vendor_id}",
                         {"scenario": SEASONAL_REFRESH, "vendor_id": catalog.config.vendor_id}) from None


def seasonal_refresh(catalog: Catalog, *, dry_run: bool) -> dict[str, Any]:
    """Dry run: plan name and counts, nothing changes. Apply: also ``catalog_before``/``catalog``
    (``CatalogStats``) and the per-operation ``result`` of ``apply_plan``."""
    plan = seasonal_refresh_plan(catalog)
    out: dict[str, Any] = {"scenario": SEASONAL_REFRESH, "name": plan.name, "dry_run": dry_run,
                           "counts": plan_counts(plan)}
    if dry_run:
        return out
    before = catalog.stats().model_dump(mode="json")
    applied = catalog.apply_plan(plan)
    out["catalog_before"] = before
    out["catalog"] = catalog.stats().model_dump(mode="json")
    out["result"] = {k: applied[k] for k in ("added", "price_changed", "deprecated", "discontinued", "unchanged",
                                             "errors", "counts")}
    return out


SCENARIOS: dict[str, Callable[..., dict[str, Any]]] = {SEASONAL_REFRESH: seasonal_refresh}


def run_scenario(catalog: Catalog, name: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Run scenario ``name``; unknown names → ``not_found``."""
    runner = SCENARIOS.get(name)
    if runner is None:
        raise AshreError(ErrorCode.NOT_FOUND, f"unknown scenario {name!r}",
                         {"scenario": name, "available": sorted(SCENARIOS)})
    return runner(catalog, dry_run=dry_run)
