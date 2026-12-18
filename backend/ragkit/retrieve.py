"""Lexical and optional dense retrieval, scoped before ranking. No application imports."""

from contextlib import closing
from collections import defaultdict

from . import embedding
from .store import words


def retrieve(
    library, owner, query, scope, *, kinds=None, limit=6, dense=True, file_ids=None
):
    docs = {
        d["id"]: d
        for d in library.catalog(owner)
        if scope in d["scopes"]
        and (not kinds or d["kind"] in kinds)
        and (file_ids is None or d["id"] in file_ids)
    }
    if not docs:
        return [], "empty"
    terms = sorted(set(words(query)))
    scores = defaultdict(float)
    mode = "bm25"
    allowed = ",".join("?" for _ in docs)
    with closing(library.connect()) as db:
        if terms:
            match = " OR ".join(f'"{word}"' for word in terms)
            rows = db.execute(
                f"""SELECT c.id FROM terms JOIN chunks c ON c.id=terms.rowid
                WHERE terms MATCH ? AND c.file_id IN ({allowed}) ORDER BY bm25(terms), c.id LIMIT 40""",
                (match, *docs),
            )
            for rank, r in enumerate(rows, 1):
                scores[r[0]] += 1 / (20 + rank)
        if dense:
            rows = db.execute(
                f"SELECT id,vector FROM chunks WHERE file_id IN ({allowed}) AND encoder=?",
                (*docs, embedding.MODEL),
            ).fetchall()
            if rows:
                try:
                    sims = embedding.similarities(query, (r[1] for r in rows))
                except (OSError, ImportError):
                    mode = "bm25-fallback"
                else:
                    mode = "hybrid"
                    for rank, i in enumerate(sims.argsort()[::-1][:40], 1):
                        if sims[i] >= 0.52:
                            scores[rows[i][0]] += 1 / (20 + rank)
        hits = []
        for key in sorted(scores, key=scores.get, reverse=True)[:limit]:
            chunk = dict(
                db.execute(
                    "SELECT id,file_id,loc,text FROM chunks WHERE id=?", (key,)
                ).fetchone()
            )
            doc = docs[chunk["file_id"]]
            hits.append(
                {
                    **chunk,
                    "title": doc["title"],
                    "kind": doc["kind"],
                    "revision": doc["revision"],
                }
            )
        return hits, mode
