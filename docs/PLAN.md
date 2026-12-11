# CC Desk: Project Plan

> Owner: Dat.NET · Cập nhật: 2026-10-08 · Trạng thái: **v0.4 xong code + test** (còn chờ key Gemini hợp lệ để chạy thật TTS/STT)

## 1. Bối cảnh & vấn đề

Dùng Claude Code trên terminal hằng ngày gặp 4 điểm khó chịu:

| # | Vấn đề | Ảnh hưởng |
|---|---|---|
| P1 | Lỡ tắt terminal tưởng mất context, khó tìm lại phiên cũ | Mất thời gian dựng lại ngữ cảnh |
| P2 | Ô nhập terminal khó sửa: không bôi đen, xoá cụm hay chèn giữa bằng chuột được | Viết prompt dài rất chậm |
| P3 | Không xem được md / html / svg / excel mà Claude sinh ra làm doc, plan | Phải mở app khác, mất mạch |
| P4 | Muốn nghe, làm video từ output, hoặc nói thay vì gõ | Không có sẵn trong terminal |

## 2. Mục tiêu

- **G1.** Một app **tự dùng, chạy local, nhẹ nhất có thể**: không build, không `pip install`, 1 lệnh chạy.
- **G2.** Không thay Claude Code mà **bọc quanh nó**: dùng đúng `claude` CLI và tài khoản đang đăng nhập. Phiên tạo từ web vẫn mở lại được ở terminal và ngược lại.
- **G3.** Phần AI phụ trợ (TTS / STT / viết kịch bản) **không khoá vào một nhà cung cấp**: Gemini, 9router (Hermes…), hoặc bất kỳ endpoint kiểu OpenAI.

### Ngoài phạm vi (non-goals)

- Không làm app nhiều người dùng, không deploy lên server.
- Không tự viết lại agent loop. Tool, permission, MCP và context vẫn do Claude Code lo.
- Không sửa file trong viewer. Viewer chỉ để xem và copy.

## 3. Phạm vi tính năng

| Mã | Tính năng | Giải quyết | Trạng thái |
|---|---|---|---|
| F1 | Danh sách lịch sử phiên từ `~/.claude/projects`, lọc theo tiêu đề / thư mục | P1 | ✅ v0.1 |
| F2 | Bấm phiên → xem lại hội thoại → gõ tiếp = `claude --resume` | P1 | ✅ v0.1 |
| F3 | Ô nhập textarea, ⌘/Ctrl+Enter gửi, stream output theo từng bước | P2 | ✅ v0.1 |
| F4 | Viewer: md (+mermaid), html, svg, xlsx/xls/csv, ảnh, pdf, code; Copy / Nguồn / Tải | P3 | ✅ v0.1 |
| F5 | Tab "File Claude đã sửa", tự reload file đang xem khi Claude ghi | P3 | ✅ v0.1 |
| F6 | 🔊 Nghe một câu trả lời, một file, hoặc đoạn đang bôi đen | P4 | ✅ v0.1 |
| F7 | 🎬 Video: AI viết kịch bản slide → TTS → trình duyệt ghi mp4/webm có phụ đề | P4 | ✅ v0.1 |
| F8 | 🎤 Nói → chữ, chèn vào vị trí con trỏ | P4 | ✅ v0.1 |
| F9 | **Đa provider AI**: mỗi tác vụ chọn provider + model riêng, UI ⚙ để cấu hình, tải danh sách model | G3 | ✅ v0.2 |
| F10 | Tự chuyển config.json kiểu cũ (chỉ Gemini) sang dạng mới | G3 | ✅ v0.2 |
| F11 | ↑/↓ gọi lại prompt cũ | P2 | ✅ v0.3 |
| F12 | Dán / kéo-thả ảnh vào prompt (`.ccdesk/uploads`) | P2 | ✅ v0.3 |
| F13 | Tìm trong nội dung lịch sử phiên (`/api/search`) | P1 | ✅ v0.3 |
| F14 | Nhớ chế độ quyền + model theo thư mục | P2 | ✅ v0.3 |
| F15 | Alt+E mở file Claude vừa sửa | P3 | ✅ v0.3 |
| F16 | Video 16:9 / 9:16, theme sáng/tối, slide sơ đồ mermaid | P4 | ✅ v0.4 |
| F17 | 🎧 Podcast: đọc nối tiếp các câu trả lời | P4 | ✅ v0.4 |
| F18 | Provider `elevenlabs` (TTS + STT) | G3 | ✅ v0.4 |

## 4. Lộ trình

### v0.1: MVP (xong)
- [x] Server Python stdlib + 1 trang HTML
- [x] F1–F8
- [x] Bảo mật local: bind 127.0.0.1, token mỗi lần chạy, kiểm Host header, sandbox file html/svg

### v0.2: Đa provider (xong, đang dùng thử)
- [x] Tách `providers.py`: `gemini` + `openai` (OpenAI-compatible)
- [x] Cấu hình theo tác vụ `text` / `stt` / `tts`
- [x] Hộp ⚙ cài đặt: thêm/xoá/đổi tên provider, chọn model, nút ↻ tải model
- [x] Lọc `<think>…</think>` của model suy luận (Hermes, DeepSeek, Qwen)
- [x] Migrate config v1
- [x] Chạy thật phần Claude: phiên mới, resume, lịch sử, chặn quyền, dừng (xem [TEST-REPORT.md](TEST-REPORT.md))
- [x] Sửa lỗi SSL `CERTIFICATE_VERIFY_FAILED` với Python python.org trên macOS
- [ ] **Chạy thật Gemini TTS/STT**: key đã thử bị `API_KEY_SERVICE_BLOCKED`, cần key cho phép Generative Language API
- [ ] Chạy thật với 9router (máy chưa chạy 9router ở `:20128`)

### v0.3: Tiện dụng (xong)
- [x] Lịch sử prompt: ↑/↓ trong ô nhập để gọi lại prompt cũ (lưu trong trình duyệt, 200 prompt gần nhất)
- [x] Kéo-thả / dán ảnh vào prompt: lưu `<cwd>/.ccdesk/uploads/` rồi chèn đường dẫn
- [x] Tìm kiếm nội dung trong lịch sử phiên, có đoạn trích + số chỗ khớp
- [x] Nhớ chế độ quyền + model theo từng thư mục dự án
- [x] Phím tắt **Alt+E** mở file gần nhất Claude vừa sửa

### v0.4: Media (xong)
- [x] Video: chọn tỉ lệ 16:9 / 9:16, theme sáng/tối, sơ đồ mermaid thành slide (AI chọn slide nào dùng sơ đồ, sơ đồ thừa tự thêm cuối)
- [x] Podcast: đọc nối tiếp các câu trả lời, tạo trước câu kế tiếp, ⏮ ⏭ ■
- [x] Provider `elevenlabs`: TTS (PCM 24 kHz) + STT (Scribe) + danh sách model

### v0.5: Ý tưởng tiếp
- [ ] Ghi video bằng ffmpeg phía server (không cần giữ tab mở)
- [ ] Tải danh sách voice của ElevenLabs vào ô voice
- [ ] Ghép cả podcast thành một file .wav để tải

## 5. Rủi ro & cách xử lý

| Rủi ro | Khả năng | Xử lý |
|---|---|---|
| Format `~/.claude/projects/*.jsonl` thay đổi theo bản Claude Code | Trung bình | Parser chịu lỗi (bỏ dòng lạ). Nếu vỡ chỉ mất phần hiển thị lịch sử, resume vẫn chạy vì đi qua CLI |
| Cờ CLI (`--output-format stream-json`, `--resume`, `--permission-mode`) đổi tên | Thấp | Gom trong `_run()` của `app.py`, sửa một chỗ |
| Chế độ `-p` không có hộp thoại hỏi quyền | Chắc chắn | Chọn chế độ quyền trên UI + `allowed_tools` trong config; app báo tool bị chặn |
| Tên model preview (Gemini TTS) đổi | Cao | Model nằm trong config, đổi bằng UI ⚙, nút ↻ để xem model hiện có |
| Endpoint OpenAI-compatible không hỗ trợ `/audio/*` | Trung bình | Mỗi tác vụ chọn provider riêng, vd text → 9router, tts/stt → Gemini |
| Ghi video phụ thuộc tab đang hiển thị | Chắc chắn | Ghi chú rõ trong UI; giai đoạn sau có thể chuyển sang ffmpeg phía server |

## 6. Tiêu chí hoàn thành v0.2

1. Mở app, lịch sử hiện đúng các phiên đang có trong terminal.
2. Resume một phiên, gõ 1 prompt, kết quả hiện ra và `claude --resume` ở terminal thấy được lượt đó.
3. Trong ⚙: thêm 9router, bấm ↻ thấy danh sách model, gán `text` → Hermes. Bấm 🎬 trên một file plan ra video có tiếng.
4. 🎤 nói một câu tiếng Việt có thuật ngữ kỹ thuật, chép đúng vào ô nhập.

## 7. Tài liệu liên quan

- [ARCHITECTURE.md](ARCHITECTURE.md): kiến trúc, luồng dữ liệu, API nội bộ, bảo mật
- [CONFIG.md](CONFIG.md): cấu hình provider/tác vụ, ví dụ Gemini + 9router, cách thêm provider mới
