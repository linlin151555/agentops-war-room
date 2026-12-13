"""在独立 Compose 验证环境中复现并恢复 Payment 延迟。"""

import asyncio
import json
import os
import sys
import time

import httpx

from app.common import utc_now
from app.models import FaultSettings
from app.scripts.load import run as fixed_load


VERIFY_ENVIRONMENT = "agentops-week06-verify"

ORDER_URL = "http://order:8001"
PAYMENT_URL = "http://payment:8002"

ORDER_TIMEOUT_SECONDS = 3.0

LOAD_COUNT = 6
LOAD_CONCURRENCY = 2
LOAD_INTERVAL = 0.1


class VerificationFailed(RuntimeError):
    """验证结果未达到预期。"""


def read_faults(client: httpx.Client) -> FaultSettings:
    response = client.get("/lab/faults")
    response.raise_for_status()

    return FaultSettings.model_validate(response.json())


def write_faults(
    client: httpx.Client,
    settings: FaultSettings,
) -> FaultSettings:
    response = client.put(
        "/lab/faults",
        json=settings.model_dump(mode="json"),
    )
    response.raise_for_status()

    actual = read_faults(client)

    if actual != settings:
        raise VerificationFailed("fault_settings_mismatch")

    return actual


def run_load() -> dict:
    report = asyncio.run(
        fixed_load(
            ORDER_URL,
            count=LOAD_COUNT,
            concurrency=LOAD_CONCURRENCY,
            interval=LOAD_INTERVAL,
        )
    )

    rows = report["requests"]

    paid_count = sum(
        row["status_code"] == 201
        and row.get("body", {}).get("status") == "PAID"
        for row in rows
    )

    timeout_count = sum(
        row["status_code"] == 504
        and row.get("body", {}).get("error", {}).get("code")
        == "PAYMENT_TIMEOUT"
        for row in rows
    )

    server_errors = sum(
        500 <= row["status_code"] < 600
        for row in rows
    )

    return {
        "run_id": report["run_id"],
        "count": report["count"],
        "concurrency": report["concurrency"],
        "interval_seconds": report["interval_seconds"],
        "status_counts": report["status_counts"],
        "paid_count": paid_count,
        "timeout_count": timeout_count,
        "error_5xx_ratio": server_errors / len(rows),
        "max_duration_ms": max(
            row["duration_ms"] for row in rows
        ),
        "requests": rows,
    }


def check_plan(data: dict):
    if os.environ["VERIFY_ENVIRONMENT"] != VERIFY_ENVIRONMENT:
        raise VerificationFailed("unexpected_environment")

    if (
        data["action"] != "restore_payment_baseline"
        or data["target"] != "payment"
        or data["baseline_id"] != "payment_baseline_v1"
    ):
        raise VerificationFailed("unsupported_verification_action")

    before = FaultSettings.model_validate(data["expected_before"])
    after = FaultSettings.model_validate(data["desired_after"])

    if before.decline_payments or before.db_hold_seconds != 0:
        raise VerificationFailed("unexpected_fault_configuration")

    if before.delay_seconds < ORDER_TIMEOUT_SECONDS:
        raise VerificationFailed("delay_too_small")

    if after != FaultSettings():
        raise VerificationFailed("unexpected_baseline")

    return before, after


def check_ready():
    for url in (ORDER_URL, PAYMENT_URL):
        response = httpx.get(
            url + "/ready",
            timeout=3,
            trust_env=False,
        )
        response.raise_for_status()

        if response.json()["status"] != "ready":
            raise VerificationFailed("service_not_ready")


def verify(data: dict, result: dict):
    before, after = check_plan(data)

    result["stage"] = "readiness"
    check_ready()

    headers = {
        "X-Lab-Token": os.environ["VERIFY_LAB_TOKEN"],
    }

    with httpx.Client(
        base_url=PAYMENT_URL,
        headers=headers,
        timeout=5,
        trust_env=False,
    ) as client:
        result["stage"] = "baseline"

        initial = read_faults(client)

        result["states"]["initial"] = initial.model_dump(mode="json")

        if initial != after:
            raise VerificationFailed("sandbox_not_at_baseline")

        baseline = run_load()
        result["loads"]["baseline"] = baseline

        if baseline["paid_count"] != LOAD_COUNT:
            raise VerificationFailed("baseline_failed")

        try:
            result["stage"] = "inject_fault"

            injected = write_faults(client, before)

            result["states"]["injected"] = injected.model_dump(
                mode="json"
            )

            result["stage"] = "reproduce"

            fault = run_load()
            result["loads"]["fault"] = fault

            if fault["timeout_count"] != LOAD_COUNT:
                raise VerificationFailed("fault_not_reproduced")

            # 等待最后一批超时请求在 Payment 端结束。
            time.sleep(before.delay_seconds)

            result["stage"] = "apply_plan"

            restored = write_faults(client, after)

            result["states"]["restored"] = restored.model_dump(
                mode="json"
            )

            result["stage"] = "recovery"

            recovery = run_load()
            result["loads"]["recovery"] = recovery

            if recovery["paid_count"] != LOAD_COUNT:
                raise VerificationFailed("recovery_load_failed")

            final = read_faults(client)

            result["states"]["final"] = final.model_dump(
                mode="json"
            )

            if final != after:
                raise VerificationFailed("final_state_mismatch")

        finally:
            # 无论验证是否通过，都尽量让验证实例回到健康基线。
            actual = read_faults(client)

            if actual != after:
                actual = write_faults(client, after)

            result["states"]["cleanup"] = actual.model_dump(
                mode="json"
            )

    result["stage"] = "completed"
    result["passed"] = True


def main():
    result = {
        "environment": VERIFY_ENVIRONMENT,
        "started_at": utc_now(),
        "passed": False,
        "stage": "input",
        "reason": None,
        "states": {},
        "loads": {},
    }

    try:
        data = json.load(sys.stdin)

        verify(data, result)

    except VerificationFailed as exc:
        result["reason"] = str(exc)

    except httpx.HTTPError as exc:
        result["reason"] = type(exc).__name__

    except (ValueError, KeyError, TypeError) as exc:
        result["reason"] = type(exc).__name__

    result["finished_at"] = utc_now()

    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()