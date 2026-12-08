"""Optional ``rebuild_assignments`` query parameter on the project bill-rate update.

The published Resource Management OpenAPI document (operation ``putProjectBillRate``) lists
``rebuild_assignments`` as an optional boolean query parameter: "If true, rebuilds all future
assignments with the new bill rate. Only affects assignments that have not yet started; ignores
in-progress and past assignments that have already started." All HTTP is mocked.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from tests.test_coverage_gaps import _body, _call, _fail, _query

from smartsheet_rm_mcp import server
from smartsheet_rm_mcp.client import SmartsheetRMClient
from smartsheet_rm_mcp.config import settings
from smartsheet_rm_mcp.errors import clear_remembered_secrets
from smartsheet_rm_mcp.server import create_server


class Inbox:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.responder: Callable[[httpx.Request], httpx.Response] = lambda _request: httpx.Response(
            200, json={"ok": True, "id": 1}
        )


@pytest.fixture
def inbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[Inbox]:
    for var in (
        "SMARTSHEET_RM_PROFILE",
        "SMARTSHEET_RM_READONLY",
        "SMARTSHEET_RM_ALLOW_BULK_DESTRUCTIVE",
        "SMARTSHEET_RM_ENABLE_TOOL_SEARCH",
        "SMARTSHEET_RM_ENABLE_CODE_MODE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(settings, "READONLY", False)
    box = Inbox()

    def handler(request: httpx.Request) -> httpx.Response:
        box.requests.append(request)
        return box.responder(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.rm.smartsheet.com/api/v1")
    monkeypatch.setattr(server, "_client", SmartsheetRMClient(api_token="test-token", http_client=http))
    clear_remembered_secrets()
    yield box
    clear_remembered_secrets()


TOOL = "projects_update_project_bill_rate"
PATH = "/api/v1/projects/3/bill_rates/9"
SPEC_WORDING = (
    "If true, rebuilds all future assignments with the new bill rate. Only affects assignments that have "
    "not yet started; ignores in-progress and past assignments that have already started."
)


def _raw_query(req: httpx.Request) -> bytes:
    query = req.url.query
    return query if isinstance(query, bytes) else query.encode()


@pytest.mark.parametrize(
    ("flag", "expected_query"),
    [
        ({}, b""),
        ({"rebuild_assignments": True}, b"rebuild_assignments=true"),
        ({"rebuild_assignments": False}, b"rebuild_assignments=false"),
        ({"rebuild_assignments": None}, b""),
    ],
)
async def test_tool_sends_rebuild_assignments_only_when_set(
    inbox: Inbox, flag: dict[str, Any], expected_query: bytes
) -> None:
    await _call(TOOL, {"project_id": 3, "bill_rate_id": 9, "rate": 100} | flag)
    (req,) = inbox.requests
    assert req.method == "PUT"
    assert req.url.path == PATH
    assert _raw_query(req) == expected_query
    assert _body(req) == {"rate": 100}


async def test_tool_body_fields_unchanged_with_flag(inbox: Inbox) -> None:
    await _call(
        TOOL,
        {
            "project_id": 3,
            "bill_rate_id": 9,
            "rate": 125.5,
            "starts_at": "2026-01-01",
            "ends_at": "2026-02-01",
            "role_id": 2,
            "discipline_id": 3,
            "user_id": 8,
            "assignable_id": 4,
            "rebuild_assignments": True,
        },
    )
    (req,) = inbox.requests
    assert _query(req) == {"rebuild_assignments": ["true"]}
    assert _body(req) == {
        "rate": 125.5,
        "starts_at": "2026-01-01",
        "ends_at": "2026-02-01",
        "role_id": 2,
        "discipline_id": 3,
        "user_id": 8,
        "assignable_id": 4,
    }
    assert "rebuild_assignments" not in _body(req)


async def test_tool_flag_alone_is_refused_and_sends_nothing(inbox: Inbox) -> None:
    err = await _fail(TOOL, {"project_id": 3, "bill_rate_id": 9, "rebuild_assignments": True})
    assert err["error"]["type"] == "invalid_request"
    assert err["error"]["message"] == "No update fields provided"
    assert inbox.requests == []


async def test_tool_schema_and_annotations() -> None:
    tools = {t.name: t for t in await create_server(profile="full").list_tools()}
    tool = tools[TOOL]
    schema = tool.parameters
    prop = schema["properties"]["rebuild_assignments"]
    assert sorted(option.get("type", "") for option in prop["anyOf"]) == ["boolean", "null"]
    assert prop["default"] is None
    assert "rebuild_assignments" not in schema.get("required", [])
    assert prop["description"] == SPEC_WORDING
    assert list(schema["properties"])[-1] == "rebuild_assignments"
    assert "confirm" not in schema["properties"]
    ann = tool.annotations
    assert ann is not None
    assert (ann.read_only_hint, ann.destructive_hint, ann.idempotent_hint, ann.open_world_hint) == (
        False,
        False,
        False,
        True,
    )


@pytest.mark.parametrize(
    ("kwargs", "expected_query"),
    [
        ({}, b""),
        ({"rebuild_assignments": None}, b""),
        ({"rebuild_assignments": True}, b"rebuild_assignments=true"),
        ({"rebuild_assignments": False}, b"rebuild_assignments=false"),
    ],
)
async def test_client_query_string_at_client_boundary(kwargs: dict[str, Any], expected_query: bytes) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": 9})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.rm.smartsheet.com/api/v1")
    client = SmartsheetRMClient(api_token="test-token", http_client=http)
    result = await client.update_project_bill_rate(3, 9, {"rate": 100}, **kwargs)
    assert result == {"id": 9}
    (req,) = seen
    assert req.method == "PUT"
    assert req.url.path == PATH
    assert _raw_query(req) == expected_query
    assert json.loads(req.content) == {"rate": 100}
