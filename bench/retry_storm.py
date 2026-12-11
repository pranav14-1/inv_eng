"""Client-retry scenario: every customer's request is sent twice.

Models a client (or a load balancer) retrying after a timeout, which is very
common in a flash sale. Without idempotency every retry buys again.

  python bench/retry_storm.py --target fastapi --base-url http://localhost:8000
"""

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from run_bench import db_stock, wait_settled, QUEUES  # noqa: E402


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--target", choices=["node", "fastapi"], required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--customers", type=int, default=500)
    p.add_argument("--stock", type=int, default=100_000)
    p.add_argument("--product-id", type=int, default=1)
    p.add_argument("--dsn", default="postgresql://postgres:postgres@localhost:55432/inventory_db")
    p.add_argument("--mgmt-url", default="http://localhost:55673")
    p.add_argument("--out", default=None)
    args = p.parse_args()

    limits = httpx.Limits(max_connections=200)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30, limits=limits) as c:
        (await c.post(f"/api/stock/{args.product_id}", json={"stock": args.stock})).raise_for_status()
        await wait_settled(args, QUEUES[args.target], timeout=60)

        async def customer(i: int) -> int:
            key = str(uuid.uuid4())
            accepted = 0
            for _attempt in range(2):  # original + one retry
                if args.target == "node":
                    r = await c.post(f"/buy/{args.product_id}")
                else:
                    r = await c.post("/api/orders", headers={"Idempotency-Key": key},
                                     json={"product_id": args.product_id, "user_id": f"c{i}"})
                accepted += r.status_code == 202
            return accepted

        responses_202 = sum(await asyncio.gather(*(customer(i) for i in range(args.customers))))

    _, final = await wait_settled(args, QUEUES[args.target])
    sold = args.stock - final
    result = {
        "label": f"D retry-storm ({args.target})",
        "customers": args.customers,
        "requests": args.customers * 2,
        "responses_202": responses_202,
        "units_sold_in_db": sold,
        "duplicate_purchases": sold - args.customers,
    }
    print(json.dumps(result, indent=2))
    if args.out:
        with open(args.out, "a") as f:
            f.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
