"""Routes for the remote worker that pulls jobs, runs speech-to-text + extraction, and reports back.

The worker authenticates with its own key (never the phone key). It only ever calls out to this
service: claim a job (long poll), download its audio, report progress, then complete or fail it.
A job is held under a lease; a worker that goes silent loses it and the job is requeued.

There is no way to send a result here: the worker seals it into the user's vault, then reports
`delivered`. A deposit that fails is reported as a failure.

Two worker credentials, two pools: the worker key claims public jobs only, the demo worker key claims demo
jobs only (captures from a listed demo vault account). Each key can only touch leases of its own pool; a
lease of the other pool answers 409, like an unknown one.
"""

import base64
import hmac
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.config import DEMO, PUBLIC, Settings
from app.schemas import Status
from app.store import LeaseLost, Ticket, TicketStore

router = APIRouter(prefix="/worker")


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _store(request: Request) -> TicketStore:
    return request.app.state.store


def _matches(authorization: str, key: str | None) -> bool:
    return bool(key) and hmac.compare_digest(authorization.encode(), f"Bearer {key}".encode())


def worker_pool(
    settings: Annotated[Settings, Depends(_settings)],
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    """The pool this worker key serves. Any other credential, the phone key above all, is 401."""
    if authorization:
        if _matches(authorization, settings.worker_key):
            return PUBLIC
        if _matches(authorization, settings.demo_worker_key):
            return DEMO
    raise HTTPException(status_code=401, detail="invalid or missing worker key")


Pool = Annotated[str, Depends(worker_pool)]


class DropOut(BaseModel):
    url: str
    token: str
    record_id: str
    inbox_public_key: str


class JobOut(BaseModel):
    lease_id: str
    ticket_id: str
    lease_expires_at: float
    audio_content_type: str
    drop: DropOut


class ProgressIn(BaseModel):
    status: Literal["transcribing", "extracting"]


class CompleteIn(BaseModel):
    # Anything else, a `result` above all, is refused: results never come back to this service.
    model_config = ConfigDict(extra="forbid")

    delivery: Literal["delivered"]


class FailIn(BaseModel):
    error: str = Field(max_length=500)


def _job(ticket: Ticket) -> JobOut:
    drop = ticket.drop
    return JobOut(
        lease_id=ticket.lease_id,
        ticket_id=ticket.id,
        lease_expires_at=ticket.lease_expires_at,
        audio_content_type=ticket.audio_type,
        drop=DropOut(
            url=drop.url,
            token=drop.token,
            record_id=drop.record_id,
            inbox_public_key=base64.b64encode(drop.inbox_public_key).decode(),
        ),
    )


def _leased(store: TicketStore, lease_id: str, pool: str) -> Ticket:
    try:
        return store.leased(lease_id, pool)
    except LeaseLost:
        raise HTTPException(status_code=409, detail="lease expired or job no longer active")


@router.post("/claim", response_model=JobOut, responses={204: {"description": "no job waiting"}})
async def claim(
    pool: Pool,
    settings: Annotated[Settings, Depends(_settings)],
    store: Annotated[TicketStore, Depends(_store)],
    wait: Annotated[float, Query(ge=0)] = 0,
):
    """Take the oldest waiting job of this key's pool. Long-polls up to `wait` seconds; 204 when nothing is
    waiting."""
    if wait > settings.max_wait_s:
        raise HTTPException(status_code=422, detail=f"wait must be <= {settings.max_wait_s}")
    ticket = await store.claim(wait, pool)
    if ticket is None:
        return Response(status_code=204)
    return _job(ticket)


@router.get("/leases/{lease_id}/audio")
async def audio(lease_id: str, pool: Pool, store: Annotated[TicketStore, Depends(_store)]):
    ticket = _leased(store, lease_id, pool)
    return Response(content=ticket.audio, media_type=ticket.audio_type)


@router.post("/leases/{lease_id}/progress", status_code=204)
async def progress(lease_id: str, body: ProgressIn, pool: Pool, store: Annotated[TicketStore, Depends(_store)]):
    """Report a pipeline stage. Also extends the lease, so it doubles as a heartbeat."""
    _leased(store, lease_id, pool)
    await store.progress(lease_id, Status(body.status), pool)
    return Response(status_code=204)


@router.post("/leases/{lease_id}/complete", status_code=204)
async def complete(lease_id: str, body: CompleteIn, pool: Pool, store: Annotated[TicketStore, Depends(_store)]):
    """Finish a job whose sealed result is already in the user's vault."""
    _leased(store, lease_id, pool)
    await store.finish(lease_id, pool)
    return Response(status_code=204)


@router.post("/leases/{lease_id}/fail", status_code=204)
async def fail(lease_id: str, body: FailIn, pool: Pool, store: Annotated[TicketStore, Depends(_store)]):
    _leased(store, lease_id, pool)
    await store.fail(lease_id, body.error, pool)
    return Response(status_code=204)
