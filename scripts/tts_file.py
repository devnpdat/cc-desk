#!/usr/bin/env python3
"""Đọc một file văn bản bằng TTS đã cấu hình trong CC Desk (config.json → tasks.tts) và xuất ra mp3.

Cách dùng (chạy trong thư mục cc-desk):
    python3 scripts/tts_file.py tts-out/PROJ-123-thuyet-trinh.txt
Tuỳ chọn:  --voice Kore   --out duong/dan.mp3   --workers 2
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import providers  # noqa: E402


def split_paragraphs(text, limit):
    """Cắt theo đoạn văn để chỗ ngắt giữa các đoạn audio rơi vào chỗ nghỉ tự nhiên."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        if cur and len(cur) + len(p) + 2 > limit:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    return chunks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("--out")
    ap.add_argument("--voice")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--chunk", type=int, help="số ký tự mỗi request (mặc định theo config, 1400)")
    a = ap.parse_args()

    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    t = cfg["tasks"]["tts"]
    prov = providers.make(t["provider"], cfg["providers"][t["provider"]])
    voice = a.voice or t.get("voice")
    limit = a.chunk or int(t.get("chunk_chars") or 1400)

    src = Path(a.input)
    chunks = split_paragraphs(src.read_text(encoding="utf-8"), limit)
    print(f"TTS: {t['provider']} / {t['model']} / giọng {voice} — {len(chunks)} đoạn", flush=True)

    cache = src.parent / f".{src.stem}.cache"
    cache.mkdir(exist_ok=True)
    retryable = r"HTTP (429|500|502|503|504)|kết nối|không trả về audio|SAFETY|timed out"

    def tts_once(text, label):
        for attempt in range(4):
            try:
                return prov.tts(t["model"], text, voice)
            except Exception as e:  # noqa: BLE001
                if attempt == 3 or "per day" in str(e) or not re.search(retryable, str(e)):
                    raise
                wait = 5 * (attempt + 1)
                print(f"  … {label} lỗi tạm ({str(e)[:70]}), thử lại sau {wait}s", flush=True)
                time.sleep(wait)

    def tts_split(text, label):
        """Thử cả đoạn; vẫn lỗi thì chia đôi theo câu và đọc từng nửa."""
        try:
            return tts_once(text, label)
        except Exception:  # noqa: BLE001
            parts = re.split(r"(?<=[.!?])\s+", text)
            if len(parts) < 2:
                raise
            mid = len(parts) // 2
            print(f"  … {label}: chia đôi để đọc lại", flush=True)
            a_pcm, rate = tts_split(" ".join(parts[:mid]), label + "a")
            b_pcm, _ = tts_split(" ".join(parts[mid:]), label + "b")
            return a_pcm + b"\x00\x00" * int(rate * 0.3) + b_pcm, rate

    def speak(i_c):
        i, c = i_c
        f = cache / f"{i:03d}.wav"
        if f.exists():
            with wave.open(str(f)) as w:
                print(f"  ✓ đoạn {i + 1}/{len(chunks)} (cache)", flush=True)
                return w.readframes(w.getnframes()), w.getframerate()
        pcm, rate = tts_split(c, f"đoạn {i + 1}")
        with wave.open(str(f), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm)
        print(f"  ✓ đoạn {i + 1}/{len(chunks)}", flush=True)
        return pcm, rate

    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        results = list(ex.map(speak, enumerate(chunks)))

    rate = results[0][1]
    gap = b"\x00\x00" * int(rate * 0.6)  # nghỉ 0,6 giây giữa các đoạn
    out = Path(a.out) if a.out else src.with_suffix(".mp3")
    wav = out.with_suffix(".wav")
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(gap.join(pcm for pcm, _ in results))

    if shutil.which("ffmpeg"):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav), "-codec:a", "libmp3lame",
                        "-b:a", "96k", str(out)], check=True)
        wav.unlink()
        shutil.rmtree(cache, ignore_errors=True)
        print(f"Xong: {out}")
    else:
        print(f"Không có ffmpeg (brew install ffmpeg) — đã lưu WAV: {wav}")


if __name__ == "__main__":
    main()
