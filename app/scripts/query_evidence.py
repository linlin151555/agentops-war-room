"""Query a bounded UTC window from Prometheus/Loki/Tempo, saving actual backend JSON."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from app.observability.queries import EvidenceClient


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=["metrics", "logs", "trace", "trace-search"])
    parser.add_argument("--service", choices=["order", "payment"], default="order")
    parser.add_argument("--start", help="ISO timestamp including timezone; defaults to 5 minutes ago")
    parser.add_argument("--end", help="ISO timestamp including timezone; defaults to now")
    parser.add_argument("--metric", default="errors")
    parser.add_argument("--request-id")
    parser.add_argument("--trace-id")
    parser.add_argument("--event")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    start, end = args.start or now - timedelta(minutes=5), args.end or now
    with EvidenceClient() as client:
        if args.kind == "metrics":
            result = client.query_metrics(args.service, start, end, args.metric)
        elif args.kind == "logs":
            result = client.query_logs(args.service, start, end, request_id=args.request_id,
                                       trace_id=args.trace_id, event=args.event)
        elif args.kind == "trace":
            result = client.get_trace(args.trace_id)
        else:
            result = client.search_traces(args.service, start, end)
    content = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(content, encoding="utf-8")
        print(str(args.out))
    else:
        print(content)


if __name__ == "__main__":
    main()
