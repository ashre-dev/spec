"""ASHRE conformance kit: check a live vendor agent against spec/ashre-v0.2.md §14.

    from ashre.conformance import run_conformance
    report = await run_conformance("http://localhost:8202/mcp", http, wallet=wallet)
    print(report.to_markdown(), report.summary())

``main(argv)`` backs the ``ashre conformance <mcp_url>`` CLI.
"""

from .kit import Kit, main, run_conformance
from .report import CheckResult, ConformanceReport
from .requirements import REQUIREMENTS

__all__ = ["run_conformance", "main", "Kit", "ConformanceReport", "CheckResult", "REQUIREMENTS"]
