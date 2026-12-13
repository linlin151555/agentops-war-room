"""调用独立 Compose 验证环境，验证恢复动作。"""

import json
import subprocess
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from agent.recovery.actions import ActionPlan
from agent.schemas import now_utc
from agent.storage import json_bytes


ROOT = Path(__file__).resolve().parents[2]

VERIFY_PROJECT = "agentops-week06-verify"
VERIFY_COMPOSE = ROOT / "compose.verify.yaml"
VERIFY_ENV_FILE = ROOT / "artifacts" / "recovery" / "verify.env"

VERIFY_TIMEOUT_SECONDS = 120

def calculate_plan_digest(plan: ActionPlan) -> str:
    content = plan.model_dump(
        mode="json",
        exclude={"action_id", "plan_digest"},
    )

    return sha256(json_bytes(content)).hexdigest()


def run_verifier(plan: ActionPlan) -> dict:
    payload = {
        "action": plan.action,
        "target": plan.target,
        "baseline_id": plan.baseline_id,
        "expected_before": plan.expected_before.model_dump(
            mode="json"
        ),
        "desired_after": plan.desired_after.model_dump(
            mode="json"
        ),
    }

    command = [
        "docker",
        "compose",
        "--env-file",
        str(VERIFY_ENV_FILE),
        "-p",
        VERIFY_PROJECT,
        "-f",
        str(VERIFY_COMPOSE),
        "run",
        "--rm",
        "-T",
        "--no-deps",
        "--name",
        "agentops-week06-verify-worker",
        "verifier",
    ]

    process = subprocess.run(
        command,
        input=json.dumps(payload),
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=VERIFY_TIMEOUT_SECONDS,
        check=True,
        creationflags=getattr(
            subprocess,
            "CREATE_NO_WINDOW",
            0,
        ),
    )

    result = json.loads(process.stdout)

    if result["environment"] != VERIFY_PROJECT:
        raise ValueError("unexpected_verification_environment")

    return result


def verify_action(plan: ActionPlan) -> dict:
    record = {
        "verification_id": "ver_" + uuid4().hex,
        "remediation_id": plan.remediation_id,
        "investigation_id": plan.investigation_id,
        "action_id": plan.action_id,
        "plan_digest": plan.plan_digest,
        "target": plan.target,
        "target_environment": plan.target_environment,
        "baseline_id": plan.baseline_id,
        "verification_environment": VERIFY_PROJECT,
        "started_at": now_utc().isoformat(),
        "passed": False,
        "reason": None,
        "result": {},
    }

    try:
        if calculate_plan_digest(plan) != plan.plan_digest:
            record["reason"] = "plan_digest_mismatch"

        else:
            result = run_verifier(plan)

            record["result"] = result
            record["passed"] = (
                result["passed"] is True
                and result["stage"] == "completed"
            )
            record["reason"] = result.get("reason")

            if not record["passed"] and not record["reason"]:
                record["reason"] = "verification_incomplete"

    except subprocess.TimeoutExpired:
        record["reason"] = "verification_timeout"

    except subprocess.CalledProcessError as exc:
        record["reason"] = f"verifier_exit_{exc.returncode}"

    except OSError as exc:
        record["reason"] = type(exc).__name__

    except (ValueError, KeyError, TypeError):
        record["reason"] = "invalid_verification_result"

    record["finished_at"] = now_utc().isoformat()

    return record