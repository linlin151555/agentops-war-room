"""固定历史调查的证据，只测试共用报告提示词。默认离线预览。"""

import argparse
import json
import math
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from time import perf_counter
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage

from agent.config import MODEL_MAX_RETRIES, MODEL_NAME, MODEL_TIMEOUT_SECONDS
from agent.investigation.model import build_model, report_options
from agent.investigation.projection import model_evidence, model_json
from agent.investigation.prompts import (
    REPORT_CONCISE_PROMPT, REPORT_SIZE_TARGETS, REPORT_STANDARD_PROMPT, REPORT_SYSTEM_PROMPT, REPORT_TEXT_PROMPT,
)
from agent.investigation.reporting import (
    effective_records, number_report_evidence, save_report, verified_raw_ref,
    tools_unavailable, tools_unavailable_draft,
)
from agent.investigation.request_facts import request_facts
from agent.investigation.trajectory import error_causes, model_input_bytes
from agent.schemas import Evidence, IncidentCreate
from agent.storage import ROOT, EvidenceStore, json_bytes


def prepare_replay(source: EvidenceStore, output: Path, *, expand_facts=True):
    original = json.loads((source.folder / "report.json").read_bytes())
    incident = IncidentCreate.model_validate(original["incident"])
    evidence = {k: Evidence.model_validate(v)
                for k, v in json.loads(source.index_path.read_bytes()).items()}
    # 保留原编号供校验和对照。新目录只复制证据，不写入原调查。
    folder = output / source.investigation_id
    (folder / "raw").mkdir(parents=True)
    for key, record in evidence.items():
        ref = verified_raw_ref(source, key, record)
        copyfile(source.folder / ref, folder / ref)
    copyfile(source.index_path, folder / "evidence.json")
    store = EvidenceStore(output, investigation_id=source.investigation_id)
    records = effective_records(evidence.values(), store)
    context = {
        "incident": incident.model_dump(mode="json"),
        "evidence": [model_evidence(r) for r in records],
        "request_facts": request_facts(records),
        "tool_errors": original["tool_errors"],
    }
    evidence_map = number_report_evidence(context, expand_facts=expand_facts)
    (folder / "evidence_map.json").write_bytes(json_bytes(evidence_map))
    (folder / "context.json").write_bytes(json_bytes(context))
    return original, store, incident, evidence, context, evidence_map


def replay(source: EvidenceStore, output: Path, model=None, *, timeout_seconds=MODEL_TIMEOUT_SECONDS,
           reasoning_effort=None, structured=True, concise=True, expand_facts=True):
    original, store, incident, evidence, context, evidence_map = prepare_replay(
        source, output, expand_facts=expand_facts)
    folder = store.folder
    prompt = REPORT_SYSTEM_PROMPT if expand_facts else REPORT_CONCISE_PROMPT
    if not concise:
        prompt = REPORT_STANDARD_PROMPT
    if not structured:
        prompt = REPORT_TEXT_PROMPT
    (folder / "prompt.txt").write_text(prompt, encoding="utf8")
    print("固定证据", len(context["evidence"]), folder)
    payload = model_json(context)
    messages = [SystemMessage(content=prompt), HumanMessage(content=payload)]
    options = report_options(reasoning_effort, structured=structured)
    baseline = {
        "status": original.get("report_status"),
        "conclusion": original.get("conclusion"),
        "validation_issue": original.get("validation_issue"),
    }
    print("原报告", baseline)
    settings = {
        **options, "structured": structured, "concise": structured and concise, "expand_facts": expand_facts,
        "role": "report", "model_name": MODEL_NAME,
        "timeout_seconds": timeout_seconds,
        "max_retries": MODEL_MAX_RETRIES,
        "input_bytes": model_input_bytes(messages),
        "input_sha256": sha256(model_json([m.content for m in messages]).encode("utf8")).hexdigest(),
    }
    (folder / "settings.json").write_bytes(json_bytes(settings))
    if model is None:
        return
    if tools_unavailable(evidence, original["tool_errors"]):
        report = save_report(store, {
            "incident": incident, "evidence": evidence, "tool_errors": original["tool_errors"],
            "model_rounds": 0, "tool_attempts": 0, "report_draft": tools_unavailable_draft(),
        }, model_calls=0)
        result = {
            "baseline": baseline, "stop_reason": "tools_unavailable", "model_calls": 0,
            "seconds": 0, "usage": None, "status": report["report_status"],
            "complete": report["report_status"] == "validated", "conclusion": report["conclusion"],
        }
        (folder / "result.json").write_bytes(json_bytes(result))
        print("跳过报告模型", result)
        return result["complete"]
    print("报告模型调用", settings, flush=True)
    start = perf_counter()
    try:
        reply = model.invoke(messages, **options)
    except Exception as exc:
        # 只记录异常类型，不将请求内容或认证信息写入结果。
        causes = error_causes(exc)
        error = type(exc).__name__
        failure = {**settings, "baseline": baseline, "error": error, "causes": causes, "status": "failed",
                   "timed_out": any("timeout" in name.lower() for name in [error, *causes]),
                   "complete": False, "usage": None,
                   "seconds": round(perf_counter() - start, 3)}
        (folder / "result.json").write_bytes(json_bytes(failure))
        print("报告调用失败", failure)
        return False
    elapsed = perf_counter() - start
    report = save_report(store, {
        "incident": incident, "evidence": evidence, "tool_errors": original["tool_errors"],
        "model_rounds": 0, "tool_attempts": 0, "report_draft": reply.text, "evidence_map": evidence_map,
    }, model_calls=1)
    finish = reply.response_metadata.get("finish_reason")
    result = {**settings, "baseline": baseline, "seconds": round(elapsed, 3), "usage": reply.usage_metadata,
              "finish_reason": finish, "timed_out": False,
              "complete": report["report_status"] == "validated" and finish not in ("length", "max_tokens"),
              "status": report["report_status"], "conclusion": report["conclusion"]}
    if report["report_status"] == "validated":
        counts = {field: len(report[field]) for field in REPORT_SIZE_TARGETS}
        result.update(counts=counts, claims=counts["findings"] + counts["hypotheses"],
                      over_target=[key for key, n in counts.items() if n > REPORT_SIZE_TARGETS[key]])
        result.update(model_conclusion=report.get("original_conclusion", report["conclusion"]),
                      request_correction=report.get("request_correction"))
    if report.get("validation_issue"):
        result.update(validation_issue=report["validation_issue"],
                      rejected_draft_ref=report["rejected_draft_ref"])
    (folder / "result.json").write_bytes(json_bytes(result))
    print(result)
    return result["complete"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("investigations", nargs="+")
    parser.add_argument("--execute", action="store_true", help="执行报告回放，采证全部失败时跳过报告模型")
    parser.add_argument("--timeout", type=float, default=MODEL_TIMEOUT_SECONDS,
                        help="仅本次报告回放的请求超时秒数，默认沿用模型配置（60 秒）")
    parser.add_argument("--reasoning-effort", choices=("low", "high", "max"),
                        help="GLM-5.4 报告思考档位，优先于环境变量，默认 low")
    comparison_modes = parser.add_mutually_exclusive_group()
    comparison_modes.add_argument("--compare-facts", action="store_true",
                                  help="固定精简版报告，对照扩展请求事实前后，每例最多两次请求")
    comparison_modes.add_argument("--compare-length", action="store_true",
                                  help="固定证据和 JSON 模式，对照原版与精简版报告，每例最多两次请求")
    comparison_modes.add_argument("--compare-formats", action="store_true",
                        help="按相同证据分别运行原提示词和结构化报告，每份调查最多两次报告请求")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout 必须为有限正数")
    if args.compare_facts:
        group, title, modes = "report-facts", "请求事实对照", ("concise", "expanded")
    elif args.compare_length:
        group, title, modes = "report-length", "报告篇幅对照", ("standard", "concise")
    elif args.compare_formats:
        group, title, modes = "10", "报告格式对照", ("text", "structured")
    else:
        group, title, modes = "10", "", ("expanded",)
    output = ROOT.parent / "repair" / group / uuid4().hex
    sources = [EvidenceStore(ROOT, investigation_id=i) for i in dict.fromkeys(args.investigations)]
    model = build_model(timeout_seconds=args.timeout) if args.execute else None
    results = []
    comparison = {}
    for source in sources:
        pair = {}
        for mode in modes:
            target = output / mode if len(modes) > 1 else output
            print("报告模式", mode)
            results.append(replay(source, target, model, timeout_seconds=args.timeout,
                                  reasoning_effort=args.reasoning_effort, structured=mode != "text",
                                  concise=mode in ("concise", "expanded"), expand_facts=mode == "expanded"))
            if len(modes) > 1 and args.execute:
                pair[mode] = json.loads((target / source.investigation_id / "result.json").read_bytes())
        if pair:
            comparison[source.investigation_id] = pair
            (output / "comparison.json").write_bytes(json_bytes(comparison))
    if comparison:
        print(title, output / "comparison.json")
    if False in results:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
