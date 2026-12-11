import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import redis.asyncio as redis
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api import router
from app.broker import OrderPublisher
from app.cache import InventoryCache
from app.config import Settings, get_settings
from app.db import create_pool, init_schema
from app.worker import OrderWorker

log = logging.getLogger("inventory")
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


async def _warm_cache(pool, cache: InventoryCache) -> None:
    for row in await pool.fetch("SELECT id, stock_quantity FROM products"):
        await cache.warm(row["id"], row["stock_quantity"])
    log.info("Redis cache warmed (existing reservations preserved)")


async def _keep_alive(url: str) -> None:
    """Render's free tier sleeps after 15 idle minutes; ping ourselves every 10."""
    async with httpx.AsyncClient(timeout=10) as client:
        while True:
            await asyncio.sleep(600)
            with contextlib.suppress(Exception):
                await client.get(f"{url.rstrip('/')}/ping")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.pool = await create_pool(settings)
        await init_schema(app.state.pool)
        # Blocking pool: under a burst, callers wait for a free connection
        # instead of failing with "Too many connections".
        app.state.redis = redis.Redis(connection_pool=redis.BlockingConnectionPool.from_url(
            settings.redis_url, max_connections=settings.redis_max_connections, timeout=5))
        app.state.cache = InventoryCache(app.state.redis)
        await _warm_cache(app.state.pool, app.state.cache)
        app.state.publisher = OrderPublisher(settings)
        await app.state.publisher.start()

        worker = None
        if settings.run_worker_in_process:
            worker = OrderWorker(settings, app.state.pool, app.state.cache)
            await worker.start()
        keep_alive = (asyncio.create_task(_keep_alive(settings.render_external_url))
                      if settings.render_external_url else None)
        try:
            yield
        finally:
            if keep_alive:
                keep_alive.cancel()
            if worker:
                await worker.stop()
            await app.state.publisher.stop()
            await app.state.redis.aclose()
            await app.state.pool.close()

    app = FastAPI(
        title="High-Concurrency Inventory Engine",
        version="2.0.0",
        description="Flash-sale inventory: Redis reservation → RabbitMQ → PostgreSQL settlement.",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "Idempotency-Key", "X-Admin-Key"],
    )
    app.include_router(router)
    if STATIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app


app = create_app()
