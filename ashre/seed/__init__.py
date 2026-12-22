"""Seed catalogs for the reference vendors.

* ``available_vendors()`` — vendor ids with a seed.
* ``load_catalog(vendor_id) -> SeedCatalog`` — from ``data/<vendor_id>.json`` if present, else from
  a generator module ``ashre.seed.<vendor_id with '-' → '_'>`` exposing ``build_catalog()``.
* ``ashre.seed.scenarios.refresh_plan(vendor_id, products)`` — lifecycle demo plans.

Datasets and generators are authored by the design agent; this loader is part of the contract.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
from functools import lru_cache
from pathlib import Path

from .models import LifecycleOp, PriceChange, RefreshPlan, SeedCatalog, ShippingPolicy, VendorProfile, VolumeTier

__all__ = ["available_vendors", "load_catalog", "SeedCatalog", "VendorProfile", "ShippingPolicy", "VolumeTier",
           "RefreshPlan", "PriceChange", "LifecycleOp"]

DATA_DIR = Path(__file__).parent / "data"
_GENERATOR_VENDORS = ("voltline-components",)


def available_vendors() -> list[str]:
    found = {p.stem for p in DATA_DIR.glob("*.json")}
    for vendor_id in _GENERATOR_VENDORS:
        if importlib.util.find_spec(f"{__name__}.{vendor_id.replace('-', '_')}") is not None:
            found.add(vendor_id)
    return sorted(found)


@lru_cache(maxsize=None)
def load_catalog(vendor_id: str) -> SeedCatalog:
    path = DATA_DIR / f"{vendor_id}.json"
    if path.exists():
        return SeedCatalog.model_validate(json.loads(path.read_text(encoding="utf-8")))
    module_name = f"{__name__}.{vendor_id.replace('-', '_')}"
    if importlib.util.find_spec(module_name) is None:
        raise KeyError(f"no seed catalog for vendor {vendor_id!r}; available: {available_vendors()}")
    module = importlib.import_module(module_name)
    catalog = module.build_catalog()
    return catalog if isinstance(catalog, SeedCatalog) else SeedCatalog.model_validate(catalog)
