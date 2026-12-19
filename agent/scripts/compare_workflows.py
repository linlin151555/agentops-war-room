"""用固定事件和 MCP 对照单 Agent 与多 Agent。"""

import argparse
import asyncio
import json
from time import perf_counter
from uuid import uuid4

from anyio import move_on_after

from agent.config import (
    MODEL_MAX_RETRIES,
    MODEL_NAME,
    MODEL_PROVIDER,
    MODEL_TIMEOUT_SECONDS,
    PROJECT_ROOT,
)
from agent.investigation.budget import MAX_REPORT_REPAIRS, MAX_ROUNDS, MAX_TOOLS
from agent.schemas import IncidentCreate
from agent.scripts._smoke import add_window_arguments, parse_incident
from agent.investigation.service import DEADLINE_SECONDS
from agent.storage import EvidenceStore, json_bytes, write_atomic
from agent.investigation.trajectory import InvestigationTrace
from agent.investigation.workflow import complete_investigation, run_investigation


EVALUATION_DIR = PROJECT_ROOT / "artifacts" / "evaluation" / "week05"


def token_totals(events: list[dict], model_calls: int) -> dict:
    results = [event for event in events if event["event"] == "model_result"]
    totals = {}
    for key in ("input_tokens", "output_tokens"):
        counts = [event.get(key) for event in results]
        totals[key] = (
            sum(counts)
            if len(counts) == model_calls and all(isinstance(count, int) for count in counts)
            else None
        )
    return totals


async def measure(incident: IncidentCreate, workflow: str, *, execute=None) -> dict:
    store = EvidenceStore()
    trace = InvestigationTrace(store, workflow, "mcp")
    started = perf_counter()
    error_class = None
    try:
        with move_on_after(DEADLINE_SECONDS) as scope:
            if execute is None:
                _, state = await run_investigation(incident, persist_report=False, trace=trace)
            else:
                status, reason = await execute(incident, trace)
        if scope.cancel_called:
            status, reason = "timed_out", "deadline_exceeded"
        elif execute is None:
            status, reason = complete_investigation(store, state, workflow)
    except asyncio.CancelledError:
        trace.finish("failed", "cancelled")
        raise
    except Exception as exc:
        status, reason = "failed", "execution_error"
        error_class = type(exc).__name__
    trace.finish(status, reason)
    elapsed = round(perf_counter() - started, 3)

    report_path = store.folder / "report.json"
    report = json.loads(report_path.read_bytes()) if report_path.is_file() else {}
    archive = json.loads(store.index_path.read_bytes())
    events = [
        json.loads(line)
        for line in (store.folder / "events.jsonl").read_bytes().splitlines()
    ]
    references = {
        evidence_id
        for section in ("findings", "hypotheses")
        for entry in report.get(section, [])
        for evidence_id in entry["evidence_ids"]
    }
    model_calls = trace.progress.model_calls
    retries = [e for e in events if e["event"] == "model_result" and e.get("retry")]
    return {
        "workflow": workflow,
        "investigation_id": store.investigation_id,
        "investigation_folder": str(store.folder),
        "status": status,
        "stop_reason": reason,
        "error_class": error_class,
        "seconds": elapsed,
        "report_status": report.get("report_status"),
        "conclusion": report.get("conclusion"),
        "validation_error": report.get("validation_error"),
        "validation_issue": report.get("validation_issue"),
        "rejected_draft_ref": report.get("rejected_draft_ref"),
        "reference_count": len(references),
        "verified_reference_count": len(references & report.get("evidence_links", {}).keys()),
        "archived_evidence_count": len(archive),
        "evidence_ids": sorted(archive),
        "tool_attempts": trace.progress.tool_attempts,
        "tool_failures": [
            {
                "tool_name": event["tool_name"],
                "status": event["status"],
                "error_code": event.get("error_code"),
            }
            for event in events
            if event["event"] == "tool_result" and event["status"] in {
                "error", "cancelled", "interrupted",
            }
        ],
        "model_rounds": trace.progress.model_rounds,
        "model_calls": model_calls,
        "model_retries": trace.model_retries,
        "report_repairs": trace.report_repairs,
        "repair_status": report.get("report_repair", {}).get("status"),
        "retry_seconds": round(sum(e["elapsed_ms"] for e in retries) / 1000, 3),
        "retry_succeeded": any(e["status"] == "ok" for e in retries),
        **token_totals(events, model_calls),
        "tool_errors": report.get("tool_errors", []),
        "missing_evidence": report.get("missing_evidence", []),
        "manual_judgment": None,
    }


async def compare(incident: IncidentCreate, *, case: str | None = None) -> int:
    runs = []
    for workflow in ("single", "multi"):
        run = await measure(incident, workflow)
        runs.append(run)
        print(workflow, run["investigation_id"], run["status"], run["report_status"],
              "工具", run["tool_attempts"], "模型", run["model_calls"], "秒", run["seconds"], flush=True)

    result = {
        "case": case,
        "incident": incident.model_dump(mode="json"),
        "transport": "mcp",
        "deadline_seconds": DEADLINE_SECONDS,
        "model": {
            "name": MODEL_NAME,
            "provider": MODEL_PROVIDER,
            "timeout_seconds": MODEL_TIMEOUT_SECONDS,
            "max_retries": MODEL_MAX_RETRIES,
        },
        "limits": {
            "single": {"tool_attempts": MAX_TOOLS, "model_rounds": MAX_ROUNDS, "report_calls": 1, "report_repairs": MAX_REPORT_REPAIRS},
            "multi": {"tool_attempts": MAX_TOOLS, "model_rounds": MAX_ROUNDS, "report_calls": 1, "report_repairs": MAX_REPORT_REPAIRS},
        },
        "runs": runs,
        "comparison_notes": None,
    }
    EVALUATION_DIR.mkdir(parents=True, exist_ok=True)
    path = EVALUATION_DIR / f"comparison_{uuid4().hex}.json"
    write_atomic(path, json_bytes(result))
    print("对照记录", path, flush=True)
    return int(any(run["status"] != "completed" or run["report_status"] != "validated" for run in runs))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_window_arguments(parser)
    parser.add_argument("--symptom", required=True, help="两种工作流共用的中性症状")
    parser.add_argument("--case", help="仅写入对照记录的场景名称")
    args = parser.parse_args()
    if args.start is None or args.end is None:
        parser.error("对照需要固定窗口，请同时提供 --start 和 --end")
    incident = parse_incident(parser, args, args.symptom)
    return asyncio.run(compare(incident, case=args.case))


if __name__ == "__main__":
    raise SystemExit(main())
