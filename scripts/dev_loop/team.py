"""Repository-local dispatch and per-turn receipts. Only 'send' uses the network."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from dispatch import ROOT, dispatch, write
from meter import build, render

RUNS = ROOT / "tmp/dev_loop/runs"


def valid(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value or ""):
        raise ValueError("无法定位会话或轮次")
    return value


def session_log(thread):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    logs = list((home / "sessions").rglob(f"rollout-*-{valid(thread)}.jsonl"))
    if len(logs) != 1:
        raise ValueError(
            "找不到唯一 Codex 日志，请使用 --turn 指定本次独立编号，用量记为未知"
        )
    return logs[0]


def latest(log):
    turn = None
    with log.open("rb") as f:
        for line in f:
            if b"task_started" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if (
                row.get("type") == "event_msg"
                and row["payload"].get("type") == "task_started"
            ):
                turn = row["payload"].get("turn_id")
    return valid(turn)


def calls(folder):
    return [
        json.loads(p.read_text(encoding="utf8"))
        for p in sorted(folder.glob("call-*.json"))
    ]


def receipt(folder, log):
    report = build(log, folder.name, calls(folder))
    review = folder / "review.md"
    note = review.read_text(encoding="utf8") if review.exists() else "未登记开发验收。"
    write(
        folder / "usage.md",
        render(report) + f"\n轮次 `{folder.name}`\n\n" + note + "\n",
    )
    return report


def watch(folder, log, seconds=180):
    """The last assistant message is metered after the last synchronous tool call."""
    deadline = time.monotonic() + seconds
    stamp = None
    while time.monotonic() < deadline:
        current = log.stat().st_size
        if stamp != current:
            state = receipt(folder, log)["state"]
            if state in ("final", "aborted") or latest(log) != folder.name:
                break
            stamp = current
        time.sleep(1)


def schedule(folder, log, state):
    if not log or state in ("final", "aborted"):
        return
    subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "--turn",
            folder.name,
            "watch",
            str(log),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env={
            k: v
            for k, v in os.environ.items()
            if k in ("PATH", "HOME", "LANG", "SYSTEMROOT")
        },
    )


def finish(folder, adopted, reason, verified):
    if not verified.strip() or not (adopted or reason or "").strip():
        raise ValueError("请记录实际分工和复验依据")
    if not (folder / "task.md").is_file():
        raise ValueError("请先 start 登记计划")
    evidence = []
    for call in calls(folder):
        if call.get("kind") != "dev" or not call.get("proposal_sha256"):
            continue
        file = folder / f"proposal-{valid(call['id'])}.md"
        if hashlib.sha256(file.read_bytes()).hexdigest() != call["proposal_sha256"]:
            raise ValueError("候选回执已变更，请复核原件")
        evidence.append(call["id"])
    if adopted and not evidence:
        raise ValueError("没有可核对的 DeepSeek 开发回执。请先派工，或如实登记例外")
    line = (
        ("DeepSeek 采纳范围　" + adopted)
        if adopted
        else ("未采纳或未派工原因　" + reason)
    )
    write(
        folder / "review.md",
        f"## 开发验收\n\n{line}\n\nCodex 复验　{verified}\n\n有效候选数 {len(evidence)}\n",
    )


def stop(event):
    # Never copy assistant messages or other transcript contents into the task directory.
    turn = valid(event.get("turn_id"))
    log = session_log(event.get("session_id"))
    folder = RUNS / turn
    folder.mkdir(parents=True, exist_ok=True)
    report = receipt(folder, log)
    unreviewed = (folder / "task.md").exists() and not (folder / "review.md").exists()
    message = event.get("last_assistant_message") or ""
    missing = message and not re.search(r"token|用量|占比|usage\.md", message, re.I)
    if not event.get("stop_hook_active") and (unreviewed or missing):
        return {
            "decision": "block",
            "reason": "本轮缺少验收或用量说明。开发任务按 WORKFLOW.md 检查 team.py finish 回执，纯问答只用 team.py usage。请按用户的输出要求报告双方 token 占比。",
        }
    schedule(folder, log, report["state"])
    return {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--turn", help="回放指定轮次，或日志不可用时使用独立任务编号")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("start").add_argument("plan")
    sub.add_parser("send", help="从标准输入读已审阅的脱敏派工单并发给 DeepSeek")
    record = sub.add_parser(
        "record", help="登记其他实际调用的 usage，标准输入只收 usage JSON 或 null"
    )
    record.add_argument("kind", choices=["dev", "product"])
    record.add_argument("id", type=valid)
    end = sub.add_parser("finish")
    g = end.add_mutually_exclusive_group(required=True)
    g.add_argument("--adopted")
    g.add_argument("--reason")
    end.add_argument("--verified", required=True)
    sub.add_parser("usage")
    sub.add_parser("stop")
    sub.add_parser("watch").add_argument("log", type=Path)
    a = parser.parse_args()
    if a.action == "stop":
        try:
            result = stop(json.load(sys.stdin))
        except (ValueError, OSError):
            result = {"systemMessage": "本轮计量日志不可用，不能确认最终占比。"}
        print(json.dumps(result, ensure_ascii=False))
        return
    if a.action == "watch":
        return watch(RUNS / valid(a.turn), a.log)
    try:
        log = session_log(os.getenv("CODEX_THREAD_ID"))
    except ValueError:
        if not a.turn:
            raise
        log = None
    folder = RUNS / (valid(a.turn) if a.turn else latest(log))
    folder.mkdir(parents=True, exist_ok=True)
    plan = folder / "task.md"
    if a.action == "start":
        if not a.plan.strip():
            raise ValueError("需要明确计划和分工")
        with plan.open("x", encoding="utf8") as f:
            f.write(a.plan + "\n")
        print(folder)
        return
    if a.action == "send":
        if not plan.exists() or (folder / "review.md").exists():
            raise ValueError("先开工登记，已验收任务不能追加派工")
        return dispatch(folder, sys.stdin.read())
    if a.action == "record":
        data = json.load(sys.stdin)
        if data is not None:
            if not isinstance(data, dict):
                raise ValueError("需要 usage 对象或 null")
            details = data.get("prompt_tokens_details")
            if isinstance(details, dict):
                data.setdefault("prompt_cache_hit_tokens", details.get("cached_tokens"))
            data = {
                k: v
                for k, v in data.items()
                if type(v) is int
                and k
                in (
                    "total_tokens",
                    "prompt_tokens",
                    "completion_tokens",
                    "prompt_cache_hit_tokens",
                )
            }
        file = folder / f"call-{a.id}.json"
        with file.open("x", encoding="utf8") as f:
            json.dump(dict(id=a.id, kind=a.kind, usage=data), f)
        return
    if a.action == "finish":
        finish(folder, a.adopted, a.reason, a.verified)
    report = receipt(folder, log)
    print(render(report), folder / "usage.md")
    if not a.turn:
        schedule(folder, log, report["state"])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from None
