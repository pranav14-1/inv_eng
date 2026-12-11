import logging
import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.broker import OrderMessage, OrderPublisher
from app.cache import InventoryCache, ReserveResult
from app.config import Settings
from app.metrics import ORDERS_ACCEPTED, ORDERS_REJECTED_FAST, PUBLISH_FAILURES
from app.models import (
    ErrorBody,
    Order,
    OrderAccepted,
    OrderRequest,
    OrderStatus,
    Product,
    ProductCreate,
    ProductStats,
    StockOut,
    StockSet,
)

log = logging.getLogger(__name__)
router = APIRouter()


# --- dependencies -------------------------------------------------------------
async def settings_dep(request: Request) -> Settings:
    return request.app.state.settings


async def cache_dep(request: Request) -> InventoryCache:
    return request.app.state.cache


async def publisher_dep(request: Request) -> OrderPublisher:
    return request.app.state.publisher


async def pool_dep(request: Request):
    return request.app.state.pool


async def require_admin(
    settings: Annotated[Settings, Depends(settings_dep)],
    x_admin_key: Annotated[str | None, Header()] = None,
) -> None:
    if settings.admin_api_key and x_admin_key != settings.admin_api_key:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing X-Admin-Key")


def error(status_code: int, code: str, message: str) -> JSONResponse:
    # `message` mirrors the old API's field so existing clients keep working.
    return JSONResponse(status_code=status_code, content={"code": code, "message": message})


ERRORS = {
    404: {"model": ErrorBody, "description": "Unknown product"},
    409: {"model": ErrorBody, "description": "Sold out or purchase limit reached"},
    503: {"model": ErrorBody, "description": "Cache or broker unavailable; nothing was reserved"},
}


# --- health ---------------------------------------------------------------------
@router.get("/health", tags=["ops"])
async def health():
    """Liveness: the process is up."""
    return {"status": "ok"}


@router.get("/ping", tags=["ops"], response_class=PlainTextResponse, include_in_schema=False)
async def ping():
    return "pong"


@router.get("/ready", tags=["ops"])
async def ready(request: Request):
    """Readiness: every dependency answers."""
    checks = {}
    try:
        await request.app.state.pool.fetchval("SELECT 1")
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {exc}"
    try:
        await request.app.state.redis.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"error: {exc}"
    try:
        checks["rabbitmq"] = await request.app.state.publisher.queue_depth()
    except Exception as exc:
        checks["rabbitmq"] = f"error: {exc}"
    ok = all(v == "ok" or isinstance(v, dict) for v in checks.values())
    return JSONResponse(status_code=200 if ok else 503, content={"ready": ok, "checks": checks})


@router.get("/metrics", tags=["ops"], include_in_schema=False)
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# --- orders (hot path) ---------------------------------------------------------------
@router.post(
    "/api/orders",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=OrderAccepted,
    responses=ERRORS,
    tags=["orders"],
)
async def place_order(
    body: OrderRequest,
    response: Response,
    settings: Annotated[Settings, Depends(settings_dep)],
    cache: Annotated[InventoryCache, Depends(cache_dep)],
    publisher: Annotated[OrderPublisher, Depends(publisher_dep)],
    idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
):
    """Reserve stock in Redis (one atomic Lua call), then hand the order to the queue.

    Send an `Idempotency-Key` header to make retries safe: repeating a request
    with the same key returns the original order instead of buying twice.
    """
    if body.quantity > settings.max_quantity_per_order:
        return error(422, "QUANTITY_TOO_LARGE",
                     f"At most {settings.max_quantity_per_order} units per order.")

    order_id = str(uuid.uuid4())
    try:
        res = await cache.reserve(
            product_id=body.product_id,
            quantity=body.quantity,
            order_id=order_id,
            user_id=body.user_id,
            per_user_limit=settings.max_per_user,
            idempotency_key=idempotency_key,
            idem_ttl=settings.idempotency_ttl_seconds,
            pending_ttl=settings.pending_order_ttl_seconds,
        )
    except Exception:
        log.exception("Redis reservation failed")
        return error(503, "CACHE_UNAVAILABLE", "Inventory cache unavailable, try again.")

    if res.result is ReserveResult.DUPLICATE:
        response.headers["Idempotent-Replayed"] = "true"
        return OrderAccepted(order_id=res.order_id, replayed=True,
                             message="Duplicate request: returning the original order.")
    if res.result is ReserveResult.UNKNOWN_PRODUCT:
        ORDERS_REJECTED_FAST.labels("unknown_product").inc()
        return error(404, "PRODUCT_NOT_FOUND", "Product not found")
    if res.result is ReserveResult.SOLD_OUT:
        ORDERS_REJECTED_FAST.labels("sold_out").inc()
        return error(409, "SOLD_OUT", "Out of stock! (Caught by Cache)")
    if res.result is ReserveResult.LIMIT_REACHED:
        ORDERS_REJECTED_FAST.labels("limit").inc()
        return error(409, "PURCHASE_LIMIT_REACHED",
                     f"Limit of {settings.max_per_user} units per customer reached.")

    msg = OrderMessage(
        order_id=order_id,
        product_id=body.product_id,
        quantity=body.quantity,
        user_id=body.user_id,
        accepted_at=datetime.now(timezone.utc).isoformat(),
    )
    try:
        await publisher.publish(msg)  # waits for the broker's publisher confirm
    except Exception:
        PUBLISH_FAILURES.inc()
        log.exception("Publish failed; releasing reservation %s", order_id)
        await cache.release(product_id=body.product_id, quantity=body.quantity,
                            order_id=order_id, user_id=body.user_id,
                            idempotency_key=idempotency_key)
        return error(503, "QUEUE_UNAVAILABLE", "Could not queue the order, try again.")

    ORDERS_ACCEPTED.inc()
    return OrderAccepted(order_id=order_id)


@router.post("/buy/{product_id}", status_code=202, response_model=OrderAccepted,
             responses=ERRORS, tags=["orders"], deprecated=True)
async def buy_legacy(
    product_id: int,
    response: Response,
    settings: Annotated[Settings, Depends(settings_dep)],
    cache: Annotated[InventoryCache, Depends(cache_dep)],
    publisher: Annotated[OrderPublisher, Depends(publisher_dep)],
    idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
):
    """Old endpoint, kept for compatibility. Use `POST /api/orders`."""
    return await place_order(OrderRequest(product_id=product_id), response, settings,
                             cache, publisher, idempotency_key)


@router.get("/api/orders/{order_id}", response_model=Order, tags=["orders"],
            responses={404: {"model": ErrorBody}})
async def get_order(order_id: uuid.UUID, request: Request):
    """Poll an order's outcome: PENDING until the worker has written it to PostgreSQL."""
    row = await request.app.state.pool.fetchrow(
        "SELECT id, product_id, user_id, quantity, status, reason, accepted_at, processed_at "
        "FROM orders WHERE id = $1",
        order_id,
    )
    if row:
        return Order(order_id=str(row["id"]), **{k: row[k] for k in row.keys() if k != "id"})
    if await request.app.state.cache.is_pending(str(order_id)):
        return Order(order_id=str(order_id), status=OrderStatus.PENDING)
    return error(404, "ORDER_NOT_FOUND", "Order not found")


# --- stock & products ---------------------------------------------------------------
@router.get("/api/stock/{product_id}", response_model=StockOut, tags=["inventory"],
            responses={404: {"model": ErrorBody}})
async def get_stock(product_id: int, request: Request):
    """Live available stock (Redis). Falls back to PostgreSQL and re-warms the cache."""
    cache: InventoryCache = request.app.state.cache
    stock = await cache.get_stock(product_id)
    if stock is None:
        db_stock = await request.app.state.pool.fetchval(
            "SELECT stock_quantity FROM products WHERE id = $1", product_id)
        if db_stock is None:
            return error(404, "PRODUCT_NOT_FOUND", "Product not found")
        await cache.warm(product_id, db_stock)
        stock = await cache.get_stock(product_id)
    return StockOut(productId=product_id, stock=stock)


@router.post("/api/stock/{product_id}", tags=["inventory"],
             dependencies=[Depends(require_admin)], responses={404: {"model": ErrorBody}})
async def set_stock(product_id: int, body: StockSet, request: Request):
    """Admin: set stock and start a fresh sale (clears per-user purchase counts)."""
    row = await request.app.state.pool.fetchrow(
        "UPDATE products SET stock_quantity = $1, updated_at = now() WHERE id = $2 "
        "RETURNING now() AS sale_started_at",
        body.stock, product_id,
    )
    if row is None:
        return error(404, "PRODUCT_NOT_FOUND", "Product not found")
    await request.app.state.cache.reset(product_id, body.stock)
    return {"message": f"Stock set to {body.stock}",
            "sale_started_at": row["sale_started_at"].isoformat()}


@router.get("/api/products", response_model=list[Product], tags=["inventory"])
async def list_products(request: Request):
    rows = await request.app.state.pool.fetch(
        "SELECT id, name, stock_quantity FROM products ORDER BY id")
    live = await request.app.state.cache.get_stocks([r["id"] for r in rows])
    return [Product(id=r["id"], name=r["name"], stock_db=r["stock_quantity"],
                    stock_available=live.get(r["id"])) for r in rows]


@router.post("/api/products", response_model=Product, status_code=201, tags=["inventory"],
             dependencies=[Depends(require_admin)])
async def create_product(body: ProductCreate, request: Request):
    row = await request.app.state.pool.fetchrow(
        "INSERT INTO products (name, stock_quantity) VALUES ($1, $2) RETURNING id",
        body.name, body.stock)
    await request.app.state.cache.reset(row["id"], body.stock)
    return Product(id=row["id"], name=body.name, stock_db=body.stock, stock_available=body.stock)


@router.get("/api/products/{product_id}/stats", response_model=ProductStats,
            tags=["inventory"], responses={404: {"model": ErrorBody}})
async def product_stats(product_id: int, request: Request, since: datetime | None = None):
    """Ground truth from PostgreSQL. Pass `since` (e.g. a sale's start) to scope the counts."""
    # One statement = one snapshot, so stock and order counts are always consistent.
    row = await request.app.state.pool.fetchrow(
        """
        SELECT p.stock_quantity AS stock_db, o.*
        FROM products p,
             LATERAL (
               SELECT count(*) FILTER (WHERE status = 'CONFIRMED')                    AS confirmed_orders,
                      coalesce(sum(quantity) FILTER (WHERE status = 'CONFIRMED'), 0) AS confirmed_units,
                      count(*) FILTER (WHERE status = 'REJECTED')                     AS rejected_orders
               FROM orders
               WHERE product_id = p.id AND ($2::timestamptz IS NULL OR accepted_at >= $2)
             ) o
        WHERE p.id = $1
        """,
        product_id, since,
    )
    if row is None:
        return error(404, "PRODUCT_NOT_FOUND", "Product not found")
    try:
        queue = await request.app.state.publisher.queue_depth()
    except Exception:
        queue = None
    return ProductStats(
        product_id=product_id,
        stock_available=await request.app.state.cache.get_stock(product_id),
        queue=queue,
        **dict(row),
    )
