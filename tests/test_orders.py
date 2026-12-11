import asyncio
import uuid
from datetime import datetime, timezone

import pytest

from app.broker import OrderMessage
from app.worker import settle_product
from tests.conftest import wait_settled


async def test_no_oversell_under_concurrency(client, product):
    pid = await product(50)

    async def buy(i):
        return await client.post("/api/orders", json={"product_id": pid, "user_id": f"u{i}"})

    responses = await asyncio.gather(*(buy(i) for i in range(300)))
    codes = [r.status_code for r in responses]
    assert codes.count(202) == 50
    assert codes.count(409) == 250
    assert all(r.json()["code"] == "SOLD_OUT" for r in responses if r.status_code == 409)

    stats = await wait_settled(client, pid, 50)
    assert stats["confirmed_units"] == 50
    assert stats["stock_db"] == 0
    assert stats["stock_available"] == 0


async def test_order_lifecycle_pending_to_confirmed(client, product):
    pid = await product(5)
    r = await client.post("/api/orders", json={"product_id": pid, "quantity": 2, "user_id": "alice"})
    assert r.status_code == 202
    order_id = r.json()["order_id"]

    status = (await client.get(f"/api/orders/{order_id}")).json()["status"]
    assert status in ("PENDING", "CONFIRMED")

    await wait_settled(client, pid, 1)
    order = (await client.get(f"/api/orders/{order_id}")).json()
    assert order["status"] == "CONFIRMED"
    assert order["quantity"] == 2 and order["user_id"] == "alice"
    assert (await client.get(f"/api/stock/{pid}")).json()["stock"] == 3


async def test_idempotency_key_prevents_double_purchase(client, product):
    pid = await product(10)
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    body = {"product_id": pid, "user_id": "bob"}

    first, second = await asyncio.gather(
        client.post("/api/orders", json=body, headers=headers),
        client.post("/api/orders", json=body, headers=headers),
    )
    assert first.status_code == second.status_code == 202
    assert first.json()["order_id"] == second.json()["order_id"]
    assert sorted([first.json()["replayed"], second.json()["replayed"]]) == [False, True]

    stats = await wait_settled(client, pid, 1)
    assert stats["confirmed_units"] == 1
    assert stats["stock_db"] == 9


@pytest.mark.parametrize("settings_overrides", [{"max_per_user": 2}])
async def test_per_customer_purchase_limit(client, product):
    pid = await product(100)
    codes = [
        (await client.post("/api/orders", json={"product_id": pid, "user_id": "carol"})).status_code
        for _ in range(3)
    ]
    assert codes == [202, 202, 409]
    r = await client.post("/api/orders", json={"product_id": pid, "user_id": "carol"})
    assert r.json()["code"] == "PURCHASE_LIMIT_REACHED"
    # Other customers are unaffected.
    r = await client.post("/api/orders", json={"product_id": pid, "user_id": "dave"})
    assert r.status_code == 202


async def test_validation_and_unknown_product(client, product):
    pid = await product(5)
    assert (await client.post("/api/orders", json={"product_id": pid, "quantity": 0})).status_code == 422
    r = await client.post("/api/orders", json={"product_id": pid, "quantity": 11})
    assert r.status_code == 422 and r.json()["code"] == "QUANTITY_TOO_LARGE"
    r = await client.post("/api/orders", json={"product_id": 987654321})
    assert r.status_code == 404 and r.json()["code"] == "PRODUCT_NOT_FOUND"
    r = await client.get(f"/api/orders/{uuid.uuid4()}")
    assert r.status_code == 404


async def test_publish_failure_releases_reservation(app, client, product):
    pid = await product(3)

    async def broken_publish(msg):
        raise ConnectionError("broker down")

    original = app.state.publisher.publish
    app.state.publisher.publish = broken_publish
    try:
        r = await client.post("/api/orders", json={"product_id": pid, "user_id": "erin"})
    finally:
        app.state.publisher.publish = original
    assert r.status_code == 503 and r.json()["code"] == "QUEUE_UNAVAILABLE"
    # Nothing was sold and the unit is available again.
    assert (await client.get(f"/api/stock/{pid}")).json()["stock"] == 3


async def test_settlement_is_idempotent_on_redelivery(app, client, product):
    """A message redelivered after a crash between COMMIT and ACK must not sell twice."""
    pid = await product(2)
    now = datetime.now(timezone.utc).isoformat()
    msgs = [OrderMessage(str(uuid.uuid4()), pid, 1, f"u{i}", now) for i in range(3)]

    async with app.state.pool.acquire() as conn:
        first = await settle_product(conn, pid, msgs)
        again = await settle_product(conn, pid, msgs)

    assert len(first.confirmed) == 2 and len(first.rejected) == 1
    assert again.confirmed == [] and again.rejected == []
    stats = (await client.get(f"/api/products/{pid}/stats")).json()
    assert stats["stock_db"] == 0
    assert stats["confirmed_orders"] == 2 and stats["rejected_orders"] == 1


@pytest.mark.parametrize("settings_overrides", [{"admin_api_key": "s3cret"}])
async def test_admin_endpoints_require_key_when_configured(client):
    r = await client.post("/api/stock/1", json={"stock": 5})
    assert r.status_code == 401
    r = await client.post("/api/products", json={"name": "x", "stock": 1},
                          headers={"X-Admin-Key": "s3cret"})
    assert r.status_code == 201


async def test_health_and_readiness(client):
    assert (await client.get("/health")).json() == {"status": "ok"}
    ready = (await client.get("/ready")).json()
    assert ready["ready"] is True
    assert (await client.get("/metrics")).status_code == 200
