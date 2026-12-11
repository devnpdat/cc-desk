# CC Desk: Kiến trúc

## 1. Tổng quan

Ba thành phần, không có database và không có bước build:

| File | Vai trò |
|---|---|
| `app.py` | HTTP server (stdlib `ThreadingHTTPServer`), đọc lịch sử, chạy `claude`, phục vụ file, điều phối tác vụ AI |
| `providers.py` | Lớp trừu tượng provider AI: `gemini`, `openai` (OpenAI-compatible), `elevenlabs` |
| `index.html` | Toàn bộ UI: sidebar phiên, chat, viewer, media dock, hộp ⚙. Thư viện qua CDN: marked, DOMPurify, mermaid, SheetJS |

```mermaid
flowchart LR
  subgraph Browser["Trình duyệt · 127.0.0.1:8765"]
    UI[index.html]
  end
  subgraph Local["Máy anh"]
    APP[app.py]
    PROV[providers.py]
    CLI[claude CLI]
    HIST[(~/.claude/projects/*.jsonl)]
    FS[(Thư mục dự án)]
    CFG[(config.json)]
  end
  subgraph AI["AI phụ trợ"]
    GEM[Gemini API]
    R9[9router → Hermes, ...]
  end
  UI -- REST + X-Token --> APP
  APP -- spawn, stdin=prompt --> CLI
  CLI -- stream-json stdout --> APP
  CLI --> HIST
  CLI --> FS
  APP -- đọc --> HIST
  APP -- đọc, chỉ xem --> FS
  APP --> CFG
  APP --> PROV
  PROV --> GEM
  PROV --> R9
```

## 2. Luồng chính

### 2.1 Gửi prompt / resume phiên

```mermaid
sequenceDiagram
  participant U as UI
  participant A as app.py
  participant C as claude -p
  U->>A: POST /api/run {prompt, session_id, cwd, mode, model}
  A->>C: spawn claude -p --output-format stream-json --verbose<br/>[--resume id] [--permission-mode] [--model] [--allowedTools]
  A->>C: ghi prompt vào stdin, đóng stdin
  A-->>U: {"type":"run","run_id"}  (NDJSON, streaming)
  loop mỗi dòng stdout
    C-->>A: system/init · assistant · user(tool_result) · result
    A-->>U: chuyển nguyên dòng
  end
  A-->>U: {"type":"exit","code","stderr"}
  U->>U: cập nhật session_id từ init/result, reload file vừa bị Write/Edit
```

Ghi chú:
- Prompt đi qua **stdin**, không qua argv, nên không vướng giới hạn độ dài hay escape ký tự.
- Bỏ biến môi trường `CLAUDECODE` khi spawn, để chạy app từ bên trong một phiên Claude Code vẫn không lỗi lồng nhau.
- `POST /api/stop {run_id}` gửi SIGTERM cho tiến trình.
- Có `--include-partial-messages`: ngoài `assistant` đầy đủ, CLI gửi `stream_event` (`message_start`, `content_block_start/delta/stop` cho text, thinking, tool_use, `message_delta` có usage). UI vẽ chữ dần, cập nhật dòng tiến trình, rồi thay bằng bản đầy đủ khi `assistant` tới. Sự kiện có `parent_tool_use_id` là của subagent: chỉ hiện dòng tool thụt lề.
- Server bắt sự kiện `init` để lưu `slash_commands` / `skills` / `agents` vào `.init-cache.json` cho gợi ý `/`.
- `API_VERSION` được nhúng vào trang; `index.html` luôn được đọc mới mỗi request nên nếu `app.py` là tiến trình cũ, UI báo cần khởi động lại.

### 2.2 Đọc lịch sử

- Liệt kê `~/.claude/projects/*/*.jsonl`, bỏ `agent-*.jsonl` (sidechain của subagent), lấy 400 file mới nhất.
- Metadata (tiêu đề = `summary` hoặc prompt người dùng đầu tiên, `cwd`) chỉ đọc phần đầu file và **cache theo (path, mtime, size)**.
- Chi tiết phiên: user text, assistant text, tool_use (tên + tóm tắt), và danh sách file bị `Write/Edit/MultiEdit/NotebookEdit`. Bỏ `isMeta`, `isSidechain`, tool_result, và các dòng lệnh nội bộ (`<command-…>`, `<system-reminder>`…). Giữ 500 mục cuối.
- Tìm nội dung (`/api/search`): với 400 phiên mới nhất, lọc từng dòng thô bằng chuỗi con (không phân biệt hoa thường) rồi mới parse JSON; chỉ tính prompt thật của người dùng và text của assistant. ~170 MB lịch sử mất khoảng 0,5 s.

### 2.2b Đính kèm

- UI bắt sự kiện `paste` / `drop` trên ô nhập, gửi base64 lên `POST /api/upload`. Server lưu vào `<cwd>/.ccdesk/uploads/<thời gian>-<rand>-<tên>` (tên được làm sạch, tối đa 25 MB) rồi trả đường dẫn tuyệt đối; UI chèn `[ảnh đính kèm: <path>]` để Claude đọc bằng tool Read.
- `.ccdesk` là thư mục ẩn nên viewer không liệt kê.

### 2.3 Viewer

- `GET /api/ls?path=` liệt kê thư mục: thư mục xếp theo tên, file mới sửa lên đầu, bỏ file ẩn, `node_modules`, `bin`, `obj`…
- `GET /raw/<token>/<đường dẫn tuyệt đối>` trả nội dung file. Token nằm trong path để `<iframe>` và `<img>` tải được, và link tương đối trong file html vẫn chạy.
- Render ở trình duyệt: md → marked → DOMPurify → mermaid. Excel/CSV → SheetJS → bảng HTML. html → iframe sandbox. svg → `<img>`.

### 2.4 Tác vụ AI

| Tác vụ | Dùng ở | Đầu vào → đầu ra |
|---|---|---|
| `tts` | 🔊 Nghe, 🎬 Video | text → WAV (PCM 16-bit mono). Server chia đoạn khoảng 1400 ký tự, gọi song song 4 luồng, nối PCM |
| `stt` | 🎤 | Trình duyệt ghi âm → giải mã → resample 16 kHz mono → WAV → base64 → server → text |
| `text` | 🎬 Video | Nội dung → JSON `{title, slides:[{title, bullets, narration}]}`. Parser chịu được text thừa và `<think>` |

Video được dựng hoàn toàn ở trình duyệt: canvas 1280×720 (16:9) hoặc 720×1280 (9:16) vẽ slide + phụ đề + thanh tiến độ theo theme tối/sáng, `AudioContext` phát TTS vào `MediaStreamDestination`, `MediaRecorder` ghi canvas + audio thành mp4 (nếu hỗ trợ) hoặc webm.

Sơ đồ: khối ```` ```mermaid ```` trong nội dung được thay bằng `[SƠ ĐỒ k]` trước khi gửi cho AI, kèm `diagrams: N`; AI gắn `"diagram": k` vào slide cần minh hoạ (server kiểm tra phạm vi). Trình duyệt render sơ đồ bằng mermaid với `htmlLabels: false` (SVG không có `<foreignObject>`, nên canvas không bị taint và vẫn ghi được), vẽ lên nền trắng.

Podcast: lấy các câu trả lời trong phiên (từ câu đã chọn), gọi `tts` từng câu, phát bằng một `<audio>`, trong lúc phát thì tạo trước câu kế tiếp.

### 2.5 Trưởng nhóm / nhân viên Kiro

Phiên Claude chính (tài khoản Claude của anh) làm **trưởng nhóm**; việc nặng giao cho **nhân viên Kiro**: tiến trình `claude` do CC Desk chạy với
`ANTHROPIC_BASE_URL=http://localhost:20128` (9router → Kiro), nên không tốn hạn mức gói Claude. Trưởng nhóm gọi qua MCP `ccdesk`
(`POST /mcp`, đăng ký ở Claude Code: `claude mcp add --scope user --transport http ccdesk http://127.0.0.1:8765/mcp --header "Authorization: Bearer <mcp_token>"`).
Skill hướng dẫn: `~/.claude/skills/kiro-lead`.

```mermaid
sequenceDiagram
  participant L as Trưởng nhóm (claude, tài khoản Claude)
  participant A as CC Desk /mcp
  participant W as Nhân viên (claude → 9router → Kiro)
  L->>A: worker_start(task, cwd)
  A->>W: spawn, source=worker, --append-system-prompt, --disallowedTools mcp__ccdesk
  L->>A: worker_wait(run_id)
  W-->>A: control_request can_use_tool
  A-->>L: state=waiting_permission, pending[code]
  L->>A: answer(code, allow|deny)
  W-->>A: result (báo cáo)
  A-->>L: state=done, last_text, changed_files (git status)
  L->>L: git diff + tự chạy test
  L->>A: worker_reply(session_id, góp ý) → --resume cùng phiên
```

- Lượt `source=worker`: không gửi Telegram, không tính `rate_limit_event` vào hạn mức Claude, không tự đổi tài khoản.
- Lệnh build/test/xem git được tự cho phép (`worker.allowed_tools`), lệnh khác hỏi trưởng nhóm.
- Nhân viên bị chặn tool `mcp__ccdesk` để không tự giao việc lòng vòng.

#### 2.5.1 Bổ sung API 9 (20/11/2026)

| Tính năng | Hàm trong `app.py` | Ghi chú |
|---|---|---|
| **Vai** `role` = coder · tester · reviewer · build-fixer · cleaner | `WORKER_ROLES`, `worker_system()` | reviewer: cấm Edit/Write, chế độ `default`, trả `VERDICT` + findings theo 80/20. cleaner: Haiku |
| **Luật tự từ chối** | `policy_check()`, `POLICY_BASH`, `_rm_verdict()` | git push/commit/reset --hard/clean -f, sudo, curl\|sh, cài global, `dotnet ef database update`, k8s/terraform, đọc/sửa `.env`/`.pem`/`.git`/`.ssh`, sửa file ngoài `cwd`, `rm -r` (trừ bin/obj/node_modules…). Bị chặn → trả lý do cho nhân viên ngay, ghi vào `auto_denied` |
| **Tự kiểm tra** `verify` | `run_verify()`, `summarize_verify()` | Chạy sau lượt nhân viên (trước khi `worker_wait` trả `done`). Trả PASS/FAIL, dòng lỗi (dotnet/pytest/jest/tsc), dòng tổng kết, log đầy đủ ở `~/.ccdesk/verify/` |
| **Điều kiện dừng** | `loop_status()` | `loop.stop` khi lỗi y hệt vòng trước (so `signature`), số lỗi không giảm từ vòng 3, hoặc quá `worker.max_rounds` |
| **Cảnh báo ngữ cảnh dài** | `worker_wait()` → `tokens` | Kiro qua 9router không có prompt cache; >60k token/lượt → khuyên mở phiên mới |
| **Bài học theo repo** | `worker_lesson`, `lessons_path()` | `~/.ccdesk/lessons/<repo>-<hash>.md`, gắn vào system prompt nhân viên |
| **Worktree song song** | `make_worktree()`, `worker_finish()` | `~/.ccdesk/worktrees/<repo>-<tên>`, nhánh `ccd/<tên>`; `apply` = `git apply` về thư mục gốc (chưa commit) |
| **Nhật ký chi phí + ngân sách** | `record_usage()`, `usage_report()`, `check_budget()`, `budget_watch()` | `.usage-log.jsonl` cạnh config + đọc chỉ-đọc `~/.9router/db/data.sqlite` (`usageHistory`). Vượt `budget.*` → Telegram 1 lần/ngày. UI: chip 🟠 Kiro $ |
| **Tự compact** | `worker_env()`, `worker_compact()`, `worker_reply()` | env auto-compact cho nhân viên (~60k) và trưởng nhóm (200k); `worker_reply` tự `/compact` khi phiên dài; sự kiện `compact_boundary` → `job.compacted` |
| **Lean** | `start_run()` | Nhân viên chạy `--strict-mcp-config` (không MCP của anh) + cấm `Task`/`Agent`. Đo 20/11: nền ~17,5k token dù có hay không MCP; cái đắt là lịch sử phiên |

```mermaid
flowchart TD
  S[worker_start role, verify, isolation] --> R[claude → 9router → Kiro]
  R -->|can_use_tool| P{policy_check}
  P -->|nguy hiểm| D[deny ngay + auto_denied]
  P -->|khác| Q[hỏi trưởng nhóm: answer]
  R -->|result| V[run_verify → summarize]
  V --> L[loop_status: round, stop, advice]
  L --> W[worker_wait: verify + loop + tokens + changed_files]
  W -->|chưa đạt, chưa stop| F[worker_reply góp ý] --> R
  W -->|stop| T[trưởng nhóm tự sửa / báo anh]
  W -->|đạt| G[review 80/20 → báo anh · worker_finish nếu worktree]
```

### 2.6 Nhiều tài khoản Claude (API 10, 21/11/2026)

- `target_env(a)`: đăng nhập chính → bỏ `CLAUDE_CONFIG_DIR` + `CLAUDE_CODE_OAUTH_TOKEN`; tài khoản `dir` → `CLAUDE_CONFIG_DIR=<dir>`; tài khoản `token` → `CLAUDE_CODE_OAUTH_TOKEN`. `account_env()` dùng cho mọi lượt chạy + `/usage`; với tài khoản `dir` gọi `prepare_account_dir` (symlink mới + `sync_claude_json`). Nhân viên Kiro luôn bỏ `CLAUDE_CONFIG_DIR`.
- Thêm tài khoản đầy đủ: `POST /api/accounts/login {label, email}` dùng chung luồng `auth_login` (link → `/api/auth/code`), nhưng env trỏ tới thư mục mới; `login_done` thêm vào `accounts` (trùng email → lỗi), đăng nhập chính không đổi. Huỷ → xoá thư mục chưa dùng.
- `POST /api/accounts/credit {id, on}`: `id=""` → `quota_use_credit`, còn lại → `use_credit` của tài khoản. `maybe_interrupt` dùng `credit_on(job.account)`.

## 3. Lớp provider

```mermaid
classDiagram
  class Provider {
    +name
    +conf
    +base
    +key
    +ready() bool
    +text(model, prompt, want_json) str
    +stt(model, wav_bytes) str
    +tts(model, text, voice) (pcm, rate)
    +models() list
  }
  class GeminiProvider {
    type = "gemini"
    generateContent
  }
  class OpenAICompatProvider {
    type = "openai"
    /chat/completions
    /audio/transcriptions
    /audio/speech
    /models
  }
  Provider <|-- GeminiProvider
  Provider <|-- OpenAICompatProvider
```

- Dispatcher: `PROVIDER_TYPES = {"gemini": …, "openai": …}`. `make(name, conf)` tạo instance theo `type`.
- `app.py` chỉ gọi `task_provider("tts")` → `(provider, task_conf)` rồi gọi đúng phương thức, nên không biết provider cụ thể là gì.
- Hướng dẫn thêm loại provider mới: xem [CONFIG.md](CONFIG.md#thêm-loại-provider-mới).

## 4. API nội bộ

Mọi `/api/*` cần header `X-Token` (token sinh ngẫu nhiên mỗi lần chạy, nhúng vào trang).

| Method | Path | Mô tả |
|---|---|---|
| GET | `/` | Trang UI (nhúng token + cấu hình công khai) |
| GET | `/raw/<token>/<path>` | Nội dung file (html/svg kèm CSP sandbox) |
| GET | `/api/sessions` | Danh sách phiên |
| GET | `/api/session?id=` | Chi tiết một phiên |
| GET | `/api/search?q=` | Tìm trong nội dung các phiên → `[{id, title, cwd, mtime, snippet, hits}]` |
| GET | `/api/ls?path=` | Liệt kê thư mục |
| GET | `/api/files?cwd=&q=` | Gợi ý `@`: tối đa 40 đường dẫn tương đối (tên file > đường dẫn > khớp mờ), cache 30 s, bỏ thư mục ẩn/rác |
| GET | `/api/commands?cwd=` | Gợi ý `/`: `.claude/commands/**.md` + `.claude/skills/*/SKILL.md` của dự án và user (mô tả từ frontmatter) + `slash_commands` từ init gần nhất, trừ lệnh chỉ dùng trong terminal |
| GET | `/api/config` | Cấu hình AI công khai (không có key) + `ready` từng tác vụ |
| POST | `/api/config` | Lưu `{providers, tasks}`. `api_key: "__KEEP__"` = giữ key cũ, `_from` = tên cũ khi đổi tên |
| POST | `/api/models` | `{name, conf}` → danh sách model của provider (dùng được cả cấu hình chưa lưu) |
| POST | `/api/run` | Chạy `claude`, trả NDJSON stream |
| POST | `/api/stop` | Dừng một lần chạy |
| POST | `/api/tts` | `{text, voice?, raw?}` → `audio/wav` |
| POST | `/api/stt` | `{audio: base64 WAV}` → `{text}` |
| POST | `/api/script` | `{text, max_slides?, diagrams?}` → kịch bản video (đã chuẩn hoá kiểu dữ liệu) |
| POST | `/api/upload` | `{cwd, name, data: base64}` → `{path}` |

## 5. Bảo mật (mô hình 1 người dùng, local)

| Mối đe doạ | Biện pháp |
|---|---|
| Máy khác trong LAN gọi vào | Chỉ bind `127.0.0.1` |
| Trang web lạ gọi `localhost` (CSRF) | Mọi API cần header `X-Token` (custom header nên bị chặn bởi CORS preflight); server không trả CORS |
| DNS rebinding | Từ chối request có `Host` khác `127.0.0.1` / `localhost` |
| File html/svg do AI sinh chứa script độc | Iframe `sandbox` (origin riêng) + header `Content-Security-Policy: sandbox`, kể cả khi mở thẳng URL |
| Lộ API key | Key chỉ nằm trong `config.json` (chmod 600) hoặc biến môi trường; UI chỉ nhận `has_key` |
| Markdown chứa HTML độc | DOMPurify trước khi chèn; mermaid `securityLevel: strict` |

| HTTPS lỗi chứng chỉ trên Python python.org (macOS) | `providers.ssl_context()` vẫn verify đầy đủ, chỉ nạp CA từ `certifi` hoặc keychain hệ thống khi Python không có CA |

Giới hạn đã chấp nhận: `/raw/` đọc được mọi file mà user hiện tại đọc được, và `/api/upload` ghi được vào thư mục `.ccdesk/uploads` của bất kỳ thư mục nào user ghi được, vì đây là app một người dùng trên máy của chính anh.

Biến môi trường: `CCDESK_PORT` (port), `CCDESK_HOST` (tên, mặc định `myclaudecode.localhost`), `CCDESK_CONFIG` (đường dẫn config khác, dùng cho test), `CCDESK_NO_WARMUP` (bỏ bước lấy danh sách skill lúc mở app), `CCDESK_TLS_DIR` / `CCDESK_HTTPS_PORT` (thư mục chứng chỉ / port HTTPS, dùng cho test).

HTTPS (khi có `~/.ccdesk/tls/cert.pem` do `scripts/setup-https.sh` tạo): server TLS ở `[::]:443` (macOS cho user thường bind port < 1024 trên địa chỉ wildcard, không cho trên `127.0.0.1`), thêm `[::]:80` chỉ để 301 sang https; không bind được 443 thì dùng `[::1]:8443`. Vì nghe trên mọi địa chỉ, **mọi request mà địa chỉ nguồn không phải loopback đều bị 403** (kiểm `client_address`, không chỉ header Host), kể cả `/` (nơi có token) và `/raw/`. Bắt tay TLS chạy trong luồng của từng request (`do_handshake_on_connect=False`), có timeout 15 s, nên client treo hay gửi rác không chặn người khác.

Server nghe cả `127.0.0.1` và `::1` (trình duyệt hay phân giải `*.localhost` ra IPv6 trước). Kiểm Host chấp nhận `127.0.0.1`, `localhost`, `[::1]`, tên cấu hình và tên đó bỏ `.localhost`; tên khác vẫn bị từ chối (chống DNS rebinding). `*.localhost` là secure context nên micro/clipboard chạy bình thường.
