"""Projects, phases, and assignments domain sub-server for Smartsheet RM MCP."""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from smartsheet_rm_mcp.common import (
    ANNOTATION_DESTRUCTIVE,
    ANNOTATION_READ_ONLY,
    ANNOTATION_WRITE_SAFE,
    _destructive_gate,
    _invalid_request,
    _tool_failure,
    get_client,
    rm_tool,
)
from smartsheet_rm_mcp.errors import SmartsheetRMAPIError, redact_secrets
from smartsheet_rm_mcp.middleware import ProjectsDomainGuardMiddleware

logger = logging.getLogger("smartsheet_rm_mcp")

# The RM reference names the fixed allocation mode `fixed` in its description and `fixed_hours` in its
# enum, so the documented assignment creates send allocation_mode exactly as the caller gives it.
_ALLOCATION_MODE_DESCRIPTION = (
    "Allocation mode, sent unchanged: `percent` (the default; `percent` is then required), "
    "`hours_per_day` (`hours_per_day` is then required), or the fixed mode, which the API reference "
    "names `fixed` in its description and `fixed_hours` in its enum (`fixed_hours` is then required)."
)
_REBUILD_ASSIGNMENTS_DESCRIPTION = (
    "If true, rebuilds all future assignments with the new bill rate. Only affects assignments that have "
    "not yet started; ignores in-progress and past assignments that have already started."
)
_BUDGET_ITEM_TYPES = ("TimeFees", "TimeFeesDays", "Expenses")
_REPLACE_LIST_DETAIL = "Unlisted members are removed."

_PERCENT_DESCRIPTION = (
    "Share of the user's time as a fraction from 0 to 1. Required when allocation_mode is `percent`, "
    "which is the default; without it the call is refused before any request is sent."
)


@rm_tool
async def rm_list_projects(
    page: int = 1,
    per_page: int = 50,
    with_phases: bool = False,
    archived: bool | None = None,
    filter_field: str | None = None,
    filter_value: str | None = None,
    sort_field: str | None = None,
    sort_order: str = "asc",
) -> str:
    """List projects in Smartsheet RM with filtering, phase inclusion, and pagination."""
    params: dict[str, Any] = {"page": page, "per_page": per_page}
    if with_phases:
        params["with_phases"] = "true"
    if archived is not None:
        params["archived"] = "true" if archived else "false"
    if filter_field and filter_value:
        params["filter_field"] = filter_field
        params["filter_value"] = filter_value
    if sort_field:
        params["sort_field"] = sort_field
        params["sort_order"] = sort_order

    client = await get_client()
    data = await client.list_projects(params=params)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_project(project_id: int | str, with_phases: bool = True) -> str:
    """Get project details including budget, phases, client, and dates."""
    params: dict[str, Any] = {}
    if with_phases:
        params["with_phases"] = "true"
    client = await get_client()
    data = await client.get_project(project_id, params=params)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_create_project(
    name: str,
    client_id: int | str | None = None,
    project_state: str = "Tentative",
    project_type: str = "Billable",
    secure: bool = False,
    budget: float | None = None,
    budget_type: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    description: str | None = None,
) -> str:
    """Create a new project in Smartsheet RM."""
    payload: dict[str, Any] = {
        "name": name,
        "project_state": project_state,
        "project_type": project_type,
        "secure": secure,
    }
    if client_id is not None:
        payload["client_id"] = client_id
    if budget is not None:
        payload["budget"] = budget
    if budget_type is not None:
        payload["budget_type"] = budget_type
    if start_date:
        payload["starts_at"] = start_date
    if end_date:
        payload["ends_at"] = end_date
    if description:
        payload["description"] = description

    client = await get_client()
    data = await client.create_project(payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_project(
    project_id: int | str,
    name: str | None = None,
    project_state: str | None = None,
    budget: float | None = None,
    budget_type: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    description: str | None = None,
    archived: bool | None = None,
) -> str:
    """Update project metadata, state, dates, budget or archive status."""
    payload: dict[str, Any] = {}
    if name is not None:
        payload["name"] = name
    if project_state is not None:
        payload["project_state"] = project_state
    if budget is not None:
        payload["budget"] = budget
    if budget_type is not None:
        payload["budget_type"] = budget_type
    if start_date is not None:
        payload["starts_at"] = start_date
    if end_date is not None:
        payload["ends_at"] = end_date
    if description is not None:
        payload["description"] = description
    if archived is not None:
        payload["archived"] = archived

    if not payload:
        _invalid_request("No update fields provided")

    client = await get_client()
    data = await client.update_project(project_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_project(project_id: int | str, confirm: bool = False) -> str:
    """Delete a project (Destructive: requires confirm=True)."""
    gate = _destructive_gate(confirm, f"projects_delete_project({project_id})")
    if gate:
        return gate
    client = await get_client()
    data = await client.delete_project(project_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_project_users(
    project_id: int | str,
    page: int | None = None,
    per_page: int | None = None,
) -> str:
    """List users associated with or assigned to a specific project."""
    client = await get_client()
    params: dict[str, Any] = {}
    if page is not None:
        params["page"] = page
    if per_page is not None:
        params["per_page"] = per_page
    data = await client.list_project_users(project_id, params=params if params else None)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_project_phases(project_id: int | str) -> str:
    """List phases belonging to a project."""
    client = await get_client()
    data = await client.list_project_phases(project_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_project_phase(project_id: int | str, phase_id: int | str) -> str:
    """Get details for a specific project phase.

    Undocumented route: `GET /projects/{project_id}/phases/{phase_id}` is not in Smartsheet's Resource Management API reference or the archived 10,000ft API docs, so Smartsheet may change or remove it without notice. The reference documents only PUT and DELETE on that path; `GET /projects/{project_id}/phases` lists phases.
    """
    client = await get_client()
    data = await client.get_project_phase(project_id, phase_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_create_project_phase(
    project_id: int | str,
    name: str,
    start_date: str,
    end_date: str,
    budget: float | None = None,
    description: str | None = None,
) -> str:
    """Create a new phase under a project."""
    payload: dict[str, Any] = {
        "name": name,
        "starts_at": start_date,
        "ends_at": end_date,
    }
    if budget is not None:
        payload["budget"] = budget
    if description is not None:
        payload["description"] = description

    client = await get_client()
    data = await client.create_project_phase(project_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_project_phase(
    project_id: int | str,
    phase_id: int | str,
    name: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    budget: float | None = None,
    description: str | None = None,
) -> str:
    """Update an existing project phase."""
    payload: dict[str, Any] = {}
    if name is not None:
        payload["name"] = name
    if start_date is not None:
        payload["starts_at"] = start_date
    if end_date is not None:
        payload["ends_at"] = end_date
    if budget is not None:
        payload["budget"] = budget
    if description is not None:
        payload["description"] = description

    if not payload:
        _invalid_request("No update fields provided")

    client = await get_client()
    data = await client.update_project_phase(project_id, phase_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_project_phase(
    project_id: int | str,
    phase_id: int | str,
    confirm: bool = False,
) -> str:
    """Delete a project phase (Destructive: requires confirm=True)."""
    gate = _destructive_gate(confirm, f"projects_delete_project_phase({project_id}, {phase_id})")
    if gate:
        return gate
    client = await get_client()
    data = await client.delete_project_phase(project_id, phase_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_assignments(
    project_id: int | str | None = None,
    user_id: int | str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    page: int = 1,
    per_page: int = 50,
) -> str:
    """List resource scheduling assignments across projects or filtered by user/project."""
    params: dict[str, Any] = {"page": page, "per_page": per_page}
    if from_date:
        params["from"] = from_date
    if to_date:
        params["to"] = to_date

    client = await get_client()
    if project_id is not None:
        data = await client.list_project_assignments(project_id, params=params)
    elif user_id is not None:
        data = await client.list_user_assignments(user_id, params=params)
    else:
        data = await client.list_assignments(params=params)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_assignment(assignment_id: int | str) -> str:
    """Get details for a specific assignment."""
    client = await get_client()
    data = await client.get_assignment(assignment_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_create_assignment(
    project_id: int | str,
    user_id: int | str,
    start_date: str,
    end_date: str,
    percent: float | None = None,
    hours_per_day: float | None = None,
    fixed_hours: float | None = None,
    allocation_mode: str = "percent",
    phase_id: int | str | None = None,
    note: str | None = None,
) -> str:
    """Create a resource assignment on a project or phase (dates: YYYY-MM-DD)."""
    payload: dict[str, Any] = {
        "user_id": user_id,
        "assignable_id": phase_id or project_id,
        "starts_at": start_date,
        "ends_at": end_date,
        "allocation_mode": allocation_mode,
    }
    if percent is not None:
        payload["percent"] = percent
    if hours_per_day is not None:
        payload["hours_per_day"] = hours_per_day
    if fixed_hours is not None:
        payload["fixed_hours"] = fixed_hours
    if note:
        payload["note"] = note

    client = await get_client()
    data = await client.create_assignment(payload)
    return json.dumps(data, indent=2)


def _assignment_payload(
    start_date: str,
    end_date: str,
    allocation_mode: str,
    percent: float | None,
    hours_per_day: float | None,
    fixed_hours: float | None,
    description: str | None,
    status_option_id: int | str | None,
    bill_rate_id: int | str | None,
) -> dict[str, Any]:
    """Build the shared body for the documented project and user assignment creates.

    Each mode needs its value: percent mode (the default) needs percent, hours_per_day mode needs
    hours_per_day, and the fixed mode (``fixed`` or ``fixed_hours``) needs fixed_hours. A call
    without it is refused here, before any request is sent.
    """
    if allocation_mode == "percent" and percent is None:
        _invalid_request("percent is required when allocation_mode is percent (the default)")
    if allocation_mode == "hours_per_day" and hours_per_day is None:
        _invalid_request("hours_per_day is required when allocation_mode is hours_per_day")
    if allocation_mode in ("fixed", "fixed_hours") and fixed_hours is None:
        _invalid_request(f"fixed_hours is required when allocation_mode is {allocation_mode}")
    payload: dict[str, Any] = {"starts_at": start_date, "ends_at": end_date, "allocation_mode": allocation_mode}
    optional: dict[str, Any] = {
        "percent": percent,
        "hours_per_day": hours_per_day,
        "fixed_hours": fixed_hours,
        "description": description,
        "status_option_id": status_option_id,
        "bill_rate_id": bill_rate_id,
    }
    payload.update({key: value for key, value in optional.items() if value is not None})
    return payload


@rm_tool
async def rm_create_project_assignment(
    project_id: int | str,
    user_id: int | str,
    start_date: str,
    end_date: str,
    allocation_mode: Annotated[str, Field(description=_ALLOCATION_MODE_DESCRIPTION)] = "percent",
    percent: Annotated[float | None, Field(description=_PERCENT_DESCRIPTION)] = None,
    hours_per_day: float | None = None,
    fixed_hours: float | None = None,
    description: str | None = None,
    status_option_id: int | str | None = None,
    bill_rate_id: int | str | None = None,
) -> str:
    """Assign a user to a project on the documented route `POST /projects/{project_id}/assignments` (dates: YYYY-MM-DD).

    Set allocation_mode and the matching value: percent (the reference documents it as a fraction from
    0 to 1), hours_per_day, or fixed_hours for the fixed mode. allocation_mode is sent as given, because
    the reference names the fixed mode `fixed` in its description and `fixed_hours` in its schema.
    Percent mode is the default and requires percent; hours_per_day and the fixed mode require
    hours_per_day and fixed_hours. Without the matching value the call is refused before any request.
    """
    payload = _assignment_payload(
        start_date,
        end_date,
        allocation_mode,
        percent,
        hours_per_day,
        fixed_hours,
        description,
        status_option_id,
        bill_rate_id,
    )
    payload["user_id"] = user_id
    client = await get_client()
    data = await client.create_project_assignment(project_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_create_user_assignment(
    user_id: int | str,
    assignable_id: int | str,
    start_date: str,
    end_date: str,
    allocation_mode: Annotated[str, Field(description=_ALLOCATION_MODE_DESCRIPTION)] = "percent",
    percent: Annotated[float | None, Field(description=_PERCENT_DESCRIPTION)] = None,
    hours_per_day: float | None = None,
    fixed_hours: float | None = None,
    description: str | None = None,
    status_option_id: int | str | None = None,
    bill_rate_id: int | str | None = None,
) -> str:
    """Assign a user to a project, phase or leave type on the documented route `POST /users/{user_id}/assignments` (dates: YYYY-MM-DD).

    assignable_id is the project, phase or leave type ID. Set allocation_mode and the matching value:
    percent (the reference documents it as a fraction from 0 to 1), hours_per_day, or fixed_hours for the
    fixed mode. allocation_mode is sent as given, because the reference names the fixed mode `fixed` in
    its description and `fixed_hours` in its schema. Percent mode is the default and requires percent;
    hours_per_day and the fixed mode require hours_per_day and fixed_hours. Without the matching value
    the call is refused before any request.
    """
    payload = _assignment_payload(
        start_date,
        end_date,
        allocation_mode,
        percent,
        hours_per_day,
        fixed_hours,
        description,
        status_option_id,
        bill_rate_id,
    )
    payload["assignable_id"] = assignable_id
    client = await get_client()
    data = await client.create_user_assignment(user_id, payload)
    return json.dumps(data, indent=2)


def _assignment_update_payload(
    start_date: str | None,
    end_date: str | None,
    percent: float | None,
    hours_per_day: float | None,
    fixed_hours: float | None,
    note: str | None,
) -> dict[str, Any]:
    """Body for PUT assignment. Same keys as ``projects_update_assignment``."""
    payload: dict[str, Any] = {}
    if start_date is not None:
        payload["starts_at"] = start_date
    if end_date is not None:
        payload["ends_at"] = end_date
    if percent is not None:
        payload["percent"] = percent
    if hours_per_day is not None:
        payload["hours_per_day"] = hours_per_day
    if fixed_hours is not None:
        payload["fixed_hours"] = fixed_hours
    if note is not None:
        payload["note"] = note
    if not payload:
        _invalid_request("No update fields provided")
    return payload


@rm_tool
async def rm_update_assignment(
    assignment_id: int | str,
    start_date: str | None = None,
    end_date: str | None = None,
    percent: float | None = None,
    hours_per_day: float | None = None,
    fixed_hours: float | None = None,
    note: str | None = None,
) -> str:
    """Update dates, allocation percentage, or hours on an existing assignment."""
    payload = _assignment_update_payload(start_date, end_date, percent, hours_per_day, fixed_hours, note)
    client = await get_client()
    data = await client.update_assignment(assignment_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_assignment(assignment_id: int | str, confirm: bool = False) -> str:
    """Delete a resource assignment (Destructive: requires confirm=True)."""
    gate = _destructive_gate(confirm, f"projects_delete_assignment({assignment_id})")
    if gate:
        return gate
    client = await get_client()
    data = await client.delete_assignment(assignment_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_clone_project_schedule(
    source_project_id: int | str,
    target_project_name: str,
    new_start_date: str | None = None,
    client_id: int | str | None = None,
) -> str:
    """Duplicate project budget settings, timeline, and phase milestone structure to a new project."""
    client = await get_client()

    # 1. Fetch source project & phases
    source_project = await client.get_project(source_project_id, params={"with_phases": "true"})
    phases = await client.list_project_phases(source_project_id)
    phase_list = phases.get("data", []) if isinstance(phases, dict) else phases

    # 2. Create target project
    new_proj_payload: dict[str, Any] = {
        "name": target_project_name,
        "project_state": source_project.get("project_state", "Tentative"),
        "project_type": source_project.get("project_type", "Billable"),
        "secure": source_project.get("secure", False),
        "budget": source_project.get("budget"),
        "budget_type": source_project.get("budget_type"),
    }
    if client_id is not None:
        new_proj_payload["client_id"] = client_id
    elif source_project.get("client_id"):
        new_proj_payload["client_id"] = source_project.get("client_id")

    date_offset: timedelta | None = None
    if new_start_date:
        source_start_date = source_project.get("starts_at")
        if not source_start_date:
            _invalid_request("Source project has no starts_at date to calculate schedule offset")
        date_error: str | None = None
        try:
            date_offset = date.fromisoformat(new_start_date) - date.fromisoformat(source_start_date)
        except ValueError as exc:
            date_error = f"Invalid date format: {exc}"
        if date_error is not None:
            _invalid_request(date_error)
        assert date_offset is not None

        new_proj_payload["starts_at"] = new_start_date
        if source_project.get("ends_at"):
            try:
                new_proj_payload["ends_at"] = (date.fromisoformat(source_project["ends_at"]) + date_offset).isoformat()
            except ValueError:
                pass

    new_project = await client.create_project(new_proj_payload)
    new_proj_id = new_project.get("id")

    # 3. Recreate phases under target project
    created_phases = []
    if new_proj_id:
        for phase in phase_list:
            if isinstance(phase, dict):
                phase_start = phase.get("starts_at")
                phase_end = phase.get("ends_at")
                if date_offset is not None:
                    if phase_start:
                        try:
                            phase_start = (date.fromisoformat(phase_start) + date_offset).isoformat()
                        except ValueError:
                            pass
                    if phase_end:
                        try:
                            phase_end = (date.fromisoformat(phase_end) + date_offset).isoformat()
                        except ValueError:
                            pass
                phase_payload = {
                    "name": phase.get("name", "Phase"),
                    "starts_at": phase_start,
                    "ends_at": phase_end,
                    "budget": phase.get("budget"),
                    "description": phase.get("description"),
                }
                phase_error: dict[str, Any] | None = None
                try:
                    created_p = await client.create_project_phase(new_proj_id, phase_payload)
                except SmartsheetRMAPIError as err:
                    phase_error = err.to_dict()
                except Exception as exc:
                    msg = redact_secrets(str(exc))
                    logger.error(msg)
                    phase_error = {"type": "internal", "message": msg}
                # Raise after the ``except`` blocks so the ToolError has no ``__context__``.
                if phase_error is not None:
                    # Leave the new project (and any phases already created) in place.
                    _tool_failure(
                        "clone_phase_failed",
                        f"Failed to clone a phase into project {new_proj_id}; the new project was left in place.",
                        project_id=new_proj_id,
                        phase_name=phase.get("name", "Phase"),
                        error=phase_error,
                    )
                created_phases.append(created_p)

    return json.dumps(
        {
            "status": "success",
            "source_project_id": source_project_id,
            "target_project": new_project,
            "cloned_phases_count": len(created_phases),
            "cloned_phases": created_phases,
        },
        indent=2,
    )


@rm_tool
async def rm_bulk_delete_assignments(
    assignment_ids: list[int | str],
    confirm: bool = False,
) -> str:
    """Bulk delete multiple resource assignments (Destructive: gated by SMARTSHEET_RM_ALLOW_BULK_DESTRUCTIVE=1 and confirm=True)."""
    gate = _destructive_gate(confirm, f"projects_bulk_delete_assignments(count={len(assignment_ids)})")
    if gate:
        return gate
    client = await get_client()
    deleted = []
    errors = []
    for aid in assignment_ids:
        try:
            res = await client.delete_assignment(aid)
            deleted.append({"id": aid, "status": "deleted", "result": res})
        except SmartsheetRMAPIError as err:
            errors.append({"id": aid, "status": "failed", "error": err.to_dict()})
        except Exception as exc:
            msg = redact_secrets(str(exc))
            logger.error(msg)
            errors.append({"id": aid, "status": "failed", "error": {"type": "internal", "message": msg}})

    if errors and not deleted:
        _tool_failure(
            "batch_failed",
            f"All {len(errors)} assignment deletions failed; nothing was deleted.",
            failed_count=len(errors),
            errors=errors,
        )
    return json.dumps(
        {
            "status": "success" if not errors else "partial_success",
            "deleted_count": len(deleted),
            "failed_count": len(errors),
            "results": deleted,
            "errors": errors,
        },
        indent=2,
    )


@rm_tool
async def rm_list_status_options() -> str:
    """List account-level assignment work status options."""
    client = await get_client()
    data = await client.list_status_options()
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_placeholder_resources(page: int = 1, per_page: int = 50) -> str:
    """List placeholder resources used for forecasting and capacity modeling."""
    client = await get_client()
    data = await client.list_placeholder_resources(params={"page": page, "per_page": per_page})
    return json.dumps(data, indent=2)


@rm_tool
async def rm_create_placeholder_resource(
    title: str,
    role: str | None = None,
    discipline: str | None = None,
    location: str | None = None,
) -> str:
    """Create a placeholder resource."""
    payload: dict[str, Any] = {"title": title}
    if role:
        payload["role"] = role
    if discipline:
        payload["discipline"] = discipline
    if location:
        payload["location"] = location
    client = await get_client()
    data = await client.create_placeholder_resource(payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_placeholder_resource(placeholder_id: int | str, confirm: bool = False) -> str:
    """Delete a placeholder resource (Destructive: requires confirm=True)."""
    gate = _destructive_gate(confirm, f"projects_delete_placeholder_resource({placeholder_id})")
    if gate:
        return gate
    client = await get_client()
    data = await client.delete_placeholder_resource(placeholder_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_assignment_subtasks(project_id: int | str, assignment_id: int | str) -> str:
    """List subtasks (checklist tasks) for a project assignment."""
    client = await get_client()
    data = await client.list_subtasks(project_id, assignment_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_create_assignment_subtask(
    project_id: int | str,
    assignment_id: int | str,
    description: str,
    completed: bool = False,
) -> str:
    """Create a subtask under a project assignment."""
    payload: dict[str, Any] = {"description": description, "completed": completed}
    client = await get_client()
    data = await client.create_subtask(project_id, assignment_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_assignment_subtask(
    project_id: int | str,
    assignment_id: int | str,
    subtask_id: int | str,
    confirm: bool = False,
) -> str:
    """Delete an assignment subtask (Destructive: requires confirm=True)."""
    gate = _destructive_gate(
        confirm, f"projects_delete_assignment_subtask({project_id}, {assignment_id}, {subtask_id})"
    )
    if gate:
        return gate
    client = await get_client()
    data = await client.delete_subtask(project_id, assignment_id, subtask_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_assignables(page: int = 1, per_page: int = 20) -> str:
    """List accessible assignables (projects and leave types).

    OpenAPI: GET /assignables (getAssignables). Docs:
    https://developers.smartsheet.com/api/resource_management/openapi
    https://developers.smartsheet.com/_spec/api/resource_management/openapi.json

    Args:
        page: Response page to return, starting at 1 (default 1).
        per_page: Maximum items per page, up to 1000 (default 20).

    Returns:
        The API's JSON response with one page of assignables, as a string.
    """
    client = await get_client()
    data = await client.list_assignables(params={"page": page, "per_page": per_page})
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_assignable(assignable_id: int | str) -> str:
    """Fetch one assignable by ID (project or leave type).

    OpenAPI: GET /assignables/{assignable_id} (getAssignablesId).

    Args:
        assignable_id: ID of the project or leave type.

    Returns:
        The API's JSON response with the assignable, as a string.
    """
    client = await get_client()
    data = await client.get_assignable(assignable_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_project_budget_items(project_id: int | str, item_type: str) -> str:
    """List project/phase budget items of the given type.

    OpenAPI: GET /projects/{project_id}/budget_items (getProjectBudgetItems).
    ``item_type`` is required (BudgetItemType: TimeFees, TimeFeesDays, or Expenses).

    Args:
        project_id: ID of the project or phase.
        item_type: Budget item type: TimeFees, TimeFeesDays or Expenses.

    Returns:
        The API's JSON response with the matching budget items, as a string.
    """
    client = await get_client()
    data = await client.list_project_budget_items(project_id, params={"item_type": item_type})
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_budget_item(budget_item_id: int | str) -> str:
    """Fetch a budget item by ID.

    OpenAPI: GET /budget_items/{budget_item_id} (getBudgetItem).

    Args:
        budget_item_id: ID of the budget item.

    Returns:
        The API's JSON response with the budget item, as a string.
    """
    client = await get_client()
    data = await client.get_budget_item(budget_item_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_project_budget_item(project_id: int | str, budget_item_id: int | str) -> str:
    """Fetch a budget item under a project.

    OpenAPI: GET /projects/{project_id}/budget_items/{budget_item_id} (getProjectBudgetItem).

    Args:
        project_id: ID of the project or phase that owns the budget item.
        budget_item_id: ID of the budget item.

    Returns:
        The API's JSON response with the budget item, as a string.
    """
    client = await get_client()
    data = await client.get_project_budget_item(project_id, budget_item_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_project_members(
    project_id: int | str,
    membership: str | None = None,
    page: int = 1,
    per_page: int = 20,
) -> str:
    """List members of a project.

    OpenAPI: GET /projects/{project_id}/project_members (getProjectsProjectIdProjectMembers).
    Optional ``membership`` filter: member, viewer, reporter, scheduler, or editor.
    When omitted, ``membership`` defaults to ``member``; pass another level to list those.

    Args:
        project_id: ID of the project.
        membership: Membership level to list: member, viewer, reporter, scheduler or editor.
        page: Response page to return, starting at 1 (default 1).
        per_page: Maximum items per page, up to 1000 (default 20).

    Returns:
        The API's JSON response with one page of project members, as a string.
    """
    params: dict[str, Any] = {"page": page, "per_page": per_page}
    if membership is not None:
        params["membership"] = membership
    client = await get_client()
    data = await client.list_project_members(project_id, params=params)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_relationships_project_members(
    membership: str | None = None,
    page: int = 1,
    per_page: int = 20,
) -> str:
    """List members for one or more projects (relationships endpoint).

    OpenAPI: GET /relationships/project_members (getRelationshipsProjectMembers).
    Documented query params: membership, page, per_page.
    When omitted, ``membership`` defaults to ``member``; pass another level to list those.

    Args:
        membership: Membership level to list: member, viewer, reporter, scheduler or editor.
        page: Response page to return, starting at 1 (default 1).
        per_page: Maximum items per page, up to 1000 (default 20).

    Returns:
        The API's JSON response with one page of project members, as a string.
    """
    params: dict[str, Any] = {"page": page, "per_page": per_page}
    if membership is not None:
        params["membership"] = membership
    client = await get_client()
    data = await client.list_relationships_project_members(params=params)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_relationships_project_memberships(
    user_ids: str | None = None,
    membership: str | None = None,
    page: int = 1,
    per_page: int = 20,
) -> str:
    """List project memberships for one or more users.

    OpenAPI: GET /relationships/project_memberships (getRelationshipsProjectMemberships).
    ``user_ids`` is a comma-separated list of user IDs when provided.
    When omitted, ``membership`` defaults to ``member``; pass another level to list those.

    Args:
        user_ids: Optional comma-separated IDs of the users whose memberships to list.
        membership: Membership level to list: member, viewer, reporter, scheduler or editor.
        page: Response page to return, starting at 1 (default 1).
        per_page: Maximum items per page, up to 1000 (default 20).

    Returns:
        The API's JSON response with one page of project memberships, as a string.
    """
    params: dict[str, Any] = {"page": page, "per_page": per_page}
    if user_ids is not None:
        params["user_ids"] = user_ids
    if membership is not None:
        params["membership"] = membership
    client = await get_client()
    data = await client.list_relationships_project_memberships(params=params)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_user_project_memberships(
    user_id: int | str,
    membership: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    page: int = 1,
    per_page: int = 20,
) -> str:
    """List project memberships for a user.

    OpenAPI: GET /users/{user_id}/project_memberships (getUsersUserIdProjectMemberships).
    Optional ``from`` / ``to`` are YYYY-MM-DD date filters (tool args from_date / to_date).
    When omitted, ``membership`` defaults to ``member``; pass another level to list those.

    Args:
        user_id: ID of the user.
        membership: Membership level to list: member, viewer, reporter, scheduler or editor.
        from_date: Optional YYYY-MM-DD start date, sent as ``from``.
        to_date: Optional YYYY-MM-DD end date, sent as ``to``.
        page: Response page to return, starting at 1 (default 1).
        per_page: Maximum items per page, up to 1000 (default 20).

    Returns:
        The API's JSON response with one page of the user's project memberships, as a string.
    """
    params: dict[str, Any] = {"page": page, "per_page": per_page}
    if membership is not None:
        params["membership"] = membership
    if from_date is not None:
        params["from"] = from_date
    if to_date is not None:
        params["to"] = to_date
    client = await get_client()
    data = await client.list_user_project_memberships(user_id, params=params)
    return json.dumps(data, indent=2)


def _budget_item_body(
    item_type: str | None = None,
    amount: float | None = None,
    *,
    include_amount: bool = False,
    assignable_id: int | str | None = None,
    assignable_parent_id: int | str | None = None,
    category: str | None = None,
    peritem_amount: float | None = None,
    peritem_label: str | None = None,
) -> dict[str, Any]:
    """BudgetItem keys from the published schema. Read-only fields are not sent."""
    payload: dict[str, Any] = {}
    if item_type is not None:
        if item_type not in _BUDGET_ITEM_TYPES:
            _invalid_request("item_type must be TimeFees, TimeFeesDays, or Expenses")
        payload["item_type"] = item_type
    if include_amount:
        payload["amount"] = amount
    elif amount is not None:
        payload["amount"] = amount
    if assignable_id is not None:
        payload["assignable_id"] = assignable_id
    if assignable_parent_id is not None:
        payload["assignable_parent_id"] = assignable_parent_id
    if category is not None:
        payload["category"] = category
    if peritem_amount is not None:
        payload["peritem_amount"] = peritem_amount
    if peritem_label is not None:
        payload["peritem_label"] = peritem_label
    return payload


def _relationship_pairs(relationships: list[list[int | str]]) -> list[list[int | str]]:
    """Require the spec's list of [user_id, membership] pairs."""
    if not isinstance(relationships, list):
        _invalid_request("relationships must be a list of [user_id, membership] pairs")
    pairs: list[list[int | str]] = []
    for pair in relationships:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            _invalid_request("each relationship must be a [user_id, membership] pair")
        user_id, membership = pair
        if isinstance(user_id, bool) or not isinstance(user_id, int):
            _invalid_request("relationship user_id must be an integer")
        if not isinstance(membership, str) or not membership:
            _invalid_request("relationship membership must be a string")
        pairs.append([user_id, membership])
    return pairs


def _int_id_list(values: list[int], name: str) -> list[int]:
    if not isinstance(values, list) or any(isinstance(item, bool) or not isinstance(item, int) for item in values):
        _invalid_request(f"{name} must be a list of integers")
    return values


@rm_tool
async def rm_create_project_budget_item(
    project_id: int | str,
    item_type: str,
    amount: float | None,
    assignable_id: int | str | None = None,
    assignable_parent_id: int | str | None = None,
    category: str | None = None,
    peritem_amount: float | None = None,
    peritem_label: str | None = None,
) -> str:
    """Create a project budget item (POST /projects/{project_id}/budget_items).

    item_type is TimeFees, TimeFeesDays, or Expenses. amount is required and may be null.
    """
    if item_type not in _BUDGET_ITEM_TYPES:
        _invalid_request("item_type must be TimeFees, TimeFeesDays, or Expenses")
    payload = _budget_item_body(
        item_type,
        amount,
        include_amount=True,
        assignable_id=assignable_id,
        assignable_parent_id=assignable_parent_id,
        category=category,
        peritem_amount=peritem_amount,
        peritem_label=peritem_label,
    )
    client = await get_client()
    data = await client.create_project_budget_item(project_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_budget_item(
    budget_item_id: int | str,
    item_type: str | None = None,
    amount: float | None = None,
    assignable_id: int | str | None = None,
    assignable_parent_id: int | str | None = None,
    category: str | None = None,
    peritem_amount: float | None = None,
    peritem_label: str | None = None,
) -> str:
    """Update a budget item (PUT /budget_items/{budget_item_id}). No field is required."""
    payload = _budget_item_body(
        item_type,
        amount,
        assignable_id=assignable_id,
        assignable_parent_id=assignable_parent_id,
        category=category,
        peritem_amount=peritem_amount,
        peritem_label=peritem_label,
    )
    if not payload:
        _invalid_request("No update fields provided")
    client = await get_client()
    data = await client.update_budget_item(budget_item_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_project_budget_item(
    project_id: int | str,
    budget_item_id: int | str,
    item_type: str | None = None,
    amount: float | None = None,
    assignable_id: int | str | None = None,
    assignable_parent_id: int | str | None = None,
    category: str | None = None,
    peritem_amount: float | None = None,
    peritem_label: str | None = None,
) -> str:
    """Update a project budget item (PUT /projects/{project_id}/budget_items/{budget_item_id})."""
    payload = _budget_item_body(
        item_type,
        amount,
        assignable_id=assignable_id,
        assignable_parent_id=assignable_parent_id,
        category=category,
        peritem_amount=peritem_amount,
        peritem_label=peritem_label,
    )
    if not payload:
        _invalid_request("No update fields provided")
    client = await get_client()
    data = await client.update_project_budget_item(project_id, budget_item_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_budget_item(budget_item_id: int | str, confirm: bool = False) -> str:
    """Delete a budget item (DELETE /budget_items/{budget_item_id}). Requires confirm=true."""
    gate = _destructive_gate(confirm, f"projects_delete_budget_item({budget_item_id})")
    if gate:
        return gate
    client = await get_client()
    data = await client.delete_budget_item(budget_item_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_set_project_members(
    project_id: int | str, relationships: list[list[int | str]], confirm: bool = False
) -> str:
    """Replace a project's member list (POST /projects/{project_id}/project_members).

    The API removes anyone left off the relationships list. Requires confirm=true.
    relationships is a list of [user_id, membership] pairs.
    """
    gate = _destructive_gate(confirm, f"projects_set_project_members({project_id})", _REPLACE_LIST_DETAIL)
    if gate:
        return gate
    payload = {"relationships": _relationship_pairs(relationships)}
    client = await get_client()
    data = await client.set_project_members(project_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_project_members(project_id: int | str, relationships: list[list[int | str]]) -> str:
    """Add or change project members (PUT /projects/{project_id}/project_members). Does not remove."""
    payload = {"relationships": _relationship_pairs(relationships)}
    client = await get_client()
    data = await client.update_project_members(project_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_project_members(project_id: int | str, user_ids: list[int], confirm: bool = False) -> str:
    """Remove users from a project (DELETE /projects/{project_id}/project_members). JSON body user_ids."""
    gate = _destructive_gate(confirm, f"projects_delete_project_members({project_id})")
    if gate:
        return gate
    payload = {"user_ids": _int_id_list(user_ids, "user_ids")}
    client = await get_client()
    data = await client.delete_project_members(project_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_set_user_project_memberships(
    user_id: int | str, relationships: list[list[int | str]], confirm: bool = False
) -> str:
    """Replace a user's project memberships (POST /users/{user_id}/project_memberships).

    The API removes any membership left off the list. Requires confirm=true.
    """
    gate = _destructive_gate(confirm, f"projects_set_user_project_memberships({user_id})", _REPLACE_LIST_DETAIL)
    if gate:
        return gate
    payload = {"relationships": _relationship_pairs(relationships)}
    client = await get_client()
    data = await client.set_user_project_memberships(user_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_user_project_memberships(user_id: int | str, relationships: list[list[int | str]]) -> str:
    """Add or change a user's project memberships (PUT /users/{user_id}/project_memberships)."""
    payload = {"relationships": _relationship_pairs(relationships)}
    client = await get_client()
    data = await client.update_user_project_memberships(user_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_user_project_memberships(user_id: int | str, project_ids: list[int], confirm: bool = False) -> str:
    """Remove a user's memberships (DELETE /users/{user_id}/project_memberships). JSON body project_ids."""
    gate = _destructive_gate(confirm, f"projects_delete_user_project_memberships({user_id})")
    if gate:
        return gate
    payload = {"project_ids": _int_id_list(project_ids, "project_ids")}
    client = await get_client()
    data = await client.delete_user_project_memberships(user_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_project_bill_rates(project_id: int | str, page: int = 1, per_page: int = 20) -> str:
    """List bill rates on a project (GET /projects/{project_id}/bill_rates)."""
    client = await get_client()
    data = await client.list_project_bill_rates(project_id, params={"page": page, "per_page": per_page})
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_project_bill_rate(project_id: int | str, bill_rate_id: int | str) -> str:
    """Fetch one project bill rate (GET /projects/{project_id}/bill_rates/{bill_rate_id})."""
    client = await get_client()
    data = await client.get_project_bill_rate(project_id, bill_rate_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_project_bill_rate(
    project_id: int | str,
    bill_rate_id: int | str,
    rate: float | None = None,
    starts_at: str | None = None,
    ends_at: str | None = None,
    role_id: int | str | None = None,
    discipline_id: int | str | None = None,
    user_id: int | str | None = None,
    assignable_id: int | str | None = None,
    rebuild_assignments: Annotated[bool | None, Field(description=_REBUILD_ASSIGNMENTS_DESCRIPTION)] = None,
) -> str:
    """Update a project bill rate (PUT /projects/{project_id}/bill_rates/{bill_rate_id}).

    Optional ``rebuild_assignments`` (query): if true, rebuilds all future assignments with the
    new bill rate. Only affects assignments that have not yet started; ignores in-progress and
    past assignments that have already started.
    """
    payload: dict[str, Any] = {}
    if rate is not None:
        payload["rate"] = rate
    if starts_at is not None:
        payload["starts_at"] = starts_at
    if ends_at is not None:
        payload["ends_at"] = ends_at
    if role_id is not None:
        payload["role_id"] = role_id
    if discipline_id is not None:
        payload["discipline_id"] = discipline_id
    if user_id is not None:
        payload["user_id"] = user_id
    if assignable_id is not None:
        payload["assignable_id"] = assignable_id
    if not payload:
        _invalid_request("No update fields provided")
    client = await get_client()
    data = await client.update_project_bill_rate(
        project_id, bill_rate_id, payload, rebuild_assignments=rebuild_assignments
    )
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_placeholder_resource(placeholder_resource_id: int | str, fields: str | None = None) -> str:
    """Fetch one placeholder (GET /placeholder_resources/{placeholder_resource_id})."""
    params: dict[str, Any] = {}
    if fields is not None:
        params["fields"] = fields
    client = await get_client()
    data = await client.get_placeholder_resource(placeholder_resource_id, params=params or None)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_placeholder_resource(
    placeholder_resource_id: int | str,
    title: str,
    role: str | None = None,
    discipline: str | None = None,
    location: str | None = None,
) -> str:
    """Update a placeholder (PUT /placeholder_resources/{id}) as form-encoded fields.

    The spec requires title and accepts role, discipline, and location. The body is
    application/x-www-form-urlencoded, the same content type as create.
    """
    if not title:
        _invalid_request("title is required")
    payload: dict[str, Any] = {"title": title}
    if role is not None:
        payload["role"] = role
    if discipline is not None:
        payload["discipline"] = discipline
    if location is not None:
        payload["location"] = location
    client = await get_client()
    data = await client.update_placeholder_resource(placeholder_resource_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_placeholder_resource_assignments(placeholder_resource_id: int | str) -> str:
    """List assignments for a placeholder (GET /placeholder_resources/{id}/assignments)."""
    client = await get_client()
    data = await client.list_placeholder_resource_assignments(placeholder_resource_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_list_project_placeholder_resources(project_id: int | str) -> str:
    """List placeholders on a project (GET /projects/{project_id}/placeholder_resources)."""
    client = await get_client()
    data = await client.list_project_placeholder_resources(project_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_assignment_subtask(project_id: int | str, assignment_id: int | str, subtask_id: int | str) -> str:
    """Fetch one subtask (GET .../assignments/{assignment_id}/subtasks/{subtask_id})."""
    client = await get_client()
    data = await client.get_assignment_subtask(project_id, assignment_id, subtask_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_assignment_subtask(
    project_id: int | str,
    assignment_id: int | str,
    subtask_id: int | str,
    description: str | None = None,
    completed: bool | None = None,
) -> str:
    """Update a subtask (PUT .../subtasks/{subtask_id}). description and completed are optional."""
    payload: dict[str, Any] = {}
    if description is not None:
        payload["description"] = description
    if completed is not None:
        payload["completed"] = completed
    if not payload:
        _invalid_request("No update fields provided")
    client = await get_client()
    data = await client.update_assignment_subtask(project_id, assignment_id, subtask_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_project_assignment(project_id: int | str, assignment_id: int | str) -> str:
    """Fetch one project assignment (GET /projects/{project_id}/assignments/{assignment_id})."""
    client = await get_client()
    data = await client.get_project_assignment(project_id, assignment_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_project_assignment(
    project_id: int | str,
    assignment_id: int | str,
    start_date: str | None = None,
    end_date: str | None = None,
    percent: float | None = None,
    hours_per_day: float | None = None,
    fixed_hours: float | None = None,
    note: str | None = None,
) -> str:
    """Update a project assignment (PUT /projects/{project_id}/assignments/{assignment_id}).

    Sends the same fields as projects_update_assignment.
    """
    payload = _assignment_update_payload(start_date, end_date, percent, hours_per_day, fixed_hours, note)
    client = await get_client()
    data = await client.update_project_assignment(project_id, assignment_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_project_assignment(project_id: int | str, assignment_id: int | str, confirm: bool = False) -> str:
    """Delete a project assignment (DELETE /projects/{project_id}/assignments/{assignment_id})."""
    gate = _destructive_gate(confirm, f"projects_delete_project_assignment({project_id}, {assignment_id})")
    if gate:
        return gate
    client = await get_client()
    data = await client.delete_project_assignment(project_id, assignment_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_user_assignment(user_id: int | str, assignment_id: int | str) -> str:
    """Fetch one user assignment (GET /users/{user_id}/assignments/{assignment_id})."""
    client = await get_client()
    data = await client.get_user_assignment(user_id, assignment_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_update_user_assignment(
    user_id: int | str,
    assignment_id: int | str,
    start_date: str | None = None,
    end_date: str | None = None,
    percent: float | None = None,
    hours_per_day: float | None = None,
    fixed_hours: float | None = None,
    note: str | None = None,
) -> str:
    """Update a user assignment (PUT /users/{user_id}/assignments/{assignment_id}).

    Sends the same fields as projects_update_assignment.
    """
    payload = _assignment_update_payload(start_date, end_date, percent, hours_per_day, fixed_hours, note)
    client = await get_client()
    data = await client.update_user_assignment(user_id, assignment_id, payload)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_delete_user_assignment(user_id: int | str, assignment_id: int | str, confirm: bool = False) -> str:
    """Delete a user assignment (DELETE /users/{user_id}/assignments/{assignment_id})."""
    gate = _destructive_gate(confirm, f"projects_delete_user_assignment({user_id}, {assignment_id})")
    if gate:
        return gate
    client = await get_client()
    data = await client.delete_user_assignment(user_id, assignment_id)
    return json.dumps(data, indent=2)


@rm_tool
async def rm_get_status_option(status_option_id: int | str) -> str:
    """Fetch one status option (GET /status_options/{status_option_id})."""
    client = await get_client()
    data = await client.get_status_option(status_option_id)
    return json.dumps(data, indent=2)


def project_staffing_plan(project_id: str) -> str:
    """Analyze resource assignments and phase timelines for a project."""
    return f"""Evaluate resource assignments and capacity for project ID {project_id}.
1. Fetch project details and phases with projects_get_project and projects_list_project_phases.
2. List scheduled assignments using projects_list_assignments(project_id={project_id}).
3. Identify potential over-allocations or scheduling bottlenecks across disciplines."""


list_projects = rm_list_projects
get_project = rm_get_project
create_project = rm_create_project
update_project = rm_update_project
delete_project = rm_delete_project
list_project_users = rm_list_project_users
list_project_phases = rm_list_project_phases
get_project_phase = rm_get_project_phase
create_project_phase = rm_create_project_phase
update_project_phase = rm_update_project_phase
delete_project_phase = rm_delete_project_phase
list_assignments = rm_list_assignments
get_assignment = rm_get_assignment
create_assignment = rm_create_assignment
create_project_assignment = rm_create_project_assignment
create_user_assignment = rm_create_user_assignment
update_assignment = rm_update_assignment
delete_assignment = rm_delete_assignment
clone_project_schedule = rm_clone_project_schedule
bulk_delete_assignments = rm_bulk_delete_assignments
list_status_options = rm_list_status_options
list_placeholder_resources = rm_list_placeholder_resources
create_placeholder_resource = rm_create_placeholder_resource
delete_placeholder_resource = rm_delete_placeholder_resource
list_assignment_subtasks = rm_list_assignment_subtasks
create_assignment_subtask = rm_create_assignment_subtask
delete_assignment_subtask = rm_delete_assignment_subtask
list_assignables = rm_list_assignables
get_assignable = rm_get_assignable
list_project_budget_items = rm_list_project_budget_items
get_budget_item = rm_get_budget_item
get_project_budget_item = rm_get_project_budget_item
list_project_members = rm_list_project_members
list_relationships_project_members = rm_list_relationships_project_members
list_relationships_project_memberships = rm_list_relationships_project_memberships
list_user_project_memberships = rm_list_user_project_memberships
create_project_budget_item = rm_create_project_budget_item
update_budget_item = rm_update_budget_item
update_project_budget_item = rm_update_project_budget_item
delete_budget_item = rm_delete_budget_item
set_project_members = rm_set_project_members
update_project_members = rm_update_project_members
delete_project_members = rm_delete_project_members
set_user_project_memberships = rm_set_user_project_memberships
update_user_project_memberships = rm_update_user_project_memberships
delete_user_project_memberships = rm_delete_user_project_memberships
list_project_bill_rates = rm_list_project_bill_rates
get_project_bill_rate = rm_get_project_bill_rate
update_project_bill_rate = rm_update_project_bill_rate
get_placeholder_resource = rm_get_placeholder_resource
update_placeholder_resource = rm_update_placeholder_resource
list_placeholder_resource_assignments = rm_list_placeholder_resource_assignments
list_project_placeholder_resources = rm_list_project_placeholder_resources
get_assignment_subtask = rm_get_assignment_subtask
update_assignment_subtask = rm_update_assignment_subtask
get_project_assignment = rm_get_project_assignment
update_project_assignment = rm_update_project_assignment
delete_project_assignment = rm_delete_project_assignment
get_user_assignment = rm_get_user_assignment
update_user_assignment = rm_update_user_assignment
delete_user_assignment = rm_delete_user_assignment
get_status_option = rm_get_status_option

_PROJECTS_TOOLS_CONFIG = [
    ("list_projects", rm_list_projects, ANNOTATION_READ_ONLY),
    ("get_project", rm_get_project, ANNOTATION_READ_ONLY),
    ("create_project", rm_create_project, ANNOTATION_WRITE_SAFE),
    ("update_project", rm_update_project, ANNOTATION_WRITE_SAFE),
    ("delete_project", rm_delete_project, ANNOTATION_DESTRUCTIVE),
    ("list_project_users", rm_list_project_users, ANNOTATION_READ_ONLY),
    ("list_project_phases", rm_list_project_phases, ANNOTATION_READ_ONLY),
    ("get_project_phase", rm_get_project_phase, ANNOTATION_READ_ONLY),
    ("create_project_phase", rm_create_project_phase, ANNOTATION_WRITE_SAFE),
    ("update_project_phase", rm_update_project_phase, ANNOTATION_WRITE_SAFE),
    ("delete_project_phase", rm_delete_project_phase, ANNOTATION_DESTRUCTIVE),
    ("list_assignments", rm_list_assignments, ANNOTATION_READ_ONLY),
    ("get_assignment", rm_get_assignment, ANNOTATION_READ_ONLY),
    ("create_assignment", rm_create_assignment, ANNOTATION_WRITE_SAFE),
    ("create_project_assignment", rm_create_project_assignment, ANNOTATION_WRITE_SAFE),
    ("create_user_assignment", rm_create_user_assignment, ANNOTATION_WRITE_SAFE),
    ("update_assignment", rm_update_assignment, ANNOTATION_WRITE_SAFE),
    ("delete_assignment", rm_delete_assignment, ANNOTATION_DESTRUCTIVE),
    ("clone_project_schedule", rm_clone_project_schedule, ANNOTATION_WRITE_SAFE),
    ("bulk_delete_assignments", rm_bulk_delete_assignments, ANNOTATION_DESTRUCTIVE),
    ("list_status_options", rm_list_status_options, ANNOTATION_READ_ONLY),
    ("list_placeholder_resources", rm_list_placeholder_resources, ANNOTATION_READ_ONLY),
    ("create_placeholder_resource", rm_create_placeholder_resource, ANNOTATION_WRITE_SAFE),
    ("delete_placeholder_resource", rm_delete_placeholder_resource, ANNOTATION_DESTRUCTIVE),
    ("list_assignment_subtasks", rm_list_assignment_subtasks, ANNOTATION_READ_ONLY),
    ("create_assignment_subtask", rm_create_assignment_subtask, ANNOTATION_WRITE_SAFE),
    ("delete_assignment_subtask", rm_delete_assignment_subtask, ANNOTATION_DESTRUCTIVE),
    ("list_assignables", rm_list_assignables, ANNOTATION_READ_ONLY),
    ("get_assignable", rm_get_assignable, ANNOTATION_READ_ONLY),
    ("list_project_budget_items", rm_list_project_budget_items, ANNOTATION_READ_ONLY),
    ("get_budget_item", rm_get_budget_item, ANNOTATION_READ_ONLY),
    ("get_project_budget_item", rm_get_project_budget_item, ANNOTATION_READ_ONLY),
    ("list_project_members", rm_list_project_members, ANNOTATION_READ_ONLY),
    ("list_relationships_project_members", rm_list_relationships_project_members, ANNOTATION_READ_ONLY),
    ("list_relationships_project_memberships", rm_list_relationships_project_memberships, ANNOTATION_READ_ONLY),
    ("list_user_project_memberships", rm_list_user_project_memberships, ANNOTATION_READ_ONLY),
    ("create_project_budget_item", rm_create_project_budget_item, ANNOTATION_WRITE_SAFE),
    ("update_budget_item", rm_update_budget_item, ANNOTATION_WRITE_SAFE),
    ("update_project_budget_item", rm_update_project_budget_item, ANNOTATION_WRITE_SAFE),
    ("delete_budget_item", rm_delete_budget_item, ANNOTATION_DESTRUCTIVE),
    ("set_project_members", rm_set_project_members, ANNOTATION_DESTRUCTIVE),
    ("update_project_members", rm_update_project_members, ANNOTATION_WRITE_SAFE),
    ("delete_project_members", rm_delete_project_members, ANNOTATION_DESTRUCTIVE),
    ("set_user_project_memberships", rm_set_user_project_memberships, ANNOTATION_DESTRUCTIVE),
    ("update_user_project_memberships", rm_update_user_project_memberships, ANNOTATION_WRITE_SAFE),
    ("delete_user_project_memberships", rm_delete_user_project_memberships, ANNOTATION_DESTRUCTIVE),
    ("list_project_bill_rates", rm_list_project_bill_rates, ANNOTATION_READ_ONLY),
    ("get_project_bill_rate", rm_get_project_bill_rate, ANNOTATION_READ_ONLY),
    ("update_project_bill_rate", rm_update_project_bill_rate, ANNOTATION_WRITE_SAFE),
    ("get_placeholder_resource", rm_get_placeholder_resource, ANNOTATION_READ_ONLY),
    ("update_placeholder_resource", rm_update_placeholder_resource, ANNOTATION_WRITE_SAFE),
    ("list_placeholder_resource_assignments", rm_list_placeholder_resource_assignments, ANNOTATION_READ_ONLY),
    ("list_project_placeholder_resources", rm_list_project_placeholder_resources, ANNOTATION_READ_ONLY),
    ("get_assignment_subtask", rm_get_assignment_subtask, ANNOTATION_READ_ONLY),
    ("update_assignment_subtask", rm_update_assignment_subtask, ANNOTATION_WRITE_SAFE),
    ("get_project_assignment", rm_get_project_assignment, ANNOTATION_READ_ONLY),
    ("get_user_assignment", rm_get_user_assignment, ANNOTATION_READ_ONLY),
    ("get_status_option", rm_get_status_option, ANNOTATION_READ_ONLY),
    ("update_project_assignment", rm_update_project_assignment, ANNOTATION_WRITE_SAFE),
    ("delete_project_assignment", rm_delete_project_assignment, ANNOTATION_DESTRUCTIVE),
    ("update_user_assignment", rm_update_user_assignment, ANNOTATION_WRITE_SAFE),
    ("delete_user_assignment", rm_delete_user_assignment, ANNOTATION_DESTRUCTIVE),
]


def create_projects_server() -> FastMCP:
    """Construct a fresh smartsheet-rm-projects domain sub-server instance."""
    server = FastMCP("smartsheet-rm-projects")
    server.add_middleware(ProjectsDomainGuardMiddleware())
    for name, tool_fn, tool_annotations in _PROJECTS_TOOLS_CONFIG:
        server.tool(name=name, annotations=tool_annotations)(tool_fn)
    server.prompt()(project_staffing_plan)
    return server


projects_server = create_projects_server()
