"""按固定窗口轮换三种方法。默认只预览计划。"""

import argparse
import asyncio
import json
from hashlib import sha256
from pathlib import Path

from agent.config import MODEL_MAX_RETRIES, MODEL_NAME, MODEL_PROVIDER, MODEL_TIMEOUT_SECONDS
from agent.investigation.graph import DEFAULT_BUDGET
from agent.investigation.budget import MAX_REPORT_REPAIRS, retry_budget
from agent.investigation.service import DEADLINE_SECONDS
from agent.investigation.workflow import complete_investigation, run_investigation
from agent.schemas import IncidentCreate, now_utc
from agent.scripts.compare_workflows import measure
from agent.storage import json_bytes, write_atomic
from evaluation.baseline import WAIT_MS, run_rule


BUDGET = DEFAULT_BUDGET
METHODS = ("rule", "single", "multi")


def limits(method):
    retries = retry_budget(method)
    return {"tool_attempts": BUDGET.tools,
            **({"model_retries": retries} if retries else {}),
            "model_rounds": 0 if method == "rule" else BUDGET.rounds,
            **({"report_repairs": MAX_REPORT_REPAIRS} if method != "rule" else {}),
            "report_calls": 0 if method == "rule" else 1,
            "seconds": DEADLINE_SECONDS}


async def execute(incident, trace):
    budget = BUDGET
    if trace.workflow == "rule":
        state = await run_rule(incident, trace, budget.tools)
    else:
        _, state = await run_investigation(
            incident, persist_report=False, trace=trace, budget=budget,
        )
    return complete_investigation(trace.store, state, trace.workflow, budget=budget)


def read_window(folder):
    # 调度端只做准入检查，操作记录不下传。
    audit = json.loads((folder / "operator.json").read_bytes())
    if audit["status"] != "ready" or audit["case"]["action"] == "replay":
        raise ValueError("仅接受已验收的真实窗口")
    if audit["payment_timeout_seconds"] * 1000 != WAIT_MS:
        raise ValueError("主栈超时配置已变化")
    incident = IncidentCreate.model_validate_json((folder / "incident.json").read_bytes())
    if (incident.service_name != "order" or incident.symptom != "请检查这个时间窗内的订单交易情况。"):
        raise ValueError("需要中性 Order 调查输入")
    window = audit["window"]
    expected = IncidentCreate(service_name="order", symptom=incident.symptom,
                              start=window["start"], end=window["end"])
    if incident != expected or audit["case"]["id"] != folder.name or audit["batch"] != folder.parent.name:
        raise ValueError("批次、案例或时间窗不匹配")
    return incident


async def batch(folder, incident, *, repeats, offset, rule_only, start, replay=None, selected=None):
    root = folder / ("rule_check" if rule_only else "comparison")
    methods = ("rule",) if rule_only else METHODS
    plan = {
        "incident_sha256": sha256(json_bytes(incident.model_dump(mode="json"))).hexdigest(),
        "methods": list(methods), "repeats": repeats, "offset": offset, "transport": "mcp",
        "model": None if rule_only else {
            "name": MODEL_NAME, "provider": MODEL_PROVIDER,
            "timeout_seconds": MODEL_TIMEOUT_SECONDS, "max_retries": MODEL_MAX_RETRIES,
        },
        "limits": {m: limits(m) for m in methods},
    }
    if selected is not None:
        plan["selected"] = selected
    if replay is not None:
        plan["transport"] = "mcp_in_process"
        plan["replay"] = replay
    if start:
        root.mkdir(exist_ok=True)
        manifest = root / "plan.json"
        if manifest.exists():
            if json.loads(manifest.read_bytes()) != plan:
                raise ValueError("已有计划与本次参数不同，请勿混合实验")
        else:
            write_atomic(manifest, json_bytes(plan))

    failed = False
    for i in range(repeats):
        pos = (i + offset) % len(methods)
        order = methods[pos:] + methods[:pos]
        if selected is not None:
            order = [m for m in order if f"{i+1:02d}-{m}" in selected]
            if not order:
                continue
        print(folder.name, i + 1, " -> ".join(order), flush=True)
        if not start:
            continue
        for position, method in enumerate(order, 1):
            path = root / f"{i+1:02d}-{method}.json"
            if path.exists():
                previous = json.loads(path.read_bytes())
                print("保留已有记录", path.name, previous["status"])
                failed |= previous["status"] != "completed"
                continue
            row = {"workflow": method, "trial": i + 1, "position": position,
                   "started_at": now_utc().isoformat(), "status": "started",
                   "limits": limits(method), "incident_sha256": plan["incident_sha256"]}
            with path.open("xb") as file:
                file.write(json_bytes(row))
            try:
                result = await measure(incident, method, execute=execute)
                row.update(result)
                rounds = row["model_rounds"]
                cap = row["limits"]
                repairs = row.get("report_repairs", 0)
                retries = row.get("model_retries", 0)
                if (row["tool_attempts"] > cap["tool_attempts"] or rounds > cap["model_rounds"]
                        or not 0 <= retries <= cap.get("model_retries", 0)
                        or not 0 <= repairs <= cap.get("report_repairs", 0)
                        or not repairs <= row["model_calls"] - rounds - retries - repairs <= cap["report_calls"]):
                    row.update(status="failed", stop_reason="budget_violation")
            except Exception as exc:
                row.update(status="failed", stop_reason="measurement_error",
                           error_class=type(exc).__name__)
            row["finished_at"] = now_utc().isoformat()
            write_atomic(path, json_bytes(row))
            print(path.name, row["status"], row.get("stop_reason"), flush=True)
            if issue := row.get("validation_issue"):
                print("草稿校验失败", issue["code"], issue["path"], issue["evidence_ids"], flush=True)
            failed |= row["status"] != "completed"
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--repeats", type=int, choices=(1, 3), default=1)
    parser.add_argument("--offset", type=int, choices=(0, 1, 2), default=0)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rule-only", action="store_true")
    mode.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    folder = args.folder.resolve()
    incident = read_window(folder)
    return asyncio.run(batch(folder, incident, repeats=args.repeats, offset=args.offset,
                             rule_only=args.rule_only, start=args.rule_only or args.execute))


if __name__ == "__main__":
    raise SystemExit(main())
