# High-Concurrency Inventory Engine

A flash-sale backend that sells limited stock under heavy concurrent load. It never oversells, never loses an accepted order, and never charges twice for a retried request.

<p>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.12-blue.svg">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-0.115-009688.svg">
  <img alt="PostgreSQL" src="https://img.shields.io/badge/PostgreSQL-15-blue.svg">
  <img alt="Redis" src="https://img.shields.io/badge/Redis-7-red.svg">
  <img alt="RabbitMQ" src="https://img.shields.io/badge/RabbitMQ-3-orange.svg">
</p>

## Highlights

| | |
|---|---|
| **Throughput** | 3,300+ requests/s at 500 concurrent users (p50 127 ms · p95 250 ms · p99 367 ms) |
| **Settlement** | ~7,000 orders/s written to PostgreSQL by a single worker; the database keeps pace with incoming traffic |
| **Correctness** | 0 oversold units across every load and fault scenario tested |
| **Durability** | 0 failed requests and 0 lost orders when PostgreSQL restarts in the middle of a sale |
| **Idempotency** | 0 duplicate purchases when every client request is retried |

These numbers come from running 4 API processes and 1 worker on a 16-core machine. See [Performance](#performance).

---

## The Problem

During a flash sale, thousands of customers try to buy the same limited item at the same moment. A naive "read stock, then write stock" implementation lets several requests read the same value, so more units get sold than exist. Retries, crashes and database hiccups make it worse: orders get duplicated or silently lost.

## Architecture

```
                 POST /api/orders
                 GET  /api/orders/{id}
  +---------+   ------------------->   +-----------------+   1. atomic Lua script    +-----------+
  | Clients |                          |     FastAPI     | ------------------------> |   Redis   |
  +---------+   <-------------------   |  (N processes)  |   idempotency, limit,     +-----------+
                 202 / 409 / 503       +-----------------+   stock reservation
                                                |
                                                | 2. batched publish,
                                                |    waits for broker confirm
                                                v
                                       +-----------------+   after repeated failures  +-------------------+
                                       |    RabbitMQ     | -------------------------> | Dead-letter queue |
                                       |  quorum queue   |                            +-------------------+
                                       +-----------------+
                                                |
                                                | 3. micro-batches
                                                v
                                       +-----------------+   4. one transaction per   +------------+
                                       |   Settlement    | -------------------------> | PostgreSQL |
                                       |     worker      |   product per batch        +------------+
                                       +-----------------+
```

The engine has three layers, each with one job:

1. **Redis is the gatekeeper.** A single Lua script checks the idempotency key, the per-customer limit and the available stock, then reserves the units. Redis runs the whole script as one atomic step, so two requests can never claim the same unit. Most flash-sale traffic is rejected here and never reaches the database.
2. **RabbitMQ absorbs the burst.** Accepted orders are published with publisher confirms, so a `202 Accepted` response means the order is durably queued. The database's speed never affects how quickly requests get answered.
3. **PostgreSQL is the source of truth.** The worker settles orders in batches under a row lock and records every order. A `CHECK (stock_quantity >= 0)` constraint makes negative stock impossible even if every other safeguard failed.

## Key Design Decisions

| Concern | Approach |
|---|---|
| **Atomic reservation** | One Lua script per order: check and reserve in a single round trip, with no window between them and stock never below zero. |
| **No lost orders** | The API returns `202` only after RabbitMQ confirms it has stored the order. If publishing fails, the reservation is released and the client gets `503`. |
| **Safe acknowledgement** | The worker acknowledges messages only after the database transaction commits. Transient database errors are retried with backoff. A message that keeps failing goes to a dead-letter queue once the quorum queue's delivery limit is reached. |
| **Exactly-once settlement** | The order UUID is the primary key. A redelivered message is recognised and skipped, so a crash between commit and acknowledgement cannot sell twice. |
| **Idempotent API** | An `Idempotency-Key` header is stored atomically inside the reservation script. A retried request returns the original order. |
| **Batch settlement** | Up to 500 orders per product share one transaction: one row lock, one `UPDATE`, one bulk `INSERT`. |
| **Batched publishing** | Concurrent orders are sent to RabbitMQ together as one message. Each caller still waits for that message's broker confirm, so the cost per order drops without weakening durability. |
| **Resilient connections** | asyncpg pool, auto-reconnecting AMQP connection, and a request path that never touches PostgreSQL. A database outage only delays settlement. |
| **Restart-safe cache** | Redis is warmed with `SET NX`, so reservations still waiting in the queue survive restarts. |
| **Horizontal scaling** | API processes share no state; it all lives in Redis and PostgreSQL. The worker can run inside the API process for single-instance hosting, or separately and scaled on its own. |

## Features

- **Order lifecycle.** `POST /api/orders` returns an `order_id`. Poll `GET /api/orders/{id}` as it moves from `PENDING` to `CONFIRMED` or `REJECTED`.
- **Idempotent purchases** via the `Idempotency-Key` header.
- **Per-customer purchase limits** (`MAX_PER_USER`), enforced atomically.
- **Multi-quantity orders** and **multiple products**.
- **Sale statistics** read straight from PostgreSQL: confirmed and rejected orders, stock, and queue depth.
- **Dead-letter queue** for orders that cannot be processed.
- **Admin protection** for stock and product writes (`X-Admin-Key`).
- **Operational endpoints:**
  - `/health` (liveness)
  - `/ready` (checks PostgreSQL, Redis and RabbitMQ)
  - `/metrics` (Prometheus)
  - `/docs` (OpenAPI)
- **Live demo UI.** It simulates hundreds of concurrent buyers, then checks the outcome against what PostgreSQL recorded.

---

## Performance

### Environment
- 16-core machine with 7 GB RAM.
- PostgreSQL 15, Redis 7 and RabbitMQ 3 running in Docker.
- 4 API processes and 1 settlement worker.
- Load generated with [k6](https://k6.io) on the same machine.

Every run is checked end to end. The harness waits until the queue is drained and the database has stopped changing, then compares what clients were told with what PostgreSQL recorded.

### Flash sale: 1,000 units, 500 concurrent users, 10 s

| Metric | Result |
|---|---|
| Throughput | 3,339 req/s |
| Latency p50 / p95 / p99 | 127 / 250 / 367 ms |
| Errors | 0 |
| Orders accepted / confirmed in database | 1,000 / 1,000 |
| Oversold units | 0 |

### Sustained ordering: 200 concurrent users, 10 s, unlimited stock

| Metric | Result |
|---|---|
| Orders accepted | 22,488 (2,240 /s) |
| Latency p50 / p95 / p99 | 87 / 131 / 158 ms |
| Settlement backlog after load stops | under 0.1 s |
| Single-worker drain rate (37,683-order backlog) | ~7,000 orders/s |

### Fault tolerance

| Scenario | Result |
|---|---|
| PostgreSQL restarted 4 s into a 200-user load test | 0 failed requests, 21,476 orders accepted and all 21,476 confirmed |
| 500 customers, each request sent twice | 500 units sold, 0 duplicates |

A single API process handles roughly 1,200 req/s, and throughput grows with the number of processes (`WEB_CONCURRENCY`). Run at least two processes in production.

---

## Tech Stack

- **API:** Python 3.12, FastAPI, Uvicorn (uvloop, httptools)
- **Data:** PostgreSQL (asyncpg), Redis (redis-py asyncio, Lua scripting)
- **Messaging:** RabbitMQ (aio-pika: publisher confirms, quorum queues, dead-lettering)
- **Operations:** Docker Compose, Prometheus metrics, Render blueprint
- **Testing:** pytest and pytest-asyncio integration tests, k6 load tests

## Project Structure

```
app/
  main.py      application factory and lifespan (pools, cache warm-up, in-process worker)
  api.py       HTTP routes
  cache.py     Redis key layout and atomic Lua reserve/release scripts
  broker.py    RabbitMQ topology and batched publisher
  worker.py    batch consumer that settles orders in PostgreSQL
  db.py        connection pool and schema bootstrap
  schema.sql   database schema
  config.py    settings (environment variables)
static/        demo UI, served at /
tests/         integration tests
bench/         k6 script, benchmark harness, retry scenario
```

---

## Getting Started

### Docker (recommended)

```bash
docker compose up --build
```

| Service | URL |
|---|---|
| Demo UI | http://localhost:8000 |
| API docs | http://localhost:8000/docs |
| RabbitMQ console | http://localhost:15672 (guest / guest) |

This starts 4 API processes and a standalone worker. PostgreSQL is exposed on host port `5433`. To change the host ports, set `POSTGRES_HOST_PORT`, `REDIS_HOST_PORT`, `RABBITMQ_HOST_PORT` or `API_HOST_PORT`.

### Local development

```bash
docker compose up -d postgres redis rabbitmq
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
uvicorn app.main:app --reload
```

To run the API and the worker as separate processes:

```bash
RUN_WORKER_IN_PROCESS=false uvicorn app.main:app --workers 4
python -m app.worker
```

The database schema is created automatically on startup.

### Configuration

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | – | PostgreSQL DSN. The separate `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT` and `DB_NAME` variables also work. |
| `DB_SSL` | `prefer` | `disable`, `prefer` or `require` |
| `REDIS_URL` | `redis://localhost:6379/0` | Use `rediss://` for TLS |
| `RABBITMQ_URL` | `amqp://guest:guest@localhost:5672/` | |
| `RABBITMQ_QUEUE_TYPE` | `quorum` | Use `classic` for brokers without quorum queue support |
| `RUN_WORKER_IN_PROCESS` | `true` | Set to `false` to run `python -m app.worker` separately |
| `WEB_CONCURRENCY` | `1` | Number of API processes (Docker image) |
| `ADMIN_API_KEY` | unset | When set, stock and product writes require `X-Admin-Key` |
| `MAX_PER_USER` | `0` | Units one customer may buy per product (`0` = unlimited) |
| `MAX_QUANTITY_PER_ORDER` | `10` | Maximum units per order |
| `WORKER_BATCH_SIZE` / `WORKER_BATCH_WAIT_MS` | `500` / `20` | Settlement batch size and wait time |
| `PUBLISH_MAX_BATCH` / `PUBLISH_CONCURRENCY` | `500` / `4` | Publisher batching |
| `CORS_ORIGINS` | `*` | Comma-separated list |

---

## API Reference

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/orders` | Place an order |
| `GET` | `/api/orders/{id}` | Order status: `PENDING`, `CONFIRMED` or `REJECTED` |
| `GET` | `/api/stock/{id}` | Live available stock |
| `POST` | `/api/stock/{id}` | Admin: set stock and start a new sale |
| `GET` | `/api/products` | List products |
| `POST` | `/api/products` | Admin: create a product |
| `GET` | `/api/products/{id}/stats` | Sale statistics from PostgreSQL; optional `since` filter |
| `GET` | `/health` · `/ready` · `/metrics` | Health, readiness, Prometheus metrics |

### Placing an order

```bash
curl -X POST http://localhost:8000/api/orders \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{"product_id": 1, "quantity": 1, "user_id": "alice"}'
```

```json
{"order_id": "3f6c…", "status": "PENDING", "message": "Order accepted and is processing.", "replayed": false}
```

| Status | Meaning |
|---|---|
| `202` | Reserved and durably queued |
| `404` | Unknown product (`PRODUCT_NOT_FOUND`) |
| `409` | `SOLD_OUT` or `PURCHASE_LIMIT_REACHED` |
| `422` | Invalid request or quantity too large |
| `503` | Cache or broker unavailable; nothing was reserved |

---

## Testing

```bash
docker compose up -d postgres redis rabbitmq
pytest
```

The integration tests run against real PostgreSQL, Redis and RabbitMQ. They cover:
- no overselling with 300 concurrent buyers
- the order lifecycle
- idempotent retries
- per-customer limits
- input validation
- releasing the reservation when the broker fails
- exactly-once settlement when a message is redelivered
- admin authentication
- health checks

### Load testing

With the application running on port 8000 and the [k6](https://k6.io) binary in the project root:

```bash
python bench/run_bench.py --target fastapi --base-url http://localhost:8000 \
    --stock 1000 --vus 500 --duration 10s
python bench/retry_storm.py --target fastapi --base-url http://localhost:8000
```

`--fault-db-restart-after <seconds>` restarts PostgreSQL during the run. `--dsn` and `--mgmt-url` point the harness at your PostgreSQL and the RabbitMQ management API.

---

## Deployment

[render.yaml](render.yaml) deploys the API and worker as one web service on Render. It uses managed PostgreSQL (Neon), Redis (Upstash) and RabbitMQ (CloudAMQP). If the `RENDER_EXTERNAL_URL` variable is set, the service pings itself every 10 minutes so the free instance doesn't sleep.

For higher load, run several API instances with `RUN_WORKER_IN_PROCESS=false` and deploy `python -m app.worker` as a separate service.

## Roadmap

- [ ] Time-limited reservations with a payment step
- [ ] Per-client rate limiting
- [ ] Scheduled Redis and PostgreSQL reconciliation
- [ ] Sharded stock counters for very hot products
