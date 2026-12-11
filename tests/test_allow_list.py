"""Allow-list: with `default_pool=closed`, only listed and demo accounts may queue a drop-token capture,
and the phone can ask before it records with `GET /access`."""

import base64

import httpx
import pytest
from fastapi import HTTPException
from nacl.public import PrivateKey

from app.access import WindowLimiter
from app.config import Settings
from app.main import create_app
from tests.conftest import AUDIO, WORKER, WORKER_KEY

DEMO_KEY = "demo-worker-key-0123456789"
DEMO_WORKER = {"Authorization": f"Bearer {DEMO_KEY}"}
LEGACY_KEY = "legacy-key-0123456789"
PUBLIC_KEY = base64.b64encode(bytes(PrivateKey.generate().public_key)).decode()
VAULT = "http://vault.test"


class AccountsVault:
    """`GET /v1/me` answers with the account the drop token belongs to (token `pnv_<account>_<n>`)."""

    def __init__(self):
        self.calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        token = request.headers["authorization"].removeprefix("Bearer ")
        if not token.startswith("pnv_"):
            return httpx.Response(401, json={"detail": "nope"})
        return httpx.Response(200, json={"account_id": token.split("_")[1], "role": "dropper", "scope_id": None})


def make_app(vault: AccountsVault | None = None, **overrides):
    values = {
        "api_key": None,
        "trusted_vaults": "vault.test",
        "worker_key": WORKER_KEY,
        "demo_worker_key": DEMO_KEY,
        "demo_accounts": "demo-acc",
        "allowed_accounts": " Owner-Acc , second ",
        "default_pool": "closed",
        "vault_allow_insecure": True,
        **overrides,
    }
    return create_app(Settings(**values), vault_transport=httpx.MockTransport(vault or AccountsVault()))


@pytest.fixture
async def client():
    app = make_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c


_counter = iter(range(10_000))


def token_of(account: str) -> str:
    return f"pnv_{account}_{next(_counter)}"


async def capture(client, account: str, token: str | None = None, headers: dict | None = None) -> httpx.Response:
    form = {
        "vault_url": VAULT,
        "vault_token": token or token_of(account),
        "vault_record_id": "capture-1",
        "inbox_public_key": PUBLIC_KEY,
    }
    return await client.post("/captures", files=AUDIO, data=form, headers=headers or {})


async def access(client, token: str, vault_url: str | None = VAULT) -> httpx.Response:
    params = {"vault_url": vault_url} if vault_url else {}
    return await client.get("/access", params=params, headers={"Authorization": f"Bearer {token}"})


# --- POST /captures --------------------------------------------------------------------------------


async def test_an_unlisted_account_is_refused_with_a_stable_code_and_nothing_is_queued(client):
    resp = await capture(client, "stranger")
    assert resp.status_code == 403
    assert resp.json()["code"] == "account_not_allowed"
    assert (await client.post("/worker/claim", headers=WORKER)).status_code == 204
    assert (await client.post("/worker/claim", headers=DEMO_WORKER)).status_code == 204


async def test_a_refused_token_is_not_bound_so_a_retry_is_refused_the_same_way(client):
    token = token_of("stranger")
    assert (await capture(client, "stranger", token=token)).status_code == 403
    assert (await capture(client, "stranger", token=token)).status_code == 403


async def test_a_listed_account_goes_to_the_public_queue_whatever_its_case(client):
    ticket = (await capture(client, "OWNER-ACC")).json()
    assert (await client.post("/worker/claim", headers=DEMO_WORKER)).status_code == 204
    job = (await client.post("/worker/claim", headers=WORKER)).json()
    assert job["ticket_id"] == ticket["id"]


async def test_a_demo_account_is_always_allowed_and_stays_in_the_demo_pool(client):
    ticket = (await capture(client, "demo-acc")).json()
    assert (await client.post("/worker/claim", headers=WORKER)).status_code == 204
    assert (await client.post("/worker/claim", headers=DEMO_WORKER)).json()["ticket_id"] == ticket["id"]


async def test_an_empty_allow_list_is_closed_to_every_account_but_the_demo_ones():
    app = make_app(allowed_accounts="")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            assert (await capture(c, "owner-acc")).status_code == 403
            assert (await capture(c, "demo-acc")).status_code == 202


async def test_the_shared_key_is_never_subject_to_the_allow_list():
    vault = AccountsVault()
    app = make_app(vault, api_key=LEGACY_KEY, allowed_accounts="")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            resp = await capture(c, "stranger", headers={"Authorization": f"Bearer {LEGACY_KEY}"})
            assert resp.status_code == 202
            assert vault.calls == 0


async def test_the_refusal_does_not_differ_with_worker_presence(client):
    before = await capture(client, "stranger")
    await client.post("/worker/claim", headers=WORKER)
    after = await capture(client, "stranger")
    assert before.status_code == after.status_code == 403
    assert before.json() == after.json()


# --- GET /access -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("account", "allowed"), [("owner-acc", True), ("second", True), ("demo-acc", True), ("stranger", False)])
async def test_access_answers_only_allowed_or_not_for_the_token_account(client, account, allowed):
    resp = await access(client, token_of(account))
    assert resp.status_code == 200
    assert resp.json() == {"allowed": allowed}


async def test_access_does_not_use_up_the_drop_token(client):
    token = token_of("owner-acc")
    assert (await access(client, token)).json() == {"allowed": True}
    assert (await capture(client, "owner-acc", token=token)).status_code == 202


async def test_access_refuses_a_token_the_vault_does_not_vouch_for(client):
    assert (await access(client, "garbage")).status_code == 401


async def test_access_needs_a_credential_and_a_vault(client):
    assert (await client.get("/access", params={"vault_url": VAULT})).status_code == 401
    assert (await access(client, token_of("owner-acc"), vault_url=None)).status_code == 422


async def test_access_refuses_a_vault_this_server_does_not_trust(client):
    assert (await access(client, token_of("owner-acc"), vault_url="http://elsewhere.test")).status_code == 401


async def test_access_with_the_shared_key_is_allowed_without_asking_a_vault():
    vault = AccountsVault()
    app = make_app(vault, api_key=LEGACY_KEY, allowed_accounts="")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            resp = await access(c, LEGACY_KEY, vault_url=None)
            assert resp.json() == {"allowed": True}
            assert vault.calls == 0


async def test_access_is_a_retryable_503_when_the_vault_cannot_answer():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    settings = Settings(
        api_key=None, trusted_vaults="vault.test", worker_key=WORKER_KEY, allowed_accounts="owner-acc",
        vault_allow_insecure=True,
    )
    app = create_app(settings, vault_transport=httpx.MockTransport(boom))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            resp = await access(c, token_of("owner-acc"))
            assert resp.status_code == 503 and "retry-after" in resp.headers


async def test_access_is_rate_limited_before_asking_the_vault():
    vault = AccountsVault()
    app = make_app(vault, access_check_limit=2, access_check_window_s=3600)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            assert (await access(c, token_of("owner-acc"))).status_code == 200
            assert (await access(c, token_of("stranger"))).status_code == 200
            limited = await access(c, token_of("owner-acc"))
            assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1
            assert vault.calls == 2


def test_the_window_opens_again_once_it_has_passed():
    now = [0.0]
    limiter = WindowLimiter(1, 60, clock=lambda: now[0])
    limiter.take()
    with pytest.raises(HTTPException):
        limiter.take()
    now[0] = 60.0
    limiter.take()


# --- configuration -------------------------------------------------------------------------------


def test_allowed_accounts_are_a_clean_lowercase_set():
    settings = Settings(api_key=None, trusted_vaults="v.example", worker_key=WORKER_KEY, allowed_accounts=" AbC ,, d ")
    assert settings.allowed_account_ids == frozenset({"abc", "d"})


def test_closed_allows_no_unlisted_account():
    settings = Settings(api_key=None, trusted_vaults="v.example", worker_key=WORKER_KEY, default_pool="closed")
    assert settings.account_pool("anyone") is None
    assert settings.account_pool("") is None


def test_by_default_every_named_account_goes_to_the_real_worker():
    settings = Settings(api_key=None, trusted_vaults="v.example", worker_key=WORKER_KEY)
    assert settings.account_pool("anyone") == "public"
    assert settings.account_pool("") is None


@pytest.mark.parametrize("overrides", [{"access_check_limit": 0}, {"access_check_window_s": 0}])
def test_the_access_check_bounds_must_be_positive(overrides):
    with pytest.raises(ValueError):
        Settings(api_key=None, trusted_vaults="v.example", worker_key=WORKER_KEY, **overrides)
