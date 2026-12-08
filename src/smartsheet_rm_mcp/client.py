"""Smartsheet Resource Management (10,000ft) REST API Client (async).

Covers part of the Resource Management API v1 for these areas (not every documented
operation; see scripts/check_openapi_drift.py):
- Time Tracking & Timesheet Reconciliation
- Projects, Phases & Milestones
- Resource Scheduling & Allocations
- Users, Roles, Disciplines & Capacity
- Clients & Contacts
- Leaves, Holidays & PTO
- Expenses & Expense Categories
- Tags & Custom Fields

46 of the routes called here are in neither Smartsheet's Resource Management API reference
(https://developers.smartsheet.com/api/resource_management/openapi) nor the archived 10,000ft
API docs (https://github.com/10Kft/10kft-api). Their methods say so in their docstrings, and
README.md lists them with the documented equivalents where one exists.
"""

from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import os
import random
import re
import socket
import ssl
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal
from urllib.parse import parse_qs, quote, urlparse

import httpcore
import httpx
from httpx import Response

from smartsheet_rm_mcp import __version__

from .errors import SmartsheetRMAPIError, redact_message, remember_token_values

JSONValue = dict[str, Any] | list[Any] | str | int | float | bool | None

DEFAULT_BASE_URL = "https://api.rm.smartsheet.com/api/v1"
# Credentialed calls stay on this host unless SMARTSHEET_RM_ALLOWED_HOSTS replaces it.
DEFAULT_ALLOWED_HOSTS = "api.rm.smartsheet.com"
# Smartsheet Gov Resource Management endpoint. Opt-in only: it is not the default and is
# not in the default allowlist. Source: "Smartsheet Gov" in the RM API Introduction
# (https://developers.smartsheet.com/api/resource_management/introduction) and the
# Authentication article
# (https://developers.smartsheet.com/api/resource_management/getting-started/authentication),
# which also require a Smartsheet API token as ``Authorization: Bearer`` next to ``auth``.
GOV_BASE_URL = "https://app.smartsheetgov.com/2.0/rm/api/v1"
GOV_HOST = "app.smartsheetgov.com"


def _path_id(value: object) -> str:
    """Percent-encode one caller-supplied ID as a single URL path segment.

    Every character outside the unreserved set is encoded, so ``/``, ``?`` and ``#`` stay
    inside the segment. Empty, ``.`` and ``..`` values are refused because they would
    collapse or climb the path once the URL is normalized.
    """
    text = str(value)
    if text in ("", ".", ".."):
        raise ValueError(f"Invalid path ID: {text!r}")
    return quote(text, safe="")


def _resolve_allowed_hosts(allowed_hosts_str: str | None) -> set[str]:
    """Resolve the hostname allowlist for credentialed base URLs.

    A non-blank ``SMARTSHEET_RM_ALLOWED_HOSTS`` value (or ``allowed_hosts_str``)
    replaces the default. An unset or blank value fail-closes to
    ``api.rm.smartsheet.com``.
    """
    if allowed_hosts_str is None:
        raw = os.environ.get("SMARTSHEET_RM_ALLOWED_HOSTS", "")
    else:
        raw = allowed_hosts_str
    raw = raw.strip()
    if not raw:
        raw = DEFAULT_ALLOWED_HOSTS
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True for loopback, private, link-local, metadata, mapped, or non-global addresses."""
    if getattr(ip, "ipv4_mapped", None) is not None:
        return True
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or not ip.is_global
    )


def _looks_like_ipv4_literal(hostname: str) -> bool:
    """Return True for decimal, hex, octal, and shortened IPv4 spellings."""
    labels = hostname.split(".")
    if not 1 <= len(labels) <= 4:
        return False
    for label in labels:
        lowered = label.lower()
        if lowered.startswith("0x"):
            hex_body = lowered[2:]
            if not hex_body or any(char not in "0123456789abcdef" for char in hex_body):
                return False
        elif not label.isdigit():
            return False
    return True


def _literal_ip(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IP literal, including forms that bypass ``ip_address`` strings."""
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        pass
    if not _looks_like_ipv4_literal(hostname):
        return None
    try:
        packed = socket.inet_aton(hostname)
    except OSError:
        return None
    return ipaddress.ip_address(packed)


def _raise_if_blocked_destination(hostname: str, *, context: str) -> None:
    """Fail closed on loopback, link-local, private, and other non-global targets."""
    if hostname in {"localhost", "127.0.0.1", "::1"} or hostname.endswith((".local", ".internal")):
        raise ValueError(f"Blocked internal/loopback hostname in {context}: {hostname}")
    literal = _literal_ip(hostname)
    if literal is not None and _is_blocked_ip(literal):
        raise ValueError(f"Blocked private/reserved IP address in {context}: {hostname}")


def _reject_userinfo(parsed_username: str | None, parsed_password: str | None, *, context: str) -> None:
    """Reject userinfo so the allowlisted host cannot be hidden in the user part."""
    if parsed_username is not None or parsed_password is not None:
        raise ValueError(f"{context} must not include userinfo.")


def _validate_base_url(
    url: str,
    allowed_hosts_str: str | None = None,
    check_dns: bool = False,
) -> str:
    """Validate a credentialed API base URL against SSRF and the host allowlist.

    Requires HTTPS. Loopback, private, link-local, and other non-global targets
    are rejected even when listed in the allowlist. The hostname must be in
    ``SMARTSHEET_RM_ALLOWED_HOSTS`` when that variable is set; otherwise only
    ``api.rm.smartsheet.com`` is permitted. The default path prefix remains
    ``/api/v1``.
    """
    if not url:
        return DEFAULT_BASE_URL

    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError("Only HTTPS is permitted for base URL.")

    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError("Invalid base URL: missing hostname.")

    _raise_if_blocked_destination(hostname, context="base URL")
    _reject_userinfo(parsed.username, parsed.password, context="Base URL")

    allowed = _resolve_allowed_hosts(allowed_hosts_str)
    if hostname not in allowed:
        raise ValueError(f"Hostname '{hostname}' is not in SMARTSHEET_RM_ALLOWED_HOSTS.")

    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        if check_dns:
            _validate_hostname_dns(hostname)
        return url.rstrip("/")
    return url.rstrip("/")


def _parse_outbound_https(url: str) -> tuple[str, str]:
    """Return ``(url, hostname)`` after HTTPS, userinfo, and literal-address checks."""
    candidate = url.strip()
    if not candidate:
        raise ValueError("Outbound URL is required.")

    parsed = urlparse(candidate)
    if parsed.scheme.lower() != "https":
        raise ValueError("Only HTTPS is permitted for outbound URL.")

    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise ValueError("Invalid outbound URL: missing hostname.")

    _raise_if_blocked_destination(hostname, context="outbound URL")
    _reject_userinfo(parsed.username, parsed.password, context="Outbound URL")
    return candidate, hostname


def validate_outbound_url(url: str) -> str:
    """Validate a maintainer-supplied outbound URL before a non-following GET.

    Enforces HTTPS and the same fail-closed loopback, private, and metadata
    blocks as credentialed base URLs. Does not apply the API host allowlist,
    because this fetch does not send the Resource Management token. Connecting
    must go through ``fetch_pinned_https`` so TCP uses a checked address.
    """
    candidate, hostname = _parse_outbound_https(url)
    _validate_hostname_dns(hostname)
    return candidate


def _validate_hostname_dns(hostname: str) -> tuple[str, ...]:
    """Reject a hostname that is, or resolves to, a non-global address.

    Returns the checked addresses in resolver order: the address itself for an IP
    literal, and an empty tuple for ``example.com`` and names under it, which skip
    DNS so placeholder URLs stay usable offline (the transport refuses to connect to
    them). Every resolved address must be global; IPv4-mapped IPv6 and alternative
    integer spellings of private addresses are rejected. Run this in a worker thread
    when calling from an event loop.
    """
    if hostname == "example.com" or hostname.endswith(".example.com"):
        return ()

    literal = _literal_ip(hostname)
    if literal is not None:
        if _is_blocked_ip(literal):
            raise ValueError(f"Blocked private/reserved IP address: {hostname}")
        return (str(literal),)

    try:
        resolved_addrs = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve hostname in base URL: {hostname}") from exc

    checked: list[str] = []
    for _, _, _, _, sockaddr in resolved_addrs:
        resolved_ip = ipaddress.ip_address(sockaddr[0])
        if _is_blocked_ip(resolved_ip):
            msg = f"Blocked hostname '{hostname}' resolving to private/reserved IP: {sockaddr[0]}"
            raise ValueError(msg)
        if str(resolved_ip) not in checked:
            checked.append(str(resolved_ip))
    if not checked:
        raise ValueError(f"No IP addresses resolved for hostname: {hostname}")
    return tuple(checked)


# ---- Connect to the checked IP --------------------------------------------------------
# The transport checks the host once per request and hands httpcore the addresses that
# passed; the network backend dials one of them, so httpcore never resolves the name
# again. The URL keeps the hostname, so the Host header, SNI and certificate
# verification all use the original name, and httpcore pools connections per hostname.

_PINNED_IPS: contextvars.ContextVar[dict[str, tuple[str, ...]] | None] = contextvars.ContextVar(
    "smartsheet_rm_pinned_ips", default=None
)


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Dial only an address that passed ``_validate_hostname_dns`` for the requested host.

    The connect timeout httpcore passes in is one deadline for the whole call, shared by
    every checked address, not a fresh timeout per address: each attempt gets only the
    time left, and no further address is tried once it has run out.
    """

    def __init__(
        self,
        inner: httpcore.AsyncNetworkBackend | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner or httpcore.AnyIOBackend()
        self._clock = clock

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        pins = _PINNED_IPS.get() or {}
        ips = pins.get(host.lower())
        if not ips:
            raise SmartsheetRMAPIError(
                status_code=400,
                path=f"{host}:{port}",
                method="CONNECT",
                detail=f"SSRF validation blocked request to {host}: no checked address",
            )
        deadline = None if timeout is None else self._clock() + timeout
        last: Exception | None = None
        for ip in ips:
            attempt_timeout = timeout
            if deadline is not None:
                remaining = deadline - self._clock()
                if last is not None and remaining <= 0:
                    break
                # The first address is always tried; later ones only while time is left.
                attempt_timeout = max(remaining, 0.0)
            try:
                return await self._inner.connect_tcp(
                    ip,
                    port,
                    timeout=attempt_timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last = exc
        assert last is not None
        raise last

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise SmartsheetRMAPIError(
            status_code=400,
            path=path,
            method="CONNECT",
            detail="SSRF validation blocked request: unix sockets are not allowed",
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class SSRFSafeAsyncTransport(httpx.AsyncHTTPTransport):
    """Async transport that connects only to an address checked for the request's host.

    The hostname is resolved once per request, in a worker thread, and every address is
    checked. The connection pool is built with a network backend that dials only those
    addresses, in resolver order, so a second DNS answer cannot send the request
    somewhere unchecked. A host with no checked address (an ``example.com`` placeholder)
    is refused at connect. Proxies and Unix sockets are not supported: both would bypass
    the pin.
    """

    def __init__(
        self,
        verify: ssl.SSLContext | str | bool = True,
        cert: Any = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits | None = None,
        retries: int = 0,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> None:
        limits = limits or httpx.Limits(max_connections=100, max_keepalive_connections=20)
        ssl_context = httpx.create_ssl_context(verify=verify, cert=cert, trust_env=trust_env)
        super().__init__(verify=ssl_context, limits=limits)
        # httpcore documents ``network_backend`` as a public AsyncConnectionPool argument
        # (https://www.encode.io/httpcore/network-backends/). httpx.AsyncHTTPTransport does
        # not take one, so the pool it serves requests through is rebuilt here with the
        # same settings plus the pinned backend.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            retries=retries,
            local_address=local_address,
            socket_options=socket_options,
            network_backend=_PinnedNetworkBackend(),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Check the destination off the event loop, then connect only to a checked address."""
        # httpcore dials, and TLS checks, the ASCII (IDNA) form of the host, so the check
        # resolves that same name and the pin is keyed by it.
        hostname = request.url.raw_host.decode("ascii")
        if (request.url.scheme or "").lower() != "https":
            raise SmartsheetRMAPIError(
                status_code=400,
                path=str(request.url),
                method=request.method,
                detail=f"Only HTTPS is permitted for outbound requests to {hostname}.",
            )
        if not hostname:
            return await super().handle_async_request(request)
        try:
            ips = await asyncio.to_thread(_validate_hostname_dns, hostname)
        except ValueError as exc:
            raise SmartsheetRMAPIError(
                status_code=400,
                path=str(request.url),
                method=request.method,
                detail=f"SSRF validation blocked request to {hostname}: {exc}",
            ) from exc
        token = _PINNED_IPS.set({hostname.lower(): ips})
        try:
            return await super().handle_async_request(request)
        finally:
            _PINNED_IPS.reset(token)


async def fetch_pinned_https(url: str, *, timeout: float = 30.0) -> httpx.Response:
    """GET ``url`` over HTTPS through ``SSRFSafeAsyncTransport``, without following redirects.

    The transport checks every address the host resolves to and connects only to a
    checked one, keeping the hostname for the Host header, TLS SNI and certificate
    verification. A 3xx is returned, not followed: its target would skip the check.
    httpx ignores ``HTTP(S)_PROXY`` / ``ALL_PROXY`` whenever a transport is passed in,
    so the fetch always connects directly, through the pin, and an environment proxy is
    never used. ``trust_env=False`` is belt-and-braces. A refusal raises ``ValueError``.
    """
    candidate, _hostname = _parse_outbound_https(url)
    try:
        async with httpx.AsyncClient(
            transport=SSRFSafeAsyncTransport(verify=True),
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = await client.get(candidate)  # drift-ignore: maintainer spec fetch, not an RM API route
            await response.aread()
    except SmartsheetRMAPIError as exc:
        raise ValueError(str(exc.detail)) from exc
    return response


MAX_RETRY_AFTER_SECONDS = 120
"""Maximum ``Retry-After``, in seconds, that is honored in full.

A value at or under this limit is waited out. A larger value, or a header that
cannot be parsed, fails the call at once with ``SmartsheetRMAPIError`` and is
not retried, so the client never waits less than the server asked. This limit
is not the request timeout.
"""

# 429, 5xx, and transport errors are retried only for these methods.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _parse_retry_after_value(header_val: str | None) -> float | None:
    """Return the wait a ``Retry-After`` value asks for, or None if absent or malformed.

    RFC 9110 section 10.2.3 allows delta-seconds or an HTTP-date. A date is taken
    relative to now and a past date counts as zero. A negative or non-integer
    number is malformed.
    """
    if header_val is None:
        return None
    value = header_val.strip()
    if not value:
        return None
    if re.fullmatch(r"[0-9]+", value):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Return the wait a response's ``Retry-After`` asks for, or None if absent or malformed."""
    return _parse_retry_after_value(response.headers.get("Retry-After"))


class SmartsheetRMClient:
    """Asynchronous HTTP Client for Smartsheet Resource Management API."""

    def __init__(
        self,
        api_token: str,
        base_url: str = DEFAULT_BASE_URL,
        *,
        max_retries: int = 3,
        base_delay: float = 1.0,
        max_retry_delay: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        smartsheet_api_token: str | None = None,
    ) -> None:
        """Build a client for ``base_url``, which must pass the HTTPS, SSRF and allowlist checks.

        ``smartsheet_api_token`` is used only when the base URL host is ``GOV_HOST``: Smartsheet
        Gov requires it as ``Authorization: Bearer`` in addition to the RM ``auth`` token. It
        is required there and never sent to any other host.
        """
        self.api_token = api_token.strip()
        self.base_url = _validate_base_url(base_url or DEFAULT_BASE_URL, check_dns=False)
        self.is_gov = (urlparse(self.base_url).hostname or "").lower() == GOV_HOST
        gov_token = (smartsheet_api_token or "").strip()
        if self.is_gov and not gov_token:
            raise ValueError(
                "The Smartsheet Gov endpoint needs a Smartsheet API token as well as the RM token: "
                "set SMARTSHEET_RM_GOV_SMARTSHEET_API_TOKEN or send the x-smartsheet-gov-api-token header."
            )
        self._gov_token = gov_token if self.is_gov else None
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_retry_delay = max_retry_delay
        self._owns_http = http_client is None
        if http_client is not None:
            self._http = http_client
        else:
            transport = SSRFSafeAsyncTransport(verify=True)
            self._http = httpx.AsyncClient(transport=transport, timeout=60.0, follow_redirects=False)

    async def aclose(self) -> None:
        """Close the underlying HTTP transport if owned by this client."""
        if self._owns_http:
            await self._http.aclose()

    async def close(self) -> None:
        """Alias for aclose() to standardize connection cleanup."""
        await self.aclose()

    async def __aenter__(self) -> SmartsheetRMClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    @staticmethod
    def extract_list(container: Any, key: str | None = None) -> list[Any]:
        """Safely extract a list from a polymorphic upstream JSON response or field."""
        if key is not None:
            target = container.get(key) if isinstance(container, dict) else None
        else:
            target = container
        return target if isinstance(target, list) else []

    @staticmethod
    def extract_dict(container: Any, key: str | None = None) -> dict[str, Any]:
        """Safely extract a dictionary from a polymorphic upstream JSON response or field."""
        if key is not None:
            target = container.get(key) if isinstance(container, dict) else None
        else:
            target = container
        return target if isinstance(target, dict) else {}

    def _headers(self) -> dict[str, str]:
        """Headers required by Smartsheet RM (10,000ft) API, plus the Bearer token on Smartsheet Gov."""
        headers = {
            "auth": self.api_token,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": f"mcp-server-smartsheet-rm/{__version__}",
        }
        if self._gov_token:
            headers["Authorization"] = f"Bearer {self._gov_token}"
        return headers

    def _request_base(self, api_base: Literal["v1", "root"]) -> str:
        """Return the validated base URL, dropping a trailing ``/v1`` for ``api_base='root'``.

        Token operations publish an operation-level server of ``https://api.rm.smartsheet.com/api``
        (no ``/v1``). The host, SSRF transport and allowlist stay on the already-validated base.
        """
        if api_base == "v1" or not self.base_url.endswith("/v1"):
            return self.base_url
        return self.base_url[: -len("/v1")]

    def _paging_next_target(self, nxt: str) -> tuple[str, dict[str, str] | None]:
        """Return the path and query of a collection ``paging.next`` link on this API host.

        ``next`` is a path plus query (the pagination article). An absolute link is followed
        only when ``urlparse(next).hostname`` equals the base URL hostname.
        """
        parsed = urlparse(nxt)
        if parsed.scheme or parsed.netloc:
            host = (parsed.hostname or "").lower()
            expected = (urlparse(self.base_url).hostname or "").lower()
            if host != expected:
                raise ValueError("paging next host does not match the API host")
            path = parsed.path or ""
        else:
            path = parsed.path or nxt.split("?", 1)[0]
        root_path = urlparse(self._request_base("root")).path.rstrip("/")
        if root_path and path.startswith(root_path + "/"):
            path = path[len(root_path) :]
        if not path.startswith("/"):
            path = "/" + path
        query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        return path, query or None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_data: JSONValue = None,
        form_data: dict[str, Any] | None = None,
        api_base: Literal["v1", "root"] = "v1",
        allow_statuses: frozenset[int] | None = None,
    ) -> Response:
        """Execute an HTTP request. Only idempotent methods are retried.

        A 429, a 5xx, or a transport error is retried only for GET, HEAD, and
        OPTIONS. The wait is the longer of the jittered backoff and a
        ``Retry-After`` at or under ``MAX_RETRY_AFTER_SECONDS``. A longer or
        unparseable ``Retry-After`` fails at once. Other methods, and every
        other 4xx, are not retried. ``form_data`` is sent as
        ``application/x-www-form-urlencoded``. ``api_base='root'`` calls the
        operation server that omits ``/v1``.
        """
        cleaned_path = "/" + path.lstrip("/")
        safe_segments = [quote(seg, safe="%") if seg else "" for seg in cleaned_path.split("/")]
        safe_path = "/".join(safe_segments)
        url = f"{self._request_base(api_base)}{safe_path}"

        clean_params = None
        if params is not None:
            clean_params = {k: v for k, v in params.items() if v is not None}

        headers = self._headers()
        encoded_form: dict[str, str] | None = None
        json_body: JSONValue = json_data
        if form_data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            encoded_form = {key: str(value) for key, value in form_data.items() if value is not None}
            json_body = None

        idempotent = method.upper() in _IDEMPOTENT_METHODS
        for attempt in range(self.max_retries + 1):
            try:
                r = await self._http.request(
                    method,
                    url,
                    headers=headers,
                    params=clean_params,
                    json=json_body,
                    data=encoded_form,
                    timeout=60.0,
                    follow_redirects=False,
                )
            except httpx.RequestError as exc:
                if idempotent and attempt < self.max_retries:
                    await asyncio.sleep(self._retry_delay(attempt, None))
                    continue
                raise SmartsheetRMAPIError(
                    status_code=0,
                    path=path,
                    method=method,
                    detail=redact_message(str(exc)),
                ) from exc

            if r.status_code < 400 or (allow_statuses and r.status_code in allow_statuses):
                return r

            if r.status_code == 429 or r.status_code >= 500:
                self._reject_hostile_retry_after(r, path=path, method=method)
                if idempotent and attempt < self.max_retries:
                    await asyncio.sleep(self._retry_delay(attempt, r))
                    continue
                if r.status_code == 429:
                    raise self._failure(
                        r,
                        path,
                        method,
                        detail="Rate limit exceeded after max retries",
                    )
                raise self._failure(r, path, method)

            raise self._failure(r, path, method)

        raise SmartsheetRMAPIError(status_code=0, path=path, method=method, detail="Request failed")  # pragma: no cover

    def _retry_delay(self, attempt: int, response: httpx.Response | None) -> float:
        """Seconds to wait before retrying.

        The computed backoff is ``base_delay * 2**attempt`` plus a little jitter,
        capped by ``max_retry_delay``. A ``Retry-After`` at or under
        ``MAX_RETRY_AFTER_SECONDS`` is waited out in full when it is longer.
        A missing header, or a past HTTP-date (zero), uses the backoff. A hostile
        header is rejected by the caller before this runs.
        """
        backoff = min(
            self.base_delay * float(2**attempt) + random.uniform(0.1, 0.5),
            self.max_retry_delay,
        )
        if response is None:
            return backoff
        retry_after = _retry_after_seconds(response)
        if retry_after is None:
            return backoff
        return max(backoff, retry_after)

    def _reject_hostile_retry_after(self, response: httpx.Response, *, path: str, method: str) -> None:
        """Fail at once when a present ``Retry-After`` is over the cap or unreadable."""
        if response.headers.get("Retry-After") is None:
            return
        seconds = _retry_after_seconds(response)
        if seconds is None or seconds > MAX_RETRY_AFTER_SECONDS:
            if response.status_code >= 500:
                raise self._failure(response, path, method)
            raise self._failure(
                response,
                path,
                method,
                detail=(
                    f"HTTP {response.status_code}: Retry-After exceeds {MAX_RETRY_AFTER_SECONDS}s or cannot be parsed."
                ),
            )

    @staticmethod
    def _failure(
        response: httpx.Response,
        path: str,
        method: str,
        detail: Any = None,
    ) -> SmartsheetRMAPIError:
        """Build an API error from a response, reading the body only when no detail is given."""
        if detail is None:
            try:
                detail = response.json()
            except Exception:
                text = response.text
                detail = text[:500] if text else None
        request_id = response.headers.get("x-request-id") or response.headers.get("request-id")
        return SmartsheetRMAPIError(
            status_code=response.status_code,
            path=path,
            method=method,
            detail=detail,
            request_id=request_id,
        )

    @staticmethod
    def _parse_retry_after(header_val: str | None) -> float | None:
        """Parse a ``Retry-After`` value as delta-seconds or an HTTP-date.

        Returns None when the value is absent or cannot be parsed. A past
        HTTP-date is zero. Callers treat a present but unparseable header, and
        any wait over ``MAX_RETRY_AFTER_SECONDS``, as a failure.
        """
        return _parse_retry_after_value(header_val)

    # ═══════════════════════════════════════════════════════════════════════════
    # 1. TIME TRACKING & APPROVALS
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_time_entries(self, params: dict[str, Any] | None = None) -> Any:
        """List time entries across organization."""
        r = await self._request("GET", "/time_entries", params=params)
        return r.json()

    async def get_time_entry(self, entry_id: int | str) -> Any:
        """Get details for a specific time entry."""
        r = await self._request("GET", f"/time_entries/{_path_id(entry_id)}")
        return r.json()

    async def create_time_entry(self, data: dict[str, Any]) -> Any:
        """Create a new time entry.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", "/time_entries", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def update_time_entry(self, entry_id: int | str, data: dict[str, Any]) -> Any:
        """Update an existing time entry.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "PUT", f"/time_entries/{_path_id(entry_id)}", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_time_entry(self, entry_id: int | str) -> Any:
        """Delete a time entry.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE", f"/time_entries/{_path_id(entry_id)}", allow_statuses=frozenset({200, 204})
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "id": entry_id}

    async def list_project_time_entries(self, project_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List time entries associated with a project."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/time_entries", params=params)
        return r.json()

    async def create_project_time_entry(self, project_id: int | str, data: dict[str, Any]) -> Any:
        """Create a time entry directly under a project."""
        r = await self._request("POST", f"/projects/{_path_id(project_id)}/time_entries", json_data=data)
        return r.json()

    async def list_user_time_entries(self, user_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List time entries logged by a specific user."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}/time_entries", params=params)
        return r.json()

    async def create_user_time_entry(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """Create a time entry directly under a user."""
        r = await self._request("POST", f"/users/{_path_id(user_id)}/time_entries", json_data=data)
        return r.json()

    async def update_user_approval_status(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """Approve or reject time entries for a user.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "PUT", f"/users/{_path_id(user_id)}/time_entries/approval_status", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "updated", "user_id": user_id}

    async def lock_user_timesheet(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """Lock or unlock timesheet records for a user up to a given date.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", f"/users/{_path_id(user_id)}/time_entries/lock", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "locked", "user_id": user_id}

    # ═══════════════════════════════════════════════════════════════════════════
    # 2. PROJECTS & PHASES
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_projects(self, params: dict[str, Any] | None = None) -> Any:
        """List projects in the organization."""
        r = await self._request("GET", "/projects", params=params)
        return r.json()

    async def get_project(self, project_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """Get details of a single project."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}", params=params)
        return r.json()

    async def create_project(self, data: dict[str, Any]) -> Any:
        """Create a new project."""
        r = await self._request("POST", "/projects", json_data=data)
        return r.json()

    async def update_project(self, project_id: int | str, data: dict[str, Any]) -> Any:
        """Update project details, budget, dates, or state."""
        r = await self._request("PUT", f"/projects/{_path_id(project_id)}", json_data=data)
        return r.json()

    async def delete_project(self, project_id: int | str) -> Any:
        """Delete or archive a project."""
        r = await self._request("DELETE", f"/projects/{_path_id(project_id)}", allow_statuses=frozenset({200, 204}))
        return r.json() if r.content else {"status": "deleted", "id": project_id}

    async def list_project_users(self, project_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List users associated with or assigned to a project."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/users", params=params)
        return r.json()

    async def list_project_phases(self, project_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List phases for a given project."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/phases", params=params)
        return r.json()

    async def get_project_phase(self, project_id: int | str, phase_id: int | str) -> Any:
        """Get details of a specific project phase.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/projects/{_path_id(project_id)}/phases/{_path_id(phase_id)}"
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def create_project_phase(self, project_id: int | str, data: dict[str, Any]) -> Any:
        """Create a new phase under a project."""
        r = await self._request("POST", f"/projects/{_path_id(project_id)}/phases", json_data=data)
        return r.json()

    async def update_project_phase(self, project_id: int | str, phase_id: int | str, data: dict[str, Any]) -> Any:
        """Update a project phase."""
        r = await self._request("PUT", f"/projects/{_path_id(project_id)}/phases/{_path_id(phase_id)}", json_data=data)
        return r.json()

    async def delete_project_phase(self, project_id: int | str, phase_id: int | str) -> Any:
        """Delete a project phase."""
        r = await self._request(
            "DELETE",
            f"/projects/{_path_id(project_id)}/phases/{_path_id(phase_id)}",
            allow_statuses=frozenset({200, 204}),
        )
        return r.json() if r.content else {"status": "deleted", "phase_id": phase_id}

    # ═══════════════════════════════════════════════════════════════════════════
    # 3. ASSIGNMENTS & SCHEDULING
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_assignments(self, params: dict[str, Any] | None = None) -> Any:
        """List resource scheduling assignments."""
        r = await self._request("GET", "/assignments", params=params)
        return r.json()

    async def get_assignment(self, assignment_id: int | str) -> Any:
        """Get a specific assignment."""
        r = await self._request("GET", f"/assignments/{_path_id(assignment_id)}")
        return r.json()

    async def create_assignment(self, data: dict[str, Any]) -> Any:
        """Create a new resource assignment."""
        r = await self._request("POST", "/assignments", json_data=data)
        return r.json()

    async def update_assignment(self, assignment_id: int | str, data: dict[str, Any]) -> Any:
        """Update an existing resource assignment."""
        r = await self._request("PUT", f"/assignments/{_path_id(assignment_id)}", json_data=data)
        return r.json()

    async def delete_assignment(self, assignment_id: int | str) -> Any:
        """Delete a resource assignment."""
        r = await self._request(
            "DELETE", f"/assignments/{_path_id(assignment_id)}", allow_statuses=frozenset({200, 204})
        )
        return r.json() if r.content else {"status": "deleted", "id": assignment_id}

    async def list_project_assignments(self, project_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List assignments for a specific project."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/assignments", params=params)
        return r.json()

    async def create_project_assignment(self, project_id: int | str, data: dict[str, Any]) -> Any:
        """Create an assignment directly under a project."""
        r = await self._request("POST", f"/projects/{_path_id(project_id)}/assignments", json_data=data)
        return r.json()

    async def list_user_assignments(self, user_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List assignments for a specific user."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}/assignments", params=params)
        return r.json()

    async def create_user_assignment(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """Create an assignment directly under a user."""
        r = await self._request("POST", f"/users/{_path_id(user_id)}/assignments", json_data=data)
        return r.json()

    # ═══════════════════════════════════════════════════════════════════════════
    # 4. USERS, ROLES, DISCIPLINES & CAPACITY
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_users(self, params: dict[str, Any] | None = None) -> Any:
        """List users in the organization."""
        r = await self._request("GET", "/users", params=params)
        return r.json()

    async def get_user(self, user_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """Get details for a specific user."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}", params=params)
        return r.json()

    async def create_user(self, data: dict[str, Any]) -> Any:
        """Create a new user profile."""
        r = await self._request("POST", "/users", json_data=data)
        return r.json()

    async def update_user(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """Update a user profile."""
        r = await self._request("PUT", f"/users/{_path_id(user_id)}", json_data=data)
        return r.json()

    async def delete_user(self, user_id: int | str) -> Any:
        """Delete / archive a user."""
        r = await self._request("DELETE", f"/users/{_path_id(user_id)}", allow_statuses=frozenset({200, 204}))
        return r.json() if r.content else {"status": "deleted", "id": user_id}

    async def list_user_bill_rates(self, user_id: int | str) -> Any:
        """List bill rate tiers for a user.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/users/{_path_id(user_id)}/bill_rates"
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def create_user_bill_rate(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """Add a bill rate tier for a user.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", f"/users/{_path_id(user_id)}/bill_rates", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def get_user_availability(self, user_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """Get user availability and scheduled capacity.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/users/{_path_id(user_id)}/availability", params=params
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def get_user_utilization(self, user_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """Get user utilization metrics.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/users/{_path_id(user_id)}/utilization", params=params
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def list_roles(self, params: dict[str, Any] | None = None) -> Any:
        """List configured user roles."""
        r = await self._request("GET", "/roles", params=params)
        return r.json()

    async def create_role(self, data: dict[str, Any]) -> Any:
        """Create a new role.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", "/roles", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def update_role(self, role_id: int | str, data: dict[str, Any]) -> Any:
        """Update a role.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "PUT", f"/roles/{_path_id(role_id)}", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_role(self, role_id: int | str) -> Any:
        """Delete a role.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE", f"/roles/{_path_id(role_id)}", allow_statuses=frozenset({200, 204})
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "id": role_id}

    async def list_disciplines(self, params: dict[str, Any] | None = None) -> Any:
        """List configured disciplines."""
        r = await self._request("GET", "/disciplines", params=params)
        return r.json()

    async def create_discipline(self, data: dict[str, Any]) -> Any:
        """Create a new discipline.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", "/disciplines", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def update_discipline(self, discipline_id: int | str, data: dict[str, Any]) -> Any:
        """Update a discipline.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "PUT", f"/disciplines/{_path_id(discipline_id)}", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_discipline(self, discipline_id: int | str) -> Any:
        """Delete a discipline.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE", f"/disciplines/{_path_id(discipline_id)}", allow_statuses=frozenset({200, 204})
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "id": discipline_id}

    # ═══════════════════════════════════════════════════════════════════════════
    # 5. CLIENTS & CONTACTS
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_clients(self, params: dict[str, Any] | None = None) -> Any:
        """List clients.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", "/clients", params=params
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def get_client(self, client_id: int | str) -> Any:
        """Get details for a client.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/clients/{_path_id(client_id)}"
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def create_client(self, data: dict[str, Any]) -> Any:
        """Create a new client.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", "/clients", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def update_client(self, client_id: int | str, data: dict[str, Any]) -> Any:
        """Update client details.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "PUT", f"/clients/{_path_id(client_id)}", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_client(self, client_id: int | str) -> Any:
        """Delete a client.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE", f"/clients/{_path_id(client_id)}", allow_statuses=frozenset({200, 204})
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "id": client_id}

    async def list_client_contacts(self, client_id: int | str) -> Any:
        """List contacts for a client.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/clients/{_path_id(client_id)}/contacts"
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def create_client_contact(self, client_id: int | str, data: dict[str, Any]) -> Any:
        """Add a contact for a client.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", f"/clients/{_path_id(client_id)}/contacts", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_client_contact(self, client_id: int | str, contact_id: int | str) -> Any:
        """Delete a client contact.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE",
            f"/clients/{_path_id(client_id)}/contacts/{_path_id(contact_id)}",
            allow_statuses=frozenset({200, 204}),
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "contact_id": contact_id}

    # ═══════════════════════════════════════════════════════════════════════════
    # 6. LEAVES & HOLIDAYS
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_leave_types(self, params: dict[str, Any] | None = None) -> Any:
        """List leave types (Vacation, Sick, etc.)."""
        r = await self._request("GET", "/leave_types", params=params)
        return r.json()

    async def get_leave_type(self, leave_type_id: int | str) -> Any:
        """Get leave type details."""
        r = await self._request("GET", f"/leave_types/{_path_id(leave_type_id)}")
        return r.json()

    async def create_leave_type(self, data: dict[str, Any]) -> Any:
        """Create a new leave type.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", "/leave_types", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def update_leave_type(self, leave_type_id: int | str, data: dict[str, Any]) -> Any:
        """Update a leave type.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "PUT", f"/leave_types/{_path_id(leave_type_id)}", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_leave_type(self, leave_type_id: int | str) -> Any:
        """Delete a leave type.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE", f"/leave_types/{_path_id(leave_type_id)}", allow_statuses=frozenset({200, 204})
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "id": leave_type_id}

    async def list_holidays(self, params: dict[str, Any] | None = None) -> Any:
        """List regional and company holidays."""
        r = await self._request("GET", "/holidays", params=params)
        return r.json()

    async def get_holiday(self, holiday_id: int | str) -> Any:
        """Get holiday details.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/holidays/{_path_id(holiday_id)}"
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def create_holiday(self, data: dict[str, Any]) -> Any:
        """Create a new holiday.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", "/holidays", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def update_holiday(self, holiday_id: int | str, data: dict[str, Any]) -> Any:
        """Update a holiday.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "PUT", f"/holidays/{_path_id(holiday_id)}", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_holiday(self, holiday_id: int | str) -> Any:
        """Delete a holiday.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE", f"/holidays/{_path_id(holiday_id)}", allow_statuses=frozenset({200, 204})
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "id": holiday_id}

    # ═══════════════════════════════════════════════════════════════════════════
    # 7. EXPENSES & CATEGORIES
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_expenses(self, params: dict[str, Any] | None = None) -> Any:
        """List logged expenses.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", "/expenses", params=params
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def get_expense(self, expense_id: int | str) -> Any:
        """Get details for an expense.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/expenses/{_path_id(expense_id)}"
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def create_expense(self, data: dict[str, Any]) -> Any:
        """Log a new expense.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", "/expenses", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def update_expense(self, expense_id: int | str, data: dict[str, Any]) -> Any:
        """Update an expense.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "PUT", f"/expenses/{_path_id(expense_id)}", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_expense(self, expense_id: int | str) -> Any:
        """Delete an expense.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE", f"/expenses/{_path_id(expense_id)}", allow_statuses=frozenset({200, 204})
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "id": expense_id}

    async def list_project_expenses(self, project_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List expenses for a project.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/projects/{_path_id(project_id)}/expenses", params=params
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def list_user_expenses(self, user_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List expenses submitted by a user.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", f"/users/{_path_id(user_id)}/expenses", params=params
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def list_expense_categories(self, params: dict[str, Any] | None = None) -> Any:
        """List expense categories.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", "/expense_categories", params=params
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def create_expense_category(self, data: dict[str, Any]) -> Any:
        """Create an expense category.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", "/expense_categories", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_expense_category(self, category_id: int | str) -> Any:
        """Delete an expense category.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE", f"/expense_categories/{_path_id(category_id)}", allow_statuses=frozenset({200, 204})
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "id": category_id}

    # ═══════════════════════════════════════════════════════════════════════════
    # 8. TAGS & CUSTOM FIELDS
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_tags(self, params: dict[str, Any] | None = None) -> Any:
        """List tags.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", "/tags", params=params
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def create_tag(self, data: dict[str, Any]) -> Any:
        """Create a tag.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "POST", "/tags", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def delete_tag(self, tag_id: int | str) -> Any:
        """Delete a tag.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "DELETE", f"/tags/{_path_id(tag_id)}", allow_statuses=frozenset({200, 204})
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json() if r.content else {"status": "deleted", "id": tag_id}

    async def list_custom_fields(self, params: dict[str, Any] | None = None) -> Any:
        """List custom field definitions."""
        r = await self._request("GET", "/custom_fields", params=params)
        return r.json()

    async def get_custom_field(self, custom_field_id: int | str) -> Any:
        """Get a custom field definition."""
        r = await self._request("GET", f"/custom_fields/{_path_id(custom_field_id)}")
        return r.json()

    async def create_custom_field(self, data: dict[str, Any]) -> Any:
        """Create a custom field definition."""
        r = await self._request("POST", "/custom_fields", json_data=data)
        return r.json()

    async def update_custom_field(self, custom_field_id: int | str, data: dict[str, Any]) -> Any:
        """Update a custom field definition."""
        r = await self._request("PUT", f"/custom_fields/{_path_id(custom_field_id)}", json_data=data)
        return r.json()

    async def delete_custom_field(self, custom_field_id: int | str) -> Any:
        """Delete a custom field definition."""
        r = await self._request(
            "DELETE", f"/custom_fields/{_path_id(custom_field_id)}", allow_statuses=frozenset({200, 204})
        )
        return r.json() if r.content else {"status": "deleted", "id": custom_field_id}

    async def list_custom_field_values(self, params: dict[str, Any] | None = None) -> Any:
        """List custom field values.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "GET", "/custom_field_values", params=params
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    async def set_custom_field_values(self, data: dict[str, Any]) -> Any:
        """Set or update custom field values.

        Undocumented route: not in the RM API reference or the archived 10,000ft API docs.
        """
        r = await self._request(
            "PUT", "/custom_field_values", json_data=data
        )  # drift-ignore: undocumented route, kept on purpose (README: Undocumented routes)
        return r.json()

    # ═══════════════════════════════════════════════════════════════════════════
    # 9. APPROVALS, STATUS OPTIONS, USER STATUSES & PLACEHOLDERS
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_approvals(self, params: dict[str, Any] | None = None) -> Any:
        """List submitted approvals across organization."""
        r = await self._request("GET", "/approvals", params=params)
        return r.json()

    async def create_approval(self, data: dict[str, Any]) -> Any:
        """Submit or approve approvable records."""
        r = await self._request("POST", "/approvals", json_data=data)
        return r.json()

    async def delete_approval(self, approval_id: int | str) -> Any:
        """Delete a pending approval record."""
        r = await self._request("DELETE", f"/approvals/{_path_id(approval_id)}", allow_statuses=frozenset({200, 204}))
        return r.json() if r.content else {"status": "deleted", "id": approval_id}

    async def list_status_options(self, params: dict[str, Any] | None = None) -> Any:
        """List assignment work status options."""
        r = await self._request("GET", "/status_options", params=params)
        return r.json()

    async def get_user_statuses(self, user_id: int | str) -> Any:
        """Get work statuses for a user (ITO, WFH, SIC, OOO, VAC, OOF)."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}/statuses")
        return r.json()

    async def set_user_status(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """Set current status for a user.

        OpenAPI POST /users/{user_id}/statuses takes ``application/x-www-form-urlencoded``
        (StatusCreateRequest), not JSON.
        """
        r = await self._request("POST", f"/users/{_path_id(user_id)}/statuses", form_data=data)
        return r.json()

    async def list_placeholder_resources(self, params: dict[str, Any] | None = None) -> Any:
        """List placeholder resources."""
        r = await self._request("GET", "/placeholder_resources", params=params)
        return r.json()

    async def create_placeholder_resource(self, data: dict[str, Any]) -> Any:
        """Create a placeholder resource.

        OpenAPI POST /placeholder_resources takes ``application/x-www-form-urlencoded``
        (PlaceholderCreateRequest: title, role, discipline, location), not JSON.
        """
        r = await self._request("POST", "/placeholder_resources", form_data=data)
        return r.json()

    async def delete_placeholder_resource(self, placeholder_id: int | str) -> Any:
        """Delete a placeholder resource."""
        r = await self._request(
            "DELETE", f"/placeholder_resources/{_path_id(placeholder_id)}", allow_statuses=frozenset({200, 204})
        )
        return r.json() if r.content else {"status": "deleted", "id": placeholder_id}

    async def list_subtasks(self, project_id: int | str, assignment_id: int | str) -> Any:
        """List subtasks for an assignment."""
        r = await self._request(
            "GET", f"/projects/{_path_id(project_id)}/assignments/{_path_id(assignment_id)}/subtasks"
        )
        return r.json()

    async def create_subtask(self, project_id: int | str, assignment_id: int | str, data: dict[str, Any]) -> Any:
        """Create a subtask on an assignment."""
        r = await self._request(
            "POST",
            f"/projects/{_path_id(project_id)}/assignments/{_path_id(assignment_id)}/subtasks",
            json_data=data,
        )
        return r.json()

    async def delete_subtask(self, project_id: int | str, assignment_id: int | str, subtask_id: int | str) -> Any:
        """Delete a subtask."""
        r = await self._request(
            "DELETE",
            f"/projects/{_path_id(project_id)}/assignments/{_path_id(assignment_id)}/subtasks/{_path_id(subtask_id)}",
            allow_statuses=frozenset({200, 204}),
        )
        return r.json() if r.content else {"status": "deleted", "id": subtask_id}

    # ═══════════════════════════════════════════════════════════════════════════
    # ASSIGNABLES, BUDGET ITEMS, PROJECT MEMBERS / MEMBERSHIPS, TIME ENTRY CATEGORIES
    # Sourced from Smartsheet RM OpenAPI:
    # https://developers.smartsheet.com/_spec/api/resource_management/openapi.json
    # ═══════════════════════════════════════════════════════════════════════════

    async def list_assignables(self, params: dict[str, Any] | None = None) -> Any:
        """List assignables (GET /assignables; OpenAPI getAssignables)."""
        r = await self._request("GET", "/assignables", params=params)
        return r.json()

    async def get_assignable(self, assignable_id: int | str) -> Any:
        """Fetch one assignable (GET /assignables/{assignable_id}; OpenAPI getAssignablesId)."""
        r = await self._request("GET", f"/assignables/{_path_id(assignable_id)}")
        return r.json()

    async def list_project_budget_items(self, project_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List project budget items (GET /projects/{project_id}/budget_items; getProjectBudgetItems).

        Query ``item_type`` is required (BudgetItemType: TimeFees | TimeFeesDays | Expenses).
        """
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/budget_items", params=params)
        return r.json()

    async def get_budget_item(self, budget_item_id: int | str) -> Any:
        """Fetch a budget item (GET /budget_items/{budget_item_id}; OpenAPI getBudgetItem)."""
        r = await self._request("GET", f"/budget_items/{_path_id(budget_item_id)}")
        return r.json()

    async def get_project_budget_item(self, project_id: int | str, budget_item_id: int | str) -> Any:
        """Fetch a project budget item (GET /projects/{project_id}/budget_items/{budget_item_id})."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/budget_items/{_path_id(budget_item_id)}")
        return r.json()

    async def list_project_members(self, project_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List project members (GET /projects/{project_id}/project_members)."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/project_members", params=params)
        return r.json()

    async def list_relationships_project_members(self, params: dict[str, Any] | None = None) -> Any:
        """List members across projects (GET /relationships/project_members)."""
        r = await self._request("GET", "/relationships/project_members", params=params)
        return r.json()

    async def list_relationships_project_memberships(self, params: dict[str, Any] | None = None) -> Any:
        """List project memberships for users (GET /relationships/project_memberships)."""
        r = await self._request("GET", "/relationships/project_memberships", params=params)
        return r.json()

    async def list_user_project_memberships(self, user_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """List a user's project memberships (GET /users/{user_id}/project_memberships)."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}/project_memberships", params=params)
        return r.json()

    async def list_time_entry_categories(self, params: dict[str, Any] | None = None) -> Any:
        """List account-level time entry categories (GET /time_entry_categories)."""
        r = await self._request("GET", "/time_entry_categories", params=params)
        return r.json()

    async def list_project_time_entry_categories(
        self, project_id: int | str, params: dict[str, Any] | None = None
    ) -> Any:
        """List project time entry categories (GET /projects/{project_id}/time_entry_categories).

        Query ``item_type`` is required by the published OpenAPI.
        """
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/time_entry_categories", params=params)
        return r.json()

    async def get_report_rows(self, data: dict[str, Any]) -> Any:
        """Generate and retrieve report rows."""
        r = await self._request("POST", "/reports/rows", json_data=data)
        return r.json()

    async def get_report_totals(self, data: dict[str, Any]) -> Any:
        """Generate and retrieve report aggregated totals."""
        r = await self._request("POST", "/reports/totals", json_data=data)
        return r.json()

    async def list_webhooks(self, params: dict[str, Any] | None = None) -> Any:
        """List configured webhooks."""
        r = await self._request("GET", "/webhooks", params=params)
        return r.json()

    async def create_webhook(self, data: dict[str, Any]) -> Any:
        """Create a webhook."""
        r = await self._request("POST", "/webhooks", json_data=data)
        return r.json()

    async def delete_webhook(self, webhook_id: int | str) -> Any:
        """Delete a webhook."""
        r = await self._request("DELETE", f"/webhooks/{_path_id(webhook_id)}", allow_statuses=frozenset({200, 204}))
        return r.json() if r.content else {"status": "deleted", "id": webhook_id}

    # Coverage-gap operations. Shapes follow the published Resource Management OpenAPI document.

    async def get_project_time_entry(self, project_id: int | str, entry_id: int | str) -> Any:
        """GET /projects/{project_id}/time_entries/{id}."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/time_entries/{_path_id(entry_id)}")
        return r.json()

    async def get_user_time_entry(self, user_id: int | str, entry_id: int | str) -> Any:
        """GET /users/{user_id}/time_entries/{id}."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}/time_entries/{_path_id(entry_id)}")
        return r.json()

    async def create_project_budget_item(self, project_id: int | str, data: dict[str, Any]) -> Any:
        """POST /projects/{project_id}/budget_items."""
        r = await self._request("POST", f"/projects/{_path_id(project_id)}/budget_items", json_data=data)
        return r.json()

    async def update_budget_item(self, budget_item_id: int | str, data: dict[str, Any]) -> Any:
        """PUT /budget_items/{budget_item_id}."""
        r = await self._request("PUT", f"/budget_items/{_path_id(budget_item_id)}", json_data=data)
        return r.json()

    async def update_project_budget_item(
        self, project_id: int | str, budget_item_id: int | str, data: dict[str, Any]
    ) -> Any:
        """PUT /projects/{project_id}/budget_items/{budget_item_id}."""
        r = await self._request(
            "PUT",
            f"/projects/{_path_id(project_id)}/budget_items/{_path_id(budget_item_id)}",
            json_data=data,
        )
        return r.json()

    async def delete_budget_item(self, budget_item_id: int | str) -> Any:
        """DELETE /budget_items/{budget_item_id}."""
        r = await self._request(
            "DELETE",
            f"/budget_items/{_path_id(budget_item_id)}",
            allow_statuses=frozenset({200, 204}),
        )
        return r.json() if r.content else {"status": "deleted", "id": budget_item_id}

    async def set_project_members(self, project_id: int | str, data: dict[str, Any]) -> Any:
        """POST /projects/{project_id}/project_members. Replaces the member list."""
        r = await self._request("POST", f"/projects/{_path_id(project_id)}/project_members", json_data=data)
        return r.json()

    async def update_project_members(self, project_id: int | str, data: dict[str, Any]) -> Any:
        """PUT /projects/{project_id}/project_members. Adds or changes; does not remove."""
        r = await self._request("PUT", f"/projects/{_path_id(project_id)}/project_members", json_data=data)
        return r.json()

    async def delete_project_members(self, project_id: int | str, data: dict[str, Any]) -> Any:
        """DELETE /projects/{project_id}/project_members with a JSON body of user_ids."""
        r = await self._request(
            "DELETE",
            f"/projects/{_path_id(project_id)}/project_members",
            json_data=data,
            allow_statuses=frozenset({200, 204}),
        )
        return r.json() if r.content else {"status": "deleted"}

    async def set_user_project_memberships(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """POST /users/{user_id}/project_memberships. Replaces every membership."""
        r = await self._request("POST", f"/users/{_path_id(user_id)}/project_memberships", json_data=data)
        return r.json()

    async def update_user_project_memberships(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """PUT /users/{user_id}/project_memberships."""
        r = await self._request("PUT", f"/users/{_path_id(user_id)}/project_memberships", json_data=data)
        return r.json()

    async def delete_user_project_memberships(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """DELETE /users/{user_id}/project_memberships with a JSON body of project_ids."""
        r = await self._request(
            "DELETE",
            f"/users/{_path_id(user_id)}/project_memberships",
            json_data=data,
            allow_statuses=frozenset({200, 204}),
        )
        return r.json() if r.content else {"status": "deleted"}

    async def list_project_bill_rates(self, project_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """GET /projects/{project_id}/bill_rates."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/bill_rates", params=params)
        return r.json()

    async def get_project_bill_rate(self, project_id: int | str, bill_rate_id: int | str) -> Any:
        """GET /projects/{project_id}/bill_rates/{bill_rate_id}."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/bill_rates/{_path_id(bill_rate_id)}")
        return r.json()

    async def update_project_bill_rate(
        self,
        project_id: int | str,
        bill_rate_id: int | str,
        data: dict[str, Any],
        *,
        rebuild_assignments: bool | None = None,
    ) -> Any:
        """PUT /projects/{project_id}/bill_rates/{bill_rate_id}.

        Optional query ``rebuild_assignments``: if true, rebuilds all future assignments with the
        new bill rate. Only affects assignments that have not yet started; ignores in-progress
        and past assignments that have already started.
        """
        r = await self._request(
            "PUT",
            f"/projects/{_path_id(project_id)}/bill_rates/{_path_id(bill_rate_id)}",
            json_data=data,
            params={
                "rebuild_assignments": ("true" if rebuild_assignments else "false")
                if rebuild_assignments is not None
                else None
            },
        )
        return r.json()

    async def get_placeholder_resource(
        self, placeholder_resource_id: int | str, params: dict[str, Any] | None = None
    ) -> Any:
        """GET /placeholder_resources/{placeholder_resource_id}."""
        r = await self._request("GET", f"/placeholder_resources/{_path_id(placeholder_resource_id)}", params=params)
        return r.json()

    async def update_placeholder_resource(self, placeholder_resource_id: int | str, data: dict[str, Any]) -> Any:
        """PUT /placeholder_resources/{placeholder_resource_id} as form data (PlaceholderCreateRequest)."""
        r = await self._request(
            "PUT",
            f"/placeholder_resources/{_path_id(placeholder_resource_id)}",
            form_data=data,
        )
        return r.json()

    async def list_placeholder_resource_assignments(self, placeholder_resource_id: int | str) -> Any:
        """GET /placeholder_resources/{placeholder_resource_id}/assignments."""
        r = await self._request("GET", f"/placeholder_resources/{_path_id(placeholder_resource_id)}/assignments")
        return r.json()

    async def list_project_placeholder_resources(self, project_id: int | str) -> Any:
        """GET /projects/{project_id}/placeholder_resources."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/placeholder_resources")
        return r.json()

    async def get_assignment_subtask(
        self, project_id: int | str, assignment_id: int | str, subtask_id: int | str
    ) -> Any:
        """GET /projects/{project_id}/assignments/{assignment_id}/subtasks/{subtask_id}."""
        r = await self._request(
            "GET",
            f"/projects/{_path_id(project_id)}/assignments/{_path_id(assignment_id)}/subtasks/{_path_id(subtask_id)}",
        )
        return r.json()

    async def update_assignment_subtask(
        self, project_id: int | str, assignment_id: int | str, subtask_id: int | str, data: dict[str, Any]
    ) -> Any:
        """PUT /projects/{project_id}/assignments/{assignment_id}/subtasks/{subtask_id}."""
        r = await self._request(
            "PUT",
            f"/projects/{_path_id(project_id)}/assignments/{_path_id(assignment_id)}/subtasks/{_path_id(subtask_id)}",
            json_data=data,
        )
        return r.json()

    async def get_project_assignment(self, project_id: int | str, assignment_id: int | str) -> Any:
        """GET /projects/{project_id}/assignments/{assignment_id}."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/assignments/{_path_id(assignment_id)}")
        return r.json()

    async def update_project_assignment(
        self, project_id: int | str, assignment_id: int | str, data: dict[str, Any]
    ) -> Any:
        """PUT /projects/{project_id}/assignments/{assignment_id}."""
        r = await self._request(
            "PUT",
            f"/projects/{_path_id(project_id)}/assignments/{_path_id(assignment_id)}",
            json_data=data,
        )
        return r.json()

    async def delete_project_assignment(self, project_id: int | str, assignment_id: int | str) -> Any:
        """DELETE /projects/{project_id}/assignments/{assignment_id}."""
        r = await self._request(
            "DELETE",
            f"/projects/{_path_id(project_id)}/assignments/{_path_id(assignment_id)}",
            allow_statuses=frozenset({200, 204}),
        )
        return r.json() if r.content else {"status": "deleted", "id": assignment_id}

    async def get_user_assignment(self, user_id: int | str, assignment_id: int | str) -> Any:
        """GET /users/{user_id}/assignments/{assignment_id}."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}/assignments/{_path_id(assignment_id)}")
        return r.json()

    async def update_user_assignment(self, user_id: int | str, assignment_id: int | str, data: dict[str, Any]) -> Any:
        """PUT /users/{user_id}/assignments/{assignment_id}."""
        r = await self._request(
            "PUT",
            f"/users/{_path_id(user_id)}/assignments/{_path_id(assignment_id)}",
            json_data=data,
        )
        return r.json()

    async def delete_user_assignment(self, user_id: int | str, assignment_id: int | str) -> Any:
        """DELETE /users/{user_id}/assignments/{assignment_id}."""
        r = await self._request(
            "DELETE",
            f"/users/{_path_id(user_id)}/assignments/{_path_id(assignment_id)}",
            allow_statuses=frozenset({200, 204}),
        )
        return r.json() if r.content else {"status": "deleted", "id": assignment_id}

    async def get_status_option(self, status_option_id: int | str) -> Any:
        """GET /status_options/{status_option_id}."""
        r = await self._request("GET", f"/status_options/{_path_id(status_option_id)}")
        return r.json()

    async def list_bill_rates(self, params: dict[str, Any] | None = None) -> Any:
        """GET /bill_rates."""
        r = await self._request("GET", "/bill_rates", params=params)
        return r.json()

    async def get_bill_rate(self, bill_rate_id: int | str) -> Any:
        """GET /bill_rates/{bill_rate_id}."""
        r = await self._request("GET", f"/bill_rates/{_path_id(bill_rate_id)}")
        return r.json()

    async def list_availability_blocks(self, user_id: int | str, params: dict[str, Any] | None = None) -> Any:
        """GET /users/{user_id}/availabilities."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}/availabilities", params=params)
        return r.json()

    async def get_availability_block(self, user_id: int | str, availability_id: int | str) -> Any:
        """GET /users/{user_id}/availabilities/{id}."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}/availabilities/{_path_id(availability_id)}")
        return r.json()

    async def create_availability_block(self, user_id: int | str, data: dict[str, Any]) -> Any:
        """POST /users/{user_id}/availabilities."""
        r = await self._request("POST", f"/users/{_path_id(user_id)}/availabilities", json_data=data)
        return r.json()

    async def update_availability_block(
        self, user_id: int | str, availability_id: int | str, data: dict[str, Any]
    ) -> Any:
        """PUT /users/{user_id}/availabilities/{id}."""
        r = await self._request(
            "PUT",
            f"/users/{_path_id(user_id)}/availabilities/{_path_id(availability_id)}",
            json_data=data,
        )
        return r.json()

    async def delete_availability_block(self, user_id: int | str, availability_id: int | str) -> Any:
        """DELETE /users/{user_id}/availabilities/{id}."""
        r = await self._request(
            "DELETE",
            f"/users/{_path_id(user_id)}/availabilities/{_path_id(availability_id)}",
            allow_statuses=frozenset({200, 204}),
        )
        return r.json() if r.content else {"status": "deleted", "id": availability_id}

    async def get_discipline(self, discipline_id: int | str) -> Any:
        """GET /disciplines/{discipline_id}."""
        r = await self._request("GET", f"/disciplines/{_path_id(discipline_id)}")
        return r.json()

    async def get_role(self, role_id: int | str) -> Any:
        """GET /roles/{role_id}."""
        r = await self._request("GET", f"/roles/{_path_id(role_id)}")
        return r.json()

    async def get_webhook(self, webhook_id: int | str) -> Any:
        """GET /webhooks/{webhook_id}."""
        r = await self._request("GET", f"/webhooks/{_path_id(webhook_id)}")
        return r.json()

    async def get_project_expense_item(self, project_id: int | str, expense_item_id: int | str) -> Any:
        """GET /projects/{project_id}/expense_items/{expense_item_id}."""
        r = await self._request("GET", f"/projects/{_path_id(project_id)}/expense_items/{_path_id(expense_item_id)}")
        return r.json()

    async def get_user_expense_item(self, user_id: int | str, expense_item_id: int | str) -> Any:
        """GET /users/{user_id}/expense_items/{expense_item_id}."""
        r = await self._request("GET", f"/users/{_path_id(user_id)}/expense_items/{_path_id(expense_item_id)}")
        return r.json()

    async def get_project_custom_field_value(self, project_id: int | str, custom_field_value_id: int | str) -> Any:
        """GET /projects/{project_id}/custom_field_values/{custom_field_value_id}."""
        r = await self._request(
            "GET",
            f"/projects/{_path_id(project_id)}/custom_field_values/{_path_id(custom_field_value_id)}",
        )
        return r.json()

    async def get_user_custom_field_value(self, user_id: int | str, custom_field_value_id: int | str) -> Any:
        """GET /users/{user_id}/custom_field_values/{custom_field_value_id}."""
        r = await self._request(
            "GET",
            f"/users/{_path_id(user_id)}/custom_field_values/{_path_id(custom_field_value_id)}",
        )
        return r.json()

    async def export_report_csv(self, data: dict[str, Any]) -> tuple[str, int]:
        """POST /reports/underlying_data.csv. Returns the CSV text and its byte length.

        The published export operation and the Resource Management docs give no smaller byte
        limit (https://developers.smartsheet.com/api/resource_management/openapi). Callers cap
        the body at 10 MB (10 * 1024 * 1024 bytes).
        """
        r = await self._request("POST", "/reports/underlying_data.csv", json_data=data)
        return r.text, len(r.content)

    async def list_api_tokens(self) -> Any:
        """GET /api_tokens on the operation server ``/api`` (not ``/api/v1``).

        The RM Authentication page
        (https://developers.smartsheet.com/api/resource_management/getting-started/authentication)
        requires an RM API token on Smartsheet Gov and does not say these token operations are
        unsupported there, so the call uses the configured base URL on that host as well.
        """
        r = await self._request("GET", "/api_tokens", api_base="root")
        return r.json()

    async def collect_api_tokens(self) -> list[dict[str, Any]]:
        """Follow ``APITokensResponse.paging.next`` until it is null.

        Raises ``ValueError`` when a page is not the documented object (``data`` list and
        ``paging.next``). Token strings seen on a page are remembered for later redaction.
        The pages are not logged.
        """
        params: dict[str, str] | None = None
        seen: set[tuple[tuple[str, str], ...]] = set()
        found: list[dict[str, Any]] = []
        while True:
            key = tuple(sorted((params or {}).items()))
            if key in seen:
                raise ValueError("paging next repeated a page already fetched")
            seen.add(key)
            response = await self._request("GET", "/api_tokens", params=params, api_base="root")
            try:
                body = response.json()
            except Exception as exc:
                raise ValueError("API token list was not JSON") from exc
            if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                raise ValueError("API token list body is missing data")
            paging = body.get("paging")
            nxt = paging.get("next") if isinstance(paging, dict) else None
            if not isinstance(paging, dict) or ("next" in paging and nxt is not None and not isinstance(nxt, str)):
                raise ValueError("API token list paging is invalid")
            if "next" not in paging:
                raise ValueError("API token list paging is invalid")
            remember_token_values(body)
            for item in body["data"]:
                if not isinstance(item, dict):
                    raise ValueError("API token list entry is not an object")
                found.append(item)
            if nxt is None:
                return found
            if not nxt.strip():
                raise ValueError("API token list paging next is empty")
            next_path, params = self._paging_next_target(nxt)
            if next_path.rstrip("/") != "/api_tokens":
                raise ValueError("paging next is not an API token page")

    async def create_api_token(self, title: str | None = None) -> Any:
        """POST /api_tokens. ``title`` is a query parameter and must not be ``primary``."""
        params = {"title": title} if title is not None else None
        r = await self._request("POST", "/api_tokens", params=params, api_base="root")
        return r.json()

    async def update_api_token(self, token_id: int | str, title: str) -> Any:
        """PUT /api_tokens/{id}. ``title`` is a required query parameter."""
        r = await self._request(
            "PUT",
            f"/api_tokens/{_path_id(token_id)}",
            params={"title": title},
            api_base="root",
        )
        return r.json()

    async def delete_api_token(self, token_id: int | str) -> Any:
        """DELETE /api_tokens/{id}."""
        r = await self._request(
            "DELETE",
            f"/api_tokens/{_path_id(token_id)}",
            api_base="root",
            allow_statuses=frozenset({200, 204}),
        )
        return r.json() if r.content else {"status": "deleted", "id": token_id}

    async def renew_api_token(self, token_id: int | str) -> Any:
        """POST /api_tokens/renew/{id}. Deletes the token and creates a new one."""
        r = await self._request("POST", f"/api_tokens/renew/{_path_id(token_id)}", api_base="root")
        return r.json()
