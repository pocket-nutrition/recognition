"""Default pool: where a drop-token capture from an account on neither list goes. `closed` refuses it,
`demo` sends it to the demo pool, `open` sends it to the real worker as if it were allow-listed. Nothing
on the wire says which."""

import base64

import httpx
import pytest
from nacl.public import PrivateKey

from app.config import Settings
from app.main import create_app
from tests.conftest import AUDIO, WORKER, WORKER_KEY

DEMO_KEY = "demo-worker-key-0123456789"
DEMO_WORKER = {"Authorization": f"Bearer {DEMO_KEY}"}
LEGACY_KEY = "legacy-key-0123456789"
PUBLIC_KEY = base64.b64encode(bytes(PrivateKey.generate().public_key)).decode()
VAULT = "http://vault.test"


def accounts_vault(request: httpx.Request) -> httpx.Response:
    """`GET /v1/me` names the account of the drop token (token `pnv_<account>_<n>`)."""
    token = request.headers["authorization"].removeprefix("Bearer ")
    return httpx.Response(200, json={"account_id": token.split("_")[1], "role": "dropper", "scope_id": None})


def make_app(**overrides):
    values = {
        "api_key": LEGACY_KEY,
        "trusted_vaults": "vault.test",
        "worker_key": WORKER_KEY,
        "demo_worker_key": DEMO_KEY,
        "demo_accounts": "listed-demo",
        "allowed_accounts": "invited",
        "default_pool": "demo",
        "vault_allow_insecure": True,
        **overrides,
    }
    return create_app(Settings(**values), vault_transport=httpx.MockTransport(accounts_vault))


async def open_client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def client():
    app = make_app()
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            yield c


_counter = iter(range(10_000))


async def capture(client, account: str, expect: int = 202, headers: dict | None = None) -> httpx.Response:
    form = {
        "vault_url": VAULT,
        "vault_token": f"pnv_{account}_{next(_counter)}",
        "vault_record_id": "capture-1",
        "inbox_public_key": PUBLIC_KEY,
    }
    resp = await client.post("/captures", files=AUDIO, data=form, headers=headers or {})
    assert resp.status_code == expect, resp.text
    return resp


async def access(client, account: str) -> httpx.Response:
    return await client.get(
        "/access", params={"vault_url": VAULT}, headers={"Authorization": f"Bearer pnv_{account}_{next(_counter)}"}
    )


# --- default_pool=demo --------------------------------------------------------------------------


async def test_an_unlisted_account_is_queued_in_the_demo_pool(client):
    ticket = (await capture(client, "stranger")).json()
    assert (await client.post("/worker/claim", headers=WORKER)).status_code == 204
    job = await client.post("/worker/claim", headers=DEMO_WORKER)
    assert job.status_code == 200 and job.json()["ticket_id"] == ticket["id"]


async def test_the_demo_worker_runs_an_unlisted_capture_to_done(client):
    ticket = (await capture(client, "stranger")).json()
    lease = (await client.post("/worker/claim", headers=DEMO_WORKER)).json()["lease_id"]
    done = await client.post(f"/worker/leases/{lease}/complete", headers=DEMO_WORKER, json={"delivery": "delivered"})
    assert done.status_code == 204
    secret = {"Authorization": f"Bearer {ticket['secret']}"}
    view = (await client.get(f"/captures/{ticket['id']}", headers=secret)).json()
    assert view["status"] == "done" and view["delivery"] == "delivered"


async def test_access_says_yes_to_an_unlisted_account_and_nothing_more(client):
    resp = await access(client, "stranger")
    assert resp.status_code == 200 and resp.json() == {"allowed": True}


async def test_the_lists_keep_their_roles(client):
    await capture(client, "invited")
    await capture(client, "listed-demo")
    public = (await client.post("/worker/claim", headers=WORKER)).json()
    demo = (await client.post("/worker/claim", headers=DEMO_WORKER)).json()
    assert public["ticket_id"] != demo["ticket_id"]
    assert (await client.post("/worker/claim", headers=WORKER)).status_code == 204
    assert (await client.post("/worker/claim", headers=DEMO_WORKER)).status_code == 204


async def test_the_answer_does_not_tell_demo_from_real(client):
    stranger = (await capture(client, "stranger")).json()
    invited = (await capture(client, "invited")).json()
    assert stranger.keys() == invited.keys()
    for ticket in (stranger, invited):
        view = await client.get(f"/captures/{ticket['id']}", headers={"Authorization": f"Bearer {ticket['secret']}"})
        assert view.json().keys() == invited.keys() - {"secret"}
        assert "demo" not in view.text and "pool" not in view.text
    assert (await access(client, "stranger")).json() == (await access(client, "invited")).json()


async def test_shared_key_captures_still_go_to_the_real_worker(client):
    await capture(client, "stranger", headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert (await client.post("/worker/claim", headers=DEMO_WORKER)).status_code == 204
    assert (await client.post("/worker/claim", headers=WORKER)).status_code == 200


async def test_a_vault_that_names_no_account_is_still_refused():
    def anonymous(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"role": "dropper"})

    settings = Settings(
        api_key=None, trusted_vaults="vault.test", worker_key=WORKER_KEY, demo_worker_key=DEMO_KEY,
        default_pool="demo", vault_allow_insecure=True,
    )
    app = create_app(settings, vault_transport=httpx.MockTransport(anonymous))
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            refused = await capture(c, "whoever", expect=403)
            assert refused.json()["code"] == "account_not_allowed"


# --- per-account cap ----------------------------------------------------------------------------


async def test_an_unlisted_account_holds_at_most_the_per_account_cap():
    app = make_app(demo_max_queued_per_account=2)
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            await capture(c, "stranger")
            await capture(c, "Stranger")  # account ids compare case-insensitively
            full = await capture(c, "stranger", expect=503)
            assert full.headers["Retry-After"] and full.json() == {"detail": "queue is full, retry later"}
            await capture(c, "someone-else")  # another account still gets in


async def test_the_cap_frees_up_when_a_job_finishes():
    app = make_app(demo_max_queued_per_account=1)
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            await capture(c, "stranger")
            await capture(c, "stranger", expect=503)
            lease = (await c.post("/worker/claim", headers=DEMO_WORKER)).json()["lease_id"]
            await capture(c, "stranger", expect=503)  # claimed but not finished: still held
            await c.post(f"/worker/leases/{lease}/complete", headers=DEMO_WORKER, json={"delivery": "delivered"})
            await capture(c, "stranger")


async def test_listed_demo_accounts_are_not_capped():
    app = make_app(demo_max_queued_per_account=1)
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            for _ in range(3):
                await capture(c, "listed-demo")


async def test_unlisted_accounts_share_the_demo_queue_bounds():
    app = make_app(demo_max_queued=2, demo_max_queued_per_account=5)
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            await capture(c, "a")
            await capture(c, "b")
            await capture(c, "c", expect=503)
            await capture(c, "invited")  # the real worker's queue is untouched


async def test_the_store_keeps_a_tag_not_the_account_id():
    app = make_app()
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            await capture(c, "stranger-account-id")
            tickets = list(app.state.store._tickets.values())
    assert len(tickets) == 1 and tickets[0].account_tag is not None
    # (The test drop token spells the account out; real ones do not. Everything else must not hold it.)
    kept = {k: v for k, v in vars(tickets[0]).items() if k != "drop"}
    assert "stranger-account-id" not in repr(kept)


# --- default_pool=closed ------------------------------------------------------------------------


async def test_closed_refuses_an_unlisted_account():
    app = create_app(
        Settings(
            api_key=None, trusted_vaults="vault.test", worker_key=WORKER_KEY, demo_worker_key=DEMO_KEY,
            demo_accounts="listed-demo", allowed_accounts="invited", default_pool="closed",
            vault_allow_insecure=True,
        ),
        vault_transport=httpx.MockTransport(accounts_vault),
    )
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            refused = await capture(c, "stranger", expect=403)
            assert refused.json()["code"] == "account_not_allowed"
            assert (await access(c, "stranger")).json() == {"allowed": False}
            assert (await c.post("/worker/claim", headers=DEMO_WORKER)).status_code == 204
            assert (await c.post("/worker/claim", headers=WORKER)).status_code == 204


# --- default_pool=open (the default) ------------------------------------------------------------


def test_open_is_the_default():
    assert Settings(api_key=LEGACY_KEY, worker_key=WORKER_KEY).default_pool == "open"


async def test_open_sends_an_unlisted_account_to_the_real_worker():
    app = make_app(default_pool="open")
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            ticket = (await capture(c, "stranger")).json()
            assert (await c.post("/worker/claim", headers=DEMO_WORKER)).status_code == 204
            job = await c.post("/worker/claim", headers=WORKER)
            assert job.status_code == 200 and job.json()["ticket_id"] == ticket["id"]
            lease = job.json()["lease_id"]
            done = await c.post(f"/worker/leases/{lease}/complete", headers=WORKER, json={"delivery": "delivered"})
            assert done.status_code == 204


async def test_open_says_yes_on_access():
    app = make_app(default_pool="open")
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            resp = await access(c, "stranger")
            assert resp.status_code == 200 and resp.json() == {"allowed": True}


async def test_open_keeps_the_demo_list_first():
    app = make_app(default_pool="open")
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            ticket = (await capture(c, "listed-demo")).json()
            assert (await c.post("/worker/claim", headers=WORKER)).status_code == 204
            job = await c.post("/worker/claim", headers=DEMO_WORKER)
            assert job.status_code == 200 and job.json()["ticket_id"] == ticket["id"]


async def test_open_applies_no_per_account_cap_only_the_queue_bounds():
    app = make_app(default_pool="open", demo_max_queued_per_account=1, max_queued=3)
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            for _ in range(3):
                await capture(c, "stranger")
            await capture(c, "stranger", expect=503)
            assert all(t.account_tag is None for t in app.state.store._tickets.values())


async def test_a_bare_server_serves_every_account_of_its_trusted_vaults():
    settings = Settings(api_key=None, trusted_vaults="vault.test", worker_key=WORKER_KEY, vault_allow_insecure=True)
    app = create_app(settings, vault_transport=httpx.MockTransport(accounts_vault))
    async with app.router.lifespan_context(app):
        async with await open_client(app) as c:
            await capture(c, "anyone")
            assert (await access(c, "anyone")).json() == {"allowed": True}
            assert (await c.post("/worker/claim", headers=WORKER)).status_code == 200


# --- configuration ------------------------------------------------------------------------------


def test_default_pool_demo_needs_a_demo_worker_key():
    with pytest.raises(ValueError):
        Settings(api_key=None, trusted_vaults="v.example", worker_key=WORKER_KEY, default_pool="demo")


def test_default_pool_rejects_unknown_values():
    with pytest.raises(ValueError):
        Settings(api_key=LEGACY_KEY, worker_key=WORKER_KEY, default_pool="everyone")


def test_default_pool_open_needs_no_demo_worker_key():
    settings = Settings(api_key=None, trusted_vaults="v.example", worker_key=WORKER_KEY, default_pool="open")
    assert settings.default_pool == "open" and settings.demo_worker_key is None


def test_default_pool_reads_closed_from_the_environment(monkeypatch):
    monkeypatch.setenv("RECOGNITION_DEFAULT_POOL", "closed")
    assert Settings(api_key=LEGACY_KEY, worker_key=WORKER_KEY).default_pool == "closed"


def test_the_per_account_cap_must_be_positive():
    with pytest.raises(ValueError):
        Settings(api_key=LEGACY_KEY, worker_key=WORKER_KEY, demo_max_queued_per_account=0)
