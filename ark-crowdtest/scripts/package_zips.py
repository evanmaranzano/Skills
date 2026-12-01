#!/usr/bin/env python3
"""Zip one model's deliverables into <work>/<model>-产物.zip."""
from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

SKIP_DIR_NAMES = {".git", "__pycache__", "node_modules", ".venv"}


def iter_files(src: Path) -> list[Path]:
    if src.is_file():
        return [src]
    out: list[Path] = []
    for p in src.rglob("*"):
        if not p.is_file():
            continue
        if any(part in SKIP_DIR_NAMES for part in p.parts):
            continue
        out.append(p)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", required=True, help="工作根目录，zip 写到这里")
    ap.add_argument("--model", required=True, help="匿名模型名，如 urchin")
    ap.add_argument("--src", required=True, nargs="+", help="要打进去的文件或目录")
    args = ap.parse_args()

    work = Path(args.work).expanduser().resolve()
    work.mkdir(parents=True, exist_ok=True)
    dest = work / f"{args.model}-产物.zip"

    files: list[tuple[Path, str]] = []
    for raw in args.src:
        src = Path(raw).expanduser().resolve()
        if not src.exists():
            raise SystemExit(f"missing: {src}")
        if src.is_file():
            files.append((src, src.name))
            continue
        for f in iter_files(src):
            files.append((f, f.relative_to(src).as_posix()))

    if not files:
        raise SystemExit(f"no files under {args.src}")

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for abs_path, arc in files:
            zf.write(abs_path, arcname=arc)

    print(dest)
    print(f"{dest.stat().st_size} bytes, {len(files)} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
