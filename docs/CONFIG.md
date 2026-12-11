# CC Desk: Cấu hình

Toàn bộ cấu hình nằm trong `config.json` cạnh `app.py`, quyền 600. Sửa bằng nút **⚙** trên giao diện hoặc sửa file trực tiếp. Sửa file xong thì khởi động lại app.

## 1. Cấu trúc

```json
{
  "providers": { "<tên>": { "type": "...", "...": "..." } },
  "tasks": {
    "text": { "provider": "<tên>", "model": "..." },
    "stt":  { "provider": "<tên>", "model": "..." },
    "tts":  { "provider": "<tên>", "model": "...", "voice": "..." }
  },
  "allowed_tools": []
}
```

- **providers**: nơi gọi AI, đặt tên tuỳ ý (`gemini`, `9router`, `openrouter`, `lmstudio`…).
- **tasks**: mỗi tác vụ chọn một provider + model riêng.

| Tác vụ | Dùng cho | Provider cần hỗ trợ |
|---|---|---|
| `text` | 🎬 viết kịch bản video | Gemini `generateContent` / OpenAI `/chat/completions` |
| `stt` | 🎤 nói → chữ | Gemini (audio inline) / OpenAI `/audio/transcriptions` |
| `tts` | 🔊 nghe, 🎬 lời đọc | Gemini TTS model / OpenAI `/audio/speech` (trả WAV) |

## 2. Trường của provider

| Trường | Áp dụng | Mô tả |
|---|---|---|
| `type` | tất cả | `gemini`, `openai` hoặc `elevenlabs` |
| `base_url` | tất cả | `gemini`: để trống = `https://generativelanguage.googleapis.com/v1beta`. `openai`: **bắt buộc**, có `/v1` |
| `api_key` | tất cả | Key. Với 9router chỉ cần khi bật `requireApiKey` |
| `api_key_env` | tất cả | Lấy key từ biến môi trường nếu `api_key` trống, vd `"GEMINI_API_KEY"` |
| `headers` | `openai` | Header thêm vào mỗi request, vd `{"HTTP-Referer": "cc-desk"}` cho OpenRouter |
| `stt_language` | `openai`, `elevenlabs` | Ngôn ngữ gửi cho STT, mặc định `"vi"` |

Trường của task, ngoài `provider` và `model`:

| Trường | Tác vụ | Mô tả |
|---|---|---|
| `voice` | `tts` | Gemini: `Kore`, `Puck`, `Charon`, `Aoede`, `Leda`…; OpenAI-style: `alloy`, `nova`… (tuỳ router); ElevenLabs: **voice_id** |
| `chunk_chars` | `tts` | Độ dài mỗi đoạn gửi đi, mặc định 1400 ký tự |

`api_key_env`, `headers`, `stt_language` chỉ sửa trong file. UI ⚙ giữ nguyên các trường này khi lưu.

## 3. Ví dụ

### 3.1 Chỉ Gemini (mặc định)

```json
{
  "providers": {
    "gemini": { "type": "gemini", "api_key_env": "GEMINI_API_KEY" }
  },
  "tasks": {
    "text": { "provider": "gemini", "model": "gemini-flash-latest" },
    "stt":  { "provider": "gemini", "model": "gemini-flash-latest" },
    "tts":  { "provider": "gemini", "model": "gemini-3.1-flash-tts-preview", "voice": "Kore" }
  }
}
```

### 3.2 Hermes qua 9router viết kịch bản, Gemini lo giọng (khuyến nghị)

Hermes viết kịch bản; Gemini đọc và chép lời, vì Gemini có TTS và audio input chắc chắn.

```json
{
  "providers": {
    "gemini":  { "type": "gemini", "api_key": "AIza..." },
    "9router": { "type": "openai", "base_url": "http://localhost:20128/v1", "api_key": "" }
  },
  "tasks": {
    "text": { "provider": "9router", "model": "<model Hermes trong 9router>" },
    "stt":  { "provider": "gemini",  "model": "gemini-flash-latest" },
    "tts":  { "provider": "gemini",  "model": "gemini-3.1-flash-tts-preview", "voice": "Kore" }
  }
}
```

> Tên model Hermes lấy đúng như 9router liệt kê: mở ⚙, chọn provider `9router` ở dòng "Viết kịch bản video", bấm **↻**.

### 3.3 Tất cả qua 9router

Chỉ dùng được nếu 9router (hoặc provider phía sau nó) có `/audio/speech` trả WAV và `/audio/transcriptions`:

```json
"tasks": {
  "text": { "provider": "9router", "model": "<hermes>" },
  "stt":  { "provider": "9router", "model": "<model whisper>" },
  "tts":  { "provider": "9router", "model": "<model tts>", "voice": "alloy" }
}
```

### 3.4 ElevenLabs cho giọng Việt, Gemini viết kịch bản

```json
{
  "providers": {
    "gemini": { "type": "gemini", "api_key_env": "GEMINI_API_KEY" },
    "eleven": { "type": "elevenlabs", "api_key_env": "ELEVENLABS_API_KEY" }
  },
  "tasks": {
    "text": { "provider": "gemini", "model": "gemini-flash-latest" },
    "stt":  { "provider": "eleven", "model": "scribe_v1" },
    "tts":  { "provider": "eleven", "model": "eleven_multilingual_v2", "voice": "<voice_id>" }
  }
}
```

> `voice_id` lấy ở ElevenLabs → Voices → chọn giọng → Copy voice ID. Model `eleven_flash_v2_5` nhanh và rẻ hơn.

### 3.5 Thêm provider khác cùng kiểu OpenAI

```json
"openrouter": { "type": "openai", "base_url": "https://openrouter.ai/api/v1", "api_key": "sk-or-...", "headers": { "X-Title": "CC Desk" } },
"lmstudio":   { "type": "openai", "base_url": "http://localhost:1234/v1" },
"ollama":     { "type": "openai", "base_url": "http://localhost:11434/v1" }
```

## 4. Quyền của Claude Code

`allowed_tools` truyền vào `--allowedTools` để chế độ web chạy được các lệnh anh tin tưởng mà không cần "Bỏ qua mọi quyền":

```json
"allowed_tools": ["Bash(git:*)", "Bash(dotnet build:*)", "Bash(dotnet test:*)", "Bash(npm run:*)"]
```


### Nhân viên Kiro (`worker`, tuỳ chọn)

Mặc định dùng 9router ở `http://localhost:20128`, key lấy từ `providers.9router.api_key`, model `kr/claude-sonnet-5.5`. Ghi đè khi cần:

```json
"worker": {
  "base_url": "http://localhost:20128",
  "model": "kr/claude-sonnet-5.5",
  "allowed_tools": ["Bash(python3 -m pytest:*)", "Bash(dotnet build:*)", "Bash(dotnet test:*)", "Bash(git diff:*)"],
  "verify": {"~/code/my-dotnet-api": "dotnet build -v q && dotnet test --no-build -v q"},
  "verify_timeout_s": 900,
  "max_rounds": 3,
  "long_context": 60000,
  "lean": true,
  "allow_opus": false,
  "router_db": "~/.9router/db/data.sqlite",
  "compact_window": 100000,
  "compact_pct": 60,
  "auto_compact": true
},
"compact": {"lead_window": 200000},
"policy": {"apply_to": "worker", "extra_deny": ["\\bnpm\\s+publish\\b"]},
"budget": {"kiro_usd_per_day": 40, "claude_usd_per_day": 20, "check_every_s": 600}
```

- `verify`: lệnh tự kiểm tra theo tiền tố thư mục (khớp dài nhất; cả worktree của repo đó). `worker_start(verify=…)` ghi đè.
- `policy.apply_to`: `worker` (mặc định) · `all` (cả phiên của anh, kể cả từ Telegram: sẽ chặn luôn `git push`/`commit` của skill) · `off`.
- Tự compact: model `kr/…` là model "lạ" với Claude Code nên không tự biết cửa sổ ngữ cảnh. CC Desk đặt `CLAUDE_CODE_AUTO_COMPACT_WINDOW=compact_window` (tối thiểu 100000) + `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=compact_pct` → nhân viên tự compact ở ~60k token (đã thử thật 20/11: `trigger: auto`, phiên vẫn nhớ nội dung). Ngoài ra `worker_reply` tự `/compact` trước khi gửi nếu lượt trước > `long_context`; `auto_compact: false` để tắt. Phiên trưởng nhóm / web: `compact.lead_window` (mặc định 200000, chỉ có tác dụng với model cửa sổ 1M), `0` = để Claude Code tự quyết.
- `budget`: đơn vị là `cost` mà 9router ước tính (USD quy đổi), không phải số credit Kiro chính xác. Bỏ trống = không báo.

### Tài khoản Claude (`accounts`, `account`, `quota_use_credit`)

```json
"account": "",                       // "" = đăng nhập chính (Keychain, ~/.claude); id = tài khoản đang dùng
"quota_use_credit": false,           // đăng nhập chính: gần hết hạn mức thì chạy tiếp bằng usage credits thay vì đổi tài khoản
"accounts": [
  {"id": "a1b2c3d4", "label": "personal", "kind": "login", "dir": "~/.claude-accounts/a1b2c3d4",
   "email": "…", "plan": "pro", "use_credit": true},          // đăng nhập đầy đủ (API 10)
  {"id": "73833b2a", "label": "team-token", "token": "sk-ant-oat…", "added": 1793215808, "until": "2026-11-22"}  // token
]
```

- **Đăng nhập đầy đủ** (`dir`): thêm bằng nút "+ Thêm (đăng nhập đầy đủ)" → `claude auth login` với `CLAUDE_CONFIG_DIR=~/.claude-accounts/<id>`. Đủ tính năng như đăng nhập chính (connector claude.ai, Chrome, `/usage`, credits). Thư mục này symlink `projects`, `skills`, `plugins`, `hooks`, `settings*.json`, `CLAUDE.md`, `history.jsonl`… về `~/.claude` (lịch sử + `--resume` dùng chung); `.claude.json` riêng, CC Desk chép `mcpServers`, onboarding, trust thư mục từ `~/.claude.json` mỗi lần chạy (không chép `oauthAccount`). Xoá khỏi CC Desk không xoá thư mục.
- **Token** (`token`): `claude setup-token`, chỉ quyền `user:inference` (không Chrome / connector / credits).
- `use_credit` (từng tài khoản) và `quota_use_credit` (đăng nhập chính): bật = gần hết hạn mức thì chạy tiếp bằng credit; tắt = đổi sang tài khoản khác còn hạn mức rồi `--resume`. Bấm 💳 trong hộp Tài khoản để bật/tắt.
- `until`: từ ngày này không tự chuyển sang tài khoản đó nữa.

### Giao việc nhanh (`quick`, tuỳ chọn)

```json
"quick": {"ticket_skill": "/feature-workflow", "tasks_dir": "~/code"}
```

- `ticket_skill`: câu bắt đầu bằng "làm PROJ-123 …" sẽ được gọi qua skill này. Bỏ trống thì gửi nguyên câu.
- `tasks_dir`: ticket mới chưa có phiên nào thì mở phiên ở thư mục này (mặc định `~`).

## 5. Thêm loại provider mới

`ElevenLabsProvider` trong `providers.py` là ví dụ đầy đủ. Khung tối thiểu:

```python
class MyTTSProvider(Provider):
    type = "mytts"
    default_base = "https://api.elevenlabs.io/v1"

    def ready(self):
        return bool(self.key)

    def tts(self, model, text, voice):
        raw, _ = http(f"{self.base}/text-to-speech/{voice}?output_format=pcm_24000",
                      json.dumps({"text": text, "model_id": model}).encode(),
                      {"xi-api-key": self.key, "Content-Type": "application/json"}, 300)
        return raw, 24000   # PCM 16-bit mono


PROVIDER_TYPES[MyTTSProvider.type] = MyTTSProvider
```

Quy ước:
- Chỉ cài phương thức provider hỗ trợ. Phương thức còn lại tự báo "không hỗ trợ …".
- `tts` luôn trả `(pcm16_mono_bytes, sample_rate)`. Nếu API trả WAV thì dùng `wav_to_pcm()`.
- Lỗi mạng hay HTTP dùng `http()` / `http_json()` để có thông báo thống nhất.
- Không cần sửa `app.py` hay `index.html`: type mới tự xuất hiện trong ô chọn ở ⚙.

## 6. Xử lý lỗi thường gặp

| Thông báo | Nguyên nhân / cách sửa |
|---|---|
| `Tác vụ 'tts' chưa chọn provider/model` | Mở ⚙, chọn provider + model cho dòng đó |
| `Provider 'gemini' chưa có API key` | Nhập key trong ⚙ hoặc `export GEMINI_API_KEY=...` trước khi chạy app |
| `HTTP 404 … models/xxx` | Tên model sai hoặc đã bị đổi. Bấm ↻ để xem tên hiện tại |
| `Key Gemini bị giới hạn API` / `API_KEY_SERVICE_BLOCKED` | Key có API restrictions không gồm Generative Language API. Google Cloud Console → Credentials → key → API restrictions → thêm **Generative Language API**, hoặc tạo key mới ở aistudio.google.com/apikey |
| `CERTIFICATE_VERIFY_FAILED` | Đã tự xử lý từ v0.4. Nếu vẫn gặp: `pip install certifi` hoặc chạy `/Applications/Python 3.x/Install Certificates.command` |
| `ElevenLabs cần voice = voice_id` | Ô voice của tác vụ đọc phải là voice_id, không phải tên giọng |
| `Không kết nối được http://localhost:20128/v1` | 9router chưa chạy hoặc khác port. Sửa `base_url` |
| `HTTP 401` từ 9router | Đã bật `requireApiKey`. Lấy key ở Dashboard → Keys |
| `/audio/speech trả về audio/mpeg, cần WAV` | Router không hỗ trợ `response_format: wav`. Chuyển `tts` sang Gemini |
| `Model không trả về JSON` | Model `text` quá yếu hoặc bị cắt. Thử model khác hoặc rút ngắn nội dung |
| Ghi chú trong UI `Bị chặn quyền: Bash` | Thêm lệnh vào `allowed_tools` hoặc đổi chế độ quyền |
