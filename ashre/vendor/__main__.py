"""Run one vendor agent: ``VENDOR=kestrel-outdoor ASHRE_ADMIN_KEY=... python -m ashre.vendor``.

See ``ashre.vendor.app.create_app_from_env`` for the environment variables.
"""

from __future__ import annotations

import os


def main() -> None:
    """Serve the vendor named by ``VENDOR`` on ``PORT`` (default 8201)."""
    import uvicorn

    uvicorn.run("ashre.vendor.app:create_app_from_env", factory=True, host=os.environ.get("HOST", "127.0.0.1"),
                port=int(os.environ.get("PORT", "8201")))


if __name__ == "__main__":
    main()
