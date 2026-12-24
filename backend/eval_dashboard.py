"""Local, single-worker viewer and launcher for eval_golden.py."""
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from threading import Lock, Thread
from typing import Literal
from uuid import uuid4

from eval_catalog import document_labels, load_dataset

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from starlette.middleware.trustedhost import TrustedHostMiddleware

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "evaluation/runs"
ENGINE = ROOT / "backend/tests/eval_golden.py"
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])
lock = Lock()
job = {"status": "idle"}


def read_summary(path):
    source = path / "summary.json"
    if path.is_symlink() or source.is_symlink():
        raise ValueError
    data = json.loads(source.read_text(encoding="utf8"))
    if not isinstance(data, dict) or not isinstance(data.get("overall"), dict):
        raise ValueError
    return data


@app.get("/api/runs")
def runs():
    items = []
    skipped = 0
    for path in RUNS.iterdir() if RUNS.exists() else []:
        if not path.is_dir():
            continue
        try:
            summary = read_summary(path)
            modified = (path / "summary.json").stat().st_mtime
        except (OSError, ValueError):
            skipped += 1
            continue
        items.append(dict(id=path.name, modified=modified, count=summary["overall"].get("count")))
    return dict(items=sorted(items, key=lambda x: -x["modified"]), skipped=skipped)


@app.get("/api/runs/{name}")
def detail(name: str, cases: bool = True):
    path = RUNS / name
    if path.parent != RUNS or name in (".", ".."):
        raise HTTPException(404)
    try:
        summary = read_summary(path)
    except (OSError, ValueError):
        raise HTTPException(404, "汇总不存在或无法解析")
    records = {}
    warnings = []
    for filename in ("predictions.jsonl", "scored.jsonl"):
        source = path / filename
        try:
            if source.is_symlink():
                raise ValueError
            for line in source.read_text(encoding="utf8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                    raise ValueError
                records.setdefault(row["id"], {}).update(row)
        except (OSError, ValueError):
            warnings.append(filename + " 缺失或损坏，部分字段可能不可用")
    if len(records) != summary["overall"].get("count"):
        warnings.append("明细数量与汇总不一致")
    ids = sorted(records)
    return dict(summary=summary, ids=ids, warnings=warnings,
                rows=[records[i] for i in ids] if cases else [])


def datasets():
    for base in (ROOT / "data", ROOT / "evaluation"):
        for path in sorted(base.rglob("*.json*")):
            if (path.suffix not in {".json", ".jsonl"} or path.name == "qa_log.jsonl"
                    or "runs" in path.parts or path.is_symlink() or not path.is_file()
                    or not path.resolve().is_relative_to(base.resolve())):
                continue
            try:
                rows = load_dataset(path)
            except (OSError, ValueError):
                continue
            if rows and any("golden_evidence" in r or "target_doc" in r for r in rows):
                yield str(path.relative_to(ROOT)), document_labels(path, rows)


@app.get("/api/datasets")
def catalog():
    from collections import Counter
    return [dict(name=name, count=len(labels), documents=Counter(labels.values()))
            for name, labels in datasets()]


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["one", "doc09", "all", "document"]
    dataset: str | None = None
    document: str | None = None
    mode: Literal["local", "dense", "live"]


def selection(options):
    if not options.dataset and options.scope != "document":
        return []
    for name, labels in datasets():
        if name != options.dataset:
            continue
        args = ["--dataset", str(ROOT / name)]
        if options.scope == "document":
            ids = [key for key, doc in labels.items() if doc == options.document]
            if not ids or any(key.startswith("-") for key in ids):
                raise HTTPException(422, "文档不存在或题号以短横线开头")
            args.extend(["--ids", *ids])
        return args
    raise HTTPException(422, "题集不可用，请重新打开新建评测")


def execute(path, options, selected):
    args = [sys.executable, "-u", str(ENGINE), "--exp", path.name, "--out-dir", str(RUNS)]
    args += {"one": ["--limit", "1"], "doc09": ["--doc09"], "all": [], "document": []}[options.scope]
    args += selected
    args += {"local": ["--bm25", "--skip-judge"], "dense": ["--skip-judge"],
             "live": ["--live"]}[options.mode]
    try:
        # Keep model output, keys and exception details off the web interface.
        with (path / "engine.log").open("wb") as log:
            subprocess.run(args, cwd=ROOT / "backend", stdout=log,
                           stderr=subprocess.STDOUT, check=True)
        read_summary(path)
        status = "done"
    except (OSError, ValueError, subprocess.SubprocessError):
        status = "failed"
    with lock:
        job["status"] = status


@app.post("/api/jobs", status_code=202)
def start(options: Options, request: Request):
    if (request.headers.get("origin") != str(request.base_url).rstrip("/")
            or request.headers.get("x-eval") != "start"):
        raise HTTPException(403, "仅允许本机同源启动")
    with lock:
        if job["status"] == "running":
            raise HTTPException(409, "已有评测正在运行")
        selected = selection(options)
        path = RUNS / (datetime.now().strftime("web_%Y%m%d_%H%M%S_") + uuid4().hex[:6])
        path.mkdir(parents=True)
        job.update(status="running", id=path.name)
        Thread(target=execute, args=(path, options, selected), daemon=True).start()
        return job.copy()


@app.get("/api/jobs")
def progress():
    with lock:
        result = job.copy()
    if "id" in result:
        path = RUNS / result["id"]
        try:
            result["total"] = len(json.loads((path / "config.json").read_text())["case_ids"])
        except (OSError, ValueError, KeyError):
            result["total"] = None
        for key in ("predictions", "scored"):
            try:
                result[key] = (path / (key + ".jsonl")).read_bytes().count(b"\n")
            except OSError:
                result[key] = 0
    return result


app.mount("/", StaticFiles(directory=ROOT / "frontend/evaluation", html=True))

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8022)
