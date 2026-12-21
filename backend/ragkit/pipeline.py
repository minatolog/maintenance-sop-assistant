# backend/ragkit/pipeline.py
"""检索编排：BM25 + Embedding → RRF 融合 → Cross-Encoder 重排 → 上下文补全。"""
from __future__ import annotations

import math
from contextlib import closing

from ragkit import embedding, rerank as _rerank
from ragkit.context import build_context
from ragkit.store import words

_RRF_K = 60
_DENSE_THRESHOLD = 0.52
_FIELDS = "id, file_id, loc, text, encoder, vector"
_FRONT_MATTER_MARKERS = ("版权所有", "原稿说明", "保留所有权利", "本手册随每种新型号提供")


def _rrf(ranked_lists, k: int = _RRF_K) -> list[tuple[int, float]]:
    """多路有序 id 列表融合：score = sum(1/(k+rank))，rank 从 1 起；同分按 id 升序。"""
    score: dict[int, float] = {}
    for ranked in ranked_lists:
        for rank, cid in enumerate(ranked, start=1):
            score[int(cid)] = score.get(int(cid), 0.0) + 1.0 / (k + rank)
    return sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))


def _bm25_ids(db, terms: list[str], file_ids: list[int], recall_limit: int) -> list[int]:
    if not terms or not file_ids:
        return []
    match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
    marks = ",".join("?" * len(file_ids))
    sql = (
        "SELECT c.id AS cid FROM terms JOIN chunks c ON c.id = terms.rowid "
        f"WHERE terms MATCH ? AND c.file_id IN ({marks}) "
        "ORDER BY bm25(terms), c.id LIMIT ?"
    )
    rows = db.execute(sql, [match, *file_ids, recall_limit]).fetchall()
    return [int(r["cid"]) for r in rows]


def _dense_ids(db, query: str, file_ids: list[int], recall_limit: int):
    if not file_ids:
        return []
    marks = ",".join("?" * len(file_ids))
    rows = db.execute(
        f"SELECT {_FIELDS} FROM chunks WHERE encoder = ? AND file_id IN ({marks}) "
        "AND vector IS NOT NULL",
        [embedding.MODEL, *file_ids],
    ).fetchall()
    if not rows:
        return []
    vecs = [r["vector"] for r in rows]
    sims = embedding.similarities(query, vecs)
    scored = [(float(s), int(r["id"])) for r, s in zip(rows, sims)]
    scored = [p for p in scored if not math.isnan(p[0]) and p[0] >= _DENSE_THRESHOLD]
    scored.sort(key=lambda p: (-p[0], p[1]))
    return [cid for _, cid in scored[:recall_limit]]


def _catalog_files(library, owner, scope, kinds, file_ids) -> list[dict]:
    docs = []
    for d in library.catalog(owner):
        if scope is not None and scope not in (d.get("scopes") or []):
            continue
        if kinds is not None and d.get("kind") not in kinds:
            continue
        if file_ids is not None and d.get("id") not in file_ids:
            continue
        docs.append(d)
    return docs


def search(
    library, owner, scope, *,
    lexical_query: str,
    semantic_query: str | None = None,
    rerank_query: str | None = None,
    kinds=None,
    dense: bool = True,
    limit: int = 3,
    file_ids=None,
    recall_limit: int = 40,
    rerank_limit: int = 20,
    rerank: bool = True,
) -> dict:
    empty = {
        "hits": [], "mode": "empty", "reranked": False, "confidence": None,
        "trace": {"bm25": 0, "dense": 0, "fused": 0, "groups": 0},
    }
    docs = _catalog_files(library, owner, scope, kinds, file_ids)
    if not docs or limit <= 0:
        return empty
    doc_ids = [int(d["id"]) for d in docs]
    by_id = {int(d["id"]): d for d in docs}
    terms = list(dict.fromkeys(words(lexical_query or "")))
    dense_error = False

    with closing(library.connect()) as db:
        bm25 = _bm25_ids(db, terms, doc_ids, recall_limit)
        dense_ids: list[int] = []
        if dense:
            q = semantic_query or lexical_query or ""
            try:
                dense_ids = _dense_ids(db, q, doc_ids, recall_limit)
            except (ImportError, OSError):
                dense_error = True
                dense_ids = []
        fused = _rrf([bm25, dense_ids])
    trace = {"bm25": len(bm25), "dense": len(dense_ids), "fused": len(fused), "groups": 0}
    if not fused:
        empty["trace"] = trace
        if dense_error:
            empty["mode"] = "bm25-fallback"
        return empty

    bm25_rank = {cid: i for i, cid in enumerate(bm25, start=1)}
    dense_rank = {cid: i for i, cid in enumerate(dense_ids, start=1)}
    top = fused[: max(0, rerank_limit)]
    with closing(library.connect()) as db:
        marks = ",".join("?" * len(top))
        rows = db.execute(
            "SELECT id, file_id, loc, text, section, role FROM chunks WHERE id IN (" + marks + ")",
            [cid for cid, _ in top],
        ).fetchall()
    rowmap = {int(r["id"]): r for r in rows}
    hits: list[dict] = []
    for cid, score in top:
        r = rowmap.get(cid)
        if r is None:
            continue
        d = by_id.get(int(r["file_id"]), {})
        hits.append({
            "id": cid, "file_id": int(r["file_id"]), "loc": r["loc"], "text": r["text"],
            "section": r["section"] or "", "role": r["role"] or "body",
            "title": d.get("title") or d.get("name"), "kind": d.get("kind"),
            "revision": d.get("revision"),
            "bm25_rank": bm25_rank.get(cid), "dense_rank": dense_rank.get(cid),
            "rrf_score": score,
        })

    reranked = False
    confidence = None
    if rerank and hits:
        q = rerank_query or semantic_query or lexical_query or ""
        texts = [
            "\n".join(x for x in (h.get("title"), h.get("section"), h.get("text")) if x)
            for h in hits
        ]
        try:
            sc = _rerank.scores(q, texts)
            if len(sc) == len(hits):
                for h, s in zip(hits, sc):
                    h["rerank_score"] = float(s)
                hits.sort(key=lambda h: (-h["rerank_score"], h["rrf_score"] * -1, h["id"]))
                reranked = True
        except Exception:
            reranked = False

    groups = build_context(library, hits, limit=limit)
    if reranked:
        for g in groups:
            vals = [h.get("rerank_score", 0.0) for h in hits
                    if h.get("file_id") == g["file_id"] and h.get("loc") == g["loc"]]
            if vals:
                g["rerank_score"] = max(vals)
                # 一页有多个高分片段时，比单看最高分更能代表该页的相关性。
                score = sum(sorted(vals, reverse=True)[:2])
                # 降权入库标记为扉页/前言（front_matter）的页面，避免挤占故障表/步骤页的靠前排序。
                txt = str(g.get("text") or "")
                if g.get("role") == "front_matter" or any(m in txt for m in _FRONT_MATTER_MARKERS):
                    score *= 0.60
                g["group_score"] = score
        groups.sort(key=lambda g: -g.get("group_score", 0.0))
        scores = [g.get("rerank_score") for g in groups if g.get("rerank_score") is not None]
        confidence = max(scores) if scores else None

    trace["groups"] = len(groups)
    if not groups:
        mode = "empty"
    elif dense_error:
        mode = "bm25-fallback"
    elif dense_ids:
        mode = "hybrid"
    else:
        mode = "bm25"
    return {"hits": groups, "mode": mode, "reranked": reranked,
            "confidence": confidence, "trace": trace}
