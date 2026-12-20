"""从模型可见的业务日志和 Trace 详情提取同一请求的观测。"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import math
import re

from agent.investigation.projection import model_evidence
from agent.investigation.selection import normalize_trace_id


def _utc(value):
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo:
            return instant.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _duration(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def request_facts(records):
    """先检查两种标识的对应关系，再按请求分组，绝不靠时间接近配对。"""
    entries = []
    traces = defaultdict(set)
    requests = defaultdict(set)
    for record in records:
        if record.quality != "observed" or record.kind not in ("logs", "trace"):
            continue
        obs = model_evidence(record)["observations"]
        scope = (record.investigation_id, record.start, record.end)
        for row in obs.get("logs", []):
            if (row.get("event") == "request_completed" and row.get("status_code") == 200
                    and record.service_names == ["order"]):
                continue
            rid = row.get("request_id")
            if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rid):
                rid = None
            tid = normalize_trace_id(row.get("trace_id"))
            if not rid and not tid:
                continue
            if rid and tid:
                traces[scope, rid].add(tid)
                requests[scope, tid].add(rid)
            event = {k: row[k] for k in ("event", "duration_ms", "status_code", "order_status",
                                          "payment_status") if k in row}
            event.update(service=record.service_names[0], at=_utc(row.get("timestamp")))
            entries.append((scope, rid, tid, event, record.evidence_id))
        if record.kind == "trace":
            tid = normalize_trace_id(record.query.get("trace_id"))
            for span in obs.get("spans", []):
                if not tid or str(span.get("name", "")).split(" HTTP ")[0] not in ("POST /orders", "POST /payments"):
                    continue
                if span.get("kind") not in ("SPAN_KIND_SERVER", 2, "2"):
                    continue
                try:
                    ns = int(span["endTimeUnixNano"])
                    at = datetime.fromtimestamp(ns // 10**9, timezone.utc).replace(
                        microsecond=ns % 10**9 // 1000).isoformat(timespec="microseconds")
                except (KeyError, ValueError, TypeError, OverflowError, OSError):
                    at = None
                status = span.get("http_status_code")
                # 部分历史服务端 Span 只在标准路由名称末尾带 HTTP 状态。
                if status is None and (suffix := re.search(r" HTTP ([1-5]\d\d)$", span["name"])):
                    status = int(suffix[1])
                event = dict(service=span.get("service_name"), event="server_span", at=at,
                             duration_ms=span.get("duration_ms"), status_code=status)
                entries.append((scope, None, tid, event, record.evidence_id))

    groups = {}
    event_source = {}
    for scope, rid, tid, event, eid in entries:
        if not tid and len(traces[scope, rid]) == 1:
            tid = next(iter(traces[scope, rid]))
        if not rid and len(requests[scope, tid]) == 1:
            rid = next(iter(requests[scope, tid]))
        conflict = len(traces[scope, rid]) > 1 or len(requests[scope, tid]) > 1
        key = (scope, rid, tid, event["service"] if conflict else None)
        fact = groups.setdefault(key, dict(request_id=rid, trace_id=tid, conflict=conflict,
                                           timeline=[], evidence_ids=[]))
        if eid not in fact["evidence_ids"]:
            fact["evidence_ids"].append(eid)
        if event not in fact["timeline"]:
            fact["timeline"].append(event)
            event_source[id(event)] = eid

    facts = {}
    ordered = sorted(groups.values(), key=lambda f: (f["request_id"] or "", f["trace_id"] or ""))
    for i, fact in enumerate(ordered, 1):
        timeline = fact["timeline"]
        timeline.sort(key=lambda e: e["at"] or "~")
        # 只认同一请求的 Payment 业务事件，HTTP 状态和 Order 状态不能替代它。
        payments = [e for e in timeline if e["service"] == "payment"]
        statuses = {e.get("payment_status") for e in payments
                    if e["event"] == "payment_completed"
                    and e.get("payment_status") in ("SUCCEEDED", "FAILED")}
        fact["payment_terminal_status"] = (
            next(iter(statuses)) if len(statuses) == 1 and not fact["conflict"] else "unknown"
        )
        timeout = [e for e in timeline if e["service"] == "order" and e["event"] == "payment_timeout"]
        responses = [e for e in timeline if e["service"] == "payment"
                     and e["event"] in ("request_completed", "server_span")
                     and _duration(e.get("duration_ms"))]
        if timeout:
            fact["payment_timing"] = "matched" if responses and not fact["conflict"] else "missing"
            # 日志和服务器 Span 可能相差几微秒，优先比较同类型事件。
            logged = [e for e in responses if e["event"] == "request_completed" and e["at"]]
            ends = logged or [e for e in responses if e["at"]]
            if len(timeout) == 1 and timeout[0]["at"] and len({e["at"] for e in ends}) == 1 and not fact["conflict"]:
                delta = datetime.fromisoformat(ends[0]["at"]) - datetime.fromisoformat(timeout[0]["at"])
                fact["payment_end_minus_timeout_ms"] = round(delta.total_seconds() * 1000, 3)
                fact["timing_evidence_ids"] = [event_source[id(e)] for e in (timeout[0], ends[0])]
        facts[f"R{i}"] = fact
    return facts


def _range(values):
    return {"count": len(values), "min": min(values), "max": max(values)}


def _log_summary(item):
    """分查询统计可见的完成事件，避免叠加重叠查询或把展示样本当成全量。"""
    obs = item["observations"]
    rows = obs.get("logs", [])
    completed = [r for r in rows if r.get("event") == "request_completed"]
    upstream = (obs.get("upstream_may_be_truncated", False)
                or obs.get("returned_rows", len(rows)) >= item["query"].get("limit", 50))
    summary = {
        "service": item["service_names"][0],
        "upstream_may_be_truncated": upstream,
        "display_truncated": bool(obs.get("display_truncated") or obs.get("matched_rows", 0) > len(rows)),
        "visible_completed": len(completed),
    }
    if item["truncated"] and not upstream and not summary["display_truncated"]:
        summary["truncation_unknown"] = True
    codes = Counter()
    durations = defaultdict(list)
    for row in completed:
        code = str(row.get("status_code"))
        if not re.fullmatch(r"[1-5][0-9]{2}", code):
            continue
        codes[code] += 1
        if _duration(row.get("duration_ms")):
            durations[code].append(row["duration_ms"])
    if codes:
        summary["visible_http_counts"] = dict(codes)
    if durations:
        summary["visible_duration_ms_by_http"] = {code: _range(v) for code, v in durations.items()}

    total = obs.get("event_counts", {}).get("request_completed")
    counts = obs.get("status_code_counts", {})
    if total is None and not (upstream or item["truncated"] or summary["display_truncated"]):
        total, counts = len(completed), codes
    if total is not None:
        summary["query_completed"] = total
    # 查询统计必须覆盖展示样本，且状态码和完成事件的口径一致。
    if (total and all(re.fullmatch(r"[1-5][0-9]{2}", k) and type(n) is int and n >= 0
                      for k, n in counts.items()) and sum(counts.values()) == total
            and sum(codes.values()) == len(completed) and codes <= Counter(counts)
            and not any(r.get("status_code") is not None and r.get("event") != "request_completed"
                        for r in rows)):
        summary["query_http_counts"] = dict(counts)
        summary["query_5xx_ratio"] = round(sum(n for k, n in counts.items() if k.startswith("5")) / total, 6)

    configs = []
    for row in rows:
        if row.get("event") != "db_pool_wait_timeout":
            continue
        config = {k: row[k] for k in ("pool_size", "max_overflow", "pool_timeout_seconds")
                  if type(row.get(k)) in (int, float) and math.isfinite(row[k])}
        if config and config not in configs:
            configs.append(config)
    if configs:
        summary["observed_pool_configs"] = configs
    return summary


def computed_facts(evidence, facts):
    """使用已编号的模型输入，保留计算所需的请求及证据范围。"""
    result = {"log_queries": {
        item["evidence_id"]: _log_summary(item) for item in evidence
        if item["kind"] == "logs" and item["quality"] == "observed"
    }}
    matched = {}
    deltas = {}
    for key, fact in facts.items():
        if fact["conflict"]:
            continue
        services = {e["service"] for e in fact["timeline"]}
        if {"order", "payment"} <= services:
            matched[key] = fact
            if "payment_end_minus_timeout_ms" in fact:
                deltas[key] = fact["payment_end_minus_timeout_ms"]
    result["linked_requests"] = list(matched)
    if deltas:
        result["payment_end_minus_timeout_ms"] = {
            **_range(deltas.values()), "requests": list(deltas),
            "evidence_ids": list(dict.fromkeys(eid for key in deltas for eid in matched[key]["timing_evidence_ids"])),
        }
    return result


REF = re.compile(r"\[(R[0-9]+)\]")
FULL_ID = re.compile(r"(?<![a-zA-Z0-9_])[0-9a-fA-F]{32}(?![a-zA-Z0-9_])")


def resolve_text(text, facts, ids):
    """由程序填充标识及其来源，避免模型逐字抄写长 ID。"""
    def replace(match):
        fact = facts.get(match[1])
        if not fact:
            raise ValueError(f"未提供的请求编号 {match[1]}")
        ids.extend(eid for eid in fact["evidence_ids"] if eid not in ids)
        return "、".join(f"{k}={fact[k]}" for k in ("request_id", "trace_id") if fact[k])
    return REF.sub(replace, text)


def check_ids(text, records):
    tokens = FULL_ID.findall(text)
    tokens += re.findall(r"(?<![A-Za-z0-9_-])(?:load-[A-Za-z0-9_-]+|r[0-9]+)(?![A-Za-z0-9_*-])", text)
    if not tokens:
        return
    allowed = set()
    for record in records:
        rows = record.observations.get("logs", []) + record.observations.get("traces", [])
        if record.kind == "trace":
            rows = [*rows, record.query]
        for row in rows:
            allowed.add(normalize_trace_id(row.get("trace_id")))
            if isinstance(row.get("request_id"), str):
                allowed.add(row["request_id"])
    if any(token.lower() not in allowed and token not in allowed for token in tokens):
        raise ValueError("正文中的完整标识与所引证据不一致")


def order_timeout_only(facts, records):
    """仅在整份归因只有上游超时信号时纠正，避免覆盖另一笔已定位的故障。"""
    for record in records:
        if record.quality == "empty":
            continue
        if record.kind == "logs" and record.service_names == ["order"]:
            rows = model_evidence(record)["observations"].get("logs", [])
            if any(row.get("event") not in ("order_created", "request_completed", "payment_timeout")
                   or row.get("status_code") not in (None, 200, 201, 504) for row in rows):
                return False
        elif record.kind not in ("metrics", "trace_search"):
            # 其他服务的实际记录或 Trace 详情可能提供独立的故障线索。
            return False
    return any(
        event["service"] == "order"
        and (event["event"] == "payment_timeout" or event.get("status_code") == 504)
        for fact in facts.values() for event in fact["timeline"]
    )


def unlinked_timeout(facts, evidence_ids, explanation):
    """不能用别的请求的终点替代当前请求；只检查本条归因引用的观测。"""
    cited = [f for f in facts.values() if set(evidence_ids).intersection(f["evidence_ids"])]
    timeouts = [f for f in cited if "payment_timing" in f]
    if not timeouts:
        return False
    named = [f for f in timeouts if any(
        value and re.search(r"(?<![A-Za-z0-9_-])" + re.escape(value) + r"(?![A-Za-z0-9_-])", explanation)
        for value in (f["request_id"], f["trace_id"])
    )]
    if any(f["payment_timing"] == "matched" for f in (named or timeouts)):
        return False
    return any(e["service"] == "payment" and e["event"] in ("request_completed", "server_span")
               and e.get("duration_ms") is not None for f in cited for e in f["timeline"])
