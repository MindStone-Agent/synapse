"""Whether a request or socket arrived over a protected transport (synapse#31)."""

from __future__ import annotations

import ipaddress

from starlette.requests import HTTPConnection


def secure_transport(conn: HTTPConnection) -> bool:
    """Over TLS (https, or wss for the socket), or a direct loopback client.

    "Over TLS" is the scheme uvicorn derives from X-Forwarded-Proto, which it
    takes only from the proxies in --forwarded-allow-ips (scripts/entrypoint.sh);
    Caddy sets that header itself. Loopback counts only with no X-Forwarded-*
    header: through a proxy, client.host is what X-Forwarded-For said, not who
    connected."""
    if conn.url.scheme in ("https", "wss"):
        return True
    if "x-forwarded-for" in conn.headers or "x-forwarded-proto" in conn.headers:
        return False
    host = conn.client.host if conn.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
