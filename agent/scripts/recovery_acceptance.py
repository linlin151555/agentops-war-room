"""第 6 周本地实验验收。prepare 留下故障，审批必须单独提交。"""

import argparse
import asyncio
import json
import os
import re
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import httpx

from agent.recovery.execution import PrimaryLab
from agent.recovery.verification import VERIFY_COMPOSE, VERIFY_ENV_FILE, VERIFY_PROJECT
from agent.schemas import now_utc
from agent.storage import json_bytes, write_atomic
from app.models import FaultSettings
from app.scripts.lab import compose

OUTPUT = Path(__file__).resolve().parents[2] / "artifacts" / "evaluation" / "week06"
API = "http://127.0.0.1:8010"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def wait_task(client, rid):
    deadline = time.monotonic() + 420
    while time.monotonic() < deadline:
        task = (await client.get(f"/remediations/{rid}")).raise_for_status().json()
        if task["status"] not in {"queued", "running", "resuming"}:
            return task
        await asyncio.sleep(1)
    raise TimeoutError(f"{rid} 等待超时，请查询任务状态")


def binding(task):
    plan, verification = task["plan"], task["verification"]
    require(verification["passed"] is True and verification["verification_environment"] == VERIFY_PROJECT,
            "独立验证未通过")
    require(plan["target_environment"] == "lab-primary"
            and plan["action_id"] == verification["action_id"]
            and plan["plan_digest"] == verification["plan_digest"], "方案与验证不匹配")
    return dict(action_id=plan["action_id"], plan_digest=plan["plan_digest"],
                verification_id=verification["verification_id"])


async def prepare(client, target, audit):
    # 先验证 API 凭据，避免未授权时注入故障。
    probe = await client.get("/recovery/status")
    require(probe.status_code == 200 and probe.json().get("mode") == "lab-primary",
            "请检查 War Room API 的 lab-primary 模式与 Token")
    active = subprocess.run([
        "docker", "compose", "--env-file", str(VERIFY_ENV_FILE),
        "-p", VERIFY_PROJECT, "-f", str(VERIFY_COMPOSE),
        "ps", "--status", "running", "--services",
    ], check=True, capture_output=True, text=True, timeout=20)
    require({"order", "payment", "postgres"} <= set(active.stdout.split()), "验证环境尚未启动")
    require(await target.read_faults() == FaultSettings(), "目标实验环境不在健康基线")
    audit["baseline"] = await target.post_check()
    require(audit["baseline"]["passed"], "健康负载未通过")
    require(await target.read_faults() == FaultSettings(), "负载期间目标配置变化")
    start = now_utc()
    audit["fault_start"] = start.isoformat()
    print("即将向本地实验 Payment 注入 5 秒延迟。脚本退出后故障仍可能存在。", flush=True)
    async with target.client() as payment:
        response = await payment.put("/lab/faults", json=FaultSettings(delay_seconds=5).model_dump())
        response.raise_for_status()
    require(await target.read_faults() == FaultSettings(delay_seconds=5), "注入状态不符")
    fault = audit["fault"] = await target.post_check()
    require(len(fault["requests"]) == 6 and all(
        r["status_code"] == 504 and r.get("body", {}).get("error", {}).get("code") == "PAYMENT_TIMEOUT"
        for r in fault["requests"]), "故障未按预期复现")
    await asyncio.sleep(8)  # 等 Payment 完成迟到的请求，留出日志采集时间。
    incident = (await client.post("/incidents", json={
        "service_name": "order", "start": start.isoformat(), "end": now_utc().isoformat(),
        "symptom": "Order 创建订单出现 504 PAYMENT_TIMEOUT，请核对关联的 Payment 请求耗时。",
    })).raise_for_status().json()
    audit["incident"] = incident
    audit["request_key"] = str(uuid4())
    path = f"/incidents/{incident['incident_id']}/remediations"
    job = (await client.post(path, json={"request_key": audit["request_key"]})).raise_for_status().json()
    rid = audit["remediation_id"] = job["remediation_id"]
    print("恢复任务", rid, flush=True)
    task = audit["pending"] = await wait_task(client, rid)
    require(task["status"] == "waiting_approval" and task["execution"] is None,
            f"未进入待审批状态，当前为 {task['status']}")
    require(await target.read_faults() == FaultSettings(delay_seconds=5), "审批前目标发生变化")
    require(task["plan"]["matched_request_id"] in {r["request_id"] for r in fault["requests"]},
            "关联请求不属于本次故障负载")
    audit["binding"] = binding(task)
    print(json.dumps(task["pending_approval"], ensure_ascii=False, indent=2))


async def finish(client, target, audit, decision, digest):
    rid = audit["remediation_id"]
    expected = audit["binding"]
    require(digest == expected["plan_digest"], "请使用审核过的完整方案摘要")
    task = await wait_task(client, rid)
    require(binding(task) == expected, "任务内容已变化，停止提交")
    body = {**expected, "decision": decision}
    url = f"/remediations/{rid}/approval"
    approval = (await client.post(url, json=body)).raise_for_status().json()
    audit["approval"] = approval
    final = audit["final"] = await wait_task(client, rid)
    require(final["status"] == ("completed" if decision == "approve" else "rejected"),
            f"任务结束于 {final['status']}，原因 {final['stop_reason']}")
    retry = (await client.post(url, json=body)).raise_for_status().json()
    require(retry == approval, "重复审批记录不一致")
    actual = await target.read_faults()
    audit["actual"] = actual.model_dump()
    if decision == "approve":
        require(actual == FaultSettings() and final["execution"]["post_check"]["passed"] is True,
                "恢复后状态或复核不符合预期")
    else:
        require(actual == FaultSettings(delay_seconds=5) and final["execution"] is None,
                "拒绝后目标或执行记录异常")
    logs = compose("logs", "--no-color", "--no-log-prefix", "--since", audit["fault_start"],
                   "payment", capture=True).stdout
    events = [json.loads(line) for line in logs.splitlines()
              if line.startswith("{") and "payment_delay_restored" in line]
    audit["writes"] = [r for r in events if r.get("event") == "payment_delay_restored"]
    require(len(audit["writes"]) == int(decision == "approve"), "实验时间窗内的恢复写入次数异常")
    print(rid, final["status"], "Payment 恢复写入次数", len(audit["writes"]))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    start = modes.add_parser("prepare")
    start.add_argument("--inject-delay", action="store_true", required=True,
                       help="确认向独占的本地实验栈注入 5 秒延迟")
    for name in ("approve", "reject"):
        command = modes.add_parser(name)
        command.add_argument("remediation_id")
        command.add_argument("--digest", required=True)
    args = parser.parse_args()
    require(os.getenv("WAR_ROOM_MODE") == "lab-primary", "仅支持本地 lab-primary 模式")
    token = os.environ["WAR_ROOM_TOKEN"]
    target = PrimaryLab.from_compose()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    audit = {}
    if args.mode != "prepare":
        require(re.fullmatch(r"rem_[0-9a-f]{32}", args.remediation_id), "恢复任务编号不正确")
        audit = json.loads((OUTPUT / f"{args.remediation_id}.json").read_bytes())
        require(audit["remediation_id"] == args.remediation_id, "归档编号不一致")
    try:
        async with httpx.AsyncClient(base_url=API, timeout=20, trust_env=False,
                                     headers={"X-War-Room-Token": token}) as client:
            if args.mode == "prepare":
                await prepare(client, target, audit)
            else:
                await finish(client, target, audit, args.mode, args.digest)
        audit["outcome"] = "waiting_approval" if args.mode == "prepare" else "passed"
    except Exception as exc:
        audit["outcome"] = "failed"
        audit["error"] = type(exc).__name__
        raise
    finally:
        name = audit.get("remediation_id", "attempt_" + uuid4().hex)
        if args.mode != "prepare":
            name += f"_{args.mode}_{uuid4().hex[:8]}"
        path = OUTPUT / f"{name}.json"
        write_atomic(path, json_bytes(audit))
        print("验收记录", path)


if __name__ == "__main__":
    asyncio.run(main())
