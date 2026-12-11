# Dây chuyền (pipeline) — CC Desk

Trang: http://127.0.0.1:8765/pipelines (nút ⛩ cạnh ⚙ ở thanh bên). Engine: `pipeline.py`, nối vào `app.py` qua `PipeHost`.

## Dây chuyền 1 · dev (tự tạo ở `~/.ccdesk/pipelines/dev.json`)
Nhánh (tuỳ chọn) → **Plan** (Claude, viết `docs/plans/<TICKET>.md`) → ⛩ duyệt plan → **Code** (nhân viên Kiro + verify;
FAIL thì tự sửa tối đa 2 vòng) → **Review độc lập** (Claude phiên riêng, `VERDICT: PASS/FAIL`; FAIL trả Kiro sửa tối đa 3 vòng)
→ ⛩ duyệt MR → **Commit · push · MR** (soạn sẵn tin nhờ review, KHÔNG gửi).

## Duyệt từ điện thoại
Tin Telegram `⛩ … [ccd:xxxx]`. Nhắn Hermes: `ok xxxx` = đi tiếp · `no xxxx <góp ý>` = làm lại theo góp ý · `no xxxx` = dừng.
Bước lỗi: `ok xxxx` = chạy lại bước. Câu xin quyền (git push…) của lượt dây chuyền cũng báo Telegram như thường.
Chạy từ điện thoại: nhờ Hermes gọi `pipeline_start(name="dev", cwd="<repo>", vars={"ticket": "...", "task": "..."})`.

## Thêm dây chuyền 2, 3, 4…
Thêm file `~/.ccdesk/pipelines/<tên>.json` (không cần restart). Khoá của mỗi bước: xem docstring đầu `pipeline.py`
(agent lead|worker|script, prompt/revise với {biến}, session, gate, fail_if + on_fail, deny_goto, skip_unless).
Trạng thái lượt chạy: `~/.ccdesk/pipeline-runs/<id>.json` (restart server: bước dở → "bị ngắt", ok = chạy lại).

## Dây chuyền `intake` (24/11/2026)
Đầu vào: mã ticket, link doc BA (nhiều dòng), SDD (nhiều dòng), repo (URL git hoặc đường dẫn, nhiều dòng), link khác.
Thư mục mặc định = `"cwd"` của dây chuyền (vd `~/tasks`, để trống ô thư mục) → kết quả ở `<cwd>/<TICKET>/`:
`01-nguon.md` (AC trích nguyên văn, tóm tắt SDD, chỗ BA↔SDD lệch) · `02-hien-trang-code.md` (Kiro scout, bằng chứng file:dòng) ·
`<TICKET>-quyet-dinh.md` (bảng quyết định cần chốt) · `03-erd.md` (mermaid + bảng migration/dữ liệu cũ) · `04-break-est.md` (ST + ước lượng AI work) · `00-tong-quan.md`.
Bước: prep → sources (UNREAD>0 thử lại 1 lần) → scan (Kiro, vai scout) → analyze → critic (techlead, FAIL quay lại analyze ≤ 2 vòng) ⛩ → summary.
Cấp dây chuyền mới: `"cwd"` mặc định, var `"multiline": true`, `"placeholder"`. Vai Kiro mới: `scout`.
