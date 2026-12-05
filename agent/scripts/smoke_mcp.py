"""通过一个 stdio 会话检查 MCP 工具、参数拒绝和真实归档。"""

import argparse
import asyncio

from agent.mcp_client import call_evidence, open_mcp_client
from agent.schemas import IncidentCreate
from agent.scripts._smoke import add_window_arguments, check_archive, parse_incident
from agent.storage import EvidenceStore


async def smoke(incident: IncidentCreate, store: EvidenceStore, *, require_trace: bool) -> int:
    service_args = {"service_name": incident.service_name}
    async with open_mcp_client(incident, store) as client:
        listed = await client.list_tools()
        names = {tool.name for tool in listed.tools}
        expected = {"query_metrics", "query_logs", "search_traces", "get_trace"}
        if listed.next_cursor is not None or names != expected or len(listed.tools) != len(expected):
            raise RuntimeError(f"MCP 工具清单异常：{sorted(names)}")
        print("MCP 工具", ", ".join(sorted(names)))

        rejected = await client.call_tool("query_metrics", {**service_args, "metric": "unknown"})
        if not rejected.is_error:
            raise RuntimeError("MCP 应该拒绝非法指标")
        print("MCP 已拒绝非法指标")

        records = [
            await call_evidence(client, name, arguments, incident=incident, store=store)
            for name, arguments in (
                ("query_metrics", {**service_args, "metric": "up"}),
                ("query_logs", service_args),
                ("search_traces", service_args),
            )
        ]
        candidates = records[-1].observations["traces"]
        if candidates:
            trace_id = candidates[0]["trace_id"]
            records.append(await call_evidence(
                client, "get_trace", {"trace_id": trace_id}, incident=incident, store=store,
            ))
        else:
            print("时间窗内未找到 Trace，跳过详情查询。")

    check_archive(store, records)
    return int(require_trace and not candidates)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_window_arguments(parser)
    parser.add_argument("--require-trace", action="store_true", help="要求成功查询 Trace 详情")
    args = parser.parse_args()
    incident = parse_incident(parser, args, "校验 MCP 遥测工具及归档。")
    store = EvidenceStore()
    print("调查目录", store.folder, flush=True)
    return asyncio.run(smoke(incident, store, require_trace=args.require_trace))


if __name__ == "__main__":
    raise SystemExit(main())
