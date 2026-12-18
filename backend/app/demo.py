"""Replay the rooftop scenario in an empty temporary library. No cloud call by default."""

import argparse
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from ragkit.store import Library, PUBLIC
from .cli import import_manuals
from .config import deepseek_key
from .equipment import ask


def run(lib, folder, dense, live):
    print("1 · 从空库导入，按物理页切片")
    import_manuals(lib, folder, dense)
    with closing(lib.connect()) as db:
        n, vectors = db.execute("SELECT count(*),count(vector) FROM chunks").fetchone()
    print(f"2 · 索引完成，共 {n} 段，{vectors} 个本地向量")
    question = "天台传感器坏了"
    first = ask(lib, "demo", question, dense=dense)
    print("3 ·", question, "→", first["text"], first["choices"])
    if first["state"] != "choose" or "HSH-E" not in first["choices"]:
        raise SystemExit("未能正确区分型号")
    print("4 · 演示假设铭牌确认为 HSH-E")
    result = ask(
        lib,
        "demo",
        question,
        "HSH-E",
        dense=dense,
        report_key=deepseek_key() if live else None,
    )
    print("5 ·", result["mode"], "召回后筛选的公开证据")
    if not result.get("report_available") or (dense and result["mode"] != "hybrid"):
        raise SystemExit("请核对手册版本与本机索引")
    for i, h in enumerate(result["hits"], 1):
        parts = lib.read(PUBLIC, h["file_id"])["parts"]
        if not any(
            p["id"] == h["id"] and p["loc"] == h["loc"] and h["text"] in p["text"]
            for p in parts
        ):
            raise SystemExit("引文与原始片段不符")
        print(
            f"[{i}] {h['title']} · {h['loc']} · 片段 {h['id']}",
            h["text"].replace("\n", ""),
        )
    if live:
        if result["method"] != "deepseek":
            raise SystemExit(
                "未获得通过校验的回答，原因 "
                + result.get("generation_error", "unknown")
            )
        g = result["generation"]
        print("6 ·", g["model"], g["tokens"], "tokens，引用", g["citations"])
        print(g["answer"])
    else:
        print("6 · 本次离线运行，添加 --live 才会请求 DeepSeek")
    print("7 · 本地登记核对")
    print(result["text"])
    maker = result["asset"]["maker"]
    print(maker["title"], maker["phone"], maker["source"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument(
        "--dense", action="store_true", help="使用本机 BGE 向量与全文混合检索"
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="将标准化报修问题与公开摘录发给 DeepSeek，会产生 API 用量",
    )
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        run(Library(Path(tmp) / "demo.sqlite"), args.folder, args.dense, args.live)
