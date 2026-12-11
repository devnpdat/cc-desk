#!/usr/bin/env python3
"""Tracing phiên Claude Code: token / thời gian / tool theo từng bước (stdlib).

Đọc file `<session_id>.jsonl` trong ~/.claude/projects/*/ và cho biết tiền đốt ở đâu.
CLI: python3 trace.py <session_id|đường dẫn>
"""
import json
import re
import sys
from collections import Counter, OrderedDict
from datetime import datetime
from pathlib import Path

PROJECTS_DIR = Path.home() / ".claude" / "projects"
SUMMARY_MAX = 120
BIG_RESULT = 20000
BIG_CONTEXT = 60000
BASH_READ_LIMIT = 3
REREAD_LIMIT = 3

_READ_CMD = re.compile(r"^(cat|grep|sed|head|tail|awk|find|ls)\b")
_CD_PREFIX = re.compile(r"^\s*cd\s+(?:\"[^\"]*\"|'[^']*'|[^\s&;]+)\s*(?:&&|;)\s*")
_WRITE_PATTERNS = (
    re.compile(r"<<"),
    re.compile(r"\bpython3?\s+-c\b.*open\([^),]*,\s*(?:mode\s*=\s*)?['\"][wax]b?\+?['\"]", re.S),
    re.compile(r"\bsed\s+(?:-[A-Za-z]*\s+)*-i"),
)


IDLE_GAP_S = 300


def find_session(sid, projects_dir=None):
    """Trả Path tới `<sid>.jsonl` hoặc None."""
    base = Path(projects_dir) if projects_dir else PROJECTS_DIR
    if not sid or "/" in str(sid) or not base.is_dir():
        return None
    for p in sorted(base.glob("*/%s.jsonl" % sid)):
        if p.is_file():
            return p
    return None


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _clip(s, n=SUMMARY_MAX):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _result_len(content):
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for c in content:
            if isinstance(c, dict):
                total += len(c.get("text", "")) if isinstance(c.get("text"), str) else 0
            elif isinstance(c, str):
                total += len(c)
        return total
    return 0


def _describe(name, inp):
    """(summary, file) cho một tool_use."""
    if not isinstance(inp, dict):
        return _clip(inp or ""), None
    if name == "Bash":
        return _clip(inp.get("command", "")), None
    if name == "Read":
        f = inp.get("file_path", "")
        s = f + (" offset=%s" % inp["offset"] if inp.get("offset") else "")
        return _clip(s), f or None
    if name in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
        return _clip(inp.get("file_path", "")), None
    if name in ("Grep", "Glob"):
        return _clip(inp.get("pattern", "")), None
    for k in ("description", "query", "url", "prompt", "command", "pattern", "file_path"):
        if isinstance(inp.get(k), str) and inp[k]:
            return _clip(inp[k]), None
    return _clip(json.dumps(inp, ensure_ascii=False)), None


def _usage_tokens(u):
    if not isinstance(u, dict):
        return 0, 0, 0
    cr = int(u.get("cache_read_input_tokens") or 0)
    cc = int(u.get("cache_creation_input_tokens") or 0)
    inp = int(u.get("input_tokens") or 0)
    return inp + cr + cc, cr, int(u.get("output_tokens") or 0)


def _bash_cmd(summary_cmd):
    return _CD_PREFIX.sub("", summary_cmd, count=1).lstrip()


def _is_bash_write(cmd):
    return any(p.search(cmd) for p in _WRITE_PATTERNS)


def _is_bash_read(cmd):
    c = _bash_cmd(cmd)
    return bool(_READ_CMD.match(c)) and not _is_bash_write(cmd)


def _load(path):
    """Gộp dòng jsonl: messages (theo message.id), kết quả tool, số compaction."""
    msgs = OrderedDict()
    results = {}
    compactions = 0
    model = ""
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return msgs, results, compactions, model
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            t = d.get("type")
            if t == "system" and d.get("subtype") == "compact_boundary":
                compactions += 1
            elif t == "assistant" and isinstance(d.get("message"), dict):
                m = d["message"]
                mid = m.get("id") or "line-%s" % d.get("uuid", len(msgs))
                e = msgs.get(mid)
                if e is None:
                    e = msgs[mid] = {"ts": _ts(d.get("timestamp")), "content": [], "usage": None}
                elif e["ts"] is None:
                    e["ts"] = _ts(d.get("timestamp"))
                if isinstance(m.get("content"), list):
                    e["content"].extend(c for c in m["content"] if isinstance(c, dict))
                u = m.get("usage")
                if isinstance(u, dict) and (
                    e["usage"] is None
                    or int(u.get("output_tokens") or 0) >= int(e["usage"].get("output_tokens") or 0)
                ):
                    e["usage"] = u
                if m.get("model") and m["model"] != "<synthetic>":
                    model = m["model"]
            elif t == "user" and isinstance(d.get("message"), dict):
                c = d["message"].get("content")
                if isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id"):
                            results[b["tool_use_id"]] = results.get(b["tool_use_id"], 0) + _result_len(b.get("content"))
    return msgs, results, compactions, model


def trace(path):
    path = Path(path)
    msgs, results, compactions, model = _load(path)
    steps, files, ctx = [], [], []
    prev_ts = None
    first_ts = last_ts = None
    for e in msgs.values():
        in_t, cache_r, out_t = _usage_tokens(e["usage"])
        if e["usage"] is not None:
            ctx.append(in_t)
        uses = [c for c in e["content"] if c.get("type") == "tool_use"]
        items = [(c.get("name") or "?", c.get("input"), c.get("id")) for c in uses] or [("text", None, None)]
        ts = e["ts"]
        for n, (name, inp, tid) in enumerate(items):
            if name == "text":
                summ, f = "", None
                for c in e["content"]:
                    if c.get("type") == "text" and c.get("text"):
                        summ = _clip(c["text"])
                        break
            else:
                summ, f = _describe(name, inp)
            dt = 0.0
            if ts is not None:
                if prev_ts is not None:
                    dt = max(0.0, round(ts - prev_ts, 2))
                prev_ts = ts
                first_ts = ts if first_ts is None else first_ts
                last_ts = ts
            steps.append({
                "i": len(steps) + 1,
                "ts": ts,
                "dt_s": dt,
                "tool": name,
                "summary": summ,
                "in_tokens": in_t if n == 0 else 0,
                "cache_read": cache_r if n == 0 else 0,
                "out_tokens": out_t if n == 0 else 0,
                "result_chars": results.get(tid, 0) if tid else 0,
            })
            files.append(f)

    by = {}
    for s in steps:
        b = by.setdefault(s["tool"], {"tool": s["tool"], "count": 0, "result_chars": 0, "in_tokens": 0})
        b["count"] += 1
        b["result_chars"] += s["result_chars"]
        b["in_tokens"] += s["in_tokens"]
    by_tool = sorted(by.values(), key=lambda x: (-x["result_chars"], -x["count"]))
    top = sorted(steps, key=lambda s: -s["result_chars"])[:5]
    avg_ctx = int(sum(ctx) / len(ctx)) if ctx else 0
    totals = {
        "steps": len(steps),
        "in_tokens": sum(s["in_tokens"] for s in steps),
        "out_tokens": sum(s["out_tokens"] for s in steps),
        "cache_read": sum(s["cache_read"] for s in steps),
        "result_chars": sum(s["result_chars"] for s in steps),
        "duration_s": round(last_ts - first_ts, 1) if first_ts is not None else 0,
        # thời gian làm việc thật: bỏ các khoảng nghỉ > IDLE_GAP_S (phiên resume sau nhiều giờ/ngày)
        "active_s": round(sum(min(s["dt_s"], IDLE_GAP_S) for s in steps), 1),
        "compactions": compactions,
        "avg_context": avg_ctx,
    }
    return {
        "session_id": path.stem,
        "file": str(path),
        "model": model,
        "steps": steps,
        "totals": totals,
        "by_tool": by_tool,
        "top_results": top,
        "advice": _advice(steps, files, totals),
    }


def _advice(steps, files, totals):
    out = []
    bash_reads = [s for s in steps if s["tool"] == "Bash" and _is_bash_read(s["summary"])]
    if len(bash_reads) > BASH_READ_LIMIT:
        out.append("Bash dùng để đọc/tìm %d lần (cat/grep/sed/head/tail/awk/find/ls): dùng Read/Grep/Glob." % len(bash_reads))
    big = [s for s in steps if s["result_chars"] > BIG_RESULT]
    if big:
        b = max(big, key=lambda s: s["result_chars"])
        more = " (và %d kết quả lớn khác)" % (len(big) - 1) if len(big) > 1 else ""
        out.append("Bước %d (%s %s) trả về %d ký tự: đọc theo offset/limit%s." % (
            b["i"], b["tool"], _clip(b["summary"], 60), b["result_chars"], more))
    if totals["avg_context"] > BIG_CONTEXT:
        out.append("Ngữ cảnh trung bình lớn (%d token/lượt): nên chia phiên / compact." % totals["avg_context"])
    cnt = Counter(f for s, f in zip(steps, files) if s["tool"] == "Read" and f)
    reread = [(f, n) for f, n in cnt.most_common() if n >= REREAD_LIMIT]
    if reread:
        f, n = reread[0]
        more = " (và %d file khác)" % (len(reread) - 1) if len(reread) > 1 else ""
        out.append("Đọc lại %s %d lần%s: giữ nội dung trong ngữ cảnh thay vì Read lại." % (f, n, more))
    writes = [s for s in steps if s["tool"] == "Bash" and _is_bash_write(s["summary"])]
    if writes:
        out.append("Bash ghi file kiểu heredoc / python -c / sed -i %d lần: sửa file bằng Edit/Write." % len(writes))
    return out


def summary(t):
    """Bản rút gọn (không có steps) để trả qua MCP."""
    return {k: v for k, v in t.items() if k != "steps"}


def _main(argv):
    if len(argv) != 2:
        print("Cách dùng: python3 trace.py <session_id|đường dẫn>", file=sys.stderr)
        return 2
    arg = argv[1]
    p = Path(arg).expanduser()
    if not (p.is_file() and p.suffix == ".jsonl"):
        p = find_session(arg)
    if not p:
        print("Không tìm thấy phiên: %s" % arg, file=sys.stderr)
        return 1
    t = trace(p)
    tt = t["totals"]
    print("Phiên %s · %s" % (t["session_id"], t["model"] or "?"))
    print("%d bước · vào %d · ra %d · cache_read %d · %ss · compaction %d · avg ctx %d" % (
        tt["steps"], tt["in_tokens"], tt["out_tokens"], tt["cache_read"], tt["active_s"],
        tt["compactions"], tt["avg_context"]))
    print("\n%4s %6s %9s %7s %9s  %-10s %s" % ("#", "dt(s)", "in", "out", "result", "tool", "tóm tắt"))
    for s in t["steps"]:
        print("%4d %6.1f %9d %7d %9d  %-10s %s" % (
            s["i"], s["dt_s"], s["in_tokens"], s["out_tokens"], s["result_chars"], s["tool"][:10], s["summary"][:70]))
    print("\nTheo tool:")
    for b in t["by_tool"]:
        print("  %-14s x%-4d result %-8d in %d" % (b["tool"], b["count"], b["result_chars"], b["in_tokens"]))
    print("\nLời khuyên:" if t["advice"] else "\nKhông có lời khuyên.")
    for a in t["advice"]:
        print("  - " + a)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
