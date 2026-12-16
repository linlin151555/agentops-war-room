"""知识评测。保留原报告，人工填写独立标注文件。"""

import argparse
import asyncio
from pathlib import Path
from uuid import uuid4

from agent.config import KNOWLEDGE_MIN_SCORE, MODEL_NAME, PROJECT_ROOT
from agent.knowledge.index import load_index
from agent.scripts.evaluate_week07 import evaluate
from evaluation.metrics import ratio
from evaluation.score import digest, read, require, save


def annotations(report):
    require(report["mode"] == "ask", "纯检索没有回答可标注")
    labels = []
    for case in report["cases"]:
        sources = {h["chunk"]["chunk_id"]: h["chunk"]["text"] for h in case["hits"]}
        labels.append({
            "query": case["query"], "correct": None, "reason": "",
            "answers": [{"text": a["text"], "sources": [sources.get(k) for k in a["chunk_ids"]],
                         "supported_by_source": None} for a in case["answers"]],
        })
    return {"report_hash": digest(report), "labels": labels}


def summarize(report, review=None):
    ask = report["mode"] == "ask"
    if review is not None:
        require(ask and review["report_hash"] == digest(report), "标注与报告不匹配")
        require(len(review["labels"]) == len(report["cases"]), "题数变化")
    known = outside = docs = sections = answered = empty = refusals = fallback = errors = 0
    reciprocal = 0.0
    valid, support, correct = [], [], []
    for i, case in enumerate(report["cases"]):
        label = review["labels"][i] if review else None
        hits = [h["chunk"] for h in case["hits"][:3]]
        status = case["status"]
        errors += status == "error"
        fallback += status == "fallback"
        if case["kind"] == "outside":
            outside += 1
            empty += not hits and status != "error"
            refusals += status in {"no_hits", "insufficient_knowledge"}
        else:
            known += 1
            docs += any(c["doc_id"] == case["expected_doc"] for c in hits)
            rank = next((j for j, c in enumerate(hits, 1)
                         if (c["doc_id"], c["section"]) ==
                         (case["expected_doc"], case["expected_section"])), None)
            if rank:
                sections += 1
                reciprocal += 1 / rank
            answered += status == "answered"
            if ask:
                correct.append((label["correct"] if label else None) if status == "answered" else False)
        if not ask:
            continue
        if label:
            require(label["query"] == case["query"] and len(label["answers"]) == len(case["answers"]),
                    "题目或建议错位")
        allowed = {c["chunk_id"] for c in hits}
        for j, answer in enumerate(case["answers"]):
            ids = answer["chunk_ids"]
            ok = bool(ids) and len(set(ids)) == len(ids) and set(ids) <= allowed
            valid.append(ok)
            if label:
                item = label["answers"][j]
                require(item["text"] == answer["text"], "建议顺序变化")
                vote = item["supported_by_source"]
                require(vote is not True or ok, "无效引用不能判为支持")
                support.append(vote)
            else:
                support.append(None)
    require(all(x is None or type(x) is bool for x in support + correct), "标注必须为布尔或 null")
    checked = [x for x in support if x is not None]
    result = dict(doc_hit_3=ratio(docs, known), section_hit_3=ratio(sections, known),
                  section_mrr_3=reciprocal / known if known else None,
                  outside_empty=ratio(empty, outside), errors=errors)
    if ask:
        result.update(generation=ratio(answered, known), refusal=ratio(refusals, outside),
                      fallback=fallback, valid_citations=ratio(sum(valid), len(valid)),
                      support=ratio(sum(checked), len(checked)), pending=support.count(None),
                      correctness=None if None in correct else ratio(sum(correct), known),
                      pending_questions=correct.count(None))
    return result


async def holdout(ask):
    index = load_index()
    path = Path(__file__).with_name("questions.json")
    available = {(i.chunk.doc_id, i.chunk.section) for i in index.items}
    questions = read(path)
    require(all("outside" in q or (q["doc"], q["section"]) in available for q in questions),
            "预期小节在索引中不存在")
    rows = []
    for q in questions:
        pairs = [("outside", q["outside"])] if "outside" in q else [
            ("direct", q["direct"]), ("rewrite", q["rewrite"])]
        for kind, text in pairs:
            try:
                row = await evaluate(kind, text, q.get("doc"), q.get("section"), ask)
            except Exception as exc:
                row = dict(kind=kind, query=text, status="error", error=type(exc).__name__,
                           expected_doc=q.get("doc"), expected_section=q.get("section"), hits=[], answers=[])
            rows.append(row)
    folder = PROJECT_ROOT / "artifacts/evaluation/knowledge"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"holdout-{uuid4().hex}.json"
    save(target, dict(mode="ask" if ask else "search", cases=rows, top_k=3,
                      dataset_hash=digest(questions), model=index.embedding_model,
                      digest=index.model_digest, min_score=KNOWLEDGE_MIN_SCORE,
                      chat_model=MODEL_NAME if ask else None))
    print(target)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("holdout").add_argument("--ask", action="store_true")
    for action in ("export", "grade"):
        p = sub.add_parser(action)
        p.add_argument("report", type=Path)
        p.add_argument("out", type=Path)
        if action == "grade":
            p.add_argument("--review", type=Path)
    args = parser.parse_args()
    if args.mode == "holdout":
        asyncio.run(holdout(args.ask))
    elif args.mode == "export":
        save(args.out, annotations(read(args.report)))
    else:
        save(args.out, summarize(read(args.report), read(args.review) if args.review else None))


if __name__ == "__main__":
    main()