"""HTTP API.

    AIRLOCK_HOST_KEY=<secret> AIRLOCK_ADAPTERS=<module:function> uv run uvicorn airlock.api:app --reload

Two kinds of caller. Agents propose and read (`app`'s own routes). The host application, the product Airlock
sits inside, authenticates its people and approves, rejects and undoes for them (the `host` routes). Airlock
trusts what the host says about the tenant, who the person is and what role they hold (DESIGN.md, Limits).
What keeps an agent from approving is that only the host holds the host key: every host route checks it, and
agents are never given it. Every host route names its tenant, and another tenant's action is not found (T2).
The host is also the operator's way in: setting a tenant's budget and lifting its pause are host routes.
The approval page (airlock.page, /page, only with AIRLOCK_PAGE=1) is a demo of a host application's screen over
the same logic.
"""

import logging
import os
import secrets
from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, FastAPI, Header, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from airlock import approvals, budget, page
from airlock.actions import Proposal, Refused, propose, record_refusal, undo
from airlock.crm import ADAPTERS, register_adapters
from airlock.db import connect, require_pool

HOST_KEY_HEADER = "X-Airlock-Host-Key"

log = logging.getLogger("airlock.api")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # The approval queue reads each diff's before values from the CRM in this process (T3).
    register_adapters()
    if not ADAPTERS:
        log.warning("no CRM adapter: the queue cannot read a before value, so no update can be approved")
    require_pool()  # the queue's read of a before holds two connections at once
    page.require_host_key()  # AIRLOCK_PAGE=1 with a host key under 32 characters: refuse to start (ADR 0004)
    yield


app = FastAPI(title="Airlock", lifespan=lifespan)


@app.exception_handler(Refused)
def refused(request, e: Refused) -> JSONResponse:
    return JSONResponse({"detail": e.detail}, status_code=e.status)


@app.exception_handler(RequestValidationError)
def invalid_request(request: Request, e: RequestValidationError) -> JSONResponse:
    """FastAPI's own 422, before Airlock's code runs. A proposal refused here is audited like one propose()
    refuses (T7): the reason only, never the body. Without a usable tenant_id there is no tenant to file it
    under, and nothing is recorded."""
    if request.scope.get("endpoint") is create_action:
        tenant_id = e.body.get("tenant_id") if isinstance(e.body, dict) else None
        if isinstance(tenant_id, str) and 0 < len(tenant_id) <= 100:  # the Proposal's own limits
            record_refusal(tenant_id, "invalid_envelope")
    return JSONResponse({"detail": jsonable_encoder(e.errors())}, status_code=422)


def host_only(key: str = Header("", alias=HOST_KEY_HEADER)) -> None:
    """The caller must present the host key (env AIRLOCK_HOST_KEY, read per request). With none configured,
    every host route is closed."""
    expected = os.environ.get("AIRLOCK_HOST_KEY", "")
    if not expected or not secrets.compare_digest(key.encode(), expected.encode()):
        raise Refused(403, "host_key_required")


host = APIRouter(dependencies=[Depends(host_only)])


# --- Agents ---

@app.post("/actions", status_code=201)
def create_action(proposal: Proposal, response: Response) -> dict:
    """201 new; 200 the existing row for a repeat; 409 key reused with a different body; 422 invalid."""
    row, created = propose(proposal)
    if not created:
        response.status_code = 200
    return row


@app.get("/actions/{action_id}")
def get_action(action_id: UUID, tenant_id: str) -> dict:
    # Scoped like the host routes: another tenant's action is a 404. Who the caller is stays the host's job.
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM actions WHERE id = %s AND tenant_id = %s", (action_id, tenant_id)
        ).fetchone()
        if row is None:
            raise Refused(404, "not_found")
        row["attempts"] = conn.execute(
            "SELECT * FROM attempts WHERE action_id = %s ORDER BY number", (action_id,)
        ).fetchall()
    return row


# --- The host application, for its people. Each route takes the tenant as the query parameter `tenant_id`. ---

class Requester(BaseModel):
    """Who asks, as the host application vouches."""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1, max_length=200)


class Approver(Requester):
    """Who decides, and in what role."""

    role: Literal["rep", "manager"]


@host.post("/actions/{action_id}/approve")
def approve(action_id: UUID, tenant_id: str, approver: Approver) -> dict:
    return approvals.decide(action_id, tenant_id, "approved", approver.user_id, approver.role)


@host.post("/actions/{action_id}/reject")
def reject(action_id: UUID, tenant_id: str, approver: Approver) -> dict:
    return approvals.decide(action_id, tenant_id, "rejected", approver.user_id, approver.role)


@host.post("/actions/{action_id}/undo", status_code=201)
def undo_action(action_id: UUID, tenant_id: str, requester: Requester, response: Response) -> dict:
    """201 the new undo action; 200 the same one on a repeat."""
    row, created = undo(action_id, tenant_id, requester.user_id)
    if not created:
        response.status_code = 200
    return row


@host.get("/approvals/pending")
def pending_approvals(tenant_id: str) -> list[dict]:
    return approvals.pending(tenant_id)


@host.post("/budget/unpause")
def unpause(tenant_id: str, crm: str, requester: Requester) -> dict:
    """An operator lifts the tenant's pause on this CRM, typically after an auth error once the credentials are fixed."""
    budget.unpause(tenant_id, crm, requester.user_id)
    return {"tenant_id": tenant_id, "crm": crm, "paused": False}


class Budget(Requester):
    """A tenant's budget on one CRM, as an operator sets it."""

    # An update reserves 2 (re-read and write), 3 on HubSpot (budget.set_budget checks that): fewer serves none.
    call_limit: int = Field(ge=2, le=2**31 - 1)
    window_seconds: int = Field(ge=1, le=2**31 - 1)
    time_zone: str | None = Field(default=None, max_length=64)  # anchor the window at midnight here (ADR 0002)

    @field_validator("time_zone")
    @classmethod
    def known_zone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("unknown time zone") from None
        return value


@host.put("/budget")
def set_budget(tenant_id: str, crm: str, setting: Budget) -> dict:
    """An operator sets the tenant's budget on this CRM. Without one the tenant is never served (U4)."""
    budget.set_budget(tenant_id, crm, setting.user_id, setting.call_limit, setting.window_seconds, setting.time_zone)
    return {"tenant_id": tenant_id, "crm": crm, "call_limit": setting.call_limit,
            "window_seconds": setting.window_seconds}


app.include_router(host)
app.include_router(page.router)  # the approval page, 404 unless AIRLOCK_PAGE=1: sign-in with the host key (ADR 0004)
