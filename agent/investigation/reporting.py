"""校验模型生成的诊断报告，并保存 JSON 和 Markdown。"""

import json
import re
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from collections.abc import Collection, Iterable, Sequence
from typing import Literal, NotRequired, TypedDict

from pydantic import Field, ValidationError

from agent.schemas import BUSINESS_EVENTS, Evidence, IncidentCreate, StrictModel, now_utc
from agent.investigation.claim_support import check_claim
from agent.investigation.selection import ERROR_EVENTS
from agent.investigation.request_facts import (
    check_ids, computed_facts, order_timeout_only, request_facts, resolve_text, unlinked_timeout,
)
from app.observability.queries import log_rows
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


def tools_unavailable(evidence: dict[str, Evidence], tool_errors: Sequence[str]) -> bool:
    """成功归档的空查询也算工具可用。"""
    return bool(tool_errors) and not evidence


def tools_unavailable_draft() -> str:
    return ReportDraft(
        conclusion="insufficient_evidence",
        summary="本轮采证请求均未取得可用的查询记录，无法判断故障原因。",
        findings=[],
        hypotheses=[],
        missing_evidence=["缺少可核验的指标、日志和调用链证据。"],
        recommendations=["核对工具错误和监控数据源的可用性，恢复后重新调查原时间窗。"],
    ).model_dump_json()


def number_report_evidence(context: dict, *, expand_facts=True) -> dict[str, str]:
    """给报告输入编号，再用短编号生成可引用的统计。"""
    aliases = {item["evidence_id"]: f"E{i}" for i, item in enumerate(context["evidence"], 1)}
    for item in context["evidence"]:
        item["evidence_id"] = aliases[item["evidence_id"]]
    for group in (*context["request_facts"].values(), *context.get("associations", [])):
        group["evidence_ids"] = [aliases[key] for key in group["evidence_ids"]]
    for fact in context["request_facts"].values():
        timing = fact.pop("timing_evidence_ids", None)
        if expand_facts and timing:
            fact["timing_evidence_ids"] = [aliases[key] for key in timing]
    plan = context.get("followup_plan")
    if plan:
        context["followup_plan"] = {**plan, "evidence_id": aliases[plan["evidence_id"]]}
    if expand_facts:
        context["computed_facts"] = computed_facts(context["evidence"], context["request_facts"])
    return {alias: key for key, alias in aliases.items()}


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


def at_log_limit(record: Evidence) -> bool:
    obs = record.observations
    return record.kind == "logs" and (
        obs.get("upstream_may_be_truncated", False)
        or obs.get("returned_rows", len(obs.get("logs", []))) >= record.query.get("limit", 50)
    )


def log_scope(record: Evidence) -> tuple:
    return (record.investigation_id, record.start, record.end, tuple(record.service_names),
            record.query.get("event"), record.query.get("request_id"), record.query.get("trace_id"))


def effective_records(records: Iterable[Evidence], store: EvidenceStore | None) -> list[Evidence]:
    """仅在更大查询完整包含旧响应时，才从本次判定中排除旧记录。"""
    records = list(records)
    if store is None:
        return records
    complete = [r for r in records if r.kind == "logs" and r.quality == "observed"
                and not at_log_limit(r)]

    def raw_lines(record):
        ref = verified_raw_ref(store, record.evidence_id, record)
        raw = json.loads((store.folder / ref).read_bytes())
        return Counter((stamp, line) for stream in raw["data"]["result"]
                       for stamp, line in stream["values"])

    def covered(old):
        if not at_log_limit(old):
            return False
        for new in complete:
            if (log_scope(old) != log_scope(new)
                    or new.query.get("limit", 50) <= old.query.get("limit", 50)):
                continue
            try:
                before, after = raw_lines(old), raw_lines(new)
                if (before.total() == old.query.get("limit", 50)
                        and after.total() < new.query.get("limit", 50) and before <= after):
                    return True
            except (OSError, ValueError, TypeError, KeyError):
                continue
        return False

    return [r for r in records if not covered(r)]


def complete_logs(record: Evidence, store: EvidenceStore | None) -> list[dict]:
    """展示不全时核对本次原始归档，不重新访问 Loki。"""
    obs = record.observations
    rows = obs.get("logs", [])
    limit = record.query.get("limit", 50)
    if obs.get("returned_rows", len(rows)) >= limit:
        raise ValueError("日志查询可能达到上游上限，无法确认整批交易")
    if record.truncated or obs.get("possibly_truncated") or obs.get("display_truncated") or (
        obs.get("matched_rows", len(rows)) > len(rows)
    ):
        if store is None:
            raise ValueError("缺少可核对的完整日志归档")
        ref = verified_raw_ref(store, record.evidence_id, record)
        raw = log_rows(json.loads((store.folder / ref).read_bytes()))
        if len(raw) >= limit:
            raise ValueError("原始日志达到查询上限")
        rows = [r for r in raw if r.get("event") in BUSINESS_EVENTS and r.get("path") != "/lab/faults"]
        if not rows or len(rows) != obs.get("matched_rows", len(rows)):
            raise ValueError("无法核对完整业务日志")
    return rows


def normal_order_count(
    records: Iterable[Evidence],
    store: EvidenceStore | None = None,
    references: Collection[str] | None = None,
) -> int:
    """所有观测都能否决正常结论，只有引用的同窗证据能证明正常。"""
    http_201, paid, succeeded, transactions = set(), set(), set(), set()
    payment_up = False
    window = None
    for record in effective_records(records, store):
        obs = record.observations
        if record.kind == "logs" and obs.get("upstream_may_be_truncated"):
            raise ValueError("日志查询可能达到上游上限，无法确认整批交易")
        if record.quality != "observed":
            continue
        current = (record.start, record.end)
        if window is not None and current != window:
            raise ValueError("不能跨时间窗拼接交易证据")
        window = current
        cited = references is None or record.evidence_id in references
        service = record.service_names[0]
        if record.kind == "metrics":
            metric = record.query.get("metric", "up")
            if metric == "up" and obs.get("sample_count", 0) > 0:
                if obs.get("minimum") != 1 or obs.get("maximum", 1) != 1:
                    raise ValueError("抓取样本存在异常或缺失")
                if service == "payment" and cited:
                    payment_up = True
            if metric == "errors" and obs.get("maximum", 0) > 0:
                raise ValueError("窗口内存在错误请求")
            continue
        if record.kind == "trace_search" and any(
            row.get("has_error") is True for row in obs.get("traces", [])
        ):
            raise ValueError("Trace 候选存在错误信号，需先核实")
        if record.kind == "trace" and any(
            s.get("status_code") == "STATUS_CODE_ERROR" or s.get("error_type")
            or s.get("http_status_code", 0) >= 500 for s in obs.get("spans", [])
        ):
            raise ValueError("调用链存在错误")
        if record.kind != "logs":
            continue
        if any(obs.get("event_counts", {}).get(e) for e in ERROR_EVENTS) or any(
            count and str(code) not in ("200", "201")
            for code, count in obs.get("status_code_counts", {}).items()
        ):
            raise ValueError("日志统计包含异常事件或非预期状态码")
        broad = not record.query.get("request_id") and not record.query.get("trace_id")
        for row in complete_logs(record, store):
            event, rid = row.get("event"), row.get("request_id")
            if event in ERROR_EVENTS or (event == "request_completed" and row.get("status_code") not in (200, 201)):
                raise ValueError("业务日志存在异常或缺失状态码")
            if event == "order_completed" and row.get("order_status") != "PAID":
                raise ValueError("订单未确认 PAID")
            if event == "payment_completed" and row.get("payment_status") != "SUCCEEDED":
                raise ValueError("支付未确认 SUCCEEDED")
            if event == "request_completed" and row.get("status_code") == 200:
                continue
            if event in BUSINESS_EVENTS:
                if not isinstance(rid, str) or not rid:
                    raise ValueError("交易缺少请求标识")
                transactions.add(rid)
            if not cited or not broad:
                continue
            if service == "order" and event == "request_completed" and row.get("status_code") == 201:
                http_201.add(rid)
            if service == "order" and event == "order_completed":
                paid.add(rid)
            if service == "payment" and event == "payment_completed":
                succeeded.add(rid)
    if not payment_up:
        raise ValueError("缺少引用的有效 Payment up 样本")
    if not http_201 or not (http_201 == paid == succeeded == transactions):
        raise ValueError("缺少同批请求可关联的 Order 201、PAID 或 Payment SUCCEEDED")
    return len(http_201)


class DraftIssue(ValueError):
    """保留原来的错误说明，同时提供可定位的字段和引用。"""

    def __init__(self, code, path, message, ids=()):
        super().__init__(message)
        self.detail = {"code": code, "path": path, "evidence_ids": list(ids)}


@contextmanager
def at_field(code, path, ids=()):
    try:
        yield
    except OSError as exc:
        raise DraftIssue("evidence_read_failed", path, "无法读取原始证据", ids) from exc
    except ValueError as exc:
        raise DraftIssue(code, path, str(exc), ids) from exc


def restore_evidence_ids(draft: ReportDraft, evidence_map: dict[str, str]) -> None:
    """按发给模型的映射精确还原，未知编号保留原始错误位置。"""
    for section in ("findings", "hypotheses"):
        for index, item in enumerate(getattr(draft, section)):
            for pos, alias in enumerate(item.evidence_ids):
                if alias not in evidence_map:
                    raise DraftIssue(
                        "foreign_evidence", f"{section}[{index}].evidence_ids[{pos}]",
                        f"引用不属于本次调查的证据编号：{alias}", [alias],
                    )
                item.evidence_ids[pos] = evidence_map[alias]


def resolve_requests(draft: ReportDraft, facts: dict) -> ReportDraft:
    data = draft.model_dump()
    for section, field in (("findings", "statement"), ("hypotheses", "explanation")):
        for index, item in enumerate(data[section]):
            with at_field("unknown_request", f"{section}[{index}].{field}", item["evidence_ids"]):
                item[field] = resolve_text(item[field], facts, item["evidence_ids"])
    with at_field("unknown_request", "summary"):
        data["summary"] = resolve_text(data["summary"], facts, [])
    for field in ("missing_evidence", "recommendations"):
        for index, line in enumerate(data[field]):
            with at_field("unknown_request", f"{field}[{index}]"):
                data[field][index] = resolve_text(line, facts, [])
    return ReportDraft.model_validate(data)


class UnlinkedTimeout(ValueError):
    """有上游超时，但被用来归因的下游响应不属于该请求。"""


def timeout_gap(facts: dict, *, upstream_only=False) -> ReportDraft:
    findings, missing = [], []
    for fact in facts.values():
        order = [e for e in fact["timeline"] if e["service"] == "order"]
        has_504 = any(e.get("status_code") == 504 for e in order)
        waiting = fact.get("payment_timing") == "missing"
        if not waiting and not (upstream_only and has_504):
            continue
        label = fact["request_id"] or fact["trace_id"]
        observed = []
        if waiting:
            observed.append("等待支付超时")
        if has_504:
            observed.append("返回 HTTP 504")
        if any(e.get("order_status") == "PAYMENT_UNKNOWN" for e in order):
            observed.append("订单状态为 PAYMENT_UNKNOWN")
        findings.append(Finding(statement=f"Order 请求 {label} {'，'.join(observed)}。",
                                evidence_ids=fact["evidence_ids"]))
        missing.append(f"缺少 {label} 可关联的 Payment 响应耗时或服务端 Span。" if waiting
                       else f"缺少 {label} 的具体失败事件及下游调用链，无法定位 504 的触发环节。")
    return ReportDraft(conclusion="insufficient_evidence",
                       summary=("已观察到 Order 超时信号，现有证据不足以定位故障原因。" if upstream_only
                                else "Order 等待支付超时，其他请求的耗时无法解释本次超时。"),
                       findings=findings[:20], hypotheses=[], missing_evidence=missing[:20],
                       recommendations=["按超时请求的 request_id 或 trace_id 核对下游响应。"])


def validate_references(
    draft: ReportDraft,
    store: EvidenceStore,
    evidence: dict[str, Evidence],
    tool_errors: list[str],
) -> dict[str, str]:
    """检查所有引用，返回证据编号到原始文件相对路径的映射。"""
    links: dict[str, str] = {}

    for section, field in (("findings", "statement"), ("hypotheses", "explanation")):
        for index, item in enumerate(getattr(draft, section)):
            path = f"{section}[{index}]"
            for pos, key in enumerate(item.evidence_ids):
                if key in links:
                    continue
                record = evidence.get(key)
                foreign = record is None or record.investigation_id != store.investigation_id
                code = "foreign_evidence" if foreign else "invalid_evidence"
                with at_field(code, f"{path}.evidence_ids[{pos}]", [key]):
                    links[key] = verified_raw_ref(store, key, record)
            cited = [evidence[key] for key in item.evidence_ids]
            # 空搜索没有请求行。说明某笔请求缺少链路时，用本轮日志核实请求标识。
            if isinstance(item, Finding) and all(r.kind == "trace_search" and r.quality == "empty" for r in cited):
                cited.extend(r for r in evidence.values() if r.kind == "logs")
            with at_field("unverified_id", f"{path}.{field}", item.evidence_ids):
                check_ids(getattr(item, field), cited)

    with at_field("unverified_id", "summary", links):
        check_ids(draft.summary, [evidence[key] for key in links])
    for field in ("missing_evidence", "recommendations"):
        for index, line in enumerate(getattr(draft, field)):
            with at_field("unverified_id", f"{field}[{index}]"):
                check_ids(line, evidence.values())

    for index, item in enumerate(draft.hypotheses):
        if all(evidence[key].quality == "empty" for key in item.evidence_ids):
            raise DraftIssue("empty_observations", f"hypotheses[{index}].evidence_ids",
                             "候选原因需要至少一条实际观测", item.evidence_ids)

    if draft.conclusion == "likely_cause" and not draft.hypotheses:
        raise DraftIssue("missing_hypothesis", "hypotheses", "likely_cause 必须列出候选原因")

    if draft.conclusion == "likely_cause":
        facts = request_facts(effective_records(evidence.values(), store))
        if any(unlinked_timeout(facts, h.evidence_ids, h.explanation) for h in draft.hypotheses):
            raise UnlinkedTimeout("Payment 耗时无法关联到超时请求")

    if draft.conclusion == "no_anomaly_observed":
        with at_field("normal_not_supported", "conclusion", links):
            normal_order_count(evidence.values(), store, links)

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
    if issue := report.get("validation_issue"):
        lines.extend([f"失败位置：`{issue['path']}`（`{issue['code']}`）", ""])
    if report.get("request_correction"):
        lines.extend([report["request_correction"], ""])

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
    evidence_map: NotRequired[dict[str, str]]
    report_error: NotRequired[str]
    report_repair: NotRequired[dict]


def validate_draft(store: EvidenceStore, state: ReportInput):
    """首稿、修正稿与最终归档使用同一套校验及证据规则。"""
    correction = None
    draft = parse_draft(state["report_draft"])
    if "evidence_map" in state:
        restore_evidence_ids(draft, state["evidence_map"])
    records = effective_records(state["evidence"].values(), store)
    facts = request_facts(records)
    draft = resolve_requests(draft, facts)
    try:
        links = validate_references(draft, store, state["evidence"], state["tool_errors"])
    except UnlinkedTimeout:
        draft = timeout_gap(facts)
        links = validate_references(draft, store, state["evidence"], state["tool_errors"])
        correction = "程序复核发现下游耗时与超时请求无法关联，已将模型的主因判断改为证据不足。"
    if draft.conclusion == "likely_cause" and order_timeout_only(facts, records):
        draft = timeout_gap(facts, upstream_only=True)
        links = validate_references(draft, store, state["evidence"], state["tool_errors"])
        correction = "模型仅凭上游超时信号判断主因，程序复核后改为证据不足。"
    # 先保留已有的受控降级，再检查实际会归档的陈述。
    def check(text, path, ids):
        with at_field("unsupported_claim", path, ids):
            check_claim(text, [state["evidence"][key] for key in ids], requests=facts,
                        normal_check=lambda: normal_order_count(records, store, ids))

    for index, finding in enumerate(draft.findings):
        check(finding.statement, f"findings[{index}].statement", finding.evidence_ids)
    for index, hypothesis in enumerate(draft.hypotheses):
        check(hypothesis.explanation, f"hypotheses[{index}].explanation", hypothesis.evidence_ids)
    check(draft.summary, "summary", links)
    return draft, links, correction


def draft_error(exc: Exception) -> tuple[dict, str]:
    issue = None
    if isinstance(exc, ValidationError):
        first = exc.errors(include_input=False, include_url=False)[0]
        path = "".join(f"[{part}]" if isinstance(part, int) else f".{part}"
                       for part in first["loc"]).lstrip(".")
        issue = {"code": first["type"], "path": path or "$", "evidence_ids": []}
        validation_error = "模型草稿不符合报告结构"
    elif isinstance(exc, DraftIssue):
        issue = exc.detail
        validation_error = str(exc)
    elif isinstance(exc, OSError):
        validation_error = "无法读取原始证据"
    else:
        validation_error = str(exc)
    if issue is None:
        issue = {"code": "validation_failed", "path": "$", "evidence_ids": []}
    return issue, validation_error


def save_report(
    store: EvidenceStore, 
    state: ReportInput,
    *,
    extra_missing: Sequence[str] = (),
    model_calls: int | None = None,
) -> dict:
    status = "validated"
    validation_error = None
    issue = None
    correction = None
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
            draft, links, correction = validate_draft(store, state)
        except (ValidationError, ValueError, OSError) as exc:
            issue, validation_error = draft_error(exc)
            # 草稿可能不是合法 JSON，按原始字符串保存，不渲染到正式报告。
            write_atomic(store.folder / "rejected_draft.json", json_bytes({
                "investigation_id": store.investigation_id,
                "draft_text": state["report_draft"],
                "validation_error": validation_error,
                "validation_issue": issue,
                "evidence_map": state.get("evidence_map", {}),
                "available_evidence": {
                    key: {"kind": record.kind, "quality": record.quality}
                    for key, record in state["evidence"].items()
                },
            }))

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

    if repair := state.get("report_repair"):
        report["report_repair"] = dict(repair)
        if repair["status"] == "returned":
            report["report_repair"]["status"] = "accepted" if status == "validated" else "rejected"
    if correction:
        report["request_correction"] = correction
        report["original_conclusion"] = "likely_cause"
        write_atomic(store.folder / "corrected_draft.json", json_bytes({
            "draft_text": state["report_draft"], "request_correction": correction,
            "evidence_map": state.get("evidence_map", {}),
        }))
        report["original_draft_ref"] = "corrected_draft.json"
    if issue is not None:
        report["validation_issue"] = issue
        report["rejected_draft_ref"] = "rejected_draft.json"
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
