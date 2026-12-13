"""从命令行用真实模型和监控栈运行一次 Agent 调查。"""

import argparse
import asyncio
import json

from agent.schemas import IncidentCreate
from agent.scripts._smoke import add_window_arguments, check_archive, parse_incident
from agent.storage import EvidenceStore
from agent.investigation.trajectory import InvestigationTrace
from agent.investigation.workflow import WorkflowConfigurationError, resolve_workflow, run_investigation


def run_diagnosis(
    incident: IncidentCreate,
    store: EvidenceStore | None = None,
    *,
    transport: str | None = None,
    workflow: str | None = None,
) -> int:
    workflow, transport = resolve_workflow(
        workflow=workflow, transport=transport, default_transport="mcp",
    )
    if store is None:
        store = EvidenceStore()
    trace = InvestigationTrace(store, workflow, transport)
    print("调查目录", store.folder, flush=True)
    print("工作流", workflow, "调用方式", transport, flush=True)

    _, state = asyncio.run(run_investigation(incident, trace=trace))
    report_path = store.folder / "report.json"
    report = json.loads(report_path.read_bytes())
    check_archive(store, list(state["evidence"].values()))
    print("采证模型调用", state["model_rounds"], "总模型调用", report["model_calls"],
          "工具次数", state["tool_attempts"])
    print("报告状态", report["report_status"], "结论", report["conclusion"])
    for error in state["tool_errors"]:
        print("工具错误", error)
    print("JSON 报告", report_path)
    print("Markdown 报告", store.folder / "report.md")
    return int(
        report["report_status"] != "validated"
        or not state["evidence"]
        or bool(state["tool_errors"])
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_window_arguments(parser)
    parser.add_argument("--transport", choices=("direct", "mcp"))
    parser.add_argument("--symptom", required=True, help="作为模型输入的问题描述")
    args = parser.parse_args()
    incident = parse_incident(parser, args, args.symptom)
    try:
        return run_diagnosis(incident, transport=args.transport)
    except WorkflowConfigurationError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
