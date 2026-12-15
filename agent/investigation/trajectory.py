"""把一次调查的事件追加到同一个 JSON Lines 文件。"""

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from time import perf_counter
from uuid import uuid4

from agent.config import MODEL_NAME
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
            tool_attempts=self.progress.tool_attempts,
        )
        self.finished = True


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
        raise
    finally:
        trace.finish_call(attempt_id, **result)


async def invoke_model(
    model, messages, *, trace: InvestigationTrace | None = None,
    progress: InvestigationProgress | None = None, role: str, **fields,
):
    if trace is not None:
        progress = trace.progress
    if progress is not None:
        progress.model_calls += 1
        if role != "report":
            progress.model_rounds += 1

    with trace_call(trace, "model", role=role, model_name=MODEL_NAME, **fields) as event:
        reply = await model.ainvoke(messages)
        usage = getattr(reply, "usage_metadata", None) or {}
        event.update(input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
        return reply