"""ASHRE vendor agent: catalog engine, product lifecycle, MCP commerce tools and admin API.

    from ashre.vendor import VendorConfig, create_vendor_app
    app = create_vendor_app(VendorConfig.from_seed("kestrel-outdoor", "http://kestrel.test", admin_key="..."))

Modules: ``config`` (VendorConfig), ``store`` (SQLite), ``search`` (scoring), ``lifecycle``
(rules), ``policy`` (shipping, volume discounts), ``catalog`` (content, versioning, feed),
``service`` (access, quotes, reservations, checkout, orders, refunds), ``scenarios`` (merchant demo
scenarios such as ``seasonal-refresh``), ``mcp_tools``, ``admin``, ``well_known``, ``app`` (factory).
"""

from .app import create_vendor_app
from .config import VendorConfig
from .service import AccessContext, VendorService

__all__ = ["create_vendor_app", "VendorConfig", "VendorService", "AccessContext"]
