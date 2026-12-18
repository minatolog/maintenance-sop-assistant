"""Run the equipment RAG evaluation set.

Examples (from backend/):
  python tests/evaluate_rag.py                 # local retrieval/refusal checks only
  python tests/evaluate_rag.py --live          # also call DeepSeek for answer accuracy
  python tests/evaluate_rag.py --live --limit 5 --json /tmp/report.json
"""

import argparse
import json
import re
import sys
import time
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.config import DATABASE, deepseek_key  # noqa: E402
from app.equipment import ask  # noqa: E402
from ragkit.store import Library  # noqa: E402


def normalize(text):
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    value = value.translate(str.maketrans({"−": "-", "–": "-", "—": "-", "－": "-"}))
    value = value.replace("·", "").replace("•", "")
    return re.sub(r"\s+", "", value)


def matches_source(hit, source):
    if not hit:
        return False
    title = source.get("title") or ""
    page = source.get("page")
    if title and title not in (hit.get("title") or ""):
        return False
    if page is not None:
        loc = hit.get("loc") or ""
        if loc != f"第 {page} 页" and f"第 {page} 页" not in loc:
            return False
    return True


def read_cases(path, limit=None):
    cases = []
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                cases.append(json.loads(line))
    return cases[:limit] if limit else cases


def evaluate(cases, *, live, dense, db_path):
    library = Library(db_path)
    key = deepseek_key() if live else None
    if live and not key:
        raise SystemExit("未配置 DEEPSEEK_API_KEY，--live 无法运行")
    results = []
    for index, case in enumerate(cases, 1):
        question = case["question"]
        started = time.perf_counter()
        result = ask(library, "evaluation", question, dense=dense, answer_key=key)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        hits = result.get("hits") or []
        generation = result.get("generation") or {}
        text = result.get("text") or ""
        if live:
            answer_ok = result.get("state") == "answer"
            terms_ok = all(normalize(t) in normalize(text) for t in case.get("terms", []))
            cited = []
            for citation in generation.get("citations") or []:
                if 1 <= citation <= len(hits):
                    cited.append(hits[citation - 1])
            citation_ok = any(
                matches_source(hit, source)
                for hit in cited
                for source in case.get("sources", [])
            )
            passed = answer_ok and terms_ok and citation_ok
            detail = "answer=%s terms=%s citation=%s" % (answer_ok, terms_ok, citation_ok)
        else:
            # Without the model, check retrieval/refusal only.
            retrieval_ok = any(
                matches_source(hit, source)
                for hit in hits
                for source in case.get("sources", [])
            )
            if case["type"] == "answer":
                passed = result.get("state") == "answer" and retrieval_ok
                detail = "state=%s retrieval=%s" % (result.get("state"), retrieval_ok)
            else:
                passed = result.get("state") in case.get("states", ["missing"])
                detail = "state=%s" % result.get("state")
        if case["type"] == "refuse":
            passed = result.get("state") in case.get("states", ["choose", "missing"])
            detail = "state=%s" % result.get("state")
        retrieval_ok = any(
            matches_source(hit, source)
            for hit in hits
            for source in case.get("sources", [])
        ) if case["type"] == "answer" else None
        usage = generation.get("usage") or {}
        record = {
            "id": case["id"],
            "question": question,
            "type": case["type"],
            "passed": bool(passed),
            "detail": detail,
            "state": result.get("state"),
            "intent": result.get("intent"),
            "method": result.get("method"),
            "generation_error": result.get("generation_error"),
            "text": text,
            "citations": generation.get("citations") or [],
            "retrieval_ok": retrieval_ok,
            "latency_ms": latency_ms,
            "tokens": generation.get("tokens") or 0,
            "usage": usage,
            "hits": [
                {"id": h.get("id"), "title": h.get("title"), "loc": h.get("loc")}
                for h in hits
            ],
        }
        results.append(record)
        print(
            "%s %-18s %-8s %s | %s | tokens=%s"
            % (
                "PASS" if passed else "FAIL",
                case["id"],
                result.get("state"),
                result.get("intent") or "",
                detail,
                record["tokens"],
            )
        )
        if not passed:
            print("  Q:", question)
            print("  A:", text[:500].replace("\n", " "))
            print("  hits:", [(h.get("loc"), h.get("title")) for h in hits])
            if record["generation_error"]:
                print("  gen_error:", record["generation_error"])

    answers = [r for r in results if r["type"] == "answer"]
    refusals = [r for r in results if r["type"] == "refuse"]
    answer_pass = sum(r["passed"] for r in answers)
    refusal_pass = sum(r["passed"] for r in refusals)
    total = len(results)
    passed = answer_pass + refusal_pass
    total_tokens = sum(int(r.get("tokens") or 0) for r in results)
    summary = {
        "live": live,
        "dense": dense,
        "total": total,
        "passed": passed,
        "overall_accuracy": round(passed / total, 4) if total else 0,
        "answer_total": len(answers),
        "answer_passed": answer_pass,
        "answer_accuracy": round(answer_pass / len(answers), 4) if answers else 0,
        "refusal_total": len(refusals),
        "refusal_passed": refusal_pass,
        "refusal_accuracy": round(refusal_pass / len(refusals), 4) if refusals else 0,
        "retrieval_recall": round(
            sum(bool(r["retrieval_ok"]) for r in answers) / len(answers), 4
        )
        if answers
        else 0,
        "total_tokens": total_tokens,
        "cases": results,
    }
    print("\n" + json.dumps({k: v for k, v in summary.items() if k != "cases"}, ensure_ascii=False))
    return summary, 0 if passed == total else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cases",
        type=Path,
        default=ROOT / "evaluation" / "equipment" / "qa_cases.jsonl",
        help="evaluation JSONL",
    )
    parser.add_argument("--live", action="store_true", help="call DeepSeek for answers")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--db", type=Path, default=DATABASE)
    parser.add_argument("--bm25", action="store_true", help="disable dense + reranker")
    parser.add_argument("--json", type=Path, default=None, help="write the full report")
    args = parser.parse_args()
    cases = read_cases(args.cases, args.limit)
    summary, code = evaluate(
        cases, live=args.live, dense=not args.bm25, db_path=args.db
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    raise SystemExit(code)


if __name__ == "__main__":
    main()
