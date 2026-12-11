"""RabbitMQ topology and publishing.

* Publisher confirms: `publish()` only returns once the broker has persisted
  the message, so a 202 really means "your order is safely queued".
* Quorum queue with a delivery limit: replicated and durable. A message that
  keeps failing is dead-lettered after N attempts instead of looping forever
  or being silently dropped.
"""

import asyncio
import json
import logging
from dataclasses import asdict, dataclass

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractRobustConnection

from app.config import Settings

log = logging.getLogger(__name__)


@dataclass
class OrderMessage:
    order_id: str
    product_id: int
    quantity: int
    user_id: str | None
    accepted_at: str  # ISO-8601

    @classmethod
    def from_dict(cls, data: dict) -> "OrderMessage":
        return cls(
            order_id=str(data["order_id"]),
            product_id=int(data["product_id"]),
            quantity=int(data["quantity"]),
            user_id=data.get("user_id"),
            accepted_at=str(data["accepted_at"]),
        )


def encode_batch(msgs: list[OrderMessage]) -> bytes:
    return json.dumps([asdict(m) for m in msgs], separators=(",", ":")).encode()


def decode_batch(body: bytes) -> list[OrderMessage]:
    data = json.loads(body)
    if isinstance(data, dict):  # a single order is accepted too
        data = [data]
    return [OrderMessage.from_dict(d) for d in data]


def dlq_name(settings: Settings) -> str:
    return f"{settings.orders_queue}.dlq"


async def connect(settings: Settings) -> AbstractRobustConnection:
    # connect_robust reconnects automatically: a broker blip no longer kills the
    # process (the old code called process.exit(1)).
    return await aio_pika.connect_robust(settings.rabbitmq_url)


async def declare_topology(channel: AbstractChannel, settings: Settings):
    qtype = settings.rabbitmq_queue_type
    dlq = await channel.declare_queue(
        dlq_name(settings), durable=True, arguments={"x-queue-type": qtype}
    )
    args = {
        "x-queue-type": qtype,
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": dlq_name(settings),
    }
    if qtype == "quorum":
        # Poison-message protection: dead-letter after N failed deliveries.
        args["x-delivery-limit"] = settings.worker_max_retries
    queue = await channel.declare_queue(settings.orders_queue, durable=True, arguments=args)
    return queue, dlq


class OrderPublisher:
    """Group-commit publisher.

    Concurrent requests are coalesced: while one AMQP publish is waiting for
    its broker confirm, newly accepted orders queue up and are sent together
    as ONE message (a JSON array). Every caller still waits for the confirm of
    the message that carries its order, so a 202 keeps meaning "durably
    queued", but the per-order AMQP + confirm overhead is amortised across the
    batch. Same idea as a database's group commit.
    """

    def __init__(self, settings: Settings):
        self.settings = settings
        self.connection: AbstractRobustConnection | None = None
        self.channel: AbstractChannel | None = None
        self._pending: asyncio.Queue[tuple[OrderMessage, asyncio.Future]] = asyncio.Queue()
        self._flushers: list[asyncio.Task] = []

    async def start(self) -> None:
        self.connection = await connect(self.settings)
        self.channel = await self.connection.channel(publisher_confirms=True)
        await declare_topology(self.channel, self.settings)
        self._flushers = [
            asyncio.create_task(self._flush_loop(), name=f"publisher-{i}")
            for i in range(self.settings.publish_concurrency)
        ]

    async def publish(self, msg: OrderMessage) -> None:
        """Resolves once the broker has confirmed the message carrying `msg`; raises otherwise."""
        if self.channel is None:
            raise RuntimeError("publisher not started")
        fut = asyncio.get_running_loop().create_future()
        await self._pending.put((msg, fut))
        await fut

    async def _flush_loop(self) -> None:
        max_batch = self.settings.publish_max_batch
        while True:
            batch = [await self._pending.get()]
            while len(batch) < max_batch and not self._pending.empty():
                batch.append(self._pending.get_nowait())
            try:
                await self._publish_batch([m for m, _ in batch])
            except Exception as exc:  # broker down, confirm timeout, nack, unroutable
                for _, fut in batch:
                    if not fut.done():
                        fut.set_exception(exc)
            else:
                for _, fut in batch:
                    if not fut.done():
                        fut.set_result(None)

    async def _publish_batch(self, msgs: list[OrderMessage]) -> None:
        await self.channel.default_exchange.publish(
            aio_pika.Message(
                body=encode_batch(msgs),
                content_type="application/json",
                delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                message_id=msgs[0].order_id,
            ),
            routing_key=self.settings.orders_queue,
            mandatory=True,
            timeout=5,
        )

    async def queue_depth(self) -> dict[str, int]:
        """Number of queued AMQP messages (each may carry several orders)."""
        if self.channel is None:
            raise RuntimeError("publisher not started")
        queue, dlq = await declare_topology(self.channel, self.settings)
        return {
            "pending": queue.declaration_result.message_count,
            "dead_lettered": dlq.declaration_result.message_count,
        }

    async def stop(self) -> None:
        for t in self._flushers:
            t.cancel()
        await asyncio.gather(*self._flushers, return_exceptions=True)
        if self.connection is not None:
            await self.connection.close()
