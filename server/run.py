"""Start the SaveSync server, optionally with TLS.

  SAVESYNC_HOST / SAVESYNC_PORT     bind address (default 0.0.0.0:8420)
  SAVESYNC_TLS_CERT / SAVESYNC_TLS_KEY
      PEM certificate and key. When both are set the server speaks HTTPS
      directly; otherwise put it behind a TLS reverse proxy or a VPN.
"""
import os

import uvicorn

if __name__ == "__main__":
    cert = os.environ.get("SAVESYNC_TLS_CERT") or None
    key = os.environ.get("SAVESYNC_TLS_KEY") or None
    if bool(cert) != bool(key):
        raise SystemExit("Set both SAVESYNC_TLS_CERT and SAVESYNC_TLS_KEY, or neither")
    uvicorn.run(
        "app:app",
        host=os.environ.get("SAVESYNC_HOST", "0.0.0.0"),
        port=int(os.environ.get("SAVESYNC_PORT", "8420")),
        ssl_certfile=cert,
        ssl_keyfile=key,
        proxy_headers=False,      # don't trust X-Forwarded-For unless you configure a proxy
        server_header=False,
        timeout_keep_alive=10,
        limit_concurrency=64,
    )
