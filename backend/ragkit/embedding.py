"""Optional local encoder. No remote model loading, telemetry or document transfer."""

from functools import lru_cache
from threading import Lock

MODEL = "BAAI/bge-small-zh-v1.5"
_lock = Lock()


@lru_cache(maxsize=1)
def _load():
    import torch
    from transformers import AutoModel, AutoTokenizer

    torch.set_num_threads(min(4, torch.get_num_threads()))
    tokenizer = AutoTokenizer.from_pretrained(MODEL, local_files_only=True)
    model = AutoModel.from_pretrained(
        MODEL, local_files_only=True, use_safetensors=True
    )
    return tokenizer, model.eval()


def encode(texts):
    import torch

    with _lock, torch.inference_mode():
        tokenizer, model = _load()
        inputs = tokenizer(
            texts, padding=True, truncation=True, max_length=512, return_tensors="pt"
        )
        hidden = model(**inputs).last_hidden_state[:, 0]
        return torch.nn.functional.normalize(hidden, dim=1).cpu().numpy().astype("<f4")


def similarities(query, vectors):
    import numpy as np

    q = encode(["为这个句子生成表示以用于检索相关文章：" + query])[0]
    matrix = np.frombuffer(b"".join(vectors), dtype="<f4").reshape(-1, len(q))
    return matrix @ q
