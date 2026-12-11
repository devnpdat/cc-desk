"""Chép lời các đoạn mic_/app_ đã ghi xong bằng whisper.cpp, gộp theo thời gian thực -> transcript.md"""
import json, os, re, subprocess, sys, time
from datetime import datetime, timedelta
from pathlib import Path
D = Path(sys.argv[1]); FINAL = "--final" in sys.argv
CUTOFF = time.strftime("%Y%m%d-%H%M%S")  # --final: chỉ đoạn bắt đầu trước lúc dừng
(D / "tmp").mkdir(exist_ok=True)
M = Path(__file__).resolve().parent / "models"
PROMPT = os.environ.get("MEETING_PROMPT", "Họp nhóm phần mềm: API, payload, Jira, MR, CI, UAT, deploy, hoàn tiền, hoá đơn, trả hàng.")  # từ vựng gợi ý cho whisper
LABEL = {"mic": "Anh", "app": "Họp"}
JUNK = re.compile(r"subscribe|đăng ký kênh|ghiền mì gõ|lalaschool|la la school|theo dõi và ủng hộ|video hấp dẫn|cảm ơn các bạn đã xem", re.I)
TS = re.compile(r"\[(\d+):(\d+):(\d+\.\d+) --> [^\]]+\]\s*(.*)")
store = D / "segments.jsonl"; done = D / ".done"

def finished(stream):
    files = sorted(D.glob(f"{stream}_*.wav"))
    if FINAL and not (D / ".running").exists():  # đã dừng ghi hẳn
        return [f for f in files if f.stem.split("_", 1)[1] < CUTOFF]
    return files[:-1]   # file mới nhất còn đang ghi

def claim(f):  # mỗi đoạn chỉ 1 tiến trình được chép
    try: os.close(os.open(D / "tmp" / f"claim_{f.name}", os.O_CREAT | os.O_EXCL)); return True
    except FileExistsError: return False

def run(f):
    out = subprocess.run(["whisper-cli", "-m", str(M / "ggml-large-v3-turbo.bin"), "-l", "vi", "--vad", "-vm", str(M / "ggml-silero-v5.1.2.bin"),
                          "--prompt", PROMPT, "-mc", "0", "-np", "-f", str(f)], capture_output=True, text=True, timeout=600).stdout
    t0 = datetime.strptime(f.stem.split("_", 1)[1], "%Y%m%d-%H%M%S")
    for line in out.splitlines():
        m = TS.match(line.strip())
        if not m: continue
        text = m.group(4).strip()
        if not text or JUNK.search(text): continue
        t = t0 + timedelta(hours=int(m.group(1)), minutes=int(m.group(2)), seconds=float(m.group(3)))
        yield {"t": t.isoformat(timespec="seconds"), "src": f.name.split("_")[0], "text": text, "f": f.name}

def render():
    raw = [json.loads(l) for l in store.read_text().splitlines() if l] if store.exists() else []
    segs = sorted({(s["t"], s["src"], s["text"]): s for s in raw}.values(), key=lambda s: s["t"])
    out, last_min, last_src = [f"# Transcript {D.name}\n"], None, None
    prev = {}
    for s in segs:
        if prev.get(s["src"]) == s["text"]: continue   # chặn lặp câu (lỗi whisper)
        prev[s["src"]] = s["text"]
        hm = s["t"][11:16]
        if hm != last_min: out.append(f"\n### {hm}"); last_min, last_src = hm, None
        out.append(f"- **{LABEL.get(s['src'], s['src'])}:** {s['text']}")
        last_src = s["src"]
    (D / "transcript.md").write_text("\n".join(out) + "\n")

while True:
    seen = set(done.read_text().split()) if done.exists() else set()
    new = [f for s in ("app", "mic") for f in finished(s) if f.name not in seen]
    for f in new:
        if not claim(f): continue
        try:
            segs = list(run(f))
            keep = [l for l in (store.read_text().splitlines() if store.exists() else []) if l and json.loads(l).get("f") != f.name]
            store.write_text("".join(l + "\n" for l in keep) + "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in segs))
            with done.open("a") as fh: fh.write(f.name + "\n")
            print(time.strftime("%T"), "xong", f.name, flush=True)
        except Exception as e:
            (D / "tmp" / f"claim_{f.name}").unlink(missing_ok=True)  # cho phép thử lại
            print(time.strftime("%T"), "LỖI", f.name, e, flush=True)
    if new: render()
    if FINAL: render(); break
    time.sleep(20)
