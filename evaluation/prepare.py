"""准备一个真实实验窗口。默认只检查配置。"""

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from agent.config import PROJECT_ROOT
from agent.mcp_client import call_evidence, open_mcp_client
from agent.recovery.execution import PrimaryLab
from agent.schemas import IncidentCreate, now_utc
from agent.scripts.fault_acceptance import SCENARIOS, run_lab, run_load
from agent.storage import EvidenceStore, json_bytes, write_atomic
from app.models import FaultSettings
from app.scripts.lab import PROJECT, compose


CASES = Path(__file__).with_name("cases.json")
OUTPUT = PROJECT_ROOT / "artifacts" / "evaluation"
SYMPTOM = "请检查这个时间窗内的订单交易情况。"


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(pattern=r"^c[0-9]{2,4}$")
    split: Literal["dev", "holdout", "control"]
    action: Literal["delay", "stop-payment", "pool", "normal", "replay"]
    seconds: int | None = None
    count: int | None = Field(default=None, ge=1, le=1000)
    concurrency: int | None = Field(default=None, ge=1, le=20)
    fixture: Literal["order_504_only"] | None = None

    @model_validator(mode="after")
    def check(self):
        control = self.action in {"normal", "replay"}
        if control != (self.split == "control"):
            raise ValueError("对照样本必须单列")
        if self.action == "replay":
            if not self.fixture or any(x is not None for x in (self.count, self.concurrency, self.seconds)):
                raise ValueError("回放只能指定 fixture")
            return self
        if self.fixture or not self.count or not self.concurrency or self.concurrency > self.count:
            raise ValueError("负载配置无效")
        limit = {"delay": 10, "pool": 5}.get(self.action)
        if limit is None:
            if self.seconds is not None:
                raise ValueError("此动作不接受秒数")
        elif self.seconds is None or not 1 <= self.seconds <= limit:
            raise ValueError("故障时长越界")
        return self


def load_cases():
    rows = TypeAdapter(list[Case]).validate_json(CASES.read_bytes())
    cases = {row.id: row for row in rows}
    if not cases or len(cases) != len(rows):
        raise ValueError("案例为空或编号重复")
    return cases


def healthy(target):
    if asyncio.run(target.read_faults()) != FaultSettings():
        raise RuntimeError("发现非默认故障开关，停止实验")


def load(audit, phase, count, concurrency, interval=0.1):
    summary = run_load(count, concurrency, interval)
    audit[phase] = summary
    rows = json.loads(Path(summary["report"]).read_bytes())["requests"]
    summary["request_ids"] = [r["request_id"] for r in rows]
    if len(rows) != count or len(set(summary["request_ids"])) != count:
        raise RuntimeError("负载报告数量或请求编号异常")
    return rows


def paid(row):
    return row["status_code"] == 201 and row["body"].get("status") == "PAID"


def matches(case, row):
    if case.action == "normal":
        return paid(row)
    error = (row.get("body") or {}).get("error") or {}
    return error.get("code") == SCENARIOS[case.action].expected_order_error


async def verify_logs(incident, folder, event, ids):
    # 仅操作端验收。查询只按事件与窗口过滤，请求编号留在本地做交集。
    store = EvidenceStore(root=folder / "verification")
    async with open_mcp_client(incident, store) as client:
        async def query(service, name):
            record = await call_evidence(
                client, "query_logs", {"service_name": service, "event": name},
                incident=incident, store=store,
            )
            return record.observations["logs"]

        logs = await query("order", event)
        found = {r.get("request_id") for r in logs if r.get("event") == event} & ids
        if event == "order_completed":
            payments = await query("payment", "payment_completed")
            found &= {r.get("request_id") for r in payments if r.get("payment_status") == "SUCCEEDED"}
        return sorted(found)


def experiment(case, folder, audit):
    for service, port in (("order", 8001), ("payment", 8002)):
        address = compose("port", service, str(port), capture=True).stdout.strip()
        if address != f"127.0.0.1:{port}":
            raise RuntimeError("主栈端口不匹配")
    target = PrimaryLab.from_compose()
    audit["project"] = PROJECT
    audit["started_at"] = now_utc().isoformat()
    audit["payment_timeout_seconds"] = target.timeout_seconds
    healthy(target)
    if not all(map(paid, load(audit, "baseline", 6, 2))):
        raise RuntimeError("基线订单异常")
    time.sleep(30)
    healthy(target)
    normal = case.action == "normal"
    audit["cleanup"] = "not_needed"
    attempted = False
    start = now_utc()
    try:
        time.sleep(4)
        if not normal:
            args = [case.action]
            if case.seconds is not None:
                args.extend(["--seconds", str(case.seconds)])
            audit["cleanup"] = "pending"
            attempted = True
            run_lab(*args)
        interval = 0 if case.action == "pool" else 0.1
        rows = load(audit, "sample", case.count, case.concurrency, interval)
        time.sleep(10)
        end = now_utc()
        audit["window"] = {"start": start.isoformat(), "end": end.isoformat()}
    except BaseException as exc:
        audit["experiment_error"] = type(exc).__name__
        raise
    finally:
        if attempted:
            try:
                run_lab("recover")
                healthy(target)
                audit["cleanup"] = "ok"
            except BaseException as exc:
                audit["cleanup"] = "failed"
                audit["cleanup_error"] = type(exc).__name__
                raise

    audit["recovery_ok"] = all(map(paid, load(audit, "recovery", 3, 1)))
    if not audit["recovery_ok"]:
        raise RuntimeError("复核订单异常，停止后续实验")
    ids = {r["request_id"] for r in rows if matches(case, r)}
    audit["matched_ids"] = sorted(ids)
    audit["matched_count"] = len(ids)
    if any(r["status_code"] == 0 for r in rows):
        return "load_failed"
    if not ids or (normal and len(ids) != case.count):
        return "control_failed" if normal else "not_reproduced"
    if any(not matches(case, r) and not paid(r) for r in rows):
        return "mixed_errors"

    incident = IncidentCreate(service_name="order", start=start, end=end, symptom=SYMPTOM)
    event = "order_completed" if normal else SCENARIOS[case.action].expected_order_error.lower()
    try:
        audit["telemetry_ids"] = asyncio.run(verify_logs(incident, folder, event, ids))
    except Exception as exc:
        audit["telemetry_error"] = type(exc).__name__
        return "telemetry_failed"
    if not audit["telemetry_ids"]:
        return "telemetry_missing"
    write_atomic(folder / "incident.json", json_bytes(incident.model_dump(mode="json")))
    return "ready"


def prepare(case):
    if case.action == "replay":
        raise ValueError("受控回放禁止接入真实实验栈")
    batch = now_utc().strftime("%Y%m%dT%H%M%SZ") + "_" + uuid4().hex[:8]
    folder = OUTPUT / batch / case.id
    folder.mkdir(parents=True, exist_ok=False)
    print("实验目录", folder, flush=True)
    audit = {"case": case.model_dump(), "batch": batch, "status": "started"}
    path = folder / "operator.json"
    write_atomic(path, json_bytes(audit))
    try:
        audit["status"] = experiment(case, folder, audit)
    except BaseException as exc:
        audit["status"] = "cleanup_failed" if audit.get("cleanup") == "failed" else "failed"
        audit["error"] = type(exc).__name__
        raise
    finally:
        audit["finished_at"] = now_utc().isoformat()
        write_atomic(path, json_bytes(audit))
    print(audit["status"])
    return 0 if audit["status"] == "ready" else 1


def main():
    cases = load_cases()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=cases)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--holdout", action="store_true")
    args = parser.parse_args()
    case = cases[args.case]
    if not args.execute:
        print("配置检查通过", case.id, case.split, "未访问实验栈")
        return 0
    if case.split == "holdout" and not args.holdout:
        parser.error("正式保留集需额外指定 --holdout")
    if case.action == "replay":
        parser.error("回放案例不能执行真实实验")
    return prepare(case)


if __name__ == "__main__":
    raise SystemExit(main())