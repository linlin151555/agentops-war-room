"""校验模型生成的诊断报告，并保存 JSON 和 Markdown。"""

import re
from hashlib import sha256
from collections.abc import Sequence
from typing import Literal, NotRequired, TypedDict

from pydantic import Field, ValidationError

from agent.schemas import Evidence, IncidentCreate, StrictModel, now_utc
from agent.investigation.state import InvestigationState
from agent.storage import EvidenceStore, json_bytes, write_atomic


class Finding(StrictModel): 
    statement: str = Field(min_length=1, max_length=1000)
    evidence_ids: list[str] = Field(min_length=1, max_length=16)


class Hypothesis(StrictModel):
    explanation: str = Field(min_length=1, max_length=1500)
    evidence_ids: list[str] = Field(min_length=1, max_length=16)
    confidence: Literal["low", "medium", "high"]


class ReportDraft(StrictModel):
    conclusion: Literal[
        "likely_cause", "insufficient_evidence", "no_anomaly_observed"
    ]
    summary: str = Field(min_length=1, max_length=2000)
    findings: list[Finding] = Field(max_length=20)
    hypotheses: list[Hypothesis] = Field(max_length=5)
    missing_evidence: list[str] = Field(max_length=20)
    recommendations: list[str] = Field(max_length=10)


def parse_draft(text: str) -> ReportDraft:
    text = text.strip()

    # 兼容 GLM 把完整的 JSON 对象包在 Markdown 代码块里的情况。
    fenced = re.fullmatch(
        r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if fenced:
        text = fenced.group(1)

    return ReportDraft.model_validate_json(text)


def verified_raw_ref(store: EvidenceStore, evidence_id: str, record: Evidence | None) -> str:
    if record is None or record.investigation_id != store.investigation_id:
        raise ValueError(f"引用不属于本次调查：{evidence_id}")
    if not re.fullmatch(r"ev_[0-9a-f]{24}", evidence_id):
        raise ValueError("证据编号格式异常")

    relative_path = f"raw/{evidence_id}.json"
    if record.evidence_id != evidence_id or record.raw_ref != relative_path:
        raise ValueError(f"原始文件引用不一致：{evidence_id}")

    path = (store.folder / relative_path).resolve()
    if not path.is_relative_to(store.folder.resolve() / "raw") or not path.is_file():
        raise ValueError(f"无法读取本次调查的原始证据：{evidence_id}")
    if sha256(path.read_bytes()).hexdigest() != record.raw_sha256:
        raise ValueError(f"原始证据内容校验失败：{evidence_id}")
    return relative_path


def validate_references(
    draft: ReportDraft,
    store: EvidenceStore,
    evidence: dict[str, Evidence],
    tool_errors: list[str],
) -> dict[str, str]:
    """检查所有引用，返回证据编号到原始文件相对路径的映射。"""
    links: dict[str, str] = {}

    for item in [*draft.findings, *draft.hypotheses]:
        for evidence_id in item.evidence_ids:
            if evidence_id not in links:
                links[evidence_id] = verified_raw_ref(store, evidence_id, evidence.get(evidence_id))

    for item in draft.hypotheses:
        if all(evidence[key].quality == "empty" for key in item.evidence_ids):
            raise ValueError("候选原因需要至少一条实际观测")

    if draft.conclusion == "likely_cause" and not draft.hypotheses:
        raise ValueError("likely_cause 必须列出候选原因")

    if draft.conclusion == "no_anomaly_observed":
        has_observation = any(evidence[key].quality == "observed" for key in links)
        if tool_errors or not has_observation:
            raise ValueError("当前调查证据不足以支持未观察到异常")

    return links


def render_markdown(report: dict) -> str:
    incident = report["incident"]
    links = report["evidence_links"]

    def citations(ids: list[str]) -> str:
        return ", ".join(f"[{key}]({links[key]})" for key in ids)

    lines = [
        "# 诊断报告",
        "",
        f"- 调查编号：`{report['investigation_id']}`",
        f"- 服务：`{incident['service_name']}`",
        f"- 时间窗：{incident['start']} 至 {incident['end']}",
        f"- 结论：`{report['conclusion']}`",
        f"- 报告状态：`{report['report_status']}`",
        "",
        report["summary"],
        "",
    ]

    if report["validation_error"]:
        lines.extend([f"草稿校验问题：{report['validation_error']}", ""])

    lines.extend(["## 观测事实", ""])
    for item in report["findings"]:
        lines.append(f"- {item['statement']}（{citations(item['evidence_ids'])}）")
    if not report["findings"]:
        lines.append("- 无")

    lines.extend(["", "## 候选原因", ""])
    for item in report["hypotheses"]:
        lines.append(
            f"- [{item['confidence']}] {item['explanation']}"
            f"（{citations(item['evidence_ids'])}）"
        )
    if not report["hypotheses"]:
        lines.append("- 无")

    for title, key in [
        ("缺失证据", "missing_evidence"),
        ("人工检查建议", "recommendations"),
        ("工具错误", "tool_errors"),
    ]:
        lines.extend(["", f"## {title}", ""])
        lines.extend(f"- {item}" for item in report[key] or ["无"])

    return "\n".join(lines) + "\n"


def evidence_finding(record: Evidence) -> Finding:
    services = "、".join(record.service_names)
    result = "有可用观测" if record.quality == "observed" else "未返回可用观测"
    return Finding(
        statement=f"{services} 的 {record.kind} 查询{result}。",
        evidence_ids=[record.evidence_id],
    )


class ReportInput(TypedDict):
    incident: IncidentCreate
    evidence: dict[str, Evidence]
    tool_errors: list[str]
    model_rounds: int
    tool_attempts: int
    report_draft: str
    report_error: NotRequired[str]


def save_report(
    store: EvidenceStore, 
    state: ReportInput,
    *,
    extra_missing: Sequence[str] = (),
    model_calls: int | None = None,
) -> dict:
    status = "validated"
    validation_error = None
    links = {}
    findings = []

    if state.get("report_error"):
        validation_error = "报告模型调用失败，未生成诊断草稿。"
        for evidence_id, record in state["evidence"].items():
            if len(findings) >= 20:
                break
            try:
                links[evidence_id] = verified_raw_ref(store, evidence_id, record)
            except (ValueError, OSError):
                continue
            findings.append(evidence_finding(record))
    else:
        try:
            draft = parse_draft(state["report_draft"])
            links = validate_references(draft, store, state["evidence"], state["tool_errors"])
        except (ValidationError, ValueError, OSError) as exc:
            if isinstance(exc, ValidationError):
                validation_error = "模型草稿不符合报告结构"
            elif isinstance(exc, OSError):
                validation_error = "无法读取原始证据"
            else:
                validation_error = str(exc)

    if validation_error is not None:
        status = "fallback"
        draft = ReportDraft(
            conclusion="insufficient_evidence",
            summary=(
                f"本次已归档 {len(state['evidence'])} 条查询记录，"
                f"报告保留了 {len(findings)} 条可复核观测，暂不能给出诊断结论。"
            ),
            findings=findings,
            hypotheses=[],
            missing_evidence=["缺少一份通过结构和引用校验的分析结果。"],
            recommendations=["打开 evidence.json，核对观测数据和工具错误。"],
        )

    report = {
        **draft.model_dump(mode="json"),
        "investigation_id": store.investigation_id,
        "incident": state["incident"].model_dump(mode="json"),
        "generated_at": now_utc().isoformat(),
        "report_status": status,
        "validation_error": validation_error,
        "model_rounds": state["model_rounds"],
        "tool_attempts": state["tool_attempts"],
        "tool_errors": state["tool_errors"],
        "evidence_links": links,
    }

    if extra_missing:
        report["missing_evidence"] = list(dict.fromkeys(
            [*extra_missing, *report["missing_evidence"]]
        ))[:20]
    if model_calls is not None:
        report["model_calls"] = model_calls

    markdown = render_markdown(report)
    write_atomic(store.folder / "report.json", json_bytes(report))
    write_atomic(store.folder / "report.md", markdown.encode("utf-8"))
    return report
