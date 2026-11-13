"""Fixed-size, bounded load against the lab (each request creates a NEW order)."""

import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path
import time
from uuid import uuid4

import httpx

from app.common import utc_now


async def run(base_url: str, count: int, concurrency: int, interval: float = 0.1):
    semaphore = asyncio.Semaphore(concurrency)
    run_id = uuid4().hex[:8]

    async with httpx.AsyncClient(base_url=base_url, timeout=15, trust_env=False) as client:
        async def one(index):
            async with semaphore:
                request_id = f"load-{run_id}-{index:04d}"
                started = time.perf_counter()
                try:
                    response = await client.post("/orders", json={"product_id": "book", "quantity": 1},
                                                 headers={"X-Request-ID": request_id})
                    result = {"status_code": response.status_code, "body": response.json(),
                              "trace_id": response.headers.get("X-Trace-ID")}
                except (httpx.RequestError, ValueError) as exc:
                    result = {"status_code": 0, "transport_error": type(exc).__name__}
                return {"request_id": request_id, "duration_ms": round((time.perf_counter() - started) * 1000, 2), **result}

        tasks = []
        for index in range(count):
            tasks.append(asyncio.create_task(one(index)))
            await asyncio.sleep(interval)
        rows = await asyncio.gather(*tasks)
    return {"timestamp": utc_now(), "run_id": run_id, "count": count, "concurrency": concurrency,
            "interval_seconds": interval,
            "status_counts": dict(Counter(str(row["status_code"]) for row in rows)), "requests": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8001")
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--interval", type=float, default=0.1)
    args = parser.parse_args()
    if not 1 <= args.count <= 1000 or not 1 <= args.concurrency <= 20 or not 0 <= args.interval <= 10:
        parser.error("count:1..1000, concurrency:1..20, interval:0..10")
    report = asyncio.run(run(args.url, args.count, args.concurrency, args.interval))
    folder = Path(__file__).resolve().parents[2] / "artifacts/load"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{report['run_id']}.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"status_counts": report["status_counts"], "report": str(target)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
