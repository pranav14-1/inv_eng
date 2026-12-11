"""Redis: the hot-path gatekeeper.

Every purchase attempt is decided by ONE Lua script, which Redis executes
atomically. It checks idempotency, the per-user limit and the stock, then
reserves, all in a single round trip. Nothing can interleave between the check
and the decrement, so the cached stock never goes negative (the old
DECR-then-INCR approach briefly exposed negative values and needed two round trips).
"""

from dataclasses import dataclass
from enum import IntEnum

import redis.asyncio as redis

# Key layout (unchanged `product:<id>:stock` so an existing Redis keeps working).
def stock_key(product_id: int) -> str:
    return f"product:{product_id}:stock"


def buyers_key(product_id: int) -> str:
    return f"product:{product_id}:buyers"


def idem_key(product_id: int, key: str) -> str:
    return f"product:{product_id}:idem:{key}"


def pending_key(order_id: str) -> str:
    return f"order:{order_id}:pending"


class ReserveResult(IntEnum):
    RESERVED = 1
    DUPLICATE = 0
    UNKNOWN_PRODUCT = -1
    SOLD_OUT = -2
    LIMIT_REACHED = -3


RESERVE_LUA = """
-- KEYS: 1 stock, 2 buyers hash, 3 idempotency key, 4 pending-order marker
-- ARGV: 1 qty, 2 user_id, 3 per-user limit, 4 order_id, 5 idem ttl,
--       6 pending ttl, 7 use idempotency (0/1)
local qty = tonumber(ARGV[1])
if ARGV[7] == '1' then
  local existing = redis.call('GET', KEYS[3])
  if existing then return {0, existing} end
end
local stock = redis.call('GET', KEYS[1])
if not stock then return {-1, ''} end
stock = tonumber(stock)
local limit = tonumber(ARGV[3])
local user = ARGV[2]
if limit > 0 and user ~= '' then
  local bought = tonumber(redis.call('HGET', KEYS[2], user) or '0')
  if bought + qty > limit then return {-3, ''} end
end
if stock < qty then return {-2, ''} end
redis.call('DECRBY', KEYS[1], qty)
if user ~= '' then redis.call('HINCRBY', KEYS[2], user, qty) end
if ARGV[7] == '1' then redis.call('SET', KEYS[3], ARGV[4], 'EX', ARGV[5]) end
redis.call('SET', KEYS[4], '1', 'EX', ARGV[6])
return {1, ARGV[4]}
"""

# Undo a reservation (e.g. the broker refused the message).
RELEASE_LUA = """
-- KEYS: 1 stock, 2 buyers hash, 3 idempotency key, 4 pending marker
-- ARGV: 1 qty, 2 user_id, 3 restore stock (0/1)
local qty = tonumber(ARGV[1])
if ARGV[3] == '1' and redis.call('EXISTS', KEYS[1]) == 1 then
  redis.call('INCRBY', KEYS[1], qty)
end
if ARGV[2] ~= '' then
  local left = redis.call('HINCRBY', KEYS[2], ARGV[2], -qty)
  if left <= 0 then redis.call('HDEL', KEYS[2], ARGV[2]) end
end
redis.call('DEL', KEYS[3], KEYS[4])
return 1
"""


@dataclass
class Reservation:
    result: ReserveResult
    order_id: str


class InventoryCache:
    def __init__(self, client: redis.Redis):
        self.r = client
        self._reserve = client.register_script(RESERVE_LUA)
        self._release = client.register_script(RELEASE_LUA)

    async def reserve(
        self,
        *,
        product_id: int,
        quantity: int,
        order_id: str,
        user_id: str | None,
        per_user_limit: int,
        idempotency_key: str | None,
        idem_ttl: int,
        pending_ttl: int,
    ) -> Reservation:
        code, oid = await self._reserve(
            keys=[
                stock_key(product_id),
                buyers_key(product_id),
                idem_key(product_id, idempotency_key or "-"),
                pending_key(order_id),
            ],
            args=[
                quantity,
                user_id or "",
                per_user_limit,
                order_id,
                idem_ttl,
                pending_ttl,
                1 if idempotency_key else 0,
            ],
        )
        oid = oid.decode() if isinstance(oid, bytes) else oid
        return Reservation(ReserveResult(int(code)), oid)

    async def release(
        self,
        *,
        product_id: int,
        quantity: int,
        order_id: str,
        user_id: str | None,
        idempotency_key: str | None = None,
        restore_stock: bool = True,
    ) -> None:
        await self._release(
            keys=[
                stock_key(product_id),
                buyers_key(product_id),
                idem_key(product_id, idempotency_key or "-"),
                pending_key(order_id),
            ],
            args=[quantity, user_id or "", 1 if restore_stock else 0],
        )

    async def get_stock(self, product_id: int) -> int | None:
        value = await self.r.get(stock_key(product_id))
        return None if value is None else int(value)

    async def get_stocks(self, product_ids: list[int]) -> dict[int, int | None]:
        if not product_ids:
            return {}
        values = await self.r.mget([stock_key(p) for p in product_ids])
        return {p: (None if v is None else int(v)) for p, v in zip(product_ids, values)}

    async def warm(self, product_id: int, stock: int) -> None:
        """Seed the cache only if it is empty.

        The old implementation overwrote the cache with the DB value on every
        restart, which "re-sold" units whose orders were still sitting in the
        queue. NX keeps the live reservation counter intact.
        """
        await self.r.set(stock_key(product_id), stock, nx=True)

    async def reset(self, product_id: int, stock: int) -> None:
        """Start a fresh sale: set stock and forget per-user purchase counts."""
        async with self.r.pipeline(transaction=True) as pipe:
            pipe.set(stock_key(product_id), stock)
            pipe.delete(buyers_key(product_id))
            await pipe.execute()

    async def mark_sold_out(self, product_id: int) -> None:
        await self.r.set(stock_key(product_id), 0, xx=True)

    async def clear_pending(self, order_ids: list[str]) -> None:
        if order_ids:
            await self.r.delete(*[pending_key(o) for o in order_ids])

    async def is_pending(self, order_id: str) -> bool:
        return bool(await self.r.exists(pending_key(order_id)))
