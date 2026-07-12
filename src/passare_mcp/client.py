"""Async HTTP client for Passare.

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling and transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.

Auth model (per https://www.passare.com/api — "Public API" program):

- PASSARE_API_KEY: bearer token issued by Passare after you fill out the
  API access form (https://www.passare.com/api).
- PASSARE_ORGANIZATION_ID: UUID identifying the funeral home / org.
  Every ``GET /cases`` call is scoped to this org; sub-resource GETs
  (case details, address, phone, email) require only the API key.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import structlog

from . import __version__
from .exceptions import (
    PassareAPIError,
    PassareAuthError,
    PassareConnectionError,
    PassareError,
    PassareNotFoundError,
    PassareRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_BASE_URL = "https://api.passare.com"
DEFAULT_TIMEOUT = 30.0
API_PATH_PREFIX = "/api/v1"

# Connection pool sizing - httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

# Cyclr docs hint that Passare is conservative on rate limiting; most
# partners poll once per minute for "new cases" / "updated cases". We
# retry 429 up to DEFAULT_MAX_RETRIES with full jitter.
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --- HTTP status to exception dispatch ---------------------------------------
#
# Single source of truth for "given an HTTP status code, which typed exception
# do we raise?". Each entry is (matcher, ExceptionClass, message_builder).
# Adding a new status code = one row, no new if/elif branches.
from collections.abc import Callable  # noqa: E402  (placed here for top-down readability)


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
        or response.headers.get("x-correlation-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 sec 7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"Passare resource not found: {r.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"Passare rejected the request (HTTP {r.status_code}). "
        "Check PASSARE_API_KEY and PASSARE_ORGANIZATION_ID."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "Passare rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"Passare server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[
        Callable[[int], bool],
        type[PassareError],
        Callable[[httpx.Response], str],
    ]
] = [
    (lambda c: c == 404, PassareNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), PassareAuthError, _msg_auth),
    (lambda c: c == 429, PassareRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, PassareAPIError, _msg_server_error),
]


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


class PassareClient:
    """Async client for Passare's REST API.

    Auth: API key in ``Authorization: Bearer`` header. Organization UUID is
    sent as a query parameter for org-scoped list endpoints (cases, new cases,
    updated cases).
    """

    def __init__(
        self,
        api_key: str | None = None,
        organization_id: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        api_key = api_key or os.environ.get("PASSARE_API_KEY")
        organization_id = organization_id or os.environ.get("PASSARE_ORGANIZATION_ID")

        if not api_key:
            raise PassareAuthError(
                "Passare credentials missing. Set PASSARE_API_KEY "
                "(request via https://www.passare.com/api)."
            )
        if not organization_id:
            raise PassareAuthError(
                "Passare organization id missing. Set PASSARE_ORGANIZATION_ID "
                "(UUID Passare gives you alongside the API key)."
            )

        assert api_key is not None
        assert organization_id is not None
        self._api_key: str = api_key
        self._organization_id: str = organization_id
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"passare_mcp/{__version__}",
                "Accept": "application/json",
            },
            follow_redirects=False,
        )

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> PassareClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- Request execution ----------------------------------------------------

    def _build_url(
        self,
        path: str,
        params: dict[str, Any] | None,
        *,
        scope_to_org: bool = False,
    ) -> str:
        """Compose full URL with regular params.

        ``scope_to_org=True`` auto-injects the ``organizationId`` query param.
        Use it for org-scoped list endpoints (``GET /cases``, ``GET /cases/new``,
        ``GET /cases/updated``). Sub-resource GETs (``GET /cases/{id}``,
        ``GET /addresses/{id}``, ``GET /contacts/{id}/phone``,
        ``GET /contacts/{id}/email``) are already org-scoped on the server
        via the bearer token, so leave the URL clean.
        """
        merged: dict[str, Any] = dict(params or {})
        if scope_to_org:
            merged.setdefault("organizationId", self._organization_id)
        if not merged:
            return f"{API_PATH_PREFIX}{path}"
        clean = {k: str(v) for k, v in merged.items() if v is not None}
        query = urlencode(clean, doseq=True)
        return f"{API_PATH_PREFIX}{path}?{query}" if query else f"{API_PATH_PREFIX}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        scope_to_org: bool = False,
    ) -> Any:
        """Issue an authenticated request with retry on transient errors."""
        url_path = self._build_url(path, params, scope_to_org=scope_to_org)
        full_url = f"{self._base_url}{url_path}"

        last_exc: PassareError | None = None
        for attempt in range(self._max_retries + 1):
            headers = {"Authorization": f"Bearer {self._api_key}"}
            if json is not None:
                headers["Content-Type"] = "application/json"

            log.info("request.start", method=method, path=url_path, attempt=attempt)
            t0 = time.monotonic()
            try:
                response = await self._client.request(method, full_url, json=json, headers=headers)
            except httpx.HTTPError as exc:
                duration_ms = (time.monotonic() - t0) * 1000
                log.warning(
                    "request.connection_error",
                    method=method,
                    path=url_path,
                    error=str(exc),
                    duration_ms=round(duration_ms, 1),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise PassareConnectionError(
                    f"Network failure calling Passare {method} {url_path}: {exc}",
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "request.end",
                method=method,
                path=url_path,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                log.warning(
                    "request.retry",
                    method=method,
                    path=url_path,
                    status=response.status_code,
                    attempt=attempt,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

            if 200 <= response.status_code < 300:
                text = response.text
                if not text:
                    return None
                try:
                    return response.json()
                except ValueError:
                    return text

            try:
                self._raise_for_status(response)
            except PassareRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (PassareAPIError, PassareAuthError, PassareNotFoundError):
                raise
            except PassareError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception.

        Uses the ``_STATUS_DISPATCH`` table (defined at module level). Adding
        a new status code = one row, no new branches.
        """
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is PassareRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        # Fallback for any 3xx or other non-2xx we haven't classified.
        raise PassareAPIError(
            f"Passare returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ----- Resource methods ---------------------------------------------------
    # The Passare Public API (per https://cyclr.com/integrate/passare and
    # https://www.passare.com/api) currently exposes these resource groups:
    #   Cases   - list, get, list_acquaintances, list_new, list_updated
    #   Address - get
    #   Contacts - get_phone, get_email
    # Every org-scoped list call carries the org UUID via the
    # ``organizationId`` query param. Sub-resource GETs (case by id,
    # address by id, contact phone/email) are org-scoped on the server.

    # --- Cases ---------------------------------------------------------------

    async def list_cases(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List every case in the org. Optional pagination via limit/offset."""
        params: dict[str, Any] = {}
        if limit is not None:
            params["limit"] = limit
        if offset is not None:
            params["offset"] = offset
        return await self._request(
            "GET",
            "/cases",
            params=params,
            scope_to_org=True,
        )

    async def get_case(self, case_id: str) -> Any:
        """Retrieve a single case by its Passare UUID."""
        return await self._request("GET", f"/cases/{case_id}")

    async def list_case_acquaintances(self, case_id: str) -> Any:
        """List acquaintances (family / next of kin) for a specific case."""
        return await self._request("GET", f"/cases/{case_id}/acquaintances")

    async def list_new_cases(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List cases newly created since the last poll.

        Cyclr's description: "Returns a list of all new cases by the given
        organisation UUID since last run." Suitable for incremental sync.
        """
        params: dict[str, Any] = {}
        if limit is not None:
            params["limit"] = limit
        if offset is not None:
            params["offset"] = offset
        return await self._request(
            "GET",
            "/cases/new",
            params=params,
            scope_to_org=True,
        )

    async def list_updated_cases(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Any:
        """List cases updated since the last poll.

        Cyclr's description: "Returns a list of all updated cases by the
        given organisation UUID since last run." Suitable for incremental
        sync of edit history.
        """
        params: dict[str, Any] = {}
        if limit is not None:
            params["limit"] = limit
        if offset is not None:
            params["offset"] = offset
        return await self._request(
            "GET",
            "/cases/updated",
            params=params,
            scope_to_org=True,
        )

    # --- Address -------------------------------------------------------------

    async def get_address(self, address_id: str) -> Any:
        """Retrieve an address by its Passare UUID."""
        return await self._request("GET", f"/addresses/{address_id}")

    # --- Contacts ------------------------------------------------------------

    async def get_phone_number(self, contact_id: str) -> Any:
        """Retrieve a contact's phone number by the contact UUID."""
        return await self._request("GET", f"/contacts/{contact_id}/phone")

    async def get_email(self, contact_id: str) -> Any:
        """Retrieve a contact's email address by the contact UUID."""
        return await self._request("GET", f"/contacts/{contact_id}/email")

    # --- Ping ----------------------------------------------------------------

    async def health_check(self) -> Any:
        """Verify credentials. Calls the cheapest list endpoint (limit=1)."""
        return await self._request(
            "GET",
            "/cases",
            params={"limit": 1},
            scope_to_org=True,
        )
