"""复核历史被拒草稿或事实扩展版报告。默认离线，--execute 每份最多请求一次修正。"""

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
from agent.investigation.reporting import ReportDraft, draft_error, save_report, validate_draft
from agent.investigation.trajectory import InvestigationTrace, read_events
from agent.scripts.replay_report import prepare_replay
from agent.storage import ROOT, EvidenceStore, json_bytes, write_atomic


def read(path):
    return json.loads(path.read_bytes())


def archived_draft(report, aliases):
    """事实对照仅归档正式报告。保留原文及实际引用，恢复模型使用的短证据编号。"""
    if report["report_status"] != "validated" or report.get("request_correction"):
        raise ValueError("仅支持未被程序改写的有效报告")
    draft = ReportDraft.model_validate({k: report[k] for k in ReportDraft.model_fields})
    reverse = {key: alias for alias, key in aliases.items()}
    for item in [*draft.findings, *draft.hypotheses]:
        item.evidence_ids = [reverse[key] for key in item.evidence_ids]
    return draft.model_dump_json()


async def run_case(path: Path, output: Path, model):
    folder = path.parent
    key = folder.name
    source = EvidenceStore(ROOT, investigation_id=key)
    archived = read(path)
    claims = path.name == "report.json"
    old_context = read(folder / "context.json")
    _, store, incident, evidence, context, aliases = prepare_replay(
        source, output, expand_facts="computed_facts" in old_context)
    old_map = read(folder / "evidence_map.json") if claims else archived["evidence_map"]
    if (archived["investigation_id"] != key or old_map != aliases
            or context != old_context
            or read(store.index_path) != read(folder / "evidence.json")):
        raise ValueError(f"{key} 历史草稿与当前证据不一致")
    state = {
        "incident": incident, "evidence": evidence,
        "tool_errors": context["tool_errors"], "model_rounds": 0, "tool_attempts": 0,
        "report_draft": archived_draft(archived, aliases) if claims else archived["draft_text"],
        "evidence_map": aliases,
    }
    issue = None
    try:
        validate_draft(store, state)
    except ValueError as exc:
        issue, _ = draft_error(exc)
        if claims and issue["code"] != "unsupported_claim":
            raise
        if not claims and issue != archived["validation_issue"]:
            raise ValueError(f"{key} 校验错误与归档不一致") from exc
    else:
        if not claims:
            raise ValueError(f"{key} 未复现历史校验错误")
    print("首稿复核", key, (issue["code"], issue["path"]) if issue else "通过，保留原稿", flush=True)
    if model is None:
        return {"before": issue}
    trace = InvestigationTrace(store, "replay", "offline")
    messages = [SystemMessage(content=REPORT_SYSTEM_PROMPT), HumanMessage(content=model_json(context))]
    if issue:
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
    if claims:
        result["original_conclusion"] = archived["conclusion"]
        result["original_report"] = path.relative_to(ROOT.parent / "repair").as_posix()
    write_atomic(store.folder / "result.json", json_bytes(result))
    print("修正结果", result, flush=True)
    return result


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batches", nargs="+", help="历史对照批次编号")
    parser.add_argument("--claims", action="store_true", help="复核事实对照批次的扩展版，仅修正证据支持不足的报告")
    parser.add_argument("--execute", action="store_true", help="调用真实报告模型修正原稿")
    args = parser.parse_args()
    base = ROOT.parent / "repair"
    source = base / ("report-facts" if args.claims else "10")
    output = base / ("report-claims" if args.claims else "report-repair") / uuid4().hex
    paths = []
    for batch in dict.fromkeys(args.batches):
        if not re.fullmatch(r"[0-9a-f]{32}", batch):
            parser.error("对照批次编号无效")
        pattern = "expanded/inv_*/report.json" if args.claims else "*/inv_*/rejected_draft.json"
        files = sorted((source / batch).glob(pattern))
        if not files:
            parser.error(f"{batch} 未找到对应的归档报告")
        paths.extend(files)
    model = build_model() if args.execute else None
    results = {}
    for path in paths:
        relative = path.parent.relative_to(source)
        result = await run_case(path, output / relative.parent, model)
        if result:
            results[relative.as_posix()] = result
            if args.execute:
                write_atomic(output / "comparison.json", json_bytes(results))
    if args.execute:
        print("报告修正对照", output / "comparison.json")
        if any(item["status"] != "validated" for item in results.values()):
            raise SystemExit(1)
    else:
        print("预览完成，未调用模型，待修正草稿数", sum(bool(r["before"]) for r in results.values()))


if __name__ == "__main__":
    asyncio.run(main())
