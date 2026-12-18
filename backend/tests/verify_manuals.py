"""Exercise the real repository-local library, without adding test data to it."""

import argparse
import hashlib
from contextlib import closing

from app.config import DATABASE, CATALOG
from app.equipment import ask
from ragkit.store import Library, PUBLIC


def verify(folder, dense):
    lib = Library(DATABASE)
    docs = lib.catalog(PUBLIC)
    assert len(docs) == len(CATALOG["sources"]) == 4
    for doc in docs:
        raw = (folder / doc["name"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == doc["sha"]
        assert lib.read(PUBLIC, doc["id"], original=True)["raw"] == raw
    with closing(lib.connect()) as db:
        total, vectors = db.execute(
            "SELECT count(*),count(vector) FROM chunks WHERE file_id IN (SELECT id FROM files WHERE owner=?)",
            (PUBLIC,),
        ).fetchone()
        assert total and (not dense or vectors == total)
    print(
        "Verified source bytes", len(docs), "passages", total, "dense vectors", vectors
    )
    for question, expected, page in [
        ("HSH-E 防护等级", "IP 65", 1),
        ("HSH-S 防护等级", "IP 67", 1),
        ("霍尼韦尔 HSH-S 的防护等级是多少？", "IP 67", 1),
        ("HSH-E 温度测量范围", "-40 ℃ 至 60 ℃", 1),
        ("HSH-S 响应时间", "30 秒", 1),
        ("CR 泵故障", "核实", 15),
        ("格兰富水泵保养", "核实", 14),
    ]:
        result = ask(lib, "check", question, dense=dense)
        hit = result["hits"][0]
        assert result["state"] == "answer", (question, result["state"], result["text"])
        assert result["mode"] in ({"hybrid", "bm25", "bm25-fallback"} if dense else {"bm25"})
        assert result["reranked"] == dense
        if dense:
            assert hit["loc"] == f"第 {page} 页", (question, hit["loc"])
        else:
            # Without the dense model the reranker is not available; a matching
            # page still has to be among the returned evidence pages.
            assert any(h["loc"] == f"第 {page} 页" for h in result["hits"]), (
                question,
                [h["loc"] for h in result["hits"]],
            )
        assert expected in result["text"], (
            question,
            result["text"],
            hit["loc"],
        )
        if result.get("ref"):
            ref_hit = next(h for h in result["hits"] if h["id"] == result["ref"])
            assert result["text"] in ref_hit["text"]
        matched = next(
            (h for h in result["hits"] if h["loc"] == f"第 {page} 页"), hit
        )
        print(question, result["mode"], matched["title"], matched["loc"])
    for q in [
        "消防栓怎么用",
        "HSH-X 供应商",
        "天台传感器坏了",
        "HSH-E SOP",
        "HSH-E支持太空漫游吗",
        "HSH-E 传感器的保修期多久？",
    ]:
        reply = ask(lib, "check", q, dense=dense)
        assert reply["state"] in ("choose", "missing") and not reply.get("ref"), q
    for q, phone in [
        ("HSH-EM2A售后电话", "400 120 1787"),
        ("格兰富客服", "400 920 6655"),
    ]:
        a = ask(lib, "check", q, dense=dense)["asset"]
        assert a["maker"]["phone"] == phone and a["supplier"] is None
    print("Six no-answer / clarification cases and two manufacturer lookups passed")


if __name__ == "__main__":
    from pathlib import Path

    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--dense", action="store_true")
    args = parser.parse_args()
    verify(args.folder, args.dense)
