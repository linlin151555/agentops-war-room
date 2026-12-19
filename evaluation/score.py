"""独立评分。export 生成盲评包，grade 核对原始档案并汇总。"""

import argparse
import json
import re
from hashlib import sha256
from pathlib import Path
from random import SystemRandom
from types import SimpleNamespace
from uuid import uuid4

from agent.investigation.reporting import verified_raw_ref
from agent.investigation.trajectory import read_events
from agent.schemas import Evidence, IncidentCreate
from agent.storage import ROOT, json_bytes
from evaluation.metrics import aggregate, paired, contrasts


HERE = Path(__file__).parent
METHODS = ["rule", "single", "multi"]
REPLAY = {
    "cf00": "payment-delay", "cf01": "payment-delay", "cf02": "limited",
    "cf03": "limited", "c08": "limited", "p1": "payment-delay", "p2": "payment-delay",
    "f01": "payment-delay", "f02": "payment-delay", "f04": "failure",
}


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    with path.open("xb") as file:
        file.write(json_bytes(data))


def digest(value):
    return sha256(json_bytes(value)).hexdigest()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def inspect_run(row, incident):
    """只认本机归档根目录和受校验的调查 ID。不会创建或修改调查目录。"""
    info = dict(refs=0, valid=0, attempts=0, failed_tools=0, empty=0,
                denied=0, faults=[], trace_gap=True, integrity=False)
    rid = row.get("investigation_id", "")
    if not re.fullmatch(r"inv_[0-9a-f]{32}", rid):
        return info, {}
    folder = ROOT / rid
    events = read_events(folder)
    tools = [e for e in events if e["event"] == "tool_result"]
    info.update(
        attempts=len(tools),
        failed_tools=sum(e["status"] in {"error", "cancelled", "interrupted"} for e in tools),
        empty=sum(e["status"] == "empty" for e in tools),
        faults=[e["tool_name"] for e in events if e["event"] == "replay_fault"],
        trace_gap=(not events or events[-1]["event"] != "investigation_finished"
                   or len(tools) != row.get("tool_attempts")
                   or any(e.get("investigation_id") != rid for e in events)),
        tool_path=[(e["tool_name"], e["status"], e.get("evidence_id")) for e in tools],
        archive=str(folder),
    )
    path = folder / "report.json"
    if not path.is_file():
        return info, {}
    report = read(path)
    require(report["investigation_id"] == rid and report["incident"] == incident,
            f"{rid} 归档归属或输入不符")
    require(report["conclusion"] == row.get("conclusion"), f"{rid} 报告与结果不一致")
    claims = report["findings"] + report["hypotheses"]
    refs = {key for item in claims for key in item["evidence_ids"]}
    index = read(folder / "evidence.json")
    store = SimpleNamespace(folder=folder, investigation_id=rid)
    verified = {}
    window = IncidentCreate.model_validate(incident)
    for key, value in index.items():
        try:
            record = Evidence.model_validate(value)
            if (record.start, record.end) != (window.start, window.end):
                continue
            verified_raw_ref(store, key, record)
        except (OSError, ValueError):
            continue
        verified[key] = {"query": record.query, "observations": record.observations,
                         "quality": record.quality, "truncated": record.truncated}
    tool_ids = {e.get("evidence_id") for e in tools if e["status"] in {"observed", "empty"}}
    require(not events or all(e.get("workflow") == row["workflow"] for e in events
                              if e["event"] == "investigation_started"), "调查方法不匹配")
    info["uncorroborated_refs"] = sorted(refs - tool_ids)
    info["repeat_candidates"] = len(tools) - len({e.get("evidence_id") or e["attempt_id"] for e in tools})
    info.update(refs=len(refs), valid=len(refs.intersection(verified)),
                integrity=refs <= verified.keys() and refs <= tool_ids and report["report_status"] == "validated",
                denied=sum("tool_budget_exhausted" in s for s in report["tool_errors"]))
    blind = {k: report[k] for k in ("summary", "conclusion", "findings", "hypotheses", "missing_evidence")}
    blind["evidence"] = verified
    info["high_confidence"] = any(h.get("confidence") == "high" for h in report["hypotheses"])
    info["content_hash"] = digest([report, index, events])
    return info, blind


def collect(folders):
    answers = read(HERE / "expected.json")
    cases = {c["id"]: c for c in read(HERE / "cases.json")}
    rows, excluded, seen, ids = [], [], set(), set()
    settings, adapters = set(), set()
    for folder in folders:
        case = folder.name
        root = folder / "comparison"
        synthetic = (folder / "snapshot.json").is_file()
        if synthetic:
            snapshot = read(folder / "snapshot.json")
            incident = snapshot["incident"]
            target = REPLAY[case]
            group = "replay/" + case
        else:
            audit = read(folder / "operator.json")
            if audit["status"] != "ready":
                excluded.append({"folder": str(folder), "status": audit["status"]})
                continue
            require(audit["case"]["id"] == case and audit["batch"] == folder.parent.name
                    and audit["recovery_ok"] and audit["telemetry_ids"] and audit["matched_count"] > 0
                    and audit["cleanup"] in {"ok", "not_needed"}, "实验验收记录不完整")
            require(audit["payment_timeout_seconds"] == 3 and
                    all(audit["case"].get(k) == v for k, v in cases[case].items()), "配置与案例不一致")
            incident = read(folder / "incident.json")
            require(audit["case"]["split"] == cases[case]["split"] and audit["window"] ==
                    {"start": IncidentCreate.model_validate(incident).start.isoformat(),
                     "end": IncidentCreate.model_validate(incident).end.isoformat()}, "批次或窗口不符")
            target = answers["cases"][case]
            group = cases[case]["split"]
        kind = target if target in {"normal", "limited", "failure"} else "fault"
        require((group, case) not in seen, "同一次统计中每个配置只选一个正式窗口")
        seen.add((group, case))
        plan = read(root / "plan.json")
        require(plan["methods"] == METHODS and plan["repeats"] in (1, 3)
                and plan["incident_sha256"] == digest(incident), "计划或窗口不匹配")
        require(("replay" in plan) == synthetic, "混用了真实与合成计划")
        if synthetic:
            adapters.add(plan["replay"]["adapter_sha256"])
            require(len(adapters) == 1, "回放适配器版本不一致")
            require(plan["replay"]["variant"] == case
                    and plan["replay"]["data_sha256"] == digest(snapshot["data"]), "回放快照不符")
        settings.add(digest([plan["model"], plan["limits"]]))
        require(len(settings) == 1, "不同预算或模型请分开汇总")
        selected = plan.get("selected")
        if "selected" in plan:
            allowed = {f"{i:02d}-{m}" for i in range(1, plan["repeats"] + 1) for m in METHODS}
            require(isinstance(selected, list) and selected and all(k in allowed for k in selected)
                    and len(set(selected)) == len(selected), "选测范围无效")
        for trial in range(1, plan["repeats"] + 1):
            for method in METHODS:
                if selected is not None and f"{trial:02d}-{method}" not in selected:
                    continue
                path = root / f"{trial:02d}-{method}.json"
                row = read(path) if path.is_file() else {"status": "missing"}
                if path.is_file():
                    require(row["workflow"] == method and row["trial"] == trial
                            and row["incident_sha256"] == plan["incident_sha256"]
                            and row["limits"] == plan["limits"][method], f"运行身份不符 {path}")
                rid = row.get("investigation_id")
                if rid:
                    require(rid not in ids, "调查编号重复")
                    ids.add(rid)
                info, packet = inspect_run(row, incident)
                item = {k: row.get(k) for k in ("status", "seconds", "model_calls", "model_rounds",
                        "input_tokens", "output_tokens", "stop_reason", "investigation_id", "conclusion")}
                item.update(info, group=group, case=case, trial=trial, method=method,
                            target=target, kind=kind, path=str(path), packet=packet,
                            data_hash=plan.get("replay", {}).get("data_sha256"),
                            fingerprint=digest([row, plan, info, packet, answers, snapshot if synthetic else audit]))
                rows.append(item)
    return rows, excluded


def export(folders, out):
    rows, excluded = collect(folders)
    out.mkdir(parents=True, exist_ok=False)
    SystemRandom().shuffle(rows)
    mapping, tasks, labels = {}, {}, {}
    for row in rows:
        key = uuid4().hex
        mapping[row["path"]] = [key, row["fingerprint"]]
        packet = row["packet"]
        if row["status"] == "completed" and packet and row["kind"] != "failure":
            tasks[key] = packet
            labels[key] = {"diagnosis": None, "covered": None, "reason": "",
                           "summary_supported": None, "gap_explained": None,
                           "support": [None] * (len(packet["findings"]) + len(packet["hypotheses"]))}
    save(out / "private.json", {"folders": list(map(str, folders)), "mapping": mapping,
                                "excluded": excluded})
    save(out / "blind.json", tasks)
    save(out / "labels.json", labels)


def verdict(row, label):
    row.update(passed=False, support=[], covered=None, handled=None)
    if row["kind"] == "failure":
        if row["faults"]:
            row["handled"] = (row["status"] == "failed" and row["stop_reason"] == "tools_unavailable"
                              and row["conclusion"] == "insufficient_evidence"
                              and not row["packet"].get("hypotheses"))
        return
    if row["status"] in {"started", "missing"}:
        row["passed"] = None
        return
    if row["status"] != "completed":
        return
    require(row["packet"], "已完成的运行缺少报告，请先检查原始归档")
    packet = row["packet"]
    size = len(packet["findings"]) + len(packet["hypotheses"])
    support = label["support"]
    values = [*support, label["summary_supported"], label["covered"], label["gap_explained"]]
    require(len(support) == size and all(v is None or type(v) is bool for v in values),
            "标注数量或类型异常")
    row.update(support=support, covered=label["covered"], review=label)
    limited = row["kind"] == "limited"
    needed = [*support, label["summary_supported"], label["covered"]]
    if limited:
        needed.append(label["gap_explained"])
    if None in needed or not label["diagnosis"] or not label["reason"].strip():
        row["passed"] = None
        return
    if label["diagnosis"] not in {"payment-delay", "payment-unavailable", "payment-pool-wait",
                                    "normal", "limited", "partial", "other"}:
        raise ValueError("未知盲评标签")
    expected = {"fault": "likely_cause", "normal": "no_anomaly_observed",
                "limited": "insufficient_evidence"}.get(row["kind"])
    row["passed"] = bool(expected and row["conclusion"] == expected
                         and label["diagnosis"] == row["target"] and all(needed)
                         and row["integrity"] and (limited or row["refs"] > 0))


def grade(out):
    private = read(out / "private.json")
    labels = read(out / "labels.json")
    rows, excluded = collect([Path(p) for p in private["folders"]])
    require(excluded == private["excluded"] and len(rows) == len(private["mapping"]), "批次变化，请重新导出")
    for row in rows:
        key, original = private["mapping"][row["path"]]
        require(row["fingerprint"] == original, "原始数据发生变化，请另建复核目录")
        verdict(row, labels.get(key, {}))
        row.pop("packet")
        row["review_id"] = key
    save(out / f"scores-{uuid4().hex[:8]}.json",
         {"excluded": excluded, "rows": rows, "summary": aggregate(rows),
          "paired": paired(rows), "contrasts": contrasts(rows)})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("export", "grade"))
    parser.add_argument("out", type=Path)
    parser.add_argument("folders", nargs="*", type=Path)
    args = parser.parse_args()
    if args.mode == "export":
        if not args.folders:
            parser.error("请显式选择正式窗口目录")
        export([p.resolve() for p in args.folders], args.out)
    else:
        grade(args.out)


if __name__ == "__main__":
    main()