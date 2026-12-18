import json
from pathlib import Path

FIELDS = ("input", "output", "total", "cached", "net")


def _empty():
    return {k: None for k in FIELDS}


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _usage(info):
    if not isinstance(info, dict):
        return None
    u = info.get("total_token_usage")
    if not isinstance(u, dict):
        return None
    vals = {}
    for key, name in (
        ("input_tokens", "input"),
        ("output_tokens", "output"),
        ("total_tokens", "total"),
    ):
        v = u.get(key)
        if not _int(v):
            return None
        vals[name] = v
    c = u.get("cached_input_tokens")
    vals["cached"] = c if _int(c) else None
    return vals


def _sub(a, b):
    out = {k: a[k] - b[k] for k in ("input", "output", "total")}
    if a["cached"] is None or b["cached"] is None:
        out["cached"] = None
    else:
        out["cached"] = a["cached"] - b["cached"]
    if out["cached"] is not None and out["cached"] > out["input"]:
        out["cached"] = None
    out["net"] = None if out["cached"] is None else out["total"] - out["cached"]
    return out


def _codex(session, turn_id):
    unknown = {"state": "unknown", "usage": _empty()}
    if session is None:
        return unknown
    try:
        fh = Path(session).open(encoding="utf-8")
    except OSError:
        return unknown
    with fh:
        started = False
        prior_task = False
        base = None
        last = None
        state = "preview"
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("type") != "event_msg":
                continue
            p = obj.get("payload")
            if not isinstance(p, dict):
                continue
            t = p.get("type")
            if not started:
                if t == "task_started":
                    if p.get("turn_id") == turn_id:
                        started = True
                    else:
                        prior_task = True
                elif t == "token_count":
                    v = _usage(p.get("info"))
                    if v is not None:
                        base = v
                continue
            if t == "task_started":
                break
            if t == "task_complete" and p.get("turn_id") == turn_id:
                state = "final"
                break
            if t == "turn_aborted" and p.get("turn_id") == turn_id:
                state = "aborted"
                break
            if t == "token_count":
                v = _usage(p.get("info"))
                if v is None:
                    continue
                prev = last or base
                if prev is not None and any(
                    v[k] < prev[k] for k in ("input", "output", "total")
                ):
                    return unknown
                if (
                    v["cached"] is not None
                    and prev is not None
                    and prev["cached"] is not None
                    and v["cached"] < prev["cached"]
                ):
                    return unknown
                last = v
    if not started or last is None:
        return unknown
    if base is None:
        if prior_task:
            return unknown
        base = {"input": 0, "output": 0, "total": 0, "cached": 0}
    diff = _sub(last, base)
    if any(diff[k] < 0 for k in ("input", "output", "total")):
        return unknown
    if diff["cached"] is not None and diff["cached"] < 0:
        return unknown
    return {"state": state, "usage": diff}


def _sum_usage(calls, kind):
    seen = set()
    acc = {"input": 0, "output": 0, "total": 0, "cached": 0}
    known = True
    for c in calls or []:
        if not isinstance(c, dict):
            continue
        if c.get("kind") != kind:
            continue
        cid = c.get("id")
        if cid in seen:
            continue
        seen.add(cid)
        u = c.get("usage")
        if not isinstance(u, dict):
            known = False
            continue
        p = u.get("prompt_tokens")
        o = u.get("completion_tokens")
        t = u.get("total_tokens")
        if not _int(t):
            known = False
            continue
        acc["total"] += t
        for field, value in (("input", p), ("output", o)):
            if not _int(value):
                acc[field] = None
            elif acc[field] is not None:
                acc[field] += value
        cache = u.get("prompt_cache_hit_tokens")
        if cache is None:
            d = u.get("prompt_tokens_details")
            if isinstance(d, dict):
                cache = d.get("cached_tokens")
        if not _int(cache) or cache > t or (_int(p) and cache > p):
            acc["cached"] = None
        elif acc["cached"] is not None:
            acc["cached"] += cache
    if not known:
        return _empty()
    if acc["cached"] is None:
        acc["net"] = None
    else:
        acc["net"] = acc["total"] - acc["cached"]
    return acc


def _shares(a, b, key):
    if a[key] is None or b[key] is None:
        return None
    total = a[key] + b[key]
    if total <= 0:
        return None
    return {
        "codex": round(a[key] * 100.0 / total, 2),
        "deepseek": round(b[key] * 100.0 / total, 2),
    }


def build(session, turn_id, calls):
    codex = _codex(session, turn_id)
    dev = _sum_usage(calls, "dev")
    prod = _sum_usage(calls, "product")
    cu = codex["usage"]
    combined = {
        key: None if dev[key] is None or prod[key] is None else dev[key] + prod[key]
        for key in FIELDS
    }
    return {
        "state": codex["state"],
        "codex": cu,
        "deepseek": dev,
        "product": prod,
        "combined": combined,
        "all_shares": _shares(cu, combined, "total"),
        "all_net_shares": _shares(cu, combined, "net"),
        "shares": _shares(cu, dev, "total"),
        "net_shares": _shares(cu, dev, "net"),
    }


def _fmt(v):
    return "未知" if v is None else str(v)


def _row(name, d):
    return "| {} | {} | {} | {} | {} | {} |".format(
        name,
        _fmt(d["input"]),
        _fmt(d["output"]),
        _fmt(d["total"]),
        _fmt(d["cached"]),
        _fmt(d["net"]),
    )


def render(report):
    state = report.get("state", "unknown")
    label = {
        "final": "完成（final）",
        "preview": "进行中（preview）",
        "aborted": "中断（aborted）",
    }.get(state, "未知")
    lines = ["## 协作统计", "", "状态为 {}".format(label), ""]
    lines.append("| 角色 | 输入 | 输出 | 总量 | 缓存 | 净值 |")
    lines.append("|---|---|---|---|---|---|")
    lines.append(_row("Codex", report["codex"]))
    lines.append(_row("DeepSeek 开发", report["deepseek"]))
    lines.append(_row("已登记的产品调用（单列）", report["product"]))
    lines.append("")
    metrics = [("开发总量", "shares"), ("开发扣除双方缓存", "net_shares")]
    if report["product"]["total"] != 0:
        metrics.extend(
            [
                ("含产品实测总量", "all_shares"),
                ("含产品实测扣除双方缓存", "all_net_shares"),
            ]
        )
    for title, key in metrics:
        s = report.get(key)
        if s is None:
            lines.append("- {} 占比未知".format(title))
        else:
            lines.append(
                "- {}　Codex {}% / DeepSeek {}%".format(
                    title, s["codex"], s["deepseek"]
                )
            )
    lines.append("")
    lines.append("以上为 token 统计，非费用，也不等同于工作量。")
    if state != "final":
        lines.append("本轮未完成，数据不完整。")
    return "\n".join(lines) + "\n"
