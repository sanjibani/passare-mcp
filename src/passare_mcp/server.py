"""passare_mcp MCP server.

Exposes Passare's Public API as MCP tools so Claude / Cursor / any MCP
client can read funeral-home case data without writing a single line of
integration code.

Quick start::

    pip install -e .
    export PASSARE_API_KEY=...
    export PASSARE_ORGANIZATION_ID=...
    passare_mcp

See https://www.passare.com/api for the API access application form.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import PassareClient
from .exceptions import (
    PassareAPIError,
    PassareAuthError,
    PassareConnectionError,
    PassareError,
    PassareNotFoundError,
    PassareRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any Passare error as a human-readable MCP tool response.

    Bare ``raise`` inside the tool body lets FastMCP set ``isError=true`` on
    the wire response - per the Blackwell Systems audit (54 MCPs / 20 bugs),
    the anti-pattern is catching the exception and returning its message as
    a string, which makes the agent retry indefinitely.
    """
    if isinstance(e, PassareAuthError):
        return (
            "Authentication failed against Passare. "
            "Check PASSARE_API_KEY and PASSARE_ORGANIZATION_ID. "
            f"Details: {e}"
        )
    if isinstance(e, PassareNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, PassareRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"Passare rate limit hit.{wait} Slow down."
    if isinstance(e, PassareConnectionError):
        return f"Network failure talking to Passare: {e}"
    if isinstance(e, PassareAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"Passare API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, PassareError):
        return f"Passare error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "passare_mcp",
    instructions=(
        "Tools for Passare - the funeral home management platform used by "
        "thousands of independent US funeral homes. Read and retrieve cases, "
        "acquaintances (family / next of kin), addresses, and contact "
        "information. Auth is via the Passare Public API key + organization "
        "UUID (request access at https://www.passare.com/api). The org UUID "
        "is sent automatically on every call - you only need to pass a "
        "case_id or address_id / contact_id to fetch a specific record."
    ),
)


def _client() -> PassareClient:
    return PassareClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify Passare credentials and connectivity. Call this first.

    Use when: "is the Passare integration up?" or after a config change.
    Example: returns {"status": "ok"} on success.
    If this fails, every other tool will fail too - check PASSARE_API_KEY
    and PASSARE_ORGANIZATION_ID.
    """
    with audit_tool_call("health_check", {}) as audit:
        try:
            await _client().health_check()
        except PassareError:
            audit.set_result("error")
            raise
        out = _json({"status": "ok"})
        audit.set_result(out)
        return out


# --- Cases -----------------------------------------------------------------


@mcp.tool()
async def list_cases(
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """List every case for your Passare organization.

    Use when: "show me all open cases" or "give me a case inventory".
    Example: limit=50, offset=0 to page through 50 at a time.
    Cases include deceased info, service dates, status, and linked contacts.
    """
    with audit_tool_call("list_cases", {"limit": limit, "offset": offset}) as audit:
        try:
            data = await _client().list_cases(limit=limit, offset=offset)
        except PassareError as e:
            out = _format_error(e)
            audit.set_result(out)
            return out
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_case(case_id: str) -> str:
    """Retrieve a single case by its Passare UUID.

    Use when: "pull up case 7f3a-..." or "get the full record for case X".
    Example: case_id="7f3a1bcd-1234-5678-9abc-def012345678".
    Returns the full case payload: deceased, services, status, linked
    acquaintances, vitals, etc.
    """
    with audit_tool_call("get_case", {"case_id": case_id}) as audit:
        try:
            data = await _client().get_case(case_id)
        except PassareError as e:
            out = _format_error(e)
            audit.set_result(out)
            return out
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def list_case_acquaintances(case_id: str) -> str:
    """List acquaintances (family / next of kin) for a specific case.

    Use when: "who is the next of kin for case X?" or "give me the family
    contact list for this service".
    Example: case_id="7f3a1bcd-1234-5678-9abc-def012345678".
    Returns a list of contact records with name, relationship, and (after
    a follow-up call) phone + email.
    """
    with audit_tool_call(
        "list_case_acquaintances",
        {"case_id": case_id},
    ) as audit:
        try:
            data = await _client().list_case_acquaintances(case_id)
        except PassareError as e:
            out = _format_error(e)
            audit.set_result(out)
            return out
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def list_new_cases(
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """List cases newly created since the last poll (incremental sync).

    Use when: "what new cases came in this week?" or to drive a daily
    Passare -> CRM sync job. Cyclr's documented behavior: "Returns a list
    of all new cases by the given organisation UUID since last run."
    Example: limit=100, offset=0 to pull the latest 100 new cases.
    """
    with audit_tool_call(
        "list_new_cases",
        {"limit": limit, "offset": offset},
    ) as audit:
        try:
            data = await _client().list_new_cases(limit=limit, offset=offset)
        except PassareError as e:
            out = _format_error(e)
            audit.set_result(out)
            return out
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def list_updated_cases(
    limit: int | None = None,
    offset: int | None = None,
) -> str:
    """List cases updated since the last poll (incremental sync).

    Use when: "what cases changed today?" or to drive a status-dashboard
    refresh. Cyclr's documented behavior: "Returns a list of all updated
    cases by the given organisation UUID since last run."
    Example: limit=100, offset=0.
    """
    with audit_tool_call(
        "list_updated_cases",
        {"limit": limit, "offset": offset},
    ) as audit:
        try:
            data = await _client().list_updated_cases(limit=limit, offset=offset)
        except PassareError as e:
            out = _format_error(e)
            audit.set_result(out)
            return out
        out = _json(data)
        audit.set_result(out)
        return out


# --- Address ---------------------------------------------------------------


@mcp.tool()
async def get_address(address_id: str) -> str:
    """Retrieve a single address by its Passare UUID.

    Use when: "what's the service address for address id X?" or to resolve
    a case or acquaintance's linked address into a postal address.
    Example: address_id="3e2d4f56-7890-abcd-1234-567890abcdef".
    """
    with audit_tool_call("get_address", {"address_id": address_id}) as audit:
        try:
            data = await _client().get_address(address_id)
        except PassareError as e:
            out = _format_error(e)
            audit.set_result(out)
            return out
        out = _json(data)
        audit.set_result(out)
        return out


# --- Contacts --------------------------------------------------------------


@mcp.tool()
async def get_phone_number(contact_id: str) -> str:
    """Retrieve a contact's phone number by the contact UUID.

    Use when: "what's the phone number on file for contact X?" - typically
    called after list_case_acquaintances to resolve a contact_id into
    a callable number for a follow-up call.
    Example: contact_id="9a8b7c6d-5432-10fe-dcba-0987654321fe".
    """
    with audit_tool_call(
        "get_phone_number",
        {"contact_id": contact_id},
    ) as audit:
        try:
            data = await _client().get_phone_number(contact_id)
        except PassareError as e:
            out = _format_error(e)
            audit.set_result(out)
            return out
        out = _json(data)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_email(contact_id: str) -> str:
    """Retrieve a contact's email address by the contact UUID.

    Use when: "what's the email on file for contact X?" - typically called
    after list_case_acquaintances to resolve a contact_id into a
    deliverable email address for a follow-up message.
    Example: contact_id="9a8b7c6d-5432-10fe-dcba-0987654321fe".
    """
    with audit_tool_call("get_email", {"contact_id": contact_id}) as audit:
        try:
            data = await _client().get_email(contact_id)
        except PassareError as e:
            out = _format_error(e)
            audit.set_result(out)
            return out
        out = _json(data)
        audit.set_result(out)
        return out


def main() -> None:
    try:
        mcp.run()
    except PassareAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
