"""复用格式对照中的被拒草稿。默认只在本地复核，--execute 每份最多请求一次修正。"""

import argparse
import asyncio
import json
import re
from pathlib import Path
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage

from agent.investigation.model import build_model
from agent.investigation.projection import model_json
from agent.investigation.prompts import REPORT_SYSTEM_PROMPT
from agent.investigation.report_repair import repair_once
from agent.investigation.reporting import draft_error, save_report, validate_draft
from agent.investigation.trajectory import InvestigationTrace, read_events
from agent.scripts.replay_report import prepare_replay
from agent.storage import ROOT, EvidenceStore, json_bytes, write_atomic


def read(path):
    return json.loads(path.read_bytes())


async def run_case(path: Path, output: Path, model):
    folder = path.parent
    key = folder.name
    source = EvidenceStore(ROOT, investigation_id=key)
    rejected = read(path)
    _, store, incident, evidence, context, aliases = prepare_replay(source, output)
    if (rejected["investigation_id"] != key or rejected["evidence_map"] != aliases
            or context != read(folder / "context.json")
            or read(store.index_path) != read(folder / "evidence.json")):
        raise ValueError(f"{key} 历史草稿与当前证据不一致")
    state = {
        "incident": incident, "evidence": evidence,
        "tool_errors": context["tool_errors"], "model_rounds": 0, "tool_attempts": 0,
        "report_draft": rejected["draft_text"], "evidence_map": aliases,
    }
    try:
        validate_draft(store, state)
    except ValueError as exc:
        issue, _ = draft_error(exc)
        if issue != rejected["validation_issue"]:
            raise ValueError(f"{key} 校验错误与归档不一致") from exc
    else:
        raise ValueError(f"{key} 未复现历史校验错误")
    print("首稿复核", key, issue["code"], issue["path"], flush=True)
    if model is None:
        return
    trace = InvestigationTrace(store, "replay", "offline")
    messages = [SystemMessage(content=REPORT_SYSTEM_PROMPT), HumanMessage(content=model_json(context))]
    state.update(await repair_once(model, messages, state, trace))
    report = save_report(store, state, model_calls=trace.progress.model_calls)
    events = read_events(store.folder)
    call = next((e for e in events if e["event"] == "model_result"), {})
    result = {
        "before": issue, "after": report.get("validation_issue"),
        "repair": report.get("report_repair"), "status": report["report_status"],
        "conclusion": report["conclusion"], "model_calls": trace.progress.model_calls,
        "elapsed_ms": call.get("elapsed_ms"), "input_tokens": call.get("input_tokens"),
        "output_tokens": call.get("output_tokens"),
    }
    write_atomic(store.folder / "result.json", json_bytes(result))
    print("修正结果", result, flush=True)
    return result


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batches", nargs="+", help="历史格式对照批次编号")
    parser.add_argument("--execute", action="store_true", help="调用真实报告模型修正原稿")
    args = parser.parse_args()
    base = ROOT.parent / "repair"
    output = base / "report-repair" / uuid4().hex
    paths = []
    for batch in dict.fromkeys(args.batches):
        if not re.fullmatch(r"[0-9a-f]{32}", batch):
            parser.error("格式对照批次编号无效")
        files = sorted((base / "10" / batch).glob("*/inv_*/rejected_draft.json"))
        if not files:
            parser.error(f"{batch} 未找到被拒草稿")
        paths.extend(files)
    model = build_model() if args.execute else None
    results = {}
    for path in paths:
        relative = path.parent.relative_to(base / "10")
        result = await run_case(path, output / relative.parent, model)
        if result:
            results[relative.as_posix()] = result
            write_atomic(output / "comparison.json", json_bytes(results))
    if results:
        print("报告修正对照", output / "comparison.json")
        if any(item["status"] != "validated" for item in results.values()):
            raise SystemExit(1)
    else:
        print("预览完成，未调用模型，待修正草稿数", len(paths))


if __name__ == "__main__":
    asyncio.run(main())
