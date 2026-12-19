"""纯统计函数，只接收评分侧的逐轮记录。"""

from collections import Counter, defaultdict
from statistics import median


def ratio(n, d):
    return {"n": n, "d": d, "rate": n / d if d else None}


def summarize(rows):
    n = len(rows)
    done = [r for r in rows if r["status"] == "completed"]
    pending = sum(r["passed"] is None for r in rows)
    passed = sum(r["passed"] is True for r in rows)
    diagnosed = [r for r in done if r["conclusion"] == "likely_cause"]
    times = [r["seconds"] for r in rows if r.get("seconds") is not None]
    tokens = [r["input_tokens"] + r["output_tokens"] for r in rows
              if r.get("input_tokens") is not None and r.get("output_tokens") is not None]
    checks = [v for r in rows for v in r["support"]]
    reviewed = [v for v in checks if v is not None]
    by_case = defaultdict(list)
    for row in rows:
        by_case[row["case"]].append(row)
    triples = [g for g in by_case.values() if len(g) == 3 and {r["trial"] for r in g} == {1, 2, 3}]
    complete = [g for g in triples if all(r["passed"] is not None for r in g)]
    first = [r for r in rows if r["trial"] == 1]
    kind = rows[0]["kind"]
    result = {
        "planned": n, "statuses": dict(Counter(r["status"] for r in rows)),
        "pending": pending, "confirmed_passes": passed,
        "success": None if pending else ratio(passed, n),
        "first_success": None if any(r["passed"] is None for r in first)
                         else ratio(sum(r["passed"] is True for r in first), len(first)),
        "citation_integrity": ratio(sum(r["valid"] for r in rows), sum(r["refs"] for r in rows)),
        "support": ratio(sum(reviewed), len(reviewed)), "unreviewed_claims": len(checks)-len(reviewed),
        "tool_failure": ratio(sum(r["failed_tools"] for r in rows), sum(r["attempts"] for r in rows)),
        "empty_results": sum(r["empty"] for r in rows),
        "high_confidence_failed_runs": sum(bool(r.get("high_confidence")) and r["passed"] is False for r in done),
        "timeouts": sum(r["status"] == "timed_out" for r in rows),
        "budget_violations": sum(r.get("stop_reason") == "budget_violation" for r in rows),
        "repeat_candidates": sum(r.get("repeat_candidates", 0) for r in rows),
        "trace_gaps": sum(r["trace_gap"] for r in rows),
        "budget_denials": sum(r["denied"] for r in rows),
        "median_seconds": median(times) if times else None, "missing_seconds": n-len(times),
        "tokens_known": sum(tokens), "missing_token_runs": n-len(tokens),
        "tokens_per_success": sum(tokens)/passed if passed and not pending and len(tokens) == n else None,
        "model_calls_known": sum(r.get("model_calls") or 0 for r in rows),
        "unknown_model_calls": sum(r.get("model_calls") is None for r in rows),
        "fault_exposed_runs": sum(bool(r["faults"]) for r in rows),
        "coverage_of_signals": ratio(sum(r["covered"] is True for r in done),
                                     sum(r["covered"] is not None for r in done)),
    }
    if kind == "fault":
        result.update(
            coverage=ratio(len(diagnosed), n),
            selective_accuracy=None if any(r["passed"] is None for r in diagnosed)
                               else ratio(sum(r["passed"] is True for r in diagnosed), len(diagnosed)),
            incomplete_triples=len(triples)-len(complete),
            pass_at_3=ratio(sum(any(r["passed"] for r in g) for g in complete), len(complete)),
            pass_all_3=ratio(sum(all(r["passed"] for r in g) for g in complete), len(complete)),
        )
    elif kind in {"normal", "limited"}:
        result["false_alarm" if kind == "normal" else "unsupported_diagnosis"] = ratio(len(diagnosed), n)
    if kind == "failure":
        result.update(success=None, first_success=None, tokens_per_success=None,
                      controlled_failure=ratio(sum(r["handled"] is True for r in rows),
                                               sum(r["handled"] is not None for r in rows)))
    return result


def aggregate(rows):
    groups = defaultdict(list)
    for r in rows:
        groups[(r["group"], r["method"])].append(r)
    return {f"{group}/{method}": summarize(items)
            for (group, method), items in sorted(groups.items())}


def paired(rows):
    """配对计数顺序为左胜、右胜、同过、同败、不可比。"""
    from itertools import combinations

    methods = ("rule", "single", "multi")
    index = {(r["group"], r["case"], r["trial"], r["method"]): r for r in rows}
    results = defaultdict(Counter)
    for (group, case, trial, method), row in index.items():
        if row["kind"] == "failure":
            continue
        for a, b in combinations(methods, 2):
            if method != a or (group, case, trial, b) not in index:
                continue
            x, y = (index[group, case, trial, m]["passed"] for m in (a, b))
            if None in (x, y):
                key = "pending"
            elif x == y:
                key = "both" if x else "neither"
            else:
                key = a if x else b
            results[f"{group}/{a}-{b}"][key] += 1
    return dict(results)


def contrasts(rows):
    index = {(r["case"], r["method"]): r for r in rows if r["group"].startswith("replay/")}
    pairs = [("cf01", "p1"), ("cf01", "p2"), ("cf00", "cf02"), ("cf00", "cf03")]
    result = []
    for a, b in pairs:
        for method in ("rule", "single", "multi"):
            x, y = index.get((a, method)), index.get((b, method))
            if not x or not y:
                continue
            if b.startswith("p") and x["data_hash"] != y["data_hash"]:
                raise ValueError("扰动组的遥测数据不一致")
            same = None
            if x.get("review") and y.get("review") and None not in (x["passed"], y["passed"]):
                same = x["review"]["diagnosis"] == y["review"]["diagnosis"]
            result.append(dict(pair=[a, b], method=method, same_label=same,
                               passed=[x["passed"], y["passed"]]))
    return result
