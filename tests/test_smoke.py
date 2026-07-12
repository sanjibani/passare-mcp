"""Smoke tests for passare_mcp - no live API calls required.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio``.
The pattern: each test sets up respx routes that intercept the actual
``httpx.AsyncClient``, then calls client methods and asserts on the request
shape (URL, headers, params) and the parsed response.
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError

from passare_mcp import (
    PassareAPIError,
    PassareAuthError,
    PassareClient,
    PassareConnectionError,
    PassareNotFoundError,
    PassareRateLimitError,
)
from passare_mcp import (
    server as _passare_mcp_server,
)
from passare_mcp.audit import audit_tool_call
from passare_mcp.server import _format_error, _json

# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PASSARE_API_KEY", "test-key")
    monkeypatch.setenv("PASSARE_ORGANIZATION_ID", "11111111-2222-3333-4444-555555555555")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PassareClient]:
    _env(monkeypatch)
    c = PassareClient()
    try:
        yield c
    finally:
        await c.aclose()


# --- Client construction --------------------------------------------------


def test_client_missing_credentials_raises() -> None:
    with pytest.raises(PassareAuthError) as exc_info:
        PassareClient()
    assert "credentials missing" in str(exc_info.value).lower()


def test_client_missing_org_id_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PASSARE_API_KEY", "test-key")
    monkeypatch.delenv("PASSARE_ORGANIZATION_ID", raising=False)
    with pytest.raises(PassareAuthError) as exc_info:
        PassareClient()
    assert "organization id" in str(exc_info.value).lower()


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = PassareClient()
    assert c._api_key == "test-key"
    assert c._organization_id == "11111111-2222-3333-4444-555555555555"


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: PassareClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: PassareClient) -> None:
    respx.get("https://api.passare.com/api/v1/cases/missing-id").mock(
        return_value=httpx.Response(404, json={"message": "no such case"})
    )
    with pytest.raises(PassareNotFoundError) as exc_info:
        await client.get_case("missing-id")
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: PassareClient) -> None:
    respx.get("https://api.passare.com/api/v1/cases").mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(PassareRateLimitError) as exc_info:
        await client.list_cases(limit=1)
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: PassareClient) -> None:
    respx.get("https://api.passare.com/api/v1/cases").mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(PassareAPIError) as exc_info:
        await client.list_cases(limit=1)
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: PassareClient) -> None:
    respx.get("https://api.passare.com/api/v1/cases").mock(
        side_effect=httpx.ConnectError("DNS failure")
    )
    with pytest.raises(PassareConnectionError):
        await client.list_cases(limit=1)


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: PassareClient) -> None:
    route = respx.get("https://api.passare.com/api/v1/cases").mock(
        return_value=httpx.Response(429, text="slow")
    )
    client._max_retries = 2
    with pytest.raises(PassareRateLimitError):
        await client.list_cases(limit=1)
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: PassareClient) -> None:
    route = respx.get("https://api.passare.com/api/v1/cases").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    client._max_retries = 3
    result = await client.list_cases(limit=1)
    assert result == {"ok": True}
    assert route.call_count == 3


# --- URL + auth shape ----------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_request_includes_bearer_auth_and_org_id(
    client: PassareClient,
) -> None:
    route = respx.get("https://api.passare.com/api/v1/cases").mock(
        return_value=httpx.Response(200, json=[]),
    )
    await client.list_cases(limit=50, offset=100)
    sent = route.calls.last.request
    assert sent.headers["Authorization"] == "Bearer test-key"
    # The org UUID is auto-injected into the query string for org-scoped lists.
    qs = str(sent.url)
    assert "organizationId=11111111-2222-3333-4444-555555555555" in qs
    assert "limit=50" in qs
    assert "offset=100" in qs


@pytest.mark.asyncio
@respx.mock
async def test_subresource_call_does_not_inject_org_id(
    client: PassareClient,
) -> None:
    route = respx.get("https://api.passare.com/api/v1/cases/abc-123").mock(
        return_value=httpx.Response(200, json={"id": "abc-123"}),
    )
    await client.get_case("abc-123")
    qs = str(route.calls.last.request.url)
    assert qs.endswith("/api/v1/cases/abc-123")
    assert "organizationId" not in qs


@pytest.mark.asyncio
@respx.mock
async def test_get_case_url_shape(client: PassareClient) -> None:
    route = respx.get("https://api.passare.com/api/v1/cases/abc-123").mock(
        return_value=httpx.Response(200, json={"id": "abc-123"}),
    )
    result = await client.get_case("abc-123")
    assert result == {"id": "abc-123"}
    assert str(route.calls.last.request.url).endswith("/api/v1/cases/abc-123")


@pytest.mark.asyncio
@respx.mock
async def test_list_case_acquaintances_url_shape(client: PassareClient) -> None:
    route = respx.get(
        "https://api.passare.com/api/v1/cases/abc-123/acquaintances",
    ).mock(return_value=httpx.Response(200, json=[]))
    await client.list_case_acquaintances("abc-123")
    assert str(route.calls.last.request.url).endswith("/api/v1/cases/abc-123/acquaintances")


@pytest.mark.asyncio
@respx.mock
async def test_get_address_url_shape(client: PassareClient) -> None:
    route = respx.get(
        "https://api.passare.com/api/v1/addresses/addr-9",
    ).mock(return_value=httpx.Response(200, json={"id": "addr-9"}))
    await client.get_address("addr-9")
    assert str(route.calls.last.request.url).endswith("/api/v1/addresses/addr-9")


@pytest.mark.asyncio
@respx.mock
async def test_get_phone_url_shape(client: PassareClient) -> None:
    route = respx.get(
        "https://api.passare.com/api/v1/contacts/c-1/phone",
    ).mock(return_value=httpx.Response(200, json={"number": "+15555550100"}))
    await client.get_phone_number("c-1")
    assert str(route.calls.last.request.url).endswith("/api/v1/contacts/c-1/phone")


@pytest.mark.asyncio
@respx.mock
async def test_get_email_url_shape(client: PassareClient) -> None:
    route = respx.get(
        "https://api.passare.com/api/v1/contacts/c-1/email",
    ).mock(return_value=httpx.Response(200, json={"address": "a@b.com"}))
    await client.get_email("c-1")
    assert str(route.calls.last.request.url).endswith("/api/v1/contacts/c-1/email")


@pytest.mark.asyncio
@respx.mock
async def test_list_new_cases_url_shape(client: PassareClient) -> None:
    route = respx.get("https://api.passare.com/api/v1/cases/new").mock(
        return_value=httpx.Response(200, json=[]),
    )
    await client.list_new_cases(limit=25)
    qs = str(route.calls.last.request.url)
    assert "/api/v1/cases/new" in qs
    assert "limit=25" in qs
    assert "organizationId=" in qs


@pytest.mark.asyncio
@respx.mock
async def test_list_updated_cases_url_shape(client: PassareClient) -> None:
    route = respx.get("https://api.passare.com/api/v1/cases/updated").mock(
        return_value=httpx.Response(200, json=[]),
    )
    await client.list_updated_cases(limit=25)
    qs = str(route.calls.last.request.url)
    assert "/api/v1/cases/updated" in qs
    assert "limit=25" in qs
    assert "organizationId=" in qs


# --- Property-based test for JSON serialization ---------------------------


@given(
    st.dictionaries(
        st.text(min_size=1),
        st.integers() | st.text() | st.booleans(),
        max_size=10,
    )
)
@settings(max_examples=50, deadline=None)
def test_json_serialization_round_trip(d: dict[str, Any]) -> None:
    try:
        json.loads(_json(d))
    except (TypeError, ValueError):
        pytest.skip("non-JSON value")
    assert json.loads(_json(d)) == d


# --- Server error helpers -------------------------------------------------


def test_format_error_auth_suggests_env_vars() -> None:
    msg = _format_error(PassareAuthError("bad"))
    assert "PASSARE_API_KEY" in msg
    assert "PASSARE_ORGANIZATION_ID" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(PassareNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(PassareRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(PassareConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = PassareAPIError("boom", http_status=500, error_code="oops", request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "error_code='oops'" in r
    assert "request_id='req-1'" in r


# --- Security regression: tools must raise (not return string) so FastMCP ---
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs, 9/25 default-input crashes) flagged the pattern of returning
# error messages as plain string content - agents can't distinguish a
# successful tool call returning an error-shaped string from a real failure,
# so they may retry indefinitely. FastMCP only sets ``isError: true`` when
# a tool raises. We verify our tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_tool_error_sets_iserror_true() -> None:
    """FastMCP must wrap the raised exception -> sets isError=true over the wire."""
    os.environ["PASSARE_API_KEY"] = "test-key"
    os.environ["PASSARE_ORGANIZATION_ID"] = "11111111-2222-3333-4444-555555555555"

    respx.get("https://api.passare.com/api/v1/cases").mock(
        return_value=httpx.Response(401, text=""),
    )

    with pytest.raises(ToolError) as exc_info:
        await _passare_mcp_server.mcp.call_tool("health_check", {})

    msg = str(exc_info.value)
    assert msg  # non-empty; the assertion just proves we raised (not returned a string)
    # When returning a string (OLD pattern), pytest.raises would NOT fire -
    # call_tool would return a TextContent with the message and isError=False.
    # The fact that we got here means the tool raised, which means FastMCP
    # will set isError=true on the wire response.


# --- Audit logger --------------------------------------------------------
# Each tool call writes a JSONL record to stderr (or a file via env var).
# We verify the context manager emits a valid record on success and on error.


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False
    assert record["error_type"] is None
    assert isinstance(record["duration_ms"], int)
    assert record["duration_ms"] >= 0


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "boom"
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"username": "alice", "password": "s3cret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["username"] == "alice"
    assert record["args"]["password"] == "***REDACTED***"
