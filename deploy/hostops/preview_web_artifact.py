"""Stage this file as entry.py in an exact immutable Preview Web artifact."""
import os

import uvicorn

from app.main import app


def main():
    if os.environ.get("APP_BASE_PREVIEW") != "1":
        raise PermissionError("immutable entry supports only Preview")
    # 18081 is reserved for an isolated acceptance fixture. The protected
    # service entry presets 18000 and ignores ambient configuration.
    port = os.environ.get("APP_PREVIEW_WEB_PORT", "")
    if port not in ("18000", "18081"):
        raise ValueError("invalid Preview listener")
    uvicorn.run(app, host="127.0.0.1", port=int(port), workers=1,
                timeout_graceful_shutdown=5, forwarded_allow_ips="127.0.0.1")


if __name__ == "__main__":
    main()
