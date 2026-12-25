"""Onboarding a webshop in seconds (v0.3, listing level 1): catalog importers, the hosted operator and a demo
shop. See ``planning/v0.3-onboarding.md``."""

from .importers import ImportedShop, ImportFailed, import_shop

__all__ = ["ImportFailed", "ImportedShop", "import_shop"]
