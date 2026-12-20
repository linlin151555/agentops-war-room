"""Replay v1.2.0 captures only. No network model unless --llm is explicit."""
import argparse
import asyncio
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
import json
import re

from langchain_core.messages import HumanMessage, SystemMessage

from agent.config import MODEL_API_KEY, MODEL_NAME, MODEL_PROVIDER
from agent.investigation.model import build_model
from agent.investigation.projection import model_evidence, model_json
from agent.investigation.prompts import REPORT_SYSTEM_PROMPT
from agent.investigation.reporting import effective_records, number_report_evidence
from agent.investigation.request_facts import request_facts
from agent.investigation.trajectory import invoke_model
from agent.investigation.workflow import complete_investigation
from agent.mcp_client import use_backend
from agent.schemas import IncidentCreate
from agent.scripts.compare_workflows import measure
from agent.storage import json_bytes, write_atomic
from evaluation.baseline import run_rule
from evaluation.evaluate import BUDGET, execute
from evaluation.replay import ReplayBackend
from evaluation.v120.capture import CASES, ROOT, SYMPTOM, require

EXTRA = ("logs_missing", "trace_missing", "metrics_empty", "tail", "mismatch")
METHODS = ("fixed", "single", "multi")


class Backend(ReplayBackend):
    def check(self, tool, start=None, end=None):
        if start is not None:
            require((start, end) == (self.incident.start, self.incident.end), "Wrong window")

    def __init__(self, data, store):
        super().__init__(data, store)
        self.incident = IncidentCreate.model_validate(data["incident"])

    def query_metrics(self, service, start, end, metric):
        self.check("query_metrics", start, end)
        samples = self.data["up"][service] if metric == "up" else []
        result = [{"metric": {"service_name": service}, "values": samples}] if samples else []
        return {"status": "success", "data": {"resultType": "matrix", "result": result}}

    def search_traces(self, service, start, end):
        self.check("search_traces", start, end)
        results = []
        for tid, groups in self.data["traces"].items():
            services = {g["resource"]["attributes"][0]["value"]["stringValue"] for g in groups}
            if service in services:
                root = "order" if "order" in services else "payment"
                results.append(dict(traceID=tid, rootServiceName=root, rootTraceName=f"POST /{root}s"))
        return {"traces": results}

    def get_trace(self, trace_id):
        if trace_id not in self.data["traces"]:
            return {"resourceSpans": []}
        return {"resourceSpans": self.data["traces"][trace_id]}


def perturb(snapshot, variant):
    data = deepcopy(snapshot)
    if variant == "logs_missing":
        data["logs"]["payment"] = []
    elif variant == "trace_missing":
        data["traces"] = {}
    elif variant == "metrics_empty":
        data["up"] = {"payment": [], "order": []}
    elif variant == "mismatch":
        for _, row in data["logs"]["payment"]:
            row.update(request_id="other", trace_id="e"*32)
        tid, = data["traces"]
        groups = data["traces"][tid]
        data["traces"][tid] = []
        data["traces"]["e"*32] = []
        for group in groups:
            service = group["resource"]["attributes"][0]["value"]["stringValue"]
            if service == "payment":
                span = group["scopeSpans"][0]["spans"][0]
                span["traceId"] = "e"*32
                if span["kind"] == "SPAN_KIND_SERVER":
                    span.pop("parentSpanId", None)
                data["traces"]["e"*32].append(group)
            else:
                data["traces"][tid].append(group)
    elif variant == "tail":
        logs = data["logs"]["order"]
        ts, first = logs[0]
        logs[:0] = [[ts, dict(event="request_completed", status_code=201,
                              request_id=f"ok-{i}", timestamp=first["timestamp"])] for i in range(15)]
    else:
        raise ValueError(variant)
    return data


def fingerprint(records):
    return sha256(json_bytes([model_evidence(r) for r in records])).hexdigest()


async def investigate(data, method, expected=None):
    incident = IncidentCreate.model_validate(data["incident"])
    require(incident.service_name == "order" and incident.symptom == SYMPTOM, "Invalid incident")
    metadata = {}

    async def dispatch(event, trace):
        if method not in ("rule", "fixed"):
            return await execute(event, trace)
        state = await run_rule(event, trace, BUDGET.tools)
        records = effective_records(state["evidence"].values(), trace.store)
        metadata["projection"] = fingerprint(records)
        if method == "fixed":
            require(expected == metadata["projection"] and records and not state["tool_errors"],
                    "Rule evidence mismatch")
            context = dict(incident=event.model_dump(mode="json"),
                           evidence=[model_evidence(r) for r in records],
                           request_facts=request_facts(records), tool_errors=[])
            state["evidence_map"] = number_report_evidence(context)
            messages = [SystemMessage(content=REPORT_SYSTEM_PROMPT), HumanMessage(content=model_json(context))]
            trace.retry_limit = 0
            reply = await invoke_model(build_model(), messages, trace=trace, role="report", node="finish")
            state.update(report_draft=reply.text, model_calls=trace.progress.model_calls)
        return complete_investigation(trace.store, state, method)

    with use_backend(lambda store: nullcontext(Backend(data, store))):
        result = await measure(incident, method, execute=dispatch)
    return {**result, **metadata}


def inputs(folder):
    for code in CASES:
        for number in range(1, 4):
            name = f"{code}-{number}"
            data = json.loads((folder / name / "snapshot.json").read_bytes())
            # Exclude database readiness checks outside the HTTP request traces.
            linked = {r["trace_id"] for _, r in data["logs"]["order"] if r.get("trace_id")}
            data["traces"] = {tid: spans for tid, spans in data["traces"].items() if tid in linked}
            if name == "c09-1":
                base = data
            yield name, data
    for variant in EXTRA:
        yield variant, perturb(base, variant)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch")
    parser.add_argument("--case", choices=(*CASES, *EXTRA, *(
        f"{code}-{n}" for code in CASES for n in range(1, 4))))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--rule", action="store_true")
    group.add_argument("--llm", action="store_true")
    parser.add_argument("--repeats", type=int, choices=(1, 3), default=1)
    args = parser.parse_args()
    if args.llm and not (MODEL_API_KEY and MODEL_NAME and MODEL_PROVIDER):
        parser.error("Check AGENT_API_KEY, AGENT_MODEL and AGENT_MODEL_PROVIDER in .env.agent")
    if not re.fullmatch("[a-f0-9]{10}", args.batch):
        parser.error("Invalid v120 batch")
    folder = ROOT / args.batch
    jobs = list(inputs(folder))
    failed = False
    for index, (name, data) in enumerate(jobs):
        if args.case and args.case not in (name, name.split("-")[0]):
            continue
        digest = sha256(json_bytes(data)).hexdigest()
        root = folder / name
        rule = root / "rule.json"
        if not args.llm and not args.rule:
            print(name, digest[:12])
            continue
        root.mkdir(exist_ok=True)
        expected = None
        if args.llm:
            baseline = json.loads(rule.read_bytes())
            require(baseline["snapshot"] == digest and baseline["status"] == "completed"
                    and baseline["model_calls"] == 0 and not baseline["tool_errors"], "Invalid rule run")
            expected = baseline["projection"]
        for trial in range(args.repeats if args.llm else 1):
            pos = (index + trial) % len(METHODS)
            for method in (METHODS[pos:] + METHODS[:pos] if args.llm else ("rule",)):
                path = root / f"{trial+1:02d}-{method}.json" if args.llm else rule
                plan = dict(snapshot=digest, workflow=method, model=MODEL_NAME if args.llm else None,
                            provider=MODEL_PROVIDER if args.llm else None)
                if path.exists():
                    row = json.loads(path.read_bytes())
                    require(all(row.get(k) == v for k, v in plan.items()), "Existing plan differs")
                else:
                    with path.open("xb") as file:
                        file.write(json_bytes(dict(**plan, status="started")))
                    row = {**plan, **await investigate(data, method, expected)}
                    write_atomic(path, json_bytes(row))
                print(name, path.stem, row["status"], row.get("conclusion"), flush=True)
                failed |= row["status"] != "completed"
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
