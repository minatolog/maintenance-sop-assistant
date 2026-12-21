"""Loopback-only demo. Public manuals plus a private, cookie-scoped overlay."""

import hashlib
import os
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import quote

from fastapi import FastAPI, Request, Response, HTTPException, Form, UploadFile, Depends
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ragkit.extract import MAX_FILE, preview
from ragkit.store import Library
from ..config import DATABASE, ROOT, QA_LOG, deepseek_key
from .. import qa_log as query_log
from ..equipment import ask, catalog, SOP, CONTACT, KINDS

UI = ROOT / "frontend"
COOKIE = "equipment_workspace"


class HistoryTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=1500)


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=300)
    code: str | None = Field(default=None, max_length=60)
    history: list[HistoryTurn] = Field(default_factory=list, max_length=12)
    deepseek: bool = False
    generate: bool = False


class Supplier(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    code: str = Field(min_length=1, max_length=60)
    company: str = Field(min_length=1, max_length=100)
    person: str = Field(min_length=1, max_length=60)
    phone: str = Field(pattern=r"^\+?[\d ()-]{5,30}$")
    source: str = Field(min_length=1, max_length=160)


def workspace(request: Request):
    key = request.cookies.get(COOKIE, "")
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise HTTPException(403, "请先打开资料库并允许本机 Cookie。")
    return hashlib.sha256(key.encode()).hexdigest()


def create_app(path=DATABASE, *, dense=True, qa_log=None):
    lib = Library(path)
    app = FastAPI(title="维册 · 设备维保手册与 SOP 查询")
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver", "[::1]"],
    )
    app.mount("/static", StaticFiles(directory=UI), name="static")

    @app.middleware("http")
    async def protect(request: Request, call_next):
        if request.method == "POST":
            if request.headers.get("X-Equipment") != "local":
                return JSONResponse({"detail": "请从本机设备资料页提交。"}, 403)
            length = request.headers.get("content-length", "")
            if not re.fullmatch(r"\d{1,9}", length) or int(length) > MAX_FILE + 65536:
                return JSONResponse({"detail": "单次最多上传 32 MiB。"}, 413)
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    @app.get("/")
    def index():
        return FileResponse(UI / "index.html")

    @app.get("/api/catalog")
    def listing(request: Request, response: Response):
        key = request.cookies.get(COOKIE, "")
        if not re.fullmatch("[a-f0-9]{64}", key):
            key = secrets.token_hex(32)
            response.set_cookie(
                COOKIE, key, httponly=True, samesite="strict", max_age=365 * 86400
            )
        return catalog(lib, hashlib.sha256(key.encode()).hexdigest())

    @app.post("/api/ask")
    def query(body: Question, owner=Depends(workspace)):
        started = time.perf_counter()
        try:
            result = ask(
                lib,
                owner,
                body.question,
                body.code,
                history=[t.model_dump() for t in body.history] or None,
                dense=dense,
                model=os.getenv("EQUIPMENT_LOCAL_MODEL", ""),
                report_key=deepseek_key() if body.deepseek else None,
                answer_key=deepseek_key() if body.generate else None,
            )
        except Exception as exc:
            if qa_log is not None:
                try:
                    query_log.append(
                        qa_log,
                        {
                            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "question": body.question,
                            "state": "error",
                            "error": type(exc).__name__,
                            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                        },
                    )
                except OSError:
                    pass
            raise
        if qa_log is not None:
            asset = result.get("asset") or {}
            generation = result.get("generation") or {}
            try:
                query_log.append(
                    qa_log,
                    {
                        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "question": body.question,
                        "code": asset.get("code") or body.code or "",
                        "state": result.get("state"),
                        "intent": result.get("intent"),
                        "rewrite": result.get("rewrite"),
                        "mode": result.get("mode"),
                        "reranked": result.get("reranked"),
                        "confidence": result.get("confidence"),
                        "retrieval": result.get("retrieval"),
                        "evidence": result.get("evidence"),
                        "hits": [
                            {
                                "id": h.get("id"),
                                "file_id": h.get("file_id"),
                                "loc": h.get("loc"),
                                "title": h.get("title"),
                                "kind": h.get("kind"),
                                "rerank_score": h.get("rerank_score"),
                                "group_score": h.get("group_score"),
                                "expanded": h.get("expanded"),
                            }
                            for h in (result.get("hits") or [])
                        ],
                        "method": result.get("method"),
                        "report_available": bool(result.get("report_available")),
                        "generation_error": result.get("generation_error"),
                        "generation": (
                            {
                                "model": generation.get("model"),
                                "tokens": generation.get("tokens"),
                                "citations": generation.get("citations"),
                            }
                            if generation
                            else None
                        ),
                        "answer": result.get("text"),
                        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                    },
                )
            except OSError:
                pass
        return result

    @app.post("/api/supplier")
    def register(body: Supplier, owner=Depends(workspace)):
        if (
            body.code not in [a["code"] for a in catalog(lib, owner)["assets"]]
            or len(re.sub(r"\D", "", body.phone)) < 5
        ):
            raise HTTPException(422, "请检查设备和电话。")
        content = f"{body.company}\n{body.person}\n{body.phone}\n来源　{body.source}"
        key = lib.put(
            owner,
            "维保联系人.txt",
            content.encode(),
            title=body.company,
            kind=CONTACT,
            scopes=[body.code],
            attributes=body.model_dump(),
        )
        return {"id": key}

    @app.post("/api/files")
    def upload(
        file: UploadFile,
        code: str = Form(max_length=60),
        kind: str = Form(),
        name: str = Form("", max_length=80),
        brand: str = Form("", max_length=80),
        approved: bool = Form(False),
        owner=Depends(workspace),
    ):
        code = code.strip().upper()
        filename = (file.filename or "").strip()
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,59}", code) or kind not in KINDS:
            raise HTTPException(422, "请填写准确的型号及资料类别。")
        if (
            not filename
            or len(filename) > 180
            or re.search(r"[/\\\x00-\x1f]", filename)
        ):
            raise HTTPException(422, "文件名称无效。")
        if kind == SOP and not approved:
            raise HTTPException(422, "仅可登记已经现场负责人确认的 SOP。")
        known = next(
            (a for a in catalog(lib, owner)["assets"] if a["code"] == code), None
        )
        if not known and not name.strip():
            raise HTTPException(422, "新型号需要设备名称。")
        attrs = dict(
            name=known["name"] if known else name.strip(),
            brand=known["brand"] if known else brand.strip(),
        )
        try:
            raw = file.file.read(MAX_FILE + 1)
            options = dict(
                title=filename.rsplit(".", 1)[0],
                kind=kind,
                scopes=[code],
                attributes=attrs,
                overlap=0 if kind == SOP else 48,
            )
            try:
                key = lib.put(owner, filename, raw, **options, dense=dense)
            except (ImportError, OSError):
                key = lib.put(owner, filename, raw, **options)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"id": key}

    def get(owner, key, original=False):
        try:
            return lib.read(owner, key, original=original)
        except LookupError as exc:
            raise HTTPException(404, "没有这份资料。") from exc

    @app.get("/api/files/{key}")
    def document(key: int, owner=Depends(workspace)):
        return get(owner, key)

    @app.get("/api/files/{key}/original")
    def original(key: int, owner=Depends(workspace)):
        doc = get(owner, key, True)
        return Response(
            doc["raw"],
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(doc["name"])
            },
        )

    @app.get("/api/files/{key}/pages/{page}")
    def page_image(key: int, page: int, owner=Depends(workspace)):
        doc = get(owner, key, True)
        if not doc["name"].lower().endswith(".pdf"):
            raise HTTPException(404, "此文件没有 PDF 页面。")
        try:
            return Response(preview(doc["raw"], page, 1300), media_type="image/png")
        except ValueError as exc:
            raise HTTPException(404, "页码无效。") from exc

    return app


app = create_app(qa_log=QA_LOG)
