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
from agent.investigation.model import build_model, reasoning_options
from agent.investigation.projection import model_evidence, model_json
from agent.investigation.prompts import REPORT_SYSTEM_PROMPT
from agent.investigation.reporting import effective_records, save_report, verified_raw_ref
from agent.investigation.request_facts import request_facts
from agent.investigation.trajectory import error_causes, model_input_bytes
from agent.schemas import Evidence, IncidentCreate
from agent.storage import ROOT, EvidenceStore, json_bytes


def replay(source: EvidenceStore, output: Path, model=None, *, timeout_seconds=MODEL_TIMEOUT_SECONDS,
           reasoning_effort=None):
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
    (folder / "context.json").write_bytes(json_bytes(context))
    (folder / "prompt.txt").write_text(REPORT_SYSTEM_PROMPT, encoding="utf8")
    print("固定证据", len(records), folder)
    payload = model_json(context)
    messages = [SystemMessage(content=REPORT_SYSTEM_PROMPT), HumanMessage(content=payload)]
    options = reasoning_options("report", reasoning_effort)
    settings = {
        **options,
        "role": "report", "model_name": MODEL_NAME,
        "timeout_seconds": timeout_seconds,
        "max_retries": MODEL_MAX_RETRIES,
        "input_bytes": model_input_bytes(messages),
        "input_sha256": sha256(model_json([m.content for m in messages]).encode("utf8")).hexdigest(),
    }
    (folder / "settings.json").write_bytes(json_bytes(settings))
    if model is None:
        return
    print("报告模型调用", settings, flush=True)
    start = perf_counter()
    try:
        reply = model.invoke(messages, **options)
    except Exception as exc:
        # 只记录异常类型，不将请求内容或认证信息写入结果。
        causes = error_causes(exc)
        error = type(exc).__name__
        failure = {**settings, "error": error, "causes": causes, "status": "failed",
                   "timed_out": any("timeout" in name.lower() for name in [error, *causes]),
                   "complete": False, "usage": None,
                   "seconds": round(perf_counter() - start, 3)}
        (folder / "result.json").write_bytes(json_bytes(failure))
        print("报告调用失败", failure)
        return False
    elapsed = perf_counter() - start
    report = save_report(store, {
        "incident": incident, "evidence": evidence, "tool_errors": original["tool_errors"],
        "model_rounds": 0, "tool_attempts": 0, "report_draft": reply.text,
    }, model_calls=1)
    finish = reply.response_metadata.get("finish_reason")
    result = {**settings, "seconds": round(elapsed, 3), "usage": reply.usage_metadata,
              "finish_reason": finish, "timed_out": False,
              "complete": report["report_status"] == "validated" and finish not in ("length", "max_tokens"),
              "status": report["report_status"], "conclusion": report["conclusion"]}
    if report["report_status"] == "validated":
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
    parser.add_argument("--execute", action="store_true", help="每份调查调用一次真实报告模型")
    parser.add_argument("--timeout", type=float, default=MODEL_TIMEOUT_SECONDS,
                        help="仅本次报告回放的请求超时秒数，默认沿用模型配置（60 秒）")
    parser.add_argument("--reasoning-effort", choices=("low", "high", "max"),
                        help="GLM-5.4 报告思考档位，优先于环境变量，默认 low")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout 必须为有限正数")
    output = ROOT.parent / "repair" / "10" / uuid4().hex
    sources = [EvidenceStore(investigation_id=i) for i in dict.fromkeys(args.investigations)]
    model = build_model(timeout_seconds=args.timeout) if args.execute else None
    results = [replay(source, output, model, timeout_seconds=args.timeout,
                      reasoning_effort=args.reasoning_effort) for source in sources]
    if False in results:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
