from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# A job belongs to one pool. Public jobs go to the real worker; demo jobs (captures from a listed demo vault
# account) go only to the demo worker, and each pool has its own queue bounds.
PUBLIC = "public"
DEMO = "demo"

MIN_WORKER_KEY_LENGTH = 16

# Where a drop-token capture from an account on neither list goes (`default_pool`): the real worker, as if
# it were on the allow-list (`open`, the default), refused (`closed`), or the demo pool (`demo`).
DEFAULT_POOL_CLOSED = "closed"
DEFAULT_POOL_DEMO = "demo"
DEFAULT_POOL_OPEN = "open"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RECOGNITION_")

    # Shared key: the self-hosted / legacy way in. Optional once `trusted_vaults` is set.
    api_key: str | None = None
    # Comma-separated vault hostnames whose drop tokens authenticate a dictation (no key to type). The
    # recognition service asks that vault whether the token is alive; it never holds a key that reads.
    trusted_vaults: str = ""
    # Credential of the remote worker that pulls jobs; the phone key must never work on its routes.
    worker_key: str | None = None
    lease_s: float = 120
    max_attempts: int = 3
    # Audio waits in memory until a worker takes it: bound what can pile up.
    max_queued: int = 50
    max_queued_bytes: int = 200 * 1024 * 1024
    # Demo pool (App Review, integration tests): comma-separated vault account ids, as `GET /v1/me` names
    # them, whose captures only the demo worker may claim. Configuration only, never code.
    demo_accounts: str = ""
    # Credential of the demo worker: its claims see demo jobs only, and the worker key never sees them.
    demo_worker_key: str | None = None
    demo_max_queued: int = 20
    demo_max_queued_bytes: int = 32 * 1024 * 1024
    # Allow-list: comma-separated vault account ids, as `GET /v1/me` names them, whose drop
    # tokens may queue a capture for the real worker. Demo accounts are always allowed. Only matters when
    # `default_pool` is not `open`. Configuration only, never code.
    allowed_accounts: str = ""
    # Where an account on neither list goes. `open` (default) sends its captures to the real worker, as if
    # allow-listed: every account of every trusted vault gets in. `closed` refuses it (403
    # `account_not_allowed`); `demo` sends its captures to the demo pool. With `open` or `demo`,
    # `GET /access` says yes.
    default_pool: Literal["open", "closed", "demo"] = DEFAULT_POOL_OPEN
    # Demo jobs of accounts that joined by default (on no list) are open to the public: each such account may
    # hold at most this many jobs in the demo queue at once (beyond that, 503 like a full queue).
    demo_max_queued_per_account: int = 3
    # `GET /notices`: a directory of `notices.<lang>.yaml` files (server card + messages), written by the
    # operator. Unset or missing: no messages. Checked at startup; a bad file stops the service.
    notices_dir: str | None = None
    notice_title_max_chars: int = 80
    notice_body_max_chars: int = 600
    notices_max_age_s: int = 3600
    # Build version, stamped by the image (Dockerfile `RECOGNITION_VERSION`). Shown in the server card.
    version: str | None = None
    # `GET /access` asks a vault each time, so it is bounded: at most `access_check_limit` checks per
    # `access_check_window_s` seconds for the whole service (shared-key checks do not count).
    access_check_limit: int = 60
    access_check_window_s: float = 60
    ticket_ttl_s: int = 172800
    tombstone_ttl_s: int = 604800
    sync_timeout_s: float = 30
    max_wait_s: float = 25
    max_audio_bytes: int = 10 * 1024 * 1024
    sweep_interval_s: float = 30
    # Checking a drop token with the user's vault (`GET /v1/me`).
    vault_timeout_s: float = 10
    # Tests only: allow http and non-public hosts.
    vault_allow_insecure: bool = False

    @property
    def trusted_vault_hosts(self) -> frozenset[str]:
        return frozenset(h.strip().lower() for h in self.trusted_vaults.split(",") if h.strip())

    @field_validator("demo_worker_key", "notices_dir", "version", mode="before")
    @classmethod
    def _empty_is_unset(cls, value):
        # An optional value that is absent or blank means unset ("no demo worker", "no notices", ...).
        if isinstance(value, str):
            value = value.strip()
        return value or None

    @property
    def demo_account_ids(self) -> frozenset[str]:
        return frozenset(a.strip().lower() for a in self.demo_accounts.split(",") if a.strip())

    @property
    def allowed_account_ids(self) -> frozenset[str]:
        return frozenset(a.strip().lower() for a in self.allowed_accounts.split(",") if a.strip())

    def is_listed(self, account: str) -> bool:
        """On the demo list or the allow-list."""
        key = account.lower()
        return bool(key) and (key in self.demo_account_ids or key in self.allowed_account_ids)

    def account_pool(self, account: str) -> str | None:
        """The pool a drop-token capture of this account joins, or None when the account is not allowed.

        Demo accounts are always allowed, allow-listed ones go to the real worker. Any other account follows
        `default_pool`: `open` (default) sends it to the real worker, `closed` refuses it, `demo` sends it to
        the demo pool. A vault that names no account is always refused.
        """
        key = account.lower()
        if not key:
            return None
        if key in self.demo_account_ids:
            return DEMO
        if key in self.allowed_account_ids:
            return PUBLIC
        if self.default_pool == DEFAULT_POOL_DEMO:
            return DEMO
        if self.default_pool == DEFAULT_POOL_OPEN:
            return PUBLIC
        return None

    def queue_bounds(self, pool: str) -> tuple[int, int]:
        """(jobs, bytes) a pool may hold: demo jobs never take the public queue's room, nor the reverse."""
        if pool == DEMO:
            return self.demo_max_queued, self.demo_max_queued_bytes
        return self.max_queued, self.max_queued_bytes

    @model_validator(mode="after")
    def _check_worker_key(self) -> "Settings":
        if not self.api_key and not self.trusted_vault_hosts:
            raise ValueError("set api_key or trusted_vaults: some way to authenticate is required")
        if not self.worker_key or len(self.worker_key) < MIN_WORKER_KEY_LENGTH:
            raise ValueError("worker_key must be set and at least 16 characters")
        if self.worker_key == self.api_key:
            raise ValueError("worker_key must differ from api_key")
        if self.demo_account_ids and not self.demo_worker_key:
            raise ValueError("demo_accounts needs a demo_worker_key, or their captures would never be claimed")
        if self.default_pool == DEFAULT_POOL_DEMO and not self.demo_worker_key:
            raise ValueError("default_pool=demo needs a demo_worker_key, or those captures would never be claimed")
        if self.demo_max_queued_per_account < 1:
            raise ValueError("demo_max_queued_per_account must be >= 1")
        if self.notice_title_max_chars < 1 or self.notice_body_max_chars < 1 or self.notices_max_age_s < 0:
            raise ValueError("notice limits must be >= 1 and notices_max_age_s >= 0")
        if self.access_check_limit < 1 or self.access_check_window_s <= 0:
            raise ValueError("access_check_limit must be >= 1 and access_check_window_s > 0")
        if self.demo_worker_key is not None:
            if len(self.demo_worker_key) < MIN_WORKER_KEY_LENGTH:
                raise ValueError("demo_worker_key must be at least 16 characters")
            if self.demo_worker_key in (self.worker_key, self.api_key):
                raise ValueError("demo_worker_key must differ from worker_key and api_key")
        return self
