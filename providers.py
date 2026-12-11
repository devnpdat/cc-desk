"""AI providers cho CC Desk (TTS / STT / viết kịch bản).

Mỗi provider là một class có 4 năng lực, provider nào không hỗ trợ thì để mặc định (báo lỗi rõ ràng):
    text(model, prompt, want_json)  -> str
    stt(model, wav_bytes)           -> str
    tts(model, text, voice)         -> (pcm16_mono_bytes, sample_rate)
    models()                        -> list[str]

Thêm loại provider mới: viết class kế thừa `Provider` rồi đăng ký vào `PROVIDER_TYPES`.
Chỉ dùng thư viện chuẩn.
"""
import base64
import io
import json
import os
import re
import ssl
import subprocess
import sys
import time
import uuid
import urllib.error
import urllib.request
import wave


class ProviderError(RuntimeError):
    pass


_ssl_ctx = None


def ssl_context():
    """Python cài từ python.org trên macOS không có sẵn CA (chưa chạy "Install Certificates.command"),
    gọi HTTPS sẽ lỗi CERTIFICATE_VERIFY_FAILED. Khi đó lấy CA từ certifi nếu có, không thì từ keychain hệ thống."""
    global _ssl_ctx
    if _ssl_ctx:
        return _ssl_ctx
    ctx = ssl.create_default_context()
    if not ctx.cert_store_stats().get("x509_ca"):
        try:
            import certifi
            ctx.load_verify_locations(certifi.where())
        except Exception:  # noqa: BLE001
            if sys.platform == "darwin":
                pem = ""
                for kc in ("/System/Library/Keychains/SystemRootCertificates.keychain", "/Library/Keychains/System.keychain"):
                    try:
                        pem += subprocess.run(["security", "find-certificate", "-a", "-p", kc], capture_output=True,
                                              text=True, timeout=20).stdout
                    except (OSError, subprocess.SubprocessError):
                        pass
                if pem.strip():
                    ctx.load_verify_locations(cadata=pem)
    _ssl_ctx = ctx
    return ctx


def http(url, data=None, headers=None, timeout=180, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context() if url.startswith("https") else None) as r:
            return r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:600]
        raise ProviderError(f"{url.split('?')[0]} → HTTP {e.code}: {body}") from None
    except urllib.error.URLError as e:
        raise ProviderError(f"Không kết nối được {url.split('?')[0]}: {e.reason}") from None


def http_json(url, body=None, headers=None, timeout=180):
    h = {"Content-Type": "application/json", **(headers or {})}
    raw, _ = http(url, json.dumps(body).encode() if body is not None else None, h, timeout)
    return json.loads(raw)


def strip_think(text):
    """Model suy luận (Hermes, DeepSeek, Qwen…) hay trả kèm <think>…</think>."""
    return re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()


def wav_to_pcm(data):
    with wave.open(io.BytesIO(data)) as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ProviderError("Audio trả về phải là WAV 16-bit mono")
        return w.readframes(w.getnframes()), w.getframerate()


class Provider:
    type = ""
    default_base = ""

    def __init__(self, name, conf):
        self.name = name
        self.conf = conf or {}

    @property
    def base(self):
        return (self.conf.get("base_url") or self.default_base).rstrip("/")

    @property
    def key(self):
        env = self.conf.get("api_key_env")
        return self.conf.get("api_key") or (os.environ.get(env, "") if env else "")

    def ready(self):
        return bool(self.base)

    def _unsupported(self, what):
        raise ProviderError(f"Provider '{self.name}' ({self.type}) không hỗ trợ {what}")

    def text(self, model, prompt, want_json=False):
        self._unsupported("viết text")

    def stt(self, model, wav_bytes):
        self._unsupported("chép lời (STT)")

    def tts(self, model, text, voice):
        self._unsupported("đọc (TTS)")

    def models(self):
        return []


class GeminiProvider(Provider):
    """Google Gemini API (generativelanguage.googleapis.com)."""
    type = "gemini"
    default_base = "https://generativelanguage.googleapis.com/v1beta"

    def ready(self):
        return bool(self.key)

    def _gen(self, model, body, timeout=180):
        if not self.key:
            raise ProviderError(f"Provider '{self.name}' chưa có API key")
        try:
            for attempt in range(3):  # 503/429 "high demand" của Gemini thường hết sau vài giây
                try:
                    return http_json(f"{self.base}/models/{model}:generateContent", body,
                                     {"x-goog-api-key": self.key}, timeout)
                except ProviderError as e:
                    if attempt == 2 or not re.search(r"HTTP (503|429)", str(e)):
                        raise
                    time.sleep(2 + attempt * 3)
        except ProviderError as e:
            if "API_KEY_SERVICE_BLOCKED" in str(e) or "are blocked" in str(e):
                raise ProviderError("Key Gemini bị giới hạn API, không gọi được Generative Language API. Vào Google Cloud "
                                    "Console → Credentials → key → API restrictions → thêm \"Generative Language API\", "
                                    "hoặc tạo key mới ở aistudio.google.com/apikey.\n" + str(e)[:200]) from None
            raise

    @staticmethod
    def _parts(r):
        c = (r.get("candidates") or [{}])[0]
        return (c.get("content") or {}).get("parts") or []

    # model chính quá tải (503 kéo dài) thì thử model nhẹ hơn; đổi bằng "fallback_models" trong config của provider
    FALLBACK = ("gemini-flash-lite-latest", "gemini-2.5-flash")

    def text(self, model, prompt, want_json=False):
        body = {"contents": [{"parts": [{"text": prompt}]}]}
        if want_json:
            body["generationConfig"] = {"responseMimeType": "application/json"}
        chain = [model] + [m for m in self.conf.get("fallback_models", self.FALLBACK) if m != model]
        for i, m in enumerate(chain):
            try:
                return "".join(p.get("text", "") for p in self._parts(self._gen(m, body))).strip()
            except ProviderError as e:
                if i == len(chain) - 1 or not re.search(r"HTTP (503|429)", str(e)):
                    raise

    def stt(self, model, wav_bytes):
        prompt = ("Chép lại chính xác lời nói trong đoạn ghi âm. Ngôn ngữ chính là tiếng Việt, có thể lẫn thuật ngữ "
                  "kỹ thuật tiếng Anh (giữ nguyên). Chỉ trả về văn bản đã chép, không thêm lời bình.")
        body = {"contents": [{"parts": [{"text": prompt}, {"inline_data": {
            "mime_type": "audio/wav", "data": base64.b64encode(wav_bytes).decode()}}]}]}
        return "".join(p.get("text", "") for p in self._parts(self._gen(model, body))).strip()

    def tts(self, model, text, voice):
        body = {"contents": [{"parts": [{"text": text}]}],
                "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                    "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice or "Kore"}}}}}
        r = self._gen(model, body, 300)
        pcm, rate = b"", 24000
        for p in self._parts(r):
            d = p.get("inlineData") or p.get("inline_data")
            if d:
                raw = base64.b64decode(d["data"])
                if raw.startswith(b"RIFF"):  # model mới (vd gemini-3.8-flash-tts) trả WAV đầy đủ thay vì PCM thô
                    chunk, rate = wav_to_pcm(raw)
                    pcm += chunk
                    continue
                m = re.search(r"rate=(\d+)", d.get("mimeType") or d.get("mime_type") or "")
                rate = int(m.group(1)) if m else rate
                pcm += raw
        if not pcm:
            raise ProviderError("Gemini không trả về audio: " + json.dumps(r)[:300])
        return pcm, rate

    def models(self):
        r = http_json(f"{self.base}/models?pageSize=1000", headers={"x-goog-api-key": self.key})
        return sorted(m["name"].split("/", 1)[-1] for m in r.get("models", []))


class OpenAICompatProvider(Provider):
    """Mọi endpoint kiểu OpenAI: 9router, OpenRouter, LM Studio, Ollama, vLLM, OpenAI…

    conf: base_url (bắt buộc, có /v1), api_key (tuỳ chọn), headers (tuỳ chọn, dict thêm vào request),
          stt_language (mặc định "vi").
    """
    type = "openai"

    def _headers(self, json_body=True):
        h = dict(self.conf.get("headers") or {})
        if self.key:
            h["Authorization"] = f"Bearer {self.key}"
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def text(self, model, prompt, want_json=False):
        msgs = [{"role": "user", "content": prompt}]
        if want_json:
            msgs.insert(0, {"role": "system", "content": "Chỉ trả về một JSON hợp lệ, không markdown, không giải thích."})
        r = http_json(f"{self.base}/chat/completions", {"model": model, "messages": msgs, "stream": False},
                      self._headers(), 300)
        try:
            content = r["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ProviderError("Phản hồi chat không đúng dạng: " + json.dumps(r)[:300]) from None
        if isinstance(content, list):
            content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        return strip_think(content)

    def stt(self, model, wav_bytes):
        boundary = uuid.uuid4().hex
        fields = {"model": model, "language": self.conf.get("stt_language", "vi"), "response_format": "json"}
        body = b"".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items())
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
                 f"Content-Type: audio/wav\r\n\r\n").encode() + wav_bytes + f"\r\n--{boundary}--\r\n".encode()
        h = self._headers(json_body=False)
        h["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        raw, ctype = http(f"{self.base}/audio/transcriptions", body, h, 300)
        if "json" in ctype:
            return (json.loads(raw).get("text") or "").strip()
        return raw.decode("utf-8", "replace").strip()

    def tts(self, model, text, voice):
        raw, ctype = http(f"{self.base}/audio/speech",
                          json.dumps({"model": model, "input": text, "voice": voice or "alloy",
                                      "response_format": "wav"}).encode(), self._headers(), 300)
        if not raw.startswith(b"RIFF"):
            raise ProviderError(f"/audio/speech trả về {ctype or 'không rõ định dạng'}, cần WAV")
        return wav_to_pcm(raw)

    def models(self):
        r = http_json(f"{self.base}/models", headers=self._headers(json_body=False))
        return sorted(m.get("id", "") for m in r.get("data", []) if m.get("id"))


class ElevenLabsProvider(Provider):
    """ElevenLabs: TTS giọng Việt tốt hơn, có cả STT (Scribe).

    task tts: model vd "eleven_multilingual_v2" / "eleven_flash_v2_5", voice = voice_id (lấy ở Voice Library).
    task stt: model vd "scribe_v1".
    """
    type = "elevenlabs"
    default_base = "https://api.elevenlabs.io/v1"
    RATE = 24000

    def ready(self):
        return bool(self.key)

    def _h(self, json_body=True):
        if not self.key:
            raise ProviderError(f"Provider '{self.name}' chưa có API key")
        h = {"xi-api-key": self.key}
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def tts(self, model, text, voice):
        if not voice:
            raise ProviderError("ElevenLabs cần voice = voice_id (bấm ⚙, ô voice)")
        raw, _ = http(f"{self.base}/text-to-speech/{voice}?output_format=pcm_{self.RATE}",
                      json.dumps({"text": text, "model_id": model}).encode(), self._h(), 300)
        if raw.startswith(b"{"):
            raise ProviderError("ElevenLabs không trả về audio: " + raw[:300].decode("utf-8", "replace"))
        return raw, self.RATE  # PCM 16-bit mono little-endian

    def stt(self, model, wav_bytes):
        boundary = uuid.uuid4().hex
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="model_id"\r\n\r\n{model}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="language_code"\r\n\r\n'
                f'{self.conf.get("stt_language", "vi")}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
                f"Content-Type: audio/wav\r\n\r\n").encode() + wav_bytes + f"\r\n--{boundary}--\r\n".encode()
        h = self._h(json_body=False)
        h["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        raw, _ = http(f"{self.base}/speech-to-text", body, h, 300)
        return (json.loads(raw).get("text") or "").strip()

    def models(self):
        r = http_json(f"{self.base}/models", headers=self._h(json_body=False))
        return sorted(m.get("model_id", "") for m in r if isinstance(m, dict) and m.get("model_id"))


PROVIDER_TYPES = {
    GeminiProvider.type: GeminiProvider,
    OpenAICompatProvider.type: OpenAICompatProvider,
    ElevenLabsProvider.type: ElevenLabsProvider,
}


def make(name, conf):
    cls = PROVIDER_TYPES.get((conf or {}).get("type"))
    if not cls:
        raise ProviderError(f"Provider '{name}' có type không hợp lệ: {conf.get('type') if conf else None}")
    return cls(name, conf)
