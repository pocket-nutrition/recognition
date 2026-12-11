import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app.access import WindowLimiter
from app.config import Settings
from app.notices import load_notices
from app.notices import router as notices_router
from app.router import router
from app.store import TicketStore
from app.vault import VaultVerifier
from app.worker import router as worker_router

logging.basicConfig(level=logging.INFO)


def create_app(
    settings: Settings | None = None, vault_transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    settings = settings or Settings()
    # Read and checked now: a bad notices file stops the service before it serves anything.
    notices = load_notices(settings)
    store = TicketStore(settings.ticket_ttl_s, settings.tombstone_ttl_s, settings.lease_s, settings.max_attempts)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async def sweeper():
            while True:
                await asyncio.sleep(settings.sweep_interval_s)
                store.sweep()
                await store.sweep_leases()

        task = asyncio.create_task(sweeper())
        yield
        task.cancel()

    app = FastAPI(title="Pocket Nutrition Recognition", version=settings.version or "0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store
    app.state.verifier = VaultVerifier(settings, vault_transport)
    app.state.notices = notices
    app.state.access_limiter = WindowLimiter(settings.access_check_limit, settings.access_check_window_s)
    app.include_router(router)
    app.include_router(worker_router)
    app.include_router(notices_router)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    return app


def build() -> FastAPI:
    return create_app()
