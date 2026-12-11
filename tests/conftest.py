"""Integration fixtures: tests run against real PostgreSQL, Redis and RabbitMQ.

Start them with `docker compose up -d postgres redis rabbitmq`; connection
settings come from the usual env vars (DATABASE_URL, REDIS_URL, RABBITMQ_URL).
Each test session uses its own queue so it never touches real orders.
"""

import asyncio
import os
import socket
import uuid
from urllib.parse import urlparse

import httpx
import pytest

from app.config import Settings
from app.main import create_app


def _reachable(url: str, default_port: int) -> bool:
    u = urlparse(url)
    try:
        with socket.create_connection((u.hostname or "localhost", u.port or default_port), 1):
            return True
    except OSError:
        return False


def make_settings(**overrides) -> Settings:
    base = dict(
        database_url=os.getenv("DATABASE_URL",
                               "postgresql://postgres:postgres@localhost:5433/inventory_db"),
        db_ssl=os.getenv("DB_SSL", "disable"),
        redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        rabbitmq_url=os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/"),
        orders_queue=f"test.orders.{uuid.uuid4().hex[:8]}",
        worker_batch_wait_ms=5,
        log_level="WARNING",
        _env_file=None,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(scope="session", autouse=True)
def _require_services():
    s = make_settings()
    missing = [name for name, url, port in [
        ("postgres", s.dsn, 5432), ("redis", s.redis_url, 6379), ("rabbitmq", s.rabbitmq_url, 5672)
    ] if not _reachable(url, port)]
    if missing:
        pytest.skip(f"services not reachable: {', '.join(missing)} "
                    "(run `docker compose up -d postgres redis rabbitmq`)", allow_module_level=True)


async def _cleanup_queues(app):
    ch = app.state.publisher.channel
    s = app.state.settings
    for name in (s.orders_queue, f"{s.orders_queue}.dlq"):
        try:
            await ch.queue_delete(name)
        except Exception:
            pass


@pytest.fixture
def settings_overrides():
    return {}


@pytest.fixture
async def app(settings_overrides):
    app = create_app(make_settings(**settings_overrides))
    async with app.router.lifespan_context(app):
        yield app
        await _cleanup_queues(app)


@pytest.fixture
async def client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
async def product(client):
    """A fresh product per test, so tests never share stock."""
    async def make(stock: int) -> int:
        r = await client.post("/api/products", json={"name": f"test-{uuid.uuid4().hex[:6]}",
                                                     "stock": stock})
        assert r.status_code == 201, r.text
        return r.json()["id"]
    return make


async def wait_settled(client, product_id: int, expected_orders: int, timeout: float = 15):
    """Poll stats until the worker has written `expected_orders` orders."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        stats = (await client.get(f"/api/products/{product_id}/stats")).json()
        if stats["confirmed_orders"] + stats["rejected_orders"] >= expected_orders:
            return stats
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"not settled: {stats}")
        await asyncio.sleep(0.05)
