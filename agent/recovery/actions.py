"""恢复动作的请求模型、策略校验和方案生成。"""

import json
from hashlib import sha256
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from agent.investigation.reporting import verified_raw_ref
from agent.schemas import Evidence
from agent.storage import EvidenceStore, json_bytes
from app.models import FaultSettings
from app.observability.queries import log_rows


PAYMENT_BASELINE_ID = "payment_baseline_v1"
TARGET_ENVIRONMENT = "lab-primary"

EvidenceId = Annotated[
    str,
    StringConstraints(pattern=r"^ev_[0-9a-f]{24}$"),
]


class ActionRejected(ValueError):
    """动作请求未通过恢复策略校验。"""


class ActionRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        str_strip_whitespace=True,
    )

    action: str = Field(min_length=1, max_length=64)
    target: Literal["payment"]
    baseline_id: Literal["payment_baseline_v1"]
    reason: str = Field(min_length=1, max_length=500)
    evidence_ids: list[EvidenceId] = Field(
        min_length=1,
        max_length=16,
    )


class ActionPlan(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
    )

    action_id: str
    remediation_id: str
    investigation_id: str

    action: Literal["restore_payment_baseline"]
    target: Literal["payment"]
    target_environment: Literal["lab-primary"]
    baseline_id: Literal["payment_baseline_v1"]

    expected_before: FaultSettings
    desired_after: FaultSettings

    reason: str
    evidence_ids: list[EvidenceId]
    matched_request_id: str

    plan_digest: str


def load_verified_evidence(
    store: EvidenceStore,
    evidence_ids: list[str],
) -> list[Evidence]:
    index = json.loads(store.index_path.read_bytes())

    records = []

    for evidence_id in evidence_ids:
        if evidence_id not in index:
            raise ActionRejected("evidence_not_in_investigation")

        record = Evidence.model_validate(index[evidence_id])

        try:
            verified_raw_ref(store, evidence_id, record)
        except (ValueError, OSError) as exc:
            raise ActionRejected("evidence_integrity_failed") from exc

        if record.quality != "observed":
            raise ActionRejected("evidence_not_observed")

        records.append(record)

    windows = {
        (record.start, record.end)
        for record in records
    }

    if len(windows) != 1:
        raise ActionRejected("evidence_window_mismatch")

    return records


def find_payment_timeout(
    store: EvidenceStore,
    records: list[Evidence],
    timeout_seconds: float,
) -> str:
    timeout_requests = set()
    slow_payment_requests = set()

    for record in records:
        if record.source != "loki" or record.kind != "logs":
            continue

        payload = json.loads(
            (store.folder / record.raw_ref).read_bytes()
        )

        for row in log_rows(payload):
            request_id = row.get("request_id")

            if not isinstance(request_id, str) or not request_id:
                continue

            if (
                "order" in record.service_names
                and row.get("service_name") == "order"
                and row.get("event") == "payment_timeout"
            ):
                timeout_requests.add(request_id)

            duration_ms = row.get("duration_ms")

            if (
                "payment" in record.service_names
                and row.get("service_name") == "payment"
                and row.get("event") == "request_completed"
                and row.get("method") == "POST"
                and row.get("path") == "/payments"
                and isinstance(duration_ms, (int, float))
                and duration_ms >= timeout_seconds * 1000
            ):
                slow_payment_requests.add(request_id)

    matched = timeout_requests & slow_payment_requests

    if not matched:
        raise ActionRejected("insufficient_payment_timeout_evidence")

    return sorted(matched)[0]


def prepare_payment_baseline(
    request: ActionRequest,
    *,
    remediation_id: str,
    store: EvidenceStore,
    current: FaultSettings,
    timeout_seconds: float,
) -> ActionPlan:
    records = load_verified_evidence(
        store,
        request.evidence_ids,
    )

    matched_request_id = find_payment_timeout(
        store,
        records,
        timeout_seconds,
    )

    if current.decline_payments or current.db_hold_seconds != 0:
        raise ActionRejected("payment_state_conflict")

    if current.delay_seconds == 0:
        raise ActionRejected("payment_already_at_baseline")

    if current.delay_seconds < timeout_seconds:
        raise ActionRejected("payment_delay_below_timeout")

    baseline = FaultSettings(
        delay_seconds=0,
        decline_payments=False,
        db_hold_seconds=0,
    )

    content = {
        "remediation_id": remediation_id,
        "investigation_id": store.investigation_id,
        "action": request.action,
        "target": request.target,
        "target_environment": TARGET_ENVIRONMENT,
        "baseline_id": PAYMENT_BASELINE_ID,
        "expected_before": current.model_dump(mode="json"),
        "desired_after": baseline.model_dump(mode="json"),
        "reason": request.reason,
        "evidence_ids": sorted(set(request.evidence_ids)),
        "matched_request_id": matched_request_id,
    }

    digest = sha256(json_bytes(content)).hexdigest()

    return ActionPlan(
        action_id="act_" + uuid4().hex,
        plan_digest=digest,
        **content,
    )


ACTION_REGISTRY = {
    "restore_payment_baseline": prepare_payment_baseline,
}


def prepare_action(
    payload: dict,
    *,
    remediation_id: str,
    store: EvidenceStore,
    current: FaultSettings,
    timeout_seconds: float,
) -> ActionPlan:
    request = ActionRequest.model_validate(payload)

    handler = ACTION_REGISTRY.get(request.action)

    if handler is None:
        raise ActionRejected("unknown_action")

    return handler(
        request,
        remediation_id=remediation_id,
        store=store,
        current=current,
        timeout_seconds=timeout_seconds,
    )