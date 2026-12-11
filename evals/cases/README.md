# Eval cases

Mỗi case là một thư mục `<id>/`:

```
case.json          id (= tên thư mục), title, task, role, verify, check, allow_bash, timeout_s, tags
repo/              code ban đầu (stdlib, có thể kèm tests/ thấy được)
grade/grade_tests/ test chấm ẩn (chép vào gốc thư mục làm việc rồi chạy `check`)
solution/          file lời giải mẫu, chép đè lên repo/ để thành đáp án đúng
```

- `task`: prompt giao nhân viên (tiếng Việt), không lộ test chấm.
- `verify`: lệnh chạy test thấy được trong repo (có thể rỗng).
- `check`: lệnh chạy test chấm ẩn, ví dụ `python3 -m unittest discover -s grade_tests -q`.
- Test chấm chỉ kiểm hành vi đã nêu trong `task`.

Tự kiểm: `python3 evals/selfcheck.py [id ...]`. Với mỗi case: repo + grade phải FAIL, repo + solution + grade phải PASS, repo + solution chạy `verify` phải PASS. Thoát mã 1 nếu có case sai.
