import asyncio
import hashlib
import hmac
import secrets
import time
import uuid
from dataclasses import dataclass, field

from app.config import PUBLIC
from app.schemas import TERMINAL, Status, TicketOut
from app.vault import DropTarget


@dataclass
class Ticket:
    id: str
    created_at: float
    expires_at: float
    # Authenticates reads and deletes of this ticket. In memory only, like the ticket itself.
    secret: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    status: Status = Status.queued
    updated_at: float = 0.0
    error: str | None = None
    delivery: str = "none"
    drop: DropTarget | None = field(default=None, repr=False)
    # Worker pipeline: the audio waits here (memory only) until a worker finishes the job.
    audio: bytes | None = field(default=None, repr=False)
    audio_type: str = "application/octet-stream"
    lease_id: str | None = field(default=None, repr=False)
    lease_expires_at: float = 0.0
    attempts: int = 0
    # Which worker may take it (`PUBLIC` or `DEMO`). Never shown to the phone.
    pool: str = PUBLIC
    # Keyed hash of the account, only for demo jobs of accounts on no list (per-account cap). Never the id.
    account_tag: str | None = field(default=None, repr=False)

    def to_out(self) -> TicketOut:
        return TicketOut(
            id=self.id,
            status=self.status,
            created_at=self.created_at,
            updated_at=self.updated_at,
            expires_at=self.expires_at,
            error=self.error,
            delivery=self.delivery,
        )


class Expired(Exception):
    pass


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def same(a: str, b: str) -> bool:
    """Constant-time comparison that also copes with non-ASCII input."""
    return hmac.compare_digest(a.encode(), b.encode())


class LeaseLost(Exception):
    """The lease is unknown, expired, or its job is already finished or deleted."""


class TicketStore:
    """In-memory ticket registry. Single replica only: tickets die with the process.

    A ticket holds the upload until a worker finishes with it, then only a status. Results never pass
    through here: the worker seals them into the user's vault.
    """

    def __init__(self, ttl_s: int, tombstone_ttl_s: int, lease_s: float = 120, max_attempts: int = 3):
        self._lease_s = lease_s
        self._max_attempts = max_attempts
        self._ttl = ttl_s
        self._tombstone_ttl = tombstone_ttl_s
        self._tickets: dict[str, Ticket] = {}
        # id -> (when to forget it, digest of its secret): the secret is kept hashed so an expired ticket can
        # still tell its owner "expired" without telling anyone else anything.
        self._tombstones: dict[str, tuple[float, str]] = {}
        # digest of the drop token that started a ticket -> ticket id: one drop token, one dictation.
        self._by_token: dict[str, str] = {}
        self._changed = asyncio.Condition()
        # Per-process key for `account_tag`: the tag can be compared, not turned back into an account id.
        self._tag_key = secrets.token_bytes(32)

    def create(self, pool: str = PUBLIC, account_tag: str | None = None) -> Ticket:
        now = time.time()
        ticket = Ticket(
            id=str(uuid.uuid4()),
            created_at=now,
            updated_at=now,
            expires_at=now + self._ttl,
            pool=pool,
            account_tag=account_tag,
        )
        self._tickets[ticket.id] = ticket
        return ticket

    def get(self, ticket_id: str) -> Ticket | None:
        """Return the live ticket, None if unknown, raise Expired if past its TTL."""
        self._purge_if_expired(ticket_id)
        if ticket_id in self._tombstones:
            raise Expired(ticket_id)
        return self._tickets.get(ticket_id)

    def bind_token(self, token: str, ticket_id: str) -> None:
        self._by_token[digest(token)] = ticket_id

    def token_binding(self, token: str) -> str | None:
        """The ticket this drop token already started, live or not."""
        return self._by_token.get(digest(token))

    def tombstone_matches(self, ticket_id: str, presented: str | None) -> bool:
        entry = self._tombstones.get(ticket_id)
        return entry is not None and presented is not None and same(digest(presented), entry[1])

    def delete(self, ticket_id: str) -> bool:
        return self._tickets.pop(ticket_id, None) is not None

    async def _set_status(self, ticket: Ticket, status: Status, **fields) -> None:
        async with self._changed:
            ticket.status = status
            ticket.updated_at = time.time()
            for key, value in fields.items():
                setattr(ticket, key, value)
            self._changed.notify_all()

    async def wait_for_change(self, ticket: Ticket, known: Status, timeout: float) -> None:
        """Block until the ticket leaves `known`, is terminal, or `timeout` elapses."""
        await self._wait(lambda: ticket.status != known or ticket.status in TERMINAL, timeout)

    async def wait_for_terminal(self, ticket: Ticket, timeout: float) -> None:
        await self._wait(lambda: ticket.status in TERMINAL, timeout)

    async def _wait(self, predicate, timeout: float) -> None:
        async with self._changed:
            try:
                await asyncio.wait_for(self._changed.wait_for(predicate), timeout)
            except asyncio.TimeoutError:
                pass

    def queue_load(self, pool: str = PUBLIC) -> tuple[int, int]:
        """(jobs, bytes) of audio currently held for a worker of `pool`, claimed jobs included."""
        held = [t.audio for t in self._tickets.values() if t.audio is not None and t.pool == pool]
        return len(held), sum(len(a) for a in held)

    def account_tag(self, account: str) -> str:
        return hmac.new(self._tag_key, account.lower().encode(), hashlib.sha256).hexdigest()

    def account_load(self, tag: str) -> int:
        """Jobs whose upload is still held (waiting or claimed) for this account tag."""
        return sum(1 for t in self._tickets.values() if t.audio is not None and t.account_tag == tag)

    async def enqueue(self, ticket: Ticket, audio: bytes, content_type: str) -> None:
        async with self._changed:
            ticket.audio = audio
            ticket.audio_type = content_type
            self._changed.notify_all()

    def _reap_leases(self) -> None:
        """Requeue jobs whose worker went silent; fail them after too many attempts.
        Synchronous, so callers must hold `_changed`."""
        now = time.time()
        for ticket in self._tickets.values():
            if ticket.lease_id is None or ticket.lease_expires_at > now or ticket.status in TERMINAL:
                continue
            ticket.lease_id = None
            ticket.updated_at = now
            if ticket.attempts >= self._max_attempts:
                ticket.status = Status.failed
                ticket.error = "worker did not finish the job"
                ticket.audio = None
            else:
                ticket.status = Status.queued
            self._changed.notify_all()

    def _next_claimable(self, pool: str) -> Ticket | None:
        self._reap_leases()
        for ticket in self._tickets.values():
            if (
                ticket.pool == pool
                and ticket.audio is not None
                and ticket.status == Status.queued
                and ticket.lease_id is None
            ):
                return ticket
        return None

    async def claim(self, wait_s: float, pool: str = PUBLIC) -> Ticket | None:
        """Give the oldest waiting job of `pool` to a worker under a fresh lease, long-polling up to `wait_s`."""
        async with self._changed:
            try:
                await asyncio.wait_for(
                    self._changed.wait_for(lambda: self._next_claimable(pool) is not None), wait_s
                )
            except asyncio.TimeoutError:
                pass
            ticket = self._next_claimable(pool)
            if ticket is None:
                return None
            ticket.attempts += 1
            ticket.lease_id = uuid.uuid4().hex
            ticket.lease_expires_at = time.time() + self._lease_s
            return ticket

    async def sweep_leases(self) -> None:
        async with self._changed:
            self._reap_leases()

    def _leased(self, lease_id: str, pool: str) -> Ticket:
        """The live job under this lease. A lease of the other pool is as unknown as a made-up one."""
        for ticket in self._tickets.values():
            if ticket.lease_id == lease_id and ticket.pool == pool:
                if ticket.lease_expires_at <= time.time():
                    break
                return ticket
        raise LeaseLost(lease_id)

    def leased(self, lease_id: str, pool: str = PUBLIC) -> Ticket:
        return self._leased(lease_id, pool)

    async def progress(self, lease_id: str, status: Status, pool: str = PUBLIC) -> None:
        ticket = self._leased(lease_id, pool)
        await self._set_status(ticket, status, lease_expires_at=time.time() + self._lease_s)

    async def finish(self, lease_id: str, pool: str = PUBLIC) -> None:
        """The worker deposited the sealed result in the vault: the ticket only records that."""
        ticket = self._leased(lease_id, pool)
        await self._set_status(ticket, Status.done, delivery="delivered", audio=None, lease_id=None)

    async def fail(self, lease_id: str, error: str, pool: str = PUBLIC) -> None:
        ticket = self._leased(lease_id, pool)
        await self._set_status(ticket, Status.failed, error=error, audio=None, lease_id=None)

    def sweep(self) -> None:
        for ticket_id in list(self._tickets):
            self._purge_if_expired(ticket_id)
        now = time.time()
        for ticket_id, (purge_at, _) in list(self._tombstones.items()):
            if purge_at <= now:
                del self._tombstones[ticket_id]
        for token_digest, ticket_id in list(self._by_token.items()):
            if ticket_id not in self._tickets and ticket_id not in self._tombstones:
                del self._by_token[token_digest]

    def _purge_if_expired(self, ticket_id: str) -> None:
        ticket = self._tickets.get(ticket_id)
        if ticket and ticket.expires_at <= time.time():
            self.delete(ticket_id)
            self._tombstones[ticket_id] = (time.time() + self._tombstone_ttl, digest(ticket.secret))
