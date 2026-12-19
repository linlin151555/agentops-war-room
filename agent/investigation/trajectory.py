"""把一次调查的事件追加到同一个 JSON Lines 文件。"""

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from time import perf_counter
from uuid import uuid4

from anyio import current_effective_deadline, current_time
from openai import APIConnectionError, InternalServerError

from agent.config import MODEL_NAME, MODEL_TIMEOUT_SECONDS
from agent.investigation.budget import DEADLINE_SECONDS, MAX_REPORT_REPAIRS, retry_budget
from agent.investigation.model import reasoning_options, report_options
from agent.schemas import now_utc
from agent.investigation.state import InvestigationProgress
from agent.storage import EvidenceStore


_write_lock = Lock()


def append_event(store: EvidenceStore, event: dict) -> None:
    line = json.dumps(event, ensure_ascii=False) + "\n"
    with _write_lock, (store.folder / "events.jsonl").open("a", encoding="utf-8") as file:
        file.write(line)


def read_events(folder: Path) -> list[dict]:
    """按归档顺序读取已经完整写入的调查事件。"""
    path = folder / "events.jsonl"

    if not path.exists():
        return []

    events = []

    with path.open("rb") as file:
        for line in file:
            if not line.endswith(b"\n"):
                break

            events.append(json.loads(line))

    return events


class InvestigationTrace:
    def __init__(self, store: EvidenceStore, workflow: str, transport: str):
        self.store = store
        self.workflow = workflow
        self.transport = transport
        self.progress = InvestigationProgress()
        self.deadline = perf_counter() + DEADLINE_SECONDS
        self.retry_limit = retry_budget(workflow)
        self.model_retries = 0
        self.report_repairs = 0
        self.finished = False
        self.active_calls: dict[str, tuple[str, float, dict]] = {}

    def emit(self, event: str, **fields) -> None:
        if self.finished:
            return
        append_event(self.store, {
            "timestamp": now_utc().isoformat(),
            "investigation_id": self.store.investigation_id,
            "workflow": self.workflow,
            "transport": self.transport,
            "event": event,
            **fields,
        })

    def start_call(self, kind: str, **fields) -> str | None:
        if self.finished:
            return None
        attempt_id = uuid4().hex
        self.emit(f"{kind}_started", attempt_id=attempt_id, **fields)
        self.active_calls[attempt_id] = (kind, perf_counter(), fields)
        return attempt_id

    def finish_call(self, attempt_id: str | None, **result) -> None:
        if attempt_id is None:
            return
        active = self.active_calls.pop(attempt_id, None)
        if active is None:
            return
        kind, started, fields = active
        if kind == "model":
            result = {"input_tokens": None, "output_tokens": None, **result}
        self.emit(
            f"{kind}_result", attempt_id=attempt_id,
            elapsed_ms=round((perf_counter() - started) * 1000, 3),
            **fields, **result,
        )

    def finish(self, status: str, reason: str) -> None:
        if self.finished:
            return
        for attempt_id in tuple(self.active_calls):
            self.finish_call(attempt_id, status="interrupted", error_code=reason)
        self.emit(
            "investigation_finished", status=status, stop_reason=reason,
            model_rounds=self.progress.model_rounds, model_calls=self.progress.model_calls,
            tool_attempts=self.progress.tool_attempts, model_retries=self.model_retries,
            report_repairs=self.report_repairs,
        )
        self.finished = True


def model_input_bytes(messages):
    """计算消息正文和已生成的工具调用参数，不含协议封装与工具定义。"""
    size = 0
    for message in messages:
        content = message.content
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False, default=str)
        size += len(content.encode("utf8"))
        calls = getattr(message, "tool_calls", None)
        if calls:
            size += len(json.dumps(calls, ensure_ascii=False, default=str).encode("utf8"))
    return size


def error_causes(exc):
    """只记异常类型，避免把请求正文和认证信息写入轨迹。"""
    causes = []
    cause = exc.__cause__ or exc.__context__
    while cause is not None and len(causes) < 6:
        causes.append(type(cause).__name__)
        cause = cause.__cause__ or cause.__context__
    return causes


@contextmanager
def trace_call(trace: InvestigationTrace | None, kind: str, **fields):
    if trace is None:
        yield {}
        return

    attempt_id = trace.start_call(kind, **fields)
    result = {"status": "ok"}
    try:
        yield result
    except asyncio.CancelledError:
        result.update(status="cancelled")
        raise
    except Exception as exc:
        result.update(status="error", error_code=type(exc).__name__)
        if kind == "model":
            result["causes"] = error_causes(exc)
        raise
    finally:
        trace.finish_call(attempt_id, **result)


def reserve_retry(trace: InvestigationTrace, role: str, exc: Exception) -> float:
    """同一事件循环内检查并领取唯一一次重试，中间不让出执行权。"""
    remaining = min(trace.deadline - perf_counter(), current_effective_deadline() - current_time())
    # 留出收尾时间。采证失败还要为工具和最终报告留时间。
    reserve = 5 if role == "report" else 10 + MODEL_TIMEOUT_SECONDS
    timeout = min(MODEL_TIMEOUT_SECONDS, remaining - reserve)
    if trace.model_retries >= trace.retry_limit:
        reason = "retry_exhausted"
    elif timeout < 10:
        reason = "insufficient_time"
    else:
        reason = "retry"
        trace.model_retries += 1
    trace.emit("model_retry_decision", role=role, error_code=type(exc).__name__,
               reason=reason, remaining_seconds=round(max(0, remaining), 3),
               retry_timeout_seconds=timeout if reason == "retry" else 0)
    return timeout if reason == "retry" else 0


def reserve_report_repair(trace: InvestigationTrace, issue: dict) -> tuple[float, str]:
    remaining = min(trace.deadline - perf_counter(), current_effective_deadline() - current_time())
    timeout = min(MODEL_TIMEOUT_SECONDS, remaining - 5)
    if trace.report_repairs >= MAX_REPORT_REPAIRS:
        reason = "budget_exhausted"
    elif timeout < min(10, MODEL_TIMEOUT_SECONDS):
        reason = "insufficient_time"
    else:
        reason = "repair"
        trace.report_repairs += 1
    trace.emit("report_repair_decision", reason=reason, error_code=issue["code"],
               path=issue["path"], remaining_seconds=round(max(0, remaining), 3))
    return (timeout if reason == "repair" else 0), reason


async def invoke_model(
    model, messages, *, trace: InvestigationTrace | None = None,
    progress: InvestigationProgress | None = None, role: str, repair_timeout: float | None = None, **fields,
):
    if trace is not None:
        progress = trace.progress
    if progress is not None and role != "report":
        progress.model_rounds += 1

    options = report_options() if role == "report" else reasoning_options(role)
    size = model_input_bytes(messages)

    async def attempt(timeout, retry):
        if progress is not None:
            progress.model_calls += 1
        with trace_call(trace, "model", role=role, model_name=MODEL_NAME, **options,
                        input_bytes=size, timeout_seconds=timeout, retry=retry, **fields) as event:
            async with asyncio.timeout(timeout if retry or repair_timeout is not None else None):
                reply = await model.ainvoke(messages, **options)
            usage = getattr(reply, "usage_metadata", None) or {}
            metadata = getattr(reply, "response_metadata", None) or {}
            event.update(input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"),
                         reasoning_tokens=(usage.get("output_token_details") or {}).get("reasoning"),
                         finish_reason=metadata.get("finish_reason"))
            return reply

    if repair_timeout is not None:
        return await attempt(repair_timeout, False)
    try:
        return await attempt(MODEL_TIMEOUT_SECONDS, False)
    except (TimeoutError, ConnectionError, APIConnectionError, InternalServerError) as exc:
        if trace is None or not trace.retry_limit:
            raise
        timeout = reserve_retry(trace, role, exc)
        if not timeout:
            raise
    return await attempt(timeout, True)
