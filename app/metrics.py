from prometheus_client import Counter, Histogram

ORDERS_ACCEPTED = Counter("orders_accepted_total", "Orders reserved in Redis and queued")
ORDERS_REJECTED_FAST = Counter(
    "orders_rejected_fast_total", "Orders rejected at the API (Redis) layer", ["reason"]
)
ORDERS_SETTLED = Counter(
    "orders_settled_total", "Orders written to PostgreSQL by the worker", ["status"]
)
PUBLISH_FAILURES = Counter("order_publish_failures_total", "Broker refused/timed out")
WORKER_BATCH_SIZE = Histogram(
    "worker_batch_size",
    "Messages settled per worker batch",
    buckets=(1, 5, 10, 25, 50, 100, 200, 500),
)
WORKER_BATCH_SECONDS = Histogram(
    "worker_batch_seconds", "Time to settle one batch in PostgreSQL"
)
