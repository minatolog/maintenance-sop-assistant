# backend/ragkit/rerank.py
"""本地 Cross-Encoder 重排器（BAAI/bge-reranker-base，离线缓存加载）。"""
from __future__ import annotations

import threading
from functools import lru_cache

MODEL = "BAAI/bge-reranker-base"
_BATCH = 10
_MAX_LENGTH = 384
_LOCK = threading.Lock()


@lru_cache(maxsize=1)
def _load():
    """延迟加载 tokenizer 与模型；失败时抛 ImportError/OSError 给上层。"""
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    tok = AutoTokenizer.from_pretrained(MODEL, local_files_only=True)
    model = AutoModelForSequenceClassification.from_pretrained(
        MODEL, local_files_only=True, use_safetensors=True
    )
    model.eval()
    with _LOCK:
        try:
            torch.set_num_threads(min(4, torch.get_num_threads()))
        except Exception:
            pass
    return tok, model


def scores(query: str, texts: list[str]) -> list[float]:
    """返回每个 (query, text) 的相关概率，长度与 texts 相同，顺序不变。"""
    if not texts:
        return []
    tok, model = _load()
    import torch

    out: list[float] = []
    q = (query or "").strip()
    pairs = [(q, (t or "").strip()) for t in texts]
    with torch.inference_mode():
        for i in range(0, len(pairs), _BATCH):
            batch = pairs[i : i + _BATCH]
            # 空 query 或空 text 明确记 0.0；仍参与批处理会失真，故单独处理。
            valid = [p for p in batch if p[0] and p[1]]
            probs: list[float] = [0.0] * len(batch)
            if valid:
                enc = tok(
                    [p[0] for p in valid],
                    [p[1] for p in valid],
                    padding=True,
                    truncation=True,
                    max_length=_MAX_LENGTH,
                    return_tensors="pt",
                )
                logits = model(**enc).logits.view(-1)
                conf = torch.sigmoid(logits).tolist()
                it = iter(conf)
                for j, p in enumerate(batch):
                    if p[0] and p[1]:
                        probs[j] = float(next(it))
            out.extend(probs)
    return out
