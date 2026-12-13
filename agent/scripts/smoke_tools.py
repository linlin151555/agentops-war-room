"""直连查询指标、日志和 Trace，并校验真实归档。"""

import argparse

from agent.investigation.graph import run_tool
from agent.scripts._smoke import add_window_arguments, check_archive, parse_incident
from agent.storage import EvidenceStore


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_window_arguments(parser)
    parser.add_argument("--require-trace", action="store_true", help="要求成功查询 Trace 详情")
    args = parser.parse_args()
    incident = parse_incident(parser, args, "校验 direct 遥测工具及归档。")
    store = EvidenceStore()
    print("调查目录", store.folder, flush=True)

    known_traces = {}
    service_args = {"service_name": incident.service_name}
    records = [
        run_tool({"name": name, "args": arguments}, incident, known_traces, store)
        for name, arguments in (
            ("query_metrics", {**service_args, "metric": "up"}),
            ("query_logs", service_args),
            ("search_traces", service_args),
        )
    ]
    candidates = records[-1].observations["traces"]
    if candidates:
        trace_id = candidates[0]["trace_id"]
        records.append(run_tool(
            {"name": "get_trace", "args": {"trace_id": trace_id}}, incident, known_traces, store,
        ))
    else:
        print("时间窗内未找到 Trace，跳过详情查询。")

    check_archive(store, records)
    return int(args.require_trace and not candidates)


if __name__ == "__main__":
    raise SystemExit(main())
