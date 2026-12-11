"""Queue consumer that settles reserved orders in PostgreSQL.

Design (compared with the original one-message-at-a-time worker):

* Micro-batching: orders are buffered for up to `worker_batch_wait_ms` or
  `worker_batch_size` orders, grouped per product and settled in ONE
  transaction per product: a single row lock, one UPDATE and one bulk INSERT.
  A hot product's row lock is taken once per batch instead of once per order.
* Exactly-once effect: the order id is the primary key. Redelivered messages
  are detected and skipped, so a crash between COMMIT and ACK can't double-sell.
* No silent loss: messages are acked only after COMMIT. Transient DB errors are
  retried with backoff, then the message is requeued, and after
  `worker_max_retries` deliveries RabbitMQ dead-letters it for inspection.
  (The old worker acked failed messages, so orders that had already received
  a 202 just disappeared.)

Run standalone with:  python -m app.worker
"""

import asyncio
import logging
import signal
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

import asyncpg
from aio_pika.abc import AbstractIncomingMessage

from app import broker
from app.cache import InventoryCache
from app.config import Settings
from app.metrics import ORDERS_SETTLED, WORKER_BATCH_SECONDS, WORKER_BATCH_SIZE

log = logging.getLogger(__name__)

RETRY_BACKOFF = (0.1, 0.5, 1.5)


@dataclass
class Settlement:
    confirmed: list[broker.OrderMessage]
    rejected: list[broker.OrderMessage]
    remaining_stock: int | None  # None = product does not exist


async def settle_product(
    conn: asyncpg.Connection, product_id: int, msgs: list[broker.OrderMessage]
) -> Settlement:
    """Allocate stock to a batch of orders for one product, atomically."""
    async with conn.transaction():
        row = await conn.fetchrow(
            "SELECT stock_quantity FROM products WHERE id = $1 FOR UPDATE", product_id
        )
        if row is None:
            return Settlement([], msgs, None)

        ids = [uuid.UUID(m.order_id) for m in msgs]
        already = {
            str(r["id"])
            for r in await conn.fetch("SELECT id FROM orders WHERE id = ANY($1::uuid[])", ids)
        }

        stock = row["stock_quantity"]
        confirmed, rejected, seen = [], [], set(already)
        for m in msgs:  # FIFO: queue order == acceptance order
            if m.order_id in seen:
                continue  # redelivery or duplicate inside the batch
            seen.add(m.order_id)
            if stock >= m.quantity:
                stock -= m.quantity
                confirmed.append(m)
            else:
                rejected.append(m)

        sold = row["stock_quantity"] - stock
        if sold:
            await conn.execute(
                "UPDATE products SET stock_quantity = stock_quantity - $2, updated_at = now() "
                "WHERE id = $1",
                product_id,
                sold,
            )
        new = [(m, "CONFIRMED", None) for m in confirmed] + [
            (m, "REJECTED", "SOLD_OUT") for m in rejected
        ]
        if new:
            await conn.execute(
                """
                INSERT INTO orders (id, product_id, user_id, quantity, status, reason, accepted_at)
                SELECT * FROM unnest($1::uuid[], $2::int[], $3::text[], $4::int[],
                                     $5::text[], $6::text[], $7::timestamptz[])
                ON CONFLICT (id) DO NOTHING
                """,
                [uuid.UUID(m.order_id) for m, _, _ in new],
                [product_id] * len(new),
                [m.user_id for m, _, _ in new],
                [m.quantity for m, _, _ in new],
                [s for _, s, _ in new],
                [r for _, _, r in new],
                [datetime.fromisoformat(m.accepted_at) for m, _, _ in new],
            )
        return Settlement(confirmed, rejected, stock)


class OrderWorker:
    def __init__(self, settings: Settings, pool: asyncpg.Pool, cache: InventoryCache):
        self.settings = settings
        self.pool = pool
        self.cache = cache
        self._buffer: asyncio.Queue[AbstractIncomingMessage] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._connection = None

    async def start(self) -> None:
        self._connection = await broker.connect(self.settings)
        channel = await self._connection.channel()
        await channel.set_qos(prefetch_count=self.settings.worker_prefetch)
        queue, _ = await broker.declare_topology(channel, self.settings)
        await queue.consume(self._buffer.put)
        self._task = asyncio.create_task(self._run(), name="order-worker")
        log.info("Worker consuming %s", self.settings.orders_queue)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._connection:
            await self._connection.close()

    async def _next_batch(self) -> list[AbstractIncomingMessage]:
        """Collect AMQP messages until ~worker_batch_size orders or the wait elapses."""
        first = await self._buffer.get()
        batch, orders = [first], _order_count(first)
        deadline = time.monotonic() + self.settings.worker_batch_wait_ms / 1000
        while orders < self.settings.worker_batch_size:
            if self._buffer.empty():
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(self._buffer.get(), timeout)
                except asyncio.TimeoutError:
                    break
            else:
                raw = self._buffer.get_nowait()
            batch.append(raw)
            orders += _order_count(raw)
        return batch

    async def _run(self) -> None:
        while True:
            batch = await self._next_batch()
            try:
                await self.process(batch)
            except Exception:  # never let the loop die
                log.exception("Unexpected error processing batch; requeueing")
                for m in batch:
                    if not m.processed:
                        await m.nack(requeue=True)

    async def process(self, raw_batch: list[AbstractIncomingMessage]) -> None:
        groups: dict[int, list[broker.OrderMessage]] = defaultdict(list)
        # Which product groups each AMQP message touches: it is acked only
        # when ALL of them have committed.
        touches: dict[int, tuple[AbstractIncomingMessage, set[int]]] = {}
        for raw in raw_batch:
            try:
                msgs = broker.decode_batch(raw.body)
                for m in msgs:
                    uuid.UUID(m.order_id)
            except Exception:
                log.error("Poison message %r, dead-lettering", raw.body[:200])
                await raw.reject(requeue=False)
                continue
            for m in msgs:
                groups[m.product_id].append(m)
            touches[id(raw)] = (raw, {m.product_id for m in msgs})

        WORKER_BATCH_SIZE.observe(sum(len(g) for g in groups.values()))
        with WORKER_BATCH_SECONDS.time():
            pids = list(groups)
            ok = await asyncio.gather(*(self._settle_group(pid, groups[pid]) for pid in pids))
        failed = {pid for pid, success in zip(pids, ok) if not success}

        for raw, products in touches.values():
            if products & failed:
                # Redelivery is safe: orders that did commit are skipped by id.
                await raw.nack(requeue=True)
            else:
                await raw.ack()

    async def _settle_group(self, product_id: int, msgs: list[broker.OrderMessage]) -> bool:
        for attempt in range(len(RETRY_BACKOFF) + 1):
            try:
                async with self.pool.acquire() as conn:
                    result = await settle_product(conn, product_id, msgs)
                break
            except (asyncpg.PostgresConnectionError, OSError, asyncpg.InterfaceError,
                    asyncpg.DeadlockDetectedError, asyncpg.SerializationError,
                    asyncpg.CannotConnectNowError, asyncio.TimeoutError) as exc:
                if attempt == len(RETRY_BACKOFF):
                    log.error("DB unavailable for product %s, requeueing %d orders: %s",
                              product_id, len(msgs), exc)
                    return False
                await asyncio.sleep(RETRY_BACKOFF[attempt])

        ORDERS_SETTLED.labels("CONFIRMED").inc(len(result.confirmed))
        ORDERS_SETTLED.labels("REJECTED").inc(len(result.rejected))

        # Best-effort cache housekeeping (the DB is already correct).
        try:
            await self.cache.clear_pending([m.order_id for m in result.confirmed])
            for m in result.rejected:
                # Redis had over-counted (e.g. after a cache flush). Give the
                # user their purchase allowance back; don't restore stock.
                await self.cache.release(
                    product_id=product_id, quantity=m.quantity, order_id=m.order_id,
                    user_id=m.user_id, restore_stock=False,
                )
            if result.remaining_stock == 0:
                await self.cache.mark_sold_out(product_id)
        except Exception:
            log.warning("Cache housekeeping failed", exc_info=True)
        return True


def _order_count(raw: AbstractIncomingMessage) -> int:
    # Cheap estimate without parsing: one order per JSON object.
    return max(1, raw.body.count(b'"order_id"'))


async def main() -> None:
    import redis.asyncio as redis

    from app.config import get_settings
    from app.db import create_pool, init_schema

    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    pool = await create_pool(settings)
    await init_schema(pool)
    redis_client = redis.from_url(settings.redis_url)
    worker = OrderWorker(settings, pool, InventoryCache(redis_client))
    await worker.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    log.info("Shutting down worker")
    await worker.stop()
    await redis_client.aclose()
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
