# CC Desk: Test report

> Ngày: 2026-10-08 · Phiên bản: v0.4 · Máy: macOS, Python 3.12.3 (python.org), Claude Code 2.1.294, Chrome

## 1. Tóm tắt

| Nhóm | Kết quả |
|---|---|
| Test tự động (`tests/test_app.py`) | ✅ 16/16 pass, 1,2 s |
| Claude CLI thật qua `/api/run` | ✅ phiên mới, resume, lịch sử, chặn quyền, dừng |
| UI trên Chrome (provider giả) | ✅ tất cả tính năng mới; ⚠ không nghe được tiếng `<audio>` trong Chrome tự động hoá (xem 4) |
| Gemini thật | ❌ chưa test được: key bị `API_KEY_SERVICE_BLOCKED` |
| 9router thật | ⏭ bỏ qua: không có 9router chạy ở `localhost:20128` |

Lỗi thật tìm ra và đã sửa: **HTTPS `CERTIFICATE_VERIFY_FAILED`** với Python cài từ python.org (chưa chạy `Install Certificates.command`). Mọi provider HTTPS (Gemini, OpenRouter, ElevenLabs) đều hỏng trên máy này trước khi sửa.

## 2. Test tự động

```bash
python3 -m unittest discover -s tests -v
```

Chạy `app.py` thật trong tiến trình con với `HOME` tạm (lịch sử giả) + `CCDESK_CONFIG` tạm, provider là server giả kiểu OpenAI/ElevenLabs/Gemini.

| Test | Kiểm tra |
|---|---|
| security_token_host | 401 khi thiếu token, 403 khi Host lạ, trang HTML không chứa API key |
| raw_html_sandboxed | `/raw/` trả CSP `sandbox`, sai token → 404 |
| sessions_and_detail | Bỏ `agent-*`, đúng thứ tự user/assistant/tool, danh sách file đã sửa, chặn id `../` |
| search_content | Không phân biệt hoa thường, không đếm `isMeta`/lệnh nội bộ/subagent, có snippet, query ngắn → rỗng |
| search_vietnamese | Tìm cụm có dấu |
| upload | Lưu vào `.ccdesk/uploads`, làm sạch tên `../../ảnh chụp…`, viewer không liệt kê `.ccdesk`, lỗi khi thư mục sai/file rỗng |
| config_roundtrip | `__KEEP__` giữ key cũ, `chunk_chars` (số) được lưu, bool bị bỏ, file quyền 600 |
| models | Danh sách model OpenAI + ElevenLabs, key lấy từ file khi form không gửi |
| tts_chunked_wav | Chia đoạn theo `chunk_chars`, nối PCM đúng số frame, markdown đã được làm sạch |
| stt | Chép lời qua `/audio/transcriptions` |
| script_normalized_with_diagrams | Lọc `<think>` + code fence, chuẩn hoá bullets sai kiểu, `diagram` ngoài phạm vi bị bỏ, prompt có `[SƠ ĐỒ 1]` |
| elevenlabs_tts / stt_and_ready | URL `pcm_24000`, header `xi-api-key`, thiếu voice → lỗi rõ, multipart có `language_code=vi` |
| gemini_blocked_key_hint | Lỗi `API_KEY_SERVICE_BLOCKED` kèm hướng dẫn sửa |
| ssl_context_has_ca | Context HTTPS luôn có CA |

## 3. Claude CLI thật

App chạy ở `:8799` với `HOME` thật, model `haiku`, thư mục tạm.

| Bước | Kết quả |
|---|---|
| Phiên mới, `acceptEdits`: "Tạo file hello.md…" | `init` → `Write` → "OK", file được tạo đúng nội dung, exit 0 |
| Resume: "Lượt trước em đã tạo file tên gì?" | Cùng `session_id`, trả lời `hello.md` |
| `/api/session` | 5 mục, `touched` = hello.md |
| `/api/search` trên lịch sử thật (~170 MB, 33 phiên) | Tìm thấy phiên, **0,54 s** |
| Bash ở chế độ `acceptEdits` | `permission_denials: ["Bash"]` → UI hiện cảnh báo |
| `/api/stop` giữa lúc chạy | `{"ok": true}`, exit 143 (SIGTERM), không còn tiến trình `claude -p` |

> Ba phiên test này nằm trong lịch sử Claude Code của anh (thư mục `…/scratchpad/claude-proj`). Xoá được nếu muốn.

## 4. UI trên Chrome

App chạy ở `:8798`, provider giả (WAV sine 1,5 s, kịch bản có sơ đồ). Console: không có lỗi.

| Tính năng | Kết quả |
|---|---|
| CDN đã ghim phiên bản | marked 12.0.2, DOMPurify 3.1.6, mermaid 11.4.1, SheetJS 0.18.5 đều tải được |
| Tìm nội dung | Mục "Khớp trong nội dung" và đoạn trích tô sáng; phiên khớp cả tiêu đề cũng có đoạn trích (đã sửa trong lúc test) |
| ↑/↓ lịch sử | p3 → p2 (nhiều dòng) → p1 → dừng ở p1 → … → về lại bản nháp; con trỏ giữa câu thì không gọi lại |
| Nhớ chế độ/model theo thư mục | Dự án `plan + haiku`, thư mục home vẫn mặc định |
| Dán ảnh | Lưu `.ccdesk/uploads/…-chụp.png`, chèn `[ảnh đính kèm: …]` |
| Alt+E (`code=KeyE`, giả lập phím dấu trên Mac) | Mở hello.md trong viewer |
| Podcast | Đánh dấu câu đang đọc, ⏭ chuyển câu, hết danh sách → "✓ Đã đọc hết", ■ dọn sạch |
| Video 9:16 sáng có sơ đồ | Kịch bản 2 slide, AI dùng sơ đồ 1, xuất **MP4 thật** (`ftyp isom`), 7 s đúng tính toán |
| Layout slide | 16:9 tối/sáng, 9:16 tối/sáng, sơ đồ trên nền trắng. Đã sửa: sơ đồ ngang trên khung dọc giờ nằm giữa |
| Mermaid → canvas | `htmlLabels:false` nên canvas không bị taint (`getImageData` không lỗi) |
| ⚙ | Có type `elevenlabs`, ↻ tải model |

**Chưa xác nhận được: phát tiếng qua `<audio>`.** Trong Chrome đang bị điều khiển tự động, mọi phần tử `<audio>` đều đứng ở `readyState 0`, kể cả `data:` URI không qua mạng. Web Audio (`AudioContext`, thứ video dùng) vẫn chạy bình thường. Đây là giới hạn của môi trường test, không phải do code: 🔊 Nghe bản v0.1 cũng phát bằng `<audio>` giống hệt. Anh bấm 🎧 trên Chrome thường một lần để xác nhận.

## 5. Việc còn lại cho anh

1. **Key Gemini**: key đã gửi bị `API_KEY_SERVICE_BLOCKED`. Google Cloud Console → Credentials → key → API restrictions → thêm *Generative Language API*, hoặc tạo key ở aistudio.google.com/apikey. Key đã dán vào chat nên **nên xoá hoặc đổi key đó**.
2. Chạy 9router rồi bấm ↻ trong ⚙ để lấy tên model Hermes.
3. Nghe thử 🔊 / 🎧 / 🎤 trên Chrome thường.

## 6. Bổ sung: bố cục, gợi ý / @, tiến trình (2026-10-08, chiều)

Test tự động: ✅ **19/19** (thêm `complete_files`, `commands`, `api_version_in_page`).

| Tính năng | Cách test | Kết quả |
|---|---|---|
| Kéo đổi độ rộng sidebar / viewer, chiều cao danh sách file | Chuỗi pointer event trên Chrome | ✅ 270→330 px, 845→620 px, 287→469 px; giới hạn tối thiểu đúng; giữ sau reload |
| Thu gọn | «, ☰, ⌘B, ▾, bấm tab mở lại danh sách | ✅ |
| `/` gợi ý | `/co` → code-review, compact, context…; ↓ + Tab chèn `/compact ` | ✅ 70 lệnh sau khi có cache init, có mô tả skill |
| `@` gợi ý | `@he` → hello.md; `@ar` → arch.md; fuzzy `sdos` → `src/deep/OrderService.cs` | ✅ |
| `/clear`, `/model opus` | Chạy trong app, không gọi claude | ✅ |
| `@file` và `/lệnh` qua `claude -p` thật | `@hello.md …`, `/context` | ✅ CLI hiểu cả hai |
| Tiến trình khi chạy claude thật | Prompt dùng Bash + Read + viết 150 từ | ✅ khởi động → suy nghĩ → *Đang chạy: find …* → Chuẩn bị Read → viết; tool `run`→`ok`; chữ hiện dần; kết thúc `Xong · 9.0s · 3 lượt · ↓ 1.2k tokens · $0.004` |
| Esc để dừng | Phím Esc thật giữa lúc đang viết | ✅ "Đã dừng.", giữ phần chữ đã nhận |
| Dán ảnh chụp màn hình | Ảnh 2,4 MB qua sự kiện paste | ✅ 0,6 s |

**Nguyên nhân lỗi dán ảnh anh gặp:** `app.py` đang chạy là tiến trình cũ (bật trước khi có `/api/upload`), trong khi `index.html` luôn được đọc mới, nên UI mới gọi API mà server cũ chưa có → `not found`. Đã thêm: kiểm tra `API_VERSION` khi mở trang (đã thử với server cũ: hiện cảnh báo), thông báo lỗi chỉ rõ cần khởi động lại, đọc ảnh cả từ `clipboardData.items`, đặt tên `screenshot.png` thay cho `image.png`.

Chưa test được tự động: phím ⌘V thật (Chrome không cho phím giả lập dán từ clipboard hệ thống), khối "suy nghĩ" có nội dung (haiku không trả thinking text).
