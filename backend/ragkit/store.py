"""Local document store. The caller supplies trusted workspaces and retrieval scopes."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from . import embedding
from .chunking import chunk_pages
from .extract import extract, page_count

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
 id INTEGER PRIMARY KEY, owner TEXT NOT NULL, series TEXT NOT NULL,
 revision INTEGER NOT NULL, name TEXT NOT NULL, title TEXT NOT NULL,
 kind TEXT NOT NULL, scopes TEXT NOT NULL, attributes TEXT NOT NULL,
 sha TEXT NOT NULL, raw BLOB NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP,
 UNIQUE(owner,series,revision));
CREATE TABLE IF NOT EXISTS chunks(
 id INTEGER PRIMARY KEY, file_id INTEGER REFERENCES files(id), loc TEXT NOT NULL,
 text TEXT NOT NULL, section TEXT NOT NULL DEFAULT '',
 role TEXT NOT NULL DEFAULT 'body', vector BLOB, encoder TEXT);
CREATE INDEX IF NOT EXISTS by_file ON chunks(file_id);
CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(body);
"""
PUBLIC = "@reference"
FIELDS = "id, name, title, kind, revision, scopes, attributes, created, sha"
ACTIVE = """owner IN (?,?) AND NOT EXISTS (
 SELECT 1 FROM files n WHERE n.owner=files.owner AND n.series=files.series
 AND n.revision>files.revision)"""


def words(text):
    for word in re.findall(r"[a-z0-9]+|[一-鿿]+", text.lower()):
        if word.isascii() or len(word) < 2:
            yield word
        else:
            yield from (word[i : i + 2] for i in range(len(word) - 1))


def split(text, size=380, overlap=48):
    """Never cross a physical source location. Prefer complete lines, then sentences."""
    while len(text) > size:
        cut = (
            max(text.rfind(c, size // 2, size) for c in ("\n", "。", ". ")) + 1 or size
        )
        yield text[:cut].strip()
        text = text[max(1, cut - overlap) :]
    if text.strip():
        yield text.strip()


def decode(row):
    record = dict(row)
    for key in ("scopes", "attributes"):
        record[key] = json.loads(record[key])
    return record


class Library:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript(_SCHEMA)
            cols = {
                r["name"] for r in db.execute("PRAGMA table_info(chunks)").fetchall()
            }
            if "section" not in cols:
                db.execute("ALTER TABLE chunks ADD COLUMN section TEXT NOT NULL DEFAULT ''")
            if "role" not in cols:
                db.execute("ALTER TABLE chunks ADD COLUMN role TEXT NOT NULL DEFAULT 'body'")
            db.commit()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def put(
        self,
        owner,
        name,
        raw,
        *,
        title,
        kind,
        scopes,
        attributes=None,
        dense=False,
        overlap=80,
        pages=None,
        force=False,
    ):
        scopes = sorted(set(scopes))
        if not scopes or not name or not title:
            raise ValueError("请填写资料名称和关联范围")
        scope = json.dumps(scopes)
        series = json.dumps([scopes, kind, name])
        sha = hashlib.sha256(raw).hexdigest()
        meta = json.dumps(attributes or {}, sort_keys=True)
        extracted = list(pages) if pages is not None else extract(name, raw)
        chunk_rows, _ = chunk_pages(extracted, kind=kind, size=560, overlap=overlap)
        if not chunk_rows:
            raise ValueError("没有可检索的段落")
        content_sig = (
            hashlib.sha256(
                json.dumps(extracted, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            if pages is not None
            else None
        )
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT id,revision,sha,title,attributes FROM files WHERE owner=? AND series=? ORDER BY revision DESC LIMIT 1",
                (owner, series),
            ).fetchone()
            same_parsed = False
            if (
                not force
                and old
                and (old["sha"], old["title"], old["attributes"])
                == (sha, title, meta)
            ):
                if content_sig is None:
                    same_parsed = True
                else:
                    old_chunks = [
                        (r["loc"], r["text"], r["section"], r["role"])
                        for r in db.execute(
                            "SELECT loc,text,section,role FROM chunks WHERE file_id=? ORDER BY id",
                            (old["id"],),
                        ).fetchall()
                    ]
                    new_chunks = [
                        (c["loc"], c["text"], c["section"], c["role"])
                        for c in chunk_rows
                    ]
                    same_parsed = old_chunks == new_chunks
            if old and same_parsed:
                file_id = old["id"]
            else:
                rev = old["revision"] + 1 if old else 1
                file_id = db.execute(
                    """INSERT INTO files(owner,series,revision,name,title,kind,scopes,attributes,sha,raw)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (owner, series, rev, name, title, kind, scope, meta, sha, raw),
                ).lastrowid
                for c in chunk_rows:
                    key = db.execute(
                        "INSERT INTO chunks(file_id,loc,text,section,role) VALUES(?,?,?,?,?)",
                        (file_id, c["loc"], c["text"], c["section"], c["role"]),
                    ).lastrowid
                    indexed_text = (
                        f"{c['section']}\n{c['text']}" if c["section"] else c["text"]
                    )
                    db.execute(
                        "INSERT INTO terms(rowid,body) VALUES(?,?)",
                        (key, " ".join(words(indexed_text))),
                    )
            if dense:
                pending = db.execute(
                    "SELECT id,text,section FROM chunks WHERE file_id=? AND encoder IS NOT ?",
                    (file_id, embedding.MODEL),
                ).fetchall()
                for start in range(0, len(pending), 12):
                    batch = pending[start : start + 12]
                    vectors = embedding.encode(
                        [
                            "\n".join(x for x in (title, p["section"], p["text"]) if x)
                            for p in batch
                        ]
                    )
                    db.executemany(
                        "UPDATE chunks SET vector=?,encoder=? WHERE id=?",
                        (
                            (v.tobytes(), embedding.MODEL, r["id"])
                            for v, r in zip(vectors, batch, strict=True)
                        ),
                    )
            return file_id

    def catalog(self, owner):
        with closing(self.connect()) as db:
            rows = db.execute(
                f"SELECT {FIELDS} FROM files WHERE {ACTIVE} ORDER BY id DESC",
                (owner, PUBLIC),
            )
            return [decode(r) for r in rows]

    def read(self, owner, file_id, *, original=False):
        with closing(self.connect()) as db:
            row = db.execute(
                f"SELECT {FIELDS},series,owner{',raw' if original else ''} FROM files WHERE id=? AND owner IN (?,?)",
                (file_id, owner, PUBLIC),
            ).fetchone()
            if not row:
                raise LookupError("资料不存在")
            doc = decode(row)
            if not original:
                if doc["name"].lower().endswith(".pdf"):
                    doc["pages"] = page_count(
                        db.execute(
                            "SELECT raw FROM files WHERE id=?", (file_id,)
                        ).fetchone()[0]
                    )
                doc["history"] = [
                    dict(r)
                    for r in db.execute(
                        "SELECT id,revision FROM files WHERE owner=? AND series=? ORDER BY revision DESC",
                        (row["owner"], row["series"]),
                    )
                ]
                doc["parts"] = [
                    dict(r)
                    for r in db.execute(
                        "SELECT id,loc,text FROM chunks WHERE file_id=? ORDER BY id",
                        (file_id,),
                    )
                ]
            doc.pop("series")
            doc.pop("owner")
            return doc
