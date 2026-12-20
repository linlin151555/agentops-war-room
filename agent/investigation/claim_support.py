"""对报告中可明确识别的陈述核对必要证据，不对任意自然语言作完整判定。"""

import re

from agent.investigation.projection import model_evidence
from agent.investigation.request_facts import computed_facts, request_facts


NEGATION = re.compile(
    r"无法|不能|不足以|缺少|缺乏|未见|未观察|没有|未能|未确认|尚未|不代表|不等于|"
    r"未发现|不支持|不确定|是否|待查|需核实|并非|未证明|未提供|并不|未必|未发生|未出现|不表示|未记录"
)
ALL_NORMAL = re.compile(r"(?:所有|全部|整批|全窗|全部的).{0,10}(?:请求|订单|交易).{0,6}正常")
HOLD = re.compile(
    r"(?:占用|独占|持有|占着)(?:了|着)?(?:唯一|一个|该|数据库|DB|池中|的|1个)*连接(?!池配置)|"
    r"连接(?:被.{1,12})?(?:持有|占用|独占)(?:时长|时间|了)?(?:为|约|达到)?\d"
)
SUCCESS = re.compile(r"支付(?:最终|实际|业务|已|仍|也|为|终态为)*成功|(?:支付|payment_status|payment_completed).{0,10}SUCCEEDED", re.I)
POOL = re.compile(r"连接池(?:获取|等待|借出|取连接)*超时(?!配置|阈值|上限)|db_pool_wait_timeout|payment_db_pool_timeout", re.I)
DELAY = re.compile(
    r"(?:payment|支付|下游).{0,32}(?:超过|超出|长于).{0,20}(?:等待|超时阈值|上限)|"
    r"(?:payment|支付|下游).{0,24}(?:晚于|比).{0,12}(?:超时|order)|"
    r"(?:payment|支付|下游).{0,20}(?:在|于).{0,8}超时后.{0,20}(?:结束|完成|返回)", re.I
)
UNAVAILABLE = re.compile(r"(?:payment(?:服务)?|支付服务|^服务)(?:整体|持续|间歇性|处于|可能|为)*不可用", re.I)
SCRAPE_LINK = re.compile(
    r"(?:抓取|up[=为]?[01]?).{0,45}(?:可能|疑似|或许)?与.{0,36}(?:不可达|连接失败|解析失败|503|payment_unavailable).{0,8}(?:相关|有关|同因)",
    re.I,
)


def _named(text, fact):
    return any(value and re.search(r"(?<![A-Za-z0-9_-])" + re.escape(value) + r"(?![A-Za-z0-9_-])", text)
               for value in (fact["request_id"], fact["trace_id"]))


def _has_timing(fact, clause):
    later = re.search(r"晚于|比.+晚|超时后", clause)
    if fact.get("payment_timing") == "matched":
        delta = fact.get("payment_end_minus_timeout_ms")
        if delta is not None:
            return delta > 0
        if not later:
            return True
    # Trace 详情也可独立提供两侧时长。
    spans = [e for e in fact["timeline"] if e["event"] == "server_span"
             and type(e.get("duration_ms")) in (int, float) and e["duration_ms"] >= 0]
    return any(o["service"] == "order" and o["status_code"] == 504
               and p["service"] == "payment" and p["duration_ms"] > o["duration_ms"]
               and (not later or (p["at"] and o["at"] and p["at"] > o["at"]))
               for o in spans for p in spans)


def _availability(records):
    windows = {(r.start, r.end) for r in records if r.service_names == ["payment"]
               and r.kind == "metrics" and r.query.get("metric", "up") == "up"
               and r.observations.get("sample_count", 0) > 0 and r.observations.get("minimum") == 0}
    for r in records:
        if (r.start, r.end) not in windows:
            continue
        if r.service_names == ["order"] and any(
                row.get("event") == "payment_unavailable" for row in r.observations.get("logs", [])):
            return True
        if any(s.get("service_name") == "order" and s.get("error_type") in ("ConnectError", "ConnectTimeout")
               for s in r.observations.get("spans", [])):
            return True
    return False


def _pool_event(clause, candidates, records):
    order = ("order", "payment_db_pool_timeout")
    payment = ("payment", "db_pool_wait_timeout")
    for fact in candidates:
        events = {(e["service"], e["event"]) for e in fact["timeline"]}
        if re.search(r"两端|两侧|双方|双端", clause):
            if {order, payment} <= events:
                return True
        elif "payment_db_pool_timeout" in clause:
            if order in events:
                return True
        elif "db_pool_wait_timeout" in clause:
            if payment in events:
                return True
        elif order in events or payment in events:
            return True
    if re.search(r"两端|两侧|双方|双端|db_pool_wait_timeout|payment_db_pool_timeout", clause):
        return False
    return any("连接池等待超时" in str(s.get("error_summary", ""))
               for r in records if r.kind == "trace" for s in r.observations.get("spans", []))


def _check_numbers(text, records):
    if "展示" not in text and "耗时" not in text:
        return
    logs = [model_evidence(r) for r in records if r.kind == "logs"]
    for service, count in re.findall(r"(order|payment)(?:侧|日志|服务)*展示(?:了)?(\d+)(?=行|/匹配)", text, re.I):
        sizes = {len(e["observations"].get("logs", [])) for e in logs
                 if e["service_names"] == [service.lower()]}
        if int(count) not in sizes:
            raise ValueError("展示行数应取该服务实际展示的日志列表长度，区分返回、匹配和展示行数。")
    # 只检查明确把同一状态码的展示范围推广到更大批次的表述。
    if "耗时" not in text or re.search(r"展示|可见|样本|其中|部分", text):
        return
    match = re.search(r"([一二三四五六七八九十]|\d+)笔[^。；]{0,120}?(?<!\d)([1-5]\d\d)(?!\d)"
                      r"[^。；]{0,25}?耗时约?(\d+(?:\.\d+)?)[~～至–—-](\d+(?:\.\d+)?)(?:毫秒|ms)", text, re.I)
    if not match:
        return
    count, code, lo, hi = match.groups()
    n = int(count) if count.isdecimal() else "零一二三四五六七八九十".index(count)
    services = set(re.findall(r"order|payment", text.lower()))
    for query in computed_facts(logs, {})["log_queries"].values():
        if services and query["service"] not in services:
            continue
        bounds = query.get("visible_duration_ms_by_http", {}).get(code)
        if not bounds or n <= bounds["count"] or not query["display_truncated"]:
            continue
        if abs(float(lo) - bounds["min"]) <= 0.51 and abs(float(hi) - bounds["max"]) <= 0.51:
            raise ValueError(f"该服务 HTTP {code} 仅展示 {bounds['count']} 笔有效耗时。"
                             "将耗时范围限定到展示样本，另述查询状态码总数。")


def check_claim(text, cited, *, normal_check, requests):
    """只读取本条最终引用。摘要由调用方传入报告引用并集。"""
    records = [r for r in cited if r.quality == "observed"]

    def expand_range(match):
        start, end = map(int, match.groups())
        if not 1 <= start <= end <= len(requests):
            raise ValueError("请求编号范围无效，请按本次请求列表核对。")
        # 仅用于判定分句指代，不修改报告原文，也不增加引用。
        return "、".join(f"R{i}" for i in range(start, end + 1))

    def expand(match):
        fact = requests.get(match[0])
        if not fact:
            return match[0]
        return fact["request_id"] or fact["trace_id"]

    text = re.sub(r"(?<![A-Za-z0-9_-])R(\d+)\s*[-–—~～至]\s*R(\d+)(?![A-Za-z0-9_-])",
                  expand_range, text)
    text = re.sub(r"(?<![A-Za-z0-9_-])R[0-9]+(?![A-Za-z0-9_-])", expand, text)
    # 长标识会隔断句型匹配。请求归属仍按原文核对。
    compact = re.sub(r"request_id=[\w-]+、trace_id=[0-9a-fA-F]{32}", "该请求", re.sub(r"\s+", "", text))
    _check_numbers(compact, records)
    for match in SCRAPE_LINK.finditer(compact):
        assertion = re.split(r"[，。；]", compact[:match.end()])[-1]
        if not NEGATION.search(assertion):
            raise ValueError("同窗 up 极值不能证明抓取失败与某笔业务失败相关。保留各自观测，删除关联推测。")
    facts = None
    focus = ""
    for part in re.split(r"([。；;！\n])|[，,]", text):
        if not part:
            continue
        clause = re.sub(r"\s+", "", part)
        if "其余" in part or "其他请求" in part or part in "。；;！\n":
            focus = ""
        if any(_named(part, f) for f in requests.values()):
            focus = part
        if NEGATION.search(clause):
            continue
        if HOLD.search(clause):
            raise ValueError("当前观测不含连接借出和归还记录。删除连接持有者及持有时间推断，只保留请求耗时和等待事件。")
        if UNAVAILABLE.search(clause) and not _availability(records):
            raise ValueError("Payment 服务不可用需引用同窗的业务连接异常和 Payment up=0 样本，仅有抓取失败时收窄表述。")
        if ALL_NORMAL.search(clause):
            normal_check()
        if not any(pattern.search(clause) for pattern in (DELAY, SUCCESS, POOL)):
            continue
        if facts is None:
            facts = list(request_facts(records).values())
        candidates = [f for f in facts if not f["conflict"] and (not focus or _named(focus, f))]
        if DELAY.search(clause) and not any(_has_timing(f, clause) for f in candidates):
            raise ValueError("跨服务延迟判断需在本条引用同请求的 Order 超时和 Payment 响应耗时，或对应的两侧服务端 Span。")
        if (SUCCESS.search(clause) and not re.search(r"支付成功(?:或失败)?(?:仍|尚)?未知", clause)
                and not any(f["payment_terminal_status"] == "SUCCEEDED" for f in candidates)):
            raise ValueError("支付成功须引用同请求的 Payment payment_completed 终态 SUCCEEDED，HTTP 状态不能代替。")
        if POOL.search(clause):
            targets = [f for f in requests.values() if focus and _named(focus, f)]
            if len(targets) > 1:
                for target in targets:
                    matching = [f for f in candidates if any(
                        target[key] and target[key] == f[key] for key in ("request_id", "trace_id"))]
                    if target["conflict"] or not _pool_event(clause, matching, []):
                        raise ValueError("请求范围内每笔都需要对应的连接池等待超时事件，请缩小范围或核对引用。")
            elif not _pool_event(clause, candidates, records):
                raise ValueError("连接池等待超时需要对应的池等待异常事件或 Trace 中的连接池超时错误。")
