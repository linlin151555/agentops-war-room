"""通过 MCP 调用本地监控工具。"""

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import timedelta
from pathlib import Path

from mcp import Client, StdioServerParameters
from mcp.types import TextContent

from agent.schemas import Evidence, IncidentCreate, now_utc
from agent.storage import EvidenceStore


PROJECT_ROOT = Path(__file__).resolve().parents[1]
_backend = ContextVar("mcp_backend", default=None)


@contextmanager
def use_backend(factory):
    token = _backend.set(factory)
    try:
        yield
    finally:
        _backend.reset(token)


@asynccontextmanager
async def open_mcp_client(
    incident: IncidentCreate,
    store: EvidenceStore,
) -> AsyncIterator[Client]:
    """为一次调查打开 MCP 连接。"""
    factory = _backend.get()
    if factory is not None:
        from agent.mcp_server import build_server

        server = build_server(store, incident.start, incident.end,
                              client_factory=lambda: factory(store))
        async with Client(server, read_timeout_seconds=20) as client:
            yield client
        return

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "agent.mcp_server"],
        cwd=PROJECT_ROOT,
        env={
            "MCP_ARTIFACT_ROOT": str(store.folder.parent.resolve()),
            "MCP_INVESTIGATION_ID": store.investigation_id,
            "MCP_WINDOW_START": incident.start.isoformat(),
            "MCP_WINDOW_END": incident.end.isoformat(),
        },
    )

    async with Client(params, read_timeout_seconds=20) as client:
        yield client


async def call_evidence(
    client: Client,
    name: str,
    arguments: dict,
    *,
    incident: IncidentCreate,
    store: EvidenceStore,
) -> Evidence:
    """调用一个 MCP 工具，并把返回结果验证为 Evidence。"""
    result = await client.call_tool(name, arguments)

    if result.is_error:
        detail = next(
            (
                block.text
                for block in result.content
                if isinstance(block, TextContent)
            ),
            "没有返回错误详情",
        )
        raise RuntimeError(f"MCP 工具 {name} 调用失败：{detail}")

    if result.structured_content is None:
        raise ValueError(f"MCP 工具 {name} 没有返回结构化证据")

    evidence = Evidence.model_validate(result.structured_content)

    if evidence.investigation_id != store.investigation_id:
        raise ValueError("MCP 返回的证据不属于本次调查")

    if (evidence.start, evidence.end) != (incident.start, incident.end):
        raise ValueError("MCP 返回的证据时间窗与本次调查不一致")

    if not re.fullmatch(r"ev_[0-9a-f]{24}", evidence.evidence_id):
        raise ValueError("证据编号格式不正确")

    if evidence.raw_ref != f"raw/{evidence.evidence_id}.json":
        raise ValueError("原始证据文件引用不正确")

    return evidence


async def main() -> None:
    end = now_utc()
    incident = IncidentCreate(
        service_name="order",
        start=end - timedelta(minutes=5),
        end=end,
        symptom="检查 Order 最近五分钟的监控抓取状态。",
    )
    store = EvidenceStore()

    async with open_mcp_client(incident, store) as client:
        listed = await client.list_tools()
        names = {tool.name for tool in listed.tools}
        print("MCP 可用工具", sorted(names))

        required = {"query_metrics", "query_logs", "search_traces", "get_trace"}
        missing = required - names
        if missing:
            raise RuntimeError(f"MCP Server 缺少工具：{', '.join(sorted(missing))}")

        service_args = {"service_name": incident.service_name}
        metrics = await call_evidence(
            client, "query_metrics", {**service_args, "metric": "up"},
            incident=incident, store=store,
        )
        logs = await call_evidence(
            client, "query_logs", service_args,
            incident=incident, store=store,
        )
        traces = await call_evidence(
            client, "search_traces", service_args,
            incident=incident, store=store,
        )
        records = [metrics, logs, traces]

        # 优先使用业务日志关联的 Trace，找不到再用搜索候选。
        trace_id = next(
            (row["trace_id"] for row in logs.observations["logs"] if row["trace_id"]),
            None,
        )
        candidates = traces.observations["traces"]
        if trace_id is None and candidates:
            trace_id = candidates[0]["trace_id"]

        if trace_id is not None:
            detail = await call_evidence(
                client, "get_trace", {"trace_id": trace_id},
                incident=incident, store=store,
            )
            records.append(detail)
        else:
            print("本次时间窗内未发现 Trace ID，跳过详情查询。")

    index = json.loads(store.index_path.read_bytes())
    print("调查编号", store.investigation_id)

    for record in records:
        raw_file = store.folder / record.raw_ref
        if record.evidence_id not in index or not raw_file.is_file():
            raise RuntimeError(f"证据未完整归档：{record.evidence_id}")
        print(record.kind, record.quality, record.evidence_id)
        print("  原始文件", raw_file)

    print("证据索引", store.index_path)


if __name__ == "__main__":
    asyncio.run(main())
