#!/usr/bin/env python3
"""Fill the Chrome '打开' file dialog filename box. Does not click 打开."""
from __future__ import annotations

import sys
import time

try:
    import win32con
    import win32gui
except ImportError as e:
    raise SystemExit("need pywin32") from e


def find_open_dialog() -> int | None:
    found: list[int] = []

    def cb(h, _):
        if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770":
            title = win32gui.GetWindowText(h)
            if "打开" in title:
                found.append(h)
        return True

    win32gui.EnumWindows(cb, None)
    return found[0] if found else None


def filename_edit(dlg: int) -> int | None:
    edits: list[tuple[int, int]] = []

    def cb(h, _):
        if win32gui.GetClassName(h) == "Edit":
            _l, top, _r, _b = win32gui.GetWindowRect(h)
            edits.append((h, top))
        return True

    win32gui.EnumChildWindows(dlg, cb, None)
    lower = [h for h, top in edits if top > 700]
    if lower:
        return lower[0]
    return max(edits, key=lambda x: x[1])[0] if edits else None


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("usage: opendialog_set_path.py <absolute-zip-path>")
    path = sys.argv[1]
    dlg = find_open_dialog()
    if not dlg:
        raise SystemExit("no 打开 dialog")
    edit = filename_edit(dlg)
    if not edit:
        raise SystemExit("no filename Edit")
    win32gui.SendMessage(edit, win32con.WM_SETTEXT, 0, path)
    time.sleep(0.15)
    print(f"set {path!r} on edit {edit} dlg {dlg}")
    print("click 打开(&O) with a real mouse; BM_CLICK will not attach the file")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
