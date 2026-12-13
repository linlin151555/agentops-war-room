"""运行阶段 F 的本地故障场景并生成 MCP 调查报告。"""

import argparse
import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from agent.config import MODEL_API_KEY, PROJECT_ROOT
from agent.schemas import IncidentCreate, now_utc
from agent.scripts.diagnose import run_diagnosis
from agent.storage import EvidenceStore, json_bytes, write_atomic
from agent.investigation.workflow import resolve_workflow


EVALUATION_DIR = PROJECT_ROOT / "artifacts" / "evaluation" / "week04"


@dataclass(frozen=True)
class Scenario:
    lab_args: tuple[str, ...]
    count: int
    concurrency: int
    interval: float
    expected_order_error: str
    symptom: str


SCENARIOS = {
    "delay": Scenario(
        ("delay", "--seconds", "4"), 6, 2, 0.1,
        "PAYMENT_TIMEOUT", "创建订单出现超时，请调查原因。",
    ),
    "stop-payment": Scenario(
        ("stop-payment",), 4, 1, 0.1,
        "PAYMENT_UNAVAILABLE", "创建订单出现 5xx，请调查原因。",
    ),
    "pool": Scenario(
        ("pool", "--seconds", "1"), 8, 8, 0,
        "PAYMENT_DB_POOL_TIMEOUT", "并发创建订单时部分请求失败，请调查原因。",
    ),
}


def run_lab(*arguments: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "app.scripts.lab", *arguments],
        cwd=PROJECT_ROOT, check=True,
    )


def run_load(count: int, concurrency: int, interval: float = 0.1) -> dict:
    result = subprocess.run(
        [
            sys.executable, "-X", "utf8", "-m", "app.scripts.load",
            "--count", str(count), "--concurrency", str(concurrency), "--interval", str(interval),
        ],
        cwd=PROJECT_ROOT, check=True, stdout=subprocess.PIPE, encoding="utf-8",
    )
    output = json.loads(result.stdout)
    print("负载结果", output["status_counts"], output["report"], flush=True)
    return output


def write_evaluation(filename: str, summary: dict) -> None:
    EVALUATION_DIR.mkdir(parents=True, exist_ok=True)
    result_path = EVALUATION_DIR / filename
    write_atomic(result_path, json_bytes(summary))
    print("故障验收记录", result_path, flush=True)


def run_case(name: str, *, workflow: str | None = None, prepare_only: bool = False) -> int:
    if not prepare_only:
        workflow, _ = resolve_workflow(workflow=workflow, transport="mcp")
        print("工作流", workflow, "调用方式", "mcp", flush=True)
    scenario = SCENARIOS[name]
    print("开始场景", name, flush=True)
    run_lab("recover")
    baseline = run_load(6, 2)
    if baseline["status_counts"] != {"201": 6}:
        raise RuntimeError("基线负载未全部成功，先检查本地交易服务")
    time.sleep(30)

    start = now_utc()
    try:
        time.sleep(4)
        run_lab(*scenario.lab_args)
        fault = run_load(scenario.count, scenario.concurrency, scenario.interval)
        time.sleep(10)
        end = now_utc()
    finally:
        run_lab("recover")

    recovery = run_load(3, 1)
    if recovery["status_counts"] != {"201": 3}:
        raise RuntimeError("恢复负载未全部成功，先检查 Payment 和 Order")

    load_report = json.loads(Path(fault["report"]).read_bytes())
    fault_matches = 0
    for request in load_report["requests"]:
        body = request.get("body")
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict) and error.get("code") == scenario.expected_order_error:
            fault_matches += 1
    print("预期故障响应", scenario.expected_order_error, "实测次数", fault_matches, flush=True)
    print("故障调查窗口", start.isoformat(), "至", end.isoformat(), flush=True)
    incident = IncidentCreate(service_name="order", start=start, end=end, symptom=scenario.symptom)
    summary = {
        "case": name,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "service_name": incident.service_name,
        "symptom": incident.symptom,
        "lab_arguments": list(scenario.lab_args),
        "expected_order_error": scenario.expected_order_error,
        "observed_order_error_count": fault_matches,
        "baseline": baseline,
        "fault": fault,
        "recovery": recovery,
        "manual_judgment": None,
    }
    if prepare_only:
        write_evaluation(f"window_{uuid4().hex}.json", summary)
        return int(fault_matches == 0)

    store = EvidenceStore()

    diagnosis_error = None
    started = time.monotonic()
    try:
        diagnosis_status = run_diagnosis(incident, store, transport="mcp", workflow=workflow)
    except Exception as exc:
        diagnosis_status = 1
        diagnosis_error = type(exc).__name__
        print("调查执行失败", diagnosis_error, file=sys.stderr, flush=True)

    report_path = store.folder / "report.json"
    report = json.loads(report_path.read_bytes()) if report_path.is_file() else {}
    summary.update({
        "investigation_id": store.investigation_id,
        "workflow": workflow,
        "transport": "mcp",
        "diagnosis_exit_code": diagnosis_status,
        "diagnosis_error": diagnosis_error,
        "diagnosis_seconds": round(time.monotonic() - started, 3),
        "report_status": report.get("report_status"),
        "conclusion": report.get("conclusion"),
        "evidence_links": report.get("evidence_links", {}),
    })
    write_evaluation(f"{store.investigation_id}.json", summary)
    return int(diagnosis_status != 0 or fault_matches == 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", nargs="?", choices=("single", "multi"),
                        help="选择调查工作流，省略时读取 AGENT_WORKFLOW，缺省为 single")
    parser.add_argument("scenario", choices=(*SCENARIOS, "all"), help="运行指定场景，或依次运行三个场景")
    parser.add_argument("--prepare-only", action="store_true", help="恢复环境后只保存时间窗和负载记录")
    args = parser.parse_intermixed_args()
    if not args.prepare_only and not MODEL_API_KEY:
        parser.error("请先配置 AGENT_API_KEY")

    cases = tuple(SCENARIOS) if args.scenario == "all" else (args.scenario,)
    exit_code = 0
    for name in cases:
        try:
            exit_code = max(exit_code, run_case(
                name, workflow=args.workflow, prepare_only=args.prepare_only,
            ))
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
            print(f"{name} 实验中止：{exc}", file=sys.stderr, flush=True)
            return 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
