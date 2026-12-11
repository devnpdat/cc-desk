#!/usr/bin/env python3
"""Tự kiểm bộ eval: base phải FAIL, base+solution phải PASS.

Chạy: python3 evals/selfcheck.py [id ...]
"""
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CASES = Path(__file__).resolve().parent / "cases"
REQUIRED = ["id", "title", "task", "role", "verify", "check", "allow_bash", "timeout_s", "tags"]


def copy_into(src: Path, dst: Path):
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def run(cmd: str, cwd: Path, timeout: int):
    try:
        p = subprocess.run(shlex.split(cmd), cwd=cwd, capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, (p.stdout + p.stderr)
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def workdir(case: Path, with_solution: bool, with_grade: bool, tmp: Path) -> Path:
    d = Path(tempfile.mkdtemp(dir=tmp))
    copy_into(case / "repo", d)
    if with_solution:
        copy_into(case / "solution", d)
    if with_grade:
        copy_into(case / "grade", d)
    return d


def check_case(case: Path, tmp: Path):
    """Trả (base_fail, sol_pass, verify_ok, lỗi[])."""
    errs = []
    try:
        meta = json.loads((case / "case.json").read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return False, False, True, [f"case.json lỗi: {e}"]
    missing = [k for k in REQUIRED if k not in meta]
    if missing:
        errs.append("thiếu khoá: " + ",".join(missing))
    if meta.get("id") != case.name:
        errs.append(f"id {meta.get('id')!r} != tên thư mục {case.name!r}")
    for sub in ("repo", "solution", "grade"):
        if not (case / sub).is_dir():
            errs.append(f"thiếu thư mục {sub}/")
    if errs or not meta.get("check"):
        return False, False, True, errs or ["thiếu check"]
    t = int(meta.get("timeout_s", 600))

    d = workdir(case, False, True, tmp)
    rc, out = run(meta["check"], d, t)
    base_fail = rc != 0
    if not base_fail:
        errs.append("base đã PASS (test chấm không bắt được lỗi)")

    d = workdir(case, True, True, tmp)
    rc, out = run(meta["check"], d, t)
    sol_pass = rc == 0
    if not sol_pass:
        errs.append("solution không pass check:\n" + out[-800:])

    verify_ok = True
    if meta.get("verify"):
        d = workdir(case, True, False, tmp)
        rc, out = run(meta["verify"], d, t)
        verify_ok = rc == 0
        if not verify_ok:
            errs.append("solution không pass verify:\n" + out[-800:])
    return base_fail, sol_pass and verify_ok, verify_ok, errs


def main():
    only = set(sys.argv[1:])
    cases = sorted(p for p in CASES.iterdir() if p.is_dir() and (not only or p.name in only))
    bad = []
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        for c in cases:
            base_fail, sol_pass, _, errs = check_case(c, tmp)
            print(f"{c.name:<28} base={'FAIL✓' if base_fail else 'PASS✗'}  "
                  f"solution={'PASS✓' if sol_pass else 'FAIL✗'}")
            if errs or not (base_fail and sol_pass):
                bad.append(c.name)
                for e in errs:
                    print("   - " + e.replace("\n", "\n     "))
    n_ok = len(cases) - len(bad)
    if bad:
        print(f"FAILED {', '.join(bad)} ({n_ok}/{len(cases)} OK)")
        sys.exit(1)
    print(f"OK {n_ok}/{len(cases)}")


if __name__ == "__main__":
    main()
