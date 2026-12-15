"""第 7 周检索评测。默认只检索，显式加 --ask 才调用聊天模型。"""

import argparse
import asyncio
import json
from time import perf_counter

from agent.config import KNOWLEDGE_MIN_SCORE, MODEL_NAME, PROJECT_ROOT
from agent.knowledge.index import load_index
from agent.knowledge.rag import ask_runbooks
from agent.knowledge.search import search_runbooks
from agent.schemas import now_utc
from agent.storage import json_bytes, write_atomic


CASES = PROJECT_ROOT / "evaluation/week07/questions.json"
OUTPUT = PROJECT_ROOT / "artifacts/evaluation/week07"


def questions():
    for case in json.loads(CASES.read_text(encoding="utf-8-sig")):
        if "outside" in case:
            yield "outside", case["outside"], None, None
        else:
            for kind in ("direct", "rewrite"):
                yield kind, case[kind], case["doc"], case["section"]


async def evaluate(kind, query, doc, section, ask):
    started = perf_counter()
    result = await ask_runbooks(query, 3) if ask else search_runbooks(query, 3)
    elapsed = round((perf_counter() - started) * 1000, 1)
    hits = result.hits
    status = result.status if ask else ("retrieved" if hits else "no_hits")
    row = {
        "kind": kind, "query": query, "expected_doc": doc, "expected_section": section,
        "elapsed_ms": elapsed, "status": status, "message": result.message,
        "hits": [hit.model_dump(mode="json") for hit in hits],
    }
    if doc:
        row["doc_hit"] = any(h.chunk.doc_id == doc for h in hits)
        row["section_hit"] = any(
            (h.chunk.doc_id, h.chunk.section) == (doc, section) for h in hits
        )
    else:
        row["empty_retrieval"] = not hits
        if ask:
            row["correct_refusal"] = status in {"no_hits", "insufficient_knowledge"}

    if ask:
        allowed = {h.chunk.chunk_id for h in hits}
        row["answers"] = [
            {
                **item.model_dump(),
                "ids_valid": bool(item.chunk_ids) and set(item.chunk_ids) <= allowed,
                # 引用存在不代表语义得到支持，留给人工对照 hits[].chunk.text。
                "supported_by_source": None,
            }
            for item in result.answers
        ]
    return row


def summarize(rows):
    known = [r for r in rows if r["kind"] != "outside"]
    outside = [r for r in rows if r["kind"] == "outside"]
    return {
        "known": len(known),
        "document_hit_at_3": sum(r["doc_hit"] for r in known),
        "section_hit_at_3": sum(r["section_hit"] for r in known),
        "outside": len(outside),
        "outside_empty": sum(r["empty_retrieval"] for r in outside),
        "correct_refusal": sum(r["correct_refusal"] for r in outside) if "answers" in rows[0] else None,
        "fallback": sum(r["status"] == "fallback" for r in rows),
        "answered_known": sum(r["status"] == "answered" for r in known),
        "mean_ms": round(sum(r["elapsed_ms"] for r in rows) / len(rows), 1),
    }


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ask", action="store_true", help="有命中时调用配置的聊天模型，可能产生费用")
    args = parser.parse_args()
    index = load_index()
    started = now_utc()
    mode = "ask" if args.ask else "search"
    cases = list(questions())
    if not cases:
        raise SystemExit("评测题集为空")
    available = {(item.chunk.doc_id, item.chunk.section) for item in index.items}
    for _, _, doc, section in cases:
        if doc and (doc, section) not in available:
            raise SystemExit(f"预期来源不存在，请先核对手册版本和题集：{doc} / {section}")

    rows = []
    for case in cases:
        row = await evaluate(*case, args.ask)
        rows.append(row)
        if row["expected_doc"]:
            ok = row["section_hit"] and (not args.ask or row["status"] == "answered")
        else:
            ok = row["correct_refusal"] if args.ask else row["empty_retrieval"]
        print(f"{'OK' if ok else 'CHECK'} {row['kind']} {row['status']} {row['query']}")

    summary = summarize(rows)
    report = {
        "started_utc": started.isoformat(), "mode": mode, "top_k": 3,
        "min_score": KNOWLEDGE_MIN_SCORE, "model": index.embedding_model,
        "digest": index.model_digest, "index_created_at": index.created_at,
        "chat_model": MODEL_NAME if args.ask else None, "summary": summary, "cases": rows,
    }
    OUTPUT.mkdir(parents=True, exist_ok=True)
    path = OUTPUT / f"{mode}-{started:%Y%m%dT%H%M%S%fZ}.json"
    write_atomic(path, json_bytes(report))
    print(f"文档命中 {summary['document_hit_at_3']}/{summary['known']}，"
          f"小节命中 {summary['section_hit_at_3']}/{summary['known']}，"
          f"库外零命中 {summary['outside_empty']}/{summary['outside']}，"
          f"平均耗时 {summary['mean_ms']} ms")
    if args.ask:
        print(f"库外拒答 {summary['correct_refusal']}/{summary['outside']}，"
              f"库内生成回答 {summary['answered_known']}/{summary['known']}，"
              f"降级 {summary['fallback']} 次。请人工核对 supported_by_source。")
    print(path)


if __name__ == "__main__":
    asyncio.run(main())
