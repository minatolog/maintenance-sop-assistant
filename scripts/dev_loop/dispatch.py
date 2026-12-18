"""One deliberate development API call. Responses are candidates, never commands."""

import hashlib
import json
import os
from pathlib import Path
import re
import uuid

ROOT = Path(__file__).resolve().parents[2]


def write(path, content):
    tmp = path.with_name("." + uuid.uuid4().hex)
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def save(path, data):
    write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def key():
    if "DEEPSEEK_API_KEY" in os.environ:
        return os.environ["DEEPSEEK_API_KEY"].strip()
    env = ROOT / ".env"
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "DEEPSEEK_API_KEY":
                return value.strip().strip("'\"")
    return ""


def dispatch(folder, brief):
    import httpx

    workflow = (ROOT / "WORKFLOW.md").read_text(encoding="utf-8")
    secret = key()
    if not secret or not brief.strip() or not workflow.strip():
        raise SystemExit("缺少密钥、任务或开发纲领，未发出请求")
    prompt = workflow + "\n\n---\n\n" + brief
    if secret in prompt or re.search(
        r"sk-[\w-]{12,}|BEGIN [\w ]*PRIVATE KEY|(?i:Bearer\s+[\w.-]{12,}|(?:API_KEY|PASSWORD|ACCESS_TOKEN)\s*=\s*\S{8,})",
        prompt,
    ):
        raise SystemExit("材料中可能有凭据，未发送。请先脱敏")
    ident = uuid.uuid4().hex
    ledger = folder / f"call-{ident}.json"
    candidate = folder / f"proposal-{ident}.md"
    record = dict(
        id=ident,
        kind="dev",
        usage=None,
        prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
    )
    save(ledger, record)
    try:
        response = httpx.post(
            "https://api.deepseek.com/chat/completions",
            headers={"Authorization": "Bearer " + secret},
            json={
                "model": "deepseek-flash",
                "messages": [
                    {
                        "role": "system",
                        "content": "你是指定开发执行者。遵照随附流程和任务单交付待复核的实现与测试。无本地执行权限，明确未执行项，不派工。",
                    },
                    {"role": "user", "content": prompt},
                ],
                "thinking": {"type": "disabled"},
                "max_tokens": 8192,
            },
            trust_env=False,
            timeout=180,
        )
        response.raise_for_status()
        raw = response.json()
        record["usage"] = raw.get("usage")
        save(ledger, record)
        choice = raw["choices"][0]
        text = choice["message"]["content"]
        if (
            choice["finish_reason"] != "stop"
            or not isinstance(text, str)
            or not text.strip()
        ):
            raise SystemExit("回复为空或截断，已保留用量，不计为交付")
    except (
        httpx.HTTPError,
        ValueError,
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
    ):
        raise SystemExit(
            "DeepSeek 请求未完成。已登记尝试，无有效读数时用量未知"
        ) from None
    write(candidate, text)
    record["proposal_sha256"] = hashlib.sha256(candidate.read_bytes()).hexdigest()
    save(ledger, record)
    print(candidate)
    print("本次总 token", (record["usage"] or {}).get("total_tokens", "未知"))
