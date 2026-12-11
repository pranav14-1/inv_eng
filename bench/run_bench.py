"""Flash-sale benchmark: k6 load + end-to-end settlement verification.

For each run it:
  1. resets the product's stock through the API,
  2. fires the k6 load test,
  3. waits until RabbitMQ is drained and PostgreSQL stock stops changing,
  4. reports throughput, latency, and correctness (accepted vs. confirmed, oversell).

Optionally injects a fault (Postgres restart) in the middle of the load.

  python bench/run_bench.py --target fastapi --base-url http://localhost:8000 \
      --stock 1000 --vus 500 --duration 10s
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time

import asyncpg
import httpx

QUEUES = {"node": "purchase_orders", "fastapi": "inventory.orders"}


async def queue_messages(mgmt: str, queue: str) -> int:
    async with httpx.AsyncClient(auth=("guest", "guest"), timeout=5) as c:
        r = await c.get(f"{mgmt}/api/queues/%2F/{queue}")
        if r.status_code == 404:
            return 0
        q = r.json()
        return int(q.get("messages", 0)) + int(q.get("messages_unacknowledged", 0))


async def db_stock(dsn: str, pid: int) -> int | None:
    try:
        conn = await asyncpg.connect(dsn, timeout=3)
    except Exception:
        return None
    try:
        return await conn.fetchval("SELECT stock_quantity FROM products WHERE id=$1", pid)
    finally:
        await conn.close()


async def wait_settled(args, queue: str, timeout: float = 300) -> tuple[float, int]:
    start = time.monotonic()
    last, stable_since = None, time.monotonic()
    while time.monotonic() - start < timeout:
        depth = await queue_messages(args.mgmt_url, queue)
        stock = await db_stock(args.dsn, args.product_id)
        if stock != last:
            last, stable_since = stock, time.monotonic()
        # The management API refreshes every ~5s, so require a stable window.
        if depth == 0 and stock is not None and time.monotonic() - stable_since > 6:
            return stable_since, stock
        await asyncio.sleep(0.25)
    raise TimeoutError("system did not settle")


def fault_injector(delay: float, container: str):
    time.sleep(delay)
    print(f"[fault] restarting {container}", file=sys.stderr)
    subprocess.run(["docker", "restart", "-t", "1", container], check=True, capture_output=True)


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--target", choices=["node", "fastapi"], required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--stock", type=int, default=1000)
    p.add_argument("--vus", type=int, default=500)
    p.add_argument("--duration", default="10s")
    p.add_argument("--product-id", type=int, default=1)
    p.add_argument("--dsn", default=os.getenv("BENCH_DSN",
                   "postgresql://postgres:postgres@localhost:55432/inventory_db"))
    p.add_argument("--mgmt-url", default=os.getenv("BENCH_RABBIT_MGMT", "http://localhost:55673"))
    p.add_argument("--k6", default="./k6")
    p.add_argument("--fault-db-restart-after", type=float, default=None,
                   help="seconds into the load to restart Postgres")
    p.add_argument("--pg-container", default="invbench-postgres-1")
    p.add_argument("--label", default="")
    p.add_argument("--out", default=None, help="append the JSON result to this file")
    args = p.parse_args()
    queue = QUEUES[args.target]

    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.post(f"{args.base_url}/api/stock/{args.product_id}", json={"stock": args.stock})
        r.raise_for_status()
    await wait_settled(args, queue, timeout=60)

    summary = tempfile.NamedTemporaryFile(suffix=".json", delete=False).name
    cmd = [args.k6, "run", "--quiet", "--summary-export", summary,
           "-e", f"TARGET={args.target}", "-e", f"BASE_URL={args.base_url}",
           "-e", f"VUS={args.vus}", "-e", f"DURATION={args.duration}",
           "-e", f"PRODUCT_ID={args.product_id}", "bench/flash_sale.js"]
    t0 = time.monotonic()
    loop = asyncio.get_running_loop()
    fault = None
    if args.fault_db_restart_after is not None:
        fault = loop.run_in_executor(None, fault_injector, args.fault_db_restart_after,
                                     args.pg_container)
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL)
    await proc.wait()
    t_load_end = time.monotonic()
    if fault:
        await fault

    settled_at, final_stock = await wait_settled(args, queue)
    m = json.load(open(summary))["metrics"]
    dur = m["http_req_duration"]
    count = lambda k: int(m.get(k, {}).get("count", 0))
    accepted = count("orders_accepted")
    confirmed = args.stock - final_stock

    result = {
        "label": args.label or args.target,
        "target": args.target,
        "stock": args.stock,
        "vus": args.vus,
        "duration": args.duration,
        "requests": count("http_reqs"),
        "req_per_s": round(m["http_reqs"]["rate"], 1),
        "latency_ms": {k: round(dur[k], 1) for k in ("avg", "p(50)", "p(95)", "p(99)", "max")},
        "accepted_202": accepted,
        "sold_out": count("orders_sold_out"),
        "errors": count("orders_failed"),
        "confirmed_in_db": confirmed,
        "final_db_stock": final_stock,
        "oversold_units": max(0, confirmed - args.stock),
        "accepted_but_lost": max(0, accepted - confirmed),
        "backlog_drain_s": round(max(0.0, settled_at - t_load_end), 2),
        "settle_throughput_orders_per_s": round(confirmed / max(settled_at - t0, 1e-9), 1),
    }
    print(json.dumps(result, indent=2))
    if args.out:
        with open(args.out, "a") as f:
            f.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
