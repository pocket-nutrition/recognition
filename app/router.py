from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse

from app.access import WindowLimiter, not_allowed_response
from app.config import DEMO, PUBLIC, Settings
from app.schemas import TERMINAL, Status, TicketCreated, TicketOut
from app.store import Expired, Ticket, TicketStore, same
from app.vault import (
    DropTarget,
    InvalidDropTarget,
    VaultUnreachable,
    VaultVerifier,
    check_vault_url,
    parse_public_key,
)

router = APIRouter()


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_store(request: Request) -> TicketStore:
    return request.app.state.store


def get_verifier(request: Request) -> VaultVerifier:
    return request.app.state.verifier


def get_access_limiter(request: Request) -> WindowLimiter:
    return request.app.state.access_limiter


def _bearer(authorization: str | None) -> str | None:
    if authorization and authorization.startswith("Bearer "):
        return authorization[len("Bearer "):]
    return None


def _is_api_key(settings: Settings, presented: str | None) -> bool:
    return bool(settings.api_key and presented and same(presented, settings.api_key))


def _read_ticket(store: TicketStore, settings: Settings, ticket_id: str, authorization: str | None) -> Ticket:
    """The ticket, for someone allowed to see it: the shared key (self-hosted) or this ticket's own secret.

    Unknown ids are 404 whatever is presented, and so is an expired ticket for anyone but its owner, so
    neither leaks which ids exist. A live ticket seen with the wrong credential is 401.
    """
    presented = _bearer(authorization)
    admin = _is_api_key(settings, presented)
    try:
        ticket = store.get(ticket_id)
    except Expired:
        if admin or store.tombstone_matches(ticket_id, presented):
            raise HTTPException(status_code=410, detail="ticket expired")
        raise HTTPException(status_code=404, detail="ticket not found")
    if ticket is None:
        raise HTTPException(status_code=404, detail="ticket not found")
    if not (admin or (presented is not None and same(presented, ticket.secret))):
        raise HTTPException(status_code=401, detail="invalid or missing credentials")
    return ticket


async def _parse_drop(settings: Settings, url, token, record_id, public_key) -> DropTarget:
    if not all((url, token, record_id, public_key)):
        raise HTTPException(
            status_code=422,
            detail="vault_url, vault_token, vault_record_id and inbox_public_key are required",
        )
    try:
        return DropTarget(
            url=await check_vault_url(url, settings),
            token=token,
            inbox_public_key=parse_public_key(public_key),
            record_id=record_id,
        )
    except InvalidDropTarget as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# Meal photos ride the same ticket flow as dictations: the worker branches on the content type.
PHOTO_TYPES = frozenset({"image/jpeg", "image/png"})


def _accepted_media(content_type: str | None) -> bool:
    media = (content_type or "").split(";")[0].strip().lower()
    return media.startswith("audio/") or media in PHOTO_TYPES


@router.post("/captures", status_code=202, response_model=TicketCreated)
async def create_capture(
    audio: UploadFile,
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[TicketStore, Depends(get_store)],
    verifier: Annotated[VaultVerifier, Depends(get_verifier)],
    authorization: Annotated[str | None, Header()] = None,
    mode: Annotated[str, Form(pattern="^(sync|async)$")] = "async",
    vault_url: Annotated[str | None, Form()] = None,
    vault_token: Annotated[str | None, Form()] = None,
    vault_record_id: Annotated[str | None, Form(pattern=r"^[A-Za-z0-9_-]{1,64}$")] = None,
    inbox_public_key: Annotated[str | None, Form()] = None,
):
    """Upload an audio clip (or a meal photo, JPEG/PNG, same field) and get a ticket back.

    `mode=async` (default) returns 202 immediately. `mode=sync` waits up to `sync_timeout_s` for the
    ticket to end and returns 200, or 202 if still running.

    The vault drop target is required: `vault_url`, `vault_token` (a write-only drop token),
    `vault_record_id` and `inbox_public_key`. The worker seals the result to that key and deposits it in
    the vault; this service never sees it. Without a shared key, the drop token is the credential.

    A drop-token capture from an account on the allow-list (`allowed_accounts`) goes to the real worker,
    one from the demo list to the demo pool: only the demo worker can claim it, within the demo queue
    bounds. Any other account follows `default_pool`: with `closed` it gets 403
    `{"code": "account_not_allowed"}` and nothing is queued; with `demo` it joins the demo pool, at most
    `demo_max_queued_per_account` held jobs at once; with `open` it goes to the real worker like an
    allow-listed account. The answer is the same as for any other capture.
    """
    drop = await _parse_drop(settings, vault_url, vault_token, vault_record_id, inbox_public_key)
    token: str | None = drop.token
    pool = PUBLIC
    account_tag: str | None = None
    if not _is_api_key(settings, _bearer(authorization)):
        # No shared key: the dictation is authenticated by its drop token, which the vault vouches for.
        if (urlsplit(drop.url).hostname or "").lower() not in settings.trusted_vault_hosts:
            raise HTTPException(status_code=401, detail="vault not accepted by this server")
        started = store.token_binding(drop.token)
        if started is not None:
            # The same drop token again: the app retrying an upload whose answer it never saw.
            try:
                earlier = store.get(started)
            except Expired:
                earlier = None
            if earlier is None:
                raise HTTPException(status_code=409, detail="drop token already used")
            return _created(earlier)
        try:
            account = await verifier.drop_token_account(drop)
        except VaultUnreachable:
            raise HTTPException(
                status_code=503, detail="vault unreachable, retry later", headers={"Retry-After": "10"}
            )
        if account is None:
            raise HTTPException(status_code=401, detail="invalid or missing credentials")
        joined = settings.account_pool(account)
        if joined is None:
            return not_allowed_response()
        pool = joined
        if pool == DEMO and not settings.is_listed(account):
            # On no list: the public demo. A keyed hash (never the id) bounds what one account can queue.
            account_tag = store.account_tag(account)
    else:
        token = None  # shared-key callers are not bound to a drop token

    if not _accepted_media(audio.content_type):
        raise HTTPException(status_code=415, detail="audio/* or image/jpeg|png content required")
    data = await audio.read(settings.max_audio_bytes + 1)
    if len(data) > settings.max_audio_bytes:
        raise HTTPException(status_code=413, detail="audio too large")
    max_jobs, max_bytes = settings.queue_bounds(pool)
    queued, queued_bytes = store.queue_load(pool)
    over_account = account_tag is not None and store.account_load(account_tag) >= settings.demo_max_queued_per_account
    if over_account or queued >= max_jobs or queued_bytes + len(data) > max_bytes:
        raise HTTPException(status_code=503, detail="queue is full, retry later", headers={"Retry-After": "60"})
    ticket = store.create(pool, account_tag)
    ticket.drop = drop
    if token is not None:
        store.bind_token(token, ticket.id)
    await store.enqueue(ticket, data, audio.content_type)
    response.headers["Location"] = f"/captures/{ticket.id}"

    if mode == "sync":
        await store.wait_for_terminal(ticket, settings.sync_timeout_s)
        if ticket.status in TERMINAL:
            response.status_code = 200
    return _created(ticket)


@router.get("/access")
async def check_access(
    settings: Annotated[Settings, Depends(get_settings)],
    verifier: Annotated[VaultVerifier, Depends(get_verifier)],
    limiter: Annotated[WindowLimiter, Depends(get_access_limiter)],
    authorization: Annotated[str | None, Header()] = None,
    vault_url: Annotated[str | None, Query()] = None,
) -> dict:
    """Whether a capture from the caller's account would be accepted, asked before recording.

    `Authorization: Bearer <drop token>` and `?vault_url=`: the answer is `{"allowed": true|false}` for
    the account that token belongs to, nothing else (no pool, no worker presence). An account on no list
    is allowed when `default_pool` is `demo` (demo pool) or `open` (real worker), refused when `closed`. The
    shared key is always allowed. Errors mirror `POST /captures`: 401 for a token or vault this server does not accept,
    422 for a malformed `vault_url`, 503 when the vault cannot answer, and 429 past the rate limit.
    """
    presented = _bearer(authorization)
    if _is_api_key(settings, presented):
        return {"allowed": True}
    if not presented:
        raise HTTPException(status_code=401, detail="invalid or missing credentials")
    if not vault_url:
        raise HTTPException(status_code=422, detail="vault_url is required")
    limiter.take()
    try:
        url = await check_vault_url(vault_url, settings)
    except InvalidDropTarget as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if (urlsplit(url).hostname or "").lower() not in settings.trusted_vault_hosts:
        raise HTTPException(status_code=401, detail="vault not accepted by this server")
    target = DropTarget(url=url, token=presented, inbox_public_key=b"", record_id="")
    try:
        account = await verifier.drop_token_account(target)
    except VaultUnreachable:
        raise HTTPException(status_code=503, detail="vault unreachable, retry later", headers={"Retry-After": "10"})
    if account is None:
        raise HTTPException(status_code=401, detail="invalid or missing credentials")
    return {"allowed": settings.account_pool(account) is not None}


def _created(ticket: Ticket) -> TicketCreated:
    return TicketCreated(**ticket.to_out().model_dump(), secret=ticket.secret)


@router.get("/captures/{ticket_id}", response_model=TicketOut)
async def get_capture(
    ticket_id: str,
    request: Request,
    store: Annotated[TicketStore, Depends(get_store)],
    authorization: Annotated[str | None, Header()] = None,
    wait: Annotated[float, Query(ge=0)] = 0,
    known_status: Status | None = None,
):
    """Read a ticket. With `wait` > 0 this long-polls: it blocks until the status
    differs from `known_status` (default: the status at request time), the ticket
    is terminal, or `wait` seconds pass."""
    settings: Settings = request.app.state.settings
    if wait > settings.max_wait_s:
        raise HTTPException(status_code=422, detail=f"wait must be <= {settings.max_wait_s}")
    ticket = _read_ticket(store, settings, ticket_id, authorization)
    if wait > 0:
        await store.wait_for_change(ticket, known_status or ticket.status, wait)
        ticket = _read_ticket(store, settings, ticket_id, authorization)
    return ticket.to_out()


@router.delete("/captures/{ticket_id}", status_code=204)
async def delete_capture(
    ticket_id: str,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[TicketStore, Depends(get_store)],
    authorization: Annotated[str | None, Header()] = None,
):
    _read_ticket(store, settings, ticket_id, authorization)
    store.delete(ticket_id)
    return Response(status_code=204)
