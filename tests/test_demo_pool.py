"""Demo pool: captures from listed demo vault accounts go to the demo worker only."""

import base64

import httpx
import pytest
from nacl.public import PrivateKey

from app.config import Settings
from app.main import create_app
from tests.conftest import AUDIO, WORKER, WORKER_KEY

DEMO_KEY = "demo-worker-key-0123456789"
DEMO_WORKER = {"Authorization": f"Bearer {DEMO_KEY}"}
DEMO_ACCOUNT = "0b7f3c1e-demo-account"
PUBLIC_KEY = base64.b64encode(bytes(PrivateKey.generate().public_key)).decode()
DELIVERED = {"delivery": "delivered"}


class AccountsVault:
    """`GET /v1/me` answers with the account the drop token belongs to (token `pnv_<account>_<n>`)."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["authorization"].removeprefix("Bearer ")
        account = token.split("_")[1]
        return httpx.Response(200, json={"account_id": account, "role": "dropper", "scope_id": None})


def make_app(**overrides):
    values = {
        "api_key": None,
        "trusted_vaults": "vault.test",
        "worker_key": WORKER_KEY,
        "demo_worker_key": DEMO_KEY,
        "demo_accounts": f" {DEMO_ACCOUNT.upper()} , other-demo ",
        "allowed_accounts": "someone",
        "vault_allow_insecure": True,
        **overrides,
    }
    return create_app(Settings(**values), vault_transport=httpx.MockTransport(AccountsVault()))


@pytest.fixture
async def client():
    app = make_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c


_counter = iter(range(10_000))


async def capture(client, account: str, expect: int = 202) -> dict:
    form = {
        "vault_url": "http://vault.test",
        "vault_token": f"pnv_{account}_{next(_counter)}",
        "vault_record_id": "capture-1",
        "inbox_public_key": PUBLIC_KEY,
    }
    resp = await client.post("/captures", files=AUDIO, data=form)
    assert resp.status_code == expect, resp.text
    return resp.json()


async def view(client, ticket: dict) -> dict:
    return (await client.get(f"/captures/{ticket['id']}", headers={"Authorization": f"Bearer {ticket['secret']}"})).json()


async def test_a_demo_capture_is_claimed_only_by_the_demo_worker(client):
    ticket = await capture(client, DEMO_ACCOUNT)
    assert (await client.post("/worker/claim", headers=WORKER)).status_code == 204
    job = (await client.post("/worker/claim", headers=DEMO_WORKER)).json()
    assert job["ticket_id"] == ticket["id"]


async def test_a_normal_capture_is_never_seen_by_the_demo_worker(client):
    ticket = await capture(client, "someone")
    assert (await client.post("/worker/claim", headers=DEMO_WORKER)).status_code == 204
    job = (await client.post("/worker/claim", headers=WORKER)).json()
    assert job["ticket_id"] == ticket["id"]


async def test_the_demo_worker_runs_the_whole_job_through_the_normal_routes(client):
    ticket = await capture(client, DEMO_ACCOUNT)
    lease = (await client.post("/worker/claim", headers=DEMO_WORKER)).json()["lease_id"]
    media = await client.get(f"/worker/leases/{lease}/audio", headers=DEMO_WORKER)
    assert media.content == AUDIO["audio"][1]
    for status in ("transcribing", "extracting"):
        resp = await client.post(f"/worker/leases/{lease}/progress", headers=DEMO_WORKER, json={"status": status})
        assert resp.status_code == 204
        assert (await view(client, ticket))["status"] == status
    assert (await client.post(f"/worker/leases/{lease}/complete", headers=DEMO_WORKER, json=DELIVERED)).status_code == 204
    done = await view(client, ticket)
    assert done["status"] == "done" and done["delivery"] == "delivered"


async def test_a_key_cannot_touch_a_lease_of_the_other_pool(client):
    await capture(client, DEMO_ACCOUNT)
    await capture(client, "someone")
    demo_lease = (await client.post("/worker/claim", headers=DEMO_WORKER)).json()["lease_id"]
    public_lease = (await client.post("/worker/claim", headers=WORKER)).json()["lease_id"]
    for lease, headers in ((demo_lease, WORKER), (public_lease, DEMO_WORKER)):
        assert (await client.get(f"/worker/leases/{lease}/audio", headers=headers)).status_code == 409
        progress = await client.post(f"/worker/leases/{lease}/progress", headers=headers, json={"status": "extracting"})
        assert progress.status_code == 409
        assert (await client.post(f"/worker/leases/{lease}/complete", headers=headers, json=DELIVERED)).status_code == 409
        assert (await client.post(f"/worker/leases/{lease}/fail", headers=headers, json={"error": "x"})).status_code == 409


async def test_the_phone_sees_the_same_ticket_shape_for_a_demo_capture(client):
    demo = await capture(client, DEMO_ACCOUNT)
    public = await capture(client, "someone")
    assert demo.keys() == public.keys()
    assert (await view(client, demo)).keys() == (await view(client, public)).keys()
    assert "pool" not in str(demo) and "demo" not in str(await view(client, demo))


async def test_demo_jobs_have_their_own_queue_bounds():
    app = make_app(max_queued=1, demo_max_queued=2)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            await capture(c, "someone")
            await capture(c, "someone", expect=503)  # the public queue is full...
            await capture(c, DEMO_ACCOUNT)  # ...and demo captures still go through,
            await capture(c, DEMO_ACCOUNT)
            await capture(c, DEMO_ACCOUNT, expect=503)  # up to their own bound,
            await capture(c, "someone", expect=503)  # without taking the public queue's room.


async def test_demo_jobs_never_take_the_public_queue_bytes():
    app = make_app(max_queued_bytes=len(AUDIO["audio"][1]), demo_max_queued_bytes=len(AUDIO["audio"][1]))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            await capture(c, DEMO_ACCOUNT)
            await capture(c, "someone")
            await capture(c, DEMO_ACCOUNT, expect=503)


async def test_the_shared_key_never_makes_a_demo_job():
    app = make_app(api_key="legacy-key-0123456789")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            form = {
                "vault_url": "http://vault.test",
                "vault_token": f"pnv_{DEMO_ACCOUNT}_x",
                "vault_record_id": "capture-1",
                "inbox_public_key": PUBLIC_KEY,
            }
            resp = await c.post(
                "/captures", headers={"Authorization": "Bearer legacy-key-0123456789"}, files=AUDIO, data=form
            )
            assert resp.status_code == 202
            assert (await c.post("/worker/claim", headers=DEMO_WORKER)).status_code == 204
            assert (await c.post("/worker/claim", headers=WORKER)).status_code == 200


async def test_without_a_demo_list_an_allowed_account_is_public():
    app = make_app(demo_accounts="", demo_worker_key=None, allowed_accounts=DEMO_ACCOUNT)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            await capture(c, DEMO_ACCOUNT)
            assert (await c.post("/worker/claim", headers=DEMO_WORKER)).status_code == 401
            assert (await c.post("/worker/claim", headers=WORKER)).status_code == 200


async def test_neither_the_phone_secret_nor_garbage_opens_the_worker_routes(client):
    ticket = await capture(client, DEMO_ACCOUNT)
    for headers in ({"Authorization": f"Bearer {ticket['secret']}"}, {"Authorization": "Bearer é-not-ascii".encode("latin-1")}, {}):
        assert (await client.post("/worker/claim", headers=headers)).status_code == 401


async def test_a_vault_that_names_no_account_is_not_allowed():
    def anonymous(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"role": "dropper"})

    settings = Settings(
        api_key=None, trusted_vaults="vault.test", worker_key=WORKER_KEY, demo_worker_key=DEMO_KEY,
        demo_accounts=DEMO_ACCOUNT, allowed_accounts="someone", vault_allow_insecure=True,
    )
    app = create_app(settings, vault_transport=httpx.MockTransport(anonymous))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            refused = await capture(c, "whoever", expect=403)
            assert refused["code"] == "account_not_allowed"
            assert (await c.post("/worker/claim", headers=DEMO_WORKER)).status_code == 204
            assert (await c.post("/worker/claim", headers=WORKER)).status_code == 204


# --- configuration -------------------------------------------------------------------------------


def test_a_demo_list_needs_a_demo_worker_key():
    with pytest.raises(ValueError):
        Settings(api_key=None, trusted_vaults="v.example", worker_key=WORKER_KEY, demo_accounts="acc")


@pytest.mark.parametrize("demo_key", ["short", WORKER_KEY, "legacy-key-0123456789"])
def test_the_demo_worker_key_is_strong_and_distinct(demo_key):
    with pytest.raises(ValueError):
        Settings(api_key="legacy-key-0123456789", worker_key=WORKER_KEY, demo_worker_key=demo_key)


def test_a_blank_demo_worker_key_means_none():
    settings = Settings(api_key=None, trusted_vaults="v.example", worker_key=WORKER_KEY, demo_worker_key="")
    assert settings.demo_worker_key is None


def test_demo_accounts_are_a_clean_lowercase_set():
    settings = Settings(
        api_key=None, trusted_vaults="v.example", worker_key=WORKER_KEY, demo_worker_key=DEMO_KEY,
        demo_accounts=" AbC-1 ,, def-2 ",
    )
    assert settings.demo_account_ids == frozenset({"abc-1", "def-2"})
