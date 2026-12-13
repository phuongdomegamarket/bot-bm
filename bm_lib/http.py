"""Shared aiohttp transport settings for MB Bank endpoints."""

from __future__ import annotations

import ssl
from typing import Any, Mapping, Optional

import aiohttp
import certifi


def create_mb_ssl_context() -> ssl.SSLContext:
    """Create the TLS context verified against the MB Bank web endpoints.

    Do not call ``set_alpn_protocols`` here: aiohttp's default SSL context
    advertises HTTP/1.1 through ALPN, while the working requests/urllib3
    connection does not negotiate ALPN.
    """
    return ssl.create_default_context(cafile=certifi.where())


def create_mb_connector(**kwargs: Any) -> aiohttp.TCPConnector:
    """Create a connector that closes each TCP connection after its response."""
    # ``force_close`` and ``keepalive_timeout`` are mutually exclusive in
    # aiohttp: passing both raises ValueError at connector construction time.
    kwargs.pop("keepalive_timeout", None)
    kwargs["ssl"] = create_mb_ssl_context()
    kwargs["force_close"] = True
    return aiohttp.TCPConnector(**kwargs)


def create_mb_session(
    *,
    timeout: Optional[Any] = None,
    cookie_jar: Optional[Any] = None,
    headers: Optional[Mapping[str, str]] = None,
    connector_kwargs: Optional[Mapping[str, Any]] = None,
    **kwargs: Any,
) -> aiohttp.ClientSession:
    """Create an MB Bank session with the verified TLS/connection settings.

    The session can still be long-lived to retain load-balancer cookies;
    ``force_close`` only prevents reuse of its underlying TCP connections.
    """
    session_headers = dict(headers or {})
    session_headers["Connection"] = "close"

    kwargs["connector"] = create_mb_connector(**dict(connector_kwargs or {}))
    kwargs["headers"] = session_headers
    if timeout is not None:
        kwargs["timeout"] = timeout
    if cookie_jar is not None:
        kwargs["cookie_jar"] = cookie_jar
    return aiohttp.ClientSession(**kwargs)
